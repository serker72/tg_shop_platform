"""Unit tests of the storefront read service (task-07): override resolving,
localization fallback, the store gate, tenant scope in SQL, server-side page
clamping, unlimited availability and the plain-button pager row. The session is a
scripted fake; the DB behaviour is covered by tests/integration/test_storefront_catalog.py.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.core.i18n import DEFAULT_LOCALE
from app.modules.catalog.service_storefront import (
    ProductCard,
    StorefrontService,
    effective_description,
    effective_price,
)
from app.modules.storefront.presentation.tg_client.catalog import (
    CAPTION_MAX_CHARS,
    TEXT_MAX_CHARS,
    _card_text,
    _pager_buttons,
)

pytestmark = pytest.mark.req("R-III.1", "R-III.4")

TENANT = uuid4()


def _ctx_row(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "is_active": True,
        "is_deleted": False,
        "is_store_open": True,
        "currency": "RUB",
        "default_language_code": "en",
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _card_row(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "placement_id": uuid4(),
        "product_id": uuid4(),
        "subcategory_id": uuid4(),
        "name_i18n": {"en": "Item"},
        "description_i18n": {"en": "Base"},
        "description_override_i18n": None,
        "price_rub": Decimal("10.00"),
        "price_usd": Decimal("1.00"),
        "price_eur": Decimal("1.00"),
        "price_override_rub": None,
        "price_override_usd": None,
        "price_override_eur": None,
        "is_unlimited": False,
        "media": {"card_photo": "catalog/cards/x.jpg"},
    }
    base.update(kw)
    return SimpleNamespace(**base)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def all(self) -> list[Any]:
        return list(self._rows)


class FakeSession:
    """Scripted execute results (one per call) + a fixed scalar answer."""

    def __init__(self, *results: list[Any], scalar: Any = None) -> None:
        self._results = list(results)
        self._scalar = scalar
        self.statements: list[Any] = []

    async def execute(self, stmt: Any) -> _Result:
        self.statements.append(stmt)
        return _Result(self._results.pop(0) if self._results else [])

    async def scalar(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        return self._scalar


# --- effective price / description (override ?? base) --------------------------------------


@pytest.mark.parametrize("currency", ["RUB", "USD", "EUR"])
def test_effective_price_override_wins(currency: str) -> None:
    suffix = currency.lower()
    placement = SimpleNamespace(**{f"price_override_{suffix}": Decimal("5.00")})
    product = SimpleNamespace(**{f"price_{suffix}": Decimal("10.00")})
    assert effective_price(placement, product, currency) == Decimal("5.00")


@pytest.mark.parametrize("currency", ["RUB", "USD", "EUR"])
def test_effective_price_falls_back_to_base(currency: str) -> None:
    suffix = currency.lower()
    placement = SimpleNamespace(**{f"price_override_{suffix}": None})
    product = SimpleNamespace(**{f"price_{suffix}": Decimal("10.00")})
    assert effective_price(placement, product, currency) == Decimal("10.00")


def test_effective_description_override_and_fallback_chain() -> None:
    product = SimpleNamespace(description_i18n={"ru": "База", "en": "Base"})
    override = SimpleNamespace(description_override_i18n={"ru": "Своё"})
    assert effective_description(override, product, "ru", "en") == "Своё"
    # override without the client language -> shop default key of the override
    assert effective_description(override, product, "de", "ru") == "Своё"
    # empty override -> localized base description
    empty = SimpleNamespace(description_override_i18n={})
    assert effective_description(empty, product, "de", "en") == "Base"
    assert effective_description(empty, product, "ru", "en") == "База"
    # nothing anywhere -> empty string, never a crash
    none = SimpleNamespace(description_override_i18n=None)
    bare = SimpleNamespace(description_i18n=None)
    assert effective_description(none, bare, "ru", "en") == ""


# --- storefront gate ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "row",
    [
        None,
        _ctx_row(is_active=False),
        _ctx_row(is_deleted=True),
        _ctx_row(is_store_open=False),
    ],
)
async def test_context_gate_hides_catalog(row: Any) -> None:
    session = FakeSession([row] if row is not None else [])
    service = StorefrontService(session)  # type: ignore[arg-type]
    assert await service.context(TENANT) is None
    assert len(session.statements) == 1  # no catalog read behind the closed gate


async def test_context_open_returns_currency_and_default() -> None:
    session = FakeSession([_ctx_row(currency="USD")])
    ctx = await StorefrontService(session).context(TENANT)  # type: ignore[arg-type]
    assert ctx is not None and ctx.currency == "USD" and ctx.default_language == "en"


async def test_context_null_default_uses_global_then_default_locale() -> None:
    session = FakeSession([_ctx_row(default_language_code=None)], scalar="ru")
    ctx = await StorefrontService(session).context(TENANT)  # type: ignore[arg-type]
    assert ctx is not None and ctx.default_language == "ru"
    session = FakeSession([_ctx_row(default_language_code=None)], scalar=None)
    ctx = await StorefrontService(session).context(TENANT)  # type: ignore[arg-type]
    assert ctx is not None and ctx.default_language == DEFAULT_LOCALE


async def test_closed_store_blocks_every_list_read() -> None:
    session = FakeSession([])
    service = StorefrontService(session)  # type: ignore[arg-type]
    assert await service.list_sections(TENANT, "ru") is None
    assert await service.list_categories(TENANT, uuid4(), "ru") is None
    assert await service.list_subcategories(TENANT, uuid4(), "ru") is None
    assert await service.list_products(TENANT, uuid4(), "ru") is None
    assert await service.get_card(TENANT, uuid4(), "ru") is None


# --- localization + tenant scope ------------------------------------------------------------


async def test_list_sections_localizes_and_filters_by_tenant() -> None:
    row = SimpleNamespace(id=uuid4(), name_i18n={"en": "Books", "ru": "Книги"})
    session = FakeSession([_ctx_row()], [row], scalar=1)
    page = await StorefrontService(session).list_sections(TENANT, "ru")  # type: ignore[arg-type]
    assert page is not None and page.entries[0].name == "Книги"
    # unknown client language -> shop default ("en"), then first available
    session = FakeSession([_ctx_row()], [row], scalar=1)
    page = await StorefrontService(session).list_sections(TENANT, "de")  # type: ignore[arg-type]
    assert page is not None and page.entries[0].name == "Books"
    compiled = session.statements[-1].compile()
    assert TENANT in compiled.params.values()  # tenant scope is pushed into SQL


# --- server-side page clamping ---------------------------------------------------------------


@pytest.mark.parametrize(("requested", "expected"), [(999, 4), (-3, 1), (2, 2)])
async def test_forged_page_is_clamped(requested: int, expected: int) -> None:
    session = FakeSession([_ctx_row()], [], scalar=25)
    page = await StorefrontService(session).list_sections(  # type: ignore[arg-type]
        TENANT, "ru", page=requested, per_page=8
    )
    assert page is not None and page.pages == 4 and page.page == expected


async def test_empty_list_has_one_page() -> None:
    session = FakeSession([_ctx_row()], [], scalar=0)
    page = await StorefrontService(session).list_sections(TENANT, "ru")  # type: ignore[arg-type]
    assert page is not None and page.total == 0 and page.pages == 1 and page.page == 1


# --- card availability -----------------------------------------------------------------------


async def test_unlimited_without_live_units_is_not_purchasable() -> None:
    session = FakeSession([_ctx_row()], [_card_row(is_unlimited=True)], scalar=0)
    card = await StorefrontService(session).get_card(TENANT, uuid4(), "ru")  # type: ignore[arg-type]
    assert card is not None and card.is_unlimited and card.available == 0
    assert card.media_key == "catalog/cards/x.jpg"


async def test_finite_card_counts_available_published_units() -> None:
    session = FakeSession([_ctx_row()], [_card_row()], scalar=3)
    card = await StorefrontService(session).get_card(TENANT, uuid4(), "ru")  # type: ignore[arg-type]
    assert card is not None and not card.is_unlimited and card.available == 3


async def test_card_resolves_override_price_and_description() -> None:
    row = _card_row(price_override_rub=Decimal("5.00"), description_override_i18n={"en": "Own"})
    session = FakeSession([_ctx_row()], [row], scalar=1)
    card = await StorefrontService(session).get_card(TENANT, uuid4(), "en")  # type: ignore[arg-type]
    assert card is not None
    assert card.price == Decimal("5.00") and card.description == "Own"
    assert card.currency == "RUB"


async def test_foreign_or_missing_placement_is_not_found() -> None:
    session = FakeSession([_ctx_row()], [])
    assert (
        await StorefrontService(session).get_card(TENANT, uuid4(), "ru")  # type: ignore[arg-type]
        is None
    )


# --- plain-button pager row -------------------------------------------------------------------


def test_pager_buttons_first_page_hides_backward() -> None:
    buttons = _pager_buttons("sf:sec:", 1, 3)
    assert [b.text for b in buttons] == ["1/3", "Далее", "В конец"]
    assert [b.callback_data for b in buttons] == ["sf:sec:1", "sf:sec:2", "sf:sec:3"]
    assert all(b.text for b in buttons)  # Telegram rejects an empty button text


def test_pager_buttons_last_page_hides_forward() -> None:
    buttons = _pager_buttons("sf:sec:", 3, 3)
    assert [b.text for b in buttons] == ["В начало", "Назад", "3/3"]
    assert [b.callback_data for b in buttons] == ["sf:sec:1", "sf:sec:2", "sf:sec:3"]


def test_pager_buttons_single_page_hidden() -> None:
    assert _pager_buttons("sf:sec:", 1, 1) == []


# --- card media edge shapes (F10) -------------------------------------------------------------


@pytest.mark.parametrize(
    "media",
    [[], {}, {"card_photo": ""}, {"card_photo": 123}, {"other": "x"}, None],
)
async def test_card_media_key_none_for_bad_shapes(media: Any) -> None:
    session = FakeSession([_ctx_row()], [_card_row(media=media)], scalar=1)
    card = await StorefrontService(session).get_card(TENANT, uuid4(), "ru")  # type: ignore[arg-type]
    assert card is not None and card.media_key is None


# --- card text clamp (F1/F2) ------------------------------------------------------------------


def _long_card() -> ProductCard:
    return ProductCard(
        placement_id=uuid4(),
        product_id=uuid4(),
        subcategory_id=uuid4(),
        name="Товар",
        description="Я" * 5000,
        price=Decimal("10.00"),
        currency="RUB",
        is_unlimited=False,
        available=3,
        media_key=None,
    )


@pytest.mark.parametrize("limit", [CAPTION_MAX_CHARS, TEXT_MAX_CHARS])
def test_card_text_clamps_description_keeps_price_and_stock(limit: int) -> None:
    text = _card_text(_long_card(), limit=limit)
    assert len(text) <= limit
    assert text.startswith("Товар\n")
    assert "Цена: 10.00 RUB" in text and "Доступно: 3" in text
    assert "…" in text  # description ellipsized, never the tail


def test_card_text_short_description_untouched() -> None:
    card = _long_card()
    object.__setattr__(card, "description", "Короткое описание")
    text = _card_text(card, limit=CAPTION_MAX_CHARS)
    assert "Короткое описание" in text and "…" not in text
