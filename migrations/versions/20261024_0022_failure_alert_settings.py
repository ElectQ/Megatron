"""Add opt-in failure alert settings to system_settings.

Revision ID: 0022_failure_alert_settings
Revises: 0021_delivery_log_resend
Create Date: 2026-10-24 00:00:00+00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0022_failure_alert_settings"
down_revision = "0021_delivery_log_resend"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "system_settings",
        sa.Column("alert_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "system_settings",
        sa.Column("alert_channel_id", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("system_settings", "alert_channel_id")
    op.drop_column("system_settings", "alert_enabled")
