from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import DailyEventStat, Event, EventStatus
from app.services import event_processing
from app.services.event_processing import process_pending_events


@pytest.fixture(autouse=True)
def isolated_processors(monkeypatch):
    monkeypatch.setattr(event_processing, "_processors", {})


@pytest.fixture
def make_event(db_session):
    base = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)

    def _make(event_type="page_view", occurred_at=None, status=EventStatus.pending, offset=0):
        event = Event(
            event_type=event_type,
            source="web",
            payload={},
            occurred_at=occurred_at or base,
            received_at=base + timedelta(seconds=offset),
            status=status,
        )
        db_session.add(event)
        db_session.commit()
        return event.id

    return _make


def _stats(db_session):
    db_session.expire_all()
    rows = db_session.scalars(select(DailyEventStat)).all()
    return {(r.day, r.event_type): r.count for r in rows}


def _status(db_session, event_id):
    db_session.expire_all()
    return db_session.get(Event, event_id).status


def test_pending_events_are_processed_and_aggregated(db_session, make_event):
    ids = [make_event("page_view", offset=i) for i in range(3)] + [make_event("click", offset=9)]

    result = process_pending_events(db_session)

    assert (result.processed, result.failed) == (4, 0)
    assert _stats(db_session) == {
        (date(2026, 12, 25), "page_view"): 3,
        (date(2026, 12, 25), "click"): 1,
    }
    assert all(_status(db_session, i) == EventStatus.processed for i in ids)


def test_events_are_bucketed_by_utc_day(db_session, make_event):
    # 23:30 at UTC-05:00 is already the next day in UTC
    tz = timezone(timedelta(hours=-5))
    make_event(occurred_at=datetime(2026, 12, 24, 23, 30, tzinfo=tz))
    make_event(occurred_at=datetime(2026, 12, 25, 1, 0, tzinfo=timezone.utc))

    process_pending_events(db_session)

    assert _stats(db_session) == {(date(2026, 12, 25), "page_view"): 2}


def test_counts_accumulate_across_runs(db_session, make_event):
    make_event()
    process_pending_events(db_session)
    make_event()
    process_pending_events(db_session)

    assert _stats(db_session) == {(date(2026, 12, 25), "page_view"): 2}


def test_processing_is_idempotent(db_session, make_event):
    make_event()

    process_pending_events(db_session)
    second = process_pending_events(db_session)

    assert second.total == 0
    assert _stats(db_session) == {(date(2026, 12, 25), "page_view"): 1}


def test_non_pending_events_are_ignored(db_session, make_event):
    done = make_event(status=EventStatus.processed)
    failed = make_event(status=EventStatus.failed)

    result = process_pending_events(db_session)

    assert result.total == 0
    assert _stats(db_session) == {}
    assert _status(db_session, done) == EventStatus.processed
    assert _status(db_session, failed) == EventStatus.failed


def test_batches_and_limit(db_session, make_event):
    ids = [make_event(offset=i) for i in range(5)]

    result = process_pending_events(db_session, batch_size=2, max_events=3)

    assert result.processed == 3
    # oldest first
    assert [_status(db_session, i) for i in ids] == [EventStatus.processed] * 3 + [
        EventStatus.pending
    ] * 2

    rest = process_pending_events(db_session, batch_size=2)
    assert rest.processed == 2
    assert _stats(db_session) == {(date(2026, 12, 25), "page_view"): 5}


def test_invalid_batch_size(db_session):
    with pytest.raises(ValueError):
        process_pending_events(db_session, batch_size=0)


def test_registered_processor_is_called(db_session, make_event):
    seen = []

    class Recorder:
        def process(self, db, event):
            seen.append(event.id)

    event_processing.register_processor("click", Recorder())
    click_id = make_event("click")
    make_event("page_view")

    process_pending_events(db_session)

    assert seen == [click_id]
    assert sum(_stats(db_session).values()) == 2


def test_failing_event_does_not_affect_others(db_session, make_event, monkeypatch):
    monkeypatch.setattr(get_settings(), "event_max_attempts", 1)  # fail permanently at once

    class Boom:
        def process(self, db, event):
            raise RuntimeError("boom")

    event_processing.register_processor("broken", Boom())
    bad = make_event("broken", offset=0)
    good = make_event("page_view", offset=1)

    result = process_pending_events(db_session)

    assert (result.processed, result.retried, result.failed) == (1, 0, 1)
    assert _status(db_session, bad) == EventStatus.failed
    assert _status(db_session, good) == EventStatus.processed
    # the failed event must not be counted
    assert _stats(db_session) == {(date(2026, 12, 25), "page_view"): 1}


def test_failure_after_partial_work_is_rolled_back(db_session, make_event):
    class WritesThenFails:
        def process(self, db, event):
            event_processing.increment_daily_stat(db, date(2000, 1, 1), "side_effect")
            raise RuntimeError("boom")

    event_processing.register_processor("partial", WritesThenFails())
    make_event("partial")

    process_pending_events(db_session)

    assert _stats(db_session) == {}


def test_batch_stats_are_one_upsert_per_key_in_sorted_order(db_session, make_event, monkeypatch):
    calls = []
    original = event_processing.increment_daily_stat

    def spy(db, day, event_type, amount=1):
        calls.append((day, event_type, amount))
        return original(db, day, event_type, amount)

    monkeypatch.setattr(event_processing, "increment_daily_stat", spy)
    for i, event_type in enumerate(["zeta", "alpha", "zeta", "alpha", "zeta"]):
        make_event(event_type, offset=i)

    process_pending_events(db_session)

    assert calls == [
        (date(2026, 12, 25), "alpha", 2),
        (date(2026, 12, 25), "zeta", 3),
    ]
    assert _stats(db_session) == {
        (date(2026, 12, 25), "alpha"): 2,
        (date(2026, 12, 25), "zeta"): 3,
    }


def test_concurrent_workers_do_not_deadlock_or_lose_counts(database, make_event):
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy.orm import Session

    types = ["a", "b", "c", "d"]
    per_type = 25
    for i in range(per_type):
        for j, event_type in enumerate(types):
            make_event(event_type, offset=i * len(types) + j)

    def worker(_):
        with Session(bind=database) as session:
            return process_pending_events(session, batch_size=10).processed

    with ThreadPoolExecutor(max_workers=4) as pool:
        processed = list(pool.map(worker, range(4)))

    with Session(bind=database) as session:
        stats = _stats(session)
    assert sum(processed) == per_type * len(types)
    assert stats == {(date(2026, 12, 25), t): per_type for t in types}


def test_on_batch_is_called_after_every_batch(db_session, make_event):
    for i in range(5):
        make_event(offset=i)
    calls = []

    result = process_pending_events(db_session, batch_size=2, on_batch=lambda: calls.append(1))

    assert result.processed == 5
    assert len(calls) == 3  # batches of 2 + 2 + 1


def test_on_batch_is_called_after_a_rolled_back_batch(db_session, make_event, monkeypatch):
    make_event()

    def boom(db, counts):
        raise RuntimeError("stats down")

    monkeypatch.setattr(event_processing, "flush_daily_stats", boom)
    calls = []

    process_pending_events(db_session, on_batch=lambda: calls.append(1))

    assert len(calls) == 1


def test_on_batch_failure_does_not_stop_processing(db_session, make_event):
    ids = [make_event(offset=i) for i in range(3)]

    def broken():
        raise RuntimeError("cannot touch heartbeat")

    result = process_pending_events(db_session, batch_size=1, on_batch=broken)

    assert result.processed == 3
    assert all(_status(db_session, i) == EventStatus.processed for i in ids)


def test_on_event_is_called_after_every_event_inside_a_batch(db_session, make_event):
    for i in range(5):
        make_event(offset=i)
    events, batches = [], []

    result = process_pending_events(
        db_session, batch_size=5,
        on_batch=lambda: batches.append(1), on_event=lambda: events.append(1),
    )

    assert result.processed == 5
    assert len(batches) == 1  # a single batch ...
    assert len(events) == 5  # ... but progress was reported for every event


def test_on_event_is_called_for_failing_events_too(db_session, make_event):
    make_event("boom")
    make_event("ok", offset=1)
    event_processing.register_processor("boom", lambda event: 1 / 0)
    calls = []
    try:
        process_pending_events(db_session, on_event=lambda: calls.append(1))
    finally:
        event_processing._processors.pop("boom", None)

    assert len(calls) == 2


def test_on_event_failure_does_not_stop_processing(db_session, make_event):
    ids = [make_event(offset=i) for i in range(3)]

    def broken():
        raise RuntimeError("cannot touch heartbeat")

    result = process_pending_events(db_session, batch_size=3, on_event=broken)

    assert result.processed == 3
    assert all(_status(db_session, i) == EventStatus.processed for i in ids)


def test_should_stop_ends_the_run_between_events_and_commits_the_done_ones(
    db_session, make_event
):
    ids = [make_event(offset=i) for i in range(5)]
    done = []

    # the stop request arrives while the 2nd event of the single batch is being processed
    result = process_pending_events(
        db_session, batch_size=5, on_event=lambda: done.append(1),
        should_stop=lambda: len(done) >= 2,
    )

    assert (result.processed, result.retried, result.failed) == (2, 0, 0)
    assert [_status(db_session, i) for i in ids] == (
        [EventStatus.processed] * 2 + [EventStatus.pending] * 3
    )
    assert _stats(db_session) == {(date(2026, 12, 25), "page_view"): 2}
    # events that were not started are untouched: no attempt charged, no lease
    untouched = db_session.get(Event, ids[-1])
    assert (untouched.attempts, untouched.next_retry_at, untouched.lease_expires_at) == (
        0, None, None
    )

    # a later run (the restarted worker) finishes the rest
    assert process_pending_events(db_session).processed == 3
    assert _stats(db_session) == {(date(2026, 12, 25), "page_view"): 5}


def test_should_stop_is_checked_before_every_batch(db_session, make_event):
    ids = [make_event(offset=i) for i in range(6)]
    batches = []

    result = process_pending_events(
        db_session, batch_size=2, on_batch=lambda: batches.append(1),
        should_stop=lambda: len(batches) >= 1,
    )

    assert result.processed == 2  # one full batch, then the run ends
    assert [_status(db_session, i) for i in ids].count(EventStatus.pending) == 4


def test_should_stop_already_set_processes_nothing(db_session, make_event):
    event_id = make_event()

    result = process_pending_events(db_session, should_stop=lambda: True)

    assert result.total == 0
    assert _status(db_session, event_id) == EventStatus.pending


def test_should_stop_failure_does_not_stop_processing(db_session, make_event):
    ids = [make_event(offset=i) for i in range(3)]

    def broken():
        raise RuntimeError("flag unavailable")

    result = process_pending_events(db_session, batch_size=3, should_stop=broken)

    assert result.processed == 3
    assert all(_status(db_session, i) == EventStatus.processed for i in ids)


def test_worker_run_passes_the_stop_flag_to_processing(db_session, make_event):
    from app import cli

    for i in range(4):
        make_event(offset=i)

    result = cli._run_once(2, None, should_stop=lambda: True)

    assert result.total == 0


def test_worker_run_updates_heartbeat_after_every_event_and_batch(
    db_session, make_event, monkeypatch
):
    from app import cli

    for i in range(3):
        make_event(offset=i)
    touches = []
    monkeypatch.setattr(cli, "_touch_heartbeat", lambda: touches.append(1))

    result = cli._run_once(3, None, on_batch=cli._touch_heartbeat)

    assert result.processed == 3
    assert len(touches) == 4  # 3 events + 1 batch, all in a single batch


def test_cli_processes_events(app, db_session, make_event):
    make_event()
    make_event()

    result = app.test_cli_runner().invoke(args=["process-events", "--batch-size", "1"])

    assert result.exit_code == 0, result.output
    assert "processed=2 retried=0 failed=0" in result.output
    assert _stats(db_session) == {(date(2026, 12, 25), "page_view"): 2}


def test_end_to_end_ingest_then_process(app, client, db_session, valid_event):
    assert client.post("/events", json=valid_event).status_code == 201

    result = app.test_cli_runner().invoke(args=["process-events"])

    assert "processed=1 retried=0 failed=0" in result.output
    assert _stats(db_session) == {(date(2026, 12, 25), "page_view"): 1}


def test_claims_hand_out_different_events_and_charge_one_attempt_each(db_session, make_event):
    first, second = make_event(offset=0), make_event(offset=1)

    one = event_processing._claim_next(db_session)
    two = event_processing._claim_next(db_session)

    assert one == (first, False)  # oldest first
    assert two == (second, False)  # the leased first event is not offered again
    assert event_processing._claim_next(db_session) is None
    db_session.expire_all()
    assert [db_session.get(Event, i).attempts for i in (first, second)] == [1, 1]


def test_event_of_a_live_worker_is_not_taken_even_after_its_lease_expired(db_session, make_event):
    """A live worker is protected by its row lock, so the lease can stay short."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import update

    event_id = make_event()
    db_session.execute(
        update(Event).where(Event.id == event_id).values(
            attempts=1, lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
        )
    )
    db_session.commit()
    holder = db_session.get_bind().connect()
    tx = holder.begin()
    holder.execute(select(Event.id).where(Event.id == event_id).with_for_update())
    try:
        assert event_processing._claim_next(db_session) is None
    finally:
        tx.rollback()
        holder.close()

    # once the lock is gone (the worker died) the expired lease makes the event claimable
    assert event_processing._claim_next(db_session) == (event_id, False)


def test_default_lease_is_short():
    from app.core.config import Settings

    assert Settings.model_fields["event_lease_seconds"].default <= 60


def test_worker_does_not_wait_for_an_event_another_worker_is_claiming(db_session, make_event):
    from sqlalchemy import text

    locked, other = make_event(offset=0), make_event(offset=1)
    # Fail fast instead of hanging if the worker waits for the locked row (the old behaviour).
    db_session.execute(text("SET lock_timeout = '2s'"))
    db_session.commit()
    holder = db_session.get_bind().connect()
    tx = holder.begin()
    holder.execute(select(Event.id).where(Event.id == locked).with_for_update())
    try:
        result = process_pending_events(db_session)
    finally:
        tx.rollback()
        holder.close()
        db_session.execute(text("RESET lock_timeout"))
        db_session.commit()

    assert (result.processed, result.failed) == (1, 0)
    assert _status(db_session, other) == EventStatus.processed
    # the row held by the other worker was stepped over, not touched
    assert _status(db_session, locked) == EventStatus.pending
    assert db_session.get(Event, locked).attempts == 0
