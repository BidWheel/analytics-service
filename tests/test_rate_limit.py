import pytest

from app import create_app
from app.core.config import get_settings
from tests.conftest import TEST_API_KEY


def _make_client(monkeypatch, key=TEST_API_KEY, **overrides):
    """App with custom RATE_LIMIT_* / TRUSTED_PROXY_COUNT settings and its own counters."""
    for name, value in overrides.items():
        monkeypatch.setenv(name.upper(), str(value))
    get_settings.cache_clear()
    app = create_app()
    client = app.test_client()
    if key:
        client.environ_base["HTTP_X_API_KEY"] = key
    return client


@pytest.fixture(autouse=True)
def _reset_settings():
    yield
    get_settings.cache_clear()


def test_requests_within_limit_carry_rate_limit_headers(monkeypatch):
    client = _make_client(monkeypatch, rate_limit_read="5/minute")

    response = client.get("/events")

    assert response.status_code == 200
    assert response.headers["X-RateLimit-Limit"] == "5"
    assert response.headers["X-RateLimit-Remaining"] == "4"
    assert int(response.headers["X-RateLimit-Reset"]) > 0


def test_exceeding_the_limit_returns_429_in_the_common_format(monkeypatch):
    client = _make_client(monkeypatch, rate_limit_read="3/minute")

    statuses = [client.get("/events").status_code for _ in range(4)]
    blocked = client.get("/events")

    assert statuses == [200, 200, 200, 429]
    assert blocked.status_code == 429
    assert blocked.get_json()["error"]["code"] == "rate_limited"
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.headers["X-RateLimit-Remaining"] == "0"


def test_reads_and_writes_have_separate_buckets(monkeypatch, valid_event):
    client = _make_client(monkeypatch, rate_limit_read="1/minute", rate_limit_write="1000/minute")

    assert client.get("/events").status_code == 200
    assert client.get("/events").status_code == 429

    assert client.post("/events", json=valid_event).status_code == 201


def test_write_limit_applies_to_post(monkeypatch, valid_event):
    client = _make_client(monkeypatch, rate_limit_write="2/minute")

    codes = [client.post("/events", json=valid_event).status_code for _ in range(3)]

    assert codes == [201, 200, 429]


def test_each_api_key_has_its_own_bucket(monkeypatch):
    client = _make_client(monkeypatch, rate_limit_read="1/minute")
    other = client.application.test_client()
    other.environ_base["HTTP_X_API_KEY"] = "rotated-test-key"

    assert client.get("/events").status_code == 200
    assert client.get("/events").status_code == 429
    assert other.get("/events").status_code == 200


def test_reports_and_metrics_are_limited_too(monkeypatch):
    client = _make_client(monkeypatch, rate_limit_read="2/minute")

    # one shared read bucket per key across /events, /reports and /metrics
    assert client.get("/reports/daily").status_code == 200
    assert client.get("/metrics").status_code == 200
    assert client.get("/events").status_code == 429


def test_health_is_not_limited(monkeypatch):
    client = _make_client(monkeypatch, rate_limit_read="1/minute", key=None)

    assert all(client.get("/health/live").status_code == 200 for _ in range(10))


def test_failed_authentication_is_limited_per_ip(monkeypatch):
    client = _make_client(monkeypatch, key="wrong-key", rate_limit_auth_failures="2/minute")

    codes = [client.get("/events").status_code for _ in range(4)]

    assert codes == [401, 401, 429, 429]


def test_failed_authentication_does_not_use_the_key_bucket(monkeypatch):
    anon = _make_client(monkeypatch, key=None, rate_limit_auth_failures="1/minute",
                        rate_limit_read="1000/minute")
    good = anon.application.test_client()
    good.environ_base["HTTP_X_API_KEY"] = TEST_API_KEY

    assert anon.get("/events").status_code == 401
    assert anon.get("/events").status_code == 429
    assert good.get("/events").status_code == 200  # a valid key is not hurt by the failures


def test_can_be_disabled(monkeypatch):
    client = _make_client(monkeypatch, rate_limit_enabled="false", rate_limit_read="1/minute")

    codes = [client.get("/events").status_code for _ in range(5)]

    assert codes == [200] * 5
    assert "X-RateLimit-Limit" not in client.get("/events").headers


def test_forwarded_for_is_ignored_without_trusted_proxy(monkeypatch):
    client = _make_client(monkeypatch, key="wrong-key", rate_limit_auth_failures="1/minute")

    first = client.get("/events", headers={"X-Forwarded-For": "1.1.1.1"})
    spoofed = client.get("/events", headers={"X-Forwarded-For": "2.2.2.2"})

    assert (first.status_code, spoofed.status_code) == (401, 429)


def test_forwarded_for_is_used_behind_a_trusted_proxy(monkeypatch):
    client = _make_client(
        monkeypatch, key="wrong-key", rate_limit_auth_failures="1/minute", trusted_proxy_count=1
    )

    first = client.get("/events", headers={"X-Forwarded-For": "1.1.1.1"})
    again = client.get("/events", headers={"X-Forwarded-For": "1.1.1.1"})
    other_ip = client.get("/events", headers={"X-Forwarded-For": "2.2.2.2"})

    assert (first.status_code, again.status_code, other_ip.status_code) == (401, 429, 401)


def _break_backend(client):
    limiter = client.application.extensions["rate_limiter"]

    def boom(*args, **kwargs):
        raise ConnectionError("redis is down")

    limiter.strategy.hit = boom


def test_backend_failure_lets_requests_through_by_default(monkeypatch):
    client = _make_client(monkeypatch)
    _break_backend(client)

    assert client.get("/events").status_code == 200


def test_backend_failure_rejects_when_fail_closed(monkeypatch):
    client = _make_client(monkeypatch, rate_limit_fail_open="false")
    _break_backend(client)

    response = client.get("/events")

    assert response.status_code == 503
    assert response.get_json()["error"]["code"] == "service_unavailable"


def test_invalid_limit_string_fails_at_startup(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_READ", "lots")
    get_settings.cache_clear()

    with pytest.raises(ValueError):
        create_app()
