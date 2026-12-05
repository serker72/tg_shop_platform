"""Unit tests of the billing/orders schema and ledger conventions (task-08, R6).

Sign/type/reference conventions, the sufficiency guard and the model metadata
(CHECK names, partial UNIQUE, no soft-delete on the ledger, Numeric(12,2)).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import CheckConstraint, Numeric, Table, UniqueConstraint

from app.modules.billing.models import (
    BALANCE_TRANSACTION_TYPES,
    NEGATIVE_TYPES,
    POSITIVE_TYPES,
    Balance,
    BalanceTransaction,
    ledger_reference,
)
from app.modules.billing.service import validate_ledger_entry
from app.modules.orders.models import Order, OrderItem
from app.modules.orders.service import PurchaseService, ensure_sufficient
from app.shared_kernel.domain.exceptions import DomainError, ValidationError

pytestmark = pytest.mark.req("R6", "R-III.1")

REF = ledger_reference("order", uuid4())


def _checks(table: Table) -> dict[str, str]:
    entries: dict[str, str] = {}
    for constraint in table.constraints:
        if isinstance(constraint, CheckConstraint) and isinstance(constraint.name, str):
            entries[constraint.name] = str(constraint.sqltext)
    return entries


def test_ledger_signs_by_type() -> None:
    for entry_type in BALANCE_TRANSACTION_TYPES:
        for sign in (Decimal("1.00"), Decimal("-1.00")):
            if entry_type in POSITIVE_TYPES:
                ok = sign > 0
            elif entry_type in NEGATIVE_TYPES:
                ok = sign < 0
            else:
                ok = True
            if ok:
                validate_ledger_entry(entry_type, sign, "RUB", REF)
            else:
                with pytest.raises(ValidationError):
                    validate_ledger_entry(entry_type, sign, "RUB", REF)


def test_ledger_amount_guards() -> None:
    with pytest.raises(ValidationError):
        validate_ledger_entry("ADJUSTMENT", Decimal("0"), "RUB", REF)
    with pytest.raises(ValidationError):
        validate_ledger_entry("ADJUSTMENT", cast(Any, 1.5), "RUB", REF)
    with pytest.raises(ValidationError):
        validate_ledger_entry("ADJUSTMENT", Decimal("1.234"), "RUB", REF)
    with pytest.raises(ValidationError):
        validate_ledger_entry("ADJUSTMENT", Decimal("nan"), "RUB", REF)


def test_ledger_type_currency_reference_guards() -> None:
    with pytest.raises(ValidationError):
        validate_ledger_entry("OTHER", Decimal("1"), "RUB", REF)
    with pytest.raises(ValidationError):
        validate_ledger_entry("ADJUSTMENT", Decimal("1"), "BTC", REF)
    for bad in ("", "order:", "foo:" + str(uuid4()), "order:not-a-uuid"):
        with pytest.raises(ValidationError):
            validate_ledger_entry("ADJUSTMENT", Decimal("1"), "RUB", bad)


def test_ledger_reference_convention() -> None:
    entity_id = uuid4()
    assert ledger_reference("payment", entity_id) == f"payment:{entity_id}"
    assert ledger_reference("order", entity_id) == f"order:{entity_id}"
    assert ledger_reference("adjustment", entity_id) == f"adjustment:{entity_id}"
    with pytest.raises(ValueError):
        ledger_reference("whatever", entity_id)


def test_ensure_sufficient() -> None:
    ensure_sufficient(Decimal("10.00"), Decimal("10.00"))
    with pytest.raises(DomainError) as exc:
        ensure_sufficient(Decimal("9.99"), Decimal("10.00"))
    assert exc.value.code == "insufficient_funds"


async def test_purchase_rejects_non_positive_quantity() -> None:
    service = PurchaseService(cast(Any, None), audit=cast(Any, None), activity=cast(Any, None))
    with pytest.raises(ValidationError):
        await service.purchase(uuid4(), 1, uuid4(), 0)


def test_balances_metadata() -> None:
    table = cast(Table, Balance.__table__)
    assert "currency" not in table.columns  # one currency per shop (approved)
    amount = table.columns["amount"]
    assert isinstance(amount.type, Numeric)
    assert (amount.type.precision, amount.type.scale) == (12, 2)
    assert not amount.nullable
    uniques = {
        tuple(c.name for c in con.columns)
        for con in table.constraints
        if isinstance(con, UniqueConstraint)
    }
    assert ("tenant_id", "customer_id") in uniques
    assert "ck_balances_amount_non_negative" in _checks(table)


def test_ledger_metadata_append_only() -> None:
    table = cast(Table, BalanceTransaction.__table__)
    assert "is_deleted" not in table.columns
    assert "is_active" not in table.columns
    checks = _checks(table)
    assert checks["ck_balance_transactions_amount_non_zero"] == "amount <> 0"
    assert "DEPOSIT" in checks["ck_balance_transactions_type"]
    assert "ADJUSTMENT" in checks["ck_balance_transactions_type"]
    assert checks["ck_balance_transactions_currency"] == "currency IN ('RUB', 'USD', 'EUR')"
    uniques = {
        tuple(c.name for c in con.columns)
        for con in table.constraints
        if isinstance(con, UniqueConstraint)
    }
    assert ("tenant_id", "reference") in uniques
    index = next(
        i for i in table.indexes if i.name == "ix_balance_transactions_tenant_customer_created"
    )
    assert [c.name for c in index.columns] == ["tenant_id", "customer_id", "created_at"]


def test_orders_metadata() -> None:
    checks = _checks(cast(Table, Order.__table__))
    assert checks["ck_orders_quantity_positive"] == "quantity > 0"
    assert checks["ck_orders_status"] == "status IN ('PAID')"
    assert "ck_orders_unit_price_non_negative" in checks
    assert "ck_orders_total_amount_non_negative" in checks
    for column in ("unit_price", "total_amount"):
        col = cast(Table, Order.__table__).columns[column]
        assert isinstance(col.type, Numeric)
        assert (col.type.precision, col.type.scale) == (12, 2)


def test_order_items_partial_unique() -> None:
    table = cast(Table, OrderItem.__table__)
    index = next(i for i in table.indexes if i.name == "ix_order_items_finite_unit")
    assert index.unique
    assert [c.name for c in index.columns] == ["product_item_id"]
    assert str(index.dialect_options["postgresql"]["where"]) == "NOT is_unlimited"
    uniques = {
        tuple(c.name for c in con.columns)
        for con in table.constraints
        if isinstance(con, UniqueConstraint)
    }
    assert ("order_id", "product_item_id") in uniques
