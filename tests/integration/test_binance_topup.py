"""Integration tests of the Binance top-up flow (task-01b, mocks only).

Real commits on ``clean_db``; the provider is a fake (real SAPI calls are
forbidden - testnet.binance.vision has no /sapi/*). Covers the unique amount
tail, the GLOBAL txid claim across tenants, exact-match verification, hisrec
statuses, the quote TTL, partial UNIQUE indexes on real PG, encrypted platform
secrets, superuser-only platform settings and the client requisites/txid flow.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram import Dispatcher
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.modules.billing import topup as topup_module
from app.modules.billing.models import Balance, BalanceTransaction, Payment
from app.modules.billing.presentation.tg_master import platform as binance_platform
from app.modules.billing.providers.base import InvoiceInfo, ProviderRejectedError
from app.modules.billing.providers.binance import network_tail_step
from app.modules.billing.tasks import poll_pending_payments
from app.modules.billing.topup import (
    BinancePlatformService,
    BinanceTopupService,
    PaymentSettingsService,
)
from app.modules.bot_manager.models import Customer
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.models import AuditLog
from app.modules.storefront.presentation.tg_client.catalog import build_catalog_router
from app.modules.storefront.presentation.tg_client.keyboards import SF_TOPUP_CALLBACK
from app.modules.storefront.presentation.tg_client.router import build_client_router
from app.shared_kernel.domain.exceptions import DomainError, ValidationError
from app.shared_kernel.infrastructure.outbox import build_outbox_broker, outbox_messages

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.2")]

USER = User(id=91001, is_bot=False, first_name="buyer", language_code="ru")
PRIVATE = Chat(id=USER.id, type="private")
BOT_ID = uuid4()


class FakeBinance:
    """Mock of the platform Binance account (no real API calls)."""

    def __init__(self, price: str = "100000", memo: str = "") -> None:
        self.price = Decimal(price)
        self.address = "ACC-ADDR"
        self.memo = memo
        self.records: dict[str, dict[str, Any]] = {}

    async def get_price(self, coin: str) -> Decimal:
        return self.price

    async def get_deposit_address(self, coin: str, network: str) -> dict[str, Any]:
        return {"address": self.address, "tag": self.memo}

    async def find_deposit(self, txid: str) -> dict[str, Any] | None:
        return self.records.get(txid)

    async def get_invoice(self, external_id: str) -> InvoiceInfo:
        record = self.records.get(external_id)
        if record is None:
            raise ProviderRejectedError("Binance deposit not found")
        normalized = {0: "PENDING", 1: "PAID", 2: "FAILED", 6: "PAID", 7: "FAILED", 8: "FAILED"}[
            int(record["status"])
        ]
        return InvoiceInfo(status=normalized, raw=record)


@pytest.fixture
def maker(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


async def _seed(maker: async_sessionmaker[AsyncSession], *, fee: str = "0") -> SimpleNamespace:
    async with maker() as session:
        tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        session.add(TenantSettings(tenant_id=tenant.id, currency="RUB", is_store_open=True))
        customer = Customer(tenant_id=tenant.id, telegram_user_id=USER.id)
        session.add(customer)
        await session.flush()
        await PaymentSettingsService(session).upsert(
            tenant.id, "binance", fee_percent=Decimal(fee), is_enabled=True
        )
        await BinancePlatformService(session).upsert(
            api_key="PLATFORM-KEY",
            api_secret="PLATFORM-SECRET",
            is_enabled=True,
            fiat_rates={"RUB": "1", "EUR": "1"},
        )
        await session.commit()
        return SimpleNamespace(tenant_id=tenant.id, customer_id=customer.id)


async def _deposit(
    maker: async_sessionmaker[AsyncSession],
    seed: SimpleNamespace,
    fake: FakeBinance,
    monkeypatch: pytest.MonkeyPatch,
    *,
    amount: str = "100.00",
    coin: str = "BTC",
) -> Payment:
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)
    async with maker() as session:
        service = BinanceTopupService(
            session, outbox=build_outbox_broker(cast("Any", session.bind)), audit=SqlAuditLogger()
        )
        return await service.create_deposit(
            seed.tenant_id, seed.customer_id, Decimal(amount), coin, provider=fake
        )


async def _submit(
    maker: async_sessionmaker[AsyncSession],
    seed: SimpleNamespace,
    payment: Payment,
    fake: FakeBinance,
    txid: str,
) -> str:
    async with maker() as session:
        service = BinanceTopupService(
            session, outbox=build_outbox_broker(cast("Any", session.bind)), audit=SqlAuditLogger()
        )
        return await service.submit_txid(
            seed.tenant_id, seed.customer_id, payment.id, txid, provider=fake
        )


async def test_create_deposit_tail_and_requisites(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    assert payment.provider == "binance" and payment.status == "PENDING"
    assert payment.coin == "BTC" and payment.network == "BTC"
    assert payment.crypto_amount == Decimal("0.00100000")
    assert payment.external_id.startswith("pending:")
    assert payment.raw_payload is not None
    assert payment.raw_payload["address"] == "ACC-ADDR"
    assert payment.raw_payload["quote_ttl_minutes"] == 60


async def test_tail_unique_among_pending(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    first = await _deposit(maker, seed, fake, monkeypatch)
    second = await _deposit(maker, seed, fake, monkeypatch)
    assert first.crypto_amount != second.crypto_amount
    assert second.crypto_amount == cast(Decimal, first.crypto_amount) + network_tail_step("BTC")


async def test_txid_claim_and_credit(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["tx1"] = {
        "txId": "tx1",
        "coin": "BTC",
        "amount": str(payment.crypto_amount),
        "address": "ACC-ADDR",
        "status": 1,
    }
    assert await _submit(maker, seed, payment, fake, "tx1") == "paid"
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID" and row.external_id == "tx1"
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        ledger = (
            await session.scalars(
                select(BalanceTransaction).where(
                    BalanceTransaction.reference == f"payment:{payment.id}"
                )
            )
        ).all()
        assert len(ledger) == 1 and ledger[0].amount == Decimal("100.00")
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_duplicate_txid_second_tenant_rejected(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """GLOBAL claim: after tenant A credited tx1, tenant B cannot reuse it even
    with an identical free tail (partial UNIQUE provider+external_id)."""
    seed_a = await _seed(maker)
    seed_b = await _seed(maker)
    fake = FakeBinance()
    pay_a = await _deposit(maker, seed_a, fake, monkeypatch)
    fake.records["tx1"] = {
        "txId": "tx1",
        "coin": "BTC",
        "amount": str(pay_a.crypto_amount),
        "address": "ACC-ADDR",
        "status": 1,
    }
    assert await _submit(maker, seed_a, pay_a, fake, "tx1") == "paid"
    # A is PAID -> the tail is free again; B gets the SAME crypto_amount.
    pay_b = await _deposit(maker, seed_b, fake, monkeypatch)
    assert pay_b.crypto_amount == pay_a.crypto_amount
    assert await _submit(maker, seed_b, pay_b, fake, "tx1") == "already_used"
    async with maker() as session:
        row_b = await session.get(Payment, pay_b.id)
        assert row_b is not None and row_b.status == "PENDING"
        assert (
            await session.scalar(
                select(Balance.amount).where(Balance.tenant_id == seed_b.tenant_id)
            )
            is None
        )
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(pay_a.id))
        )


async def test_amount_mismatch_rejected(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["tx2"] = {
        "txId": "tx2",
        "coin": "BTC",
        "amount": "0.5",
        "address": "ACC-ADDR",
        "status": 1,
    }
    assert await _submit(maker, seed, payment, fake, "tx2") == "mismatch"
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PENDING"
        assert row.external_id.startswith("pending:")
        assert await session.scalar(select(func.count()).select_from(BalanceTransaction)) == 0


@pytest.mark.parametrize("status", [2, 7, 8])
async def test_hisrec_refusal_statuses(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txr"] = {
        "txId": "txr",
        "coin": "BTC",
        "amount": str(payment.crypto_amount),
        "address": "ACC-ADDR",
        "status": status,
    }
    assert await _submit(maker, seed, payment, fake, "txr") == "failed"
    async with maker() as session:
        assert (
            await session.scalar(select(Payment.status).where(Payment.id == payment.id)) == "FAILED"
        )


async def test_status_pending_then_poll_paid(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txp"] = {
        "txId": "txp",
        "coin": "BTC",
        "amount": str(payment.crypto_amount),
        "address": "ACC-ADDR",
        "status": 0,
    }
    assert await _submit(maker, seed, payment, fake, "txp") == "pending"
    fake.records["txp"]["status"] = 6  # credited but cannot withdraw -> PAID
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 1
    async with maker() as session:
        assert (
            await session.scalar(select(Payment.status).where(Payment.id == payment.id)) == "PAID"
        )
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_quote_ttl_expired_via_poll(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)

    def _no_http(settings: Any, **kw: Any) -> Any:
        raise AssertionError("HTTP must not be called for an expired quote")

    monkeypatch.setattr(topup_module, "build_provider", _no_http)
    async with maker() as session:
        await session.execute(
            update(Payment)
            .where(Payment.id == payment.id)
            .values(created_at=datetime.now(UTC) - timedelta(minutes=61))
        )
        await session.commit()
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 0
    async with maker() as session:
        assert (
            await session.scalar(select(Payment.status).where(Payment.id == payment.id))
            == "EXPIRED"
        )


async def test_schema_partial_indexes(clean_db: AsyncEngine) -> None:
    """The claim/tail indexes exist on real PG with the exact WHERE clauses."""
    async with clean_db.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE c.relname IN ('uq_payments_binance_txid', "
                    "'uq_payments_binance_pending_tail')"
                )
            )
        ).all()
    defs = {str(name): str(definition) for name, definition in rows}
    assert "UNIQUE" in defs["uq_payments_binance_txid"]
    assert "(provider, external_id)" in defs["uq_payments_binance_txid"]
    assert "WHERE (provider = 'binance'::text)" in defs["uq_payments_binance_txid"]
    assert "UNIQUE" in defs["uq_payments_binance_pending_tail"]
    assert "(coin, crypto_amount)" in defs["uq_payments_binance_pending_tail"]
    assert "provider = 'binance'::text" in defs["uq_payments_binance_pending_tail"]
    assert "status = 'PENDING'::text" in defs["uq_payments_binance_pending_tail"]


async def test_platform_secrets_encrypted(
    maker: async_sessionmaker[AsyncSession], clean_db: AsyncEngine
) -> None:
    await _seed(maker)
    async with clean_db.connect() as conn:
        raw = await conn.scalar(text("SELECT api_secret FROM platform_payment_settings"))
    assert raw is not None
    assert "PLATFORM-SECRET" not in raw and raw.startswith("gAAAA")
    async with maker() as session:
        row = await BinancePlatformService(session).get()
        assert row is not None and row.api_secret == "PLATFORM-SECRET"


async def test_platform_settings_superuser_only(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = BinancePlatformService(session)
    manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock())

    async def _resolve(manager: Any, cls: Any) -> Any:
        return service

    monkeypatch.setattr(binance_platform, "resolve", _resolve)
    monkeypatch.setattr(
        binance_platform, "snapshot_of", lambda m: SimpleNamespace(is_superuser=False)
    )
    data = await binance_platform.menu_getter(manager)
    assert data["can_edit"] is False
    await binance_platform.on_toggle(None, None, manager)
    assert await service.get() is None
    # superuser: real service writes work
    monkeypatch.setattr(
        binance_platform, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
    )
    await service.upsert(api_key="K", api_secret="S")
    await binance_platform.on_toggle(None, None, manager)
    row = await service.get()
    assert row is not None and row.is_enabled is True


class _Factory:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @asynccontextmanager
    async def _cm(self) -> Any:
        yield self._session

    def __call__(self) -> Any:
        return self._cm()

    def begin(self) -> Any:
        return self._cm()


def _dispatcher(session: AsyncSession, redis: Any = None) -> Dispatcher:
    dispatcher = Dispatcher(disable_fsm=True)
    factory = cast(Any, _Factory(session))
    dispatcher.include_router(build_client_router(factory, None, default_timezone="UTC"))
    dispatcher.include_router(build_catalog_router(factory, None, redis=redis))
    return dispatcher


async def _feed(dispatcher: Dispatcher, bot: Any, data: str, tenant_id: UUID) -> None:
    message = Message(
        message_id=1, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text="экран"
    )
    update_obj = Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb", from_user=USER, chat_instance="ci", data=data, message=message
        ),
    )
    await dispatcher.feed_update(
        bot, update_obj, bot_id=BOT_ID, telegram_bot_id=777001, tenant_id=tenant_id
    )


async def _feed_text(dispatcher: Dispatcher, bot: Any, text_value: str, tenant_id: UUID) -> None:
    message = Message(
        message_id=3, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text=text_value
    )
    update_obj = Update(update_id=3, message=message)
    await dispatcher.feed_update(
        bot, update_obj, bot_id=BOT_ID, telegram_bot_id=777001, tenant_id=tenant_id
    )


def _only(bot: Any, cls: type) -> list[Any]:
    return [
        call.args[0] for call in bot.await_args_list if call.args and isinstance(call.args[0], cls)
    ]


async def test_client_flow_requisites_warning_memo_txid(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, is_store_open=True))
    session.add(Customer(tenant_id=tenant.id, telegram_user_id=USER.id))
    await session.flush()
    await PaymentSettingsService(session).upsert(
        tenant.id, "binance", fee_percent=Decimal("0"), is_enabled=True
    )
    await BinancePlatformService(session).upsert(
        api_key="K", api_secret="S", is_enabled=True, fiat_rates={"RUB": "1"}
    )
    await session.flush()
    fake = FakeBinance(price="100", memo="MEMO1")
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)
    dispatcher, bot = _dispatcher(session, redis_client), AsyncMock()

    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, tenant.id)
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите сумму пополнения" in edits[-1].text

    await _feed(dispatcher, bot, "sf:topupamt:binance:100", tenant.id)
    sends = _only(bot, SendMessage)
    assert sends and "Выберите монету" in sends[-1].text

    await _feed(dispatcher, bot, "sf:topupcoin:XLM:100", tenant.id)
    sends = _only(bot, SendMessage)
    requisites = sends[-1].text
    assert "РОВНО" in requisites
    assert "Учитывайте комиссию на стороне отправителя" in requisites
    assert "ТОЧНОМ" in requisites
    assert "Memo (обязательно): MEMO1" in requisites
    assert "ACC-ADDR" in requisites and "Stellar" in requisites
    assert "USDT" in requisites  # variant A: the USDT equivalent is shown
    payment = (await session.scalars(select(Payment))).one()
    assert payment.coin == "XLM" and payment.network == "XLM"
    button = sends[-1].reply_markup.inline_keyboard[0][0]
    assert button.callback_data == f"sf:topuptxid:{payment.id.hex}"
    assert len(button.callback_data.encode()) <= 64

    await _feed(dispatcher, bot, f"sf:topuptxid:{payment.id.hex}", tenant.id)
    sends = _only(bot, SendMessage)
    assert sends and "Введите txid" in sends[-1].text
    fake.records["txX"] = {
        "txId": "txX",
        "coin": "XLM",
        "amount": str(payment.crypto_amount),
        "address": "ACC-ADDR",
        "status": 1,
    }
    await _feed_text(dispatcher, bot, "txX", tenant.id)
    sends = _only(bot, SendMessage)
    assert sends and "Баланс пополнен" in sends[-1].text
    assert await session.scalar(select(Balance.amount)) == Decimal("100.00")


async def test_rub_rate_ledger_credits_fiat(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """Variant A: 100 RUB at rate 100/USD, BTC 100000 USDT -> 0.00001000 BTC;
    the ledger credits exactly the fiat amount (100.00 RUB)."""
    seed = await _seed(maker)
    async with maker() as session:
        await BinancePlatformService(session).upsert(fiat_rates={"RUB": "100", "EUR": "1"})
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    assert payment.crypto_amount == Decimal("0.00001000")
    assert payment.raw_payload is not None
    assert payment.raw_payload["usdt_amount"] == "1.000000"
    assert payment.raw_payload["fiat_rate"] == "100"
    fake.records["txr"] = {
        "txId": "txr",
        "coin": "BTC",
        "amount": str(payment.crypto_amount),
        "address": "ACC-ADDR",
        "status": 1,
    }
    assert await _submit(maker, seed, payment, fake, "txr") == "paid"
    async with maker() as session:
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        ledger = (
            await session.scalars(
                select(BalanceTransaction).where(
                    BalanceTransaction.reference == f"payment:{payment.id}"
                )
            )
        ).all()
        assert len(ledger) == 1
        assert ledger[0].amount == Decimal("100.00") and ledger[0].currency == "RUB"
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_rate_missing_blocks_create(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    async with maker() as session:
        await BinancePlatformService(session).upsert(fiat_rates=None)
    fake = FakeBinance()
    with pytest.raises(DomainError) as exc:
        await _deposit(maker, seed, fake, monkeypatch)
    assert exc.value.code == "topup_disabled"


async def test_rate_missing_hides_gateway_button(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, currency="RUB", is_store_open=True))
    session.add(Customer(tenant_id=tenant.id, telegram_user_id=USER.id))
    await session.flush()
    await PaymentSettingsService(session).upsert(
        tenant.id, "binance", fee_percent=Decimal("0"), is_enabled=True
    )
    await BinancePlatformService(session).upsert(
        api_key="K", api_secret="S", is_enabled=True, fiat_rates=None
    )
    await session.flush()
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeBinance())
    dispatcher, bot = _dispatcher(session), AsyncMock()
    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, tenant.id)
    edits = _only(bot, EditMessageText)
    assert edits
    buttons = [
        button.callback_data for row in edits[-1].reply_markup.inline_keyboard for button in row
    ]
    assert not any("binance" in (data or "") for data in buttons)


async def test_rate_change_after_create_credits_frozen_fiat(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    async with maker() as session:
        await BinancePlatformService(session).upsert(fiat_rates={"RUB": "100"})
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    # The superuser changes the rate AFTER the payment was created.
    async with maker() as session:
        await BinancePlatformService(session).upsert(fiat_rates={"RUB": "200"})
    fake.records["txf"] = {
        "txId": "txf",
        "coin": "BTC",
        "amount": str(payment.crypto_amount),
        "address": "ACC-ADDR",
        "status": 1,
    }
    assert await _submit(maker, seed, payment, fake, "txf") == "paid"
    async with maker() as session:
        # the credit is the FROZEN fiat amount, not a re-rated one
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_rate_update_audit_and_validation(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _seed(maker)
    async with maker() as session:
        service = BinancePlatformService(session)
        await service.set_fiat_rate("RUB", Decimal("95.5"), actor=777)
        with pytest.raises(ValidationError):
            await service.set_fiat_rate("RUB", Decimal("0"), actor=777)
        with pytest.raises(ValidationError):
            await service.set_fiat_rate("RUB", Decimal("NaN"), actor=777)
    async with maker() as session:
        row = await BinancePlatformService(session).get()
        assert row is not None and row.fiat_rates == {"RUB": "95.5", "EUR": "1"}
        audit = (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "binance_fiat_rates_update")
            )
        ).all()
        assert len(audit) == 1
        assert audit[0].actor_id == 777
        assert audit[0].payload == {"currency": "RUB", "rate": "95.5"}


async def test_usdt_tail_coarse_step(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """USDT/TRC20 has 6 decimals: the tail step is 1e-6, not 1e-8."""
    seed = await _seed(maker)
    fake = FakeBinance(price="1")
    first = await _deposit(maker, seed, fake, monkeypatch, coin="USDT")
    second = await _deposit(maker, seed, fake, monkeypatch, coin="USDT")
    assert first.crypto_amount == Decimal("100.000000")
    assert second.crypto_amount == Decimal("100.000001")
    assert first.crypto_amount.as_tuple().exponent == -6
