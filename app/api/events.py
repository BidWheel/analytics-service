import uuid

from flask import Blueprint, jsonify, request

from app.core.auth import require_api_key
from app.core.errors import AppError, ConflictError, NotFoundError
from app.db.session import get_db
from app.models import EventStatus
from app.schemas.event import EventCreate, EventRead
from app.schemas.pagination import PageMeta
from app.schemas.query import EventFilters
from app.services.event_processing import ingest_event, requeue_failed_event
from app.services.queries import get_event, list_events

bp = Blueprint("events", __name__, url_prefix="/events")
bp.before_request(require_api_key)


@bp.post("")
def create_event():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise AppError("Request body must be a JSON object")
    data = EventCreate.model_validate(body)  # ValidationError -> 422 handler
    event, created = ingest_event(get_db(), data)
    # 201 for a new event, 200 when an idempotent retry hit an already stored event
    return jsonify(EventRead.model_validate(event).model_dump(mode="json")), 201 if created else 200


@bp.get("")
def list_events_endpoint():
    filters = EventFilters.model_validate(request.args.to_dict())  # -> 422 on bad params
    events, total = list_events(get_db(), filters)
    return jsonify(
        items=[EventRead.model_validate(e).model_dump(mode="json") for e in events],
        pagination=PageMeta.build(filters.page, filters.page_size, total).model_dump(),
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
