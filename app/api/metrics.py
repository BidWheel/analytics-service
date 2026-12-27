from flask import Blueprint, Response

from app.core.auth import require_api_key
from app.db.session import get_db
from app.services.metrics import CONTENT_TYPE, collect_queue_stats, render_prometheus

bp = Blueprint("metrics", __name__)
# Not public: Prometheus sends the key as `X-API-Key` (http_headers) or `Authorization: Bearer`.
bp.before_request(lambda: require_api_key(allow_bearer=True))


@bp.get("/metrics")
def metrics():
    """Queue depth, failed events and processing lag, read from the database on each scrape.

    A database outage surfaces as the generic 500 (the scrape fails), which is the correct
    signal for the scraper.
    """
    stats = collect_queue_stats(get_db())
    return Response(render_prometheus(stats), content_type=CONTENT_TYPE)
