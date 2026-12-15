"""``tenant.logs`` topology (milestone III, tenant-log-streams W1): durable queue + DLQ.

Declared BEFORE ``broker.start()`` next to the billing one and NOT gated by bot_runtime. The
consumer itself arrives with W3 (per-chat Lua limiter, RetryAfter wait, permanent-error
auto-disable of the channel); the relay already fetches the queue (``RELAY_QUEUES``).
"""

from __future__ import annotations

from typing import Any, Final, cast

from faststream.rabbit import RabbitBroker, RabbitQueue

from app.shared_kernel.infrastructure.tenant_log_events import (
    TENANT_LOG_DLQ_QUEUE,
    TENANT_LOG_QUEUE,
)

__all__ = ["TENANT_LOG_QUEUE_ARGUMENTS", "declare_tenant_log_topology"]

#: Dead-letter routing of the main queue (same shape as ``BILLING_QUEUE_ARGUMENTS``); the
#: subscriber of W3 must declare the queue with exactly these arguments.
TENANT_LOG_QUEUE_ARGUMENTS: Final[dict[str, Any]] = {
    "x-dead-letter-exchange": "",
    "x-dead-letter-routing-key": TENANT_LOG_DLQ_QUEUE,
}


async def declare_tenant_log_topology(broker: RabbitBroker) -> None:
    """Declare the durable queue (with its DLQ arguments) and the DLQ before ``broker.start()``."""
    await broker.declare_queue(RabbitQueue(TENANT_LOG_DLQ_QUEUE, durable=True))
    await broker.declare_queue(
        RabbitQueue(
            TENANT_LOG_QUEUE,
            durable=True,
            arguments=cast(Any, TENANT_LOG_QUEUE_ARGUMENTS),
        )
    )
