"""initial schema: events, daily_event_stats

Revision ID: 0001
Revises:
Create Date: 2026-12-25
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    event_status = postgresql.ENUM("pending", "processed", "failed", name="event_status")
    op.create_table(
        "events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("source", sa.String(100), nullable=False),
        sa.Column("user_id", sa.String(100)),
        sa.Column("session_id", sa.String(100)),
        sa.Column("payload", postgresql.JSONB, nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("status", event_status, nullable=False, server_default="pending"),
    )
    op.create_index("ix_events_type_occurred_at", "events", ["event_type", "occurred_at"])
    op.create_index("ix_events_user_id", "events", ["user_id"])
    op.create_index("ix_events_status", "events", ["status"])
    op.create_table(
        "daily_event_stats",
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("event_type", sa.String(100), primary_key=True),
        sa.Column("count", sa.BigInteger, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("daily_event_stats")
    op.drop_table("events")
    op.execute("DROP TYPE event_status")
