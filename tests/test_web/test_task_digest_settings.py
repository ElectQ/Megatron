from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from megatron.core.db import async_session_factory
from megatron.core.engine_models import AnalysisModule, LLMProvider, PromptTemplate
from megatron.web import ui
from megatron.web.app import app


@pytest.mark.asyncio
async def test_task_editor_shows_existing_caps_template_and_previous_day(monkeypatch):
    module = {
        "id": 1, "name": "brief", "description": "", "source": "rss",
        "source_ref": "", "filter_config": {
            "output_mode": "day_bundle", "time_mode": "previous_day",
            "caps": {"must_see_max": 8, "fallback_promote": True},
            "digest_style": "github", "filters": [{"name": "dedup"}],
        },
        "provider_id": 1, "prompt_template_id": 1, "webhook_channel_ids": [],
        "agent_backend": "none", "tools_config": [], "schedule_cron": "", "enabled": True,
    }
    responses = {
        "/api/admin/modules": [module], "/api/admin/providers": [],
        "/api/admin/prompts": [], "/api/admin/channels": [],
        "/api/admin/modules/options": {"sources": ["rss"], "agents": ["none"], "tools": []},
        "/api/admin/stats/per-module": [],
        "/api/admin/digests": [{"style": "github", "display_name": "GitHub", "is_active": True}],
        "/api/admin/policy": {"caps": {"recommend_max": 15}},
    }

    async def api_get(request, path):
        return responses[path]

    monkeypatch.setattr(ui, "_api_get", api_get)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": "Bearer dev-admin-token-change-me"}) as client:
        response = await client.get("/ui/tasks?edit=1")
    assert response.status_code == 200
    html = response.text
    assert 'name="must_see_max"' in html and 'value="8"' in html
    assert '全局：15' in html and 'value="github" selected' in html
    assert 'value="previous_day" class="radio radio-xs" checked' in html
    assert '"fallback_promote": true' in html and '"name": "dedup"' in html
    assert 'filters: []' not in html


@pytest.mark.asyncio
async def test_module_save_validates_caps_and_preserves_other_filter_fields():
    async with async_session_factory() as s:
        provider = LLMProvider(name="p", model="m", api_key="x")
        prompt = PromptTemplate(name="q", template="t")
        s.add_all([provider, prompt])
        await s.flush()
        module = AnalysisModule(
            name="brief", source="twitter", provider_id=provider.id,
            prompt_template_id=prompt.id, filter_config={
                "output_mode": "day_bundle", "digest_style": "digest",
                "caps": {"must_see_max": 3, "fallback_promote": True,
                         "politics_blocklist": ["term"]},
            },
        )
        s.add(module)
        await s.commit()
        mid, provider_id, prompt_id = module.id, provider.id, prompt.id
    body = {
        "name": "brief", "source": "twitter", "prompt_template_id": prompt_id,
        "provider_id": provider_id, "filter_config": {"digest_style": "feed", "caps": {"must_see_max": 0, "fallback_promote": True}},
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": "Bearer dev-admin-token-change-me"}) as client:
        response = await client.put(f"/api/admin/modules/{mid}", json=body)
        assert response.status_code == 200, response.text
        async with async_session_factory() as s:
            fc = (await s.get(AnalysisModule, mid)).filter_config
        assert fc["digest_style"] == "feed"
        assert fc["caps"]["must_see_max"] == 0
        assert fc["caps"]["fallback_promote"] is True
        for bad in ({"caps": {"must_see_max": -1}}, {"caps": {"must_see_max": "8"}},
                    {"caps": {"must_see_max": True}}, {"digest_style": ""}):
            body["filter_config"] = bad
            assert (await client.put(f"/api/admin/modules/{mid}", json=body)).status_code == 400
        async with async_session_factory() as s:
            assert (await s.get(AnalysisModule, mid)).filter_config["digest_style"] == "feed"
