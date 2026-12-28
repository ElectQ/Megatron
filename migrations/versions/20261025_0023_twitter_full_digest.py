"""Remove the five-item cap from the Twitter security digest.

Revision ID: 0023_twitter_full_digest
Revises: 0022_failure_alert_settings
Create Date: 2026-10-25 00:00:00+00:00
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0023_twitter_full_digest"
down_revision = "0022_failure_alert_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    row = conn.execute(
        sa.text(
            "SELECT id, filter_config FROM analysis_modules "
            "WHERE name = 'twitter_security_briefing'"
        )
    ).fetchone()
    if not row:
        return
    fc = (
        json.loads(row.filter_config)
        if isinstance(row.filter_config, str)
        else dict(row.filter_config or {})
    )
    fc["push_max_items"] = 0
    conn.execute(
        sa.text("UPDATE analysis_modules SET filter_config = :fc WHERE id = :id"),
        {"fc": json.dumps(fc), "id": row.id},
    )


def downgrade() -> None:
    pass
