"""Read-only view of the source registry, plus a YAML re-sync trigger.

Sources declared in YAML are owned by their file. The API exposes them and can
re-read the directory, but it deliberately offers no create/update/delete: two
writers over one registry is how a source_id silently drifts from the collector
that is pushing to it.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..core.db import get_session
from ..core.logging import get_logger
from ..core.security import admin_auth
from ..ingest.registry import get_source, list_sources, sync_from_dir, to_api

logger = get_logger(__name__)

router = APIRouter(
    prefix="/api/admin/sources", tags=["sources"], dependencies=[Depends(admin_auth)]
)


@router.get("")
async def list_all(
    adapter: str = "",
    enabled_only: bool = False,
    session: AsyncSession = Depends(get_session),
):
    from ..core.models import PullState
    from ..ingest.spec import POLLED_ADAPTERS

    rows = await list_sources(session, adapter=adapter or None, enabled_only=enabled_only)
    state_map = {
        st.source: st for st in (await session.execute(select(PullState))).scalars().all()
    }
    out = []
    for sc in rows:
        body = to_api(sc)
        st = state_map.get(sc.name)
        body.update(
            {
                "pollable": sc.adapter in POLLED_ADAPTERS,
                "cron": (sc.config or {}).get("cron", ""),
                "watermark": st.last_date if st else "",
                "last_pull_at": st.last_pull_at.isoformat() if st and st.last_pull_at else None,
            }
        )
        out.append(body)
    return {"sources": out, "sources_dir": settings.sources_dir}


@router.post("/reload")
async def reload_specs(session: AsyncSession = Depends(get_session)):
    """Re-read sources/*.yaml, then reload pull jobs only if validation passed."""
    from ..scheduler import reload_pull_jobs

    result = await sync_from_dir(session, settings.sources_dir)
    if not result.get("errors"):
        result["pull_jobs"] = await reload_pull_jobs()
    else:
        result["pull_jobs"] = 0
    logger.info("sources.reloaded", **{k: v for k, v in result.items() if k != "errors"})
    return result


@router.get("/arrivals")
async def arrivals(date: str = "", session: AsyncSession = Depends(get_session)):
    """Which sources showed up today — ok / late / missing / pending / disabled."""
    from ..ingest.health import today_arrivals

    rows = await today_arrivals(session, date or None)
    return {
        "date": date or None,
        "arrivals": [a.to_api() for a in rows],
        "missing": [a.source_id for a in rows if a.status == "missing"],
    }


@router.post("/{source_id}/pull")
async def pull_one(source_id: str, session: AsyncSession = Depends(get_session)):
    """Poll one enabled pull source now (manual operator recovery)."""
    from ..ingest.spec import POLLED_ADAPTERS
    from ..scheduler import _last_pull_failure, poll_source

    sc = await get_source(session, source_id)
    if sc is None:
        raise HTTPException(status_code=404, detail=f"Unknown source '{source_id}'")
    if not sc.enabled:
        raise HTTPException(status_code=400, detail=f"Source '{source_id}' is disabled")
    if sc.adapter not in POLLED_ADAPTERS:
        raise HTTPException(
            status_code=400,
            detail=f"Source '{source_id}' uses adapter '{sc.adapter}' and is not pollable",
        )
    _last_pull_failure.pop(sc.name, None)
    try:
        ingested, duplicated = await poll_source(sc.name)
    except Exception as e:
        failure = _last_pull_failure.get(sc.name)
        category = (failure or {}).get("category") or type(e).__name__
        logger.error("sources.manual_pull_failed", source=source_id, category=category)
        return {"ok": False, "source_id": sc.name, "error": f"拉取失败：{category}"}
    failure = _last_pull_failure.get(sc.name)
    if failure:
        return {
            "ok": False,
            "source_id": sc.name,
            "error": f"拉取不完整：{failure.get('category', 'unknown')}",
            "date": failure.get("date", ""),
            "ingested": ingested,
            "duplicated": duplicated,
        }
    return {
        "ok": True,
        "source_id": sc.name,
        "ingested": ingested,
        "duplicated": duplicated,
    }


@router.get("/{source_id}")
async def get_one(source_id: str, session: AsyncSession = Depends(get_session)):
    sc = await get_source(session, source_id)
    if sc is None:
        raise HTTPException(status_code=404, detail=f"Unknown source '{source_id}'")
    return to_api(sc)


@router.get("/{source_id}/curl")
async def push_example(source_id: str, session: AsyncSession = Depends(get_session)):
    """A ready-to-paste push example. HTTP push is the primary way in."""
    sc = await get_source(session, source_id)
    if sc is None:
        raise HTTPException(status_code=404, detail=f"Unknown source '{source_id}'")
    if sc.adapter != "http_push":
        raise HTTPException(
            status_code=400,
            detail=f"Source '{source_id}' uses adapter '{sc.adapter}', which Megatron reads itself; "
            "nothing pushes to it.",
        )

    url = f"{settings.base_url.rstrip('/')}/api/ingest/{sc.name}"
    body = """{
  "schema_version": 1,
  "collect_date": "2026-07-12",
  "producer": {"name": "my-collector", "version": "0.1.0"},
  "items": [
    {
      "external_id": "1748402774835134821",
      "content": "…",
      "url": "https://example.com/item/1",
      "author": "handle",
      "published_at": "2026-07-12T08:00:00Z"
    }
  ]
}"""
    curl = (
        f'curl -fsS -X POST "{url}" \\\n'
        f'  -H "Authorization: Bearer $MEGATRON_INGEST_TOKEN" \\\n'
        f'  -H "Content-Type: application/json" \\\n'
        f"  -d '{body}'"
    )
    return {"source_id": sc.name, "ingest_url": url, "curl": curl, "example_body": body}


__all__ = ["router"]
