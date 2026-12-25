import pytest

PROTECTED = [
    ("post", "/events"),
    ("get", "/events"),
    ("get", "/events/00000000-0000-0000-0000-000000000000"),
    ("get", "/reports/daily"),
]


@pytest.mark.parametrize("method,url", PROTECTED)
def test_missing_api_key_returns_401(anon_client, method, url):
    response = getattr(anon_client, method)(url)

    assert response.status_code == 401
    assert response.get_json()["error"]["code"] == "unauthorized"
    assert response.headers["WWW-Authenticate"] == "ApiKey"


@pytest.mark.parametrize("method,url", PROTECTED)
def test_invalid_api_key_returns_401(anon_client, method, url):
    response = getattr(anon_client, method)(url, headers={"X-API-Key": "wrong"})

    assert response.status_code == 401
    assert response.get_json()["error"]["message"] == "Invalid API key"


def test_unauthorized_request_is_not_processed(anon_client, db_session, valid_event):
    from app.models import Event

    anon_client.post("/events", json=valid_event, headers={"X-API-Key": "wrong"})

    assert db_session.query(Event).count() == 0


def test_auth_is_checked_before_validation(anon_client):
    response = anon_client.post("/events", json={})

    assert response.status_code == 401


@pytest.mark.parametrize("key", ["test-api-key", "rotated-test-key"])
def test_any_configured_key_is_accepted(anon_client, key):
    response = anon_client.get("/events", headers={"X-API-Key": key})

    assert response.status_code == 200


def test_key_prefix_is_not_accepted(anon_client):
    response = anon_client.get("/events", headers={"X-API-Key": "test-api-ke"})

    assert response.status_code == 401


def test_health_does_not_require_api_key(anon_client):
    assert anon_client.get("/health").status_code == 200


def test_no_configured_keys_rejects_everything(app, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "api_keys", "")
    client = app.test_client()

    response = client.get("/events", headers={"X-API-Key": ""})

    assert response.status_code == 401
    response = client.get("/events", headers={"X-API-Key": "test-api-key"})
    assert response.status_code == 401
