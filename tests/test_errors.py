import pytest

from app.api import events
from app.core.errors import AppError, EventProcessingError, NotFoundError


@pytest.fixture
def error_client(app):
    @app.get("/_raise/<kind>")
    def _raise(kind):
        if kind == "app":
            raise AppError("generic failure")
        if kind == "not_found":
            raise NotFoundError("thing not found")
        if kind == "processing":
            raise EventProcessingError("cannot process")
        raise RuntimeError("secret internal detail")

    return app.test_client()


@pytest.mark.parametrize(
    ("kind", "status", "code", "message"),
    [
        ("app", 400, "app_error", "generic failure"),
        ("not_found", 404, "not_found", "thing not found"),
        ("processing", 422, "event_processing_error", "cannot process"),
    ],
)
def test_app_errors_use_unified_format(error_client, kind, status, code, message):
    response = error_client.get(f"/_raise/{kind}")

    assert response.status_code == status
    assert response.get_json() == {"error": {"code": code, "message": message}}


def test_unhandled_exception_returns_500_without_leaking_details(error_client):
    response = error_client.get("/_raise/boom")

    assert response.status_code == 500
    assert response.get_json() == {
        "error": {"code": "internal_error", "message": "Internal server error"}
    }
    assert "secret" not in response.get_data(as_text=True)


def test_unknown_route_returns_404_in_unified_format(client):
    response = client.get("/does-not-exist")

    assert response.status_code == 404
    error = response.get_json()["error"]
    assert error["code"] == "not_found"
    assert error["message"]


def test_method_not_allowed_returns_405_in_unified_format(client):
    response = client.delete("/health")

    assert response.status_code == 405
    assert response.get_json()["error"]["code"] == "method_not_allowed"


def test_validation_error_details_have_no_url_or_context(client, valid_event):
    valid_event["event_type"] = "x" * 101

    response = client.post("/events", json=valid_event)

    assert response.status_code == 422
    for item in response.get_json()["error"]["details"]:
        assert "url" not in item
        assert "ctx" not in item


def test_database_failure_on_ingest_returns_500(client, valid_event, monkeypatch):
    def failing_ingest(db, data):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(events, "ingest_event", failing_ingest)

    response = client.post("/events", json=valid_event)

    assert response.status_code == 500
    assert response.get_json()["error"]["code"] == "internal_error"
