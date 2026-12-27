from datetime import date, datetime, timedelta, timezone

import pytest

from app.models import DailyEventStat, Event, EventStatus

BASE = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def add_events(db_session):
    def _add(count, **overrides):
        ids = []
        for i in range(count):
            fields = {
                "event_type": "page_view",
                "source": "web",
                "payload": {"i": i},
                "occurred_at": BASE + timedelta(minutes=i),
            }
            fields.update(overrides)
            event = Event(**fields)
            db_session.add(event)
            db_session.commit()
            ids.append(str(event.id))
        return ids

    return _add


def _ids(response):
    return [item["id"] for item in response.get_json()["items"]]


def test_list_events_empty(client):
    response = client.get("/events")

    assert response.status_code == 200
    assert response.get_json() == {
        "items": [],
        "pagination": {"page": 1, "page_size": 50, "total": 0, "pages": 0,
                       "next_cursor": None},
    }


def test_list_events_newest_first_with_full_representation(client, add_events):
    ids = add_events(3, user_id="u1", session_id="s1")

    response = client.get("/events")

    assert response.status_code == 200
    assert _ids(response) == ids[::-1]
    item = response.get_json()["items"][0]
    assert set(item) == {
        "id", "event_type", "source", "user_id", "session_id", "payload", "occurred_at",
        "received_at", "status", "attempts", "last_error_type", "next_retry_at", "processing",
    }
    assert item["status"] == "pending"
    assert item["payload"] == {"i": 2}


def _now(**delta):
    return datetime.now(timezone.utc) + timedelta(**delta)


def test_processing_flag_tells_a_leased_event_from_a_scheduled_retry(client, add_events):
    queued = add_events(1)[0]
    leased = add_events(1, attempts=1, lease_expires_at=_now(seconds=60))[0]
    waiting = add_events(1, attempts=1, next_retry_at=_now(seconds=60), last_error="X: y")[0]
    expired = add_events(1, attempts=1, lease_expires_at=_now(seconds=-5))[0]
    done = add_events(1, status=EventStatus.processed, attempts=1)[0]

    def state(event_id):
        item = client.get(f"/events/{event_id}").get_json()
        return item["processing"], item["next_retry_at"] is not None

    assert state(queued) == (False, False)
    assert state(leased) == (True, False)  # being processed: no retry time
    assert state(waiting) == (False, True)  # waiting for a retry: has a retry time
    assert state(expired) == (False, False)  # lease ran out (worker lost): back in the queue
    assert state(done) == (False, False)


def test_processing_flag_is_in_the_list_and_lease_time_is_not_exposed(client, add_events):
    leased = add_events(1, attempts=1, lease_expires_at=_now(seconds=60))[0]

    item = client.get("/events").get_json()["items"][0]

    assert item["id"] == leased and item["processing"] is True
    assert "lease_expires_at" not in item


def test_pagination_pages_do_not_overlap(client, add_events):
    ids = add_events(5)[::-1]

    first = client.get("/events?page=1&page_size=2")
    second = client.get("/events?page=2&page_size=2")
    last = client.get("/events?page=3&page_size=2")
    beyond = client.get("/events?page=4&page_size=2")

    assert _ids(first) == ids[0:2]
    assert _ids(second) == ids[2:4]
    assert _ids(last) == ids[4:5]
    assert beyond.get_json()["items"] == []
    pagination = first.get_json()["pagination"]
    assert pagination.pop("next_cursor")  # offset pages carry a cursor to switch to keyset mode
    assert pagination == {"page": 1, "page_size": 2, "total": 5, "pages": 3}
    assert last.get_json()["pagination"]["next_cursor"] is None
    assert beyond.get_json()["pagination"]["total"] == 5


def test_filters_by_fields(client, add_events):
    add_events(2, event_type="page_view", source="web")
    click = add_events(1, event_type="click", source="ios", user_id="u1", session_id="s9")
    add_events(1, status=EventStatus.processed)

    assert _ids(client.get("/events?event_type=click")) == click
    assert _ids(client.get("/events?source=ios")) == click
    assert _ids(client.get("/events?user_id=u1")) == click
    assert _ids(client.get("/events?session_id=s9")) == click
    assert client.get("/events?status=processed").get_json()["pagination"]["total"] == 1
    assert client.get("/events?status=pending").get_json()["pagination"]["total"] == 3
    assert client.get("/events?event_type=click&source=web").get_json()["items"] == []


def test_filter_by_period_is_inclusive_from_exclusive_to(client, add_events):
    ids = add_events(5)  # one event per minute starting at BASE

    response = client.get(
        "/events",
        query_string={
            "occurred_from": (BASE + timedelta(minutes=1)).isoformat(),
            "occurred_to": (BASE + timedelta(minutes=4)).isoformat(),
        },
    )

    assert sorted(_ids(response)) == sorted(ids[1:4])
    assert response.get_json()["pagination"]["total"] == 3


@pytest.mark.parametrize(
    "query",
    [
        "page=0",
        "page=abc",
        "page_size=0",
        "page_size=201",
        "status=unknown",
        "occurred_from=not-a-date",
        "occurred_from=2026-12-25T10:00:00",  # naive datetime
        "occurred_from=2026-12-26T00:00:00Z&occurred_to=2026-12-25T00:00:00Z",
        "unknown_param=1",
    ],
)
def test_list_events_invalid_params_return_422(client, query):
    response = client.get(f"/events?{query}")

    assert response.status_code == 422
    error = response.get_json()["error"]
    assert error["code"] == "validation_error"
    assert error["details"]


def test_get_event_by_id(client, add_events):
    (event_id,) = add_events(1)

    response = client.get(f"/events/{event_id}")

    assert response.status_code == 200
    assert response.get_json()["id"] == event_id


def test_get_unknown_event_returns_404(client):
    response = client.get("/events/00000000-0000-0000-0000-000000000000")

    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == "not_found"


def test_get_event_with_malformed_id_returns_404(client):
    response = client.get("/events/not-a-uuid")

    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == "not_found"


@pytest.fixture
def add_stats(db_session):
    def _add(rows):
        db_session.add_all(
            DailyEventStat(day=day, event_type=event_type, count=count)
            for day, event_type, count in rows
        )
        db_session.commit()

    return _add


@pytest.fixture
def stats(add_stats):
    add_stats([
        (date(2026, 12, 23), "page_view", 10),
        (date(2026, 12, 24), "page_view", 20),
        (date(2026, 12, 24), "click", 5),
        (date(2026, 12, 25), "page_view", 30),
        (date(2026, 12, 26), "click", 1),
    ])


def test_daily_report_empty(client):
    response = client.get("/reports/daily")

    assert response.status_code == 200
    assert response.get_json() == {
        "items": [],
        "totals": {"count": 0, "by_event_type": {}},
        "pagination": {"page": 1, "page_size": 50, "total": 0, "pages": 0},
    }


def test_daily_report_all_time(client, stats):
    body = client.get("/reports/daily").get_json()

    assert body["items"] == [
        {"day": "2026-12-23", "event_type": "page_view", "count": 10},
        {"day": "2026-12-24", "event_type": "click", "count": 5},
        {"day": "2026-12-24", "event_type": "page_view", "count": 20},
        {"day": "2026-12-25", "event_type": "page_view", "count": 30},
        {"day": "2026-12-26", "event_type": "click", "count": 1},
    ]
    assert body["totals"] == {"count": 66, "by_event_type": {"click": 6, "page_view": 60}}
    assert body["pagination"]["total"] == 5


def test_daily_report_period_is_inclusive(client, stats):
    body = client.get("/reports/daily?date_from=2026-12-24&date_to=2026-12-25").get_json()

    assert [(i["day"], i["event_type"]) for i in body["items"]] == [
        ("2026-12-24", "click"),
        ("2026-12-24", "page_view"),
        ("2026-12-25", "page_view"),
    ]
    assert body["totals"] == {"count": 55, "by_event_type": {"click": 5, "page_view": 50}}


def test_daily_report_open_ended_period(client, stats):
    only_from = client.get("/reports/daily?date_from=2026-12-26").get_json()
    only_to = client.get("/reports/daily?date_to=2026-12-23").get_json()

    assert only_from["totals"]["count"] == 1
    assert only_to["totals"]["count"] == 10


def test_daily_report_filter_by_event_type(client, stats):
    body = client.get("/reports/daily?event_type=click").get_json()

    assert [i["count"] for i in body["items"]] == [5, 1]
    assert body["totals"] == {"count": 6, "by_event_type": {"click": 6}}


def test_daily_report_pagination_keeps_totals_for_whole_period(client, stats):
    body = client.get("/reports/daily?page=2&page_size=2").get_json()

    assert [(i["day"], i["event_type"]) for i in body["items"]] == [
        ("2026-12-24", "page_view"),
        ("2026-12-25", "page_view"),
    ]
    assert body["totals"]["count"] == 66
    assert body["pagination"] == {"page": 2, "page_size": 2, "total": 5, "pages": 3}


@pytest.mark.parametrize(
    "query",
    [
        "date_from=2026-13-01",
        "date_from=yesterday",
        "date_from=2026-12-26&date_to=2026-12-25",
        "page=0",
        "page_size=1000",
        "unknown=1",
    ],
)
def test_daily_report_invalid_params_return_422(client, query):
    response = client.get(f"/reports/daily?{query}")

    assert response.status_code == 422
    assert response.get_json()["error"]["code"] == "validation_error"


def test_end_to_end_ingest_process_report(app, client, valid_event):
    for i in range(3):
        body = {**valid_event, "payload": {"i": i}}
        assert client.post("/events", json=body).status_code == 201

    assert client.get("/events?status=pending").get_json()["pagination"]["total"] == 3
    assert client.get("/reports/daily").get_json()["items"] == []

    app.test_cli_runner().invoke(args=["process-events"])

    assert client.get("/events?status=processed").get_json()["pagination"]["total"] == 3
    report = client.get("/reports/daily?date_from=2026-12-25&date_to=2026-12-25").get_json()
    assert report["items"] == [{"day": "2026-12-25", "event_type": "page_view", "count": 3}]
