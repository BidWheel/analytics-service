from app.api import health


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


def test_health_rejects_post(client):
    response = client.post("/health")

    assert response.status_code == 405
