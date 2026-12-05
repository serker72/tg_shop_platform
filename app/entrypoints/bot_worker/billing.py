"""``billing.events`` consumer (task-09): durable shared queue + DLQ.

Registered BEFORE ``broker.start()`` and NOT gated by bot_runtime (same rule as
mailings). In milestone III the event is a notification hook: the consumer
validates the payload and logs; downstream reactions arrive in later tasks.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Final, cast
from uuid import UUID

import structlog
from faststream import AckPolicy
from faststream.exceptions import RejectMessage
from faststream.rabbit import RabbitBroker, RabbitMessage, RabbitQueue
from faststream.rabbit.schemas import RabbitQueue as _Queue  # noqa: F401  (typing clarity)
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.billing.models import Payment
from app.modules.billing.publisher import BILLING_EVENTS_QUEUE

BILLING_DLQ: Final = "billing.events.dlq"
BILLING_QUEUE_ARGUMENTS: Final[dict[str, Any]] = {
    "x-dead-letter-exchange": "",
    "x-dead-letter-routing-key": BILLING_DLQ,
}
ATTEMPT_HEADER: Final = "x-billing-attempt"
TRANSIENT_MAX_ATTEMPTS: Final = 3

_log = structlog.get_logger(__name__)


async def declare_billing_topology(broker: RabbitBroker) -> None:
    """Declare the DLQ before ``broker.start()`` (pattern of bot.mailings.dlq)."""
    await broker.declare_queue(RabbitQueue(BILLING_DLQ, durable=True))


def register_billing_consumer(
    broker: RabbitBroker,
    *,
    session_factory: async_sessionmaker[AsyncSession],
) -> Callable[[dict[str, Any], RabbitMessage], Awaitable[None]]:
    """Explicit ``handle(body, message)`` signature (FastStream 0.7.8 DI rule).

    Invalid payload -> RejectMessage(requeue=False) -> DLQ. Transient DB errors
    republish with an incremented attempt header (cap 3), then reject to the DLQ.
    """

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
            await broker.publish(body, queue=BILLING_EVENTS_QUEUE, headers=headers)
            return
        _log.info(
            "billing_event_received",
            payment_id=str(payment_id),
            known=payment is not None,
            traceparent=message.headers.get("traceparent"),
        )

    broker.subscriber(
        RabbitQueue(
            BILLING_EVENTS_QUEUE, durable=True, arguments=cast("Any", BILLING_QUEUE_ARGUMENTS)
        ),
        ack_policy=AckPolicy.REJECT_ON_ERROR,
    )(handle)
    return handle
