"""Pull day bundles that a collector already publishes in our envelope format.

Soundwave publishes `bundles/<date>.json` — and that file *is* a
`schema_version: 1` envelope: same `source_id`, same `collect_date`, same
`items[]` with `external_id` / `metrics` / `flags`. So there is nothing to map.
This adapter fetches it and hands it to the very same parser the push endpoint
uses, which means a bundle behaves identically whether the collector pushes it
to us or we go and get it.

    bundles/index.json  ->  {"latest": "...", "days": [{"date", "count", "sha256"}]}
    bundles/<date>.json ->  a §3.2 envelope

Days already at or below the watermark are skipped, so a poll is cheap. The
`sha256` from the index is verified against the bytes we downloaded: the index
and the day files are separate objects on the CDN and can be served out of step,
so a mismatch means we caught a torn read and should retry next tick rather than
ingest a half-published day.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit

import httpx

from ...core.logging import get_logger
from ...core.types import Item
from ...ingest.schemas import IngestEnvelope, envelope_to_items
from .base import BaseSource, register_source

logger = get_logger(__name__)

DEFAULT_INDEX_URL = "https://raw.githubusercontent.com/ElectQ/Soundwave/master/bundles/index.json"
MAX_FALLBACK_BYTES = 1024 * 1024
_GH_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _github_contents_api_url(raw_url: str) -> tuple[str, str] | None:
    """Map a strict public raw.githubusercontent.com URL to the contents API.

    Only https://raw.githubusercontent.com/<owner>/<repo>/<ref>/<path> is
    eligible. Userinfo, ports, queries, fragments, empty/`.`/`..` segments and
    non-GitHub hosts are rejected so no credential-bearing or unusual URL ever
    reaches the fallback API.
    """
    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc != "raw.githubusercontent.com":
        return None
    if parts.query or parts.fragment:
        return None
    raw_segments = parts.path.lstrip("/").split("/")
    if len(raw_segments) < 4 or any(not seg for seg in raw_segments):
        return None
    segments = [unquote(seg) for seg in raw_segments]
    if any(seg in ("", ".", "..") or "/" in seg or "\\" in seg for seg in segments):
        return None
    owner, repo, ref, *rest = segments
    if not _GH_NAME_RE.match(owner) or owner in (".", ".."):
        return None
    if not _GH_NAME_RE.match(repo) or repo in (".", ".."):
        return None
    if not ref or not rest:
        return None
    path = "/".join(quote(seg, safe="") for seg in rest)
    api_url = (
        f"https://api.github.com/repos/{quote(owner, safe='')}/"
        f"{quote(repo, safe='')}/contents/{path}?ref={quote(ref, safe='')}"
    )
    return api_url, f"{owner}/{repo}"


class BundleFetchError(RuntimeError):
    """The bundle feed could not be read or did not verify."""


@register_source("bundle_pull")
class BundlePullSource(BaseSource):
    """Fetch a collector's published day bundles.

    Config:
        source_label: the source_id items are filed under
        index_url:    URL of bundles/index.json
        max_days:     cap on how many days one poll will backfill (default 7)
        verify_sha256: check each day against the index digest (default True)
        retry_attempts: total tries for transient 5xx/network errors (default 3)
        retry_backoff: base seconds between tries, doubled each retry (default 0.5)
        max_fallback_bytes: cap on a fallback API response body (default 1 MiB)
    """

    name = "bundle_pull"
    live_fetch = False  # polled by the scheduler; a run reads the DB

    def __init__(self, **config: Any):
        super().__init__(**config)
        self.source_label = config.get("source_label", "")
        self.index_url = config.get("index_url") or DEFAULT_INDEX_URL
        self.max_days = int(config.get("max_days", 7))
        self.verify_sha256 = bool(config.get("verify_sha256", True))
        self.timeout = float(config.get("timeout", 30.0))
        self.retry_attempts = max(1, int(config.get("retry_attempts", 3)))
        self.retry_backoff = max(0.0, float(config.get("retry_backoff", 0.5)))
        self.max_fallback_bytes = max(0, int(config.get("max_fallback_bytes", MAX_FALLBACK_BYTES)))
        self.latest_date = ""
        self.last_failure: dict[str, Any] | None = None

    async def fetch(self, since: datetime | None = None) -> list[Item]:
        # Re-fetch the watermark day once. A collector may publish today's partial
        # bundle first and complete it tomorrow; ingest dedupes old rows while the
        # overlap picks up events added after the first pull.
        since_date = (
            (since - timedelta(days=1)).strftime("%Y-%m-%d") if since else ""
        )

        self.latest_date = ""
        self.last_failure = None
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
            index = await self._get_json(client, self.index_url, date="index")

            days = index.get("days") or []
            if since_date:
                # The watermark day is re-fetched as an overlap, but it must not
                # consume the new-day quota (max_days=1 must still move forward).
                overlap = [
                    d for d in days if str(d.get("date", "")) == since_date
                ]
                newer = sorted(
                    [
                        d
                        for d in days
                        if str(d.get("date", "")) > since_date
                    ],
                    key=lambda d: str(d.get("date", "")),
                )
                wanted = overlap + (newer[: self.max_days] if self.max_days > 0 else newer)
            else:
                # Cold start remains bounded to the newest max_days.
                wanted = sorted(days, key=lambda d: str(d.get("date", "")))[
                    -self.max_days :
                ]

            if not wanted:
                logger.info(
                    "source.bundle.up_to_date",
                    source=self.source_label,
                    since=since_date,
                    latest=index.get("latest"),
                )
                return []

            items: list[Item] = []
            fetched_dates: list[str] = []
            for day in wanted:
                day_items = await self._fetch_day(client, day)
                if day_items is None:
                    # A failed day is a barrier: never fetch a later day on this
                    # poll, so a later success cannot advance the watermark over
                    # the gap and skip it forever.
                    break
                items.extend(day_items)
                fetched_dates.append(str(day.get("date", "")))

        logger.info(
            "source.bundle.fetched",
            source=self.source_label or self.name,
            days=fetched_dates,
            count=len(items),
            failed_date=(self.last_failure or {}).get("date", ""),
            failure_category=(self.last_failure or {}).get("category", ""),
        )
        return items

    def _record_failure(self, date: str, category: str, **fields: Any) -> None:
        """Record a structured failure without URLs or credential-bearing detail."""
        failure = {
            "source": self.source_label or self.name,
            "date": date,
            "category": category,
            **fields,
        }
        self.last_failure = failure
        logger.warning("source.bundle.fetch_failed", **failure)

    async def _get(
        self, client: httpx.AsyncClient, url: str, *, date: str
    ) -> httpx.Response | None:
        """GET with bounded retry/backoff for transient HTTP 5xx and network errors.

        Returns the response for a non-transient status, or None once retries are
        exhausted (already recorded via ``last_failure``). The URL is never logged
        because a configured index_url may carry credentials.
        """
        source = self.source_label or self.name
        attempts = self.retry_attempts
        for attempt in range(1, attempts + 1):
            try:
                resp = await client.get(url)
            except httpx.RequestError as e:
                category = "network_error"
                error_type = type(e).__name__
                if attempt < attempts:
                    logger.warning(
                        "source.bundle.retry",
                        source=source,
                        date=date,
                        category=category,
                        attempt=attempt,
                        max_attempts=attempts,
                        error_type=error_type,
                    )
                    await asyncio.sleep(self.retry_backoff * (2 ** (attempt - 1)))
                    continue
                return await self._fallback_after_transient(
                    client,
                    url,
                    date=date,
                    category=category,
                    attempts=attempt,
                    error_type=error_type,
                )

            if resp.status_code >= 500 or resp.status_code == 429:
                category = f"http_{resp.status_code}"
                if attempt < attempts:
                    logger.warning(
                        "source.bundle.retry",
                        source=source,
                        date=date,
                        category=category,
                        attempt=attempt,
                        max_attempts=attempts,
                    )
                    await asyncio.sleep(self.retry_backoff * (2 ** (attempt - 1)))
                    continue
                return await self._fallback_after_transient(
                    client,
                    url,
                    date=date,
                    category=category,
                    attempts=attempt,
                    status_code=resp.status_code,
                )
            return resp
        return None

    async def _fallback_after_transient(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        date: str,
        category: str,
        **fields: Any,
    ) -> httpx.Response | None:
        """After raw retries are exhausted, try the public GitHub contents API.

        Only strict raw.githubusercontent.com URLs are eligible. The request sends
        only the raw media-type Accept header (never the original request's
        headers); callers still apply normal SHA/envelope validation.
        """
        mapped = _github_contents_api_url(url)
        if mapped is None:
            self._record_failure(date, category, **fields)
            return None
        api_url, repo = mapped
        source = self.source_label or self.name
        logger.warning(
            "source.bundle.fallback",
            source=source,
            date=date,
            category=category,
            fallback="github_contents_api",
            repo=repo,
        )
        try:
            resp = await client.get(
                api_url, headers={"Accept": "application/vnd.github.raw+json"}
            )
        except httpx.RequestError as e:
            self._record_failure(
                date,
                category,
                **fields,
                fallback="github_contents_api",
                fallback_category="network_error",
                fallback_error_type=type(e).__name__,
            )
            return None
        if resp.status_code != 200:
            self._record_failure(
                date,
                category,
                **fields,
                fallback="github_contents_api",
                fallback_category=f"http_{resp.status_code}",
            )
            return None
        content_length = resp.headers.get("content-length", "")
        if content_length.isdigit() and int(content_length) > self.max_fallback_bytes:
            self._record_failure(
                date,
                category,
                **fields,
                fallback="github_contents_api",
                fallback_category="response_too_large",
            )
            return None
        if len(resp.content) > self.max_fallback_bytes:
            self._record_failure(
                date,
                category,
                **fields,
                fallback="github_contents_api",
                fallback_category="response_too_large",
            )
            return None
        if not resp.content:
            self._record_failure(
                date,
                category,
                **fields,
                fallback="github_contents_api",
                fallback_category="empty_response",
            )
            return None
        logger.info(
            "source.bundle.fallback_used",
            source=source,
            date=date,
            fallback="github_contents_api",
            repo=repo,
            bytes=len(resp.content),
        )
        return resp

    async def _fetch_day(self, client: httpx.AsyncClient, day: dict) -> list[Item] | None:
        date = str(day.get("date", ""))
        if not date:
            self._record_failure("", "invalid_day_entry")
            return None
        url = urljoin(self.index_url, f"{date}.json")

        resp = await self._get(client, url, date=date)
        if resp is None:
            return None
        if resp.status_code == 404:
            # The index listed a day the CDN has not published yet. It is still a
            # failed day: later days must not advance the watermark past it.
            self._record_failure(date, "day_missing", status_code=404)
            return None
        if resp.status_code >= 400:
            self._record_failure(date, f"http_{resp.status_code}", status_code=resp.status_code)
            return None

        expected = str(day.get("sha256") or "")
        if self.verify_sha256 and expected:
            actual = hashlib.sha256(resp.content).hexdigest()
            if actual != expected:
                # index.json and <date>.json are separate CDN objects; a mismatch
                # means we read them out of step. It is a failed day (never a
                # silent skip), so the next poll retries before moving on.
                self._record_failure(
                    date,
                    "sha256_mismatch",
                    expected=expected[:12],
                    actual=actual[:12],
                )
                return None

        try:
            env = IngestEnvelope(**resp.json())
        except Exception as e:
            self._record_failure(date, "invalid_envelope", error_type=type(e).__name__)
            return None

        collect_date = env.collect_date or date
        if env.collect_date and env.collect_date != date:
            # The index pointed at <date>.json but the envelope claims another
            # day. Ingesting or advancing to it would jump the watermark.
            self._record_failure(
                date,
                "collect_date_mismatch",
                envelope_date=env.collect_date,
            )
            return None
        if collect_date > self.latest_date:
            self.latest_date = collect_date
        return envelope_to_items(
            env,
            source_id=self.source_label or env.source_id or self.name,
            collect_date=collect_date,
        )

    async def _get_json(
        self, client: httpx.AsyncClient, url: str, *, date: str = "index"
    ) -> dict:
        resp = await self._get(client, url, date=date)
        if resp is None:
            category = (self.last_failure or {}).get("category", "unknown")
            raise BundleFetchError(f"bundle index fetch failed: {category}")
        if resp.status_code >= 400:
            category = f"http_{resp.status_code}"
            self._record_failure(date, category, status_code=resp.status_code)
            raise BundleFetchError(f"bundle index fetch failed: {category}")
        try:
            data = resp.json()
        except Exception as e:
            self._record_failure(date, "invalid_json", error_type=type(e).__name__)
            raise BundleFetchError("bundle index is not valid JSON") from e
        if not isinstance(data, dict):
            self._record_failure(date, "invalid_index", error_type=type(data).__name__)
            raise BundleFetchError("bundle index did not return a JSON object")
        return data


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


__all__ = ["BundlePullSource", "BundleFetchError", "DEFAULT_INDEX_URL"]
