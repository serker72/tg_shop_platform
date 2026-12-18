"""Integration tests of the gateway choice + Redis in-flight guard (task-01a).

Real feed_update against PostgreSQL; the provider is a fake injected via
``topup.build_provider`` (real API calls are forbidden). The in-flight guard
runs on the real test Redis (DB15), including the fail-closed path.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing import topup as topup_module
from app.modules.billing.models import Payment
from app.modules.billing.providers.base import InvoiceData, InvoiceInfo
from app.modules.billing.topup import BinancePlatformService, PaymentSettingsService
from app.modules.bot_manager.models import Customer
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.storefront.presentation.tg_client.catalog import build_catalog_router
from app.modules.storefront.presentation.tg_client.keyboards import SF_TOPUP_CALLBACK
from app.modules.storefront.presentation.tg_client.router import build_client_router

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.2", "S-III.2")]

USER = User(id=91001, is_bot=False, first_name="buyer", language_code="ru")
PRIVATE = Chat(id=USER.id, type="private")
BOT_ID = uuid4()


class FakeProvider:
    def __init__(self, status: str = "Settled") -> None:
        self.status = status
        self.last_amount = Decimal("100.00")
        self.last_currency = "RUB"

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        self.last_amount = amount
        self.last_currency = currency
        return InvoiceData(external_id=f"inv-{payment_id}", checkout_url="https://pay/checkout")

    async def get_invoice(self, external_id: str) -> InvoiceInfo:
        normalized = {"Settled": "PAID", "New": "PENDING", "Expired": "EXPIRED"}[self.status]
        return InvoiceInfo(
            status=normalized,
            amount=self.last_amount,
            currency=self.last_currency,
            paid_amount=self.last_amount,
            raw={"status": self.status},
        )


async def _seed(
    session: AsyncSession,
    *,
    providers: tuple[str, ...] = ("btcpay",),
    disabled: tuple[str, ...] = (),
) -> SimpleNamespace:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, is_store_open=True))
    customer = Customer(tenant_id=tenant.id, telegram_user_id=USER.id)
    session.add(customer)
    await session.flush()
    for provider in providers:
        await PaymentSettingsService(session).upsert(
            tenant.id,
            provider,
            url=(
                "https://btcpay.example"
                if provider == "btcpay"
                else "https://testnet-pay.crypt.bot/api"
            ),
            store_id="store1",
            api_key="secret",
            fee_percent=Decimal("0"),
            is_enabled=provider not in disabled,
        )
    await session.flush()
    return SimpleNamespace(tenant_id=tenant.id, customer_id=customer.id)


def _dispatcher(session_factory: Any, redis: Any = None) -> Dispatcher:
    """Routers wired to the real factory: ``()`` and ``begin()`` are both real (F15, TP-2)."""
    dispatcher = Dispatcher(disable_fsm=True)
    factory = cast(Any, session_factory)
    dispatcher.include_router(build_client_router(factory, None, default_timezone="UTC"))
    dispatcher.include_router(build_catalog_router(factory, None, redis=redis))
    return dispatcher


def _bot() -> Any:
    return AsyncMock()


async def _feed(dispatcher: Dispatcher, bot: Bot, data: str, tenant_id: UUID) -> None:
    message = Message(
        message_id=1, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text="экран"
    )
    update = Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb", from_user=USER, chat_instance="ci", data=data, message=message
        ),
    )
    await dispatcher.feed_update(
        bot, update, bot_id=BOT_ID, telegram_bot_id=777001, tenant_id=tenant_id
    )


async def _feed_text(dispatcher: Dispatcher, bot: Bot, text: str, tenant_id: UUID) -> None:
    message = Message(message_id=3, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text=text)
    update = Update(update_id=3, message=message)
    await dispatcher.feed_update(
        bot, update, bot_id=BOT_ID, telegram_bot_id=777001, tenant_id=tenant_id
    )


def _only(bot: Any, cls: type) -> list[Any]:
    return [
        call.args[0] for call in bot.await_args_list if call.args and isinstance(call.args[0], cls)
    ]


async def test_gateway_choice_then_cryptobot_payment(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session, providers=("btcpay", "cryptobot"))
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()

    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите способ пополнения" in edits[-1].text
    buttons = [
        button.callback_data for row in edits[-1].reply_markup.inline_keyboard for button in row
    ]
    assert "sf:topupgw:btcpay" in buttons and "sf:topupgw:cryptobot" in buttons

    await _feed(dispatcher, bot, "sf:topupgw:cryptobot", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите сумму пополнения" in edits[-1].text

    await _feed(dispatcher, bot, "sf:topupamt:cryptobot:100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "https://pay/checkout" in sends[-1].text
    payment = (await session.scalars(select(Payment))).one()
    assert payment.provider == "cryptobot" and payment.amount == Decimal("100.00")
    check_button = sends[-1].reply_markup.inline_keyboard[0][0]
    assert check_button.callback_data == f"sf:topupchk:cryptobot:{payment.id.hex}"
    assert len(check_button.callback_data.encode()) <= 64

    await _feed(dispatcher, bot, f"sf:topupchk:cryptobot:{payment.id.hex}", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Баланс пополнен" in sends[-1].text


async def test_single_gateway_skips_choice(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session, providers=("cryptobot",))
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите сумму пополнения" in edits[-1].text
    assert "Выберите способ пополнения" not in edits[-1].text
    buttons = [
        button.callback_data for row in edits[-1].reply_markup.inline_keyboard for button in row
    ]
    assert "sf:topupamt:cryptobot:100" in buttons


async def test_forged_disabled_gateway_rejected(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session, providers=("btcpay", "cryptobot"), disabled=("cryptobot",))
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, "sf:topupgw:cryptobot", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Недоступно."
    edits = _only(bot, EditMessageText)
    assert not edits


async def test_unknown_provider_callback_ignored(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session, providers=("cryptobot",))
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:binance:100", seed.tenant_id)
    await _feed(dispatcher, bot, "sf:topupgw:binance", seed.tenant_id)
    assert await session.scalar(select(Payment.id)) is None
    sends = _only(bot, SendMessage)
    assert not any("Инвойс создан" in s.text for s in sends)


async def test_manual_input_with_cryptobot_provider(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    seed = await _seed(session, providers=("btcpay", "cryptobot"))
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    await _feed(dispatcher, bot, "sf:topupinput:cryptobot", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Введите сумму" in sends[-1].text
    await _feed_text(dispatcher, bot, "250,50", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "https://pay/checkout" in sends[-1].text
    payment = (await session.scalars(select(Payment))).one()
    assert payment.provider == "cryptobot" and payment.amount == Decimal("250.50")


async def test_topupchk_provider_mismatch_not_found(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session, providers=("cryptobot",))
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:cryptobot:100", seed.tenant_id)
    payment = (await session.scalars(select(Payment))).one()
    await _feed(dispatcher, bot, f"sf:topupchk:btcpay:{payment.id.hex}", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Платёж не найден" in sends[-1].text


async def test_no_gateway_create_rejected_server_side(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session, providers=())
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите сумму пополнения" in edits[-1].text
    await _feed(dispatcher, bot, "sf:topupamt:btcpay:100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and sends[-1].text == "Пополнение сейчас недоступно."
    assert await session.scalar(select(Payment.id)) is None


async def test_inflight_redis_guard_blocks_other_worker(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    seed = await _seed(session, providers=("cryptobot",))
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    key = f"topup:inflight:{BOT_ID}:{seed.customer_id}"
    # another worker replica already holds the guard
    await redis_client.set(key, "1", ex=120)
    try:
        await _feed(dispatcher, bot, "sf:topupamt:cryptobot:100", seed.tenant_id)
        sends = _only(bot, SendMessage)
        assert sends and "уже обрабатывается" in sends[-1].text
        assert await session.scalar(select(Payment.id)) is None
        # the foreign lock must NOT be released by this worker
        assert await redis_client.exists(key) == 1
    finally:
        await redis_client.delete(key)


async def test_inflight_guard_ttl_and_release(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    seed = await _seed(session, providers=("cryptobot",))
    key = f"topup:inflight:{BOT_ID}:{seed.customer_id}"

    class GuardCheckingProvider(FakeProvider):
        async def create_invoice(
            self, amount: Decimal, currency: str, *, payment_id: str
        ) -> InvoiceData:
            # the guard is held DURING the provider call, with the spec TTL
            assert await redis_client.exists(key) == 1
            ttl = await redis_client.ttl(key)
            assert 0 < ttl <= 120
            return await super().create_invoice(amount, currency, payment_id=payment_id)

    monkeypatch.setattr(
        topup_module, "build_provider", lambda settings, **kw: GuardCheckingProvider()
    )
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:cryptobot:100", seed.tenant_id)
    assert (await session.scalars(select(Payment))).one().provider == "cryptobot"
    # released on completion
    assert await redis_client.exists(key) == 0


class _BrokenRedis:
    async def set(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis is down")

    async def getdel(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis is down")

    async def exists(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis is down")

    async def delete(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis is down")


async def test_inflight_redis_failure_fail_closed(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session, providers=("cryptobot",))
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, _BrokenRedis()), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:cryptobot:100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and sends[-1].text == "Попробуйте позже."
    assert await session.scalar(select(Payment.id)) is None


async def test_inflight_release_keeps_foreign_lock(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    """fix-1 TP1: compare-and-delete never removes a lock re-taken by another worker."""
    seed = await _seed(session, providers=("cryptobot",))
    key = f"topup:inflight:{BOT_ID}:{seed.customer_id}"

    class LockStealingProvider(FakeProvider):
        async def create_invoice(
            self, amount: Decimal, currency: str, *, payment_id: str
        ) -> InvoiceData:
            # another worker re-takes the lock while this one is in flight
            await redis_client.set(key, "foreign-token", ex=120)
            return await super().create_invoice(amount, currency, payment_id=payment_id)

    monkeypatch.setattr(
        topup_module, "build_provider", lambda settings, **kw: LockStealingProvider()
    )
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    try:
        await _feed(dispatcher, bot, "sf:topupamt:cryptobot:100", seed.tenant_id)
        assert (await session.scalars(select(Payment))).one().provider == "cryptobot"
        # the foreign lock survives our ownership-checked release
        assert await redis_client.get(key) == b"foreign-token"
    finally:
        await redis_client.delete(key)


async def test_input_prompt_last_choice_wins(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    """fix-1 TP2: plain SET - switching the provider over a live marker works."""
    seed = await _seed(session, providers=("btcpay", "cryptobot"))
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    await _feed(dispatcher, bot, "sf:topupinput:btcpay", seed.tenant_id)
    await _feed(dispatcher, bot, "sf:topupinput:cryptobot", seed.tenant_id)
    key = f"topup:input:{BOT_ID}:{seed.customer_id}"
    assert await redis_client.get(key) == b"cryptobot"
    ttl = await redis_client.ttl(key)
    assert 0 < ttl <= 300
    await _feed_text(dispatcher, bot, "100", seed.tenant_id)
    payment = (await session.scalars(select(Payment))).one()
    assert payment.provider == "cryptobot"


async def test_binance_row_shown_after_01b(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """task-01b: binance is supported now - the enabled row gets a button
    (fix-1: the platform fiat rate must be configured for the shop currency)."""
    seed = await _seed(session, providers=("btcpay", "cryptobot"))
    await PaymentSettingsService(session).upsert(
        seed.tenant_id, "binance", api_key="k", fee_percent=Decimal("0"), is_enabled=True
    )
    await BinancePlatformService(session).upsert(
        api_key="K", api_secret="S", is_enabled=True, fiat_rates={"RUB": "1", "EUR": "1"}
    )
    await session.flush()
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите способ пополнения" in edits[-1].text
    buttons = [
        button.callback_data for row in edits[-1].reply_markup.inline_keyboard for button in row
    ]
    assert "sf:topupgw:binance" in buttons
    assert "sf:topupgw:btcpay" in buttons and "sf:topupgw:cryptobot" in buttons


async def test_two_supported_with_binance_shows_choice(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """task-01b: cryptobot+binance = two supported gateways -> choice screen."""
    seed = await _seed(session, providers=("cryptobot",))
    await PaymentSettingsService(session).upsert(
        seed.tenant_id, "binance", api_key="k", fee_percent=Decimal("0"), is_enabled=True
    )
    await BinancePlatformService(session).upsert(
        api_key="K", api_secret="S", is_enabled=True, fiat_rates={"RUB": "1", "EUR": "1"}
    )
    await session.flush()
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите способ пополнения" in edits[-1].text
    buttons = [
        button.callback_data for row in edits[-1].reply_markup.inline_keyboard for button in row
    ]
    assert "sf:topupgw:cryptobot" in buttons and "sf:topupgw:binance" in buttons


async def test_legacy_marker_value_one(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    """Legacy marker value "1" (pre-01a messages) still means btcpay."""
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    await redis_client.set(f"topup:input:{BOT_ID}:{seed.customer_id}", "1", ex=300)
    await _feed_text(dispatcher, bot, "100", seed.tenant_id)
    payment = (await session.scalars(select(Payment))).one()
    assert payment.provider == "btcpay" and payment.amount == Decimal("100.00")
