"""Self-termination watchdog for the ``process-events --watch`` worker.

Docker Compose only *reports* ``unhealthy``; it never restarts a container that is running but
stuck. The watchdog closes that gap from inside: if the worker makes no progress (no ``beat()``)
for ``timeout`` seconds, the process exits with code 1 and ``restart: unless-stopped`` starts it
again. No orchestrator, helper container or ``docker.sock`` access is needed.
"""
import logging
import os
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)


def _exit_process() -> None:
    # os._exit: the main thread is stuck, so a normal interpreter shutdown could hang as well.
    os._exit(1)


class Watchdog:
    def __init__(
        self,
        timeout: float,
        on_stall: Callable[[], None] = _exit_process,
        check_interval: float | None = None,
    ):
        self.timeout = timeout
        self._on_stall = on_stall
        self._check_interval = check_interval or max(0.1, min(timeout / 4, 5.0))
        self._last_beat = time.monotonic()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None

    def beat(self) -> None:
        """Record progress of the worker."""
        self._last_beat = time.monotonic()

    def start(self) -> None:
        self.beat()
        self._thread = threading.Thread(target=self._run, name="worker-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._thread is not None:
            self._thread.join(timeout=self._check_interval + 1)

    def _run(self) -> None:
        while not self._stopped.wait(self._check_interval):
            idle = time.monotonic() - self._last_beat
            if idle > self.timeout:
                logger.critical(
                    "Event worker made no progress for %.0fs (limit %.0fs): exiting so the "
                    "container is restarted", idle, self.timeout,
                )
                self._on_stall()
                return
