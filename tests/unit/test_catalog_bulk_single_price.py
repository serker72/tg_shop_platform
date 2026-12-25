"""Bulk prices of the catalog admin: one currency, one price (fix-wave III, task 2).

Approved behaviour (2026-12-30): the bulk price editing of products no longer asks for
three prices. «Цены выбранных» opens a currency choice (RUB / USD / EUR, no values - they
differ per product); the chosen currency asks for ONE price which is applied to that
currency's column of every selected product; the other price columns are untouched.
A non-positive / non-numeric input is refused and the input is asked again; «Назад» from
the price window returns to the currency choice; both windows carry the shop heading.

Service contract: ``CatalogService.bulk_set_product_prices`` takes the three prices as
optional values (``None`` = leave the column as is), validates the given ones (> 0), audits
every product and publishes the unchanged ``bulk_set_prices`` tenant-log event.

Bulk OVERRIDE prices of placements (task 2, addendum, user choice «variant 2»): «Цены
выбранных» on the placement bulk window opens the same currency choice; the chosen
currency asks for ONE override price; «-» resets the override of that currency to NULL
(base price); the other override columns are untouched.

Service contract: ``CatalogService.bulk_set_placement_prices`` takes the three prices as
optional values (``None`` = leave the override as is) plus explicit ``clear_price_*``
flags (reset to NULL), validates the given ones (> 0), audits every placement and
publishes the unchanged ``bulk_set_prices`` tenant-log event.

Driven like ``test_catalog_single_price_dialog`` (``tests/unit/_master_bot_env.py``).
"""

from __future__ import annotations

import re
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from aiogram_dialog import ShowMode

from app.modules.catalog.presentation.tg_master import catalog as cat
from app.shared_kernel.domain.exceptions import DomainError, ValidationError
from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_catalog_service import (
    ACTOR,
    TENANT,
    _entity,
    make_service,
)
from tests.unit.test_catalog_service import (
    _placement as _svc_placement,
)
from tests.unit.test_catalog_single_price_dialog import CURRENCIES, SinglePriceCatalog
from tests.unit.test_dialog_catalog import _open_catalog, _placement, _row, _snapshot

pytestmark = pytest.mark.req("R-III.1")

_NAV = {"⬅️ Назад", "🏠 В меню"}
_OTHERS: dict[str, dict[str, Decimal]] = {
    "RUB": {"price_rub": Decimal("10"), "price_usd": Decimal("2"), "price_eur": Decimal("3")},
    "USD": {"price_rub": Decimal("1"), "price_usd": Decimal("20"), "price_eur": Decimal("3")},
    "EUR": {"price_rub": Decimal("1"), "price_usd": Decimal("2"), "price_eur": Decimal("30")},
}


class BulkPriceCatalog(SinglePriceCatalog):
    """``SinglePriceCatalog`` + the bulk product price mutation, recorded as kwargs."""

    def __init__(self, tenant_id: UUID, currency: str = "RUB") -> None:
        super().__init__(tenant_id, currency)
        self.bulk_price_calls: list[tuple[list[UUID], dict[str, Any]]] = []

    async def bulk_set_product_prices(
        self, actor: int, tenant_id: UUID, product_ids: list[UUID], **kw: Any
    ) -> int:
        self._check(tenant_id)
        self.bulk_price_calls.append((list(product_ids), dict(kw)))
        for pid in product_ids:
            product = self._get(self.products, pid, "product_not_found")
            for code in CURRENCIES:
                if kw.get(f"clear_price_{code.lower()}"):
                    setattr(product, f"price_{code.lower()}", None)
                elif kw.get(f"price_{code.lower()}") is not None:
                    setattr(product, f"price_{code.lower()}", kw[f"price_{code.lower()}"])
        return len(product_ids)


def _priced(tenant_id: UUID, name: str, **prices: str | None) -> SimpleNamespace:
    """Product with the given prices (a currency without a value is not priced)."""
    product = _row(
        tenant_id,
        name_i18n={"ru": name},
        description_i18n=None,
        media={},
        is_unlimited=False,
    )
    for code in CURRENCIES:
        value = prices.get(code)
        setattr(product, f"price_{code.lower()}", None if value is None else Decimal(value))
    return product


def _env(tenant: SimpleNamespace, fake: BulkPriceCatalog) -> Env:
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    env.settings[tenant.id].currency = fake.currency
    return env


async def _to_bulk(env: Env, tenant: SimpleNamespace, fake: BulkPriceCatalog) -> None:
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press("Массово")
    for product in fake.products.values():
        await env.press(f".*{product.name_i18n['ru']}.*", regex=True)
    assert f"Выбрано: {len(fake.products)}" in env.text()


# --- dialog -------------------------------------------------------------------------------


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_bulk_prices_choice_then_one_price_saves_only_that_currency(
    currency: str,
) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = BulkPriceCatalog(tenant.id)
    first = _priced(tenant.id, "Первый", RUB="10")
    second = _priced(tenant.id, "Второй", RUB="20", USD="2")
    fake.products[first.id] = first
    fake.products[second.id] = second
    env = _env(tenant, fake)
    await _to_bulk(env, tenant, fake)

    await env.press("Цены выбранных")
    # (1) the currency choice: RUB / USD / EUR, no values (they differ per product)
    buttons = env.buttons()
    # task-01b п.4: the shop currency carries the ✅ marker and goes first.
    for code in CURRENCIES:
        assert sum(1 for b in buttons if b.lstrip("✅ ") == code) == 1, (code, buttons)
    assert "10" not in env.text() and "20" not in env.text()
    assert _NAV <= set(buttons)

    await env.press(currency)
    # (2) one price in the chosen currency
    text = env.text()
    assert currency in text and "три цены" not in text
    others = set(CURRENCIES) - {currency}
    assert not others & set(re.findall(r"\b(?:RUB|USD|EUR)\b", text))

    # (3) a non-positive / non-numeric price is refused, the input repeats
    for bad in ("0", "-5", "abc"):
        await env.send(bad)
        assert "Некорректная цена" in env.text()  # refused
        assert fake.bulk_price_calls == []
        assert currency in env.text() and "три цены" not in env.text()
    # fix-wave III review: the refused input re-sends the window and deletes the old one
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND
    env.messages.show_modes = []
    await env.send(" 33 ")
    # (4) ONE service call: the chosen currency only, other columns untouched
    assert len(fake.bulk_price_calls) == 1
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND
    ids, kw = fake.bulk_price_calls[0]
    assert set(ids) == {first.id, second.id}
    assert Decimal(str(kw[f"price_{currency.lower()}"])) == Decimal("33")
    for other in others:
        assert kw.get(f"price_{other.lower()}") is None
    for product in (first, second):
        assert getattr(product, f"price_{currency.lower()}") == Decimal("33")
    assert first.price_rub == (Decimal("33") if currency == "RUB" else Decimal("10"))
    assert second.price_usd == (Decimal("33") if currency == "USD" else Decimal("2"))
    assert first.price_eur == (Decimal("33") if currency == "EUR" else None)
    assert "Массово" in env.text()  # back on the bulk window


async def test_bulk_prices_back_returns_to_currency_choice() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = BulkPriceCatalog(tenant.id)
    fake.products[_priced(tenant.id, "Товар", RUB="10").id] = _priced(tenant.id, "Товар", RUB="10")
    env = _env(tenant, fake)
    await _to_bulk(env, tenant, fake)
    await env.press("Цены выбранных")
    await env.press("USD")
    assert "USD" in env.text()
    await env.press("Назад")  # (5) price -> currency choice
    for code in CURRENCIES:
        assert sum(1 for b in env.buttons() if b.lstrip("✅ ") == code) == 1
    await env.press("Назад")  # currency choice -> bulk window
    assert "Массово" in env.text()
    assert fake.bulk_price_calls == []


async def test_bulk_prices_windows_carry_shop_heading() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = BulkPriceCatalog(tenant.id)
    product = _priced(tenant.id, "Товар", RUB="10")
    fake.products[product.id] = product
    env = _env(tenant, fake)
    await _to_bulk(env, tenant, fake)
    await env.press("Цены выбранных")
    assert "<b>Магазин: Shop</b>" in env.text()  # (6) heading in the currency window
    await env.press("EUR")
    assert "<b>Магазин: Shop</b>" in env.text()  # and in the price window


# --- C. «-» clears the bulk price of a NON-base currency -----------------------------------#
#
# Fix-wave III review, contract as in ``test_catalog_single_price_dialog`` (part C):
# ``bulk_set_product_prices`` receives ``clear_price_<c>=True`` for the chosen non-base
# currency; the price of the shop currency can NOT be cleared.

_CLEAR_REFUSAL = (
    "Нельзя очистить цену в основной валюте магазина ({currency}). "
    "Сначала смените валюту магазина или выключите позицию."
)


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_bulk_prices_dash_clears_only_non_base_currency(currency: str) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = BulkPriceCatalog(tenant.id, currency)
    other = next(c for c in CURRENCIES if c != currency)
    first = _priced(tenant.id, "Первый", **{currency: "10", other: "2"})
    second = _priced(tenant.id, "Второй", **{currency: "20", other: "3"})
    fake.products[first.id] = first
    fake.products[second.id] = second
    env = _env(tenant, fake)
    await _to_bulk(env, tenant, fake)
    await env.press("Цены выбранных")
    await env.press(other)
    assert "-" in env.text()  # (г) the bulk prompt mentions «-»
    await env.send("-")
    assert len(fake.bulk_price_calls) == 1
    ids, kw = fake.bulk_price_calls[0]
    assert set(ids) == {first.id, second.id}
    assert kw.get(f"clear_price_{other.lower()}") is True
    for code in CURRENCIES:
        if code != other:
            assert kw.get(f"clear_price_{code.lower()}") is None
        assert kw.get(f"price_{code.lower()}") is None
    for product, base in ((first, "10"), (second, "20")):
        assert getattr(product, f"price_{other.lower()}") is None  # cleared
        assert getattr(product, f"price_{currency.lower()}") == Decimal(base)  # base untouched
    assert "Массово" in env.text()


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_bulk_prices_dash_base_currency_is_refused(currency: str) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = BulkPriceCatalog(tenant.id, currency)
    product = _priced(tenant.id, "Товар", **{currency: "10"})
    fake.products[product.id] = product
    env = _env(tenant, fake)
    await _to_bulk(env, tenant, fake)
    await env.press("Цены выбранных")
    await env.press(currency)
    await env.send("-")
    assert env.bot.replies, "no refusal reply"  # a text input is refused with a reply
    assert env.bot.replies[-1][0] == _CLEAR_REFUSAL.format(currency=currency), env.bot.replies
    assert fake.bulk_price_calls == []
    await env.press("Назад")  # «Назад» still works
    for code in CURRENCIES:
        assert sum(1 for b in env.buttons() if b.lstrip("✅ ") == code) == 1
    await env.press(currency)
    await env.send("5")  # a repeated input works after the refusal
    assert len(fake.bulk_price_calls) == 1
    assert Decimal(str(fake.bulk_price_calls[0][1][f"price_{currency.lower()}"])) == Decimal("5")


@pytest.mark.parametrize("bad", ["0", "-5", "abc"])
async def test_bulk_prices_dash_refuses_bad_input(bad: str) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = BulkPriceCatalog(tenant.id)
    product = _priced(tenant.id, "Товар", RUB="10")
    fake.products[product.id] = product
    env = _env(tenant, fake)
    await _to_bulk(env, tenant, fake)
    await env.press("Цены выбранных")
    await env.press("USD")
    await env.send(bad)
    assert fake.bulk_price_calls == []
    assert "Некорректная цена" in env.text()
    await env.send("-")  # «-» still clears after a refused input
    assert len(fake.bulk_price_calls) == 1
    assert fake.bulk_price_calls[0][1].get("clear_price_usd") is True


# --- bulk override prices of placements (one currency) ------------------------------------


class BulkPlacementCatalog(BulkPriceCatalog):
    """``BulkPriceCatalog`` + the placement bulk override mutation, recorded as kwargs."""

    def __init__(self, tenant_id: UUID, currency: str = "RUB") -> None:
        super().__init__(tenant_id, currency)
        self.bulk_placement_price_calls: list[tuple[list[UUID], dict[str, Any]]] = []

    async def bulk_set_placement_prices(
        self, actor: int, tenant_id: UUID, placement_ids: list[UUID], **kw: Any
    ) -> int:
        self._check(tenant_id)
        self.bulk_placement_price_calls.append((list(placement_ids), dict(kw)))
        for pid in placement_ids:
            placement = self._get(self.placements, pid, "placement_not_found")
            for code in CURRENCIES:
                field = f"price_override_{code.lower()}"
                if kw.get(f"clear_price_{code.lower()}"):
                    setattr(placement, field, None)
                elif kw.get(f"price_{code.lower()}") is not None:
                    setattr(placement, field, kw[f"price_{code.lower()}"])
        return len(placement_ids)


def _add_overridden(
    fake: BulkPlacementCatalog, tenant: SimpleNamespace, name: str, **overrides: str
) -> SimpleNamespace:
    """Placement with the given override prices (a currency without a value has none)."""
    subcategory = _row(tenant.id, name_i18n={"ru": name})
    placement = _placement(tenant.id, uuid4(), subcategory.id)
    for code in CURRENCIES:
        value = overrides.get(code)
        setattr(
            placement, f"price_override_{code.lower()}", None if value is None else Decimal(value)
        )
    fake.subcategories[subcategory.id] = subcategory
    fake.placements[placement.id] = placement
    return placement


async def _to_placement_bulk(env: Env, tenant: SimpleNamespace, fake: BulkPlacementCatalog) -> None:
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press(".*ассово.*", regex=True)
    names = {sc.id: sc.name_i18n["ru"] for sc in fake.subcategories.values()}
    for placement in fake.placements.values():
        await env.press(f".*{names[placement.subcategory_id]}.*", regex=True)
    assert "Выбрано:" in env.text()


def _placement_env(fake: BulkPlacementCatalog, tenant: SimpleNamespace) -> Env:
    product = _priced(tenant.id, "Товар", RUB="10")
    fake.products[product.id] = product
    for placement in fake.placements.values():
        placement.product_id = product.id
    return _env(tenant, fake)


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_bulk_placement_prices_choice_then_one_price_saves_only_that_currency(
    currency: str,
) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = BulkPlacementCatalog(tenant.id)
    first = _add_overridden(fake, tenant, "Первая", RUB="5")
    second = _add_overridden(fake, tenant, "Вторая", RUB="6", USD="2")
    env = _placement_env(fake, tenant)
    await _to_placement_bulk(env, tenant, fake)

    await env.press("Цены выбранных")
    # (1) the currency choice: RUB / USD / EUR, no values, the shop heading
    buttons = env.buttons()
    # task-01b п.4: the shop currency carries the ✅ marker and goes first.
    for code in CURRENCIES:
        assert sum(1 for b in buttons if b.lstrip("✅ ") == code) == 1, (code, buttons)
    assert "<b>Магазин: Shop</b>" in env.text()
    assert "три цены" not in env.text() and _NAV <= set(buttons)

    await env.press(currency)
    # (2) one override price in the chosen currency
    text = env.text()
    assert currency in text and "три цены" not in text and "<b>Магазин: Shop</b>" in text
    others = set(CURRENCIES) - {currency}
    assert not others & set(re.findall(r"\b(?:RUB|USD|EUR)\b", text))

    # (3) a non-positive / non-numeric price is refused, the input repeats
    for bad in ("0", "-5", "abc"):
        await env.send(bad)
        assert "Некорректная цена" in env.text()
        assert fake.bulk_placement_price_calls == []
        assert currency in env.text()

    await env.send(" 33 ")
    # (4) ONE service call: the chosen currency only, other overrides untouched
    assert len(fake.bulk_placement_price_calls) == 1
    ids, kw = fake.bulk_placement_price_calls[0]
    assert set(ids) == {first.id, second.id}
    assert Decimal(str(kw[f"price_{currency.lower()}"])) == Decimal("33")
    for other in others:
        assert kw.get(f"price_{other.lower()}") is None
        assert not kw.get(f"clear_price_{other.lower()}")
    field = f"price_override_{currency.lower()}"
    assert getattr(first, field) == Decimal("33")
    assert getattr(second, field) == Decimal("33")
    assert first.price_override_rub == (Decimal("33") if currency == "RUB" else Decimal("5"))
    assert second.price_override_usd == (Decimal("33") if currency == "USD" else Decimal("2"))
    assert second.price_override_eur == (Decimal("33") if currency == "EUR" else None)
    assert "Массово" in env.text()  # back on the placement bulk window


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_bulk_placement_prices_dash_resets_only_that_currency(currency: str) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = BulkPlacementCatalog(tenant.id)
    placement = _add_overridden(fake, tenant, "Единственная", RUB="5", USD="6", EUR="7")
    env = _placement_env(fake, tenant)
    await _to_placement_bulk(env, tenant, fake)
    await env.press("Цены выбранных")
    await env.press(currency)
    assert "-" in env.text()  # the prompt mentions the reset

    await env.send("-")
    assert len(fake.bulk_placement_price_calls) == 1
    _, kw = fake.bulk_placement_price_calls[0]
    assert kw == {f"clear_price_{currency.lower()}": True}
    assert getattr(placement, f"price_override_{currency.lower()}") is None
    for other in set(CURRENCIES) - {currency}:
        assert getattr(placement, f"price_override_{other.lower()}") == Decimal(
            {"RUB": "5", "USD": "6", "EUR": "7"}[other]
        )
    assert "Массово" in env.text()


async def test_bulk_placement_prices_back_returns_to_currency_choice() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = BulkPlacementCatalog(tenant.id)
    _add_overridden(fake, tenant, "Первая")
    env = _placement_env(fake, tenant)
    await _to_placement_bulk(env, tenant, fake)
    await env.press("Цены выбранных")
    await env.press("USD")
    assert "USD" in env.text()
    await env.press("Назад")  # price -> currency choice
    for code in CURRENCIES:
        assert sum(1 for b in env.buttons() if b.lstrip("✅ ") == code) == 1
    await env.press("Назад")  # currency choice -> placement bulk window
    assert "Массово" in env.text()
    assert fake.bulk_placement_price_calls == []


# --- service: bulk override prices of placements ------------------------------------------


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_bulk_set_placement_prices_changes_only_the_given_currency(
    currency: str,
) -> None:
    service = make_service()
    before = _OTHERS[currency]
    placements = []
    for _ in range(2):
        placement = _svc_placement()
        for field, value in before.items():
            setattr(placement, f"price_override_{field.removeprefix('price_')}", value)
        placements.append(placement)
    cast(Any, service.placements).list_by_ids.return_value = placements
    field = f"price_{currency.lower()}"
    count = await service.bulk_set_placement_prices(
        ACTOR, TENANT, [p.id for p in placements], **cast(dict[str, Any], {field: Decimal("9")})
    )
    assert count == 2
    for placement in placements:
        assert getattr(placement, f"price_override_{currency.lower()}") == Decimal("9")
        for other, value in before.items():
            if other != field:
                assert getattr(placement, f"price_override_{other.removeprefix('price_')}") == value
    assert cast(Any, service.audit).record.await_count == 2
    cast(Any, service.session).commit.assert_awaited_once()


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_bulk_set_placement_prices_clear_resets_only_that_currency(
    currency: str,
) -> None:
    service = make_service()
    placement = _svc_placement()
    for field, value in _OTHERS[currency].items():
        setattr(placement, f"price_override_{field.removeprefix('price_')}", value)
    cast(Any, service.placements).list_by_ids.return_value = [placement]
    count = await service.bulk_set_placement_prices(
        ACTOR,
        TENANT,
        [placement.id],
        **cast(dict[str, Any], {f"clear_price_{currency.lower()}": True}),
    )
    assert count == 1
    assert getattr(placement, f"price_override_{currency.lower()}") is None
    for other, value in _OTHERS[currency].items():
        if other != f"price_{currency.lower()}":
            assert getattr(placement, f"price_override_{other.removeprefix('price_')}") == value


# --- dialog: a corrupted currency of the override modes --------------------------------------


@pytest.mark.parametrize("mode", ["placement", "bulk_placement"])
@pytest.mark.parametrize("value", [Decimal("5"), None], ids=["price", "dash"])
async def test_override_price_with_corrupted_currency_is_refused(
    mode: str, value: Decimal | None
) -> None:
    """The override kwargs are keyed by ``price_currency``: a value outside
    ``PRICE_CODES`` (corrupted dialog data) is refused with ``unknown_shop_currency``
    before any mutation (no unknown keyword reaches the service)."""
    manager = SimpleNamespace(
        dialog_data={"price_mode": mode, "price_currency": "XXX", "placement_id": "1" * 32}
    )
    with pytest.raises(DomainError) as error:
        await cat._single_price_apply(cast(Any, manager), value)
    assert error.value.code == "unknown_shop_currency"


async def test_bulk_set_placement_prices_refuses_nothing_to_change() -> None:
    service = make_service()
    cast(Any, service.placements).list_by_ids.return_value = []
    with pytest.raises(ValidationError) as caught:
        await service.bulk_set_placement_prices(ACTOR, TENANT, [uuid4()])
    assert caught.value.code == "nothing_to_change"
    cast(Any, service.session).commit.assert_not_awaited()


async def test_bulk_set_placement_prices_refuses_set_and_clear_together() -> None:
    service = make_service()
    with pytest.raises(ValidationError):
        await service.bulk_set_placement_prices(
            ACTOR, TENANT, [uuid4()], price_rub=Decimal("5"), clear_price_rub=True
        )
    cast(Any, service.session).commit.assert_not_awaited()


@pytest.mark.parametrize("bad", ["0", "-1", "1.234"])
async def test_bulk_set_placement_prices_refuses_bad_price(bad: str) -> None:
    service = make_service()
    placement = _svc_placement()
    cast(Any, service.placements).list_by_ids.return_value = [placement]
    with pytest.raises(ValidationError):
        await service.bulk_set_placement_prices(
            ACTOR, TENANT, [placement.id], price_eur=Decimal(bad)
        )
    cast(Any, service.session).commit.assert_not_awaited()


# --- service ------------------------------------------------------------------------------


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_bulk_set_product_prices_changes_only_the_given_currency(currency: str) -> None:
    service = make_service()
    first, second = _entity(), _entity()
    before = _OTHERS[currency]
    for product in (first, second):
        for field, value in before.items():
            setattr(product, field, value)
    cast(Any, service.products).list_by_ids.return_value = [first, second]
    field = f"price_{currency.lower()}"
    count = await service.bulk_set_product_prices(
        ACTOR, TENANT, [first.id, second.id], **cast(dict[str, Any], {field: Decimal("9")})
    )
    assert count == 2
    for product in (first, second):
        assert getattr(product, field) == Decimal("9")
        for other, value in before.items():
            if other != field:
                assert getattr(product, other) == value
    assert cast(Any, service.audit).record.await_count == 2
    cast(Any, service.session).commit.assert_awaited_once()


async def test_bulk_set_product_prices_refuses_nothing_to_change() -> None:
    service = make_service()
    product = _entity()
    cast(Any, service.products).list_by_ids.return_value = [product]
    with pytest.raises(ValidationError) as caught:
        await service.bulk_set_product_prices(ACTOR, TENANT, [product.id])
    assert caught.value.code == "nothing_to_change"
    cast(Any, service.session).commit.assert_not_awaited()


@pytest.mark.parametrize("bad", ["0", "-1", "1.234"])
async def test_bulk_set_product_prices_refuses_bad_price(bad: str) -> None:
    service = make_service()
    product = _entity()
    cast(Any, service.products).list_by_ids.return_value = [product]
    with pytest.raises(ValidationError):
        await service.bulk_set_product_prices(ACTOR, TENANT, [product.id], price_usd=Decimal(bad))
    cast(Any, service.session).commit.assert_not_awaited()
