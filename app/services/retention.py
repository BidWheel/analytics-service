"""Retention: delete old events in small batches.

Age is measured from ``received_at`` (when the service stored the event), not ``occurred_at``: a
late-arriving event with an old ``occurred_at`` must not vanish the moment it is stored, and the
retention window then also bounds how long an ``event_id`` stays deduplicated.

- ``pending`` events are never deleted (they have not been counted yet).
- ``failed`` events are kept unless explicitly included: they need attention first.
- ``daily_event_stats`` is untouched: it is the compact long-term aggregate, so deleting raw
  events does not change the reports.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models import Event, EventStatus

logger = logging.getLogger(__name__)


def purge_events(
    db: Session,
    older_than_days: int,
    batch_size: int = 1000,
    include_failed: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
) -> int:
    """Delete (or, with ``dry_run``, only count) events received more than ``older_than_days``
    ago. Each batch is its own committed transaction, so the purge never holds long locks or
    bloats a single transaction, and an interrupted run keeps what it already deleted.
    Rows locked by someone else are skipped and caught by the next run.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=older_than_days)
    statuses = [EventStatus.processed] + ([EventStatus.failed] if include_failed else [])
    due = (Event.received_at < cutoff, Event.status.in_(statuses))

    if dry_run:
        return db.scalar(select(func.count()).select_from(Event).where(*due)) or 0

    total = 0
    while True:
        ids = (
            select(Event.id)
            .where(*due)
            .order_by(Event.received_at)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        deleted = db.execute(
            delete(Event).where(Event.id.in_(ids)).execution_options(synchronize_session=False)
        ).rowcount
        db.commit()
        total += deleted
        if deleted:
            logger.info("Purged %d events (total %d), received before %s", deleted, total, cutoff)
        if deleted < batch_size:
            return total
