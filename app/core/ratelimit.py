"""Rate limiting for the protected endpoints.

Every protected blueprint uses ``protect`` as its ``before_request`` hook: it authenticates the
request and then counts it.

- Authenticated requests are counted per API key (a hash of it, never the key itself), in two
  buckets: reads (GET/HEAD/OPTIONS) and writes (everything else), so a flood of writes does not
  lock a client out of reading.
- Requests with a missing or wrong key never get a per-key bucket (that would let anyone create
  unlimited buckets). They are counted per client IP against a separate, smaller limit, which
  also slows down guessing of keys.
- Over the limit: 429 ``rate_limited`` with ``Retry-After``. Allowed responses carry
  ``X-RateLimit-Limit``/``-Remaining``/``-Reset``.
- The counters live in ``RATE_LIMIT_STORAGE_URI`` (``memory://`` or ``redis://``). If the backend
  fails, requests are let through (default) or rejected with 503, see ``RATE_LIMIT_FAIL_OPEN``.
"""
import hashlib
import logging
import time

from flask import Flask, current_app, g, request
from limits import parse
from limits.storage import storage_from_string
from limits.strategies import FixedWindowRateLimiter

from app.core.auth import API_KEY_HEADER, require_api_key
from app.core.config import get_settings
from app.core.errors import RateLimitError, ServiceUnavailableError, UnauthorizedError

logger = logging.getLogger(__name__)

READ_METHODS = {"GET", "HEAD", "OPTIONS"}


class RateLimiter:
    def __init__(self, settings):
        self.enabled = settings.rate_limit_enabled
        self.fail_open = settings.rate_limit_fail_open
        if not self.enabled:
            return
        self.read = parse(settings.rate_limit_read)
        self.write = parse(settings.rate_limit_write)
        self.auth_failures = parse(settings.rate_limit_auth_failures)
        self.storage = storage_from_string(settings.rate_limit_storage_uri)
        self.strategy = FixedWindowRateLimiter(self.storage)

    def _hit(self, item, identity: str, scope: str, count: bool = True) -> bool:
        """Count one request; ``False`` when the limit is exceeded."""
        if count:
            allowed = self.strategy.hit(item, scope, identity)
        else:
            allowed = True
        stats = self.strategy.get_window_stats(item, scope, identity)
        g.rate_limit = {
            "limit": item.amount,
            "remaining": max(0, stats.remaining),
            "reset": int(stats.reset_time),
        }
        return allowed

    def check(self, item, identity: str, scope: str) -> None:
        try:
            allowed = self._hit(item, identity, scope)
        except Exception:
            logger.exception("Rate limiter backend failed")
            if self.fail_open:
                return
            raise ServiceUnavailableError("Rate limiter unavailable")
        if not allowed:
            retry_after = int(g.rate_limit["reset"] - time.time()) + 1
            logger.warning("Rate limit exceeded: scope=%s identity=%s", scope, identity)
            raise RateLimitError("Rate limit exceeded, retry later", retry_after)


def client_ip() -> str:
    # With TRUSTED_PROXY_COUNT > 0 the ProxyFix middleware has already put the real client
    # address into remote_addr; otherwise X-Forwarded-For is ignored.
    return request.remote_addr or "unknown"


def _key_identity() -> str:
    key = request.headers.get(API_KEY_HEADER, "")
    if not key:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        key = token.strip() if scheme.lower() == "bearer" else ""
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def protect(allow_bearer: bool = False) -> None:
    """``before_request`` hook: authenticate, then rate limit."""
    limiter: RateLimiter = current_app.extensions["rate_limiter"]
    try:
        require_api_key(allow_bearer=allow_bearer)
    except UnauthorizedError:
        if limiter.enabled:
            limiter.check(limiter.auth_failures, client_ip(), "auth-failure")
        raise
    if not limiter.enabled:
        return
    if request.method in READ_METHODS:
        limiter.check(limiter.read, _key_identity(), "read")
    else:
        limiter.check(limiter.write, _key_identity(), "write")


def init_rate_limit(app: Flask) -> RateLimiter:
    settings = get_settings()
    limiter = RateLimiter(settings)

    if settings.trusted_proxy_count > 0:
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=settings.trusted_proxy_count)

    app.extensions["rate_limiter"] = limiter

    @app.after_request
    def add_rate_limit_headers(response):
        info = g.get("rate_limit")
        if info:
            response.headers["X-RateLimit-Limit"] = str(info["limit"])
            response.headers["X-RateLimit-Remaining"] = str(info["remaining"])
            response.headers["X-RateLimit-Reset"] = str(info["reset"])
        return response

    if limiter.enabled:
        logger.info(
            "Rate limiting: read=%s write=%s auth_failures=%s storage=%s",
            settings.rate_limit_read, settings.rate_limit_write,
            settings.rate_limit_auth_failures, settings.rate_limit_storage_uri.split("://")[0],
        )
        if settings.rate_limit_storage_uri.startswith("memory://"):
            logger.warning(
                "Rate limit counters are per process (memory://); with several gunicorn "
                "workers the effective limit is higher. Use Redis for shared counters."
            )
    return limiter
