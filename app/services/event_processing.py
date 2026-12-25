"""Event processing structure. Business logic is intentionally not implemented yet."""
import logging
from typing import Protocol

from sqlalchemy.orm import Session

from app.models import Event
from app.schemas.event import EventCreate

logger = logging.getLogger(__name__)


class EventProcessor(Protocol):
    """Pluggable processor, e.g. aggregation, enrichment, validation per event type."""

    def process(self, db: Session, event: Event) -> None: ...


_processors: dict[str, EventProcessor] = {}


def register_processor(event_type: str, processor: EventProcessor) -> None:
    _processors[event_type] = processor


def ingest_event(db: Session, data: EventCreate) -> Event:
    """Store a raw event with status=pending; processing happens separately."""
    event = Event(**data.model_dump())
    db.add(event)
    db.commit()
    logger.info("Event stored id=%s type=%s", event.id, event.event_type)
    return event


def process_event(db: Session, event: Event) -> None:
    processor = _processors.get(event.event_type)
    if processor is None:
        logger.debug("No processor registered for %s", event.event_type)
        return
    processor.process(db, event)
