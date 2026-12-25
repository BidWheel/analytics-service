import hmac
import logging

from flask import request

from app.core.config import get_settings
from app.core.errors import UnauthorizedError

logger = logging.getLogger(__name__)

API_KEY_HEADER = "X-API-Key"


def require_api_key() -> None:
    """``before_request`` hook for protected blueprints: validates the ``X-API-Key`` header."""
    provided = request.headers.get(API_KEY_HEADER, "")
    if not provided:
        raise UnauthorizedError(f"Missing {API_KEY_HEADER} header")

    provided_bytes = provided.encode()
    valid = False
    for key in get_settings().api_key_list:
        # Compare against every key (no early exit) in constant time.
        valid |= hmac.compare_digest(provided_bytes, key.encode())
    if not valid:
        raise UnauthorizedError("Invalid API key")
