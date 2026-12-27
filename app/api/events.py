import uuid

from flask import Blueprint, jsonify, request

from app.core.errors import AppError, ConflictError, NotFoundError
from app.core.ratelimit import protect
from app.db.session import get_db
from app.models import EventStatus
from app.schemas.event import EventCreate, EventRead
from app.schemas.pagination import CursorMeta, EventPageMeta, PageMeta
from app.schemas.query import EventFilters, encode_cursor
from app.services.event_processing import ingest_event, requeue_failed_event
from app.services.queries import get_event, list_events, list_events_after

bp = Blueprint("events", __name__, url_prefix="/events")
bp.before_request(protect)


@bp.post("")
def create_event():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise AppError("Request body must be a JSON object")
    data = EventCreate.model_validate(body)  # ValidationError -> 422 handler
    event, created = ingest_event(get_db(), data)
    # 201 for a new event, 200 when an idempotent retry hit an already stored event
    response = jsonify(EventRead.model_validate(event).model_dump(mode="json"))
    if created:
        return response, 201
    # Tell the client why nothing new was stored: matched by its own event_id or merged by content.
    response.headers["X-Deduplicated"] = "event_id" if data.event_id is not None else "content"
    return response, 200


@bp.get("")
def list_events_endpoint():
    """Newest first. Two pagination modes:

    - offset (default): ``page``/``page_size``; the response has ``total``/``pages`` and a
      ``next_cursor`` to switch to keyset mode.
    - keyset: ``cursor`` (``cursor=`` alone starts at the newest event); the cost does not grow
      with depth and there is no ``total``.
    """
    filters = EventFilters.model_validate(request.args.to_dict())  # -> 422 on bad params
    db = get_db()
    if filters.cursor is not None:
        events, has_more = list_events_after(db, filters)
        pagination = CursorMeta(
            page_size=filters.page_size,
            has_more=has_more,
            next_cursor=encode_cursor(events[-1].occurred_at, events[-1].id) if has_more else None,
        )
    else:
        events, total = list_events(db, filters)
        base = PageMeta.build(filters.page, filters.page_size, total)
        has_more = filters.page < base.pages
        pagination = EventPageMeta(
            **base.model_dump(),
            next_cursor=encode_cursor(events[-1].occurred_at, events[-1].id)
            if has_more and events else None,
        )
    return jsonify(
        items=[EventRead.model_validate(e).model_dump(mode="json") for e in events],
        pagination=pagination.model_dump(),
    )


@bp.get("/<uuid:event_id>")
def get_event_endpoint(event_id: uuid.UUID):
    event = get_event(get_db(), event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found")
    return jsonify(EventRead.model_validate(event).model_dump(mode="json"))


@bp.post("/<uuid:event_id>/retry")
def retry_event_endpoint(event_id: uuid.UUID):
    """Re-queue a `failed` event (fresh attempt budget); the worker will pick it up.

    Idempotent: if the event is already `pending` (queued by an earlier/concurrent retry, or
    currently held by a worker) the call is a no-op returning 200. Only `processed` events
    give 409.
    """
    db = get_db()
    event, requeued = requeue_failed_event(db, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id} not found")
    if not requeued and event.status != EventStatus.pending:
        raise ConflictError(f"Event {event_id} is not failed (status: {event.status.value})")
    db.refresh(event)
    return jsonify(EventRead.model_validate(event).model_dump(mode="json"))
