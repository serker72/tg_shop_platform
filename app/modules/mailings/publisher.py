"""RabbitMQ publisher for mailing launch commands (shared transactional outbox)."""

from __future__ import annotations

from typing import Any, Final
from uuid import UUID

from faststream_outbox import OutboxBroker
from opentelemetry.propagate import inject
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared_kernel.infrastructure.outbox import append_outbox

#: Durable shared queue (competing consumers), NOT a fanout: one command - one worker.
MAILING_QUEUE: Final = "bot.mailings"
MAILING_COMMAND_TYPE: Final = "RUN_MAILING"


class MailingPublisher:
    def __init__(self, broker: Any) -> None:
        self._broker = broker
        self.supports_transactional = isinstance(broker, OutboxBroker)

    async def publish_transactional(self, mailing_id: UUID, session: AsyncSession) -> Any:
        """Append to the shared outbox in the caller's open transaction.

        ``idempotency_key = mailing_id``: relaunching the same mailing never appends a
        second command (``timer_conflict="ignore"`` in :func:`append_outbox`).
        """
        headers = {"content-type": "application/json", "x-command-type": MAILING_COMMAND_TYPE}
        inject(headers)
        return await append_outbox(
            self._broker,
            session,
            payload={"mailing_id": str(mailing_id)},
            headers=headers,
            idempotency_key=str(mailing_id),
            queue=MAILING_QUEUE,
        )


__all__ = ["MAILING_COMMAND_TYPE", "MAILING_QUEUE", "MailingPublisher"]
