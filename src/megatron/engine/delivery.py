from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.engine_models import (
    PREVIEW_TRIGGERS,
    AnalysisModule,
    AnalysisRun,
    DeliveryLog,
    ModuleChannel,
    WebhookChannel,
)
from ..core.logging import get_logger
from ..core.security import decrypt_config
from ..plugins.webhooks.base import AnalysisResult, channel_registry

logger = get_logger(__name__)


UNKNOWN_AFTER_RESTART = (
    "delivery interrupted by restart; outcome unknown — verify whether the message "
    "arrived before resending"
)


async def recover_unfinished_deliveries(session: AsyncSession) -> int:
    """Mark ``sending`` rows left by a crash/restart as ``unknown``.

    A row is committed as ``sending`` before the network call, so ``unknown``
    honestly means "we cannot know whether the message left this process".
    """
    rows = (
        await session.execute(select(DeliveryLog).where(DeliveryLog.status == "sending"))
    ).scalars().all()
    run_ids = {log.run_id for log in rows}
    runs = {}
    if run_ids:
        runs = {
            run.id: run
            for run in (
                await session.execute(select(AnalysisRun).where(AnalysisRun.id.in_(run_ids)))
            )
            .scalars()
            .all()
        }
    module_ids = {run.module_id for run in runs.values()}
    names = {}
    if module_ids:
        names = {
            m.id: m.name
            for m in (
                await session.execute(
                    select(AnalysisModule).where(AnalysisModule.id.in_(module_ids))
                )
            )
            .scalars()
            .all()
        }
    channel_ids = {log.channel_id for log in rows}
    channels = {}
    if channel_ids:
        channels = {
            ch.id: ch
            for ch in (
                await session.execute(
                    select(WebhookChannel).where(WebhookChannel.id.in_(channel_ids))
                )
            )
            .scalars()
            .all()
        }

    result = await session.execute(
        update(DeliveryLog)
        .where(DeliveryLog.status == "sending")
        .values(status="unknown", error=UNKNOWN_AFTER_RESTART)
    )
    await session.commit()

    for log in rows:
        run = runs.get(log.run_id)
        if run is not None and (
            run.triggered_by in PREVIEW_TRIGGERS
            or (isinstance(run.result, dict) and run.result.get("preview"))
        ):
            continue
        ch = channels.get(log.channel_id)
        module_name = names.get(run.module_id) if run is not None else ""
        if not module_name and run is not None:
            module_name = (run.module_snapshot or {}).get("name", "")
        await _alert_failed_delivery(
            ch,
            None,
            log.run_id,
            "unknown",
            UNKNOWN_AFTER_RESTART,
            log.triggered_by or "auto",
            channel_id=log.channel_id,
            channel_name=log.channel_name,
            module_name=module_name or f"#{run.module_id if run else '?'}",
        )
    return result.rowcount or 0


async def _alert_failed_delivery(
    ch: WebhookChannel | None,
    result: AnalysisResult | None,
    run_id: int,
    status: str,
    error: str,
    triggered_by: str,
    *,
    channel_id: int | None = None,
    channel_name: str = "",
    module_name: str = "",
) -> None:
    """Notify the alert channel about a failed/partial/unknown delivery."""
    from .alerts import notify_delivery_failure, secret_values

    try:
        await notify_delivery_failure(
            run_id=run_id,
            module_name=module_name or (result.module_name if result else ""),
            channel_id=ch.id if ch is not None else int(channel_id or 0),
            channel_name=ch.name if ch is not None else channel_name,
            channel_kind=ch.kind if ch is not None else "",
            status=status,
            error=error,
            triggered_by=triggered_by,
            extra_secrets=secret_values(ch.config or {}) if ch is not None else [],
        )
    except Exception:
        logger.error("delivery.alert_failed", run_id=run_id)


class DeliveryService:
    """Deliver an analysis result to the channels configured on a module.

    Fully config-driven: reads module.webhook_channel_ids, instantiates each
    channel from its (decrypted) DB config, sends, and logs the outcome.
    The service has zero platform-specific logic — that lives in the channel
    plugins.
    """

    def __init__(self, session: AsyncSession):
        self.session = session

    async def deliver(
        self,
        module,
        run,
        result: AnalysisResult,
        only_kinds: tuple[str, ...] | None = None,
    ) -> list[dict]:
        channel_ids = await self._channel_ids(module)
        if not channel_ids:
            logger.info("delivery.skip", reason="no channels on module", module=module.name)
            return []

        stmt = select(WebhookChannel).where(WebhookChannel.id.in_(channel_ids))
        rows = (await self.session.execute(stmt)).scalars().all()
        if only_kinds:
            rows = [ch for ch in rows if ch.kind in only_kinds]

        outcomes: list[dict] = []
        for ch in rows:
            if not ch.enabled:
                continue
            outcome = await self._send_logged(ch, result, run.id, "auto")
            outcomes.append(
                {"channel": ch.name, "channel_id": ch.id, "kind": ch.kind, **outcome}
            )

        logger.info(
            "delivery.done",
            run_id=run.id,
            channels=len(outcomes),
            ok=sum(1 for o in outcomes if o["ok"]),
            partial=sum(1 for o in outcomes if o.get("partial")),
        )
        return outcomes

    async def resend(
        self,
        run,
        result: AnalysisResult,
        channel_ids: list[int],
    ) -> list[dict]:
        """Re-send an existing run's result to selected channels.

        No analysis is re-run and the original run result is never modified;
        every channel attempt gets its own DeliveryLog row.
        """
        rows = {
            ch.id: ch
            for ch in (
                await self.session.execute(
                    select(WebhookChannel).where(WebhookChannel.id.in_(channel_ids))
                )
            )
            .scalars()
            .all()
        }
        outcomes: list[dict] = []
        for cid in channel_ids:
            ch = rows.get(cid)
            if ch is None:
                outcomes.append({"channel_id": cid, "channel": f"#{cid}", "ok": False, "error": "Channel not found"})
                continue
            outcome = await self._send_logged(ch, result, run.id, "resend")
            outcomes.append(
                {"channel": ch.name, "channel_id": ch.id, "kind": ch.kind, **outcome}
            )
        logger.info(
            "delivery.resend",
            run_id=run.id,
            channels=len(outcomes),
            ok=sum(1 for o in outcomes if o["ok"]),
            partial=sum(1 for o in outcomes if o.get("partial")),
        )
        return outcomes

    async def _send_logged(
        self,
        ch: WebhookChannel,
        result: AnalysisResult,
        run_id: int,
        triggered_by: str,
    ) -> dict:
        """Persist ``sending`` first, send, then persist the outcome.

        Two separate commits make an interrupted attempt visible as an
        unfinished row instead of disappearing.
        """
        log = DeliveryLog(
            run_id=run_id,
            channel_id=ch.id,
            channel_name=ch.name,
            status="sending",
            error="",
            triggered_by=triggered_by,
        )
        self.session.add(log)
        await self.session.commit()
        await self.session.refresh(log)
        try:
            outcome = await self._send_one(ch, result, run_id)
        except BaseException:
            log.status = "unknown"
            log.error = "delivery interrupted mid-send; outcome unknown — verify before resending"
            await self.session.commit()
            try:
                await _alert_failed_delivery(
                    ch, result, run_id, "unknown", log.error, triggered_by
                )
            except BaseException:
                pass
            raise
        self._finish(log, outcome)
        await self.session.commit()
        if log.status in ("failed", "partial", "unknown"):
            await _alert_failed_delivery(
                ch, result, run_id, log.status, log.error, triggered_by
            )
        return outcome

    @staticmethod
    def _finish(log: DeliveryLog, outcome: dict) -> None:
        error = outcome.get("error", "") or ""
        if outcome.get("ok"):
            status = "sent"
        elif outcome.get("partial"):
            status = "partial"
            if not error:
                error = "部分消息发送成功，部分失败；重发可能造成重复。"
        else:
            status = "failed"
        log.status = status
        log.error = error

    async def _channel_ids(self, module) -> list[int]:
        rows = (
            (
                await self.session.execute(
                    select(ModuleChannel.channel_id)
                    .where(ModuleChannel.module_id == module.id)
                    .order_by(ModuleChannel.position, ModuleChannel.channel_id)
                )
            )
            .scalars()
            .all()
        )
        if rows:
            return [int(r) for r in rows]
        return [int(r) for r in (module.webhook_channel_ids or [])]

    async def _send_one(self, ch: WebhookChannel, result: AnalysisResult, run_id: int) -> dict:
        if ch.kind not in channel_registry:
            return {"ok": False, "error": f"Unknown channel kind '{ch.kind}'"}
        # Build + send inside one guard so a single bad channel (unparseable
        # config, network error) is logged as a failed delivery rather than
        # bubbling up and rolling back the whole batch of DeliveryLog rows.
        try:
            channel = channel_registry.create(ch.kind, **decrypt_config(ch.config or {}))
            return await channel.send(result)
        except Exception as e:
            logger.error("delivery.send_failed", channel=ch.name, kind=ch.kind, error=str(e))
            return {"ok": False, "error": str(e)[:500]}


__all__ = ["DeliveryService", "recover_unfinished_deliveries"]
