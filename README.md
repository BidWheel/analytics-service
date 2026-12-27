# analytics-service

Collects, stores and processes platform events for business analytics and reporting.

**Stack:** Python 3.11, Flask, SQLAlchemy 2, Pydantic, Alembic, PostgreSQL (`analytics_db`).

## Structure
```
app/
  __init__.py        Flask app factory (create_app)
  api/               routes (health, events)
  core/              config, logging, error handling, API-key auth
  db/                engine/session, declarative base
  models/            ORM models (events, daily_event_stats)
  schemas/           Pydantic schemas
  services/          event ingestion and processing (daily aggregation)
  cli.py             Flask CLI commands (process-events)
alembic/             migrations
wsgi.py              WSGI entrypoint
```

## Setup
```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
alembic upgrade head
flask --app wsgi run --debug --port 8000
```
Health: `GET /health/live`, `GET /health/ready` (alias `GET /health`) · Ingest: `POST /events` ·
Read: `GET /events`, `GET /events/<id>` · Report: `GET /reports/daily` · Metrics: `GET /metrics`

## API changes for consumers
Behaviour that differs from earlier versions; clients must be updated:
- `X-API-Key` is required for `/events` and `/reports`; `occurred_at` must carry a timezone;
  unknown fields in `POST /events` are rejected with `422`.
- **`last_error` was removed** from the event representation (`GET /events`, `GET /events/<id>`,
  `POST /events/<id>/retry`); use **`last_error_type`** (exception class name only).
- **A repeated `POST /events` returns `200`, not `201`**, with the already stored event (also for
  events sent without `event_id`, see below). Only the first, new event gives `201`. Treat both as
  success. A reused `event_id` with different content gives `409`.
- A repeated `POST /events` (`200`) now carries the header `X-Deduplicated`: `event_id` (matched by
  the client's id) or `content` (merged with an identical event that was sent without `event_id`).
  Log it to see how often events are merged, see "Deduplication: decision for consumers".
- `POST /events/<id>/retry` is idempotent: `200` for `failed` and already `pending` events, `409`
  for `processed`.
- `process-events` prints an extra `retried=N`; events that used to fail at once are now retried.
- **Rate limiting**: clients can now get `429` (with `Retry-After`) on `/events`, `/reports` and
  `/metrics`, see "Rate limiting". Back off and retry.

- **New `processing` field** (boolean) on events: `true` means a worker is handling the event
  right now (it holds a live lease). `next_retry_at` now means only "a retry is scheduled for
  this time". It used to double as the lease end, so a `pending` event with a future
  `next_retry_at` could be either. Now `processing: true` = being processed, `next_retry_at` set
  = waiting for a retry. Apply migration `0004` before deploying the new code.

## Authentication
`/events` and `/reports` require an API key in the `X-API-Key` header (`/health*` is public).
Keys are configured with `API_KEYS` (comma-separated, so keys can be rotated without downtime).
A missing/invalid key gives `401` (`unauthorized`) in the common error format. If `API_KEYS` is
empty, every protected request is rejected (fail closed). Generate a key with
`python -c "import secrets; print(secrets.token_urlsafe(32))"` and always use HTTPS in production.

`GET /metrics` also requires a key (`X-API-Key`, or `Authorization: Bearer <key>` for scrapers
that cannot send custom headers; the bearer form is accepted on `/metrics` only).

## Rate limiting
Protected endpoints (`/events`, `/reports`, `/metrics`; not `/health*`) are rate limited so one
client cannot flood the API and the database. Fixed windows, counted per API key (a hash of it is
used, never the key):

| bucket | applies to | default (`.env`) |
|---|---|---|
| read | `GET`/`HEAD`/`OPTIONS`, shared by `/events`, `/reports`, `/metrics` | `RATE_LIMIT_READ=600/minute` |
| write | `POST` (and other methods), e.g. `POST /events`, `POST /events/<id>/retry` | `RATE_LIMIT_WRITE=1200/minute` |
| auth failures | missing or wrong key, counted **per client IP** | `RATE_LIMIT_AUTH_FAILURES=30/minute` |

Reads and writes have separate buckets, so a burst of writes does not block reading. Requests
with a bad key never create a per-key bucket (otherwise anyone could create unlimited buckets);
the per-IP failure limit also slows down key guessing. Limits are written as `N/second`,
`N/minute`, `N/hour`, `N/day`; an invalid value stops the app at startup.

- Over the limit: `429` `rate_limited` in the common error format, with `Retry-After` (seconds).
  Allowed responses carry `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`
  (Unix time). Clients should back off on `429` and retry after `Retry-After`; ingestion is
  idempotent, so the retry is safe.
- Fixed windows allow a burst of up to twice the limit around a window boundary.
- **Where the counters live** (`RATE_LIMIT_STORAGE_URI`):
  - `memory://` (default, nothing extra to run): counters are **per process**. With
    `WEB_CONCURRENCY` gunicorn workers, and more so with several containers, the effective limit
    is the configured one multiplied by that number, and counters reset on restart. A warning is
    logged at startup. Fine for one container as a safety net.
  - `redis://host:6379/0`: shared and exact across all workers and containers. In compose:
    `docker compose --profile redis up` and set `RATE_LIMIT_STORAGE_URI=redis://redis:6379/0`.
    If Redis is down, requests are let through (`RATE_LIMIT_FAIL_OPEN=true`, default: an
    outage of the limiter should not take ingestion down) or rejected with `503`
    (`RATE_LIMIT_FAIL_OPEN=false`); the error is logged either way.
- **Behind a reverse proxy / load balancer** every request seems to come from the proxy, which
  would put all failed-auth requests into one bucket. Set `TRUSTED_PROXY_COUNT` to the number of
  proxies that append to `X-Forwarded-For` (1 for a single nginx/ALB) and the real client address
  is used. Keep it `0` (default) when the API is exposed directly: `X-Forwarded-For` is then
  ignored, because a client could fake it to get a fresh bucket. If you have a proxy or API
  gateway, it can also enforce limits before requests reach the app (e.g. nginx `limit_req`);
  this app-level limit is then a second line of defence.
- `RATE_LIMIT_ENABLED=false` turns everything off. Limits are generous defaults: tune them to
  the real traffic of your busiest client (a scraper needs few requests, an ingesting client
  more; set `RATE_LIMIT_WRITE` accordingly or batch events on the client).

## Metrics
`GET /metrics` (Prometheus text format) reports the state of the processing queue. The values are
read from the `events` table on every scrape, so they are right whichever process (any gunicorn
worker, any event worker) changed the data, and no extra dependency or shared state is needed.

| metric (gauge) | meaning |
|---|---|
| `analytics_events_pending` | all `pending` events (ready + processing + retry scheduled) |
| `analytics_events_ready` | pending events a worker could take right now: the queue depth |
| `analytics_events_processing` | pending events leased by a worker (`processing: true` in the API) |
| `analytics_events_retry_scheduled` | pending events waiting for their retry backoff |
| `analytics_events_failed` | events in `failed` (needs attention: `retry-failed` / `POST /events/<id>/retry`) |
| `analytics_oldest_ready_event_age_seconds` | processing lag: age of the oldest ready event, `0` if none |

Notes:
- The lag ignores leased and retry-scheduled events: a lagging queue means events are ready but
  nobody takes them (workers stopped, too few, too slow). A growing `failed` or
  `retry_scheduled` points at failing processing instead.
- `processed` events are deliberately not counted: that count would scan the ever-growing table
  on each scrape. `pending` is served by the partial index `ix_events_pending_queue`, `failed`
  by `ix_events_status`. Totals per day are in `GET /reports/daily`.
- No error text or event data is exposed. If the database is down the scrape fails (`500`).
- Not covered yet: HTTP request metrics and per-run worker counters (the worker has no HTTP
  port); events per second can be derived from the growth of the other series.

Prometheus scrape config (the key is a secret, keep it in a file):
```yaml
scrape_configs:
  - job_name: analytics-service
    metrics_path: /metrics
    authorization: {type: Bearer, credentials_file: /etc/prometheus/analytics_api_key}
    static_configs: [{targets: ["api:8000"]}]
```
Suggested alerts: `analytics_events_failed > 0` for 5m; `analytics_oldest_ready_event_age_seconds
> 300` for 5m (workers stalled or too slow); `analytics_events_ready` growing for 15m.

## Event validation
`POST /events` body (unknown fields are rejected with `422`):

| field | rules |
|---|---|
| `event_id` | optional UUID, the idempotency key (derived from the content if omitted, see below) |
| `event_type`, `source` | required, 1-100 chars |
| `user_id`, `session_id` | optional, 1-100 chars |
| `payload` | optional JSON object, at most `MAX_PAYLOAD_BYTES` (default 65536) when serialized as UTF-8 |
| `occurred_at` | required ISO datetime **with timezone** (`Z` or `+02:00`); naive values give `422` |

The whole request body is limited to `MAX_REQUEST_BYTES` (default 1 MiB), larger requests get `413`.
```bash
curl -X POST localhost:8000/events -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"event_type": "click", "source": "web", "occurred_at": "2026-12-25T10:00:00Z"}'
```

### Idempotent ingestion
Send a client-generated `event_id` (UUID) to make retries safe: it becomes the event `id`, and
the insert is `ON CONFLICT DO NOTHING`, so a retry (even a concurrent one) never creates a
duplicate or double-counts in reports.
- first request: `201` with the stored event;
- retry with the same `event_id` and the same content: `200` with the already stored event;
- same `event_id` but different content: `409` (`conflict`), nothing is changed.

Without `event_id` the server derives the id from the event content (`event_type`, `source`,
`user_id`, `session_id`, `payload` and the instant `occurred_at`, normalised to UTC), so a blind
retry of an identical event is still deduplicated (`200` with the stored event). Two events are
different only if at least one of these fields differs, so if you really need to store two
identical events, send a distinct `event_id` for each.

Limitations of the content-based deduplication:
- It can merge two genuinely different events that agree on all fields down to the microsecond of
  `occurred_at` (unlikely for clicks and the like, but possible). Only a client-generated
  `event_id` is a reliable guarantee; **send one whenever events can be identical**.
- The two modes are independent: an event sent with `event_id` and the same event sent without
  it get different ids and are **stored twice**. Pick one mode per event source and keep to it.

Every `200` on `POST /events` has the header `X-Deduplicated: event_id` or `content`, so a client
can see whether (and why) nothing new was stored. `201` has no such header.

### Deduplication: decision for consumers
**Decided (2026-12-27): phased path.** Now the behaviour is unchanged (`DEDUP_BY_CONTENT=true`):
identical events without `event_id` are merged, visible through the `X-Deduplicated: content`
header. Consumers are asked to log that header and to start sending `event_id`; once every
consumer does, `event_id` becomes mandatory (`422` without it) in a separate release. Setting
`DEDUP_BY_CONTENT=false` is **not** the plan: events without `event_id` would never be merged, so
blind retries create duplicates and inflate reports (requests with `event_id` stay idempotent
either way). Do not switch it. The options, the questions for each consumer and the decision log
are in [`docs/dedup-consumer-decision.md`](docs/dedup-consumer-decision.md). Changing the setting
does not re-id events that are already stored.

## Reading data
All list endpoints are paginated with `page` (default 1) and `page_size` (default 50, max 200)
and return `{"items": [...], "pagination": {"page", "page_size", "total", "pages"}}`.
Invalid or unknown query parameters give `422` in the common error format.

### Keyset (cursor) pagination of `GET /events`
Offset pagination gets slower the deeper the page (the database walks and discards all skipped
rows) and counts all matching rows on every request. For large tables, or to export everything,
use a cursor instead of `page`:
- Start with `GET /events?cursor=&page_size=200` (an empty `cursor` means "from the newest").
- The response is `{"items": [...], "pagination": {"page_size", "has_more", "next_cursor"}}`.
  While `has_more` is `true`, send `next_cursor` as `cursor` to get the next page; it is `null`
  on the last page. There is no `total`.
- The cursor is opaque (the sort key `(occurred_at, id)` of the last event, base64url). Treat it
  as a string. A malformed one gives `422`; `cursor` cannot be combined with `page`.
- The cost per page is constant (index `ix_events_occurred_at_id`, no sort), and events inserted
  while you walk do not shift or repeat the pages you have not read yet. Filters work as usual;
  keep the same filters for the whole walk.
- Offset responses of `GET /events` now also carry `pagination.next_cursor`, so a client can read
  the first page by offset and continue by cursor.
- Needs migration `0005`. `GET /reports/daily` stays offset-paginated: it has one row per day and
  event type, which stays small.

`GET /events` — newest first (by `occurred_at`). Optional filters: `event_type`, `source`,
`user_id`, `session_id`, `status` (`pending|processed|failed`), `occurred_from` (inclusive) and
`occurred_to` (exclusive); the latter two are timezone-aware ISO datetimes (URL-encode `+`,
e.g. `2026-12-25T00:00:00Z`).

`GET /events/<id>` — a single event (`404` if it does not exist).

`GET /reports/daily` — rows of `daily_event_stats` (`day`, `event_type`, `count`) ordered by day.
Optional: `date_from`, `date_to` (inclusive, `YYYY-MM-DD`, UTC days), `event_type`. The response
also contains `totals` (`count` and `by_event_type`) for the whole period, not just the page.
Only processed events are counted, so run the worker first.
```bash
curl -H "X-API-Key: $API_KEY" "localhost:8000/events?event_type=click&status=processed&page=2&page_size=20"
curl -H "X-API-Key: $API_KEY" "localhost:8000/reports/daily?date_from=2026-12-01&date_to=2026-12-31"
```

## Retention
The `events` table grows without bound, so old events are removed by a command meant to run from
a scheduler (cron, Kubernetes CronJob, ...), e.g. daily:
```bash
flask --app wsgi purge-events --dry-run                 # how many would go
flask --app wsgi purge-events                           # delete (older than EVENT_RETENTION_DAYS)
flask --app wsgi purge-events --older-than-days 30 --batch-size 500 --include-failed
```
It prints `deleted=N older_than_days=D`.
- **Retention period:** `EVENT_RETENTION_DAYS` (default **90**, `--older-than-days` overrides).
  90 is a placeholder: the real value has to be agreed with the Data Analyst.
- Age is measured from `received_at` (when the service stored the event), not `occurred_at`, so a
  late-arriving event is not deleted the moment it arrives.
- Only `processed` events are deleted. `pending` events never are (they are not counted yet);
  `failed` ones are kept for investigation unless `--include-failed` is given.
- `daily_event_stats` is **not** touched: it is the compact long-term aggregate, so reports stay
  correct after the raw events are gone. Only the detail (`GET /events`) disappears.
- Deletion is done in batches (`--batch-size`, default 1000), each in its own committed
  transaction, oldest first, skipping rows locked by others (the next run catches them). An
  interrupted run keeps what it already deleted, and it does not block ingestion or the workers.
- **Interaction with deduplication:** once an event is deleted, its `event_id` (and its content
  hash id) is free again, and a late retry of it would be stored as a new event and counted a
  second time. Keep the retention period longer than the longest window in which any client
  can retry.
- Index `ix_events_received_at` (migration `0005`) serves the purge. On a huge production table
  create the new indexes with `CREATE INDEX CONCURRENTLY` first.

## Event processing
`POST /events` stores events as `pending`. The worker command picks them up (oldest first),
runs the processor registered for the event type (if any), increments
`daily_event_stats` (bucketed by UTC day of `occurred_at`) and sets the status to `processed`.
Rows are claimed with atomic statements
(`UPDATE ... WHERE id = (SELECT ... ORDER BY received_at, id LIMIT 1 FOR UPDATE SKIP LOCKED)`),
so several workers can run in parallel: each one gets different events and a worker never waits
for a row another worker is claiming (there is no shared candidate list to compete over).

**Hybrid claiming** keeps the cost of the attempt guarantee low (see "Poison events" below):
- Fresh events (`attempts = 0`) are claimed in groups of `EVENT_CLAIM_BATCH_SIZE` (default 10,
  `--claim-batch-size`) with one statement and one commit; the whole group is charged its first
  attempt and leased together. The worker locks the group's rows right away, so a live worker's
  events are protected from other workers as before.
- An event that already has an unfinished attempt (a retry, or one left by a crashed worker) is
  never grouped: it is claimed alone. So if a group of fresh events hangs or kills a worker, they
  are retried one by one afterwards and the event that really hangs is isolated; the others only
  lose one attempt of their budget. The worker starts every batch with a single claim (strict queue
  order, so due retries are not starved by fresh events) and switches to groups once the queue head
  is a fresh event.
- Claim transactions use `synchronous_commit = off` (`EVENT_CLAIM_ASYNC_COMMIT`, default on): no
  wait for the WAL flush per claim. A claim survives the death of a worker; only a crash of
  PostgreSQL itself can lose the last claims, and then those events are simply processed again.
- On a graceful stop, events claimed ahead but not started are handed back untouched
  (`attempts = 0`, no lease).

Measured with `scripts/bench_workers.py` (real worker processes, 3000 events, PostgreSQL 16 in
Docker on a laptop; every run verified: each event processed once, statistics exact):

| workers | claim batch | commit | events/s |
|---|---|---|---|
| 1 | 1 (old behaviour) | sync | 76 |
| 1 | 1 | async | 78 |
| 1 | 10 | async | 216 |
| 1 | 50 | async | 257 |
| 4 | 1 (old behaviour) | sync | 246 |
| 4 | 1 | async | 250 |
| 4 | 10 | async | 723 |
| 4 | 50 | async | 834 |

Grouping is what pays off (about 3x); `synchronous_commit = off` helped only 3-5% here, more on
slower disks. Workers scale almost linearly (4 workers: 3.3x) and share the work evenly. Numbers
depend heavily on hardware: run the script against your own database:
```bash
python scripts/bench_workers.py --events 5000 --workers 1 4   # uses its own DB analytics_bench
```
A larger `EVENT_CLAIM_BATCH_SIZE` means more events lose an attempt when a worker crashes.

Stats are aggregated per batch: the worker counts the processed events of a batch in memory and
writes one upsert per `(day, event_type)` key, in sorted key order, in the same transaction as the
status updates. Every worker locks the `daily_event_stats` rows in the same order, so concurrent
workers wait for each other briefly instead of deadlocking, and a batch touches each row once.

If writing a batch fails (statistics upsert or commit), the whole batch is rolled back so that
statuses and counters never disagree. Each event of that batch is then charged one attempt in a
new transaction (`attempts`, `last_error`, backoff), exactly like any other failed attempt, so a
persistent failure ends in `failed` after `EVENT_MAX_ATTEMPTS` instead of looping forever. A batch
error is never treated as permanent (even `IntegrityError`/`DataError`), because it says nothing
about the events themselves: healthy events are retried, never failed at once. Every
rollback is logged (`Batch rolled back (N events, failure #K in this run)`).

### Retries and error accounting
Every attempt is recorded on the event: `attempts`, `last_error` (`ExcType: message`, truncated
to 2000 chars), `last_attempt_at`, `next_retry_at` (when a scheduled retry may start) and
`lease_expires_at` (until when a worker holds the event while it runs). The two time fields are
never set together: a claim clears `next_retry_at` and sets the lease, a failed attempt clears the
lease and sets `next_retry_at`.

The API returns `attempts`, `last_error_type` (only the exception class name, e.g.
`OperationalError`), `next_retry_at` and `processing` (`true` while the lease is live, so a
client can tell an event being processed from one waiting for a retry; the lease time itself is
internal). The error **message** can contain SQL, parameters, hosts
or paths, so it is never exposed by the API: read `events.last_error` in the database or the
application logs instead.
- A failed attempt rolls back its changes; the event stays `pending` and is retried after an
  exponential backoff: `EVENT_RETRY_BASE_DELAY_SECONDS * 2^(attempt-1)`, capped at
  `EVENT_RETRY_MAX_DELAY_SECONDS` (defaults: 30s, 1h). The worker skips events until due.
- After `EVENT_MAX_ATTEMPTS` attempts (default 5) the event becomes `failed` and is no longer
  retried automatically. Find them with `GET /events?status=failed`.
- Permanent errors skip the retries: if a processor raises
  `app.services.event_processing.PermanentError` (e.g. the event is invalid), or the database
  raises `DataError`/`IntegrityError`, the event becomes `failed` on the first attempt instead of
  using up the whole attempt budget. All other exceptions are treated as transient.
- A successful attempt clears `last_error`; stats are counted only once, on success.
- **Poison events (a processor that hangs or kills the worker).** The attempt is counted *before*
  the processor runs: right before each event the worker claims it with an atomic `UPDATE` in its
  own committed transaction (`attempts += 1`, and a lease: `lease_expires_at = now +
  EVENT_LEASE_SECONDS`, default 60). If the worker is then killed (e.g. by the watchdog), the
  rolled-back batch transaction cannot lose the attempt, and the leased event does not sit at the
  head of the queue. After the lease it is claimed again, so the lease is the delay of crash
  recovery (a one-off crash costs about a minute); once all `EVENT_MAX_ATTEMPTS` attempts
  were started without an outcome, it becomes `failed` with `last_error` starting with
  `WorkerLost` and the processor is not run again. Only the event that was running is charged:
  its batch neighbours are not. The lease does not have to exceed the time one event takes: while
  a worker is alive it holds a row lock on the event until its batch commits, and other workers
  skip locked rows (`SKIP LOCKED`), so a slow event is never taken twice. The lock is gone only
  when the worker's connection is (crash, kill), which is exactly when the lease should expire.
  A custom processor cannot release that lock: it receives a session wrapper
  (`ProcessorSession`) whose `commit()`, `rollback()`, `close()`, `begin()`, `reset()`,
  `invalidate()` and `expunge_all()` raise `PermanentError`. Such an event becomes `failed` at
  once (no retries, its writes are rolled back, neighbours in the batch are unaffected). Use
  `db.flush()` and `db.begin_nested()` (savepoints) instead; everything else on the session works
  as usual. A processor that opens its *own* connection or session is outside this guard, but it
  does not touch the worker's lock either.
  Processing is at-least-once: after a crash, the events of the interrupted batch that were
  already done are processed again, so custom processors should be idempotent.
- Re-queue `failed` events (fresh attempt budget, `last_error` kept until the next attempt):
```bash
flask --app wsgi retry-failed                       # all failed events
flask --app wsgi retry-failed --event-type click --limit 100
flask --app wsgi retry-failed --event-id <uuid>     # repeatable
curl -X POST localhost:8000/events/<id>/retry -H "X-API-Key: $API_KEY"   # 200 if re-queued or already pending, 409 if processed
```
`process-events` prints `processed=N retried=N failed=N` (`retried` = retries scheduled,
`failed` = gave up).
```bash
flask --app wsgi process-events                  # process all pending events and exit (cron)
flask --app wsgi process-events --watch          # long-running worker, polls every 5s
flask --app wsgi process-events --batch-size 500 --limit 10000 --interval 2
flask --app wsgi process-events --claim-batch-size 50   # fresh events claimed 50 at a time
```

## Linting
```bash
pip install -r requirements-dev.txt
flake8
```
Config is in `.flake8` (max line length 100, migrations excluded).

## Tests
Tests (pytest) run against a real PostgreSQL, in a separate database that is **never** the
dev one: `analytics_test` by default (override with `TEST_POSTGRES_DB`). The database is
created automatically; tables are created/dropped by the test session. Connection settings
come from the usual `POSTGRES_*` variables / `.env`.
```bash
pip install -r requirements-dev.txt
docker run -d --name analytics-test-db -e POSTGRES_PASSWORD=postgres -p 5433:5432 postgres:16-alpine
POSTGRES_PORT=5433 pytest      # PowerShell: $env:POSTGRES_PORT='5433'; pytest
```

## Docker
```bash
cp .env.example .env
docker compose up --build
```
Compose runs a one-off `migrate` service (`alembic upgrade head`) first; `api` and `worker`
start only after it completes successfully. The `worker` service runs `process-events --watch`;
it needs only the database and the migrations, not the `api`.

Health endpoints: `GET /health/live` (liveness, never touches the database) and
`GET /health/ready` (readiness, runs `SELECT 1`, `503` when the database is unavailable);
`GET /health` is kept as an alias of `/health/ready`. The image `HEALTHCHECK` uses `/health/live`,
because restarting a healthy API does not fix a database outage. Point load-balancer or
orchestrator **readiness** probes at `/health/ready` and **liveness** probes at `/health/live`.

The `worker` service has a healthcheck too: the `--watch` loop touches a heartbeat file
(`WORKER_HEARTBEAT_FILE`, default `/tmp/worker-heartbeat`) on every iteration and after every
processed event and batch (so neither a long run over a big queue nor one slow batch is
mistaken for a hang), and
`flask --app wsgi worker-health` exits `1` if it is missing or older than
`WORKER_HEARTBEAT_MAX_AGE` seconds (default 60; `--max-age` overrides it for a manual run).
The check lives in one place, `app/worker_health.py` (standard library only), which the CLI
imports as `app.worker_health`. The compose healthcheck runs it by file path
(`python app/worker_health.py`, not `python -m app.worker_health`, which would import the `app`
package and Flask first) instead of `flask worker-health`, because every 30 s
the latter would start a full Flask process and import the whole app. Both use the same code and
the same threshold, so they cannot drift apart: to change the limit, set
`WORKER_HEARTBEAT_MAX_AGE` (it is read from `.env`).
It detects a hung or dead loop, not a database outage (failing iterations still count).
In compose `/tmp` of the worker is a `tmpfs`, so the heartbeat file is wiped on every container
restart and a stale file from a previous run cannot make a worker that fails at startup look
healthy. If you change `WORKER_HEARTBEAT_FILE`, keep it on a tmpfs path too.

**Graceful stop.** `SIGTERM`/`SIGINT` (e.g. `docker stop`) make the `--watch` worker stop promptly
even in the middle of a long run over a big queue: the stop flag is checked before every batch and
before every event. The event being processed is finished, the work already done in the current
batch is committed, and the worker exits. Events that were not started stay `pending` and are not
charged an attempt, so the next worker picks them up. An event whose processor itself takes longer
than Docker's stop grace period (10 s by default) is still killed; raise `stop_grace_period` for
the `worker` service if you have such processors. The idle wait between polls is interrupted by the
signal as well.

**Idle polling and `--interval`.** While the worker waits between polls it still beats (heartbeat
file and watchdog) every second, so `--interval` may be larger than `WORKER_WATCHDOG_TIMEOUT` or
`WORKER_HEARTBEAT_MAX_AGE` without an idle worker being killed or reported `unhealthy`.

`api` and `worker` have `restart: unless-stopped` in `docker-compose.yml`, so a crashed process
(or a container that exited) is started again. Docker Compose only *reports* the `unhealthy`
status; it does **not** restart a container that is running but unhealthy. So the worker has a
built-in watchdog (`app/watchdog.py`): a thread that makes the `--watch` process exit with code 1
if the loop made no progress (no iteration start, no finished event and no finished batch) for
`WORKER_WATCHDOG_TIMEOUT` seconds (default 300, `0` disables it). `restart: unless-stopped` then
starts it again, with no orchestrator, helper container or `docker.sock` access. Keep the timeout
above the duration of your slowest single event (progress is reported after every event),
and above `WORKER_HEARTBEAT_MAX_AGE`, so the healthcheck reports the problem first. The `api`
container has no such watchdog: for a hung API use an orchestrator (Kubernetes liveness probes,
Docker Swarm) or a helper such as `willfarrell/autoheal`.

Gunicorn is configured in `gunicorn.conf.py`;
tune it with environment variables: `WEB_CONCURRENCY` (workers, default 2), `GUNICORN_THREADS`
(2), `GUNICORN_TIMEOUT` (30 s), `GUNICORN_GRACEFUL_TIMEOUT` (30 s), `GUNICORN_KEEPALIVE` (5 s),
`GUNICORN_MAX_REQUESTS` (1000, +`GUNICORN_MAX_REQUESTS_JITTER` 100) and `GUNICORN_BIND`.
Access and error logs go to stdout/stderr.

## Migrations
The application image does **not** run migrations on start: with several replicas that would
race. Apply them as a separate deploy step, once per release, *before* rolling out the new version:
```bash
alembic revision --autogenerate -m "message"   # create a migration
alembic upgrade head                            # deploy step (or: docker compose run --rm migrate)
```
Keep migrations backward compatible with the previous app version (add before use, remove after).

Migration `0003` adds the partial index `ix_events_pending_queue (received_at, id) WHERE
status = 'pending'`, which serves the worker's claim query (pending events, oldest first). It
only contains events still in the queue, so it stays small however many are processed. On a large
production table create it with `CREATE INDEX CONCURRENTLY` first to avoid blocking writes.

## CI/CD
GitHub Actions (`.github/workflows/`):
- `ci.yml` (push to `main` or `develop`, pull requests): `lint` (flake8), `test` (pytest against a Postgres
  service), `migrations` (`upgrade head` -> `downgrade base` -> `upgrade head` on an empty DB)
  and `docker` (image build, after the other jobs pass).
- `deploy.yml` (manual, choose `staging` or `production`), three jobs in order:
  1. `build` builds the image and pushes it to GitHub Container Registry
     (`ghcr.io/<owner>/<repo>`, lowercased) with the built-in `GITHUB_TOKEN`; no extra secrets.
     Tags: immutable `sha-<full commit sha>` and the moving `<environment>` tag. Layers are cached
     in the GitHub Actions cache. It runs first, so a broken build stops the deploy before the DB
     is touched.
  2. `migrate` applies migrations (needs `build`); one run per environment at a time.
  3. `deploy` runs only if both succeeded and gets the image as an immutable `name@digest`
     reference. **The rollout itself is still a placeholder** (it prints the image and a
     warning): the target platform (SSH + Compose, Kubernetes, ECS, ...) is not chosen. Replace
     the step with the real command; the comments in the workflow show examples.
  Set the `POSTGRES_*` secrets in the GitHub environments (`staging`, `production`). If the
  repository's package visibility is private, the server or cluster needs credentials to pull
  from GHCR. The first push creates the package; if the organization restricts it, allow the
  repository in the package settings ("Manage Actions access").

## Notes
The initial schema is a draft; it must be confirmed with the Data Analyst
(event types, required payload fields, retention, aggregations).
