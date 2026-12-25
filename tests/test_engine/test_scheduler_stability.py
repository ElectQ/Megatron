"""Scheduler UTC timezone, misfire defaults and visible manual recovery state."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from megatron.core.db import async_session_factory
from megatron.core.engine_models import AnalysisModule, AnalysisRun, LLMProvider, PromptTemplate
import megatron.scheduler as sched


@pytest.mark.asyncio
async def test_scheduler_uses_utc_triggers_and_single_instance_defaults(monkeypatch):
    monkeypatch.setattr(sched, "_scheduler", None)
    scheduler = sched.get_scheduler()
    assert str(scheduler.timezone) == "UTC"
    defaults = scheduler._job_defaults
    assert defaults["coalesce"] is True
    assert defaults["max_instances"] == 1
    assert defaults["misfire_grace_time"] == sched.MISFIRE_GRACE_SECONDS

    async with async_session_factory() as s:
        prompt = PromptTemplate(name="sched-p", template="x")
        provider = LLMProvider(name="sched-llm", model="m")
        s.add_all([prompt, provider])
        await s.commit()
        await s.refresh(prompt)
        await s.refresh(provider)
        m = AnalysisModule(
            name="sched-m",
            source="twitter",
            prompt_template_id=prompt.id,
            provider_id=provider.id,
            schedule_cron="0 1 * * *",
            enabled=True,
        )
        s.add(m)
        await s.commit()
        module_id = m.id

    try:
        count = await sched._load_module_schedules(scheduler)
        assert count == 1
        job = scheduler.get_job(f"module_{module_id}")
        assert str(job.trigger.timezone) == "UTC"
        assert job.max_instances == 1
        assert job.coalesce is True
    finally:
        for job in scheduler.get_jobs():
            scheduler.remove_job(job.id)


def test_previous_fire_time_is_utc():
    now = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    assert sched.previous_fire_time("0 1 * * *", now) == datetime(
        2026, 7, 15, 1, 0, tzinfo=timezone.utc
    )
    # 01:00 UTC on the 15th has not fired yet -> previous is the 14th.
    early = datetime(2026, 7, 15, 0, 30, tzinfo=timezone.utc)
    assert sched.previous_fire_time("0 1 * * *", early) == datetime(
        2026, 7, 14, 1, 0, tzinfo=timezone.utc
    )
    assert sched.previous_fire_time("not a cron", now) is None


async def _seed_module(name, cron="0 1 * * *"):
    async with async_session_factory() as s:
        prompt = PromptTemplate(name=f"p-{name}", template="x")
        provider = LLMProvider(name=f"llm-{name}", model="m")
        s.add_all([prompt, provider])
        await s.commit()
        await s.refresh(prompt)
        await s.refresh(provider)
        m = AnalysisModule(
            name=name,
            source="twitter",
            prompt_template_id=prompt.id,
            provider_id=provider.id,
            schedule_cron=cron,
            enabled=True,
        )
        s.add(m)
        await s.commit()
        return m.id


@pytest.mark.asyncio
async def test_schedule_status_reports_missed_preview_exclusion_and_interrupted(monkeypatch):
    monkeypatch.setattr(sched, "_scheduler", None)
    now = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    missed_id = await _seed_module("missed-m")
    ok_id = await _seed_module("ok-m")
    preview_only_id = await _seed_module("preview-only-m")

    async with async_session_factory() as s:
        # Completed official run after today's 01:00 UTC fire covers ok-m.
        s.add(
            AnalysisRun(
                module_id=ok_id,
                status="completed",
                triggered_by="schedule",
                started_at=datetime(2026, 7, 15, 1, 5),
                finished_at=datetime(2026, 7, 15, 1, 10),
            )
        )
        # A preview run must NOT count as the scheduled result.
        s.add(
            AnalysisRun(
                module_id=preview_only_id,
                status="completed",
                triggered_by="test",
                started_at=datetime(2026, 7, 15, 1, 5),
                finished_at=datetime(2026, 7, 15, 1, 6),
                result={"preview": True},
            )
        )
        # A run interrupted by restart is listed for manual recovery.
        s.add(
            AnalysisRun(
                module_id=missed_id,
                status="failed",
                triggered_by="schedule",
                error="interrupted by restart",
                started_at=datetime(2026, 7, 14, 1, 5),
                finished_at=datetime(2026, 7, 15, 0, 1),
            )
        )
        await s.commit()

    status = await sched.schedule_status(now=now)
    assert status["timezone"] == "UTC"
    assert "does NOT" not in status["misfire_note"]  # honest wording, no fake recovery claim
    assert "process downtime" in status["misfire_note"] or "while the process" in status["misfire_note"]
    states = {m["module_name"]: m["state"] for m in status["modules"]}
    assert states["missed-m"] == "missed"
    assert states["ok-m"] == "ok"
    assert states["preview-only-m"] == "missed"
    assert any(r["module_name"] == "missed-m" for r in status["interrupted_runs"])


@pytest.mark.asyncio
async def test_acquire_waiting_state_is_visible_then_cleared(monkeypatch):
    seen = []
    calls = {"fail": 0}

    async def fake_plan(_module_id):
        return (True, "src1", False)

    async def fake_poll(_source_id):
        return (0, 0)

    async def fake_present(_module_id):
        return False

    async def fake_sleep(_seconds):
        seen.append(list(sched.acquire_state()))

    async def fake_run(_module_id, _name):
        pass

    async def fake_fail(_module_id, _name):
        calls["fail"] += 1

    monkeypatch.setattr("asyncio.sleep", fake_sleep)
    monkeypatch.setattr(sched, "_acquire_plan", fake_plan)
    monkeypatch.setattr(sched, "poll_source", fake_poll)
    monkeypatch.setattr(sched, "_target_present", fake_present)
    monkeypatch.setattr(sched, "_do_module_run", fake_run)
    monkeypatch.setattr(sched, "_record_failed_day", fake_fail)

    await sched._run_module_job(77, "waiting-module")
    assert calls["fail"] == 1
    assert len(seen) == sched.ACQUIRE_MAX_ATTEMPTS - 1
    assert seen[0][0]["module_id"] == 77 and seen[0][0]["attempt"] == 1
    assert len(seen[0][0]) and seen[0][0]["next_retry_at"]
    assert sched.acquire_state() == []  # cleared once the job ends


@pytest.mark.asyncio
async def test_interrupted_runs_are_reset_and_visible():
    from megatron.engine.runner import reset_interrupted_runs

    module_id = await _seed_module("interrupt-m")
    async with async_session_factory() as s:
        run = AnalysisRun(module_id=module_id, status="running", triggered_by="schedule")
        s.add(run)
        await s.commit()
        await s.refresh(run)
        run_id = run.id

    async with async_session_factory() as s:
        count = await reset_interrupted_runs(s)
        run = await s.get(AnalysisRun, run_id)
    assert count >= 1
    assert run.status == "failed"
    assert run.error == "interrupted by restart"


@pytest.mark.asyncio
async def test_manual_runs_do_not_mask_a_missed_scheduled_fire(monkeypatch):
    monkeypatch.setattr(sched, "_scheduler", None)
    now = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    module_id = await _seed_module("manual-mask-m")

    async with async_session_factory() as s:
        # A human clicked Run after the scheduled time; that is not a scheduled result.
        s.add(
            AnalysisRun(
                module_id=module_id,
                status="completed",
                triggered_by="manual",
                started_at=datetime(2026, 7, 15, 2, 0),
                finished_at=datetime(2026, 7, 15, 2, 5),
            )
        )
        await s.commit()

    status = await sched.schedule_status(now=now)
    assert status["scope"] == "latest_scheduled_fire_only"
    assert "most recent scheduled fire" in status["scope_note"]
    m = next(x for x in status["modules"] if x["module_id"] == module_id)
    assert m["state"] == "missed"
    assert m["recovery_allowed"] is True
    assert "current window" in m["recovery_label"]

    async with async_session_factory() as s:
        s.add(
            AnalysisRun(
                module_id=module_id,
                status="completed",
                triggered_by="schedule",
                started_at=datetime(2026, 7, 15, 2, 10),
                finished_at=datetime(2026, 7, 15, 2, 15),
            )
        )
        await s.commit()
    status2 = await sched.schedule_status(now=now)
    m2 = next(x for x in status2["modules"] if x["module_id"] == module_id)
    assert m2["state"] == "ok"


@pytest.mark.asyncio
async def test_recovery_is_labelled_current_window_and_blocked_across_days(monkeypatch):
    monkeypatch.setattr(sched, "_scheduler", None)
    module_id = await _seed_module("cross-day-m")  # time_mode defaults to today (UTC)

    # Missed fire was yesterday 01:00 UTC; current window targets today -> would be a different day.
    stale = await sched.schedule_status(now=datetime(2026, 7, 15, 0, 30, tzinfo=timezone.utc))
    m = next(x for x in stale["modules"] if x["module_id"] == module_id)
    assert m["state"] == "missed"
    assert m["previous_fire"].startswith("2026-07-14T01:00")
    assert "today (2026-07-15 UTC)" in m["current_window"]
    assert m["recovery_allowed"] is False
    assert "different day" in m["recovery_block_reason"]

    # Same day as the missed fire: recovery is allowed, but still labelled current window.
    same_day = await sched.schedule_status(now=datetime(2026, 7, 14, 12, 0, tzinfo=timezone.utc))
    m2 = next(x for x in same_day["modules"] if x["module_id"] == module_id)
    assert m2["state"] == "missed"
    assert m2["recovery_allowed"] is True
    assert m2["current_window"] == "today (2026-07-14 UTC)"


@pytest.mark.asyncio
async def test_acquiring_state_disables_duplicate_recovery_button(monkeypatch):
    monkeypatch.setattr(sched, "_scheduler", None)
    module_id = await _seed_module("acquiring-m")
    sched._acquire_state[module_id] = {
        "module_id": module_id,
        "module_name": "acquiring-m",
        "source_id": "src1",
        "attempt": 2,
        "max_attempts": sched.ACQUIRE_MAX_ATTEMPTS,
        "since": "2026-07-15T01:00:00+00:00",
        "next_retry_at": None,
    }
    try:
        status = await sched.schedule_status(now=datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc))
    finally:
        sched._acquire_state.clear()
    m = next(x for x in status["modules"] if x["module_id"] == module_id)
    assert m["state"] == "acquiring"
    assert m["recovery_allowed"] is False
    assert "duplicate" in m["recovery_block_reason"].lower()
