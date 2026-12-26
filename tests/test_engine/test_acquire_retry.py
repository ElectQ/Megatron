"""The scheduled-analysis acquire-with-retry loop (scheduler._run_module_job).

A polled 'today' source may not have landed by the task's fire time, so the job
re-pulls hourly up to ACQUIRE_MAX_ATTEMPTS. These tests drive the orchestration
directly — pull / presence / run are stubbed — so no HTTP and no real sleeps.
"""

from __future__ import annotations

import asyncio

import pytest

import megatron.scheduler as sched


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def _instant(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", _instant)


def _wire(monkeypatch, *, present_on, allow_empty_day=False):
    """Stub the loop's collaborators. `present_on` is the attempt number at which
    today's data appears (None = never). Returns a calls dict to assert on."""
    calls = {"poll": 0, "run": 0, "fail": 0}

    async def fake_plan(_module_id):
        return (True, "src1", allow_empty_day)

    async def fake_poll(_source_id):
        calls["poll"] += 1
        return (1, 0)

    async def fake_present(_module_id):
        return present_on is not None and calls["poll"] >= present_on

    async def fake_run(_module_id, _name):
        calls["run"] += 1

    async def fake_fail(_module_id, _name):
        calls["fail"] += 1

    monkeypatch.setattr(sched, "_acquire_plan", fake_plan)
    monkeypatch.setattr(sched, "poll_source", fake_poll)
    monkeypatch.setattr(sched, "_target_present", fake_present)
    monkeypatch.setattr(sched, "_do_module_run", fake_run)
    monkeypatch.setattr(sched, "_record_failed_day", fake_fail)
    return calls


@pytest.mark.asyncio
async def test_analyses_on_first_attempt_when_data_ready(monkeypatch):
    calls = _wire(monkeypatch, present_on=1)
    await sched._run_module_job(1, "m")
    assert calls == {"poll": 1, "run": 1, "fail": 0}


@pytest.mark.asyncio
async def test_retries_then_analyses_when_data_lands_late(monkeypatch):
    calls = _wire(monkeypatch, present_on=3)
    await sched._run_module_job(1, "m")
    # Pulled three times, analysed once on the third, never marked failed.
    assert calls == {"poll": 3, "run": 1, "fail": 0}


@pytest.mark.asyncio
async def test_marks_day_failed_after_five_empty_attempts(monkeypatch):
    calls = _wire(monkeypatch, present_on=None)
    await sched._run_module_job(1, "m")
    assert calls["poll"] == sched.ACQUIRE_MAX_ATTEMPTS
    assert calls["run"] == 0
    assert calls["fail"] == 1


@pytest.mark.asyncio
async def test_content_monitor_retries_until_empty_day_is_published(monkeypatch):
    calls = _wire(monkeypatch, present_on=3, allow_empty_day=True)
    await sched._run_module_job(1, "rss-website-briefing")
    assert calls == {"poll": 3, "run": 1, "fail": 0}


@pytest.mark.asyncio
async def test_pull_error_counts_as_a_failed_attempt_not_a_crash(monkeypatch):
    calls = _wire(monkeypatch, present_on=None)

    async def boom(_source_id):
        calls["poll"] += 1
        raise RuntimeError("network down")

    monkeypatch.setattr(sched, "poll_source", boom)
    await sched._run_module_job(1, "m")
    # Still exhausts the budget and fails the day rather than propagating.
    assert calls["poll"] == sched.ACQUIRE_MAX_ATTEMPTS
    assert calls["fail"] == 1


@pytest.mark.asyncio
async def test_non_polled_module_runs_once_without_retry(monkeypatch):
    calls = {"poll": 0, "run": 0, "fail": 0}

    async def plan_no_retry(_module_id):
        return (False, "src1", False)

    async def fake_poll(_source_id):
        calls["poll"] += 1
        return (0, 0)

    async def fake_run(_module_id, _name):
        calls["run"] += 1

    async def fake_fail(_module_id, _name):
        calls["fail"] += 1

    monkeypatch.setattr(sched, "_acquire_plan", plan_no_retry)
    monkeypatch.setattr(sched, "poll_source", fake_poll)
    monkeypatch.setattr(sched, "_do_module_run", fake_run)
    monkeypatch.setattr(sched, "_record_failed_day", fake_fail)

    await sched._run_module_job(1, "m")
    assert calls == {"poll": 0, "run": 1, "fail": 0}


@pytest.mark.asyncio
async def test_missing_module_is_a_noop(monkeypatch):
    async def gone(_module_id):
        return None

    ran = {"n": 0}

    async def fake_run(_module_id, _name):
        ran["n"] += 1

    monkeypatch.setattr(sched, "_acquire_plan", gone)
    monkeypatch.setattr(sched, "_do_module_run", fake_run)
    await sched._run_module_job(1, "m")
    assert ran["n"] == 0


# --- DB-backed helpers ------------------------------------------------------

from datetime import datetime, timezone  # noqa: E402


async def _seed_source(session, name, adapter, enabled=True):
    from megatron.core.models import SourceConfig

    session.add(
        SourceConfig(
            name=name, source_type="test", adapter=adapter, enabled=enabled, kind="test"
        )
    )
    await session.commit()


async def _seed_module(session, name, source, filter_config):
    from megatron.core.engine_models import AnalysisModule, LLMProvider, PromptTemplate

    prompt = PromptTemplate(name=f"p_{name}", template="x")
    provider = LLMProvider(name=f"llm_{name}", model="m")
    session.add_all([prompt, provider])
    await session.commit()
    await session.refresh(prompt)
    await session.refresh(provider)

    m = AnalysisModule(
        name=name,
        source=source,
        filter_config=filter_config,
        prompt_template_id=prompt.id,
        provider_id=provider.id,
        schedule_cron="0 1 * * *",
        enabled=True,
    )
    session.add(m)
    await session.commit()
    await session.refresh(m)
    return m.id


async def _add_item(session, source, collect_date):
    from megatron.core.models import ItemRecord

    now = datetime.now(timezone.utc)
    session.add(
        ItemRecord(
            item_id=f"{source}-{collect_date}-x",
            source=source,
            collect_date=collect_date,
            published_at=now,
            collected_at=now,
        )
    )
    await session.commit()


@pytest.mark.asyncio
async def test_target_present_reflects_today_and_previous_day():
    from datetime import timedelta

    from megatron.core.db import async_session_factory

    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    async with async_session_factory() as s:
        await _seed_source(s, "src_tp", "bundle_pull")
        today_mid = await _seed_module(s, "mod_tp", "src_tp", {"time_mode": "today"})
        previous_mid = await _seed_module(
            s, "mod_prev", "src_tp", {"time_mode": "previous_day"}
        )

    assert await sched._target_present(today_mid) is False
    assert await sched._target_present(previous_mid) is False

    async with async_session_factory() as s:
        await _add_item(s, "src_tp", yesterday)
    assert await sched._target_present(today_mid) is False
    assert await sched._target_present(previous_mid) is True

    async with async_session_factory() as s:
        await _add_item(s, "src_tp", today)
    assert await sched._target_present(today_mid) is True


@pytest.mark.asyncio
async def test_target_present_accepts_a_published_empty_day():
    from megatron.core.db import async_session_factory
    from megatron.core.models import PullState

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    async with async_session_factory() as s:
        await _seed_source(s, "src_empty", "bundle_pull")
        mid = await _seed_module(
            s,
            "mod_empty",
            "src_empty",
            {"time_mode": "today", "allow_empty_day": True},
        )
        s.add(PullState(source="src_empty", last_date=today))
        await s.commit()

    assert await sched._target_present(mid) is True


@pytest.mark.asyncio
async def test_acquire_plan_retries_for_polled_target_day_sources():
    from megatron.core.db import async_session_factory

    async with async_session_factory() as s:
        await _seed_source(s, "src_poll", "bundle_pull")
        await _seed_source(s, "src_native", "native")
        polled_today = await _seed_module(s, "m_pt", "src_poll", {"time_mode": "today"})
        polled_previous = await _seed_module(
            s, "m_pp", "src_poll", {"time_mode": "previous_day"}
        )
        polled_date = await _seed_module(s, "m_pd", "src_poll", {"time_mode": "date"})
        native_today = await _seed_module(s, "m_nt", "src_native", {"time_mode": "today"})

    assert await sched._acquire_plan(polled_today) == (True, "src_poll", False)
    assert await sched._acquire_plan(polled_previous) == (True, "src_poll", False)
    assert await sched._acquire_plan(polled_date) == (False, "src_poll", False)
    assert await sched._acquire_plan(native_today) == (False, "src_native", False)
    assert await sched._acquire_plan(999999) is None


# --- Manual Run pulls before analysing -------------------------------------


@pytest.mark.asyncio
async def test_content_monitor_runs_once_when_day_is_empty(monkeypatch):
    calls = {"poll": 0, "run": 0, "fail": 0}

    async def plan(_module_id):
        return (True, "rss-website", True)

    async def poll(_source_id):
        calls["poll"] += 1
        return (0, 0)

    async def run(_module_id, _name):
        calls["run"] += 1

    async def present(_module_id):
        return True

    async def fail(_module_id, _name):
        calls["fail"] += 1

    monkeypatch.setattr(sched, "_acquire_plan", plan)
    monkeypatch.setattr(sched, "poll_source", poll)
    monkeypatch.setattr(sched, "_do_module_run", run)
    monkeypatch.setattr(sched, "_target_present", present)
    monkeypatch.setattr(sched, "_record_failed_day", fail)

    await sched._run_module_job(1, "rss-website-briefing")
    assert calls == {"poll": 1, "run": 1, "fail": 0}


@pytest.mark.asyncio
async def test_manual_pull_fetches_a_polled_source():
    """Clicking Run must fetch first — analysis reads the DB, and a polled source's
    day may not be there yet."""
    from megatron.core.db import async_session_factory

    async with async_session_factory() as s:
        await _seed_source(s, "src_manual", "bundle_pull")
        mid = await _seed_module(s, "mod_manual", "src_manual", {"time_mode": "today"})

    pulled = []

    async def fake_poll(source_id):
        pulled.append(source_id)
        return (3, 0)

    import pytest as _pytest  # noqa: F401

    orig = sched.poll_source
    sched.poll_source = fake_poll
    try:
        got = await sched.pull_module_source(mid)
    finally:
        sched.poll_source = orig

    assert got == "src_manual"
    assert pulled == ["src_manual"]


@pytest.mark.asyncio
async def test_manual_pull_skips_a_pushed_source():
    """Nothing to fetch for a source that pushes to us — don't hit the network."""
    from megatron.core.db import async_session_factory

    async with async_session_factory() as s:
        await _seed_source(s, "src_push", "http_push")
        mid = await _seed_module(s, "mod_push", "src_push", {"time_mode": "today"})

    pulled = []

    async def fake_poll(source_id):
        pulled.append(source_id)
        return (0, 0)

    orig = sched.poll_source
    sched.poll_source = fake_poll
    try:
        got = await sched.pull_module_source(mid)
    finally:
        sched.poll_source = orig

    assert got == ""
    assert pulled == []


@pytest.mark.asyncio
async def test_manual_pull_failure_does_not_sink_the_run():
    """A dead collector must not stop the analysis — run on whatever we have."""
    from megatron.core.db import async_session_factory

    async with async_session_factory() as s:
        await _seed_source(s, "src_dead", "bundle_pull")
        mid = await _seed_module(s, "mod_dead", "src_dead", {"time_mode": "today"})

    async def boom(_source_id):
        raise RuntimeError("collector down")

    orig = sched.poll_source
    sched.poll_source = boom
    try:
        got = await sched.pull_module_source(mid)  # must not raise
    finally:
        sched.poll_source = orig

    assert got == "src_dead"


@pytest.mark.asyncio
async def test_acquire_does_not_run_when_pull_raises_even_if_old_target_exists(monkeypatch):
    calls = {"poll": 0, "run": 0, "fail": 0}

    async def plan(_module_id):
        return (True, "src1", False)

    async def poll(_source_id):
        calls["poll"] += 1
        raise RuntimeError("collector 503")

    async def present(_module_id):
        return True  # old target-day rows already exist

    async def run(_module_id, _name):
        calls["run"] += 1

    async def fail(_module_id, _name):
        calls["fail"] += 1

    monkeypatch.setattr(sched, "_acquire_plan", plan)
    monkeypatch.setattr(sched, "poll_source", poll)
    monkeypatch.setattr(sched, "_target_present", present)
    monkeypatch.setattr(sched, "_do_module_run", run)
    monkeypatch.setattr(sched, "_record_failed_day", fail)
    await sched._run_module_job(1, "m")

    assert calls == {"poll": sched.ACQUIRE_MAX_ATTEMPTS, "run": 0, "fail": 1}


@pytest.mark.asyncio
async def test_acquire_does_not_run_when_pull_reports_last_failure(monkeypatch):
    calls = {"poll": 0, "run": 0, "fail": 0}

    async def plan(_module_id):
        return (True, "src1", False)

    async def poll(source_id):
        calls["poll"] += 1
        sched._last_pull_failure[source_id] = {
            "source": source_id,
            "date": "2026-07-11",
            "category": "day_missing",
        }

    async def present(_module_id):
        return True  # old target-day rows already exist

    async def run(_module_id, _name):
        calls["run"] += 1

    async def fail(_module_id, _name):
        calls["fail"] += 1

    monkeypatch.setattr(sched, "_acquire_plan", plan)
    monkeypatch.setattr(sched, "poll_source", poll)
    monkeypatch.setattr(sched, "_target_present", present)
    monkeypatch.setattr(sched, "_do_module_run", run)
    monkeypatch.setattr(sched, "_record_failed_day", fail)
    try:
        await sched._run_module_job(1, "m")
    finally:
        sched._last_pull_failure.pop("src1", None)

    assert calls == {"poll": sched.ACQUIRE_MAX_ATTEMPTS, "run": 0, "fail": 1}


@pytest.mark.asyncio
async def test_acquire_runs_only_after_a_clean_pull_round(monkeypatch):
    calls = {"poll": 0, "run": 0, "fail": 0}

    async def plan(_module_id):
        return (True, "src1", False)

    async def poll(_source_id):
        calls["poll"] += 1
        if calls["poll"] == 1:
            raise RuntimeError("transient 503")

    async def present(_module_id):
        return True

    async def run(_module_id, _name):
        calls["run"] += 1

    async def fail(_module_id, _name):
        calls["fail"] += 1

    monkeypatch.setattr(sched, "_acquire_plan", plan)
    monkeypatch.setattr(sched, "poll_source", poll)
    monkeypatch.setattr(sched, "_target_present", present)
    monkeypatch.setattr(sched, "_do_module_run", run)
    monkeypatch.setattr(sched, "_record_failed_day", fail)
    await sched._run_module_job(1, "m")

    assert calls == {"poll": 2, "run": 1, "fail": 0}
