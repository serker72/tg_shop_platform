"""RabbitMQ publisher of billing events (shared transactional outbox, task-09)."""

from __future__ import annotations

from typing import Any, Final
from uuid import UUID

from faststream_outbox import OutboxBroker
from opentelemetry.propagate import inject
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared_kernel.infrastructure.outbox import append_outbox

#: Durable shared queue (competing consumers); relayed by RELAY_QUEUES.
BILLING_EVENTS_QUEUE: Final = "billing.events"
BILLING_EVENT_TYPE: Final = "PAYMENT_PAID"


class BillingEventsPublisher:
    def __init__(self, broker: Any) -> None:
        self._broker = broker
        self.supports_transactional = isinstance(broker, OutboxBroker)

    async def publish_transactional(self, payment_id: UUID, session: AsyncSession) -> Any:
        """Append in the caller's PAID transaction; ``idempotency_key = payment_id``
        makes a repeated confirmation a no-op (``timer_conflict="ignore"``)."""
        headers = {"content-type": "application/json", "x-event-type": BILLING_EVENT_TYPE}
        inject(headers)
        return await append_outbox(
            self._broker,
            session,
            payload={"payment_id": str(payment_id)},
            headers=headers,
            idempotency_key=str(payment_id),
            queue=BILLING_EVENTS_QUEUE,
        )
