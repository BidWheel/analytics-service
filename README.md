# analytics-service

Collects, stores and processes platform events for business analytics and reporting.

**Stack:** Python 3.11, Flask, SQLAlchemy 2, Pydantic, Alembic, PostgreSQL (`analytics_db`).

## Structure
```
app/
  __init__.py        Flask app factory (create_app)
  api/               routes (health, events)
  core/              config, logging, error handling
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
Health: `GET /health` · Ingest: `POST /events`

## Event processing
`POST /events` stores events as `pending`. The worker command picks them up (oldest first),
runs the processor registered for the event type (if any), increments
`daily_event_stats` (bucketed by UTC day of `occurred_at`) and sets the status to `processed`.
If an event fails, its changes are rolled back and it is marked `failed` (it is not retried
automatically). Rows are claimed with `FOR UPDATE SKIP LOCKED`, so several workers can run
in parallel.
```bash
flask --app wsgi process-events                  # process all pending events and exit (cron)
flask --app wsgi process-events --watch          # long-running worker, polls every 5s
flask --app wsgi process-events --batch-size 500 --limit 10000 --interval 2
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
Compose also starts a `worker` service running `process-events --watch`.

## Migrations
```bash
alembic revision --autogenerate -m "message"
alembic upgrade head
```

## Notes
The initial schema is a draft; it must be confirmed with the Data Analyst
(event types, required payload fields, retention, aggregations).
