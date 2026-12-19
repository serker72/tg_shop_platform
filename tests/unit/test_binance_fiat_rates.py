"""Unit tests of variant-A fiat rates + network decimals (task-01b fix-1)."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.modules.billing.providers.binance import NETWORK_DECIMALS, network_tail_step
from app.modules.billing.topup import binance_fiat_rate, binance_usdt_amount
from app.shared_kernel.domain.exceptions import DomainError

pytestmark = pytest.mark.req("R-III.2")


def _platform(rates: dict[str, Any] | None) -> Any:
    return cast(Any, SimpleNamespace(fiat_rates=rates))


def test_usd_is_implicit_one() -> None:
    assert binance_fiat_rate(None, "USD") == Decimal("1")
    assert binance_fiat_rate(_platform(None), "USD") == Decimal("1")


def test_rub_and_eur_rates() -> None:
    platform = _platform({"RUB": "95.5", "EUR": "0.92"})
    assert binance_fiat_rate(platform, "RUB") == Decimal("95.5")
    assert binance_fiat_rate(platform, "EUR") == Decimal("0.92")


def test_missing_platform_or_currency_is_unavailable() -> None:
    assert binance_fiat_rate(None, "RUB") is None
    assert binance_fiat_rate(_platform(None), "RUB") is None
    assert binance_fiat_rate(_platform({"EUR": "0.9"}), "RUB") is None


@pytest.mark.parametrize("raw", ["0", "-1", "NaN", "Infinity", "abc", None])
def test_invalid_rate_is_unavailable(raw: Any) -> None:
    assert binance_fiat_rate(_platform({"RUB": raw}), "RUB") is None


def test_network_decimals_map() -> None:
    # Fixed networks of the project; sources documented in binance.py.
    assert NETWORK_DECIMALS == {
        "BTC": 8,
        "ETH": 18,
        "TRX": 6,
        "USDT": 6,
        "ZEC": 8,
        "XLM": 7,
        "ADA": 6,
    }


def test_tail_step_is_minimal_network_unit() -> None:
    assert network_tail_step("USDT") == Decimal("0.000001")
    assert network_tail_step("BTC") == Decimal("0.00000001")
    assert network_tail_step("ETH") == Decimal("1E-18")
    assert network_tail_step("XLM") == Decimal("0.0000001")
    assert network_tail_step("ADA") == Decimal("0.000001")


def test_usdt_amount_normal_rate() -> None:
    # fix-2: (100 + 1) / 95.5 -> 1.057592 USDT (6 dp, HALF_UP)
    assert binance_usdt_amount(Decimal("100"), Decimal("1"), Decimal("95.5")) == Decimal("1.057592")


def test_usdt_amount_tiny_rate_is_domain_error() -> None:
    # fix-2: positive finite 1e-30 passes binance_fiat_rate but overflows the
    # quantize context - must be a DomainError, not an unhandled InvalidOperation.
    assert binance_fiat_rate(_platform({"RUB": "1e-30"}), "RUB") == Decimal("1e-30")
    with pytest.raises(DomainError) as exc:
        binance_usdt_amount(Decimal("100"), Decimal("0"), Decimal("1e-30"))
    assert exc.value.code == "invalid_amount"
