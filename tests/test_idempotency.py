import uuid
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import func, select

from app.models import DailyEventStat, Event
from app.services.event_processing import process_pending_events


def _count_events(db_session) -> int:
    return db_session.scalar(select(func.count()).select_from(Event))


def test_event_id_is_used_as_primary_key(client, valid_event, db_session):
    event_id = str(uuid.uuid4())

    response = client.post("/events", json={**valid_event, "event_id": event_id})

    assert response.status_code == 201
    assert response.get_json()["id"] == event_id
    assert db_session.get(Event, uuid.UUID(event_id)) is not None


def test_retry_with_same_event_id_returns_existing_event(client, valid_event, db_session):
    body = {**valid_event, "event_id": str(uuid.uuid4())}

    first = client.post("/events", json=body)
    second = client.post("/events", json=body)

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.get_json() == first.get_json()
    assert _count_events(db_session) == 1


def test_retry_with_equivalent_timestamp_in_other_timezone_is_a_duplicate(client, valid_event):
    body = {**valid_event, "event_id": str(uuid.uuid4())}
    client.post("/events", json=body)

    retry = {**body, "occurred_at": "2026-12-25T12:00:00+02:00"}  # same instant as 10:00 UTC
    response = client.post("/events", json=retry)

    assert response.status_code == 200


def test_same_event_id_with_different_content_conflicts(client, valid_event, db_session):
    body = {**valid_event, "event_id": str(uuid.uuid4())}
    client.post("/events", json=body)

    response = client.post("/events", json={**body, "payload": {"url": "/other"}})

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "conflict"
    assert _count_events(db_session) == 1


def test_identical_events_without_event_id_are_deduplicated(client, valid_event, db_session):
    first = client.post("/events", json=valid_event)
    second = client.post("/events", json=valid_event)

    assert (first.status_code, second.status_code) == (201, 200)
    assert first.get_json()["id"] == second.get_json()["id"]
    assert _count_events(db_session) == 1


def test_deduplication_without_event_id_ignores_key_order_and_timezone(client, valid_event):
    first = client.post("/events", json={**valid_event, "payload": {"a": 1, "b": 2}})
    reordered = {
        **valid_event,
        "payload": {"b": 2, "a": 1},
        "occurred_at": "2026-12-25T12:00:00+02:00",
    }
    second = client.post("/events", json=reordered)

    assert (first.status_code, second.status_code) == (201, 200)
    assert first.get_json()["id"] == second.get_json()["id"]


def test_events_without_event_id_that_differ_are_stored_separately(client, valid_event, db_session):
    variants = [
        {},
        {"payload": {"url": "/other"}},
        {"user_id": "someone-else"},
        {"occurred_at": "2026-12-25T10:00:01Z"},
        {"event_type": "click"},
    ]
    for change in variants:
        assert client.post("/events", json={**valid_event, **change}).status_code == 201

    assert _count_events(db_session) == len(variants)


def test_concurrent_retries_without_event_id_create_a_single_event(app, valid_event, db_session):
    def send(_):
        client = app.test_client()
        client.environ_base["HTTP_X_API_KEY"] = "test-api-key"
        return client.post("/events", json=valid_event).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(send, range(8)))

    assert statuses.count(201) == 1
    assert statuses.count(200) == 7
    assert _count_events(db_session) == 1


def test_different_event_ids_are_stored_separately(client, valid_event, db_session):
    for _ in range(2):
        response = client.post("/events", json={**valid_event, "event_id": str(uuid.uuid4())})
        assert response.status_code == 201

    assert _count_events(db_session) == 2


def test_invalid_event_id_is_rejected(client, valid_event):
    response = client.post("/events", json={**valid_event, "event_id": "not-a-uuid"})

    assert response.status_code == 422
    assert response.get_json()["error"]["code"] == "validation_error"


def test_null_event_id_is_treated_as_absent(client, valid_event):
    response = client.post("/events", json={**valid_event, "event_id": None})

    assert response.status_code == 201


def test_retry_after_processing_keeps_status_and_stats(client, valid_event, db_session):
    body = {**valid_event, "event_id": str(uuid.uuid4())}
    client.post("/events", json=body)
    process_pending_events(db_session)

    retry = client.post("/events", json=body)

    assert retry.status_code == 200
    assert retry.get_json()["status"] == "processed"
    process_pending_events(db_session)  # the retry must not be queued again
    db_session.expire_all()
    stat = db_session.scalars(select(DailyEventStat)).one()
    assert stat.count == 1


def test_duplicate_response_says_how_it_was_deduplicated(client, valid_event):
    by_content = client.post("/events", json=valid_event)
    merged = client.post("/events", json=valid_event)
    body = {**valid_event, "event_type": "view", "event_id": str(uuid.uuid4())}
    client.post("/events", json=body)
    by_id = client.post("/events", json=body)

    assert "X-Deduplicated" not in by_content.headers
    assert merged.headers["X-Deduplicated"] == "content"
    assert by_id.headers["X-Deduplicated"] == "event_id"


def test_dedup_by_content_can_be_switched_off(client, valid_event, db_session, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "dedup_by_content", False)

    first = client.post("/events", json=valid_event)
    second = client.post("/events", json=valid_event)

    assert (first.status_code, second.status_code) == (201, 201)
    assert first.get_json()["id"] != second.get_json()["id"]
    assert "X-Deduplicated" not in second.headers
    assert _count_events(db_session) == 2


def test_dedup_switch_off_keeps_client_event_id_idempotent(
    client, valid_event, db_session, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "dedup_by_content", False)
    body = {**valid_event, "event_id": str(uuid.uuid4())}

    first = client.post("/events", json=body)
    second = client.post("/events", json=body)

    assert (first.status_code, second.status_code) == (201, 200)
    assert _count_events(db_session) == 1


def test_concurrent_retries_create_a_single_event(app, valid_event, db_session):
    body = {**valid_event, "event_id": str(uuid.uuid4())}

    def send(_):
        client = app.test_client()
        client.environ_base["HTTP_X_API_KEY"] = "test-api-key"
        return client.post("/events", json=body).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(send, range(8)))

    assert statuses.count(201) == 1
    assert statuses.count(200) == 7
    assert _count_events(db_session) == 1
