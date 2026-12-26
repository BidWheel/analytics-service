import uuid

from sqlalchemy import func, select

from app.models import Event, EventStatus


def _count(db_session) -> int:
    return db_session.scalar(select(func.count()).select_from(Event))


def test_create_event_returns_201_and_body(client, valid_event):
    response = client.post("/events", json=valid_event)

    assert response.status_code == 201
    body = response.get_json()
    assert uuid.UUID(body["id"])
    assert body["event_type"] == "page_view"
    assert body["source"] == "web"
    assert body["user_id"] == "user-1"
    assert body["session_id"] == "sess-1"
    assert body["payload"] == valid_event["payload"]
    assert body["status"] == "pending"
    assert body["received_at"]
    assert body["occurred_at"].startswith("2026-12-25T10:00:00")


def test_create_event_is_persisted(client, db_session, valid_event):
    response = client.post("/events", json=valid_event)

    event = db_session.get(Event, uuid.UUID(response.get_json()["id"]))
    assert event is not None
    assert event.event_type == "page_view"
    assert event.payload == valid_event["payload"]
    assert event.status == EventStatus.pending
    assert event.received_at is not None
    assert event.occurred_at.isoformat().startswith("2026-12-25T10:00:00")


def test_create_event_optional_fields_default(client):
    response = client.post(
        "/events",
        json={
            "event_type": "click",
            "source": "mobile",
            "occurred_at": "2026-12-25T10:00:00Z",
        },
    )

    assert response.status_code == 201
    body = response.get_json()
    assert body["user_id"] is None
    assert body["session_id"] is None
    assert body["payload"] == {}


def test_create_event_generates_unique_ids_for_different_events(client, db_session, valid_event):
    first = client.post("/events", json=valid_event).get_json()["id"]
    second = client.post("/events", json={**valid_event, "payload": {"url": "/other"}})

    assert first != second.get_json()["id"]
    assert _count(db_session) == 2


def test_create_event_missing_required_fields_returns_422(client, db_session):
    response = client.post("/events", json={})

    assert response.status_code == 422
    error = response.get_json()["error"]
    assert error["code"] == "validation_error"
    missing = {tuple(item["loc"]) for item in error["details"]}
    assert missing == {("event_type",), ("source",), ("occurred_at",)}
    assert _count(db_session) == 0


def test_create_event_invalid_occurred_at_returns_422(client, valid_event, db_session):
    valid_event["occurred_at"] = "not-a-date"

    response = client.post("/events", json=valid_event)

    assert response.status_code == 422
    assert response.get_json()["error"]["code"] == "validation_error"
    assert _count(db_session) == 0


def test_create_event_too_long_event_type_returns_422(client, valid_event, db_session):
    valid_event["event_type"] = "x" * 101

    response = client.post("/events", json=valid_event)

    assert response.status_code == 422
    assert response.get_json()["error"]["details"][0]["loc"] == ["event_type"]
    assert _count(db_session) == 0


def test_create_event_payload_must_be_object_returns_422(client, valid_event):
    valid_event["payload"] = ["not", "an", "object"]

    response = client.post("/events", json=valid_event)

    assert response.status_code == 422
    assert response.get_json()["error"]["details"][0]["loc"] == ["payload"]


def test_create_event_body_must_be_json_object(client, db_session):
    for kwargs in (
        {"data": "plain text", "content_type": "text/plain"},
        {"data": "{broken", "content_type": "application/json"},
        {"json": [1, 2, 3]},
        {},
    ):
        response = client.post("/events", **kwargs)

        assert response.status_code == 400, kwargs
        error = response.get_json()["error"]
        assert error["code"] == "app_error"
        assert error["message"] == "Request body must be a JSON object"
    assert _count(db_session) == 0


def test_events_rejects_unsupported_methods(client):
    for method in (client.put, client.patch, client.delete):
        response = method("/events")

        assert response.status_code == 405
        assert response.get_json()["error"]["code"] == "method_not_allowed"
