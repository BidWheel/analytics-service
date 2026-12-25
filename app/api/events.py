from flask import Blueprint, jsonify, request

from app.core.errors import AppError
from app.db.session import get_db
from app.schemas.event import EventCreate, EventRead
from app.services.event_processing import ingest_event

bp = Blueprint("events", __name__, url_prefix="/events")


@bp.post("")
def create_event():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise AppError("Request body must be a JSON object")
    data = EventCreate.model_validate(body)  # ValidationError -> 422 handler
    event = ingest_event(get_db(), data)
    return jsonify(EventRead.model_validate(event).model_dump(mode="json")), 201
