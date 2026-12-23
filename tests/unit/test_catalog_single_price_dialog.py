"""Single-price dialogs of the catalog admin (fix-wave III, task 2).

Approved behaviour: a product has ONE price in the shop currency.
A. The create wizard asks for one price in the shop currency (RUB / USD / EUR by case),
   refuses a non-positive / non-numeric input and stores the value in the price field of
   that currency; the two other price fields stay ``None``.
B. «Цены» on the product card opens a currency choice (three buttons, the current value
   or «—»); the chosen currency asks for its price only and only that field is saved;
   re-entering the window reflects the new value.

Driven like ``test_dialog_catalog`` (``tests/unit/_master_bot_env.py`` conventions).
"""

from __future__ import annotations

import re
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from aiogram_dialog import ShowMode

from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_dialog_catalog import FakeCatalog, _open_catalog, _product, _row, _snapshot

pytestmark = pytest.mark.req("R-III.1")

CURRENCIES = ("RUB", "USD", "EUR")
_ROW = {"⬅️ Назад", "📋 В список", "🏠 В меню"}


class SinglePriceCatalog(FakeCatalog):
    """``FakeCatalog`` + the single-price contract: currency of the shop and the two
    product price mutations, recorded as keyword arguments."""

    def __init__(self, tenant_id: UUID, currency: str = "RUB") -> None:
        super().__init__(tenant_id)
        self.currency = currency
        self.create_calls: list[dict[str, Any]] = []
        self.price_calls: list[dict[str, Any]] = []

    async def shop_currency(self, actor: int, tenant_id: UUID) -> str:
        self._check(tenant_id)
        return self.currency

    async def create_product(self, actor: int, tenant_id: UUID, **kw: Any) -> SimpleNamespace:
        self._check(tenant_id)
        self.create_calls.append(dict(kw))
        product = _row(
            tenant_id,
            name_i18n={"ru": kw["name"]},
            description_i18n=None,
            media={},
            is_unlimited=False,
        )
        for code in CURRENCIES:
            setattr(product, f"price_{code.lower()}", kw.get(f"price_{code.lower()}"))
        self.products[product.id] = product
        return product

    async def set_product_prices(
        self, actor: int, tenant_id: UUID, product_id: UUID, **kw: Any
    ) -> SimpleNamespace:
        self._check(tenant_id)
        product = self._get(self.products, product_id, "product_not_found")
        self.price_calls.append(dict(kw))
        for code in CURRENCIES:
            if kw.get(f"clear_price_{code.lower()}"):
                setattr(product, f"price_{code.lower()}", None)
                continue
            value = kw.get(f"price_{code.lower()}")
            if value is not None:
                setattr(product, f"price_{code.lower()}", value)
        return product


def _env(
    fake: SinglePriceCatalog, tenant: SimpleNamespace, *, product: SimpleNamespace | None = None
) -> Env:
    if product is not None:
        fake.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    env.settings[tenant.id].currency = fake.currency  # tenant_settings.currency of the shop
    return env


def _priced(tenant_id: UUID, currency: str, price: str | None) -> SimpleNamespace:
    """Product with the only price in ``currency`` (``None`` - not priced yet)."""
    product = _product(tenant_id, "Товар")
    for code in CURRENCIES:
        setattr(product, f"price_{code.lower()}", None)
    setattr(product, f"price_{currency.lower()}", None if price is None else Decimal(price))
    return product


async def _to_create_prices(env: Env, tenant: SimpleNamespace) -> None:
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press("➕ Добавить")
    await env.send("Новый товар")


# --- A. creation: one price in the shop currency ---------------------------------------------


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_create_product_asks_and_saves_one_price_in_shop_currency(currency: str) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = SinglePriceCatalog(tenant.id, currency)
    env = _env(fake, tenant)
    await _to_create_prices(env, tenant)
    text = env.text()
    assert "Введите название позиции" not in text  # advanced to the price step
    assert currency in text  # the prompt names the shop currency code
    assert "три цены" not in text
    other_codes = {"RUB", "USD", "EUR"} - {currency}
    assert not other_codes & set(re.findall(r"\b(?:RUB|USD|EUR)\b", text))
    assert _ROW <= set(env.buttons())
    await env.press("Назад")  # the step-wise «Назад» semantics are kept
    assert "Введите название позиции" in env.text()
    await env.send("Новый товар")  # forward again: the price step is asked anew
    assert currency in env.text()

    await env.send(" 150.50 ")
    assert len(fake.create_calls) == 1
    call = fake.create_calls[0]
    assert call["name"] == "Новый товар"
    assert Decimal(str(call[f"price_{currency.lower()}"])) == Decimal("150.50")
    others = {c for c in CURRENCIES if c != currency}
    assert all(call.get(f"price_{c.lower()}") is None for c in others)
    assert "Позиция: Новый товар" in env.text()  # on the created product card


@pytest.mark.parametrize("currency", CURRENCIES)
@pytest.mark.parametrize("bad", ["0", "-5", "abc", "  ", "1.2.3"], ids=str)
async def test_create_product_refuses_non_positive_or_non_numeric_price(
    currency: str, bad: str
) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = SinglePriceCatalog(tenant.id, currency)
    env = _env(fake, tenant)
    await _to_create_prices(env, tenant)
    before = env.text()
    await env.send(bad)
    # a notice is shown and the price window is kept, nothing is created
    assert env.text() != before or env.bot.popups
    assert currency in env.text() and "Введите название позиции" not in env.text()
    assert fake.create_calls == []
    await env.send("7")
    assert len(fake.create_calls) == 1
    assert Decimal(str(fake.create_calls[0][f"price_{currency.lower()}"])) == Decimal("7")


# --- B. editing: currency choice, one price per chosen currency -----------------------------


async def _open_product_card(env: Env, tenant: SimpleNamespace) -> None:
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    assert "Позиция: Товар" in env.text()


async def test_product_prices_opens_currency_choice_with_current_values() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = SinglePriceCatalog(tenant.id, "RUB")
    env = _env(fake, tenant, product=_priced(tenant.id, "RUB", "10"))
    await _open_product_card(env, tenant)
    assert "None" not in env.text()  # an unpriced currency is shown as «—», not None
    await env.press("Цены")
    buttons = env.buttons()
    for code in CURRENCIES:
        assert sum(code in b for b in buttons) == 1, (code, buttons)
    text = env.text()
    assert "10" in text  # the current RUB price
    assert text.count("—") == 2  # USD and EUR are not priced yet
    assert "три цены" not in text
    assert {"⬅️ Назад", "🏠 В меню"} <= set(buttons)


async def test_product_prices_saves_only_the_chosen_currency() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = SinglePriceCatalog(tenant.id, "RUB")
    product = _priced(tenant.id, "RUB", "10")
    env = _env(fake, tenant, product=product)
    await _open_product_card(env, tenant)
    await env.press("Цены")
    await env.press(".*USD.*", regex=True)
    text = env.text()
    assert "USD" in text
    assert "три цены" not in text
    env.messages.show_modes = []
    await env.send("0")
    assert fake.price_calls == []  # a non-positive price is refused
    # fix-wave III review: the old input window is deleted, not left above the new one
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND
    env.messages.show_modes = []
    await env.send("2")
    assert len(fake.price_calls) == 1
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND
    call = fake.price_calls[0]
    assert Decimal(str(call["price_usd"])) == Decimal("2")
    assert call.get("price_rub") is None and call.get("price_eur") is None
    assert product.price_rub == Decimal("10") and product.price_usd == Decimal("2")
    assert product.price_eur is None
    # after an edit the admin is back in the price list of the product, not on the card
    text = env.text()
    assert "Позиция: Товар" in text
    assert "Цены позиции. Выберите валюту" in text
    assert "USD: 2" in text
    assert "None" not in text
    assert "Размещения" not in env.buttons()


async def test_product_prices_reentry_reflects_changed_value_and_currency() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = SinglePriceCatalog(tenant.id, "RUB")
    env = _env(fake, tenant, product=_priced(tenant.id, "RUB", None))
    await _open_product_card(env, tenant)
    await env.press("Цены")
    assert env.text().count("—") == 3  # nothing priced yet
    await env.press(".*EUR.*", regex=True)
    await env.send("3")
    assert "Цены позиции. Выберите валюту" in env.text()  # back in the price list
    fake.currency = "EUR"  # the shop currency was switched meanwhile
    env.settings[tenant.id].currency = "EUR"
    await env.press("Назад")  # price list -> product card
    await env.press("Цены")  # re-entry reflects the changed value at once
    text = env.text()
    assert "3" in text and text.count("—") == 2
    for code in CURRENCIES:
        assert sum(code in b for b in env.buttons()) == 1
    await env.press(".*EUR.*", regex=True)
    assert "EUR" in env.text()


# --- C. «-» clears the price of a NON-base currency ----------------------------------------#
#
# Fix-wave III review: «-» in the edit window clears the price of the chosen currency
# when it is NOT the shop currency. Service contract (mirrors ``bulk_set_placement_prices``):
# ``set_product_prices`` / ``bulk_set_product_prices`` receive ``clear_price_<c>=True`` (reset
# to NULL) for that one column; the other columns are left as is (``price_<c>`` = ``None``).
# The price of the shop currency can NOT be cleared (the product must stay priced in it).


_CLEAR_REFUSAL = (
    "Нельзя очистить цену в основной валюте магазина ({currency}). "
    "Сначала смените валюту магазина или выключите позицию."
)


def _priced_all(tenant_id: UUID, currency: str) -> SimpleNamespace:
    """Priced in the shop currency (10) and in one more currency (2)."""
    product = _product(tenant_id, "Товар")
    for code in CURRENCIES:
        setattr(product, f"price_{code.lower()}", None)
    other = next(c for c in CURRENCIES if c != currency)
    setattr(product, f"price_{currency.lower()}", Decimal("10"))
    setattr(product, f"price_{other.lower()}", Decimal("2"))
    return product


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_product_prices_dash_clears_only_non_base_currency(currency: str) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = SinglePriceCatalog(tenant.id, currency)
    product = _priced_all(tenant.id, currency)
    env = _env(fake, tenant, product=product)
    await _open_product_card(env, tenant)
    await env.press("Цены")
    other = next(c for c in CURRENCIES if c != currency)
    await env.press(f".*{other}.*", regex=True)
    assert "-" in env.text()  # (г) the edit prompt mentions «-»
    await env.send("-")
    # (a) ONE service call: the explicit clear of that column only
    assert len(fake.price_calls) == 1
    kw = fake.price_calls[0]
    assert kw.get(f"clear_price_{other.lower()}") is True
    assert kw.get(f"price_{other.lower()}") is None
    for code in CURRENCIES:
        if code != other:
            assert kw.get(f"clear_price_{code.lower()}") is None
    assert getattr(product, f"price_{other.lower()}") is None  # cleared
    assert getattr(product, f"price_{currency.lower()}") == Decimal("10")  # base untouched
    # after clearing the admin is back in the price list with the cleared value shown
    text = env.text()
    assert "Позиция: Товар" in text
    assert "Цены позиции. Выберите валюту" in text
    assert f"{other}: —" in text
    assert "Размещения" not in env.buttons()


@pytest.mark.parametrize("currency", CURRENCIES)
async def test_product_prices_dash_base_currency_is_refused(currency: str) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = SinglePriceCatalog(tenant.id, currency)
    product = _priced_all(tenant.id, currency)
    env = _env(fake, tenant, product=product)
    await _open_product_card(env, tenant)
    await env.press("Цены")
    await env.press(f".*{currency}.*", regex=True)
    await env.send("-")
    # (б) refused with the exact text (currency substituted), the service is not called.
    # A text input is refused with ONE reply to the user's message (``replies``; a modal
    # popup exists for callback queries only - ``popups``).
    assert env.bot.replies, "no refusal reply"
    assert env.bot.replies[-1][0] == _CLEAR_REFUSAL.format(currency=currency), env.bot.replies
    assert fake.price_calls == []
    assert currency in env.text()  # the input window is kept
    await env.press("Назад")  # «Назад» still works
    assert fake.price_calls == []
    for code in CURRENCIES:
        assert sum(code in b for b in env.buttons()) == 1
    await env.press(f".*{currency}.*", regex=True)
    await env.send("5")  # a repeated input works after the refusal
    assert len(fake.price_calls) == 1
    assert Decimal(str(fake.price_calls[0][f"price_{currency.lower()}"])) == Decimal("5")


@pytest.mark.parametrize("bad", ["0", "-5", "abc"])
async def test_product_prices_edit_refuses_bad_input(bad: str) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = SinglePriceCatalog(tenant.id, "RUB")
    env = _env(fake, tenant, product=_priced_all(tenant.id, "RUB"))
    await _open_product_card(env, tenant)
    await env.press("Цены")
    await env.press(".*USD.*", regex=True)
    await env.send(bad)
    assert fake.price_calls == []
    assert "Некорректная цена" in env.text()
    await env.send("-")  # «-» still clears after a refused input
    assert len(fake.price_calls) == 1
    assert fake.price_calls[0].get("clear_price_usd") is True
