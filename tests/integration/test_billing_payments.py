"""Integration tests of BTCPay top-up (task-09, R-III.2/R6).

Real commits on the ``clean_db`` engine; the provider is a fake (real BTCPay
calls are forbidden). Covers idempotent PAID confirmation, atomicity with the
outbox, EXPIRED without credit, the polling pass, tenant isolation, encrypted
secrets at rest and the FK RESTRICT behaviour.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.modules.billing import topup as topup_module
from app.modules.billing.models import Balance, BalanceTransaction, Payment
from app.modules.billing.providers.base import InvoiceData
from app.modules.billing.tasks import poll_pending_payments
from app.modules.billing.topup import PaymentSettingsService, TopupService
from app.modules.bot_manager.models import Customer
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.models import AuditLog
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.infrastructure.outbox import (
    append_outbox,
    build_outbox_broker,
    outbox_messages,
)

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.2", "R6")]


class FakeProvider:
    def __init__(self, status: str = "Settled") -> None:
        self.status = status
        self.created: list[dict[str, Any]] = []

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        self.created.append({"amount": amount, "currency": currency, "payment_id": payment_id})
        return InvoiceData(external_id=f"inv-{payment_id}", checkout_url="https://pay/checkout")

    async def get_status(self, external_id: str) -> str:
        return {"Settled": "PAID", "Expired": "EXPIRED", "New": "PENDING"}[self.status]


@pytest.fixture
def maker(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


async def _seed(
    maker: async_sessionmaker[AsyncSession],
    *,
    enabled: bool = True,
    fee: str = "1.00",
    currency: str = "RUB",
) -> SimpleNamespace:
    async with maker() as session:
        tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        session.add(TenantSettings(tenant_id=tenant.id, currency=currency))
        customer = Customer(tenant_id=tenant.id, telegram_user_id=91001)
        session.add(customer)
        await session.flush()
        await PaymentSettingsService(session).upsert(
            tenant.id,
            url="https://btcpay.example",
            store_id="store1",
            api_key="PLAINTEXT-SECRET",
            fee_percent=Decimal(fee),
            is_enabled=enabled,
        )
        await session.commit()
        return SimpleNamespace(tenant_id=tenant.id, customer_id=customer.id)


async def _create(
    maker: async_sessionmaker[AsyncSession],
    seed: SimpleNamespace,
    fake: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
    amount: str = "100.00",
) -> Payment:
    monkeypatch.setattr(topup_module, "build_provider", lambda settings: fake)
    async with maker() as session:
        outbox = build_outbox_broker(cast("Any", session.bind))
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        return await service.create_topup(seed.tenant_id, seed.customer_id, Decimal(amount))


async def test_create_topup_fee_on_top(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker, fee="1.00")
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    assert payment.status == "PENDING"
    assert payment.external_id == f"inv-{payment.id}"
    assert payment.checkout_url == "https://pay/checkout"
    # invoice total = amount + fee; the credited amount stays the requested one
    assert fake.created[0]["amount"] == Decimal("101.00")
    assert payment.amount == Decimal("100.00")


async def test_confirm_paid_idempotent_ledger_outbox(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    payment = await _create(maker, seed, FakeProvider(), monkeypatch)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.confirm_paid(payment.id) is True
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.confirm_paid(payment.id) is False
    async with maker() as session:
        ledger = (
            await session.scalars(
                select(BalanceTransaction).where(
                    BalanceTransaction.reference == f"payment:{payment.id}"
                )
            )
        ).all()
        assert len(ledger) == 1
        assert ledger[0].type == "DEPOSIT" and ledger[0].amount == Decimal("100.00")
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        audit = await session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == "balance_change", AuditLog.entity_id == payment.id)
        )
        assert audit == 1
    async with clean_db.connect() as conn:
        rows = await conn.scalar(
            select(func.count())
            .select_from(outbox_messages)
            .where(outbox_messages.c.timer_id == str(payment.id))
        )
    assert rows == 1
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_confirm_atomicity_broken_outbox(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    payment = await _create(maker, seed, FakeProvider(), monkeypatch)

    class BrokenOutbox:
        async def publish(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("outbox down")

    async with maker() as session:
        service = TopupService(session, outbox=BrokenOutbox(), audit=SqlAuditLogger())
        with pytest.raises(RuntimeError):
            await service.confirm_paid(payment.id)
    async with maker() as session:
        status = await session.scalar(select(Payment.status).where(Payment.id == payment.id))
        assert status == "PENDING"
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 0
        assert await session.scalar(select(func.count()).select_from(Balance)) == 0


async def test_expired_no_credit(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    payment = await _create(maker, seed, FakeProvider(), monkeypatch)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.mark_final(payment.id, "EXPIRED") is True
        assert await service.mark_final(payment.id, "EXPIRED") is False
        assert await service.confirm_paid(payment.id) is False
    async with maker() as session:
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 0


async def test_poll_confirms_once(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider("Settled")
    payment = await _create(maker, seed, fake, monkeypatch)
    outbox = build_outbox_broker(clean_db)
    assert await poll_pending_payments(maker, outbox=outbox) == 1
    assert await poll_pending_payments(maker, outbox=outbox) == 0
    async with maker() as session:
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_poll_expired_marks_without_credit(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    payment = await _create(maker, seed, FakeProvider("Expired"), monkeypatch)
    outbox = build_outbox_broker(clean_db)
    assert await poll_pending_payments(maker, outbox=outbox) == 0
    async with maker() as session:
        status = await session.scalar(select(Payment.status).where(Payment.id == payment.id))
        assert status == "EXPIRED"
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 0


async def test_topup_disabled(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker, enabled=False)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings: FakeProvider())
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(cast("Any", session.bind)), audit=SqlAuditLogger()
        )
        with pytest.raises(DomainError) as exc:
            await service.create_topup(seed.tenant_id, seed.customer_id, Decimal("100.00"))
        assert exc.value.code == "topup_disabled"


async def test_tenant_isolation(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_a = await _seed(maker)
    seed_b = await _seed(maker)
    payment = await _create(maker, seed_a, FakeProvider(), monkeypatch)
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(cast("Any", session.bind)), audit=SqlAuditLogger()
        )
        assert await service.get_payment(seed_b.tenant_id, payment.id) is None


async def test_secrets_encrypted_at_rest(
    maker: async_sessionmaker[AsyncSession], clean_db: AsyncEngine
) -> None:
    seed = await _seed(maker)
    async with clean_db.connect() as conn:
        raw = await conn.scalar(
            text("SELECT api_key FROM tenant_payment_settings WHERE tenant_id = :tid"),
            {"tid": seed.tenant_id},
        )
    assert raw is not None
    assert "PLAINTEXT-SECRET" not in raw
    assert raw.startswith("gAAAA")  # Fernet token
    async with maker() as session:
        row = await PaymentSettingsService(session).get(seed.tenant_id)
        assert row is not None and row.api_key == "PLAINTEXT-SECRET"


async def test_fk_restrict_customer(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    await _create(maker, seed, FakeProvider(), monkeypatch)
    async with maker() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text("DELETE FROM customers WHERE id = :cid"), {"cid": seed.customer_id}
            )
        await session.rollback()


async def test_outbox_idempotency_key_dedup(
    maker: async_sessionmaker[AsyncSession], clean_db: AsyncEngine
) -> None:
    """append_outbox with the same payment id twice -> a single outbox row."""
    outbox = build_outbox_broker(clean_db)
    key = str(uuid4())
    async with maker() as session:
        for _ in range(2):
            await append_outbox(
                outbox,
                session,
                payload={"payment_id": key},
                headers={"content-type": "application/json"},
                idempotency_key=key,
                queue="billing.events",
            )
        await session.commit()
    async with clean_db.connect() as conn:
        rows = await conn.scalar(
            select(func.count())
            .select_from(outbox_messages)
            .where(outbox_messages.c.timer_id == key)
        )
    assert rows == 1
    async with clean_db.begin() as conn:
        await conn.execute(outbox_messages.delete().where(outbox_messages.c.timer_id == key))
