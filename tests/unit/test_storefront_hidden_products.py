"""Fix-wave III task 3 (client bot): a product without purchasable units never
reaches the client through the storefront lists, so the card signature / the buy
prohibition stay what they are; an empty branch renders «Пусто.» with a working
«Назад», and a card that the service refuses to return answers «Недоступно.».

Pure functions of ``tg_client.catalog`` + handlers through a real Dispatcher with
the storefront service stubbed (the DB behaviour lives in
tests/integration/test_storefront_empty_branches.py).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram import Dispatcher
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.modules.catalog.service_storefront import CatalogPage, ProductCard
from app.modules.storefront.presentation.tg_client import catalog as storefront_catalog
from app.modules.storefront.presentation.tg_client.catalog import (
    _card_markup,
    _card_text,
    _list_markup,
    _list_text,
    build_catalog_router,
)
from app.modules.storefront.presentation.tg_client.keyboards import (
    SF_BUY_QTY_PREFIX,
    SF_PRODUCT_PREFIX,
    SF_SECTIONS_CALLBACK,
    SF_SUBCATEGORY_PREFIX,
)

pytestmark = pytest.mark.req("R-III.1", "S-III.4")

USER = User(id=431, is_bot=False, first_name="c", language_code="ru")
PRIVATE = Chat(id=USER.id, type="private")
TENANT_ID = uuid4()
BOT_ID = uuid4()
EMPTY_PAGE = CatalogPage(entries=(), page=1, pages=1, total=0)


def _card(*, available: int = 0, is_unlimited: bool = False) -> ProductCard:
    return ProductCard(
        placement_id=uuid4(),
        product_id=uuid4(),
        subcategory_id=uuid4(),
        name="Товар",
        description="",
        price=Decimal("10.00"),
        currency="RUB",
        is_unlimited=is_unlimited,
        available=available,
        media_key=None,
    )


def _callback_update(data: str) -> Update:
    message = Message(message_id=1, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text="x")
    return Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb", from_user=USER, chat_instance="ci", data=data, message=message
        ),
    )


class _StubService:
    """StorefrontService stand-in: ``card`` / ``page`` answers, reads recorded."""

    card: ProductCard | None = None
    page: CatalogPage | None = EMPTY_PAGE

    def __init__(self, session: Any) -> None:
        self.session = session

    async def get_card(self, tenant_id: Any, placement_id: Any, lang: str) -> ProductCard | None:
        return type(self).card

    async def list_products(
        self, tenant_id: Any, subcategory_id: Any, lang: str, **kw: Any
    ) -> CatalogPage | None:
        return type(self).page


class _FakeSession:
    """Enough session for the handlers: the balance read of the quantity window."""

    async def scalar(self, stmt: Any) -> Decimal:
        return Decimal("0.00")


@asynccontextmanager
async def factory() -> Any:
    yield _FakeSession()


def _dispatcher(monkeypatch: pytest.MonkeyPatch) -> tuple[Dispatcher, Any]:

    monkeypatch.setattr(storefront_catalog, "StorefrontService", _StubService)
    router = build_catalog_router(cast(Any, factory), None)
    dispatcher = Dispatcher(disable_fsm=True)
    dispatcher.include_router(router)
    return dispatcher, AsyncMock()


async def _feed(dispatcher: Dispatcher, bot: Any, data: str) -> None:
    await dispatcher.feed_update(bot, _callback_update(data), bot_id=BOT_ID, tenant_id=TENANT_ID)


def _texts(bot: Any) -> list[str]:
    return [b.text for row in bot.await_args.kwargs["reply_markup"].inline_keyboard for b in row]


def _markup_texts(markup: Any) -> list[str]:
    return [b.text for row in markup.inline_keyboard for b in row]


# --- signature / buy prohibition of a zero-availability card are untouched ---------------


def test_zero_availability_card_text_keeps_signature() -> None:
    text = _card_text(_card())
    assert "Товар" in text and "Цена: 10.00 RUB" in text and "Доступно: 0" in text


def test_zero_availability_card_has_no_buy_button() -> None:
    markup = _card_markup(_card())
    assert _markup_texts(markup) == ["Пополнить баланс", "Назад"]


def test_zero_availability_card_back_leads_to_subcategory() -> None:
    card = _card()
    markup = _card_markup(card)
    back = markup.inline_keyboard[-1][0]
    assert back.text == "Назад"
    assert back.callback_data == f"{SF_SUBCATEGORY_PREFIX}{card.subcategory_id.hex}:1"


def test_positive_availability_card_still_offers_buy() -> None:
    markup = _card_markup(_card(available=2))
    assert markup.inline_keyboard[0][0].text == "Купить"


# --- empty branch: «Пусто.» + «Назад» -----------------------------------------------------


def test_empty_branch_text_says_empty() -> None:
    assert _list_text("Позиции", EMPTY_PAGE) == "Позиции\nПусто."


def test_empty_branch_markup_has_only_back() -> None:
    markup = _list_markup(
        EMPTY_PAGE, item_prefix=SF_PRODUCT_PREFIX, pager_prefix="sf:sub:x:", back_data="sf:open"
    )
    assert _markup_texts(markup) == ["Назад"]
    assert markup.inline_keyboard[0][0].callback_data == "sf:open"


async def test_empty_products_screen_renders_back_to_sections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatcher, bot = _dispatcher(monkeypatch)
    await _feed(dispatcher, bot, f"{SF_SUBCATEGORY_PREFIX}{uuid4().hex}:1")
    edits = [
        c.args[0] for c in bot.await_args_list if c.args and isinstance(c.args[0], EditMessageText)
    ]
    assert edits and edits[-1].text == "Позиции\nПусто."
    assert _markup_texts(edits[-1].reply_markup) == ["Назад"]  # no redis -> the legacy fallback
    assert (
        cast(Any, edits[-1].reply_markup).inline_keyboard[0][0].callback_data
        == SF_SECTIONS_CALLBACK
    )


# --- a refused card never renders a screen -----------------------------------------------


async def test_direct_card_without_units_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _StubService.card = None
    dispatcher, bot = _dispatcher(monkeypatch)
    await _feed(dispatcher, bot, f"{SF_PRODUCT_PREFIX}{uuid4().hex}")
    answers = [
        c.args[0]
        for c in bot.await_args_list
        if c.args and isinstance(c.args[0], AnswerCallbackQuery)
    ]
    assert answers and answers[-1].text == "Недоступно."
    assert bot.send_photo.await_count == 0


async def test_quantity_choice_without_units_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _StubService.card = None
    dispatcher, bot = _dispatcher(monkeypatch)
    await _feed(dispatcher, bot, f"{SF_BUY_QTY_PREFIX}{uuid4().hex}:1")
    answers = [
        c.args[0]
        for c in bot.await_args_list
        if c.args and isinstance(c.args[0], AnswerCallbackQuery)
    ]
    assert answers and answers[-1].text == "Недоступно."
    assert bot.edit_message_text.await_count == 0
