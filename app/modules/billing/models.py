"""Billing models (milestone III, task-08): materialized balance + append-only ledger.

``balances`` is the materialized remainder (UNIQUE ``(tenant_id, customer_id)``);
``balance_transactions`` is the immutable source of truth: ``TimestampMixin + Base``
WITHOUT ``SoftDeleteMixin`` (the ledger is never soft-deleted), UNIQUE
``(tenant_id, reference)`` blocks a repeated credit/debit. The owner is ``Customer``
(bot_manager), not the IAM ``User``. One currency per shop
(``tenant_settings.currency``) - no currency column on ``balances`` (approved).
Money is ``Numeric(12,2)`` / ``Decimal`` only, never float. The invariant
``balance.amount == SUM(ledger.amount)`` is maintained by the service (one
transaction) and checked by an integration test.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Numeric,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.shared_kernel.domain.base_entity import BaseEntity, BusinessEntity
from app.shared_kernel.infrastructure.database import Base

__all__ = [
    "BALANCE_TRANSACTION_TYPES",
    "CURRENCIES",
    "NEGATIVE_TYPES",
    "POSITIVE_TYPES",
    "REFERENCE_PREFIXES",
    "Balance",
    "BalanceTransaction",
    "ledger_reference",
]

#: ``balance_transactions.type`` values (TZ:561-567); sign is enforced by the service.
BALANCE_TRANSACTION_TYPES: tuple[str, ...] = (
    "DEPOSIT",
    "PURCHASE",
    "REFUND",
    "COMMISSION",
    "ADJUSTMENT",
)
#: Types that must carry a positive amount (credit).
POSITIVE_TYPES: frozenset[str] = frozenset({"DEPOSIT", "REFUND"})
#: Types that must carry a negative amount (debit).
NEGATIVE_TYPES: frozenset[str] = frozenset({"PURCHASE", "COMMISSION"})
#: Shop currencies (``tenant_settings.currency``).
CURRENCIES: tuple[str, ...] = ("RUB", "USD", "EUR")
#: Allowed reference prefixes: ``payment:<payments.id>`` (DEPOSIT, task-09),
#: ``order:<orders.id>`` (PURCHASE), ``adjustment:<uuid>`` (manual ADJUSTMENT).
REFERENCE_PREFIXES: tuple[str, ...] = ("payment", "order", "adjustment")


def ledger_reference(prefix: str, entity_id: uuid.UUID) -> str:
    """Build the idempotency reference ``<prefix>:<uuid>`` (convention of task-08)."""
    if prefix not in REFERENCE_PREFIXES:
        raise ValueError(f"Unknown ledger reference prefix: {prefix!r}")
    return f"{prefix}:{entity_id}"


class Balance(BusinessEntity, Base):
    """Materialized remainder of one customer in one shop (shop currency).

    Created with 0; every mutation goes through a ledger row in the same
    transaction (:class:`app.modules.billing.service.BalanceService`).
    """

    __tablename__ = "balances"
    __table_args__ = (
        UniqueConstraint("tenant_id", "customer_id"),
        CheckConstraint("amount >= 0", name="amount_non_negative"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("customers.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), nullable=False, default=Decimal("0"), server_default=text("0")
    )


class BalanceTransaction(BaseEntity, Base):
    """Append-only ledger row (R6). No ``SoftDeleteMixin``: the ledger is never
    deleted, UPDATE/DELETE are refused by the service-level mapper guards.

    ``amount`` is signed by ``type`` (DEPOSIT/REFUND +, PURCHASE/COMMISSION -,
    ADJUSTMENT any non-zero); UNIQUE ``(tenant_id, reference)`` makes a repeated
    confirmation a no-op failure instead of a second credit/debit.
    """

    __tablename__ = "balance_transactions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "reference"),
        CheckConstraint(
            "type IN ('DEPOSIT', 'PURCHASE', 'REFUND', 'COMMISSION', 'ADJUSTMENT')",
            name="type",
        ),
        CheckConstraint("amount <> 0", name="amount_non_zero"),
        CheckConstraint("currency IN ('RUB', 'USD', 'EUR')", name="currency"),
        Index(
            "ix_balance_transactions_tenant_customer_created",
            "tenant_id",
            "customer_id",
            "created_at",
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("customers.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    type: Mapped[str] = mapped_column(Text, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(Text, nullable=False)
    reference: Mapped[str] = mapped_column(Text, nullable=False)
