"""Unit tests of the task-08 fix-wave hardening (reviews A2/B2, B4).

Zero prices are refused by the admin validation (DB CHECK >= 0 stays), the
server-side purchase quantity cap is enforced both in the service constant and
in the callback parser.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest

from app.modules.catalog.service import _validate_price, parse_price
from app.modules.orders.service import PURCHASE_MAX_QUANTITY
from app.modules.storefront.presentation.tg_client.catalog import _parse_id_qty
from app.modules.storefront.presentation.tg_client.keyboards import (
    SF_BUY_OK_PREFIX,
    SF_BUY_QTY_PREFIX,
)
from app.shared_kernel.domain.exceptions import ValidationError

pytestmark = pytest.mark.req("R-III.1", "R6")


@pytest.mark.parametrize("value", ["0", "0.00", "0,0", "0.000"])
def test_zero_price_is_refused(value: str) -> None:
    with pytest.raises(ValidationError):
        parse_price(value)


def test_validate_price_refuses_zero_and_negative() -> None:
    with pytest.raises(ValidationError):
        _validate_price(Decimal("0"))
    with pytest.raises(ValidationError):
        _validate_price(Decimal("-1.00"))
    assert _validate_price(Decimal("0.01")) == Decimal("0.01")


def test_purchase_max_quantity_constant() -> None:
    assert PURCHASE_MAX_QUANTITY == 10


@pytest.mark.parametrize("prefix", [SF_BUY_QTY_PREFIX, SF_BUY_OK_PREFIX])
def test_parser_enforces_quantity_cap(prefix: str) -> None:
    hex_id = uuid4().hex
    assert _parse_id_qty(f"{prefix}{hex_id}:10", prefix) is not None
    assert _parse_id_qty(f"{prefix}{hex_id}:11", prefix) is None
    assert _parse_id_qty(f"{prefix}{hex_id}:1000", prefix) is None
    assert _parse_id_qty(f"{prefix}{hex_id}:0", prefix) is None
