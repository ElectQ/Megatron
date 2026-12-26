"""The push message (§3.5).

Split into two halves so the *content design* is not welded into the framework:

* The engine (here) prepares the data from the LLM-analysed bundle — which items
  are 必看 / 推荐, their clipped titles and labelled links, the stats, the day-page
  link — and owns the *mechanism*: the whole-item budget that trims 推荐 from the
  tail to fit a channel's char limit (never a mid-sentence cut, and it says
  "另有 N 条" when it does).
* The template (`config/digests/<style>.md`, a Jinja/markdown file) owns the
  *presentation*: labels, emojis, which sections appear, wording. Customising a
  notification is editing a file, not writing a render function.

`digest_style` on the task selects the template, exactly the way `page_layout`
selects the day-page template. `digest` is the tiered push (推特); `feed` is the
link-only push for page-only sources (GitHub 关注流).

No URL is ever printed raw: everything jumps through a label (原文 / 详情), because
a chat client cannot read a bare status URL and the day link carries a capability
token that has no business being visible in a group.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path

from .bundle import DEFAULT_PUSH_MAX_ITEMS, normalize_push_max_items, push_sections

# DingTalk's is the tightest limit of the shipped channels (~4500 chars, beyond
# which it splits into several messages). Stay under it, with room for the header
# and the footer.
MAX_DIGEST_CHARS = 3800

# Default whole-push limit (independent of tier caps); override per task via
# filter_config.push_max_items. 0 means unlimited.
MAX_PUSH_ITEMS = DEFAULT_PUSH_MAX_ITEMS

MAX_ONE_LINER = 80
MAX_WHY = 70

DEFAULT_STYLE = "digest"


def render_digest(
    bundle: dict,
    max_chars: int = MAX_DIGEST_CHARS,
    body: str | None = None,
    max_items: int | None = None,
) -> str:
    """Render the push for this bundle using its `digest_style` template.

    `body` is the template source, resolved by the caller (DB row → file). When
    omitted, the file for `digest_style` is used — the runner passes the DB body so
    admin-UI edits take effect; tests and ad-hoc callers get the file.

    The engine applies the whole-push item limit (default 5, independent of tier
    caps) and the char budget by dropping whole items from the end of the
    must_see → recommend order. Omitted counts cover both tiers; the day bundle
    itself is never modified. A template that does not show total/shown/omitted
    gets an explicit fallback line so nothing disappears silently.
    """
    style = bundle.get("digest_style") or DEFAULT_STYLE
    source = body if body is not None else _load_source(style)
    template = _compile(source)

    must_see, recommend = push_sections(bundle)
    stats = bundle.get("stats") or {}
    must_all = [_ctx_item(i) for i in must_see]
    rec_all = [_ctx_item(i) for i in recommend]
    total = len(must_all) + len(rec_all)
    limit = _push_item_limit(bundle, max_items)
    max_shown = total if limit == 0 else min(total, limit)
    base = {
        "title": bundle.get("title") or "情报日刊",
        "date": bundle.get("date", ""),
        "ingest_total": stats.get("ingest_total", 0),
        "stats": stats,
        "day_url": bundle.get("day_url") or "",
        # Public blog link — set only when the day published public items; falls
        # back to "" so a template can do `public_url or day_url`.
        "public_url": bundle.get("public_url") or "",
        "push_total": total,
    }

    text = ""
    applied_omitted = total - max_shown
    applied_fallback = False
    for omitted in range(total - max_shown, total + 1):
        shown_count = total - omitted
        must_shown = must_all[: min(len(must_all), shown_count)]
        rec_shown = rec_all[: max(shown_count - len(must_shown), 0)]
        ctx = {
            **base,
            "must_see": must_shown,
            "recommend": rec_shown,
            # Backward-compatible name plus explicit whole-push stats.
            "trimmed": omitted,
            "omitted": omitted,
            "total": total,
            "shown": shown_count,
            "push_total": total,
            "push_shown": shown_count,
            "push_omitted": omitted,
        }
        candidate = _tidy(template.render(**ctx))
        fallback = _fallback_line(source, total, shown_count, omitted)
        extra = len(fallback) + 2 if fallback else 0
        text = candidate
        applied_omitted = omitted
        applied_fallback = fallback
        if len(candidate) + extra <= max_chars:
            break

    if applied_fallback:
        shown_count = total - applied_omitted
        text = f"{text}\n\n{applied_fallback}"
    return text


def _push_item_limit(bundle: dict, override: int | None = None) -> int:
    """Whole-push item limit from the task config; 0 means unlimited."""
    raw = override if override is not None else bundle.get("push_max_items", MAX_PUSH_ITEMS)
    return normalize_push_max_items(raw)


def _omitted_line(total: int, shown: int, omitted: int) -> str:
    return f"- …共 {total} 条，展示 {shown} 条，另有 {omitted} 条未展示，见详情"


def _fallback_line(source: str, total: int, shown: int, omitted: int) -> str:
    """An omission must never be silent, even in an old/custom DB template."""
    if omitted <= 0:
        return ""
    has_omitted = _template_uses_any(source, ("omitted", "trimmed"))
    has_total = _template_uses_any(source, ("total", "push_total"))
    has_shown = _template_uses_any(source, ("shown", "push_shown"))
    if has_omitted and has_total and has_shown:
        return ""
    if has_omitted:
        return f"- …共 {total} 条，展示 {shown} 条，见详情"
    return _omitted_line(total, shown, omitted)


def _template_uses_any(source: str, names: tuple[str, ...]) -> bool:
    clean = re.sub(r"\{#.*?#\}", "", source, flags=re.S)
    tags = " ".join(re.findall(r"\{\{.*?\}\}|\{%.*?%\}", clean, flags=re.S))
    return any(re.search(rf"\b{name}\b", tags) for name in names)

def _ctx_item(item: dict) -> dict:
    """One item, reduced to what a template lays out: clipped title, why, link."""
    return {
        "title": _title(item),
        "why": _clip(item.get("why_for_me") or "", MAX_WHY),
        "topics": [str(t) for t in (item.get("topics") or [])[:3]],
        "url": item.get("url") or item.get("original_url") or "",
    }


def _title(item: dict) -> str:
    text = _clip(item.get("one_liner") or item.get("content") or "", MAX_ONE_LINER)
    return text.replace("[", "(").replace("]", ")")  # no bracket nesting next to links


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _tidy(text: str) -> str:
    """Collapse the blank-line runs Jinja block tags leave behind."""
    return re.sub(r"\n{3,}", "\n\n", text).strip()


@functools.lru_cache(maxsize=8)
def _env():
    from jinja2 import StrictUndefined
    from jinja2.sandbox import SandboxedEnvironment

    return SandboxedEnvironment(
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        autoescape=False,  # markdown for a chat client, not HTML
        keep_trailing_newline=False,
    )


def _compile(body: str):
    return _env().from_string(body)


@functools.lru_cache(maxsize=16)
def _load_source(style: str) -> str:
    """Read `config/digests/<style>.md` (falls back to the default style)."""
    from ..config import settings

    root = Path(settings.config_dir) / "digests"
    path = root / f"{style}.md"
    if not path.is_file():
        path = root / f"{DEFAULT_STYLE}.md"
    return path.read_text()


@functools.lru_cache(maxsize=16)
def _load_template(style: str):
    """Compile `config/digests/<style>.md` (falls back to the default style).

    The file fallback for callers that don't resolve from the DB (tests, previews).
    """
    return _compile(_load_source(style))


# The old names. It stopped being a doorbell when it grew a 推荐 section.
render_doorbell = render_digest
MAX_DOORBELL_CHARS = MAX_DIGEST_CHARS

__all__ = [
    "DEFAULT_PUSH_MAX_ITEMS",
    "MAX_DIGEST_CHARS",
    "MAX_DOORBELL_CHARS",
    "MAX_PUSH_ITEMS",
    "render_digest",
    "render_doorbell",
]
