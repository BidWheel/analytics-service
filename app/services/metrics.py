"""Operational metrics computed from the database at scrape time.

The numbers come from the ``events`` table itself, so they are correct whichever process
(gunicorn worker, event worker) updated it and need no shared in-process state.

Only ``pending`` and ``failed`` events are counted: ``pending`` is served by the partial index
``ix_events_pending_queue`` and ``failed`` by ``ix_events_status``, while a count of all
``processed`` events would scan the ever-growing table on every scrape.
"""
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# "Due": neither waiting for a retry nor leased by a worker (same rule as the worker queue).
_DUE_SQL = (
    "(lease_expires_at IS NULL OR lease_expires_at <= now())"
    " AND (next_retry_at IS NULL OR next_retry_at <= now())"
)

_PENDING_SQL = text(
    f"""
    SELECT
        count(*) AS pending,
        count(*) FILTER (WHERE {_DUE_SQL}) AS ready,
        count(*) FILTER (WHERE lease_expires_at > now()) AS processing,
        count(*) FILTER (WHERE next_retry_at > now()) AS retry_scheduled,
        EXTRACT(EPOCH FROM now() - min(received_at) FILTER (WHERE {_DUE_SQL})) AS oldest_ready_age
    FROM events
    WHERE status = 'pending'
    """  # noqa: S608 - static fragments only
)
_FAILED_SQL = text("SELECT count(*) FROM events WHERE status = 'failed'")


@dataclass(frozen=True)
class QueueStats:
    pending: int  # every pending event
    ready: int  # pending and available to a worker right now (the backlog)
    processing: int  # pending, leased by a worker
    retry_scheduled: int  # pending, waiting for its backoff to pass
    failed: int  # gave up (retry them with `retry-failed` or POST /events/<id>/retry)
    oldest_ready_age_seconds: float  # processing lag; 0 when nothing is waiting


def collect_queue_stats(db: Session) -> QueueStats:
    row = db.execute(_PENDING_SQL).one()
    failed = db.execute(_FAILED_SQL).scalar_one()
    age = row.oldest_ready_age
    return QueueStats(
        pending=row.pending,
        ready=row.ready,
        processing=row.processing,
        retry_scheduled=row.retry_scheduled,
        failed=failed,
        oldest_ready_age_seconds=max(float(age), 0.0) if age is not None else 0.0,
    )


def render_prometheus(stats: QueueStats) -> str:
    """Prometheus text exposition format (version 0.0.4)."""
    metrics = [
        ("analytics_events_pending", "Events waiting to be processed, including leased "
         "and retry-scheduled ones.", stats.pending),
        ("analytics_events_ready", "Pending events a worker could take right now (queue depth).",
         stats.ready),
        ("analytics_events_processing", "Pending events currently leased by a worker.",
         stats.processing),
        ("analytics_events_retry_scheduled", "Pending events waiting for their retry backoff.",
         stats.retry_scheduled),
        ("analytics_events_failed", "Events that exhausted their attempts or hit a permanent "
         "error.", stats.failed),
        ("analytics_oldest_ready_event_age_seconds", "Age of the oldest event ready to be "
         "processed (processing lag); 0 when the queue is empty.",
         round(stats.oldest_ready_age_seconds, 3)),
    ]
    lines = []
    for name, help_text, value in metrics:
        lines += [f"# HELP {name} {help_text}", f"# TYPE {name} gauge", f"{name} {value}"]
    return "\n".join(lines) + "\n"
