"""Proxy pool use cases (decisions.md "Пул прокси", docs/ops/bot-runtime.md).

Standalone writes own commit/rollback (the session must hold no pending changes).
Transactional assignment leaves commit/rollback of the outer transaction to the caller.
Rows are locked with ``FOR UPDATE`` + ``populate_existing``; database audit records
are written in the same transaction.

**Lock order: proxy row, then bot row** (``assign_proxy``, ``register_strike``, ``ban``),
so parallel assignment and quarantine/ban never deadlock. The number of bots of a proxy is
never stored: ``COUNT(bots WHERE proxy_id AND NOT is_deleted)`` is recounted under the
``FOR UPDATE`` lock of the proxy row, so parallel assignments never exceed
``PROXY_MAX_BOTS_PER_IP``.
"""

from __future__ import annotations

import enum
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, Protocol, overload
from uuid import UUID

import structlog
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import ProxySettings
from app.core.proxy_url import mask_proxy_url, validate_proxy_url
from app.modules.bot_manager.lease import BotLease
from app.modules.bot_manager.metrics import LabeledCounter, proxy_failure_verdicts_total
from app.modules.bot_manager.models import (
    PROXY_PURPOSE_STORE_BOT,
    PROXY_PURPOSE_USERBOT,
    PROXY_PURPOSES,
    PROXY_STATUS_ACTIVE,
    PROXY_STATUS_BANNED,
    PROXY_STATUS_QUARANTINE,
    Bot,
    Proxy,
)
from app.modules.bot_manager.proxy_health import ProxyHealthTracker, StrikeLeaseLostError
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.modules.bot_manager.repository import BotRepository
from app.modules.iam.admin_service import CONFLICT, SESSION_NOT_CLEAN, map_integrity_error
from app.modules.iam.permissions import PROXIES_MANAGE
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.events import AuditEvent
from app.modules.logging.ports import AuditLogger
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityAlreadyExistsError,
    EntityNotFoundError,
    ValidationError,
)
from app.shared_kernel.infrastructure.generational_cache import REDIS_ERRORS

__all__ = [
    "BOT_NOT_FOUND",
    "INVALID_PROXY_CAPACITY",
    "INVALID_PROXY_PURPOSE",
    "INVALID_PROXY_URL",
    "NO_PROXY_AVAILABLE",
    "PROXY_CAPACITY_BELOW_LOAD",
    "PROXY_EXISTS",
    "PROXY_IN_USE",
    "PROXY_NOT_FOUND",
    "PROXY_STATUS_CHANGED",
    "FailureVerdict",
    "NoProxyAvailableError",
    "PermissionChecker",
    "ProxyPoolService",
    "ProxySummary",
    "ProxyVersion",
    "ProxyUrlChangedError",
    "StrikeResult",
    "ValidatedProxyAssignment",
    "VerdictKind",
    "proxy_url_hash",
]

BOT_NOT_FOUND: Final = "bot_not_found"
INVALID_PROXY_URL: Final = "invalid_proxy_url"
NO_PROXY_AVAILABLE: Final = "no_proxy_available"
PROXY_EXISTS: Final = "proxy_exists"
PROXY_NOT_FOUND: Final = "proxy_not_found"
PROXY_STATUS_CHANGED: Final = "proxy_status_changed"
INVALID_PROXY_PURPOSE: Final = "invalid_proxy_purpose"
INVALID_PROXY_CAPACITY: Final = "invalid_proxy_capacity"
PROXY_IN_USE: Final = "proxy_in_use"
PROXY_CAPACITY_BELOW_LOAD: Final = "proxy_capacity_below_load"
_LAST_ERROR_MAX: Final = 500
#: Re-reads of ``bots.proxy_id`` when it changes concurrently during ``assign_proxy``.
_ASSIGN_ATTEMPTS: Final = 3

VerdictKind = Literal["strike", "outage", "single_proxy", "deduplicated", "error"]
_log = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ProxyVersion:
    status: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ProxySummary:
    id: UUID
    label: str | None
    masked_url: str
    version: ProxyVersion
    strike_count: int
    bot_count: int
    bot_limit: int
    last_ban_at: datetime | None
    purpose: str
    max_bindings: int
    reserved: bool

    @property
    def status(self) -> str:
        return self.version.status


def _utcnow() -> datetime:
    return datetime.now(UTC)


def proxy_url_hash(url: str) -> str:
    """sha256 of the normalized URL (``proxies.url_hash``)."""
    return hashlib.sha256(validate_proxy_url(url).encode()).hexdigest()


class NoProxyAvailableError(DomainError):
    """No ACTIVE proxy has a free slot."""

    def __init__(self, message: str = "No proxy available", *, code: str | None = None) -> None:
        super().__init__(message, code=code or NO_PROXY_AVAILABLE)


class ProxyUrlChangedError(DomainError):
    """The proxy still has a free slot, but its endpoint needs revalidation."""

    def __init__(self) -> None:
        super().__init__("Proxy URL changed", code="proxy_url_changed")


class PermissionChecker(Protocol):
    async def require(
        self, telegram_user_id: int, slug: str, tenant_id: UUID | None = None
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class StrikeResult:
    """``applied=False`` - deduplicated (one strike per window) or the proxy is not ACTIVE."""

    applied: bool
    quarantined: bool = False
    released_bot_ids: tuple[UUID, ...] = ()


@dataclass(frozen=True, slots=True)
class FailureVerdict:
    """Decision of :meth:`ProxyPoolService.report_failure`; ``released_bot_ids`` - bots
    unbound by a quarantine (to restart / reassign, task 11)."""

    verdict: VerdictKind
    released_bot_ids: tuple[UUID, ...] = ()


@dataclass(frozen=True, slots=True, repr=False)
class ValidatedProxyAssignment:
    """Exact getMe endpoint and a callback to save an unbound bot in the same session.

    The callback runs after the proxy lock is acquired, may flush, and must not commit.
    """

    proxy_id: UUID
    url: str
    save_bot: Callable[[], Awaitable[Bot]]


class _Bind(enum.Enum):
    BOUND = "bound"
    UNAVAILABLE = "unavailable"
    CHANGED = "changed"


class _Abort(Exception):  # noqa: N818 - internal control-flow signal
    def __init__(self, outcome: _Bind) -> None:
        super().__init__(outcome.value)
        self.outcome = outcome


class ProxyPoolService:
    """Assignment, strikes, quarantine and manual management of the proxy pool.

    Bound to one session; not for concurrent use.
    """

    def __init__(
        self,
        session: AsyncSession,
        settings: ProxySettings,
        tracker: ProxyHealthTracker,
        *,
        permissions: PermissionChecker | None = None,
        audit: AuditLogger | None = None,
        clock: Callable[[], datetime] = _utcnow,
        verdicts: LabeledCounter = proxy_failure_verdicts_total,
    ) -> None:
        self._session = session
        self._settings = settings
        self._tracker = tracker
        self._permissions = permissions
        self._audit_logger: AuditLogger = audit or SqlAuditLogger()
        self._clock = clock
        self._verdicts = verdicts
        self._repo = ProxyRepository(session)
        self._bots = BotRepository(session)

    # --- plumbing ---------------------------------------------------------------------
    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        session = self._session
        if session.new or session.dirty or session.deleted:
            raise DomainError("Session has pending changes", code=SESSION_NOT_CLEAN)
        try:
            yield
            await session.commit()
        except IntegrityError as error:
            await session.rollback()
            constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
            if constraint == "uq_proxies_url_hash":
                raise EntityAlreadyExistsError("Proxy already exists", code=PROXY_EXISTS) from None
            raise map_integrity_error(error) from None
        except BaseException:
            await session.rollback()
            raise

    async def _require(self, actor: int) -> None:
        if self._permissions is None:
            raise RuntimeError("ProxyPoolService needs a PermissionChecker for manual actions")
        await self._permissions.require(actor, PROXIES_MANAGE)

    async def _audit(
        self, action: str, proxy: Proxy, payload: Mapping[str, Any], *, actor: int | None = None
    ) -> None:
        await self._audit_logger.record(
            self._session,
            AuditEvent(
                actor_type="system" if actor is None else "user",
                actor_id=actor,
                action=action,
                entity_type="proxy",
                entity_id=proxy.id,
                payload=dict(payload),
            ),
        )

    async def _locked_proxy(self, proxy_id: UUID) -> Proxy:
        proxy = await self._repo.get(proxy_id, for_update=True)
        if proxy is None:
            raise EntityNotFoundError("Proxy not found", code=PROXY_NOT_FOUND)
        return proxy

    # --- assignment -------------------------------------------------------------------
    async def get_available_proxy(
        self, current_id: UUID | None = None, *, exclude: set[UUID] | None = None
    ) -> Proxy | None:
        """Keep an active assigned proxy, or select an unattempted free candidate."""
        if current_id is not None:
            current = await self._repo.get(current_id)
            if (
                current is not None
                and current.status == PROXY_STATUS_ACTIVE
                and current.purpose == PROXY_PURPOSE_STORE_BOT
            ):
                return current
        return await self._repo.pick_available(
            self._settings.proxy_max_bots_per_ip, exclude=exclude
        )

    async def _assign_validated_proxy(self, assignment: ValidatedProxyAssignment) -> Bot:
        # Reject races before touching the bot; rollback of the savepoint releases
        # the rejected proxy lock before the caller tries getMe on another candidate.
        async with self._session.begin_nested():
            proxy = await self._repo.get(assignment.proxy_id, for_update=True)
            if (
                proxy is None
                or proxy.status != PROXY_STATUS_ACTIVE
                or proxy.purpose != PROXY_PURPOSE_STORE_BOT
                or await self._repo.bot_count(proxy.id)
                >= min(self._settings.proxy_max_bots_per_ip, proxy.max_bindings)
            ):
                raise NoProxyAvailableError
            if proxy.url != assignment.url:
                raise ProxyUrlChangedError
            bot = await assignment.save_bot()
            bot.proxy_id = proxy.id
            await self._session.flush()
        return bot

    async def _try_bind(
        self,
        bot_id: UUID,
        proxy_id: UUID,
        *,
        expected: UUID | None,
        keep: bool,
        before_bind: Callable[[Bot], Awaitable[None]] | None = None,
    ) -> _Bind:
        """In a savepoint: lock the proxy, recount, lock the bot, re-check its proxy and
        bind. A rejected proxy releases its lock (savepoint rollback)."""
        try:
            async with self._session.begin_nested():
                proxy = await self._repo.get(proxy_id, for_update=True)
                if (
                    proxy is None
                    or proxy.status != PROXY_STATUS_ACTIVE
                    or proxy.purpose != PROXY_PURPOSE_STORE_BOT
                ):
                    raise _Abort(_Bind.UNAVAILABLE)
                # Effective limit (D1-a): env value is the global IP cap.
                limit = min(self._settings.proxy_max_bots_per_ip, proxy.max_bindings)
                count = await self._repo.bot_count(proxy_id)
                # ``keep``: the bot is already counted - stay while not overfull.
                if count > limit or (not keep and count >= limit):
                    raise _Abort(_Bind.UNAVAILABLE)
                bot = await self._bots.get(bot_id, for_update=True)
                if bot is None:
                    raise EntityNotFoundError("Bot not found", code=BOT_NOT_FOUND)
                if bot.proxy_id != expected:
                    raise _Abort(_Bind.CHANGED)
                if before_bind is not None:
                    await before_bind(bot)
                if not keep:
                    bot.proxy_id = proxy_id
                    await self._session.flush()
        except _Abort as abort:
            return abort.outcome
        return _Bind.BOUND

    async def _assign_proxy(
        self, bot_id: UUID, *, before_bind: Callable[[Bot], Awaitable[None]] | None = None
    ) -> UUID:
        """Assign without starting or committing a transaction."""
        # Global cap for the candidate SQL; the per-proxy LEAST is applied in the repository.
        limit = self._settings.proxy_max_bots_per_ip
        for _ in range(_ASSIGN_ATTEMPTS):
            row = await self._repo.bot_proxy_id(bot_id)
            if row is None:
                raise EntityNotFoundError("Bot not found", code=BOT_NOT_FOUND)
            (current,) = row
            if current is not None:
                outcome = await self._try_bind(
                    bot_id, current, expected=current, keep=True, before_bind=before_bind
                )
                if outcome is _Bind.BOUND:
                    return current
                if outcome is _Bind.CHANGED:
                    continue
            changed = False
            for candidate in await self._repo.available_ids(limit, exclude=current):
                outcome = await self._try_bind(
                    bot_id, candidate, expected=current, keep=False, before_bind=before_bind
                )
                if outcome is _Bind.BOUND:
                    _log.info("proxy_assigned", bot_id=str(bot_id), proxy_id=str(candidate))
                    return candidate
                if outcome is _Bind.CHANGED:
                    changed = True
                    break
            if not changed:
                raise NoProxyAvailableError
        raise DomainError("Bot proxy changed concurrently", code=CONFLICT)

    @overload
    async def assign_proxy(self, bot_id: UUID) -> UUID: ...

    @overload
    async def assign_proxy(self, bot_id: ValidatedProxyAssignment) -> Bot: ...

    async def assign_proxy(self, bot_id: UUID | ValidatedProxyAssignment) -> UUID | Bot:
        """Assign a proxy; only the standalone UUID mode commits."""
        if isinstance(bot_id, ValidatedProxyAssignment):
            return await self._assign_validated_proxy(bot_id)
        async with self._transaction():
            return await self._assign_proxy(bot_id)

    async def assign_proxy_in_transaction(
        self, bot_id: UUID, *, before_bind: Callable[[Bot], Awaitable[None]] | None = None
    ) -> UUID:
        """Bind without commit so a caller can atomically save related changes.

        The caller owns rollback/commit. When the endpoint has already been validated,
        use ``assign_proxy(ValidatedProxyAssignment(...))`` instead of reselecting it.
        """
        return await self._assign_proxy(bot_id, before_bind=before_bind)

    async def release_proxy(self, bot_id: UUID, *, commit: bool = True) -> UUID | None:
        """Release a bot proxy; ``commit=False`` uses the caller transaction."""
        if not commit:
            bot = await self._bots.get(bot_id, for_update=True)
            if bot is None:
                raise EntityNotFoundError("Bot not found", code=BOT_NOT_FOUND)
            previous = bot.proxy_id
            if previous is not None:
                bot.proxy_id = None
                await self._session.flush()
            return previous
        async with self._transaction():
            return await self.release_proxy(bot_id, commit=False)

    # --- failures ---------------------------------------------------------------------
    async def report_failure(
        self,
        proxy_id: UUID,
        exc: BaseException | None = None,
        *,
        fence: Callable[[], Awaitable[None]] | None = None,
        lease: BotLease | None = None,
    ) -> FailureVerdict:
        """Strike only when the other ACTIVE proxies work (pool correlation).

        Fail-closed: a Redis or database error (deadlock included) gives ``error`` - no
        strike, logged and counted, never raised to the poller.
        """
        reason = type(exc).__name__ if exc is not None else "failure"
        try:
            if fence is not None:
                await fence()
            verdict = await self._decide(proxy_id, reason, fence=fence, lease=lease)
        except (*REDIS_ERRORS, SQLAlchemyError, StrikeLeaseLostError) as error:
            _log.warning(
                "proxy_failure_verdict_error", proxy_id=str(proxy_id), error=type(error).__name__
            )
            verdict = FailureVerdict("error")
        self._verdicts.inc(verdict.verdict)
        return verdict

    async def _decide(
        self,
        proxy_id: UUID,
        reason: str,
        *,
        fence: Callable[[], Awaitable[None]] | None = None,
        lease: BotLease | None = None,
    ) -> FailureVerdict:
        async with self._transaction():
            active = await self._repo.active_ids()
        if proxy_id not in active:
            return FailureVerdict("deduplicated")  # quarantined / banned / not a store_bot proxy
        if len(active) == 1:
            _log.warning("proxy_single_failure", proxy_id=str(proxy_id), reason=reason)
            return FailureVerdict("single_proxy")
        others = [item for item in active if item != proxy_id]
        health = await self._tracker.pool_health(others)
        if health.ok == 0 or health.failed / health.total >= self._settings.proxy_outage_ratio:
            if fence is not None:
                await fence()
            if lease is None:
                await self._tracker.set_outage()
            elif not await self._tracker.set_outage(lease=lease):
                return FailureVerdict("deduplicated")
            _log.warning(
                "telegram_outage_suspected",
                proxy_id=str(proxy_id),
                ok_others=health.ok,
                failed_others=health.failed,
                others=health.total,
            )
            return FailureVerdict("outage")
        strike = await self.register_strike(
            proxy_id, reason, allow_fallback=False, fence=fence, lease=lease
        )
        if not strike.applied:
            return FailureVerdict("deduplicated")
        return FailureVerdict("strike", strike.released_bot_ids)

    async def register_strike(
        self,
        proxy_id: UUID,
        reason: str,
        *,
        allow_fallback: bool = True,
        fence: Callable[[], Awaitable[None]] | None = None,
        lease: BotLease | None = None,
    ) -> StrikeResult:
        """At most one strike per window (Redis ``SET NX EX``); ``>=
        PROXY_STRIKES_TO_QUARANTINE`` -> quarantine + all bots unbound.

        Only ``store_bot`` proxies are ever struck: a userbot proxy gives ``applied=False``.
        Redis unavailable: ``allow_fallback=True`` (direct call) dedups by ``last_strike_at``
        in PostgreSQL, ``False`` (from :meth:`report_failure`) re-raises. A failed
        transaction frees the taken dedup key (best effort).
        """
        fallback = False
        token: str | None = None
        try:
            token = await self._tracker.try_acquire_strike(proxy_id, lease=lease)
        except REDIS_ERRORS as error:
            if not allow_fallback or lease is not None:
                raise
            _log.warning("proxy_strike_dedup_fallback", error=type(error).__name__)
            fallback = True
        if token is None and not fallback:
            return StrikeResult(applied=False)
        try:
            return await self._apply_strike(proxy_id, reason, pg_dedup=fallback, fence=fence)
        except BaseException:
            if token is not None:
                await self._tracker.release_strike(proxy_id, token)
            raise

    async def _apply_strike(
        self,
        proxy_id: UUID,
        reason: str,
        *,
        pg_dedup: bool,
        fence: Callable[[], Awaitable[None]] | None = None,
    ) -> StrikeResult:
        window = timedelta(seconds=self._settings.proxy_strike_window_seconds)
        async with self._transaction():
            proxy = await self._repo.get(proxy_id, for_update=True)
            if proxy is None or proxy.status != PROXY_STATUS_ACTIVE:
                return StrikeResult(applied=False)
            if proxy.purpose != PROXY_PURPOSE_STORE_BOT:
                # Strikes/quarantine belong to the store pool only (D3-a); userbot
                # health is never punished automatically, even via a direct call.
                return StrikeResult(applied=False)
            now = self._clock()
            if pg_dedup and proxy.last_strike_at is not None:
                if now - proxy.last_strike_at < window:
                    return StrikeResult(applied=False)
            if fence is not None:
                await fence()
            proxy.strike_count += 1
            proxy.last_strike_at = now
            proxy.last_error = reason[:_LAST_ERROR_MAX]
            released: tuple[UUID, ...] = ()
            quarantined = proxy.strike_count >= self._settings.proxy_strikes_to_quarantine
            if quarantined:
                proxy.status = PROXY_STATUS_QUARANTINE
                proxy.last_ban_at = now
                if proxy.purpose == PROXY_PURPOSE_USERBOT:
                    # Defensive (the guard above excludes userbots): never keep a marker.
                    proxy.reserved_by = None
                released = await self._repo.release_bots(proxy_id)
            await self._session.flush()
            await self._audit(
                "proxy.quarantine" if quarantined else "proxy.strike",
                proxy,
                {
                    "reason": proxy.last_error,
                    "strike_count": proxy.strike_count,
                    "released_bots": [str(item) for item in released],
                },
            )
            if fence is not None:
                await fence()
        _log.warning(
            "proxy_strike",
            proxy_id=str(proxy_id),
            strike_count=proxy.strike_count,
            quarantined=quarantined,
            released_bots=len(released),
        )
        return StrikeResult(applied=True, quarantined=quarantined, released_bot_ids=released)

    async def rehabilitate(self, now: datetime | None = None) -> int:
        """Quarantine older than ``PROXY_QUARANTINE_DAYS`` -> active; idempotent."""
        moment = now or self._clock()
        cutoff = moment - timedelta(days=self._settings.proxy_quarantine_days)
        async with self._transaction():
            count = await self._repo.rehabilitate(cutoff)
        if count:
            _log.info("proxies_rehabilitated", count=count)
        return count

    # --- manual management (P5) -------------------------------------------------------
    async def require_manage(self, actor: int) -> None:
        await self._require(actor)

    def _summary(self, proxy: Proxy, count: int) -> ProxySummary:
        userbot = proxy.purpose == PROXY_PURPOSE_USERBOT
        reserved = proxy.reserved_by is not None
        return ProxySummary(
            id=proxy.id,
            label=proxy.label,
            masked_url=mask_proxy_url(proxy.url),
            version=ProxyVersion(proxy.status, proxy.updated_at),
            strike_count=proxy.strike_count,
            # userbot occupancy is the reservation marker (0/1), not the bot COUNT.
            bot_count=(1 if reserved else 0) if userbot else count,
            bot_limit=(
                1 if userbot else min(self._settings.proxy_max_bots_per_ip, proxy.max_bindings)
            ),
            last_ban_at=proxy.last_ban_at,
            purpose=proxy.purpose,
            max_bindings=proxy.max_bindings,
            reserved=reserved,
        )

    async def list_proxies(self, actor: int) -> list[ProxySummary]:
        await self._require(actor)
        return [self._summary(proxy, count) for proxy, count in await self._repo.list_with_load()]

    async def get_proxy(self, proxy_id: UUID, actor: int) -> ProxySummary:
        await self._require(actor)
        row = await self._repo.get_with_load(proxy_id)
        if row is None:
            raise EntityNotFoundError("Proxy not found", code=PROXY_NOT_FOUND)
        return self._summary(*row)

    @staticmethod
    def _check_version(proxy: Proxy, expected: ProxyVersion | None) -> None:
        if expected is not None and expected != ProxyVersion(proxy.status, proxy.updated_at):
            raise DomainError("Proxy changed since confirmation", code=PROXY_STATUS_CHANGED)

    async def add(
        self,
        url: str,
        label: str | None,
        actor: int,
        *,
        purpose: str = PROXY_PURPOSE_STORE_BOT,
        max_bindings: int = 1,
    ) -> UUID:
        """Add a proxy; the URL is normalized (scheme/host lower-cased) before hashing."""
        await self._require(actor)
        try:
            value = validate_proxy_url(url)
        except ValueError as error:
            raise ValidationError(str(error), code=INVALID_PROXY_URL) from None
        if purpose not in PROXY_PURPOSES:
            raise ValidationError("Unknown proxy purpose", code=INVALID_PROXY_PURPOSE)
        if max_bindings < 1 or (purpose == PROXY_PURPOSE_USERBOT and max_bindings != 1):
            raise ValidationError("Invalid max_bindings", code=INVALID_PROXY_CAPACITY)
        digest = proxy_url_hash(value)
        clean_label = label.strip() or None if label else None
        async with self._transaction():
            if await self._repo.by_url_hash(digest) is not None:
                raise EntityAlreadyExistsError("Proxy already exists", code=PROXY_EXISTS)
            proxy = await self._repo.add(
                Proxy(
                    url=value,
                    url_hash=digest,
                    label=clean_label,
                    purpose=purpose,
                    max_bindings=max_bindings,
                )
            )
            await self._audit(
                "proxy.add",
                proxy,
                {
                    "proxy": mask_proxy_url(value),
                    "label": clean_label,
                    "purpose": purpose,
                    "max_bindings": max_bindings,
                },
                actor=actor,
            )
        return proxy.id

    async def update_proxy(
        self,
        proxy_id: UUID,
        actor: int,
        *,
        purpose: str | None = None,
        max_bindings: int | None = None,
        expected: ProxyVersion | None = None,
    ) -> None:
        """Edit purpose/capacity; a busy proxy keeps its purpose, capacity never drops
        below the live occupancy. userbot capacity is strictly 1."""
        await self._require(actor)
        async with self._transaction():
            proxy = await self._locked_proxy(proxy_id)
            self._check_version(proxy, expected)
            target_purpose = proxy.purpose if purpose is None else purpose
            if target_purpose not in PROXY_PURPOSES:
                raise ValidationError("Unknown proxy purpose", code=INVALID_PROXY_PURPOSE)
            if target_purpose != proxy.purpose and (
                proxy.reserved_by is not None or await self._repo.bot_count(proxy_id) > 0
            ):
                raise DomainError("Proxy is in use", code=PROXY_IN_USE)
            if target_purpose == PROXY_PURPOSE_USERBOT:
                if max_bindings is not None and max_bindings != 1:
                    raise ValidationError(
                        "Userbot proxy allows exactly one binding", code=INVALID_PROXY_CAPACITY
                    )
                target_bindings = 1
            else:
                target_bindings = proxy.max_bindings if max_bindings is None else max_bindings
                if target_bindings < 1:
                    raise ValidationError(
                        "max_bindings must be positive", code=INVALID_PROXY_CAPACITY
                    )
                if target_bindings < await self._repo.bot_count(proxy_id):
                    raise DomainError("Capacity below current load", code=PROXY_CAPACITY_BELOW_LOAD)
            if (target_purpose, target_bindings) == (proxy.purpose, proxy.max_bindings):
                return
            before = {"purpose": proxy.purpose, "max_bindings": proxy.max_bindings}
            proxy.purpose = target_purpose
            proxy.max_bindings = target_bindings
            await self._session.flush()
            await self._audit(
                "proxy.update",
                proxy,
                {"before": before, "purpose": target_purpose, "max_bindings": target_bindings},
                actor=actor,
            )

    async def reserve_userbot_proxy(self, owner_id: UUID, actor: int) -> UUID:
        """Atomically reserve a free ACTIVE userbot proxy (1:1, marker variant A).

        ``FOR UPDATE SKIP LOCKED`` in the repository: parallel reservations of the same
        proxy never both succeed. Milestone III replaces the marker with a sessions FK.
        """
        await self._require(actor)
        async with self._transaction():
            proxy = await self._repo.reserve_userbot(owner_id)
            if proxy is None:
                raise NoProxyAvailableError("No free userbot proxy")
            await self._audit("proxy.reserve", proxy, {"owner_id": str(owner_id)}, actor=actor)
        return proxy.id

    async def release_userbot_proxy(
        self, proxy_id: UUID, actor: int, *, expected: ProxyVersion | None = None
    ) -> None:
        """Release the reservation: marker cleared, quarantine, NO automatic re-activation.

        Without a marker this is a no-op regardless of status: a manual BANNED stays
        banned (R-II.14), an ACTIVE free proxy is not quarantined by a stray release.
        """
        await self._require(actor)
        async with self._transaction():
            proxy = await self._locked_proxy(proxy_id)
            self._check_version(proxy, expected)
            if proxy.purpose != PROXY_PURPOSE_USERBOT:
                raise ValidationError("Proxy is not a userbot proxy", code=INVALID_PROXY_PURPOSE)
            if proxy.reserved_by is None:
                return
            owner = proxy.reserved_by
            proxy.reserved_by = None
            proxy.status = PROXY_STATUS_QUARANTINE
            proxy.last_ban_at = self._clock()
            await self._session.flush()
            await self._audit(
                "proxy.release",
                proxy,
                {"owner_id": str(owner) if owner is not None else None},
                actor=actor,
            )

    async def ban(
        self, proxy_id: UUID, actor: int, *, expected: ProxyVersion | None = None
    ) -> tuple[UUID, ...]:
        """Manual ban; unbinds the bots and returns their ids."""
        await self._require(actor)
        async with self._transaction():
            proxy = await self._locked_proxy(proxy_id)
            self._check_version(proxy, expected)
            if proxy.status == PROXY_STATUS_BANNED:
                return ()
            before = proxy.status
            proxy.status = PROXY_STATUS_BANNED
            proxy.last_ban_at = self._clock()
            if proxy.purpose == PROXY_PURPOSE_USERBOT:
                # A banned userbot proxy loses its reservation; no auto-activation.
                proxy.reserved_by = None
            released = await self._repo.release_bots(proxy_id)
            await self._session.flush()
            await self._audit(
                "proxy.ban",
                proxy,
                {"before": before, "released_bots": [str(item) for item in released]},
                actor=actor,
            )
        return released

    async def activate(
        self, proxy_id: UUID, actor: int, *, expected: ProxyVersion | None = None
    ) -> None:
        """Manual return to ACTIVE; resets ``strike_count``."""
        await self._require(actor)
        async with self._transaction():
            proxy = await self._locked_proxy(proxy_id)
            self._check_version(proxy, expected)
            if proxy.status == PROXY_STATUS_ACTIVE and proxy.strike_count == 0:
                return
            before = {"status": proxy.status, "strike_count": proxy.strike_count}
            proxy.status = PROXY_STATUS_ACTIVE
            proxy.strike_count = 0
            await self._session.flush()
            await self._audit("proxy.activate", proxy, {"before": before}, actor=actor)
