"""Integration: invoice deduplication on a real PostgreSQL (task-01d).

Two sequential ``create_topup`` calls with the same tenant/customer/amount reuse the
active PENDING invoice (one Payment row, same checkout_url). Two concurrent calls end
with exactly ONE active (PENDING) Payment - the second one either gets the existing
invoice or an integrity error, never a duplicate (partial UNIQUE index on active btcpay
invoices). EXPIRED/PAID/FAILED invoices are not duplicates; tenants are isolated.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.modules.billing import topup as topup_module
from app.modules.billing.models import Payment
from app.modules.billing.providers.base import InvoiceData
from app.modules.billing.topup import PaymentSettingsService, TopupService
from app.modules.bot_manager.models import Customer
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.logging.audit import SqlAuditLogger
from app.shared_kernel.infrastructure.outbox import build_outbox_broker

pytestmark = [pytest.mark.integration, pytest.mark.req("R-IV.1")]


class FakeProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[Decimal, str, str]] = []

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        self.calls.append((amount, currency, payment_id))
        return InvoiceData(
            external_id=f"inv-{payment_id}", checkout_url=f"https://pay/{payment_id}"
        )


@pytest.fixture
def maker(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


async def _upgrade_tenant(session: AsyncSession, tenant_id: Any, *, currency: str = "RUB") -> None:
    session.add(TenantSettings(tenant_id=tenant_id, currency=currency, is_store_open=True))
    await session.flush()
    await PaymentSettingsService(session).upsert(
        tenant_id,
        url="https://btcpay.example",
        store_id="store1",
        api_key="PLAINTEXT-SECRET",
        fee_percent=Decimal("0"),
        is_enabled=True,
    )


async def _seed(
    maker: async_sessionmaker[AsyncSession],
    *,
    tg_id: int = 91001,
    currency: str = "RUB",
) -> SimpleNamespace:
    async with maker() as session:
        tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        customer = Customer(tenant_id=tenant.id, telegram_user_id=tg_id)
        session.add(customer)
        await session.flush()
        await _upgrade_tenant(session, tenant.id, currency=currency)
        await session.commit()
        return SimpleNamespace(tenant_id=tenant.id, customer_id=customer.id)


async def _add_tenant(maker: async_sessionmaker[AsyncSession], *, currency: str = "RUB") -> Any:
    async with maker() as session:
        tenant = Tenant(name="Other", slug=f"oth-{uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        await _upgrade_tenant(session, tenant.id, currency=currency)
        await session.commit()
        return tenant.id


async def _create(
    maker: async_sessionmaker[AsyncSession],
    tenant_id: Any,
    customer_id: Any,
    *,
    amount: str = "100.00",
    provider: str = "btcpay",
) -> Payment:
    async with maker() as session:
        outbox = build_outbox_broker(cast("Any", session.bind))
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        return await service.create_topup(
            tenant_id, customer_id, Decimal(amount), provider=provider
        )


async def _payments(
    maker: async_sessionmaker[AsyncSession],
    tenant_id: Any,
    customer_id: Any,
    *,
    status: str | None = None,
) -> list[Payment]:
    async with maker() as session:
        stmt = select(Payment).where(
            Payment.tenant_id == tenant_id,
            Payment.customer_id == customer_id,
        )
        if status is not None:
            stmt = stmt.where(Payment.status == status)
        return list((await session.scalars(stmt.order_by(Payment.id))).all())


async def test_sequential_duplicate_reuses_active_invoice(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)

    first = await _create(maker, seed.tenant_id, seed.customer_id)
    second = await _create(maker, seed.tenant_id, seed.customer_id)

    assert second.checkout_url == first.checkout_url
    assert len(fake.calls) == 1
    rows = await _payments(maker, seed.tenant_id, seed.customer_id)
    assert len(rows) == 1
    assert rows[0].status == "PENDING"
    assert rows[0].checkout_url == first.checkout_url


async def test_concurrent_duplicate_creates_single_active_invoice(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)

    async def _one() -> str:
        try:
            payment = await _create(maker, seed.tenant_id, seed.customer_id)
            return f"ok:{payment.checkout_url}"
        except Exception as error:  # noqa: BLE001 - an integrity/domain refusal is allowed
            return f"error:{type(error).__name__}"

    results = await asyncio.gather(_one(), _one())
    assert any(result.startswith("ok:") for result in results), results
    for result in results:
        if result.startswith("error:"):
            assert result == "error:DomainError", result

    pending = await _payments(maker, seed.tenant_id, seed.customer_id, status="PENDING")
    assert len(pending) == 1
    assert pending[0].checkout_url is not None
    all_rows = await _payments(maker, seed.tenant_id, seed.customer_id)
    assert len(all_rows) == 1
    assert len(fake.calls) == 1  # the loser never reached the provider
    ok_urls = {r.removeprefix("ok:") for r in results if r.startswith("ok:")}
    assert ok_urls == {pending[0].checkout_url}


@pytest.mark.parametrize("status", ["EXPIRED", "PAID", "FAILED"])
async def test_non_pending_invoice_is_not_a_duplicate(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)

    first = await _create(maker, seed.tenant_id, seed.customer_id)
    async with maker() as session:
        row = await session.get(Payment, first.id)
        assert row is not None
        row.status = status
        await session.commit()

    second = await _create(maker, seed.tenant_id, seed.customer_id)

    assert second.id != first.id
    assert second.checkout_url != first.checkout_url
    assert second.status == "PENDING"
    all_rows = await _payments(maker, seed.tenant_id, seed.customer_id)
    assert len(all_rows) == 2
    pending = await _payments(maker, seed.tenant_id, seed.customer_id, status="PENDING")
    assert len(pending) == 1


async def test_tenants_do_not_conflict_on_the_active_invoice_index(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    other_tenant = await _add_tenant(maker)
    fake = FakeProvider()
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)

    # the same customer id + amount, but another tenant: no dedup cross-tenant
    first = await _create(maker, seed.tenant_id, seed.customer_id, amount="100.00")
    second = await _create(maker, other_tenant, seed.customer_id, amount="100.00")

    assert first.id != second.id
    assert first.tenant_id == seed.tenant_id and second.tenant_id == other_tenant
    assert len(fake.calls) == 2
    rows_first = await _payments(maker, seed.tenant_id, seed.customer_id, status="PENDING")
    rows_other = await _payments(maker, other_tenant, seed.customer_id, status="PENDING")
    assert len(rows_first) == 1 and len(rows_other) == 1


async def test_different_amount_creates_new_invoice(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)

    first = await _create(maker, seed.tenant_id, seed.customer_id, amount="100.00")
    second = await _create(maker, seed.tenant_id, seed.customer_id, amount="200.00")

    assert first.id != second.id
    assert len(fake.calls) == 2
    pending = await _payments(maker, seed.tenant_id, seed.customer_id, status="PENDING")
    assert {row.amount for row in pending} == {Decimal("100.00"), Decimal("200.00")}


async def test_zombie_and_expired_pending_invoices_are_not_reused(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B5: a PENDING row with checkout_url=NULL / external_id='pending:...' or older than
    PENDING_TTL_HOURS must not be handed back as an active invoice."""
    from datetime import UTC, datetime, timedelta

    from app.modules.billing.topup import PENDING_TTL_HOURS

    seed = await _seed(maker)
    # 1) Zombie row (status=PENDING, checkout_url=NULL, external_id='pending:...')
    async with maker() as session:
        zombie_id = uuid4()
        session.add(
            Payment(
                id=zombie_id,
                tenant_id=seed.tenant_id,
                customer_id=seed.customer_id,
                provider="btcpay",
                external_id=f"pending:{zombie_id}",
                amount=Decimal("50.00"),
                fee_percent=Decimal("0"),
                currency="RUB",
                status="PENDING",
                checkout_url=None,
            )
        )
        await session.commit()
    async with maker() as session:
        active = await TopupService(session, outbox=None, audit=cast("Any", None))._active_invoice(
            seed.tenant_id, seed.customer_id, Decimal("50.00"), "btcpay"
        )
        assert active is None

    # 2) Expired-by-TTL row (status=PENDING, valid checkout_url, created_at older than TTL)
    old_amount = Decimal("60.00")
    async with maker() as session:
        session.add(
            Payment(
                tenant_id=seed.tenant_id,
                customer_id=seed.customer_id,
                provider="btcpay",
                external_id="inv-stale",
                amount=old_amount,
                fee_percent=Decimal("0"),
                currency="RUB",
                status="PENDING",
                checkout_url="https://pay/stale",
                created_at=datetime.now(UTC) - timedelta(hours=PENDING_TTL_HOURS + 1),
            )
        )
        await session.commit()
    async with maker() as session:
        active_stale = await TopupService(
            session, outbox=None, audit=cast("Any", None)
        )._active_invoice(seed.tenant_id, seed.customer_id, old_amount, "btcpay")
        assert active_stale is None


def test_task01d_migration_deduplicates_existing_pending_rows_and_roundtrips(
    scratch_db: tuple[str, Any],
) -> None:
    """A6/B2: upgrade of 20260105_1000_task01d_finance expires older PENDING btcpay duplicates,
    keeps the newest row PENDING, creates uq_payments_btcpay_pending, and roundtrips cleanly."""
    from datetime import UTC, datetime, timedelta

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    url, query = scratch_db
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)

    try:
        command.downgrade(cfg, "20260104_1000_stock_stream")
        sync_url = url.replace("+asyncpg", "")
        engine = create_engine(sync_url)
        tenant_id = uuid4()
        customer_id = uuid4()
        older_id = uuid4()
        newer_id = uuid4()
        t_old = datetime.now(UTC) - timedelta(hours=2)
        t_new = datetime.now(UTC) - timedelta(minutes=10)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO tenants (id, name, slug) VALUES (:id, 'T', :slug)"),
                {"id": tenant_id, "slug": f"dedup-{uuid4().hex[:8]}"},
            )
            conn.execute(
                text(
                    "INSERT INTO customers (id, tenant_id, telegram_user_id) "
                    "VALUES (:id, :tid, 999001)"
                ),
                {"id": customer_id, "tid": tenant_id},
            )
            conn.execute(
                text(
                    "INSERT INTO payments (id, tenant_id, customer_id, provider, external_id, "
                    "amount, fee_percent, currency, status, checkout_url, created_at, updated_at) "
                    "VALUES (:id, :tid, :cid, 'btcpay', 'inv-old', 50.00, 0, 'RUB', 'PENDING', "
                    "'https://pay/old', :ts, :ts)"
                ),
                {"id": older_id, "tid": tenant_id, "cid": customer_id, "ts": t_old},
            )
            conn.execute(
                text(
                    "INSERT INTO payments (id, tenant_id, customer_id, provider, external_id, "
                    "amount, fee_percent, currency, status, checkout_url, created_at, updated_at) "
                    "VALUES (:id, :tid, :cid, 'btcpay', 'inv-new', 50.00, 0, 'RUB', 'PENDING', "
                    "'https://pay/new', :ts, :ts)"
                ),
                {"id": newer_id, "tid": tenant_id, "cid": customer_id, "ts": t_new},
            )
        engine.dispose()

        command.upgrade(cfg, "20260105_1000_task01d_finance")
        rows = {
            str(r[0]): r[1]
            for r in query(
                f"SELECT id, status FROM payments WHERE id IN ('{older_id}', '{newer_id}')"  # noqa: S608
            )
        }
        assert rows[str(older_id)] == "EXPIRED"
        assert rows[str(newer_id)] == "PENDING"
        idx = query(
            "SELECT indexname FROM pg_indexes WHERE indexname = 'uq_payments_btcpay_pending'"
        )
        assert idx == [("uq_payments_btcpay_pending",)]

        command.downgrade(cfg, "20260104_1000_stock_stream")
        idx_after = query(
            "SELECT indexname FROM pg_indexes WHERE indexname = 'uq_payments_btcpay_pending'"
        )
        assert idx_after == []
    finally:
        command.upgrade(cfg, "head")
