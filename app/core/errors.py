import logging

from flask import Flask, jsonify
from pydantic import ValidationError
from werkzeug.exceptions import HTTPException

logger = logging.getLogger(__name__)


class AppError(Exception):
    status_code = 400
    code = "app_error"
    headers: dict[str, str] = {}

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class UnauthorizedError(AppError):
    status_code = 401
    code = "unauthorized"
    headers = {"WWW-Authenticate": "ApiKey"}


class RateLimitError(AppError):
    status_code = 429
    code = "rate_limited"

    def __init__(self, message: str, retry_after: int = 1):
        super().__init__(message)
        self.headers = {"Retry-After": str(max(1, retry_after))}


class ServiceUnavailableError(AppError):
    status_code = 503
    code = "service_unavailable"


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"


class EventProcessingError(AppError):
    status_code = 422
    code = "event_processing_error"


def _response(code: str, message: str, status: int, details=None, headers=None):
    error = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return jsonify(error=error), status, headers or {}


def register_error_handlers(app: Flask) -> None:
    @app.errorhandler(AppError)
    def handle_app_error(exc: AppError):
        logger.warning("%s: %s", exc.code, exc.message)
        return _response(exc.code, exc.message, exc.status_code, headers=exc.headers)

    @app.errorhandler(ValidationError)
    def handle_validation(exc: ValidationError):
        return _response(
            "validation_error", "Invalid request data", 422,
            exc.errors(include_url=False, include_context=False),
        )

    @app.errorhandler(HTTPException)
    def handle_http(exc: HTTPException):
        return _response(exc.name.lower().replace(" ", "_"), exc.description, exc.code)

    @app.errorhandler(Exception)
    def handle_unexpected(exc: Exception):
        logger.exception("Unhandled error")
        return _response("internal_error", "Internal server error", 500)
