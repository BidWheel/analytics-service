"""Flask CLI commands (``flask --app wsgi <command>``)."""
import logging
import signal
import sys
import threading
import time
from pathlib import Path

import click
from flask import Flask

from app import worker_health as heartbeat_check
from app.core.config import get_settings
from app.db.session import SessionLocal
from app.services.event_processing import process_pending_events, requeue_failed_events
from app.services.retention import purge_events
from app.watchdog import Watchdog

logger = logging.getLogger(__name__)


def _run_once(
    batch_size: int, limit: int | None, on_batch=None, should_stop=None,
    claim_batch_size: int | None = None,
):
    """Run one pass; ``on_batch`` is the progress callback (after every event and batch).

    ``should_stop`` lets a shutdown signal end the pass between events, not drain the queue.
    """
    db = SessionLocal()
    try:
        return process_pending_events(
            db, batch_size=batch_size, max_events=limit, on_batch=on_batch, on_event=on_batch,
            should_stop=should_stop, claim_batch_size=claim_batch_size,
        )
    except Exception:
        db.rollback()
        raise
    finally:
        SessionLocal.remove()


def _idle_wait(stop: threading.Event, interval: float, beat, step: float = 1.0) -> None:
    """Sleep ``interval`` seconds between polls, beating every ``step`` seconds.

    An idle worker is alive, so the heartbeat file and the watchdog must keep being refreshed
    while it waits; otherwise an ``--interval`` longer than the watchdog timeout (or
    ``WORKER_HEARTBEAT_MAX_AGE``) would get an idle worker killed or marked unhealthy.
    Returns early as soon as ``stop`` is set.
    """
    deadline = time.monotonic() + interval
    while not stop.is_set():
        beat()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        stop.wait(min(step, remaining))


def _touch_heartbeat() -> None:
    """Record that the worker loop is alive (checked by ``worker-health``)."""
    try:
        Path(get_settings().worker_heartbeat_file).touch()
    except OSError:
        logger.warning("Cannot update the worker heartbeat file", exc_info=True)


def register_cli(app: Flask) -> None:
    @app.cli.command("process-events")
    @click.option("--batch-size", default=100, show_default=True, type=click.IntRange(min=1),
                  help="Events claimed and committed per transaction.")
    @click.option("--claim-batch-size", default=None, type=click.IntRange(min=1),
                  help="Fresh events claimed per statement (default: EVENT_CLAIM_BATCH_SIZE).")
    @click.option("--limit", default=None, type=click.IntRange(min=1),
                  help="Stop after this many events (per run).")
    @click.option("--watch", is_flag=True,
                  help="Keep running: poll for new pending events until stopped.")
    @click.option("--interval", default=5.0, show_default=True, type=click.FloatRange(min=0.1),
                  help="Seconds to sleep between polls when --watch is used.")
    def process_events(batch_size, claim_batch_size, limit, watch, interval):
        """Process pending events: update daily_event_stats and event status."""
        if not watch:
            result = _run_once(batch_size, limit, claim_batch_size=claim_batch_size)
            click.echo(
                f"processed={result.processed} retried={result.retried} failed={result.failed}"
            )
            return

        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        watchdog = None
        timeout = get_settings().worker_watchdog_timeout
        if timeout > 0:
            watchdog = Watchdog(timeout)
            watchdog.start()

        def beat() -> None:
            _touch_heartbeat()
            if watchdog is not None:
                watchdog.beat()

        logger.info("Event worker started (interval=%ss, batch_size=%s, watchdog=%s)",
                    interval, batch_size, f"{timeout:g}s" if watchdog else "off")
        try:
            while not stop.is_set():
                beat()
                try:
                    # Beat after every event and batch: a long run or one slow batch can outlast
                    # --max-age and the watchdog timeout.
                    result = _run_once(
                        batch_size, limit, on_batch=beat, should_stop=stop.is_set,
                        claim_batch_size=claim_batch_size,
                    )
                except Exception:
                    logger.exception("Event worker iteration failed")
                else:
                    if result.total and not stop.is_set():
                        continue  # there may be more work: poll again immediately
                _idle_wait(stop, interval, beat)
        finally:
            if watchdog is not None:
                watchdog.stop()
        logger.info("Event worker stopped")

    @app.cli.command("worker-health")
    @click.option("--max-age", default=None, type=click.FloatRange(min=1),
                  help="Seconds since the last heartbeat after which the worker is unhealthy "
                       "(default: WORKER_HEARTBEAT_MAX_AGE, or 60).")
    def worker_health(max_age):
        """Exit 0 if the --watch worker made progress recently, 1 otherwise (for healthchecks).

        The heartbeat is written on every loop iteration (and after every processed batch),
        including failed ones, so this checks
        that the loop is not stuck or dead, not that the database is reachable.
        The check itself lives in ``app/worker_health.py``, shared with the compose healthcheck.
        """
        if max_age is None:
            max_age = heartbeat_check.default_max_age()
        healthy, message = heartbeat_check.check(get_settings().worker_heartbeat_file, max_age)
        click.echo(message)
        if not healthy:
            sys.exit(1)

    @app.cli.command("purge-events")
    @click.option("--older-than-days", default=None, type=click.IntRange(min=1),
                  help="Delete events received more than this many days ago "
                       "(default: EVENT_RETENTION_DAYS).")
    @click.option("--batch-size", default=1000, show_default=True, type=click.IntRange(min=1),
                  help="Rows deleted per transaction.")
    @click.option("--include-failed", is_flag=True,
                  help="Also delete failed events (kept by default: they need attention).")
    @click.option("--dry-run", is_flag=True, help="Only count what would be deleted.")
    def purge_events_command(older_than_days, batch_size, include_failed, dry_run):
        """Retention: delete old processed events in batches (pending ones are never deleted).

        daily_event_stats is kept, so the reports are unaffected.
        """
        days = older_than_days or get_settings().event_retention_days
        if days < 1:
            raise click.UsageError("EVENT_RETENTION_DAYS must be at least 1")
        db = SessionLocal()
        try:
            count = purge_events(
                db, days, batch_size=batch_size, include_failed=include_failed, dry_run=dry_run
            )
        except Exception:
            db.rollback()
            raise
        finally:
            SessionLocal.remove()
        click.echo(f"{'would_delete' if dry_run else 'deleted'}={count} older_than_days={days}")

    @app.cli.command("retry-failed")
    @click.option("--event-id", "event_ids", multiple=True, type=click.UUID,
                  help="Re-queue only this event (repeatable).")
    @click.option("--event-type", default=None, help="Re-queue only events of this type.")
    @click.option("--limit", default=None, type=click.IntRange(min=1),
                  help="Re-queue at most this many events (oldest first).")
    def retry_failed(event_ids, event_type, limit):
        """Put failed events back to pending with a fresh attempt budget."""
        db = SessionLocal()
        try:
            count = requeue_failed_events(
                db, event_ids=list(event_ids) or None, event_type=event_type, limit=limit
            )
        except Exception:
            db.rollback()
            raise
        finally:
            SessionLocal.remove()
        click.echo(f"requeued={count}")
