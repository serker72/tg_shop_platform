"""Userbot use cases (task-03). The service never commits: the entrypoint owns
the transaction, so QUEUED + next_run_at + outbox append are one atomic unit.

Serialization (spec p.3): both the manual "send now" and the scheduled due scan
lock the session row ``FOR UPDATE`` in PostgreSQL, then re-check that the session
has no QUEUED/RUNNING mailing. Two due mailings of one session and a parallel
manual launch can therefore never produce competing deliveries.
"""

from __future__ import annotations

import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid4

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.bot_manager.models import (
    PROXY_PURPOSE_USERBOT,
    PROXY_STATUS_ACTIVE,
    PROXY_STATUS_QUARANTINE,
)
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.modules.userbot.models import (
    MAILING_STATUS_IDLE,
    MAILING_STATUS_PAUSED,
    MAILING_STATUS_QUEUED,
    MEDIA_TYPES,
    SESSION_STATUS_ACTIVE,
    USERBOT_SETTINGS_ID,
    UserbotMailing,
    UserbotPlatformSettings,
    UserbotSession,
)
from app.modules.userbot.publisher import UserbotPublisher
from app.modules.userbot.repository import UserbotRepository
from app.modules.userbot.security import compute_next_run, mask_phone, validate_intervals
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    ValidationError,
)

__all__ = [
    "USERBOT_MAILING_BUSY",
    "USERBOT_NOT_FOUND",
    "USERBOT_SESSION_BUSY",
    "USERBOT_SESSION_NOT_READY",
    "UserbotService",
]

USERBOT_NOT_FOUND: Final = "userbot_not_found"
USERBOT_SESSION_BUSY: Final = "userbot_session_busy"
USERBOT_MAILING_BUSY: Final = "userbot_mailing_busy"
USERBOT_SESSION_NOT_READY: Final = "userbot_session_not_ready"
INVALID_CHAT_IDS: Final = "invalid_chat_ids"
INVALID_MEDIA: Final = "invalid_media"

_log = structlog.get_logger(__name__)


class UserbotService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        outbox: Any = None,
        clock: Callable[[], datetime] | None = None,
        randint: Callable[[int, int], int] | None = None,
    ) -> None:
        self._session = session
        self._repo = UserbotRepository(session)
        self._proxies = ProxyRepository(session)
        self._outbox = outbox
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))
        self._randint = randint

    # --- sessions -----------------------------------------------------------

    async def create_session(
        self, tenant_id: UUID, proxy_id: UUID, phone: str, actor_tg_id: int
    ) -> UserbotSession:
        """Onboarding step 1: bind a free ACTIVE userbot proxy 1:1 and store the
        masked phone. The StringSession arrives later via :meth:`complete_login`."""
        proxy = await self._proxies.get(proxy_id, for_update=True)
        if (
            proxy is None
            or proxy.purpose != PROXY_PURPOSE_USERBOT
            or proxy.status != PROXY_STATUS_ACTIVE
            or proxy.reserved_by is not None
            or await self._repo.session_by_proxy(proxy_id) is not None
        ):
            raise DomainError("No free userbot proxy", code="no_proxy_available")
        row = UserbotSession(
            tenant_id=tenant_id,
            proxy_id=proxy_id,
            phone_masked=mask_phone(phone),
            created_by_tg_id=actor_tg_id,
        )
        await self._repo.add(row)
        # Dual-write of the legacy marker until reserved_by is dropped (task-13a
        # transfer completes with the Master Bot onboarding increment).
        proxy.reserved_by = row.id
        await self._session.flush()
        return row

    async def start_onboarding(
        self, tenant_id: UUID, phone: str, actor_tg_id: int
    ) -> UserbotSession:
        """UI onboarding step 1: reuse an abandoned incomplete session if any
        (G4), else atomically reserve a free ACTIVE userbot proxy (FOR UPDATE
        SKIP LOCKED) and create the masked-phone session row."""
        await self.cleanup_abandoned(tenant_id)
        existing = await self._repo.incomplete_session(tenant_id, actor_tg_id)
        if existing is not None:
            existing.phone_masked = mask_phone(phone)
            existing.last_error = None
            await self._session.flush()
            return existing
        proxy = await self._proxies.reserve_userbot(uuid4())
        if proxy is None:
            raise DomainError("No free userbot proxy", code="no_proxy_available")
        row = UserbotSession(
            tenant_id=tenant_id,
            proxy_id=proxy.id,
            phone_masked=mask_phone(phone),
            created_by_tg_id=actor_tg_id,
        )
        await self._repo.add(row)
        proxy.reserved_by = row.id
        await self._session.flush()
        return row

    async def cleanup_abandoned(self, tenant_id: UUID) -> int:
        """G4: tombstone incomplete sessions older than 1h and free their proxies
        back to ACTIVE (no ban happened)."""
        cutoff = self._clock() - timedelta(hours=1)
        freed = 0
        for row in await self._repo.abandoned_sessions(tenant_id, cutoff):
            row.is_deleted = True
            row.is_active = False
            proxy = await self._proxies.get(row.proxy_id, for_update=True)
            if proxy is not None and proxy.status == PROXY_STATUS_ACTIVE:
                proxy.reserved_by = None
            freed += 1
            _log.info(
                "userbot_cleanup_abandoned",
                session_id=str(row.id),
                tenant_id=str(tenant_id),
                proxy_id=str(row.proxy_id),
            )
        await self._session.flush()
        return freed

    async def release_onboarding(self, session_id: UUID, tenant_id: UUID) -> None:
        """G4: failed send_code/sign_in - tombstone the incomplete session and free
        its proxy (back to ACTIVE, no quarantine: no ban occurred)."""
        row = await self._repo.get_session(session_id, tenant_id, for_update=True)
        if row is None or row.encrypted_session is not None:
            return
        row.is_deleted = True
        row.is_active = False
        proxy = await self._proxies.get(row.proxy_id, for_update=True)
        if proxy is not None and proxy.status == PROXY_STATUS_ACTIVE:
            proxy.reserved_by = None
        _log.info(
            "userbot_release_onboarding",
            session_id=str(session_id),
            tenant_id=str(tenant_id),
            proxy_id=str(row.proxy_id),
        )
        await self._session.flush()

    async def set_last_error(self, session_id: UUID, tenant_id: UUID, error: str) -> None:
        row = await self._repo.get_session(session_id, tenant_id, for_update=True)
        if row is None:
            raise EntityNotFoundError("Session not found", code=USERBOT_NOT_FOUND)
        row.last_error = error[:500]
        await self._session.flush()

    async def complete_login(self, session_id: UUID, tenant_id: UUID, string_session: str) -> None:
        """Store the StringSession encrypted. The value is never logged."""
        row = await self._repo.get_session(session_id, tenant_id, for_update=True)
        if row is None:
            raise EntityNotFoundError("Session not found", code=USERBOT_NOT_FOUND)
        row.encrypted_session = string_session
        row.status = SESSION_STATUS_ACTIVE
        row.last_error = None
        await self._session.flush()

    async def revoke_session(self, session_id: UUID, tenant_id: UUID) -> None:
        """Delete/disable: tombstone the session, pause its mailings and release
        the proxy to QUARANTINE (no automatic re-activation, R-II.14)."""
        row = await self._repo.get_session(session_id, tenant_id, for_update=True)
        if row is None:
            raise EntityNotFoundError("Session not found", code=USERBOT_NOT_FOUND)
        # G2: refuse while a delivery is in flight (never overwrite RUNNING).
        if await self._repo.active_count(session_id) > 0:
            raise DomainError("Session has a delivery in flight", code=USERBOT_SESSION_BUSY)
        row.is_deleted = True
        row.is_active = False
        row.encrypted_session = None
        await self._repo.pause_all(session_id)
        proxy = await self._proxies.get(row.proxy_id, for_update=True)
        if proxy is not None:
            proxy.reserved_by = None
            proxy.status = PROXY_STATUS_QUARANTINE
            proxy.last_ban_at = self._clock()
        await self._session.flush()

    # --- mailings -----------------------------------------------------------

    @staticmethod
    def _validate_content(
        chat_ids: list[int], text: str, media_type: str, media_ref: str | None
    ) -> None:
        # G5: consent-only GROUPS - negative chat ids (basic group / supergroup /
        # channel). Positive ids are personal users and must never be targeted.
        if (
            not chat_ids
            or len(set(chat_ids)) != len(chat_ids)
            or any(not isinstance(chat, int) or chat >= 0 for chat in chat_ids)
        ):
            raise ValidationError("Invalid chat_ids", code=INVALID_CHAT_IDS)
        if media_type not in MEDIA_TYPES:
            raise ValidationError("Invalid media_type", code=INVALID_MEDIA)
        if not text.strip() and media_type == "text":
            raise ValidationError("Empty text", code=INVALID_MEDIA)
        if media_type != "text" and not media_ref:
            raise ValidationError("Missing media_ref", code=INVALID_MEDIA)

    async def create_mailing(
        self,
        tenant_id: UUID,
        session_id: UUID,
        *,
        chat_ids: list[int],
        text: str,
        media_type: str = "text",
        media_ref: str | None = None,
        frequency_minutes: int,
        interval_minutes: int = 0,
        chat_access: dict[str, int] | None = None,
    ) -> UserbotMailing:
        validate_intervals(frequency_minutes, interval_minutes)
        self._validate_content(chat_ids, text, media_type, media_ref)
        session_row = await self._repo.get_session(session_id, tenant_id)
        if session_row is None:
            raise EntityNotFoundError("Session not found", code=USERBOT_NOT_FOUND)
        if session_row.status != SESSION_STATUS_ACTIVE or session_row.encrypted_session is None:
            raise DomainError("Session is not ready", code=USERBOT_SESSION_NOT_READY)
        row = UserbotMailing(
            tenant_id=tenant_id,
            session_id=session_id,
            chat_ids=list(chat_ids),
            chat_access=dict(chat_access or {}),
            text=text,
            media_type=media_type,
            media_ref=media_ref,
            frequency_minutes=frequency_minutes,
            interval_minutes=interval_minutes,
            next_run_at=compute_next_run(
                self._clock(), frequency_minutes, interval_minutes, self._randint
            ),
        )
        await self._repo.add(row)
        return row

    async def update_mailing(
        self,
        mailing_id: UUID,
        tenant_id: UUID,
        *,
        text: str | None = None,
        chat_ids: list[int] | None = None,
        frequency_minutes: int | None = None,
        interval_minutes: int | None = None,
        chat_access: dict[str, int] | None = None,
        session_id: UUID | None = None,
    ) -> None:
        row = await self._repo.get_mailing(mailing_id, tenant_id, for_update=True)
        if row is None:
            raise EntityNotFoundError("Mailing not found", code=USERBOT_NOT_FOUND)
        # C2-9: the mailing must belong to the session whose consent was checked.
        if session_id is not None and row.session_id != session_id:
            raise EntityNotFoundError("Mailing not found", code=USERBOT_NOT_FOUND)
        if row.status in (MAILING_STATUS_QUEUED, "RUNNING"):
            raise DomainError("Mailing is in flight", code=USERBOT_MAILING_BUSY)
        new_text = row.text if text is None else text
        new_chats = row.chat_ids if chat_ids is None else list(chat_ids)
        new_freq = row.frequency_minutes if frequency_minutes is None else frequency_minutes
        new_int = row.interval_minutes if interval_minutes is None else interval_minutes
        validate_intervals(new_freq, new_int)
        self._validate_content(new_chats, new_text, row.media_type, row.media_ref)
        schedule_changed = (new_freq, new_int) != (row.frequency_minutes, row.interval_minutes)
        row.text = new_text
        row.chat_ids = new_chats
        row.frequency_minutes = new_freq
        row.interval_minutes = new_int
        if chat_access is not None:
            row.chat_access = dict(chat_access)
        # C2-7: an IDLE mailing reschedules immediately when its period changes.
        if schedule_changed and row.status == MAILING_STATUS_IDLE:
            row.next_run_at = compute_next_run(self._clock(), new_freq, new_int, self._randint)
        await self._session.flush()

    async def delete_mailing(self, mailing_id: UUID, tenant_id: UUID) -> None:
        row = await self._repo.get_mailing(mailing_id, tenant_id, for_update=True)
        if row is None:
            raise EntityNotFoundError("Mailing not found", code=USERBOT_NOT_FOUND)
        if row.status in (MAILING_STATUS_QUEUED, "RUNNING"):
            raise DomainError("Mailing is in flight", code=USERBOT_MAILING_BUSY)
        row.is_deleted = True
        await self._session.flush()

    async def set_paused(self, mailing_id: UUID, tenant_id: UUID, paused: bool) -> None:
        row = await self._repo.get_mailing(mailing_id, tenant_id, for_update=True)
        if row is None:
            raise EntityNotFoundError("Mailing not found", code=USERBOT_NOT_FOUND)
        if paused:
            if row.status in (MAILING_STATUS_QUEUED, "RUNNING"):
                raise DomainError("Mailing is in flight", code=USERBOT_MAILING_BUSY)
            row.status = MAILING_STATUS_PAUSED
        else:
            if row.status != MAILING_STATUS_PAUSED:
                raise DomainError("Mailing is not paused", code=USERBOT_MAILING_BUSY)
            row.status = MAILING_STATUS_IDLE
            row.next_run_at = compute_next_run(
                self._clock(), row.frequency_minutes, row.interval_minutes, self._randint
            )
        await self._session.flush()

    async def enqueue(self, mailing_id: UUID, tenant_id: UUID | None = None) -> datetime:
        """QUEUED + next frequency±interval + outbox in ONE transaction; the
        session row lock serializes manual and scheduled launches (spec p.3)."""
        row = await self._repo.get_mailing(mailing_id, tenant_id)
        if row is None:
            raise EntityNotFoundError("Mailing not found", code=USERBOT_NOT_FOUND)
        return await self._enqueue_locked(row)

    async def _enqueue_locked(self, row: UserbotMailing) -> datetime:
        session_row = await self._repo.get_session(row.session_id, for_update=True)
        if session_row is None or session_row.status != SESSION_STATUS_ACTIVE:
            raise DomainError("Session is not ready", code=USERBOT_SESSION_NOT_READY)
        # G18: re-read the mailing UNDER the session lock (no stale-status window).
        locked = await self._repo.get_mailing(row.id, for_update=True)
        if locked is None:
            raise EntityNotFoundError("Mailing not found", code=USERBOT_NOT_FOUND)
        row = locked
        if row.status != MAILING_STATUS_IDLE:
            raise DomainError("Mailing is not idle", code=USERBOT_MAILING_BUSY)
        if await self._repo.active_count(row.session_id) > 0:
            raise DomainError("Session already has a delivery in flight", code=USERBOT_SESSION_BUSY)
        next_at = compute_next_run(
            self._clock(), row.frequency_minutes, row.interval_minutes, self._randint
        )
        row.status = MAILING_STATUS_QUEUED
        row.next_run_at = next_at
        row.last_error = None
        await self._session.flush()
        if self._outbox is not None:
            await UserbotPublisher(self._outbox).publish_transactional(
                row.id, row.session_id, row.tenant_id, next_at, self._session
            )
        return next_at

    async def scan_due(self) -> list[UUID]:
        """Scheduler pass (D5): deterministic DISTINCT ON candidates, then the
        same locked enqueue path. Busy sessions are skipped, never double-queued."""
        enqueued: list[UUID] = []
        for candidate in await self._repo.due_candidates():
            session_row = await self._repo.get_session(
                candidate.session_id, for_update=True, skip_locked=True
            )
            if session_row is None or session_row.status != SESSION_STATUS_ACTIVE:
                continue
            row = await self._repo.get_mailing(candidate.id, for_update=True)
            if row is None or row.status != MAILING_STATUS_IDLE:
                continue
            if await self._repo.active_count(row.session_id) > 0:
                continue
            try:
                await self._enqueue_locked(row)
            except DomainError:
                continue
            enqueued.append(row.id)
        return enqueued

    async def recover_stale(self, lease_exists: Callable[[UUID], Awaitable[bool]]) -> list[UUID]:
        """Reset QUEUED/RUNNING rows with no live lease and no touch for the lease
        TTL back to IDLE (+1 minute). Only the specific stuck row is changed."""
        from app.modules.userbot.lease import LEASE_TTL_SECONDS

        cutoff = self._clock() - timedelta(seconds=LEASE_TTL_SECONDS)
        recovered: list[UUID] = []
        for row in await self._repo.stale_active(cutoff):
            if await lease_exists(row.session_id):
                continue
            if await self._repo.reset_stale(row.id, self._clock() + timedelta(minutes=1)):
                recovered.append(row.id)
        return recovered

    # --- platform credentials (D3, superadmin) -------------------------------

    async def set_platform_credentials(
        self,
        api_id: int,
        api_hash: str,
        actor: int,
        require_superuser: Callable[[int], Awaitable[None]],
    ) -> None:
        await require_superuser(actor)
        if api_id <= 0 or not api_hash.strip():
            raise ValidationError("Invalid api credentials", code="invalid_api_credentials")
        row = await self._repo.platform_settings()
        if row is None:
            row = UserbotPlatformSettings(id=USERBOT_SETTINGS_ID)
            await self._repo.add(row)
        row.api_id = api_id
        row.api_hash = api_hash.strip()
        await self._session.flush()

    async def get_platform_credentials(self) -> tuple[int, str] | None:
        row = await self._repo.platform_settings()
        if row is None or row.api_id is None or row.api_hash is None:
            return None
        return row.api_id, row.api_hash


# Deterministic jitter source for tests / reproducibility helpers.
def seeded_randint(seed: int) -> Callable[[int, int], int]:
    return random.Random(seed).randint  # noqa: S311 - schedule jitter, not crypto
