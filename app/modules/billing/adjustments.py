"""Owner-only manual balance ADJUSTMENT (follow-up W2, ledger R6).

One transaction: lock the balance (``FOR UPDATE`` inside
:meth:`BalanceService.append`), append the immutable ledger row
``adjustment:<uuid>``, move the materialized remainder and write the
mandatory ``audit_logs`` row via :class:`SqlAuditLogger` (flush, no commit) -
then commit everything together. Any failure rolls the whole thing back:
no half-written adjustment ever exists. The debit direction is protected
from driving the balance negative (``insufficient_funds``). Superuser gating
lives in the dialog layer (the Binance operations pattern); this service
validates tenant/customer consistency, the amount, the reason and the
optional payment reference. Money is ``Decimal`` only, never float.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Final
from uuid import UUID, uuid4

import structlog
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing.models import Payment, ledger_reference
from app.modules.billing.service import BalanceService
from app.modules.bot_manager.models import Customer
from app.modules.iam.models import DEFAULT_SHOP_CURRENCY, Tenant, TenantSettings
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.events import AuditEvent
from app.shared_kernel.domain.exceptions import DomainError, ValidationError
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    log_display,
    tenant_log_idempotency_key,
)

__all__ = [
    "ADJUSTMENT_MAX_AMOUNT",
    "REASON_MAX_LENGTH",
    "AdjustmentService",
    "validate_adjustment_amount",
    "validate_adjustment_reason",
]

_log = structlog.get_logger(__name__)

#: Sanity limit of ONE manual correction (shop currency, ``Numeric(12,2)``).
ADJUSTMENT_MAX_AMOUNT: Final = Decimal("1000000")
#: Max length of the mandatory reason stored in the audit payload.
REASON_MAX_LENGTH: Final = 500
#: Exclusive upper bound of a telegram_user_id (bigint); mirrors iam BIGINT_MAX
#: (the service layer must not import the iam presentation module).
_TG_ID_MAX: Final = 2**63


def validate_adjustment_amount(amount: Decimal) -> None:
    """Signed non-zero Decimal, <= 2 decimal places, within the sanity limit."""
    if not isinstance(amount, Decimal) or not amount.is_finite() or amount == 0:
        raise ValidationError("Adjustment amount must be a non-zero Decimal", code="invalid_amount")
    if abs(amount) > ADJUSTMENT_MAX_AMOUNT:
        raise ValidationError("Adjustment amount exceeds the limit", code="invalid_amount")
    if amount * 100 != (amount * 100).to_integral_value():
        raise ValidationError("Amount has more than two decimal places", code="invalid_amount")


def validate_adjustment_reason(reason: str) -> None:
    """The reason is mandatory and length-limited (audit trail)."""
    stripped = (reason or "").strip()
    if not stripped or len(stripped) > REASON_MAX_LENGTH:
        raise ValidationError("Adjustment reason is required", code="invalid_reason")


class AdjustmentService:
    """Manual ± correction; commits ledger + balance + audit as ONE transaction."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        audit: SqlAuditLogger | None = None,
        tenant_log: TenantLogPublisher | None = None,
    ) -> None:
        self._session = session
        self._audit = audit or SqlAuditLogger()
        self._balances = BalanceService(session)
        #: Tenant log source (milestone III, stream ``ops``); ``None`` -> nothing published.
        self._tenant_log = tenant_log

    async def _publish_log(
        self,
        *,
        tenant_id: UUID,
        customer: Customer,
        amount: Decimal,
        currency: str,
        reason: str,
        new_amount: Decimal,
        reference: str,
    ) -> None:
        """Append ``balance_adjustment`` to ``tenant.logs`` INSIDE the correction transaction
        (key = the ledger reference ``adjustment:<uuid>`` = the id of the correction).
        """
        if self._tenant_log is None:
            return
        await self._tenant_log.publish(
            self._session,
            tenant_id=tenant_id,
            stream=LogStream.OPS,
            event_type=TenantLogEventType.BALANCE_ADJUSTMENT,
            payload={
                "customer_id": str(customer.id),
                "customer_display": log_display(
                    username=customer.username, telegram_id=customer.telegram_user_id
                ),
                "amount": format(amount, "f"),
                "currency": currency,
                "reason": reason,
                "new_balance": format(new_amount, "f"),
                "reference": reference,
            },
            idempotency_key=tenant_log_idempotency_key(
                TenantLogEventType.BALANCE_ADJUSTMENT, reference
            ),
        )

    # ---------- wizard reads (Owner-only at the dialog layer) ----------
    async def list_tenants(self) -> list[Tenant]:
        return list(
            (
                await self._session.scalars(
                    select(Tenant).where(Tenant.is_deleted.is_(False)).order_by(Tenant.name)
                )
            ).all()
        )

    async def find_customer(self, tenant_id: UUID, ident: str) -> Customer | None:
        """Lookup by telegram_user_id (digits) or customer UUID, tenant-scoped."""
        ident = ident.strip()
        stmt = select(Customer).where(Customer.tenant_id == tenant_id)
        if ident.isascii() and ident.isdigit():
            number = int(ident)
            if not 0 < number < _TG_ID_MAX:
                return None
            stmt = stmt.where(Customer.telegram_user_id == number)
        else:
            try:
                customer_id = UUID(ident)
            except ValueError:
                return None
            stmt = stmt.where(Customer.id == customer_id)
        return await self._session.scalar(stmt)

    async def get_currency(self, tenant_id: UUID) -> str:
        currency = await self._session.scalar(
            select(TenantSettings.currency).where(TenantSettings.tenant_id == tenant_id)
        )
        return currency or DEFAULT_SHOP_CURRENCY

    async def get_balance_amount(self, tenant_id: UUID, customer_id: UUID) -> Decimal:
        balance = await self._balances.get(tenant_id, customer_id)
        return balance.amount if balance is not None else Decimal("0")

    async def payment_exists(self, tenant_id: UUID, payment_id: UUID) -> bool:
        row = await self._session.scalar(
            select(Payment.id).where(
                Payment.id == payment_id,
                Payment.tenant_id == tenant_id,
                Payment.is_deleted.is_(False),
            )
        )
        return row is not None

    # ---------- the correction ----------
    async def adjust(
        self,
        *,
        tenant_id: UUID,
        customer_id: UUID,
        amount: Decimal,
        reason: str,
        actor: int,
        payment_id: UUID | None = None,
        operation_id: UUID | None = None,
    ) -> Decimal:
        """Apply a signed correction and return the NEW balance amount.

        ``operation_id`` (one per wizard attempt) becomes the idempotency
        reference ``adjustment:<uuid>``: a replay hits UNIQUE
        ``(tenant_id, reference)`` and never moves money twice.
        """
        reason = (reason or "").strip()
        validate_adjustment_amount(amount)
        validate_adjustment_reason(reason)
        tenant = await self._session.get(Tenant, tenant_id)
        if tenant is None or tenant.is_deleted:
            raise DomainError("Tenant not found", code="tenant_not_found")
        customer = await self._session.get(Customer, customer_id)
        if customer is None or customer.tenant_id != tenant_id:
            raise DomainError("Customer not found in this tenant", code="customer_not_found")
        currency = await self.get_currency(tenant_id)
        if payment_id is not None and not await self.payment_exists(tenant_id, payment_id):
            raise ValidationError("Payment not found in this tenant", code="invalid_payment")
        reference = ledger_reference("adjustment", operation_id or uuid4())
        try:
            await self._balances.append(
                tenant_id=tenant_id,
                customer_id=customer_id,
                entry_type="ADJUSTMENT",
                amount=amount,
                currency=currency,
                reference=reference,
            )
            balance = await self._balances.get(tenant_id, customer_id)
            if balance is None:  # pragma: no cover - appended above in this transaction
                raise DomainError("Balance not found", code="balance_not_found")
            new_amount = balance.amount
            await self._audit.record(
                self._session,
                AuditEvent(
                    actor_type="user",
                    action="balance_adjustment",
                    tenant_id=tenant_id,
                    actor_id=actor,
                    entity_type="customer",
                    entity_id=customer_id,
                    payload={
                        "customer_id": str(customer_id),
                        "telegram_user_id": customer.telegram_user_id,
                        "amount": format(amount, "f"),
                        "currency": currency,
                        "reason": reason,
                        "payment_id": str(payment_id) if payment_id is not None else None,
                        "reference": reference,
                        "new_balance": format(new_amount, "f"),
                    },
                    result="success",
                ),
            )
            # Tenant log event (same transaction, before the commit; ``ops`` stream).
            await self._publish_log(
                tenant_id=tenant_id,
                customer=customer,
                amount=amount,
                currency=currency,
                reason=reason,
                new_amount=new_amount,
                reference=reference,
            )
            await self._session.commit()
        except DomainError as exc:
            # minus guard / duplicate reference: nothing of this attempt survives
            _log.warning(
                "balance_adjustment_refused",
                code=exc.code,
                actor=actor,
                tenant_id=str(tenant_id),
                customer_id=str(customer_id),
                amount=format(amount, "f"),
                reference=reference,
            )
            await self._session.rollback()
            raise
        except SQLAlchemyError as exc:
            # audit/ledger write failure: roll back EVERYTHING (atomicity)
            _log.error(
                "balance_adjustment_failed",
                actor=actor,
                tenant_id=str(tenant_id),
                customer_id=str(customer_id),
                amount=format(amount, "f"),
                reference=reference,
            )
            await self._session.rollback()
            raise DomainError("Adjustment write failed", code="adjustment_failed") from exc
        return new_amount
