import json

import pytest

from app.models import Event


def _count(db_session):
    return db_session.query(Event).count()


def _locs(response):
    return {tuple(item["loc"]) for item in response.get_json()["error"]["details"]}


@pytest.mark.parametrize(
    "value",
    ["2026-12-25T10:00:00", "2026-12-25", "2026-12-25 10:00:00"],
)
def test_naive_occurred_at_is_rejected(client, db_session, valid_event, value):
    valid_event["occurred_at"] = value

    response = client.post("/events", json=valid_event)

    assert response.status_code == 422
    assert ("occurred_at",) in _locs(response)
    assert _count(db_session) == 0


@pytest.mark.parametrize("value", ["2026-12-25T10:00:00Z", "2026-12-25T12:00:00+02:00"])
def test_aware_occurred_at_is_accepted(client, valid_event, value):
    valid_event["occurred_at"] = value

    assert client.post("/events", json=valid_event).status_code == 201


@pytest.mark.parametrize("field", ["user_id", "session_id", "event_type", "source"])
def test_too_long_fields_return_422(client, db_session, valid_event, field):
    valid_event[field] = "x" * 101

    response = client.post("/events", json=valid_event)

    assert response.status_code == 422
    assert (field,) in _locs(response)
    assert _count(db_session) == 0


@pytest.mark.parametrize("field", ["user_id", "session_id", "event_type", "source"])
def test_fields_at_max_length_are_accepted(client, valid_event, field):
    valid_event[field] = "x" * 100

    assert client.post("/events", json=valid_event).status_code == 201


@pytest.mark.parametrize("field", ["user_id", "session_id", "event_type", "source"])
def test_empty_fields_return_422(client, valid_event, field):
    valid_event[field] = ""

    response = client.post("/events", json=valid_event)

    assert response.status_code == 422
    assert (field,) in _locs(response)


def test_unknown_fields_are_rejected(client, valid_event):
    valid_event["status"] = "processed"

    response = client.post("/events", json=valid_event)

    assert response.status_code == 422
    assert ("status",) in _locs(response)


def test_payload_within_limit_is_accepted(client, valid_event):
    valid_event["payload"] = {"data": "x" * 900}  # limit in tests is 1000 bytes

    assert client.post("/events", json=valid_event).status_code == 201


def test_payload_over_limit_returns_422(client, db_session, valid_event):
    valid_event["payload"] = {"data": "x" * 1000}

    response = client.post("/events", json=valid_event)

    assert response.status_code == 422
    assert ("payload",) in _locs(response)
    assert "too large" in response.get_json()["error"]["details"][0]["msg"]
    assert _count(db_session) == 0


def test_payload_limit_counts_bytes_not_characters(client, valid_event):
    valid_event["payload"] = {"data": "я" * 600}  # 600 chars, 1200 bytes in UTF-8

    assert client.post("/events", json=valid_event).status_code == 422


def test_request_body_over_limit_returns_413(client, valid_event):
    body = json.dumps({**valid_event, "payload": {"data": "x" * 6000}})

    response = client.post("/events", data=body, content_type="application/json")

    assert response.status_code == 413
    assert response.get_json()["error"]["code"] == "request_entity_too_large"


def test_event_read_status_is_enum_value(client, valid_event):
    body = client.post("/events", json=valid_event).get_json()

    assert body["status"] == "pending"
