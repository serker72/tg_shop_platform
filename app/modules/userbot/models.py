"""Userbot models (milestone III, task-03).

``tenant_userbot_sessions`` binds a tenant to one dedicated ``purpose=userbot``
proxy (UNIQUE ``proxy_id``; the composite FK ``(proxy_id, proxy_purpose)`` against
``proxies(id, purpose)`` enforces the purpose at the database level). The
StringSession is stored only encrypted (``EncryptedString`` -> TEXT); the phone is
stored masked only. ``userbot_mailings`` carries the schedule
(``frequency_minutes`` +/- ``interval_minutes``, DB CHECK ``0 <= interval <
frequency``) and the consented ``chat_ids`` frozen at creation; the composite FK
``(session_id, tenant_id)`` enforces tenant consistency in the database.

``userbot_platform_settings`` holds the platform-level Telegram ``api_id`` /
``api_hash`` (D3, superadmin-managed, same storage pattern as the billing
``PlatformPaymentSettings`` Binance keys: ``api_hash`` is ``EncryptedString``).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.modules.bot_manager.models import PROXY_PURPOSE_USERBOT
from app.shared_kernel.domain.base_entity import BaseEntity, BusinessEntity
from app.shared_kernel.infrastructure.database import Base
from app.shared_kernel.infrastructure.encrypted_string import EncryptedString

__all__ = [
    "MAILING_STATUSES",
    "MAILING_STATUS_IDLE",
    "MAILING_STATUS_PAUSED",
    "MAILING_STATUS_QUEUED",
    "MAILING_STATUS_RUNNING",
    "MEDIA_TYPES",
    "SESSION_STATUSES",
    "SESSION_STATUS_ACTIVE",
    "SESSION_STATUS_BANNED",
    "SESSION_STATUS_INVALID",
    "USERBOT_SETTINGS_ID",
    "UserbotMailing",
    "UserbotPlatformSettings",
    "UserbotSession",
]

SESSION_STATUS_ACTIVE: Final = "ACTIVE"
SESSION_STATUS_INVALID: Final = "INVALID"
SESSION_STATUS_BANNED: Final = "BANNED"
SESSION_STATUSES: tuple[str, ...] = (
    SESSION_STATUS_ACTIVE,
    SESSION_STATUS_INVALID,
    SESSION_STATUS_BANNED,
)

MAILING_STATUS_IDLE: Final = "IDLE"
MAILING_STATUS_QUEUED: Final = "QUEUED"
MAILING_STATUS_RUNNING: Final = "RUNNING"
MAILING_STATUS_PAUSED: Final = "PAUSED"
MAILING_STATUSES: tuple[str, ...] = (
    MAILING_STATUS_IDLE,
    MAILING_STATUS_QUEUED,
    MAILING_STATUS_RUNNING,
    MAILING_STATUS_PAUSED,
)

#: No buttons: userbot group notifications are text/media only (spec task-03).
MEDIA_TYPES: tuple[str, ...] = ("text", "photo", "video", "animation", "document")

#: Fixed singleton id of the platform credentials row (system_settings pattern).
USERBOT_SETTINGS_ID: Final = uuid.UUID("00000000-0000-0000-0000-0000000000b3")


def _in_check(column: str, values: tuple[str, ...]) -> str:
    return column + " IN (" + ", ".join(f"'{value}'" for value in values) + ")"


class UserbotSession(BusinessEntity, Base):
    """Telethon session of a tenant employee account (consent-based, D1/D4).

    ``encrypted_session`` is NULL until the login flow completes; ``phone_masked``
    never contains the full number. ``created_by_tg_id`` is the Master Bot admin
    to notify on INVALID/BANNED (worker report, task-03 p.5).
    """

    __tablename__ = "tenant_userbot_sessions"
    __table_args__ = (
        UniqueConstraint("id", "tenant_id", name="uq_userbot_sessions_id_tenant"),
        CheckConstraint(_in_check("status", SESSION_STATUSES), name="status"),
        CheckConstraint("proxy_purpose = 'userbot'", name="proxy_purpose_userbot"),
        ForeignKeyConstraint(
            ["proxy_id", "proxy_purpose"],
            ["proxies.id", "proxies.purpose"],
            name="fk_userbot_sessions_proxy_purpose",
            ondelete="RESTRICT",
        ),
        # G8: partial UNIQUE - tombstoned sessions free the proxy for re-onboarding.
        Index(
            "uq_tenant_userbot_sessions_proxy_id",
            "proxy_id",
            unique=True,
            postgresql_where=sa_text("is_deleted = false"),
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    phone_masked: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: StringSession, encrypted at rest; never logged / never in repr.
    encrypted_session: Mapped[str | None] = mapped_column(EncryptedString(), nullable=True)
    #: Dedicated userbot proxy, strictly 1:1 (UNIQUE). FK is the composite one above.
    proxy_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    proxy_purpose: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=PROXY_PURPOSE_USERBOT, index=True
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=SESSION_STATUS_ACTIVE, index=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_tg_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    def __repr__(self) -> str:
        # Never include encrypted_session / phone_masked: reprs end up in logs.
        return (
            f"UserbotSession(id={self.id!s}, tenant_id={self.tenant_id!s}, "
            f"proxy_id={self.proxy_id!s}, status={self.status!r})"
        )


class UserbotMailing(BusinessEntity, Base):
    """Scheduled notification into explicitly consented Telegram groups.

    ``chat_ids`` is the frozen allowlist (JSONB array of ints); the worker still
    re-checks availability at runtime before every send (D4). ``next_run_at`` is
    recomputed as ``frequency +/- interval`` on every enqueue in the same
    transaction as the QUEUED transition and the outbox append.
    """

    __tablename__ = "userbot_mailings"
    __table_args__ = (
        CheckConstraint(_in_check("status", MAILING_STATUSES), name="status"),
        CheckConstraint(_in_check("media_type", MEDIA_TYPES), name="media_type"),
        CheckConstraint("frequency_minutes >= 1", name="frequency_positive"),
        CheckConstraint(
            "interval_minutes >= 0 AND interval_minutes < frequency_minutes",
            name="interval_bounds",
        ),
        ForeignKeyConstraint(
            ["session_id", "tenant_id"],
            ["tenant_userbot_sessions.id", "tenant_userbot_sessions.tenant_id"],
            name="fk_userbot_mailings_session_tenant",
            ondelete="RESTRICT",
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    chat_ids: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, server_default=sa_text("'[]'::jsonb")
    )
    #: C2-3: chat_id(str) -> access_hash captured at consent fixation; the worker
    #: builds InputPeerChannel from it (StringSession persists no entity cache).
    chat_access: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=sa_text("'{}'::jsonb")
    )
    text: Mapped[str] = mapped_column(Text, nullable=False, server_default=sa_text("''"))
    media_type: Mapped[str] = mapped_column(Text, nullable=False, server_default=sa_text("'text'"))
    media_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    frequency_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    interval_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("0")
    )
    next_run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=MAILING_STATUS_IDLE, index=True
    )
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return (
            f"UserbotMailing(id={self.id!s}, tenant_id={self.tenant_id!s}, "
            f"session_id={self.session_id!s}, status={self.status!r})"
        )


class UserbotPlatformSettings(BaseEntity, Base):
    """Platform Telegram api credentials (D3): one row, superadmin-managed.

    ``api_hash`` is encrypted exactly like the Binance ``api_key`` of
    ``PlatformPaymentSettings``; neither value is ever logged.
    """

    __tablename__ = "userbot_platform_settings"

    api_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    api_hash: Mapped[str | None] = mapped_column(EncryptedString(), nullable=True)

    def __repr__(self) -> str:
        return f"UserbotPlatformSettings(id={self.id!s}, api_id_set={self.api_id is not None})"
