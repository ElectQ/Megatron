"""0022 adds the opt-in alert columns without touching existing system settings."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _alembic(db: Path, target: str) -> None:
    subprocess.run(
        [str(ROOT / ".venv" / "bin" / "alembic"), "upgrade", target],
        cwd=ROOT,
        check=True,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin", "MEGATRON_DATABASE_URL": f"sqlite+aiosqlite:///{db}"},
    )


def test_existing_system_settings_row_gets_alert_columns_disabled(tmp_path):
    db = tmp_path / "alert-migration.db"
    _alembic(db, "0021_delivery_log_resend")
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO system_settings (base_url, updated_at) VALUES ('https://keep.example.com', '2026-01-01')"
    )
    con.commit()
    con.close()

    _alembic(db, "head")
    con = sqlite3.connect(db)
    row = con.execute(
        "SELECT base_url, alert_enabled, alert_channel_id FROM system_settings"
    ).fetchone()
    con.close()
    assert row == ("https://keep.example.com", 0, None)
