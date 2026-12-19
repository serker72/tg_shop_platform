"""Integration tests of CryptoBot top-up + generalized polling (task-01a).

Real commits on the ``clean_db`` engine; the provider is a fake injected via
``topup.build_provider`` (real Crypto Pay calls are forbidden). Covers the
provider-parameterized settings service, fiat fee-on-top create, idempotent
poll confirmation across btcpay+cryptobot, EXPIRED/zombie policies and secrets.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.modules.billing import topup as topup_module
from app.modules.billing.models import Balance, BalanceTransaction, Payment
from app.modules.billing.providers.base import InvoiceData, InvoiceInfo
from app.modules.billing.tasks import poll_pending_payments
from app.modules.billing.topup import PaymentSettingsService, TopupService
from app.modules.bot_manager.models import Customer
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.logging.audit import SqlAuditLogger
from app.shared_kernel.domain.exceptions import DomainError, ValidationError
from app.shared_kernel.infrastructure.outbox import build_outbox_broker, outbox_messages

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.2", "S-III.2")]


class FakeCryptoProvider:
    def __init__(self, status: str = "paid") -> None:
        self.status = status
        self.created: dict[str, tuple[Decimal, str]] = {}
        self.amount_override: Decimal | None = None
        self.currency_override: str | None = None

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        self.created[payment_id] = (amount, currency)
        return InvoiceData(
            external_id=f"cb-{payment_id}", checkout_url="https://t.me/CryptoBot?start=IV1"
        )

    async def get_invoice(self, external_id: str) -> InvoiceInfo:
        payment_id = external_id.removeprefix("cb-")
        amount, currency = self.created.get(payment_id, (Decimal("100.00"), "RUB"))
        normalized = {"active": "PENDING", "paid": "PAID", "expired": "EXPIRED"}[self.status]
        return InvoiceInfo(
            status=normalized,
            amount=self.amount_override if self.amount_override is not None else amount,
            currency=self.currency_override or currency,
            paid_amount=None,
            raw={
                "status": self.status,
                "fiat": currency,
                "amount": str(amount),
                "paid_asset": "USDT",
                "paid_amount": "1.05",
                "paid_fiat_rate": "95.2",
            },
        )


@pytest.fixture
def maker(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


async def _seed(
    maker: async_sessionmaker[AsyncSession],
    *,
    provider: str = "cryptobot",
    enabled: bool = True,
    fee: str = "1.00",
) -> SimpleNamespace:
    async with maker() as session:
        tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        session.add(TenantSettings(tenant_id=tenant.id, currency="RUB", is_store_open=True))
        customer = Customer(tenant_id=tenant.id, telegram_user_id=91001)
        session.add(customer)
        await session.flush()
        await PaymentSettingsService(session).upsert(
            tenant.id,
            provider,
            url=(
                "https://testnet-pay.crypt.bot/api"
                if provider == "cryptobot"
                else "https://btcpay.example"
            ),
            store_id="store1",
            api_key="PLAINTEXT-CB-SECRET",
            fee_percent=Decimal(fee),
            is_enabled=enabled,
        )
        await session.commit()
        return SimpleNamespace(tenant_id=tenant.id, customer_id=customer.id)


async def _create(
    maker: async_sessionmaker[AsyncSession],
    seed: SimpleNamespace,
    fake: FakeCryptoProvider,
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider: str = "cryptobot",
    amount: str = "100.00",
) -> Payment:
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)
    async with maker() as session:
        outbox = build_outbox_broker(cast("Any", session.bind))
        service = TopupService(session, outbox=outbox, audit=SqlAuditLogger())
        return await service.create_topup(
            seed.tenant_id, seed.customer_id, Decimal(amount), provider=provider
        )


async def test_create_cryptobot_topup_fee_on_top(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker, fee="1.00")
    fake = FakeCryptoProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    assert payment.provider == "cryptobot"
    assert payment.status == "PENDING"
    assert payment.external_id == f"cb-{payment.id}"
    assert payment.checkout_url == "https://t.me/CryptoBot?start=IV1"
    assert fake.created[str(payment.id)] == (Decimal("101.00"), "RUB")
    assert payment.amount == Decimal("100.00")


async def test_poll_confirms_cryptobot_idempotent(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeCryptoProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    outbox = build_outbox_broker(clean_db)
    assert await poll_pending_payments(maker, outbox=outbox) == 1
    assert await poll_pending_payments(maker, outbox=outbox) == 0
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID" and row.paid_at is not None
        assert row.raw_payload is not None and row.raw_payload["paid_asset"] == "USDT"
        ledger = (
            await session.scalars(
                select(BalanceTransaction).where(
                    BalanceTransaction.reference == f"payment:{payment.id}"
                )
            )
        ).all()
        assert len(ledger) == 1
        assert ledger[0].amount == Decimal("100.00")
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_poll_serves_btcpay_and_cryptobot(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker, provider="cryptobot")
    async with maker() as session:
        await PaymentSettingsService(session).upsert(
            seed.tenant_id,
            "btcpay",
            url="https://btcpay.example",
            store_id="store1",
            api_key="secret",
            fee_percent=Decimal("0"),
            is_enabled=True,
        )
        await session.commit()
    fakes = {"btcpay": FakeCryptoProvider(), "cryptobot": FakeCryptoProvider()}
    monkeypatch.setattr(
        topup_module, "build_provider", lambda settings, **kw: fakes[settings.provider]
    )
    payments = []
    for provider in ("btcpay", "cryptobot"):
        async with maker() as session:
            service = TopupService(
                session, outbox=build_outbox_broker(clean_db), audit=SqlAuditLogger()
            )
            payments.append(
                await service.create_topup(
                    seed.tenant_id, seed.customer_id, Decimal("100.00"), provider=provider
                )
            )
    outbox = build_outbox_broker(clean_db)
    assert await poll_pending_payments(maker, outbox=outbox) == 2
    async with maker() as session:
        assert await session.scalar(select(Balance.amount)) == Decimal("200.00")
        statuses = (
            await session.scalars(
                select(Payment.status).where(Payment.id.in_([p.id for p in payments]))
            )
        ).all()
        assert sorted(statuses) == ["PAID", "PAID"]
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(
                outbox_messages.c.timer_id.in_([str(p.id) for p in payments])
            )
        )


async def test_cryptobot_expired_via_poll(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeCryptoProvider("expired")
    payment = await _create(maker, seed, fake, monkeypatch)
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 0
    async with maker() as session:
        assert (
            await session.scalar(select(Payment.status).where(Payment.id == payment.id))
            == "EXPIRED"
        )
        assert await session.scalar(select(func.count()).select_from(BalanceTransaction)) == 0


async def test_cryptobot_disabled_blocks_create(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker, enabled=False)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeCryptoProvider())
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(cast("Any", session.bind)), audit=SqlAuditLogger()
        )
        with pytest.raises(DomainError) as exc:
            await service.create_topup(
                seed.tenant_id, seed.customer_id, Decimal("100.00"), provider="cryptobot"
            )
        assert exc.value.code == "topup_disabled"


async def test_cryptobot_zombie_placeholder_ttl_no_http(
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
            provider="cryptobot",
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
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 0
    async with maker() as session:
        assert (
            await session.scalar(select(Payment.status).where(Payment.id == zombie_id)) == "FAILED"
        )


async def test_cryptobot_secret_encrypted_at_rest(
    maker: async_sessionmaker[AsyncSession], clean_db: AsyncEngine
) -> None:
    seed = await _seed(maker)
    async with clean_db.connect() as conn:
        raw = await conn.scalar(
            text(
                "SELECT api_key FROM tenant_payment_settings "
                "WHERE tenant_id = :tid AND provider = 'cryptobot'"
            ),
            {"tid": seed.tenant_id},
        )
    assert raw is not None
    assert "PLAINTEXT-CB-SECRET" not in raw
    assert raw.startswith("gAAAA")
    async with maker() as session:
        row = await PaymentSettingsService(session).get(seed.tenant_id, "cryptobot")
        assert row is not None and row.api_key == "PLAINTEXT-CB-SECRET"


async def test_settings_service_provider_isolation(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    seed = await _seed(maker, provider="cryptobot")
    async with maker() as session:
        service = PaymentSettingsService(session)
        await service.upsert(
            seed.tenant_id,
            "btcpay",
            url="https://btcpay.example",
            store_id="store1",
            api_key="secret",
            fee_percent=Decimal("0"),
            is_enabled=True,
        )
        btcpay = await service.get(seed.tenant_id, "btcpay")
        cryptobot = await service.get(seed.tenant_id, "cryptobot")
        assert btcpay is not None and cryptobot is not None
        assert btcpay.url == "https://btcpay.example"
        assert cryptobot.url == "https://testnet-pay.crypt.bot/api"
        enabled = await service.list_enabled(seed.tenant_id)
        assert sorted(row.provider for row in enabled) == ["btcpay", "cryptobot"]
        await service.upsert(seed.tenant_id, "cryptobot", is_enabled=False)
        enabled = await service.list_enabled(seed.tenant_id)
        assert [row.provider for row in enabled] == ["btcpay"]


async def test_expired_paid_exact_match_auto_credit(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """B1-A (fix-1 TP6): cryptobot EXPIRED + paid + exact match -> EXPIRED->PAID."""
    seed = await _seed(maker)
    fake = FakeCryptoProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db), audit=SqlAuditLogger()
        )
        assert await service.mark_final(payment.id, "EXPIRED")
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 1
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID" and row.paid_at is not None
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        ledger = (
            await session.scalars(
                select(BalanceTransaction).where(
                    BalanceTransaction.reference == f"payment:{payment.id}"
                )
            )
        ).all()
        assert len(ledger) == 1 and ledger[0].amount == Decimal("100.00")
    # fix-2: a second REAL poll pass over the same payment must not credit again
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 0
    async with maker() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BalanceTransaction)
                .where(BalanceTransaction.reference == f"payment:{payment.id}")
            )
        ) == 1
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(payment.id))
        )


async def test_expired_paid_mismatch_no_credit(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B1-A mismatch: warning + raw snapshot for manual review, never credits."""
    seed = await _seed(maker)
    fake = FakeCryptoProvider()
    payment = await _create(maker, seed, fake, monkeypatch)
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db), audit=SqlAuditLogger()
        )
        assert await service.mark_final(payment.id, "EXPIRED")
    fake.amount_override = Decimal("1.00")
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 0
    # fix-2: the warning event name and payment_id are asserted explicitly
    # (structlog renders to stdout in the integration stack, not stdlib logging)
    captured = capsys.readouterr()
    assert "topup_cryptobot_paid_late_mismatch" in captured.out
    assert str(payment.id) in captured.out
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "EXPIRED"
        assert row.raw_payload is not None and row.raw_payload["status"] == "paid"
        assert await session.scalar(select(func.count()).select_from(BalanceTransaction)) == 0
        assert await session.scalar(select(Balance.amount)) is None
        first_updated_at = row.updated_at
    # fix-2: re-polling the SAME snapshot is an idempotent skip - updated_at
    # must not drift, so the 25h EXPIRED re-poll window keeps its anchor.
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 0
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.updated_at == first_updated_at
        assert row.status == "EXPIRED"


async def test_upsert_cryptobot_url_allowlist(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """fix-1 TP3: https + official hosts only; btcpay URLs stay unrestricted."""
    seed = await _seed(maker)
    async with maker() as session:
        service = PaymentSettingsService(session)
        for bad in ("http://pay.crypt.bot/api", "https://evil.example/api"):
            with pytest.raises(ValidationError) as exc:
                await service.upsert(seed.tenant_id, "cryptobot", url=bad)
            assert exc.value.code == "invalid_url"
        row = await service.upsert(
            seed.tenant_id, "cryptobot", url="https://testnet-pay.crypt.bot/api"
        )
        assert row.url == "https://testnet-pay.crypt.bot/api"
        row = await service.upsert(
            seed.tenant_id, "btcpay", url="http://any.example", store_id="s", api_key="k"
        )
        assert row.url == "http://any.example"
