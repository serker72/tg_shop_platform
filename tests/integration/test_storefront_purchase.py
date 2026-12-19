"""Integration tests of the purchase UI in the client bot (task-08 + fix-wave).

Real ``feed_update`` updates with ``bot_id``/``tenant_id`` kwargs against
PostgreSQL (savepoint session) and the test Redis: quantity choice, one-shot
confirmation token (double press, expiry, price change), success + media
delivery (StorageError / TelegramRetryAfter), insufficient funds -> top-up
offer, unlimited fixed quantity 1, server-side quantity cap, balance on the
profile screen.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from app.modules.billing.models import Balance, ledger_reference
from app.modules.billing.service import BalanceService
from app.modules.bot_manager.models import Customer
from app.modules.catalog.models import (
    Category,
    CategorySubcategory,
    Product,
    ProductItem,
    ProductPlacement,
    Section,
    Subcategory,
)
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.orders.models import Order
from app.modules.storefront.presentation.tg_client import catalog as storefront_catalog
from app.modules.storefront.presentation.tg_client.catalog import (
    _confirm_key,
    build_catalog_router,
)
from app.modules.storefront.presentation.tg_client.keyboards import (
    PROFILE_CALLBACK,
    SF_BUY_OK_PREFIX,
    SF_BUY_PREFIX,
    SF_BUY_QTY_PREFIX,
    SF_TOPUP_CALLBACK,
)
from app.modules.storefront.presentation.tg_client.router import build_client_router
from app.shared_kernel.domain.storage import StorageObjectNotFoundError

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.1", "S-III.1")]

USER = User(id=91001, is_bot=False, first_name="buyer", language_code="ru")
PRIVATE = Chat(id=USER.id, type="private")
BOT_ID = uuid4()


@pytest.fixture(autouse=True)
def _clear_caches() -> Any:
    storefront_catalog._FILE_IDS.clear()
    storefront_catalog._IN_FLIGHT.clear()
    yield
    storefront_catalog._FILE_IDS.clear()
    storefront_catalog._IN_FLIGHT.clear()


async def _seed(
    session: AsyncSession,
    *,
    items: int = 1,
    unlimited: bool = False,
    credit: str = "100.00",
) -> SimpleNamespace:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, is_store_open=True))
    section = Section(tenant_id=tenant.id, name_i18n={"ru": "Раздел"})
    session.add(section)
    await session.flush()
    category = Category(tenant_id=tenant.id, section_id=section.id, name_i18n={"ru": "Кат"})
    session.add(category)
    await session.flush()
    subcategory = Subcategory(tenant_id=tenant.id, name_i18n={"ru": "Подкат"})
    session.add(subcategory)
    await session.flush()
    session.add(
        CategorySubcategory(
            category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant.id
        )
    )
    product = Product(
        tenant_id=tenant.id,
        name_i18n={"ru": "Товар"},
        price_rub=Decimal("10.00"),
        price_usd=Decimal("1.00"),
        price_eur=Decimal("1.00"),
        is_unlimited=unlimited,
    )
    session.add(product)
    await session.flush()
    placement = ProductPlacement(
        tenant_id=tenant.id, product_id=product.id, subcategory_id=subcategory.id
    )
    session.add(placement)
    session.add_all(
        [
            ProductItem(
                tenant_id=tenant.id,
                product_id=product.id,
                media_type="photo",
                media={"files": [{"key": f"catalog/items/{n}.jpg", "kind": "photo"}]},
                is_published=True,
                status="AVAILABLE",
            )
            for n in range(items)
        ]
    )
    customer = Customer(tenant_id=tenant.id, telegram_user_id=USER.id)
    session.add(customer)
    await session.flush()
    if Decimal(credit) > 0:
        await BalanceService(session).append(
            tenant_id=tenant.id,
            customer_id=customer.id,
            entry_type="ADJUSTMENT",
            amount=Decimal(credit),
            currency="RUB",
            reference=ledger_reference("adjustment", uuid4()),
        )
    await session.flush()
    return SimpleNamespace(
        tenant_id=tenant.id,
        placement_id=placement.id,
        product_id=product.id,
        customer_id=customer.id,
    )


def _dispatcher(session_factory: Any, storage: Any = None, redis: Any = None) -> Dispatcher:
    """Routers wired to the real factory: ``()`` and ``begin()`` are both real (F15, TP-W2)."""
    dispatcher = Dispatcher(disable_fsm=True)
    factory = cast(Any, session_factory)
    dispatcher.include_router(build_client_router(factory, None, default_timezone="UTC"))
    dispatcher.include_router(build_catalog_router(factory, None, storage=storage, redis=redis))
    return dispatcher


def _bot() -> Any:
    mock = AsyncMock()
    mock.send_photo.return_value = SimpleNamespace(
        photo=[SimpleNamespace(file_id="FILE-1")], message_id=77
    )
    return mock


def _callback_update(data: str) -> Update:
    message = Message(
        message_id=1, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text="экран"
    )
    return Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb", from_user=USER, chat_instance="ci", data=data, message=message
        ),
    )


async def _feed(dispatcher: Dispatcher, bot: Bot, data: str, tenant_id: UUID) -> None:
    await dispatcher.feed_update(
        bot, _callback_update(data), bot_id=BOT_ID, telegram_bot_id=777001, tenant_id=tenant_id
    )


def _only(bot: Any, cls: type) -> list[Any]:
    return [
        call.args[0] for call in bot.await_args_list if call.args and isinstance(call.args[0], cls)
    ]


def _has_button(markup: Any, text: str) -> bool:
    return any(button.text == text for row in markup.inline_keyboard for button in row)


async def test_finite_purchase_flow_with_media_delivery(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    seed = await _seed(session, items=3)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage, redis_client), _bot()
    hex_id = seed.placement_id.hex

    await _feed(dispatcher, bot, f"{SF_BUY_PREFIX}{hex_id}", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите количество" in edits[-1].text
    assert _has_button(edits[-1].reply_markup, "2")

    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:2", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Подтвердите покупку" in edits[-1].text
    assert "Итого: 20.00 RUB" in edits[-1].text
    assert "Баланс: 100.00 RUB" in edits[-1].text
    assert _has_button(edits[-1].reply_markup, "Подтвердить")

    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:2", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Покупка выполнена!" in edits[-1].text
    assert "Остаток: 80.00 RUB" in edits[-1].text
    assert bot.send_photo.await_count == 2  # media of both purchased units
    assert await session.scalar(select(func.count()).select_from(Order)) == 1
    assert await session.scalar(select(Balance.amount)) == Decimal("80.00")
    sold = await session.scalar(
        select(func.count()).select_from(ProductItem).where(ProductItem.status == "SOLD")
    )
    assert sold == 2


async def test_purchase_success_marks_order_delivered(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """task-10 §7: a successful UI delivery sets orders.delivered_at."""
    seed = await _seed(session)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Покупка выполнена!" in edits[-1].text
    assert await session.scalar(select(Order.delivered_at)) is not None


async def test_insufficient_funds_offers_topup(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    seed = await _seed(session, credit="0")
    dispatcher, bot = _dispatcher(session_factory, None, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Недостаточно средств" in edits[-1].text
    assert _has_button(edits[-1].reply_markup, "Пополнить баланс")
    assert await session.scalar(select(func.count()).select_from(Order)) == 0


async def test_unlimited_confirms_quantity_one(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    seed = await _seed(session, unlimited=True)
    dispatcher, bot = _dispatcher(session_factory, None, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_PREFIX}{hex_id}", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Подтвердите покупку" in edits[-1].text
    assert "Количество: 1" in edits[-1].text
    assert not _has_button(edits[-1].reply_markup, "2")
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Покупка выполнена!" in edits[-1].text
    status = await session.scalar(select(ProductItem.status))
    assert status == "AVAILABLE"


async def test_double_press_is_deduped(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """Two real sequential confirmations: the one-shot token allows exactly one
    order/debit; the second callback finds no token (fix-wave A1/B1)."""
    seed = await _seed(session)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and "устарело или уже использовано" in (answers[-1].text or "")
    assert await session.scalar(select(func.count()).select_from(Order)) == 1
    assert await session.scalar(select(Balance.amount)) == Decimal("90.00")


async def test_token_expiry_rejects_purchase(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, None, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    key = _confirm_key(BOT_ID, seed.customer_id, seed.placement_id, 1)
    assert await redis_client.exists(key) == 1
    await redis_client.expire(key, 1)
    await asyncio.sleep(1.1)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and "устарело или уже использовано" in (answers[-1].text or "")
    assert await session.scalar(select(func.count()).select_from(Order)) == 0


async def test_price_change_requires_reconfirmation(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """Token carries the confirmed total; a price edit between screens rolls the
    purchase back and offers a fresh confirmation (fix-wave B6)."""
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, None, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    product = await session.get(Product, seed.product_id)
    assert product is not None
    product.price_rub = Decimal("15.00")
    await session.flush()
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Цена изменилась, подтвердите заново."
    edits = _only(bot, EditMessageText)
    assert edits and "Итого: 15.00 RUB" in edits[-1].text
    assert await session.scalar(select(func.count()).select_from(Order)) == 0
    # the re-confirmation carries the fresh total and succeeds
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Покупка выполнена!" in edits[-1].text
    assert await session.scalar(select(Balance.amount)) == Decimal("85.00")


async def test_delivery_storage_failure_keeps_payment_and_warns(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    seed = await _seed(session)
    storage = AsyncMock()
    storage.get.side_effect = StorageObjectNotFoundError("gone")
    dispatcher, bot = _dispatcher(session_factory, storage, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Оплата прошла, но товар не доставлен" in edits[-1].text
    assert "Покупка выполнена!" not in edits[-1].text
    # the money moved and the order exists despite the delivery failure
    assert await session.scalar(select(func.count()).select_from(Order)) == 1
    assert await session.scalar(select(Balance.amount)) == Decimal("90.00")
    # task-10 §7: the final delivery failure leaves delivered_at NULL for the scan.
    assert await session.scalar(select(Order.delivered_at)) is None


async def test_delivery_retry_after_is_slept_and_retried(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    seed = await _seed(session)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage, redis_client), _bot()
    bot.send_photo.side_effect = [
        TelegramRetryAfter(
            method=SendMessage(chat_id=1, text="x"),
            message="Too Many Requests: retry after 1",
            retry_after=1,
        ),
        SimpleNamespace(photo=[SimpleNamespace(file_id="FILE-2")], message_id=78),
    ]
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    assert bot.send_photo.await_count == 2
    edits = _only(bot, EditMessageText)
    assert edits and "Покупка выполнена!" in edits[-1].text


async def test_forged_quantity_is_rejected(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    seed = await _seed(session, items=1)
    dispatcher, bot = _dispatcher(session_factory, None, redis_client), _bot()
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{seed.placement_id.hex}:99", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Недоступно."


async def test_forged_confirm_quantity_over_cap_is_rejected(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """Server-side cap (fix-wave B4): qty=1000 in a forged sf:buyok is refused."""
    seed = await _seed(session, items=1)
    dispatcher, bot = _dispatcher(session_factory, None, redis_client), _bot()
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{seed.placement_id.hex}:1000", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Недоступно."
    assert await session.scalar(select(func.count()).select_from(Order)) == 0


async def test_profile_shows_balance(session_factory: Any, session: AsyncSession) -> None:
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, PROFILE_CALLBACK, seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Баланс: 100.00 RUB" in edits[-1].text


async def test_topup_remains_stub(session_factory: Any, session: AsyncSession) -> None:
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Пополнение баланса"
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите сумму пополнения" in edits[-1].text


async def test_stale_confirm_cannot_buy_at_new_price(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """fix-wave 2 (TP): SETNX keeps the first token; a second confirm screen with a
    new price must not let the old sf:buyok buy at the new price."""
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, None, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    product = await session.get(Product, seed.product_id)
    assert product is not None
    product.price_rub = Decimal("15.00")
    await session.flush()
    # second confirm screen: SETNX refuses, the old token (10.00) stays
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Итого: 15.00 RUB" in edits[-1].text
    # the stale callback hits the 10.00 token -> price_changed, no purchase
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Цена изменилась, подтвердите заново."
    assert await session.scalar(select(func.count()).select_from(Order)) == 0
    assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    # the re-confirmation (slot freed by GETDEL) carries 15.00 and succeeds
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Покупка выполнена!" in edits[-1].text
    assert await session.scalar(select(func.count()).select_from(Order)) == 1
    assert await session.scalar(select(Balance.amount)) == Decimal("85.00")


class _BrokenRedis:
    async def set(self, *args: Any, **kwargs: Any) -> bool:
        raise RedisError("redis is down")

    async def exists(self, *args: Any) -> int:
        raise RedisError("redis is down")

    async def getdel(self, *args: Any) -> None:
        raise RedisError("redis is down")


async def test_redis_failure_is_fail_closed(session_factory: Any, session: AsyncSession) -> None:
    """fix-wave 2: RedisError on the token paths -> clear UX message, no debit."""
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, None, _BrokenRedis()), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Покупка не удалась, попробуйте позже."
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Покупка не удалась, попробуйте позже."
    assert await session.scalar(select(func.count()).select_from(Order)) == 0
    assert await session.scalar(select(Balance.amount)) == Decimal("100.00")


async def test_confirm_rerender_refreshes_matching_token_ttl(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """W5 п.15в: a busy slot with the SAME total gets expire-only TTL refresh;
    a foreign total is never extended or overwritten (task-08 invariant)."""
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, None, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    key = _confirm_key(BOT_ID, seed.customer_id, seed.placement_id, 1)
    await redis_client.expire(key, 5)
    assert 0 < await redis_client.ttl(key) <= 5
    # re-render of the confirm screen: same total -> TTL refreshed, value intact
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    assert await redis_client.ttl(key) > 5
    raw = await redis_client.get(key)
    assert (raw.decode() if isinstance(raw, bytes) else str(raw)) == "10.00"
    # a foreign total in the slot: neither overwritten nor extended
    await redis_client.set(key, "99.00")
    await redis_client.expire(key, 5)
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    raw = await redis_client.get(key)
    assert (raw.decode() if isinstance(raw, bytes) else str(raw)) == "99.00"
    assert 0 < await redis_client.ttl(key) <= 5


async def test_delivery_retry_after_then_stale_file_id_recovers_with_fresh_bytes(
    session_factory: Any, session: AsyncSession, redis_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W5 п.17а: cached file_id -> RetryAfter -> sleep -> stale file_id
    (TelegramAPIError) -> pop -> fresh bytes -> success, the cache is updated.

    The unlimited product is bought twice: both deliveries hit the SAME storage
    key, so the per-(bot, key) file_id cache actually participates.
    """
    seed = await _seed(session, unlimited=True)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage, redis_client), _bot()
    hex_id = seed.placement_id.hex
    # first purchase fills the per-bot file_id cache
    await _feed(dispatcher, bot, f"{SF_BUY_PREFIX}{hex_id}", seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    media_key = "catalog/items/0.jpg"
    assert storage.get.await_count == 1
    assert storefront_catalog._FILE_IDS[(BOT_ID, media_key)] == "FILE-1"
    storage.get.reset_mock()
    # W5-fix B6: no real ~1s sleep; the RetryAfter value itself stays production-true
    sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)  # catalog.asyncio IS asyncio
    bot.send_photo.side_effect = [
        TelegramRetryAfter(
            method=SendMessage(chat_id=1, text="x"),
            message="Too Many Requests: retry after 1",
            retry_after=1,
        ),
        TelegramBadRequest(
            method=SendMessage(chat_id=1, text="x"),
            message="Bad Request: wrong file identifier",
        ),
        SimpleNamespace(photo=[SimpleNamespace(file_id="FILE-3")], message_id=79),
    ]
    await _feed(dispatcher, bot, f"{SF_BUY_PREFIX}{hex_id}", seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    assert bot.send_photo.await_count == 4  # 1 (first buy) + 3 (retry chain)
    assert storage.get.await_count == 1  # fresh bytes fetched exactly once
    edits = _only(bot, EditMessageText)
    assert edits and "Покупка выполнена!" in edits[-1].text
    assert storefront_catalog._FILE_IDS[(BOT_ID, media_key)] == "FILE-3"
    assert sleeps == [1]  # RetryAfter honoured without a real sleep


async def test_delivery_stale_file_id_exhaustion_warns(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """W5 п.17а: after tried_fresh is spent, a second TelegramAPIError on fresh
    bytes ends the delivery with the purchase_delivery_failed warning.

    Unlimited product (same storage key for both purchases); qty 1 per buy.
    """
    seed = await _seed(session, unlimited=True)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_PREFIX}{hex_id}", seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    bot.send_photo.side_effect = TelegramBadRequest(
        method=SendMessage(chat_id=1, text="x"),
        message="Bad Request: wrong file identifier",
    )
    with capture_logs() as logs:
        await _feed(dispatcher, bot, f"{SF_BUY_PREFIX}{hex_id}", seed.tenant_id)
        await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    assert storage.get.await_count == 2  # initial upload + one fresh-bytes retry
    warnings = [entry for entry in logs if entry["event"] == "purchase_delivery_failed"]
    assert warnings and warnings[-1]["error_type"] == "TelegramBadRequest"
    edits = _only(bot, EditMessageText)
    assert edits and "Оплата прошла, но товар не доставлен" in edits[-1].text


async def test_text_filters_fail_open_on_redis_outage_prompts_fail_closed(
    session_factory: Any,
    session: AsyncSession,
) -> None:
    """W5 п.15б: RedisError in _awaiting_topup/_awaiting_txid -> silent filter
    (warning log, no spam answer); the prompt button stays fail-closed."""
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, None, _BrokenRedis()), _bot()
    update = Update(
        update_id=3,
        message=Message(
            message_id=2, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text="привет"
        ),
    )
    with capture_logs() as logs:
        await dispatcher.feed_update(
            bot, update, bot_id=BOT_ID, telegram_bot_id=777001, tenant_id=seed.tenant_id
        )
    sent = _only(bot, SendMessage)
    assert all("Попробуйте позже" not in (method.text or "") for method in sent)
    assert any(entry["event"] == "topup_input_filter_redis_failed" for entry in logs)
    # W5-fix A6: the txid filter logs its own fail-open event as well
    assert any(entry["event"] == "topup_txid_filter_redis_failed" for entry in logs)
    # the explicit prompt button still answers with a clear fail-closed message
    await _feed(dispatcher, bot, "sf:topupinput", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Попробуйте позже."


async def test_delivery_loop_exhaustion_after_stale_pop_warns(
    session_factory: Any, session: AsyncSession, redis_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W5-fix B3: RetryAfter x2, then TelegramAPIError on the cached file_id at
    the LAST attempt (pop + continue exhausts the loop) must still warn."""
    seed = await _seed(session, unlimited=True)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_PREFIX}{hex_id}", seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)  # catalog.asyncio IS asyncio
    bot.send_photo.side_effect = [
        TelegramRetryAfter(
            method=SendMessage(chat_id=1, text="x"),
            message="Too Many Requests: retry after 1",
            retry_after=1,
        ),
        TelegramRetryAfter(
            method=SendMessage(chat_id=1, text="x"),
            message="Too Many Requests: retry after 1",
            retry_after=1,
        ),
        TelegramBadRequest(
            method=SendMessage(chat_id=1, text="x"),
            message="Bad Request: wrong file identifier",
        ),
    ]
    with capture_logs() as logs:
        await _feed(dispatcher, bot, f"{SF_BUY_PREFIX}{hex_id}", seed.tenant_id)
        await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    warnings = [entry for entry in logs if entry["event"] == "purchase_delivery_failed"]
    assert warnings and warnings[-1]["error_type"] == "TelegramBadRequest"
    edits = _only(bot, EditMessageText)
    assert edits and "Оплата прошла, но товар не доставлен" in edits[-1].text


async def test_unknown_purchase_error_code_uses_unified_text(
    session_factory: Any, session: AsyncSession, redis_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W5-fix B5: an UNKNOWN DomainError code hits the else branch of
    _purchase_failure with the unified comma msgid."""
    from app.modules.orders.service import PurchaseService
    from app.shared_kernel.domain.exceptions import DomainError

    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, None, redis_client), _bot()
    hex_id = seed.placement_id.hex

    async def _boom(*_a: Any, **_k: Any) -> Any:
        raise DomainError("mystery", code="totally_unknown_code")

    monkeypatch.setattr(PurchaseService, "purchase", _boom)
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Покупка не удалась, попробуйте позже."
    assert await session.scalar(select(func.count()).select_from(Order)) == 0
    assert await session.scalar(select(Balance.amount)) == Decimal("100.00")


async def test_confirm_answers_before_media_delivery(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """F13: the callback is acknowledged before the first media send (no spinning button)."""
    from aiogram.methods import AnswerCallbackQuery

    seed = await _seed(session, items=1)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage, redis_client), _bot()
    hex_id = seed.placement_id.hex
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{hex_id}:1", seed.tenant_id)
    bot.reset_mock()
    await _feed(dispatcher, bot, f"{SF_BUY_OK_PREFIX}{hex_id}:1", seed.tenant_id)
    # ``bot.mock_calls`` keeps the global order of the parent call (``bot(...)`` with
    # the Telegram method) and the child calls (``bot.send_photo``) alike.
    steps = [
        "answer"
        if c.args and isinstance(c.args[0], AnswerCallbackQuery)
        else ("send_photo" if str(c).startswith("call.send_photo(") else "other")
        for c in bot.mock_calls
    ]
    assert steps.count("answer") == 1
    assert steps.index("answer") < steps.index("send_photo")
