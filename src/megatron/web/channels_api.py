from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.db import get_session
from ..core.security import (
    admin_auth,
    decrypt_config,
    encrypt_config,
    is_sensitive_key,
    mask_config,
)
from ..plugins.webhooks.base import channel_registry

router = APIRouter(prefix="/api/admin/channels", tags=["channels"])


class ChannelIn(BaseModel):
    name: str
    kind: str
    config: dict = {}
    enabled: bool = True


class ChannelUpdate(BaseModel):
    name: str | None = None
    kind: str | None = None
    config: dict | None = None
    enabled: bool | None = None


class ChannelOut(BaseModel):
    id: int
    name: str
    kind: str
    config_masked: dict
    enabled: bool


_REQUIRED_FIELDS = {
    "telegram": ("bot_token", "chat_id"),
    "feishu": ("webhook_url",),
    "wecom": ("webhook_url",),
    "dingtalk": ("webhook_url",),
    "wechat_mp": ("appid", "appsecret"),
}
_URL_FIELDS = {
    "telegram": (),
    "feishu": ("webhook_url",),
    "wecom": ("webhook_url",),
    "dingtalk": ("webhook_url",),
    "wechat_mp": (),
}


def _validate_kind(kind: str) -> None:
    if kind not in channel_registry:
        raise HTTPException(
            400,
            f"Unknown channel kind '{kind}'. Available: {channel_registry.names()}",
        )


def _validate_config(kind: str, config: dict) -> None:
    """Reject an unusable channel config before it can break delivery."""
    for key in _REQUIRED_FIELDS.get(kind, ()):
        value = config.get(key)
        if not isinstance(value, str) or not value.strip():
            raise HTTPException(400, f"Channel kind '{kind}' requires '{key}'")
    for key in _URL_FIELDS.get(kind, ()):
        value = str(config.get(key, "")).strip()
        if not (value.startswith("http://") or value.startswith("https://")):
            raise HTTPException(400, f"'{key}' must be an http(s) URL")


async def _clean_name(session: AsyncSession, name: str, exclude_id: int | None = None) -> str:
    from ..core.engine_models import WebhookChannel

    name = (name or "").strip()
    if not name:
        raise HTTPException(400, "Channel name is required")
    if len(name) > 64:
        raise HTTPException(400, "Channel name is too long")
    stmt = select(WebhookChannel.id).where(WebhookChannel.name == name)
    if exclude_id is not None:
        stmt = stmt.where(WebhookChannel.id != exclude_id)
    if (await session.execute(stmt)).scalars().first() is not None:
        raise HTTPException(400, f"Channel name '{name}' already exists")
    return name


def _merge_config(kind: str, old_kind: str, old_config: dict, incoming: dict | None) -> dict:
    """Blank secret inputs keep the stored value; other fields are replaced."""
    merged = {} if kind != old_kind else decrypt_config(old_config or {})
    for key, value in (incoming or {}).items():
        if is_sensitive_key(key):
            if value is None or (isinstance(value, str) and not value.strip()):
                continue  # empty input preserves the existing secret
            merged[key] = value
        elif value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def _to_out(ch) -> ChannelOut:
    return ChannelOut(
        id=ch.id,
        name=ch.name,
        kind=ch.kind,
        config_masked=mask_config(ch.config or {}),
        enabled=ch.enabled,
    )


@router.get("", response_model=list[ChannelOut], dependencies=[Depends(admin_auth)])
async def list_channels(session: AsyncSession = Depends(get_session)):
    from ..core.engine_models import WebhookChannel

    result = await session.execute(select(WebhookChannel).order_by(WebhookChannel.id))
    return [_to_out(ch) for ch in result.scalars().all()]


@router.post("", response_model=ChannelOut, status_code=201, dependencies=[Depends(admin_auth)])
async def create_channel(body: ChannelIn, session: AsyncSession = Depends(get_session)):
    from ..core.engine_models import WebhookChannel

    _validate_kind(body.kind)
    name = await _clean_name(session, body.name)
    _validate_config(body.kind, body.config or {})
    ch = WebhookChannel(
        name=name,
        kind=body.kind,
        config=encrypt_config(body.config),
        enabled=body.enabled,
    )
    session.add(ch)
    await session.commit()
    await session.refresh(ch)
    return _to_out(ch)


@router.put("/{cid}", response_model=ChannelOut, dependencies=[Depends(admin_auth)])
@router.patch("/{cid}", response_model=ChannelOut, dependencies=[Depends(admin_auth)])
async def update_channel(
    cid: int, body: ChannelUpdate, session: AsyncSession = Depends(get_session)
):
    from ..core.engine_models import WebhookChannel

    ch = await session.get(WebhookChannel, cid)
    if not ch:
        raise HTTPException(404, "Channel not found")

    kind = ch.kind
    if body.kind is not None and body.kind != ch.kind:
        _validate_kind(body.kind)
        kind = body.kind
    if body.name is not None:
        ch.name = await _clean_name(session, body.name, exclude_id=cid)
    if body.config is not None or kind != ch.kind:
        merged = _merge_config(kind, ch.kind, ch.config or {}, body.config)
        _validate_config(kind, merged)
        ch.config = encrypt_config(merged)
        ch.kind = kind
    if body.enabled is not None:
        ch.enabled = body.enabled

    await session.commit()
    await session.refresh(ch)
    return _to_out(ch)


@router.delete("/{cid}", dependencies=[Depends(admin_auth)])
async def delete_channel(cid: int, session: AsyncSession = Depends(get_session)):
    from ..core.engine_models import AnalysisModule, ModuleChannel, WebhookChannel

    ch = await session.get(WebhookChannel, cid)
    if not ch:
        raise HTTPException(404, "Channel not found")
    linked_module_id = (
        (
            await session.execute(
                select(ModuleChannel.module_id).where(ModuleChannel.channel_id == cid)
            )
        )
        .scalars()
        .first()
    )
    if linked_module_id:
        raise HTTPException(409, f"Channel is used by module #{linked_module_id}")

    legacy_modules = (
        await session.execute(select(AnalysisModule.id, AnalysisModule.webhook_channel_ids))
    ).all()
    for module_id, channel_ids in legacy_modules:
        normalized = []
        for value in channel_ids or []:
            try:
                normalized.append(int(value))
            except (TypeError, ValueError):
                continue
        if cid in normalized:
            raise HTTPException(409, f"Channel is used by module #{module_id}")
    await session.delete(ch)
    await session.commit()
    return {"deleted": cid}


@router.get("/{cid}/deliveries", dependencies=[Depends(admin_auth)])
async def channel_deliveries(
    cid: int, limit: int = 50, session: AsyncSession = Depends(get_session)
):
    from ..core.engine_models import DeliveryLog, WebhookChannel

    ch = await session.get(WebhookChannel, cid)
    if not ch:
        raise HTTPException(404, "Channel not found")
    rows = (
        (
            await session.execute(
                select(DeliveryLog)
                .where(DeliveryLog.channel_id == cid)
                .order_by(DeliveryLog.id.desc())
                .limit(max(1, min(limit, 200)))
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": log.id,
            "run_id": log.run_id,
            "status": log.status,
            "error": log.error or "",
            "triggered_by": log.triggered_by or "auto",
            "created_at": log.created_at.isoformat() if log.created_at else None,
        }
        for log in rows
    ]


@router.post("/{cid}/test", dependencies=[Depends(admin_auth)])
async def test_channel(cid: int, session: AsyncSession = Depends(get_session)):
    from ..core.engine_models import WebhookChannel

    ch = await session.get(WebhookChannel, cid)
    if not ch:
        raise HTTPException(404, "Channel not found")
    if ch.kind not in channel_registry:
        return {"ok": False, "error": f"Unknown kind '{ch.kind}'"}
    channel = channel_registry.create(ch.kind, **decrypt_config(ch.config or {}))
    return await channel.test()


@router.get("/options", dependencies=[Depends(admin_auth)])
async def channel_options():
    return {"kinds": channel_registry.names()}


__all__ = ["router"]
