"""Unit: validators of the manual ADJUSTMENT (follow-up W2)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.modules.billing.adjustments import (
    ADJUSTMENT_MAX_AMOUNT,
    REASON_MAX_LENGTH,
    validate_adjustment_amount,
    validate_adjustment_reason,
)
from app.modules.billing.service import validate_ledger_entry
from app.shared_kernel.domain.exceptions import ValidationError


@pytest.mark.parametrize(
    "amount",
    [
        Decimal("0"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("0.001"),
        Decimal("-0.001"),
        ADJUSTMENT_MAX_AMOUNT + Decimal("0.01"),
        -(ADJUSTMENT_MAX_AMOUNT + Decimal("0.01")),
    ],
)
def test_invalid_amounts(amount: Decimal) -> None:
    with pytest.raises(ValidationError) as exc:
        validate_adjustment_amount(amount)
    assert exc.value.code == "invalid_amount"


def test_float_is_not_decimal() -> None:
    with pytest.raises(ValidationError):
        validate_adjustment_amount(1.5)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "amount",
    [
        Decimal("0.01"),
        Decimal("-5"),
        Decimal("100.50"),
        ADJUSTMENT_MAX_AMOUNT,
        -ADJUSTMENT_MAX_AMOUNT,
    ],
)
def test_valid_amounts_any_sign(amount: Decimal) -> None:
    validate_adjustment_amount(amount)


@pytest.mark.parametrize("reason", ["", "   ", "\n\t", "x" * (REASON_MAX_LENGTH + 1)])
def test_invalid_reasons(reason: str) -> None:
    with pytest.raises(ValidationError) as exc:
        validate_adjustment_reason(reason)
    assert exc.value.code == "invalid_reason"


def test_valid_reason() -> None:
    validate_adjustment_reason("ручная сверка PaidPartial")
    validate_adjustment_reason("x" * REASON_MAX_LENGTH)


@pytest.mark.parametrize("amount", [Decimal("7"), Decimal("-7")])
def test_ledger_accepts_adjustment_any_sign(amount: Decimal) -> None:
    validate_ledger_entry(
        "ADJUSTMENT", amount, "RUB", "adjustment:12345678-1234-1234-1234-123456789abc"
    )
    with pytest.raises(ValidationError):
        validate_ledger_entry(
            "ADJUSTMENT", Decimal("0"), "RUB", "adjustment:12345678-1234-1234-1234-123456789abc"
        )
