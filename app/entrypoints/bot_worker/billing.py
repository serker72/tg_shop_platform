"""``billing.events`` consumer (task-09 + fix-wave D4/D18).

Durable shared queue + DLQ, registered BEFORE ``broker.start()`` and NOT gated
by bot_runtime. On a PAID payment the consumer notifies the customer through
the shop's client bot («Баланс пополнен на X, текущий баланс Y»); a delivery
failure is logged and never requeues - the credit itself is already idempotent.
Transient DB errors republish with an incremented attempt header (cap 3) and
``persist=True`` (durable republish, pattern of the scheduler/outbox).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Final, cast
from uuid import UUID

import structlog
from aiogram import Bot
from faststream import AckPolicy
from faststream.exceptions import RejectMessage
from faststream.rabbit import RabbitBroker, RabbitMessage, RabbitQueue
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.i18n import gettext as _
from app.modules.billing.models import Balance, Payment
from app.modules.billing.publisher import BILLING_EVENTS_QUEUE
from app.modules.bot_manager.models import Bot as ShopBot
from app.modules.bot_manager.models import Customer
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.shared_kernel.infrastructure.telegram_session import build_bot_session

BILLING_DLQ: Final = "billing.events.dlq"
BILLING_QUEUE_ARGUMENTS: Final[dict[str, Any]] = {
    "x-dead-letter-exchange": "",
    "x-dead-letter-routing-key": BILLING_DLQ,
}
ATTEMPT_HEADER: Final = "x-billing-attempt"
TRANSIENT_MAX_ATTEMPTS: Final = 3

_log = structlog.get_logger(__name__)

BotFactory = Callable[[str, str | None], Any]


def _default_bot_factory(token: str, proxy_url: str | None) -> Bot:
    return Bot(token, session=build_bot_session(proxy_url))


async def declare_billing_topology(broker: RabbitBroker) -> None:
    """Declare the DLQ before ``broker.start()`` (pattern of bot.mailings.dlq)."""
    await broker.declare_queue(RabbitQueue(BILLING_DLQ, durable=True))


async def _notify_customer(
    session_factory: async_sessionmaker[AsyncSession],
    payment: Payment,
    bot_factory: BotFactory,
    settings: Any = None,
) -> None:
    async with session_factory() as session:
        customer = await session.scalar(select(Customer).where(Customer.id == payment.customer_id))
        balance = await session.scalar(
            select(Balance.amount).where(
                Balance.tenant_id == payment.tenant_id,
                Balance.customer_id == payment.customer_id,
            )
        )
        bot_row = await session.scalar(
            select(ShopBot)
            .where(
                ShopBot.tenant_id == payment.tenant_id,
                ShopBot.is_active.is_(True),
                ShopBot.is_deleted.is_(False),
            )
            .order_by(ShopBot.created_at.asc())
            .limit(1)
        )
        # W3: honour the shop bot's proxy (pattern of mailings.process_mailing).
        proxy_url: str | None = None
        if (
            bot_row is not None
            and settings is not None
            and settings.proxy.tenants_use_proxy
            and bot_row.proxy_id is not None
        ):
            proxy = await ProxyRepository(session).get(bot_row.proxy_id)
            proxy_url = proxy.url if proxy is not None else None
    if customer is None or bot_row is None:
        _log.info("billing_notify_skipped", payment_id=str(payment.id))
        return
    text = _(
        "Баланс пополнен на {amount} {currency}. Текущий баланс: {balance} {currency}."
    ).format(
        amount=payment.amount,
        currency=payment.currency,
        balance=balance if balance is not None else payment.amount,
    )
    bot = bot_factory(bot_row.encrypted_token, proxy_url)
    try:
        await bot.send_message(customer.telegram_user_id, text)
    finally:
        session_obj = getattr(bot, "session", None)
        if session_obj is not None:
            await session_obj.close()


def register_billing_consumer(
    broker: RabbitBroker,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    bot_factory: BotFactory | None = None,
    settings: Any = None,
) -> Callable[[dict[str, Any], RabbitMessage], Awaitable[None]]:
    """Explicit ``handle(body, message)`` signature (FastStream 0.7.8 DI rule).

    Invalid payload -> RejectMessage(requeue=False) -> DLQ. Transient DB errors
    republish (persist=True) with an incremented attempt header (cap 3), then
    reject to the DLQ. Notification delivery errors are logged only (D4).
    """
    factory = bot_factory or _default_bot_factory

    async def handle(body: dict[str, Any], message: RabbitMessage) -> None:
        try:
            payment_id = UUID(str(body["payment_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise RejectMessage(requeue=False) from exc
        try:
            attempts = int(message.headers.get(ATTEMPT_HEADER, "0"))
        except (TypeError, ValueError):
            attempts = 0
        try:
            async with session_factory() as session:
                payment = await session.scalar(select(Payment).where(Payment.id == payment_id))
        except SQLAlchemyError as exc:
            if attempts + 1 >= TRANSIENT_MAX_ATTEMPTS:
                _log.error(
                    "billing_event_transient_exhausted",
                    payment_id=str(payment_id),
                    attempts=attempts + 1,
                )
                raise RejectMessage(requeue=False) from exc
            headers = {**message.headers, ATTEMPT_HEADER: str(attempts + 1)}
            await broker.publish(body, queue=BILLING_EVENTS_QUEUE, headers=headers, persist=True)
            return
        _log.info(
            "billing_event_received",
            payment_id=str(payment_id),
            known=payment is not None,
            traceparent=message.headers.get("traceparent"),
        )
        if payment is not None and payment.status == "PAID":
            try:
                await _notify_customer(session_factory, payment, factory, settings)
            except Exception:  # noqa: BLE001 - D4: delivery must not requeue the event
                _log.warning("billing_notify_failed", payment_id=str(payment_id))

    broker.subscriber(
        RabbitQueue(
            BILLING_EVENTS_QUEUE, durable=True, arguments=cast("Any", BILLING_QUEUE_ARGUMENTS)
        ),
        ack_policy=AckPolicy.REJECT_ON_ERROR,
    )(handle)
    return handle
