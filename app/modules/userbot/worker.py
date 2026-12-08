"""Delivery engine of one userbot mailing (runs only inside ``userbot_worker``).

Lease ``lock:userbot:session:{id}`` (NX TTL 300, owner-checked heartbeat 60 s,
stop on loss). The StringSession is decrypted in memory only; the
``TelegramClient`` connects exclusively through the bound proxy. Every chat is
re-checked at runtime (D4 consent); a refused/unavailable chat pauses the
mailing. FloodWait: sleep out short waits, defer long ones. AuthKey/ban errors:
session INVALID/BANNED, proxy QUARANTINE, all mailings PAUSED, admin notified -
never an automatic resume. ``disconnect()`` always runs in ``finally``.
"""

from __future__ import annotations

import asyncio
import contextlib
import gettext as gettext_module
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol, cast
from urllib.parse import urlsplit
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from telethon import errors as tg_errors
from telethon import types as tg_types
from telethon import utils as tg_utils

from app.core.config import Settings
from app.core.i18n import DEFAULT_LOCALE, I18N_DOMAIN, LOCALES_DIR
from app.modules.bot_manager.models import PROXY_STATUS_ACTIVE, PROXY_STATUS_QUARANTINE
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.modules.userbot.lease import (
    LEASE_HEARTBEAT_SECONDS,
    LEASE_TTL_SECONDS,
    SessionLease,
)
from app.modules.userbot.models import (
    MAILING_STATUS_IDLE,
    MAILING_STATUS_PAUSED,
    MAILING_STATUS_QUEUED,
    SESSION_STATUS_ACTIVE,
    SESSION_STATUS_BANNED,
    SESSION_STATUS_INVALID,
)
from app.modules.userbot.repository import UserbotRepository
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.infrastructure.telegram_session import build_bot_session

__all__ = [
    "SEND_PAUSE_SECONDS",
    "ClientFactory",
    "ReportSender",
    "UserbotClient",
    "default_client_factory",
    "process_delivery",
    "send_admin_report",
]

#: Conservative inter-chat pause (accepted assumption, NOT an official limit).
SEND_PAUSE_SECONDS: Final = 15.0
#: FloodWait up to this many seconds is slept out in place; longer -> defer.
FLOOD_WAIT_SLEEP_MAX: Final = 60

_log = structlog.get_logger(__name__)


class UserbotClient(Protocol):
    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def get_entity(self, chat: Any) -> Any: ...
    def iter_dialogs(self, limit: int) -> Any: ...
    async def send_message(self, chat: Any, text: str) -> Any: ...
    async def send_file(self, chat: Any, file: bytes, caption: str) -> Any: ...


#: (string_session, api_id, api_hash, proxy_url) -> client (connected later).
ClientFactory = Callable[[str, int, str, str], UserbotClient]
#: (admin telegram id, localized text) -> None.
ReportSender = Callable[[int, str], Awaitable[None]]


def _telethon_proxy(proxy_url: str) -> dict[str, Any]:
    parts = urlsplit(proxy_url)
    return {
        "proxy_type": parts.scheme,
        "addr": parts.hostname,
        "port": parts.port,
        "username": parts.username,
        "password": parts.password,
        "rdns": True,
    }


def default_client_factory(
    string_session: str, api_id: int, api_hash: str, proxy_url: str
) -> UserbotClient:
    """Real Telethon client (stable 1.45): ONLY through the bound proxy."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    client = TelegramClient(
        StringSession(string_session),
        api_id,
        api_hash,
        proxy=_telethon_proxy(proxy_url),
        receive_updates=False,
    )
    return cast(UserbotClient, client)


async def send_admin_report(settings: Settings, telegram_user_id: int, text: str) -> None:
    """Push to the tenant admin outside any dialog (_send_report pattern, T4-a)."""
    from aiogram import Bot

    token = settings.telegram.master_bot_token
    if token is None:
        _log.warning("userbot_report_skipped", reason="master_bot_token_unset")
        return
    proxy = settings.proxy
    proxy_url = (
        proxy.master_bot_proxy_url.get_secret_value()
        if proxy.master_bot_use_proxy and proxy.master_bot_proxy_url is not None
        else None
    )
    bot = Bot(token.get_secret_value(), session=build_bot_session(proxy_url))
    try:
        await bot.send_message(telegram_user_id, text)
    finally:
        await bot.session.close()


def _stopped_report(phone_masked: str | None, status: str) -> str:
    translation = gettext_module.translation(
        I18N_DOMAIN, str(LOCALES_DIR), languages=[DEFAULT_LOCALE], fallback=True
    )
    return translation.gettext(
        "Юзербот-сессия {phone} остановлена ({status}). Рассылки приостановлены, "
        "прокси переведён в карантин. Автоматическое возобновление отключено."
    ).format(phone=phone_masked or "***", status=status)


class _Outcome:
    def __init__(self) -> None:
        self.result = "completed"
        self.mailing_status = MAILING_STATUS_IDLE
        self.last_error: str | None = None
        self.next_run_at: datetime | None = None
        self.session_status: str | None = None
        self.settle = True


def _input_peer(chat_id: int, access: dict[str, int]) -> Any:
    """C2-3: build an InputPeer from the persisted access_hash so resolution does
    not depend on the (non-persisted) StringSession entity cache. Basic chats
    need no access_hash; channels without a stored NON-ZERO hash return None
    (warm fallback): access_hash=0 (min Channel) is unusable and must not
    disable the fallback forever (W4-fix)."""
    pid, cls = tg_utils.resolve_id(chat_id)
    if cls is tg_types.PeerChannel:
        ah = access.get(str(chat_id))
        return tg_types.InputPeerChannel(pid, ah) if ah else None
    if cls is tg_types.PeerChat:
        return tg_types.InputPeerChat(pid)
    return None


async def _send_one(
    client: UserbotClient, chat_id: Any, text: str, media_bytes: bytes | None
) -> None:
    if media_bytes is None:
        await client.send_message(chat_id, text)
    else:
        await client.send_file(chat_id, media_bytes, caption=text)


async def process_delivery(
    session_factory: async_sessionmaker[AsyncSession],
    redis: Any,
    mailing_id: UUID,
    *,
    client_factory: ClientFactory | None = None,
    storage: StorageService | None = None,
    report_sender: ReportSender | None = None,
    settings: Settings | None = None,
    pause_seconds: float = SEND_PAUSE_SECONDS,
    lease_ttl_seconds: int = LEASE_TTL_SECONDS,
    heartbeat_seconds: float = LEASE_HEARTBEAT_SECONDS,
) -> str:
    """Deliver one QUEUED mailing. Returns a machine result for logs/tests.

    Transient infrastructure errors propagate (the consumer rejects to the DLQ;
    the recovery loop restores the row after the lease TTL)."""
    lease = SessionLease(redis)
    outcome = _Outcome()
    client: UserbotClient | None = None
    media_bytes: bytes | None = None
    notify_tg_id: int | None = None
    phone_masked: str | None = None
    chat_ids: list[int] = []
    resolved_access: dict[str, int] = {}
    text = ""
    async with session_factory() as session:
        repo = UserbotRepository(session)
        mailing = await repo.get_mailing(mailing_id)
        if mailing is None or mailing.status != MAILING_STATUS_QUEUED:
            return "skipped"
        sid = mailing.session_id
        session_row = await repo.get_session(sid)
        token = await lease.acquire(sid, lease_ttl_seconds)
        if token is None:
            # Busy lease: postpone ONLY this undelivered delivery (spec p.4);
            # the active owner's state is never overwritten.
            await repo.defer_if_queued(mailing_id, datetime.now(UTC) + timedelta(minutes=1))
            await session.commit()
            return "deferred_busy"
        if not await repo.claim_running(mailing_id):
            await lease.release(sid, token)
            await session.commit()
            return "skipped"
        await session.commit()
        creds_row = await repo.platform_settings()
        proxy = (
            await ProxyRepository(session).get(session_row.proxy_id)
            if session_row is not None
            else None
        )
        if (
            session_row is None
            or session_row.status != SESSION_STATUS_ACTIVE
            or session_row.encrypted_session is None
            or creds_row is None
            or creds_row.api_id is None
            or creds_row.api_hash is None
            or proxy is None
            or proxy.status != PROXY_STATUS_ACTIVE
        ):
            outcome.result = "not_ready"
            outcome.mailing_status = MAILING_STATUS_PAUSED
            outcome.last_error = "session_or_credentials_unavailable"
        else:
            # Secrets live in memory only past this point; never logged.
            string_session = session_row.encrypted_session
            proxy_url = proxy.url
            chat_ids = [int(chat) for chat in mailing.chat_ids]
            access_map = {str(k): int(v) for k, v in (mailing.chat_access or {}).items()}
            text = mailing.text
            media_type = mailing.media_type
            media_ref = mailing.media_ref
            notify_tg_id = session_row.created_by_tg_id
            phone_masked = session_row.phone_masked
            api_id, api_hash = creds_row.api_id, creds_row.api_hash
            await session.commit()
            # G11: a failure here must not leave the lease hanging (release + raise).
            try:
                if media_type != "text":
                    if storage is None or not media_ref:
                        outcome.result = "not_ready"
                        outcome.mailing_status = MAILING_STATUS_PAUSED
                        outcome.last_error = "media_unavailable"
                    else:
                        media_bytes = await storage.get(media_ref)
                if outcome.result == "completed":
                    factory = (
                        client_factory if client_factory is not None else default_client_factory
                    )
                    client = factory(string_session, api_id, api_hash, proxy_url)
            except Exception:
                await lease.release(sid, token)
                raise

    if client is None:
        try:
            async with session_factory() as session:
                await _settle(
                    session,
                    mailing_id,
                    outcome,
                    notify_tg_id,
                    phone_masked,
                    report_sender=report_sender,
                    settings=settings,
                )
                await session.commit()
        finally:
            await lease.release(sid, token)
        return outcome.result

    lost = asyncio.Event()

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(heartbeat_seconds)
            try:
                owned = await lease.renew(sid, token, lease_ttl_seconds)
            except Exception:
                owned = False
            if not owned:
                lost.set()
                return

    hb_task = asyncio.create_task(heartbeat(), name=f"userbot-lease-hb-{mailing_id}")
    try:
        await client.connect()
        warmed = False
        for index, chat_id in enumerate(chat_ids):
            if lost.is_set():
                # Lost ownership: stop without touching the new owner's state.
                outcome.result = "lease_lost"
                outcome.settle = False
                break
            if chat_id >= 0:
                # C2-12: defensive guard - personal users are never valid targets.
                outcome.result = "consent_refused"
                outcome.mailing_status = MAILING_STATUS_PAUSED
                outcome.last_error = f"chat_unavailable:{chat_id}"
                break
            peer = _input_peer(chat_id, access_map)
            target: Any = chat_id
            try:
                if peer is None:
                    # C2-3/F3/F4: warm the entity cache ONCE per delivery (uncapped
                    # pagination, safety total 5000), then resolve the marked id.
                    if not warmed:
                        async for _ in client.iter_dialogs(limit=5000):
                            pass
                        warmed = True
                    entity = await client.get_entity(chat_id)
                    # W4 p.7: persist the resolved hash so the NEXT delivery of
                    # this legacy row skips the warm fallback (write-back).
                    ah = getattr(entity, "access_hash", None)
                    if ah:  # W4-fix: never persist 0 — it would poison _input_peer
                        access_map[str(chat_id)] = int(ah)
                        resolved_access[str(chat_id)] = int(ah)
                else:
                    await client.get_entity(peer)
                    target = peer
            except (tg_errors.ChatWriteForbiddenError, tg_errors.ChannelPrivateError, ValueError):
                # D4: consent revoked / chat unavailable -> stop, PAUSED.
                outcome.result = "consent_refused"
                outcome.mailing_status = MAILING_STATUS_PAUSED
                outcome.last_error = f"chat_unavailable:{chat_id}"
                break
            except tg_errors.FloodWaitError as exc:
                outcome.result = "flood_deferred"
                outcome.next_run_at = datetime.now(UTC) + timedelta(seconds=exc.seconds)
                break
            except tg_errors.AuthKeyUnregisteredError:
                outcome.result = "invalid_session"
                outcome.session_status = SESSION_STATUS_INVALID
                outcome.mailing_status = MAILING_STATUS_PAUSED
                outcome.last_error = "auth_key_unregistered"
                break
            except (
                tg_errors.UserDeactivatedBanError,
                tg_errors.UserDeactivatedError,
                tg_errors.PeerFloodError,
            ):
                outcome.result = "banned"
                outcome.session_status = SESSION_STATUS_BANNED
                outcome.mailing_status = MAILING_STATUS_PAUSED
                outcome.last_error = "account_banned"
                break
            except Exception:
                # G6: transient network/server error -> defer, NOT a consent refusal.
                outcome.result = "transient_deferred"
                outcome.next_run_at = datetime.now(UTC) + timedelta(seconds=60)
                _log.info(
                    "userbot_transient_deferred",
                    session_id=str(sid),
                    mailing_id=str(mailing_id),
                    chat_id=chat_id,
                )
                break
            if lost.is_set():
                outcome.result = "lease_lost"
                outcome.settle = False
                break
            try:
                await _send_one(client, target, text, media_bytes)
            except tg_errors.FloodWaitError as exc:
                if exc.seconds <= FLOOD_WAIT_SLEEP_MAX and not lost.is_set():
                    _log.info("userbot_flood_wait", seconds=exc.seconds)
                    await asyncio.sleep(exc.seconds)
                    if lost.is_set():
                        outcome.result = "lease_lost"
                        outcome.settle = False
                        break
                    try:
                        await _send_one(client, target, text, media_bytes)
                    except tg_errors.FloodWaitError as again:
                        outcome.result = "flood_deferred"
                        outcome.next_run_at = datetime.now(UTC) + timedelta(seconds=again.seconds)
                        break
                else:
                    outcome.result = "flood_deferred"
                    outcome.next_run_at = datetime.now(UTC) + timedelta(seconds=exc.seconds)
                    break
            except tg_errors.AuthKeyUnregisteredError:
                outcome.result = "invalid_session"
                outcome.session_status = SESSION_STATUS_INVALID
                outcome.mailing_status = MAILING_STATUS_PAUSED
                outcome.last_error = "auth_key_unregistered"
                break
            except (
                tg_errors.UserDeactivatedBanError,
                tg_errors.UserDeactivatedError,
                tg_errors.PeerFloodError,
            ):
                outcome.result = "banned"
                outcome.session_status = SESSION_STATUS_BANNED
                outcome.mailing_status = MAILING_STATUS_PAUSED
                outcome.last_error = "account_banned"
                break
            except (tg_errors.ChatWriteForbiddenError, tg_errors.ChannelPrivateError):
                outcome.result = "consent_refused"
                outcome.mailing_status = MAILING_STATUS_PAUSED
                outcome.last_error = f"chat_unavailable:{chat_id}"
                break
            if index + 1 < len(chat_ids) and pause_seconds > 0:
                await asyncio.sleep(pause_seconds)
    finally:
        hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await hb_task
        with contextlib.suppress(Exception):
            await client.disconnect()

    # G9: settle BEFORE releasing the lease so recover_stale cannot reset the
    # row in the release->settle window; release still runs if settle fails.
    try:
        if outcome.settle:
            async with session_factory() as session:
                await _settle(
                    session,
                    mailing_id,
                    outcome,
                    notify_tg_id,
                    phone_masked,
                    report_sender=report_sender,
                    settings=settings,
                    resolved_access=resolved_access,
                )
                await session.commit()
    finally:
        await lease.release(sid, token)
    return outcome.result


async def _settle(
    session: AsyncSession,
    mailing_id: UUID,
    outcome: _Outcome,
    notify_tg_id: int | None,
    phone_masked: str | None,
    *,
    report_sender: ReportSender | None,
    settings: Settings | None,
    resolved_access: dict[str, int] | None = None,
) -> None:
    repo = UserbotRepository(session)
    mailing = await repo.get_mailing(mailing_id)
    if mailing is None:
        return
    if resolved_access:
        # W4 p.7: write-back of hashes resolved via the warm fallback (legacy
        # rows without chat_access); the next delivery builds InputPeer directly.
        mailing.chat_access = {**(mailing.chat_access or {}), **resolved_access}
        _log.info(
            "userbot_access_writeback", mailing_id=str(mailing_id), chats=len(resolved_access)
        )
    session_row = await repo.get_session(mailing.session_id, for_update=True)
    if outcome.session_status is not None:
        if session_row is not None:
            session_row.status = outcome.session_status
            session_row.last_error = outcome.last_error
            proxy = await ProxyRepository(session).get(session_row.proxy_id, for_update=True)
            if proxy is not None:
                proxy.status = PROXY_STATUS_QUARANTINE
                proxy.last_ban_at = datetime.now(UTC)
            await session.flush()
        await repo.pause_all(mailing.session_id)
    mailing_status = outcome.mailing_status
    next_run_at = outcome.next_run_at
    if session_row is None or session_row.is_deleted:
        # W6-fix F1c: a tombstoned session (e.g. force-ban during a RUNNING delivery)
        # must never leave an IDLE mailing eternally due — settle it PAUSED. A network
        # failure with a LIVE session stays transient (IDLE + retry), unchanged.
        mailing_status = MAILING_STATUS_PAUSED
        # None -> finish_running keeps the stored next_run_at (NOT NULL column); the
        # PAUSED status alone keeps the row out of due_candidates.
        next_run_at = None
    await repo.finish_running(
        mailing_id,
        mailing_status,
        last_run_at=datetime.now(UTC),
        last_error=outcome.last_error,
        next_run_at=next_run_at,
    )
    await session.flush()
    if outcome.session_status is not None and notify_tg_id is not None:
        text = _stopped_report(phone_masked, outcome.session_status)
        sender = report_sender
        if sender is None and settings is not None:
            resolved = settings

            async def _default(tg_id: int, body: str) -> None:
                await send_admin_report(resolved, tg_id, body)

            sender = _default
        if sender is not None:
            try:
                await sender(notify_tg_id, text)
            except Exception as exc:
                _log.warning("userbot_report_failed", error=type(exc).__name__)
