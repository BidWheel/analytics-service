"""Worker heartbeat check: the single place with the logic and the threshold.

Standard library only (no Flask/SQLAlchemy/Pydantic import), so running it is cheap. It is used
by the compose healthcheck (``python app/worker_health.py``) and by ``flask --app wsgi
worker-health`` (``from app import worker_health``).

Run it by file path, not as ``python -m app.worker_health``: the module form would first import
the ``app`` package (and with it Flask), which is exactly what the healthcheck avoids.

Configuration (environment):
    WORKER_HEARTBEAT_FILE      heartbeat file touched by ``process-events --watch``
    WORKER_HEARTBEAT_MAX_AGE   seconds after which the heartbeat is considered stale (default 60)
"""
import os
import sys
import time

DEFAULT_HEARTBEAT_FILE = "/tmp/worker-heartbeat"
DEFAULT_MAX_AGE = 60.0


def default_max_age() -> float:
    return float(os.environ.get("WORKER_HEARTBEAT_MAX_AGE", DEFAULT_MAX_AGE))


def check(path: str, max_age: float) -> tuple[bool, str]:
    """Return ``(healthy, message)`` for the heartbeat file at ``path``."""
    try:
        age = time.time() - os.stat(path).st_mtime
    except OSError:
        return False, "unhealthy: no heartbeat"
    if age > max_age:
        return False, f"unhealthy: last heartbeat {age:.0f}s ago"
    return True, f"healthy: last heartbeat {age:.0f}s ago"


def main() -> int:
    path = os.environ.get("WORKER_HEARTBEAT_FILE", DEFAULT_HEARTBEAT_FILE)
    healthy, message = check(path, default_max_age())
    print(message)
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
