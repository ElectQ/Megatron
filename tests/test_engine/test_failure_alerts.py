"""Proactive alerts for critical failures: triggers, exclusions and safety."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

import megatron.plugins.webhooks  # noqa: F401  register channel plugins
import megatron.scheduler as sched
from megatron.core.db import async_session_factory
from megatron.core.engine_models import (
    AnalysisModule,
    AnalysisRun,
    DeliveryLog,
    LLMProvider,
    PromptTemplate,
    SystemSetting,
    WebhookChannel,
)
from megatron.core.models import ItemRecord
from megatron.engine import alerts
from megatron.engine.delivery import DeliveryService, recover_unfinished_deliveries
from megatron.engine.runner import ModuleRunner, analysis_result_for
from megatron.plugins.webhooks.telegram import TelegramChannel
from megatron.plugins.webhooks.wecom import WecomChannel


async def _set_alert(enabled=True, channel_id=None):
    async with async_session_factory() as s:
        row = (await s.execute(select(SystemSetting))).scalars().first()
        if row is None:
            row = SystemSetting(base_url="http://localhost:8000")
            s.add(row)
        row.alert_enabled = enabled
        row.alert_channel_id = channel_id
        await s.commit()


async def _add_channel(name, kind="telegram", config=None, enabled=True):
    async with async_session_factory() as s:
        ch = WebhookChannel(
            name=name,
            kind=kind,
            config=config
            if config is not None
            else {"bot_token": "tok", "chat_id": "1"},
            enabled=enabled,
        )
        s.add(ch)
        await s.commit()
        await s.refresh(ch)
        return ch.id


async def _seed_module(name="alert-mod", channel_ids=None, source="twitter"):
    async with async_session_factory() as s:
        prompt = PromptTemplate(name=f"p-{name}", template="Analyze {{ item_count }}", output_schema={})
        provider = LLMProvider(
            name=f"llm-{name}",
            model="m",
            api_key="sk-run-secret-123456",
            enabled=True,
        )
        s.add_all([prompt, provider])
        await s.flush()
        module = AnalysisModule(
            name=name,
            source=source,
            filter_config={"time_mode": "rolling", "window_hours": 24},
            prompt_template_id=prompt.id,
            provider_id=provider.id,
            webhook_channel_ids=channel_ids or [],
            enabled=True,
        )
        s.add(module)
        now = datetime.now(timezone.utc)
        s.add(
            ItemRecord(
                item_id=f"{name}-item",
                source=source,
                content="CVE-2026-0001 RCE",
                url="https://example.com/1",
                published_at=now,
                collected_at=now,
                collect_date=now.strftime("%Y-%m-%d"),
            )
        )
        await s.commit()
        await s.refresh(module)
        return module.id


async def _seed_run(module_id, triggered_by="manual", status="completed"):
    async with async_session_factory() as s:
        run = AnalysisRun(
            module_id=module_id,
            status=status,
            triggered_by=triggered_by,
            result={"briefing": "b", "report_markdown": "⚡ md", "items": []},
        )
        s.add(run)
        await s.commit()
        await s.refresh(run)
        return run.id


class _Capture:
    def __init__(self, outcome=None):
        self.messages = []
        self.outcome = outcome or {"ok": True, "status_code": 200, "error": ""}

    async def send(self, result):
        self.messages.append(result.report_markdown)
        return dict(self.outcome)


@pytest.mark.asyncio
async def test_run_failure_alerts_once_with_location_and_redacts_secrets():
    alert_ch = await _add_channel("alert-tg")
    await _set_alert(True, alert_ch)
    module_id = await _seed_module()
    cap = _Capture()
    error = (
        "RuntimeError: upstream failed with sk-run-secret-123456 at "
        "https://api.telegram.org/botSECRETBOTTOKEN/sendMessage"
    )

    with (
        patch.object(TelegramChannel, "send", cap.send),
        patch(
            "megatron.llm.provider.LLMProvider.chat",
            new_callable=AsyncMock,
            side_effect=RuntimeError(error),
        ),
    ):
        async with async_session_factory() as s:
            with pytest.raises(RuntimeError):
                await ModuleRunner(s).run_module(module_id, triggered_by="schedule")

    async with async_session_factory() as s:
        run = (
            await s.execute(
                select(AnalysisRun)
                .where(AnalysisRun.module_id == module_id)
                .order_by(AnalysisRun.id.desc())
            )
        ).scalars().first()
    assert run.status == "failed"
    assert len(cap.messages) == 1
    body = cap.messages[0]
    assert "Megatron 运行失败告警" in body
    assert "alert-mod" in body and f"#{run.id}" in body
    assert "schedule" in body
    assert "sk-run-secret-123456" not in body
    assert "SECRETBOTTOKEN" not in body
    assert "***" in body


@pytest.mark.asyncio
async def test_default_off_and_preview_runs_never_alert():
    alert_ch = await _add_channel("alert-tg-off")
    module_id = await _seed_module()
    cap = _Capture()

    # Default: no SystemSetting row / alert disabled.
    with (
        patch.object(TelegramChannel, "send", cap.send),
        patch(
            "megatron.llm.provider.LLMProvider.chat",
            new_callable=AsyncMock,
            side_effect=RuntimeError("boom"),
        ),
    ):
        async with async_session_factory() as s:
            with pytest.raises(RuntimeError):
                await ModuleRunner(s).run_module(module_id, triggered_by="manual")
        assert cap.messages == []

    # Enabled, but a preview run must still not alert.
    await _set_alert(True, alert_ch)
    with (
        patch.object(TelegramChannel, "send", cap.send),
        patch(
            "megatron.llm.provider.LLMProvider.chat",
            new_callable=AsyncMock,
            side_effect=RuntimeError("preview boom"),
        ),
    ):
        async with async_session_factory() as s:
            with pytest.raises(RuntimeError):
                await ModuleRunner(s).run_module(module_id, triggered_by="test")
        assert cap.messages == []


@pytest.mark.asyncio
async def test_acquire_retry_exhaustion_alerts_once_not_per_attempt(monkeypatch):
    alert_ch = await _add_channel("alert-acquire")
    await _set_alert(True, alert_ch)
    module_id = await _seed_module("acquire-mod")
    cap = _Capture()

    async def fake_plan(_module_id):
        return (True, "twitter", False)

    async def fake_poll(_source_id):
        return (0, 0)

    async def fake_present(_module_id):
        return False

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(sched, "_acquire_plan", fake_plan)
    monkeypatch.setattr(sched, "poll_source", fake_poll)
    monkeypatch.setattr(sched, "_target_present", fake_present)
    monkeypatch.setattr("asyncio.sleep", no_sleep)

    with patch.object(TelegramChannel, "send", cap.send):
        await sched._run_module_job(module_id, "acquire-mod")

    assert len(cap.messages) == 1
    body = cap.messages[0]
    assert "定时采集重试耗尽" in body
    assert "acquire-mod" in body and f"#{module_id}" in body
    assert "twitter" in body
    assert f"{sched.ACQUIRE_MAX_ATTEMPTS} 次" in body


@pytest.mark.asyncio
async def test_normal_retries_do_not_alert(monkeypatch):
    alert_ch = await _add_channel("alert-retry-ok")
    await _set_alert(True, alert_ch)
    module_id = await _seed_module("retry-ok-mod")
    cap = _Capture()
    state = {"polls": 0}

    async def fake_plan(_module_id):
        return (True, "twitter", False)

    async def fake_poll(_source_id):
        state["polls"] += 1
        return (1, 0)

    async def fake_present(_module_id):
        return state["polls"] >= 3

    async def fake_run(_module_id, _name):
        return None

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(sched, "_acquire_plan", fake_plan)
    monkeypatch.setattr(sched, "poll_source", fake_poll)
    monkeypatch.setattr(sched, "_target_present", fake_present)
    monkeypatch.setattr(sched, "_do_module_run", fake_run)
    monkeypatch.setattr("asyncio.sleep", no_sleep)

    with patch.object(TelegramChannel, "send", cap.send):
        await sched._run_module_job(module_id, "retry-ok-mod")

    assert state["polls"] == 3
    assert cap.messages == []


@pytest.mark.asyncio
async def test_delivery_failure_alerts_with_clear_location_and_redaction():
    alert_ch = await _add_channel("alert-delivery")
    await _set_alert(True, alert_ch)
    formal_ch = await _add_channel(
        "formal-wecom",
        kind="wecom",
        config={"webhook_url": "https://qy.example.com/send?key=SUPERSECRET"},
    )
    module_id = await _seed_module("delivery-mod", channel_ids=[formal_ch])
    run_id = await _seed_run(module_id)
    cap = _Capture()

    async def failing_formal(self, result):
        return {
            "ok": False,
            "status_code": 500,
            "error": "post failed https://qy.example.com/send?key=SUPERSECRET",
        }

    with (
        patch.object(WecomChannel, "send", failing_formal),
        patch.object(TelegramChannel, "send", cap.send),
    ):
        async with async_session_factory() as s:
            module = await s.get(AnalysisModule, module_id)
            run = await s.get(AnalysisRun, run_id)
            ar = analysis_result_for(run, run.result, module.name)
            await DeliveryService(s).deliver(module, run, ar)

    async with async_session_factory() as s:
        log = (
            await s.execute(select(DeliveryLog).where(DeliveryLog.run_id == run_id))
        ).scalars().one()
    assert log.status == "failed"
    assert len(cap.messages) == 1
    body = cap.messages[0]
    assert "渠道投递失败" in body
    assert "delivery-mod" in body and f"#{run_id}" in body
    assert "formal-wecom" in body and f"#{formal_ch}" in body
    assert "failed" in body
    assert "SUPERSECRET" not in body
    assert "***" in body


@pytest.mark.asyncio
async def test_recovery_unknown_delivery_alerts_and_alert_failure_does_not_recurse(monkeypatch):
    alert_ch = await _add_channel("alert-recovery")
    await _set_alert(True, alert_ch)
    formal_ch = await _add_channel("formal-recovery", kind="wecom", config={"webhook_url": "https://qy.example.com/send"})
    module_id = await _seed_module("recovery-mod", channel_ids=[formal_ch])
    run_id = await _seed_run(module_id)

    async with async_session_factory() as s:
        s.add(
            DeliveryLog(
                run_id=run_id,
                channel_id=formal_ch,
                channel_name="formal-recovery",
                status="sending",
                triggered_by="auto",
            )
        )
        await s.commit()

    events = []

    class FakeLogger:
        def warning(self, event, **kw):
            events.append((event, kw))

        def error(self, event, **kw):
            events.append((event, kw))

        def info(self, event, **kw):
            events.append((event, kw))

    monkeypatch.setattr(alerts, "logger", FakeLogger())
    calls = _Capture(
        {"ok": False, "status_code": 503, "error": "alert down access_token=ALERTSECRET"}
    )

    with patch.object(TelegramChannel, "send", calls.send):
        async with async_session_factory() as s:
            count = await recover_unfinished_deliveries(s)
            assert count >= 1

    async with async_session_factory() as s:
        log = (
            await s.execute(select(DeliveryLog).where(DeliveryLog.run_id == run_id))
        ).scalars().one()
    assert log.status == "unknown"
    assert len(calls.messages) == 1  # one alert attempt, no recursive storm
    assert "状态未知" in calls.messages[0]
    failed = [kw for event, kw in events if event == "alert.send_failed"]
    assert len(failed) == 1
    assert failed[0]["channel_id"] == alert_ch
    assert failed[0]["subject"] == "Megatron 渠道投递状态未知告警"
    assert "ALERTSECRET" not in failed[0]["error"]
    assert "***" in failed[0]["error"]


@pytest.mark.asyncio
async def test_invalid_alert_channel_is_logged_not_sent(monkeypatch):
    await _set_alert(True, 999999)
    module_id = await _seed_module("missing-channel-mod")
    run_id = await _seed_run(module_id)
    async with async_session_factory() as s:
        module = await s.get(AnalysisModule, module_id)
        module_name = module.name

    events = []

    class FakeLogger:
        def warning(self, event, **kw):
            events.append((event, kw))

        def error(self, event, **kw):
            events.append((event, kw))

        def info(self, event, **kw):
            events.append((event, kw))

    monkeypatch.setattr(alerts, "logger", FakeLogger())
    result = await alerts.notify_run_failure(
        module_id=module_id,
        module_name=module_name,
        run_id=run_id,
        error="boom",
        triggered_by="manual",
    )
    assert result["skipped"] == "channel_missing"
    missing = [kw for event, kw in events if event == "alert.channel_missing"]
    assert missing and missing[0]["channel_id"] == 999999


@pytest.mark.asyncio
async def test_restart_mid_delivery_sends_one_alert_not_two(monkeypatch):
    from megatron.core.engine_models import AnalysisRun
    from megatron.engine.runner import reset_interrupted_runs

    alert_ch = await _add_channel("alert-dedupe")
    await _set_alert(True, alert_ch)
    formal_ch = await _add_channel("formal-dedupe", kind="wecom", config={"webhook_url": "https://qy.example.com/send"})
    module_id = await _seed_module("dedupe-mod", channel_ids=[formal_ch])
    async with async_session_factory() as s:
        run = AnalysisRun(module_id=module_id, status="running", triggered_by="schedule")
        s.add(run)
        await s.flush()
        s.add(DeliveryLog(run_id=run.id, channel_id=formal_ch, channel_name="formal-dedupe", status="sending", triggered_by="auto"))
        await s.commit()

    calls = _Capture({"ok": True, "status_code": 200})
    with patch.object(TelegramChannel, "send", calls.send):
        async with async_session_factory() as s:
            await reset_interrupted_runs(s)
            await recover_unfinished_deliveries(s)
    assert len(calls.messages) == 1
    assert "状态未知" in calls.messages[0]
