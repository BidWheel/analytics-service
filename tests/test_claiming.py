from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text, update

from app.core.config import get_settings
from app.models import Event, EventStatus
from app.services import event_processing
from app.services.event_processing import process_pending_events


@pytest.fixture
def make_event(db_session):
    base = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)

    def _make(offset: int = 0, **overrides) -> "object":
        values = dict(
            event_type="page_view", source="web", user_id="u", session_id="s", payload={},
            occurred_at=base + timedelta(seconds=offset),
            received_at=base + timedelta(seconds=offset),
        )
        values.update(overrides)
        event = Event(**values)
        db_session.add(event)
        db_session.commit()
        return event.id

    return _make


def _reload(db_session, event_id):
    db_session.expire_all()
    return db_session.get(Event, event_id)


def test_claim_fresh_takes_a_group_oldest_first_and_charges_one_attempt(db_session, make_event):
    ids = [make_event(offset=i) for i in range(5)]

    claimed = event_processing._claim_fresh(db_session, 3)

    assert claimed == ids[:3]
    attempts = [_reload(db_session, i).attempts for i in ids]
    assert attempts == [1, 1, 1, 0, 0]
    first = _reload(db_session, ids[0])
    assert first.lease_expires_at > datetime.now(timezone.utc)
    assert first.next_retry_at is None
    # the leased group is not offered again, the rest is
    assert event_processing._claim_fresh(db_session, 10) == ids[3:]
    assert event_processing._claim_fresh(db_session, 10) == []


def test_claim_fresh_never_groups_an_event_with_an_unfinished_attempt(db_session, make_event):
    fresh, retried = make_event(offset=1), make_event(offset=0)
    db_session.execute(
        update(Event).where(Event.id == retried).values(
            attempts=1, next_retry_at=datetime.now(timezone.utc) - timedelta(seconds=1)
        )
    )
    db_session.commit()

    assert event_processing._claim_fresh(db_session, 10) == [fresh]
    # the due retry is claimed one by one, by the single claim
    assert event_processing._claim_next(db_session) == (retried, False)
    assert _reload(db_session, retried).attempts == 2


def test_claim_fresh_skips_rows_locked_by_another_transaction(db_session, make_event):
    locked, other = make_event(offset=0), make_event(offset=1)
    holder = db_session.get_bind().connect()
    tx = holder.begin()
    holder.execute(select(Event.id).where(Event.id == locked).with_for_update())
    try:
        assert event_processing._claim_fresh(db_session, 10) == [other]
    finally:
        tx.rollback()
        holder.close()
    assert _reload(db_session, locked).attempts == 0


def test_due_retry_is_not_starved_by_fresh_events(db_session, make_event):
    retried = make_event(offset=0)
    fresh = [make_event(offset=i) for i in range(1, 6)]
    db_session.execute(
        update(Event).where(Event.id == retried).values(
            attempts=1, next_retry_at=datetime.now(timezone.utc) - timedelta(seconds=1)
        )
    )
    db_session.commit()

    result = process_pending_events(db_session, claim_batch_size=3)

    assert result.processed == 6
    assert all(_reload(db_session, i).status == EventStatus.processed for i in [retried, *fresh])
    assert _reload(db_session, retried).attempts == 2
    assert [_reload(db_session, i).attempts for i in fresh] == [1] * 5


def test_grouped_claims_process_everything_exactly_once(db_session, make_event):
    ids = [make_event(offset=i) for i in range(25)]

    result = process_pending_events(db_session, batch_size=10, claim_batch_size=4)

    assert (result.processed, result.retried, result.failed) == (25, 0, 0)
    assert [_reload(db_session, i).attempts for i in ids] == [1] * 25


def test_stop_returns_events_claimed_ahead_untouched(db_session, make_event):
    ids = [make_event(offset=i) for i in range(6)]
    calls = []

    def stop_after_first_event():
        return len(calls) >= 1

    result = process_pending_events(
        db_session, claim_batch_size=5, on_event=lambda: calls.append(1),
        should_stop=stop_after_first_event,
    )

    assert result.processed == 1
    assert _reload(db_session, ids[0]).status == EventStatus.processed
    for event_id in ids[1:]:
        event = _reload(db_session, event_id)
        # claimed ahead of time, then given back: as if never claimed
        assert (event.status, event.attempts) == (EventStatus.pending, 0)
        assert event.next_retry_at is None and event.last_attempt_at is None
        assert event.lease_expires_at is None
    # and a later run picks them all up
    assert process_pending_events(db_session).processed == 5


def test_claim_batch_size_one_claims_events_separately(db_session, make_event, monkeypatch):
    for i in range(3):
        make_event(offset=i)
    group_calls = []
    original = event_processing._claim_fresh
    monkeypatch.setattr(
        event_processing, "_claim_fresh", lambda *a: group_calls.append(a) or original(*a)
    )

    assert process_pending_events(db_session, claim_batch_size=1).processed == 3
    assert group_calls == []


def _show_sync_commit(db_session) -> str:
    with event_processing._claim_transaction(db_session) as conn:
        return conn.execute(text("SHOW synchronous_commit")).scalar()


def test_claims_commit_without_waiting_for_the_wal_flush(db_session):
    assert _show_sync_commit(db_session) == "off"


def test_async_commit_can_be_disabled(db_session, monkeypatch):
    settings = get_settings().model_copy(update={"event_claim_async_commit": False})
    monkeypatch.setattr(event_processing, "get_settings", lambda: settings)

    assert _show_sync_commit(db_session) == "on"


def test_claim_defaults():
    settings = get_settings()
    assert settings.event_claim_batch_size >= 1
    assert settings.event_claim_async_commit is True
