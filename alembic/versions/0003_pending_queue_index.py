"""partial index for the worker queue (pending events, oldest first)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-26
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_events_pending_queue",
        "events",
        ["received_at", "id"],
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_events_pending_queue", table_name="events")
