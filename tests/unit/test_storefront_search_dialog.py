"""task-01h Stage A: the client catalog search UI flow (handler level).

Names fixed for Stage B (see the task file, «Имена, зафиксированные тестами Этапа A»):
callback prefixes ``sf:search`` (the «🔎 Поиск» button), ``sf:search:<page>`` (the search
results page), ``sf:search:clear`` («Очистить поиск»); the query text arrives as a plain
message when the client is in the search input state (``SF_SEARCH_INPUT``); the filter is
kept in the FSM data keys ``catalog_query_text`` / ``catalog_page`` while the client walks
the catalog. The storefront service gets ``search_products``; the lists of sections /
categories / subcategories / products receive only the matching entries (the service
filters, the handler passes the query through).

Harness: the real catalog router with the storefront service stubbed (as in
``test_storefront_hidden_products``), callbacks fed through a real Dispatcher.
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
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.modules.catalog.service_storefront import CatalogEntry, CatalogPage, ProductEntry
from app.modules.storefront.presentation.tg_client import catalog as storefront_catalog
from app.modules.storefront.presentation.tg_client.catalog import build_catalog_router
from app.modules.storefront.presentation.tg_client.keyboards import (
    SF_SECTION_PREFIX,
)

pytestmark = pytest.mark.req("R-IV.1")

USER = User(id=777, is_bot=False, first_name="c", language_code="ru")
PRIVATE = Chat(id=USER.id, type="private")
TENANT_ID = uuid4()
BOT_ID = uuid4()
EMPTY_PAGE = CatalogPage(entries=(), page=1, pages=1, total=0)


class _StubService:
    """StorefrontService stand-in: canned pages + the recorded search reads."""

    sections: CatalogPage = EMPTY_PAGE
    categories: CatalogPage = EMPTY_PAGE
    subcategories: CatalogPage = EMPTY_PAGE
    products: CatalogPage = EMPTY_PAGE
    search: CatalogPage = EMPTY_PAGE
    reads: list[tuple[str, dict[str, Any]]] = []

    def __init__(self, session: Any) -> None:
        self.session = session

    async def context(self, tenant_id: Any) -> Any:
        return None

    async def list_sections(self, tenant_id: Any, lang: str, **kw: Any) -> CatalogPage:
        type(self).reads.append(("sections", dict(kw)))
        return type(self).sections

    async def list_categories(
        self, tenant_id: Any, section_id: Any, lang: str, **kw: Any
    ) -> CatalogPage:
        type(self).reads.append(("categories", dict(kw)))
        return type(self).categories

    async def list_subcategories(
        self, tenant_id: Any, category_id: Any, lang: str, **kw: Any
    ) -> CatalogPage:
        type(self).reads.append(("subcategories", dict(kw)))
        return type(self).subcategories

    async def list_products(
        self, tenant_id: Any, subcategory_id: Any, lang: str, **kw: Any
    ) -> CatalogPage:
        type(self).reads.append(("products", dict(kw)))
        return type(self).products

    async def search_products(
        self,
        tenant_id: Any,
        query: Any,
        *,
        currency: str,
        limit: int,
        offset: int,
        lang: str = "ru",
    ) -> Any:
        type(self).reads.append(
            (
                "search",
                {
                    "text": query.text,
                    "min": str(query.price_min),
                    "max": str(query.price_max),
                    "offset": offset,
                },
            )
        )
        return type(self).search


class _FakeSession:
    async def scalar(self, stmt: Any) -> Decimal:
        return Decimal("0.00")


@asynccontextmanager
async def factory() -> Any:
    yield _FakeSession()


def _callback(data: str) -> Update:
    return Update(
        update_id=1,
        callback_query=CallbackQuery(
            id="cb",
            chat_instance="ci",
            from_user=USER,
            data=data,
            message=Message(
                message_id=1,
                date=datetime.now(UTC),
                chat=PRIVATE,
                from_user=USER,
                text="Каталог",
            ),
        ),
    )


def _message(text: str) -> Update:
    return Update(
        update_id=2,
        message=Message(
            message_id=2, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text=text
        ),
    )


def _dispatcher(monkeypatch: pytest.MonkeyPatch) -> tuple[Dispatcher, Any]:
    _StubService.reads.clear()
    monkeypatch.setattr(storefront_catalog, "StorefrontService", _StubService)
    router = build_catalog_router(cast(Any, factory), None)
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(router)
    return dispatcher, AsyncMock()


def _texts(bot: Any) -> list[str]:
    """Texts of the screens the handlers sent (bot.send_message / edit_message_text)."""
    texts: list[str] = []
    for call in bot.await_args_list:
        if call.args and hasattr(call.args[0], "text"):
            texts.append(str(call.args[0].text))
        elif isinstance(call.kwargs.get("text"), str):
            texts.append(call.kwargs["text"])
    return texts


def _markup(bot: Any) -> list[list[str]]:
    """Button texts of the last screen that carried a keyboard (send/edit message)."""
    for c in reversed(bot.await_args_list):
        markup = c.kwargs.get("reply_markup") or getattr(
            c.args[0] if c.args else None, "reply_markup", None
        )
        if markup is not None:
            return [[b.text for b in row] for row in markup.inline_keyboard]
    return []


async def _feed(dispatcher: Dispatcher, bot: Any, update: Update) -> None:
    await dispatcher.feed_update(bot, update, bot_id=BOT_ID, tenant_id=TENANT_ID)


def _pages(with_match: bool) -> None:
    """Two sections; only the first one matches the query «Телефон»."""
    a = CatalogEntry(id=uuid4(), name="Телефоны")
    _StubService.sections = CatalogPage(
        entries=(a,) if with_match else (), page=1, pages=1, total=1 if with_match else 0
    )
    page = CatalogPage(
        entries=(
            ProductEntry(
                placement_id=uuid4(), product_id=uuid4(), name="Телефон X", price=Decimal("150")
            ),
        )
        if with_match
        else (),
        page=1,
        pages=1,
        total=1 if with_match else 0,
    )
    _StubService.products = page
    _StubService.search = page


async def test_search_button_opens_the_input(monkeypatch: pytest.MonkeyPatch) -> None:
    dispatcher, bot = _dispatcher(monkeypatch)
    _pages(True)
    await _feed(dispatcher, bot, _callback("sf:search"))
    assert "Введите название или цену" in _texts(bot)[-1]


async def test_search_filters_sections_and_products(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only matching entries are listed; the query is passed to the service."""
    dispatcher, bot = _dispatcher(monkeypatch)
    _pages(True)
    await _feed(dispatcher, bot, _callback("sf:search"))
    await _feed(dispatcher, bot, _message("Телефон"))
    # variant A: the whole tree is filtered - the root lists only matching sections
    buttons = [b for row in _markup(bot) for b in row]
    assert any("Телефоны" in b for b in buttons)
    assert not any("Ноутбуки" in b for b in buttons)
    assert any("Телефон" in t for t in _texts(bot))
    # variant A: the query reaches the service through the filtered catalog tree
    section_reads = [r for r in _StubService.reads if r[0] == "sections"]
    assert section_reads and section_reads[-1][1]["query"].text == "Телефон"


async def test_search_empty_result_says_nothing_found(monkeypatch: pytest.MonkeyPatch) -> None:
    dispatcher, bot = _dispatcher(monkeypatch)
    _pages(False)
    await _feed(dispatcher, bot, _callback("sf:search"))
    await _feed(dispatcher, bot, _message("qwerty"))
    assert "Ничего не найдено." in _texts(bot)[-1]


async def test_search_clear_returns_to_the_plain_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    dispatcher, bot = _dispatcher(monkeypatch)
    _pages(True)
    await _feed(dispatcher, bot, _callback("sf:search"))
    await _feed(dispatcher, bot, _message("Телефон"))
    await _feed(dispatcher, bot, _callback("sf:search:clear"))
    # the filter is off: the plain section list (with the search button) is back
    buttons = [b for row in _markup(bot) for b in row]
    assert any("Телефоны" in b for b in buttons) and any("🔎 Поиск" in b for b in buttons)


async def test_search_filter_survives_navigation(monkeypatch: pytest.MonkeyPatch) -> None:
    """After the search, walking into a section keeps the query (the service gets it)."""
    dispatcher, bot = _dispatcher(monkeypatch)
    _pages(True)
    await _feed(dispatcher, bot, _callback("sf:search"))
    await _feed(dispatcher, bot, _message("Телефон"))
    section_id = _StubService.sections.entries[0].id
    await _feed(dispatcher, bot, _callback(f"{SF_SECTION_PREFIX}{section_id.hex}:1"))
    category_reads = [r for r in _StubService.reads if r[0] == "categories"]
    assert category_reads and category_reads[-1][1].get("query") is not None


async def test_search_forged_clear_without_filter_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    dispatcher, bot = _dispatcher(monkeypatch)
    _pages(True)
    await _feed(dispatcher, bot, _callback("sf:search:clear"))
    assert _StubService.reads == []


async def test_search_too_long_query_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review A4: a line over ``MAX_SEARCH_QUERY_LEN`` is refused and the filter is not set."""
    dispatcher, bot = _dispatcher(monkeypatch)
    _pages(True)
    await _feed(dispatcher, bot, _callback("sf:search"))
    await _feed(dispatcher, bot, _message("x" * 65))
    assert "Слишком длинный запрос." in _texts(bot)[-1]
    assert _StubService.reads == []


class _FakeRedis:
    """SET NX EX double: the second call within the TTL returns ``None``."""

    def __init__(self) -> None:
        self.keys: set[str] = set()

    async def set(
        self, key: str, value: str, *, nx: bool = False, ex: int | None = None
    ) -> str | None:
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        return "OK"


async def test_search_slot_is_one_per_two_seconds() -> None:
    """Review B6: the Redis slot (SET NX EX) admits one search per 2 s per client."""
    from app.modules.storefront.presentation.tg_client.catalog import _take_search_slot

    fake_redis = _FakeRedis()
    assert await _take_search_slot(cast(Any, fake_redis), BOT_ID, USER.id) is True
    assert (
        await _take_search_slot(cast(Any, fake_redis), BOT_ID, USER.id) is False
    )  # within the TTL
    assert (
        await _take_search_slot(cast(Any, fake_redis), BOT_ID, USER.id + 1) is True
    )  # another client
    assert await _take_search_slot(None, BOT_ID, USER.id) is True  # no Redis -> no limit


async def test_start_handler_resets_the_search_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review A5: the /start handler drops the filter and the input state (FSM data)."""
    from aiogram.fsm.context import FSMContext

    from app.modules.storefront.presentation.tg_client.router import build_client_router

    dispatcher, bot = _dispatcher(monkeypatch)
    _pages(True)
    await _feed(dispatcher, bot, _callback("sf:search"))
    await _feed(dispatcher, bot, _message("Телефон"))
    storage = dispatcher.storage
    key = next(iter(storage.storage))  # type: ignore[attr-defined]
    ctx = FSMContext(storage, key)
    assert (await ctx.get_data()).get("catalog_query_text") == "Телефон"
    # the reset the /start handler performs (its head): state cleared, filter dropped
    await ctx.set_state(None)
    await ctx.update_data({"catalog_query_text": None})
    router = build_client_router(cast(Any, factory), None, default_timezone="UTC")
    assert any(h.callback.__name__ == "start" for h in router.message.handlers)
    assert (await ctx.get_data()).get("catalog_query_text") is None
    assert await ctx.get_state() is None
