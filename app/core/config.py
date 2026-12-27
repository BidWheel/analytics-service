from functools import lru_cache

from pydantic import computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "analytics-service"
    environment: str = "local"
    log_level: str = "INFO"

    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_user: str = "postgres"
    postgres_password: str = "postgres"
    postgres_db: str = "analytics_db"

    # Comma-separated list of accepted API keys (several allow key rotation).
    # When empty, every protected endpoint rejects requests (fail closed).
    api_keys: str = ""
    # Limits: whole request body and the serialized JSON `payload` of an event, in bytes.
    max_request_bytes: int = 1024 * 1024
    max_payload_bytes: int = 64 * 1024
    # Event processing retries: total attempts before an event becomes `failed`, and the
    # exponential backoff (base * 2**(attempt-1), capped) between attempts, in seconds.
    event_max_attempts: int = 5
    event_retry_base_delay_seconds: float = 30.0
    event_retry_max_delay_seconds: float = 3600.0
    # A claimed event is leased for this long (its attempt is committed before the processor
    # runs). If the worker dies or hangs, the event is picked up again after the lease, so this is
    # also the delay of crash recovery: keep it short. A live worker needs no long lease: it holds
    # a row lock on the event until its batch commits, and other workers skip locked rows.
    event_lease_seconds: float = 60.0
    # Fresh events (never attempted) are claimed up to this many at once, with one statement and
    # one commit. Events with an earlier unfinished attempt are always claimed one by one, so a
    # "poison" event can still be isolated. 1 = claim every event separately.
    event_claim_batch_size: int = 10
    # Claim transactions use `synchronous_commit = off` (no fsync wait per claim). A claim survives
    # the death of a worker either way; only a crash of Postgres itself can lose the last few
    # claims, and then those events are simply processed again.
    event_claim_async_commit: bool = True
    # Retention: `purge-events` deletes events received more than this many days ago. 90 is a
    # placeholder until it is agreed with the Data Analyst; it must exceed the longest window in
    # which clients may retry (an event_id is free again once its event is deleted).
    event_retention_days: int = 90
    # Deduplication of events sent WITHOUT `event_id`: True = the id is derived from the event
    # content (identical events merge into one), False = a random id (such events are never
    # merged; only a client `event_id` deduplicates). Keep True until consumers agree otherwise,
    # see "Deduplication: decision for consumers" in the README.
    dedup_by_content: bool = True
    # Rate limiting (fixed window, counted per API key; failed authentication per client IP).
    # `memory://` counts per process (every gunicorn worker has its own counters, so the real
    # limit is up to WEB_CONCURRENCY times higher); use `redis://host:6379/0` for shared counters.
    rate_limit_enabled: bool = True
    rate_limit_storage_uri: str = "memory://"
    rate_limit_write: str = "1200/minute"  # POST, PUT, PATCH, DELETE
    rate_limit_read: str = "600/minute"  # GET (including /metrics)
    rate_limit_auth_failures: str = "30/minute"  # wrong or missing API key, per client IP
    # If the limiter backend (Redis) is down: True = let requests through, False = reject (503).
    rate_limit_fail_open: bool = True
    # Number of reverse proxies in front of the API that set X-Forwarded-For. 0 = none: the
    # header is ignored (it would let clients fake their IP). Behind nginx/ALB set 1.
    trusted_proxy_count: int = 0
    # File the `process-events --watch` worker touches on every loop; used by its healthcheck.
    worker_heartbeat_file: str = "/tmp/worker-heartbeat"
    # The `--watch` worker exits (so Docker restarts it) if it makes no progress for this many
    # seconds. Must exceed the slowest batch. 0 disables the watchdog.
    worker_watchdog_timeout: float = 300.0

    @property
    def api_key_list(self) -> list[str]:
        return [key.strip() for key in self.api_keys.split(",") if key.strip()]

    @computed_field
    @property
    def database_url(self) -> str:
        return (
            f"postgresql+psycopg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
