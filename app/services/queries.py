"""Read-side queries: event listing and daily reports."""
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import DailyEventStat, Event
from app.schemas.query import DailyReportParams, EventFilters


def get_event(db: Session, event_id: uuid.UUID) -> Event | None:
    return db.get(Event, event_id)


def list_events(db: Session, filters: EventFilters) -> tuple[list[Event], int]:
    """Events matching the filters, newest (by ``occurred_at``) first, plus the total count."""
    conditions = []
    for column in ("event_type", "source", "user_id", "session_id", "status"):
        value = getattr(filters, column)
        if value is not None:
            conditions.append(getattr(Event, column) == value)
    if filters.occurred_from is not None:
        conditions.append(Event.occurred_at >= filters.occurred_from)
    if filters.occurred_to is not None:
        conditions.append(Event.occurred_at < filters.occurred_to)

    total = db.scalar(select(func.count()).select_from(Event).where(*conditions)) or 0
    items = db.scalars(
        select(Event)
        .where(*conditions)
        .order_by(Event.occurred_at.desc(), Event.id.desc())
        .limit(filters.page_size)
        .offset(filters.offset)
    ).all()
    return list(items), total


def daily_report(
    db: Session, params: DailyReportParams
) -> tuple[list[DailyEventStat], int, dict[str, int]]:
    """Rows of ``daily_event_stats`` for the period (one page), the total number of rows
    and per-event-type totals over the whole period (not just the page)."""
    conditions = []
    if params.date_from is not None:
        conditions.append(DailyEventStat.day >= params.date_from)
    if params.date_to is not None:
        conditions.append(DailyEventStat.day <= params.date_to)
    if params.event_type is not None:
        conditions.append(DailyEventStat.event_type == params.event_type)

    total_rows = db.scalar(select(func.count()).select_from(DailyEventStat).where(*conditions)) or 0
    rows = db.scalars(
        select(DailyEventStat)
        .where(*conditions)
        .order_by(DailyEventStat.day, DailyEventStat.event_type)
        .limit(params.page_size)
        .offset(params.offset)
    ).all()
    totals = db.execute(
        select(DailyEventStat.event_type, func.sum(DailyEventStat.count))
        .where(*conditions)
        .group_by(DailyEventStat.event_type)
        .order_by(DailyEventStat.event_type)
    ).all()
    return list(rows), total_rows, {event_type: int(count) for event_type, count in totals}
