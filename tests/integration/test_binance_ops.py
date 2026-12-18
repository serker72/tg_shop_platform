"""Integration tests of Owner-only Binance operations (task-01c, mocks only).

Real commits on clean_db; the provider is a fake (real SAPI calls forbidden).
Covers: non-Owner rejected on EVERY action (direct handler calls = forged
callbacks), allowlist enforcement, the PK guard under a parallel double click
(gather), audit rows with correct fields and no secrets, allowlist CRUD and
the partial schema on real PG.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.types import Message
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.modules.billing.binance_ops import BinanceOpsService
from app.modules.billing.models import BinanceOperation, WithdrawAddress
from app.modules.billing.presentation.tg_master import platform_ops
from app.modules.billing.presentation.tg_master.states import BinanceOpsSG
from app.modules.billing.providers.base import ProviderRejectedError, ProviderUnavailableError
from app.modules.billing.topup import BinancePlatformService
from app.modules.logging.models import AuditLog
from app.shared_kernel.domain.exceptions import DomainError, ValidationError

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.2", "S-III.2")]

#: Real-shape addresses (F20 defect 2: ``add_allowlist`` validates coin / network / address).
BTC_ADDR_1 = "1" + "A" * 33
BTC_ADDR_2 = "1" + "B" * 33
XLM_ADDR = "G" + "A" * 55
TRX_ADDR = "T" + "a" * 33


class FakeOps:
    def __init__(self) -> None:
        self.apply_calls = 0
        self.redeem_calls = 0
        self.quote_calls = 0
        self.accept_calls = 0
        self.fail_apply = False
        self.apply_ids: list[str] = []
        self.history: list[dict[str, Any]] | None = None
        self.fail_history = False

    async def withdraw_min(self, coin: str, network: str) -> Decimal:
        return Decimal("0.001")

    async def withdraw_apply(self, **kwargs: Any) -> dict[str, Any]:
        self.apply_calls += 1
        self.apply_ids.append(str(kwargs.get("withdraw_order_id")))
        if self.fail_apply:
            raise ProviderRejectedError("Binance HTTP 400")
        return {"id": f"w{self.apply_calls}"}

    async def withdraw_history(self, withdraw_order_id: str) -> list[dict[str, Any]]:
        if self.fail_history:
            raise ProviderUnavailableError("Binance timeout")
        if self.history is not None:
            return self.history
        return [{"id": "w1", "status": 6, "withdrawOrderId": withdraw_order_id}]

    async def redeem_flexible(self, product_id: str, **kwargs: Any) -> dict[str, Any]:
        self.redeem_calls += 1
        return {"redeemId": f"r{self.redeem_calls}"}

    async def convert_quote(self, *args: Any) -> dict[str, Any]:
        self.quote_calls += 1
        return {"quoteId": "q1"}

    async def convert_accept(self, quote_id: str) -> dict[str, Any]:
        self.accept_calls += 1
        return {"orderId": "o1", "orderStatus": "SUCCESS"}

    async def earn_positions(self, asset: str | None = None) -> list[dict[str, Any]]:
        return [{"productId": "p1", "asset": "USDT", "totalAmount": "5"}]

    async def spot_balances(self) -> list[dict[str, Any]]:
        return [{"asset": "BTC", "free": "0.5"}]


@pytest.fixture
def maker(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


async def _seed_platform(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session:
        await BinancePlatformService(session).upsert(
            api_key="PLATFORM-KEY", api_secret="PLATFORM-SECRET", is_enabled=True
        )
        await session.commit()


async def _allowlist(session: AsyncSession, *, address: str = BTC_ADDR_1) -> WithdrawAddress:
    return await BinanceOpsService(session).add_allowlist(
        coin="BTC", network="BTC", address=address, address_tag=None, label="cold", actor=777
    )


async def test_non_owner_rejected_on_every_action(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_platform(maker)
    fake = FakeOps()
    manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
    monkeypatch.setattr(platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=False))

    async def _fake_provider(m: Any) -> Any:
        return fake

    monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
    data = await platform_ops.menu_getter(manager)
    assert data["can_edit"] is False
    # forged direct handler calls: nothing happens, no API call, no rows
    manager.dialog_data.update(
        bo_op=uuid4().hex,
        bo_address_id=str(uuid4()),
        bo_amount="1",
        bo_product="p1",
        bo_asset="USDT",
        bo_from="BTC",
        bo_positions=[{"id": "p1", "asset": "USDT"}],
    )
    await platform_ops.on_withdraw_confirm(None, None, manager)
    await platform_ops.on_redeem_confirm(None, None, manager)
    await platform_ops.on_redeem_all(None, None, manager)
    await platform_ops.on_redeem_all_confirm(None, None, manager)
    await platform_ops.on_status_refresh(None, None, manager)
    await platform_ops.on_retry_withdraw(None, None, manager)
    await platform_ops.on_convert_usdt(None, None, manager)
    await platform_ops.on_convert_usdc(None, None, manager)
    await platform_ops.on_allowlist_add(cast(Message, None), None, manager, "BTC BTC ADDR label")
    await platform_ops.on_allowlist_open(None, None, manager, str(uuid4()))
    await platform_ops.on_allowlist_entry_delete(None, None, manager)
    assert fake.apply_calls == fake.redeem_calls == fake.quote_calls == 0
    async with maker() as session:
        assert await session.scalar(select(WithdrawAddress.id)) is None
        assert await session.scalar(select(BinanceOperation.id)) is None


async def test_withdraw_outside_allowlist_rejected(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeOps()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=uuid4(),
                coin="BTC",
                network="BTC",
                address="EVIL",
                amount=Decimal("1"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "address_not_allowed"
    assert fake.apply_calls == 0


async def test_withdraw_below_minimum_rejected(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeOps()
    async with maker() as session:
        await _allowlist(session)
        with pytest.raises(ValidationError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=uuid4(),
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.0001"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "below_minimum"
    assert fake.apply_calls == 0


async def test_withdraw_success_audit_no_secrets(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    await _seed_platform(maker)
    fake = FakeOps()
    op_id = uuid4()
    async with maker() as session:
        await _allowlist(session)
        op = await BinanceOpsService(session).withdraw(
            operation_id=op_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        assert op.status == "SUBMITTED" and op.external_id == "w1"
    assert fake.apply_calls == 1
    async with maker() as session:
        rows = (
            await session.scalars(select(AuditLog).where(AuditLog.action == "binance_withdraw"))
        ).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.actor_id == 777 and row.result == "success"
        assert row.payload is not None
        assert row.payload["coin"] == "BTC" and row.payload["network"] == "BTC"
        assert row.payload["amount"] == "0.5" and row.payload["address"] == BTC_ADDR_1
        assert row.payload["order_id"] == str(op_id) and row.payload["status"] == "SUBMITTED"
        dumped = json.dumps([dict(r.payload or {}) for r in rows])
        assert "PLATFORM-SECRET" not in dumped and "PLATFORM-KEY" not in dumped


async def test_withdraw_provider_error_audited(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeOps()
    fake.fail_apply = True
    op_id = uuid4()
    async with maker() as session:
        await _allowlist(session)
        with pytest.raises(ProviderRejectedError):
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
    async with maker() as session:
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "ERROR"
        row = (
            await session.scalars(select(AuditLog).where(AuditLog.action == "binance_withdraw"))
        ).one()
        assert row.result == "error"


async def test_parallel_double_submit_single_api_call(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """The PK guard holds a parallel double click: exactly ONE withdraw call."""
    fake = FakeOps()
    op_id = uuid4()
    async with maker() as session:
        await _allowlist(session)

    async def _one() -> str:
        async with maker() as session:
            try:
                await BinanceOpsService(session).withdraw(
                    operation_id=op_id,
                    coin="BTC",
                    network="BTC",
                    address=BTC_ADDR_1,
                    amount=Decimal("0.5"),
                    actor=777,
                    provider=fake,
                )
                return "ok"
            except DomainError as exc:
                return exc.code or "error"

    results = await asyncio.gather(_one(), _one())
    assert sorted(results) == ["duplicate_operation", "ok"]
    assert fake.apply_calls == 1


async def test_allowlist_crud_unique_and_schema(
    maker: async_sessionmaker[AsyncSession], clean_db: AsyncEngine
) -> None:
    async with maker() as session:
        service = BinanceOpsService(session)
        row = await _allowlist(session)
        # capture the PK BEFORE the duplicate attempt: its rollback expires
        # ORM objects (lazy refresh would hit MissingGreenlet) - 01b lesson.
        row_id = row.id
        with pytest.raises(DomainError) as exc:
            await _allowlist(session)
        assert exc.value.code == "duplicate_address"
        assert await service.delete_allowlist(row_id, actor=777) is True
        assert await service.delete_allowlist(row_id, actor=777) is False
        actions = (
            await session.scalars(select(AuditLog.action).order_by(AuditLog.created_at))
        ).all()
        assert "binance_allowlist_add" in actions and "binance_allowlist_delete" in actions
    async with clean_db.connect() as conn:
        definition = await conn.scalar(
            text(
                "SELECT pg_get_indexdef(i.indexrelid) FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = 'uq_addresses_withdraw_target'"
            )
        )
        pk = await conn.scalar(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'pk_binance_operations'"
            )
        )
    assert definition is not None and "UNIQUE" in str(definition)
    assert "(coin, network, address)" in str(definition)
    assert pk is not None and "PRIMARY KEY (id)" in str(pk)


async def test_registry_pk_blocks_raw_duplicate(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    op_id = uuid4()
    async with maker() as session:
        session.add(BinanceOperation(id=op_id, op_type="withdraw", params={}, actor_id="777"))
        await session.commit()
    async with maker() as session:
        session.add(BinanceOperation(id=op_id, op_type="withdraw", params={}, actor_id="777"))
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()


async def test_redeem_and_convert_audited(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeOps()
    async with maker() as session:
        service = BinanceOpsService(session)
        op_r = await service.redeem(
            operation_id=uuid4(),
            product_id="p1",
            asset="USDT",
            amount=None,
            redeem_all=True,
            actor=777,
            provider=fake,
        )
        assert op_r.status == "SUBMITTED" and op_r.external_id == "r1"
        op_c = await service.convert(
            operation_id=uuid4(),
            from_asset="BTC",
            to_asset="USDT",
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        assert op_c.status == "COMPLETED" and op_c.external_id == "o1"
        with pytest.raises(ValidationError):
            await service.convert(
                operation_id=uuid4(),
                from_asset="BTC",
                to_asset="BNB",
                amount=Decimal("1"),
                actor=777,
                provider=fake,
            )
    assert fake.redeem_calls == 1 and fake.quote_calls == 1 and fake.accept_calls == 1
    async with maker() as session:
        actions = (await session.scalars(select(AuditLog.action))).all()
        assert "binance_redeem" in actions and "binance_convert" in actions


async def test_refresh_withdraw_status_completed(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeOps()
    op_id = uuid4()
    async with maker() as session:
        await _allowlist(session)
        service = BinanceOpsService(session)
        await service.withdraw(
            operation_id=op_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        status = await service.refresh_withdraw_status(op_id, actor=777, provider=fake)
        assert status == "COMPLETED"
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "COMPLETED"


async def test_dialog_withdraw_confirm_owner_flow(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_platform(maker)
    fake = FakeOps()
    async with maker() as session:
        row = await _allowlist(session)
        platform_service = BinancePlatformService(session)
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )
        monkeypatch.setattr(platform_ops, "actor_id", lambda m: 777)

        async def _resolve(m: Any, cls: Any) -> Any:
            if cls is BinanceOpsService:
                return BinanceOpsService(session)
            return platform_service

        async def _fake_provider(m: Any) -> Any:
            return fake

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
        op_id = uuid4()
        manager.dialog_data.update(bo_address_id=str(row.id), bo_amount="0.5", bo_op=op_id.hex)
        await platform_ops.on_withdraw_confirm(None, None, manager)
        assert "bo_result" in manager.dialog_data
        # double click with the SAME operation id -> duplicate, no second call
        await platform_ops.on_withdraw_confirm(None, None, manager)
        assert fake.apply_calls == 1
        assert "дубль" in manager.dialog_data["bo_result"]
    async with maker() as session:
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "SUBMITTED"


async def test_withdraw_retry_after_error_found_in_history(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """B2: retry of an ERROR withdraw reconciles via history: NO second apply."""
    fake = FakeOps()
    fake.fail_apply = True
    op_id = uuid4()
    async with maker() as session:
        await _allowlist(session)
        with pytest.raises(ProviderRejectedError):
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
    fake.fail_apply = False
    fake.history = [{"id": "w9", "status": 6}]
    calls_before = fake.apply_calls
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "reconciled"
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "COMPLETED"
    assert fake.apply_calls == calls_before


async def test_withdraw_retry_after_error_not_found_reuses_same_id(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeOps()
    fake.fail_apply = True
    op_id = uuid4()
    async with maker() as session:
        await _allowlist(session)
        with pytest.raises(ProviderRejectedError):
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
    fake.fail_apply = False
    fake.history = []
    async with maker() as session:
        op = await BinanceOpsService(session).withdraw(
            operation_id=op_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        assert op.status == "SUBMITTED"
    assert fake.apply_ids == [str(op_id), str(op_id)]


async def test_xlm_without_memo_rejected_and_audited(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeOps()
    async with maker() as session:
        service = BinanceOpsService(session)
        await service.add_allowlist(
            coin="XLM", network="XLM", address=XLM_ADDR, address_tag=None, label="x", actor=777
        )
        with pytest.raises(DomainError) as exc:
            await service.withdraw(
                operation_id=uuid4(),
                coin="XLM",
                network="XLM",
                address=XLM_ADDR,
                amount=Decimal("10"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "memo_required"
    assert fake.apply_calls == 0
    async with maker() as session:
        row = (
            await session.scalars(select(AuditLog).where(AuditLog.action == "binance_withdraw"))
        ).one()
        assert row.result == "error"
        assert row.payload is not None
        assert row.payload["status"] == "REFUSED" and row.payload["code"] == "memo_required"


async def test_pre_register_refusal_audited(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeOps()
    async with maker() as session:
        with pytest.raises(DomainError):
            await BinanceOpsService(session).withdraw(
                operation_id=uuid4(),
                coin="BTC",
                network="BTC",
                address="EVIL",
                amount=Decimal("1"),
                actor=777,
                provider=fake,
            )
    async with maker() as session:
        rows = (
            await session.scalars(select(AuditLog).where(AuditLog.action == "binance_withdraw"))
        ).all()
        assert len(rows) == 1 and rows[0].result == "error"
        assert rows[0].payload is not None
        assert rows[0].payload["code"] == "address_not_allowed"
        assert rows[0].payload["status"] == "REFUSED"


async def test_redeem_all_confirm_fixed_op_ids(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B4: redeem-all goes through confirm; fixed op ids -> PK guard on re-click."""
    await _seed_platform(maker)
    fake = FakeOps()
    async with maker() as session:
        platform_service = BinancePlatformService(session)
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )
        monkeypatch.setattr(platform_ops, "actor_id", lambda m: 777)

        async def _resolve(m: Any, cls: Any) -> Any:
            if cls is BinanceOpsService:
                return BinanceOpsService(session)
            return platform_service

        async def _fake_provider(m: Any) -> Any:
            return fake

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
        await platform_ops.redeem_list_getter(manager)
        ops_map = dict(manager.dialog_data["bo_redeem_ops"])
        assert ops_map
        await platform_ops.on_redeem_all(None, None, manager)
        assert fake.redeem_calls == 0
        manager.switch_to.assert_awaited_with(BinanceOpsSG.redeem_all_confirm)
        await platform_ops.on_redeem_all_confirm(None, None, manager)
        assert fake.redeem_calls == 1
        await platform_ops.on_redeem_all_confirm(None, None, manager)
        assert fake.redeem_calls == 1  # same fixed ids -> PK guard, no second call
        assert manager.dialog_data["bo_redeem_ops"] == ops_map


async def test_status_button_refreshes_withdraw(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_platform(maker)
    fake = FakeOps()
    op_id = uuid4()
    async with maker() as session:
        await _allowlist(session)
        await BinanceOpsService(session).withdraw(
            operation_id=op_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        platform_service = BinancePlatformService(session)
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )
        monkeypatch.setattr(platform_ops, "actor_id", lambda m: 777)

        async def _resolve(m: Any, cls: Any) -> Any:
            if cls is BinanceOpsService:
                return BinanceOpsService(session)
            return platform_service

        async def _fake_provider(m: Any) -> Any:
            return fake

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
        manager.dialog_data.update(bo_op=op_id.hex, bo_last_type="withdraw", bo_result="x")
        await platform_ops.on_status_refresh(None, None, manager)
        assert "Завершена" in manager.dialog_data["bo_result"]
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "COMPLETED"


async def test_allowlist_label_html_escaped(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with maker() as session:
        await BinanceOpsService(session).add_allowlist(
            coin="BTC", network="BTC", address=BTC_ADDR_1, address_tag=None, label="<b>x", actor=777
        )
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )

        async def _resolve(m: Any, cls: Any) -> Any:
            return BinanceOpsService(session)

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        data = await platform_ops.allowlist_getter(manager)
        lines = "\n".join(i["line"] for i in data["items"])  # F20 5c: the list is the buttons
        assert "<b>" not in lines and "<b>" not in data["text"]
        assert "&lt;b&gt;" in lines


async def test_refresh_status_none_is_safe(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeOps()
    op_id = uuid4()
    async with maker() as session:
        await _allowlist(session)
        service = BinanceOpsService(session)
        await service.withdraw(
            operation_id=op_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        fake.history = [{"id": "w1", "status": None}]
        status = await service.refresh_withdraw_status(op_id, actor=777, provider=fake)
        assert status == "UNKNOWN"


async def test_non_owner_rejected_on_all_getters_and_picks(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B7: EVERY getter and pick/input handler re-checks is_superuser server-side
    (forged callbacks / direct calls): deny text, no state change, no API, no rows."""
    await _seed_platform(maker)
    fake = FakeOps()
    manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
    monkeypatch.setattr(platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=False))

    async def _fake_provider(m: Any) -> Any:
        return fake

    monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
    getters = [
        platform_ops.allowlist_getter,
        platform_ops.withdraw_coin_getter,
        platform_ops.withdraw_address_getter,
        platform_ops.amount_getter,
        platform_ops.withdraw_confirm_getter,
        platform_ops.redeem_list_getter,
        platform_ops.redeem_confirm_getter,
        platform_ops.redeem_all_confirm_getter,
        platform_ops.convert_coin_getter,
        platform_ops.convert_confirm_getter,
        platform_ops.balances_getter,
        platform_ops.result_getter,
    ]
    for getter in getters:
        data = await getter(manager)
        assert "Недостаточно прав" in data["text"]
        if "can_edit" in data:
            assert data["can_edit"] is False
        assert data.get("items", []) == []
    result = await platform_ops.result_getter(manager)
    assert result["can_status"] is False and result["can_retry"] is False
    # forged pick / text-input handlers: no dialog state mutation, no transition
    manager.dialog_data.update(bo_positions=[{"id": "p1", "asset": "USDT"}], bo_redeem_ops={})
    before = dict(manager.dialog_data)
    await platform_ops.on_withdraw_coin(None, None, manager, "BTC")
    await platform_ops.on_withdraw_address(None, None, manager, str(uuid4()))
    await platform_ops.on_redeem_pick(None, None, manager, "p1")
    await platform_ops.on_convert_pick(None, None, manager, "BTC")
    await platform_ops.on_withdraw_amount(cast(Message, None), None, manager, "1")
    await platform_ops.on_convert_amount(cast(Message, None), None, manager, "1")
    assert manager.dialog_data == before
    manager.switch_to.assert_not_awaited()
    assert fake.apply_calls == fake.redeem_calls == fake.quote_calls == fake.accept_calls == 0
    async with maker() as session:
        assert await session.scalar(select(BinanceOperation.id)) is None
        assert await session.scalar(select(WithdrawAddress.id)) is None


async def _seed_error_withdraw(
    maker: async_sessionmaker[AsyncSession], fake: FakeOps, op_id: Any
) -> None:
    fake.fail_apply = True
    async with maker() as session:
        await _allowlist(session)
        with pytest.raises(ProviderRejectedError):
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
    fake.fail_apply = False


async def test_parallel_retry_single_apply(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Cycle-2 gr.1/6: exclusive ERROR->RETRYING claim holds a parallel retry."""
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    fake.history = []
    calls_before = fake.apply_calls

    async def _one() -> str:
        async with maker() as session:
            try:
                await BinanceOpsService(session).withdraw(
                    operation_id=op_id,
                    coin="BTC",
                    network="BTC",
                    address=BTC_ADDR_1,
                    amount=Decimal("0.5"),
                    actor=777,
                    provider=fake,
                )
                return "ok"
            except DomainError as exc:
                return exc.code or "error"

    results = await asyncio.gather(_one(), _one())
    assert sorted(results) == ["duplicate_operation", "ok"]
    assert fake.apply_calls == calls_before + 1


async def test_retrying_lease_fresh_blocks_stale_reclaims(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    fake.history = []
    async with maker() as session:
        await session.execute(
            text(
                "UPDATE binance_operations SET status='RETRYING', updated_at=now() "
                "WHERE id = CAST(:i AS uuid)"
            ),
            {"i": str(op_id)},
        )
        await session.commit()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "duplicate_operation"
    async with maker() as session:
        await session.execute(
            text(
                "UPDATE binance_operations SET updated_at=now()-interval '10 minutes' "
                "WHERE id = CAST(:i AS uuid)"
            ),
            {"i": str(op_id)},
        )
        await session.commit()
    async with maker() as session:
        op = await BinanceOpsService(session).withdraw(
            operation_id=op_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        assert op.status == "SUBMITTED"


async def test_retry_revalidates_allowlist(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Cycle-2 gr.7: a deleted allowlist address blocks the re-apply."""
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    fake.history = []
    async with maker() as session:
        row = await session.scalar(select(WithdrawAddress))
        assert row is not None
        await BinanceOpsService(session).delete_allowlist(row.id, actor=777)
    calls_before = fake.apply_calls
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "address_not_allowed"
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "ERROR"  # claim released
    assert fake.apply_calls == calls_before


async def test_unreconciled_guard_logs_warning(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """W6 п.11: the unreconciled guard path emits binance_op_unreconciled (Loki alert)."""
    from structlog.testing import capture_logs

    fake = _CountingOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    fake.fail_history = True
    with capture_logs() as logs:
        async with maker() as session:
            with pytest.raises(DomainError) as exc:
                await BinanceOpsService(session).withdraw(
                    operation_id=uuid4(),
                    coin="BTC",
                    network="BTC",
                    address=BTC_ADDR_1,
                    amount=Decimal("0.5"),
                    actor=777,
                    provider=fake,
                )
            assert exc.value.code == "unreconciled"
    events = [entry for entry in logs if entry["event"] == "binance_op_unreconciled"]
    assert events and events[0]["order_id"] == str(op_id)
    assert events[0]["coin"] == "BTC"
    assert events[0]["network"] == "BTC"
    assert events[0]["address"] == BTC_ADDR_1


async def test_new_uuid_guard_reconciles_previous_error(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Cycle-2 gr.5: server-side guard for a NEW id of the same target.
    W3 (C3-7): an ERROR reconciled EMPTY is marked and later skipped."""
    fake = _CountingOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    new_id = uuid4()
    fake.fail_history = True
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=new_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "unreconciled"
        assert await session.get(BinanceOperation, new_id) is None
    fake.fail_history = False
    fake.history = []
    # I1/I2: age the ERROR before the empty reconciliation -> mature marker
    await _set_status(
        maker,
        op_id,
        "UPDATE binance_operations SET updated_at=now()-interval '11 minutes' "
        "WHERE id = CAST(:i AS uuid)",
    )
    async with maker() as session:
        op = await BinanceOpsService(session).withdraw(
            operation_id=new_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        assert op.status == "SUBMITTED"  # empty history -> new id allowed
    another_id = uuid4()
    fake.history = [{"id": "w9", "status": 6}]
    calls_before = fake.history_calls
    async with maker() as session:
        op2 = await BinanceOpsService(session).withdraw(
            operation_id=another_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        # C3-7: the marked ERROR is skipped - no repeat history call
        assert op2.status == "SUBMITTED"
    assert fake.history_calls == calls_before
    # an UNMARKED ERROR still reconciles against a found history record
    async with maker() as session:
        await session.execute(
            text(
                "UPDATE binance_operations SET params = params - 'reconciled_empty' "
                "WHERE id = CAST(:i AS uuid)"
            ),
            {"i": str(op_id)},
        )
        await session.commit()
    third_id = uuid4()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=third_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "reconciled"
        prev = await session.get(BinanceOperation, op_id)
        assert prev is not None and prev.status == "COMPLETED"
        assert await session.get(BinanceOperation, third_id) is None


async def test_context_loss_polite_no_keyerror(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cycle-2 gr.12: Owner callbacks without dialog context fail politely."""
    await _seed_platform(maker)
    fake = FakeOps()
    async with maker() as session:
        platform_service = BinancePlatformService(session)
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )
        monkeypatch.setattr(platform_ops, "actor_id", lambda m: 777)

        async def _resolve(m: Any, cls: Any) -> Any:
            if cls is BinanceOpsService:
                return BinanceOpsService(session)
            return platform_service

        async def _fake_provider(m: Any) -> Any:
            return fake

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
        await platform_ops.on_status_refresh(None, None, manager)
        assert "Контекст операции потерян" in manager.dialog_data["bo_result"]
        await platform_ops.on_retry_withdraw(None, None, manager)
        await platform_ops.on_redeem_confirm(None, None, manager)
        await platform_ops.on_withdraw_confirm(None, None, manager)
        data = await platform_ops.withdraw_confirm_getter(manager)
        assert data["can_edit"] is False
        assert "Контекст операции потерян" in data["text"]
    assert fake.apply_calls == fake.redeem_calls == 0


async def test_redeem_error_unpins_op_id(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cycle-2 gr.4: ERROR unpins the redeem op id; the retry uses a fresh id."""
    await _seed_platform(maker)

    class _FailRedeemOnce(FakeOps):
        def __init__(self) -> None:
            super().__init__()
            self.fail_redeem = True

        async def redeem_flexible(self, product_id: str, **kwargs: Any) -> dict[str, Any]:
            self.redeem_calls += 1
            if self.fail_redeem:
                raise ProviderRejectedError("Binance HTTP 400")
            return {"redeemId": f"r{self.redeem_calls}"}

    fake = _FailRedeemOnce()
    async with maker() as session:
        platform_service = BinancePlatformService(session)
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )
        monkeypatch.setattr(platform_ops, "actor_id", lambda m: 777)

        async def _resolve(m: Any, cls: Any) -> Any:
            if cls is BinanceOpsService:
                return BinanceOpsService(session)
            return platform_service

        async def _fake_provider(m: Any) -> Any:
            return fake

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
        await platform_ops.redeem_list_getter(manager)
        await platform_ops.on_redeem_all_confirm(None, None, manager)
        assert "p1" not in manager.dialog_data["bo_redeem_ops"]
        fake.fail_redeem = False
        await platform_ops.on_redeem_all_confirm(None, None, manager)
        assert fake.redeem_calls == 2
        assert "Redeem отправлен" in manager.dialog_data["bo_result"]


async def test_blocked_branch_hides_retry(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cycle-2 gr.3: blocked branch resets can_retry and points bo_op at prev."""
    await _seed_platform(maker)
    fake = FakeOps()
    async with maker() as session:
        row = await _allowlist(session)
        platform_service = BinancePlatformService(session)
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )
        monkeypatch.setattr(platform_ops, "actor_id", lambda m: 777)

        async def _resolve(m: Any, cls: Any) -> Any:
            if cls is BinanceOpsService:
                return BinanceOpsService(session)
            return platform_service

        async def _fake_provider(m: Any) -> Any:
            return fake

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
        manager.dialog_data.update(bo_address_id=str(row.id), bo_amount="0.5", bo_op=uuid4().hex)
        fake.fail_apply = True
        await platform_ops.on_withdraw_confirm(None, None, manager)
        assert manager.dialog_data["bo_can_retry"] is True
        prev_op = manager.dialog_data["bo_error_op"]
        fake.fail_apply = False
        fake.history = [{"id": "w9", "status": 6}]
        manager.dialog_data["bo_op"] = uuid4().hex
        manager.dialog_data["bo_amount"] = "1"
        await platform_ops.on_withdraw_confirm(None, None, manager)
        assert manager.dialog_data["bo_can_retry"] is False
        assert manager.dialog_data["bo_op"] == prev_op
        assert "bo_error_op" not in manager.dialog_data
    assert fake.apply_calls == 1


async def test_withdraw_quantized_before_register(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Cycle-2 gr.10: registry/audit store exactly the amount sent to the API."""
    fake = FakeOps()
    op_id = uuid4()
    async with maker() as session:
        await _allowlist(session)
        op = await BinanceOpsService(session).withdraw(
            operation_id=op_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.123456789"),
            actor=777,
            provider=fake,
        )
        assert op.params["amount"] == "0.12345678"
    async with maker() as session:
        row = (
            await session.scalars(select(AuditLog).where(AuditLog.action == "binance_withdraw"))
        ).one()
        assert row.payload is not None and row.payload["amount"] == "0.12345678"


async def test_refresh_rejected_audited_as_error(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """Cycle-2 gr.13: audit result follows the actual withdraw outcome."""
    fake = FakeOps()
    op_id = uuid4()
    async with maker() as session:
        await _allowlist(session)
        service = BinanceOpsService(session)
        await service.withdraw(
            operation_id=op_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        fake.history = [{"id": "w1", "status": 3}]
        status = await service.refresh_withdraw_status(op_id, actor=777, provider=fake)
        assert status == "REJECTED"
    async with maker() as session:
        rows = (
            await session.scalars(
                select(AuditLog)
                .where(AuditLog.action == "binance_withdraw")
                .order_by(AuditLog.created_at)
            )
        ).all()
        assert rows[-1].result == "error"


async def test_new_uuid_blocked_while_created_in_flight(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """C3-1: a fresh CREATED (apply in flight) blocks a NEW id, no history call."""
    fake = FakeOps()
    async with maker() as session:
        await _allowlist(session)
        session.add(
            BinanceOperation(
                id=uuid4(),
                op_type="withdraw",
                params={"coin": "BTC", "network": "BTC", "address": BTC_ADDR_1, "amount": "0.5"},
                status="CREATED",
                actor_id="777",
            )
        )
        await session.commit()
    new_id = uuid4()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=new_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "in_progress"
        assert await session.get(BinanceOperation, new_id) is None
    assert fake.apply_calls == 0


async def test_new_uuid_blocked_while_fresh_retrying(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """C3-1: another worker's active RETRYING claim blocks a NEW id."""
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    fake.history = []
    async with maker() as session:
        await session.execute(
            text(
                "UPDATE binance_operations SET status='RETRYING', updated_at=now() "
                "WHERE id = CAST(:i AS uuid)"
            ),
            {"i": str(op_id)},
        )
        await session.commit()
    calls_before = fake.apply_calls
    new_id = uuid4()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=new_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "in_progress"
        assert await session.get(BinanceOperation, new_id) is None
    assert fake.apply_calls == calls_before


async def test_stale_retrying_retired_allows_new_uuid(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """C3-1: a stale RETRYING is retired to ERROR, then a NEW id may proceed."""
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    fake.history = []
    async with maker() as session:
        await session.execute(
            text(
                "UPDATE binance_operations SET status='RETRYING', "
                "updated_at=now()-interval '10 minutes' WHERE id = CAST(:i AS uuid)"
            ),
            {"i": str(op_id)},
        )
        await session.commit()
    new_id = uuid4()
    async with maker() as session:
        op = await BinanceOpsService(session).withdraw(
            operation_id=new_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        assert op.status == "SUBMITTED"
        prev = await session.get(BinanceOperation, op_id)
        assert prev is not None and prev.status == "ERROR"


async def test_retry_tag_mismatch_refused(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """C3-4: allowlist memo changed since the op -> retry refused + audited."""
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    fake.history = []
    async with maker() as session:
        row = await session.scalar(select(WithdrawAddress))
        assert row is not None
        service = BinanceOpsService(session)
        await service.delete_allowlist(row.id, actor=777)
        await service.add_allowlist(
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            address_tag="NEWMEMO",
            label="x",
            actor=777,
        )
    calls_before = fake.apply_calls
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "address_tag_changed"
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "ERROR"  # claim released
    assert fake.apply_calls == calls_before


async def test_retry_invalid_amount_released_and_audited(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """C3-4: a corrupt stored amount releases the claim (no stuck RETRYING)."""
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    fake.history = []
    async with maker() as session:
        await session.execute(
            text(
                "UPDATE binance_operations SET params = "
                "jsonb_set(params, '{amount}', '\"garbage\"') "
                "WHERE id = CAST(:i AS uuid)"
            ),
            {"i": str(op_id)},
        )
        await session.commit()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "invalid_amount"
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "ERROR"
    async with maker() as session:
        rows = (
            await session.scalars(select(AuditLog).where(AuditLog.action == "binance_withdraw"))
        ).all()
        assert any(
            r.result == "error" and (r.payload or {}).get("code") == "invalid_amount" for r in rows
        )


async def test_redeem_provider_error_audited(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """B7: redeem ProviderError -> registry ERROR + audit error row, no secrets."""
    await _seed_platform(maker)

    class _FailRedeem(FakeOps):
        async def redeem_flexible(self, product_id: str, **kwargs: Any) -> dict[str, Any]:
            self.redeem_calls += 1
            raise ProviderRejectedError("Binance HTTP 400")

    fake = _FailRedeem()
    op_id = uuid4()
    async with maker() as session:
        with pytest.raises(ProviderRejectedError):
            await BinanceOpsService(session).redeem(
                operation_id=op_id,
                product_id="p1",
                asset="USDT",
                amount=None,
                redeem_all=True,
                actor=777,
                provider=fake,
            )
    async with maker() as session:
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "ERROR" and op.external_id is None
        row = (
            await session.scalars(select(AuditLog).where(AuditLog.action == "binance_redeem"))
        ).one()
        assert row.actor_id == 777 and row.result == "error"
        payload = dict(row.payload or {})
        assert payload["coin"] == "USDT" and payload["product_id"] == "p1"
        assert payload["redeem_all"] is True and payload["status"] == "ERROR"
        assert payload["order_id"] == str(op_id)
        dumped = json.dumps(payload)
        assert "PLATFORM-SECRET" not in dumped and "PLATFORM-KEY" not in dumped


async def test_convert_quote_provider_error_audited(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """B7: convert getQuote ProviderError -> ERROR + audit, accept never called."""

    class _FailQuote(FakeOps):
        async def convert_quote(self, *args: Any) -> dict[str, Any]:
            self.quote_calls += 1
            raise ProviderRejectedError("Binance HTTP 400")

    fake = _FailQuote()
    op_id = uuid4()
    async with maker() as session:
        with pytest.raises(ProviderRejectedError):
            await BinanceOpsService(session).convert(
                operation_id=op_id,
                from_asset="BTC",
                to_asset="USDT",
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
    assert fake.quote_calls == 1 and fake.accept_calls == 0
    async with maker() as session:
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "ERROR" and op.external_id is None
        row = (
            await session.scalars(select(AuditLog).where(AuditLog.action == "binance_convert"))
        ).one()
        assert row.actor_id == 777 and row.result == "error"
        payload = dict(row.payload or {})
        assert payload["coin"] == "BTC" and payload["to_asset"] == "USDT"
        assert payload["amount"] == "0.5" and payload["status"] == "ERROR"
        assert payload["order_id"] == str(op_id)


async def test_convert_invalid_asset_refusal_audited(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """B7: _audit_refusal on convert invalid_asset: REFUSED row, no registry row."""
    fake = FakeOps()
    op_id = uuid4()
    async with maker() as session:
        with pytest.raises(ValidationError) as exc:
            await BinanceOpsService(session).convert(
                operation_id=op_id,
                from_asset="BTC",
                to_asset="BNB",
                amount=Decimal("1"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "invalid_asset"
    assert fake.quote_calls == fake.accept_calls == 0
    async with maker() as session:
        assert await session.get(BinanceOperation, op_id) is None
        row = (
            await session.scalars(select(AuditLog).where(AuditLog.action == "binance_convert"))
        ).one()
        assert row.actor_id == 777 and row.result == "error"
        payload = dict(row.payload or {})
        assert payload["status"] == "REFUSED" and payload["code"] == "invalid_asset"
        assert payload["coin"] == "BTC" and payload["to_asset"] == "BNB"
        assert payload["amount"] == "1"


async def test_convert_expired_quote_error_ui_and_audit(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B7: acceptQuote of an expired quote (ProviderError) -> ERROR + audit;
    UI shows the error without crashing; re-click hits the PK guard."""
    await _seed_platform(maker)

    class _ExpiredQuote(FakeOps):
        async def convert_accept(self, quote_id: str) -> dict[str, Any]:
            self.accept_calls += 1
            raise ProviderRejectedError("Binance HTTP 400")

    fake = _ExpiredQuote()
    op_id = uuid4()
    async with maker() as session:
        platform_service = BinancePlatformService(session)
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )
        monkeypatch.setattr(platform_ops, "actor_id", lambda m: 777)

        async def _resolve(m: Any, cls: Any) -> Any:
            if cls is BinanceOpsService:
                return BinanceOpsService(session)
            return platform_service

        async def _fake_provider(m: Any) -> Any:
            return fake

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
        manager.dialog_data.update(bo_op=op_id.hex, bo_from="BTC", bo_amount="0.5")
        await platform_ops.on_convert_usdt(None, None, manager)
        assert "Ошибка Binance" in manager.dialog_data["bo_result"]
        assert manager.dialog_data["bo_last_type"] == "convert"
        manager.switch_to.assert_awaited_with(BinanceOpsSG.result)
        result = await platform_ops.result_getter(manager)
        assert result["can_status"] is False and result["can_retry"] is False
        # re-click with the SAME op id: PK guard, no second quote/accept
        await platform_ops.on_convert_usdt(None, None, manager)
        assert "дубль" in manager.dialog_data["bo_result"]
        assert fake.quote_calls == 1 and fake.accept_calls == 1
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "ERROR"
    async with maker() as session:
        rows = (
            await session.scalars(
                select(AuditLog)
                .where(AuditLog.action == "binance_convert")
                .order_by(AuditLog.created_at)
            )
        ).all()
        assert len(rows) == 2
        assert rows[0].result == "error"
        assert rows[0].payload is not None and rows[0].payload["status"] == "ERROR"
        assert rows[0].payload["coin"] == "BTC" and rows[0].payload["to_asset"] == "USDT"
        assert rows[1].payload is not None and rows[1].payload["status"] == "REFUSED"
        assert rows[1].payload["code"] == "duplicate_operation"
        dumped = json.dumps([dict(r.payload or {}) for r in rows])
        assert "PLATFORM-SECRET" not in dumped and "PLATFORM-KEY" not in dumped


async def test_empty_allowlist_ui_no_operation(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B7: empty allowlist -> proper UI messages; forged confirm creates nothing."""
    fake = FakeOps()
    async with maker() as session:
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )
        monkeypatch.setattr(platform_ops, "actor_id", lambda m: 777)

        async def _resolve(m: Any, cls: Any) -> Any:
            return BinanceOpsService(session)

        async def _fake_provider(m: Any) -> Any:
            return fake

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
        data = await platform_ops.allowlist_getter(manager)
        assert "Allowlist пуст" in data["text"] and data["items"] == []
        manager.dialog_data.update(bo_coin="BTC", bo_network="BTC")
        data = await platform_ops.withdraw_address_getter(manager)
        assert "Нет адресов в allowlist" in data["text"] and data["items"] == []
        # forged confirm with a non-existent address id: no operation created
        manager.dialog_data.update(bo_address_id=str(uuid4()), bo_amount="1", bo_op=uuid4().hex)
        data = await platform_ops.withdraw_confirm_getter(manager)
        assert data["can_edit"] is False and "не найден" in data["text"]
        await platform_ops.on_withdraw_confirm(None, None, manager)
        assert "Адрес не входит в allowlist" in manager.dialog_data["bo_result"]
        manager.switch_to.assert_awaited_with(BinanceOpsSG.result)
    assert fake.apply_calls == 0
    async with maker() as session:
        assert await session.scalar(select(BinanceOperation.id)) is None


async def test_history_garbage_status_is_unknown(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """B7: non-numeric / missing / non-castable history status -> UNKNOWN, no crash;
    a numeric string still maps correctly."""
    fake = FakeOps()
    op_id = uuid4()
    async with maker() as session:
        await _allowlist(session)
        service = BinanceOpsService(session)
        await service.withdraw(
            operation_id=op_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        for raw in ({"id": "w1", "status": "abc"}, {"id": "w1"}, {"id": "w1", "status": []}):
            fake.history = [raw]
            status = await service.refresh_withdraw_status(op_id, actor=777, provider=fake)
            assert status == "UNKNOWN"
        fake.history = [{"id": "w1", "status": "6"}]
        status = await service.refresh_withdraw_status(op_id, actor=777, provider=fake)
        assert status == "COMPLETED"
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "COMPLETED"


async def _set_status(maker: async_sessionmaker[AsyncSession], op_id: Any, sql: str) -> None:
    async with maker() as session:
        await session.execute(text(sql), {"i": str(op_id)})
        await session.commit()


class _CountingOps(FakeOps):
    def __init__(self) -> None:
        super().__init__()
        self.history_calls = 0

    async def withdraw_history(self, withdraw_order_id: str) -> list[dict[str, Any]]:
        self.history_calls += 1
        return await super().withdraw_history(withdraw_order_id)


async def test_stale_worker_retry_finish_is_fenced(
    maker: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str]
) -> None:
    """C3-2: a revived W1 (stale context) must not overwrite W2's state.

    Two sequential service calls: (1) history-found path, (2) history-error
    path - in both the final UPDATE is fenced on status='RETRYING' and no-ops
    after W2 re-claimed and completed; the audit still records the attempt.
    """
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)

    async def _w2_wins(new_status: str) -> None:
        async with maker() as session:
            await session.execute(
                text(
                    "UPDATE binance_operations SET status=:s, "
                    "result='{\"id\": \"w2\"}'::jsonb, external_id='w2', updated_at=now() "
                    "WHERE id = CAST(:i AS uuid)"
                ),
                {"i": str(op_id), "s": new_status},
            )
            await session.commit()

    class _StaleFound(FakeOps):
        async def withdraw_history(self, withdraw_order_id: str) -> list[dict[str, Any]]:
            await _w2_wins("SUBMITTED")
            return [{"id": "w1", "status": 6}]

    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=_StaleFound(),
            )
        assert exc.value.code == "reconciled"
    async with maker() as session:
        op = await session.get(BinanceOperation, op_id)
        assert op is not None
        assert op.status == "SUBMITTED" and op.external_id == "w2"
        assert op.result == {"id": "w2"}
    assert "binance_op_fence_noop" in capsys.readouterr().out

    class _StaleError(FakeOps):
        async def withdraw_history(self, withdraw_order_id: str) -> list[dict[str, Any]]:
            await _w2_wins("COMPLETED")
            raise ProviderUnavailableError("Binance timeout")

    await _set_status(
        maker, op_id, "UPDATE binance_operations SET status='ERROR' WHERE id = CAST(:i AS uuid)"
    )
    async with maker() as session:
        with pytest.raises(ProviderUnavailableError):
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=_StaleError(),
            )
    async with maker() as session:
        op = await session.get(BinanceOperation, op_id)
        assert op is not None
        assert op.status == "COMPLETED" and op.external_id == "w2"
        rows = (
            await session.scalars(
                select(AuditLog)
                .where(AuditLog.action == "binance_withdraw")
                .order_by(AuditLog.created_at)
            )
        ).all()
        # audit is honest history: the fenced attempt is still recorded
        assert any((r.payload or {}).get("status") == "ERROR" for r in rows)
    assert "binance_op_fence_noop" in capsys.readouterr().out


async def test_stale_worker_release_in_error_is_fenced(
    maker: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str]
) -> None:
    """C3-2: the re-validation release-in-ERROR is fenced as well."""
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)

    class _StaleRelease(FakeOps):
        async def withdraw_history(self, withdraw_order_id: str) -> list[dict[str, Any]]:
            await _set_status(
                maker,
                op_id,
                "UPDATE binance_operations SET status='COMPLETED', external_id='w2', "
                "updated_at=now() WHERE id = CAST(:i AS uuid)",
            )
            async with maker() as session:
                await session.execute(text("DELETE FROM addresses_withdraw"))
                await session.commit()
            return []

    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=_StaleRelease(),
            )
        assert exc.value.code == "address_not_allowed"
    async with maker() as session:
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "COMPLETED" and op.external_id == "w2"
    assert "binance_op_fence_noop" in capsys.readouterr().out


async def test_ui_reclaim_stale_retrying_restores_stored_params(
    maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """C3-6: stale RETRYING -> re-claim button; confirm shows STORED params
    (cycle-2 Gr.3 invariant) and executes the SAME bo_op."""
    await _seed_platform(maker)
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    await _set_status(
        maker,
        op_id,
        "UPDATE binance_operations SET status='RETRYING', "
        "updated_at=now()-interval '10 minutes' WHERE id = CAST(:i AS uuid)",
    )
    async with maker() as session:
        entry = await session.scalar(select(WithdrawAddress))
        assert entry is not None
        other = await _allowlist(session, address=BTC_ADDR_2)
        platform_service = BinancePlatformService(session)
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )
        monkeypatch.setattr(platform_ops, "actor_id", lambda m: 777)

        async def _resolve(m: Any, cls: Any) -> Any:
            if cls is BinanceOpsService:
                return BinanceOpsService(session)
            return platform_service

        async def _fake_provider(m: Any) -> Any:
            return fake

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
        # the screen currently holds DIFFERENT params (B) - must be replaced
        manager.dialog_data.update(
            bo_op=op_id.hex,
            bo_last_type="withdraw",
            bo_amount="9",
            bo_address_id=str(other.id),
            bo_coin="BTC",
            bo_network="BTC",
        )
        result = await platform_ops.result_getter(manager)
        assert result["can_reclaim"] is True
        await platform_ops.on_reclaim_withdraw(None, None, manager)
        data = manager.dialog_data
        assert data["bo_op"] == op_id.hex
        assert data["bo_amount"] == "0.5"
        assert data["bo_address_id"] == str(entry.id)
        manager.switch_to.assert_awaited_with(BinanceOpsSG.withdraw_confirm)
        assert "binance_withdraw_reclaim" in capsys.readouterr().out
        fake.history = []
        await platform_ops.on_withdraw_confirm(None, None, manager)
        assert "Вывод отправлен" in manager.dialog_data["bo_result"]
    async with maker() as session:
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "SUBMITTED"
    assert fake.apply_ids[-1] == str(op_id)


async def test_ui_reclaim_fresh_retrying_hidden_and_refused(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3-6: a FRESH RETRYING claim has no button; a forged click is refused
    by the existing stale-only claim (duplicate_operation), no second apply."""
    await _seed_platform(maker)
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    await _set_status(
        maker,
        op_id,
        "UPDATE binance_operations SET status='RETRYING', updated_at=now() "
        "WHERE id = CAST(:i AS uuid)",
    )
    calls_before = fake.apply_calls
    async with maker() as session:
        platform_service = BinancePlatformService(session)
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )
        monkeypatch.setattr(platform_ops, "actor_id", lambda m: 777)

        async def _resolve(m: Any, cls: Any) -> Any:
            if cls is BinanceOpsService:
                return BinanceOpsService(session)
            return platform_service

        async def _fake_provider(m: Any) -> Any:
            return fake

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        monkeypatch.setattr(platform_ops, "_provider", _fake_provider)
        manager.dialog_data.update(bo_op=op_id.hex, bo_last_type="withdraw")
        result = await platform_ops.result_getter(manager)
        assert result["can_reclaim"] is False
        # forged direct handler call: confirm is offered but the claim refuses
        await platform_ops.on_reclaim_withdraw(None, None, manager)
        fake.history = []
        await platform_ops.on_withdraw_confirm(None, None, manager)
        assert "дубль" in manager.dialog_data["bo_result"]
    assert fake.apply_calls == calls_before


async def test_ui_reclaim_non_owner_forced_refused(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    await _set_status(
        maker,
        op_id,
        "UPDATE binance_operations SET status='RETRYING', "
        "updated_at=now()-interval '10 minutes' WHERE id = CAST(:i AS uuid)",
    )
    async with maker() as session:
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=False)
        )

        async def _resolve(m: Any, cls: Any) -> Any:
            return BinanceOpsService(session)

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        manager.dialog_data.update(bo_op=op_id.hex, bo_last_type="withdraw")
        result = await platform_ops.result_getter(manager)
        assert result["can_reclaim"] is False and "Недостаточно прав" in result["text"]
        await platform_ops.on_reclaim_withdraw(None, None, manager)
        assert manager.switch_to.await_count == 0
        assert "bo_amount" not in manager.dialog_data


async def test_guard_marker_skips_repeat_history(maker: async_sessionmaker[AsyncSession]) -> None:
    """C3-7: an ERROR reconciled against EMPTY history is marked and later
    new-UUID submits skip the repeat history call; other targets never scan it."""
    fake = _CountingOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    # I1/I2: maturity is frozen at reconciliation - age the ERROR BEFORE the
    # empty check so the marker is written mature=true
    await _set_status(
        maker,
        op_id,
        "UPDATE binance_operations SET updated_at=now()-interval '11 minutes' "
        "WHERE id = CAST(:i AS uuid)",
    )
    fake.history = []
    async with maker() as session:
        await BinanceOpsService(session).withdraw(
            operation_id=uuid4(),
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
    assert fake.history_calls == 1
    async with maker() as session:
        prev = await session.get(BinanceOperation, op_id)
        assert (
            prev is not None
            and prev.params.get("reconciled_empty") is True
            and prev.params.get("reconciled_empty_mature") is True
        )
    async with maker() as session:
        await BinanceOpsService(session).withdraw(
            operation_id=uuid4(),
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
    assert fake.history_calls == 1  # marked ERROR: no repeat history call
    async with maker() as session:
        await _allowlist(session, address=BTC_ADDR_2)
        await BinanceOpsService(session).withdraw(
            operation_id=uuid4(),
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_2,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
    assert fake.history_calls == 1  # SQL target filter excludes other targets


async def test_reclaim_clears_empty_marker(maker: async_sessionmaker[AsyncSession]) -> None:
    """C3-7 safety: the marker is dropped on every re-claim - a failed re-apply
    leaves an UNMARKED ERROR, so a new UUID must reconcile it again."""
    fake = _CountingOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    await _set_status(
        maker,
        op_id,
        "UPDATE binance_operations SET params = params || '{\"reconciled_empty\": true}'::jsonb "
        "WHERE id = CAST(:i AS uuid)",
    )
    fake.history = []
    async with maker() as session:
        op = await BinanceOpsService(session).withdraw(
            operation_id=op_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        assert op.status == "SUBMITTED"
    async with maker() as session:
        row = await session.get(BinanceOperation, op_id)
        assert row is not None and "reconciled_empty" not in (row.params or {})
    fake.fail_apply = True
    await _set_status(
        maker, op_id, "UPDATE binance_operations SET status='ERROR' WHERE id = CAST(:i AS uuid)"
    )
    async with maker() as session:
        with pytest.raises(ProviderRejectedError):
            await BinanceOpsService(session).withdraw(
                operation_id=op_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
    fake.fail_apply = False
    async with maker() as session:
        row = await session.get(BinanceOperation, op_id)
        assert row is not None and row.status == "ERROR"
        assert "reconciled_empty" not in (row.params or {})
    calls_before = fake.history_calls
    async with maker() as session:
        await BinanceOpsService(session).withdraw(
            operation_id=uuid4(),
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
    assert fake.history_calls == calls_before + 1  # unmarked ERROR reconciled again


async def test_stale_worker_cannot_clobber_fresh_claim(
    maker: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str]
) -> None:
    """W3-fix R1/R5: W1 revived while W2's re-claim is STILL in flight - the
    claim-generation fence (updated_at) no-ops W1's terminal write."""
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)

    class _W1Stale(FakeOps):
        async def withdraw_history(self, withdraw_order_id: str) -> list[dict[str, Any]]:
            # age W1's own claim, then W2 re-claims and stays IN FLIGHT
            await _set_status(
                maker,
                op_id,
                "UPDATE binance_operations SET updated_at=now()-interval '10 minutes' "
                "WHERE id = CAST(:i AS uuid)",
            )
            await _set_status(
                maker,
                op_id,
                "UPDATE binance_operations SET status='RETRYING', updated_at=now() "
                "WHERE id = CAST(:i AS uuid)",
            )
            return []

    async with maker() as session:
        await BinanceOpsService(session).withdraw(
            operation_id=op_id,
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=_W1Stale(),
        )
    async with maker() as session:
        op = await session.get(BinanceOperation, op_id)
        assert op is not None
        assert op.status == "RETRYING"  # W2's live claim untouched
        assert op.external_id is None
        assert op.result == {"error": "Binance HTTP 400"}  # W1 result NOT written
    assert "binance_op_fence_noop" in capsys.readouterr().out


async def test_guard_marker_write_is_fenced(maker: async_sessionmaker[AsyncSession]) -> None:
    """W3-fix R2: a re-claim during the history call makes the marker UPDATE
    no-op (status fence) and the new UUID is refused as in_progress."""
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)

    class _ReclaimDuringHistory(FakeOps):
        async def withdraw_history(self, withdraw_order_id: str) -> list[dict[str, Any]]:
            await _set_status(
                maker,
                op_id,
                "UPDATE binance_operations SET status='RETRYING', updated_at=now(), "
                "params = params - 'reconciled_empty' WHERE id = CAST(:i AS uuid)",
            )
            return []

    new_id = uuid4()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=new_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=_ReclaimDuringHistory(),
            )
        assert exc.value.code == "in_progress"
        assert await session.get(BinanceOperation, new_id) is None
    async with maker() as session:
        op = await session.get(BinanceOperation, op_id)
        assert op is not None and op.status == "RETRYING"
        assert "reconciled_empty" not in (op.params or {})


async def test_retire_noop_blocks_new_uuid(maker: async_sessionmaker[AsyncSession]) -> None:
    """W3-fix S3: a parallel re-claim refreshes the lease during the history
    call - the stale-RETRYING retire no-ops and the new UUID is refused."""
    fake = FakeOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    await _set_status(
        maker,
        op_id,
        "UPDATE binance_operations SET status='RETRYING', "
        "updated_at=now()-interval '10 minutes' WHERE id = CAST(:i AS uuid)",
    )

    class _RefreshDuringHistory(FakeOps):
        async def withdraw_history(self, withdraw_order_id: str) -> list[dict[str, Any]]:
            await _set_status(
                maker,
                op_id,
                "UPDATE binance_operations SET updated_at=now() WHERE id = CAST(:i AS uuid)",
            )
            return []

    new_id = uuid4()
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=new_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=_RefreshDuringHistory(),
            )
        assert exc.value.code == "in_progress"
        assert await session.get(BinanceOperation, new_id) is None


async def test_immature_marker_reconciles_again(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """W3-fix R3b: a YOUNG empty-history marker is not trusted - the guard
    re-reconciles against history (hisrec lag window)."""
    fake = _CountingOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    await _set_status(
        maker,
        op_id,
        "UPDATE binance_operations SET params = params || '{\"reconciled_empty\": true}'::jsonb "
        "WHERE id = CAST(:i AS uuid)",
    )
    fake.history = []
    async with maker() as session:
        op = await BinanceOpsService(session).withdraw(
            operation_id=uuid4(),
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
        assert op.status == "SUBMITTED"
    assert fake.history_calls == 1  # young marker -> history re-called


async def test_ui_reclaim_forged_op_uuid(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3-fix F2: a forged non-UUID bo_op is refused politely, no exception."""
    async with maker() as session:
        manager = SimpleNamespace(
            dialog_data={"bo_op": "not-a-uuid", "bo_last_type": "withdraw"},
            switch_to=AsyncMock(),
            start_data={},
        )
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )

        async def _resolve(m: Any, cls: Any) -> Any:
            return BinanceOpsService(session)

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        await platform_ops.on_reclaim_withdraw(None, None, manager)
        assert "Контекст операции потерян" in manager.dialog_data["bo_result"]
        manager.switch_to.assert_awaited_with(BinanceOpsSG.result)


async def test_explain_guard_index_generic_plan(clean_db: AsyncEngine) -> None:
    """W3-fix S5: the guard target filter uses the partial expression index
    even under a GENERIC plan with bind parameters (purchase_pick precedent)."""
    async with clean_db.connect() as connection:
        await connection.execute(text("SET enable_seqscan = off"))
        await connection.execute(text("SET plan_cache_mode = force_generic_plan"))
        await connection.execute(
            text(
                "PREPARE guard_q(text,text,text) AS SELECT id FROM binance_operations "
                "WHERE op_type='withdraw' AND status IN ('CREATED','ERROR','RETRYING') "
                "AND params->>'coin'=$1 AND params->>'network'=$2 AND params->>'address'=$3"
            )
        )
        rows = (
            await connection.execute(text("EXPLAIN EXECUTE guard_q('BTC','BTC','ADDR-1')"))
        ).all()
    plan = "\n".join(str(row[0]) for row in rows)
    assert "Index Scan" in plan, plan
    assert "ix_binance_operations_withdraw_guard" in plan, plan


async def test_marker_maturity_frozen_at_check(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """W3-fix2 I1/I2: a YOUNG ERROR reconciled empty gets mature=false; aging
    the row afterwards does NOT mature it - history is re-called and the
    marker rewritten with the CURRENT maturity."""
    fake = _CountingOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    fake.history = []
    async with maker() as session:
        await BinanceOpsService(session).withdraw(
            operation_id=uuid4(),
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
    assert fake.history_calls == 1
    async with maker() as session:
        prev = await session.get(BinanceOperation, op_id)
        assert prev is not None and prev.params.get("reconciled_empty_mature") is False
    # >600s pass AFTER the marker write - the frozen flag stays false
    await _set_status(
        maker,
        op_id,
        "UPDATE binance_operations SET updated_at=now()-interval '11 minutes' "
        "WHERE id = CAST(:i AS uuid)",
    )
    async with maker() as session:
        await BinanceOpsService(session).withdraw(
            operation_id=uuid4(),
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
    assert fake.history_calls == 2  # immature marker -> history re-called
    async with maker() as session:
        prev = await session.get(BinanceOperation, op_id)
        assert prev is not None and prev.params.get("reconciled_empty_mature") is True
    async with maker() as session:
        await BinanceOpsService(session).withdraw(
            operation_id=uuid4(),
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
    assert fake.history_calls == 2  # now mature -> skipped


async def test_hisrec_lag_hole_reconciles_before_second_payout(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """W3-fix2 I1/I2 scenario (c): apply-timeout, empty check at +5s (immature
    marker), the record APPEARS in hisrec later - a new UUID must reconcile
    and refuse, never issue a second payout."""
    fake = _CountingOps()
    op_id = uuid4()
    await _seed_error_withdraw(maker, fake, op_id)
    fake.history = []
    async with maker() as session:
        await BinanceOpsService(session).withdraw(
            operation_id=uuid4(),
            coin="BTC",
            network="BTC",
            address=BTC_ADDR_1,
            amount=Decimal("0.5"),
            actor=777,
            provider=fake,
        )
    await _set_status(
        maker,
        op_id,
        "UPDATE binance_operations SET updated_at=now()-interval '11 minutes' "
        "WHERE id = CAST(:i AS uuid)",
    )
    fake.history = [{"id": "w9", "status": 6}]
    second_id = uuid4()
    calls_before = fake.history_calls
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await BinanceOpsService(session).withdraw(
                operation_id=second_id,
                coin="BTC",
                network="BTC",
                address=BTC_ADDR_1,
                amount=Decimal("0.5"),
                actor=777,
                provider=fake,
            )
        assert exc.value.code == "reconciled"
        assert await session.get(BinanceOperation, second_id) is None
        prev = await session.get(BinanceOperation, op_id)
        assert prev is not None and prev.status == "COMPLETED"
    assert fake.history_calls == calls_before + 1


# --- F20 (task-02): allowlist validation, visible refusals, address card, coin filter ---------


async def test_f20_allowlist_add_validates_coin_network_and_address(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """R8 (S5): aliases normalise to the canonical pair; a wrong network, an unsupported coin and
    a foreign-chain address (the O.3 dead end: a TRON address typed as XLM) are refused BEFORE any
    row; the stored pair is the canonical one."""
    base: dict[str, Any] = {"address_tag": None, "label": "x", "actor": 777}
    async with maker() as session:
        service = BinanceOpsService(session)
        with pytest.raises(ValidationError) as wrong_network:
            await service.add_allowlist(coin="XLM", network="TRX", address=XLM_ADDR, **base)
        assert wrong_network.value.code == "network_mismatch"
        with pytest.raises(ValidationError) as unknown_coin:
            await service.add_allowlist(coin="DOGE", network="DOGE", address=BTC_ADDR_1, **base)
        assert unknown_coin.value.code == "unsupported_coin"
        with pytest.raises(ValidationError) as foreign_chain:
            await service.add_allowlist(coin="XLM", network="XLM", address=BTC_ADDR_1, **base)
        assert foreign_chain.value.code == "address_format"
        with pytest.raises(ValidationError) as tron_as_xlm:
            await service.add_allowlist(coin="XLM", network="XLM", address=TRX_ADDR, **base)
        assert tron_as_xlm.value.code == "address_format"
        assert await session.scalar(select(WithdrawAddress.id)) is None
        row = await service.add_allowlist(coin="usdt", network="TRC20", address=TRX_ADDR, **base)
        assert (row.coin, row.network, row.address) == ("USDT", "TRX", TRX_ADDR)
    async with maker() as session:
        stored = (await session.scalars(select(WithdrawAddress))).all()
        assert [(r.coin, r.network, r.address) for r in stored] == [("USDT", "TRX", TRX_ADDR)]


async def test_f20_allowlist_dialog_refusal_stays_in_window(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """R7/R9 (S5): a duplicate address is refused with the notice kept in the allowlist window;
    a click opens the address card and «Удалить» of the card deletes it; the withdraw coin list
    offers only the coins having an address (full names); a bad amount stays in its window."""
    async with maker() as session:
        row = await _allowlist(session)
        row_id = row.id  # captured before the duplicate rollback below
        manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock(), start_data={})
        monkeypatch.setattr(
            platform_ops, "snapshot_of", lambda m: SimpleNamespace(is_superuser=True)
        )
        monkeypatch.setattr(platform_ops, "actor_id", lambda m: 777)

        async def _resolve(m: Any, cls: Any) -> Any:
            return BinanceOpsService(session)

        monkeypatch.setattr(platform_ops, "resolve", _resolve)
        await platform_ops.on_allowlist_add(
            cast(Message, None), None, manager, f"BTC BTC {BTC_ADDR_1} dup"
        )
        manager.switch_to.assert_awaited_with(BinanceOpsSG.allowlist)
        data = await platform_ops.allowlist_getter(manager)
        assert "Адрес уже в allowlist." in data["text"]
        assert BTC_ADDR_1 not in data["text"]  # the list lives in the buttons only
        await platform_ops.on_allowlist_add(cast(Message, None), None, manager, "BTC BTC")
        data = await platform_ops.allowlist_getter(manager)
        assert "Формат: COIN NETWORK ADDRESS LABEL [TAG]" in data["text"]
        # TP-2: the success of a text input is a notice of the list window
        await platform_ops.on_allowlist_add(
            cast(Message, None), None, manager, f"BTC BTC {BTC_ADDR_2} second"
        )
        data = await platform_ops.allowlist_getter(manager)
        assert "Адрес добавлен в allowlist." in data["text"]
        # the address card: a click opens it, «Удалить» is a separate deliberate step
        await platform_ops.on_allowlist_open(None, None, manager, str(row_id))
        manager.switch_to.assert_awaited_with(BinanceOpsSG.allowlist_entry)
        assert await session.scalar(select(WithdrawAddress.id)) is not None
        card = await platform_ops.allowlist_entry_getter(manager)
        assert BTC_ADDR_1 in card["text"] and card["can_edit"] is True
        # withdraw: only the coins with an allowlist address, full names
        data = await platform_ops.withdraw_coin_getter(manager)
        assert [i["id"] for i in data["items"]] == ["BTC"]
        assert data["items"][0]["line"] == "BTC"
        await platform_ops.on_withdraw_coin(None, None, manager, "BTC")
        await platform_ops.on_withdraw_amount(cast(Message, None), None, manager, "abc")
        manager.switch_to.assert_awaited_with(BinanceOpsSG.withdraw_amount)
        await platform_ops.on_allowlist_entry_delete(None, None, manager)
        manager.switch_to.assert_awaited_with(BinanceOpsSG.allowlist)
    async with maker() as session:
        remaining = (await session.scalars(select(WithdrawAddress.address))).all()
        assert remaining == [BTC_ADDR_2]  # only the card-deleted first address is gone
