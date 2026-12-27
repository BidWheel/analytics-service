import enum
import uuid
from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, Enum, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class EventStatus(str, enum.Enum):
    pending = "pending"
    processed = "processed"
    failed = "failed"


class Event(Base):
    """Raw platform event as received (initial schema, to be refined with the Data Analyst)."""

    __tablename__ = "events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    source: Mapped[str] = mapped_column(String(100), nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(100))
    session_id: Mapped[str | None] = mapped_column(String(100))
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    status: Mapped[EventStatus] = mapped_column(
        Enum(EventStatus, name="event_status"),
        nullable=False,
        default=EventStatus.pending,
        server_default=EventStatus.pending.value,
    )
    # Processing bookkeeping: every attempt counts; a failed attempt keeps the event pending
    # (with next_retry_at set) until the attempts are exhausted, then it becomes failed.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the next attempt may start (backoff); set only while a retry is scheduled.
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # While in the future the event is claimed by a worker (being processed); other workers skip it.
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index("ix_events_type_occurred_at", "event_type", "occurred_at"),
        Index("ix_events_user_id", "user_id"),
        Index("ix_events_status", "status"),
        # Keyset pagination of GET /events (newest first = this index read backwards).
        Index("ix_events_occurred_at_id", "occurred_at", "id"),
        # Retention purge: oldest received first.
        Index("ix_events_received_at", "received_at"),
        # Worker queue: matches the claim query (pending, oldest first). Partial, so it stays
        # small and is not touched by events that are processed or failed.
        Index(
            "ix_events_pending_queue", "received_at", "id",
            postgresql_where=text("status = 'pending'"),
        ),
    )


class DailyEventStat(Base):
    """Aggregated counts per day/event type, filled by the processing layer."""

    __tablename__ = "daily_event_stats"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    event_type: Mapped[str] = mapped_column(String(100), primary_key=True)
    count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
