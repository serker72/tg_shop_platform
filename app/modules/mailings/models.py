"""Mailings models (task 13b): button templates, mailings and per-recipient deliveries.

The tables carry exactly the columns of the task spec (no soft delete): button templates
are hard-deleted from the panel; a mailing keeps a frozen ``buttons_snapshot`` so editing
or deleting a template never changes a launched mailing. ``mailings.bot_id`` is the fixed
sender (T3-a) and never changes between retries. ``mailing_deliveries`` is UNIQUE on
``(mailing_id, customer_id)``: a redelivered command never inflates the counters.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared_kernel.infrastructure.database import Base

__all__ = [
    "BUTTON_TYPE_LINK",
    "DELIVERY_STATUSES",
    "DELIVERY_STATUS_BLOCKED",
    "DELIVERY_STATUS_FAILED",
    "DELIVERY_STATUS_PENDING",
    "DELIVERY_STATUS_SENT",
    "MAILING_BUTTON_TYPES",
    "MAILING_MEDIA_TYPES",
    "MAILING_STATUSES",
    "MAILING_STATUS_COMPLETED",
    "MAILING_STATUS_DRAFT",
    "MAILING_STATUS_FAILED",
    "MAILING_STATUS_QUEUED",
    "MAILING_STATUS_RUNNING",
    "Mailing",
    "MailingButton",
    "MailingDelivery",
]

#: Allowed ``mailing_buttons.button_type`` values (DB CHECK); ``link`` opens a URL, the
#: catalog types are delivered as storefront entry buttons (III), ``contest`` is a IV stub.
BUTTON_TYPE_LINK: Final = "link"
MAILING_BUTTON_TYPES: tuple[str, ...] = ("category", "subcategory", "product", "link", "contest")
#: Allowed ``mailings.media_type`` values (DB CHECK).
MAILING_MEDIA_TYPES: tuple[str, ...] = ("text", "photo", "video", "animation", "document")

MAILING_STATUS_DRAFT: Final = "DRAFT"
MAILING_STATUS_QUEUED: Final = "QUEUED"
MAILING_STATUS_RUNNING: Final = "RUNNING"
MAILING_STATUS_COMPLETED: Final = "COMPLETED"
MAILING_STATUS_FAILED: Final = "FAILED"
#: Allowed ``mailings.status`` values (DB CHECK).
MAILING_STATUSES: tuple[str, ...] = (
    MAILING_STATUS_DRAFT,
    MAILING_STATUS_QUEUED,
    MAILING_STATUS_RUNNING,
    MAILING_STATUS_COMPLETED,
    MAILING_STATUS_FAILED,
)

DELIVERY_STATUS_PENDING: Final = "PENDING"
DELIVERY_STATUS_SENT: Final = "SENT"
DELIVERY_STATUS_BLOCKED: Final = "BLOCKED"
DELIVERY_STATUS_FAILED: Final = "FAILED"
#: Allowed ``mailing_deliveries.status`` values (DB CHECK). PENDING freezes recipients at
#: launch (R4-a); the consumer settles each to a terminal status.
DELIVERY_STATUSES: tuple[str, ...] = (
    DELIVERY_STATUS_PENDING,
    DELIVERY_STATUS_SENT,
    DELIVERY_STATUS_BLOCKED,
    DELIVERY_STATUS_FAILED,
)


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


class MailingButton(Base):
    """Reusable inline button template of a shop; ``target_value`` - ID or URL, no FK."""

    __tablename__ = "mailing_buttons"
    __table_args__ = (
        CheckConstraint(f"button_type IN ({_in(MAILING_BUTTON_TYPES)})", name="button_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    label: Mapped[str] = mapped_column(Text, nullable=False)
    button_type: Mapped[str] = mapped_column(Text, nullable=False)
    target_value: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return (
            f"MailingButton(id={self.id!s}, tenant_id={self.tenant_id!s}, "
            f"button_type={self.button_type!r}, label={self.label!r})"
        )


class Mailing(Base):
    """One mailing of a shop from a fixed sender bot; counters aggregate deliveries."""

    __tablename__ = "mailings"
    __table_args__ = (
        CheckConstraint(f"media_type IN ({_in(MAILING_MEDIA_TYPES)})", name="media_type"),
        CheckConstraint(f"status IN ({_in(MAILING_STATUSES)})", name="status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: Sender bot (T3-a): fixed at creation, never changed between retries.
    bot_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    media_type: Mapped[str] = mapped_column(Text, nullable=False, server_default="text")
    #: StorageService key ``mailings/<tenant_id>/<mailing_id>/<filename>``; NULL - text only.
    media_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Frozen button snapshot taken at launch; survives template edits/deletion.
    buttons_snapshot: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=sa_text("'[]'::jsonb")
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=MAILING_STATUS_DRAFT)
    total_recipients: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    sent_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    blocked_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_by: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: R2-a claim heartbeat; a RUNNING mailing with an expired claim can be re-taken.
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: F2 fencing: the replica holding the claim; heartbeat/release/finish match it.
    claim_owner: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return (
            f"Mailing(id={self.id!s}, tenant_id={self.tenant_id!s}, bot_id={self.bot_id!s}, "
            f"status={self.status!r}, sent_count={self.sent_count!r})"
        )


class MailingDelivery(Base):
    """Terminal delivery result for one recipient; UNIQUE(mailing_id, customer_id)."""

    __tablename__ = "mailing_deliveries"
    __table_args__ = (
        CheckConstraint(f"status IN ({_in(DELIVERY_STATUSES)})", name="status"),
        UniqueConstraint("mailing_id", "customer_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    mailing_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("mailings.id", ondelete="CASCADE"), nullable=False
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return (
            f"MailingDelivery(id={self.id!s}, mailing_id={self.mailing_id!s}, "
            f"customer_id={self.customer_id!s}, status={self.status!r})"
        )
