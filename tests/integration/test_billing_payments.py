"""Integration tests of BTCPay top-up (task-09 + fix-wave, R-III.2/R6).

Real commits on the ``clean_db`` engine; the provider is a fake (real BTCPay
calls are forbidden). Covers idempotent PAID confirmation, invoice verification
(D3), PaidLate/PaidPartial (D5), currency drift (D11), TTL/rejected-streak (D7),
atomicity with the outbox, customer scope (D13), the store gate (D10), the
HTTP-fail policy (D15), encrypted secrets and the D4 notification consumer.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import structlog
from faststream.rabbit import RabbitBroker
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from app.entrypoints.bot_worker.billing import register_billing_consumer
from app.modules.billing import topup as topup_module
from app.modules.billing.models import Balance, BalanceTransaction, Payment
from app.modules.billing.providers.base import (
    InvoiceData,
    InvoiceInfo,
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.modules.billing.tasks import poll_pending_payments
from app.modules.billing.topup import PaymentSettingsService, TopupService
from app.modules.bot_manager.models import Bot as ShopBot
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

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.2", "S-III.2", "R6")]


class FakeProvider:
    def __init__(self, status: str = "Settled") -> None:
        self.status = status
        self.additional: str | None = None
        self.amount_override: Decimal | None = None
        self.currency_override: str | None = None
        self.reject = False
        self.paid_override: Decimal | None = None
        self.paid_missing = False  # ``paidAmount`` absent in the provider snapshot
        self.created: dict[str, tuple[Decimal, str]] = {}

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        self.created[payment_id] = (amount, currency)
        return InvoiceData(external_id=f"inv-{payment_id}", checkout_url="https://pay/checkout")

    async def get_invoice(self, external_id: str) -> InvoiceInfo:
        if self.reject:
            raise ProviderRejectedError("BTCPay HTTP 403")
        payment_id = external_id.removeprefix("inv-")
        amount, currency = self.created.get(payment_id, (Decimal("100.00"), "RUB"))
        normalized = {"Settled": "PAID", "Expired": "EXPIRED", "New": "PENDING"}[self.status]
        paid: Decimal | None = self.paid_override if self.paid_override is not None else amount
        if self.paid_missing:
            paid = None
        return InvoiceInfo(
            status=normalized,
            amount=self.amount_override if self.amount_override is not None else amount,
            currency=self.currency_override or currency,
            additional_status=self.additional,
            paid_amount=paid,
            raw={"status": self.status, "amount": str(amount)},
        )


@pytest.fixture
def maker(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


async def _seed(
    maker: async_sessionmaker[AsyncSession],
    *,
    enabled: bool = True,
    fee: str = "1.00",
    currency: str = "RUB",
    is_open: bool = True,
) -> SimpleNamespace:
    async with maker() as session:
        tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        session.add(TenantSettings(tenant_id=tenant.id, currency=currency, is_store_open=is_open))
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
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)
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
    assert fake.created[str(payment.id)][0] == Decimal("101.00")
    assert payment.amount == Decimal("100.00")


async def test_confirm_paid_idempotent_ledger_outbox(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    invoice = await fake.get_invoice(payment.external_id)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.confirm_paid(payment.id, invoice=invoice) is True
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.confirm_paid(payment.id, invoice=invoice) is False
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.paid_at is not None
        assert row.raw_payload == invoice.raw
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


async def test_invoice_amount_mismatch_blocks_credit(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    fake.amount_override = Decimal("1.00")
    invoice = await fake.get_invoice(payment.external_id)
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
        )
        assert await service.confirm_paid(payment.id, invoice=invoice) is False
    async with maker() as session:
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 0
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PENDING" and row.raw_payload == invoice.raw


def clean_db_bind(session: AsyncSession) -> Any:
    return cast("Any", session.bind)


async def test_invoice_currency_mismatch_blocks_credit(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    fake.currency_override = "USD"
    invoice = await fake.get_invoice(payment.external_id)
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
        )
        assert await service.confirm_paid(payment.id, invoice=invoice) is False
    async with maker() as session:
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 0


async def test_paid_partial_never_credits(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    fake.additional = "PaidPartial"
    invoice = await fake.get_invoice(payment.external_id)
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
        )
        assert await service.confirm_paid(payment.id, invoice=invoice) is False
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PENDING"
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 0


async def test_paid_late_expired_to_paid(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.mark_final(payment.id, "EXPIRED") is True
    fake.additional = "PaidLate"
    invoice = await fake.get_invoice(payment.external_id)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.confirm_paid(payment.id, invoice=invoice) is True
        assert await service.confirm_paid(payment.id, invoice=invoice) is False
    async with maker() as session:
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 1
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_paid_late_overpaid_sat_rounding_credits_once(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """F22 B-1: EXPIRED + PaidLate + a ceil-to-sat overpayment (101.00 -> 101.07) credits
    exactly once: ONE info ``topup_overpaid``, one DEPOSIT of 100.00, re-poll -> False."""
    seed = await _seed(maker, fee="1.00")  # 100.00 + 1 % -> expected 101.00
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.mark_final(payment.id, "EXPIRED") is True
    fake.additional = "PaidLate"
    fake.paid_override = Decimal("101.07")
    invoice = await fake.get_invoice(payment.external_id)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        with capture_logs() as logs:
            monkeypatch.setattr(topup_module, "_log", structlog.get_logger("test.topup"))
            assert await service.confirm_paid(payment.id, invoice=invoice) is True
            assert await service.confirm_paid(payment.id, invoice=invoice) is False
    overpaid_events = [entry for entry in logs if entry["event"] == "topup_overpaid"]
    assert len(overpaid_events) == 1 and overpaid_events[0]["paid_amount"] == "101.07"
    assert overpaid_events[0]["expected_amount"] == "101.00"
    assert not [entry for entry in logs if entry["event"] == "topup_overpaid_large"]
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID"
        ledger = (
            await session.scalars(
                select(BalanceTransaction).where(
                    BalanceTransaction.reference == f"payment:{payment.id}"
                )
            )
        ).all()
        assert len(ledger) == 1
        assert ledger[0].type == "DEPOSIT" and ledger[0].amount == Decimal("100.00")
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_currency_drift_blocks_credit(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    async with maker() as session:
        await session.execute(
            update(TenantSettings)
            .where(TenantSettings.tenant_id == seed.tenant_id)
            .values(currency="USD")
        )
        await session.commit()
    invoice = await fake.get_invoice(payment.external_id)
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
        )
        assert await service.confirm_paid(payment.id, invoice=invoice) is False
    async with maker() as session:
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 0


async def test_confirm_atomicity_broken_outbox(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    invoice = await fake.get_invoice(payment.external_id)

    class BrokenOutbox:
        async def publish(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("outbox down")

    async with maker() as session:
        service = TopupService(session, outbox=BrokenOutbox(), audit=SqlAuditLogger())
        with pytest.raises(RuntimeError):
            await service.confirm_paid(payment.id, invoice=invoice)
    async with maker() as session:
        status = await session.scalar(select(Payment.status).where(Payment.id == payment.id))
        assert status == "PENDING"
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 0


async def test_expired_no_credit(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    invoice = await fake.get_invoice(payment.external_id)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.mark_final(payment.id, "EXPIRED") is True
        assert await service.mark_final(payment.id, "EXPIRED") is False
        assert await service.confirm_paid(payment.id, invoice=invoice) is False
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


async def test_ttl_fails_zombie_pending(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider("New")
    payment = await _create(maker, seed, fake, monkeypatch)
    async with maker() as session:
        await session.execute(
            update(Payment)
            .where(Payment.id == payment.id)
            .values(created_at=datetime.now(UTC) - timedelta(hours=26))
        )
        await session.commit()
    outbox = build_outbox_broker(clean_db)
    assert await poll_pending_payments(maker, outbox=outbox) == 0
    async with maker() as session:
        status = await session.scalar(select(Payment.status).where(Payment.id == payment.id))
        assert status == "FAILED"


async def test_rejected_streak_fails_payment(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    fake.reject = True
    payment = await _create(maker, seed, fake, monkeypatch)
    outbox = build_outbox_broker(clean_db)
    for _ in range(5):
        assert await poll_pending_payments(maker, outbox=outbox) == 0
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "FAILED"
        assert row.raw_payload is not None and row.raw_payload["rejected_streak"] == 5


async def test_rejected_create_stores_status_and_sanitized_code(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """F21 (R23): ``raw_payload.error`` carries the HTTP status + the sanitized code."""

    class RejectingProvider(FakeProvider):
        async def create_invoice(
            self, amount: Decimal, currency: str, *, payment_id: str
        ) -> InvoiceData:
            raise ProviderRejectedError("BTCPay HTTP 400", status_code=400, code="generic-error")

    seed = await _seed(maker)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: RejectingProvider())
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
        )
        with pytest.raises(ProviderRejectedError) as exc:
            await service.create_topup(seed.tenant_id, seed.customer_id, Decimal("100.00"))
    assert exc.value.status_code == 400 and exc.value.code == "generic-error"
    async with maker() as session:
        row = (await session.scalars(select(Payment))).one()
        assert row.status == "FAILED"
        assert row.raw_payload == {"error": "BTCPay HTTP 400 generic-error"}


async def test_topup_disabled(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker, enabled=False)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
        )
        with pytest.raises(DomainError) as exc:
            await service.create_topup(seed.tenant_id, seed.customer_id, Decimal("100.00"))
        assert exc.value.code == "topup_disabled"


async def test_closed_store_blocks_create(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker, is_open=False)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeProvider())
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
        )
        with pytest.raises(DomainError) as exc:
            await service.create_topup(seed.tenant_id, seed.customer_id, Decimal("100.00"))
        assert exc.value.code == "store_closed"


async def test_http_failure_marks_failed(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)

    class BrokenProvider(FakeProvider):
        async def create_invoice(
            self, amount: Decimal, currency: str, *, payment_id: str
        ) -> InvoiceData:
            raise ProviderUnavailableError("BTCPay timeout")

    fake = BrokenProvider()
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
        )
        with pytest.raises(ProviderUnavailableError):
            await service.create_topup(seed.tenant_id, seed.customer_id, Decimal("100.00"))
    async with maker() as session:
        row = (await session.scalars(select(Payment))).one()
        assert row.status == "FAILED"
        assert row.external_id.startswith("pending:")


async def test_customer_scope_get_payment(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    payment = await _create(maker, seed, FakeProvider(), monkeypatch)
    async with maker() as session:
        other = Customer(tenant_id=seed.tenant_id, telegram_user_id=92002)
        session.add(other)
        await session.flush()
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
        )
        assert await service.get_payment(seed.tenant_id, payment.id, other.id) is None
        assert await service.get_payment(seed.tenant_id, payment.id, seed.customer_id) is not None
        await session.commit()


async def test_tenant_isolation(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_a = await _seed(maker)
    seed_b = await _seed(maker)
    payment = await _create(maker, seed_a, FakeProvider(), monkeypatch)
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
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
    assert raw.startswith("gAAAA")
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


async def test_consumer_notifies_customer(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    invoice = await fake.get_invoice(payment.external_id)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.confirm_paid(payment.id, invoice=invoice) is True
        session.add(
            ShopBot(
                tenant_id=seed.tenant_id,
                telegram_bot_id=777001,
                encrypted_token="123456:TEST-TOKEN",
                token_hash=uuid4().hex,
            )
        )
        await session.commit()
    sent: list[tuple[int, str]] = []

    class FakeBot:
        session = SimpleNamespace(close=AsyncMock())

        async def send_message(self, chat_id: int, text: str) -> None:
            sent.append((chat_id, text))

    handler = register_billing_consumer(
        RabbitBroker(), session_factory=maker, bot_factory=lambda token, proxy: FakeBot()
    )
    await handler({"payment_id": str(payment.id)}, cast("Any", SimpleNamespace(headers={})))
    assert sent and sent[0][0] == 91001
    assert "Баланс пополнен" in sent[0][1]
    assert "100.00" in sent[0][1]
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_zombie_placeholder_ttl_no_http(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)

    def _no_http(settings: Any, **kw: Any) -> Any:
        raise AssertionError("HTTP must not be called for a zombie placeholder")

    monkeypatch.setattr(topup_module, "build_provider", _no_http)
    async with maker() as session:
        zombie = Payment(
            tenant_id=seed.tenant_id,
            customer_id=seed.customer_id,
            provider="btcpay",
            external_id=f"pending:{uuid4()}",
            amount=Decimal("10.00"),
            fee_percent=Decimal("0"),
            currency="RUB",
            status="PENDING",
            created_at=datetime.now(UTC) - timedelta(hours=26),
        )
        session.add(zombie)
        await session.commit()
        zombie_id = zombie.id
    outbox = build_outbox_broker(clean_db)
    assert await poll_pending_payments(maker, outbox=outbox) == 0
    async with maker() as session:
        status = await session.scalar(select(Payment.status).where(Payment.id == zombie_id))
        assert status == "FAILED"


async def test_zombie_batch_is_limited(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    from app.modules.billing import tasks as billing_tasks

    seed = await _seed(maker)
    monkeypatch.setattr(billing_tasks, "POLL_BATCH_LIMIT", 2)
    ids = []
    async with maker() as session:
        for i in range(3):
            zombie = Payment(
                tenant_id=seed.tenant_id,
                customer_id=seed.customer_id,
                provider="btcpay",
                external_id=f"pending:{uuid4()}",
                # distinct amounts: one active btcpay invoice per (tenant, customer, amount)
                amount=Decimal("10.00") + i,
                fee_percent=Decimal("0"),
                currency="RUB",
                status="PENDING",
                created_at=datetime.now(UTC) - timedelta(hours=26 + i),
            )
            session.add(zombie)
            await session.flush()
            ids.append(zombie.id)
        await session.commit()
    outbox = build_outbox_broker(clean_db)
    assert await poll_pending_payments(maker, outbox=outbox) == 0
    async with maker() as session:
        statuses = (await session.scalars(select(Payment.status).where(Payment.id.in_(ids)))).all()
        assert sorted(statuses) == ["FAILED", "FAILED", "PENDING"]


async def test_old_expired_retired_from_polling(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        await service.mark_final(payment.id, "EXPIRED")
        await session.execute(
            update(Payment)
            .where(Payment.id == payment.id)
            .values(updated_at=datetime.now(UTC) - timedelta(hours=26))
        )
        await session.commit()
    fake.additional = "PaidLate"
    assert await poll_pending_payments(maker, outbox=outbox) == 0
    async with maker() as session:
        status = await session.scalar(select(Payment.status).where(Payment.id == payment.id))
        assert status == "EXPIRED"


async def test_expired_paid_late_via_poller(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        await service.mark_final(payment.id, "EXPIRED")
    fake.additional = "PaidLate"
    assert await poll_pending_payments(maker, outbox=outbox) == 1
    assert await poll_pending_payments(maker, outbox=outbox) == 0
    async with maker() as session:
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_underpaid_paid_amount_blocks_credit(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """F22 (D5A refined): an underpayment never credits - warning ``topup_paid_partial``."""
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    fake.paid_override = Decimal("100.50")
    invoice = await fake.get_invoice(payment.external_id)
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
        )
        with capture_logs() as logs:
            monkeypatch.setattr(topup_module, "_log", structlog.get_logger("test.topup"))
            assert await service.confirm_paid(payment.id, invoice=invoice) is False
    assert [
        entry
        for entry in logs
        if entry["event"] == "topup_paid_partial"
        and entry["expected_amount"] == "101.00"
        and entry["paid_amount"] == "100.50"
    ]
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PENDING" and row.paid_at is None
        assert row.raw_payload == invoice.raw
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 0


async def test_overpaid_sat_rounding_credits_exact_amount(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """F22 (D5A refined): BTCPay rounds the due amount UP to whole sats (101.00 RUB ->
    1123 sat = 101.07 RUB); the payment credits exactly ``amount`` + ONE info ``topup_overpaid``
    with the full PAID picture (ledger, balance, audit, outbox) and an idempotent re-poll."""
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    fake.paid_override = Decimal("101.07")
    invoice = await fake.get_invoice(payment.external_id)
    assert invoice.status == "PAID" and invoice.amount == Decimal("101.00")
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        with capture_logs() as logs:
            monkeypatch.setattr(topup_module, "_log", structlog.get_logger("test.topup"))
            assert await service.confirm_paid(payment.id, invoice=invoice) is True
            assert await service.confirm_paid(payment.id, invoice=invoice) is False
    overpaid_events = [entry for entry in logs if entry["event"] == "topup_overpaid"]
    assert len(overpaid_events) == 1
    assert overpaid_events[0]["payment_id"] == str(payment.id)
    assert overpaid_events[0]["expected_amount"] == "101.00"
    assert overpaid_events[0]["paid_amount"] == "101.07"
    assert not [
        entry for entry in logs if entry["event"] in ("topup_overpaid_large", "topup_paid_partial")
    ]
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID" and row.paid_at is not None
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
        audit_payloads = (
            await session.scalars(
                select(AuditLog.payload).where(
                    AuditLog.action == "balance_change", AuditLog.entity_id == payment.id
                )
            )
        ).all()
        assert len(audit_payloads) == 1
        assert audit_payloads[0] is not None and audit_payloads[0]["balance_after"] == "100.00"
    async with clean_db.connect() as conn:
        queues = (
            (
                await conn.execute(
                    select(outbox_messages.c.queue).where(
                        outbox_messages.c.timer_id == str(payment.id)
                    )
                )
            )
            .scalars()
            .all()
        )
    assert queues == ["billing.events"]
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_paid_amount_missing_credits_without_overpaid_events(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """F22 B-5: ``paid_amount=None`` (no ``paidAmount`` in a Settled snapshot) credits exactly
    ``amount`` with no ``topup_overpaid*`` event."""
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    fake.paid_missing = True
    invoice = await fake.get_invoice(payment.external_id)
    assert invoice.status == "PAID" and invoice.paid_amount is None
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        with capture_logs() as logs:
            monkeypatch.setattr(topup_module, "_log", structlog.get_logger("test.topup"))
            assert await service.confirm_paid(payment.id, invoice=invoice) is True
    assert not [entry for entry in logs if entry["event"].startswith("topup_overpaid")]
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID"
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


@pytest.mark.parametrize(
    ("fee", "amount", "paid", "event", "expected_total", "excess"),
    [
        # excess 2.00 > 1.00 and > 1 % of 101.00 (1.01) -> warning
        ("1.00", "100.00", "103.00", "topup_overpaid_large", "101.00", "2.00"),
        # exactly 1 %: excess 1.00 == 1.00 and == 1 % of 100.00 -> NOT large -> info
        ("0", "100.00", "101.00", "topup_overpaid", "100.00", None),
        # percent branch ONLY: excess 0.75 > 0.50 (1 % of 50.00) but <= 1.00 -> warning
        ("0", "50.00", "50.75", "topup_overpaid_large", "50.00", "0.75"),
        # below BOTH thresholds at expected 100.00 (1 % == 1.00): excess 0.75 -> info
        ("0", "100.00", "100.75", "topup_overpaid", "100.00", None),
        # just above the absolute boundary: excess 1.01 > 1.00 (and > 1 %) -> warning
        ("0", "100.00", "101.01", "topup_overpaid_large", "100.00", "1.01"),
    ],
    ids=[
        "large",
        "boundary-exactly-one-percent",
        "percent-branch-only",
        "below-both-thresholds",
        "just-above-one",
    ],
)
async def test_topup_overpaid_large_threshold(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
    fee: str,
    amount: str,
    paid: str,
    event: str,
    expected_total: str,
    excess: str | None,
) -> None:
    """F22 B-2: the credit is always exactly ``amount``; an excess above 1 % of expected OR
    above 1.00 currency units turns the info event into warning ``topup_overpaid_large``."""
    seed = await _seed(maker, fee=fee)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch, amount=amount)
    fake.paid_override = Decimal(paid)
    invoice = await fake.get_invoice(payment.external_id)
    assert invoice.amount == Decimal(expected_total)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        with capture_logs() as logs:
            monkeypatch.setattr(topup_module, "_log", structlog.get_logger("test.topup"))
            assert await service.confirm_paid(payment.id, invoice=invoice) is True
    overpaid_events = [entry for entry in logs if entry["event"].startswith("topup_overpaid")]
    assert len(overpaid_events) == 1  # exactly one of the two events
    assert overpaid_events[0]["event"] == event
    assert overpaid_events[0]["expected_amount"] == expected_total
    assert overpaid_events[0]["paid_amount"] == paid
    assert overpaid_events[0].get("excess_amount") == excess
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID"
        ledger = (
            await session.scalars(
                select(BalanceTransaction).where(
                    BalanceTransaction.reference == f"payment:{payment.id}"
                )
            )
        ).all()
        assert len(ledger) == 1
        assert ledger[0].type == "DEPOSIT" and ledger[0].amount == Decimal(amount)
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_paid_partial_overpaid_never_credits(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """F22: ``PaidPartial`` blocks even when ``paid_amount`` is above the expected total."""
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    fake.additional = "PaidPartial"
    fake.paid_override = Decimal("101.07")
    invoice = await fake.get_invoice(payment.external_id)
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db_bind(session)), audit=SqlAuditLogger()
        )
        assert await service.confirm_paid(payment.id, invoice=invoice) is False
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PENDING"
        assert (await session.scalar(select(func.count()).select_from(BalanceTransaction))) == 0


async def test_rejected_streak_reset_on_success(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    outbox = build_outbox_broker(clean_db)
    fake.reject = True
    await poll_pending_payments(maker, outbox=outbox)
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.raw_payload is not None
        assert row.raw_payload["rejected_streak"] == 1
    fake.reject = False
    fake.status = "New"
    await poll_pending_payments(maker, outbox=outbox)
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PENDING"
        assert row.raw_payload is None or "rejected_streak" not in row.raw_payload


async def test_notify_failure_only_logs(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    invoice = await fake.get_invoice(payment.external_id)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.confirm_paid(payment.id, invoice=invoice) is True
        session.add(
            ShopBot(
                tenant_id=seed.tenant_id,
                telegram_bot_id=777002,
                encrypted_token="123456:TEST-TOKEN",
                token_hash=uuid4().hex,
            )
        )
        await session.commit()

    class BrokenBot:
        session = SimpleNamespace(close=AsyncMock())

        async def send_message(self, chat_id: int, text: str) -> None:
            raise RuntimeError("telegram down")

    handler = register_billing_consumer(
        RabbitBroker(), session_factory=maker, bot_factory=lambda token, proxy: BrokenBot()
    )
    await handler({"payment_id": str(payment.id)}, cast("Any", SimpleNamespace(headers={})))
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID"
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_transient_republish_is_persistent() -> None:
    from sqlalchemy.exc import SQLAlchemyError

    class FailingFactory:
        def __call__(self) -> Any:
            raise SQLAlchemyError("db down")

    broker = RabbitBroker()
    broker.publish = AsyncMock()  # type: ignore[method-assign]
    handler = register_billing_consumer(
        broker, session_factory=cast("Any", FailingFactory()), bot_factory=lambda t, p: None
    )
    await handler({"payment_id": str(uuid4())}, cast("Any", SimpleNamespace(headers={})))
    broker.publish.assert_awaited_once()
    call_args = broker.publish.await_args
    assert call_args is not None
    assert call_args.kwargs["persist"] is True


async def test_notify_uses_bot_proxy(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    from app.modules.bot_manager.models import Proxy

    seed = await _seed(maker)
    fake = FakeProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    invoice = await fake.get_invoice(payment.external_id)
    outbox = build_outbox_broker(clean_db)
    async with maker() as session:
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        assert await service.confirm_paid(payment.id, invoice=invoice) is True
        proxy = Proxy(url="http://proxy:8080", url_hash=uuid4().hex, max_bindings=5)
        session.add(proxy)
        await session.flush()
        session.add(
            ShopBot(
                tenant_id=seed.tenant_id,
                telegram_bot_id=777003,
                encrypted_token="123456:TEST-TOKEN",
                token_hash=uuid4().hex,
                proxy_id=proxy.id,
            )
        )
        await session.commit()
    captured: list[tuple[str, str | None]] = []

    class FakeBot:
        session = SimpleNamespace(close=AsyncMock())

        async def send_message(self, chat_id: int, text: str) -> None:
            return None

    def factory(token: str, proxy_url: str | None) -> Any:
        captured.append((token, proxy_url))
        return FakeBot()

    handler = register_billing_consumer(
        RabbitBroker(),
        session_factory=maker,
        bot_factory=factory,
        settings=SimpleNamespace(proxy=SimpleNamespace(tenants_use_proxy=True)),
    )
    await handler({"payment_id": str(payment.id)}, cast("Any", SimpleNamespace(headers={})))
    assert captured and captured[0][1] == "http://proxy:8080"
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_topup_waits_for_a_concurrent_currency_change(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """P8b (BF2 addendum): the currency guard holds ``tenant_settings`` FOR UPDATE; a top-up
    reading the currency FOR SHARE waits for that commit and then books the NEW currency."""
    seed = await _seed(maker)  # currency RUB
    fake = FakeProvider()
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)

    async def topup_in(session: AsyncSession) -> Payment:
        service = TopupService(
            session,
            outbox=build_outbox_broker(cast("Any", session.bind)),
            audit=SqlAuditLogger(),
        )
        return await service.create_topup(seed.tenant_id, seed.customer_id, Decimal("100.00"))

    async with maker() as guard, maker() as payer:
        # Session A - what update_settings does before a currency change: lock the settings row.
        settings = (
            await guard.execute(
                select(TenantSettings)
                .where(TenantSettings.tenant_id == seed.tenant_id)
                .with_for_update()
            )
        ).scalar_one()
        settings.currency = "USD"
        await guard.flush()
        # Session B - the top-up blocks on the shared lock (it must not book the old currency).
        pending = asyncio.create_task(topup_in(payer))
        try:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(pending), 1.0)
            assert fake.created == {}
            await guard.commit()  # the guard commits the new currency
            payment = await asyncio.wait_for(pending, 10)
        finally:
            # A failed assertion must not leave the payer waiting on FOR SHARE while its
            # session closes (secondary errors / a held lock).
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    assert payment.currency == "USD"
    # The seed fee is 1.00 on top: the invoice is 101.00 in the NEW currency.
    assert fake.created[str(payment.id)] == (Decimal("101.00"), "USD")
