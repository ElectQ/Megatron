from __future__ import annotations

from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import func, select

from .core.db import async_session_factory
from .core.logging import get_logger

logger = get_logger(__name__)

_scheduler: AsyncIOScheduler | None = None

MODULE_JOB_PREFIX = "module_"
PULL_JOB_PREFIX = "pull_"
UPSTREAM_DISPATCH_JOB_ID = "upstream_dispatch"
UPSTREAM_DISPATCH_CRON = "30 23 * * *"  # 07:30 Asia/Shanghai

DEFAULT_PULL_CRON = "0 6 * * *"

# All cron expressions and next-run times are interpreted in UTC. APScheduler's
# misfire grace only covers a delay while this process is alive (e.g. a blocked
# event loop); it does NOT fire triggers missed while the process was down —
# see `schedule_status()` for that visible, manually recoverable state.
SCHEDULER_TIMEZONE = "UTC"
MISFIRE_GRACE_SECONDS = 300
SINGLE_INSTANCE_JOB_DEFAULTS = {
    "coalesce": True,
    "max_instances": 1,
    "misfire_grace_time": MISFIRE_GRACE_SECONDS,
}

# In-memory view of scheduled jobs currently waiting in the acquire loop.
_acquire_state: dict[int, dict] = {}

# Last structured source failure (source/date/category only) per source id, so an
# exhausted acquire alert can say why the day never arrived.
_last_pull_failure: dict[str, dict] = {}

# Acquire-with-retry (§ scheduled analysis of a polled source).
# A scheduled task for a polled 'today' source may fire before the day's upstream
# bundle has landed (GitHub Actions cron can lag hours). Instead of analysing an
# empty day, the job re-pulls and waits: starting at the task's scheduled time
# (北京 09:00 = 01:00 UTC), it tries ACQUIRE_MAX_ATTEMPTS times, one hour apart.
# The first attempt that sees today's data analyses + pushes; if the day never
# arrives, a failed run is recorded and no push goes out (当天失败).
ACQUIRE_MAX_ATTEMPTS = 5
ACQUIRE_RETRY_SECONDS = 3600


def get_scheduler() -> AsyncIOScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = AsyncIOScheduler(
            timezone=timezone.utc,
            job_defaults=dict(SINGLE_INSTANCE_JOB_DEFAULTS),
        )
    return _scheduler


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


async def poll_source(source_id: str) -> tuple[int, int]:
    """Fetch one polled source and ingest whatever is new. Returns (ingested, duplicated).

    Incremental via the pull_state watermark, and idempotent regardless: the
    dedup key is (source_id, external_id), so a re-poll of a day we already have
    costs one HTTP request and inserts nothing.
    """
    from datetime import datetime, timedelta

    from .ingest.puller import GitPuller
    from .ingest.registry import get_source
    from .ingest.service import IngestService
    from .ingest.watermark import advance_watermark, get_watermark
    from .plugins.sources.base import source_registry

    async with async_session_factory() as session:
        sc = await get_source(session, source_id)
        if sc is None or not sc.enabled:
            logger.warning("scheduler.pull.source_gone", source=source_id)
            return 0, 0

        cfg = dict(sc.config or {})

        # git_pull keeps its own puller: it clones a repo rather than fetching a URL.
        if sc.adapter == "git_pull":
            puller = GitPuller(
                cfg.get("repo_url", ""),
                source=sc.name,
                plugin=cfg.get("plugin_name", "twitter"),
                mode="auto",
            )
            ingested, duplicated, dates = await puller.run()
            logger.info(
                "scheduler.pull.done",
                source=source_id,
                adapter=sc.adapter,
                ingested=ingested,
                duplicated=duplicated,
                dates=dates,
            )
            return ingested, duplicated

        kind = sc.adapter  # http_pull / bundle_pull are also the plugin names
        if kind not in source_registry:
            logger.error("scheduler.pull.no_plugin", source=source_id, adapter=sc.adapter)
            return 0, 0

        watermark = await get_watermark(session, sc.name)
        since = None
        if watermark:
            since = datetime.strptime(watermark, "%Y-%m-%d") + timedelta(days=1)

        plugin = source_registry.create(kind, source_label=sc.name, **cfg)
        try:
            try:
                items = await plugin.fetch(since=since)
            except Exception:
                failure = getattr(plugin, "last_failure", None)
                if failure:
                    _last_pull_failure[sc.name] = dict(failure)
                    logger.warning("scheduler.pull.source_failure", **failure)
                raise
            latest_date = getattr(plugin, "latest_date", "")
            failure = getattr(plugin, "last_failure", None)
        finally:
            await plugin.close()

        if failure:
            _last_pull_failure[sc.name] = dict(failure)
            logger.warning("scheduler.pull.source_failure", **failure)
        else:
            _last_pull_failure.pop(sc.name, None)

        if not items:
            # A content monitor may publish a valid empty day. Advance its
            # watermark from the verified bundle date so the same empty days are
            # not fetched forever, while a missing/invalid day leaves it behind.
            if latest_date:
                await advance_watermark(session, sc.name, latest_date)
                await session.commit()
            logger.info(
                "scheduler.pull.no_items",
                source=source_id,
                since=watermark,
                latest_date=latest_date,
            )
            return 0, 0

        service = IngestService(session)
        latest = max(it.collect_date for it in items if it.collect_date)
        ingested, duplicated = await service.ingest_items(items, mode="pull", date=latest)
        # Prefer the plugin's verified latest date: it may be newer than any item
        # (e.g. an older day has items and a newer day is a valid empty day).
        # The bundle barrier guarantees this never crosses a failed day.
        advance_to = latest_date or latest
        if advance_to:
            await advance_watermark(session, sc.name, advance_to)
            await session.commit()

    logger.info(
        "scheduler.pull.done",
        source=source_id,
        adapter=kind,
        ingested=ingested,
        duplicated=duplicated,
        latest_date=advance_to,
    )
    return ingested, duplicated


async def _pull_job(source_id: str) -> None:
    try:
        await poll_source(source_id)
    except Exception as e:
        # A collector being down must never take the scheduler with it; the
        # analysis run will report the source as missing and still publish.
        logger.error("scheduler.pull.failed", source=source_id, error=str(e))


async def _load_pull_jobs(scheduler: AsyncIOScheduler) -> int:
    """One job per enabled source Megatron polls itself. Idempotent."""
    from .ingest.registry import list_sources
    from .ingest.spec import POLLED_ADAPTERS

    for job in scheduler.get_jobs():
        if job.id.startswith(PULL_JOB_PREFIX):
            scheduler.remove_job(job.id)

    count = 0
    async with async_session_factory() as session:
        for sc in await list_sources(session, enabled_only=True):
            if sc.adapter not in POLLED_ADAPTERS:
                continue  # http_push sources come to us
            cron = (sc.config or {}).get("cron") or DEFAULT_PULL_CRON
            try:
                trigger = CronTrigger.from_crontab(cron, timezone=SCHEDULER_TIMEZONE)
            except Exception as e:
                logger.warning("scheduler.pull.bad_cron", source=sc.name, cron=cron, error=str(e))
                continue
            scheduler.add_job(
                _pull_job,
                trigger,
                args=[sc.name],
                id=f"{PULL_JOB_PREFIX}{sc.name}",
                name=f"pull:{sc.name}",
                replace_existing=True,
                **SINGLE_INSTANCE_JOB_DEFAULTS,
            )
            count += 1
            logger.info(
                "scheduler.pull.registered",
                source=sc.name,
                adapter=sc.adapter,
                cron=cron,
            )

    if not count:
        logger.info("scheduler.no_pull_sources")
    return count


async def reload_pull_jobs() -> int:
    """Re-register pull jobs after the source registry changes."""
    scheduler = get_scheduler()
    if not scheduler.running:
        logger.warning("scheduler.reload.skipped", reason="not running")
        return 0
    return await _load_pull_jobs(scheduler)


async def _run_module_job(module_id: int, module_name: str) -> None:
    """APScheduler entrypoint for a scheduled module.

    For a polled source, first *acquire* the day's bundle. Content monitors can
    opt into ``allow_empty_day``: once the upstream has published today's bundle,
    an empty bundle is a valid result. A bundle that has not arrived yet still
    retries hourly, so a late collector is not mistaken for a quiet day.
    """
    import asyncio

    plan = await _acquire_plan(module_id)
    if plan is None:
        logger.warning("scheduler.module.gone", module=module_name, module_id=module_id)
        return
    retry, source_id, _allow_empty_day = plan

    if not retry:
        await _do_module_run(module_id, module_name)
        return

    _acquire_state[module_id] = {
        "module_id": module_id,
        "module_name": module_name,
        "source_id": source_id,
        "attempt": 1,
        "max_attempts": ACQUIRE_MAX_ATTEMPTS,
        "since": _utcnow().isoformat(),
        "next_retry_at": None,
    }
    try:
        for attempt in range(1, ACQUIRE_MAX_ATTEMPTS + 1):
            state = _acquire_state.get(module_id)
            if state is not None:
                state["attempt"] = attempt
                state["next_retry_at"] = (
                    (_utcnow() + timedelta(seconds=ACQUIRE_RETRY_SECONDS)).isoformat()
                    if attempt < ACQUIRE_MAX_ATTEMPTS
                    else None
                )
            _last_pull_failure.pop(source_id, None)
            pulled_ok = True
            try:
                await poll_source(source_id)
            except Exception as e:  # a failed pull is one failed attempt, not a crash
                pulled_ok = False
                logger.error(
                    "scheduler.acquire.pull_failed",
                    module=module_name,
                    source=source_id,
                    attempt=attempt,
                    error=str(e),
                )
            if pulled_ok and _last_pull_failure.get(source_id):
                pulled_ok = False
                failure = _last_pull_failure[source_id]
                logger.warning(
                    "scheduler.acquire.pull_incomplete",
                    module=module_name,
                    source=source_id,
                    attempt=attempt,
                    date=failure.get("date", ""),
                    category=failure.get("category", ""),
                )

            if pulled_ok and await _target_present(module_id):
                logger.info(
                    "scheduler.acquire.ready",
                    module=module_name,
                    source=source_id,
                    attempt=attempt,
                )
                await _do_module_run(module_id, module_name)
                return

            logger.info(
                "scheduler.acquire.not_ready",
                module=module_name,
                source=source_id,
                attempt=attempt,
                of=ACQUIRE_MAX_ATTEMPTS,
            )
            if attempt == 1:
                from .engine.upstream_dispatch import dispatch_missing_bundle_sources

                await dispatch_missing_bundle_sources(source_id)
            if attempt < ACQUIRE_MAX_ATTEMPTS:
                await asyncio.sleep(ACQUIRE_RETRY_SECONDS)

        logger.warning(
            "scheduler.acquire.exhausted",
            module=module_name,
            source=source_id,
            attempts=ACQUIRE_MAX_ATTEMPTS,
        )
        await _record_failed_day(module_id, module_name)
    finally:
        _acquire_state.pop(module_id, None)


async def _do_module_run(module_id: int, module_name: str) -> None:
    """Run one analysis (analyse + push) for a module — the actual work."""
    from .engine.runner import ActiveRunExists, ModuleRunner

    try:
        async with async_session_factory() as session:
            runner = ModuleRunner(session)
            queued = await runner.create_run(module_id, triggered_by="schedule")
            summary = await runner.run_run(queued["run_id"])
        logger.info(
            "scheduler.module.done",
            module=module_name,
            module_id=module_id,
            run_id=summary.get("run_id"),
            status=summary.get("status"),
        )
    except ActiveRunExists as e:
        logger.warning(
            "scheduler.module.skipped_active_run",
            module=module_name,
            module_id=module_id,
            active_run_id=e.run_id,
            active_status=e.status,
        )
    except Exception as e:
        logger.error(
            "scheduler.module.failed",
            module=module_name,
            module_id=module_id,
            error=str(e),
        )


async def pull_module_source(module_id: int) -> str:
    """Pull this module's source once, if it is one we poll. Returns the source id
    pulled ("" if there was nothing to pull).

    The manual Run path uses this. Analysis reads the DB, and for an out-of-band
    source (`bundle_pull`) the day's bundle may simply not be in it yet — so a
    click on Run would honestly report "no data" while the data sat one HTTP
    request away. Clicking Run means "give me a result", so fetch first.

    Unlike the scheduled path this does *not* retry for hours: a human is waiting
    on the click. One attempt, then analyse whatever is there.
    """
    from .core.engine_models import AnalysisModule
    from .ingest.registry import get_source
    from .ingest.spec import POLLED_ADAPTERS

    async with async_session_factory() as session:
        module = await session.get(AnalysisModule, module_id)
        if module is None:
            return ""
        sc = await get_source(session, module.source)
        if sc is None or not sc.enabled or sc.adapter not in POLLED_ADAPTERS:
            return ""  # pushed to us, or not a source we fetch — nothing to do
        source_id = module.source

    try:
        ingested, duplicated = await poll_source(source_id)
        logger.info(
            "scheduler.manual_pull",
            module_id=module_id,
            source=source_id,
            ingested=ingested,
            duplicated=duplicated,
        )
    except Exception as e:
        # A collector being down must not sink the run — analyse what we have.
        logger.error("scheduler.manual_pull.failed", source=source_id, error=str(e))
    return source_id


async def _acquire_plan(module_id: int) -> tuple[bool, str, bool] | None:
    """Return whether to retry, the source id, and whether empty is valid.

    Content monitors set ``allow_empty_day`` because a published bundle with no
    new article is a valid result. It does not make a missing bundle valid.
    """
    from .core.engine_models import AnalysisModule
    from .ingest.registry import get_source
    from .ingest.spec import POLLED_ADAPTERS

    async with async_session_factory() as session:
        module = await session.get(AnalysisModule, module_id)
        if module is None or not module.enabled:
            return None
        fc = module.filter_config or {}
        time_mode = fc.get("time_mode", "today")
        allow_empty_day = bool(fc.get("allow_empty_day"))
        if time_mode not in (None, "today", "previous_day"):
            return (False, module.source, allow_empty_day)
        sc = await get_source(session, module.source)
        polled = sc is not None and sc.enabled and sc.adapter in POLLED_ADAPTERS
        return (polled, module.source, allow_empty_day)


async def _target_present(module_id: int) -> bool:
    """True if the module's target day is already ingested.

    Scheduled GitHub analysis uses ``previous_day`` because today's upstream
    bundle is partial until tomorrow morning; ordinary tasks keep today's date.
    """
    from datetime import datetime, timedelta, timezone

    from .core.engine_models import AnalysisModule
    from .core.models import ItemRecord, PullState

    async with async_session_factory() as session:
        module = await session.get(AnalysisModule, module_id)
        if module is None:
            return False
        fc = module.filter_config or {}
        sources = fc.get("sources") or [module.source]
        now = datetime.now(timezone.utc)
        target = (
            (now - timedelta(days=1)).strftime("%Y-%m-%d")
            if fc.get("time_mode") == "previous_day"
            else now.strftime("%Y-%m-%d")
        )
        stmt = (
            select(func.count())
            .select_from(ItemRecord)
            .where(ItemRecord.source.in_(sources), ItemRecord.collect_date == target)
        )
        if module.source_ref:
            stmt = stmt.where(ItemRecord.source_ref == module.source_ref)
        if (await session.execute(stmt)).scalar_one() > 0:
            return True
        if not (fc.get("allow_empty_day") and fc.get("time_mode") in ("today", "previous_day")):
            return False
        state = await session.get(PullState, module.source)
        return bool(state and state.last_date >= target)


async def _record_failed_day(module_id: int, module_name: str) -> None:
    """Record a failed run for a day whose data never arrived — visible in
    Run History, and (having no result) nothing is pushed."""
    from datetime import datetime, timezone

    from .core.engine_models import AnalysisModule, AnalysisRun

    now = datetime.now(timezone.utc)
    async with async_session_factory() as session:
        module = await session.get(AnalysisModule, module_id)
        source_id = module.source if module else ""
        failure = _last_pull_failure.get(source_id) or {}
        detail = ""
        if failure:
            detail = (
                f" 最近失败: 源 {failure.get('source', source_id)}, "
                f"日期 {failure.get('date', '')}, 类别 {failure.get('category', '')}。"
            )
        msg = (
            f"当天数据未到达:{ACQUIRE_MAX_ATTEMPTS} 次拉取"
            f"(每 {ACQUIRE_RETRY_SECONDS // 60} 分钟一次)后仍无今日数据,取消当天分析。"
            f"{detail}"
        )
        run = AnalysisRun(
            module_id=module_id,
            status="failed",
            triggered_by="schedule",
            error=msg,
            started_at=now,
            finished_at=now,
        )
        session.add(run)
        await session.commit()
        await session.refresh(run)
        run_id = run.id
    logger.warning("scheduler.acquire.day_failed", module=module_name, module_id=module_id)
    from .engine.alerts import notify_acquire_exhausted

    await notify_acquire_exhausted(
        module_id=module_id,
        module_name=module_name,
        source_id=source_id,
        attempts=ACQUIRE_MAX_ATTEMPTS,
        interval_minutes=ACQUIRE_RETRY_SECONDS // 60,
        run_id=run_id,
        message=msg,
    )


async def _load_module_schedules(scheduler: AsyncIOScheduler) -> int:
    """Read enabled modules with schedule_cron and register them as jobs.

    Removes any previously-scheduled module jobs first so reload is idempotent.
    Returns the number of modules scheduled.
    """
    from .core.engine_models import AnalysisModule

    for job in scheduler.get_jobs():
        if job.id.startswith(MODULE_JOB_PREFIX):
            scheduler.remove_job(job.id)

    count = 0
    async with async_session_factory() as session:
        stmt = select(AnalysisModule).where(AnalysisModule.enabled.is_(True))
        result = await session.execute(stmt)
        for module in result.scalars().all():
            cron = (module.schedule_cron or "").strip()
            if not cron:
                continue
            try:
                trigger = CronTrigger.from_crontab(cron, timezone=SCHEDULER_TIMEZONE)
            except Exception as e:
                logger.warning(
                    "scheduler.bad_cron",
                    module=module.name,
                    cron=cron,
                    error=str(e),
                )
                continue
            scheduler.add_job(
                _run_module_job,
                trigger,
                args=[module.id, module.name],
                id=f"{MODULE_JOB_PREFIX}{module.id}",
                name=f"module:{module.name}",
                replace_existing=True,
                **SINGLE_INSTANCE_JOB_DEFAULTS,
            )
            count += 1
            logger.info(
                "scheduler.module.registered",
                module=module.name,
                module_id=module.id,
                cron=cron,
            )
    return count


async def reload_module_schedules() -> int:
    """Reload module schedules after module create/update/delete. Idempotent."""
    scheduler = get_scheduler()
    if not scheduler.running:
        logger.warning("scheduler.reload.skipped", reason="not running")
        return 0
    return await _load_module_schedules(scheduler)


def acquire_state() -> list[dict]:
    """Scheduled jobs currently waiting in the acquire retry loop."""
    return [dict(v) for v in _acquire_state.values()]


def previous_fire_time(cron: str, now: datetime | None = None) -> datetime | None:
    """Latest UTC fire time of ``cron`` at or before ``now`` (None if invalid)."""
    now = _aware(now) or _utcnow()
    try:
        trigger = CronTrigger.from_crontab(cron, timezone=SCHEDULER_TIMEZONE)
    except Exception:
        return None
    for days_back in range(0, 370):
        day_start = (now - timedelta(days=days_back)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        nxt = trigger.get_next_fire_time(None, day_start)
        best = None
        guard = 0
        while nxt is not None and nxt <= now and guard < 5000:
            best = nxt
            nxt = trigger.get_next_fire_time(nxt, nxt + timedelta(seconds=1))
            guard += 1
        if best is not None:
            return _aware(best)
    return None


def _current_window(module, now: datetime) -> tuple[str, str | None, datetime | None]:
    """Describe the window a manual "Run now" would analyse, and its anchor date."""
    fc = module.filter_config or {}
    mode = fc.get("time_mode", "today")
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if mode == "previous_day":
        return f"previous_day ({yesterday} UTC)", yesterday, None
    if mode == "date":
        target = fc.get("target_date") or today
        return f"date ({target})", target, None
    if mode == "range":
        date_from = fc.get("date_from") or today
        date_to = fc.get("date_to") or today
        return f"range ({date_from}..{date_to})", None, None
    if mode == "rolling":
        hours = int(fc.get("window_hours", 24))
        start = now - timedelta(hours=hours)
        return f"rolling last {hours}h (since {start.isoformat()})", None, start
    return f"today ({today} UTC)", today, None


def _recovery_info(module, prev: datetime | None, now: datetime, acquiring: bool) -> dict:
    """Say what "Run now" actually does, and block it when it would mislead."""
    desc, target_date, rolling_start = _current_window(module, now)
    fc = module.filter_config or {}
    mode = fc.get("time_mode", "today")
    allowed = True
    reason = ""
    if acquiring:
        allowed = False
        reason = "Already waiting in the acquire loop; starting another run could duplicate a push."
    elif prev is None:
        allowed = False
        reason = "No valid previous fire time to recover."
    elif mode == "rolling":
        if rolling_start is not None and prev < rolling_start:
            allowed = False
            reason = "The current rolling window no longer covers the missed fire time."
    elif mode == "range":
        date_from = fc.get("date_from") or now.strftime("%Y-%m-%d")
        date_to = fc.get("date_to") or now.strftime("%Y-%m-%d")
        prev_date = prev.strftime("%Y-%m-%d")
        if not (date_from <= prev_date <= date_to):
            allowed = False
            reason = (
                f"Current window is {date_from}..{date_to}, which does not include the missed "
                f"date {prev_date}."
            )
    else:
        prev_date = prev.strftime("%Y-%m-%d")
        if target_date != prev_date:
            allowed = False
            reason = (
                f"Current window targets {target_date}, but the missed fire was {prev_date}. "
                "Running now would analyse a different day, not backfill that date."
            )
    return {
        "current_window": desc,
        "recovery_allowed": allowed,
        "recovery_block_reason": reason,
        "recovery_label": "Run now (current window only — not the original date)",
    }


async def schedule_status(now: datetime | None = None) -> dict:
    """Visible recovery view for the latest scheduled fire of each module.

    Manual and preview runs deliberately do not count as scheduled results:
    letting them cover a missed trigger would hide the gap. Only the most
    recent fire time is checked; older missed fires are not enumerated.
    """
    from .core.engine_models import AnalysisModule, AnalysisRun

    now = _aware(now) or _utcnow()
    scheduler = get_scheduler()
    jobs = {j.id: j for j in scheduler.get_jobs()}
    async with async_session_factory() as session:
        modules = (
            (
                await session.execute(
                    select(AnalysisModule)
                    .where(AnalysisModule.enabled.is_(True))
                    .order_by(AnalysisModule.id)
                )
            )
            .scalars()
            .all()
        )
        module_ids = [m.id for m in modules]
        runs = (
            (
                await session.execute(
                    select(AnalysisRun)
                    .where(AnalysisRun.module_id.in_(module_ids))
                    .order_by(AnalysisRun.id.desc())
                    .limit(2000)
                )
            )
            .scalars()
            .all()
            if module_ids
            else []
        )

    by_module: dict[int, list] = {}
    for r in runs:
        by_module.setdefault(r.module_id, []).append(r)

    out = []
    interrupted = []
    for m in modules:
        cron = (m.schedule_cron or "").strip()
        prev = previous_fire_time(cron, now) if cron else None
        acquiring = m.id in _acquire_state
        recovery = _recovery_info(m, prev, now, acquiring)
        # Only schedule-triggered runs are evidence about a scheduled fire.
        scheduled = [
            r for r in by_module.get(m.id, []) if r.triggered_by == "schedule"
        ]
        recent = []
        if prev is not None:
            for r in scheduled:
                started = _aware(r.started_at)
                if started is not None and started >= prev:
                    recent.append(r)
        for r in scheduled:
            if r.status == "failed" and "interrupted by restart" in (r.error or ""):
                interrupted.append(
                    {
                        "run_id": r.id,
                        "module_id": m.id,
                        "module_name": m.name,
                        "started_at": _aware(r.started_at).isoformat()
                        if r.started_at
                        else None,
                        "error": r.error,
                        **recovery,
                    }
                )
                break
        job = jobs.get(f"{MODULE_JOB_PREFIX}{m.id}")
        last = scheduled[0] if scheduled else None
        state = "manual"
        if cron and prev is None:
            state = "invalid"
        elif cron:
            if acquiring:
                state = "acquiring"
            elif any(r.status in ("completed", "running", "queued") for r in recent):
                state = "ok"
            elif any(r.status == "failed" for r in recent):
                state = "failed"
            else:
                state = "missed"
        out.append(
            {
                "module_id": m.id,
                "module_name": m.name,
                "schedule_cron": cron,
                "state": state,
                "previous_fire": prev.isoformat() if prev else None,
                "next_run": job.next_run_time.isoformat()
                if job and getattr(job, "next_run_time", None)
                else None,
                "last_scheduled_run": {
                    "id": last.id,
                    "status": last.status,
                    "triggered_by": last.triggered_by,
                    "started_at": _aware(last.started_at).isoformat()
                    if last.started_at
                    else None,
                    "error": last.error or "",
                }
                if last
                else None,
                **recovery,
            }
        )
    return {
        "timezone": SCHEDULER_TIMEZONE,
        "misfire_grace_seconds": MISFIRE_GRACE_SECONDS,
        "scope": "latest_scheduled_fire_only",
        "scope_note": (
            "Only the most recent scheduled fire time per enabled module is checked. "
            "Manual/test/preview runs do not count as scheduled results, and older "
            "missed fires are not enumerated."
        ),
        "misfire_note": (
            "misfire grace only covers a delay while the process is alive; it does not fire "
            "triggers missed during process downtime. Only the latest missed fire may be "
            "listed, and manual recovery runs the module's current window — not the original date."
        ),
        "single_instance": "max_instances=1 and coalesce=True (one scheduler process only)",
        "modules": out,
        "acquiring": acquire_state(),
        "interrupted_runs": interrupted,
    }

def list_schedules() -> list[dict]:
    """Return all scheduled jobs for display."""
    scheduler = get_scheduler()
    jobs = []
    for job in scheduler.get_jobs():
        jobs.append(
            {
                "id": job.id,
                "name": job.name,
                "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
                "trigger": str(job.trigger),
            }
        )
    jobs.sort(key=lambda j: j["next_run"] or "9")
    return jobs


def start_scheduler() -> None:
    import asyncio

    scheduler = get_scheduler()
    scheduler.start()

    async def _load_all():
        from zoneinfo import ZoneInfo

        from .engine.upstream_dispatch import dispatch_missing_bundle_sources

        await _load_module_schedules(scheduler)
        await _load_pull_jobs(scheduler)
        scheduler.add_job(
            dispatch_missing_bundle_sources,
            CronTrigger.from_crontab(UPSTREAM_DISPATCH_CRON, timezone=SCHEDULER_TIMEZONE),
            id=UPSTREAM_DISPATCH_JOB_ID,
            name="dispatch missing upstream bundles",
            replace_existing=True,
            **SINGLE_INSTANCE_JOB_DEFAULTS,
        )
        now = _utcnow()
        if now.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%H:%M") >= "07:30":
            await dispatch_missing_bundle_sources()
        await _recover_missed_today_modules(now)

    loop = asyncio.get_event_loop()
    if loop.is_running():
        loop.create_task(_load_all())
    else:
        asyncio.run(_load_all())
    logger.info("scheduler.started")


async def _recover_missed_today_modules(now: datetime) -> None:
    """Resume today's scheduled acquisitions after a process restart."""
    import asyncio

    from .core.engine_models import AnalysisModule, AnalysisRun

    async with async_session_factory() as session:
        modules = (
            await session.execute(
                select(AnalysisModule).where(AnalysisModule.enabled.is_(True))
            )
        ).scalars().all()
        for module in modules:
            cron = (module.schedule_cron or "").strip()
            prev = previous_fire_time(cron, now) if cron else None
            if prev is None or prev.date() != now.date():
                continue
            exists = await session.scalar(
                select(AnalysisRun.id)
                .where(
                    AnalysisRun.module_id == module.id,
                    AnalysisRun.triggered_by.not_in(("test", "preview")),
                    AnalysisRun.started_at >= prev,
                )
                .limit(1)
            )
            if exists is None:
                logger.warning(
                    "scheduler.module.recovering_missed_fire",
                    module=module.name,
                    module_id=module.id,
                    previous_fire=prev.isoformat(),
                )
                asyncio.create_task(_run_module_job(module.id, module.name))


def shutdown_scheduler() -> None:
    scheduler = get_scheduler()
    if scheduler.running:
        scheduler.shutdown(wait=False)
    logger.info("scheduler.stopped")


__all__ = [
    "get_scheduler",
    "start_scheduler",
    "shutdown_scheduler",
    "reload_module_schedules",
    "reload_pull_jobs",
    "poll_source",
    "list_schedules",
    "schedule_status",
    "previous_fire_time",
    "acquire_state",
]
