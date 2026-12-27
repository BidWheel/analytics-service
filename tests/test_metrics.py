from datetime import datetime, timedelta, timezone

import pytest

from app.models import Event, EventStatus
from app.services.event_processing import process_pending_events
from app.services.metrics import QueueStats, render_prometheus


def parse(body: str) -> dict[str, float]:
    return {
        name: float(value)
        for name, value in (
            line.split(" ") for line in body.splitlines() if line and not line.startswith("#")
        )
    }


@pytest.fixture
def add_event(db_session):
    now = datetime.now(timezone.utc)

    def _add(status=EventStatus.pending, age_seconds=0, lease=None, retry=None):
        event = Event(
            event_type="page_view",
            source="web",
            payload={},
            occurred_at=now,
            received_at=now - timedelta(seconds=age_seconds),
            status=status,
            lease_expires_at=now + timedelta(seconds=lease) if lease is not None else None,
            next_retry_at=now + timedelta(seconds=retry) if retry is not None else None,
        )
        db_session.add(event)
        db_session.commit()
        return event.id

    return _add


def test_metrics_requires_authentication(anon_client):
    response = anon_client.get("/metrics")

    assert response.status_code == 401
    assert response.get_json()["error"]["code"] == "unauthorized"


def test_metrics_accepts_x_api_key_and_bearer_token(anon_client):
    by_header = anon_client.get("/metrics", headers={"X-API-Key": "test-api-key"})
    by_bearer = anon_client.get("/metrics", headers={"Authorization": "Bearer test-api-key"})
    wrong = anon_client.get("/metrics", headers={"Authorization": "Bearer nope"})

    assert by_header.status_code == 200
    assert by_bearer.status_code == 200
    assert wrong.status_code == 401


def test_bearer_token_is_only_accepted_for_metrics(anon_client):
    response = anon_client.get("/events", headers={"Authorization": "Bearer test-api-key"})

    assert response.status_code == 401


def test_empty_queue_reports_zeros_in_prometheus_format(client):
    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.content_type.startswith("text/plain; version=0.0.4")
    body = response.get_data(as_text=True)
    assert "# TYPE analytics_events_failed gauge" in body
    assert "# HELP analytics_events_pending " in body
    assert parse(body) == {
        "analytics_events_pending": 0,
        "analytics_events_ready": 0,
        "analytics_events_processing": 0,
        "analytics_events_retry_scheduled": 0,
        "analytics_events_failed": 0,
        "analytics_oldest_ready_event_age_seconds": 0,
    }


def test_queue_states_are_counted_separately(client, add_event):
    add_event(age_seconds=600)  # ready, the oldest waiting event
    add_event(age_seconds=60)  # ready
    add_event(age_seconds=3000, lease=30)  # being processed: not part of the backlog or lag
    add_event(age_seconds=2000, retry=120)  # waiting for backoff: not part of the lag either
    add_event(age_seconds=100, lease=-5)  # expired lease: due again
    add_event(status=EventStatus.failed, age_seconds=900)
    add_event(status=EventStatus.failed, age_seconds=900)
    add_event(status=EventStatus.processed, age_seconds=900)

    metrics = parse(client.get("/metrics").get_data(as_text=True))

    assert metrics["analytics_events_pending"] == 5
    assert metrics["analytics_events_ready"] == 3
    assert metrics["analytics_events_processing"] == 1
    assert metrics["analytics_events_retry_scheduled"] == 1
    assert metrics["analytics_events_failed"] == 2
    assert 600 <= metrics["analytics_oldest_ready_event_age_seconds"] < 660


def test_lag_is_zero_when_only_leased_or_scheduled_events_remain(client, add_event):
    add_event(age_seconds=500, lease=30)
    add_event(age_seconds=500, retry=60)

    metrics = parse(client.get("/metrics").get_data(as_text=True))

    assert metrics["analytics_events_pending"] == 2
    assert metrics["analytics_events_ready"] == 0
    assert metrics["analytics_oldest_ready_event_age_seconds"] == 0


def test_metrics_follow_ingest_and_processing(client, db_session, valid_event):
    for i in range(3):
        client.post("/events", json={**valid_event, "user_id": f"user-{i}"})

    before = parse(client.get("/metrics").get_data(as_text=True))
    process_pending_events(db_session)
    after = parse(client.get("/metrics").get_data(as_text=True))

    assert before["analytics_events_ready"] == 3
    assert before["analytics_oldest_ready_event_age_seconds"] >= 0
    assert after["analytics_events_pending"] == 0
    assert after["analytics_events_ready"] == 0
    assert after["analytics_oldest_ready_event_age_seconds"] == 0


def test_failed_events_show_up_in_metrics(client, db_session, valid_event, monkeypatch):
    from app.services import event_processing

    class Boom:
        def process(self, db, event):
            raise event_processing.PermanentError("bad event")

    monkeypatch.setattr(event_processing, "_processors", {"page_view": Boom()})
    client.post("/events", json=valid_event)

    process_pending_events(db_session)

    metrics = parse(client.get("/metrics").get_data(as_text=True))
    assert metrics["analytics_events_failed"] == 1
    assert metrics["analytics_events_pending"] == 0


def test_metrics_do_not_expose_error_text_or_event_data(client, add_event, db_session):
    event_id = add_event(status=EventStatus.failed)
    event = db_session.get(Event, event_id)
    event.last_error = "OperationalError: password=secret host=10.0.0.5"
    db_session.commit()

    body = client.get("/metrics").get_data(as_text=True)

    assert "secret" not in body and "10.0.0.5" not in body and "page_view" not in body


def test_database_outage_fails_the_scrape(client, monkeypatch):
    from app.api import metrics as metrics_api

    def broken(db):
        raise RuntimeError("db down")

    monkeypatch.setattr(metrics_api, "collect_queue_stats", broken)

    response = client.get("/metrics")

    assert response.status_code == 500


def test_render_prometheus_values():
    body = render_prometheus(QueueStats(5, 3, 1, 1, 2, 12.34567))

    assert parse(body)["analytics_oldest_ready_event_age_seconds"] == 12.346
    assert body.endswith("\n")
