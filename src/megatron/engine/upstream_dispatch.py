"""Dispatch upstream bundle workflows when today's data has not arrived."""

from __future__ import annotations

from datetime import datetime, time, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select

from ..core.db import async_session_factory
from ..core.logging import get_logger

logger = get_logger(__name__)
BEIJING = ZoneInfo("Asia/Shanghai")
GITHUB_API = "https://api.github.com"


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


async def dispatch_missing_bundle_sources(source_id: str = "") -> None:
    """Request today's workflow for each configured bundle source still stale."""
    from ..config import settings
    from ..core.models import SourceConfig

    token = settings.github_actions_token
    if not token:
        logger.warning("upstream.dispatch.skipped", reason="token_missing")
        return

    async with async_session_factory() as session:
        rows = (
            await session.execute(
                select(SourceConfig).where(
                    SourceConfig.enabled.is_(True), SourceConfig.adapter == "bundle_pull"
                )
            )
        ).scalars().all()

    today = datetime.now(BEIJING).date()
    today_start = datetime.combine(today, time.min, BEIJING).astimezone(timezone.utc)
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Megatron-upstream-dispatch",
    }
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        for source in rows:
            cfg = dict(source.config or {})
            workflow = cfg.get("workflow_dispatch") or {}
            if source_id and source.name != source_id:
                continue
            if not workflow:
                continue
            try:
                index = await client.get(cfg.get("index_url", ""))
                index.raise_for_status()
                latest = str(index.json().get("latest") or "")
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning(
                    "upstream.dispatch.index_failed",
                    source=source.name,
                    error_type=type(exc).__name__,
                )
                continue
            if latest >= today.isoformat():
                continue

            repo = str(workflow.get("repo") or "")
            filename = str(workflow.get("workflow") or "")
            ref = str(workflow.get("ref") or "")
            if not repo or not filename or not ref:
                logger.warning("upstream.dispatch.invalid_config", source=source.name)
                continue
            workflow_path = quote(filename, safe="")
            runs_url = f"{GITHUB_API}/repos/{repo}/actions/workflows/{workflow_path}/runs?per_page=10"
            try:
                runs_response = await client.get(runs_url, headers=headers)
                runs_response.raise_for_status()
                runs = runs_response.json().get("workflow_runs") or []
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning(
                    "upstream.dispatch.runs_failed",
                    source=source.name,
                    repo=repo,
                    error_type=type(exc).__name__,
                )
                continue

            today_runs = [
                run
                for run in runs
                if (created := _parse_time(run.get("created_at", ""))) is not None
                and created >= today_start
            ]
            active = ("queued", "in_progress", "waiting", "pending")
            if any(run.get("status") in active for run in runs):
                logger.info("upstream.dispatch.in_flight", source=source.name, repo=repo)
                continue
            if any(run.get("event") == "workflow_dispatch" for run in today_runs):
                logger.info("upstream.dispatch.already_requested", source=source.name, repo=repo)
                continue

            dispatch_url = f"{GITHUB_API}/repos/{repo}/actions/workflows/{workflow_path}/dispatches"
            try:
                response = await client.post(dispatch_url, headers=headers, json={"ref": ref})
            except httpx.HTTPError as exc:
                logger.warning(
                    "upstream.dispatch.request_failed",
                    source=source.name,
                    repo=repo,
                    error_type=type(exc).__name__,
                )
                continue
            if response.status_code == 204:
                logger.info("upstream.dispatch.requested", source=source.name, repo=repo, ref=ref)
            else:
                logger.warning(
                    "upstream.dispatch.rejected",
                    source=source.name,
                    repo=repo,
                    status_code=response.status_code,
                )
