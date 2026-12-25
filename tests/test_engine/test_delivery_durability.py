"""Delivery attempts are persisted before send and recoverable after a crash."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from megatron.core.db import async_session_factory
from megatron.core.engine_models import (
    AnalysisModule,
    AnalysisRun,
    DeliveryLog,
    LLMProvider,
    PromptTemplate,
    WebhookChannel,
)
from megatron.engine.delivery import DeliveryService, recover_unfinished_deliveries
from megatron.engine.runner import analysis_result_for
from megatron.web.app import app

TOKEN = "dev-admin-token-change-me"


async def _seed(triggered_by="manual"):
    async with async_session_factory() as s:
        tmpl = PromptTemplate(name=f"dur-p-{triggered_by}", template="x")
        prov = LLMProvider(name=f"dur-llm-{triggered_by}", model="m")
        ch = WebhookChannel(
            name=f"dur-ch-{triggered_by}",
            kind="telegram",
            config={"bot_token": "t", "chat_id": "1"},
            enabled=True,
        )
        s.add_all([tmpl, prov, ch])
        await s.flush()
        module = AnalysisModule(
            name=f"dur-m-{triggered_by}",
            source="twitter",
            prompt_template_id=tmpl.id,
            provider_id=prov.id,
            webhook_channel_ids=[ch.id],
            enabled=True,
        )
        s.add(module)
        await s.flush()
        run = AnalysisRun(
            module_id=module.id,
            status="completed",
            triggered_by=triggered_by,
            result={"briefing": "b", "report_markdown": "md", "items": []},
        )
        s.add(run)
        await s.commit()
        await s.refresh(module)
        await s.refresh(ch)
        await s.refresh(run)
        return module, ch, run, analysis_result_for(run, run.result, module.name)


async def _statuses(run_id):
    async with async_session_factory() as s:
        logs = (
            await s.execute(select(DeliveryLog).where(DeliveryLog.run_id == run_id).order_by(DeliveryLog.id))
        ).scalars().all()
    return [log.status for log in logs]


@pytest.mark.asyncio
async def test_auto_delivery_persists_sending_before_send_and_commits_result_after():
    module, ch, run, ar = await _seed()
    seen_during_send = []

    async def fake_send(self, ch_arg, result, run_id):
        # A separate session must already see the committed "sending" row.
        seen_during_send.append(await _statuses(run_id))
        return {"ok": True, "status_code": 200, "error": ""}

    from unittest.mock import patch

    with patch.object(DeliveryService, "_send_one", fake_send):
        async with async_session_factory() as s:
            await DeliveryService(s).deliver(module, run, ar)

    assert seen_during_send == [["sending"]]
    assert await _statuses(run.id) == ["sent"]


@pytest.mark.asyncio
async def test_resend_persists_sending_before_send_and_commits_result_after():
    module, ch, run, ar = await _seed()
    seen_during_send = []

    async def fake_send(self, ch_arg, result, run_id):
        seen_during_send.append(await _statuses(run_id))
        return {"ok": False, "status_code": 500, "error": "boom"}

    from unittest.mock import patch

    with patch.object(DeliveryService, "_send_one", fake_send):
        async with async_session_factory() as s:
            await DeliveryService(s).resend(run, ar, [ch.id])

    assert seen_during_send == [["sending"]]
    assert await _statuses(run.id) == ["failed"]


@pytest.mark.asyncio
async def test_restart_marks_unfinished_delivery_unknown_and_ui_warns():
    module, ch, run, ar = await _seed()
    async with async_session_factory() as s:
        s.add(
            DeliveryLog(
                run_id=run.id,
                channel_id=ch.id,
                channel_name=ch.name,
                status="sending",
                triggered_by="auto",
            )
        )
        await s.commit()

    async with async_session_factory() as s:
        count = await recover_unfinished_deliveries(s)
        assert count >= 1
        log = (
            await s.execute(select(DeliveryLog).where(DeliveryLog.run_id == run.id))
        ).scalars().one()
    assert log.status == "unknown"
    assert "restart" in log.error and "unknown" in log.error

    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=headers
    ) as c:
        r = await c.get(f"/api/admin/runs/{run.id}")
        assert r.status_code == 200
        body = r.json()
        assert body["delivery_status"] == "unknown"
        assert body["deliveries"][0]["status"] == "unknown"

        # Preview warns that the last outcome is unknown and needs manual confirmation.
        p = await c.post(
            f"/api/admin/runs/{run.id}/resend/preview", json={"channel_ids": [ch.id]}
        )
        assert p.status_code == 200
        warning = p.json()["previews"][0]["warning"].lower()
        assert "unknown" in warning and "confirm" in warning
