"""Isolated preview runs and operator resend of an already-completed result."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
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
from megatron.core.models import ItemRecord, PullState
from megatron.engine.bundle import BUNDLE_SCHEMA
from megatron.engine.runner import ModuleRunner
from megatron.llm.provider import ChatResponse
from megatron.web.app import app

TOKEN = "dev-admin-token-change-me"


@pytest_asyncio.fixture
async def admin_client():
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=headers
    ) as c:
        yield c


async def _seed_module(source="twitter", filter_config=None):
    async with async_session_factory() as s:
        tmpl = PromptTemplate(name="prev-tmpl", version=1, template="Analyze {{ item_count }}.", output_schema={})
        prov = LLMProvider(name="prev-prov", model="m", api_key="", enabled=True)
        ch = WebhookChannel(name="prev-ch", kind="telegram", config={"bot_token": "t", "chat_id": "1"}, enabled=True)
        s.add_all([tmpl, prov, ch])
        await s.commit()
        await s.refresh(tmpl)
        await s.refresh(prov)
        await s.refresh(ch)
        module = AnalysisModule(
            name="prev-module",
            source=source,
            filter_config=filter_config or {"time_mode": "rolling", "window_hours": 24, "max_items": 5},
            prompt_template_id=tmpl.id,
            provider_id=prov.id,
            webhook_channel_ids=[ch.id],
            enabled=True,
        )
        s.add(module)
        now = datetime.now(timezone.utc)
        s.add(
            ItemRecord(
                item_id="preview-item-1",
                source=source,
                content="CVE-2025-0001 RCE",
                url="https://example.com/1",
                published_at=now,
                collected_at=now,
                collect_date=now.strftime("%Y-%m-%d"),
            )
        )
        if source == "twitter":
            s.add(PullState(source=source, last_date="2026-01-01"))
        await s.commit()
        await s.refresh(module)
        return module.id, ch.id


@pytest.mark.asyncio
async def test_preview_run_has_no_pull_watermark_or_delivery_side_effects():
    module_id, _ = await _seed_module()

    async def no_refresh(*_a, **_k):
        raise AssertionError("preview must not refresh/pull a source")

    sent = []

    async def fake_send(self, ch, result, run_id):
        sent.append(ch.id)
        return {"ok": True, "status_code": 200, "error": ""}

    with (
        patch.object(ModuleRunner, "_refresh_data", no_refresh),
        patch("megatron.engine.delivery.DeliveryService._send_one", fake_send),
        patch(
            "megatron.llm.provider.LLMProvider.chat",
            new_callable=AsyncMock,
            return_value=ChatResponse(content='{"briefing":"preview","items":[]}', prompt_tokens=3, completion_tokens=1),
        ),
    ):
        async with async_session_factory() as s:
            runner = ModuleRunner(s)
            summary = await runner.run_module(module_id, triggered_by="test")
            watermark = await s.get(PullState, "twitter")

    assert summary["status"] == "completed"
    assert summary["result"]["preview"] is True
    assert summary["result"]["preview_notice"]
    assert sent == []
    assert watermark.last_date == "2026-01-01"  # untouched
    async with async_session_factory() as s:
        logs = (await s.execute(select(DeliveryLog))).scalars().all()
    assert logs == []


@pytest.mark.asyncio
async def test_background_preview_skips_source_pull(monkeypatch):
    from megatron.web import modules_api

    module_id, _ = await _seed_module()
    async with async_session_factory() as s:
        run = AnalysisRun(module_id=module_id, status="queued", triggered_by="test")
        s.add(run)
        await s.commit()
        await s.refresh(run)
        run_id = run.id

    pulled = []

    async def fake_pull(module_id):
        pulled.append(module_id)
        return "twitter"

    async def fake_run(self, run_id):
        return {"run_id": run_id, "status": "completed"}

    monkeypatch.setattr("megatron.scheduler.pull_module_source", fake_pull)
    monkeypatch.setattr("megatron.engine.runner.ModuleRunner.run_run", fake_run)
    await modules_api._execute_run_background(run_id, module_id)
    assert pulled == []


@pytest.mark.asyncio
async def test_preview_result_is_excluded_from_day_and_public_views():
    from megatron.web.day_api import _latest_bundle
    from megatron.web.public_view import latest_bundles

    module_id, _ = await _seed_module(source="twitter_security_list")
    bundle = {
        "schema": BUNDLE_SCHEMA,
        "source_id": "twitter_security_list",
        "date": "2026-07-12",
        "title": "t",
        "items": [{"id": 1, "source_id": "twitter_security_list", "external_id": "e1", "tier": "skim", "one_liner": "x", "public": True}],
        "push_item_ids": [],
        "preview": True,
    }
    async with async_session_factory() as s:
        s.add(AnalysisRun(module_id=module_id, status="completed", triggered_by="test", result=copy.deepcopy(bundle)))
        await s.commit()
        assert await _latest_bundle(s, "2026-07-12") is None
        assert await latest_bundles(s) == []

    official = {**bundle}
    official.pop("preview")
    async with async_session_factory() as s:
        s.add(AnalysisRun(module_id=module_id, status="completed", triggered_by="schedule", result=official))
        await s.commit()
        found = await _latest_bundle(s, "2026-07-12")
        assert found["source_id"] == "twitter_security_list"
        assert len([b for b in await latest_bundles(s) if b.get("date") == "2026-07-12"]) == 1


async def _seed_completed_run(triggered_by="manual", preview=False):
    async with async_session_factory() as s:
        tmpl = PromptTemplate(name="resend-tmpl", version=1, template="x", output_schema={})
        prov = LLMProvider(name="resend-prov", model="m", api_key="", enabled=True)
        ch = WebhookChannel(name="resend-ch", kind="telegram", config={"bot_token": "t", "chat_id": "1"}, enabled=True)
        s.add_all([tmpl, prov, ch])
        await s.flush()
        module = AnalysisModule(
            name="resend-module",
            source="twitter",
            filter_config={"time_mode": "rolling"},
            prompt_template_id=tmpl.id,
            provider_id=prov.id,
            webhook_channel_ids=[ch.id],
            enabled=True,
        )
        s.add(module)
        await s.flush()
        result = {
            "briefing": "stored result",
            "report_markdown": "⚡ Briefing\n\nstored markdown",
            "items": [{"title": "stored", "summary": "unchanged"}],
        }
        if preview:
            result["preview"] = True
        run = AnalysisRun(
            module_id=module.id,
            status="completed",
            triggered_by=triggered_by,
            result=result,
            module_snapshot={"name": "resend-module"},
        )
        s.add(run)
        await s.commit()
        await s.refresh(run)
        await s.refresh(ch)
        return run.id, ch.id, copy.deepcopy(result)


@pytest.mark.asyncio
async def test_resend_preview_and_confirm_do_not_reanalyse(admin_client):
    run_id, channel_id, original = await _seed_completed_run()
    sends = []

    async def fake_send(self, result):
        sends.append(result.report_markdown)
        return {"ok": True, "status_code": 200, "error": ""}

    async def llm_must_not_run(*_a, **_k):
        raise AssertionError("resend must not call the model")

    with (
        patch("megatron.plugins.webhooks.telegram.TelegramChannel.send", fake_send),
        patch("megatron.llm.provider.LLMProvider.chat", llm_must_not_run),
    ):
        p = await admin_client.post(
            f"/api/admin/runs/{run_id}/resend/preview", json={"channel_ids": [channel_id]}
        )
        assert p.status_code == 200, p.text
        body = p.json()
        assert body["result_unchanged"] is True
        assert body["previews"][0]["channel_id"] == channel_id
        assert sends == []  # preview never sends

        r = await admin_client.post(
            f"/api/admin/runs/{run_id}/resend", json={"channel_ids": [channel_id]}
        )
        assert r.status_code == 200, r.text
        assert r.json()["sent"] == 1
        assert sends == ["⚡ Briefing\n\nstored markdown"]

    async with async_session_factory() as s:
        run = await s.get(AnalysisRun, run_id)
        assert run.result == original  # original result untouched
        logs = (await s.execute(select(DeliveryLog).where(DeliveryLog.run_id == run_id))).scalars().all()
        assert len(logs) == 1
        assert logs[0].triggered_by == "resend"
        assert logs[0].status == "sent"

    listed = await admin_client.get(f"/api/admin/runs/{run_id}/deliveries")
    assert listed.status_code == 200 and len(listed.json()) == 1

    # A second resend records another attempt and warns about duplicates.
    with patch("megatron.plugins.webhooks.telegram.TelegramChannel.send", fake_send):
        p2 = await admin_client.post(
            f"/api/admin/runs/{run_id}/resend/preview", json={"channel_ids": [channel_id]}
        )
    assert p2.json()["previews"][0]["previous_attempts"] == 1
    assert "duplicate" in p2.json()["previews"][0]["warning"].lower()


@pytest.mark.asyncio
async def test_resend_rejects_preview_runs_and_requires_completed(admin_client):
    preview_id, channel_id, _ = await _seed_completed_run(triggered_by="test", preview=True)
    r = await admin_client.post(
        f"/api/admin/runs/{preview_id}/resend", json={"channel_ids": [channel_id]}
    )
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_partial_channel_send_is_recorded_as_partial(admin_client):
    run_id, channel_id, _ = await _seed_completed_run()

    async def partial(self, result):
        return {"ok": False, "partial": True, "status_code": 500, "error": "chunk 2 failed"}

    with patch("megatron.plugins.webhooks.telegram.TelegramChannel.send", partial):
        r = await admin_client.post(
            f"/api/admin/runs/{run_id}/resend", json={"channel_ids": [channel_id]}
        )
    assert r.status_code == 200
    assert r.json()["partial"] == 1
    async with async_session_factory() as s:
        log = (await s.execute(select(DeliveryLog).where(DeliveryLog.run_id == run_id))).scalars().one()
    assert log.status == "partial"
    assert "chunk 2 failed" in log.error


@pytest.mark.asyncio
async def test_preview_disables_agent_tools_and_network_enrichment():
    module_id, _ = await _seed_module(source="github_followee_feed")
    async with async_session_factory() as s:
        module = await s.get(AnalysisModule, module_id)
        module.agent_backend = "lite"
        module.tools_config = [{"name": "fetch_url", "enabled": True}]
        await s.commit()

    async def agent_must_not_run(*_a, **_k):
        raise AssertionError("preview must not run agent tools")

    async def enrich_must_not_run(*_a, **_k):
        raise AssertionError("preview must not fetch GitHub README/stars")

    with (
        patch("megatron.engine.agent_loop.LiteAgentLoop.run", agent_must_not_run),
        patch("megatron.engine.github_enrich.github_repo_context", enrich_must_not_run),
        patch(
            "megatron.llm.provider.LLMProvider.chat",
            new_callable=AsyncMock,
            return_value=ChatResponse(content='{"briefing":"ok","items":[]}', prompt_tokens=4, completion_tokens=1),
        ),
    ):
        async with async_session_factory() as s:
            runner = ModuleRunner(s)
            summary = await runner.run_module(module_id, triggered_by="test")

    assert summary["status"] == "completed"
    assert summary["tool_calls"] == []
    codes = {w["code"] for w in summary["result"]["warnings"]}
    assert "preview_tools_disabled" in codes
    assert "preview_enrichment_disabled" in codes
