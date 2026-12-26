"""Source YAML reload safety and manual single-source pull."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from megatron.web.app import app

TOKEN = "dev-admin-token-change-me"

VALID = """
source_id: src_one
display_name: Source One
adapter: http_pull
schedule:
  cron: "0 6 * * *"
fetch:
  format: json
  url: https://example.com/api
map:
  items: $.items
  external_id: $.id
"""

VALID2 = VALID.replace("src_one", "src_two")

PUSH = """
source_id: push_one
adapter: http_push
"""


@pytest_asyncio.fixture
async def client(monkeypatch, tmp_path):
    import megatron.web.sources_api as sources_api

    monkeypatch.setattr(
        sources_api,
        "settings",
        SimpleNamespace(sources_dir=str(tmp_path), base_url="http://localhost:8000"),
    )
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=headers
    ) as c:
        c.tmp_path = tmp_path
        yield c


@pytest.mark.asyncio
async def test_reload_syncs_and_reloads_pull_jobs_only_when_valid(client, monkeypatch):
    client.tmp_path.joinpath("src_one.yaml").write_text(VALID)
    calls = []

    async def fake_reload_jobs():
        calls.append(1)
        return 2

    monkeypatch.setattr("megatron.scheduler.reload_pull_jobs", fake_reload_jobs)

    r = await client.post("/api/admin/sources/reload")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["errors"] == [] and body["created"] == 1 and body["pull_jobs"] == 2
    assert len(calls) == 1

    # Break one YAML file: the sync aborts, the existing source stays intact,
    # and pull jobs are not reloaded.
    client.tmp_path.joinpath("broken.yaml").write_text("source_id: BAD UPPER\nadapter: nope\n")
    r2 = await client.post("/api/admin/sources/reload")
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["aborted"] is True
    assert body2["created"] == 0 and body2["updated"] == 0 and body2["disabled"] == 0
    assert body2["errors"] and body2["pull_jobs"] == 0
    assert len(calls) == 1

    listed = await client.get("/api/admin/sources")
    one = next(s for s in listed.json()["sources"] if s["source_id"] == "src_one")
    assert one["enabled"] is True
    assert one["pollable"] is True
    assert one["cron"] == "0 6 * * *"
    assert "watermark" in one


@pytest.mark.asyncio
async def test_manual_single_source_pull_and_rejections(client, monkeypatch):
    client.tmp_path.joinpath("src_one.yaml").write_text(VALID)
    client.tmp_path.joinpath("push_one.yaml").write_text(PUSH)
    monkeypatch.setattr("megatron.scheduler.reload_pull_jobs", _async_return(0))
    await client.post("/api/admin/sources/reload")

    pulled = []

    async def fake_poll(source_id):
        pulled.append(source_id)
        return 4, 1

    monkeypatch.setattr("megatron.scheduler.poll_source", fake_poll)

    r = await client.post("/api/admin/sources/src_one/pull")
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "source_id": "src_one", "ingested": 4, "duplicated": 1}
    assert pulled == ["src_one"]

    r = await client.post("/api/admin/sources/push_one/pull")
    assert r.status_code == 400
    r = await client.post("/api/admin/sources/nope/pull")
    assert r.status_code == 404

    # A pull failure is reported, not a 500.
    async def boom(source_id):
        raise RuntimeError("collector down")

    monkeypatch.setattr("megatron.scheduler.poll_source", boom)
    r = await client.post("/api/admin/sources/src_one/pull")
    assert r.status_code == 200
    assert r.json()["ok"] is False and "RuntimeError" in r.json()["error"]

    # Partial failures must not be reported as a successful manual pull.
    async def partial(source_id):
        import megatron.scheduler as scheduler

        scheduler._last_pull_failure[source_id] = {
            "source": source_id, "date": "2026-07-12", "category": "http_503"
        }
        return 2, 1

    monkeypatch.setattr("megatron.scheduler.poll_source", partial)
    r = await client.post("/api/admin/sources/src_one/pull")
    assert r.json() == {
        "ok": False, "source_id": "src_one", "error": "拉取不完整：http_503",
        "date": "2026-07-12", "ingested": 2, "duplicated": 1,
    }
    import megatron.scheduler as scheduler
    scheduler._last_pull_failure.pop("src_one", None)


def _async_return(value):
    async def _fn(*_a, **_k):
        return value

    return _fn
