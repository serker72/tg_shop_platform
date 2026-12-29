"""task-01c (milestone IV): the detailed purchase log, the pin log and the PG audit
of the purchase details (customer remarks 7, 8, 9, 19) on a real PostgreSQL.

Contract (Stage B): see the task file, section "Имена, зафиксированные тестами Этапа A".

* the purchase event published into the outbox carries ``category_path``,
  ``item_description`` and ``item_media_keys`` besides the existing keys;
* the purchase is duplicated into ``audit_logs`` with ``entity_type="order"``,
  ``action="purchase"`` and the same details - the row survives whatever happens to the
  TG group (the outbox / the delivery is best-effort, the audit row is in the same tx);
* the pin of a unit publishes ``stock_item_change`` with ``method="set_fixed"`` routed
  to the 4th stream ``stock``;
* the 4th stream is configurable per tenant (``tenant_log_channels.stream == "stock"``).
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.modules.catalog.service_items import CatalogItemsService
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.models import AuditLog
from app.shared_kernel.infrastructure.outbox import build_outbox_broker
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
)
from tests.integration.test_purchase_service import BUYER, _seed, _service
from tests.integration.test_tenant_log_sources import _purge, _tenant_events


class _NoStorage:
    """``StorageService`` protocol stub: the pin touches no media."""

    async def save(self, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("storage must not be used by the pin")

    async def delete(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def get(self, *args: Any, **kwargs: Any) -> bytes:
        raise AssertionError("storage must not be used by the pin")


class _Allow:
    """Permission stub (same as ``test_tenant_log_sources``)."""

    async def require(self, actor: int, slug: str, tenant_id: object = None) -> object:
        return None


@pytest.fixture
def maker(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


async def _purchase_events(engine: AsyncEngine, tenant_id: Any) -> list[dict[str, Any]]:
    rows = await _tenant_events(engine, tenant_id)
    events = [
        envelope
        for _, envelope in rows
        if TenantLogEventType(envelope["event_type"]) is TenantLogEventType.PURCHASE
    ]
    await _purge(engine, rows)
    return events


async def test_purchase_event_carries_path_description_and_media(
    engine: AsyncEngine, maker: async_sessionmaker[AsyncSession]
) -> None:
    """Remark 8: the purchase log event has the full path, the description / text of the
    delivered unit and the media keys of the delivered units."""
    seed = await _seed(maker, units=2)
    async with maker() as session:
        await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
    events = await _purchase_events(engine, seed.tenant_id)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["category_path"]
    assert "→" in payload["category_path"]
    assert "item_description" in payload
    assert isinstance(payload["item_media_keys"], list)


async def test_purchase_details_are_written_to_pg_audit_in_the_same_transaction(
    engine: AsyncEngine, maker: async_sessionmaker[AsyncSession]
) -> None:
    """Remark 9: the PG audit row keeps the full purchase details (the source of truth
    when the TG group is deleted / unavailable); the audit row is written by the
    purchase itself, not by the log delivery."""
    seed = await _seed(maker, units=1)
    async with maker() as session:
        result = await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
        rows = (
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action == "purchase",
                        AuditLog.entity_type == "order",
                        AuditLog.entity_id == result.order.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        payload = rows[0].payload or {}
        for key in ("product_title", "category_path", "item_description", "item_media_keys"):
            assert key in payload
    await _purchase_events(engine, seed.tenant_id)


async def test_pin_of_a_unit_is_logged_to_the_fourth_stream(
    engine: AsyncEngine, maker: async_sessionmaker[AsyncSession]
) -> None:
    """Remark 19: the pin is logged as ``stock_item_change`` with ``method="set_fixed"``;
    the event is routed to the 4th stream ``stock``. The publisher is the real outbox
    publisher (as in ``test_tenant_log_sources``), the permission stub passes."""
    seed = await _seed(maker, units=1)
    outbox = build_outbox_broker(engine)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        service = CatalogItemsService(
            session,
            audit=SqlAuditLogger(),
            tenant_log=TenantLogPublisher(outbox),
            permissions=_Allow(),
            storage=cast(Any, _NoStorage()),
        )
        await service.set_item_fixed(BUYER, seed.tenant_id, seed.item_ids[0], flag=True)
    rows = await _tenant_events(engine, seed.tenant_id)
    events = [envelope for _, envelope in rows]
    await _purge(engine, rows)
    pins = [
        e
        for e in events
        if e["event_type"] == TenantLogEventType.STOCK_ITEM_CHANGE
        and e["payload"].get("action") == "set_fixed"
    ]
    assert len(pins) == 1
    assert (pins[0]["payload"].get("details") or {}).get("is_fixed") is True
    assert pins[0]["stream"] == LogStream.STOCK.value


async def test_fourth_stream_is_configurable_per_tenant(
    engine: AsyncEngine, maker: async_sessionmaker[AsyncSession]
) -> None:
    """Remark 7: the 4th group «Загрузки и одобрения товара» is a channel of its own - the
    production path is ``TenantLogChannelService.set_channel`` (the same service the Master Bot
    uses), not a raw table insert."""
    from app.modules.iam.log_channel_service import TenantLogChannelService

    seed = await _seed(maker, units=1)
    async with maker() as session:
        channel = await TenantLogChannelService(session).set_channel(
            BUYER, seed.tenant_id, LogStream.STOCK.value, -1001234567890
        )
        assert channel.stream == LogStream.STOCK.value
        assert channel.is_enabled is True


async def _unit_audit_payload(
    session: AsyncSession, tenant_id: Any, action_key: str, item_id: Any
) -> dict[str, Any]:
    rows = (
        (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.tenant_id == tenant_id,
                    AuditLog.entity_type == "product_item",
                    AuditLog.entity_id == item_id,
                )
            )
        )
        .scalars()
        .all()
    )
    payloads = [r.payload or {} for r in rows if action_key in (r.payload or {})]
    assert len(payloads) == 1, payloads
    return payloads[0]


async def test_upload_item_audit_carries_title_description_and_media(
    engine: AsyncEngine, maker: async_sessionmaker[AsyncSession]
) -> None:
    """Decision 2A: the upload audit row keeps the product title, the unit description and
    the media keys."""
    seed = await _seed(maker, units=1)
    async with maker() as session:
        payload = await _unit_audit_payload(session, seed.tenant_id, "media_type", seed.item_ids[0])
    assert payload["product_title"]
    assert "item_description" in payload
    assert isinstance(payload["item_media_keys"], list)


async def test_approve_item_audit_carries_title_description_and_media(
    engine: AsyncEngine, maker: async_sessionmaker[AsyncSession]
) -> None:
    seed = await _seed(maker, units=1)
    async with maker() as session:
        service = _items_service(session)
        await service.approve_item(BUYER, seed.tenant_id, seed.item_ids[0])
        payload = await _unit_audit_payload(session, seed.tenant_id, "approved", seed.item_ids[0])
    assert payload["product_title"]
    assert "item_description" in payload
    assert isinstance(payload["item_media_keys"], list)


async def test_reject_item_audit_carries_title_description_and_media(
    engine: AsyncEngine, maker: async_sessionmaker[AsyncSession]
) -> None:
    """``reject_item`` has no ``reason`` argument today - the reason is not invented."""
    seed = await _seed(maker, units=1)
    async with maker() as session:
        service = _items_service(session)
        await service.reject_item(BUYER, seed.tenant_id, seed.item_ids[0])
        payload = await _unit_audit_payload(session, seed.tenant_id, "rejected", seed.item_ids[0])
    assert payload["product_title"]
    assert "item_description" in payload
    assert isinstance(payload["item_media_keys"], list)


async def test_set_fixed_audit_carries_title_and_media(
    engine: AsyncEngine, maker: async_sessionmaker[AsyncSession]
) -> None:
    seed = await _seed(maker, units=1)
    async with maker() as session:
        service = _items_service(session)
        await service.set_item_fixed(BUYER, seed.tenant_id, seed.item_ids[0], flag=True)
        payload = await _unit_audit_payload(session, seed.tenant_id, "is_fixed", seed.item_ids[0])
    assert payload["product_title"]
    assert isinstance(payload["item_media_keys"], list)


def _items_service(session: AsyncSession) -> CatalogItemsService:
    from app.shared_kernel.infrastructure.tenant_log_events import TenantLogPublisher

    return CatalogItemsService(
        session,
        audit=SqlAuditLogger(),
        tenant_log=TenantLogPublisher(build_outbox_broker(session.bind)),  # type: ignore[arg-type]
        permissions=_Allow(),
        storage=cast(Any, _NoStorage()),
    )
