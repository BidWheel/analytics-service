from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from app.models import DailyEventStat, Event, EventStatus
from app.services import event_processing
from app.services.event_processing import (
    PermanentError,
    ProcessorSession,
    process_pending_events,
)


@pytest.fixture(autouse=True)
def isolated_processors(monkeypatch):
    monkeypatch.setattr(event_processing, "_processors", {})


@pytest.fixture
def make_event(db_session):
    base = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)

    def _make(event_type="page_view", offset=0):
        event = Event(
            event_type=event_type,
            source="web",
            payload={},
            occurred_at=base,
            received_at=base + timedelta(seconds=offset),
        )
        db_session.add(event)
        db_session.commit()
        return event.id

    return _make


def _get(db_session, event_id):
    db_session.expire_all()
    return db_session.get(Event, event_id)


class Calls:
    def __init__(self, action):
        self.action = action
        self.calls = 0

    def process(self, db, event):
        self.calls += 1
        self.action(db)


@pytest.mark.parametrize("method", ["commit", "rollback", "close", "begin", "reset",
                                    "invalidate", "expunge_all"])
def test_transaction_control_is_forbidden(db_session, method):
    wrapped = ProcessorSession(db_session)

    with pytest.raises(PermanentError, match=method):
        getattr(wrapped, method)()


def test_other_session_operations_pass_through(db_session, make_event):
    event_id = make_event()
    wrapped = ProcessorSession(db_session)

    assert wrapped.get(Event, event_id).id == event_id
    assert wrapped.execute(text("SELECT 1")).scalar_one() == 1
    wrapped.flush()
    with wrapped.begin_nested():
        pass
    assert wrapped.bind is db_session.bind


def test_processor_that_commits_fails_at_once_without_retries(db_session, make_event):
    processor = Calls(lambda db: db.commit())
    event_processing.register_processor("page_view", processor)
    event_id = make_event()

    result = process_pending_events(db_session)

    event = _get(db_session, event_id)
    assert (result.processed, result.retried, result.failed) == (0, 0, 1)
    assert event.status == EventStatus.failed
    assert event.attempts == 1 and processor.calls == 1  # permanent: no backoff, no retry
    assert event.last_error.startswith("PermanentError")
    assert "commit" in event.last_error


def test_failed_commit_attempt_keeps_neighbours_and_stats_intact(db_session, make_event):
    def action(db):
        db.commit()

    event_processing.register_processor("bad", Calls(action))
    bad = make_event("bad", offset=0)
    good = [make_event("page_view", offset=i) for i in (1, 2)]

    result = process_pending_events(db_session)

    assert (result.processed, result.failed) == (2, 1)
    assert _get(db_session, bad).status == EventStatus.failed
    assert all(_get(db_session, i).status == EventStatus.processed for i in good)
    rows = db_session.scalars(select(DailyEventStat)).all()
    assert {(r.day, r.event_type): r.count for r in rows} == {
        (date(2026, 12, 25), "page_view"): 2
    }


def test_writes_before_a_forbidden_call_are_rolled_back(db_session, make_event):
    def action(db):
        event_processing.increment_daily_stat(db, date(2000, 1, 1), "side_effect")
        db.commit()

    event_processing.register_processor("page_view", Calls(action))
    make_event()

    process_pending_events(db_session)

    db_session.expire_all()
    assert db_session.scalars(select(DailyEventStat)).all() == []


def test_swallowed_forbidden_call_does_not_release_the_row_lock(db_session, make_event):
    """A processor that catches the error still cannot give up the row lock."""
    seen = {}

    def action(db):
        try:
            db.commit()
        except PermanentError:
            pass
        with db_session.get_bind().connect() as other:
            seen["locked"] = other.execute(
                text("SELECT id FROM events WHERE id = :id FOR UPDATE SKIP LOCKED"),
                {"id": str(event_id)},
            ).first() is None

    event_processing.register_processor("page_view", Calls(action))
    event_id = make_event()

    result = process_pending_events(db_session)

    assert seen["locked"] is True  # another worker still cannot take the event
    assert result.processed == 1
    assert _get(db_session, event_id).status == EventStatus.processed


def test_well_behaved_processor_is_unaffected(db_session, make_event):
    def action(db):
        db.flush()
        with db.begin_nested():
            event_processing.increment_daily_stat(db, date(2000, 1, 1), "custom")

    event_processing.register_processor("page_view", Calls(action))
    make_event()

    result = process_pending_events(db_session)

    assert result.processed == 1
    db_session.expire_all()
    stats = {(r.day, r.event_type): r.count for r in db_session.scalars(select(DailyEventStat))}
    assert stats == {(date(2000, 1, 1), "custom"): 1, (date(2026, 12, 25), "page_view"): 1}
