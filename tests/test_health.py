import os
import time

import pytest

from app.api import health
from app.core.config import get_settings


def test_health_ok(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.get_json() == {"status": "ok", "database": "ok"}


def test_health_returns_503_when_database_unavailable(client, monkeypatch):
    def broken_db():
        raise RuntimeError("db is down")

    monkeypatch.setattr(health, "get_db", broken_db)

    response = client.get("/health")

    assert response.status_code == 503
    assert response.get_json() == {"status": "error", "database": "unavailable"}


def test_ready_is_an_alias_of_health(client):
    assert client.get("/health/ready").get_json() == client.get("/health").get_json()


def test_ready_returns_503_when_database_unavailable(client, monkeypatch):
    monkeypatch.setattr(health, "get_db", lambda: (_ for _ in ()).throw(RuntimeError("down")))

    assert client.get("/health/ready").status_code == 503


def test_live_does_not_depend_on_the_database(anon_client, monkeypatch):
    def broken_db():
        raise RuntimeError("db is down")

    monkeypatch.setattr(health, "get_db", broken_db)

    response = anon_client.get("/health/live")

    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


@pytest.fixture
def heartbeat(tmp_path, monkeypatch):
    path = tmp_path / "heartbeat"
    monkeypatch.setattr(get_settings(), "worker_heartbeat_file", str(path))
    return path


def _worker_health(app, *args):
    return app.test_cli_runner().invoke(args=["worker-health", *args])


def test_worker_health_fails_without_heartbeat(app, heartbeat):
    result = _worker_health(app)

    assert result.exit_code == 1
    assert "no heartbeat" in result.output


def test_worker_health_ok_with_fresh_heartbeat(app, heartbeat):
    heartbeat.touch()

    result = _worker_health(app)

    assert result.exit_code == 0, result.output
    assert "healthy" in result.output


def test_worker_health_fails_with_stale_heartbeat(app, heartbeat):
    heartbeat.touch()
    old = time.time() - 600
    os.utime(heartbeat, (old, old))

    result = _worker_health(app, "--max-age", "60")

    assert result.exit_code == 1
    assert "unhealthy" in result.output


def _age(path, seconds):
    path.touch()
    old = time.time() - seconds
    os.utime(path, (old, old))


def test_worker_health_threshold_comes_from_env(app, heartbeat, monkeypatch):
    _age(heartbeat, 120)
    monkeypatch.setenv("WORKER_HEARTBEAT_MAX_AGE", "300")

    assert _worker_health(app).exit_code == 0

    monkeypatch.setenv("WORKER_HEARTBEAT_MAX_AGE", "30")

    assert _worker_health(app).exit_code == 1


@pytest.mark.parametrize("age, max_age, expected", [
    (None, "60", 1),    # no file
    (5, "60", 0),       # fresh
    (120, "60", 1),     # stale
    (120, "300", 0),    # same file, other threshold from the env
])
def test_standalone_script_and_cli_agree(app, tmp_path, age, max_age, expected, monkeypatch):
    """The compose healthcheck (python app/worker_health.py) and the CLI share code and limit."""
    import subprocess
    import sys
    from pathlib import Path

    path = tmp_path / "heartbeat"
    if age is not None:
        _age(path, age)
    monkeypatch.setattr(get_settings(), "worker_heartbeat_file", str(path))
    monkeypatch.setenv("WORKER_HEARTBEAT_MAX_AGE", max_age)
    env = {**os.environ, "WORKER_HEARTBEAT_FILE": str(path), "WORKER_HEARTBEAT_MAX_AGE": max_age}
    script = Path(__file__).resolve().parent.parent / "app" / "worker_health.py"

    script_exit = subprocess.run([sys.executable, str(script)], env=env).returncode
    cli_exit = _worker_health(app).exit_code

    assert script_exit == cli_exit == expected


def test_health_rejects_post(client):
    response = client.post("/health")

    assert response.status_code == 405
