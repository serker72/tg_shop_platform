"""RabbitMQ publisher of userbot mailing commands (shared transactional outbox).

The queue MUST stay in ``RELAY_QUEUES`` of the production relay
(task-13b lesson: an unlisted queue is never relayed).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final
from uuid import UUID

from faststream_outbox import OutboxBroker
from opentelemetry.propagate import inject
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared_kernel.infrastructure.outbox import append_outbox

#: Durable shared queue (competing consumers), NOT a fanout: one command - one worker.
USERBOT_QUEUE: Final = "userbot.mailings"
USERBOT_COMMAND_TYPE: Final = "RUN_USERBOT_MAILING"


class UserbotPublisher:
    def __init__(self, broker: Any) -> None:
        self._broker = broker
        self.supports_transactional = isinstance(broker, OutboxBroker)

    async def publish_transactional(
        self,
        mailing_id: UUID,
        session_id: UUID,
        tenant_id: UUID,
        scheduled_at: datetime,
        session: AsyncSession,
    ) -> Any:
        """Append in the caller's open transaction (QUEUED + next_run_at + outbox
        are one atomic unit). The idempotency key includes the scheduled time:
        every delivery cycle is a distinct command, a retried enqueue of the same
        cycle never appends twice (``timer_conflict="ignore"``)."""
        headers = {"content-type": "application/json", "x-command-type": USERBOT_COMMAND_TYPE}
        inject(headers)
        return await append_outbox(
            self._broker,
            session,
            payload={
                "mailing_id": str(mailing_id),
                "session_id": str(session_id),
                "tenant_id": str(tenant_id),
            },
            headers=headers,
            idempotency_key=f"{mailing_id}:{scheduled_at.isoformat()}",
            queue=USERBOT_QUEUE,
        )


__all__ = ["USERBOT_COMMAND_TYPE", "USERBOT_QUEUE", "UserbotPublisher"]
