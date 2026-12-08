"""Billing/orders tables against the migrated test database (task-08, R6).

Pattern of ``tests/integration/test_catalog_models.py``: the ``model_check``
schema comparison (autogenerate compares neither CHECK constraints nor
partial-index WHERE) and the migration ring on a scratch database. The copied
model list includes the FK targets (Tenant, Customer + Language/Bot/Proxy,
Product, ProductItem) so every FK of the new tables is verified here too.
"""

from __future__ import annotations

from typing import cast

import pytest
from alembic import command
from sqlalchemy import MetaData, Table, create_engine, text

from app.modules.billing.models import (
    Balance,
    BalanceTransaction,
    BinanceOperation,
    Payment,
    TenantPaymentSettings,
    WithdrawAddress,
)
from app.modules.bot_manager.models import Bot, Customer, Proxy
from app.modules.catalog.models import Product, ProductItem
from app.modules.iam.models import Language, Tenant, User
from app.modules.orders.models import Order, OrderItem
from tests.integration.conftest import Query
from tests.integration.conftest import run_alembic as _alembic

pytestmark = [pytest.mark.integration, pytest.mark.req("R6", "R-III.1")]

MODEL_CHECK_SCHEMA = "model_check"
NEW_TABLES = (
    "balances",
    "balance_transactions",
    "orders",
    "order_items",
    "payments",
    "tenant_payment_settings",
)
#: model_check also copies the FK targets of the new tables.
TABLES = (
    *NEW_TABLES,
    "tenants",
    "languages",
    "bots",
    "proxies",
    "customers",
    "products",
    "product_items",
    "users",
    # W3-fix S4: the guard partial index must be indexdef-equal too
    "binance_operations",
    "addresses_withdraw",
)
MODELS = (
    Balance,
    BalanceTransaction,
    Payment,
    TenantPaymentSettings,
    Order,
    OrderItem,
    Tenant,
    Language,
    Bot,
    Proxy,
    Customer,
    Product,
    ProductItem,
    User,
    BinanceOperation,
    WithdrawAddress,
)


def test_billing_orders_model_check(migrated_scratch_db: tuple[str, Query]) -> None:
    url, query = migrated_scratch_db
    model_metadata = MetaData(naming_convention=Balance.metadata.naming_convention)
    for model in MODELS:
        cast(Table, model.__table__).to_metadata(model_metadata, schema=MODEL_CHECK_SCHEMA)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {MODEL_CHECK_SCHEMA}"))
            model_metadata.create_all(connection)
    finally:
        engine.dispose()

    def catalog(schema: str) -> tuple[dict[str, str], dict[str, str]]:
        tables = ", ".join(f"'{schema}.{name}'::regclass" for name in TABLES)
        checks = query(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "  # noqa: S608
            f"WHERE contype = 'c' AND conrelid IN ({tables})"
        )
        indexes = query(
            "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i "  # noqa: S608
            f"JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid IN ({tables})"
        )
        return (
            {str(r[0]): str(r[1]) for r in checks},
            {str(r[0]): str(r[1]).replace(f" ON {schema}.", " ON ") for r in indexes},
        )

    migrated_checks, migrated_indexes = catalog("public")
    model_checks, model_indexes = catalog(MODEL_CHECK_SCHEMA)
    assert {
        "ck_balances_amount_non_negative",
        "ck_balance_transactions_type",
        "ck_balance_transactions_amount_non_zero",
        "ck_balance_transactions_currency",
        "ck_orders_quantity_positive",
        "ck_orders_unit_price_non_negative",
        "ck_orders_total_amount_non_negative",
        "ck_orders_currency",
        "ck_orders_status",
    } <= set(migrated_checks)
    assert migrated_checks == model_checks
    assert migrated_indexes["ix_order_items_finite_unit"].endswith(
        "(product_item_id) WHERE (NOT is_unlimited)"
    )
    # fix-wave B8: the plain FK index covers unlimited links too
    assert "ix_order_items_product_item_id" in migrated_indexes
    assert "UNIQUE" not in migrated_indexes["ix_order_items_product_item_id"]
    assert "WHERE" in migrated_indexes["ix_product_items_purchase_pick"]
    assert "is_published" in migrated_indexes["ix_product_items_purchase_pick"]
    assert "WHERE" in migrated_indexes["ix_binance_operations_withdraw_guard"]
    assert "RETRYING" in migrated_indexes["ix_binance_operations_withdraw_guard"]
    assert migrated_indexes == model_indexes

    def constraints(schema: str) -> dict[str, str]:
        tables = ", ".join(f"'{schema}.{name}'::regclass" for name in TABLES)
        rows = query(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "  # noqa: S608
            f"WHERE contype IN ('u', 'f', 'p') AND conrelid IN ({tables})"
        )
        return {str(r[0]): str(r[1]).replace(f"{schema}.", "") for r in rows}

    migrated_constraints = constraints("public")
    assert migrated_constraints["uq_balances_tenant_id_customer_id"] == (
        "UNIQUE (tenant_id, customer_id)"
    )
    assert migrated_constraints["uq_balance_transactions_tenant_id_reference"] == (
        "UNIQUE (tenant_id, reference)"
    )
    assert migrated_constraints["uq_payments_tenant_id_provider_external_id"] == (
        "UNIQUE (tenant_id, provider, external_id)"
    )
    assert migrated_constraints["uq_tenant_payment_settings_tenant_id_provider"] == (
        "UNIQUE (tenant_id, provider)"
    )
    assert migrated_constraints["fk_payments_customer_id_customers"] == (
        "FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE RESTRICT"
    )
    assert "ck_payments_provider" in migrated_checks
    assert "cryptobot" in migrated_checks["ck_payments_provider"]
    nullability = query(
        "SELECT column_name, is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'payments' "
        "AND column_name IN ('external_id', 'paid_at', 'raw_payload')"
    )
    assert {str(r[0]): str(r[1]) for r in nullability} == {
        "external_id": "NO",
        "paid_at": "YES",
        "raw_payload": "YES",
    }
    assert migrated_constraints["fk_order_items_product_item_id_product_items"] == (
        "FOREIGN KEY (product_item_id) REFERENCES product_items(id) ON DELETE RESTRICT"
    )
    assert migrated_constraints == constraints(MODEL_CHECK_SCHEMA)


def test_ledger_append_only_trigger_present(migrated_scratch_db: tuple[str, Query]) -> None:
    """fix-wave A6: the DB-level BEFORE UPDATE OR DELETE trigger exists at head."""
    _, query = migrated_scratch_db
    rows = query(
        "SELECT tgname FROM pg_trigger "
        "WHERE tgrelid = 'public.balance_transactions'::regclass AND NOT tgisinternal"
    )
    assert ("trg_balance_transactions_append_only",) in rows


def test_billing_orders_migration_ring(migrated_scratch_db: tuple[str, Query]) -> None:
    url, query = migrated_scratch_db
    _alembic(url, command.downgrade, "tenant_currency")
    regclasses = ", ".join(f"to_regclass('public.{name}') IS NOT NULL" for name in NEW_TABLES)
    assert query(f"SELECT {regclasses}") == [(False,) * len(NEW_TABLES)]
    assert query("SELECT to_regclass('public.product_items') IS NOT NULL") == [(True,)]
    _alembic(url, command.upgrade, "head")
    assert query(f"SELECT {regclasses}") == [(True,) * len(NEW_TABLES)]
