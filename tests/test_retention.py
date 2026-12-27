from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import get_settings
from app.models import DailyEventStat, Event, EventStatus
from app.services.retention import purge_events


@pytest.fixture
def add_event(db_session):
    def _add(age_days, status=EventStatus.processed):
        event = Event(
            event_type="page_view",
            source="web",
            payload={},
            occurred_at=datetime.now(timezone.utc) - timedelta(days=age_days),
            received_at=datetime.now(timezone.utc) - timedelta(days=age_days),
            status=status,
        )
        db_session.add(event)
        db_session.commit()
        return event.id

    return _add


def _remaining(db_session):
    db_session.expire_all()
    return {e.id for e in db_session.query(Event).all()}


def test_purge_deletes_only_old_processed_events(db_session, add_event):
    old = add_event(100)
    recent = add_event(10)
    boundary_inside = add_event(89)

    assert purge_events(db_session, older_than_days=90) == 1

    assert _remaining(db_session) == {recent, boundary_inside}
    assert old not in _remaining(db_session)


def test_pending_events_are_never_deleted(db_session, add_event):
    pending = add_event(1000, status=EventStatus.pending)
    failed = add_event(1000, status=EventStatus.failed)

    assert purge_events(db_session, older_than_days=1, include_failed=True) == 1

    assert _remaining(db_session) == {pending}
    assert failed not in _remaining(db_session)


def test_failed_events_are_kept_unless_included(db_session, add_event):
    failed = add_event(1000, status=EventStatus.failed)

    assert purge_events(db_session, older_than_days=1) == 0
    assert _remaining(db_session) == {failed}


def test_age_is_measured_from_received_at_not_occurred_at(db_session):
    """A late-arriving event (old occurred_at, just received) must survive."""
    event = Event(
        event_type="page_view", source="web", payload={}, status=EventStatus.processed,
        occurred_at=datetime.now(timezone.utc) - timedelta(days=500),
    )
    db_session.add(event)
    db_session.commit()

    assert purge_events(db_session, older_than_days=90) == 0


def test_purge_runs_in_batches_and_deletes_everything_due(db_session, add_event):
    for _ in range(7):
        add_event(100)
    keep = add_event(1)

    assert purge_events(db_session, older_than_days=90, batch_size=3) == 7

    assert _remaining(db_session) == {keep}


def test_each_batch_is_committed_on_its_own(db_session, add_event, monkeypatch):
    for _ in range(5):
        add_event(100)
    commits = []
    original = db_session.commit
    monkeypatch.setattr(db_session, "commit", lambda: (commits.append(1), original())[1])

    purge_events(db_session, older_than_days=90, batch_size=2)

    assert len(commits) == 3  # 2 + 2 + 1


def test_dry_run_counts_without_deleting(db_session, add_event):
    for _ in range(3):
        add_event(100)

    assert purge_events(db_session, older_than_days=90, dry_run=True) == 3
    assert len(_remaining(db_session)) == 3


def test_daily_stats_survive_the_purge(db_session, add_event):
    add_event(100)
    db_session.add(DailyEventStat(day=datetime(2026, 1, 1).date(), event_type="page_view", count=5))
    db_session.commit()

    purge_events(db_session, older_than_days=90)

    assert db_session.query(DailyEventStat).one().count == 5


def test_rows_locked_by_another_transaction_are_skipped(app, db_session, add_event):
    from sqlalchemy import text

    from app.db.session import engine

    locked = add_event(100)
    free = add_event(100)
    with engine.connect() as other:
        other.execute(text("SELECT id FROM events WHERE id = :id FOR UPDATE"), {"id": locked})

        assert purge_events(db_session, older_than_days=90) == 1

    assert _remaining(db_session) == {locked}
    assert free not in _remaining(db_session)
    assert purge_events(db_session, older_than_days=90) == 1  # next run catches it


def test_the_deleted_event_id_can_be_ingested_again(client, db_session, valid_event, add_event):
    """Documented consequence: once purged, an event_id is no longer deduplicated."""
    body = {**valid_event, "event_id": "11111111-1111-1111-1111-111111111111"}
    assert client.post("/events", json=body).status_code == 201
    event = db_session.query(Event).one()
    event.status = EventStatus.processed
    event.received_at = datetime.now(timezone.utc) - timedelta(days=100)
    db_session.commit()

    purge_events(db_session, older_than_days=90)

    assert client.post("/events", json=body).status_code == 201


def test_cli_default_comes_from_settings_and_dry_run(app, db_session, add_event, monkeypatch):
    add_event(40)
    add_event(5)
    monkeypatch.setenv("EVENT_RETENTION_DAYS", "30")
    get_settings.cache_clear()
    try:
        result = app.test_cli_runner().invoke(args=["purge-events", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert result.output.strip() == "would_delete=1 older_than_days=30"
        assert len(_remaining(db_session)) == 2

        result = app.test_cli_runner().invoke(args=["purge-events"])
        assert result.output.strip() == "deleted=1 older_than_days=30"
        assert len(_remaining(db_session)) == 1
    finally:
        get_settings.cache_clear()


def test_cli_option_overrides_settings_and_validates(app, db_session, add_event):
    add_event(40)

    result = app.test_cli_runner().invoke(args=["purge-events", "--older-than-days", "10"])
    bad = app.test_cli_runner().invoke(args=["purge-events", "--older-than-days", "0"])

    assert result.output.strip() == "deleted=1 older_than_days=10"
    assert bad.exit_code != 0
