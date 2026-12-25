"""Test setup: the app is pointed at a dedicated Postgres database (never the dev one).

Connection settings come from the usual POSTGRES_* variables (or .env); only the
database name is overridden with TEST_POSTGRES_DB (default: analytics_test).
The database is created automatically if it does not exist.
"""
import os

TEST_DB_NAME = os.environ.get("TEST_POSTGRES_DB", "analytics_test")
# Must happen before app modules are imported: the engine is built at import time.
os.environ["POSTGRES_DB"] = TEST_DB_NAME
TEST_API_KEY = "test-api-key"
os.environ["API_KEYS"] = f"{TEST_API_KEY},rotated-test-key"
os.environ["MAX_PAYLOAD_BYTES"] = "1000"
os.environ["MAX_REQUEST_BYTES"] = "5000"

import pytest  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app import create_app  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402
from app import models  # noqa: E402,F401  (registers tables on Base.metadata)


def _ensure_database_exists() -> None:
    settings = get_settings()
    assert settings.postgres_db == TEST_DB_NAME
    admin_url = engine.url.set(database="postgres")
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": TEST_DB_NAME},
            ).scalar()
            if not exists:
                conn.execute(text(f'CREATE DATABASE "{TEST_DB_NAME}"'))
    finally:
        admin_engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def database():
    _ensure_database_exists()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture(autouse=True)
def clean_tables(database):
    yield
    SessionLocal.remove()
    with database.begin() as conn:
        conn.execute(text("TRUNCATE TABLE events, daily_event_stats"))


@pytest.fixture
def app():
    app = create_app()
    app.config.update(TESTING=False)  # keep production error handling (no exception propagation)
    return app


@pytest.fixture
def client(app):
    """Authenticated client (sends a valid API key with every request)."""
    client = app.test_client()
    client.environ_base["HTTP_X_API_KEY"] = TEST_API_KEY
    return client


@pytest.fixture
def anon_client(app):
    """Client without credentials."""
    return app.test_client()


@pytest.fixture
def db_session(database):
    """Independent session for assertions (not the app's thread-scoped one)."""
    session = Session(bind=database)
    yield session
    session.close()


@pytest.fixture
def valid_event():
    return {
        "event_type": "page_view",
        "source": "web",
        "user_id": "user-1",
        "session_id": "sess-1",
        "payload": {"url": "/home", "tags": ["a", "b"]},
        "occurred_at": "2026-12-25T10:00:00+00:00",
    }
