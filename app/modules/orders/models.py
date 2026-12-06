"""Order models (milestone III, task-08): instant PAID orders + item links.

An order is N units of ONE product (no multi-position cart in III). Prices are a
snapshot of the effective placement price at purchase time. ``order_items`` links
the order to the concrete ``product_items``: the partial UNIQUE
``(product_item_id) WHERE NOT is_unlimited`` guarantees a finite unit is sold
exactly once at the DB level; an unlimited unit stays AVAILABLE and is linked to
many orders (``is_unlimited`` is a snapshot column, approved mechanics).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.shared_kernel.domain.base_entity import BusinessEntity
from app.shared_kernel.infrastructure.database import Base

__all__ = ["ORDER_STATUSES", "Order", "OrderItem"]

#: ``orders.status`` values: instant payment only in III; CANCELLED/REFUNDED are IV.
ORDER_STATUSES: tuple[str, ...] = ("PAID",)


class Order(BusinessEntity, Base):
    """A paid purchase of ``quantity`` units of one product by a ``Customer``."""

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("unit_price >= 0", name="unit_price_non_negative"),
        CheckConstraint("total_amount >= 0", name="total_amount_non_negative"),
        CheckConstraint("currency IN ('RUB', 'USD', 'EUR')", name="currency"),
        CheckConstraint("status IN ('PAID')", name="status"),
        # task-10 §7: the redelivery scan (delivered_at IS NULL), ordered by created_at.
        Index(
            "ix_orders_redelivery_scan",
            "created_at",
            postgresql_where=text("delivered_at IS NULL"),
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
    product_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("products.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    is_unlimited: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    currency: Mapped[str] = mapped_column(Text, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="PAID", server_default=text("'PAID'")
    )
    #: task-10 §7: NULL until the media of all units reached the customer.
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivery_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )


class OrderItem(BusinessEntity, Base):
    """Order <-> product-item link. ``order_id`` leads the composite UNIQUE (FK
    guard); ``product_item_id`` leads the partial UNIQUE index for finite units.
    RESTRICT from product_items keeps the SOLD history for IV disputes."""

    __tablename__ = "order_items"
    __table_args__ = (
        UniqueConstraint("order_id", "product_item_id"),
        Index(
            "ix_order_items_finite_unit",
            "product_item_id",
            unique=True,
            postgresql_where=text("NOT is_unlimited"),
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )
    product_item_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("product_items.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    is_unlimited: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
