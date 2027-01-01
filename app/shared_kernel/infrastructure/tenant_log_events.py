"""Contract + publisher of the tenant log events (milestone III, ``tenant-log-streams``).

Shared kernel on purpose (user decision 2): business modules publish, the ``bot_worker``
consumer renders. Nothing here imports ``app.modules.*`` - the enabled-channel gate reads
``tenant_log_channels`` through a light-weight table clause.

Queue :data:`TENANT_LOG_QUEUE` (durable, DLQ :data:`TENANT_LOG_DLQ_QUEUE`), relayed by
``RELAY_QUEUES``. Envelope (outbox payload, JSON)::

    {"v": 1, "tenant_id": "<uuid>", "stream": "clients|catalog|ops|stock", "type": "<event>",
     "occurred_at": "<ISO-8601 UTC>", "payload": {...}}

``payload`` fields per :class:`TenantLogEventType` (names fixed by the execution plan):

* ``clients``: ``purchase`` {order_id, customer_id, customer_display, product_id, product_title,
  quantity, amount, currency, balance_after, purchase_number}; ``topup`` {payment_id, provider,
  customer_id, customer_display, amount, currency, balance_after, txid?}
* ``catalog``: ``catalog_change`` {action, entity_type, entity_id, entity_title, details,
  actor_display}
* ``stock`` (task-01c, the 4th stream): ``stock_upload`` {product_id, product_title,
  items_count, media_keys (<=10), actor_display}; ``stock_item_change`` {action, item_id,
  product_title, actor_display, details}
* ``ops``: ``settings_change`` {changes, actor_display, shop_name?}; ``role_change``
  {action, entity_type,
  entity_title, details, actor_display}; ``staff_change`` {action, staff_display, details,
  actor_display}; ``balance_adjustment`` {customer_id, customer_display, amount, currency,
  reason, new_balance, reference}; ``mailing_started`` {mailing_id, title, audience_count?,
  media_ref?, media_type? (photo|video|animation|document - fix-wave III, task 4)};
  ``mailing_finished`` {mailing_id, title, sent, failed, blocked, status}

Not yet implemented features (referrals, promos, reviews, support, withdrawals, giveaways) add
their members later. Delivery is at-least-once WITHOUT de-duplication (user decision 5).
"""

from __future__ import annotations

import html
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final
from uuid import UUID, uuid4

from faststream_outbox import OutboxBroker
from opentelemetry.propagate import inject
from sqlalchemy import column, exists, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared_kernel.infrastructure.outbox import append_outbox

__all__ = [
    "EVENT_STREAMS",
    "TENANT_LOG_DLQ_QUEUE",
    "TENANT_LOG_ENVELOPE_VERSION",
    "TENANT_LOG_EVENT_TYPE_HEADER",
    "TENANT_LOG_QUEUE",
    "LogStream",
    "TenantLogEventType",
    "TenantLogPublisher",
    "as_event_type",
    "as_log_stream",
    "build_envelope",
    "channel_enabled",
    "log_display",
    "stream_of",
    "tenant_log_idempotency_key",
    "unique_log_key",
]

#: Durable shared queue (competing consumers); relayed by ``RELAY_QUEUES``.
TENANT_LOG_QUEUE: Final = "tenant.logs"
#: Dead-letter queue of :data:`TENANT_LOG_QUEUE` (declared before ``broker.start()``).
TENANT_LOG_DLQ_QUEUE: Final = "tenant.logs.dlq"
#: Message header carrying the event type (same name as the billing events).
TENANT_LOG_EVENT_TYPE_HEADER: Final = "x-event-type"
#: ``v`` of the envelope: bump it when the envelope layout changes.
TENANT_LOG_ENVELOPE_VERSION: Final = 1


class LogStream(StrEnum):
    """The three per-tenant streams (``tenant_log_channels.stream``)."""

    CLIENTS = "clients"
    CATALOG = "catalog"
    OPS = "ops"
    STOCK = "stock"  # task-01c: uploads + approvals / rejects / pins of units (4th group)


class TenantLogEventType(StrEnum):
    """Event types of the streams (extensible; payload fields in the module docstring)."""

    PURCHASE = "purchase"
    TOPUP = "topup"
    CATALOG_CHANGE = "catalog_change"
    STOCK_UPLOAD = "stock_upload"
    STOCK_ITEM_CHANGE = "stock_item_change"
    SETTINGS_CHANGE = "settings_change"
    ROLE_CHANGE = "role_change"
    STAFF_CHANGE = "staff_change"
    BALANCE_ADJUSTMENT = "balance_adjustment"
    MAILING_STARTED = "mailing_started"
    MAILING_FINISHED = "mailing_finished"
    CUSTOMER_MUTED = "customer_muted"
    CUSTOMER_UNMUTED = "customer_unmuted"


#: The stream every event type belongs to (the publisher refuses a mismatch).
EVENT_STREAMS: Final[Mapping[TenantLogEventType, LogStream]] = {
    TenantLogEventType.PURCHASE: LogStream.CLIENTS,
    TenantLogEventType.TOPUP: LogStream.CLIENTS,
    TenantLogEventType.CUSTOMER_MUTED: LogStream.CLIENTS,
    TenantLogEventType.CUSTOMER_UNMUTED: LogStream.CLIENTS,
    TenantLogEventType.CATALOG_CHANGE: LogStream.CATALOG,
    TenantLogEventType.STOCK_UPLOAD: LogStream.STOCK,
    TenantLogEventType.STOCK_ITEM_CHANGE: LogStream.STOCK,
    TenantLogEventType.SETTINGS_CHANGE: LogStream.OPS,
    TenantLogEventType.ROLE_CHANGE: LogStream.OPS,
    TenantLogEventType.STAFF_CHANGE: LogStream.OPS,
    TenantLogEventType.BALANCE_ADJUSTMENT: LogStream.OPS,
    TenantLogEventType.MAILING_STARTED: LogStream.OPS,
    TenantLogEventType.MAILING_FINISHED: LogStream.OPS,
}

# ``sqlalchemy.table``: a table clause without metadata - the gate needs neither the ORM model
# nor an import of the IAM module (``Base.metadata`` may not have the table imported yet).
_CHANNEL_TABLE = table(
    "tenant_log_channels", column("tenant_id"), column("stream"), column("is_enabled")
)
# Same light-weight clause for ``tenants`` (B6): a soft-deleted shop keeps its channel rows,
# but publishes nothing - no IAM import needed either.
_TENANTS_TABLE = table("tenants", column("id"), column("is_deleted"))


def as_log_stream(value: LogStream | str) -> LogStream:
    """``LogStream`` member from a member or its value; ``ValueError`` for anything else."""
    try:
        return LogStream(value)
    except ValueError:
        raise ValueError(f"Unknown tenant log stream: {value!r}") from None


def as_event_type(value: TenantLogEventType | str) -> TenantLogEventType:
    """``TenantLogEventType`` member from a member or its value; ``ValueError`` otherwise."""
    try:
        return TenantLogEventType(value)
    except ValueError:
        raise ValueError(f"Unknown tenant log event type: {value!r}") from None


def stream_of(event_type: TenantLogEventType | str) -> LogStream:
    """The stream an event type is routed to (``ValueError`` for an unregistered type)."""
    return EVENT_STREAMS[as_event_type(event_type)]


def tenant_log_idempotency_key(event_type: TenantLogEventType | str, entity_id: object) -> str:
    """``<type>:<entity id>`` - unique across every outbox queue (a bare id could collide with
    the ``billing.events`` / ``bot.mailings`` keys of the same entity)."""
    return f"{as_event_type(event_type).value}:{entity_id}"


def unique_log_key(event_type: TenantLogEventType | str) -> str:
    """``<type>:<uuid4>`` for events WITHOUT a natural key (settings / role / staff / catalog /
    stock changes): every occurrence must pass the ``timer_conflict="ignore"`` dedup of the
    outbox, so the key carries a unique component.
    """
    return tenant_log_idempotency_key(event_type, uuid4())


def log_display(
    *, username: str | None = None, name: str | None = None, telegram_id: int | None = None
) -> str:
    """Human title of a Telegram person (task-01c, remark 8): the name, ``@username``
    when present, and the copyable ``<code>telegram_id</code>`` - always all known parts.
    Rendered with ``parse_mode=HTML`` by the tenant log consumer."""
    # The tenant log is sent with parse_mode=HTML (task-01c): the name and the username
    # are user data and are escaped here, the ``<code>`` tags are the markup itself.
    parts: list[str] = []
    title = html.escape((name or "").strip())
    if title:
        parts.append(title)
    user = html.escape((username or "").strip().lstrip("@"))
    if user:
        parts.append(f"@{user}")
    if telegram_id is not None:
        parts.append(f"<code>{telegram_id}</code>")
    return " ".join(parts)


def build_envelope(
    *,
    tenant_id: UUID,
    stream: LogStream,
    event_type: TenantLogEventType,
    payload: Mapping[str, Any],
    occurred_at: datetime,
) -> dict[str, Any]:
    """The JSON body of a ``tenant.logs`` message (see the module docstring)."""
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        raise ValueError("occurred_at must be timezone-aware")
    return {
        "v": TENANT_LOG_ENVELOPE_VERSION,
        "tenant_id": str(tenant_id),
        "stream": stream.value,
        "type": event_type.value,
        "occurred_at": occurred_at.astimezone(UTC).isoformat(),
        "payload": dict(payload),
    }


async def channel_enabled(session: AsyncSession, tenant_id: UUID, stream: LogStream) -> bool:
    """``True`` when the LIVE tenant has an ENABLED channel for the stream (EXISTS in the
    caller's transaction, autoflush applies; soft-deleted tenants never publish - B6)."""
    stmt = select(
        exists().where(
            _CHANNEL_TABLE.c.tenant_id == tenant_id,
            _CHANNEL_TABLE.c.stream == stream.value,
            _CHANNEL_TABLE.c.is_enabled.is_(True),
            exists().where(
                _TENANTS_TABLE.c.id == _CHANNEL_TABLE.c.tenant_id,
                _TENANTS_TABLE.c.is_deleted.is_(False),
            ),
        )
    )
    return (await session.scalar(stmt)) is True


def _utcnow() -> datetime:
    return datetime.now(UTC)


class TenantLogPublisher:
    """Appends tenant log events to the shared outbox inside the caller's transaction.

    ``publish`` is the ONLY entry point of the business handlers: no synchronous Telegram
    send ever happens there. The broker is the shared ``OutboxBroker`` (``supports_transactional``
    mirrors the billing / mailings publishers).
    """

    def __init__(self, broker: Any, *, clock: Callable[[], datetime] = _utcnow) -> None:
        self._broker = broker
        self._clock = clock

    @property
    def supports_transactional(self) -> bool:
        return isinstance(self._broker, OutboxBroker)

    async def publish(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        stream: LogStream | str,
        event_type: TenantLogEventType | str,
        payload: Mapping[str, Any],
        idempotency_key: str,
        occurred_at: datetime | None = None,
    ) -> bool:
        """``False``: no enabled channel -> nothing appended (the stream is skipped on
        publication). ``True``: appended (or already present under the same
        ``idempotency_key``, ``timer_conflict="ignore"``). ``ValueError``: unknown stream, unknown
        event type or an event type of another stream. No commit here.
        """
        stream = as_log_stream(stream)
        event_type = as_event_type(event_type)
        if stream_of(event_type) is not stream:
            raise ValueError(
                f"Event {event_type.value!r} belongs to the stream {stream_of(event_type).value!r},"
                f" not {stream.value!r}"
            )
        if not await channel_enabled(session, tenant_id, stream):
            return False
        envelope = build_envelope(
            tenant_id=tenant_id,
            stream=stream,
            event_type=event_type,
            payload=payload,
            occurred_at=occurred_at if occurred_at is not None else self._clock(),
        )
        headers = {
            "content-type": "application/json",
            TENANT_LOG_EVENT_TYPE_HEADER: event_type.value,
        }
        inject(headers)  # traceparent of the caller's span (relayed with the saved header)
        await append_outbox(
            self._broker,
            session,
            payload=envelope,
            headers=headers,
            idempotency_key=idempotency_key,
            queue=TENANT_LOG_QUEUE,
        )
        return True
