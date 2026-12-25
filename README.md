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
  services/          event processing structure (no business logic yet)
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

## Migrations
```bash
alembic revision --autogenerate -m "message"
alembic upgrade head
```

## Notes
The initial schema is a draft; it must be confirmed with the Data Analyst
(event types, required payload fields, retention, aggregations).
