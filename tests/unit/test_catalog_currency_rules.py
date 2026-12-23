"""Shop currency and nullable product prices (fix-wave III, task 2).

C. ``TenantAdminService.update_settings``: a currency change is refused while the shop
   has live products without a price in the NEW currency; it succeeds when every live
   product is priced in it; the «before the first payment / order» rule is kept.
D. Storefront: a product without a price in the shop currency has no price at all - the
   value is never taken from another currency's field.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.modules.iam import admin_service as svc
from app.shared_kernel.domain.exceptions import ValidationError
from tests.unit.test_iam_admin_rules import _tenant_service

CURRENCIES = ("RUB", "USD", "EUR")


def _tenant_settings_repo(repo: Any, current: str) -> Any:
    settings = repo.get_tenant_settings.return_value
    settings.currency = current
    repo.tenant_has_money_history.return_value = False
    # the shop has (not) live products with ``NULL`` price in the new currency
    repo.tenant_has_unpriced_products.return_value = False
    return settings


async def test_currency_change_refused_while_products_miss_the_new_currency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo = _tenant_service(monkeypatch, [])
    settings = _tenant_settings_repo(repo, "RUB")
    repo.tenant_has_unpriced_products.return_value = True
    with pytest.raises(ValidationError) as info:
        await service.update_settings(1, uuid4(), {"currency": "USD"})
    assert info.value.code == svc.CURRENCY_UNPRICED_PRODUCTS
    # the service message is English like every other ValidationError; the administrator
    # sees the localized text through the IAM error texts (test_iam_admin_rules)
    assert "currency" in str(info.value).lower()
    assert settings.currency == "RUB"
    repo.tenant_has_unpriced_products.assert_awaited_once()
    assert repo.tenant_has_unpriced_products.await_args.args[1] == "USD"


async def test_currency_change_succeeds_when_products_are_priced_in_new_currency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo = _tenant_service(monkeypatch, [])
    settings = _tenant_settings_repo(repo, "RUB")
    await service.update_settings(1, uuid4(), {"currency": "EUR"})
    assert settings.currency == "EUR"
    repo.tenant_has_unpriced_products.assert_awaited_once()
    assert repo.tenant_has_unpriced_products.await_args.args[1] == "EUR"


async def test_money_history_rule_stays_before_the_unpriced_products_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Payments / orders of the shop keep locking the currency (no products query needed)."""
    service, repo = _tenant_service(monkeypatch, [])
    settings = _tenant_settings_repo(repo, "RUB")
    repo.tenant_has_money_history.return_value = True
    repo.tenant_has_unpriced_products.return_value = True
    with pytest.raises(ValidationError) as info:
        await service.update_settings(1, uuid4(), {"currency": "USD"})
    assert info.value.code == svc.CURRENCY_LOCKED
    assert settings.currency == "RUB"
    repo.tenant_has_money_history.assert_awaited_once()


async def test_same_currency_never_queries_products(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo = _tenant_service(monkeypatch, [])
    _tenant_settings_repo(repo, "USD")
    with pytest.raises(svc._NoChange):
        await service.update_settings(1, uuid4(), {"currency": "USD"})
    repo.tenant_has_unpriced_products.assert_not_awaited()


# --- D. storefront: the price of the shop currency only ----------------------------------------


def _placement() -> SimpleNamespace:
    return SimpleNamespace(**{f"price_override_{code.lower()}": None for code in CURRENCIES})


def _product(**prices: Decimal | None) -> SimpleNamespace:
    base: dict[str, Decimal | None] = {f"price_{code.lower()}": None for code in CURRENCIES}
    base.update(prices)
    return SimpleNamespace(**base)


@pytest.mark.parametrize("currency,other", [("RUB", "USD"), ("USD", "EUR"), ("EUR", "RUB")])
def test_unpriced_in_shop_currency_does_not_fall_back_to_another_currency(
    currency: str, other: str
) -> None:
    from app.modules.catalog.service_storefront import effective_price

    product = _product(**{f"price_{other.lower()}": Decimal("5")})
    assert effective_price(_placement(), product, currency) is None


@pytest.mark.parametrize("currency", CURRENCIES)
def test_price_of_the_shop_currency_is_returned(currency: str) -> None:
    from app.modules.catalog.service_storefront import effective_price

    product = _product(**{f"price_{currency.lower()}": Decimal("5")})
    placement = _placement()
    setattr(placement, f"price_override_{currency.lower()}", Decimal("7"))
    assert effective_price(placement, product, currency) == Decimal("7")  # override wins
    setattr(placement, f"price_override_{currency.lower()}", None)
    assert effective_price(placement, product, currency) == Decimal("5")
