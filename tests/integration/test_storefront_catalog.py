"""Integration tests of the client-bot storefront (task-07): navigation through real
``feed_update`` updates with ``bot_id``/``tenant_id`` kwargs against PostgreSQL, the
store gate, hidden inactive/deleted/unpublished entities, unlimited availability,
tenant isolation, forged callbacks and the buy/top-up stubs.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageText, SendMessage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    Chat,
    Message,
    PhotoSize,
    Update,
    User,
)
from sqlalchemy.ext.asyncio import AsyncSession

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
from app.modules.storefront.presentation.tg_client import catalog as storefront_catalog
from app.modules.storefront.presentation.tg_client.catalog import build_catalog_router
from app.modules.storefront.presentation.tg_client.keyboards import (
    SF_BUY_PREFIX,
    SF_PRODUCT_PREFIX,
    SF_SECTION_PREFIX,
    SF_SECTIONS_CALLBACK,
    SF_SECTIONS_PAGE_PREFIX,
    SF_SUBCATEGORY_PREFIX,
    SF_TOPUP_CALLBACK,
    welcome_keyboard,
)
from app.modules.storefront.presentation.tg_client.router import build_client_router
from app.shared_kernel.domain.storage import StorageObjectNotFoundError

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.1", "R-III.4", "S-III.4")]

USER = User(id=91001, is_bot=False, first_name="buyer", language_code="ru")
PRIVATE = Chat(id=USER.id, type="private")
GROUP = Chat(id=-100777, type="supergroup")
BOT_ID = uuid4()


@pytest.fixture(autouse=True)
def _clear_file_id_cache() -> Any:
    storefront_catalog._FILE_IDS.clear()
    yield
    storefront_catalog._FILE_IDS.clear()


async def _shop(
    session: AsyncSession,
    *,
    is_open: bool = True,
    active: bool = True,
    language: str | None = None,
) -> UUID:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}", is_active=active)
    session.add(tenant)
    await session.flush()
    session.add(
        TenantSettings(tenant_id=tenant.id, is_store_open=is_open, default_language_code=language)
    )
    await session.flush()
    return tenant.id


async def _seed(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    override: Decimal | None = None,
    is_unlimited: bool = False,
    items: int = 1,
    published: bool = True,
    description: str = "Описание",
    media_key: str = "catalog/cards/photo.jpg",
) -> SimpleNamespace:
    section = Section(tenant_id=tenant_id, name_i18n={"ru": "Книги"})
    session.add(section)
    await session.flush()
    category = Category(tenant_id=tenant_id, section_id=section.id, name_i18n={"ru": "Категория"})
    session.add(category)
    await session.flush()
    subcategory = Subcategory(tenant_id=tenant_id, name_i18n={"ru": "Подкатегория"})
    session.add(subcategory)
    await session.flush()
    session.add(
        CategorySubcategory(
            category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant_id
        )
    )
    product = Product(
        tenant_id=tenant_id,
        name_i18n={"ru": "Товар"},
        description_i18n={"ru": description},
        price_rub=Decimal("10.00"),
        price_usd=Decimal("1.00"),
        price_eur=Decimal("1.00"),
        is_unlimited=is_unlimited,
        media={"card_photo": media_key},
    )
    session.add(product)
    await session.flush()
    placement = ProductPlacement(
        tenant_id=tenant_id,
        product_id=product.id,
        subcategory_id=subcategory.id,
        price_override_rub=override,
    )
    session.add(placement)
    await session.flush()
    for _ in range(items):
        session.add(
            ProductItem(
                tenant_id=tenant_id,
                product_id=product.id,
                media_type="photo",
                media={"files": [{"key": "catalog/items/x.jpg", "kind": "photo"}]},
                is_published=published,
                status="AVAILABLE",
            )
        )
    await session.flush()
    return SimpleNamespace(
        section=section,
        category=category,
        subcategory=subcategory,
        product=product,
        placement=placement,
    )


def _dispatcher(session_factory: Any, storage: Any = None) -> Dispatcher:
    """Routers wired to the real factory: ``()`` and ``begin()`` are both real (F15, TP-W2)."""
    dispatcher = Dispatcher(disable_fsm=True)
    dispatcher.include_router(
        build_catalog_router(cast(Any, session_factory), None, storage=storage)
    )
    return dispatcher


def _bot() -> Any:
    mock = AsyncMock()
    mock.send_photo.return_value = SimpleNamespace(
        photo=[SimpleNamespace(file_id="FILE-1")], message_id=77
    )
    return mock


async def _feed(
    dispatcher: Dispatcher, bot: Bot, update: Update, tenant_id: UUID, **extra: Any
) -> None:
    await dispatcher.feed_update(
        bot, update, bot_id=BOT_ID, telegram_bot_id=777001, tenant_id=tenant_id, **extra
    )


def _command_update(text: str = "/catalog", chat: Chat = PRIVATE) -> Update:
    return Update(
        update_id=1,
        message=Message(message_id=1, date=datetime.now(UTC), chat=chat, from_user=USER, text=text),
    )


def _callback_update(data: str, *, photo: bool = False) -> Update:
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=PRIVATE,
        from_user=USER,
        text="экран",
        photo=(
            [PhotoSize(file_id="f", file_unique_id="u", width=10, height=10)] if photo else None
        ),
    )
    return Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb", from_user=USER, chat_instance="ci", data=data, message=message
        ),
    )


def _methods(bot: Any) -> list[Any]:
    return [call.args[0] for call in bot.await_args_list if call.args]


def _only(bot: Any, cls: type) -> list[Any]:
    """Bot calls of one aiogram method type (untyped to keep mypy from narrowing)."""
    return [m for m in _methods(bot) if isinstance(m, cls)]


def _has_button(markup: Any, text: str) -> bool:
    return any(button.text == text for row in markup.inline_keyboard for button in row)


def _button_data(markup: Any, text: str) -> str:
    for row in markup.inline_keyboard:
        for button in row:
            if button.text == text:
                return str(button.callback_data or "")
    raise AssertionError(f"button {text!r} not found")


def _button_texts(markup: Any) -> list[str]:
    return [button.text for row in markup.inline_keyboard for button in row]


async def test_navigation_sections_to_card(session_factory: Any, session: AsyncSession) -> None:
    tenant_id = await _shop(session)
    seed = await _seed(session, tenant_id, override=Decimal("5.00"))
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage), _bot()

    await _feed(dispatcher, bot, _command_update(), tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Каталог" in sends[0].text
    data = _button_data(sends[0].reply_markup, "Книги")
    assert data == f"{SF_SECTION_PREFIX}{seed.section.id.hex}:1"

    await _feed(dispatcher, bot, _callback_update(data), tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Категории" in edits[-1].text
    data = _button_data(edits[-1].reply_markup, "Категория")

    await _feed(dispatcher, bot, _callback_update(data), tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Подкатегории" in edits[-1].text
    data = _button_data(edits[-1].reply_markup, "Подкатегория")

    await _feed(dispatcher, bot, _callback_update(data), tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Позиции" in edits[-1].text
    data = _button_data(edits[-1].reply_markup, "Товар")
    assert data == f"{SF_PRODUCT_PREFIX}{seed.placement.id.hex}"

    await _feed(dispatcher, bot, _callback_update(data), tenant_id)
    bot.send_photo.assert_awaited_once()
    caption = bot.send_photo.await_args.kwargs["caption"]
    # override price wins over the base 10.00; shop currency; finite availability
    assert "5.00" in caption and "RUB" in caption and "Доступно: 1" in caption
    markup = bot.send_photo.await_args.kwargs["reply_markup"]
    assert _button_data(markup, "Купить") == f"{SF_BUY_PREFIX}{seed.placement.id.hex}"
    # B2: the card passes its placement, the window «Назад» returns to the card.
    assert (
        _button_data(markup, "Пополнить баланс") == f"{SF_TOPUP_CALLBACK}:p:{seed.placement.id.hex}"
    )
    storage.get.assert_awaited_once_with("catalog/cards/photo.jpg")


async def test_card_photo_file_id_cached_per_bot(
    session_factory: Any, session: AsyncSession
) -> None:
    tenant_id = await _shop(session)
    seed = await _seed(session, tenant_id)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage), _bot()
    data = f"{SF_PRODUCT_PREFIX}{seed.placement.id.hex}"
    await _feed(dispatcher, bot, _callback_update(data), tenant_id)
    await _feed(dispatcher, bot, _callback_update(data), tenant_id)
    assert bot.send_photo.await_count == 2
    storage.get.assert_awaited_once()  # second send reuses the cached file_id
    assert bot.send_photo.await_args.args[1] == "FILE-1"


async def test_back_from_card_replaces_photo_message(
    session_factory: Any, session: AsyncSession
) -> None:
    tenant_id = await _shop(session)
    seed = await _seed(session, tenant_id)
    dispatcher, bot = _dispatcher(session_factory), _bot()
    data = f"{SF_SUBCATEGORY_PREFIX}{seed.subcategory.id.hex}:1"
    await _feed(dispatcher, bot, _callback_update(data, photo=True), tenant_id)
    methods = _methods(bot)
    assert any(isinstance(m, DeleteMessage) for m in methods)
    sends = _only(bot, SendMessage)
    assert sends and "Позиции" in sends[-1].text
    assert not any(isinstance(m, EditMessageText) for m in methods)


async def test_inactive_deleted_and_unpublished_are_hidden(
    session_factory: Any, session: AsyncSession
) -> None:
    tenant_id = await _shop(session)
    # fix-wave III task 3: one live unit keeps the seed branch visible; the hidden
    # rows below must not be the reason it disappears.
    seed = await _seed(session, tenant_id, items=1)
    session.add_all(
        [
            Section(tenant_id=tenant_id, name_i18n={"ru": "Скрытый"}, is_active=False),
            Section(tenant_id=tenant_id, name_i18n={"ru": "Удалённый"}, is_deleted=True),
        ]
    )
    hidden_product = Product(
        tenant_id=tenant_id,
        name_i18n={"ru": "Неактивный товар"},
        price_rub=Decimal("1.00"),
        price_usd=Decimal("1.00"),
        price_eur=Decimal("1.00"),
        is_active=False,
    )
    session.add(hidden_product)
    await session.flush()
    hidden_placement = ProductPlacement(
        tenant_id=tenant_id,
        product_id=hidden_product.id,
        subcategory_id=seed.subcategory.id,
    )
    session.add(hidden_placement)
    # an unpublished unit does not count towards availability
    session.add(
        ProductItem(
            tenant_id=tenant_id,
            product_id=seed.product.id,
            media_type="photo",
            media={"files": [{"key": "k", "kind": "photo"}]},
            is_published=False,
            status="AVAILABLE",
        )
    )
    await session.flush()
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage), _bot()

    await _feed(dispatcher, bot, _command_update(), tenant_id)
    sends = _only(bot, SendMessage)
    assert _button_texts(sends[0].reply_markup) == [
        "Книги",
        "В меню",
        "🔎 Поиск",
    ]  # F12 + task-01h search

    data = f"{SF_SUBCATEGORY_PREFIX}{seed.subcategory.id.hex}:1"
    await _feed(dispatcher, bot, _callback_update(data), tenant_id)
    edits = _only(bot, EditMessageText)
    assert _button_texts(edits[-1].reply_markup) == ["Товар", "Назад"]

    await _feed(
        dispatcher, bot, _callback_update(f"{SF_PRODUCT_PREFIX}{seed.placement.id.hex}"), tenant_id
    )
    caption = bot.send_photo.await_args.kwargs["caption"]
    assert "Доступно: 1" in caption  # the unpublished unit is not counted
    assert _has_button(bot.send_photo.await_args.kwargs["reply_markup"], "Купить")

    # the card of the inactive product is not opened either
    await _feed(
        dispatcher,
        bot,
        _callback_update(f"{SF_PRODUCT_PREFIX}{hidden_placement.id.hex}"),
        tenant_id,
    )
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Недоступно."


async def test_placement_sort_order_then_created_at_order(
    session_factory: Any, session: AsyncSession
) -> None:
    """BF1 (D5): lower ``sort_order`` goes first whatever the placement age; equal sort
    orders keep ``created_at`` (older first)."""
    tenant_id = await _shop(session)
    seed = await _seed(session, tenant_id, items=1)  # fix-wave III task 3: units keep it visible
    base = datetime(2026, 1, 1, tzinfo=UTC)
    seed.placement.sort_order = 5  # the oldest placement goes last
    seed.placement.created_at = base
    for name, hours in (("Второй", 1), ("Третий", 2)):
        product = Product(
            tenant_id=tenant_id,
            name_i18n={"ru": name},
            price_rub=Decimal("10.00"),
            price_usd=Decimal("1.00"),
            price_eur=Decimal("1.00"),
        )
        session.add(product)
        await session.flush()
        session.add(
            ProductItem(
                tenant_id=tenant_id,
                product_id=product.id,
                media_type="photo",
                media={"files": [{"key": "k", "kind": "photo"}]},
                is_published=True,
                status="AVAILABLE",
            )
        )
        session.add(
            ProductPlacement(
                tenant_id=tenant_id,
                product_id=product.id,
                subcategory_id=seed.subcategory.id,
                sort_order=0,
                created_at=base + timedelta(hours=hours),
            )
        )
    await session.flush()
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage), _bot()

    await _feed(dispatcher, bot, _command_update(), tenant_id)
    await _feed(
        dispatcher,
        bot,
        _callback_update(f"{SF_SUBCATEGORY_PREFIX}{seed.subcategory.id.hex}:1"),
        tenant_id,
    )
    edits = _only(bot, EditMessageText)
    assert _button_texts(edits[-1].reply_markup) == ["Второй", "Третий", "Товар", "Назад"]


@pytest.mark.parametrize(("items", "present"), [(0, False), (1, True)])
async def test_unlimited_availability(
    session_factory: Any, session: AsyncSession, items: int, present: bool
) -> None:
    tenant_id = await _shop(session)
    seed = await _seed(session, tenant_id, is_unlimited=True, items=items)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage), _bot()
    await _feed(
        dispatcher, bot, _callback_update(f"{SF_PRODUCT_PREFIX}{seed.placement.id.hex}"), tenant_id
    )
    if present:
        caption = bot.send_photo.await_args.kwargs["caption"]
        markup = bot.send_photo.await_args.kwargs["reply_markup"]
        assert "В наличии" in caption
        assert _has_button(markup, "Купить")
    else:
        # fix-wave III task 3: an unlimited product without a live unit is hidden like any other
        answers = _only(bot, AnswerCallbackQuery)
        assert answers and answers[-1].text == "Недоступно."
        assert bot.send_photo.await_count == 0


@pytest.mark.parametrize("closed", ["store", "tenant"])
async def test_storefront_gate(session_factory: Any, session: AsyncSession, closed: str) -> None:
    tenant_id = await _shop(session, is_open=closed != "store", active=closed != "tenant")
    await _seed(session, tenant_id)
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, _command_update(), tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and sends[0].text == "Магазин закрыт."
    await _feed(dispatcher, bot, _callback_update("sf:open"), tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Недоступно."


async def test_foreign_tenant_and_forged_callbacks(
    session_factory: Any, session: AsyncSession
) -> None:
    first = await _shop(session)
    second = await _shop(session)
    await _seed(session, first)
    foreign = await _seed(session, second)
    dispatcher, bot = _dispatcher(session_factory), _bot()

    # a foreign section id never opens for the caller's tenant
    data = f"{SF_SECTION_PREFIX}{foreign.section.id.hex}:1"
    await _feed(dispatcher, bot, _callback_update(data), first)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Недоступно."

    # malformed id / page are rejected or clamped server-side, never crash
    await _feed(dispatcher, bot, _callback_update("sf:s:zzz:1"), first)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers[-1].text == "Недоступно."
    await _feed(dispatcher, bot, _callback_update(f"{SF_SECTIONS_PAGE_PREFIX}999"), first)
    edits = _only(bot, EditMessageText)
    assert edits and "Каталог" in edits[-1].text  # clamped to the only page


async def test_group_chat_is_ignored(session_factory: Any, session: AsyncSession) -> None:
    tenant_id = await _shop(session)
    await _seed(session, tenant_id)
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, _command_update(chat=GROUP), tenant_id)
    assert bot.await_args_list == []


async def test_buy_opens_quantity_and_topup_menu(
    session_factory: Any, session: AsyncSession
) -> None:
    """task-08 replaced the buy stub; task-09 replaced the top-up stub with a menu."""
    tenant_id = await _shop(session)
    seed = await _seed(session, tenant_id)
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(
        dispatcher, bot, _callback_update(f"{SF_BUY_PREFIX}{seed.placement.id.hex}"), tenant_id
    )
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите количество" in edits[-1].text
    await _feed(dispatcher, bot, _callback_update(SF_TOPUP_CALLBACK), tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers[-1].text == "Пополнение баланса"
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите сумму пополнения" in edits[-1].text


async def test_client_language_and_shop_default(
    session_factory: Any, session: AsyncSession
) -> None:
    tenant_id = await _shop(session, language="en")
    section = Section(tenant_id=tenant_id, name_i18n={"en": "Books", "ru": "Книги"})
    session.add(section)
    await session.flush()
    # fix-wave III task 3: a section without a purchasable product is hidden
    category = Category(tenant_id=tenant_id, section_id=section.id, name_i18n={"ru": "Кат"})
    session.add(category)
    await session.flush()
    subcategory = Subcategory(tenant_id=tenant_id, name_i18n={"ru": "Подкат"})
    session.add(subcategory)
    await session.flush()
    session.add(
        CategorySubcategory(
            category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant_id
        )
    )
    product = Product(tenant_id=tenant_id, name_i18n={"ru": "Товар"}, price_rub=Decimal("10.00"))
    session.add(product)
    await session.flush()
    session.add(
        ProductPlacement(tenant_id=tenant_id, product_id=product.id, subcategory_id=subcategory.id)
    )
    session.add(
        ProductItem(
            tenant_id=tenant_id,
            product_id=product.id,
            media_type="photo",
            media={"files": [{"key": f"catalog/items/{uuid4().hex}.jpg", "kind": "photo"}]},
            is_published=True,
            status="AVAILABLE",
        ),
    )
    await session.flush()
    dispatcher, bot = _dispatcher(session_factory), _bot()
    # client locale from the middleware kwargs wins
    await _feed(dispatcher, bot, _command_update(), tenant_id, client_locale="en")
    sends = _only(bot, SendMessage)
    assert _has_button(sends[-1].reply_markup, "Books")
    # no client locale -> DEFAULT_LOCALE ru content key
    await _feed(dispatcher, bot, _command_update(), tenant_id)
    sends = _only(bot, SendMessage)
    assert _has_button(sends[-1].reply_markup, "Книги")


async def test_menu_catalog_button_opens_sections(
    session_factory: Any, session: AsyncSession
) -> None:
    """The welcome-menu «Каталог» button leads to the storefront sections screen."""
    tenant_id = await _shop(session)
    await _seed(session, tenant_id)
    data = _button_data(welcome_keyboard(), "Каталог")
    assert data == SF_SECTIONS_CALLBACK
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, _callback_update(data), tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Каталог" in edits[-1].text
    assert _has_button(edits[-1].reply_markup, "Книги")


async def test_start_greeting_catalog_button_navigation(
    session_factory: Any, session: AsyncSession
) -> None:
    """End-to-end: /start greeting offers «Каталог»; clicking it opens the sections."""
    tenant_id = await _shop(session)
    await _seed(session, tenant_id)
    factory = cast(Any, session_factory)
    dispatcher = Dispatcher(disable_fsm=True)
    dispatcher.include_router(build_client_router(factory, None, default_timezone="UTC"))
    dispatcher.include_router(build_catalog_router(factory, None, storage=None))
    bot = _bot()
    # bot_id=None: customers.first_bot_id is a nullable FK to bots (no bot row in this test).
    await dispatcher.feed_update(
        bot, _command_update("/start"), bot_id=None, telegram_bot_id=777001, tenant_id=tenant_id
    )
    sends = _only(bot, SendMessage)
    assert sends and _has_button(sends[0].reply_markup, "Каталог")
    data = _button_data(sends[0].reply_markup, "Каталог")
    await _feed(dispatcher, bot, _callback_update(data), tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and _has_button(edits[-1].reply_markup, "Книги")


async def test_storage_error_falls_back_to_text(
    session_factory: Any, session: AsyncSession
) -> None:
    """F10: StorageError from storage.get -> text card, the handler never crashes."""
    tenant_id = await _shop(session)
    seed = await _seed(session, tenant_id)
    storage = AsyncMock()
    storage.get.side_effect = StorageObjectNotFoundError("gone")
    dispatcher, bot = _dispatcher(session_factory, storage), _bot()
    await _feed(
        dispatcher, bot, _callback_update(f"{SF_PRODUCT_PREFIX}{seed.placement.id.hex}"), tenant_id
    )
    bot.send_photo.assert_not_awaited()
    edits = _only(bot, EditMessageText)
    assert edits and "Цена: 10.00 RUB" in edits[-1].text
    assert "Доступно: 1" in edits[-1].text


async def test_stale_file_id_is_retried_with_bytes(
    session_factory: Any, session: AsyncSession
) -> None:
    """F3: a stale cached file_id is dropped and the send retried once with bytes."""
    tenant_id = await _shop(session)
    seed = await _seed(session, tenant_id)
    key = "catalog/cards/photo.jpg"
    storefront_catalog._FILE_IDS[(BOT_ID, key)] = "STALE"
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage), _bot()
    bot.send_photo.side_effect = [
        TelegramBadRequest(SendMessage(chat_id=1, text="x"), "Bad Request: wrong file identifier"),
        SimpleNamespace(photo=[SimpleNamespace(file_id="FILE-NEW")], message_id=78),
    ]
    await _feed(
        dispatcher, bot, _callback_update(f"{SF_PRODUCT_PREFIX}{seed.placement.id.hex}"), tenant_id
    )
    assert bot.send_photo.await_count == 2
    storage.get.assert_awaited_once_with(key)  # the retry fetched fresh bytes
    assert isinstance(bot.send_photo.await_args.args[1], BufferedInputFile)
    assert storefront_catalog._FILE_IDS[(BOT_ID, key)] == "FILE-NEW"


async def test_non_numeric_page_is_clamped(session_factory: Any, session: AsyncSession) -> None:
    tenant_id = await _shop(session)
    await _seed(session, tenant_id)
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(dispatcher, bot, _callback_update("sf:sec:abc"), tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Каталог" in edits[-1].text


async def test_long_description_fits_caption_and_text(
    session_factory: Any, session: AsyncSession
) -> None:
    """F1/F2: a 5000-char description never cuts price/stock nor exceeds TG limits."""
    tenant_id = await _shop(session)
    seed = await _seed(session, tenant_id, description="Я" * 5000)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage), _bot()
    data = f"{SF_PRODUCT_PREFIX}{seed.placement.id.hex}"
    await _feed(dispatcher, bot, _callback_update(data), tenant_id)
    caption = bot.send_photo.await_args.kwargs["caption"]
    assert len(caption) <= 1024
    assert "Цена: 10.00 RUB" in caption and "Доступно: 1" in caption and "…" in caption
    # text fallback (no storage) fits the 4096-char message limit as well
    dispatcher2, bot2 = _dispatcher(session_factory), _bot()
    await _feed(dispatcher2, bot2, _callback_update(data), tenant_id)
    text = _only(bot2, EditMessageText)[-1].text
    assert len(text) <= 4096
    assert "Цена: 10.00 RUB" in text and "Доступно: 1" in text


async def test_file_id_cache_evicts_fifo(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storefront_catalog, "_FILE_IDS_MAX", 1)
    tenant_id = await _shop(session)
    first = await _seed(session, tenant_id, media_key="catalog/cards/a.jpg")
    second = await _seed(session, tenant_id, media_key="catalog/cards/b.jpg")
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    dispatcher, bot = _dispatcher(session_factory, storage), _bot()
    await _feed(
        dispatcher, bot, _callback_update(f"{SF_PRODUCT_PREFIX}{first.placement.id.hex}"), tenant_id
    )
    await _feed(
        dispatcher,
        bot,
        _callback_update(f"{SF_PRODUCT_PREFIX}{second.placement.id.hex}"),
        tenant_id,
    )
    assert (BOT_ID, "catalog/cards/a.jpg") not in storefront_catalog._FILE_IDS
    assert (BOT_ID, "catalog/cards/b.jpg") in storefront_catalog._FILE_IDS


async def test_buy_and_topup_stubs_respect_the_gate(
    session_factory: Any, session: AsyncSession
) -> None:
    """F5: the stubs answer «Недоступно.» in a closed store, like every other screen."""
    tenant_id = await _shop(session, is_open=False)
    seed = await _seed(session, tenant_id)
    dispatcher, bot = _dispatcher(session_factory), _bot()
    await _feed(
        dispatcher, bot, _callback_update(f"{SF_BUY_PREFIX}{seed.placement.id.hex}"), tenant_id
    )
    await _feed(dispatcher, bot, _callback_update(SF_TOPUP_CALLBACK), tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert [a.text for a in answers] == ["Недоступно.", "Недоступно."]
