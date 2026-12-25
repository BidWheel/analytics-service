"""Event ingestion and processing.

Ingestion stores raw events as ``pending``. Processing (run by the worker command) picks up
pending events, runs the optional per-type processor, adds the event to the daily statistics
and marks it ``processed`` (or ``failed`` if anything went wrong).
"""
import logging
from dataclasses import dataclass
from datetime import date, timezone
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.models import DailyEventStat, Event, EventStatus
from app.schemas.event import EventCreate

logger = logging.getLogger(__name__)


class EventProcessor(Protocol):
    """Pluggable processor, e.g. aggregation, enrichment, validation per event type."""

    def process(self, db: Session, event: Event) -> None: ...


_processors: dict[str, EventProcessor] = {}


def register_processor(event_type: str, processor: EventProcessor) -> None:
    _processors[event_type] = processor


_CONTENT_FIELDS = ("event_type", "source", "user_id", "session_id", "payload", "occurred_at")


def ingest_event(db: Session, data: EventCreate) -> tuple[Event, bool]:
    """Store a raw event with status=pending; processing happens separately.

    Returns ``(event, created)``. Ingestion is idempotent when the client supplies ``event_id``:
    the insert is ``ON CONFLICT DO NOTHING`` on the primary key, so a retry (even a concurrent
    one) never creates a duplicate and returns the stored event with ``created=False``.
    Reusing an ``event_id`` with different content raises ``ConflictError``.
    """
    values = data.model_dump(exclude={"event_id"})
    if data.event_id is None:
        event = Event(**values)
        db.add(event)
        db.commit()
        logger.info("Event stored id=%s type=%s", event.id, event.event_type)
        return event, True

    stmt = (
        insert(Event)
        .values(id=data.event_id, **values)
        .on_conflict_do_nothing(index_elements=[Event.id])
        .returning(Event.id)
    )
    inserted = db.execute(stmt).scalar_one_or_none() is not None
    db.commit()
    event = db.get(Event, data.event_id)
    if inserted:
        logger.info("Event stored id=%s type=%s", event.id, event.event_type)
        return event, True

    if any(getattr(event, f) != values[f] for f in _CONTENT_FIELDS):
        raise ConflictError(
            f"Event {data.event_id} already exists with different content"
        )
    logger.info("Duplicate event ignored id=%s", event.id)
    return event, False


@dataclass
class ProcessingResult:
    processed: int = 0
    failed: int = 0

    @property
    def total(self) -> int:
        return self.processed + self.failed


def event_day(event: Event) -> date:
    """Calendar day (UTC) the event occurred on; used as the aggregation bucket."""
    return event.occurred_at.astimezone(timezone.utc).date()


def increment_daily_stat(db: Session, day: date, event_type: str) -> None:
    """Atomic upsert: safe with several workers running concurrently."""
    stmt = insert(DailyEventStat).values(day=day, event_type=event_type, count=1)
    stmt = stmt.on_conflict_do_update(
        index_elements=[DailyEventStat.day, DailyEventStat.event_type],
        set_={"count": DailyEventStat.count + 1},
    )
    db.execute(stmt)


def process_event(db: Session, event: Event) -> None:
    """Process a single event: custom processor (if any), then daily aggregation.

    Does not commit and does not change the event status; the caller owns the transaction.
    """
    processor = _processors.get(event.event_type)
    if processor is None:
        logger.debug("No processor registered for %s", event.event_type)
    else:
        processor.process(db, event)
    increment_daily_stat(db, event_day(event), event.event_type)


def _process_one(db: Session, event: Event) -> bool:
    """Process an event atomically (savepoint) and set its final status."""
    try:
        with db.begin_nested():
            process_event(db, event)
            event.status = EventStatus.processed
    except Exception:
        # The savepoint rolled back: neither the stats nor the status change were kept.
        logger.exception("Event processing failed id=%s type=%s", event.id, event.event_type)
        event.status = EventStatus.failed
        return False
    return True


def process_pending_events(
    db: Session, batch_size: int = 100, max_events: int | None = None
) -> ProcessingResult:
    """Process pending events, oldest first, until none are left (or ``max_events`` is hit).

    Rows are claimed with ``FOR UPDATE SKIP LOCKED`` so several workers can run in parallel
    without handling the same event twice. Every batch is committed as a unit; a failing
    event is marked ``failed`` and does not affect the others.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    result = ProcessingResult()
    while max_events is None or result.total < max_events:
        limit = batch_size if max_events is None else min(batch_size, max_events - result.total)
        events = db.scalars(
            select(Event)
            .where(Event.status == EventStatus.pending)
            .order_by(Event.received_at, Event.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).all()
        if not events:
            break
        for event in events:
            if _process_one(db, event):
                result.processed += 1
            else:
                result.failed += 1
        db.commit()
    if result.total:
        logger.info("Processed events: ok=%d failed=%d", result.processed, result.failed)
    return result
