"""Integration tests of the storefront top-up flow (task-09, R-III.2).

Real feed_update against PostgreSQL; the BTCPay adapter is a fake injected via
``topup.build_provider`` (real BTCPay calls are forbidden in autotests).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing import topup as topup_module
from app.modules.billing.models import Balance, Payment
from app.modules.billing.providers.base import InvoiceData
from app.modules.billing.topup import PaymentSettingsService
from app.modules.bot_manager.models import Customer
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.storefront.presentation.tg_client.catalog import build_catalog_router
from app.modules.storefront.presentation.tg_client.keyboards import SF_TOPUP_CALLBACK
from app.modules.storefront.presentation.tg_client.router import build_client_router

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.2")]

USER = User(id=91001, is_bot=False, first_name="buyer", language_code="ru")
PRIVATE = Chat(id=USER.id, type="private")
BOT_ID = uuid4()


class FakeProvider:
    status = "Settled"

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        return InvoiceData(external_id=f"inv-{payment_id}", checkout_url="https://pay/checkout")

    async def get_status(self, external_id: str) -> str:
        return "PAID" if self.status == "Settled" else "PENDING"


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


async def _seed(session: AsyncSession) -> SimpleNamespace:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, is_store_open=True))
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


def _dispatcher(session: AsyncSession) -> Dispatcher:
    dispatcher = Dispatcher(disable_fsm=True)
    factory = cast(Any, _Factory(session))
    dispatcher.include_router(build_client_router(factory, None, default_timezone="UTC"))
    dispatcher.include_router(build_catalog_router(factory, None))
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


def _only(bot: Any, cls: type) -> list[Any]:
    return [
        call.args[0] for call in bot.await_args_list if call.args and isinstance(call.args[0], cls)
    ]


async def test_topup_flow_invoice_and_status(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(session)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings: FakeProvider())
    dispatcher, bot = _dispatcher(session), _bot()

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


async def test_topup_pending_status(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = await _seed(session)
    fake = FakeProvider()
    fake.status = "New"
    monkeypatch.setattr(topup_module, "build_provider", lambda settings: fake)
    dispatcher, bot = _dispatcher(session), _bot()
    await _feed(dispatcher, bot, "sf:topupamt:100", seed.tenant_id)
    payment = (await session.scalars(select(Payment))).one()
    await _feed(dispatcher, bot, f"sf:topupchk:{payment.id.hex}", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Ожидает оплаты" in sends[-1].text
    assert await session.scalar(select(Balance.amount)) is None
