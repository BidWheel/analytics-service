"""Event ingestion and processing.

Ingestion stores raw events as ``pending``. Processing (run by the worker command) picks up
pending events, runs the optional per-type processor, adds the event to the daily statistics
and marks it ``processed``.

A failed attempt is recorded (``attempts``, ``last_error``, ``last_attempt_at``) and the event
stays ``pending`` with ``next_retry_at`` set (exponential backoff). When ``EVENT_MAX_ATTEMPTS``
attempts are used up the event becomes ``failed`` and is not retried automatically; it can be
re-queued with ``requeue_failed_events``.

The attempt is counted *before* the processor runs: right before each event the worker claims it
in its own committed transaction (``attempts += 1`` and a lease in ``lease_expires_at``). If the
worker is then killed or hangs (e.g. by the watchdog) on that event, the rolled-back batch
transaction cannot lose the attempt, so such a "poison" event is retried only after the lease and
ends up ``failed`` after ``EVENT_MAX_ATTEMPTS`` instead of looping forever.

Claims are cheap: they commit with ``synchronous_commit = off`` (a claim survives the death of a
worker, only a Postgres crash can lose it), and fresh events (never attempted) are claimed in
small groups with one statement. Events with an earlier unfinished attempt are always claimed one
by one, so the event that actually hangs a worker can still be isolated.

Errors that cannot succeed on a retry (``PermanentError`` raised by a processor, or a database
``DataError``/``IntegrityError``) skip the backoff: the event becomes ``failed`` right away.
"""
import json
import logging
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Protocol
from uuid import UUID

from sqlalchemy import and_, case, func, null, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session, aliased

from app.core.config import get_settings
from app.core.errors import ConflictError
from app.models import DailyEventStat, Event, EventStatus
from app.schemas.event import EventCreate

logger = logging.getLogger(__name__)


class PermanentError(Exception):
    """Raised by a processor when retrying is pointless (e.g. the event is invalid).

    The event is marked ``failed`` immediately instead of using up all its attempts.
    """


# Deterministic failures: the same event would fail the same way on every retry.
PERMANENT_ERRORS: tuple[type[BaseException], ...] = (PermanentError, DataError, IntegrityError)


class ProcessorSession:
    """The session handed to processors: the worker's session without transaction control.

    A processor runs inside the worker's batch transaction, and that transaction holds the row
    lock (``FOR UPDATE``) that keeps other workers away from the event. A ``commit()`` (or a
    ``rollback()``/``close()``) in the processor would release that lock and break the
    all-or-nothing handling of the batch, so these calls raise ``PermanentError``: calling them is
    a bug in the processor that a retry cannot fix. Everything else (``execute``, ``add``,
    ``flush``, ``begin_nested``, ``get``, ...) is passed through to the real session.
    """

    _FORBIDDEN = ("commit", "rollback", "close", "begin", "reset", "invalidate", "expunge_all")

    def __init__(self, session: Session):
        object.__setattr__(self, "_session", session)

    def __getattr__(self, name: str):
        if name in self._FORBIDDEN:
            def forbidden(*args, **kwargs):
                raise PermanentError(
                    f"Session.{name}() is not allowed in an event processor: the worker owns "
                    "the transaction (use db.flush() or db.begin_nested() instead)"
                )
            return forbidden
        return getattr(self._session, name)

    def __setattr__(self, name: str, value) -> None:
        setattr(self._session, name, value)


class EventProcessor(Protocol):
    """Pluggable processor, e.g. aggregation, enrichment, validation per event type.

    ``db`` is a ``ProcessorSession``: it must not commit, roll back or close the session.
    """

    def process(self, db: Session, event: Event) -> None: ...


_processors: dict[str, EventProcessor] = {}


def register_processor(event_type: str, processor: EventProcessor) -> None:
    _processors[event_type] = processor


_CONTENT_FIELDS = ("event_type", "source", "user_id", "session_id", "payload", "occurred_at")

# Fixed namespace for ids derived from the event content (never change it: it would break
# deduplication of events that were already stored).
_CONTENT_ID_NAMESPACE = uuid.UUID("6f1c1e0a-5a3b-4c55-9d0e-3a1f6d2b7c41")


def content_event_id(values: dict) -> UUID:
    """Deterministic id of an event without a client ``event_id``.

    Identical content (type, source, user, session, payload and the instant it occurred) always
    maps to the same id, so a blind client retry is deduplicated even without an idempotency key.
    The timestamp is normalised to UTC, so the same instant in another offset is the same event.
    """
    canonical = json.dumps(
        [
            values["event_type"],
            values["source"],
            values["user_id"],
            values["session_id"],
            values["payload"],
            values["occurred_at"].astimezone(timezone.utc).isoformat(),
        ],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return uuid.uuid5(_CONTENT_ID_NAMESPACE, canonical)


def ingest_event(db: Session, data: EventCreate) -> tuple[Event, bool]:
    """Store a raw event with status=pending; processing happens separately.

    Returns ``(event, created)``. Ingestion is always idempotent: the id is the client's
    ``event_id`` or, when it is absent, a deterministic id derived from the event content
    (``content_event_id``). The insert is ``ON CONFLICT DO NOTHING`` on the primary key, so a
    retry (even a concurrent one) never creates a duplicate and returns the stored event with
    ``created=False``. Reusing an ``event_id`` with different content raises ``ConflictError``.
    """
    values = data.model_dump(exclude={"event_id"})
    if data.event_id is not None:
        event_id = data.event_id
    elif get_settings().dedup_by_content:
        event_id = content_event_id(values)
    else:
        event_id = uuid.uuid4()

    stmt = (
        insert(Event)
        .values(id=event_id, **values)
        .on_conflict_do_nothing(index_elements=[Event.id])
        .returning(Event.id)
    )
    inserted = db.execute(stmt).scalar_one_or_none() is not None
    db.commit()
    event = db.get(Event, event_id)
    if inserted:
        logger.info("Event stored id=%s type=%s", event.id, event.event_type)
        return event, True

    if any(getattr(event, f) != values[f] for f in _CONTENT_FIELDS):
        raise ConflictError(
            f"Event {event_id} already exists with different content"
        )
    logger.info(
        "Duplicate event ignored id=%s mode=%s",
        event.id,
        "event_id" if data.event_id is not None else "content",
    )
    return event, False


MAX_ERROR_LENGTH = 2000


@dataclass
class ProcessingResult:
    processed: int = 0
    retried: int = 0  # attempt failed, a retry is scheduled
    failed: int = 0  # attempt failed and the attempts are exhausted

    @property
    def total(self) -> int:
        return self.processed + self.retried + self.failed


def retry_delay(attempts: int) -> timedelta:
    """Backoff before the next attempt, given how many attempts were already made."""
    settings = get_settings()
    exponent = min(max(attempts - 1, 0), 30)
    seconds = settings.event_retry_base_delay_seconds * (2 ** exponent)
    return timedelta(seconds=min(seconds, settings.event_retry_max_delay_seconds))


def _format_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:MAX_ERROR_LENGTH]


def event_day(event: Event) -> date:
    """Calendar day (UTC) the event occurred on; used as the aggregation bucket."""
    return event.occurred_at.astimezone(timezone.utc).date()


def increment_daily_stat(db: Session, day: date, event_type: str, amount: int = 1) -> None:
    """Atomic upsert: safe with several workers running concurrently."""
    stmt = insert(DailyEventStat).values(day=day, event_type=event_type, count=amount)
    stmt = stmt.on_conflict_do_update(
        index_elements=[DailyEventStat.day, DailyEventStat.event_type],
        set_={"count": DailyEventStat.count + amount},
    )
    db.execute(stmt)


def flush_daily_stats(db: Session, counts: dict[tuple[date, str], int]) -> None:
    """Apply aggregated increments: one upsert per ``(day, event_type)`` key.

    Keys are written in sorted order. Every worker takes the row locks in the same order, so
    concurrent batches wait for each other instead of deadlocking, and a batch touches each
    row once however many of its events fall into that bucket.
    """
    for (day, event_type), amount in sorted(counts.items()):
        increment_daily_stat(db, day, event_type, amount)


def process_event(db: Session, event: Event) -> None:
    """Run the custom processor for the event (if any).

    Does not commit, does not change the event status and does not touch the daily statistics:
    the worker aggregates those per batch (see ``flush_daily_stats``). The caller owns the
    transaction: the processor gets a ``ProcessorSession`` whose ``commit``/``rollback``/``close``
    raise ``PermanentError``.
    """
    processor = _processors.get(event.event_type)
    if processor is None:
        logger.debug("No processor registered for %s", event.event_type)
    else:
        processor.process(ProcessorSession(db), event)


def _process_one(db: Session, event: Event) -> str:
    """Process an event atomically (savepoint) and record the outcome.

    Returns ``"processed"``, ``"retried"`` (retry scheduled) or ``"failed"`` (gave up). The
    caller adds a ``"processed"`` event to the daily statistics.
    """
    now = datetime.now(timezone.utc)
    try:
        with db.begin_nested():
            process_event(db, event)
            event.status = EventStatus.processed
            event.last_attempt_at = now
            event.next_retry_at = None
            event.lease_expires_at = None
            event.last_error = None
    except Exception as exc:
        # The savepoint rolled back: neither the stats nor the status change were kept.
        logger.exception("Event processing failed id=%s type=%s", event.id, event.event_type)
        return _record_failure(event, exc, now)
    return "processed"


def _record_failure(
    event: Event, exc: BaseException, now: datetime, batch_error: bool = False
) -> str:
    """Account for a failed attempt: either schedule a retry or give up.

    The attempt itself was already counted when the event was claimed (``_claim_next``).
    An error of the whole batch (``batch_error=True``) says nothing about this particular event,
    so it is never treated as permanent: the event is retried until attempts are exhausted.

    Returns ``"retried"`` or ``"failed"``.
    """
    event.last_attempt_at = now
    event.last_error = _format_error(exc)
    event.lease_expires_at = None  # the attempt is over, the worker no longer holds the event
    permanent = not batch_error and isinstance(exc, PERMANENT_ERRORS)
    if permanent or event.attempts >= get_settings().event_max_attempts:
        event.status = EventStatus.failed
        event.next_retry_at = None
        logger.error(
            "Event failed (%s) after %d attempt(s) id=%s",
            "permanent error" if permanent else "attempts exhausted", event.attempts, event.id,
        )
        return "failed"
    event.next_retry_at = now + retry_delay(event.attempts)
    logger.warning(
        "Event retry scheduled id=%s attempt=%d at=%s",
        event.id, event.attempts, event.next_retry_at.isoformat(),
    )
    return "retried"


def _record_batch_failure(
    db: Session, event_ids: list[UUID], exc: BaseException
) -> ProcessingResult:
    """Account for a batch whose transaction (stats write or commit) failed and was rolled back.

    Without this the events would stay ``pending`` with no attempt counted and be picked up
    again at once, forever. Here every event of the batch is charged one attempt in a new
    transaction, so it is retried with backoff and finally marked ``failed``. The error is never
    classified as permanent (even ``IntegrityError``/``DataError``): it comes from the batch
    write, not from the events. Rows that another worker holds are skipped.
    """
    now = datetime.now(timezone.utc)
    events = db.scalars(
        select(Event)
        .where(Event.id.in_(event_ids), Event.status == EventStatus.pending)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).all()
    result = ProcessingResult()
    for event in events:
        outcome = _record_failure(event, exc, now, batch_error=True)
        setattr(result, outcome, getattr(result, outcome) + 1)
    db.commit()
    return result


def _due(model) -> object:
    """Neither waiting for a retry (next_retry_at) nor leased by a worker (lease_expires_at)."""
    return and_(
        or_(model.next_retry_at.is_(None), model.next_retry_at <= func.now()),
        or_(model.lease_expires_at.is_(None), model.lease_expires_at <= func.now()),
    )


def _pick_next_query():
    """The queue head: the oldest due ``pending`` event that no other transaction is locking.

    ``FOR UPDATE SKIP LOCKED`` makes a worker step over rows another worker is claiming at this
    very moment instead of waiting for them. Served by the partial index
    ``ix_events_pending_queue``.
    """
    e = aliased(Event)
    return (
        select(e.id)
        .where(e.status == EventStatus.pending, _due(e))
        .order_by(e.received_at, e.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )


@contextmanager
def _claim_transaction(db: Session) -> Iterator[Connection]:
    """A short transaction on its own connection, committed independently of the batch.

    With ``EVENT_CLAIM_ASYNC_COMMIT`` (default) the commit does not wait for the WAL flush.
    """
    with db.get_bind().begin() as conn:
        if get_settings().event_claim_async_commit:
            conn.exec_driver_sql("SET LOCAL synchronous_commit = off")
        yield conn


def _claim_next(db: Session) -> tuple[UUID, bool] | None:
    """Atomically take the next event off the queue; ``None`` if nothing is available.

    One statement picks the queue head with ``SKIP LOCKED`` and updates it, so concurrent
    workers never see the same candidate list and never wait for each other: each one gets a
    different event. It runs in its own short transaction (a separate connection), so the claim is
    committed even if the worker is killed or hangs afterwards: ``attempts += 1`` plus a lease
    (``lease_expires_at = now + lease``) that keeps other workers away. ``next_retry_at`` is
    cleared: it only ever means "a retry is scheduled". Only the event that is about to run is
    charged: its batch neighbours are untouched.

    An event whose attempts are already used up (its last attempt never finished: the worker was
    lost) is not run again: it is failed with a ``WorkerLost`` error in the same statement.

    Returns ``(event_id, abandoned)``.
    """
    settings = get_settings()
    now = datetime.now(timezone.utc)
    lost = Event.attempts >= settings.event_max_attempts
    stmt = (
        update(Event)
        .where(Event.id == _pick_next_query().scalar_subquery())
        .values(
            status=case(
                (lost, EventStatus.failed.value), else_=EventStatus.pending.value
            ).cast(Event.status.type),
            attempts=case((lost, Event.attempts), else_=Event.attempts + 1),
            last_attempt_at=case((lost, Event.last_attempt_at), else_=now),
            # The retry (if any) starts now, so no retry time is pending any more.
            next_retry_at=null(),
            lease_expires_at=case(
                (lost, null()), else_=now + timedelta(seconds=settings.event_lease_seconds)
            ),
            last_error=case(
                (
                    lost,
                    func.concat(
                        "WorkerLost: attempt ", Event.attempts, " never finished "
                        "(the worker died or hung while processing this event)",
                    ),
                ),
                else_=Event.last_error,
            ),
        )
        .returning(Event.id, Event.status)
        .execution_options(synchronize_session=False)
    )
    with _claim_transaction(db) as conn:
        row = conn.execute(stmt).first()
    if row is None:
        return None
    abandoned = row.status == EventStatus.failed
    if abandoned:
        logger.error("Event abandoned after unfinished attempt(s) id=%s", row.id)
    return row.id, abandoned


def _claim_fresh(db: Session, size: int) -> list[UUID]:
    """Atomically claim up to ``size`` fresh events (``attempts = 0``) with one statement.

    The whole group is charged its first attempt and leased together, in one short committed
    transaction: one round trip and one commit instead of ``size``. Only events that were never
    attempted are taken, so an event that already has an unfinished attempt (possibly the one that
    hangs the worker) is never grouped with others; those go through ``_claim_next``. If the
    worker dies, the group's events are retried one by one after the lease.

    Returns the ids, oldest first (empty if no fresh event is available).
    """
    settings = get_settings()
    now = datetime.now(timezone.utc)
    e = aliased(Event)
    # A CTE with FOR UPDATE is never inlined, so the rows are picked (and skipped) exactly once.
    picked = (
        select(e.id)
        .where(e.status == EventStatus.pending, e.attempts == 0, _due(e))
        .order_by(e.received_at, e.id)
        .limit(size)
        .with_for_update(skip_locked=True)
        .cte("picked")
    )
    stmt = (
        update(Event)
        .where(
            Event.id.in_(select(picked.c.id)),
            Event.status == EventStatus.pending,
            Event.attempts == 0,
        )
        .values(
            attempts=1,
            last_attempt_at=now,
            next_retry_at=null(),
            lease_expires_at=now + timedelta(seconds=settings.event_lease_seconds),
        )
        .returning(Event.id, Event.received_at)
        .execution_options(synchronize_session=False)
    )
    with _claim_transaction(db) as conn:
        rows = conn.execute(stmt).all()
    rows.sort(key=lambda r: (r.received_at, r.id))
    return [r.id for r in rows]


def _load_claimed(db: Session, event_ids: list[UUID]) -> list[Event]:
    """Load claimed events (fresh, committed values) and lock them for the batch transaction.

    The row locks are what protects a live worker's events from other workers (see the lease).
    """
    return list(
        db.scalars(
            select(Event)
            .where(Event.id.in_(event_ids))
            .order_by(Event.received_at, Event.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )


def _claim_some(
    db: Session, room: int, bulk: bool, claim_size: int
) -> tuple[list[Event], int, bool, bool]:
    """Claim more events for the current batch.

    Hybrid strategy. Claims start one by one (``_claim_next``, strict queue order), which also
    takes care of retries, expired leases and lost events. Once the queue head turns out to be a
    fresh event, the following fresh events are claimed in groups (``_claim_fresh``). When no fresh
    event is left it falls back to single claims, so due retries are never starved.

    Returns ``(events, abandoned, bulk, exhausted)``: the loaded and locked events, how many events
    were failed as ``WorkerLost`` by the claim, whether to keep claiming in groups, and whether the
    queue has nothing more to offer.
    """
    if bulk:
        ids = _claim_fresh(db, min(claim_size, room))
        if ids:
            return _load_claimed(db, ids), 0, True, False
    claimed = _claim_next(db)
    if claimed is None:
        return [], 0, False, True
    event_id, abandoned = claimed
    if abandoned:
        return [], 1, False, False
    events = _load_claimed(db, [event_id])
    return events, 0, claim_size > 1 and events[0].attempts == 1, False


def _release_unstarted(events: list[Event]) -> None:
    """Give back claimed events that were not started (graceful stop): as if never claimed.

    Only fresh events are ever claimed ahead of time, so this restores them to ``attempts = 0``.
    """
    for event in events:
        event.attempts = 0
        event.last_attempt_at = None
        event.next_retry_at = None
        event.lease_expires_at = None


def _notify(callback: Callable[[], None] | None, name: str) -> None:
    if callback is None:
        return
    try:
        callback()
    except Exception:
        logger.warning("%s callback failed", name, exc_info=True)


def _stop_requested(should_stop: Callable[[], bool] | None) -> bool:
    if should_stop is None:
        return False
    try:
        return bool(should_stop())
    except Exception:
        logger.warning("should_stop callback failed", exc_info=True)
        return False


def process_pending_events(
    db: Session,
    batch_size: int = 100,
    max_events: int | None = None,
    on_batch: Callable[[], None] | None = None,
    on_event: Callable[[], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    claim_batch_size: int | None = None,
) -> ProcessingResult:
    """Process pending events, oldest first, until none are left (or ``max_events`` is hit).

    Events are claimed right before they run (see ``_claim_some``): atomic, immediately committed
    ``UPDATE``s pick events with ``SKIP LOCKED``, count the attempt and lease the event. Several
    workers can run in parallel without handling the same event twice and without waiting for
    each other. Hybrid claiming keeps it cheap: fresh events are claimed in groups of
    ``claim_batch_size`` (default ``EVENT_CLAIM_BATCH_SIZE``, 1 = one by one), events with an
    earlier unfinished attempt one by one, so an event whose processor hangs or kills the worker
    is isolated after at most one crash of a group, and then uses up attempts on its own.
    Every batch is committed as a unit; a failing event does not affect the others. Events
    waiting for a retry (``next_retry_at``) or leased (``lease_expires_at``) are skipped until due.

    The daily statistics of a batch are aggregated in memory and written once per
    ``(day, event_type)`` in sorted order, which avoids lock waits and deadlocks between
    concurrent workers. If writing a batch fails, it is rolled back as a whole and each of its
    events is charged one attempt (see ``_record_batch_failure``), so such failures are
    bounded by ``EVENT_MAX_ATTEMPTS`` and backoff like any other.

    ``on_batch`` is called after every batch (successful or not), so a caller can report progress
    (e.g. a worker heartbeat) during a long run. ``on_event`` is called after every single event,
    so progress is visible even inside one slow batch (e.g. a slow custom processor). Errors of
    both callbacks are logged and never interrupt the processing.

    ``should_stop`` is polled before every batch and before every event (a graceful shutdown,
    e.g. on SIGTERM). When it returns true the event being processed is finished, the work done
    so far in the current batch is committed, and the run ends; events not started yet stay
    untouched (``pending`` and not charged an attempt). If it raises, it counts as "do not stop".
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    if claim_batch_size is None:
        claim_batch_size = get_settings().event_claim_batch_size
    claim_size = max(1, claim_batch_size)
    result = ProcessingResult()
    batch_failures = 0
    while max_events is None or result.total < max_events:
        if _stop_requested(should_stop):
            break
        limit = batch_size if max_events is None else min(batch_size, max_events - result.total)
        event_ids: list[UUID] = []  # events claimed (charged an attempt) in this batch
        counts: dict[tuple[date, str], int] = {}
        batch = ProcessingResult()
        stopping = False
        exhausted = False
        released = False
        claimed_total = 0
        waiting: deque[Event] = deque()  # claimed and locked, not started yet
        bulk = False
        try:
            while True:
                if _stop_requested(should_stop):
                    stopping = True
                    break
                if not waiting:
                    if claimed_total >= limit:
                        break
                    events, abandoned, bulk, exhausted = _claim_some(
                        db, limit - claimed_total, bulk, claim_size
                    )
                    claimed_total += len(events) + abandoned
                    # An abandoned event (its last attempt never finished: the worker was lost)
                    # was already failed by its claim and is not run again.
                    batch.failed += abandoned
                    waiting.extend(events)
                    event_ids.extend(ev.id for ev in events)
                    if exhausted:
                        break  # nothing left that other workers are not holding
                    if not events:
                        continue
                event = waiting.popleft()
                outcome = _process_one(db, event)
                _notify(on_event, "on_event")
                setattr(batch, outcome, getattr(batch, outcome) + 1)
                if outcome == "processed":
                    key = (event_day(event), event.event_type)
                    counts[key] = counts.get(key, 0) + 1
            if waiting:
                # Stopping: events claimed ahead but not started go back untouched.
                _release_unstarted(list(waiting))
                released = True
            if event_ids or released:  # abandoned events were committed by their own claim
                flush_daily_stats(db, counts)
                db.commit()
        except Exception as exc:
            # Statuses and stats are committed together or not at all. The whole batch is rolled
            # back, so charge each of its events an attempt; otherwise a persistent failure here
            # would be retried forever without any accounting.
            db.rollback()
            batch_failures += 1
            logger.exception(
                "Batch rolled back (%d events, failure #%d in this run)",
                len(event_ids), batch_failures,
            )
            batch = _record_batch_failure(db, event_ids, exc)
        result.processed += batch.processed
        result.retried += batch.retried
        result.failed += batch.failed
        if event_ids or batch.total:  # an empty pass (queue drained) is not a batch
            _notify(on_batch, "on_batch")
        if stopping or exhausted:
            break
    if result.total:
        logger.info(
            "Processed events: ok=%d retry_scheduled=%d failed=%d",
            result.processed, result.retried, result.failed,
        )
    return result


def requeue_failed_event(db: Session, event_id: UUID) -> tuple[Event | None, bool]:
    """Re-queue one event and report its true state: ``(event, requeued)``.

    Unlike ``requeue_failed_events`` this waits for the row lock instead of skipping it, so a
    concurrent worker or another retry request cannot make a ``failed`` event look "not failed".
    The status is read after the lock is acquired (``populate_existing``), so it is current.
    ``event`` is ``None`` when it does not exist; ``requeued`` is ``False`` when the event was
    not ``failed`` (the caller decides how to treat ``pending``/``processed``).
    """
    event = db.scalars(
        select(Event)
        .where(Event.id == event_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    if event is None:
        db.rollback()
        return None, False
    if event.status != EventStatus.failed:
        db.rollback()  # release the lock
        return event, False
    event.status = EventStatus.pending
    event.attempts = 0
    event.next_retry_at = None
    event.lease_expires_at = None
    db.commit()
    logger.info("Re-queued failed event id=%s", event_id)
    return event, True


def requeue_failed_events(
    db: Session,
    event_ids: list[UUID] | None = None,
    event_type: str | None = None,
    limit: int | None = None,
) -> int:
    """Put ``failed`` events back to ``pending`` with a fresh attempt budget.

    ``last_error`` is kept for diagnostics until the next attempt overwrites it. Returns the
    number of re-queued events.
    """
    stmt = (
        select(Event)
        .where(Event.status == EventStatus.failed)
        .order_by(Event.received_at, Event.id)
        .with_for_update(skip_locked=True)
    )
    if event_ids is not None:
        stmt = stmt.where(Event.id.in_(event_ids))
    if event_type is not None:
        stmt = stmt.where(Event.event_type == event_type)
    if limit is not None:
        stmt = stmt.limit(limit)
    events = db.scalars(stmt).all()
    for event in events:
        event.status = EventStatus.pending
        event.attempts = 0
        event.next_retry_at = None
        event.lease_expires_at = None
    db.commit()
    if events:
        logger.info("Re-queued %d failed events", len(events))
    return len(events)
