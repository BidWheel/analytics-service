import logging

from flask import Flask

from app.api import events, health, metrics, reports
from app.cli import register_cli
from app.core.config import get_settings
from app.core.errors import register_error_handlers
from app.core.logging import setup_logging
from app.core.ratelimit import init_rate_limit
from app.db.session import SessionLocal


def create_app() -> Flask:
    settings = get_settings()
    setup_logging(settings.log_level)

    app = Flask(settings.app_name)
    app.config["MAX_CONTENT_LENGTH"] = settings.max_request_bytes  # larger bodies -> 413
    if not settings.api_key_list:
        logging.getLogger(__name__).warning(
            "API_KEYS is not set: all /events and /reports requests will be rejected"
        )
    register_error_handlers(app)
    init_rate_limit(app)
    app.register_blueprint(health.bp)
    app.register_blueprint(events.bp)
    app.register_blueprint(reports.bp)
    app.register_blueprint(metrics.bp)
    register_cli(app)

    @app.teardown_appcontext
    def remove_session(exc=None):
        SessionLocal.remove()

    logging.getLogger(__name__).info(
        "%s started (env=%s)", settings.app_name, settings.environment
    )
    return app
