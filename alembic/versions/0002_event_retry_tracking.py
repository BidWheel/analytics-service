"""event retry tracking: attempts, last_error, last_attempt_at, next_retry_at

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-26
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("events", sa.Column("attempts", sa.Integer, nullable=False, server_default="0"))
    op.add_column("events", sa.Column("last_error", sa.Text))
    op.add_column("events", sa.Column("last_attempt_at", sa.DateTime(timezone=True)))
    op.add_column("events", sa.Column("next_retry_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("events", "next_retry_at")
    op.drop_column("events", "last_attempt_at")
    op.drop_column("events", "last_error")
    op.drop_column("events", "attempts")
