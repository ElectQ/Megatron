"""Admin API for system settings (public base URL and failure alert channel).

DB-backed so an operator sets the public domain in the UI, once, without touching
env or redeploying. Seeded from MEGATRON_BASE_URL at first boot. Failure alerts
are off by default and target one existing webhook channel.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.db import get_session
from ..core.security import admin_auth
from ..core.sysconfig import is_local_base_url

router = APIRouter(prefix="/api/admin/settings", tags=["settings"])


class SettingsBody(BaseModel):
    base_url: str | None = None
    alert_enabled: bool | None = None
    alert_channel_id: int | None = None


async def _row(session: AsyncSession):
    from ..config import settings
    from ..core.engine_models import SystemSetting

    row = (await session.execute(select(SystemSetting))).scalars().first()
    if row is None:
        row = SystemSetting(base_url=settings.base_url or "")
        session.add(row)
        await session.commit()
        await session.refresh(row)
    return row


async def _channel_options(session: AsyncSession) -> list[dict]:
    from ..core.engine_models import WebhookChannel

    rows = (
        (await session.execute(select(WebhookChannel).order_by(WebhookChannel.id)))
        .scalars()
        .all()
    )
    # wechat_mp broadcasts to every follower — unsuitable for alerts.
    return [
        {"id": ch.id, "name": ch.name, "kind": ch.kind, "enabled": bool(ch.enabled)}
        for ch in rows
        if ch.kind != "wechat_mp"
    ]


@router.get("", dependencies=[Depends(admin_auth)])
async def get_settings(session: AsyncSession = Depends(get_session)):
    row = await _row(session)
    channels = await _channel_options(session)
    selected = next((c for c in channels if c["id"] == row.alert_channel_id), None)
    return {
        "base_url": row.base_url or "",
        "base_url_is_local": is_local_base_url(row.base_url or ""),
        "alert_enabled": bool(row.alert_enabled),
        "alert_channel_id": row.alert_channel_id,
        "alert_channel_missing": bool(row.alert_channel_id and selected is None),
        "alert_channels": channels,
    }


@router.put("", dependencies=[Depends(admin_auth)])
async def update_settings(body: SettingsBody, session: AsyncSession = Depends(get_session)):
    from datetime import datetime, timezone

    from ..core.engine_models import WebhookChannel

    row = await _row(session)
    fields = body.model_fields_set

    base_url = row.base_url
    if "base_url" in fields and body.base_url is not None:
        base_url = body.base_url.strip().rstrip("/")

    alert_channel_id = row.alert_channel_id
    if "alert_channel_id" in fields:
        cid = body.alert_channel_id
        if cid in (None, 0):
            alert_channel_id = None
        else:
            channel = await session.get(WebhookChannel, int(cid))
            if channel is None:
                raise HTTPException(400, f"Alert channel #{cid} does not exist")
            if channel.kind == "wechat_mp":
                raise HTTPException(400, "wechat_mp broadcasts to all followers; choose another alert channel")
            if not channel.enabled:
                raise HTTPException(400, f"Alert channel #{cid} is disabled; enable it or choose another")
            alert_channel_id = channel.id

    alert_enabled = row.alert_enabled
    if "alert_enabled" in fields and body.alert_enabled is not None:
        alert_enabled = bool(body.alert_enabled)

    if alert_enabled and ("alert_enabled" in fields or "alert_channel_id" in fields):
        if not alert_channel_id:
            raise HTTPException(400, "Select an alert channel before enabling failure alerts")
        channel = await session.get(WebhookChannel, alert_channel_id)
        if channel is None:
            raise HTTPException(400, f"Alert channel #{alert_channel_id} does not exist")
        if not channel.enabled:
            raise HTTPException(400, f"Alert channel #{alert_channel_id} is disabled; enable it or choose another")

    row.base_url = base_url
    row.alert_enabled = alert_enabled
    row.alert_channel_id = alert_channel_id
    row.updated_at = datetime.now(timezone.utc)
    await session.commit()
    return {"base_url": row.base_url, "base_url_is_local": is_local_base_url(row.base_url)}


__all__ = ["router"]
