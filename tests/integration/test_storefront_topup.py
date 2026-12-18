"""Integration tests of the storefront top-up flow (task-09 + fix-wave).

Real feed_update against PostgreSQL; the BTCPay adapter is a fake injected via
``topup.build_provider`` (real BTCPay calls are forbidden). Covers presets,
manual amount input (D22), customer-scoped status check (D13) and the
in-flight guard (D21).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import structlog
from aiogram import Bot, Dispatcher
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from app.modules.billing import topup as topup_module
from app.modules.billing.models import Balance, Payment
from app.modules.billing.providers.base import (
    InvoiceData,
    InvoiceInfo,
    ProviderRejectedError,
)
from app.modules.billing.topup import PaymentSettingsService
from app.modules.bot_manager.models import Customer
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.storefront.presentation.tg_client import catalog as storefront_catalog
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


async def _seed(session: AsyncSession, *, is_open: bool = True) -> SimpleNamespace:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, is_store_open=is_open))
    customer = Customer(tenant_id=tenant.id, telegram_user_id=USER.id)
    session.add(customer)
    await session.flush()
    await PaymentSettingsService(session).upsert(
        tenant.id,
        url="https://btcpay.example",
        store_id="store1",
        api_key="secret",
        fee_percent=Decimal("0"),
        is_enabled=True,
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


async def test_topup_flow_invoice_and_status(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()

    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите сумму пополнения" in edits[-1].text

    await _feed(dispatcher, bot, "sf:topupamt:100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "https://pay/checkout" in sends[-1].text
    payment = (await session.scalars(select(Payment))).one()
    assert payment.status == "PENDING" and payment.amount == Decimal("100.00")

    await _feed(dispatcher, bot, f"sf:topupchk:{payment.id.hex}", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Баланс пополнен" in sends[-1].text
    assert await session.scalar(select(Balance.amount)) == Decimal("100.00")


async def test_topup_pending_status(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session)
    fake = FakeProvider("New")
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:100", seed.tenant_id)
    payment = (await session.scalars(select(Payment))).one()
    await _feed(dispatcher, bot, f"sf:topupchk:{payment.id.hex}", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Ожидает оплаты" in sends[-1].text
    assert await session.scalar(select(Balance.amount)) is None


async def test_manual_amount_input(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    await _feed(dispatcher, bot, "sf:topupinput", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Введите сумму" in sends[-1].text
    await _feed_text(dispatcher, bot, "250,50", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "https://pay/checkout" in sends[-1].text
    payment = (await session.scalars(select(Payment))).one()
    assert payment.amount == Decimal("250.50")


async def test_manual_amount_out_of_range(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    await _feed(dispatcher, bot, "sf:topupinput", seed.tenant_id)
    await _feed_text(dispatcher, bot, "999999", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "от 1 до 100000" in sends[-1].text
    assert await session.scalar(select(Payment.id)) is None


async def test_topup_check_foreign_customer_not_found(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:100", seed.tenant_id)
    payment = (await session.scalars(select(Payment))).one()
    # another customer's telegram id checks the same payment uuid
    other = User(id=92002, is_bot=False, first_name="other")
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=other.id, type="private"),
        from_user=other,
        text="экран",
    )
    update = Update(
        update_id=9,
        callback_query=CallbackQuery(
            id="cb",
            from_user=other,
            chat_instance="ci",
            data=f"sf:topupchk:{payment.id.hex}",
            message=message,
        ),
    )
    await dispatcher.feed_update(
        bot, update, bot_id=BOT_ID, telegram_bot_id=777001, tenant_id=seed.tenant_id
    )
    sends = _only(bot, SendMessage)
    assert sends and "Платёж не найден" in sends[-1].text


async def test_topup_in_flight_guard(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    storefront_catalog._IN_FLIGHT.add((BOT_ID, USER.id, "topup"))
    try:
        await _feed(dispatcher, bot, "sf:topupamt:100", seed.tenant_id)
    finally:
        storefront_catalog._IN_FLIGHT.discard((BOT_ID, USER.id, "topup"))
    sends = _only(bot, SendMessage)
    assert sends and "уже обрабатывается" in sends[-1].text
    assert await session.scalar(select(Payment.id)) is None


async def test_topup_closed_store_menu(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session, is_open=False)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, seed.tenant_id)
    from aiogram.methods import AnswerCallbackQuery

    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Недоступно."


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-5", "0"])
async def test_manual_amount_non_finite_or_out_of_range(
    session_factory: Any,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    redis_client: Any,
    bad: str,
) -> None:
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    await _feed(dispatcher, bot, "sf:topupinput", seed.tenant_id)
    await _feed_text(dispatcher, bot, bad, seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "от 1 до 100000" in sends[-1].text
    assert await session.scalar(select(Payment.id)) is None


async def test_manual_input_ttl_expires(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    await _feed(dispatcher, bot, "sf:topupinput", seed.tenant_id)
    key = f"topup:input:{BOT_ID}:{seed.customer_id}"
    assert await redis_client.exists(key) == 1
    ttl = await redis_client.ttl(key)
    assert 0 < ttl <= 300
    await redis_client.delete(key)  # simulate TTL expiry
    await _feed_text(dispatcher, bot, "100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert not any("Инвойс создан" in s.text for s in sends)
    assert await session.scalar(select(Payment.id)) is None


async def test_manual_input_cancelled_by_menu(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    await _feed(dispatcher, bot, "sf:topupinput", seed.tenant_id)
    key = f"topup:input:{BOT_ID}:{seed.customer_id}"
    assert await redis_client.exists(key) == 1
    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, seed.tenant_id)
    assert await redis_client.exists(key) == 0
    await _feed_text(dispatcher, bot, "100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert not any("Инвойс создан" in s.text for s in sends)
    assert await session.scalar(select(Payment.id)) is None


async def test_manual_input_one_shot_getdel(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, redis_client: Any
) -> None:
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, redis_client), _bot()
    await _feed(dispatcher, bot, "sf:topupinput", seed.tenant_id)
    await _feed_text(dispatcher, bot, "100", seed.tenant_id)
    await _feed_text(dispatcher, bot, "100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sum("Инвойс создан" in s.text for s in sends) == 1
    assert await session.scalar(select(func.count()).select_from(Payment)) == 1


class _BrokenRedis:
    async def set(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis is down")

    async def getdel(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis is down")

    async def exists(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis is down")

    async def delete(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis is down")


class _BrokenGetdel(_BrokenRedis):
    async def set(self, *args: Any, **kwargs: Any) -> Any:
        return True

    async def exists(self, *args: Any, **kwargs: Any) -> Any:
        return 1


async def test_redis_failure_on_prompt_is_fail_closed(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiogram.methods import AnswerCallbackQuery

    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, _BrokenRedis()), _bot()
    await _feed(dispatcher, bot, "sf:topupinput", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Попробуйте позже."
    sends = _only(bot, SendMessage)
    assert not any("Введите сумму" in s.text for s in sends)


async def test_redis_failure_on_amount_is_fail_closed(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory, _BrokenGetdel()), _bot()
    await _feed(dispatcher, bot, "sf:topupinput", seed.tenant_id)
    await _feed_text(dispatcher, bot, "100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and sends[-1].text == "Попробуйте позже."
    assert await session.scalar(select(Payment.id)) is None


class _RejectingProvider(FakeProvider):
    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        raise ProviderRejectedError("BTCPay HTTP 400")


async def test_topup_create_under_real_begin_wrapper(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F15 regression: ``_do_topup`` under a real ``session_factory.begin()``."""
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "https://pay/checkout" in sends[-1].text
    payment = (await session.scalars(select(Payment))).one()
    assert payment.checkout_url == "https://pay/checkout"
    assert not payment.external_id.startswith("pending:")


async def test_topup_provider_rejection_under_real_begin_wrapper(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F15 regression: a provider refusal is stored as FAILED and reported to the user."""
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: _RejectingProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Не удалось создать инвойс" in sends[-1].text
    payment = (await session.scalars(select(Payment))).one()
    assert payment.status == "FAILED"
    assert payment.raw_payload is not None
    assert "BTCPay HTTP 400" in payment.raw_payload["error"]


async def test_topup_check_paid_under_real_begin_wrapper(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F15 regression: «Проверить оплату» credits the balance under a real ``begin()``."""
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:100", seed.tenant_id)
    payment = (await session.scalars(select(Payment))).one()
    await _feed(dispatcher, bot, f"sf:topupchk:{payment.id.hex}", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Баланс пополнен" in sends[-1].text
    assert await session.scalar(select(Balance.amount)) == Decimal("100.00")


class _BoomCreateProvider(FakeProvider):
    """Fails outside the ``ProviderError`` contract on invoice creation (F15, TP-3.1)."""

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        raise RuntimeError("boom-create")


class _BoomCheckProvider(FakeProvider):
    """Invoice creation works, the status check fails outside ``ProviderError`` (TP-3.3)."""

    async def get_invoice(self, external_id: str) -> InvoiceInfo:
        raise RuntimeError("boom-check")


async def test_topup_unexpected_provider_failure_is_reported(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TP-3.1: a non-provider exception is logged with its stack and answered, not silent."""
    seed = await _seed(session)
    monkeypatch.setattr(
        topup_module, "build_provider", lambda settings, **kw: _BoomCreateProvider()
    )
    dispatcher, bot = _dispatcher(session_factory), _bot()
    with capture_logs() as logs:
        monkeypatch.setattr(storefront_catalog, "_log", structlog.get_logger("test.topup"))
        await _feed(dispatcher, bot, "sf:topupamt:100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and sends[-1].text == "Не удалось создать инвойс, попробуйте позже."
    assert [
        entry for entry in logs if entry["event"] == "topup_create_failed" and entry["exc_info"]
    ]
    payment = (await session.scalars(select(Payment))).one()
    assert payment.status == "PENDING" and payment.checkout_url is None
    assert payment.external_id.startswith("pending:")


async def test_topup_check_expired_invoice_is_finalized(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TP-3.2 (strict factory): ``mark_final`` persists EXPIRED, nothing is credited."""
    seed = await _seed(session)
    monkeypatch.setattr(
        topup_module, "build_provider", lambda settings, **kw: FakeProvider("Expired")
    )
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:100", seed.tenant_id)
    payment = (await session.scalars(select(Payment))).one()
    await _feed(dispatcher, bot, f"sf:topupchk:{payment.id.hex}", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and sends[-1].text == "Инвойс истёк. Создайте новый."
    status = await session.scalar(select(Payment.status).where(Payment.id == payment.id))
    assert status == "EXPIRED"
    assert await session.scalar(select(Balance.amount)) is None


async def test_topup_check_unexpected_failure_is_reported(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TP-3.3: a non-provider failure of the status check is logged with its stack and answered."""
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: _BoomCheckProvider())
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:100", seed.tenant_id)
    payment = (await session.scalars(select(Payment))).one()
    with capture_logs() as logs:
        monkeypatch.setattr(storefront_catalog, "_log", structlog.get_logger("test.topup"))
        await _feed(dispatcher, bot, f"sf:topupchk:{payment.id.hex}", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and sends[-1].text == "Попробуйте позже."
    assert [
        entry for entry in logs if entry["event"] == "topup_confirm_failed" and entry["exc_info"]
    ]
    assert await session.scalar(select(Balance.amount)) is None
    status = await session.scalar(select(Payment.status).where(Payment.id == payment.id))
    assert status == "PENDING"
