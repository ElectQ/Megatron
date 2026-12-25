"""Channel/provider edit, enable/disable and safe secret preservation."""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from megatron.config import settings
from megatron.core.db import async_session_factory
from megatron.core.engine_models import LLMProvider, WebhookChannel
from megatron.core.security import decrypt_config, decrypt_secret
from megatron.web.app import app

TOKEN = "dev-admin-token-change-me"


@pytest_asyncio.fixture
async def client(monkeypatch):
    monkeypatch.setattr(settings, "master_key", "test-master-key-for-encryption")
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=headers
    ) as c:
        yield c


@pytest.mark.asyncio
async def test_channel_edit_preserves_blank_secret_and_replaces_explicit_one(client):
    r = await client.post(
        "/api/admin/channels",
        json={
            "name": "ops-dingtalk",
            "kind": "dingtalk",
            "config": {"webhook_url": "https://oapi.example.com/robot/send?access_token=abc", "secret": "old-secret"},
        },
    )
    assert r.status_code == 201, r.text
    cid = r.json()["id"]

    async with async_session_factory() as s:
        row = await s.get(WebhookChannel, cid)
        assert row.config["secret"].startswith("enc:v1:")
        assert row.config["webhook_url"].startswith("enc:v1:")

    # Blank secret + changed non-secret URL: secret stays, URL changes.
    r = await client.put(
        f"/api/admin/channels/{cid}",
        json={"config": {"webhook_url": "https://oapi.example.com/robot/send?access_token=def", "secret": ""}},
    )
    assert r.status_code == 200, r.text
    async with async_session_factory() as s:
        row = await s.get(WebhookChannel, cid)
        cfg = decrypt_config(row.config)
    assert cfg["secret"] == "old-secret"
    assert cfg["webhook_url"].endswith("token=def")

    # Explicit new secret replaces it; omitted fields are preserved.
    r = await client.put(f"/api/admin/channels/{cid}", json={"config": {"secret": "new-secret"}})
    assert r.status_code == 200
    async with async_session_factory() as s:
        cfg = decrypt_config((await s.get(WebhookChannel, cid)).config)
    assert cfg["secret"] == "new-secret"
    assert cfg["webhook_url"].endswith("token=def")
    assert "new-secret" not in r.text and "old-secret" not in r.text

    # Toggle off/on.
    r = await client.put(f"/api/admin/channels/{cid}", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    r = await client.put(f"/api/admin/channels/{cid}", json={"enabled": True})
    assert r.json()["enabled"] is True

    # Invalid update is rejected and leaves stored config intact.
    r = await client.put(f"/api/admin/channels/{cid}", json={"config": {"webhook_url": "not-a-url"}})
    assert r.status_code == 400
    async with async_session_factory() as s:
        cfg = decrypt_config((await s.get(WebhookChannel, cid)).config)
    assert cfg["webhook_url"].endswith("token=def")
    assert cfg["secret"] == "new-secret"

    # Blank sensitive URL also keeps the stored value safely.
    r = await client.put(f"/api/admin/channels/{cid}", json={"config": {"webhook_url": ""}})
    assert r.status_code == 200
    async with async_session_factory() as s:
        assert decrypt_config((await s.get(WebhookChannel, cid)).config)["webhook_url"].endswith("token=def")

    # Missing required field on create is rejected.
    r = await client.post(
        "/api/admin/channels",
        json={"name": "bad-tg", "kind": "telegram", "config": {"bot_token": "only-token"}},
    )
    assert r.status_code == 400

    # Duplicate name rejected.
    r = await client.post(
        "/api/admin/channels",
        json={"name": "other", "kind": "wecom", "config": {"webhook_url": "https://qy.example.com/send"}},
    )
    assert r.status_code == 201
    dup = await client.put(f"/api/admin/channels/{r.json()['id']}", json={"name": "ops-dingtalk"})
    assert dup.status_code == 400


@pytest.mark.asyncio
async def test_provider_edit_preserves_blank_key_validates_and_toggles(client):
    r = await client.post(
        "/api/admin/providers",
        json={"name": "ops-llm", "model": "deepseek/deepseek-v4-flash", "api_key": "sk-old-123456789", "temperature": 0.3, "max_tokens": 1024},
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]

    async with async_session_factory() as s:
        row = await s.get(LLMProvider, pid)
        assert row.api_key.startswith("enc:v1:")

    r = await client.put(
        f"/api/admin/providers/{pid}",
        json={"name": "ops-llm-2", "model": "deepseek/deepseek-v4-flash", "temperature": 0.1, "api_key": ""},
    )
    assert r.status_code == 200, r.text
    async with async_session_factory() as s:
        row = await s.get(LLMProvider, pid)
    assert row.name == "ops-llm-2" and row.temperature == 0.1
    assert decrypt_secret(row.api_key) == "sk-old-123456789"

    r = await client.put(f"/api/admin/providers/{pid}", json={"api_key": "sk-new-987654321"})
    assert r.status_code == 200
    async with async_session_factory() as s:
        row = await s.get(LLMProvider, pid)
    assert decrypt_secret(row.api_key) == "sk-new-987654321"
    assert "sk-new" not in r.text

    r = await client.put(f"/api/admin/providers/{pid}", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    r = await client.put(f"/api/admin/providers/{pid}", json={"enabled": True})
    assert r.json()["enabled"] is True

    for bad in (
        {"temperature": 99},
        {"max_tokens": 0},
        {"model": ""},
        {"api_base": "ftp://x"},
    ):
        r = await client.put(f"/api/admin/providers/{pid}", json=bad)
        assert r.status_code == 400, (bad, r.text)
    async with async_session_factory() as s:
        row = await s.get(LLMProvider, pid)
    assert row.model == "deepseek/deepseek-v4-flash"
    assert row.enabled is True

    second = await client.post(
        "/api/admin/providers", json={"name": "ops-llm-other", "model": "m"}
    )
    assert second.status_code == 201
    dup = await client.put(f"/api/admin/providers/{second.json()['id']}", json={"name": "ops-llm-2"})
    assert dup.status_code == 400
