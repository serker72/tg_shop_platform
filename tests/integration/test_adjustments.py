"""Integration: manual ADJUSTMENT service + Owner UI (follow-up W2).

Real PostgreSQL commits on clean_db. Covers: credit/debit with ledger +
balances + audit in ONE transaction (invariant balance == SUM(ledger)),
the minus guard, tenant/customer consistency, reason/amount/payment
validation, audit failure atomicity (no half-written adjustment), non-Owner
rejection on EVERY getter/handler (forged callbacks), the DB superuser
re-check on confirm, and the full wizard flow with a double-click no-op.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram.types import Message
from aiogram_dialog.window import Window
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.modules.billing.adjustments import ADJUSTMENT_MAX_AMOUNT, AdjustmentService
from app.modules.billing.models import Balance, BalanceTransaction, Payment, ledger_reference
from app.modules.billing.presentation.tg_master import adjustments as adj_ui
from app.modules.billing.presentation.tg_master.states import AdjustmentSG
from app.modules.billing.service import BalanceService
from app.modules.bot_manager.models import Customer
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.iam.models import User as IamUser
from app.modules.logging.models import AuditLog
from app.shared_kernel.domain.exceptions import DomainError, ValidationError

pytestmark = pytest.mark.integration

_ACTION = "balance_adjustment"


@pytest.fixture
def maker(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


async def _seed(
    maker: async_sessionmaker[AsyncSession], *, with_deposit: bool = True
) -> dict[str, Any]:
    ids: dict[str, Any] = {
        "tenant": uuid4(),
        "customer": uuid4(),
        "tenant2": uuid4(),
        "customer2": uuid4(),
        "payment": uuid4(),
    }
    async with maker() as session:
        session.add_all(
            [
                Tenant(id=ids["tenant"], name="adj shop", slug=f"adj-{uuid4().hex[:10]}"),
                Tenant(id=ids["tenant2"], name="other shop", slug=f"oth-{uuid4().hex[:10]}"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                TenantSettings(tenant_id=ids["tenant"], currency="RUB"),
                TenantSettings(tenant_id=ids["tenant2"], currency="USD"),
                Customer(id=ids["customer"], tenant_id=ids["tenant"], telegram_user_id=555001),
                Customer(id=ids["customer2"], tenant_id=ids["tenant2"], telegram_user_id=555002),
            ]
        )
        # explicit flush: the payments FK needs the customers rows to exist first
        await session.flush()
        session.add(
            Payment(
                id=ids["payment"],
                tenant_id=ids["tenant"],
                customer_id=ids["customer"],
                external_id=f"inv-{uuid4().hex}",
                amount=Decimal("10"),
                currency="RUB",
                status="PAID",
            )
        )
        await session.execute(
            pg_insert(IamUser)
            .values(id=uuid4(), telegram_user_id=777001, is_superuser=True)
            .on_conflict_do_nothing(index_elements=["telegram_user_id"])
        )
        if with_deposit:
            await BalanceService(session).append(
                tenant_id=ids["tenant"],
                customer_id=ids["customer"],
                entry_type="DEPOSIT",
                amount=Decimal("100"),
                currency="RUB",
                reference=ledger_reference("payment", uuid4()),
            )
        await session.commit()
    return ids


async def _adjust(session: AsyncSession, ids: dict[str, Any], amount: str, **kw: Any) -> Decimal:
    params: dict[str, Any] = {
        "tenant_id": ids["tenant"],
        "customer_id": ids["customer"],
        "amount": Decimal(amount),
        "reason": "ручная сверка",
        "actor": 777001,
    }
    params.update(kw)
    return await AdjustmentService(session).adjust(**params)


async def _ledger_sum(session: AsyncSession, ids: dict[str, Any]) -> Decimal:
    total = await session.scalar(
        select(func.coalesce(func.sum(BalanceTransaction.amount), 0)).where(
            BalanceTransaction.tenant_id == ids["tenant"],
            BalanceTransaction.customer_id == ids["customer"],
        )
    )
    return Decimal(str(total))


async def _balance(session: AsyncSession, ids: dict[str, Any]) -> Decimal:
    row = await session.scalar(
        select(Balance).where(
            Balance.tenant_id == ids["tenant"], Balance.customer_id == ids["customer"]
        )
    )
    assert row is not None
    return row.amount


async def _adjustment_rows(session: AsyncSession) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(BalanceTransaction)
            .where(BalanceTransaction.type == "ADJUSTMENT")
        )
    ) or 0


async def _audit_rows(session: AsyncSession) -> list[AuditLog]:
    return list((await session.scalars(select(AuditLog).where(AuditLog.action == _ACTION))).all())


async def test_credit_debit_ledger_balance_audit_one_tx(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    ids = await _seed(maker)
    async with maker() as session:
        assert await _adjust(session, ids, "50") == Decimal("150")
        assert await _adjust(session, ids, "-30", reason="списание по сверке") == Decimal("120")
        assert await _balance(session, ids) == Decimal("120")
        assert await _ledger_sum(session, ids) == await _balance(session, ids)
        rows = (
            await session.scalars(
                select(BalanceTransaction)
                .where(BalanceTransaction.type == "ADJUSTMENT")
                .order_by(BalanceTransaction.created_at)
            )
        ).all()
        assert [r.amount for r in rows] == [Decimal("50"), Decimal("-30")]
        assert all(r.reference.startswith("adjustment:") for r in rows)
        assert all(r.currency == "RUB" for r in rows)
        audits = await _audit_rows(session)
        assert len(audits) == 2
        row = audits[0]
        assert row.actor_id == 777001 and row.result == "success"
        assert row.tenant_id == ids["tenant"]
        assert row.entity_type == "customer" and row.entity_id == ids["customer"]
        assert row.payload is not None
        assert row.payload["amount"] == "50"
        assert row.payload["reason"] == "ручная сверка"
        assert row.payload["new_balance"] == "150.00"
        assert row.payload["currency"] == "RUB"
        assert row.payload["payment_id"] is None
        assert row.payload["telegram_user_id"] == 555001


async def test_debit_below_zero_refused_nothing_written(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    ids = await _seed(maker)
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _adjust(session, ids, "-1000")
        assert exc.value.code == "insufficient_funds"
    async with maker() as session:
        assert await _balance(session, ids) == Decimal("100")
        assert await _adjustment_rows(session) == 0
        assert await _audit_rows(session) == []
        assert await _ledger_sum(session, ids) == Decimal("100")


async def test_unknown_tenant_customer_and_cross_tenant(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    ids = await _seed(maker)
    async with maker() as session:
        with pytest.raises(DomainError) as exc:
            await _adjust(session, ids, "5", tenant_id=uuid4())
        assert exc.value.code == "tenant_not_found"
        with pytest.raises(DomainError) as exc:
            await _adjust(session, ids, "5", customer_id=uuid4())
        assert exc.value.code == "customer_not_found"
        with pytest.raises(DomainError) as exc:
            await _adjust(session, ids, "5", customer_id=ids["customer2"])
        assert exc.value.code == "customer_not_found"
        assert await _adjustment_rows(session) == 0
        assert await _audit_rows(session) == []


@pytest.mark.parametrize(
    ("amount", "reason", "code"),
    [
        ("0", "причина", "invalid_amount"),
        ("0.001", "причина", "invalid_amount"),
        (str(ADJUSTMENT_MAX_AMOUNT + 1), "причина", "invalid_amount"),
        ("5", "", "invalid_reason"),
        ("5", "   ", "invalid_reason"),
        ("5", "x" * 501, "invalid_reason"),
    ],
)
async def test_validation_rejects_and_writes_nothing(
    maker: async_sessionmaker[AsyncSession], amount: str, reason: str, code: str
) -> None:
    ids = await _seed(maker)
    async with maker() as session:
        with pytest.raises(ValidationError) as exc:
            await _adjust(session, ids, amount, reason=reason)
        assert exc.value.code == code
        assert await _adjustment_rows(session) == 0
        assert await _audit_rows(session) == []
        assert await _balance(session, ids) == Decimal("100")


async def test_payment_reference_validated_and_audited(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    ids = await _seed(maker)
    async with maker() as session:
        with pytest.raises(ValidationError) as exc:
            await _adjust(session, ids, "5", payment_id=uuid4())
        assert exc.value.code == "invalid_payment"
        with pytest.raises(ValidationError) as exc:
            await _adjust(
                session,
                ids,
                "5",
                payment_id=ids["payment"],
                tenant_id=ids["tenant2"],
                customer_id=ids["customer2"],
            )
        assert exc.value.code == "invalid_payment"
        assert await _adjust(session, ids, "5", payment_id=ids["payment"]) == Decimal("105")
        row = (await _audit_rows(session))[0]
        assert row.payload is not None
        assert row.payload["payment_id"] == str(ids["payment"])


class _FailingAudit:
    async def record(self, *args: Any, **kwargs: Any) -> None:
        raise SQLAlchemyError("audit down")


async def test_audit_failure_rolls_back_everything(
    maker: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str]
) -> None:
    ids = await _seed(maker)
    async with maker() as session:
        service = AdjustmentService(session, audit=cast(Any, _FailingAudit()))
        with pytest.raises(DomainError) as exc:
            await service.adjust(
                tenant_id=ids["tenant"],
                customer_id=ids["customer"],
                amount=Decimal("50"),
                reason="SECRET-REASON-W2",
                actor=777001,
            )
        assert exc.value.code == "adjustment_failed"
    async with maker() as session:
        assert await _balance(session, ids) == Decimal("100")
        assert await _adjustment_rows(session) == 0
        assert await _audit_rows(session) == []
    captured = capsys.readouterr()
    assert "SECRET-REASON-W2" not in captured.out + captured.err
    assert "SECRET-REASON-W2" not in str(exc.value)


def _manager(actor: int = 777001) -> Any:
    return SimpleNamespace(
        dialog_data={},
        switch_to=AsyncMock(),
        middleware_data={"event_from_user": SimpleNamespace(id=actor)},
    )


def _wire(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession, *, superuser: bool = True
) -> None:
    monkeypatch.setattr(adj_ui, "snapshot_of", lambda m: SimpleNamespace(is_superuser=superuser))

    async def _resolve(m: Any, kind: type) -> Any:
        if kind is AdjustmentService:
            return AdjustmentService(session)
        if kind is AsyncSession:
            return session
        raise AssertionError(f"unexpected resolve: {kind}")

    monkeypatch.setattr(adj_ui, "resolve", _resolve)


def _fill(manager: Any, ids: dict[str, Any]) -> None:
    manager.dialog_data.update(
        adj_tenant=ids["tenant"].hex,
        adj_tenant_name="adj shop",
        adj_customer=ids["customer"].hex,
        adj_customer_tg="555001",
        adj_currency="RUB",
        adj_balance="100",
        adj_sign="-",
        adj_amount="30",
        adj_reason="ручная сверка",
        adj_op=uuid4().hex,
    )


async def test_non_owner_denied_on_every_getter_and_forged_callback(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(maker)
    async with maker() as session:
        _wire(monkeypatch, session, superuser=False)
        manager = _manager()
        _fill(manager, ids)
        for getter in (
            adj_ui.tenants_getter,
            adj_ui.customer_input_getter,
            adj_ui.direction_getter,
            adj_ui.amount_getter,
            adj_ui.reason_getter,
            adj_ui.payment_getter,
            adj_ui.confirm_getter,
            adj_ui.result_getter,
        ):
            data = await getter(manager)
            assert "Недостаточно прав" in data["text"]
            assert data.get("can_edit", False) is False
        await adj_ui.on_tenant_pick(None, None, manager, ids["tenant"].hex)
        await adj_ui.on_customer_input(cast(Message, None), None, manager, "555001")
        await adj_ui.on_credit(None, None, manager)
        await adj_ui.on_debit(None, None, manager)
        await adj_ui.on_amount(cast(Message, None), None, manager, "30")
        await adj_ui.on_reason(cast(Message, None), None, manager, "причина")
        await adj_ui.on_payment_input(cast(Message, None), None, manager, str(ids["payment"]))
        await adj_ui.on_payment_skip(None, None, manager)
        await adj_ui.on_confirm(None, None, manager)
        manager.switch_to.assert_not_awaited()
    async with maker() as session:
        assert await _adjustment_rows(session) == 0
        assert await _audit_rows(session) == []
        assert await _balance(session, ids) == Decimal("100")


async def test_confirm_rechecks_superuser_in_db(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forged snapshot says Owner, but the actor is NOT a superuser in the DB."""
    ids = await _seed(maker)
    async with maker() as session:
        _wire(monkeypatch, session, superuser=True)
        manager = _manager(actor=999)  # no IamUser row
        _fill(manager, ids)
        await adj_ui.on_confirm(None, None, manager)
        assert "Недостаточно прав" in manager.dialog_data["adj_result"]
        assert await _adjustment_rows(session) == 0
        assert await _audit_rows(session) == []


async def test_wizard_flow_debit_and_double_click_noop(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(maker)
    async with maker() as session:
        _wire(monkeypatch, session)
        manager = _manager()
        data = await adj_ui.tenants_getter(manager)
        assert any(i["id"] == ids["tenant"].hex for i in data["items"])
        await adj_ui.on_tenant_pick(None, None, manager, ids["tenant"].hex)
        await adj_ui.on_customer_input(cast(Message, None), None, manager, "555001")
        assert manager.dialog_data["adj_customer"] == ids["customer"].hex
        assert "100" in (await adj_ui.direction_getter(manager))["text"]
        await adj_ui.on_debit(None, None, manager)
        await adj_ui.on_amount(cast(Message, None), None, manager, "30")
        await adj_ui.on_reason(cast(Message, None), None, manager, "ручная сверка")
        await adj_ui.on_payment_skip(None, None, manager)
        confirm = await adj_ui.confirm_getter(manager)
        assert confirm["can_edit"] is True and "-30" in confirm["text"]
        await adj_ui.on_confirm(None, None, manager)
        assert "70" in manager.dialog_data["adj_result"]
        assert manager.switch_to.await_args.args[0] == AdjustmentSG.result
        # double click: context dropped -> polite no-op, the success text stays
        await adj_ui.on_confirm(None, None, manager)
        assert "70" in manager.dialog_data["adj_result"]
        assert "Контекст операции потерян" not in manager.dialog_data["adj_result"]
    async with maker() as session:
        assert await _adjustment_rows(session) == 1
        assert len(await _audit_rows(session)) == 1
        assert await _balance(session, ids) == Decimal("70")
        assert await _ledger_sum(session, ids) == Decimal("70")


async def test_wizard_customer_lookup_by_uuid_and_context_loss(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(maker)
    async with maker() as session:
        _wire(monkeypatch, session)
        manager = _manager()
        # context loss on customer input: no tenant picked yet
        await adj_ui.on_customer_input(cast(Message, None), None, manager, "555001")
        assert "Контекст операции потерян" in manager.dialog_data["adj_notice"]
        manager.switch_to.assert_awaited_with(AdjustmentSG.tenants)
        # lookup by customer UUID works
        manager.dialog_data["adj_tenant"] = ids["tenant"].hex
        await adj_ui.on_customer_input(cast(Message, None), None, manager, str(ids["customer"]))
        assert manager.dialog_data["adj_customer"] == ids["customer"].hex
        # unknown customer -> polite notice, stays on the step
        await adj_ui.on_customer_input(cast(Message, None), None, manager, "12345")
        assert manager.dialog_data["adj_notice"] == "Покупатель не найден."
        # confirm with a lost context
        empty = _manager()
        await adj_ui.on_confirm(None, None, empty)
        assert "Контекст операции потерян" in empty.dialog_data["adj_result"]
        assert (await adj_ui.confirm_getter(empty))["can_edit"] is False
    async with maker() as session:
        assert await _adjustment_rows(session) == 0


async def test_replayed_operation_id_is_duplicate(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    ids = await _seed(maker)
    op = uuid4()
    async with maker() as session:
        assert await _adjust(session, ids, "10", operation_id=op) == Decimal("110")
        with pytest.raises(DomainError) as exc:
            await _adjust(session, ids, "10", operation_id=op)
        assert exc.value.code == "duplicate_reference"
    async with maker() as session:
        assert await _balance(session, ids) == Decimal("110")
        assert await _adjustment_rows(session) == 1
        assert len(await _audit_rows(session)) == 1


async def test_find_customer_scoped_to_tenant(maker: async_sessionmaker[AsyncSession]) -> None:
    ids = await _seed(maker)
    async with maker() as session:
        service = AdjustmentService(session)
        assert (await service.find_customer(ids["tenant"], "555001")) is not None
        assert (await service.find_customer(ids["tenant"], "555002")) is None
        assert (await service.find_customer(ids["tenant"], str(ids["customer2"]))) is None
        assert (await service.find_customer(ids["tenant"], "not-an-id")) is None
        # G2: non-ASCII digits / oversized / overflow ids -> polite None, no crash
        assert (await service.find_customer(ids["tenant"], "²")) is None
        assert (await service.find_customer(ids["tenant"], "9" * 20)) is None
        assert (await service.find_customer(ids["tenant"], str(2**63))) is None
        assert (await service.find_customer(ids["tenant"], "0")) is None
        assert await service.get_currency(ids["tenant2"]) == "USD"
        assert await service.get_balance_amount(ids["tenant"], UUID(ids["customer"].hex)) == 100


async def test_skip_clears_stale_payment_and_reselect(
    maker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """G1 (W3-fix2 I4): «Пропустить» pressed as the REAL wired dialog button
    (adj_pay_skip), two distinct-op flows -> exactly TWO audit rows."""
    ids = await _seed(maker)
    dialog = adj_ui.adjustment_dialog()
    skip: Any = next(
        (
            b
            for window in cast("list[Window]", list(dialog.windows.values()))
            if (b := window.keyboard.find("adj_pay_skip")) is not None
        ),
        None,
    )
    assert skip is not None
    async with maker() as session:
        _wire(monkeypatch, session)
        manager = _manager()
        await adj_ui.tenants_getter(manager)
        await adj_ui.on_tenant_pick(None, None, manager, ids["tenant"].hex)
        await adj_ui.on_customer_input(cast(Message, None), None, manager, "555001")
        await adj_ui.on_debit(None, None, manager)
        await adj_ui.on_amount(cast(Message, None), None, manager, "30")
        await adj_ui.on_reason(cast(Message, None), None, manager, "сверка")
        await adj_ui.on_payment_input(cast(Message, None), None, manager, str(ids["payment"]))
        assert ids["payment"].hex in (await adj_ui.confirm_getter(manager))["text"]
        # REAL click of the wired button (the widget's own callback pipeline)
        await skip.on_click.process_event(None, skip, manager)
        assert "Платёж: —" in (await adj_ui.confirm_getter(manager))["text"]
        await adj_ui.on_confirm(None, None, manager)
        assert "70" in manager.dialog_data["adj_result"]
        # second distinct-op flow: a re-entered payment is dropped by re-pick
        await adj_ui.on_customer_input(cast(Message, None), None, manager, "555001")
        await adj_ui.on_debit(None, None, manager)
        await adj_ui.on_amount(cast(Message, None), None, manager, "30")
        await adj_ui.on_reason(cast(Message, None), None, manager, "сверка")
        await adj_ui.on_payment_input(cast(Message, None), None, manager, str(ids["payment"]))
        await adj_ui.on_customer_input(cast(Message, None), None, manager, str(ids["customer"]))
        assert "adj_payment" not in manager.dialog_data
        await adj_ui.on_debit(None, None, manager)
        await adj_ui.on_amount(cast(Message, None), None, manager, "30")
        await adj_ui.on_reason(cast(Message, None), None, manager, "сверка")
        await skip.on_click.process_event(None, skip, manager)
        await adj_ui.on_confirm(None, None, manager)
        assert "40" in manager.dialog_data["adj_result"]
    async with maker() as session:
        rows = await _audit_rows(session)
        assert len(rows) == 2
        assert all(r.payload is not None and r.payload["payment_id"] is None for r in rows)
        assert await _balance(session, ids) == Decimal("40")


async def test_tombstone_payment_rejected(maker: async_sessionmaker[AsyncSession]) -> None:
    """G3: a soft-deleted payment is not a valid reference."""
    ids = await _seed(maker)
    async with maker() as session:
        payment = await session.get(Payment, ids["payment"])
        assert payment is not None
        payment.is_deleted = True
        await session.commit()
        service = AdjustmentService(session)
        assert await service.payment_exists(ids["tenant"], ids["payment"]) is False
        with pytest.raises(ValidationError) as exc:
            await _adjust(session, ids, "5", payment_id=ids["payment"])
        assert exc.value.code == "invalid_payment"
        assert await _adjustment_rows(session) == 0


async def test_parallel_same_operation_id_single_row(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """G5: a parallel double click with ONE op_id moves money exactly once."""
    ids = await _seed(maker)
    op = uuid4()

    async def _one() -> str:
        async with maker() as session:
            try:
                await _adjust(session, ids, "10", operation_id=op)
                return "ok"
            except DomainError as exc:
                return exc.code or "error"

    results = await asyncio.gather(_one(), _one())
    assert sorted(results) == ["duplicate_reference", "ok"]
    async with maker() as session:
        assert await _adjustment_rows(session) == 1
        assert len(await _audit_rows(session)) == 1
        assert await _balance(session, ids) == Decimal("110")
        assert await _ledger_sum(session, ids) == Decimal("110")


async def test_parallel_distinct_operations_serialized(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """G5: distinct op_ids serialize on FOR UPDATE; the invariant holds."""
    ids = await _seed(maker)

    async def _one() -> str:
        async with maker() as session:
            try:
                await _adjust(session, ids, "10", operation_id=uuid4())
                return "ok"
            except DomainError as exc:
                return exc.code or "error"

    assert sorted(await asyncio.gather(_one(), _one())) == ["ok", "ok"]
    async with maker() as session:
        assert await _adjustment_rows(session) == 2
        assert await _balance(session, ids) == Decimal("120")
        assert await _ledger_sum(session, ids) == Decimal("120")


async def test_adjust_creates_missing_balance_row(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """G6: no balances row yet -> get_or_create path, invariant holds."""
    ids = await _seed(maker, with_deposit=False)
    async with maker() as session:
        assert await _adjust(session, ids, "5") == Decimal("5")
    async with maker() as session:
        assert await _balance(session, ids) == Decimal("5")
        assert await _ledger_sum(session, ids) == Decimal("5")


async def test_debit_exact_full_balance_to_zero(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    """G6: debiting exactly the whole balance lands on 0 (CHECK amount >= 0)."""
    ids = await _seed(maker)
    async with maker() as session:
        assert await _adjust(session, ids, "-100") == Decimal("0")
    async with maker() as session:
        assert await _balance(session, ids) == Decimal("0")
        assert await _ledger_sum(session, ids) == Decimal("0")


async def test_soft_deleted_tenant_rejected(maker: async_sessionmaker[AsyncSession]) -> None:
    """G6: a tombstoned tenant refuses adjustments."""
    ids = await _seed(maker)
    async with maker() as session:
        tenant = await session.get(Tenant, ids["tenant"])
        assert tenant is not None
        tenant.is_deleted = True
        await session.commit()
        with pytest.raises(DomainError) as exc:
            await _adjust(session, ids, "5")
        assert exc.value.code == "tenant_not_found"
        assert await _adjustment_rows(session) == 0
        assert await _audit_rows(session) == []
