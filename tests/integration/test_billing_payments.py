"""Integration tests of BTCPay top-up (task-09 + fix-wave, R-III.2/R6).

Real commits on the ``clean_db`` engine; the provider is a fake (real BTCPay
calls are forbidden). Covers idempotent PAID confirmation, invoice verification
(D3), PaidLate/PaidPartial (D5), currency drift (D11), TTL/rejected-streak (D7),
atomicity with the outbox, customer scope (D13), the store gate (D10), the
HTTP-fail policy (D15), encrypted secrets and the D4 notification consumer.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from faststream.rabbit import RabbitBroker
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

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

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.2", "R6")]


class FakeProvider:
    def __init__(self, status: str = "Settled") -> None:
        self.status = status
        self.additional: str | None = None
        self.amount_override: Decimal | None = None
        self.currency_override: str | None = None
        self.reject = False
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
        return InvoiceInfo(
            status=normalized,
            amount=self.amount_override if self.amount_override is not None else amount,
            currency=self.currency_override or currency,
            additional_status=self.additional,
            paid_amount=amount,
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
