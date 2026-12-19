"""JSON safety of the tenant log payload (fix-plan 1, section 6): ``TenantLogPublisher.publish``
goes through ``OutboxBroker.publish`` -> ``_encode_payload`` -> FastStream ``encode_message``.
The sources already stringify ``Decimal`` / ``UUID``; this test documents the contract: a JSON
body is encoded as ``application/json`` and a non-JSON value FAILS CLOSED (``TypeError`` inside
the business transaction -> rollback), it is never silently dropped or stringified."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from faststream.message.utils import encode_message
from sqlalchemy.ext.asyncio import AsyncSession

import app.shared_kernel.infrastructure.tenant_log_events as events
from app.shared_kernel.infrastructure.tenant_log_events import LogStream, TenantLogEventType
from app.shared_kernel.infrastructure.tenant_log_events import TenantLogPublisher as Publisher

pytestmark = pytest.mark.req("R-III.7")


async def _append_through_real_encoder(
    broker: Any,
    session: AsyncSession,
    *,
    payload: Any,
    headers: dict[str, str],
    idempotency_key: str,
    queue: str,
) -> int:
    """``append_outbox`` stand-in that runs the SAME serializer as ``OutboxBroker.publish``
    (``faststream_outbox.envelope._encode_payload`` -> ``encode_message``)."""
    body, content_type = encode_message(payload, serializer=None)
    assert content_type == "application/json"
    assert json.loads(body) == payload
    return 1


async def test_publisher_payload_is_json_safe_or_fails_closed(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession
) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setattr(events, "channel_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(events, "append_outbox", _append_through_real_encoder)
    publisher = Publisher(object())
    tenant_id = uuid4()
    base: dict[str, Any] = {
        "tenant_id": tenant_id,
        "stream": LogStream.CLIENTS,
        "event_type": TenantLogEventType.PURCHASE,
        "idempotency_key": "purchase:o-1",
    }

    # The contract of the sources: every value is a str / int / None / nested JSON types.
    ok = await publisher.publish(
        session,
        payload={
            "order_id": str(UUID("11111111-1111-1111-1111-111111111111")),
            "amount": "5.00",
            "purchase_number": 3,
            "balance_after": None,
        },
        **base,
    )
    assert ok is True

    # A raw Decimal / UUID is NOT JSON serializable: the publish fails inside the transaction.
    for raw in ({"amount": Decimal("5.00")}, {"order_id": UUID(int=1)}):
        with pytest.raises(TypeError):
            await publisher.publish(session, payload=raw, **base)


def test_encode_message_decimal_fails_closed() -> None:
    with pytest.raises(TypeError):
        encode_message({"amount": Decimal("5.00")}, serializer=None)
    body, content_type = encode_message({"amount": "5.00", "n": 1}, serializer=None)
    assert content_type == "application/json"
    assert json.loads(body) == {"amount": "5.00", "n": 1}


@pytest.fixture(name="session")
def session_fixture() -> AsyncSession:
    return cast(AsyncSession, object())  # never opened: append_outbox is substituted
