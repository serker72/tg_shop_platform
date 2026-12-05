"""Balance + append-only ledger service (milestone III, task-08, R6).

Every balance mutation goes through :meth:`BalanceService.append`: lock the
balance row (``FOR UPDATE`` + ``populate_existing`` - the identity-map gotcha),
insert the ledger row and update the remainder in the CALLER's transaction
(no commit here). UNIQUE ``(tenant_id, reference)`` makes a repeated reference
fail with ``duplicate_reference`` instead of a second credit/debit. The ledger
is append-only: mapper-level guards refuse UPDATE/DELETE of any
``BalanceTransaction`` row (tested). Money is ``Decimal`` only.
"""

from __future__ import annotations

import re
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import event, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing.models import (
    BALANCE_TRANSACTION_TYPES,
    CURRENCIES,
    NEGATIVE_TYPES,
    POSITIVE_TYPES,
    REFERENCE_PREFIXES,
    Balance,
    BalanceTransaction,
)
from app.shared_kernel.domain.exceptions import DomainError, ValidationError

__all__ = ["BalanceService", "validate_ledger_entry"]

_REFERENCE_RE = re.compile(
    r"^(?:" + "|".join(REFERENCE_PREFIXES) + r"):[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}"
    r"-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)


def validate_ledger_entry(entry_type: str, amount: Decimal, currency: str, reference: str) -> None:
    """Sign/type/currency/reference conventions of the ledger (unit-tested).

    DEPOSIT/REFUND are positive, PURCHASE/COMMISSION negative, ADJUSTMENT any
    non-zero; amounts are finite Decimal with at most two decimal places.
    """
    if entry_type not in BALANCE_TRANSACTION_TYPES:
        raise ValidationError("Unknown ledger type", code="invalid_ledger_type")
    if not isinstance(amount, Decimal) or not amount.is_finite() or amount == 0:
        raise ValidationError("Ledger amount must be a non-zero Decimal", code="invalid_amount")
    if amount * 100 != (amount * 100).to_integral_value():
        raise ValidationError("Amount has more than two decimal places", code="invalid_amount")
    if entry_type in POSITIVE_TYPES and amount <= 0:
        raise ValidationError("Credit types require a positive amount", code="invalid_sign")
    if entry_type in NEGATIVE_TYPES and amount >= 0:
        raise ValidationError("Debit types require a negative amount", code="invalid_sign")
    if currency not in CURRENCIES:
        raise ValidationError("Unknown currency", code="invalid_currency")
    if not _REFERENCE_RE.fullmatch(reference):
        raise ValidationError("Invalid ledger reference", code="invalid_reference")


# --- append-only guards (R6): the ledger is never updated or deleted ----------------------


@event.listens_for(BalanceTransaction, "before_update", propagate=True)
def _ledger_no_update(mapper: object, connection: object, target: BalanceTransaction) -> None:
    raise DomainError("Ledger is append-only", code="ledger_immutable")


@event.listens_for(BalanceTransaction, "before_delete", propagate=True)
def _ledger_no_delete(mapper: object, connection: object, target: BalanceTransaction) -> None:
    raise DomainError("Ledger is append-only", code="ledger_immutable")


class BalanceService:
    """Balance reads and ledger appends; the caller owns the transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, tenant_id: UUID, customer_id: UUID) -> Balance | None:
        return await self._session.scalar(
            select(Balance).where(
                Balance.tenant_id == tenant_id, Balance.customer_id == customer_id
            )
        )

    async def get_or_create(self, tenant_id: UUID, customer_id: UUID) -> Balance:
        """Balance starts at 0; concurrent creation is resolved by the UNIQUE slot.

        ORM insert ``on_conflict_do_nothing`` rowcount lies - use RETURNING id
        (the project gotcha), then read the row (fresh or pre-existing).
        """
        await self._session.scalar(
            insert(Balance)
            .values(id=uuid4(), tenant_id=tenant_id, customer_id=customer_id, amount=Decimal("0"))
            .on_conflict_do_nothing(constraint="uq_balances_tenant_id_customer_id")
            .returning(Balance.id)
        )
        balance = await self.get(tenant_id, customer_id)
        if balance is None:  # pragma: no cover - the row exists after the upsert
            raise DomainError("Balance not found", code="balance_not_found")
        return balance

    async def get_locked(self, tenant_id: UUID, customer_id: UUID) -> Balance | None:
        """``FOR UPDATE`` + ``populate_existing``: the locked row overwrites a stale
        identity-map object (``expire_on_commit=False`` keeps earlier attributes)."""
        return await self._session.scalar(
            select(Balance)
            .where(Balance.tenant_id == tenant_id, Balance.customer_id == customer_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def append(
        self,
        *,
        tenant_id: UUID,
        customer_id: UUID,
        entry_type: str,
        amount: Decimal,
        currency: str,
        reference: str,
    ) -> BalanceTransaction:
        """Ledger row + balance update in the caller's transaction (no commit).

        Locks the balance, checks the remainder stays >= 0, inserts the ledger
        row (a repeated ``(tenant_id, reference)`` raises ``duplicate_reference``
        and nothing is written), then moves the materialized amount.
        """
        validate_ledger_entry(entry_type, amount, currency, reference)
        await self.get_or_create(tenant_id, customer_id)
        balance = await self.get_locked(tenant_id, customer_id)
        if balance is None:  # pragma: no cover - created just above in this transaction
            raise DomainError("Balance not found", code="balance_not_found")
        new_amount = balance.amount + amount
        if new_amount < 0:
            raise DomainError("Insufficient funds", code="insufficient_funds")
        ledger_id = await self._session.scalar(
            insert(BalanceTransaction)
            .values(
                id=uuid4(),
                tenant_id=tenant_id,
                customer_id=customer_id,
                type=entry_type,
                amount=amount,
                currency=currency,
                reference=reference,
            )
            .on_conflict_do_nothing(constraint="uq_balance_transactions_tenant_id_reference")
            .returning(BalanceTransaction.id)
        )
        if ledger_id is None:
            raise DomainError("Duplicate ledger reference", code="duplicate_reference")
        balance.amount = new_amount
        await self._session.flush()
        row = await self._session.get(BalanceTransaction, ledger_id)
        if row is None:  # pragma: no cover - inserted above
            raise DomainError("Ledger row not found", code="ledger_not_found")
        return row
