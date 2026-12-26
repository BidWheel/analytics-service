import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import DataError, IntegrityError, OperationalError

from app.core.config import get_settings
from app.models import DailyEventStat, Event, EventStatus
from app.services import event_processing
from app.services.event_processing import (
    PermanentError,
    process_pending_events,
    requeue_failed_events,
    retry_delay,
)

BASE_DELAY = 60.0
MAX_ATTEMPTS = 3


@pytest.fixture(autouse=True)
def retry_settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "event_max_attempts", MAX_ATTEMPTS)
    monkeypatch.setattr(settings, "event_retry_base_delay_seconds", BASE_DELAY)
    monkeypatch.setattr(settings, "event_retry_max_delay_seconds", 300.0)
    monkeypatch.setattr(event_processing, "_processors", {})


class Flaky:
    """Fails the first ``failures`` calls, then succeeds."""

    def __init__(self, failures):
        self.failures = failures
        self.calls = 0

    def process(self, db, event):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("boom")


@pytest.fixture
def make_event(db_session):
    def _make(event_type="flaky", status=EventStatus.pending):
        event = Event(
            event_type=event_type,
            source="web",
            payload={},
            occurred_at=datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc),
            status=status,
        )
        db_session.add(event)
        db_session.commit()
        return event.id

    return _make


def _get(db_session, event_id):
    db_session.expire_all()
    return db_session.get(Event, event_id)


def _make_due(db_session, event_id):
    """Pretend the backoff (and any lease) has elapsed."""
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.execute(
        update(Event)
        .where(Event.id == event_id)
        .values(next_retry_at=past, lease_expires_at=past)
    )
    db_session.commit()


def _stats(db_session):
    db_session.expire_all()
    return {(r.day, r.event_type): r.count for r in db_session.scalars(select(DailyEventStat))}


def test_failed_attempt_is_recorded_and_retry_scheduled(db_session, make_event):
    event_processing.register_processor("flaky", Flaky(failures=99))
    event_id = make_event()
    before = datetime.now(timezone.utc)

    result = process_pending_events(db_session)

    assert (result.processed, result.retried, result.failed) == (0, 1, 0)
    event = _get(db_session, event_id)
    assert event.status == EventStatus.pending
    assert event.attempts == 1
    assert event.last_error == "RuntimeError: boom"
    assert event.last_attempt_at >= before
    assert event.next_retry_at >= before + timedelta(seconds=BASE_DELAY - 1)
    assert _stats(db_session) == {}


class Raises:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    def process(self, db, event):
        self.calls += 1
        raise self.exc


@pytest.mark.parametrize("exc", [
    PermanentError("invalid event"),
    DataError("stmt", {}, Exception("bad data")),
    IntegrityError("stmt", {}, Exception("violates constraint")),
])
def test_permanent_error_fails_immediately(db_session, make_event, exc):
    processor = Raises(exc)
    event_processing.register_processor("flaky", processor)
    event_id = make_event()

    result = process_pending_events(db_session)

    assert (result.processed, result.retried, result.failed) == (0, 0, 1)
    event = _get(db_session, event_id)
    assert event.status == EventStatus.failed
    assert event.attempts == 1
    assert event.next_retry_at is None
    assert event.last_error.startswith(type(exc).__name__)
    assert _stats(db_session) == {}
    assert process_pending_events(db_session).total == 0
    assert processor.calls == 1


def test_transient_error_is_still_retried(db_session, make_event):
    event_processing.register_processor(
        "flaky", Raises(OperationalError("stmt", {}, Exception("connection lost")))
    )
    event_id = make_event()

    result = process_pending_events(db_session)

    assert (result.processed, result.retried, result.failed) == (0, 1, 0)
    event = _get(db_session, event_id)
    assert event.status == EventStatus.pending
    assert event.next_retry_at is not None


def test_event_is_not_retried_before_it_is_due(db_session, make_event):
    flaky = Flaky(failures=99)
    event_processing.register_processor("flaky", flaky)
    event_id = make_event()
    process_pending_events(db_session)

    second = process_pending_events(db_session)

    assert second.total == 0
    assert flaky.calls == 1
    assert _get(db_session, event_id).attempts == 1


def test_event_succeeds_on_retry_and_clears_error(db_session, make_event):
    event_processing.register_processor("flaky", Flaky(failures=1))
    event_id = make_event()
    process_pending_events(db_session)
    _make_due(db_session, event_id)

    result = process_pending_events(db_session)

    assert (result.processed, result.retried, result.failed) == (1, 0, 0)
    event = _get(db_session, event_id)
    assert event.status == EventStatus.processed
    assert event.attempts == 2
    assert event.last_error is None
    assert event.next_retry_at is None
    assert _stats(db_session) == {(date(2026, 12, 25), "flaky"): 1}  # counted exactly once


def test_event_fails_permanently_after_max_attempts(db_session, make_event):
    flaky = Flaky(failures=99)
    event_processing.register_processor("flaky", flaky)
    event_id = make_event()

    outcomes = []
    for attempt in range(MAX_ATTEMPTS):
        if attempt:
            _make_due(db_session, event_id)
        outcomes.append(process_pending_events(db_session))

    assert [o.retried for o in outcomes] == [1] * (MAX_ATTEMPTS - 1) + [0]
    assert outcomes[-1].failed == 1
    event = _get(db_session, event_id)
    assert event.status == EventStatus.failed
    assert event.attempts == MAX_ATTEMPTS
    assert event.last_error == "RuntimeError: boom"
    assert event.next_retry_at is None
    assert _stats(db_session) == {}
    # no more automatic retries
    assert process_pending_events(db_session).total == 0
    assert flaky.calls == MAX_ATTEMPTS


def test_successful_first_attempt_counts_one_attempt(db_session, make_event):
    event_id = make_event("page_view")

    process_pending_events(db_session)

    event = _get(db_session, event_id)
    assert (event.status, event.attempts, event.last_error) == (EventStatus.processed, 1, None)


def test_retry_delay_is_exponential_and_capped():
    assert retry_delay(1) == timedelta(seconds=60)
    assert retry_delay(2) == timedelta(seconds=120)
    assert retry_delay(3) == timedelta(seconds=240)
    assert retry_delay(4) == timedelta(seconds=300)  # capped
    assert retry_delay(1000) == timedelta(seconds=300)


def test_long_error_message_is_truncated(db_session, make_event):
    class Verbose:
        def process(self, db, event):
            raise RuntimeError("x" * 10_000)

    event_processing.register_processor("flaky", Verbose())
    event_id = make_event()

    process_pending_events(db_session)

    assert len(_get(db_session, event_id).last_error) == event_processing.MAX_ERROR_LENGTH


def test_requeue_failed_events(db_session, make_event):
    failed = make_event(status=EventStatus.failed)
    pending = make_event(status=EventStatus.pending)
    done = make_event(status=EventStatus.processed)
    db_session.execute(
        update(Event).where(Event.id == failed).values(attempts=3, last_error="RuntimeError: boom")
    )
    db_session.commit()

    count = requeue_failed_events(db_session)

    assert count == 1
    event = _get(db_session, failed)
    assert (event.status, event.attempts, event.next_retry_at) == (EventStatus.pending, 0, None)
    assert event.last_error == "RuntimeError: boom"  # kept for diagnostics
    assert _get(db_session, pending).status == EventStatus.pending
    assert _get(db_session, done).status == EventStatus.processed


def test_requeue_filters(db_session, make_event):
    a = make_event("a", status=EventStatus.failed)
    b = make_event("b", status=EventStatus.failed)
    c = make_event("b", status=EventStatus.failed)

    assert requeue_failed_events(db_session, event_ids=[a]) == 1
    assert requeue_failed_events(db_session, event_type="b", limit=1) == 1
    statuses = {i: _get(db_session, i).status for i in (a, b, c)}
    assert list(statuses.values()).count(EventStatus.failed) == 1
    assert requeue_failed_events(db_session, event_ids=[uuid.uuid4()]) == 0


def test_requeued_event_is_processed_again(db_session, make_event):
    event_processing.register_processor("flaky", Flaky(failures=MAX_ATTEMPTS))
    event_id = make_event()
    for _ in range(MAX_ATTEMPTS):
        process_pending_events(db_session)
        _make_due(db_session, event_id)
    assert _get(db_session, event_id).status == EventStatus.failed

    requeue_failed_events(db_session)
    result = process_pending_events(db_session)

    assert result.processed == 1
    event = _get(db_session, event_id)
    assert (event.status, event.attempts, event.last_error) == (EventStatus.processed, 1, None)


def test_cli_retry_failed(app, db_session, make_event):
    keep = make_event("a", status=EventStatus.failed)
    other = make_event("b", status=EventStatus.failed)

    result = app.test_cli_runner().invoke(args=["retry-failed", "--event-type", "a"])

    assert result.exit_code == 0, result.output
    assert "requeued=1" in result.output
    assert _get(db_session, keep).status == EventStatus.pending
    assert _get(db_session, other).status == EventStatus.failed

    result = app.test_cli_runner().invoke(args=["retry-failed", "--event-id", str(other)])
    assert "requeued=1" in result.output


def test_cli_process_events_reports_retries(app, db_session, make_event):
    event_processing.register_processor("flaky", Flaky(failures=99))
    make_event()

    result = app.test_cli_runner().invoke(args=["process-events"])

    assert "processed=0 retried=1 failed=0" in result.output


def test_api_exposes_attempts_and_error_type(client, db_session, make_event):
    event_processing.register_processor("flaky", Flaky(failures=99))
    event_id = make_event()
    process_pending_events(db_session)

    body = client.get(f"/events/{event_id}").get_json()

    assert body["attempts"] == 1
    assert body["last_error_type"] == "RuntimeError"
    assert body["next_retry_at"]


def test_api_never_leaks_error_message(client, db_session, make_event):
    secret = "SELECT * FROM events WHERE token='s3cr3t' host=10.0.0.5"
    event_id = make_event()
    db_session.execute(
        update(Event).where(Event.id == event_id).values(last_error=f"OperationalError: {secret}")
    )
    db_session.commit()

    single = client.get(f"/events/{event_id}")
    listing = client.get("/events")

    for response in (single, listing):
        assert response.status_code == 200
        assert "s3cr3t" not in response.get_data(as_text=True)
        assert "10.0.0.5" not in response.get_data(as_text=True)
    item = listing.get_json()["items"][0]
    assert item["last_error_type"] == "OperationalError"
    assert "last_error" not in item
    # the full text is still available to operators in the database
    assert secret in _get(db_session, event_id).last_error


@pytest.mark.parametrize("stored, expected", [
    (None, None),
    ("", None),
    ("RuntimeError: boom", "RuntimeError"),
    ("sqlalchemy.exc.OperationalError: x: y", "sqlalchemy.exc.OperationalError"),
    ("just some free text with spaces: x", "Error"),
])
def test_error_type_of(stored, expected):
    from app.schemas.event import error_type_of

    assert error_type_of(stored) == expected


def test_api_retry_failed_event(client, db_session, make_event):
    event_id = make_event(status=EventStatus.failed)

    response = client.post(f"/events/{event_id}/retry")

    assert response.status_code == 200
    body = response.get_json()
    assert (body["status"], body["attempts"]) == ("pending", 0)
    assert _get(db_session, event_id).status == EventStatus.pending


def test_api_retry_rejects_non_failed_event(client, make_event):
    event_id = make_event(status=EventStatus.processed)

    response = client.post(f"/events/{event_id}/retry")

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "conflict"


def test_api_retry_pending_event_is_idempotent_noop(client, db_session, make_event):
    event_id = make_event(status=EventStatus.pending)

    response = client.post(f"/events/{event_id}/retry")

    assert response.status_code == 200
    assert response.get_json()["status"] == "pending"


def test_api_retry_twice_is_idempotent(client, make_event):
    event_id = make_event(status=EventStatus.failed)

    first = client.post(f"/events/{event_id}/retry")
    second = client.post(f"/events/{event_id}/retry")

    assert (first.status_code, second.status_code) == (200, 200)
    assert second.get_json()["status"] == "pending"


def test_api_retry_waits_for_row_lock_and_reports_true_state(app, client, db_session, make_event):
    """A concurrent holder of the row must not make a failed event look "not failed"."""
    import threading

    from app.db.session import SessionLocal

    event_id = make_event(status=EventStatus.failed)
    holder = db_session.get_bind().connect()
    tx = holder.begin()
    holder.execute(select(Event.id).where(Event.id == event_id).with_for_update())
    responses = []

    def call():
        threaded_client = app.test_client()
        threaded_client.environ_base["HTTP_X_API_KEY"] = client.environ_base["HTTP_X_API_KEY"]
        responses.append(threaded_client.post(f"/events/{event_id}/retry"))
        SessionLocal.remove()

    thread = threading.Thread(target=call)
    thread.start()
    thread.join(timeout=0.5)
    assert thread.is_alive()  # blocked on the lock instead of answering 409
    tx.rollback()
    holder.close()
    thread.join(timeout=10)

    assert responses[0].status_code == 200
    assert _get(db_session, event_id).status == EventStatus.pending


def test_api_retry_unknown_event_is_404(client):
    response = client.post(f"/events/{uuid.uuid4()}/retry")

    assert response.status_code == 404


def test_api_retry_requires_api_key(anon_client, make_event):
    event_id = make_event(status=EventStatus.failed)

    assert anon_client.post(f"/events/{event_id}/retry").status_code == 401


@pytest.fixture
def broken_stats(monkeypatch):
    """The daily statistics write of every batch fails (e.g. a persistent database problem)."""
    calls = []

    def boom(db, counts):
        calls.append(dict(counts))
        raise OperationalError("stmt", {}, Exception("stats table unavailable"))

    monkeypatch.setattr(event_processing, "flush_daily_stats", boom)
    return calls


def test_stats_write_failure_rolls_back_batch_and_charges_an_attempt(
    db_session, make_event, broken_stats, caplog
):
    ids = [make_event(), make_event()]

    result = process_pending_events(db_session)

    assert (result.processed, result.retried, result.failed) == (0, 2, 0)
    assert len(broken_stats) == 1  # not retried in a tight loop: the events are backing off
    for event_id in ids:
        event = _get(db_session, event_id)
        assert event.status == EventStatus.pending
        assert event.attempts == 1
        assert event.last_error.startswith("OperationalError")
        assert event.next_retry_at is not None
    assert _stats(db_session) == {}
    assert "Batch rolled back (2 events, failure #1 in this run)" in caplog.text


def test_persistent_stats_failure_ends_in_failed_after_max_attempts(
    db_session, make_event, broken_stats
):
    event_id = make_event()

    for attempt in range(1, MAX_ATTEMPTS + 1):
        if attempt > 1:
            _make_due(db_session, event_id)
        process_pending_events(db_session)
        assert _get(db_session, event_id).attempts == attempt

    event = _get(db_session, event_id)
    assert event.status == EventStatus.failed
    assert event.next_retry_at is None
    assert process_pending_events(db_session).total == 0
    assert len(broken_stats) == MAX_ATTEMPTS  # bounded, not an endless loop


class WorkerKilled(BaseException):
    """Simulates the process dying mid-event (e.g. the watchdog's os._exit): nothing is caught."""


class Hangs:
    def __init__(self):
        self.calls = 0

    def process(self, db, event):
        self.calls += 1
        raise WorkerKilled


def _crash_run(db_session):
    """Run the worker until it "dies" inside the processor; the open transaction is lost."""
    with pytest.raises(WorkerKilled):
        process_pending_events(db_session)
    db_session.rollback()


def test_attempt_is_committed_before_the_processor_runs(db_session, make_event):
    seen = {}

    class Spy:
        def process(self, db, event):
            with db_session.get_bind().connect() as other:  # a different connection
                seen["row"] = other.execute(
                    select(Event.attempts, Event.lease_expires_at).where(Event.id == event.id)
                ).one()

    event_processing.register_processor("flaky", Spy())
    event_id = make_event()
    before = datetime.now(timezone.utc)

    process_pending_events(db_session)

    attempts, lease = seen["row"]
    assert attempts == 1  # already durable while the processor is still running
    assert lease >= before + timedelta(seconds=get_settings().event_lease_seconds - 1)
    event = _get(db_session, event_id)
    assert (event.status, event.attempts, event.next_retry_at, event.lease_expires_at) == (
        EventStatus.processed, 1, None, None
    )


def test_poison_event_that_kills_the_worker_ends_up_failed(db_session, make_event):
    hangs = Hangs()
    event_processing.register_processor("flaky", hangs)
    event_id = make_event()
    healthy = make_event("page_view")

    for attempt in range(1, MAX_ATTEMPTS + 1):
        if attempt > 1:
            _make_due(db_session, event_id)  # the lease has expired
        _crash_run(db_session)
        event = _get(db_session, event_id)
        assert (event.status, event.attempts) == (EventStatus.pending, attempt)  # not lost
        assert event.lease_expires_at > datetime.now(timezone.utc)  # leased, not first in line
        assert event.next_retry_at is None  # a lease is not a scheduled retry

    _make_due(db_session, event_id)
    result = process_pending_events(db_session)

    event = _get(db_session, event_id)
    assert event.status == EventStatus.failed
    assert event.attempts == MAX_ATTEMPTS
    assert event.last_error.startswith("WorkerLost")
    assert event.next_retry_at is None and event.lease_expires_at is None
    assert (result.processed, result.failed) == (1, 1)
    assert hangs.calls == MAX_ATTEMPTS  # the processor is not run again for the lost event
    # the healthy neighbour was never charged for the crashes
    neighbour = _get(db_session, healthy)
    assert (neighbour.status, neighbour.attempts) == (EventStatus.processed, 1)


def test_leased_event_does_not_block_the_queue(db_session, make_event):
    event_processing.register_processor("flaky", Hangs())
    poison = make_event()
    other = make_event("page_view")

    _crash_run(db_session)
    result = process_pending_events(db_session)  # the worker restarts

    assert result.processed == 1
    assert _get(db_session, other).status == EventStatus.processed
    assert _get(db_session, poison).status == EventStatus.pending  # waits for its lease


def test_events_claimed_by_another_worker_are_skipped(db_session, make_event):
    processor = Flaky(failures=0)
    event_processing.register_processor("flaky", processor)
    event_id = make_event()
    db_session.execute(
        update(Event).where(Event.id == event_id).values(
            attempts=1, lease_expires_at=datetime.now(timezone.utc) + timedelta(seconds=300)
        )
    )
    db_session.commit()

    result = process_pending_events(db_session)

    assert result.total == 0
    assert processor.calls == 0


def test_retry_wait_and_lease_are_separate_fields(db_session, make_event):
    """A retry waits in next_retry_at; a claimed event holds a lease, never both."""
    seen = {}

    class Spy:
        def process(self, db, event):
            with db_session.get_bind().connect() as other:
                seen[event.attempts] = other.execute(
                    select(Event.next_retry_at, Event.lease_expires_at).where(Event.id == event.id)
                ).one()
            if event.attempts == 1:
                raise RuntimeError("boom")

    event_processing.register_processor("flaky", Spy())
    event_id = make_event()

    process_pending_events(db_session)  # attempt 1 fails
    waiting = _get(db_session, event_id)
    assert waiting.next_retry_at is not None and waiting.lease_expires_at is None

    _make_due(db_session, event_id)
    process_pending_events(db_session)  # attempt 2 succeeds

    assert seen[1][0] is None and seen[1][1] is not None  # claimed: lease only
    assert seen[2][0] is None and seen[2][1] is not None  # the retry started: lease only
    done = _get(db_session, event_id)
    assert (done.status, done.next_retry_at, done.lease_expires_at) == (
        EventStatus.processed, None, None
    )


def test_retry_wait_blocks_claiming_but_lease_expiry_alone_does_not(db_session, make_event):
    processor = Flaky(failures=0)
    event_processing.register_processor("flaky", processor)
    event_id = make_event()
    future = datetime.now(timezone.utc) + timedelta(seconds=300)
    db_session.execute(
        update(Event).where(Event.id == event_id).values(attempts=1, next_retry_at=future)
    )
    db_session.commit()
    assert process_pending_events(db_session).total == 0  # still waiting for its retry

    db_session.execute(
        update(Event).where(Event.id == event_id).values(next_retry_at=None)
    )
    db_session.commit()
    assert process_pending_events(db_session).processed == 1


@pytest.mark.parametrize("error", [
    IntegrityError("stmt", {}, Exception("stats constraint")),
    DataError("stmt", {}, Exception("stats count overflow")),
])
def test_batch_level_permanent_error_does_not_fail_healthy_events(
    db_session, make_event, monkeypatch, error
):
    """IntegrityError/DataError from the batch write says nothing about the events themselves."""
    ids = [make_event(), make_event(), make_event()]

    def boom(db, counts):
        raise error

    monkeypatch.setattr(event_processing, "flush_daily_stats", boom)

    result = process_pending_events(db_session)

    assert (result.processed, result.retried, result.failed) == (0, 3, 0)
    for event_id in ids:
        event = _get(db_session, event_id)
        assert event.status == EventStatus.pending
        assert event.attempts == 1
        assert event.next_retry_at is not None
        assert event.last_error.startswith(type(error).__name__)
