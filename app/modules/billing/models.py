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
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared_kernel.domain.base_entity import BaseEntity, BusinessEntity
from app.shared_kernel.infrastructure.database import Base
from app.shared_kernel.infrastructure.encrypted_string import EncryptedString

__all__ = [
    "BALANCE_TRANSACTION_TYPES",
    "CURRENCIES",
    "NEGATIVE_TYPES",
    "POSITIVE_TYPES",
    "REFERENCE_PREFIXES",
    "Balance",
    "BalanceTransaction",
    "PAYMENT_STATUSES",
    "Payment",
    "PlatformPaymentSettings",
    "TenantPaymentSettings",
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


#: ``payments.status`` values (task-09): PENDING -> PAID / EXPIRED / FAILED.
PAYMENT_STATUSES: tuple[str, ...] = ("PENDING", "PAID", "EXPIRED", "FAILED")


class Payment(BusinessEntity, Base):
    """A BTCPay top-up invoice. ``amount`` is the credited sum (the fee is added
    on top in the invoice total); UNIQUE ``(tenant_id, provider, external_id)``
    blocks a duplicate invoice import. A top-up never pays an order."""

    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint("tenant_id", "provider", "external_id"),
        CheckConstraint("provider IN ('btcpay', 'cryptobot', 'binance')", name="provider"),
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("fee_percent >= 0 AND fee_percent <= 100", name="fee_percent_range"),
        CheckConstraint("currency IN ('RUB', 'USD', 'EUR')", name="currency"),
        CheckConstraint("status IN ('PENDING', 'PAID', 'EXPIRED', 'FAILED')", name="status"),
        # task-01b (decision 3a): GLOBAL txid claim - one deposit txid can never
        # credit two tenants (the per-tenant UNIQUE above is not enough).
        Index(
            "uq_payments_binance_txid",
            "provider",
            "external_id",
            unique=True,
            postgresql_where=text("provider = 'binance'"),
        ),
        # Unique crypto-amount tail among PENDING rows of the same coin.
        Index(
            "uq_payments_binance_pending_tail",
            "coin",
            "crypto_amount",
            unique=True,
            postgresql_where=text("provider = 'binance' AND status = 'PENDING'"),
        ),
        # task-01d: one ACTIVE btcpay invoice per (tenant, customer, amount).
        Index(
            "uq_payments_btcpay_pending",
            "tenant_id",
            "customer_id",
            "amount",
            unique=True,
            postgresql_where=text("status = 'PENDING' AND provider = 'btcpay'"),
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
    provider: Mapped[str] = mapped_column(
        Text, nullable=False, default="btcpay", server_default=text("'btcpay'")
    )
    external_id: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    fee_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal("0"), server_default=text("0")
    )
    currency: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="PENDING", server_default=text("'PENDING'"), index=True
    )
    checkout_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # task-01b: binance deposit attribution (NULL for invoice providers).
    crypto_amount: Mapped[Decimal | None] = mapped_column(Numeric(36, 18), nullable=True)
    coin: Mapped[str | None] = mapped_column(Text, nullable=True)
    network: Mapped[str | None] = mapped_column(Text, nullable=True)


class TenantPaymentSettings(BusinessEntity, Base):
    """Per-tenant BTCPay credentials (``accounting.manage`` gates edits).

    ``api_key`` / ``webhook_secret`` are :class:`EncryptedString` columns: the DB
    stores ciphertext, never plaintext; secrets never enter logs or FSM data.
    """

    __tablename__ = "tenant_payment_settings"
    __table_args__ = (
        UniqueConstraint("tenant_id", "provider"),
        CheckConstraint("fee_percent >= 0 AND fee_percent <= 100", name="fee_percent_range"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(
        Text, nullable=False, default="btcpay", server_default=text("'btcpay'")
    )
    url: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    store_id: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    api_key: Mapped[str] = mapped_column(
        EncryptedString, nullable=False, default="", server_default=text("''")
    )
    webhook_secret: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    fee_percent: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal("0"), server_default=text("0")
    )
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )


class PlatformPaymentSettings(BusinessEntity, Base):
    """PLATFORM-level provider credentials (task-01b, decision 4a): one row per
    provider, managed ONLY by a superuser. ``api_key``/``api_secret`` are
    EncryptedString; per-tenant rows never duplicate the keys.

    ``address_cache`` is JSONB ``{"<COIN>:<network>": {address, memo, fetched_at}}``:
    the deposit address belongs to the single platform account, the cache is
    tiny (<= supported coins) and needs no FK/FK-index of its own - a separate
    table would add schema weight without any relational benefit (approved
    choice: JSONB over a table).
    """

    __tablename__ = "platform_payment_settings"
    __table_args__ = (UniqueConstraint("provider"),)

    provider: Mapped[str] = mapped_column(
        Text, nullable=False, default="binance", server_default=text("'binance'")
    )
    api_key: Mapped[str] = mapped_column(
        EncryptedString, nullable=False, default="", server_default=text("''")
    )
    api_secret: Mapped[str] = mapped_column(
        EncryptedString, nullable=False, default="", server_default=text("''")
    )
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    address_cache: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # task-01b fix-1 (variant A): {"RUB": "<units per 1 USD>", "EUR": "..."},
    # set manually by the superuser; USD = 1 implicitly. Missing/invalid rate
    # makes the binance gateway unavailable for that shop currency.
    fiat_rates: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


class WithdrawAddress(BusinessEntity, Base):
    """PLATFORM withdrawal allowlist (task-01c): withdraw is allowed ONLY to a
    (coin, network, address) row here; CRUD is superuser-only server-side."""

    __tablename__ = "addresses_withdraw"
    __table_args__ = (
        UniqueConstraint("coin", "network", "address", name="uq_addresses_withdraw_target"),
    )

    coin: Mapped[str] = mapped_column(Text, nullable=False)
    network: Mapped[str] = mapped_column(Text, nullable=False)
    address: Mapped[str] = mapped_column(Text, nullable=False)
    address_tag: Mapped[str | None] = mapped_column(Text, nullable=True)
    label: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    created_by: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )


class BinanceOperation(BusinessEntity, Base):
    """LOCAL idempotency guard (task-01c): the operation UUID is the PK and the
    withdrawOrderId; the row is committed BEFORE the API call, a repeat submit
    hits the PK and never issues a second call. One minimal registry for
    withdraw|redeem|convert (params JSONB); no FKs - platform level."""

    __tablename__ = "binance_operations"
    __table_args__ = (
        # C3-7: serves the SQL target filter of the withdraw() in-flight guard
        # (migration binance_guard_perf; expressions + partial predicate).
        Index(
            "ix_binance_operations_withdraw_guard",
            text("(params->>'coin')"),
            text("(params->>'network')"),
            text("(params->>'address')"),
            postgresql_where=text(
                "op_type = 'withdraw' AND status IN ('CREATED', 'ERROR', 'RETRYING')"
            ),
        ),
    )

    op_type: Mapped[str] = mapped_column(Text, nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="CREATED", server_default=text("'CREATED'")
    )
    external_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    actor_id: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
