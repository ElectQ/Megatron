"""Record who triggered each delivery attempt (auto vs resend).

Revision ID: 0021_delivery_log_resend
Revises: 0020_same_day_public_feeds
Create Date: 2026-10-23 00:00:00+00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0021_delivery_log_resend"
down_revision = "0020_same_day_public_feeds"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "delivery_logs",
        sa.Column("triggered_by", sa.String(length=16), nullable=False, server_default="auto"),
    )


def downgrade() -> None:
    op.drop_column("delivery_logs", "triggered_by")
