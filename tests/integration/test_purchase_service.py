"""Integration tests of the atomic purchase (task-08, R-III.1/S-III.1, R6, S5).

Real commits on the ``clean_db`` engine (concurrency needs separate connections):
concurrent last-unit purchase, admin FOR UPDATE vs SKIP LOCKED (task-06 carry-over),
the EXPLAIN assert on ``ix_product_items_purchase_pick`` (task-04 F4 carry-over),
all-or-nothing, duplicate reference, unlimited mechanics, balance==SUM(ledger),
append-only guards, S5 and tenant isolation.
"""

from __future__ import annotations

import asyncio
import re
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import asyncpg as pg_asyncpg
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.modules.billing.models import Balance, BalanceTransaction, ledger_reference
from app.modules.billing.service import BalanceService
from app.modules.bot_manager.models import Customer
from app.modules.catalog.models import (
    Category,
    CategorySubcategory,
    Product,
    ProductItem,
    ProductPlacement,
    Section,
    Subcategory,
)
from app.modules.catalog.service_items import CatalogItemsService
from app.modules.catalog.service_storefront import StorefrontService
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.models import AuditLog
from app.modules.orders.models import Order, OrderItem
from app.modules.orders.service import (
    PURCHASE_MAX_QUANTITY,
    PurchaseResult,
    PurchaseService,
    purchase_pick_stmt,
)
from app.shared_kernel.domain.exceptions import DomainError, EntityNotFoundError

pytestmark = [
    pytest.mark.integration,
    pytest.mark.req("R-III.1", "S-III.1", "R6", "S5"),
]

BUYER = 91001


class _Silent:
    def log(self, event: Any) -> None:
        return None


class _BrokenActivity:
    def log(self, event: Any) -> None:
        raise RuntimeError("click-log is down")


class _BrokenAudit:
    async def record(self, session: AsyncSession, event: Any) -> None:
        raise RuntimeError("audit is down")


def _service(session: AsyncSession, *, audit: Any = None, activity: Any = None) -> PurchaseService:
    return PurchaseService(
        session,
        audit=audit if audit is not None else SqlAuditLogger(),
        activity=activity or _Silent(),
    )


@pytest.fixture
def maker(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


async def _seed(
    maker: async_sessionmaker[AsyncSession],
    *,
    units: int = 1,
    unlimited: bool = False,
    price: str = "10.00",
    credit: str = "100.00",
    buyers: tuple[int, ...] = (BUYER,),
    currency: str = "RUB",
) -> SimpleNamespace:
    async with maker() as session:
        tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        session.add(TenantSettings(tenant_id=tenant.id, is_store_open=True, currency=currency))
        section = Section(tenant_id=tenant.id, name_i18n={"ru": "Раздел"})
        session.add(section)
        await session.flush()
        category = Category(tenant_id=tenant.id, section_id=section.id, name_i18n={"ru": "Кат"})
        session.add(category)
        await session.flush()
        subcategory = Subcategory(tenant_id=tenant.id, name_i18n={"ru": "Подкат"})
        session.add(subcategory)
        await session.flush()
        session.add(
            CategorySubcategory(
                category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant.id
            )
        )
        product = Product(
            tenant_id=tenant.id,
            name_i18n={"ru": "Товар"},
            price_rub=Decimal(price),
            price_usd=Decimal("1.00"),
            price_eur=Decimal("1.00"),
            is_unlimited=unlimited,
        )
        session.add(product)
        await session.flush()
        placement = ProductPlacement(
            tenant_id=tenant.id, product_id=product.id, subcategory_id=subcategory.id
        )
        session.add(placement)
        items = [
            ProductItem(
                tenant_id=tenant.id,
                product_id=product.id,
                media_type="photo",
                media={"files": [{"key": f"catalog/items/{n}.jpg", "kind": "photo"}]},
                is_published=True,
                status="AVAILABLE",
            )
            for n in range(units)
        ]
        session.add_all(items)
        await session.flush()
        customer_ids = []
        balances = BalanceService(session)
        for telegram_id in buyers:
            customer = Customer(tenant_id=tenant.id, telegram_user_id=telegram_id)
            session.add(customer)
            await session.flush()
            customer_ids.append(customer.id)
            if Decimal(credit) > 0:
                await balances.append(
                    tenant_id=tenant.id,
                    customer_id=customer.id,
                    entry_type="ADJUSTMENT",
                    amount=Decimal(credit),
                    currency=currency,
                    reference=ledger_reference("adjustment", uuid4()),
                )
        await session.commit()
        return SimpleNamespace(
            tenant_id=tenant.id,
            customer_id=customer_ids[0],
            customer_ids=customer_ids,
            product_id=product.id,
            placement_id=placement.id,
            item_ids=[item.id for item in items],
        )


async def _assert_invariant(session: AsyncSession, tenant_id: Any, customer_id: Any) -> None:
    balance = await session.scalar(
        select(Balance.amount).where(
            Balance.tenant_id == tenant_id, Balance.customer_id == customer_id
        )
    )
    ledger_sum = await session.scalar(
        select(func.coalesce(func.sum(BalanceTransaction.amount), 0)).where(
            BalanceTransaction.tenant_id == tenant_id,
            BalanceTransaction.customer_id == customer_id,
        )
    )
    assert balance == ledger_sum


async def test_finite_purchase_sold_ledger_audit(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    seed = await _seed(maker, units=3)
    async with maker() as session:
        result = await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 2)
    assert result.order.status == "PAID"
    assert result.order.total_amount == Decimal("20.00")
    assert result.balance_after == Decimal("80.00")
    async with maker() as session:
        statuses = (
            await session.scalars(
                select(ProductItem.status).where(ProductItem.id.in_(seed.item_ids))
            )
        ).all()
        assert sorted(statuses) == ["AVAILABLE", "SOLD", "SOLD"]
        links = (
            await session.scalars(select(OrderItem).where(OrderItem.order_id == result.order.id))
        ).all()
        assert len(links) == 2 and all(not link.is_unlimited for link in links)
        ledger = (
            await session.scalars(
                select(BalanceTransaction).where(
                    BalanceTransaction.reference == f"order:{result.order.id}"
                )
            )
        ).one()
        assert ledger.type == "PURCHASE" and ledger.amount == Decimal("-20.00")
        audit = await session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "balance_change", AuditLog.entity_id == result.order.id)
        )
        assert audit == 1
        await _assert_invariant(session, seed.tenant_id, seed.customer_id)


async def test_concurrent_last_unit_single_winner(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    seed = await _seed(maker, units=1, buyers=(91001, 91002))

    async def buy(telegram_id: int) -> Any:
        async with maker() as session:
            try:
                return await _service(session).purchase(
                    seed.tenant_id, telegram_id, seed.placement_id, 1
                )
            except DomainError as error:
                return error

    results = await asyncio.gather(buy(91001), buy(91002))
    successes = [r for r in results if isinstance(r, PurchaseResult)]
    failures = [r for r in results if isinstance(r, DomainError)]
    assert len(successes) == 1, results
    assert len(failures) == 1 and failures[0].code == "not_enough_items"
    async with maker() as session:
        sold = await session.scalar(
            select(func.count()).select_from(ProductItem).where(ProductItem.status == "SOLD")
        )
        assert sold == 1
        orders = await session.scalar(select(func.count()).select_from(Order))
        assert orders == 1
        for customer_id in seed.customer_ids:
            await _assert_invariant(session, seed.tenant_id, customer_id)


async def test_all_or_nothing_on_shortage(maker: async_sessionmaker[AsyncSession]) -> None:
    seed = await _seed(maker, units=1)
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 2)
        assert exc.value.code == "not_enough_items"
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BalanceTransaction)
                .where(BalanceTransaction.type == "PURCHASE")
            )
            == 0
        )
        balance = await session.scalar(select(Balance.amount))
        assert balance == Decimal("100.00")
        status = await session.scalar(select(ProductItem.status))
        assert status == "AVAILABLE"


async def test_insufficient_funds_no_writes(maker: async_sessionmaker[AsyncSession]) -> None:
    seed = await _seed(maker, credit="5.00")
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
        assert exc.value.code == "insufficient_funds"
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        assert await session.scalar(select(Balance.amount)) == Decimal("5.00")


async def test_duplicate_reference_no_double_credit(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    seed = await _seed(maker, credit="0")
    reference = ledger_reference("adjustment", uuid4())
    async with maker() as session:
        await BalanceService(session).append(
            tenant_id=seed.tenant_id,
            customer_id=seed.customer_id,
            entry_type="ADJUSTMENT",
            amount=Decimal("50.00"),
            currency="RUB",
            reference=reference,
        )
        await session.commit()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BalanceService(session).append(
                tenant_id=seed.tenant_id,
                customer_id=seed.customer_id,
                entry_type="ADJUSTMENT",
                amount=Decimal("50.00"),
                currency="RUB",
                reference=reference,
            )
        assert exc.value.code == "duplicate_reference"
        await session.rollback()
    async with maker() as session:
        assert await session.scalar(select(Balance.amount)) == Decimal("50.00")
        count = await session.scalar(
            select(func.count())
            .select_from(BalanceTransaction)
            .where(BalanceTransaction.reference == reference)
        )
        assert count == 1
        await _assert_invariant(session, seed.tenant_id, seed.customer_id)


async def test_unlimited_repeat_purchases_keep_available(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    seed = await _seed(maker, units=1, unlimited=True)
    for _ in range(3):
        async with maker() as session:
            result = await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
            assert result.items[0].id == seed.item_ids[0]
    async with maker() as session:
        status = await session.scalar(select(ProductItem.status))
        assert status == "AVAILABLE"
        assert await session.scalar(select(func.count()).select_from(Order)) == 3
        links = (await session.scalars(select(OrderItem))).all()
        assert len(links) == 3 and all(link.is_unlimited for link in links)
        assert await session.scalar(select(Balance.amount)) == Decimal("70.00")
        await _assert_invariant(session, seed.tenant_id, seed.customer_id)


async def test_unlimited_without_units_rejected(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    seed = await _seed(maker, units=0, unlimited=True)
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
        # a product without a live AVAILABLE unit is hidden by the storefront (task 3)
        assert exc.value.code == "product_not_found"


async def test_unlimited_quantity_fixed_one(maker: async_sessionmaker[AsyncSession]) -> None:
    seed = await _seed(maker, units=1, unlimited=True)
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 2)
        assert exc.value.code == "invalid_quantity"


async def test_admin_for_update_vs_purchase_skip_locked(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """task-06 carry-over: an admin edit locks the unit FOR UPDATE; the purchase
    SKIP LOCKED must not wait and must not sell the locked unit."""
    seed = await _seed(maker, units=1)
    async with maker() as admin_session:
        items_service = CatalogItemsService(
            admin_session,
            permissions=cast(Any, SimpleNamespace(require=AsyncMock())),
            audit=SqlAuditLogger(),
            storage=AsyncMock(),
        )
        locked = await items_service.items.get_locked(seed.item_ids[0])
        assert locked is not None and locked.status == "AVAILABLE"
        async with maker() as buyer_session:
            with pytest.raises(DomainError) as exc:
                await _service(buyer_session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
            assert exc.value.code == "not_enough_items"
        await admin_session.rollback()
    async with maker() as session:
        result = await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
        assert result.order.status == "PAID"


async def test_explain_purchase_pick_index(
    maker: async_sessionmaker[AsyncSession], clean_db: AsyncEngine
) -> None:
    """task-04 F4 carry-over: the exact pick statement uses an Index Scan on
    ``ix_product_items_purchase_pick``."""
    seed = await _seed(maker, units=20)
    stmt = purchase_pick_stmt(seed.tenant_id, seed.product_id, 2, is_unlimited=False)
    sql = str(
        cast(Any, stmt).compile(
            dialect=cast(Any, postgresql).dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "FOR UPDATE SKIP LOCKED" in sql
    # one raw connection (NullPool): the SET applies to the EXPLAIN on the same session
    async with clean_db.connect() as connection:
        await connection.execute(text("ANALYZE product_items"))
        await connection.execute(text("SET enable_seqscan = off"))
        await connection.execute(text("SET enable_bitmapscan = off"))
        # sorting off: the only plan that can deliver ORDER BY is_fixed DESC, created_at
        # is an ordered scan of ix_product_items_purchase_pick
        await connection.execute(text("SET enable_sort = off"))
        rows = (await connection.execute(text(f"EXPLAIN {sql}"))).all()  # noqa: S608
    plan = "\n".join(str(row[0]) for row in rows)
    assert "Index Scan" in plan, plan
    assert "ix_product_items_purchase_pick" in plan, plan


async def test_explain_purchase_pick_index_generic_plan(
    maker: async_sessionmaker[AsyncSession], clean_db: AsyncEngine
) -> None:
    """W5-fix B2: the REAL purchase_pick_stmt compiled with bind parameters
    ($1.. via the asyncpg numeric_dollar dialect) is PREPAREd under
    force_generic_plan - no hand-written SQL copy. Both the finite
    (FOR UPDATE SKIP LOCKED) and unlimited (LIMIT 1) variants must pick
    ``ix_product_items_purchase_pick``."""
    seed = await _seed(maker, units=20)
    dialect = cast(Any, pg_asyncpg).dialect()
    variants = (
        ("pick_finite", purchase_pick_stmt(seed.tenant_id, seed.product_id, 2, is_unlimited=False)),
        (
            "pick_unlimited",
            purchase_pick_stmt(seed.tenant_id, seed.product_id, 1, is_unlimited=True),
        ),
    )
    # one raw connection (NullPool): SET/PREPARE/EXPLAIN share the same session
    async with clean_db.connect() as connection:
        await connection.execute(text("ANALYZE product_items"))
        await connection.execute(text("SET enable_seqscan = off"))
        await connection.execute(text("SET enable_bitmapscan = off"))
        await connection.execute(text("SET enable_sort = off"))
        await connection.execute(text("SET plan_cache_mode = force_generic_plan"))
        for name, stmt in variants:
            compiled = stmt.compile(dialect=dialect)
            sql = str(compiled)
            order = cast(list[str], compiled.positiontup)
            params = compiled.construct_params()
            # The partial-index predicate prover cannot imply status='AVAILABLE'
            # from a generic $n bind (W3 lesson): inline ONLY the status literal,
            # every other parameter stays a real bind under force_generic_plan.
            literal = {p for p in order if p.startswith("status")}
            binds_left = [p for p in order if p not in literal]
            repl = {
                i: (f"'{params[p]}'" if p in literal else f"${binds_left.index(p) + 1}")
                for i, p in enumerate(order, start=1)
            }

            def _sub(m: re.Match[str], _repl: dict[int, str] = repl) -> str:
                return _repl[int(m.group(1))]

            sql = re.sub(r"\$(\d+)", _sub, sql)
            types = ",".join(compiled.binds[p].type.compile(dialect) for p in binds_left)
            args = ",".join(f"'{params[p]}'" for p in binds_left)
            await connection.execute(text(f"PREPARE {name}({types}) AS {sql}"))  # noqa: S608
            rows = (
                await connection.execute(text(f"EXPLAIN EXECUTE {name}({args})"))  # noqa: S608
            ).all()
            plan = "\n".join(str(row[0]) for row in rows)
            assert "Index Scan" in plan, plan
            assert "ix_product_items_purchase_pick" in plan, plan


async def test_s5_click_log_failure_does_not_break_purchase(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    seed = await _seed(maker)
    async with maker() as session:
        result = await _service(session, activity=_BrokenActivity()).purchase(
            seed.tenant_id, BUYER, seed.placement_id, 1
        )
    assert result.order.status == "PAID"
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 1


async def test_audit_failure_rolls_back(maker: async_sessionmaker[AsyncSession]) -> None:
    seed = await _seed(maker)
    async with maker() as session:
        with pytest.raises(RuntimeError):
            await _service(session, audit=_BrokenAudit()).purchase(
                seed.tenant_id, BUYER, seed.placement_id, 1
            )
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        assert await session.scalar(select(ProductItem.status)) == "AVAILABLE"


async def test_tenant_isolation(maker: async_sessionmaker[AsyncSession]) -> None:
    seed_a = await _seed(maker)
    seed_b = await _seed(maker)
    async with maker() as session:
        with pytest.raises(EntityNotFoundError):
            await _service(session).purchase(seed_a.tenant_id, BUYER, seed_b.placement_id, 1)
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        await _assert_invariant(session, seed_a.tenant_id, seed_a.customer_id)


async def test_ledger_append_only_guards(maker: async_sessionmaker[AsyncSession]) -> None:
    await _seed(maker)
    async with maker() as session:
        row = (await session.scalars(select(BalanceTransaction))).one()
        row.amount = Decimal("999.00")
        with pytest.raises(DomainError) as exc:
            await session.flush()
        assert exc.value.code == "ledger_immutable"
        await session.rollback()
    async with maker() as session:
        row = (await session.scalars(select(BalanceTransaction))).one()
        await session.delete(row)
        with pytest.raises(DomainError) as exc:
            await session.flush()
        assert exc.value.code == "ledger_immutable"
        await session.rollback()
    async with maker() as session:
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 1


async def test_purchase_quantity_over_cap_rejected(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """fix-wave B4: the server refuses quantity above PURCHASE_MAX_QUANTITY."""
    seed = await _seed(maker, units=20)
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _service(session).purchase(
                seed.tenant_id, BUYER, seed.placement_id, PURCHASE_MAX_QUANTITY + 1
            )
        assert exc.value.code == "invalid_quantity"
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0


async def test_closed_store_purchase_rejected(maker: async_sessionmaker[AsyncSession]) -> None:
    """fix-wave B7: a closed store (is_store_open=False) refuses the purchase."""
    seed = await _seed(maker)
    async with maker() as session:
        await session.execute(
            update(TenantSettings)
            .where(TenantSettings.tenant_id == seed.tenant_id)
            .values(is_store_open=False)
        )
        await session.commit()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
        assert exc.value.code == "store_closed"
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0


async def test_buy_disabled_gate(maker: async_sessionmaker[AsyncSession]) -> None:
    """fix-wave B5: is_buy_enabled=False blocks buying, browsing stays open."""
    seed = await _seed(maker)
    async with maker() as session:
        await session.execute(
            update(TenantSettings)
            .where(TenantSettings.tenant_id == seed.tenant_id)
            .values(is_buy_enabled=False)
        )
        await session.commit()
    async with maker() as session:
        assert await StorefrontService(session).context(seed.tenant_id) is not None
        with pytest.raises(DomainError) as exc:
            await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
        assert exc.value.code == "buy_disabled"
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")


async def test_exact_balance_zero_remainder_then_refused(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """fix-wave B7: balance == total leaves exactly 0.00; the next buy is refused."""
    seed = await _seed(maker, credit="10.00")
    async with maker() as session:
        result = await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
        assert result.balance_after == Decimal("0.00")
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
        # the only unit is sold -> no live AVAILABLE unit, the storefront hides the product
        assert exc.value.code == "product_not_found"
    async with maker() as session:
        assert await session.scalar(select(Balance.amount)) == Decimal("0.00")
        assert await session.scalar(select(func.count()).select_from(Order)) == 1
        await _assert_invariant(session, seed.tenant_id, seed.customer_id)


@pytest.mark.parametrize("currency", ["USD", "EUR"])
async def test_purchase_in_shop_currency(
    maker: async_sessionmaker[AsyncSession], currency: str
) -> None:
    """fix-wave B7: the order and the ledger follow tenant_settings.currency."""
    seed = await _seed(maker, currency=currency)
    async with maker() as session:
        result = await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
        assert result.order.currency == currency
        assert result.order.total_amount == Decimal("1.00")
    async with maker() as session:
        ledger = (
            await session.scalars(
                select(BalanceTransaction).where(BalanceTransaction.type == "PURCHASE")
            )
        ).one()
        assert ledger.currency == currency and ledger.amount == Decimal("-1.00")
        assert await session.scalar(select(Balance.amount)) == Decimal("99.00")
        await _assert_invariant(session, seed.tenant_id, seed.customer_id)


async def test_expected_total_mismatch_rolls_back(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """fix-wave B6: the confirmed total must match the recomputed one."""
    seed = await _seed(maker)
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _service(session).purchase(
                seed.tenant_id, BUYER, seed.placement_id, 1, expected_total=Decimal("999.00")
            )
        assert exc.value.code == "price_changed"
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        assert await session.scalar(select(ProductItem.status)) == "AVAILABLE"


async def test_purchase_lang_localizes_product_name(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """fix-wave A4: the client language localizes the delivered product name."""
    seed = await _seed(maker)
    async with maker() as session:
        await session.execute(
            update(Product)
            .where(Product.id == seed.product_id)
            .values(name_i18n={"ru": "Товар", "en": "Goods"})
        )
        await session.commit()
    async with maker() as session:
        result = await _service(session).purchase(
            seed.tenant_id, BUYER, seed.placement_id, 1, lang="en"
        )
        assert result.product_name == "Goods"


async def test_ledger_db_trigger_blocks_core_statements(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """fix-wave A6: even Core UPDATE/DELETE (bypassing ORM guards) is refused."""
    await _seed(maker)
    async with maker() as session:
        with pytest.raises(SQLAlchemyError):
            await session.execute(update(BalanceTransaction).values(amount=Decimal("1.00")))
        await session.rollback()
    async with maker() as session:
        with pytest.raises(SQLAlchemyError):
            await session.execute(delete(BalanceTransaction))
        await session.rollback()
    async with maker() as session:
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 1


async def test_fk_restrict_protects_history(maker: async_sessionmaker[AsyncSession]) -> None:
    """fix-wave B7: RESTRICT keeps customer/product/sold-item history intact."""
    seed = await _seed(maker)
    async with maker() as session:
        await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
    targets = (
        (Customer, Customer.id == seed.customer_id),
        (Product, Product.id == seed.product_id),
        (ProductItem, ProductItem.id == seed.item_ids[0]),
    )
    for model, condition in targets:
        async with maker() as session:
            with pytest.raises(IntegrityError):
                await session.execute(delete(model).where(condition))
            await session.rollback()


async def test_legacy_zero_price_refused(maker: async_sessionmaker[AsyncSession]) -> None:
    """fix-wave 2: a legacy zero-price row is refused with a domain error
    (invalid_price), never a ledger IntegrityError; nothing is written."""
    seed = await _seed(maker)
    async with maker() as session:
        await session.execute(
            update(Product).where(Product.id == seed.product_id).values(price_rub=Decimal("0"))
        )
        await session.commit()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
        assert exc.value.code == "invalid_price"
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BalanceTransaction)
                .where(BalanceTransaction.type == "PURCHASE")
            )
            == 0
        )


@pytest.mark.req("R-III.7")
async def test_purchase_log_events_carry_running_purchase_numbers(
    maker: async_sessionmaker[AsyncSession], clean_db: AsyncEngine
) -> None:
    """tenant-log-streams W2: two purchases of ONE customer -> ``purchase`` envelopes in the
    outbox with ``purchase_number`` 1 then 2 (COUNT after the flush, current order included)."""
    import json

    from app.modules.iam.models import TenantLogChannel
    from app.shared_kernel.infrastructure.outbox import build_outbox_broker, outbox_messages
    from app.shared_kernel.infrastructure.tenant_log_events import TenantLogPublisher

    seed = await _seed(maker, units=2)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        session.add(TenantLogChannel(tenant_id=seed.tenant_id, stream="clients", chat_id=-1001))
        await session.commit()
    async with maker() as session:
        service = _service(session)
        service._tenant_log = TenantLogPublisher(outbox)
        first = await service.purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
    async with maker() as session:
        service = _service(session)
        service._tenant_log = TenantLogPublisher(outbox)
        second = await service.purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
    rows: Any = []
    try:
        async with clean_db.connect() as conn:
            rows = (
                await conn.execute(
                    select(outbox_messages.c.id, outbox_messages.c.payload)
                    .where(outbox_messages.c.queue == "tenant.logs")
                    .order_by(outbox_messages.c.id)
                )
            ).all()
        envelopes = [json.loads(p) if isinstance(p, (bytes, str)) else p for _, p in rows]
        assert [e["type"] for e in envelopes] == ["purchase", "purchase"]
        assert all(
            e["stream"] == "clients" and e["tenant_id"] == str(seed.tenant_id) for e in envelopes
        )
        assert [e["payload"]["purchase_number"] for e in envelopes] == [1, 2]
        assert [e["payload"]["order_id"] for e in envelopes] == [
            str(first.order.id),
            str(second.order.id),
        ]
        assert envelopes[1]["payload"]["amount"] == str(second.order.total_amount)
        assert envelopes[1]["payload"]["customer_display"] == f"<code>{BUYER}</code>"
    finally:
        if rows:
            async with clean_db.begin() as conn:
                await conn.execute(
                    outbox_messages.delete().where(outbox_messages.c.id.in_([r[0] for r in rows]))
                )


@pytest.mark.req("R-III.1")
async def test_purchase_of_product_without_price_in_shop_currency_is_not_found(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Fix-wave III (triage): a product without a price in the SHOP currency has no price at
    all (the value is never taken from another currency) - the purchase is refused as
    ``product_not_found``; nothing is written."""
    seed = await _seed(maker)
    async with maker() as session:
        await session.execute(
            update(Product).where(Product.id == seed.product_id).values(price_rub=None)
        )
        await session.commit()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _service(session).purchase(seed.tenant_id, BUYER, seed.placement_id, 1)
        assert exc.value.code == "product_not_found"
    async with maker() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
