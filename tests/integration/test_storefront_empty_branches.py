"""Fix-wave III task 3: empty branches of the client-bot storefront are hidden.

A finite product whose every unit is SOLD/ARCHIVED/deleted/unpublished has 0
purchasable units: it must not be listed, and the subcategory / category /
section that have no other purchasable product are hidden on every level. An
unlimited product is hidden the same way until one real unit is uploaded. The direct
card (``sf:p:``), the mailing card (``sf:mp:``) and the master-bot catalog lists
are checked as well. Real ``feed_update`` updates with ``bot_id``/``tenant_id``
kwargs against PostgreSQL, like ``test_storefront_catalog.py``.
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
from sqlalchemy import update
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
from app.modules.catalog.service import CatalogService
from app.modules.catalog.service_storefront import PER_PAGE, StorefrontService
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.logging.audit import SqlAuditLogger
from app.modules.storefront.presentation.tg_client import catalog as storefront_catalog
from app.modules.storefront.presentation.tg_client.catalog import build_catalog_router
from app.modules.storefront.presentation.tg_client.keyboards import (
    SF_BUY_PREFIX,
    SF_CATEGORY_PREFIX,
    SF_MAILING_PRODUCT_PREFIX,
    SF_PRODUCT_PREFIX,
    SF_SECTION_PREFIX,
    SF_SECTIONS_CALLBACK,
    SF_SUBCATEGORY_PREFIX,
)

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.1", "R-III.4", "S-III.4")]

USER = User(id=91001, is_bot=False, first_name="buyer", language_code="ru")
PRIVATE = Chat(id=USER.id, type="private")
BOT_ID = uuid4()
ACTOR = 950


@pytest.fixture(autouse=True)
def _clear_file_id_cache() -> Any:
    storefront_catalog._FILE_IDS.clear()
    storefront_catalog._IN_FLIGHT.clear()
    yield
    storefront_catalog._FILE_IDS.clear()
    storefront_catalog._IN_FLIGHT.clear()


async def _shop(session: AsyncSession) -> UUID:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, is_store_open=True))
    await session.flush()
    return tenant.id


async def _item(
    session: AsyncSession,
    tenant_id: UUID,
    product_id: UUID,
    *,
    status: str = "AVAILABLE",
    published: bool = True,
    deleted: bool = False,
) -> UUID:
    item = ProductItem(
        tenant_id=tenant_id,
        product_id=product_id,
        media_type="photo",
        media={"files": [{"key": f"catalog/items/{uuid4().hex}.jpg", "kind": "photo"}]},
        is_published=published,
        status=status,
        is_deleted=deleted,
    )
    session.add(item)
    await session.flush()
    return item.id


async def _product(
    session: AsyncSession,
    tenant_id: UUID,
    name: str,
    *,
    unlimited: bool = False,
    sort_order: int = 0,
) -> Product:
    product = Product(
        tenant_id=tenant_id,
        name_i18n={"ru": name},
        description_i18n={"ru": "Описание"},
        price_rub=Decimal("10.00"),
        price_usd=Decimal("1.00"),
        price_eur=Decimal("1.00"),
        is_unlimited=unlimited,
        media={"card_photo": f"catalog/cards/{uuid4().hex}.jpg"},
    )
    session.add(product)
    await session.flush()
    return product


async def _branch(
    session: AsyncSession,
    tenant_id: UUID,
    name: str,
    *,
    unlimited: bool = False,
    items: int = 1,
    item_kwargs: dict[str, Any] | None = None,
) -> SimpleNamespace:
    """Section -> category -> subcategory -> product -> placement (+ ``items`` units)."""
    section = Section(tenant_id=tenant_id, name_i18n={"ru": f"Раздел {name}"})
    session.add(section)
    await session.flush()
    category = Category(tenant_id=tenant_id, section_id=section.id, name_i18n={"ru": f"Кат {name}"})
    session.add(category)
    await session.flush()
    subcategory = Subcategory(tenant_id=tenant_id, name_i18n={"ru": f"Подкат {name}"})
    session.add(subcategory)
    await session.flush()
    session.add(
        CategorySubcategory(
            category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant_id
        )
    )
    product = await _product(session, tenant_id, f"Товар {name}", unlimited=unlimited)
    placement = ProductPlacement(
        tenant_id=tenant_id, product_id=product.id, subcategory_id=subcategory.id
    )
    session.add(placement)
    for _ in range(items):
        await _item(session, tenant_id, product.id, **(item_kwargs or {}))
    await session.flush()
    return SimpleNamespace(
        section=section,
        category=category,
        subcategory=subcategory,
        product=product,
        placement=placement,
    )


def _dispatcher(session_factory: Any) -> Dispatcher:
    dispatcher = Dispatcher(disable_fsm=True)
    dispatcher.include_router(
        build_catalog_router(cast(Any, session_factory), None, storage=AsyncMock())
    )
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
    return [c.args[0] for c in bot.await_args_list if c.args and isinstance(c.args[0], cls)]


def _button_texts(markup: Any) -> list[str]:
    return [b.text for row in markup.inline_keyboard for b in row]


def _listed_texts(bot: Any, cls: type = EditMessageText) -> list[str]:
    """Button texts of the last rendered screen of ``cls`` (empty if none)."""
    screens = _only(bot, cls)
    if not screens:
        return []
    return _button_texts(screens[-1].reply_markup)


async def _navigate(
    dispatcher: Dispatcher, tenant_id: UUID, branch: SimpleNamespace
) -> dict[str, list[str]]:
    """Root list + the three levels of ``branch`` (each a fresh bot)."""
    root: dict[str, list[str]] = {}
    bot = _bot()
    await _feed(dispatcher, bot, SF_SECTIONS_CALLBACK, tenant_id)
    root["sections"] = _listed_texts(bot)
    await _feed(dispatcher, bot, f"{SF_SECTION_PREFIX}{branch.section.id.hex}:1", tenant_id)
    root["categories"] = _listed_texts(bot)
    await _feed(dispatcher, bot, f"{SF_CATEGORY_PREFIX}{branch.category.id.hex}:1", tenant_id)
    root["subcategories"] = _listed_texts(bot)
    await _feed(dispatcher, bot, f"{SF_SUBCATEGORY_PREFIX}{branch.subcategory.id.hex}:1", tenant_id)
    root["products"] = _listed_texts(bot)
    return root


class _AllowAll:
    async def require(self, actor: int, slug: str, tenant_id: UUID | None = None) -> None:
        return None


def _master_catalog(session: AsyncSession) -> CatalogService:
    return CatalogService(
        session, permissions=_AllowAll(), audit=SqlAuditLogger(), storage=AsyncMock()
    )


# 1. all units SOLD/ARCHIVED -> product, subcategory, category, section hidden
async def test_sold_out_product_hides_the_whole_branch(
    session_factory: Any, session: AsyncSession
) -> None:
    tenant_id = await _shop(session)
    empty = await _branch(session, tenant_id, "пустой", items=0)
    await _item(session, tenant_id, empty.product.id, status="SOLD")
    await _item(session, tenant_id, empty.product.id, status="ARCHIVED")
    live = await _branch(session, tenant_id, "живой")
    dispatcher = _dispatcher(session_factory)

    screens = await _navigate(dispatcher, tenant_id, empty)
    assert screens["sections"] == ["Раздел живой", "В меню", "🔎 Поиск"]
    assert "Подкат пустой" not in screens["subcategories"]
    assert "Товар пустой" not in screens["products"]
    bot = _bot()
    await _feed(dispatcher, bot, f"{SF_SECTION_PREFIX}{empty.section.id.hex}:1", tenant_id)
    assert "Кат пустой" not in _listed_texts(bot)
    assert "Кат живой" not in _listed_texts(bot)  # other sections are not leaked here

    screens = await _navigate(dispatcher, tenant_id, live)
    assert screens["sections"] == ["Раздел живой", "В меню", "🔎 Поиск"]
    assert screens["categories"] == ["Кат живой", "Назад"]
    assert screens["subcategories"] == ["Подкат живой", "Назад"]
    assert screens["products"] == ["Товар живой", "Назад"]


# 2. unlimited product without uploaded units is hidden; one AVAILABLE unit makes it visible
async def test_unlimited_without_units_is_hidden_until_a_unit_is_uploaded(
    session_factory: Any, session: AsyncSession
) -> None:
    tenant_id = await _shop(session)
    branch = await _branch(session, tenant_id, "unl", unlimited=True, items=0)
    dispatcher = _dispatcher(session_factory)

    screens = await _navigate(dispatcher, tenant_id, branch)
    assert screens["sections"] == ["В меню", "🔎 Поиск"]  # the only branch is hidden
    assert "Товар unl" not in screens["products"]
    bot = _bot()
    await _feed(dispatcher, bot, f"{SF_PRODUCT_PREFIX}{branch.placement.id.hex}", tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Недоступно."
    await _feed(dispatcher, bot, f"{SF_MAILING_PRODUCT_PREFIX}{branch.product.id.hex}", tenant_id)
    assert _only(bot, AnswerCallbackQuery)[-1].text == "Недоступно."
    assert bot.send_photo.await_count == 0

    await _item(session, tenant_id, branch.product.id)
    await session.flush()
    screens = await _navigate(dispatcher, tenant_id, branch)
    assert screens["sections"] == ["Раздел unl", "В меню", "🔎 Поиск"]
    assert screens["categories"] == ["Кат unl", "Назад"]
    assert screens["subcategories"] == ["Подкат unl", "Назад"]
    assert screens["products"] == ["Товар unl", "Назад"]

    bot = _bot()
    await _feed(dispatcher, bot, f"{SF_PRODUCT_PREFIX}{branch.placement.id.hex}", tenant_id)
    markup = bot.send_photo.await_args.kwargs["reply_markup"]
    assert _button_texts(markup)[0] == "Купить"
    assert markup.inline_keyboard[0][0].callback_data == f"{SF_BUY_PREFIX}{branch.placement.id.hex}"


# 3. deleted / unpublished / non-AVAILABLE unit does not make the product visible
@pytest.mark.parametrize(
    "item_kwargs",
    [
        {"deleted": True},
        {"published": False},
        {"status": "SOLD"},
        {"status": "ARCHIVED"},
    ],
    ids=["deleted", "unpublished", "sold", "archived"],
)
async def test_unavailable_unit_hides_product(
    session_factory: Any, session: AsyncSession, item_kwargs: dict[str, Any]
) -> None:
    tenant_id = await _shop(session)
    await _branch(session, tenant_id, "скрытый", items=0, item_kwargs=item_kwargs)
    live = await _branch(session, tenant_id, "живой")
    dispatcher = _dispatcher(session_factory)

    bot = _bot()
    await _feed(dispatcher, bot, SF_SECTIONS_CALLBACK, tenant_id)
    assert _listed_texts(bot) == ["Раздел живой", "В меню", "🔎 Поиск"]
    bot = _bot()
    await _feed(dispatcher, bot, f"{SF_SECTION_PREFIX}{live.section.id.hex}:1", tenant_id)
    assert _listed_texts(bot) == ["Кат живой", "Назад"]


# 4. one AVAILABLE unit makes the branch reappear; selling the last one hides it again
async def test_branch_reappears_and_disappears_with_units(
    session_factory: Any, session: AsyncSession
) -> None:
    tenant_id = await _shop(session)
    branch = await _branch(session, tenant_id, "динамо", items=0)
    dispatcher = _dispatcher(session_factory)

    async def hidden() -> None:
        screens = await _navigate(dispatcher, tenant_id, branch)
        assert screens["sections"] == ["В меню", "🔎 Поиск"]  # the only branch is hidden
        assert "Товар динамо" not in screens["products"]

    async def visible() -> None:
        screens = await _navigate(dispatcher, tenant_id, branch)
        assert screens["sections"] == ["Раздел динамо", "В меню", "🔎 Поиск"]
        assert screens["categories"] == ["Кат динамо", "Назад"]
        assert screens["subcategories"] == ["Подкат динамо", "Назад"]
        assert screens["products"] == ["Товар динамо", "Назад"]

    await hidden()
    item_id = await _item(session, tenant_id, branch.product.id)
    await visible()
    await session.execute(
        update(ProductItem).where(ProductItem.id == item_id).values(status="SOLD")
    )
    await session.flush()
    await hidden()


# 5. a subcategory linked to two categories is shown once under each of them
async def test_shared_subcategory_not_duplicated_not_lost(
    session_factory: Any, session: AsyncSession
) -> None:
    tenant_id = await _shop(session)
    first = await _branch(session, tenant_id, "первый")
    second_section = Section(tenant_id=tenant_id, name_i18n={"ru": "Раздел второй"})
    session.add(second_section)
    await session.flush()
    second_category = Category(
        tenant_id=tenant_id, section_id=second_section.id, name_i18n={"ru": "Кат второй"}
    )
    session.add(second_category)
    await session.flush()
    # the same subcategory (and product) is reachable from the second category
    session.add(
        CategorySubcategory(
            category_id=second_category.id,
            subcategory_id=first.subcategory.id,
            tenant_id=tenant_id,
        )
    )
    await session.flush()
    dispatcher = _dispatcher(session_factory)

    async def counts() -> tuple[list[str], list[str]]:
        bot = _bot()
        await _feed(dispatcher, bot, f"{SF_CATEGORY_PREFIX}{first.category.id.hex}:1", tenant_id)
        under_first = _listed_texts(bot)
        bot = _bot()
        await _feed(dispatcher, bot, f"{SF_CATEGORY_PREFIX}{second_category.id.hex}:1", tenant_id)
        return under_first, _listed_texts(bot)

    assert await counts() == (["Подкат первый", "Назад"], ["Подкат первый", "Назад"])
    shared = await StorefrontService(session).list_subcategories(
        tenant_id, second_category.id, "ru"
    )
    assert shared is not None and shared.total == 1
    await session.execute(update(ProductItem).values(status="SOLD"))
    await session.flush()
    assert await counts() == ([], [])


# 6. direct card and mailing card do not open without purchasable units
async def test_direct_and_mailing_card_closed_without_units(
    session_factory: Any, session: AsyncSession
) -> None:
    tenant_id = await _shop(session)
    branch = await _branch(session, tenant_id, "закрытый", items=0)
    dispatcher, bot = _dispatcher(session_factory), _bot()

    await _feed(dispatcher, bot, f"{SF_PRODUCT_PREFIX}{branch.placement.id.hex}", tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers and answers[-1].text == "Недоступно."
    assert bot.send_photo.await_count == 0
    assert _only(bot, EditMessageText) == []

    await _feed(dispatcher, bot, f"{SF_MAILING_PRODUCT_PREFIX}{branch.product.id.hex}", tenant_id)
    answers = _only(bot, AnswerCallbackQuery)
    assert answers[-1].text == "Недоступно."
    assert bot.send_photo.await_count == 0
    assert _only(bot, SendMessage) == []


# 7. hidden branches do not consume a page slot
async def test_pagination_counts_only_visible_entries(
    session_factory: Any, session: AsyncSession
) -> None:
    tenant_id = await _shop(session)
    visible = await _branch(session, tenant_id, "видимый")
    hidden_branch = await _branch(session, tenant_id, "скрытый", items=0)
    # PER_PAGE hidden siblings in the SAME subcategory, sorted before the visible one
    for n in range(PER_PAGE):
        product = await _product(session, tenant_id, f"Пустой {n}")
        session.add(
            ProductPlacement(
                tenant_id=tenant_id,
                product_id=product.id,
                subcategory_id=visible.subcategory.id,
                sort_order=-1,
            )
        )
    # and PER_PAGE hidden sibling sections before the visible one
    for n in range(PER_PAGE):
        session.add(
            Section(tenant_id=tenant_id, name_i18n={"ru": f"Пустой раздел {n}"}, sort_order=-1)
        )
    await session.flush()
    dispatcher = _dispatcher(session_factory)

    bot = _bot()
    await _feed(dispatcher, bot, SF_SECTIONS_CALLBACK, tenant_id)
    assert _listed_texts(bot) == ["Раздел видимый", "В меню", "🔎 Поиск"]  # no pager on one page
    bot = _bot()
    await _feed(
        dispatcher, bot, f"{SF_SUBCATEGORY_PREFIX}{visible.subcategory.id.hex}:1", tenant_id
    )
    assert _listed_texts(bot) == ["Товар видимый", "Назад"]

    service = StorefrontService(session)
    sections = await service.list_sections(tenant_id, "ru")
    products = await service.list_products(tenant_id, visible.subcategory.id, "ru")
    assert sections is not None and sections.total == 1 and sections.pages == 1
    assert products is not None and products.total == 1 and products.pages == 1
    assert [e.name for e in products.entries] == ["Товар видимый"]
    assert hidden_branch.placement.id not in {e.id for e in products.entries}


# 8. master_bot catalog lists keep empty products and branches
async def test_master_bot_lists_keep_empty_products(session: AsyncSession) -> None:
    tenant_id = await _shop(session)
    empty = await _branch(session, tenant_id, "пустой", items=0)
    live = await _branch(session, tenant_id, "живой")
    catalog = _master_catalog(session)

    products = await catalog.list_products(ACTOR, tenant_id)
    assert {empty.product.id, live.product.id} <= {row.id for row in products.rows}
    sections = await catalog.list_sections(ACTOR, tenant_id)
    assert {empty.section.id, live.section.id} <= {row.id for row in sections.rows}
    categories = await catalog.list_categories(ACTOR, tenant_id)
    assert {empty.category.id, live.category.id} <= {row.id for row in categories.rows}
    subcategories = await catalog.list_subcategories(ACTOR, tenant_id)
    assert {empty.subcategory.id, live.subcategory.id} <= {row.id for row in subcategories.rows}
    assert (await catalog.get_product(ACTOR, tenant_id, empty.product.id)).id == empty.product.id
