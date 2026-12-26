"""Throughput benchmark of the event workers (several real processes, one Postgres).

    python scripts/bench_workers.py [--events 5000] [--workers 1 4] [--scenarios ...]

Connection settings come from the usual POSTGRES_* variables; the database name is forced to
``analytics_bench`` (created if missing, its tables are truncated for every scenario), so the dev
database is never touched. Every scenario seeds the same events, starts N worker processes at the
same instant, waits until the queue is drained and checks the result (every event processed
exactly once, statistics exact). Prints events/second per scenario.

A scenario is ``<claim batch size>:<sync|async>``: ``1:sync`` is the old behaviour (one claim and
one synchronous commit per event), ``10:async`` the hybrid default.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

BENCH_DB = "analytics_bench"
os.environ["POSTGRES_DB"] = BENCH_DB
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DEFAULT_SCENARIOS = ["1:sync", "1:async", "10:sync", "10:async", "50:async"]
EVENT_TYPES = ["page_view", "click", "purchase", "signup"]


def run_worker(start_at: float, claim_size: int) -> None:
    """Worker process: wait for the common start, drain the queue, report the timings."""
    from app.db.session import SessionLocal
    from app.services.event_processing import process_pending_events

    db = SessionLocal()
    process_pending_events(db, max_events=1)  # warm up the connections (nothing is lost)
    time.sleep(max(0.0, start_at - time.time()))
    started = time.time()
    result = process_pending_events(db, batch_size=100, claim_batch_size=claim_size)
    print(json.dumps({"start": started, "end": time.time(), "total": result.total}))


def seed(count: int) -> None:
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import insert, text

    from app.db.session import engine
    from app.models import Event

    base = datetime(2026, 12, 25, tzinfo=timezone.utc)
    rows = [
        dict(
            event_type=EVENT_TYPES[i % len(EVENT_TYPES)], source="bench", user_id=f"u{i % 100}",
            session_id=f"s{i}", payload={"n": i},
            occurred_at=base + timedelta(minutes=i % 3000),
            received_at=base + timedelta(milliseconds=i),
        )
        for i in range(count)
    ]
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE TABLE events, daily_event_stats"))
        for i in range(0, count, 1000):
            conn.execute(insert(Event), rows[i:i + 1000])
        conn.execute(text("ANALYZE events"))


def verify(count: int) -> str:
    from sqlalchemy import text

    from app.db.session import engine

    with engine.connect() as conn:
        by_status = {
            status: n for status, n in
            conn.execute(text("SELECT status::text, count(*) FROM events GROUP BY 1")).all()
        }
        attempts = conn.execute(text("SELECT min(attempts), max(attempts) FROM events")).one()
        stats = conn.execute(text("SELECT coalesce(sum(count), 0) FROM daily_event_stats")).scalar()
    ok = by_status == {"processed": count} and tuple(attempts) == (1, 1) and stats == count
    return "ok" if ok else f"MISMATCH status={by_status} attempts={tuple(attempts)} stats={stats}"


def ensure_database() -> None:
    from sqlalchemy import create_engine, text

    from app import models  # noqa: F401  (registers the tables)
    from app.db.base import Base
    from app.db.session import engine

    admin = create_engine(engine.url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        if not conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": BENCH_DB}
        ).scalar():
            conn.execute(text(f'CREATE DATABASE "{BENCH_DB}"'))
    admin.dispose()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)


def run_scenario(count: int, workers: int, claim_size: int, mode: str) -> dict:
    seed(count)
    env = dict(os.environ, EVENT_CLAIM_ASYNC_COMMIT="true" if mode == "async" else "false")
    start_at = time.time() + 4.0 + workers * 0.5  # leave time for the imports
    procs = [
        subprocess.Popen(
            [sys.executable, __file__, "--worker", str(start_at), str(claim_size)],
            env=env, stdout=subprocess.PIPE, text=True,
        )
        for _ in range(workers)
    ]
    reports = []
    for proc in procs:
        out, _ = proc.communicate()
        if proc.returncode != 0:
            raise SystemExit(f"worker failed with exit code {proc.returncode}")
        reports.append(json.loads(out.strip().splitlines()[-1]))
    elapsed = max(r["end"] for r in reports) - min(r["start"] for r in reports)
    return {
        "workers": workers, "claim": claim_size, "commit": mode, "events": count,
        "seconds": elapsed, "eps": count / elapsed, "result": verify(count),
        "split": [r["total"] for r in reports],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--events", type=int, default=5000)
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 4])
    parser.add_argument("--scenarios", nargs="+", default=DEFAULT_SCENARIOS,
                        help="<claim batch size>:<sync|async>")
    args = parser.parse_args()

    ensure_database()
    print(f"{args.events} events per scenario, database {BENCH_DB}")
    print(f"{'workers':>7} {'claim':>5} {'commit':>6} {'seconds':>8} {'events/s':>9}  "
          "check / split")
    for workers in args.workers:
        for scenario in args.scenarios:
            size, mode = scenario.split(":")
            r = run_scenario(args.events, workers, int(size), mode)
            print(f"{r['workers']:>7} {r['claim']:>5} {r['commit']:>6} {r['seconds']:>8.2f} "
                  f"{r['eps']:>9.0f}  {r['result']} {r['split']}", flush=True)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        run_worker(float(sys.argv[2]), int(sys.argv[3]))
    else:
        main()
