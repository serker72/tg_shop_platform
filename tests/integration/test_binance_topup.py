"""Integration tests of the Binance top-up flow (task-01b + fix-1, mocks only).

Real commits on ``clean_db`` through a REAL async_sessionmaker wiring (the
_Factory stub is gone - fix-1 TP1); the provider is a fake (real SAPI calls
are forbidden - testnet.binance.vision has no /sapi/*). Covers the unique
amount tail + collision retry, the GLOBAL txid claim (FOR UPDATE), exact-match
verification, binance_late, hisrec statuses, the quote TTL, address cache +
rotation, partial UNIQUE indexes on real PG, encrypted platform secrets,
superuser-only platform settings and the client requisites/txid flow.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram import Dispatcher
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.modules.billing import topup as topup_module
from app.modules.billing.models import Balance, BalanceTransaction, Payment, TenantPaymentSettings
from app.modules.billing.presentation.tg_master import platform as binance_platform
from app.modules.billing.providers.base import InvoiceInfo, ProviderRejectedError
from app.modules.billing.tasks import poll_pending_payments
from app.modules.billing.topup import (
    BinancePlatformService,
    BinanceTopupService,
    PaymentSettingsService,
    TopupService,
)
from app.modules.bot_manager.models import Customer
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.models import AuditLog
from app.modules.storefront.presentation.tg_client.catalog import build_catalog_router
from app.modules.storefront.presentation.tg_client.keyboards import SF_TOPUP_CALLBACK
from app.modules.storefront.presentation.tg_client.router import build_client_router
from app.shared_kernel.domain.exceptions import DomainError, ValidationError
from app.shared_kernel.infrastructure.outbox import build_outbox_broker, outbox_messages

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.2", "S-III.2")]

USER = User(id=91001, is_bot=False, first_name="buyer", language_code="ru")
PRIVATE = Chat(id=USER.id, type="private")
BOT_ID = uuid4()


class FakeBinance:
    """Mock of the platform Binance account (no real API calls)."""

    def __init__(self, price: str = "100000", memo: str = "") -> None:
        self.price = Decimal(price)
        self.address = "ACC-ADDR"
        self.memo = memo
        self.records: dict[str, dict[str, Any]] = {}
        self.address_calls = 0

    async def get_price(self, coin: str) -> Decimal:
        return self.price

    async def get_deposit_address(self, coin: str, network: str) -> dict[str, Any]:
        self.address_calls += 1
        return {"address": self.address, "tag": self.memo}

    async def find_deposit(self, txid: str) -> dict[str, Any] | None:
        # the real hisrec txId filter is case-insensitive for hex txids
        # (W3-fix2 I3: submit normalizes to lower before the API call)
        for key, record in self.records.items():
            if key.lower() == txid.lower():
                return record
        return None

    async def get_invoice(self, external_id: str) -> InvoiceInfo:
        record = next(
            (v for k, v in self.records.items() if k.lower() == external_id.lower()),
            None,
        )
        if record is None:
            raise ProviderRejectedError("Binance deposit not found")
        normalized = {
            0: "PENDING",
            1: "PAID",
            2: "FAILED",
            6: "PAID",
            7: "FAILED",
            8: "FAILED",
        }.get(int(record["status"]), "PENDING")
        return InvoiceInfo(status=normalized, raw=record)


def _record(payment: Payment, txid: str, status: int = 1, **extra: Any) -> dict[str, Any]:
    return {
        "txId": txid,
        "coin": payment.coin,
        "amount": str(payment.crypto_amount),
        "address": "ACC-ADDR",
        "status": status,
        **extra,
    }


@pytest.fixture
def maker(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


async def _seed(maker: async_sessionmaker[AsyncSession], *, fee: str = "0") -> SimpleNamespace:
    async with maker() as session:
        tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        session.add(TenantSettings(tenant_id=tenant.id, currency="RUB", is_store_open=True))
        customer = Customer(tenant_id=tenant.id, telegram_user_id=USER.id)
        session.add(customer)
        await session.flush()
        await PaymentSettingsService(session).upsert(
            tenant.id, "binance", fee_percent=Decimal(fee), is_enabled=True
        )
        await BinancePlatformService(session).upsert(
            api_key="PLATFORM-KEY",
            api_secret="PLATFORM-SECRET",
            is_enabled=True,
            fiat_rates={"RUB": "1", "EUR": "1"},
        )
        await session.commit()
        return SimpleNamespace(tenant_id=tenant.id, customer_id=customer.id)


async def _deposit(
    maker: async_sessionmaker[AsyncSession],
    seed: SimpleNamespace,
    fake: FakeBinance,
    monkeypatch: pytest.MonkeyPatch,
    *,
    amount: str = "100.00",
    coin: str = "BTC",
) -> Payment:
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)
    async with maker() as session:
        service = BinanceTopupService(
            session, outbox=build_outbox_broker(cast("Any", session.bind)), audit=SqlAuditLogger()
        )
        return await service.create_deposit(
            seed.tenant_id, seed.customer_id, Decimal(amount), coin, provider=fake
        )


async def _submit(
    maker: async_sessionmaker[AsyncSession],
    seed: SimpleNamespace,
    payment: Payment,
    fake: FakeBinance,
    txid: str,
) -> str:
    async with maker() as session:
        service = BinanceTopupService(
            session, outbox=build_outbox_broker(cast("Any", session.bind)), audit=SqlAuditLogger()
        )
        return await service.submit_txid(
            seed.tenant_id, seed.customer_id, payment.id, txid, provider=fake
        )


async def _cleanup_outbox(clean_db: AsyncEngine, *payment_ids: UUID) -> None:
    async with clean_db.begin() as conn:
        await conn.execute(
            outbox_messages.delete().where(
                outbox_messages.c.timer_id.in_([str(pid) for pid in payment_ids])
            )
        )


async def test_create_deposit_tail_and_requisites(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    assert payment.provider == "binance" and payment.status == "PENDING"
    assert payment.coin == "BTC" and payment.network == "BTC"
    assert payment.crypto_amount == Decimal("0.00100000")
    assert payment.external_id.startswith("pending:")
    assert payment.raw_payload is not None
    assert payment.raw_payload["address"] == "ACC-ADDR"
    assert payment.raw_payload["quote_ttl_minutes"] == 60


async def test_tail_unique_among_pending(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    first = await _deposit(maker, seed, fake, monkeypatch)
    second = await _deposit(maker, seed, fake, monkeypatch)
    assert first.crypto_amount != second.crypto_amount


async def test_tail_collision_retry_real_wiring(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """fix-1 TP1: concurrent creates on REAL sessions hit the partial UNIQUE
    and the IntegrityError retry works (no begin() wrapper breaking rollback)."""
    seed = await _seed(maker)
    fake = FakeBinance()
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)

    async def _one() -> Payment:
        async with maker() as session:
            service = BinanceTopupService(
                session,
                outbox=build_outbox_broker(cast("Any", session.bind)),
                audit=SqlAuditLogger(),
            )
            return await service.create_deposit(
                seed.tenant_id, seed.customer_id, Decimal("100.00"), "BTC", provider=fake
            )

    first, second = await asyncio.gather(_one(), _one())
    assert first.crypto_amount != second.crypto_amount
    assert first.status == second.status == "PENDING"


async def test_txid_claim_and_credit(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["tx1"] = _record(payment, "tx1")
    assert await _submit(maker, seed, payment, fake, "tx1") == "paid"
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID" and row.external_id == "tx1"
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        ledger = (
            await session.scalars(
                select(BalanceTransaction).where(
                    BalanceTransaction.reference == f"payment:{payment.id}"
                )
            )
        ).all()
        assert len(ledger) == 1 and ledger[0].amount == Decimal("100.00")
    await _cleanup_outbox(clean_db, payment.id)


async def test_parallel_submit_single_credit(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """fix-1 TP3: two concurrent submits of the same txid (double-click across
    workers) - exactly ONE credit; the loser gets already_credited (W3: the
    same txid already credited) or already_used/pending."""
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txg"] = _record(payment, "txg")

    async def _one() -> str:
        async with maker() as session:
            service = BinanceTopupService(
                session,
                outbox=build_outbox_broker(cast("Any", session.bind)),
                audit=SqlAuditLogger(),
            )
            return await service.submit_txid(
                seed.tenant_id, seed.customer_id, payment.id, "txg", provider=fake
            )

    results = await asyncio.gather(_one(), _one())
    assert results.count("paid") == 1
    assert all(r in ("paid", "already_credited", "already_used", "pending") for r in results)
    async with maker() as session:
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BalanceTransaction)
                .where(BalanceTransaction.reference == f"payment:{payment.id}")
            )
        ) == 1
    await _cleanup_outbox(clean_db, payment.id)


async def test_submit_lost_claim_paid_shows_credited(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """W3 cosmetic (01b): the loser of a parallel claim sees the CREDITED
    status for the same txid, not 'already used' / 'awaiting confirmations'."""
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txw"] = _record(payment, "txw")
    winner_fake = FakeBinance()
    winner_fake.records["txw"] = dict(fake.records["txw"])
    original_find = fake.find_deposit

    async def _racing_find(txid: str) -> dict[str, Any] | None:
        # a parallel winner credits the SAME payment while our hisrec runs
        async with maker() as session:
            service = BinanceTopupService(
                session,
                outbox=build_outbox_broker(cast("Any", session.bind)),
                audit=SqlAuditLogger(),
            )
            assert (
                await service.submit_txid(
                    seed.tenant_id, seed.customer_id, payment.id, txid, provider=winner_fake
                )
                == "paid"
            )
        return await original_find(txid)

    monkeypatch.setattr(fake, "find_deposit", _racing_find)
    assert await _submit(maker, seed, payment, fake, "txw") == "already_credited"
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID"
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BalanceTransaction)
                .where(BalanceTransaction.reference == f"payment:{payment.id}")
            )
        ) == 1
    await _cleanup_outbox(clean_db, payment.id)


async def test_submit_confirm_refused_paid_not_pending(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """W3 cosmetic (01b): claim won, but confirm_paid refuses because a winner
    already credited the payment - the answer is 'already_credited', never
    'pending' (awaiting confirmations)."""
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txl"] = _record(payment, "txl")
    async with maker() as session:
        service = BinanceTopupService(
            session,
            outbox=build_outbox_broker(cast("Any", session.bind)),
            audit=SqlAuditLogger(),
        )

        original_confirm = service._topup.confirm_paid

        async def _late_winner(payment_id: UUID, *, invoice: InvoiceInfo) -> bool:
            async with maker() as other:
                winner = TopupService(
                    other,
                    outbox=build_outbox_broker(cast("Any", other.bind)),
                    audit=SqlAuditLogger(),
                )
                assert await winner.confirm_paid(payment_id, invoice=invoice)
            # the REAL confirm_paid now refuses (already PAID) and refreshes
            # the identity map via populate_existing - exactly like production
            return await original_confirm(payment_id, invoice=invoice)

        monkeypatch.setattr(service._topup, "confirm_paid", _late_winner)
        result = await service.submit_txid(
            seed.tenant_id, seed.customer_id, payment.id, "txl", provider=fake
        )
    assert result == "already_credited"
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID"
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BalanceTransaction)
                .where(BalanceTransaction.reference == f"payment:{payment.id}")
            )
        ) == 1
    await _cleanup_outbox(clean_db, payment.id)


async def test_resubmit_paid_same_txid_shows_credited(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """W3-fix F1/S6: a SEQUENTIAL resubmit of the already-credited txid (any
    case) shows the credited status, consistent with the parallel loser."""
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txr"] = _record(payment, "txr")
    assert await _submit(maker, seed, payment, fake, "txr") == "paid"
    assert await _submit(maker, seed, payment, fake, "txr") == "already_credited"
    assert await _submit(maker, seed, payment, fake, "TXR") == "already_credited"
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID"
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BalanceTransaction)
                .where(BalanceTransaction.reference == f"payment:{payment.id}")
            )
        ) == 1
    await _cleanup_outbox(clean_db, payment.id)


async def test_txid_case_normalized_single_claim(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """W3-fix2 I3: the same txid in different case normalizes to ONE canonical
    claim - exactly one credit even under a parallel double submit."""
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txc"] = _record(payment, "txc")

    async def _one(tx: str) -> str:
        async with maker() as session:
            service = BinanceTopupService(
                session,
                outbox=build_outbox_broker(cast("Any", session.bind)),
                audit=SqlAuditLogger(),
            )
            return await service.submit_txid(
                seed.tenant_id, seed.customer_id, payment.id, tx, provider=fake
            )

    results = await asyncio.gather(_one("txc"), _one("TXC"))
    assert results.count("paid") == 1
    assert all(r in ("paid", "already_credited", "already_used") for r in results)
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID" and row.external_id == "txc"
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BalanceTransaction)
                .where(BalanceTransaction.reference == f"payment:{payment.id}")
            )
        ) == 1
    await _cleanup_outbox(clean_db, payment.id)


async def test_duplicate_txid_second_tenant_rejected(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed_a = await _seed(maker)
    seed_b = await _seed(maker)
    fake = FakeBinance()
    pay_a = await _deposit(maker, seed_a, fake, monkeypatch)
    fake.records["tx1"] = _record(pay_a, "tx1")
    assert await _submit(maker, seed_a, pay_a, fake, "tx1") == "paid"
    pay_b = await _deposit(maker, seed_b, fake, monkeypatch)
    assert pay_b.crypto_amount == pay_a.crypto_amount
    assert await _submit(maker, seed_b, pay_b, fake, "tx1") == "already_used"
    async with maker() as session:
        row_b = await session.get(Payment, pay_b.id)
        assert row_b is not None and row_b.status == "PENDING"
        assert (
            await session.scalar(
                select(Balance.amount).where(Balance.tenant_id == seed_b.tenant_id)
            )
            is None
        )
    await _cleanup_outbox(clean_db, pay_a.id)


async def test_amount_mismatch_rejected(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["tx2"] = _record(payment, "tx2", amount="0.5")
    assert await _submit(maker, seed, payment, fake, "tx2") == "mismatch"
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PENDING"
        assert row.external_id.startswith("pending:")
        assert await session.scalar(select(func.count()).select_from(BalanceTransaction)) == 0


async def test_txid_other_coin_mismatch(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txc"] = _record(payment, "txc", coin="ETH")
    assert await _submit(maker, seed, payment, fake, "txc") == "mismatch"


async def test_unknown_hisrec_status_waits(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txu"] = _record(payment, "txu", status=99)
    assert await _submit(maker, seed, payment, fake, "txu") == "pending"


@pytest.mark.parametrize("status", [2, 7, 8])
async def test_hisrec_refusal_statuses(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txr"] = _record(payment, "txr", status=status)
    assert await _submit(maker, seed, payment, fake, "txr") == "failed"
    async with maker() as session:
        assert (
            await session.scalar(select(Payment.status).where(Payment.id == payment.id)) == "FAILED"
        )


async def test_status_pending_then_poll_paid(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txp"] = _record(payment, "txp", status=0)
    assert await _submit(maker, seed, payment, fake, "txp") == "pending"
    fake.records["txp"]["status"] = 6
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 1
    async with maker() as session:
        assert (
            await session.scalar(select(Payment.status).where(Payment.id == payment.id)) == "PAID"
        )
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    await _cleanup_outbox(clean_db, payment.id)


async def test_binance_late_credit(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    """fix-1 TP7: EXPIRED binance + claimed txid + exact hisrec match -> PAID."""
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txl"] = _record(payment, "txl", status=0)
    assert await _submit(maker, seed, payment, fake, "txl") == "pending"
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db), audit=SqlAuditLogger()
        )
        assert await service.mark_final(payment.id, "EXPIRED")
    fake.records["txl"]["status"] = 1
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 1
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PAID"
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    await _cleanup_outbox(clean_db, payment.id)


async def test_binance_late_mismatch_no_credit(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    fake.records["txm"] = _record(payment, "txm", status=0)
    assert await _submit(maker, seed, payment, fake, "txm") == "pending"
    async with maker() as session:
        service = TopupService(
            session, outbox=build_outbox_broker(clean_db), audit=SqlAuditLogger()
        )
        assert await service.mark_final(payment.id, "EXPIRED")
    fake.records["txm"]["amount"] = "0.5"
    fake.records["txm"]["status"] = 1
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 0
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "EXPIRED"
        assert row.raw_payload is not None and row.raw_payload["status"] == 1
        assert await session.scalar(select(func.count()).select_from(BalanceTransaction)) == 0


async def test_platform_off_poll_is_transient(
    maker: async_sessionmaker[AsyncSession], clean_db: AsyncEngine
) -> None:
    """fix-1 TP4: platform off -> Unavailable, no streak/FAILED for claimed txid."""
    seed = await _seed(maker)
    fake = FakeBinance()
    async with maker() as session:
        service = BinanceTopupService(
            session, outbox=build_outbox_broker(clean_db), audit=SqlAuditLogger()
        )
        payment = await service.create_deposit(
            seed.tenant_id, seed.customer_id, Decimal("100.00"), "BTC", provider=fake
        )
    fake.records["txo"] = _record(payment, "txo", status=0)
    assert await _submit(maker, seed, payment, fake, "txo") == "pending"
    async with maker() as session:
        await BinancePlatformService(session).upsert(is_enabled=False)
    # REAL build_provider (no monkeypatch): keys off -> ProviderUnavailableError
    for _ in range(6):
        assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 0
    async with maker() as session:
        row = await session.get(Payment, payment.id)
        assert row is not None and row.status == "PENDING"
        assert not (row.raw_payload or {}).get("rejected_streak")


async def test_address_cache_and_rotation(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """fix-1 TP6: cache hit avoids the API; a hisrec address mismatch rotates it."""
    seed = await _seed(maker)
    fake = FakeBinance()
    first = await _deposit(maker, seed, fake, monkeypatch)
    assert fake.address_calls == 1
    second = await _deposit(maker, seed, fake, monkeypatch)
    assert fake.address_calls == 1  # served from the JSONB cache
    assert second.raw_payload is not None and second.raw_payload["address"] == "ACC-ADDR"
    fake.records["txrot"] = _record(first, "txrot", address="NEW-ADDR")
    assert await _submit(maker, seed, first, fake, "txrot") == "mismatch"
    async with maker() as session:
        platform = await BinancePlatformService(session).get()
        assert platform is not None
        assert "BTC:BTC" not in (platform.address_cache or {})
    fake.address = "NEW-ADDR"
    third = await _deposit(maker, seed, fake, monkeypatch)
    assert fake.address_calls == 2  # refetched after invalidation
    assert third.raw_payload is not None and third.raw_payload["address"] == "NEW-ADDR"


async def test_quote_ttl_expired_via_poll(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)

    def _no_http(settings: Any, **kw: Any) -> Any:
        raise AssertionError("HTTP must not be called for an expired quote")

    monkeypatch.setattr(topup_module, "build_provider", _no_http)
    async with maker() as session:
        await session.execute(
            update(Payment)
            .where(Payment.id == payment.id)
            .values(created_at=datetime.now(UTC) - timedelta(minutes=61))
        )
        await session.commit()
    assert await poll_pending_payments(maker, outbox=build_outbox_broker(clean_db)) == 0
    async with maker() as session:
        assert (
            await session.scalar(select(Payment.status).where(Payment.id == payment.id))
            == "EXPIRED"
        )


async def test_xlm_empty_memo_refused(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance(memo="")
    with pytest.raises(DomainError) as exc:
        await _deposit(maker, seed, fake, monkeypatch, coin="XLM")
    assert exc.value.code == "topup_disabled"


async def test_overflow_and_zero_precision_guards(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    with pytest.raises(DomainError) as exc:
        await _deposit(maker, seed, FakeBinance(price="0.000000000000000001"), monkeypatch)
    assert exc.value.code == "invalid_amount"
    with pytest.raises(DomainError) as exc2:
        await _deposit(maker, seed, FakeBinance(price="1e30"), monkeypatch)
    assert exc2.value.code == "invalid_amount"


async def test_schema_partial_indexes(clean_db: AsyncEngine) -> None:
    """The claim/tail indexes + platform table parity on real PG (fix-1 TP8)."""
    async with clean_db.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE c.relname IN ('uq_payments_binance_txid', "
                    "'uq_payments_binance_pending_tail')"
                )
            )
        ).all()
        cols = (
            (
                await conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'platform_payment_settings'"
                    )
                )
            )
            .scalars()
            .all()
        )
        uq = await conn.scalar(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'uq_platform_payment_settings_provider'"
            )
        )
    defs = {str(name): str(definition) for name, definition in rows}
    assert "UNIQUE" in defs["uq_payments_binance_txid"]
    assert "(provider, external_id)" in defs["uq_payments_binance_txid"]
    assert "WHERE (provider = 'binance'::text)" in defs["uq_payments_binance_txid"]
    assert "UNIQUE" in defs["uq_payments_binance_pending_tail"]
    assert "(coin, crypto_amount)" in defs["uq_payments_binance_pending_tail"]
    assert "provider = 'binance'::text" in defs["uq_payments_binance_pending_tail"]
    assert "status = 'PENDING'::text" in defs["uq_payments_binance_pending_tail"]
    assert {"fiat_rates", "address_cache", "api_key", "api_secret", "is_enabled"} <= set(cols)
    assert uq is not None and "UNIQUE (provider)" in str(uq)


async def test_platform_secrets_encrypted(
    maker: async_sessionmaker[AsyncSession], clean_db: AsyncEngine
) -> None:
    await _seed(maker)
    async with clean_db.connect() as conn:
        raw = await conn.scalar(text("SELECT api_secret FROM platform_payment_settings"))
    assert raw is not None
    assert "PLATFORM-SECRET" not in raw and raw.startswith("gAAAA")
    async with maker() as session:
        row = await BinancePlatformService(session).get()
        assert row is not None and row.api_secret == "PLATFORM-SECRET"


async def test_platform_settings_superuser_only(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = BinancePlatformService(session)
    manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock())

    async def _resolve(manager: Any, cls: Any) -> Any:
        return service

    monkeypatch.setattr(binance_platform, "resolve", _resolve)
    monkeypatch.setattr(
        binance_platform, "snapshot_of", lambda m: SimpleNamespace(is_superuser=False)
    )
    data = await binance_platform.menu_getter(manager)
    assert data["can_edit"] is False
    await binance_platform.on_toggle(None, None, manager)
    # fix-1 TP7/TP10: non-superuser key/secret/rate handlers write nothing;
    # secret messages are deleted in finally even on the denied path.
    message = AsyncMock()
    await binance_platform.on_key(message, None, manager, "K2")
    await binance_platform.on_secret(message, None, manager, "S2")
    await binance_platform.on_rub(message, None, manager, "90")
    await binance_platform.on_eur(message, None, manager, "0.9")
    assert await service.get() is None
    assert message.delete.await_count == 2
    monkeypatch.setattr(
        binance_platform, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
    )
    await service.upsert(api_key="K", api_secret="S")
    await binance_platform.on_toggle(None, None, manager)
    row = await service.get()
    assert row is not None and row.is_enabled is True


def _dispatcher(maker: async_sessionmaker[AsyncSession], redis: Any = None) -> Dispatcher:
    dispatcher = Dispatcher(disable_fsm=True)
    factory = cast(Any, maker)
    dispatcher.include_router(build_client_router(factory, None, default_timezone="UTC"))
    dispatcher.include_router(build_catalog_router(factory, None, redis=redis))
    return dispatcher


async def _feed(dispatcher: Dispatcher, bot: Any, data: str, tenant_id: UUID) -> None:
    message = Message(
        message_id=1, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text="экран"
    )
    update_obj = Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb", from_user=USER, chat_instance="ci", data=data, message=message
        ),
    )
    await dispatcher.feed_update(
        bot, update_obj, bot_id=BOT_ID, telegram_bot_id=777001, tenant_id=tenant_id
    )


async def _feed_text(dispatcher: Dispatcher, bot: Any, text_value: str, tenant_id: UUID) -> None:
    message = Message(
        message_id=3, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text=text_value
    )
    update_obj = Update(update_id=3, message=message)
    await dispatcher.feed_update(
        bot, update_obj, bot_id=BOT_ID, telegram_bot_id=777001, tenant_id=tenant_id
    )


def _only(bot: Any, cls: type) -> list[Any]:
    return [
        call.args[0] for call in bot.await_args_list if call.args and isinstance(call.args[0], cls)
    ]


async def test_client_flow_requisites_warning_memo_txid(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    redis_client: Any,
    clean_db: AsyncEngine,
) -> None:
    """REAL session_factory wiring (fix-1 TP1): the whole client flow."""
    seed = await _seed(maker)
    fake = FakeBinance(price="100", memo="MEMO1")
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: fake)
    dispatcher, bot = _dispatcher(maker, redis_client), AsyncMock()

    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits and "Выберите сумму пополнения" in edits[-1].text

    await _feed(dispatcher, bot, "sf:topupamt:binance:100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Выберите монету" in sends[-1].text

    await _feed(dispatcher, bot, "sf:topupcoin:XLM:100", seed.tenant_id)
    sends = _only(bot, SendMessage)
    requisites = sends[-1].text
    assert "РОВНО" in requisites
    assert "Учитывайте комиссию на стороне отправителя" in requisites
    assert "ТОЧНОМ" in requisites
    assert "Memo (обязательно): MEMO1" in requisites
    assert "ACC-ADDR" in requisites and "Stellar" in requisites
    assert "USDT" in requisites
    async with maker() as session:
        payment = (await session.scalars(select(Payment))).one()
    assert payment.coin == "XLM" and payment.network == "XLM"
    button = sends[-1].reply_markup.inline_keyboard[0][0]
    assert button.callback_data == f"sf:topuptxid:{payment.id.hex}"
    assert len(button.callback_data.encode()) <= 64

    await _feed(dispatcher, bot, f"sf:topuptxid:{payment.id.hex}", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Введите txid" in sends[-1].text
    fake.records["txX"] = _record(payment, "txX")
    await _feed_text(dispatcher, bot, "txX", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "Баланс пополнен" in sends[-1].text
    async with maker() as session:
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    await _cleanup_outbox(clean_db, payment.id)


async def test_txid_marker_restored_when_not_found(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    redis_client: Any,
) -> None:
    """fix-1 TP10: a consumed GETDEL marker is restored on not_found_tx."""
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    dispatcher, bot = _dispatcher(maker, redis_client), AsyncMock()
    await _feed(dispatcher, bot, f"sf:topuptxid:{payment.id.hex}", seed.tenant_id)
    await _feed_text(dispatcher, bot, "txunknown", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "пока не найдена" in sends[-1].text
    assert await redis_client.exists(f"topup:txid:{BOT_ID}:{seed.customer_id}") == 1


async def test_rate_missing_hides_gateway_button(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    async with maker() as session:
        await BinancePlatformService(session).upsert(fiat_rates=None)
    monkeypatch.setattr(topup_module, "build_provider", lambda settings, **kw: FakeBinance())
    dispatcher, bot = _dispatcher(maker), AsyncMock()
    await _feed(dispatcher, bot, SF_TOPUP_CALLBACK, seed.tenant_id)
    edits = _only(bot, EditMessageText)
    assert edits
    buttons = [
        button.callback_data for row in edits[-1].reply_markup.inline_keyboard for button in row
    ]
    assert not any("binance" in (data or "") for data in buttons)


async def test_rub_rate_ledger_credits_fiat(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    async with maker() as session:
        await BinancePlatformService(session).upsert(fiat_rates={"RUB": "100", "EUR": "1"})
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    assert payment.crypto_amount == Decimal("0.00001000")
    assert payment.raw_payload is not None
    assert payment.raw_payload["usdt_amount"] == "1.000000"
    assert payment.raw_payload["fiat_rate"] == "100"
    fake.records["txr"] = _record(payment, "txr")
    assert await _submit(maker, seed, payment, fake, "txr") == "paid"
    async with maker() as session:
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
        ledger = (
            await session.scalars(
                select(BalanceTransaction).where(
                    BalanceTransaction.reference == f"payment:{payment.id}"
                )
            )
        ).all()
        assert len(ledger) == 1
        assert ledger[0].amount == Decimal("100.00") and ledger[0].currency == "RUB"
    await _cleanup_outbox(clean_db, payment.id)


async def test_rate_missing_blocks_create(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    async with maker() as session:
        await BinancePlatformService(session).upsert(fiat_rates=None)
    fake = FakeBinance()
    with pytest.raises(DomainError) as exc:
        await _deposit(maker, seed, fake, monkeypatch)
    assert exc.value.code == "topup_disabled"


async def test_rate_change_after_create_credits_frozen_fiat(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    clean_db: AsyncEngine,
) -> None:
    seed = await _seed(maker)
    async with maker() as session:
        await BinancePlatformService(session).upsert(fiat_rates={"RUB": "100"})
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    async with maker() as session:
        await BinancePlatformService(session).upsert(fiat_rates={"RUB": "200"})
    fake.records["txf"] = _record(payment, "txf")
    assert await _submit(maker, seed, payment, fake, "txf") == "paid"
    async with maker() as session:
        assert await session.scalar(select(Balance.amount)) == Decimal("100.00")
    await _cleanup_outbox(clean_db, payment.id)


async def test_rate_update_audit_and_validation(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _seed(maker)
    async with maker() as session:
        service = BinancePlatformService(session)
        await service.set_fiat_rate("RUB", Decimal("95.5"), actor=777)
        with pytest.raises(ValidationError):
            await service.set_fiat_rate("RUB", Decimal("0"), actor=777)
        with pytest.raises(ValidationError):
            await service.set_fiat_rate("RUB", Decimal("NaN"), actor=777)
    async with maker() as session:
        row = await BinancePlatformService(session).get()
        assert row is not None and row.fiat_rates == {"RUB": "95.5", "EUR": "1"}
        audit = (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "binance_fiat_rates_update")
            )
        ).all()
        assert len(audit) == 1
        assert audit[0].actor_id == 777
        assert audit[0].payload == {"currency": "RUB", "rate": "95.5"}


async def test_usdt_tail_coarse_step(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed(maker)
    fake = FakeBinance(price="1")
    first = await _deposit(maker, seed, fake, monkeypatch, coin="USDT")
    second = await _deposit(maker, seed, fake, monkeypatch, coin="USDT")
    assert first.crypto_amount == Decimal("100.000000")
    assert second.crypto_amount == Decimal("100.000001")
    assert first.crypto_amount.as_tuple().exponent == -6


async def test_txid_marker_restored_when_settings_missing(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    redis_client: Any,
) -> None:
    """fix-2: the settings-is-None path must not eat the consumed GETDEL marker."""
    seed = await _seed(maker)
    fake = FakeBinance()
    payment = await _deposit(maker, seed, fake, monkeypatch)
    async with maker() as session:
        await session.execute(
            delete(TenantPaymentSettings).where(
                TenantPaymentSettings.tenant_id == seed.tenant_id,
                TenantPaymentSettings.provider == "binance",
            )
        )
        await session.commit()
    dispatcher, bot = _dispatcher(maker, redis_client), AsyncMock()
    await _feed(dispatcher, bot, f"sf:topuptxid:{payment.id.hex}", seed.tenant_id)
    await _feed_text(dispatcher, bot, "tx-any", seed.tenant_id)
    sends = _only(bot, SendMessage)
    assert sends and "недоступно" in sends[-1].text
    key = f"topup:txid:{BOT_ID}:{seed.customer_id}"
    assert await redis_client.exists(key) == 1
    await redis_client.delete(key)
