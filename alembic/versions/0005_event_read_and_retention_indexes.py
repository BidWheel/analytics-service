"""indexes for keyset pagination (occurred_at, id) and retention (received_at)

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-27
"""
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Serves ORDER BY occurred_at DESC, id DESC (read backwards) and the keyset cursor condition.
    op.create_index("ix_events_occurred_at_id", "events", ["occurred_at", "id"])
    # Serves the retention purge (oldest received first).
    op.create_index("ix_events_received_at", "events", ["received_at"])


def downgrade() -> None:
    op.drop_index("ix_events_received_at", table_name="events")
    op.drop_index("ix_events_occurred_at_id", table_name="events")
