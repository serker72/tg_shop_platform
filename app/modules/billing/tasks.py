"""Periodic task ``billing.invoice_poll`` (task-09): poll PENDING BTCPay invoices."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import structlog
from sqlalchemy import select

from app.modules.billing import topup as topup_module
from app.modules.billing.models import Payment, TenantPaymentSettings
from app.modules.billing.providers.base import ProviderError
from app.modules.billing.topup import TopupService
from app.modules.logging.audit import SqlAuditLogger

if TYPE_CHECKING:
    from faststream.rabbit import RabbitBroker
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.core.config import Settings

INVOICE_POLL_TASK: Final = "billing.invoice_poll"
POLL_BATCH_LIMIT: Final = 100

_log = structlog.get_logger(__name__)


async def poll_pending_payments(
    session_factory: async_sessionmaker[AsyncSession], *, outbox: Any
) -> int:
    """One pass over PENDING btcpay payments; returns the number of PAID confirms.

    Transient provider errors are logged and skipped (the next slot retries);
    a failure on one payment never blocks the others.
    """
    confirmed = 0
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(Payment, TenantPaymentSettings)
                .join(
                    TenantPaymentSettings,
                    (TenantPaymentSettings.tenant_id == Payment.tenant_id)
                    & (TenantPaymentSettings.provider == Payment.provider),
                )
                .where(Payment.status == "PENDING", Payment.provider == "btcpay")
                .order_by(Payment.created_at.asc())
                .limit(POLL_BATCH_LIMIT)
            )
        ).all()
    for payment, settings in rows:
        if payment.external_id is None:
            continue
        try:
            status = await topup_module.build_provider(settings).get_status(payment.external_id)
        except ProviderError as exc:
            _log.warning(
                "invoice_poll_provider_error",
                payment_id=str(payment.id),
                error_type=type(exc).__name__,
            )
            continue
        if status == "PENDING":
            continue
        async with session_factory() as session:
            service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
            if status == "PAID":
                if await service.confirm_paid(payment.id):
                    confirmed += 1
            else:
                await service.mark_final(payment.id, status)
    return confirmed


def register_billing_tasks(
    registry: Any,
    broker: RabbitBroker,
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    outbox: Any,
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
            confirmed = await poll_pending_payments(session_factory, outbox=outbox)
        except Exception:
            # REJECT_ON_ERROR: no redelivery loop; the next slot repeats the
            # idempotent poll (confirm_paid is guarded by the PENDING transition).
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
