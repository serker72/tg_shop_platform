"""task-10 §6 (F7): «Назад» keeps the level AND the page on every storefront level.

Real ``feed_update`` updates with ``bot_id``/``tenant_id`` kwargs against PostgreSQL
(savepoint session) and the real test Redis (REDIS_DB=15): pagination -> child ->
back returns to the same page; M2M last-path-wins; Redis down / expired TTL /
no Redis -> the legacy fallback (root / page 1).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from aiogram import Dispatcher
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    PhotoSize,
    Update,
    User,
)
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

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
from app.modules.storefront.presentation.tg_client.catalog import build_catalog_router
from app.modules.storefront.presentation.tg_client.keyboards import (
    SF_BUY_PREFIX,
    SF_CATEGORY_PREFIX,
    SF_MAILING_BACK_CALLBACK,
    SF_MAILING_CATEGORY_PREFIX,
    SF_MAILING_PRODUCT_PREFIX,
    SF_MAILING_SUBCATEGORY_PREFIX,
    SF_PRODUCT_PREFIX,
    SF_SECTION_PREFIX,
    SF_SECTIONS_CALLBACK,
    SF_SUBCATEGORY_PREFIX,
)

pytestmark = pytest.mark.integration

USER = User(id=91001, is_bot=False, first_name="buyer", language_code="ru")
PRIVATE = Chat(id=USER.id, type="private")
BOT_ID = uuid4()


async def _tenant(session: AsyncSession) -> SimpleNamespace:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, is_store_open=True))
    customer = Customer(tenant_id=tenant.id, telegram_user_id=USER.id)
    session.add(customer)
    await session.flush()
    return SimpleNamespace(tenant_id=tenant.id, customer_id=customer.id)


async def _seed(session: AsyncSession) -> SimpleNamespace:
    """9 sections; the last one has 9 categories; the last category links 9
    subcategories; the last subcategory holds 9 products - page 2 on every level."""
    base = await _tenant(session)
    tenant_id = base.tenant_id
    sections = []
    for i in range(9):
        section = Section(tenant_id=tenant_id, name_i18n={"ru": f"Раздел {i}"}, sort_order=i)
        session.add(section)
        sections.append(section)
    await session.flush()
    section = sections[-1]
    # fix-wave III task 3: a section without a purchasable product is hidden - every
    # section gets one so that the pagination under test keeps 9 visible sections
    for other in sections[:-1]:
        category = Category(tenant_id=tenant_id, section_id=other.id, name_i18n={"ru": "Кат"})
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
        product = Product(
            tenant_id=tenant_id, name_i18n={"ru": "Товар"}, price_rub=Decimal("10.00")
        )
        session.add(product)
        await session.flush()
        session.add(
            ProductPlacement(
                tenant_id=tenant_id, product_id=product.id, subcategory_id=subcategory.id
            )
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
    categories: list[Category] = []
    for i in range(9):
        category = Category(
            tenant_id=tenant_id,
            section_id=section.id,
            name_i18n={"ru": f"Кат {i}"},
            sort_order=i,
        )
        session.add(category)
        categories.append(category)
    await session.flush()
    category = categories[-1]
    # ... and so does every category (only the last one is filled by the seed below)
    for other_category in categories[:-1]:
        own = Subcategory(tenant_id=tenant_id, name_i18n={"ru": "Подкат"})
        session.add(own)
        await session.flush()
        session.add(
            CategorySubcategory(
                category_id=other_category.id, subcategory_id=own.id, tenant_id=tenant_id
            )
        )
        product = Product(
            tenant_id=tenant_id, name_i18n={"ru": "Товар"}, price_rub=Decimal("10.00")
        )
        session.add(product)
        await session.flush()
        session.add(
            ProductPlacement(tenant_id=tenant_id, product_id=product.id, subcategory_id=own.id)
        )
        session.add(
            ProductItem(
                tenant_id=tenant_id,
                product_id=product.id,
                media_type="photo",
                media={"files": [{"key": "catalog/items/x.jpg", "kind": "photo"}]},
                is_published=True,
                status="AVAILABLE",
            )
        )
        await session.flush()
    subcategories: list[Subcategory] = []
    for i in range(9):
        subcategory = Subcategory(
            tenant_id=tenant_id, name_i18n={"ru": f"Подкат {i}"}, sort_order=i
        )
        session.add(subcategory)
        subcategories.append(subcategory)
    await session.flush()
    for subcategory in subcategories:
        session.add(
            CategorySubcategory(
                category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant_id
            )
        )
    subcategory = subcategories[-1]
    # ... and every subcategory of the last category
    for other_subcategory in subcategories[:-1]:
        product = Product(
            tenant_id=tenant_id, name_i18n={"ru": "Товар"}, price_rub=Decimal("10.00")
        )
        session.add(product)
        await session.flush()
        session.add(
            ProductPlacement(
                tenant_id=tenant_id, product_id=product.id, subcategory_id=other_subcategory.id
            )
        )
        session.add(
            ProductItem(
                tenant_id=tenant_id,
                product_id=product.id,
                media_type="photo",
                media={"files": [{"key": "catalog/items/x.jpg", "kind": "photo"}]},
                is_published=True,
                status="AVAILABLE",
            )
        )
        await session.flush()
    placements = []
    for i in range(9):
        product = Product(
            tenant_id=tenant_id,
            name_i18n={"ru": f"Товар {i}"},
            price_rub=Decimal("10.00"),
            price_usd=Decimal("1.00"),
            price_eur=Decimal("1.00"),
        )
        session.add(product)
        await session.flush()
        placement = ProductPlacement(
            tenant_id=tenant_id,
            product_id=product.id,
            subcategory_id=subcategory.id,
            sort_order=i,
        )
        session.add(placement)
        session.add(
            ProductItem(
                tenant_id=tenant_id,
                product_id=product.id,
                media_type="photo",
                media={"files": [{"key": f"catalog/items/{uuid4().hex}.jpg", "kind": "photo"}]},
                is_published=True,
                status="AVAILABLE",
            )
        )
        placements.append(placement)
    await session.flush()
    return SimpleNamespace(
        tenant_id=tenant_id,
        customer_id=base.customer_id,
        section=section,
        category=category,
        subcategory=subcategory,
        placement=placements[-1],
    )


def _dispatcher(session_factory: Any, redis: Any = None, storage: Any = None) -> Dispatcher:
    """Routers wired to the real factory: ``()`` and ``begin()`` are both real (F15, TP-W2)."""
    dispatcher = Dispatcher(disable_fsm=True)
    dispatcher.include_router(
        build_catalog_router(cast(Any, session_factory), None, redis=redis, storage=storage)
    )
    return dispatcher


async def _feed(
    dispatcher: Dispatcher, bot: Any, data: str, tenant_id: Any, message: Message | None = None
) -> None:
    if message is None:
        message = Message(
            message_id=1, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text="экран"
        )
    update = Update(
        update_id=1,
        callback_query=CallbackQuery(
            id="cb", from_user=USER, chat_instance="ci", data=data, message=message
        ),
    )
    await dispatcher.feed_update(bot, update, bot_id=BOT_ID, tenant_id=tenant_id)


async def _command(dispatcher: Dispatcher, bot: Any, tenant_id: Any) -> None:
    update = Update(
        update_id=1,
        message=Message(
            message_id=1, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text="/catalog"
        ),
    )
    await dispatcher.feed_update(bot, update, bot_id=BOT_ID, tenant_id=tenant_id)


def _only(bot: Any, cls: type) -> list[Any]:
    return [
        call.args[0] for call in bot.await_args_list if call.args and isinstance(call.args[0], cls)
    ]


def _button_data(markup: Any, text: str) -> str:
    for row in markup.inline_keyboard:
        for button in row:
            if button.text == text:
                return str(button.callback_data or "")
    raise AssertionError(f"button {text!r} not found")


def _has_button(markup: Any, text: str) -> bool:
    return any(button.text == text for row in markup.inline_keyboard for button in row)


async def test_back_preserves_level_and_page_on_all_levels(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, redis_client), AsyncMock()
    tid = seed.tenant_id
    sec, cat, sub = seed.section.id.hex, seed.category.id.hex, seed.subcategory.id.hex

    await _command(dispatcher, bot, tid)
    assert _has_button(_only(bot, SendMessage)[-1].reply_markup, "Раздел 0")
    await _feed(dispatcher, bot, "sf:sec:2", tid)
    assert _has_button(_only(bot, EditMessageText)[-1].reply_markup, "Раздел 8")

    # sections page 2 -> categories: back keeps page 2
    await _feed(dispatcher, bot, f"{SF_SECTION_PREFIX}{sec}:1", tid)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _button_data(markup, "Назад") == "sf:sec:2"
    await _feed(dispatcher, bot, f"{SF_SECTION_PREFIX}{sec}:2", tid)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _has_button(markup, "Кат 8")
    assert _button_data(markup, "Назад") == "sf:sec:2"

    # categories page 2 -> subcategories
    await _feed(dispatcher, bot, f"{SF_CATEGORY_PREFIX}{cat}:1", tid)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _button_data(markup, "Назад") == f"{SF_SECTION_PREFIX}{sec}:2"
    await _feed(dispatcher, bot, f"{SF_CATEGORY_PREFIX}{cat}:2", tid)
    assert _has_button(_only(bot, EditMessageText)[-1].reply_markup, "Подкат 8")

    # subcategories page 2 -> products
    await _feed(dispatcher, bot, f"{SF_SUBCATEGORY_PREFIX}{sub}:1", tid)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _button_data(markup, "Назад") == f"{SF_CATEGORY_PREFIX}{cat}:2"
    await _feed(dispatcher, bot, f"{SF_SUBCATEGORY_PREFIX}{sub}:2", tid)
    assert _has_button(_only(bot, EditMessageText)[-1].reply_markup, "Товар 8")

    # products page 2 -> card: back returns to products page 2
    await _feed(dispatcher, bot, f"{SF_PRODUCT_PREFIX}{seed.placement.id.hex}", tid)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _button_data(markup, "Назад") == f"{SF_SUBCATEGORY_PREFIX}{sub}:2"

    # walk back up: every level keeps its page
    await _feed(dispatcher, bot, f"{SF_SUBCATEGORY_PREFIX}{sub}:2", tid)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _has_button(markup, "Товар 8")
    assert _button_data(markup, "Назад") == f"{SF_CATEGORY_PREFIX}{cat}:2"
    await _feed(dispatcher, bot, f"{SF_CATEGORY_PREFIX}{cat}:2", tid)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _has_button(markup, "Подкат 8")
    assert _button_data(markup, "Назад") == f"{SF_SECTION_PREFIX}{sec}:2"
    await _feed(dispatcher, bot, f"{SF_SECTION_PREFIX}{sec}:2", tid)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _has_button(markup, "Кат 8")
    assert _button_data(markup, "Назад") == "sf:sec:2"
    await _feed(dispatcher, bot, "sf:sec:2", tid)
    assert _has_button(_only(bot, EditMessageText)[-1].reply_markup, "Раздел 8")


async def test_m2m_subcategory_back_is_last_path_wins(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    base = await _tenant(session)
    tid = base.tenant_id
    section = Section(tenant_id=tid, name_i18n={"ru": "Раздел"})
    session.add(section)
    await session.flush()
    cat_a = Category(tenant_id=tid, section_id=section.id, name_i18n={"ru": "A"}, sort_order=0)
    cat_b = Category(tenant_id=tid, section_id=section.id, name_i18n={"ru": "B"}, sort_order=1)
    subcategory = Subcategory(tenant_id=tid, name_i18n={"ru": "Общая"})
    session.add_all([cat_a, cat_b, subcategory])
    await session.flush()
    for category in (cat_a, cat_b):
        session.add(
            CategorySubcategory(
                category_id=category.id, subcategory_id=subcategory.id, tenant_id=tid
            )
        )
    await session.flush()
    # fix-wave III task 3: the shared subcategory needs a purchasable product to be listed
    product = Product(tenant_id=tid, name_i18n={"ru": "Товар"}, price_rub=Decimal("10.00"))
    session.add(product)
    await session.flush()
    session.add(
        ProductPlacement(tenant_id=tid, product_id=product.id, subcategory_id=subcategory.id)
    )
    session.add(
        ProductItem(
            tenant_id=tid,
            product_id=product.id,
            media_type="photo",
            media={"files": [{"key": "catalog/items/x.jpg", "kind": "photo"}]},
            is_published=True,
            status="AVAILABLE",
        )
    )
    await session.flush()
    await session.flush()
    dispatcher, bot = _dispatcher(session_factory, redis_client), AsyncMock()
    await _feed(dispatcher, bot, f"{SF_CATEGORY_PREFIX}{cat_a.id.hex}:1", tid)
    await _feed(dispatcher, bot, f"{SF_CATEGORY_PREFIX}{cat_b.id.hex}:1", tid)
    await _feed(dispatcher, bot, f"{SF_SUBCATEGORY_PREFIX}{subcategory.id.hex}:1", tid)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _button_data(markup, "Назад") == f"{SF_CATEGORY_PREFIX}{cat_b.id.hex}:1"


async def test_redis_down_falls_back_to_root(session_factory: Any, session: AsyncSession) -> None:
    seed = await _seed(session)
    broken = AsyncMock()
    broken.hget.side_effect = RedisError("down")
    # redis.asyncio pipeline() is sync and returns an async CM; execute() fails
    pipe = AsyncMock()
    pipe.__aenter__.return_value = pipe
    pipe.execute.side_effect = RedisError("down")
    broken.pipeline = Mock(return_value=pipe)
    dispatcher, bot = _dispatcher(session_factory, broken), AsyncMock()
    await _command(dispatcher, bot, seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_SECTION_PREFIX}{seed.section.id.hex}:1", seed.tenant_id)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _button_data(markup, "Назад") == SF_SECTIONS_CALLBACK


async def test_expired_nav_key_falls_back(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, redis_client), AsyncMock()
    await _command(dispatcher, bot, seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_SECTION_PREFIX}{seed.section.id.hex}:1", seed.tenant_id)
    assert _button_data(_only(bot, EditMessageText)[-1].reply_markup, "Назад") == "sf:sec:1"
    # simulate the TTL expiry
    await redis_client.delete(f"sf:nav:{BOT_ID}:{seed.customer_id}")
    await _feed(dispatcher, bot, f"{SF_SECTION_PREFIX}{seed.section.id.hex}:1", seed.tenant_id)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _button_data(markup, "Назад") == SF_SECTIONS_CALLBACK


async def test_no_redis_keeps_legacy_back(session_factory: Any, session: AsyncSession) -> None:
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, None), AsyncMock()
    await _command(dispatcher, bot, seed.tenant_id)
    await _feed(dispatcher, bot, f"{SF_SECTION_PREFIX}{seed.section.id.hex}:1", seed.tenant_id)
    markup = _only(bot, EditMessageText)[-1].reply_markup
    assert _button_data(markup, "Назад") == SF_SECTIONS_CALLBACK


async def _product(session: AsyncSession, tenant_id: Any, name: str = "Товар") -> Product:
    product = Product(
        tenant_id=tenant_id,
        name_i18n={"ru": name},
        price_rub=Decimal("10.00"),
        price_usd=Decimal("1.00"),
        price_eur=Decimal("1.00"),
    )
    session.add(product)
    await session.flush()
    # fix-wave III task 3: a product without a live AVAILABLE unit is hidden
    session.add(
        ProductItem(
            tenant_id=tenant_id,
            product_id=product.id,
            media_type="photo",
            media={"files": [{"key": f"catalog/items/{uuid4().hex}.jpg", "kind": "photo"}]},
            is_published=True,
            status="AVAILABLE",
        )
    )
    await session.flush()
    return product


async def test_mailing_entry_without_live_placement_is_unavailable(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """fix-1 Must: only inactive/deleted placements -> «Недоступно»."""
    base = await _tenant(session)
    product = await _product(session, base.tenant_id)
    sub_a = Subcategory(tenant_id=base.tenant_id, name_i18n={"ru": "A"})
    sub_b = Subcategory(tenant_id=base.tenant_id, name_i18n={"ru": "B"})
    session.add_all([sub_a, sub_b])
    await session.flush()
    session.add(
        ProductPlacement(
            tenant_id=base.tenant_id,
            product_id=product.id,
            subcategory_id=sub_a.id,
            is_active=False,
        )
    )
    session.add(
        ProductPlacement(
            tenant_id=base.tenant_id,
            product_id=product.id,
            subcategory_id=sub_b.id,
            is_deleted=True,
        )
    )
    await session.flush()
    dispatcher, bot = _dispatcher(session_factory, redis_client), AsyncMock()
    await _feed(dispatcher, bot, f"{SF_MAILING_PRODUCT_PREFIX}{product.id.hex}", base.tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Недоступно."


async def test_mailing_product_entry_is_new_message_with_back_to_mailing(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """F19 R29: ``sf:mp`` sends the card as a NEW message; «Назад» -> ``sf:mb`` (never a
    stale ``cur:products`` of another browsing path)."""
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, redis_client), AsyncMock()
    tid = seed.tenant_id
    # establish cur:products on page 2 through normal browsing
    await _command(dispatcher, bot, tid)
    await _feed(dispatcher, bot, f"{SF_SECTION_PREFIX}{seed.section.id.hex}:1", tid)
    await _feed(dispatcher, bot, f"{SF_CATEGORY_PREFIX}{seed.category.id.hex}:1", tid)
    await _feed(dispatcher, bot, f"{SF_SUBCATEGORY_PREFIX}{seed.subcategory.id.hex}:2", tid)
    bot.reset_mock()
    await _feed(dispatcher, bot, f"{SF_MAILING_PRODUCT_PREFIX}{seed.placement.product_id.hex}", tid)
    assert not _only(bot, EditMessageText)
    assert not _only(bot, DeleteMessage)
    sent = _only(bot, SendMessage)
    assert sent and "Товар 8" in sent[-1].text
    assert _button_data(sent[-1].reply_markup, "Назад") == SF_MAILING_BACK_CALLBACK


async def test_mailing_entry_closed_store_is_unavailable(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, is_store_open=False))
    await session.flush()
    dispatcher, bot = _dispatcher(session_factory, redis_client), AsyncMock()
    await _feed(dispatcher, bot, f"{SF_MAILING_PRODUCT_PREFIX}{uuid4().hex}", tenant.id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Недоступно."


def _mailing_message(*buttons: InlineKeyboardButton) -> Message:
    """A delivered mailing: user-labelled buttons only, no «Назад» row."""
    return Message(
        message_id=77,
        date=datetime.now(UTC),
        chat=PRIVATE,
        from_user=USER,
        text="Acceptance III buttons",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button] for button in buttons]),
    )


def _screen(message_id: int, markup: Any) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(UTC),
        chat=PRIVATE,
        from_user=USER,
        text="экран",
        reply_markup=markup,
    )


async def _nav_cur(redis: Any, customer_id: Any, level: str) -> str | None:
    raw = await redis.hget(f"sf:nav:{BOT_ID}:{customer_id}", f"cur:{level}")
    return raw.decode() if isinstance(raw, bytes) else raw


async def test_mailing_category_entry_is_new_message_and_back_returns_to_mailing(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """F19 R29 / S10: «Категория» of a mailing -> a NEW message; the mailing is never edited;
    deeper levels edit the entry screen; «Назад» -> ``sf:mb`` removes only that screen."""
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, redis_client), AsyncMock()
    tid = seed.tenant_id
    # the mailing button carries the ``:0`` marker; F7/pager write pages >= 1
    entry = f"{SF_MAILING_CATEGORY_PREFIX}{seed.category.id.hex}:0"
    back = f"{SF_MAILING_CATEGORY_PREFIX}{seed.category.id.hex}:1"
    mailing = _mailing_message(
        InlineKeyboardButton(text="Категория", callback_data=entry),
        InlineKeyboardButton(
            text="Товар",
            callback_data=f"{SF_MAILING_PRODUCT_PREFIX}{seed.placement.product_id.hex}",
        ),
    )
    await _feed(dispatcher, bot, entry, tid, message=mailing)
    assert not _only(bot, EditMessageText)
    assert not _only(bot, DeleteMessage)
    sent = _only(bot, SendMessage)
    assert sent and "Подкатегории" in sent[-1].text
    markup = sent[-1].reply_markup
    assert _has_button(markup, "Подкат 0")
    assert _button_data(markup, "Назад") == SF_MAILING_BACK_CALLBACK
    # F7: the mailing entry is the root of its own path
    assert await _nav_cur(redis_client, seed.customer_id, "subcategories") == back

    # a subcategory pressed on the entry screen edits THAT screen in place
    bot.reset_mock()
    await _feed(
        dispatcher,
        bot,
        f"{SF_SUBCATEGORY_PREFIX}{seed.subcategory.id.hex}:2",
        tid,
        message=_screen(78, markup),
    )
    assert not _only(bot, SendMessage)
    edits = _only(bot, EditMessageText)
    assert edits and _has_button(edits[-1].reply_markup, "Товар 8")
    assert _button_data(edits[-1].reply_markup, "Назад") == back

    # «Назад» of the products level re-enters sf:mc on the entry screen -> edited in place
    bot.reset_mock()
    await _feed(dispatcher, bot, back, tid, message=_screen(78, edits[-1].reply_markup))
    assert not _only(bot, SendMessage)
    edits = _only(bot, EditMessageText)
    assert edits and "Подкатегории" in (edits[-1].text or "")
    assert _button_data(edits[-1].reply_markup, "Назад") == SF_MAILING_BACK_CALLBACK

    # sf:mb removes the entry screen only; the mailing message (77) is never touched
    bot.reset_mock()
    await _feed(
        dispatcher, bot, SF_MAILING_BACK_CALLBACK, tid, message=_screen(78, edits[-1].reply_markup)
    )
    assert not _only(bot, EditMessageText)
    assert not _only(bot, SendMessage)
    assert [m.message_id for m in _only(bot, DeleteMessage)] == [78]


async def test_mailing_subcategory_entry_is_new_message(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """F19 R29: ``sf:ms`` -> products list as a NEW message, back -> ``sf:mb``, cur:products."""
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, redis_client), AsyncMock()
    tid = seed.tenant_id
    entry = f"{SF_MAILING_SUBCATEGORY_PREFIX}{seed.subcategory.id.hex}:0"
    back = f"{SF_MAILING_SUBCATEGORY_PREFIX}{seed.subcategory.id.hex}:1"
    await _feed(
        dispatcher,
        bot,
        entry,
        tid,
        message=_mailing_message(InlineKeyboardButton(text="Подкат", callback_data=entry)),
    )
    assert not _only(bot, EditMessageText)
    assert not _only(bot, DeleteMessage)
    sent = _only(bot, SendMessage)
    assert sent and "Позиции" in sent[-1].text
    assert _has_button(sent[-1].reply_markup, "Товар 0")
    assert _button_data(sent[-1].reply_markup, "Назад") == SF_MAILING_BACK_CALLBACK
    assert await _nav_cur(redis_client, seed.customer_id, "products") == back


async def test_mailing_entry_without_redis_is_new_message_with_back_to_mailing(
    session_factory: Any, session: AsyncSession
) -> None:
    """F19 R29 fallback: without Redis the entry is still a NEW message with «Назад» -> sf:mb."""
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, None), AsyncMock()
    entry = f"{SF_MAILING_CATEGORY_PREFIX}{seed.category.id.hex}:0"
    await _feed(
        dispatcher,
        bot,
        entry,
        seed.tenant_id,
        message=_mailing_message(InlineKeyboardButton(text="Категория", callback_data=entry)),
    )
    assert not _only(bot, EditMessageText)
    sent = _only(bot, SendMessage)
    assert sent and _button_data(sent[-1].reply_markup, "Назад") == SF_MAILING_BACK_CALLBACK


async def test_mailing_entry_sort_order_ties_resolve_by_created_at(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """Should: equal sort_order -> the earlier created_at placement wins (via «Купить»)."""
    base = await _tenant(session)
    product = await _product(session, base.tenant_id)
    # one available unit -> the card offers «Купить» (the placement id travels in sf:buy)
    session.add(
        ProductItem(
            tenant_id=base.tenant_id,
            product_id=product.id,
            media_type="photo",
            media={"files": [{"key": f"catalog/items/{uuid4().hex}.jpg", "kind": "photo"}]},
            is_published=True,
            status="AVAILABLE",
        )
    )
    await session.flush()
    sub_a = Subcategory(tenant_id=base.tenant_id, name_i18n={"ru": "A"})
    sub_b = Subcategory(tenant_id=base.tenant_id, name_i18n={"ru": "B"})
    session.add_all([sub_a, sub_b])
    await session.flush()
    now = datetime.now(UTC)
    placement_a = ProductPlacement(
        tenant_id=base.tenant_id,
        product_id=product.id,
        subcategory_id=sub_a.id,
        sort_order=0,
        created_at=now - timedelta(hours=1),
    )
    placement_b = ProductPlacement(
        tenant_id=base.tenant_id,
        product_id=product.id,
        subcategory_id=sub_b.id,
        sort_order=0,
        created_at=now - timedelta(hours=2),
    )
    session.add_all([placement_a, placement_b])
    await session.flush()
    dispatcher, bot = _dispatcher(session_factory, redis_client), AsyncMock()
    await _feed(dispatcher, bot, f"{SF_MAILING_PRODUCT_PREFIX}{product.id.hex}", base.tenant_id)
    sent = _only(bot, SendMessage)
    assert sent
    markup = sent[-1].reply_markup
    assert _button_data(markup, "Купить") == f"{SF_BUY_PREFIX}{placement_b.id.hex}"
    assert _button_data(markup, "Назад") == SF_MAILING_BACK_CALLBACK


def _edits_of(bot: Any) -> list[Any]:
    from aiogram.methods import EditMessageText

    return [
        c.args[0] for c in bot.await_args_list if c.args and isinstance(c.args[0], EditMessageText)
    ]


async def test_sections_screen_offers_main_menu_button(
    session_factory: Any, session: AsyncSession
) -> None:
    """F12: the catalog root offers «В меню» (profile:back = the main-menu screen)."""
    from unittest.mock import AsyncMock

    from aiogram.methods import SendMessage

    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory), AsyncMock()
    await _command(dispatcher, bot, seed.tenant_id)
    sent = [c.args[0] for c in bot.await_args_list if c.args and isinstance(c.args[0], SendMessage)]
    assert _button_data(sent[-1].reply_markup, "В меню") == "profile:back"
    await _feed(dispatcher, bot, "sf:open", seed.tenant_id)
    assert _button_data(_edits_of(bot)[-1].reply_markup, "В меню") == "profile:back"


async def test_topup_from_card_back_returns_to_card(
    session_factory: Any, session: AsyncSession
) -> None:
    """B2: the card's «Пополнить баланс» carries its placement; «Назад» reopens the card."""
    from unittest.mock import AsyncMock

    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory), AsyncMock()
    card_data = f"sf:p:{seed.placement.id.hex}"
    await _feed(dispatcher, bot, card_data, seed.tenant_id)
    topup = _button_data(_edits_of(bot)[-1].reply_markup, "Пополнить баланс")
    assert topup == f"sf:topup:p:{seed.placement.id.hex}"
    assert len(topup.encode()) <= 64
    await _feed(dispatcher, bot, topup, seed.tenant_id)
    window = _edits_of(bot)[-1]
    assert "Выберите сумму пополнения:" in window.text
    back = _button_data(window.reply_markup, "Назад")
    assert back == card_data
    assert len(back.encode()) <= 64
    await _feed(dispatcher, bot, card_data, seed.tenant_id)
    # back on the card: its «Пополнить баланс» carries the placement again (no stock)
    assert _button_data(_edits_of(bot)[-1].reply_markup, "Пополнить баланс") == (
        f"sf:topup:p:{seed.placement.id.hex}"
    )


class _Clicks:
    """ActivityLogger sink: the click-log events recorded by one dispatcher."""

    def __init__(self) -> None:
        self.events: list[Any] = []

    def log(self, event: Any) -> None:
        self.events.append(event)


def _dispatcher_logged(session_factory: Any, activity: Any) -> Dispatcher:
    """Catalog router behind the click-log middleware (the client-bot wiring)."""
    from app.modules.storefront.presentation.tg_client.middlewares import (
        ClientClickLogMiddleware,
    )

    dispatcher = Dispatcher(disable_fsm=True)
    dispatcher.update.outer_middleware(ClientClickLogMiddleware(activity))
    dispatcher.include_router(build_catalog_router(cast(Any, session_factory), None))
    return dispatcher


async def _feed_click(
    dispatcher: Dispatcher, bot: Any, data: str, tenant_id: Any, markup: Any = None
) -> None:
    """A press on the button ``data`` of the rendered ``markup`` (click-log needs it)."""
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=PRIVATE,
        from_user=USER,
        text="экран",
        reply_markup=markup,
    )
    update = Update(
        update_id=5,
        callback_query=CallbackQuery(
            id="cb", from_user=USER, chat_instance="ci", data=data, message=message
        ),
    )
    await dispatcher.feed_update(
        bot, update, bot_id=BOT_ID, telegram_bot_id=777001, tenant_id=tenant_id
    )


async def _enable_two_gateways(session: AsyncSession, tenant_id: Any) -> None:
    from app.modules.billing.topup import PaymentSettingsService

    service = PaymentSettingsService(session)
    await service.upsert(
        tenant_id,
        "btcpay",
        url="https://btcpay.example",
        store_id="store1",
        api_key="secret",
        fee_percent=Decimal("0"),
        is_enabled=True,
    )
    await service.upsert(
        tenant_id,
        "cryptobot",
        url="https://pay.crypt.bot/api",
        api_key="secret",
        fee_percent=Decimal("0"),
        is_enabled=True,
    )


async def test_main_menu_button_is_click_logged(
    session_factory: Any, session: AsyncSession
) -> None:
    """F12: the «В меню» press lands in the click-log with its button text and callback."""
    seed = await _seed(session)
    clicks = _Clicks()
    dispatcher, bot = _dispatcher_logged(session_factory, clicks), AsyncMock()
    await _feed(dispatcher, bot, "sf:open", seed.tenant_id)
    markup = _edits_of(bot)[-1].reply_markup
    menu = _button_data(markup, "В меню")
    await _feed_click(dispatcher, bot, menu, seed.tenant_id, markup)
    click = clicks.events[-1]
    assert click.button == "В меню"
    assert click.callback_data == "profile:back"


async def test_topup_gateway_window_from_card_keeps_context(
    session_factory: Any, session: AsyncSession
) -> None:
    """B2 (two gateways): card -> gateways (suffixed buttons) -> amount -> Back x2 -> card."""
    seed = await _seed(session)
    await _enable_two_gateways(session, seed.tenant_id)
    dispatcher, bot = _dispatcher(session_factory), AsyncMock()
    hex_id = seed.placement.id.hex
    card_data = f"sf:p:{hex_id}"
    await _feed(dispatcher, bot, card_data, seed.tenant_id)
    topup = _button_data(_edits_of(bot)[-1].reply_markup, "Пополнить баланс")
    await _feed(dispatcher, bot, topup, seed.tenant_id)
    gateways = _edits_of(bot)[-1]
    assert "Выберите способ пополнения:" in gateways.text
    assert _button_data(gateways.reply_markup, "BTCPay") == f"sf:topupgw:btcpay:p:{hex_id}"
    assert _button_data(gateways.reply_markup, "CryptoBot") == f"sf:topupgw:cryptobot:p:{hex_id}"
    assert len(f"sf:topupgw:cryptobot:p:{hex_id}".encode()) <= 64
    assert _button_data(gateways.reply_markup, "Назад") == card_data
    await _feed(dispatcher, bot, f"sf:topupgw:btcpay:p:{hex_id}", seed.tenant_id)
    amount = _edits_of(bot)[-1]
    assert "Выберите сумму пополнения:" in amount.text
    assert _button_data(amount.reply_markup, "Назад") == topup
    await _feed(dispatcher, bot, topup, seed.tenant_id)  # «Назад»: gateways again
    assert "Выберите способ пополнения:" in _edits_of(bot)[-1].text
    await _feed(dispatcher, bot, card_data, seed.tenant_id)  # «Назад»: the card
    # back on the card: its «Пополнить баланс» carries the placement again (no stock)
    assert _button_data(_edits_of(bot)[-1].reply_markup, "Пополнить баланс") == (
        f"sf:topup:p:{seed.placement.id.hex}"
    )


async def test_topup_gateway_window_from_photo_card(
    session_factory: Any, session: AsyncSession
) -> None:
    """F24 (gateway window): from a photo card the gateway screen is sent, never edited."""
    from aiogram.methods import DeleteMessage, SendMessage
    from aiogram.types import PhotoSize

    seed = await _seed(session)
    await _enable_two_gateways(session, seed.tenant_id)
    dispatcher, bot = _dispatcher(session_factory), AsyncMock()
    hex_id = seed.placement.id.hex
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=PRIVATE,
        from_user=USER,
        photo=[PhotoSize(file_id="PHOTO-1", file_unique_id="u1", width=10, height=10)],
    )
    update = Update(
        update_id=6,
        callback_query=CallbackQuery(
            id="cb",
            from_user=USER,
            chat_instance="ci",
            data=f"sf:topup:p:{hex_id}",
            message=message,
        ),
    )
    await dispatcher.feed_update(bot, update, bot_id=BOT_ID, tenant_id=seed.tenant_id)
    methods = [c.args[0] for c in bot.await_args_list if c.args]
    sends = [m for m in methods if isinstance(m, SendMessage)]
    assert sends and "Выберите способ пополнения:" in sends[-1].text
    assert _button_data(sends[-1].reply_markup, "BTCPay") == f"sf:topupgw:btcpay:p:{hex_id}"
    assert _button_data(sends[-1].reply_markup, "Назад") == f"sf:p:{hex_id}"
    assert not _edits_of(bot)
    assert [m for m in methods if isinstance(m, DeleteMessage)]  # the card is replaced


async def test_mailing_entry_screen_pagination_edits_in_place(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """TP-4/TP-5: pager pages (>= 1) on the entry screen edit it in place (``:0`` is the
    mailing button only); F7 then remembers page 2 as the re-entry target."""
    seed = await _seed(session)
    dispatcher, bot = _dispatcher(session_factory, redis_client), AsyncMock()
    tid = seed.tenant_id
    entry = f"{SF_MAILING_CATEGORY_PREFIX}{seed.category.id.hex}:0"
    await _feed(
        dispatcher,
        bot,
        entry,
        tid,
        message=_mailing_message(InlineKeyboardButton(text="Категория", callback_data=entry)),
    )
    markup = _only(bot, SendMessage)[-1].reply_markup
    bot.reset_mock()
    await _feed(
        dispatcher,
        bot,
        f"{SF_MAILING_CATEGORY_PREFIX}{seed.category.id.hex}:2",
        tid,
        message=_screen(78, markup),
    )
    assert not _only(bot, SendMessage)
    assert not _only(bot, DeleteMessage)
    edits = _only(bot, EditMessageText)
    assert edits and _has_button(edits[-1].reply_markup, "Подкат 8")
    assert _button_data(edits[-1].reply_markup, "Назад") == SF_MAILING_BACK_CALLBACK
    assert (
        await _nav_cur(redis_client, seed.customer_id, "subcategories")
        == f"{SF_MAILING_CATEGORY_PREFIX}{seed.category.id.hex}:2"
    )


async def test_mailing_products_back_from_photo_card_replaces_media_screen(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """TP-1: F7 «Назад» from a photo card in the ``sf:ms`` contour - a media message has
    no text to edit: the card is deleted and the product list is sent as a NEW message
    (with ``sf:mb``); the mailing message stays untouched."""
    base = await _tenant(session)
    product = await _product(session, base.tenant_id)
    subcategory = Subcategory(tenant_id=base.tenant_id, name_i18n={"ru": "Подкат"})
    session.add(subcategory)
    await session.flush()
    placement = ProductPlacement(
        tenant_id=base.tenant_id, product_id=product.id, subcategory_id=subcategory.id
    )
    session.add(placement)
    photo_key = f"catalog/items/{uuid4().hex}.jpg"
    product.media = {"card_photo": photo_key}  # the card photo source (get_card)
    session.add(
        ProductItem(
            tenant_id=base.tenant_id,
            product_id=product.id,
            media_type="photo",
            media={"files": [{"key": photo_key, "kind": "photo"}], "card_photo": photo_key},
            is_published=True,
            status="AVAILABLE",
        )
    )
    await session.flush()
    storage = AsyncMock()
    storage.get.return_value = b"jpg"
    dispatcher, bot = _dispatcher(session_factory, redis_client, storage=storage), AsyncMock()
    tid = base.tenant_id
    entry = f"{SF_MAILING_SUBCATEGORY_PREFIX}{subcategory.id.hex}:0"
    await _feed(
        dispatcher,
        bot,
        entry,
        tid,
        message=_mailing_message(InlineKeyboardButton(text="Подкат", callback_data=entry)),
    )
    list_markup = _only(bot, SendMessage)[-1].reply_markup
    # a product pressed on the entry screen: the photo card replaces the list screen (78)
    bot.reset_mock()
    await _feed(
        dispatcher,
        bot,
        f"{SF_PRODUCT_PREFIX}{placement.id.hex}",
        tid,
        message=_screen(78, list_markup),
    )
    photo = bot.send_photo.await_args
    assert photo is not None
    assert [m.message_id for m in _only(bot, DeleteMessage)] == [78]
    card_markup = photo.kwargs["reply_markup"]
    back = f"{SF_MAILING_SUBCATEGORY_PREFIX}{subcategory.id.hex}:1"
    assert _button_data(card_markup, "Назад") == back
    photo_message = Message(
        message_id=79,
        date=datetime.now(UTC),
        chat=PRIVATE,
        from_user=USER,
        photo=[PhotoSize(file_id="f", file_unique_id="u", width=1, height=1)],
        reply_markup=card_markup,
    )
    # «Назад» on the photo card: no edit_text on media -> delete + the list as a NEW message
    bot.reset_mock()
    await _feed(dispatcher, bot, back, tid, message=photo_message)
    assert not _only(bot, EditMessageText)
    assert [m.message_id for m in _only(bot, DeleteMessage)] == [79]
    sent = _only(bot, SendMessage)
    assert sent and "Позиции" in sent[-1].text
    assert _button_data(sent[-1].reply_markup, "Назад") == SF_MAILING_BACK_CALLBACK
