"""Unit tests of the BTCPay adapter and the fee rule (task-09 + fix-wave).

httpx.MockTransport only - real BTCPay calls are forbidden in autotests.
D6: broken JSON / missing keys are transient ProviderUnavailableError.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest

from app.modules.billing.models import Payment, TenantPaymentSettings
from app.modules.billing.providers.base import (
    ProviderRejectedError,
    ProviderUnavailableError,
    compute_fee,
)
from app.modules.billing.providers.btcpay import STATUS_MAP, BTCPayProvider

pytestmark = pytest.mark.req("R-III.2", "S-III.2")


def _provider(handler: Any) -> BTCPayProvider:
    return BTCPayProvider(
        url="https://btcpay.example/",
        store_id="store1",
        api_key="secret-key",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def test_create_invoice_request_and_response() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "inv1", "checkoutLink": "https://pay/inv1"})

    invoice = await _provider(handler).create_invoice(Decimal("101.00"), "RUB", payment_id="p1")
    assert invoice.external_id == "inv1"
    assert invoice.checkout_url == "https://pay/inv1"
    assert seen["url"] == "https://btcpay.example/api/v1/stores/store1/invoices"
    assert seen["auth"] == "token secret-key"
    assert seen["body"]["amount"] == "101.00"
    assert seen["body"]["currency"] == "RUB"
    assert seen["body"]["metadata"]["paymentId"] == "p1"
    assert seen["body"]["checkout"]["expirationMinutes"] == 60


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("New", "PENDING"),
        ("Processing", "PENDING"),
        ("Settled", "PAID"),
        ("Expired", "EXPIRED"),
        ("Invalid", "FAILED"),
    ],
)
async def test_status_mapping(raw: str, normalized: str) -> None:
    assert STATUS_MAP[raw] == normalized

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": raw,
                "amount": "101.00",
                "currency": "RUB",
                "additionalStatus": "PaidLate",
                "paidAmount": "101.00",
            },
        )

    info = await _provider(handler).get_invoice("inv1")
    assert info.status == normalized
    assert info.amount == Decimal("101.00")
    assert info.currency == "RUB"
    assert info.additional_status == "PaidLate"
    assert info.paid_amount == Decimal("101.00")
    assert info.raw["status"] == raw


@pytest.mark.parametrize(
    ("paid_amount", "expected_paid"),
    [
        ("101.07", Decimal("101.07")),  # ceil-to-sat overpayment survives parsing
        (None, None),  # absent paidAmount
        ("NaN", None),  # non-finite -> None (never compared to the fiat total)
    ],
    ids=["ceil-sats", "missing", "nan"],
)
async def test_paid_amount_parsing(paid_amount: str | None, expected_paid: Decimal | None) -> None:
    """F22 B-5: ``paidAmount`` -> finite Decimal; absent / non-finite -> ``None``."""
    invoice: dict[str, Any] = {"status": "Settled", "amount": "101.00", "currency": "RUB"}
    if paid_amount is not None:
        invoice["paidAmount"] = paid_amount

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=invoice)

    info = await _provider(handler).get_invoice("inv1")
    assert info.paid_amount == expected_paid
    assert info.status == "PAID" and info.amount == Decimal("101.00")


async def test_broken_json_is_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    with pytest.raises(ProviderUnavailableError):
        await _provider(handler).get_invoice("inv1")
    with pytest.raises(ProviderUnavailableError):
        await _provider(handler).create_invoice(Decimal("1"), "RUB", payment_id="p")


@pytest.mark.parametrize("payload", [{"checkoutLink": "x"}, {"id": "x"}, {}])
async def test_create_missing_keys_is_transient(payload: dict[str, Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with pytest.raises(ProviderUnavailableError):
        await _provider(handler).create_invoice(Decimal("1"), "RUB", payment_id="p")


async def test_timeout_is_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("boom", request=request)

    with pytest.raises(ProviderUnavailableError):
        await _provider(handler).get_invoice("inv1")


@pytest.mark.parametrize("code", [500, 503, 429])
async def test_5xx_and_429_are_transient(code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(code, text="secret-key")

    with pytest.raises(ProviderUnavailableError) as exc:
        await _provider(handler).get_invoice("inv1")
    assert "secret-key" not in str(exc.value)


@pytest.mark.parametrize("code", [400, 401, 403, 404])
async def test_4xx_is_permanent(code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(code, text="secret-key")

    with pytest.raises(ProviderRejectedError) as exc:
        await _provider(handler).get_invoice("inv1")
    assert "secret-key" not in str(exc.value)


def test_fee_rounding_half_up() -> None:
    # 10.00 * 0.05% = 0.005 -> 0.01 (ROUND_HALF_UP, not banker's rounding)
    assert compute_fee(Decimal("10.00"), Decimal("0.05")) == Decimal("0.01")
    # 33.33 * 1.50% = 0.49995 -> 0.50
    assert compute_fee(Decimal("33.33"), Decimal("1.50")) == Decimal("0.50")
    assert compute_fee(Decimal("100.00"), Decimal("0")) == Decimal("0.00")
    assert compute_fee(Decimal("100.00"), Decimal("2.50")) == Decimal("2.50")


def test_payments_metadata() -> None:
    from sqlalchemy import CheckConstraint, UniqueConstraint

    table = cast("Any", Payment.__table__)
    checks = {
        str(c.name): str(c.sqltext) for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert any(n.endswith("amount_positive") for n in checks), checks
    assert any(n.endswith("status") for n in checks)
    assert any(n.endswith("provider") for n in checks)
    assert any("cryptobot" in d for d in checks.values())
    assert any("PENDING" in d for d in checks.values())
    assert any("EXPIRED" in d for d in checks.values())
    assert not table.columns["external_id"].nullable
    assert "paid_at" in table.columns
    assert "raw_payload" in table.columns
    uniques = {
        tuple(c.name for c in con.columns)
        for con in table.constraints
        if isinstance(con, UniqueConstraint)
    }
    assert ("tenant_id", "provider", "external_id") in uniques
    settings_table = cast("Any", TenantPaymentSettings.__table__)
    assert "api_key" in settings_table.columns
    uniques = {
        tuple(c.name for c in con.columns)
        for con in settings_table.constraints
        if isinstance(con, UniqueConstraint)
    }
    assert ("tenant_id", "provider") in uniques
