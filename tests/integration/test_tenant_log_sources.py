"""Tenant log sources against PostgreSQL (tenant-log-streams W2): a catalog change and a
settings change reach the REAL outbox (``tenant.logs``) with their stream; the purchase
counter is covered by ``test_purchase_service.py`` (its seed helpers)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.modules.catalog.service import CatalogService
from app.modules.iam.admin_service import TenantAdminService
from app.modules.iam.models import Tenant, TenantLogChannel, TenantSettings, User
from app.modules.logging.audit import SqlAuditLogger
from app.modules.system.service import SystemSettingsService
from app.shared_kernel.infrastructure.outbox import build_outbox_broker, outbox_messages
from app.shared_kernel.infrastructure.tenant_log_events import (
    TENANT_LOG_QUEUE,
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
)

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.7")]

CHAT_ID = -1001234567890
_IDS = iter(range(2_200_000_000, 2_200_000_100))


class _Allow:
    """Permission stub: every ``require`` passes (RBAC is covered by the module tests)."""

    async def require(self, actor: int, slug: str, tenant_id: object = None) -> object:
        return None


async def test_catalog_and_settings_changes_reach_outbox_with_their_streams(
    engine: AsyncEngine, clean_db: AsyncEngine
) -> None:
    outbox = build_outbox_broker(engine)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = Tenant(name="W2 shop", slug=f"w2-{uuid4().hex[:8]}")
        owner = User(telegram_user_id=next(_IDS), telegram_user_name="owner", is_superuser=True)
        session.add_all([tenant, owner])
        await session.commit()
        session.add(TenantSettings(tenant_id=tenant.id))
        await session.commit()
        tenant_id, actor = tenant.id, owner.telegram_user_id
        for stream in ("catalog", "ops"):
            session.add(TenantLogChannel(tenant_id=tenant_id, stream=stream, chat_id=CHAT_ID))
        await session.commit()
        buy_enabled = await session.scalar(
            select(TenantSettings.is_buy_enabled).where(TenantSettings.tenant_id == tenant_id)
        )

        catalog = CatalogService(
            session,
            permissions=_Allow(),
            audit=SqlAuditLogger(),
            storage=SimpleNamespace(),
            tenant_log=TenantLogPublisher(outbox),
        )
        section = await catalog.create_section(actor, tenant_id, name="Игры")

        admin = TenantAdminService(session, _Allow(), tenant_log=TenantLogPublisher(outbox))  # type: ignore[arg-type]
        await admin.update_settings(actor, tenant_id, {"is_buy_enabled": not buy_enabled})

    rows: Any = []
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(outbox_messages.c.id, outbox_messages.c.payload)
                    .where(outbox_messages.c.queue == TENANT_LOG_QUEUE)
                    .order_by(outbox_messages.c.id)
                )
            ).all()
        envelopes = [json.loads(p) if isinstance(p, (bytes, str)) else p for _, p in rows]
        assert [(e["stream"], e["type"]) for e in envelopes] == [
            ("catalog", "catalog_change"),
            ("ops", "settings_change"),
        ]
        change = envelopes[0]["payload"]
        assert change["action"] == "create"
        assert change["entity_type"] == "section"
        assert change["entity_id"] == str(section.id)
        assert change["entity_title"] == "Игры"  # localized on the tenant default language
        assert change["details"] == {"name": "Игры"}
        assert change["actor_display"].startswith("@owner")
        assert envelopes[0]["tenant_id"] == str(tenant_id)
        settings = envelopes[1]["payload"]
        assert settings["changes"] == {
            "is_buy_enabled": {"before": buy_enabled, "after": not buy_enabled}
        }
        assert settings["actor_display"].startswith("@owner")
    finally:
        if rows:
            async with engine.begin() as conn:
                await conn.execute(
                    outbox_messages.delete().where(
                        outbox_messages.c.id.in_([row_id for row_id, _ in rows])
                    )
                )


async def _tenant_events(engine: AsyncEngine, tenant_id: Any) -> list[tuple[int, dict[str, Any]]]:
    """``tenant.logs`` envelopes of ONE shop (plain ids: the purge must not load ORM rows)."""
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                select(outbox_messages.c.id, outbox_messages.c.payload)
                .where(outbox_messages.c.queue == TENANT_LOG_QUEUE)
                .order_by(outbox_messages.c.id)
            )
        ).all()
    own: list[tuple[int, dict[str, Any]]] = []
    for row_id, payload in rows:
        envelope = json.loads(payload) if isinstance(payload, (bytes, str)) else payload
        if envelope["tenant_id"] == str(tenant_id):
            own.append((row_id, envelope))
    return own


async def _purge(engine: AsyncEngine, rows: list[tuple[int, dict[str, Any]]]) -> None:
    if rows:
        async with engine.begin() as conn:
            await conn.execute(
                outbox_messages.delete().where(
                    outbox_messages.c.id.in_([row_id for row_id, _ in rows])
                )
            )


async def test_public_entry_points_publish_their_events(
    engine: AsyncEngine, clean_db: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PUBLIC entry points themselves publish into the REAL outbox: ``upload_item`` with 3
    files = EXACTLY ONE ``stock_upload`` with 3 media keys, ``approve_item`` -> one
    ``stock_item_change`` (stream catalog); ``AdjustmentService.adjust`` -> one
    ``balance_adjustment`` (ops); ``TopupService.confirm_paid`` (BTCPay) -> one ``topup``
    without a txid (clients). Real PostgreSQL, the real billing seed helpers."""
    from decimal import Decimal
    from unittest.mock import AsyncMock

    from app.modules.billing.adjustments import AdjustmentService
    from app.modules.billing.topup import TopupService
    from app.modules.catalog.service_items import CatalogItemsService
    from app.modules.logging.audit import SqlAuditLogger
    from tests.integration.test_billing_payments import FakeProvider, _create, _seed

    outbox = build_outbox_broker(engine)
    publisher = TenantLogPublisher(outbox)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = Tenant(name="W2 items", slug=f"w2i-{uuid4().hex[:8]}", requires_moderation=True)
        owner = User(telegram_user_id=next(_IDS), telegram_user_name="owner", is_superuser=True)
        session.add_all([tenant, owner])
        await session.commit()
        session.add(TenantSettings(tenant_id=tenant.id))
        session.add(TenantLogChannel(tenant_id=tenant.id, stream="stock", chat_id=CHAT_ID))
        await session.commit()
        catalog_tenant_id, actor = tenant.id, owner.telegram_user_id
        items = CatalogItemsService(
            session,
            permissions=_Allow(),
            audit=SqlAuditLogger(),
            storage=AsyncMock(),
            tenant_log=publisher,
        )
        catalog = CatalogService(
            session,
            permissions=_Allow(),
            audit=SqlAuditLogger(),
            storage=AsyncMock(),
            tenant_log=publisher,
        )
        product = await catalog.create_product(
            actor,
            catalog_tenant_id,
            name="Ключ",
            price_rub=Decimal("1"),
        )
        item = await items.upload_item(
            actor,
            catalog_tenant_id,
            product.id,
            files=[(b"a", "photo"), (b"b", "photo"), (b"c", "photo")],
        )
        assert item.is_published is False  # moderation is on: the approval is a separate event
        assert (await items.approve_item(actor, catalog_tenant_id, item.id)).is_published is True

    maker = async_sessionmaker(engine, expire_on_commit=False)
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    invoice = await fake.get_invoice(payment.external_id)
    async with maker() as session:
        session.add_all(
            [
                TenantLogChannel(tenant_id=seed.tenant_id, stream="clients", chat_id=CHAT_ID),
                TenantLogChannel(tenant_id=seed.tenant_id, stream="ops", chat_id=CHAT_ID),
            ]
        )
        await session.commit()
        topup = TopupService(session, outbox=outbox, audit=SqlAuditLogger(), tenant_log=publisher)
        assert await topup.confirm_paid(payment.id, invoice=invoice) is True
        balance = await AdjustmentService(session, tenant_log=publisher).adjust(
            tenant_id=seed.tenant_id,
            customer_id=seed.customer_id,
            amount=Decimal("10"),
            reason="ручная сверка",
            actor=actor,
        )
    assert balance == Decimal("110.00")  # 100.00 credited by the confirmed topup + 10

    catalog_rows: list[tuple[int, dict[str, Any]]] = []
    billing_rows: list[tuple[int, dict[str, Any]]] = []
    try:
        catalog_rows = await _tenant_events(engine, catalog_tenant_id)
        stock_events = [env for _, env in catalog_rows if env["type"].startswith("stock_")]
        # One album of 3 files = ONE unit = ONE event; the approval is its own event.
        assert [env["type"] for env in stock_events] == ["stock_upload", "stock_item_change"]
        upload, change = stock_events
        assert upload["stream"] == "stock" and len(upload["payload"]["media_keys"]) == 3
        assert upload["payload"]["items_count"] == 1
        assert upload["payload"]["product_title"] == "Ключ"
        assert upload["payload"]["actor_display"].startswith("@owner")
        assert change["stream"] == "stock" and change["payload"]["action"] == "approve"
        assert change["payload"]["item_id"] == str(item.id)

        billing_rows = await _tenant_events(engine, seed.tenant_id)
        assert sorted((env["stream"], env["type"]) for _, env in billing_rows) == [
            ("clients", "topup"),
            ("ops", "balance_adjustment"),
        ]
        topup_event = next(env for _, env in billing_rows if env["type"] == "topup")
        assert topup_event["payload"].get("txid") is None  # BTCPay has no txid (Binance only)
        assert Decimal(topup_event["payload"]["amount"]) == Decimal("100.00")
        adjustment = next(env for _, env in billing_rows if env["type"] == "balance_adjustment")
        assert Decimal(adjustment["payload"]["amount"]) == Decimal("10")
    finally:
        await _purge(engine, catalog_rows + billing_rows)


async def test_placement_sort_order_change_reaches_outbox(
    engine: AsyncEngine, clean_db: AsyncEngine
) -> None:
    """BF1 (4) / should-2: a sort-only placement change is ONE ``catalog_change`` with the verb
    ``set_sort_order`` in the REAL outbox (after the create events of the catalog entities)."""
    from decimal import Decimal

    outbox = build_outbox_broker(engine)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = Tenant(name="BF1 shop", slug=f"bf1-{uuid4().hex[:8]}")
        owner = User(telegram_user_id=next(_IDS), telegram_user_name="owner", is_superuser=True)
        session.add_all([tenant, owner])
        await session.commit()
        session.add(TenantSettings(tenant_id=tenant.id))
        session.add(TenantLogChannel(tenant_id=tenant.id, stream="catalog", chat_id=CHAT_ID))
        await session.commit()
        actor, tenant_id = owner.telegram_user_id, tenant.id
        catalog = CatalogService(
            session,
            permissions=_Allow(),
            audit=SqlAuditLogger(),
            storage=SimpleNamespace(),
            tenant_log=TenantLogPublisher(outbox),
        )
        product = await catalog.create_product(
            actor,
            tenant_id,
            name="Товар",
            price_rub=Decimal("10"),
        )
        subcategory = await catalog.create_subcategory(actor, tenant_id, name="Подкатегория")
        placement = await catalog.create_placement(actor, tenant_id, product.id, subcategory.id)
        await catalog.update_placement(actor, tenant_id, placement.id, sort_order=7)
    rows = await _tenant_events(engine, tenant_id)
    try:
        assert [env["payload"]["action"] for _, env in rows] == [
            "create",
            "create",
            "create",
            "set_sort_order",
        ]
        change = rows[-1][1]
        assert change["stream"] == "catalog" and change["type"] == "catalog_change"
        assert change["payload"]["entity_type"] == "product_placement"
        assert change["payload"]["entity_title"] == "Товар"  # the product of the placement
        assert change["payload"]["details"] == {"sort_order": 7}
    finally:
        await _purge(engine, rows)


# --- fix-wave III, task 4: moderation switches (tests only, RED by design) -------------------


class _SuperAllow(_Allow):
    """Permission stub of a superuser (the global moderation switch is superuser only)."""

    async def get_snapshot(self, actor: int) -> object:
        return SimpleNamespace(is_superuser=True)


class _Recorder(TenantLogPublisher):
    """The REAL publisher over the REAL outbox, recording every ``publish`` call."""

    def __init__(self, broker: Any) -> None:
        super().__init__(broker)
        self.calls: list[dict[str, Any]] = []

    async def publish(self, session: Any, **kwargs: Any) -> bool:
        self.calls.append(kwargs)
        return await super().publish(session, **kwargs)


async def test_shop_moderation_flag_switch_reaches_outbox(
    engine: AsyncEngine, clean_db: AsyncEngine
) -> None:
    """Fix-wave III (4): the shop moderation flag switch writes ONE ``settings_change`` into the
    REAL ``tenant.logs`` outbox; a repeated switch to the same state writes nothing."""
    from contextlib import suppress

    outbox = build_outbox_broker(engine)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = Tenant(name="FW4 shop", slug=f"fw4-{uuid4().hex[:8]}")
        owner = User(telegram_user_id=next(_IDS), telegram_user_name="owner", is_superuser=True)
        session.add_all([tenant, owner])
        await session.commit()
        session.add(TenantLogChannel(tenant_id=tenant.id, stream="ops", chat_id=CHAT_ID))
        await session.commit()
        admin = TenantAdminService(
            session,
            _Allow(),  # type: ignore[arg-type]
            tenant_log=TenantLogPublisher(outbox),
        )
        await admin.set_requires_moderation(owner.telegram_user_id, tenant.id, True)
        with suppress(Exception):
            await admin.set_requires_moderation(owner.telegram_user_id, tenant.id, True)
    rows = await _tenant_events(engine, tenant.id)
    try:
        moderation = [
            env
            for _, env in rows
            if env["type"] == "settings_change"
            and "requires_moderation" in env["payload"].get("changes", {})
        ]
        assert len(moderation) == 1
        event = moderation[0]
        assert event["stream"] == "ops"
        assert event["payload"]["changes"]["requires_moderation"] == {
            "before": False,
            "after": True,
        }
        assert event["payload"]["actor_display"].startswith("@owner")
    finally:
        await _purge(engine, rows)


async def test_global_moderation_switch_reaches_every_active_shop(
    engine: AsyncEngine, clean_db: AsyncEngine
) -> None:
    """Fix-wave III (4): the global moderation switch publishes ONE event per ACTIVE shop (with
    an ``ops`` channel and without one); the REAL outbox keeps the shops with a channel."""
    outbox = build_outbox_broker(engine)
    rec = _Recorder(outbox)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        with_channel = Tenant(name="FW4 A", slug=f"fw4a-{uuid4().hex[:8]}")
        without_channel = Tenant(name="FW4 B", slug=f"fw4b-{uuid4().hex[:8]}")
        inactive = Tenant(name="FW4 off", slug=f"fw4c-{uuid4().hex[:8]}", is_active=False)
        owner = User(telegram_user_id=next(_IDS), telegram_user_name="owner", is_superuser=True)
        session.add_all([with_channel, without_channel, inactive, owner])
        await session.commit()
        session.add(TenantLogChannel(tenant_id=with_channel.id, stream="ops", chat_id=CHAT_ID))
        await session.commit()
        service = SystemSettingsService(session, _SuperAllow(), tenant_log=rec)  # type: ignore[arg-type]
        await service.set_global_requires_moderation(owner.telegram_user_id, True)
    assert sorted(call["tenant_id"] for call in rec.calls) == sorted(
        [with_channel.id, without_channel.id]
    )
    for call in rec.calls:
        assert call["stream"] == LogStream.OPS
        assert call["event_type"] is TenantLogEventType.SETTINGS_CHANGE
        assert call["payload"]["changes"]["global_requires_moderation"]["after"] is True
        assert call["payload"]["actor_display"].startswith("@owner")
    rows = await _tenant_events(engine, with_channel.id)
    try:
        events = [
            env
            for _, env in rows
            if "global_requires_moderation" in env["payload"].get("changes", {})
        ]
        assert len(events) == 1 and events[0]["type"] == "settings_change"
    finally:
        await _purge(engine, rows)
    assert await _tenant_events(engine, without_channel.id) == []
