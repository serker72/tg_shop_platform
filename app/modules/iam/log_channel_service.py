"""Tenant log channels (milestone III, tenant-log-streams W1): the 3 per-tenant Telegram streams.

``clients`` / ``catalog`` / ``ops`` -> ``chat_id`` (+ optional forum topic ``message_thread_id``)
and ``is_enabled``; one row per ``(tenant_id, stream)``. Same contract as
:class:`~app.modules.iam.admin_service.TenantAdminService`: every call of a user actor requires
``tenants.manage``, every change writes an ``AuditEvent`` in the same transaction, the service
commits the request session itself (it must not hold foreign pending changes), a no-op request
commits the read only. :meth:`TenantLogChannelService.disable_by_system` is the consumer's path
(W3): a permanent Telegram error (chat or thread not found, bot kicked) switches the stream off
with a system audit record carrying the ``reason``; network failures never call it.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any, Final

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.iam.admin_repository import IamAdminRepository
from app.modules.iam.admin_service import (
    INVALID_SETTINGS,
    SESSION_NOT_CLEAN,
    TENANT_NOT_FOUND,
    map_integrity_error,
)
from app.modules.iam.chat_ids import validate_chat_id, validate_thread_id
from app.modules.iam.log_channel_repository import TenantLogChannelRepository
from app.modules.iam.models import LOG_STREAMS, Tenant, TenantLogChannel
from app.modules.iam.permissions import SHOP_LOG_CHANNELS, TENANTS_MANAGE
from app.modules.iam.service import PERMISSION_DENIED, PermissionService
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.events import ActorType, AuditEvent
from app.modules.logging.ports import AuditLogger
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)

__all__ = [
    "INVALID_CHAT_ID",
    "INVALID_LOG_STREAM",
    "INVALID_REASON",
    "INVALID_THREAD_ID",
    "LOG_CHANNEL_ENABLED",
    "LOG_CHANNEL_ENTITY",
    "LOG_CHANNEL_NOT_FOUND",
    "LOG_CHANNEL_SET",
    "UNSET",
    "TenantLogChannelService",
    "UnsetTopic",
    "channel_snapshot",
    "validate_log_stream",
]

# --- constants ---------------------------------------------------------------------------

#: ``entity_type`` of the audit records.
LOG_CHANNEL_ENTITY: Final = "tenant_log_channel"
#: ``action`` of ``set_channel`` (create or change of chat / topic; the stream is switched on).
LOG_CHANNEL_SET: Final = "iam.tenant.log_channel_set"
#: ``action`` of ``set_enabled`` and of the system auto-disable (``before``/``after`` + ``reason``).
LOG_CHANNEL_ENABLED: Final = "iam.tenant.log_channel_enabled"

INVALID_LOG_STREAM: Final = "invalid_log_stream"
INVALID_CHAT_ID: Final = "invalid_chat_id"
INVALID_THREAD_ID: Final = "invalid_thread_id"
INVALID_REASON: Final = "invalid_reason"
LOG_CHANNEL_NOT_FOUND: Final = "log_channel_not_found"

_ACTOR_TYPE_USER: Final[ActorType] = "user"
_ACTOR_TYPE_SYSTEM: Final[ActorType] = "system"
_log = structlog.get_logger(__name__)


# --- pure rules --------------------------------------------------------------------------


def validate_log_stream(stream: str) -> str:
    """One of :data:`~app.modules.iam.models.LOG_STREAMS`.

    ``clients`` / ``catalog`` / ``ops`` / ``stock`` (the 4th stream, task-01c).
    """
    if stream not in LOG_STREAMS:
        raise ValidationError(f"Unknown log stream {stream!r}", code=INVALID_LOG_STREAM)
    return stream


def channel_snapshot(channel: TenantLogChannel) -> dict[str, Any]:
    """Audit / API view of a channel (JSON-safe)."""
    return {
        "stream": channel.stream,
        "chat_id": channel.chat_id,
        "message_thread_id": channel.message_thread_id,
        "is_enabled": channel.is_enabled,
    }


def _chat_id(value: int) -> int:
    try:
        return validate_chat_id(value)
    except ValueError as error:
        raise ValidationError("Invalid chat id", code=INVALID_CHAT_ID) from error


def _thread_id(value: int | None) -> int | None:
    try:
        return validate_thread_id(value)
    except ValueError as error:
        raise ValidationError("Invalid message thread id", code=INVALID_THREAD_ID) from error


class UnsetTopic:
    """Type of :data:`UNSET` - the topic is not given at all (not the same as ``None``)."""

    __slots__ = ()


#: Sentinel of ``set_channel(message_thread_id=...)``: the topic is not given - the current one
#: is kept while the chat id is the same; an explicit ``None`` RESETS the topic (F26, TP-1).
UNSET: Final = UnsetTopic()


class _NoChange(Exception):  # noqa: N818 - internal control-flow signal
    """The requested state already holds: commit the read, skip audit."""


# --- service -----------------------------------------------------------------------------


class TenantLogChannelService:
    """See the module docstring; an instance is bound to one request session."""

    def __init__(
        self,
        session: AsyncSession,
        permissions: PermissionService | None = None,
        *,
        audit: AuditLogger | None = None,
        repository: TenantLogChannelRepository | None = None,
    ) -> None:
        self._session = session
        self._permissions = permissions
        self._audit_logger: AuditLogger = audit or SqlAuditLogger()
        self._repo = repository or TenantLogChannelRepository(session)
        self._iam = IamAdminRepository(session)
        self._noop = False
        #: Nothing is cached here, so there is never a stale cache (``StaleCacheReporting``).
        self.cache_invalidated = True

    @property
    def stale_caches(self) -> tuple[str, ...]:
        """Always empty: the service invalidates no cache."""
        return ()

    # --- reads ---------------------------------------------------------------------------

    async def list_channels(
        self, actor_telegram_id: int, tenant_id: uuid.UUID
    ) -> list[TenantLogChannel]:
        """Configured channels of the tenant (0..3 rows, ordered by stream)."""
        await self._authorize(actor_telegram_id, tenant_id)
        await self._live_tenant(tenant_id)
        return await self._repo.list(tenant_id)

    async def get_channel(
        self, actor_telegram_id: int, tenant_id: uuid.UUID, stream: str
    ) -> TenantLogChannel | None:
        await self._authorize(actor_telegram_id, tenant_id)
        await self._live_tenant(tenant_id)
        return await self._repo.get(tenant_id, validate_log_stream(stream))

    # --- writes --------------------------------------------------------------------------

    async def set_channel(
        self,
        actor_telegram_id: int,
        tenant_id: uuid.UUID,
        stream: str,
        chat_id: int,
        message_thread_id: int | None | UnsetTopic = UNSET,
    ) -> TenantLogChannel:
        """Upsert: a new channel is created enabled, an existing one is switched on (user
        decision: a consciously configured channel is on). The topic: ``UNSET`` (not given)
        keeps the current one while ``chat_id`` is the same (F26); an explicit ``None`` resets
        it; a changed ``chat_id`` drops it (a topic belongs to its chat); a number sets it."""
        stream = validate_log_stream(stream)
        chat_id = _chat_id(chat_id)
        topic: int | None | UnsetTopic = (
            message_thread_id
            if isinstance(message_thread_id, UnsetTopic)
            else _thread_id(message_thread_id)
        )
        async with self._transaction():
            await self._authorize(actor_telegram_id, tenant_id)
            await self._live_tenant(tenant_id)
            channel = await self._repo.get(tenant_id, stream, for_update=True)
            if channel is None:
                channel = TenantLogChannel(
                    tenant_id=tenant_id,
                    stream=stream,
                    chat_id=chat_id,
                    message_thread_id=None if isinstance(topic, UnsetTopic) else topic,
                    is_enabled=True,
                )
                await self._repo.add(channel)
                before: dict[str, Any] | None = None
            else:
                before = channel_snapshot(channel)
                if channel.chat_id != chat_id:
                    channel.chat_id = chat_id  # a new chat: the topic of the old one is dropped
                    channel.message_thread_id = None if isinstance(topic, UnsetTopic) else topic
                elif not isinstance(topic, UnsetTopic):
                    channel.message_thread_id = topic  # the same chat: a new topic or a reset
                channel.is_enabled = True
                await self._repo.update(channel)
                if before == channel_snapshot(channel):
                    raise _NoChange
            await self._audit(
                actor_telegram_id,
                LOG_CHANNEL_SET,
                channel=channel,
                tenant_id=tenant_id,
                before=before,
                after=channel_snapshot(channel),
            )
        return channel

    async def set_enabled(
        self, actor_telegram_id: int, tenant_id: uuid.UUID, stream: str, is_enabled: bool
    ) -> TenantLogChannel:
        """Switch a configured channel on/off; an unknown one is ``log_channel_not_found``."""
        stream = validate_log_stream(stream)
        if not isinstance(is_enabled, bool):
            raise ValidationError("is_enabled must be a bool", code=INVALID_SETTINGS)
        async with self._transaction():
            await self._authorize(actor_telegram_id, tenant_id)
            await self._live_tenant(tenant_id)
            channel = await self._repo.get(tenant_id, stream, for_update=True)
            if channel is None:
                raise EntityNotFoundError("Log channel not found", code=LOG_CHANNEL_NOT_FOUND)
            before = channel_snapshot(channel)
            if channel.is_enabled is is_enabled:
                raise _NoChange
            channel.is_enabled = is_enabled
            await self._repo.update(channel)
            await self._audit(
                actor_telegram_id,
                LOG_CHANNEL_ENABLED,
                channel=channel,
                tenant_id=tenant_id,
                before={"is_enabled": before["is_enabled"]},
                after={"is_enabled": is_enabled},
                extra={"stream": stream},
            )
        return channel

    async def disable_by_system(
        self, tenant_id: uuid.UUID, stream: str, reason: str
    ) -> TenantLogChannel | None:
        """Consumer path (W3): switch the stream off after a PERMANENT Telegram error.

        System audit record with the ``reason`` (the consumer notifies the ``tenants.manage``
        holders separately). ``None`` when there is no enabled channel (nothing to do).
        """
        stream = validate_log_stream(stream)
        reason = reason.strip()
        if not reason:
            raise ValidationError("reason must not be empty", code=INVALID_REASON)
        channel: TenantLogChannel | None = None
        async with self._transaction():
            channel = await self._repo.get(tenant_id, stream, for_update=True)
            if channel is None or not channel.is_enabled:
                raise _NoChange
            before = channel_snapshot(channel)
            channel.is_enabled = False
            await self._repo.update(channel)
            await self._audit(
                None,
                LOG_CHANNEL_ENABLED,
                channel=channel,
                extra={"stream": stream},
                tenant_id=tenant_id,
                before=before,
                after=channel_snapshot(channel),
                reason=reason,
            )
        return None if self._noop else channel

    # --- plumbing (pattern of ``_AdminService``) ----------------------------------------

    async def _authorize(self, actor_telegram_id: int, tenant_id: uuid.UUID) -> None:
        """``shop.log_channels`` of this tenant OR the global ``tenants.manage`` (task-01a),
        live actor row (a missing/inactive actor is ``permission_denied``)."""
        if self._permissions is None:
            raise PermissionDeniedError(
                f"Permission denied: {TENANTS_MANAGE}", code=PERMISSION_DENIED
            )
        try:
            await self._permissions.require(actor_telegram_id, SHOP_LOG_CHANNELS, tenant_id)
        except DomainError as exc:
            if exc.code != PERMISSION_DENIED:
                raise
            await self._permissions.require(actor_telegram_id, TENANTS_MANAGE)
        actor = await self._iam.get_user_by_telegram_id(actor_telegram_id)
        if actor is None or not actor.is_active:
            raise PermissionDeniedError(
                f"Permission denied: {TENANTS_MANAGE}", code=PERMISSION_DENIED
            )

    async def _live_tenant(self, tenant_id: uuid.UUID) -> None:
        stmt = (
            select(Tenant).where(Tenant.id == tenant_id).execution_options(populate_existing=True)
        )
        tenant = (await self._session.scalars(stmt)).one_or_none()
        if tenant is None or tenant.is_deleted:
            raise EntityNotFoundError("Tenant not found", code=TENANT_NOT_FOUND)

    async def _audit(
        self,
        actor_telegram_id: int | None,
        action: str,
        *,
        channel: TenantLogChannel,
        tenant_id: uuid.UUID,
        before: Mapping[str, Any] | None,
        after: Mapping[str, Any] | None,
        reason: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """``actor_id=None`` -> system record (``actor_type="system"``); in the caller's tx.
        ``extra`` - more top-level payload fields (e.g. ``stream`` of the on/off events)."""
        system = actor_telegram_id is None
        payload: dict[str, Any] = {"before": dict(before or {}), "after": dict(after or {})}
        payload.update(extra or {})
        if reason is not None:
            payload["reason"] = reason
        await self._audit_logger.record(
            self._session,
            AuditEvent(
                actor_type=_ACTOR_TYPE_SYSTEM if system else _ACTOR_TYPE_USER,
                action=action,
                tenant_id=tenant_id,
                actor_id=actor_telegram_id,
                entity_type=LOG_CHANNEL_ENTITY,
                entity_id=channel.id,
                payload=payload,
                result="success",
            ),
        )

    def _ensure_clean_session(self) -> None:
        for name in ("new", "dirty", "deleted"):
            if getattr(self._session, name, None):
                raise ValidationError(
                    "Session holds foreign pending changes", code=SESSION_NOT_CLEAN
                )

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        """Commit on success; :class:`_NoChange` -> commit the read only; error -> rollback."""
        self._ensure_clean_session()
        self._noop = False
        try:
            yield
            await self._session.commit()
        except _NoChange:
            # Nothing pending: commit ends the read transaction (and its row locks) without
            # expiring the loaded objects (``rollback`` would).
            await self._session.commit()
            self._noop = True
        except IntegrityError as error:
            await self._session.rollback()
            raise map_integrity_error(error) from error
        except BaseException:
            await self._session.rollback()
            raise
