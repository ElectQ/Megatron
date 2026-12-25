"""Failure alert settings API/UI: opt-in, validation, no secret leakage."""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from megatron.core.db import async_session_factory
from megatron.core.engine_models import WebhookChannel
from megatron.web.app import app

TOKEN = "dev-admin-token-change-me"


@pytest_asyncio.fixture
async def client():
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=headers
    ) as c:
        yield c


async def _channel(name="ops-alert", enabled=True):
    async with async_session_factory() as s:
        ch = WebhookChannel(
            name=name,
            kind="dingtalk",
            config={
                "webhook_url": "https://oapi.example.com/robot/send?access_token=SUPERSECRET",
                "secret": "TOPSECRET",
            },
            enabled=enabled,
        )
        s.add(ch)
        await s.commit()
        await s.refresh(ch)
        return ch.id


@pytest.mark.asyncio
async def test_alert_settings_default_off_validate_and_round_trip(client):
    channel_id = await _channel()

    r = await client.get("/api/admin/settings")
    assert r.status_code == 200
    body = r.json()
    assert body["alert_enabled"] is False
    assert body["alert_channel_id"] is None
    assert body["alert_channel_missing"] is False
    assert body["alert_channels"] == [
        {"id": channel_id, "name": "ops-alert", "kind": "dingtalk", "enabled": True}
    ]
    assert "SUPERSECRET" not in r.text and "TOPSECRET" not in r.text

    # Enabling without a channel is rejected.
    r = await client.put("/api/admin/settings", json={"alert_enabled": True})
    assert r.status_code == 400
    assert "alert channel" in r.json()["detail"].lower()

    # Unknown channel is rejected.
    r = await client.put(
        "/api/admin/settings",
        json={"alert_enabled": True, "alert_channel_id": 999999},
    )
    assert r.status_code == 400
    assert "999999" in r.json()["detail"]

    # Valid selection round-trips.
    r = await client.put(
        "/api/admin/settings",
        json={"alert_enabled": True, "alert_channel_id": channel_id},
    )
    assert r.status_code == 200
    body = (await client.get("/api/admin/settings")).json()
    assert body["alert_enabled"] is True
    assert body["alert_channel_id"] == channel_id

    # Saving only base_url must not wipe alert settings.
    r = await client.put("/api/admin/settings", json={"base_url": "https://x.example.com/"})
    assert r.status_code == 200
    assert r.json() == {"base_url": "https://x.example.com", "base_url_is_local": False}
    body = (await client.get("/api/admin/settings")).json()
    assert body["base_url"] == "https://x.example.com"
    assert body["alert_enabled"] is True
    assert body["alert_channel_id"] == channel_id

    # Deleting the referenced channel is visible as a missing selection.
    r = await client.delete(f"/api/admin/channels/{channel_id}")
    assert r.status_code == 200
    body = (await client.get("/api/admin/settings")).json()
    assert body["alert_channel_missing"] is True

    # Disable + clear channel.
    r = await client.put(
        "/api/admin/settings",
        json={"alert_enabled": False, "alert_channel_id": None},
    )
    assert r.status_code == 200
    body = (await client.get("/api/admin/settings")).json()
    assert body["alert_enabled"] is False
    assert body["alert_channel_id"] is None


@pytest.mark.asyncio
async def test_alert_settings_flag_missing_channel(client):
    async with async_session_factory() as s:
        from megatron.core.engine_models import SystemSetting

        s.add(SystemSetting(base_url="", alert_enabled=True, alert_channel_id=424242))
        await s.commit()
    body = (await client.get("/api/admin/settings")).json()
    assert body["alert_enabled"] is True
    assert body["alert_channel_id"] == 424242
    assert body["alert_channel_missing"] is True


@pytest.mark.asyncio
async def test_system_page_renders_alert_controls_without_secrets(client):
    channel_id = await _channel(name="ops-visible")
    await client.put(
        "/api/admin/settings",
        json={"alert_enabled": True, "alert_channel_id": channel_id},
    )
    r = await client.get("/ui/system")
    assert r.status_code == 200
    html = r.text
    assert 'id="alert_enabled"' in html
    assert 'id="alert_channel_id"' in html
    assert "ops-visible" in html
    assert "checked" in html
    assert "SUPERSECRET" not in html and "TOPSECRET" not in html


@pytest.mark.asyncio
async def test_wechat_mp_and_disabled_channels_cannot_be_alert_targets(client):
    async with async_session_factory() as s:
        mp = WebhookChannel(name="mp", kind="wechat_mp", config={"appid": "a", "appsecret": "b"}, enabled=True)
        off = WebhookChannel(
            name="off", kind="dingtalk",
            config={"webhook_url": "https://oapi.example.com/robot/send?access_token=x"}, enabled=False,
        )
        s.add_all([mp, off])
        await s.commit()
        mp_id, off_id = mp.id, off.id

    options = (await client.get("/api/admin/settings")).json()["alert_channels"]
    assert mp_id not in [c["id"] for c in options]
    assert (await client.put("/api/admin/settings", json={"alert_enabled": True, "alert_channel_id": mp_id})).status_code == 400
    assert (await client.put("/api/admin/settings", json={"alert_enabled": True, "alert_channel_id": off_id})).status_code == 400
