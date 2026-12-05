"""Top-up flow (task-09): invoice creation, PAID confirmation, expiry.

Confirmation is ONE transaction: payments -> PAID, ledger DEPOSIT
(``payment:<id>`` via BalanceService - never Core), balance update, outbox
``billing.events`` (idempotency_key = payment id) and the financial audit row.
A top-up NEVER pays an order and NEVER delivers goods.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing.models import (
    Balance,
    Payment,
    TenantPaymentSettings,
    ledger_reference,
)
from app.modules.billing.providers.base import PaymentProvider, compute_fee
from app.modules.billing.providers.btcpay import BTCPayProvider
from app.modules.billing.publisher import BillingEventsPublisher
from app.modules.billing.service import BalanceService
from app.modules.iam.models import TenantSettings
from app.modules.logging.events import AuditEvent
from app.modules.logging.ports import AuditLogger
from app.shared_kernel.domain.exceptions import DomainError, ValidationError

_log = structlog.get_logger(__name__)

TOPUP_MIN_AMOUNT = Decimal("1.00")
TOPUP_MAX_AMOUNT = Decimal("100000.00")


def build_provider(settings: TenantPaymentSettings) -> PaymentProvider:
    """Factory seam: tests monkeypatch this (real BTCPay calls are forbidden)."""
    return BTCPayProvider(url=settings.url, store_id=settings.store_id, api_key=settings.api_key)


class PaymentSettingsService:
    """Per-tenant BTCPay settings; secrets are EncryptedString columns."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, tenant_id: UUID) -> TenantPaymentSettings | None:
        return await self._session.scalar(
            select(TenantPaymentSettings).where(
                TenantPaymentSettings.tenant_id == tenant_id,
                TenantPaymentSettings.provider == "btcpay",
            )
        )

    async def upsert(self, tenant_id: UUID, **fields: Any) -> TenantPaymentSettings:
        row = await self.get(tenant_id)
        if row is None:
            row = TenantPaymentSettings(tenant_id=tenant_id, provider="btcpay")
            self._session.add(row)
        for name, value in fields.items():
            setattr(row, name, value)
        if "fee_percent" in fields:
            fee = Decimal(str(fields["fee_percent"]))
            if not Decimal("0") <= fee <= Decimal("100"):
                raise ValidationError("Fee must be within 0..100", code="invalid_fee")
        await self._session.commit()
        return row


class TopupService:
    """Invoice creation + idempotent PAID confirmation (caller-owned transactions
    for confirm; create_topup commits its own short transaction)."""

    def __init__(self, session: AsyncSession, *, outbox: Any, audit: AuditLogger) -> None:
        self._session = session
        self._publisher = BillingEventsPublisher(outbox)
        self._audit = audit
        self._balances = BalanceService(session)

    async def create_topup(self, tenant_id: UUID, customer_id: UUID, amount: Decimal) -> Payment:
        if not isinstance(amount, Decimal) or not TOPUP_MIN_AMOUNT <= amount <= TOPUP_MAX_AMOUNT:
            raise ValidationError("Top-up amount out of range", code="invalid_amount")
        settings = await PaymentSettingsService(self._session).get(tenant_id)
        if settings is None or not settings.is_enabled:
            raise DomainError("Top-up is disabled", code="topup_disabled")
        currency = await self._session.scalar(
            select(TenantSettings.currency).where(TenantSettings.tenant_id == tenant_id)
        )
        if currency is None:
            raise DomainError("Store settings not found", code="store_closed")
        fee = compute_fee(amount, settings.fee_percent)
        payment = Payment(
            id=uuid4(),
            tenant_id=tenant_id,
            customer_id=customer_id,
            provider="btcpay",
            amount=amount,
            fee_percent=settings.fee_percent,
            currency=currency,
            status="PENDING",
        )
        invoice = await build_provider(settings).create_invoice(
            amount + fee, currency, payment_id=str(payment.id)
        )
        payment.external_id = invoice.external_id
        payment.checkout_url = invoice.checkout_url
        self._session.add(payment)
        await self._session.commit()
        return payment

    async def get_payment(self, tenant_id: UUID, payment_id: UUID) -> Payment | None:
        return await self._session.scalar(
            select(Payment).where(Payment.tenant_id == tenant_id, Payment.id == payment_id)
        )

    async def confirm_paid(self, payment_id: UUID) -> bool:
        """Idempotent: only a PENDING row transitions; everything in ONE transaction."""
        payment = await self._session.scalar(
            select(Payment)
            .where(Payment.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if payment is None or payment.status != "PENDING":
            return False
        try:
            payment.status = "PAID"
            await self._balances.append(
                tenant_id=payment.tenant_id,
                customer_id=payment.customer_id,
                entry_type="DEPOSIT",
                amount=payment.amount,
                currency=payment.currency,
                reference=ledger_reference("payment", payment.id),
            )
            await self._publisher.publish_transactional(payment.id, self._session)
            balance = await self._session.scalar(
                select(Balance.amount).where(
                    Balance.tenant_id == payment.tenant_id,
                    Balance.customer_id == payment.customer_id,
                )
            )
            await self._audit.record(
                self._session,
                AuditEvent(
                    actor_type="system",
                    action="balance_change",
                    tenant_id=payment.tenant_id,
                    entity_type="payment",
                    entity_id=payment.id,
                    payload={
                        "amount": str(payment.amount),
                        "currency": payment.currency,
                        "balance_after": str(balance),
                        "reference": ledger_reference("payment", payment.id),
                    },
                    result="success",
                ),
            )
            await self._session.commit()
        except BaseException:
            await self._session.rollback()
            raise
        return True

    async def mark_final(self, payment_id: UUID, status: str) -> bool:
        """EXPIRED / FAILED without any credit; only from PENDING (idempotent)."""
        if status not in ("EXPIRED", "FAILED"):
            raise ValidationError("Invalid final status", code="invalid_status")
        payment = await self._session.scalar(
            select(Payment)
            .where(Payment.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if payment is None or payment.status != "PENDING":
            return False
        payment.status = status
        await self._session.commit()
        return True
