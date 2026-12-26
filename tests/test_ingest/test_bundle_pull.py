"""bundle_pull against a real Soundwave bundle.

The fixture is a byte-faithful slice of
https://github.com/ElectQ/Soundwave/blob/master/bundles/2026-07-11.json — same
keys, same timestamp formats, real tweets. If Soundwave changes its contract,
these tests are what notices.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from megatron.plugins.sources.bundle_pull import BundlePullSource

FIXTURE = Path(__file__).parent.parent / "fixtures" / "soundwave_bundle_2026-07-11.json"
INDEX_URL = "https://raw.githubusercontent.com/ElectQ/Soundwave/master/bundles/index.json"
DAY_URL = "https://raw.githubusercontent.com/ElectQ/Soundwave/master/bundles/2026-07-11.json"

BUNDLE_BYTES = FIXTURE.read_bytes()
BUNDLE_SHA = hashlib.sha256(BUNDLE_BYTES).hexdigest()


def make_index(sha: str = BUNDLE_SHA, dates=("2026-07-11",)) -> bytes:
    return json.dumps(
        {
            "source_id": "twitter_security_list",
            "schema_version": 1,
            "latest": dates[-1],
            "days": [{"date": d, "count": 3, "sha256": sha} for d in dates],
        }
    ).encode()


def transport(index_bytes: bytes = None, day_status: int = 200):
    index_bytes = index_bytes if index_bytes is not None else make_index()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == INDEX_URL:
            return httpx.Response(200, content=index_bytes)
        if url == DAY_URL:
            if day_status != 200:
                return httpx.Response(day_status)
            return httpx.Response(200, content=BUNDLE_BYTES)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def patched_client(tr):
    original = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = tr
        return original(*args, **kwargs)

    return patch("megatron.plugins.sources.bundle_pull.httpx.AsyncClient", factory)


def source(**over):
    return BundlePullSource(source_label="twitter_security_list", index_url=INDEX_URL, **over)


@pytest.mark.asyncio
async def test_real_bundle_maps_without_any_field_mapping():
    """Soundwave's bundle *is* the ingest envelope — no mapping layer involved."""
    with patched_client(transport()):
        items = await source().fetch()

    assert len(items) == 3
    it = items[0]
    assert it.source == "twitter_security_list"  # the source_id, not the plugin name
    assert it.id == "2075834083335147974"  # external_id -> dedup key
    assert it.author == "_RastaMouse"
    assert it.author_name == "Rasta Mouse"
    assert it.collect_date == "2026-07-11"
    assert it.url.startswith("https://x.com/")
    assert it.metrics["view_count"] == 256
    assert it.is_retweet is False
    assert it.tags == ["list:sec_list"]
    assert it.published_at.year == 2026


@pytest.mark.asyncio
async def test_every_item_has_the_dedup_key():
    with patched_client(transport()):
        items = await source().fetch()
    assert all(i.id and i.source for i in items)
    assert len({i.id for i in items}) == len(items)


@pytest.mark.asyncio
async def test_sha_mismatch_skips_the_day_rather_than_ingesting_a_torn_read():
    """index.json and <date>.json are separate CDN objects and can disagree."""
    with patched_client(transport(index_bytes=make_index(sha="0" * 64))):
        items = await source().fetch()
    assert items == []


@pytest.mark.asyncio
async def test_sha_check_can_be_turned_off():
    with patched_client(transport(index_bytes=make_index(sha="0" * 64))):
        items = await source(verify_sha256=False).fetch()
    assert len(items) == 3


@pytest.mark.asyncio
async def test_day_listed_in_index_but_not_yet_published_is_skipped():
    with patched_client(transport(day_status=404)):
        items = await source().fetch()
    assert items == []


@pytest.mark.asyncio
async def test_watermark_day_is_refetched_to_complete_a_partial_bundle():
    from datetime import datetime, timezone

    with patched_client(transport()):
        items = await source().fetch(
            since=datetime(2026, 7, 12, tzinfo=timezone.utc)  # normal caller asks after watermark
        )
    assert len(items) == 3, "one-day overlap lets a partial day finish on the next poll"


@pytest.mark.asyncio
async def test_days_before_the_overlap_are_skipped():
    from datetime import datetime, timezone

    with patched_client(transport()):
        items = await source().fetch(since=datetime(2026, 7, 13, tzinfo=timezone.utc))
    assert items == []


@pytest.mark.asyncio
async def test_max_days_caps_a_cold_start_backfill():
    index = make_index(dates=("2026-07-09", "2026-07-10", "2026-07-11"))
    with patched_client(transport(index_bytes=index)):
        items = await source(max_days=1).fetch()
    # Only the newest day is fetched; the other two URLs 404 in the transport
    # and would have raised had they been requested.
    assert len(items) == 3


# --- fetch stability: retries, failure barrier and diagnosable failures -----


def bundle_for(date: str) -> bytes:
    return BUNDLE_BYTES.replace(
        b'"collect_date": "2026-07-11"', f'"collect_date": "{date}"'.encode(), 1
    )


def multi_day_transport(days: dict, index_days: list | None = None):
    """Handler keyed by date; a value is bytes, an int status, or an Exception."""
    files = {d: bundle_for(d) for d in days}
    if index_days is None:
        index_days = [
            {"date": d, "count": 3, "sha256": hashlib.sha256(files[d]).hexdigest()}
            for d in days
        ]
    index_bytes = json.dumps(
        {
            "source_id": "twitter_security_list",
            "schema_version": 1,
            "latest": index_days[-1]["date"],
            "days": index_days,
        }
    ).encode()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if url == INDEX_URL:
            return httpx.Response(200, content=index_bytes)
        for date, value in days.items():
            if url.endswith(f"{date}.json"):
                if isinstance(value, Exception):
                    raise value
                if isinstance(value, int):
                    return httpx.Response(value)
                return httpx.Response(200, content=value)
        return httpx.Response(404)

    return httpx.MockTransport(handler), seen


class _FakeLogger:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def _add(self, level, event, **kw):
        self.events.append((level, {"event": event, **kw}))

    def info(self, event, **kw):
        self._add("info", event, **kw)

    def warning(self, event, **kw):
        self._add("warning", event, **kw)

    def error(self, event, **kw):
        self._add("error", event, **kw)


@pytest.mark.asyncio
async def test_transient_5xx_is_retried_with_backoff_and_recovers(monkeypatch):
    import asyncio

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    calls = {"n": 0}
    urls = []
    day_bytes = bundle_for("2026-07-11")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        urls.append(url)
        if url == INDEX_URL:
            return httpx.Response(200, content=make_index())
        if url == DAY_URL:
            calls["n"] += 1
            if calls["n"] <= 2:
                return httpx.Response(503, text="Backend.max_conn reached")
            return httpx.Response(200, content=day_bytes)
        return httpx.Response(404)

    with patched_client(httpx.MockTransport(handler)):
        src = source(retry_attempts=3, retry_backoff=0.25)
        items = await src.fetch()

    assert len(items) == 3
    assert calls["n"] == 3
    assert sleeps == [0.25, 0.5]
    assert not any("api.github.com" in u for u in urls)
    assert src.latest_date == "2026-07-11"
    assert src.last_failure is None


@pytest.mark.asyncio
async def test_exhausted_5xx_failure_is_a_barrier_and_logs_cause(monkeypatch):
    import asyncio

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    tr, seen = multi_day_transport({"2026-07-11": 503, "2026-07-12": bundle_for("2026-07-12")})
    fake_log = _FakeLogger()
    monkeypatch.setattr("megatron.plugins.sources.bundle_pull.logger", fake_log)

    with patched_client(tr):
        src = source(retry_attempts=2, retry_backoff=0)
        items = await src.fetch()

    assert items == []
    assert src.latest_date == ""  # failing day must not let 07-12 advance the watermark
    assert src.last_failure is not None
    assert src.last_failure["source"] == "twitter_security_list"
    assert src.last_failure["date"] == "2026-07-11"
    assert src.last_failure["category"] == "http_503"
    assert src.last_failure["attempts"] == 2
    assert not any("2026-07-12.json" in u for u in seen)
    failed = [e for lvl, e in fake_log.events if e["event"] == "source.bundle.fetch_failed"]
    assert failed and failed[-1]["source"] == "twitter_security_list"
    assert failed[-1]["date"] == "2026-07-11"
    assert failed[-1]["category"] == "http_503"


@pytest.mark.asyncio
async def test_missing_day_is_a_barrier_instead_of_a_silent_skip():
    tr, seen = multi_day_transport({"2026-07-11": 404, "2026-07-12": bundle_for("2026-07-12")})
    with patched_client(tr):
        src = source()
        items = await src.fetch()

    assert items == []
    assert src.latest_date == ""
    assert src.last_failure["date"] == "2026-07-11"
    assert src.last_failure["category"] == "day_missing"
    assert not any("2026-07-12.json" in u for u in seen)


@pytest.mark.asyncio
async def test_sha_mismatch_is_a_barrier_instead_of_a_silent_skip():
    good_11 = bundle_for("2026-07-11")
    good_12 = bundle_for("2026-07-12")
    index_days = [
        {"date": "2026-07-11", "count": 3, "sha256": "0" * 64},
        {"date": "2026-07-12", "count": 3, "sha256": hashlib.sha256(good_12).hexdigest()},
    ]
    tr, seen = multi_day_transport(
        {"2026-07-11": good_11, "2026-07-12": good_12}, index_days=index_days
    )
    with patched_client(tr):
        src = source()
        items = await src.fetch()

    assert items == []
    assert src.latest_date == ""
    assert src.last_failure["date"] == "2026-07-11"
    assert src.last_failure["category"] == "sha256_mismatch"
    assert not any("2026-07-12.json" in u for u in seen)


@pytest.mark.asyncio
async def test_network_error_is_retried_bounded_then_recorded_without_url(monkeypatch):
    import asyncio

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    secret_url = "https://raw.githubusercontent.com/ElectQ/Soundwave/master/bundles/index.json?token=TOPSECRET"
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError(f"connect failed for {request.url}?token=TOPSECRET")

    fake_log = _FakeLogger()
    monkeypatch.setattr("megatron.plugins.sources.bundle_pull.logger", fake_log)
    with patched_client(httpx.MockTransport(handler)):
        src = BundlePullSource(
            source_label="twitter_security_list",
            index_url=secret_url,
            retry_attempts=2,
            retry_backoff=0,
        )
        with pytest.raises(Exception) as exc:
            await src.fetch()

    assert calls["n"] == 2
    assert "TOPSECRET" not in str(exc.value)
    assert src.last_failure["source"] == "twitter_security_list"
    assert src.last_failure["date"] == "index"
    assert src.last_failure["category"] == "network_error"
    assert "TOPSECRET" not in str(fake_log.events)


@pytest.mark.asyncio
async def test_earlier_verified_days_survive_a_later_day_failure():
    tr, seen = multi_day_transport(
        {"2026-07-11": bundle_for("2026-07-11"), "2026-07-12": 404, "2026-07-13": bundle_for("2026-07-13")}
    )
    with patched_client(tr):
        src = source()
        items = await src.fetch()

    assert len(items) == 3  # 07-11 was already good and is returned
    assert src.latest_date == "2026-07-11"
    assert src.last_failure["date"] == "2026-07-12"
    assert not any("2026-07-13.json" in u for u in seen)


@pytest.mark.asyncio
async def test_poll_source_holds_the_watermark_at_a_failed_day(monkeypatch):
    import asyncio

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    import megatron.scheduler as sched
    from megatron.core.db import async_session_factory
    from megatron.core.models import PullState, SourceConfig
    from megatron.ingest.watermark import get_watermark

    async with async_session_factory() as session:
        session.add(
            SourceConfig(
                name="src_bundle",
                source_type="test",
                adapter="bundle_pull",
                enabled=True,
                config={"index_url": INDEX_URL, "retry_attempts": 2, "retry_backoff": 0},
            )
        )
        session.add(PullState(source="src_bundle", last_date="2026-07-10"))
        await session.commit()

    tr, seen = multi_day_transport(
        {"2026-07-11": 404, "2026-07-12": bundle_for("2026-07-12")}
    )
    try:
        with patched_client(tr):
            result = await sched.poll_source("src_bundle")
        assert result == (0, 0)
        async with async_session_factory() as session:
            assert await get_watermark(session, "src_bundle") == "2026-07-10"
        assert sched._last_pull_failure["src_bundle"]["date"] == "2026-07-11"
        assert sched._last_pull_failure["src_bundle"]["category"] == "day_missing"
        assert not any("2026-07-12.json" in u for u in seen)
    finally:
        sched._last_pull_failure.pop("src_bundle", None)


# --- watermark ordering, cross-date guard and GitHub API fallback -----------

API_DAY_URL = (
    "https://api.github.com/repos/ElectQ/Soundwave/contents/bundles/2026-07-11.json?ref=master"
)
API_INDEX_URL = (
    "https://api.github.com/repos/ElectQ/Soundwave/contents/bundles/index.json?ref=master"
)


def test_github_contents_api_url_only_accepts_strict_public_raw_paths():
    from megatron.plugins.sources.bundle_pull import _github_contents_api_url

    assert _github_contents_api_url(DAY_URL) == (API_DAY_URL, "ElectQ/Soundwave")
    for bad in [
        "http://raw.githubusercontent.com/a/b/main/f.json",
        "https://raw.githubusercontent.com.evil.com/a/b/main/f.json",
        "https://raw.githubusercontent.com@evil.com/a/b/main/f.json",
        "https://raw.githubusercontent.com:444/a/b/main/f.json",
        "https://user:pass@raw.githubusercontent.com/a/b/main/f.json",
        "https://raw.githubusercontent.com/a/b/main/f.json?token=x",
        "https://raw.githubusercontent.com/a/b/main/f.json#frag",
        "https://raw.githubusercontent.com/a/b/main/../f.json",
        "https://raw.githubusercontent.com/a/b/main/",
        "https://raw.githubusercontent.com/a/b",
        "https://api.github.com/repos/a/b/contents/f.json",
    ]:
        assert _github_contents_api_url(bad) is None


@pytest.mark.asyncio
async def test_watermark_backfill_takes_oldest_days_before_cap():
    from datetime import datetime, timezone

    dates = [f"2026-07-{d:02d}" for d in range(3, 11)]  # 8 days
    tr, seen = multi_day_transport({d: bundle_for(d) for d in dates})
    with patched_client(tr):
        src = source(max_days=3)
        items = await src.fetch(since=datetime(2026, 7, 4, tzinfo=timezone.utc))

    # since -> overlap 07-03 does not consume quota; oldest three NEW days are 04, 05, 06.
    fetched = sorted({u.rsplit("/", 1)[-1] for u in seen if u.endswith(".json") and "index" not in u})
    assert fetched == [
        "2026-07-03.json",
        "2026-07-04.json",
        "2026-07-05.json",
        "2026-07-06.json",
    ]
    assert len(items) == 12
    assert src.latest_date == "2026-07-06"


@pytest.mark.asyncio
async def test_collect_date_mismatch_is_a_barrier_not_a_watermark_jump():
    good_11 = bundle_for("2026-07-11")
    good_12 = bundle_for("2026-07-12")
    index_days = [
        {"date": "2026-07-11", "count": 3, "sha256": hashlib.sha256(good_12).hexdigest()},
        {"date": "2026-07-12", "count": 3, "sha256": hashlib.sha256(good_12).hexdigest()},
    ]
    tr, seen = multi_day_transport(
        {"2026-07-11": good_12, "2026-07-12": good_12},
        index_days=index_days,
    )
    with patched_client(tr):
        src = source()
        items = await src.fetch()

    assert items == []
    assert src.latest_date == ""
    assert src.last_failure["date"] == "2026-07-11"
    assert src.last_failure["category"] == "collect_date_mismatch"
    assert src.last_failure["envelope_date"] == "2026-07-12"
    assert not any("2026-07-12.json" in u for u in seen)
    assert good_11  # kept for readability of fixture pair


@pytest.mark.asyncio
async def test_valid_empty_day_still_succeeds_and_advances_to_its_date():
    empty = json.dumps(
        {
            "schema_version": 1,
            "source_id": "twitter_security_list",
            "collect_date": "2026-07-11",
            "items": [],
        }
    ).encode()
    index_days = [
        {"date": "2026-07-11", "count": 0, "sha256": hashlib.sha256(empty).hexdigest()}
    ]
    tr, _ = multi_day_transport({"2026-07-11": empty}, index_days=index_days)
    with patched_client(tr):
        src = source()
        items = await src.fetch()

    assert items == []
    assert src.latest_date == "2026-07-11"
    assert src.last_failure is None


@pytest.mark.asyncio
async def test_5xx_exhaustion_falls_back_to_github_contents_api_and_keeps_sha(monkeypatch):
    import asyncio

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    raw_day_calls = {"n": 0}
    api_headers = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == INDEX_URL:
            return httpx.Response(200, content=make_index())
        if url == DAY_URL:
            raw_day_calls["n"] += 1
            return httpx.Response(503, text="Backend.max_conn reached")
        if url == API_DAY_URL:
            api_headers.append(dict(request.headers))
            return httpx.Response(200, content=BUNDLE_BYTES)
        return httpx.Response(404)

    with patched_client(httpx.MockTransport(handler)):
        src = source(retry_attempts=2, retry_backoff=0)
        items = await src.fetch()

    assert len(items) == 3
    assert raw_day_calls["n"] == 2
    assert len(api_headers) == 1
    headers = {k.lower(): v for k, v in api_headers[0].items()}
    assert "authorization" not in headers and "cookie" not in headers
    assert "application/vnd.github.raw" in headers.get("accept", "")
    assert src.latest_date == "2026-07-11"
    assert src.last_failure is None


@pytest.mark.asyncio
async def test_index_5xx_exhaustion_also_falls_back(monkeypatch):
    import asyncio

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    calls = {"index": 0, "api_index": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == INDEX_URL:
            calls["index"] += 1
            return httpx.Response(503)
        if url == API_INDEX_URL:
            calls["api_index"] += 1
            return httpx.Response(200, content=make_index())
        if url == DAY_URL:
            return httpx.Response(200, content=BUNDLE_BYTES)
        return httpx.Response(404)

    with patched_client(httpx.MockTransport(handler)):
        items = await source(retry_attempts=2, retry_backoff=0).fetch()

    assert len(items) == 3
    assert calls == {"index": 2, "api_index": 1}


@pytest.mark.asyncio
async def test_fallback_still_enforces_sha256(monkeypatch):
    import asyncio

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == INDEX_URL:
            return httpx.Response(200, content=make_index(sha="0" * 64))
        if url == DAY_URL:
            return httpx.Response(503)
        if url == API_DAY_URL:
            return httpx.Response(200, content=BUNDLE_BYTES)
        return httpx.Response(404)

    with patched_client(httpx.MockTransport(handler)):
        src = source(retry_attempts=1, retry_backoff=0)
        items = await src.fetch()

    assert items == []
    assert src.latest_date == ""
    assert src.last_failure["category"] == "sha256_mismatch"


@pytest.mark.asyncio
async def test_fallback_oversized_and_invalid_bodies_are_failures(monkeypatch):
    import asyncio

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    def oversized(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == INDEX_URL:
            return httpx.Response(200, content=make_index())
        if url == DAY_URL:
            return httpx.Response(503)
        if url == API_DAY_URL:
            return httpx.Response(200, content=BUNDLE_BYTES)
        return httpx.Response(404)

    with patched_client(httpx.MockTransport(oversized)):
        src = source(retry_attempts=1, retry_backoff=0, max_fallback_bytes=10)
        items = await src.fetch()
    assert items == [] and src.latest_date == ""
    assert src.last_failure["category"] == "http_503"
    assert src.last_failure["fallback_category"] == "response_too_large"

    invalid_bytes = b"not-json"

    def invalid(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == INDEX_URL:
            return httpx.Response(
                200,
                content=make_index(sha=hashlib.sha256(invalid_bytes).hexdigest()),
            )
        if url == DAY_URL:
            return httpx.Response(503)
        if url == API_DAY_URL:
            return httpx.Response(200, content=invalid_bytes)
        return httpx.Response(404)

    with patched_client(httpx.MockTransport(invalid)):
        src2 = source(retry_attempts=1, retry_backoff=0)
        items2 = await src2.fetch()
    assert items2 == [] and src2.latest_date == ""
    assert src2.last_failure["category"] == "invalid_envelope"


@pytest.mark.asyncio
async def test_non_github_url_never_uses_github_fallback(monkeypatch):
    import asyncio

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    other = "https://example.com/bundles/index.json"
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if url == other:
            return httpx.Response(200, content=make_index())
        if url == "https://example.com/bundles/2026-07-11.json":
            return httpx.Response(503)
        return httpx.Response(404)

    with patched_client(httpx.MockTransport(handler)):
        src = BundlePullSource(
            source_label="twitter_security_list",
            index_url=other,
            retry_attempts=2,
            retry_backoff=0,
        )
        items = await src.fetch()

    assert items == [] and src.latest_date == ""
    assert src.last_failure["category"] == "http_503"
    assert not any("api.github.com" in u for u in seen)
    assert sum(u == "https://example.com/bundles/2026-07-11.json" for u in seen) == 2


def empty_bundle(date: str) -> bytes:
    return json.dumps(
        {
            "schema_version": 1,
            "source_id": "twitter_security_list",
            "collect_date": date,
            "items": [],
        }
    ).encode()


def index_days_for(files: dict[str, bytes]) -> list[dict]:
    return [
        {"date": d, "count": 0, "sha256": hashlib.sha256(b).hexdigest()}
        for d, b in files.items()
    ]


@pytest.mark.asyncio
async def test_max_days_one_still_advances_past_the_overlap_day():
    from datetime import datetime, timezone

    dates = ["2026-07-11", "2026-07-12", "2026-07-13"]
    tr, seen = multi_day_transport({d: bundle_for(d) for d in dates})
    with patched_client(tr):
        src = source(max_days=1)
        await src.fetch(since=datetime(2026, 7, 12, tzinfo=timezone.utc))

    fetched = sorted({u.rsplit("/", 1)[-1] for u in seen if u.endswith(".json") and "index" not in u})
    assert fetched == ["2026-07-11.json", "2026-07-12.json"]  # overlap + 1 new day
    assert src.latest_date == "2026-07-12"


@pytest.mark.asyncio
async def test_max_days_zero_keeps_all_backlog_after_overlap():
    from datetime import datetime, timezone

    dates = ["2026-07-11", "2026-07-12", "2026-07-13"]
    tr, seen = multi_day_transport({d: bundle_for(d) for d in dates})
    with patched_client(tr):
        src = source(max_days=0)
        await src.fetch(since=datetime(2026, 7, 12, tzinfo=timezone.utc))
    fetched = sorted({u.rsplit("/", 1)[-1] for u in seen if u.endswith(".json") and "index" not in u})
    assert fetched == ["2026-07-11.json", "2026-07-12.json", "2026-07-13.json"]
    assert src.latest_date == "2026-07-13"


@pytest.mark.asyncio
async def test_poll_source_advances_to_verified_empty_day_without_crossing_failure(monkeypatch):
    import asyncio

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    import megatron.scheduler as sched
    from megatron.core.db import async_session_factory
    from megatron.core.models import PullState, SourceConfig
    from megatron.ingest.watermark import get_watermark

    files = {
        "2026-07-11": bundle_for("2026-07-11"),
        "2026-07-12": empty_bundle("2026-07-12"),
    }
    index_days = index_days_for(files)
    index_days.append(
        {
            "date": "2026-07-13",
            "count": 0,
            "sha256": hashlib.sha256(b"{}").hexdigest(),
        }
    )
    tr, seen = multi_day_transport(
        {
            "2026-07-11": files["2026-07-11"],
            "2026-07-12": files["2026-07-12"],
            "2026-07-13": 404,
        },
        index_days=index_days,
    )
    async with async_session_factory() as session:
        session.add(
            SourceConfig(
                name="src_bundle_empty",
                source_type="test",
                adapter="bundle_pull",
                enabled=True,
                config={
                    "index_url": INDEX_URL,
                    "retry_attempts": 1,
                    "retry_backoff": 0,
                    "max_days": 7,
                },
            )
        )
        session.add(PullState(source="src_bundle_empty", last_date="2026-07-10"))
        await session.commit()

    try:
        with patched_client(tr):
            first = await sched.poll_source("src_bundle_empty")
            async with async_session_factory() as session:
                assert await get_watermark(session, "src_bundle_empty") == "2026-07-12"
            assert first == (3, 0)

            second = await sched.poll_source("src_bundle_empty")
            async with async_session_factory() as session:
                assert await get_watermark(session, "src_bundle_empty") == "2026-07-12"
            assert second == (0, 0)
            assert sched._last_pull_failure["src_bundle_empty"]["date"] == "2026-07-13"
            assert sched._last_pull_failure["src_bundle_empty"]["category"] == "day_missing"
    finally:
        sched._last_pull_failure.pop("src_bundle_empty", None)

    # First poll fetched 07-11 (items), 07-12 (valid empty), stopped at failed 07-13.
    assert any("2026-07-12.json" in u for u in seen)
    assert any("2026-07-13.json" in u for u in seen)


@pytest.mark.asyncio
async def test_max_days_one_poll_advances_from_items_day_to_next_empty_day(monkeypatch):
    import asyncio

    async def fake_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    import megatron.scheduler as sched
    from megatron.core.db import async_session_factory
    from megatron.core.models import PullState, SourceConfig
    from megatron.ingest.watermark import get_watermark

    files = {
        "2026-07-11": bundle_for("2026-07-11"),
        "2026-07-12": empty_bundle("2026-07-12"),
        "2026-07-13": bundle_for("2026-07-13"),
    }
    tr, _ = multi_day_transport(files, index_days=index_days_for(files))
    async with async_session_factory() as session:
        session.add(
            SourceConfig(
                name="src_bundle_one",
                source_type="test",
                adapter="bundle_pull",
                enabled=True,
                config={
                    "index_url": INDEX_URL,
                    "retry_attempts": 1,
                    "retry_backoff": 0,
                    "max_days": 1,
                },
            )
        )
        session.add(PullState(source="src_bundle_one", last_date="2026-07-11"))
        await session.commit()

    try:
        with patched_client(tr):
            await sched.poll_source("src_bundle_one")
        async with async_session_factory() as session:
            assert await get_watermark(session, "src_bundle_one") == "2026-07-12"
    finally:
        sched._last_pull_failure.pop("src_bundle_one", None)
