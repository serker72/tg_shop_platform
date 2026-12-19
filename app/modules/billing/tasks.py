"""Periodic task ``billing.invoice_poll`` (task-09 + fix-wave).

D7: local TTL (invoice expiration 1h + grace 24h = PENDING_TTL_HOURS 25) and a
streak of REJECTED_STREAK_LIMIT=5 permanent provider rejections fail a zombie
PENDING row; candidates are rotated with ORDER BY random() for tenant fairness.
D8: every payment is processed in its own try/except. D23: one shared
httpx.AsyncClient per pass + a debug log of the batch size. EXPIRED rows are
re-polled so a PaidLate settlement can still credit (D5, via confirm_paid).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

import httpx
import structlog
from sqlalchemy import func, or_, select

from app.modules.billing import topup as topup_module
from app.modules.billing.models import Payment, TenantPaymentSettings
from app.modules.billing.providers.base import ProviderRejectedError
from app.modules.billing.topup import (
    BINANCE_QUOTE_TTL_MINUTES,
    BinancePlatformService,
    BinanceTopupService,
    TopupService,
)
from app.modules.logging.audit import SqlAuditLogger
from app.shared_kernel.infrastructure.tenant_log_events import TenantLogPublisher

if TYPE_CHECKING:
    from faststream.rabbit import RabbitBroker
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.core.config import Settings

INVOICE_POLL_TASK: Final = "billing.invoice_poll"
POLL_BATCH_LIMIT: Final = 100
#: invoice expiration (60 min) + 24h grace; older PENDING rows fail locally.
PENDING_TTL_HOURS: Final = 25
#: consecutive ProviderRejectedError responses before a PENDING row fails.
REJECTED_STREAK_LIMIT: Final = 5
#: W4: EXPIRED rows are re-polled for PaidLate only within this window measured
#: from ``updated_at`` (the EXPIRED transition); older rows retire from polling.
EXPIRED_POLL_WINDOW_HOURS: Final = 25

_log = structlog.get_logger(__name__)


async def _note_rejected(
    session_factory: async_sessionmaker[AsyncSession], payment_id: Any
) -> None:
    async with session_factory() as session:
        payment = await session.scalar(select(Payment).where(Payment.id == payment_id))
        if payment is None or payment.status != "PENDING":
            return
        raw = dict(payment.raw_payload or {})
        streak = int(raw.get("rejected_streak", 0)) + 1
        raw["rejected_streak"] = streak
        payment.raw_payload = raw
        if streak >= REJECTED_STREAK_LIMIT:
            payment.status = "FAILED"
            _log.warning("invoice_poll_rejected_failed", payment_id=str(payment_id), streak=streak)
        await session.commit()


async def poll_pending_payments(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    outbox: Any,
    client: httpx.AsyncClient | None = None,
    tenant_log: TenantLogPublisher | None = None,
) -> int:
    """One pass over PENDING/EXPIRED payments of ALL providers; returns PAID confirms."""
    now = datetime.now(UTC)
    # task-01b: binance PENDING without a txid expires with the QUOTE TTL
    # (60 min), not the 25h invoice TTL; the row retires to EXPIRED locally.
    async with session_factory() as session:
        stale_quotes = (
            await session.scalars(
                select(Payment)
                .where(
                    Payment.provider == "binance",
                    Payment.status == "PENDING",
                    Payment.external_id.like("pending:%"),
                    Payment.created_at < now - timedelta(minutes=BINANCE_QUOTE_TTL_MINUTES),
                )
                .limit(POLL_BATCH_LIMIT)
            )
        ).all()
    for stale in stale_quotes:
        try:
            async with session_factory() as session:
                service = TopupService(
                    session, outbox=outbox, audit=SqlAuditLogger(), tenant_log=tenant_log
                )
                if await service.mark_final(stale.id, "EXPIRED"):
                    _log.warning(
                        "invoice_poll_quote_expired",
                        payment_id=str(stale.id),
                        provider="binance",
                    )
        except Exception:
            _log.exception("invoice_poll_payment_failed", payment_id=str(stale.id))
    # W1: zombie placeholders (crash between tx1 and tx2) never reach the
    # provider; fail them locally once the TTL passed.
    async with session_factory() as session:
        zombies = (
            await session.scalars(
                select(Payment)
                .where(
                    Payment.provider != "binance",
                    Payment.status == "PENDING",
                    Payment.external_id.like("pending:%"),
                    Payment.created_at < now - timedelta(hours=PENDING_TTL_HOURS),
                )
                .order_by(Payment.created_at.asc())
                .limit(POLL_BATCH_LIMIT)
            )
        ).all()
    for zombie in zombies:
        try:
            async with session_factory() as session:
                service = TopupService(
                    session, outbox=outbox, audit=SqlAuditLogger(), tenant_log=tenant_log
                )
                if await service.mark_final(zombie.id, "FAILED"):
                    _log.warning(
                        "invoice_poll_ttl_failed",
                        payment_id=str(zombie.id),
                        provider=str(zombie.provider),
                    )
        except Exception:
            _log.exception("invoice_poll_payment_failed", payment_id=str(zombie.id))
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(Payment, TenantPaymentSettings)
                .join(
                    TenantPaymentSettings,
                    (TenantPaymentSettings.tenant_id == Payment.tenant_id)
                    & (TenantPaymentSettings.provider == Payment.provider),
                )
                .where(
                    or_(
                        Payment.status == "PENDING",
                        # binance_late (approved): EXPIRED binance WITH a claimed
                        # txid re-polls in the same 25h window (pending:% rows
                        # are excluded below, so unclaimed quotes stay retired).
                        (Payment.status == "EXPIRED")
                        & (Payment.updated_at >= now - timedelta(hours=EXPIRED_POLL_WINDOW_HOURS)),
                    ),
                    ~Payment.external_id.like("pending:%"),
                )
                .order_by(func.random())
                .limit(POLL_BATCH_LIMIT)
            )
        ).all()
    _log.debug("invoice_poll_batch", candidates=len(rows))
    async with session_factory() as session:
        platform = await BinancePlatformService(session).get()
    owns_client = client is None
    poll_client = client or httpx.AsyncClient(timeout=httpx.Timeout(10.0))
    confirmed = 0
    try:
        for payment, settings in rows:
            try:
                if (
                    payment.provider != "binance"
                    and payment.status == "PENDING"
                    and payment.created_at < now - timedelta(hours=PENDING_TTL_HOURS)
                ):
                    async with session_factory() as session:
                        service = TopupService(
                            session, outbox=outbox, audit=SqlAuditLogger(), tenant_log=tenant_log
                        )
                        if await service.mark_final(payment.id, "FAILED"):
                            _log.warning(
                                "invoice_poll_ttl_failed",
                                payment_id=str(payment.id),
                                provider=str(payment.provider),
                            )
                    continue
                invoice = await topup_module.build_provider(
                    settings, client=poll_client, platform=platform
                ).get_invoice(payment.external_id)
                async with session_factory() as session:
                    service = TopupService(
                        session, outbox=outbox, audit=SqlAuditLogger(), tenant_log=tenant_log
                    )
                    if invoice.status == "PAID":
                        if payment.provider == "binance":
                            binance = BinanceTopupService(
                                session,
                                outbox=outbox,
                                audit=SqlAuditLogger(),
                                tenant_log=tenant_log,
                            )
                            if await binance.confirm_deposit(payment.id, record=invoice.raw):
                                confirmed += 1
                        elif await service.confirm_paid(payment.id, invoice=invoice):
                            confirmed += 1
                    elif payment.status == "PENDING":
                        if invoice.status in ("EXPIRED", "FAILED"):
                            await service.mark_final(payment.id, invoice.status, raw=invoice.raw)
                        else:
                            row = await session.get(Payment, payment.id)
                            if (
                                row is not None
                                and row.raw_payload
                                and "rejected_streak" in row.raw_payload
                            ):
                                raw = dict(row.raw_payload)
                                raw.pop("rejected_streak")
                                row.raw_payload = raw
                                await session.commit()
            except ProviderRejectedError as exc:
                _log.warning(
                    "invoice_poll_provider_rejected",
                    payment_id=str(payment.id),
                    provider=str(payment.provider),
                    error=str(exc),
                )
                try:
                    await _note_rejected(session_factory, payment.id)
                except Exception:
                    _log.exception(
                        "invoice_poll_note_rejected_failed",
                        payment_id=str(payment.id),
                        provider=str(payment.provider),
                    )
            except Exception:
                _log.exception(
                    "invoice_poll_payment_failed",
                    payment_id=str(payment.id),
                    provider=str(payment.provider),
                )
    finally:
        if owns_client:
            await poll_client.aclose()
    return confirmed


def register_billing_tasks(
    registry: Any,
    broker: RabbitBroker,
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    outbox: Any,
    tenant_log: TenantLogPublisher | None = None,
) -> Any:
    """Register ``billing.invoice_poll`` (Schedule.every) + competing-consumer subscriber."""
    from faststream import AckPolicy
    from faststream.rabbit import RabbitQueue

    from app.core.scheduler import Schedule, ScheduledTask, task_queue

    task = registry.register(
        ScheduledTask(
            name=INVOICE_POLL_TASK,
            schedule=Schedule.every(settings.billing.invoice_poll_seconds),
            queue=task_queue(INVOICE_POLL_TASK),
            catch_up=False,
        )
    )

    async def handle_invoice_poll(body: dict[str, Any]) -> None:
        try:
            confirmed = await poll_pending_payments(
                session_factory, outbox=outbox, tenant_log=tenant_log
            )
        except Exception:
            # REJECT_ON_ERROR: no redelivery loop; the next slot repeats the
            # idempotent poll (confirm_paid is guarded by the status transition).
            _log.exception(
                "scheduled_task_failed",
                task=INVOICE_POLL_TASK,
                scheduled_at=body.get("scheduled_at"),
            )
            raise
        _log.info(
            "scheduled_task_done",
            task=INVOICE_POLL_TASK,
            scheduled_at=body.get("scheduled_at"),
            confirmed=confirmed,
        )

    broker.subscriber(RabbitQueue(task.queue, durable=True), ack_policy=AckPolicy.REJECT_ON_ERROR)(
        handle_invoice_poll
    )
    return task
