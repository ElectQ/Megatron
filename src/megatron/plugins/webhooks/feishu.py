from __future__ import annotations

import re

import httpx

from ...core.logging import get_logger
from ...engine.bundle import DEFAULT_PUSH_MAX_ITEMS, normalize_push_max_items
from .base import AnalysisResult, BaseChannel, register_channel, split_markdown_sections

logger = get_logger(__name__)

# Feishu interactive cards are capped around 30k chars; keep room for header/body.
MAX_CARD_CHARS = 28000
MAX_ELEMENT_CHARS = 3500

_ITEM_LINE_RE = re.compile(r"^\s*(?:\d+[.)]\s|[-•]\s)")


@register_channel("feishu")
class FeishuChannel(BaseChannel):
    """Feishu (Lark) custom bot webhook.

    Config: webhook_url
    Delivery: prefers report_markdown (rendered as lark_md interactive card).
    """

    kind = "feishu"

    def endpoint(self) -> str:
        return self.config.get("webhook_url", "")

    def render(self, result: AnalysisResult) -> dict:
        alert = _is_alert(result)
        if result.report_markdown:
            md = _fit_markdown(result.report_markdown, MAX_CARD_CHARS)
            if alert:
                md = _strip_alert_subject(md)
            else:
                md = _strip_briefing_title(md, result)
            elements = [
                {"tag": "div", "text": {"content": chunk, "tag": "lark_md"}}
                for chunk in (split_markdown_sections(md, MAX_ELEMENT_CHARS) or [md])
            ]
            return _card(result, elements, alert=alert)
        return self._legacy_render(result)

    def _legacy_render(self, result: AnalysisResult) -> dict:
        alert = _is_alert(result)
        elements = []
        if result.briefing:
            elements.append({"tag": "div", "text": {"content": result.briefing[:2000], "tag": "lark_md"}})
        items = result.items or []
        raw = result.raw if isinstance(result.raw, dict) else {}
        limit = normalize_push_max_items(raw.get("push_max_items", DEFAULT_PUSH_MAX_ITEMS))
        shown_items = items if limit == 0 else items[:limit]
        for it in shown_items:
            title = it.get("title") or it.get("one_liner") or ""
            summary = it.get("summary") or it.get("why_for_me") or ""
            url = it.get("source_url") or it.get("url") or it.get("original_url") or ""
            content = f"**{title[:200]}**"
            if summary:
                content += f"\n{summary[:500]}"
            if url:
                content += f"\n[查看原文 ↗]({url})"
            elements.append({"tag": "div", "text": {"content": content, "tag": "lark_md"}})
        omitted = max(0, len(items) - len(shown_items))
        if omitted:
            elements.append(
                {
                    "tag": "div",
                    "text": {
                        "content": f"- …共 {len(items)} 条，展示 {len(shown_items)} 条，另有 {omitted} 条未展示",
                        "tag": "lark_md",
                    },
                }
            )
        day_url = _day_link(result)
        if day_url:
            elements.append(
                {
                    "tag": "div",
                    "text": {"content": f"[📖 查看今日详情 →]({day_url})", "tag": "lark_md"},
                }
            )
        return _card(result, elements, alert=alert)

    def render_error(self, result: AnalysisResult) -> dict:
        """Feishu-valid text notice (msg_type/content, not WeCom's msgtype)."""
        text = (
            f"⚠️ {result.module_name or 'Megatron'} 分析输出异常\n\n"
            f"请到 Web 后台查看运行 #{result.run_id} 的原始结果。\n\n"
            f"错误: {(result.parse_error or '')[:100]}"
        )
        return {"msg_type": "text", "content": {"text": text}}

    async def send(self, result: AnalysisResult) -> dict:
        """Render + POST with Feishu business-code validation."""
        try:
            if result.parse_error and not result.report_markdown:
                payload = self.render_error(result)
            else:
                payload = self.render(result)
            url = self.endpoint()
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(url, json=payload, headers=self._headers())
            return _check_response(resp)
        except Exception as e:
            logger.error("channel.send_failed", kind=self.kind, error=str(e))
            return {"ok": False, "status_code": 0, "error": str(e)[:200]}


def _is_alert(result: AnalysisResult) -> bool:
    raw = result.raw
    if isinstance(raw, dict) and raw.get("alert"):
        return True
    return "告警" in (result.module_name or "")


def _subject(result: AnalysisResult) -> str:
    md = (result.report_markdown or "").strip()
    first = md.splitlines()[0].strip() if md else ""
    if first.startswith("⚡"):
        return first.lstrip("⚡").strip()
    return ""


def _raw_title_date(result: AnalysisResult) -> tuple[str, str]:
    raw = result.raw if isinstance(result.raw, dict) else {}
    title = raw.get("title") if isinstance(raw.get("title"), str) else ""
    date = raw.get("date") if isinstance(raw.get("date"), str) else ""
    return title.strip(), date.strip()


def _briefing_header(result: AnalysisResult) -> str:
    title, date = _raw_title_date(result)
    if title and date:
        return f"⚡ {title} · {date}"
    if title:
        return f"⚡ {title}"
    if date:
        return f"⚡ 安全简报 · {date}"
    return f"⚡ {result.module_name or 'Megatron'} 安全简报"


def _card(result: AnalysisResult, elements: list[dict], *, alert: bool) -> dict:
    if alert:
        subject = _subject(result)
        if not subject:
            name = result.module_name or "Megatron"
            subject = name if "告警" in name else f"{name} 告警"
        title = subject if subject.startswith(("🚨", "⚠️")) else f"🚨 {subject}"
        template = "red"
    else:
        title = _briefing_header(result)
        template = "blue"
    header = {"title": {"tag": "plain_text", "content": title}, "template": template}
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": header,
            "elements": elements,
        },
    }


def _strip_alert_subject(md: str) -> str:
    lines = md.splitlines()
    if lines and lines[0].strip().startswith("⚡"):
        lines = lines[1:]
        while lines and not lines[0].strip():
            lines = lines[1:]
    return "\n".join(lines).strip() or md


def _strip_briefing_title(md: str, result: AnalysisResult) -> str:
    """Drop the template's leading ⚡ title/date line now that the header has it."""
    title, date = _raw_title_date(result)
    if not (title or date):
        return md
    lines = md.splitlines(keepends=True)
    if not lines:
        return md
    first = lines[0].strip()
    if first.startswith("⚡") and ((title and title in first) or (date and date in first)):
        rest = lines[1:]
        while rest and not rest[0].strip():
            rest = rest[1:]
        return "".join(rest).strip() or md
    return md


def _day_link(result: AnalysisResult) -> str:
    raw = result.raw if isinstance(result.raw, dict) else {}
    return raw.get("public_url") or raw.get("day_url") or ""


def _fit_markdown(md: str, max_chars: int) -> str:
    """Keep a complete-item prefix under Feishu's limit; never stitch later lines.

    Dropping is monotonic from the tail: once a unit (an item plus its indented
    continuation lines, or a heading/paragraph) does not fit, nothing after it
    is included. The day footer and an explicit omission notice are preserved.
    """
    if len(md) <= max_chars:
        return md
    footer = _day_footer(md)
    body = md[: len(md) - len(footer)] if footer else md
    units = _markdown_units(body.splitlines(keepends=True))
    kept: list[str] = []
    budget = max(0, max_chars - len(footer) - 120)
    used = 0
    for unit in units:
        if used + len(unit) > budget:
            break
        kept.append(unit)
        used += len(unit)
    while True:
        while kept and _is_heading(kept[-1]):
            kept.pop()
        kept_text = "".join(kept).rstrip()
        dropped_text = "".join(units[len(kept):])
        omitted = sum(
            1 for line in dropped_text.splitlines() if _ITEM_LINE_RE.match(line)
        )
        notice = _truncation_notice(omitted)
        result = (kept_text + notice + footer) if kept_text else (notice.lstrip() + footer)
        if len(result) <= max_chars or not kept:
            return result
        kept.pop()


def _markdown_units(lines: list[str]) -> list[str]:
    """Group lines into complete units: an item line plus its indented details."""
    units: list[str] = []
    current: list[str] = []
    for line in lines:
        if _ITEM_LINE_RE.match(line):
            if current:
                units.append("".join(current))
            current = [line]
        elif current and (line.startswith((" ", "\t")) or not line.strip()):
            current.append(line)
        else:
            if current:
                units.append("".join(current))
                current = []
            if line.strip():
                units.append(line)
            elif units:
                units[-1] += line
    if current:
        units.append("".join(current))
    return units


def _is_heading(unit: str) -> bool:
    text = unit.strip()
    return bool(
        re.match(r"^#{1,6}\s", text)
        or re.match(r"^[🔴🟡🟢🟠🟣🔵⚪]", text)
    )


def _truncation_notice(omitted: int) -> str:
    if omitted:
        return f"\n\n> 内容过长，另有 {omitted} 条未展示，请查看完整日刊"
    return "\n\n> 内容过长，部分内容未展示，请查看完整日刊"


def _day_footer(md: str) -> str:
    lines = md.splitlines(keepends=True)
    for i in range(len(lines) - 1, -1, -1):
        if "详情" in lines[i] and "](" in lines[i]:
            start = i - 1 if i > 0 and lines[i - 1].strip() == "——" else i
            return "".join(lines[start:])
    return ""


def _check_response(resp) -> dict:
    if resp.status_code >= 300:
        return {"ok": False, "status_code": resp.status_code, "error": resp.text[:200]}
    try:
        data = resp.json()
    except Exception:
        data = None
    if not isinstance(data, dict):
        return {
            "ok": False,
            "status_code": resp.status_code,
            "error": "feishu response missing business code (invalid JSON)",
        }
    if "code" in data:
        code = data.get("code")
        msg = data.get("msg") or data.get("message") or resp.text[:200]
    elif "Code" in data:
        code = data.get("Code")
        msg = data.get("msg") or data.get("Message") or resp.text[:200]
    elif "StatusCode" in data:
        code = data.get("StatusCode")
        msg = data.get("StatusMessage") or data.get("msg") or resp.text[:200]
    else:
        return {
            "ok": False,
            "status_code": resp.status_code,
            "error": "feishu response missing business code",
        }
    if code is None or str(code).strip() != "0":
        return {
            "ok": False,
            "status_code": resp.status_code,
            "error": f"feishu business error code={code}: {msg}"[:200],
        }
    logger.info("channel.sent", kind="feishu", status=resp.status_code)
    return {"ok": True, "status_code": resp.status_code, "error": ""}
