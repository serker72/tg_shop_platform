"""task-01c (milestone IV): the detailed purchase log, the pin log and the PG audit
of the purchase details (customer remarks 7, 8, 9, 19) on a real PostgreSQL.

Contract (Stage B): see the task file, section "Имена, зафиксированные тестами Этапа A".

* the purchase event published into the outbox carries ``category_path``,
  ``item_description`` and ``item_media_keys`` besides the existing keys;
* the purchase is duplicated into ``audit_logs`` with ``entity_type="order"``,
  ``action="purchase"`` and the same details - the row survives whatever happens to the
  TG group (the outbox / the delivery is best-effort, the audit row is in the same tx);
* the pin of a unit publishes ``stock_item_change`` with ``action="set_fixed"`` routed
  to the 4th stream ``stock``;
* the 4th stream is configurable per tenant (``tenant_log_channels.stream == "stock"``).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from app.core.config import Settings
from app.core.observability.broker import build_rabbit_broker
from app.entrypoints.bot_worker.tenant_logs import register_tenant_log_consumer
from app.modules.catalog.service_items import CatalogItemsService
from app.modules.iam.cache import PermissionCache
from app.modules.iam.log_channel_service import TenantLogChannelService
from app.modules.iam.models import TenantLogChannel, User
from app.modules.iam.service import PermissionService
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.models import AuditLog
from app.modules.orders.models import Order
from app.modules.orders.service import PurchaseService
from app.shared_kernel.domain.exceptions import PermissionDeniedError
from app.shared_kernel.infrastructure.outbox import build_outbox_broker
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
)
from tests.integration.test_purchase_service import BUYER, _seed, _service, _Silent
from tests.integration.test_tenant_log_sources import _purge, _tenant_events

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.7")]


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
        if TenantLogEventType(envelope["type"]) is TenantLogEventType.PURCHASE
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
        session.add(
            TenantLogChannel(
                tenant_id=seed.tenant_id, stream=LogStream.CLIENTS.value, chat_id=-1001234567890
            )
        )
        await session.commit()
    await _purchase_with_log(maker, engine, seed)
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
    """Remark 19: the pin is logged as ``stock_item_change`` with ``action="set_fixed"``;
    the event is routed to the 4th stream ``stock``. The publisher is the real outbox
    publisher (as in ``test_tenant_log_sources``), the permission stub passes."""
    seed = await _seed(maker, units=1)
    outbox = build_outbox_broker(engine)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(
            TenantLogChannel(
                tenant_id=seed.tenant_id, stream=LogStream.STOCK.value, chat_id=-1001234567890
            )
        )
        await session.commit()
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
        if e["type"] == TenantLogEventType.STOCK_ITEM_CHANGE
        and e["payload"].get("action") == "set_fixed"
    ]
    assert len(pins) == 1
    assert (pins[0]["payload"].get("details") or {}).get("is_fixed") is True
    assert pins[0]["stream"] == LogStream.STOCK.value


async def test_fourth_stream_is_configurable_per_tenant(
    engine: AsyncEngine, maker: async_sessionmaker[AsyncSession], redis_client: Any
) -> None:
    """Remark 7: the 4th group «Загрузки и одобрения товара» is a channel of its own - the
    production path is ``TenantLogChannelService.set_channel`` (the same service the Master Bot
    uses), not a raw table insert; a user without ``tenants.manage`` / ``shop.log_channels`` is
    refused."""
    seed = await _seed(maker, units=1)
    stranger_id = BUYER + 1
    async with maker() as session:
        session.add_all(
            [
                User(telegram_user_id=BUYER, is_superuser=True),
                User(telegram_user_id=stranger_id),
            ]
        )
        await session.commit()
        service = TenantLogChannelService(
            session, PermissionService(session, PermissionCache(redis_client))
        )
        with pytest.raises(PermissionDeniedError):
            await service.set_channel(
                stranger_id, seed.tenant_id, LogStream.STOCK.value, -1001234567890
            )
        channel = await service.set_channel(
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
    seed = await _seed(maker, units=0)
    async with maker() as session:
        session.add(User(telegram_user_id=BUYER, is_superuser=True))
        await session.commit()
        service = CatalogItemsService(
            session,
            audit=SqlAuditLogger(),
            tenant_log=TenantLogPublisher(build_outbox_broker(engine)),
            permissions=_Allow(),
            storage=cast(Any, AsyncMock()),
        )
        item = await service.upload_item(
            BUYER,
            seed.tenant_id,
            seed.product_id,
            files=[(b"img", "photo")],
            description="unit desc",
        )
        payload = await _unit_audit_payload(session, seed.tenant_id, "media_type", item.id)
    assert payload["product_title"]
    assert payload["item_description"] == "unit desc"
    assert len(payload["item_media_keys"]) == 1


async def test_approve_item_audit_carries_title_description_and_media(
    engine: AsyncEngine, maker: async_sessionmaker[AsyncSession]
) -> None:
    from app.modules.catalog.models import ProductItem

    seed = await _seed(maker, units=1)
    async with maker() as session:
        await session.execute(
            update(ProductItem).where(ProductItem.id == seed.item_ids[0]).values(is_published=False)
        )
        await session.commit()
        service = _items_service(session)
        approved = await service.approve_item(BUYER, seed.tenant_id, seed.item_ids[0])
        assert approved.is_published is True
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


async def _purchase_with_log(
    maker: async_sessionmaker[AsyncSession], engine: AsyncEngine, seed: Any
) -> Any:
    """Real purchase with the tenant-log publisher wired (as in production IoC)."""
    outbox = build_outbox_broker(engine)
    async with maker() as session:
        service = PurchaseService(
            session,
            audit=SqlAuditLogger(),
            activity=_Silent(),
            tenant_log=TenantLogPublisher(outbox),
        )
        return await service.purchase(seed.tenant_id, BUYER, seed.placement_id, 1)


def _delivery_consumer(engine: AsyncEngine, settings: Settings, redis_client: Any, bot: Any) -> Any:
    """The production ``tenant.logs`` consumer with a fake Telegram bot, no broker started."""

    async def factory(_: Any) -> Any:
        return bot

    return register_tenant_log_consumer(
        build_rabbit_broker(settings),
        session_factory=async_sessionmaker(engine, expire_on_commit=False),
        storage=cast(Any, AsyncMock()),
        redis=redis_client,
        settings=settings,
        bot_factory=factory,
    )


def _message() -> Any:
    return SimpleNamespace(headers={}, message_id="task-01c-tenant-log")


async def test_unavailable_tg_group_keeps_pg_audit_and_logs_delivery_error(
    engine: AsyncEngine,
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    redis_client: Any,
) -> None:
    """An unreachable TG group (``chat not found``) fails the delivery, not the business
    transaction: the order and the ``purchase`` PG audit row are committed in the purchase
    transaction and survive; the consumer logs the delivery failure as an error (channel
    switched off by the system) and ACKs the message."""
    seed = await _seed(maker, units=1)
    chat_id = -1001234567890
    async with maker() as session:
        session.add(
            TenantLogChannel(
                tenant_id=seed.tenant_id, stream=LogStream.CLIENTS.value, chat_id=chat_id
            )
        )
        await session.commit()
    result = await _purchase_with_log(maker, engine, seed)
    rows = await _tenant_events(engine, seed.tenant_id)
    try:
        assert len(rows) == 1
        envelope = rows[0][1]
        assert envelope["type"] == TenantLogEventType.PURCHASE.value
        assert envelope["payload"]["order_id"] == str(result.order.id)

        # Delivery to the unavailable group: the real consumer + a Telegram fake raising
        # ``Bad Request: chat not found`` (permanent channel error).
        bot = AsyncMock()
        bot.send_message.side_effect = TelegramBadRequest(Mock(), "Bad Request: chat not found")
        consumer = _delivery_consumer(engine, settings, redis_client, bot)
        with capture_logs() as logs:
            await consumer.handle(envelope, _message())
        bot.send_message.assert_awaited_once()
        errors = [e for e in logs if e["event"] == "tenant_log_channel_disabled"]
        assert len(errors) == 1
        assert errors[0].get("log_level") == "error"
        assert "chat not found" in errors[0]["reason"]

        # Business transaction and the PG audit row are intact after the delivery failure.
        async with maker() as session:
            assert await session.get(Order, result.order.id) is not None
            audit = (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.tenant_id == seed.tenant_id,
                        AuditLog.action == "purchase",
                        AuditLog.entity_type == "order",
                        AuditLog.entity_id == result.order.id,
                    )
                )
            ).all()
            assert len(audit) == 1
            assert audit[0].payload and audit[0].payload["product_title"]
            channel = await session.scalar(
                select(TenantLogChannel).where(
                    TenantLogChannel.tenant_id == seed.tenant_id,
                    TenantLogChannel.stream == LogStream.CLIENTS.value,
                )
            )
            assert channel is not None
            assert channel.is_enabled is False
    finally:
        await redis_client.delete(f"log:rate:{chat_id}")
        await _purge(engine, rows)


async def test_tenant_logs_and_pg_audit_are_isolated_per_tenant(
    engine: AsyncEngine,
    maker: async_sessionmaker[AsyncSession],
    settings: Settings,
    redis_client: Any,
) -> None:
    """Log events, channel lookup and the PG audit are scoped by ``tenant_id``: the purchase
    of one shop publishes an envelope of its own tenant, the consumer delivers it only to
    that shop's channel chat, and the PG audit selection by one tenant returns only its own
    rows."""
    first = await _seed(maker, units=1)
    second = await _seed(maker, units=1)
    chat_first, chat_second = -1001234567890, -1009876543210
    async with maker() as session:
        session.add_all(
            [
                TenantLogChannel(
                    tenant_id=first.tenant_id,
                    stream=LogStream.CLIENTS.value,
                    chat_id=chat_first,
                ),
                TenantLogChannel(
                    tenant_id=second.tenant_id,
                    stream=LogStream.CLIENTS.value,
                    chat_id=chat_second,
                ),
            ]
        )
        await session.commit()
    first_result = await _purchase_with_log(maker, engine, first)
    second_result = await _purchase_with_log(maker, engine, second)
    first_rows = await _tenant_events(engine, first.tenant_id)
    second_rows = await _tenant_events(engine, second.tenant_id)
    try:
        assert len(first_rows) == 1 and len(second_rows) == 1
        first_envelope, second_envelope = first_rows[0][1], second_rows[0][1]
        assert first_envelope["tenant_id"] == str(first.tenant_id)
        assert second_envelope["tenant_id"] == str(second.tenant_id)
        assert first_envelope["payload"]["order_id"] == str(first_result.order.id)
        assert second_envelope["payload"]["order_id"] == str(second_result.order.id)

        # Delivery resolves the channel of ITS tenant only: shop A -> chat A, shop B -> chat B.
        bot = AsyncMock()
        consumer = _delivery_consumer(engine, settings, redis_client, bot)
        await consumer.handle(first_envelope, _message())
        assert [call.args[0] for call in bot.send_message.await_args_list] == [chat_first]
        bot.send_message.reset_mock()
        await consumer.handle(second_envelope, _message())
        assert [call.args[0] for call in bot.send_message.await_args_list] == [chat_second]

        # PG audit selection by tenant scope never returns the rows of the other shop.
        async with maker() as session:
            first_audit = (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.tenant_id == first.tenant_id, AuditLog.action == "purchase"
                    )
                )
            ).all()
            second_audit = (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.tenant_id == second.tenant_id, AuditLog.action == "purchase"
                    )
                )
            ).all()
        assert [row.entity_id for row in first_audit] == [first_result.order.id]
        assert [row.entity_id for row in second_audit] == [second_result.order.id]
        assert all(row.tenant_id == first.tenant_id for row in first_audit)
        assert all(row.tenant_id == second.tenant_id for row in second_audit)
    finally:
        await redis_client.delete(f"log:rate:{chat_first}", f"log:rate:{chat_second}")
        await _purge(engine, first_rows + second_rows)
