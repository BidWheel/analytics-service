import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.models import Event, EventStatus
from app.schemas.query import decode_cursor, encode_cursor

BASE = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def add_events(db_session):
    def _add(count, same_time=False, **overrides):
        ids = []
        for i in range(count):
            fields = {
                "event_type": "page_view",
                "source": "web",
                "payload": {"i": i},
                "occurred_at": BASE if same_time else BASE + timedelta(minutes=i),
            }
            fields.update(overrides)
            event = Event(**fields)
            db_session.add(event)
            ids.append(event)
        db_session.commit()
        return [str(e.id) for e in ids]

    return _add


def _walk(client, query="", page_size=2):
    """Follow next_cursor from the start; returns (ids in order, number of pages)."""
    ids, pages, cursor = [], 0, ""
    while True:
        body = client.get(f"/events?cursor={cursor}&page_size={page_size}{query}").get_json()
        ids += [item["id"] for item in body["items"]]
        pages += 1
        assert pages < 100
        if not body["pagination"]["has_more"]:
            assert body["pagination"]["next_cursor"] is None
            return ids, pages
        cursor = body["pagination"]["next_cursor"]


def test_cursor_walk_visits_every_event_once_newest_first(client, add_events):
    ids = add_events(5)

    walked, pages = _walk(client)

    assert walked == ids[::-1]
    assert pages == 3


def test_cursor_response_has_no_total_and_reports_has_more(client, add_events):
    add_events(3)

    body = client.get("/events?cursor=&page_size=2").get_json()

    assert set(body["pagination"]) == {"page_size", "has_more", "next_cursor"}
    assert body["pagination"]["has_more"] is True and len(body["items"]) == 2


def test_exactly_full_last_page_has_no_more(client, add_events):
    add_events(4)

    body = client.get("/events?cursor=&page_size=2").get_json()
    second = client.get(f"/events?cursor={body['pagination']['next_cursor']}&page_size=2")

    assert second.get_json()["pagination"] == {
        "page_size": 2, "has_more": False, "next_cursor": None,
    }
    assert len(second.get_json()["items"]) == 2


def test_empty_result(client):
    body = client.get("/events?cursor=").get_json()

    assert body["items"] == []
    assert body["pagination"] == {"page_size": 50, "has_more": False, "next_cursor": None}


def test_events_with_equal_occurred_at_are_not_skipped_or_repeated(client, add_events):
    ids = add_events(7, same_time=True)

    walked, _ = _walk(client, page_size=2)

    assert sorted(walked) == sorted(ids) and len(set(walked)) == 7
    assert walked == sorted(ids, reverse=True)  # tie-break by id, descending


def test_walk_with_filters(client, add_events):
    add_events(3, event_type="page_view")
    clicks = add_events(3, event_type="click")

    walked, _ = _walk(client, query="&event_type=click")

    assert walked == clicks[::-1]


def test_new_events_do_not_shift_the_pages_already_read(client, add_events):
    """The point of keyset over offset: inserts at the head don't repeat rows on the next page."""
    ids = add_events(4)
    first = client.get("/events?cursor=&page_size=2").get_json()
    add_events(3, occurred_at=BASE + timedelta(days=1))  # newer than everything read so far

    second = client.get(f"/events?cursor={first['pagination']['next_cursor']}&page_size=2")

    assert [i["id"] for i in second.get_json()["items"]] == ids[1::-1]


def test_offset_page_cursor_continues_in_keyset_mode(client, add_events):
    ids = add_events(5)[::-1]

    first = client.get("/events?page=1&page_size=2").get_json()
    cursor = first["pagination"]["next_cursor"]
    rest = client.get(f"/events?cursor={cursor}&page_size=10").get_json()

    assert [i["id"] for i in rest["items"]] == ids[2:]


@pytest.mark.parametrize("cursor", ["garbage", "e30", "bm90LWpzb24", "x" * 400])
def test_invalid_cursor_is_422(client, cursor):
    response = client.get(f"/events?cursor={cursor}")

    assert response.status_code == 422
    assert response.get_json()["error"]["code"] == "validation_error"


def test_naive_timestamp_in_cursor_is_rejected(client):
    import base64
    import json
    raw = json.dumps({"t": "2026-12-25T10:00:00", "i": "00000000-0000-0000-0000-000000000001"})
    cursor = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

    assert client.get(f"/events?cursor={cursor}").status_code == 422


def test_cursor_cannot_be_combined_with_page(client):
    assert client.get("/events?cursor=&page=2").status_code == 422


def test_cursor_roundtrip_keeps_microseconds():
    occurred = datetime(2026, 12, 25, 10, 0, 0, 123456, tzinfo=timezone(timedelta(hours=2)))
    event_id = uuid.uuid4()

    decoded = decode_cursor(encode_cursor(occurred, event_id))

    assert decoded == (occurred, event_id)


def test_keyset_query_uses_the_index_without_sorting(db_session, add_events):
    add_events(200)
    db_session.execute(text("ANALYZE events"))
    db_session.execute(text("SET enable_seqscan = off"))

    plan = "\n".join(
        row[0] for row in db_session.execute(text(
            "EXPLAIN SELECT * FROM events WHERE (occurred_at, id) < "
            "('2026-12-25T10:30:00+00', '00000000-0000-0000-0000-000000000000') "
            "ORDER BY occurred_at DESC, id DESC LIMIT 11"
        ))
    )

    assert "ix_events_occurred_at_id" in plan
    assert "Sort" not in plan


def test_status_filter_still_works_in_keyset_mode(client, add_events):
    add_events(2)
    done = add_events(2, status=EventStatus.processed)

    walked, _ = _walk(client, query="&status=processed")

    assert walked == done[::-1]
