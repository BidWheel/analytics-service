import hmac
import logging

from flask import request

from app.core.config import get_settings
from app.core.errors import UnauthorizedError

logger = logging.getLogger(__name__)

API_KEY_HEADER = "X-API-Key"


def require_api_key(allow_bearer: bool = False) -> None:
    """``before_request`` hook for protected blueprints: validates the ``X-API-Key`` header.

    With ``allow_bearer`` an ``Authorization: Bearer <key>`` header is accepted as well (for
    scrapers that cannot send custom headers).
    """
    provided = request.headers.get(API_KEY_HEADER, "")
    if not provided and allow_bearer:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() == "bearer":
            provided = token.strip()
    if not provided:
        raise UnauthorizedError(f"Missing {API_KEY_HEADER} header")

    provided_bytes = provided.encode()
    valid = False
    for key in get_settings().api_key_list:
        # Compare against every key (no early exit) in constant time.
        valid |= hmac.compare_digest(provided_bytes, key.encode())
    if not valid:
        raise UnauthorizedError("Invalid API key")
