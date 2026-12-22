"""``SystemSettingsService``: write use cases of the ``system_settings`` singleton (R-II.5).

Every mutating method follows the IAM write-service pattern (``app.modules.iam.admin_service``):

1. ``PermissionService.require(actor, settings.manage)`` before any write;
2. validation of the range (the CHECK constraints of the table mirror it);
3. ``set_retention`` only: lock ``partman.part_config`` rows FIRST (``FOR UPDATE``, the lock
   order of :func:`app.modules.logging.retention.sync_retention`), then the settings row,
   then update ``part_config.retention`` in the same transaction (guard -> rollback);
4. an ``AuditLogger`` record in the SAME transaction (``before`` / ``after``);
5. ``commit`` (any error -> rollback, nothing is written);
6. strictly AFTER the commit: :meth:`SystemSettingsCache.invalidate` (every change: bump of
   ``settings:gen`` - every process sees the new row on its next read) and, for the IAM
   cache TTL, ``PermissionService.invalidate_all``.

A request that changes nothing commits the read transaction and writes neither audit nor
invalidation (``_noop``). After every call :attr:`cache_invalidated` tells whether Redis
confirmed every invalidation (``False`` -> stored, but other processes may read the old
settings snapshot / permission TTL until the key TTL; counted in
``iam_cache_invalidation_failures_total{scope="settings"|"all"}``).

**Session contract.** The service commits the request session itself, so it must not hold
foreign pending changes on entry (``session_not_clean``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from typing import Any, Final

import structlog
from psycopg import Error as PsycopgError
from psycopg import errors as pg_errors
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.iam.metrics import (
    CacheInvalidationFailures,
    iam_cache_invalidation_failures_total,
)
from app.modules.iam.models import Tenant, User
from app.modules.iam.permissions import SETTINGS_MANAGE
from app.modules.iam.service import PermissionService
from app.modules.logging import retention
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.events import AuditEvent
from app.modules.logging.ports import AuditLogger
from app.modules.system.cache import SystemSettingsCache
from app.modules.system.models import (
    FILE_LOGS_RETENTION_DAYS_MAX,
    FILE_LOGS_RETENTION_DAYS_MIN,
    RETENTION_MONTHS_MAX,
    RETENTION_MONTHS_MIN,
    SystemSettings,
)
from app.modules.system.repository import SystemSettingsRepository
from app.shared_kernel.domain.exceptions import DomainError, PermissionDeniedError, ValidationError
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    log_display,
    unique_log_key,
)

__all__ = [
    "IAM_CACHE_TTL_SECONDS_MAX",
    "IAM_CACHE_TTL_SECONDS_MIN",
    "INVALID_FILE_LOGS_RETENTION",
    "INVALID_IAM_CACHE_TTL",
    "INVALID_MAINTENANCE_FLAG",
    "INVALID_RETENTION",
    "LOCK_TIMEOUT_MS",
    "RETENTION_CONFIG_ERROR",
    "RETENTION_GUARD",
    "SETTINGS_BUSY",
    "SESSION_NOT_CLEAN",
    "SystemSettingsService",
    "validate_file_logs_days",
    "validate_iam_cache_ttl",
    "validate_retention_months",
]

INVALID_FILE_LOGS_RETENTION: Final = "invalid_file_logs_retention"
INVALID_IAM_CACHE_TTL: Final = "invalid_iam_cache_ttl"
INVALID_MAINTENANCE_FLAG: Final = "invalid_maintenance_flag"
INVALID_RETENTION: Final = "invalid_retention"
RETENTION_GUARD: Final = "retention_guard"
#: ``part_config`` rows missing / invalid stored value (not the audit_logs guard).
RETENTION_CONFIG_ERROR: Final = "retention_config_error"
#: A row lock was not granted within :data:`LOCK_TIMEOUT_MS` (``lock_not_available``).
SETTINGS_BUSY: Final = "settings_busy"
SESSION_NOT_CLEAN: Final = "session_not_clean"
#: ``SET LOCAL lock_timeout`` of every write transaction: a long ``part_config`` /
#: ``system_settings`` lock holder must not hang the bot handler.
LOCK_TIMEOUT_MS: Final = 5000

#: IAM snapshot TTL bounds (seconds): 1 s .. 30 days (the table CHECK only demands > 0).
IAM_CACHE_TTL_SECONDS_MIN: Final = 1
IAM_CACHE_TTL_SECONDS_MAX: Final = 30 * 24 * 60 * 60

_ENTITY: Final = "system_settings"
_UPDATE_RETENTION = text(
    "UPDATE partman.part_config SET retention = :retention WHERE parent_table = :parent_table"
)
_log = structlog.get_logger(__name__)


class _NoChange(Exception):  # noqa: N818 - internal control-flow signal
    """The requested state already holds."""


def _int_in(value: object, low: int, high: int, *, code: str, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValidationError(f"{field} must be an integer in [{low}, {high}]", code=code)
    return value


def validate_retention_months(value: object, field: str = "retention_months") -> int:
    return _int_in(
        value, RETENTION_MONTHS_MIN, RETENTION_MONTHS_MAX, code=INVALID_RETENTION, field=field
    )


def validate_file_logs_days(value: object) -> int:
    return _int_in(
        value,
        FILE_LOGS_RETENTION_DAYS_MIN,
        FILE_LOGS_RETENTION_DAYS_MAX,
        code=INVALID_FILE_LOGS_RETENTION,
        field="file_logs_retention_days",
    )


def validate_iam_cache_ttl(value: object) -> int:
    return _int_in(
        value,
        IAM_CACHE_TTL_SECONDS_MIN,
        IAM_CACHE_TTL_SECONDS_MAX,
        code=INVALID_IAM_CACHE_TTL,
        field="iam_cache_ttl_seconds",
    )


def _state(settings: SystemSettings) -> dict[str, Any]:
    return {
        "is_maintenance_mode": settings.is_maintenance_mode,
        "iam_cache_ttl_seconds": settings.iam_cache_ttl_seconds,
        "user_activity_retention_months": settings.user_activity_retention_months,
        "audit_logs_retention_months": settings.audit_logs_retention_months,
        "file_logs_retention_days": settings.file_logs_retention_days,
        "global_requires_moderation": settings.global_requires_moderation,
    }


class SystemSettingsService:
    """Write service of the platform settings; bound to one request session (sequential use)."""

    def __init__(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        *,
        settings_cache: SystemSettingsCache | None = None,
        audit: AuditLogger | None = None,
        invalidation_failures: CacheInvalidationFailures = iam_cache_invalidation_failures_total,
        lock_timeout_ms: int = LOCK_TIMEOUT_MS,
        tenant_log: TenantLogPublisher | None = None,
    ) -> None:
        self._lock_timeout_ms = int(lock_timeout_ms)
        self._session = session
        self._permissions = permissions
        #: Tenant log source of the global moderation switch (fix-wave III, task 4, stream
        #: ``ops``); ``None`` -> nothing published.
        self._tenant_log = tenant_log
        self._settings_cache = settings_cache
        self._audit_logger: AuditLogger = audit or SqlAuditLogger()
        self._repo = SystemSettingsRepository(session)
        self._failures = invalidation_failures
        self._noop = False
        self.cache_invalidated = True
        #: Caches not reset by the last call (``"settings"`` / ``"permissions"``): picks the
        #: warning text of the Master Bot dialog.
        self._stale_caches: list[str] = []

    @property
    def stale_caches(self) -> tuple[str, ...]:
        """Caches the last call did not reset (``"settings"`` / ``"permissions"``)."""
        return tuple(self._stale_caches)

    # --- reads -----------------------------------------------------------------------------

    async def get(self) -> SystemSettings:
        """Current settings (read access is checked by the caller: panel getters)."""
        return await self._repo.get()

    # --- writes ----------------------------------------------------------------------------

    async def set_maintenance(self, actor_telegram_id: int, enabled: bool) -> SystemSettings:
        if not isinstance(enabled, bool):
            raise ValidationError("enabled must be bool", code=INVALID_MAINTENANCE_FLAG)
        settings = await self._change(
            actor_telegram_id, "system.settings.maintenance", {"is_maintenance_mode": enabled}
        )
        await self._publish()
        return settings

    async def set_iam_cache_ttl(self, actor_telegram_id: int, seconds: int) -> SystemSettings:
        value = validate_iam_cache_ttl(seconds)
        settings = await self._change(
            actor_telegram_id, "system.settings.iam_cache_ttl", {"iam_cache_ttl_seconds": value}
        )
        await self._publish(permissions=True)
        return settings

    async def set_retention(
        self,
        actor_telegram_id: int,
        user_activity_months: int | None = None,
        audit_logs_months: int | None = None,
    ) -> SystemSettings:
        """Store the given retention value(s) and sync ``partman.part_config`` in one
        transaction. ``None`` keeps the column: its value comes from the row read under
        ``FOR UPDATE`` (no lost update of a concurrent change of the other column)."""
        values: dict[str, int] = {}
        if user_activity_months is not None:
            values["user_activity_retention_months"] = validate_retention_months(
                user_activity_months, "user_activity_months"
            )
        if audit_logs_months is not None:
            values["audit_logs_retention_months"] = validate_retention_months(
                audit_logs_months, "audit_logs_months"
            )
        if not values:
            raise ValidationError(
                "user_activity_months or audit_logs_months is required", code=INVALID_RETENTION
            )
        settings = await self._change(
            actor_telegram_id, "system.settings.retention", values, sync_partman=True
        )
        await self._publish()
        return settings

    async def set_file_logs_retention_days(
        self, actor_telegram_id: int, days: int
    ) -> SystemSettings:
        value = validate_file_logs_days(days)
        settings = await self._change(
            actor_telegram_id,
            "system.settings.file_logs_retention",
            {"file_logs_retention_days": value},
        )
        await self._publish()
        return settings

    async def set_global_requires_moderation(
        self, actor_telegram_id: int, enabled: bool
    ) -> SystemSettings:
        """Global moderation toggle: super-admin ONLY, checked on the server (not just
        button visibility). A settings.manage holder who is not a superuser is refused."""
        if not isinstance(enabled, bool):
            raise ValidationError("enabled must be bool", code="invalid_moderation_flag")
        snapshot = await self._permissions.get_snapshot(actor_telegram_id)
        if not snapshot.is_superuser:
            raise PermissionDeniedError(
                "system.settings.global_moderation", code="permission_denied"
            )
        settings = await self._change(
            actor_telegram_id,
            "system.settings.global_moderation",
            {"global_requires_moderation": enabled},
        )
        await self._publish()
        await self._log_global_moderation(actor_telegram_id, settings)
        return settings

    async def _log_global_moderation(
        self, actor_telegram_id: int, settings: SystemSettings
    ) -> None:
        """Fix-wave III, task 4: ONE ``settings_change`` (stream ``ops``) per ACTIVE shop after
        the global moderation switch; ``_NoChange`` propagates from ``_change`` (no events).

        The events are appended to the outbox in their own transaction right after the settings
        commit (the settings transaction of :meth:`_change` is closed by then). A failure of
        the log append is logged as ``global_moderation_log_failed`` (warning) and its
        transaction is rolled back: the administrator never sees it, the setting stays stored.
        """
        if self._tenant_log is None:
            return
        enabled = bool(settings.global_requires_moderation)
        # ``_change`` raises ``_NoChange`` when the state is the same, so after a successful
        # switch of this boolean the previous value is its complement.
        before = not enabled
        changes = {"global_requires_moderation": {"before": before, "after": enabled}}
        try:
            # Every read of the log append is inside the guard: a failure of ANY step after
            # the settings commit (the tenant / actor SELECTs included) is never shown to
            # the administrator.
            tenants = list(
                await self._session.execute(
                    select(Tenant.id, Tenant.name).where(
                        Tenant.is_active.is_(True), Tenant.is_deleted.is_(False)
                    )
                )
            )
            if not tenants:
                return
            row = (
                await self._session.execute(
                    select(User.telegram_user_name, User.telegram_user_id).where(
                        User.telegram_user_id == actor_telegram_id
                    )
                )
            ).one_or_none()
            actor_display = log_display(
                username=row[0] if row is not None else None,
                telegram_id=row[1] if row is not None else actor_telegram_id,
            )
            for tenant_id, tenant_name in tenants:
                await self._tenant_log.publish(
                    self._session,
                    tenant_id=tenant_id,
                    stream=LogStream.OPS,
                    event_type=TenantLogEventType.SETTINGS_CHANGE,
                    payload={
                        "changes": changes,
                        "actor_display": actor_display,
                        "shop_name": tenant_name,
                    },
                    idempotency_key=unique_log_key(TenantLogEventType.SETTINGS_CHANGE),
                )
            await self._session.commit()
        except Exception as exc:  # noqa: BLE001 - the log must never break the switch
            # The events are best effort (fix-wave III, task 4): the setting is already
            # stored, the administrator is not told about a log failure.
            with suppress(Exception):  # the rollback may fail on a broken connection too
                await self._session.rollback()
            _log.warning(
                "global_moderation_log_failed",
                actor=actor_telegram_id,
                enabled=enabled,
                error=str(exc),
            )

    # --- internals -------------------------------------------------------------------------

    async def _publish(self, *, permissions: bool = False) -> None:
        """After a committed change: drop the settings snapshot (and the permission snapshots
        when their TTL changed); a failure is counted and reported via ``cache_invalidated``."""
        if self._noop:
            return
        if self._settings_cache is not None and not (await self._settings_cache.invalidate()).ok:
            self.cache_invalidated = False
            self._stale_caches.append("settings")
            self._failures.inc(scope="settings")
            _log.error("system_settings_snapshot_invalidation_failed")
        if permissions and not (await self._permissions.invalidate_all()).ok:
            self.cache_invalidated = False
            self._stale_caches.append("permissions")
            self._failures.inc(scope="all")
            _log.error("system_settings_cache_invalidation_failed")

    async def _change(
        self,
        actor_telegram_id: int,
        action: str,
        values: Mapping[str, Any],
        *,
        sync_partman: bool = False,
    ) -> SystemSettings:
        async with self._transaction():
            await self._session.execute(
                text(f"SET LOCAL lock_timeout = '{self._lock_timeout_ms}ms'")
            )
            await self._permissions.require(actor_telegram_id, SETTINGS_MANAGE)
            config_rows = await self._lock_part_config() if sync_partman else []
            settings = await self._repo.get_for_update()
            before = _state(settings)
            for key, value in values.items():
                setattr(settings, key, value)
            after = _state(settings)
            synced: list[dict[str, Any]] = []
            if sync_partman:
                synced = await self._sync_partman(settings, config_rows)
            if before == after and not synced:
                raise _NoChange
            await self._session.flush()
            await self._audit_logger.record(
                self._session,
                AuditEvent(
                    actor_type="user",
                    action=action,
                    tenant_id=None,
                    actor_id=actor_telegram_id,
                    entity_type=_ENTITY,
                    entity_id=None,
                    payload={
                        "before": {k: before[k] for k in values},
                        "after": {k: after[k] for k in values},
                        **({"partman": synced} if synced else {}),
                    },
                    result="success",
                ),
            )
        if not self._noop and before != after:
            changed = [key for key in values if before[key] != after[key]]
            _log.info(
                "system_settings_changed",
                action=action,
                actor_id=actor_telegram_id,
                before={key: before[key] for key in changed},
                after={key: after[key] for key in changed},
            )
        return settings

    async def _lock_part_config(self) -> list[retention.PartConfigRow]:
        result = await self._session.execute(text(retention.SELECT_PART_CONFIG))
        return [
            retention.PartConfigRow(
                parent_table=str(row[0]),
                retention=row[1],
                retention_schema=row[2],
                retention_keep_table=row[3],
                retention_keep_index=row[4],
            )
            for row in result.all()
        ]

    async def _sync_partman(
        self, settings: SystemSettings, rows: list[retention.PartConfigRow]
    ) -> list[dict[str, Any]]:
        """Guarded plan of :mod:`app.modules.logging.retention`, applied in this transaction."""
        try:
            changes = retention.plan_changes(
                (settings.user_activity_retention_months, settings.audit_logs_retention_months),
                rows,
            )
        except retention.PartmanRetentionGuardError as error:
            raise DomainError(str(error), code=RETENTION_GUARD) from error
        except retention.RetentionSyncError as error:
            # PartConfigMissingError / InvalidRetentionError: broken config, not the guard.
            raise DomainError(str(error), code=RETENTION_CONFIG_ERROR) from error
        synced = []
        for change in changes:
            if not change.changed:
                continue
            await self._session.execute(
                _UPDATE_RETENTION,
                {"retention": change.new, "parent_table": change.parent_table},
            )
            synced.append({"table": change.parent_table, "old": change.old, "new": change.new})
        return synced

    def _ensure_clean_session(self) -> None:
        for name in ("new", "dirty", "deleted"):
            if getattr(self._session, name, None):
                raise ValidationError(
                    "Session holds foreign pending changes", code=SESSION_NOT_CLEAN
                )

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        self._ensure_clean_session()
        self._noop = False
        self.cache_invalidated = True
        self._stale_caches = []
        try:
            yield
            await self._session.commit()
        except _NoChange:
            await self._session.commit()
            self._noop = True
        except DBAPIError as error:
            await self._session.rollback()
            orig = error.orig
            if isinstance(orig, pg_errors.LockNotAvailable):
                raise DomainError(
                    "system settings are locked by another transaction", code=SETTINGS_BUSY
                ) from error
            if isinstance(orig, PsycopgError) and retention.is_db_guard_error(orig):
                raise DomainError(
                    "partman retention guard rejected the change", code=RETENTION_GUARD
                ) from error
            raise
        except BaseException:
            await self._session.rollback()
            raise
