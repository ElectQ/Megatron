from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import Date, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.db import get_session
from ..core.engine_models import PREVIEW_TRIGGERS, AnalysisModule, AnalysisRun, DeliveryLog
from ..core.security import admin_auth, decrypt_config
from ..plugins.webhooks.base import channel_registry

router = APIRouter(prefix="/api/admin/runs", tags=["runs"])


class DeliveryOut(BaseModel):
    id: int
    run_id: int
    channel_id: int
    channel_name: str
    channel_kind: str = ""
    status: str
    error: str
    triggered_by: str
    created_at: datetime


class RunOut(BaseModel):
    id: int
    module_id: int
    module_name: str
    status: str
    delivery_status: str = "none"
    input_count: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    duration_sec: float
    tool_calls: list
    module_snapshot: dict
    prompt_snapshot: dict
    provider_snapshot: dict
    rendered_prompt_hash: str
    triggered_by: str
    started_at: datetime
    finished_at: datetime | None
    result: dict
    error: str
    deliveries: list[DeliveryOut] = []


class ResendIn(BaseModel):
    channel_ids: list[int]


async def _build_name_map(session: AsyncSession, module_ids: list[int]) -> dict[int, str]:
    if not module_ids:
        return {}
    rows = (
        await session.execute(
            select(AnalysisModule.id, AnalysisModule.name).where(AnalysisModule.id.in_(module_ids))
        )
    ).all()
    return {r.id: r.name for r in rows}


async def _delivery_rows(
    session: AsyncSession, run_ids: list[int]
) -> dict[int, list[DeliveryOut]]:
    if not run_ids:
        return {}
    logs = (
        (
            await session.execute(
                select(DeliveryLog)
                .where(DeliveryLog.run_id.in_(run_ids))
                .order_by(DeliveryLog.id)
            )
        )
        .scalars()
        .all()
    )
    from ..core.engine_models import WebhookChannel

    channel_ids = {log.channel_id for log in logs}
    kinds: dict[int, str] = {}
    if channel_ids:
        kinds = {
            ch.id: ch.kind
            for ch in (
                await session.execute(select(WebhookChannel).where(WebhookChannel.id.in_(channel_ids)))
            )
            .scalars()
            .all()
        }
    out: dict[int, list[DeliveryOut]] = {}
    for log in logs:
        out.setdefault(log.run_id, []).append(
            DeliveryOut(
                id=log.id,
                run_id=log.run_id,
                channel_id=log.channel_id,
                channel_name=log.channel_name,
                channel_kind=kinds.get(log.channel_id, ""),
                status=log.status,
                error=log.error or "",
                triggered_by=log.triggered_by or "auto",
                created_at=log.created_at,
            )
        )
    return out


def _delivery_status(logs: list[DeliveryOut]) -> str:
    if not logs:
        return "none"
    statuses = {log.status for log in logs}
    if "unknown" in statuses or "sending" in statuses:
        return "unknown"
    if statuses == {"sent"}:
        return "sent"
    if statuses == {"failed"}:
        return "failed"
    if "partial" in statuses or ("sent" in statuses and "failed" in statuses):
        return "partial"
    return "unknown"


@router.get("/{run_id}/deliveries", response_model=list[DeliveryOut], dependencies=[Depends(admin_auth)])
async def list_run_deliveries(run_id: int, session: AsyncSession = Depends(get_session)):
    run = await session.get(AnalysisRun, run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    return (await _delivery_rows(session, [run_id])).get(run_id, [])


async def _load_resendable(session: AsyncSession, run_id: int, body: ResendIn):
    """Load a completed official run + its selected enabled channels."""
    from ..engine.runner import analysis_result_for

    run = await session.get(AnalysisRun, run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    if run.status != "completed":
        raise HTTPException(400, f"Only completed runs can be resent (status={run.status})")
    result = run.result or {}
    if run.triggered_by in PREVIEW_TRIGGERS or result.get("preview"):
        raise HTTPException(400, "Preview runs cannot be resent — they are not official results")
    if not body.channel_ids:
        raise HTTPException(400, "Select at least one channel")

    ids = list(dict.fromkeys(int(c) for c in body.channel_ids))
    from ..core.engine_models import WebhookChannel

    rows = {
        ch.id: ch
        for ch in (
            await session.execute(select(WebhookChannel).where(WebhookChannel.id.in_(ids)))
        )
        .scalars()
        .all()
    }
    missing = [cid for cid in ids if cid not in rows]
    if missing:
        raise HTTPException(400, f"Unknown channel ids: {missing}")
    disabled = [rows[cid].name for cid in ids if not rows[cid].enabled]
    if disabled:
        raise HTTPException(400, f"Channel disabled: {', '.join(disabled)}")

    module = await session.get(AnalysisModule, run.module_id)
    module_name = (
        module.name
        if module is not None
        else (run.module_snapshot or {}).get("name", f"#{run.module_id}")
    )
    ar = analysis_result_for(run, result, module_name)
    channels = [rows[cid] for cid in ids]
    return run, ar, channels


def _duplicate_warning(previous: list[DeliveryLog]) -> str:
    if not previous:
        return "This run has not been delivered to this channel yet."
    last = previous[-1]
    if last.status in ("unknown", "sending"):
        return (
            f"The last delivery attempt is {last.status} (at {last.created_at}): "
            "we cannot tell whether the message arrived. Confirm manually before resending — "
            "resending may duplicate messages."
        )
    return (
        f"This run was already sent to this channel {len(previous)} time(s) "
        f"(last: {last.status} at {last.created_at}). Resending may duplicate messages."
    )


@router.post("/{run_id}/resend/preview", dependencies=[Depends(admin_auth)])
async def preview_resend(
    run_id: int, body: ResendIn, session: AsyncSession = Depends(get_session)
):
    """Render what would be sent, without touching any network or the run."""
    run, ar, channels = await _load_resendable(session, run_id, body)
    logs = (
        (
            await session.execute(
                select(DeliveryLog)
                .where(DeliveryLog.run_id == run_id)
                .order_by(DeliveryLog.id)
            )
        )
        .scalars()
        .all()
    )
    previews = []
    for ch in channels:
        previous = [log for log in logs if log.channel_id == ch.id]
        payload = None
        render_error = ""
        try:
            plugin = channel_registry.create(ch.kind, **decrypt_config(ch.config or {}))
            if ar.parse_error and not ar.report_markdown:
                payload = plugin.render_error(ar)
            else:
                payload = plugin.render(ar)
        except Exception as e:
            render_error = f"{type(e).__name__}: {str(e)[:200]}"
        previews.append(
            {
                "channel_id": ch.id,
                "channel_name": ch.name,
                "kind": ch.kind,
                "payload": payload,
                "render_error": render_error,
                "previous_attempts": len(previous),
                "warning": _duplicate_warning(previous),
            }
        )
    return {
        "run_id": run_id,
        "module_name": ar.module_name,
        "result_unchanged": True,
        "note": "Resend reuses the stored result: no source pull and no model call. "
        "Partial success and repeated resends can duplicate messages.",
        "previews": previews,
    }


@router.post("/{run_id}/resend", dependencies=[Depends(admin_auth)])
async def resend_run(
    run_id: int, body: ResendIn, session: AsyncSession = Depends(get_session)
):
    run, ar, channels = await _load_resendable(session, run_id, body)
    from ..engine.delivery import DeliveryService

    outcomes = await DeliveryService(session).resend(run, ar, [ch.id for ch in channels])
    return {
        "run_id": run_id,
        "result_unchanged": True,
        "outcomes": outcomes,
        "sent": sum(1 for o in outcomes if o.get("ok")),
        "partial": sum(1 for o in outcomes if o.get("partial")),
        "failed": sum(1 for o in outcomes if not o.get("ok") and not o.get("partial")),
        "duplicate_warning": "Every resend is recorded above; resending again can duplicate messages.",
    }


@router.get("", response_model=list[RunOut], dependencies=[Depends(admin_auth)])
async def list_runs(
    module_id: int | None = None,
    status: str | None = None,
    date: str | None = None,
    limit: int = 20,
    session: AsyncSession = Depends(get_session),
):
    stmt = select(AnalysisRun).order_by(AnalysisRun.id.desc()).limit(limit)
    if module_id:
        stmt = stmt.where(AnalysisRun.module_id == module_id)
    if status:
        stmt = stmt.where(AnalysisRun.status == status)
    if date:
        stmt = stmt.where(cast(AnalysisRun.started_at, Date) == func.date(date))

    result = await session.execute(stmt)
    runs = result.scalars().all()
    name_map = await _build_name_map(session, [r.module_id for r in runs])
    delivery_map = await _delivery_rows(session, [r.id for r in runs])
    return [
        _to_out(r, name_map.get(r.module_id, f"#{r.module_id}"), delivery_map.get(r.id, []))
        for r in runs
    ]


@router.get("/{run_id}", response_model=RunOut, dependencies=[Depends(admin_auth)])
async def get_run(run_id: int, session: AsyncSession = Depends(get_session)):
    r = await session.get(AnalysisRun, run_id)
    if not r:
        raise HTTPException(404, "Run not found")
    name_map = await _build_name_map(session, [r.module_id])
    delivery_map = await _delivery_rows(session, [r.id])
    return _to_out(
        r, name_map.get(r.module_id, f"#{r.module_id}"), delivery_map.get(r.id, [])
    )


def _to_out(r, module_name: str = "", deliveries: list[DeliveryOut] | None = None) -> RunOut:
    deliveries = deliveries or []
    return RunOut(
        id=r.id,
        module_id=r.module_id,
        module_name=module_name,
        status=r.status,
        delivery_status=_delivery_status(deliveries),
        input_count=r.input_count,
        prompt_tokens=r.prompt_tokens,
        completion_tokens=r.completion_tokens,
        cost_usd=r.total_cost_usd,
        duration_sec=r.duration_sec,
        tool_calls=r.tool_calls or [],
        module_snapshot=r.module_snapshot or {},
        prompt_snapshot=r.prompt_snapshot or {},
        provider_snapshot=r.provider_snapshot or {},
        rendered_prompt_hash=r.rendered_prompt_hash or "",
        triggered_by=r.triggered_by,
        started_at=r.started_at,
        finished_at=r.finished_at,
        result=r.result or {},
        error=r.error or "",
        deliveries=deliveries,
    )


__all__ = ["router"]
