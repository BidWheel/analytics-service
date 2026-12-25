import logging

from flask import Blueprint, jsonify
from sqlalchemy import text

from app.db.session import get_db

bp = Blueprint("health", __name__)
logger = logging.getLogger(__name__)


@bp.get("/health")
def health():
    try:
        get_db().execute(text("SELECT 1"))
    except Exception:
        logger.exception("Health check: database unavailable")
        return jsonify(status="error", database="unavailable"), 503
    return jsonify(status="ok", database="ok")
