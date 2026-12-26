import threading
import time

from app import cli
from app.watchdog import Watchdog


def test_watchdog_fires_when_no_progress():
    fired = threading.Event()
    dog = Watchdog(0.2, on_stall=fired.set, check_interval=0.05)
    dog.start()
    try:
        assert fired.wait(2)
    finally:
        dog.stop()


def test_watchdog_does_not_fire_while_beating():
    fired = threading.Event()
    dog = Watchdog(0.3, on_stall=fired.set, check_interval=0.05)
    dog.start()
    try:
        for _ in range(15):
            dog.beat()
            time.sleep(0.05)
        assert not fired.is_set()
    finally:
        dog.stop()


def test_watchdog_does_not_fire_after_stop():
    fired = threading.Event()
    dog = Watchdog(0.2, on_stall=fired.set, check_interval=0.05)
    dog.start()
    dog.stop()
    time.sleep(0.4)

    assert not fired.is_set()


def test_idle_wait_keeps_beating_so_a_long_interval_does_not_trip_the_watchdog():
    fired = threading.Event()
    dog = Watchdog(0.3, on_stall=fired.set, check_interval=0.05)
    dog.start()
    try:
        # the interval (1 s) is far longer than the watchdog timeout (0.3 s)
        cli._idle_wait(threading.Event(), 1.0, dog.beat, step=0.05)
        assert not fired.is_set()
    finally:
        dog.stop()


def test_idle_wait_beats_at_least_every_step_and_lasts_the_interval():
    beats = []
    started = time.monotonic()

    cli._idle_wait(threading.Event(), 0.4, lambda: beats.append(1), step=0.1)

    assert time.monotonic() - started >= 0.4
    assert len(beats) >= 4


def test_idle_wait_returns_promptly_when_stop_is_set():
    stop = threading.Event()
    threading.Timer(0.1, stop.set).start()
    started = time.monotonic()

    cli._idle_wait(stop, 30.0, lambda: None, step=0.05)

    assert time.monotonic() - started < 2


def test_idle_wait_does_nothing_when_already_stopped():
    stop = threading.Event()
    stop.set()
    beats = []

    cli._idle_wait(stop, 30.0, lambda: beats.append(1))

    assert beats == []


def test_watch_loop_starts_and_stops_watchdog(app, monkeypatch):
    events = []

    class FakeWatchdog:
        def __init__(self, timeout):
            events.append(("init", timeout))

        def start(self):
            events.append("start")

        def beat(self):
            events.append("beat")

        def stop(self):
            events.append("stop")

    class StopNow(Exception):
        pass

    def fake_run_once(batch_size, limit, on_batch=None):
        on_batch()
        raise StopNow

    monkeypatch.setattr(cli, "Watchdog", FakeWatchdog)
    monkeypatch.setattr(cli, "_touch_heartbeat", lambda: None)
    monkeypatch.setattr(cli, "_run_once", fake_run_once)
    monkeypatch.setattr(cli.get_settings(), "worker_watchdog_timeout", 42.0)
    # Make the loop end after one iteration: the iteration error is logged, then wait() returns.
    monkeypatch.setattr(cli.threading.Event, "wait", lambda self, t=None: self.set() or True)

    app.test_cli_runner().invoke(args=["process-events", "--watch"])

    assert events[0] == ("init", 42.0)
    assert events[1] == "start"
    assert "beat" in events
    assert events[-1] == "stop"


def test_watch_loop_without_watchdog_when_timeout_is_zero(app, monkeypatch):
    created = []
    monkeypatch.setattr(cli, "Watchdog", lambda timeout: created.append(timeout))
    monkeypatch.setattr(cli, "_touch_heartbeat", lambda: None)
    monkeypatch.setattr(cli, "_run_once", lambda *a, **k: (_ for _ in ()).throw(RuntimeError))
    monkeypatch.setattr(cli.get_settings(), "worker_watchdog_timeout", 0.0)
    monkeypatch.setattr(cli.threading.Event, "wait", lambda self, t=None: self.set() or True)

    result = app.test_cli_runner().invoke(args=["process-events", "--watch"])

    assert result.exit_code == 0
    assert created == []
