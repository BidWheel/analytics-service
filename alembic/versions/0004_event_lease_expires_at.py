"""separate lease from retry time: events.lease_expires_at

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-26
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("events", sa.Column("lease_expires_at", sa.DateTime(timezone=True)))
    # Until now a lease was stored in next_retry_at. Pending events with attempts > 0 and a
    # future next_retry_at are either leased or waiting for a retry and cannot be told apart, so
    # they are left as they are (they become due at the same moment either way).


def downgrade() -> None:
    op.drop_column("events", "lease_expires_at")
