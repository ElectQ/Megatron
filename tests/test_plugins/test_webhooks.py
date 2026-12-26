from __future__ import annotations

import asyncio

from megatron.plugins.webhooks.base import AnalysisResult, channel_registry


def _make_result():
    return AnalysisResult(
        briefing="今日发现 2 个漏洞",
        items=[
            {
                "title": "Apache RCE",
                "cve": "CVE-2024-9999",
                "severity": "high",
                "category": "vuln",
                "summary": "严重",
                "source_url": "http://x",
                "url": "http://x",
            },
            {
                "title": "Patch",
                "cve": "",
                "severity": "low",
                "category": "advisory",
                "summary": "小补丁",
                "source_url": "http://y",
                "url": "http://y",
            },
        ],
        report_markdown="# ⚡ 简报\n\n## 🟥 漏洞\n**[CVE-2024-9999] Apache RCE**\n严重\n> [原文](http://x)",
        raw={},
        run_id=1,
        module_name="test",
    )


def test_channels_registered():
    for k in ("telegram", "feishu", "wecom", "dingtalk"):
        assert k in channel_registry


def test_telegram_render_prefers_markdown():
    ch = channel_registry.create("telegram", bot_token="x", chat_id="123")
    payload = ch.render(_make_result())
    assert payload["chat_id"] == "123"
    assert "CVE-2024-9999" in payload["text"]
    assert "Apache RCE" in payload["text"]
    assert payload["parse_mode"] == "Markdown"


def test_telegram_legacy_render_without_markdown():
    ch = channel_registry.create("telegram", bot_token="x", chat_id="123")
    legacy = AnalysisResult(
        briefing="概述",
        items=[{"title": "X", "summary": "s", "source_url": "http://x"}],
        raw={},
        run_id=1,
        report_markdown="",
    )
    payload = ch.render(legacy)
    assert "X" in payload["text"]
    assert payload["chat_id"] == "123"


def test_feishu_render():
    ch = channel_registry.create("feishu", webhook_url="http://feishu/hook")
    payload = ch.render(_make_result())
    assert payload["msg_type"] == "interactive"
    assert payload["card"]["config"]["wide_screen_mode"] is True
    assert "安全简报" in payload["card"]["header"]["title"]["content"]
    elements = payload["card"]["elements"]
    assert any("Apache RCE" in e["text"]["content"] for e in elements)


def test_feishu_alert_title_is_not_a_briefing():
    ch = channel_registry.create("feishu", webhook_url="http://feishu/hook")
    result = AnalysisResult(
        briefing="",
        items=[],
        raw={"alert": "run_failed"},
        run_id=3,
        module_name="Megatron 告警",
        report_markdown="⚡ Megatron 运行失败告警\n\n- **类型**: 运行失败\n- **任务**: demo (#1)",
    )
    payload = ch.render(result)
    title = payload["card"]["header"]["title"]["content"]
    assert "运行失败告警" in title
    assert "安全简报" not in title
    assert payload["card"]["header"]["template"] == "red"
    body = "".join(e["text"]["content"] for e in payload["card"]["elements"])
    assert "类型" in body and "运行失败告警" not in body


def test_feishu_long_markdown_is_readable_and_keeps_day_link():
    from megatron.plugins.webhooks.feishu import MAX_CARD_CHARS, MAX_ELEMENT_CHARS

    ch = channel_registry.create("feishu", webhook_url="http://feishu/hook")
    lines = [f"{i}. **标题{i}** " + "内容" * 40 for i in range(1, 300)]
    md = "\n".join(lines) + "\n\n——\n[📖 查看今日详情 →](http://day/1)"
    result = AnalysisResult(
        briefing="", items=[], raw={}, run_id=1,
        module_name="test", report_markdown=md,
    )
    payload = ch.render(result)
    elements = payload["card"]["elements"]
    joined = "\n".join(e["text"]["content"] for e in elements)
    assert len(joined) <= MAX_CARD_CHARS
    assert all(len(e["text"]["content"]) <= MAX_ELEMENT_CHARS for e in elements)
    assert "未展示" in joined
    assert "[📖 查看今日详情 →](http://day/1)" in joined


def test_feishu_legacy_render_shows_omitted_count():
    ch = channel_registry.create("feishu", webhook_url="http://feishu/hook")
    items = [{"title": f"T{i}", "summary": "s", "url": f"http://x/{i}"} for i in range(25)]
    result = AnalysisResult(
        briefing="概述", items=items, raw={"day_url": "http://day/1"},
        run_id=1, module_name="test", report_markdown="",
    )
    payload = ch.render(result)
    joined = "".join(e.get("text", {}).get("content", "") for e in payload["card"]["elements"])
    assert "共 25 条，展示 5 条，另有 20 条未展示" in joined
    assert "[📖 查看今日详情 →](http://day/1)" in joined


def test_feishu_send_checks_business_code(monkeypatch):
    class FakeResp:
        status_code = 200
        text = '{"code":19021,"msg":"sign match fail"}'

        def json(self):
            return {"code": 19021, "msg": "sign match fail"}

    async def fake_post(self, url, json=None, headers=None):
        return FakeResp()

    monkeypatch.setattr("httpx.AsyncClient.post", fake_post)
    ch = channel_registry.create("feishu", webhook_url="http://feishu/hook")
    outcome = asyncio.run(ch.send(_make_result()))
    assert outcome["ok"] is False
    assert "19021" in outcome["error"] and "sign match fail" in outcome["error"]


def _feishu_response(monkeypatch, *, status=200, payload=None, text="", json_raises=False):
    class FakeResp:
        status_code = status

        def __init__(self):
            self.text = text

        def json(self):
            if json_raises:
                raise ValueError("not json")
            return payload

    async def fake_post(self, url, json=None, headers=None):
        return FakeResp()

    monkeypatch.setattr("httpx.AsyncClient.post", fake_post)
    return channel_registry.create("feishu", webhook_url="http://feishu/hook")


def test_feishu_send_accepts_code_zero(monkeypatch):
    ch = _feishu_response(monkeypatch, payload={"code": 0, "msg": "success"})
    outcome = asyncio.run(ch.send(_make_result()))
    assert outcome["ok"] is True


def test_feishu_send_accepts_legacy_status_code_zero(monkeypatch):
    ch = _feishu_response(
        monkeypatch,
        payload={"StatusCode": 0, "StatusMessage": "success"},
        text='{"StatusCode":0}',
    )
    outcome = asyncio.run(ch.send(_make_result()))
    assert outcome["ok"] is True


def test_feishu_send_rejects_missing_business_code(monkeypatch):
    for kwargs in (
        {"payload": {"msg": "ok"}, "text": "{}"},
        {"json_raises": True, "text": ""},
        {"payload": [1, 2], "text": "[]"},
    ):
        ch = _feishu_response(monkeypatch, **kwargs)
        outcome = asyncio.run(ch.send(_make_result()))
        assert outcome["ok"] is False
        assert "missing business code" in outcome["error"]


def test_feishu_send_rejects_legacy_status_code_error(monkeypatch):
    ch = _feishu_response(
        monkeypatch,
        payload={"StatusCode": 9499, "StatusMessage": "Bad Request"},
        text='{"StatusCode":9499}',
    )
    outcome = asyncio.run(ch.send(_make_result()))
    assert outcome["ok"] is False
    assert "9499" in outcome["error"] and "Bad Request" in outcome["error"]


def test_wecom_render():
    ch = channel_registry.create("wecom", webhook_url="http://wecom/hook")
    payload = ch.render(_make_result())
    assert payload["msgtype"] == "markdown"
    assert "Apache RCE" in payload["markdown"]["content"]


def test_split_markdown_bytes():
    from megatron.plugins.webhooks.base import split_markdown_bytes

    # Fits: unchanged
    assert split_markdown_bytes("hello", 100) == ["hello"]
    assert split_markdown_bytes("", 100) == []

    # Long text splits on line boundaries, every chunk under the byte cap
    long_md = "\n".join(f"{i}. " + "好" * 40 for i in range(1, 30))  # ~3600+ bytes
    chunks = split_markdown_bytes(long_md, 400)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c.encode("utf-8")) <= 400
    assert "".join(chunks).replace("\n", "") == long_md.replace("\n", "")

    # A single overlong line is hard-split without losing content
    line = "x" * 1000
    hard = split_markdown_bytes(line, 300)
    assert all(len(c.encode("utf-8")) <= 300 for c in hard)
    assert "".join(hard) == line


def test_split_markdown_sections():
    from megatron.plugins.webhooks.base import split_markdown_sections

    # Build a realistic digest: header, 🔴 必看 block, 🟡 推荐 block, —— day link
    digest = [
        "⚡ 推特安全流 · 2026-08-26",
        "入库 56 · 必看 3 · 推荐 2",
        "",
        "🔴 **必看**",
    ]
    for i in range(1, 4):
        digest.append(f"{i}. **漏洞标题{i}**")
        digest.append(f"   原因说明{i}")
        digest.append(f"   [原文 ↗](http://x/{i})")
        digest.append("")
    digest.append("🟡 **推荐**")
    digest.append("- 推荐A [原文 ↗](http://a)")
    digest.append("- 推荐B [原文 ↗](http://b)")
    digest.append("")
    digest.append("——")
    digest.append("[📖 查看今日详情 →](http://day)")
    md = "\n".join(digest)

    chunks = split_markdown_sections(md, 400)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c.encode("utf-8")) <= 400

    # Semantic integrity: after the first chunk, every chunk starts at a
    # semantic boundary (section marker, item line, or the "——" divider) —
    # never mid-item, mid-line. Short neighbours may share a chunk.
    import re as _re

    semantic_start = _re.compile(r"^(?:#{1,6} |[🔴🟡🟢🟠🟣🔵⚪]|——|\d+[.)]\s|[-•]\s)")
    for c in chunks[1:]:
        assert semantic_start.match(c.strip()), f"chunk must start at a boundary: {c[:40]!r}"

    # Nothing lost
    joined = "\n".join(chunks)
    for i in range(1, 4):
        assert f"**漏洞标题{i}**" in joined
    assert "推荐A" in joined and "查看今日详情" in joined


def test_wecom_send_splits_long_markdown(monkeypatch):
    from megatron.plugins.webhooks.wecom import MAX_BYTES

    sent = []

    class FakeResp:
        status_code = 200
        text = ""

    async def fake_post(self, url, json=None, headers=None):
        sent.append(json)
        return FakeResp()

    ch = channel_registry.create("wecom", webhook_url="http://wecom/hook")
    monkeypatch.setattr("httpx.AsyncClient.post", fake_post)

    long_md = "\n".join(f"{i}. **标题{i}**" + "内容" * 60 for i in range(1, 30))
    assert len(long_md.encode("utf-8")) > MAX_BYTES
    result = AnalysisResult(
        briefing="",
        items=[],
        raw={},
        run_id=1,
        module_name="test",
        report_markdown=long_md,
    )
    outcome = asyncio.run(ch.send(result))

    assert outcome["ok"] is True
    assert len(sent) > 1, "long markdown should split into multiple messages"
    for payload in sent:
        content = payload["markdown"]["content"]
        assert len(content.encode("utf-8")) <= MAX_BYTES + 200  # marker headroom
    # Nothing lost: concatenated content contains every item
    joined = "".join(p["markdown"]["content"] for p in sent)
    for i in range(1, 30):
        assert f"{i}. **标题{i}**" in joined


def test_dingtalk_render():
    ch = channel_registry.create("dingtalk", webhook_url="http://dt/hook")
    payload = ch.render(_make_result())
    assert payload["msgtype"] == "markdown"
    assert "Apache RCE" in payload["markdown"]["text"]


def test_dingtalk_sign_url():
    from megatron.plugins.webhooks.dingtalk import _sign_url

    url = _sign_url("http://dt/hook?access_token=tok", "SEC123")
    assert "timestamp=" in url
    assert "sign=" in url


def test_channel_endpoints():
    assert (
        channel_registry.create("telegram", bot_token="b", chat_id="c").endpoint()
        == "https://api.telegram.org/botb/sendMessage"
    )
    assert channel_registry.create("feishu", webhook_url="https://x").endpoint() == "https://x"
    assert channel_registry.create("wecom", webhook_url="https://y").endpoint() == "https://y"
    assert channel_registry.create("dingtalk", webhook_url="https://z").endpoint() == "https://z"


def test_feishu_error_message_uses_valid_feishu_payload(monkeypatch):
    ch = channel_registry.create("feishu", webhook_url="http://feishu/hook")
    result = AnalysisResult(
        briefing="", items=[], raw={}, run_id=7, module_name="test",
        parse_error="LLM parse failed",
    )
    payload = ch.render_error(result)
    assert payload["msg_type"] == "text"
    assert "msgtype" not in payload
    assert "#7" in payload["content"]["text"]
    assert "LLM parse failed" in payload["content"]["text"]

    captured = {}

    class FakeResp:
        status_code = 200
        text = '{"code":0,"msg":"success"}'

        def json(self):
            return {"code": 0, "msg": "success"}

    async def fake_post(self, url, json=None, headers=None):
        captured["payload"] = json
        return FakeResp()

    monkeypatch.setattr("httpx.AsyncClient.post", fake_post)
    outcome = asyncio.run(ch.send(result))
    assert outcome["ok"] is True
    assert captured["payload"]["msg_type"] == "text"
    assert "msgtype" not in captured["payload"]


def test_feishu_overlong_markdown_truncates_monotonically_at_item_boundary():
    from megatron.plugins.webhooks.feishu import _fit_markdown

    items = []
    for i in range(1, 8):
        items.append(
            f"{i}. **标题{i}**\n"
            f"   原因说明{i} " + "内容" * 12 + "\n"
            f"   [原文 ↗](http://x/{i})\n\n"
        )
    footer = "——\n[📖 查看今日详情 →](http://day/1)"
    md = "⚡ 测试流\n入库 7\n\n🔴 **必看**\n" + "".join(items) + footer
    out = _fit_markdown(md, 360)

    assert len(out) <= 360
    assert "另有 " in out and "条未展示" in out
    assert out.endswith(footer), "day footer is preserved exactly"
    # No partial item: every kept title has its own intact original link.
    kept_titles = [int(n) for n in __import__("re").findall(r"标题(\d+)\*\*", out)]
    kept_links = [int(n) for n in __import__("re").findall(r"http://x/(\d+)", out)]
    assert kept_titles, "should keep at least the first complete item"
    assert kept_titles == kept_links, "no title/link split across truncation"
    assert kept_titles == list(range(1, len(kept_titles) + 1)), "prefix only"


def test_feishu_overlong_markdown_does_not_stitch_later_short_items():
    from megatron.plugins.webhooks.feishu import _fit_markdown

    md = (
        "⚡ 测试流\n\n🔴 **必看**\n"
        "1. **超长条目**\n   " + "长" * 2000 + "\n   [原文 ↗](http://long/1)\n\n"
        "- 短条目 KEEP_LATE [原文 ↗](http://late/2)\n\n"
        "——\n[📖 查看今日详情 →](http://day/1)"
    )
    out = _fit_markdown(md, 400)

    assert len(out) <= 400
    assert "KEEP_LATE" not in out, "later short lines must not be stitched in"
    assert "http://long/1" not in out, "no partial/dangling original link"
    assert "http://late/2" not in out
    assert "另有 2 条未展示" in out
    assert out.endswith("——\n[📖 查看今日详情 →](http://day/1)")


def test_feishu_briefing_uses_raw_title_date_and_avoid_double_header():
    ch = channel_registry.create("feishu", webhook_url="http://feishu/hook")
    result = AnalysisResult(
        briefing="", items=[],
        raw={"title": "推特安全流", "date": "2026-07-12"},
        run_id=1, module_name="rss-website-briefing",
        report_markdown=(
            "⚡ 推特安全流 · 2026-07-12\n"
            "入库 12 · 必看 1 · 推荐 1\n"
            "共 2 条 · 展示 2 条\n\n"
            "🔴 **必看**\n1. **标题**\n   [原文 ↗](http://x/1)"
        ),
    )
    payload = ch.render(result)
    header = payload["card"]["header"]["title"]["content"]
    assert header == "⚡ 推特安全流 · 2026-07-12"
    assert "安全简报" not in header and "rss-website-briefing" not in header
    body = "".join(e["text"]["content"] for e in payload["card"]["elements"])
    assert "⚡ 推特安全流 · 2026-07-12" not in body, "body repeats the header"
    assert "🔴 **必看**" in body and "入库 12" in body


def test_feishu_briefing_header_fallbacks_when_raw_title_or_date_missing():
    ch = channel_registry.create("feishu", webhook_url="http://feishu/hook")
    cases = [
        ({"title": "GitHub 关注流"}, "⚡ GitHub 关注流"),
        ({"date": "2026-07-12"}, "⚡ 安全简报 · 2026-07-12"),
        ({}, "⚡ rss-website-briefing 安全简报"),
    ]
    for raw, expected in cases:
        result = AnalysisResult(
            briefing="", items=[], raw=raw, run_id=1,
            module_name="rss-website-briefing",
            report_markdown="⚡ 标题行\n\n正文内容",
        )
        payload = ch.render(result)
        assert payload["card"]["header"]["title"]["content"] == expected


def test_feishu_briefing_keeps_body_without_title_line_for_custom_template():
    ch = channel_registry.create("feishu", webhook_url="http://feishu/hook")
    result = AnalysisResult(
        briefing="", items=[],
        raw={"title": "推特安全流", "date": "2026-07-12"},
        run_id=1, module_name="rss-website-briefing",
        report_markdown="## 自定义标题\n\n正文内容",
    )
    payload = ch.render(result)
    body = "".join(e["text"]["content"] for e in payload["card"]["elements"])
    assert "## 自定义标题" in body and "正文内容" in body
