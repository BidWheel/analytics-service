"""Several workers draining one queue at once (numbers: scripts/bench_workers.py)."""
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from app.models import DailyEventStat, Event, EventStatus
from app.services.event_processing import process_pending_events

EVENTS = 400
WORKERS = 4
TYPES = ["page_view", "click", "purchase", "signup"]


def _seed(db_session, count: int) -> None:
    base = datetime(2026, 12, 25, tzinfo=timezone.utc)
    db_session.execute(
        insert(Event),
        [
            dict(
                event_type=TYPES[i % len(TYPES)], source="t", user_id="u", session_id=f"s{i}",
                payload={}, occurred_at=base + timedelta(hours=i % 48),
                received_at=base + timedelta(milliseconds=i),
            )
            for i in range(count)
        ],
    )
    db_session.commit()


def _run_workers(database, claim_batch_size: int) -> tuple[list[int], list[BaseException], float]:
    start = threading.Barrier(WORKERS)
    totals: list[int] = [0] * WORKERS
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        session = Session(bind=database, autoflush=False, expire_on_commit=False)
        try:
            start.wait()
            totals[index] = process_pending_events(
                session, batch_size=25, claim_batch_size=claim_batch_size
            ).total
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(WORKERS)]
    began = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    return totals, errors, time.perf_counter() - began


@pytest.mark.parametrize("claim_batch_size", [1, 10])
def test_parallel_workers_process_every_event_exactly_once(
    database, db_session, claim_batch_size, capsys
):
    _seed(db_session, EVENTS)

    totals, errors, elapsed = _run_workers(database, claim_batch_size)

    assert errors == []
    assert sum(totals) == EVENTS  # no event handled twice, none left behind
    db_session.expire_all()
    rows = db_session.execute(
        select(Event.status, func.count(), func.min(Event.attempts), func.max(Event.attempts))
        .group_by(Event.status)
    ).all()
    assert rows == [(EventStatus.processed, EVENTS, 1, 1)]
    stats = {(s.day, s.event_type): s.count for s in db_session.scalars(select(DailyEventStat))}
    assert sum(stats.values()) == EVENTS
    expected = {}
    for event in db_session.scalars(select(Event)):
        key = (event.occurred_at.astimezone(timezone.utc).date(), event.event_type)
        expected[key] = expected.get(key, 0) + 1
    assert stats == expected
    with capsys.disabled():
        print(
            f"\n[{WORKERS} workers, claim_batch_size={claim_batch_size}] {EVENTS} events in "
            f"{elapsed:.2f}s = {EVENTS / elapsed:.0f} events/s, split {totals}"
        )


def test_every_worker_gets_a_share_of_the_work(database, db_session):
    _seed(db_session, EVENTS)

    totals, errors, _ = _run_workers(database, claim_batch_size=10)

    assert errors == []
    assert sum(totals) == EVENTS
    assert all(total > 0 for total in totals)  # nobody was starved or kept waiting
