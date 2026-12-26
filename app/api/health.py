import logging

from flask import Blueprint, jsonify
from sqlalchemy import text

from app.db.session import get_db

bp = Blueprint("health", __name__)
logger = logging.getLogger(__name__)


@bp.get("/health/live")
def live():
    """Liveness: the process answers requests. Does not touch the database on purpose, so a
    database outage does not get healthy API containers restarted."""
    return jsonify(status="ok")


@bp.get("/health/ready")
@bp.get("/health")
def health():
    """Readiness: the service can do useful work, i.e. the database is reachable.

    ``/health`` is kept as an alias of ``/health/ready`` for existing clients.
    """
    try:
        get_db().execute(text("SELECT 1"))
    except Exception:
        logger.exception("Health check: database unavailable")
        return jsonify(status="error", database="unavailable"), 503
    return jsonify(status="ok", database="ok")
