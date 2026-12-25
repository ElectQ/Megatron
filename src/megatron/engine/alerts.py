"""Proactive alerts for critical failures, sent to one configured channel.

Alerts are best-effort and isolated from formal delivery: they never write a
DeliveryLog, never recurse into themselves, and never raise into the caller.
Message bodies and alert logs are redacted so channel tokens/URLs stay out.
"""

from __future__ import annotations

import contextvars
import re
from datetime import datetime, timezone

from sqlalchemy import select

from ..core.db import async_session_factory
from ..core.engine_models import (
    PREVIEW_TRIGGERS,
    AnalysisRun,
    SystemSetting,
    WebhookChannel,
)
from ..core.logging import get_logger
from ..core.security import decrypt_config, is_sensitive_key
from ..plugins.webhooks.base import AnalysisResult, channel_registry

logger = get_logger(__name__)

_in_alert = contextvars.ContextVar("megatron_alert_in_progress", default=False)

_QUERY_SECRET_RE = re.compile(
    r"(?i)((?:access_token|token|secret|sign|key|api_key|apikey|password|appsecret|bot_token)=)"
    r"([^&\s\"')]+)"
)
_BOT_PATH_RE = re.compile(r"(?i)(/bot)[^/\s\"')]+")
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]+")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}\b")


def redact_secrets(text: str, extra_secrets: list[str] | None = None) -> str:
    """Mask secret values and common credential patterns in a message."""
    out = str(text or "")
    for secret in extra_secrets or []:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***")
    out = _QUERY_SECRET_RE.sub(r"\1***", out)
    out = _BOT_PATH_RE.sub(r"\1***", out)
    out = _BEARER_RE.sub(r"\1***", out)
    out = _SK_RE.sub("sk-***", out)
    return out


def secret_values(config: dict | None) -> list[str]:
    """Plaintext sensitive values from a channel config, for redaction."""
    try:
        cfg = decrypt_config(config or {})
    except Exception:
        cfg = config or {}
    values: list[str] = []
    for key, value in (cfg or {}).items():
        if is_sensitive_key(key) and isinstance(value, str) and value:
            values.append(value)
    return values


async def _is_preview_run(run_id: int) -> bool:
    if not run_id:
        return False
    try:
        async with async_session_factory() as session:
            run = await session.get(AnalysisRun, run_id)
    except Exception:
        return False
    if run is None:
        return False
    return run.triggered_by in PREVIEW_TRIGGERS or bool(
        isinstance(run.result, dict) and run.result.get("preview")
    )


def _render_markdown(subject: str, lines: list[tuple[str, str]], secrets: list[str]) -> str:
    out = [f"⚡ {redact_secrets(subject, secrets)}", ""]
    for label, value in lines:
        val = redact_secrets(str(value), secrets).replace("\n", " ")[:500]
        out.append(f"- **{label}**: {val}")
    out.append("")
    out.append(f"时间: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}")
    return "\n".join(out)


async def _dispatch(
    kind: str,
    subject: str,
    lines: list[tuple[str, str]],
    *,
    run_id: int = 0,
    extra_secrets: list[str] | None = None,
) -> dict:
    """Send one alert to the configured channel. Never raises."""
    if _in_alert.get():
        logger.warning("alert.recursion_blocked", alert_kind=kind, subject=subject)
        return {"ok": False, "skipped": "recursion_blocked"}

    token = _in_alert.set(True)
    secrets: list[str] = list(extra_secrets or [])
    try:
        async with async_session_factory() as session:
            row = (await session.execute(select(SystemSetting))).scalars().first()
            if row is None or not row.alert_enabled:
                return {"ok": False, "skipped": "disabled"}
            channel_id = row.alert_channel_id
            if not channel_id:
                logger.warning(
                    "alert.misconfigured",
                    alert_kind=kind,
                    subject=subject,
                    reason="no alert channel selected",
                )
                return {"ok": False, "skipped": "no_channel"}
            channel = await session.get(WebhookChannel, int(channel_id))
            if channel is None:
                logger.warning(
                    "alert.channel_missing",
                    alert_kind=kind,
                    subject=subject,
                    channel_id=int(channel_id),
                )
                return {"ok": False, "skipped": "channel_missing"}
            if not channel.enabled:
                logger.warning(
                    "alert.channel_disabled",
                    alert_kind=kind,
                    subject=subject,
                    channel_id=channel.id,
                    channel=channel.name,
                )
                return {"ok": False, "skipped": "channel_disabled"}

            secrets.extend(secret_values(channel.config or {}))
            if channel.kind not in channel_registry:
                logger.warning(
                    "alert.unknown_kind",
                    alert_kind=kind,
                    subject=subject,
                    channel_id=channel.id,
                    kind=channel.kind,
                )
                return {"ok": False, "skipped": "unknown_kind"}

            try:
                config = decrypt_config(channel.config or {})
            except Exception as e:
                logger.error(
                    "alert.config_error",
                    alert_kind=kind,
                    subject=subject,
                    channel_id=channel.id,
                    error=redact_secrets(str(e), secrets)[:300],
                )
                return {"ok": False, "skipped": "config_error"}

            try:
                plugin = channel_registry.create(channel.kind, **config)
                result = AnalysisResult(
                    briefing=subject,
                    items=[],
                    raw={"alert": kind},
                    run_id=run_id,
                    module_name="Megatron 告警",
                    report_markdown=_render_markdown(subject, lines, secrets),
                )
                outcome = await plugin.send(result)
            except Exception as e:
                outcome = {"ok": False, "status_code": 0, "error": str(e)}

            if not outcome.get("ok"):
                error = redact_secrets(str(outcome.get("error", "") or ""), secrets)[:300]
                logger.error(
                    "alert.send_failed",
                    alert_kind=kind,
                    subject=subject,
                    channel_id=channel.id,
                    channel=channel.name,
                    kind=channel.kind,
                    status_code=outcome.get("status_code", 0),
                    error=error,
                )
                return {"ok": False, "error": error}
            logger.info(
                "alert.sent",
                alert_kind=kind,
                subject=subject,
                channel_id=channel.id,
                channel=channel.name,
                kind=channel.kind,
            )
            return {"ok": True, "status_code": outcome.get("status_code", 0)}
    except Exception as e:
        logger.error(
            "alert.dispatch_error",
            alert_kind=kind,
            subject=subject,
            error=redact_secrets(str(e), secrets)[:300],
        )
        return {"ok": False, "error": "dispatch_error"}
    finally:
        _in_alert.reset(token)


async def notify_run_failure(
    *,
    module_id: int,
    module_name: str,
    run_id: int,
    error: str,
    triggered_by: str = "",
    context: str = "",
) -> dict:
    if await _is_preview_run(run_id):
        return {"ok": False, "skipped": "preview"}
    kind_label = "运行失败" + (f" ({context})" if context else "")
    lines = [
        ("类型", kind_label),
        ("任务", f"{module_name} (#{module_id})"),
        ("运行", f"#{run_id}"),
    ]
    if triggered_by:
        lines.append(("触发方式", triggered_by))
    lines.append(("错误", error or "(no error detail)"))
    return await _dispatch(
        "run_failed",
        "Megatron 运行失败告警",
        lines,
        run_id=run_id,
    )


async def notify_delivery_failure(
    *,
    run_id: int,
    module_name: str,
    channel_id: int,
    channel_name: str,
    channel_kind: str,
    status: str,
    error: str,
    triggered_by: str = "auto",
    extra_secrets: list[str] | None = None,
) -> dict:
    if await _is_preview_run(run_id):
        return {"ok": False, "skipped": "preview"}
    labels = {
        "failed": "渠道投递失败",
        "partial": "渠道投递部分失败",
        "unknown": "渠道投递状态未知",
    }
    lines = [
        ("类型", labels.get(status, f"渠道投递异常 ({status})")),
        ("任务", module_name or "(unknown module)"),
        ("运行", f"#{run_id}"),
        ("渠道", f"{channel_name} (#{channel_id}, {channel_kind or 'unknown'})"),
        ("状态", status),
        ("触发方式", triggered_by or "auto"),
        ("错误", error or "(no error detail)"),
    ]
    subject = (
        "Megatron 渠道投递状态未知告警"
        if status == "unknown"
        else "Megatron 渠道投递失败告警"
    )
    return await _dispatch(
        "delivery_failed",
        subject,
        lines,
        run_id=run_id,
        extra_secrets=extra_secrets,
    )


async def notify_acquire_exhausted(
    *,
    module_id: int,
    module_name: str,
    source_id: str,
    attempts: int,
    interval_minutes: int,
    run_id: int = 0,
    message: str = "",
) -> dict:
    lines = [
        ("类型", "定时采集重试耗尽"),
        ("任务", f"{module_name} (#{module_id})"),
        ("数据源", source_id or "(unknown source)"),
        ("拉取尝试", f"{attempts} 次，每 {interval_minutes} 分钟一次"),
    ]
    if run_id:
        lines.append(("失败运行", f"#{run_id}"))
    lines.append(("说明", message or "当天数据未到达，已取消当天分析。"))
    return await _dispatch(
        "acquire_exhausted",
        "Megatron 定时采集失败告警",
        lines,
        run_id=run_id,
    )


__all__ = [
    "redact_secrets",
    "secret_values",
    "notify_run_failure",
    "notify_delivery_failure",
    "notify_acquire_exhausted",
]
