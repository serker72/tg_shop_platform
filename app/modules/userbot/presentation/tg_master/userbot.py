"""«Внешние группы» Master Bot section (task-03 UI wave, settings.manage / D6).

Server-side re-check in EVERY getter/handler (forged callbacks reach hidden
widgets). Onboarding: reserve an ACTIVE userbot proxy 1:1, phone (masked at
rest), code/2FA OUTSIDE FSM via one-shot Redis SETNX/GETDEL; the secret message
is deleted; the StringSession is stored encrypted only. Revoke performs a
Telegram-side log_out (best effort) + DB revoke + proxy QUARANTINE + PAUSED.
Mailing CRUD: consented chat_ids verified at runtime (get_entity), text/media
without buttons, frequency±interval, pause/resume, «Отправить сейчас» through
the serialized backend enqueue. Preview is a separate message; the control
window uses ShowMode.DELETE_AND_SEND; previews are cleaned on exit/reset via
the per-chat registry + CommandStart (RESET_STACK skips Dialog.on_close).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from contextlib import asynccontextmanager, suppress
from typing import Any, Final, cast
from uuid import UUID, uuid4

import structlog
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from aiogram_dialog import Dialog, DialogManager, ShowMode, Window
from aiogram_dialog.widgets.input import MessageInput, TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Column, Row, Select, SwitchTo
from aiogram_dialog.widgets.text import Format
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import errors as tg_errors

from app.core.config import get_settings
from app.core.i18n import gettext as _
from app.core.proxy_url import mask_proxy_url
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.modules.iam.models import Tenant
from app.modules.iam.permissions import SETTINGS_MANAGE
from app.modules.iam.presentation.tg_master.common import in_scope, snapshot_of
from app.modules.userbot.auth import AuthClient, SessionPasswordNeeded, build_auth_client
from app.modules.userbot.lease import STALE_RELEASE_MAX_TTL, SessionLease, lease_key
from app.modules.userbot.models import (
    MAILING_STATUS_IDLE,
    MAILING_STATUS_PAUSED,
    SESSION_STATUS_ACTIVE,
)
from app.modules.userbot.presentation.tg_master.states import UserbotSG
from app.modules.userbot.repository import UserbotRepository
from app.modules.userbot.service import UserbotService
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    add_notice_and_alert,
    answer_alert,
    compose,
    error_text,
    notice_and_alert,
    register_error_texts,
    resolve,
    set_notice,
)
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    bot_of,
    confirm_nav_row,
    nav_menu_row,
    nav_texts_getter,
    register_reset_cleanup,
)

_log = structlog.get_logger(__name__)

#: Injectable Telethon adapter factory (tests replace it with a mock).
auth_factory: Any = build_auth_client

_LOGIN_KEY_PREFIX: Final = "userbot:login:"
_LOGIN_TTL_SECONDS: Final = 600
#: Per-chat preview registry OUTSIDE dialog_data (RESET_STACK cleanup pattern).
_PREVIEWS: dict[int, list[int]] = {}
#: W4 p.9: chat_id -> draft media key of the mailing wizard. Process-local so a
#: RESET_STACK (/start) can compensate the upload even though it wipes
#: dialog_data without calling Dialog.on_close (items.py pattern).
_DRAFT_MEDIA: dict[int, str] = {}


def _error_texts() -> dict[str, str]:
    return {
        "userbot_not_found": _("Сессия или рассылка не найдена."),
        "userbot_session_busy": _("Сессия занята другой доставкой. Повторите позже."),
        "userbot_mailing_busy": _("Рассылка выполняется или уже в очереди."),
        "userbot_session_not_ready": _("Сессия не авторизована."),
        "invalid_chat_ids": _("Укажите хотя бы один корректный chat ID."),
        "invalid_media": _("Некорректный текст или медиа."),
        "invalid_frequency": _("Частота должна быть от 1 минуты до 30 дней."),
        "invalid_interval": _("Разброс должен быть меньше частоты."),
        "no_proxy_available": _("Нет свободного userbot-прокси."),
        "invalid_api_credentials": _("Заполните api_id и api_hash."),
    }


register_error_texts(_error_texts)


def _tenant(manager: DialogManager) -> UUID | None:
    raw = manager.dialog_data.get("tenant_id")
    if raw is None:
        data = manager.start_data
        raw = data.get("tenant_id") if isinstance(data, dict) else None
    try:
        return UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _allowed(manager: DialogManager) -> bool:
    tenant_id = _tenant(manager)
    if tenant_id is None:
        return False
    snapshot = snapshot_of(manager)
    return snapshot.decide(SETTINGS_MANAGE, tenant_id).allowed and in_scope(snapshot, tenant_id)


def _denied() -> dict[str, Any]:
    return {"text": _("Недостаточно прав для этого действия."), "items": [], "can_edit": False}


async def _service(manager: DialogManager) -> UserbotService:
    return await resolve(manager, UserbotService)


async def _commit(manager: DialogManager) -> None:
    await (await resolve(manager, AsyncSession)).commit()


def _chat_id(manager: DialogManager) -> int:
    return int(manager.middleware_data["event_chat"].id)


def _bot(manager: DialogManager) -> Any:
    """Resolve the bot across harnesses (real manager: ``middleware_data["bot"]``; the
    ``manager.bot`` fallback is for test fakes only) - see :func:`bot_of`."""
    return bot_of(manager)


async def _session_busy(manager: DialogManager, session_id: UUID) -> bool:
    """G2: a live lease or a QUEUED/RUNNING mailing forbids any UI Telethon connect
    (AUTH_KEY_DUPLICATED would invalidate the running delivery's key)."""
    redis = await resolve(manager, Redis)
    if await redis.exists(lease_key(session_id)):
        return True
    repo = UserbotRepository(await resolve(manager, AsyncSession))
    return await repo.active_count(session_id) > 0


@asynccontextmanager
async def _ui_lease(manager: DialogManager, session_id: UUID) -> Any:
    """C2-1/F1: hold a session lease around ANY UI Telethon connect so scan_due /
    the worker cannot start a concurrent delivery (AUTH_KEY_DUPLICATED). TTL 300
    with a 60s owner-checked renew heartbeat (a long _confirm_groups must not let
    the lease expire); yields a ``lost`` event the caller checks before persisting."""
    lease = SessionLease(await resolve(manager, Redis))
    token = await lease.acquire(session_id, ttl_seconds=300)
    if token is None:
        raise DomainError("Session busy", code="userbot_session_busy")
    lost = asyncio.Event()

    async def _renew() -> None:
        while True:
            await asyncio.sleep(60)
            try:
                owned = await lease.renew(session_id, token, 300)
            except Exception:  # noqa: BLE001 - Redis down => treat as lost
                owned = False
            if not owned:
                lost.set()
                return

    task = asyncio.create_task(_renew(), name=f"userbot-ui-lease-{session_id}")
    try:
        yield lost
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await lease.release(session_id, token)


async def _confirm_groups(client: AuthClient, chat_ids: list[int]) -> dict[str, int]:
    """C2-3: resolve each group (warming dialogs on cache miss) and capture its
    access_hash for the worker; reject non-group entities."""
    access: dict[str, int] = {}
    for chat_id in chat_ids:
        try:
            entity = await client.get_entity(chat_id)
        except ValueError:
            await client.warm_dialogs()
            entity = await client.get_entity(chat_id)
        if not (
            getattr(entity, "megagroup", False)
            or getattr(entity, "broadcast", False)
            or getattr(entity, "title", None)
        ):
            raise ValueError("not a group")
        access_hash = getattr(entity, "access_hash", None)
        if access_hash:  # W4-fix: 0 (min Channel) is unusable — keep the warm fallback
            access[str(chat_id)] = int(access_hash)
    return access


async def cleanup_userbot_login(manager: DialogManager) -> None:
    """G15: drop the one-shot login context on reset/exit (not only TTL)."""
    sid = manager.dialog_data.get("session_id")
    if not sid:
        return
    try:
        redis = await resolve(manager, Redis)
        await redis.delete(f"{_LOGIN_KEY_PREFIX}{UUID(str(sid))}")
    except (OSError, RedisError):
        _log.debug("userbot_login_cleanup_failed")


# --- preview registry -----------------------------------------------------------------------


def _track_preview(chat_id: int, message_id: int) -> None:
    ids = _PREVIEWS.setdefault(chat_id, [])
    ids.append(message_id)
    del ids[:-20]


async def cleanup_userbot_previews(manager: DialogManager) -> None:
    chat_id = _chat_id(manager)
    bot = _bot(manager)
    if bot is None:
        ids = _PREVIEWS.get(chat_id, [])
        if ids:
            _log.warning(
                "userbot_preview_cleanup_skipped_no_bot",
                chat_id=chat_id,
                preview_ids=list(ids),
            )
        return  # the registry keeps the ids: the next /start retries
    for message_id in _PREVIEWS.pop(chat_id, []):
        try:
            await bot.delete_message(chat_id, message_id)
        except TelegramAPIError:
            _log.debug("userbot_preview_delete_failed", message_id=message_id)


async def _drop_draft_media(manager: DialogManager) -> None:
    """W4 p.9: compensating delete of the wizard's uploaded-but-uncommitted
    media object (registry pattern: survives RESET_STACK, best-effort)."""
    ref = _DRAFT_MEDIA.pop(_chat_id(manager), None)
    manager.dialog_data.pop("draft_media", None)
    if ref is None:
        return
    try:
        storage = await resolve(manager, cast(Any, StorageService))
        if storage is not None:
            await storage.delete(ref)
    except Exception:  # noqa: BLE001 - best-effort compensation (runbook covers leftovers)
        _log.warning("userbot_draft_media_cleanup_failed", ref=ref)


async def cleanup_userbot_draft_media(manager: DialogManager) -> None:
    await _drop_draft_media(manager)


async def _on_userbot_close(event: Any, manager: DialogManager) -> None:
    await _drop_draft_media(manager)


async def on_create_cancel(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    """«Назад» из первого шага wizard: компенсация медиа + выход к списку."""
    await _drop_draft_media(manager)
    await manager.switch_to(UserbotSG.mailings)


register_reset_cleanup(cleanup_userbot_previews)
register_reset_cleanup(cleanup_userbot_login)
register_reset_cleanup(cleanup_userbot_draft_media)


# --- tenant picker / sessions ---------------------------------------------------------------


async def tenants_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    snapshot = snapshot_of(dialog_manager)
    if not snapshot.decide(SETTINGS_MANAGE).allowed and not snapshot.is_superuser:
        return _denied()
    session = await resolve(dialog_manager, AsyncSession)
    rows = await session.scalars(select(Tenant).where(Tenant.is_deleted.is_(False)))
    items = [(t.id.hex, t.name) for t in rows if snapshot.is_superuser or in_scope(snapshot, t.id)]
    return {
        "text": compose(dialog_manager, _("Выберите магазин:")),
        "items": items,
        "can_platform": snapshot.is_superuser,
    }


async def on_platform_start(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    from app.modules.userbot.presentation.tg_master.states import UserbotPlatformSG

    if not snapshot_of(manager).is_superuser:
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    await manager.start(UserbotPlatformSG.menu)


async def on_tenant(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str
) -> None:
    try:
        tenant_id = UUID(str(item_id))
    except ValueError:
        await callback.answer(error_text("userbot_not_found"), show_alert=True)
        return
    snapshot = snapshot_of(manager)
    if (
        not (snapshot.is_superuser or in_scope(snapshot, tenant_id))
        or not snapshot.decide(SETTINGS_MANAGE, tenant_id).allowed
    ):
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    manager.dialog_data["tenant_id"] = tenant_id.hex
    await manager.switch_to(UserbotSG.sessions)


async def sessions_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return _denied()
    repo = UserbotRepository(await resolve(dialog_manager, AsyncSession))
    rows = await repo.list_sessions(_tenant(dialog_manager))  # type: ignore[arg-type]
    items = [(s.id.hex, f"{s.phone_masked or '—'} · {s.status}") for s in rows]
    return {
        "text": compose(dialog_manager, _("Сессии юзербота:")),
        "items": items,
        "can_edit": True,
    }


async def on_session(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str
) -> None:
    if not _allowed(manager):
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    try:
        sid = UUID(str(item_id))
    except ValueError:
        await callback.answer(error_text("userbot_not_found"), show_alert=True)
        return
    # G13: server-side ownership check - a forged item_id of another tenant is rejected.
    repo = UserbotRepository(await resolve(manager, AsyncSession))
    if await repo.get_session(sid, _tenant(manager)) is None:
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    manager.dialog_data["session_id"] = str(item_id)
    await manager.switch_to(UserbotSG.session_card)


async def session_card_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return _denied()
    session = await resolve(dialog_manager, AsyncSession)
    repo = UserbotRepository(session)
    row = await repo.get_session(
        UUID(str(dialog_manager.dialog_data.get("session_id"))), _tenant(dialog_manager)
    )
    if row is None:
        return {**_denied(), "text": _("Сессия не найдена.")}
    proxy = await ProxyRepository(session).get(row.proxy_id)
    lines = [
        _("Телефон: {phone}").format(phone=row.phone_masked or "—"),
        _("Статус: {status}").format(status=row.status),
        _("Прокси: {proxy}").format(proxy=mask_proxy_url(proxy.url) if proxy else "—"),
    ]
    if row.last_error:
        lines.append(_("Ошибка: {error}").format(error=row.last_error))
    try:
        redis = await resolve(dialog_manager, Redis)
        ttl = int(await redis.ttl(lease_key(row.id)))
        can_reclaim = 0 <= ttl <= STALE_RELEASE_MAX_TTL and await repo.active_count(row.id) == 0
    except (OSError, RedisError):
        # W4-fix: a Redis outage must not break the DB-only session card.
        can_reclaim = False
        _log.debug("userbot_reclaim_probe_failed")
    return {
        "text": compose(dialog_manager, *lines),
        "can_edit": True,
        "can_mailings": row.status == SESSION_STATUS_ACTIVE and row.encrypted_session is not None,
        "can_reclaim": can_reclaim,
    }


async def on_reclaim_lease(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    """W4 p.8: UI re-claim зависшего lease (runbook-процедура). Серверные guard'ы:
    нет QUEUED/RUNNING доставки И TTL ключа упал ниже горизонта renew (владелец
    мертв/завис) — здоровый продлевающийся владелец не вытесняется; остаточное
    окно зависшего >70с владельца описано в docs/ops/userbot-mailings.md."""
    if not _allowed(manager):
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    try:
        session_id = UUID(str(manager.dialog_data.get("session_id")))
    except ValueError:
        await callback.answer(error_text("userbot_not_found"), show_alert=True)
        return
    session = await resolve(manager, AsyncSession)
    repo = UserbotRepository(session)
    if await repo.get_session(session_id, _tenant(manager)) is None:
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    if await repo.active_count(session_id) > 0:
        await notice_and_alert(manager, error_text("userbot_session_busy"))
        await manager.switch_to(UserbotSG.session_card)
        return
    lease = SessionLease(await resolve(manager, Redis))
    released = await lease.force_release_stale(session_id, STALE_RELEASE_MAX_TTL)
    await notice_and_alert(
        manager,
        _("Зависшая блокировка сброшена. Повторите действие.")
        if released
        else _("Блокировка активна (идёт операция) — подождите её завершения."),
        alert=False,
    )
    await manager.switch_to(UserbotSG.session_card)


# --- onboarding -----------------------------------------------------------------------------


async def input_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _("Недостаточно прав для этого действия.")}
    return {"text": _("Введите значение сообщением:")}


async def _login_payload(manager: DialogManager, session_id: UUID) -> dict[str, str] | None:
    redis = await resolve(manager, Redis)
    raw = await redis.getdel(f"{_LOGIN_KEY_PREFIX}{session_id}")
    if raw is None:
        return None
    data: dict[str, str] = json.loads(raw)
    return data


async def on_phone(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    if not _allowed(manager):
        return
    try:
        await message.delete()  # G14: the full phone number must not stay in the chat
    except Exception as error:  # noqa: BLE001
        _log.debug("secret_message_delete_failed", error_type=type(error).__name__)
    phone = value.strip()
    service = await _service(manager)
    try:
        row = await service.start_onboarding(_tenant(manager), phone, actor_id(manager))  # type: ignore[arg-type]
        await _commit(manager)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        await manager.switch_to(UserbotSG.sessions)
        return
    manager.dialog_data["session_id"] = row.id.hex
    redis = await resolve(manager, Redis)
    # C2-2: cooldown per tenant+phone (NOT per session id) so a tombstoned/reused
    # session cannot bypass it (~5 logins/day official limit).
    # F6: HMAC with the platform secret (not a bare sha256 prefix) so a leaked
    # Redis dump cannot be brute-forced over ~10^10 phone numbers. Never logged.
    secret = get_settings().encryption_key_list[0].encode()
    phone_hash = hmac.new(secret, phone.encode(), hashlib.sha256).hexdigest()[:16]
    cooldown_key = f"userbot:cooldown:{_tenant(manager)}:{phone_hash}"
    if not await redis.set(cooldown_key, "1", nx=True, ex=60):
        await notice_and_alert(manager, _("Код уже запрошен. Подождите минуту перед повтором."))
        await manager.switch_to(UserbotSG.code_input)
        return
    creds = await service.get_platform_credentials()
    session = await resolve(manager, AsyncSession)
    proxy = await ProxyRepository(session).get(row.proxy_id)
    if creds is None or proxy is None:
        await service.set_last_error(row.id, _tenant(manager), "api_credentials_missing")  # type: ignore[arg-type]
        await _commit(manager)
        await notice_and_alert(
            manager, _("Платформенные api_id/api_hash не настроены (суперадмин).")
        )
        await manager.switch_to(UserbotSG.session_card)
        return
    client: AuthClient = auth_factory(creds[0], creds[1], proxy.url, None)
    try:
        await client.connect()
        code_hash = await client.send_code_request(phone)
    except tg_errors.FloodWaitError as exc:
        # C2-2: the request was already counted by Telegram - keep the session for
        # reuse and honour the flood cooldown instead of tombstoning.
        _log.warning("userbot_send_code_flood", seconds=exc.seconds)
        await redis.set(cooldown_key, "1", ex=max(60, exc.seconds))
        await service.set_last_error(row.id, _tenant(manager), f"flood_wait:{exc.seconds}")  # type: ignore[arg-type]
        await _commit(manager)
        await notice_and_alert(
            manager, _("Telegram ограничил запросы кода. Подождите и повторите.")
        )
        await manager.switch_to(UserbotSG.session_card)
        return
    except Exception as error:  # noqa: BLE001 - surface type only, never the phone/code
        # C2-2: transient failure - keep the incomplete session for reuse.
        _log.warning("userbot_send_code_failed", error_type=type(error).__name__)
        await service.set_last_error(row.id, _tenant(manager), type(error).__name__)  # type: ignore[arg-type]
        await _commit(manager)
        await notice_and_alert(manager, _("Не удалось отправить код. Повторите ввод номера."))
        await manager.switch_to(UserbotSG.session_card)
        return
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            _log.debug("userbot_disconnect_failed")
    redis = await resolve(manager, Redis)
    # One-shot secret context OUTSIDE FSM: full phone + code hash live only in Redis (TTL).
    # W5 п.15в (approved): plain SET - the last requested code wins; a repeated
    # send_code overwrites the stale code_hash instead of a silent SETNX refusal.
    await redis.set(
        f"{_LOGIN_KEY_PREFIX}{row.id}",
        json.dumps({"phone": phone, "hash": code_hash}),
        ex=_LOGIN_TTL_SECONDS,
    )
    await manager.switch_to(UserbotSG.code_input)


async def _finish_sign_in(manager: DialogManager, string_session: str, session_id: UUID) -> None:
    service = await _service(manager)
    await service.complete_login(session_id, _tenant(manager), string_session)  # type: ignore[arg-type]
    await _commit(manager)
    await notice_and_alert(manager, _("Сессия авторизована."), alert=False)
    await manager.switch_to(UserbotSG.session_card)


async def on_code(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    try:
        await message.delete()
    except Exception as error:  # noqa: BLE001
        _log.debug("secret_message_delete_failed", error_type=type(error).__name__)
    if not _allowed(manager):
        return
    session_id = UUID(str(manager.dialog_data.get("session_id")))
    # G13: ownership BEFORE GETDEL - never consume another tenant's login context.
    own_repo = UserbotRepository(await resolve(manager, AsyncSession))
    if await own_repo.get_session(session_id, _tenant(manager)) is None:
        await notice_and_alert(manager, error_text("userbot_not_found"))
        await manager.switch_to(UserbotSG.sessions)
        return
    payload = await _login_payload(manager, session_id)
    if payload is None:
        await notice_and_alert(manager, _("Код истёк. Повторите ввод номера."))
        await manager.switch_to(UserbotSG.session_card)
        return
    service = await _service(manager)
    creds = await service.get_platform_credentials()
    session = await resolve(manager, AsyncSession)
    row = await UserbotRepository(session).get_session(session_id, _tenant(manager))
    proxy = await ProxyRepository(session).get(row.proxy_id) if row else None
    if creds is None or proxy is None:
        await notice_and_alert(manager, _("Сессия недоступна."))
        await manager.switch_to(UserbotSG.sessions)
        return
    client: AuthClient = auth_factory(creds[0], creds[1], proxy.url, None)
    try:
        await client.connect()
        try:
            string_session = await client.sign_in(payload["phone"], value.strip(), payload["hash"])
        except SessionPasswordNeeded:
            redis = await resolve(manager, Redis)
            await redis.set(
                f"{_LOGIN_KEY_PREFIX}{session_id}",
                json.dumps(payload),
                nx=True,
                ex=_LOGIN_TTL_SECONDS,
            )
            await manager.switch_to(UserbotSG.password_input)
            return
        await _finish_sign_in(manager, string_session, session_id)
    except Exception as error:  # noqa: BLE001
        _log.warning("userbot_sign_in_failed", error_type=type(error).__name__)
        await service.set_last_error(session_id, _tenant(manager), type(error).__name__)  # type: ignore[arg-type]
        await _commit(manager)
        await notice_and_alert(manager, _("Не удалось авторизоваться. Повторите ввод номера."))
        await manager.switch_to(UserbotSG.session_card)
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            _log.debug("userbot_disconnect_failed")


async def on_password(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    try:
        await message.delete()
    except Exception as error:  # noqa: BLE001
        _log.debug("secret_message_delete_failed", error_type=type(error).__name__)
    if not _allowed(manager):
        return
    session_id = UUID(str(manager.dialog_data.get("session_id")))
    # G13: ownership BEFORE GETDEL - never consume another tenant's login context.
    own_repo = UserbotRepository(await resolve(manager, AsyncSession))
    if await own_repo.get_session(session_id, _tenant(manager)) is None:
        await notice_and_alert(manager, error_text("userbot_not_found"))
        await manager.switch_to(UserbotSG.sessions)
        return
    payload = await _login_payload(manager, session_id)
    if payload is None:
        await notice_and_alert(manager, _("Код истёк. Повторите ввод номера."))
        await manager.switch_to(UserbotSG.session_card)
        return
    service = await _service(manager)
    creds = await service.get_platform_credentials()
    session = await resolve(manager, AsyncSession)
    row = await UserbotRepository(session).get_session(session_id, _tenant(manager))
    proxy = await ProxyRepository(session).get(row.proxy_id) if row else None
    if creds is None or proxy is None:
        await notice_and_alert(manager, _("Сессия недоступна."))
        await manager.switch_to(UserbotSG.sessions)
        return
    client: AuthClient = auth_factory(creds[0], creds[1], proxy.url, None)
    try:
        await client.connect()
        string_session = await client.sign_in_password(
            payload["phone"], payload["hash"], value.strip()
        )
        await _finish_sign_in(manager, string_session, session_id)
    except Exception as error:  # noqa: BLE001
        _log.warning("userbot_2fa_failed", error_type=type(error).__name__)
        await service.set_last_error(session_id, _tenant(manager), type(error).__name__)  # type: ignore[arg-type]
        await _commit(manager)
        await notice_and_alert(manager, _("Неверный пароль 2FA. Повторите ввод номера."))
        await manager.switch_to(UserbotSG.session_card)
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            _log.debug("userbot_disconnect_failed")


# --- revoke ---------------------------------------------------------------------------------


async def ask_revoke(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    await manager.switch_to(UserbotSG.confirm_delete_session)


async def on_revoke(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    session_id = UUID(str(manager.dialog_data.get("session_id")))
    service = await _service(manager)
    session = await resolve(manager, AsyncSession)
    row = await UserbotRepository(session).get_session(session_id, _tenant(manager))
    # G2: refuse while a delivery is in flight (never invalidate a running key).
    if row is not None and await _session_busy(manager, session_id):
        await notice_and_alert(manager, error_text("userbot_session_busy"))
        await manager.switch_to(UserbotSG.session_card)
        return
    # G7: capture the string, tombstone in DB FIRST, then log_out best-effort.
    string_session = row.encrypted_session if row is not None else None
    proxy_url: str | None = None
    creds = await service.get_platform_credentials()
    if row is not None and string_session:
        proxy = await ProxyRepository(session).get(row.proxy_id)
        proxy_url = proxy.url if proxy is not None else None
    try:
        await service.revoke_session(session_id, _tenant(manager))  # type: ignore[arg-type]
        await _commit(manager)
        # The proxy is in quarantine now; the outcome of the click is the notice (the alert
        # goes right before the window switch - W1: a logout warning below must win the popup).
        set_notice(manager, _("Сессия отозвана, прокси в карантине."))
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        await manager.switch_to(UserbotSG.sessions)
        return
    warned = False
    if string_session and creds is not None and proxy_url is not None:
        client: AuthClient = auth_factory(creds[0], creds[1], proxy_url, string_session)
        try:
            async with _ui_lease(manager, session_id):
                try:
                    await client.connect()
                    await client.log_out()
                except Exception as error:  # noqa: BLE001 - DB revoke already committed
                    _log.warning("userbot_logout_failed", error_type=type(error).__name__)
                finally:
                    try:
                        await client.disconnect()
                    except Exception:  # noqa: BLE001
                        _log.debug("userbot_disconnect_failed")
        except DomainError:
            # F5: busy lease -> TG session stays alive; tell the user honestly.
            _log.info("userbot_logout_skipped_busy", session_id=str(session_id))
            warned = True  # W1: the warning is added to the notice and wins the popup
            await add_notice_and_alert(
                manager,
                _(
                    "Telegram-сеанс не завершён автоматически — завершите вручную "
                    "в приложении (Настройки → Устройства)."
                ),
                alert=True,  # the session stays alive: the operator must end it by hand (B6)
            )
        except Exception as error:  # noqa: BLE001 - Redis acquire error after DB commit
            _log.warning("userbot_logout_lease_error", error_type=type(error).__name__)
            warned = True  # W1: the warning is added to the notice and wins the popup
            await add_notice_and_alert(
                manager,
                _(
                    "Telegram-сеанс не завершён автоматически — завершите вручную "
                    "в приложении (Настройки → Устройства)."
                ),
                alert=True,  # the session stays alive: the operator must end it by hand (B6)
            )
    if not warned:
        # No logout warning: the revoke itself is the outcome of the click (W1: one popup).
        await answer_alert(manager, _("Сессия отозвана, прокси в карантине."), alert=True)
    await manager.switch_to(UserbotSG.sessions)


# --- mailings -------------------------------------------------------------------------------


async def mailings_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return _denied()
    repo = UserbotRepository(await resolve(dialog_manager, AsyncSession))
    session_id = UUID(str(dialog_manager.dialog_data.get("session_id")))
    rows = [
        m
        for m in await repo.list_mailings(_tenant(dialog_manager))  # type: ignore[arg-type]
        if m.session_id == session_id
    ]
    items = [
        (m.id.hex, f"{m.status} · {m.frequency_minutes}±{m.interval_minutes} мин") for m in rows
    ]
    return {
        "text": compose(dialog_manager, _("Рассылки сессии:")),
        "items": items,
        "can_edit": True,
    }


async def on_edit_text(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    if not _allowed(manager):
        return
    service = await _service(manager)
    try:
        await service.update_mailing(
            UUID(str(manager.dialog_data.get("mailing_id"))),
            _tenant(manager),  # type: ignore[arg-type]
            text=value,
        )
        await _commit(manager)
        await notice_and_alert(manager, _("Готово."), alert=False)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
    await manager.switch_to(UserbotSG.mailing_card)


async def start_edit_text(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    await manager.switch_to(UserbotSG.edit_text)


async def start_edit_chats(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    await manager.switch_to(UserbotSG.edit_chats)


async def start_edit_schedule(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    await manager.switch_to(UserbotSG.edit_schedule)


async def on_edit_chats(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    """G3: edit chat_ids with the same runtime group-consent check as creation."""
    if not _allowed(manager):
        return
    try:
        chat_ids = [int(part.strip()) for part in value.split(",") if part.strip()]
    except ValueError:
        chat_ids = []
    if not chat_ids or any(c >= 0 for c in chat_ids):
        await notice_and_alert(manager, error_text("invalid_chat_ids"))
        return
    service = await _service(manager)
    session = await resolve(manager, AsyncSession)
    row = await UserbotRepository(session).get_session(
        UUID(str(manager.dialog_data.get("session_id"))), _tenant(manager)
    )
    creds = await service.get_platform_credentials()
    proxy = await ProxyRepository(session).get(row.proxy_id) if row else None
    if creds is None or proxy is None or row is None or not row.encrypted_session:
        await notice_and_alert(manager, error_text("userbot_session_not_ready"))
        await manager.switch_to(UserbotSG.mailing_card)
        return
    if await _session_busy(manager, row.id):
        await notice_and_alert(manager, error_text("userbot_session_busy"))
        await manager.switch_to(UserbotSG.mailing_card)
        return
    client: AuthClient = auth_factory(creds[0], creds[1], proxy.url, row.encrypted_session)
    access: dict[str, int] = {}
    try:
        async with _ui_lease(manager, row.id) as lost:
            try:
                await client.connect()
                access = await _confirm_groups(client, chat_ids)
                if lost.is_set():
                    raise DomainError("Session busy", code="userbot_session_busy")
            finally:
                # F2: disconnect INSIDE the lease block (before release).
                try:
                    await client.disconnect()
                except Exception:  # noqa: BLE001
                    _log.debug("userbot_disconnect_failed")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        await manager.switch_to(UserbotSG.mailings)
        return
    except Exception as error:  # noqa: BLE001
        _log.warning("userbot_consent_check_failed", error_type=type(error).__name__)
        await notice_and_alert(
            manager, _("Группа недоступна: подтвердите подключение аккаунта к группе.")
        )
        await manager.switch_to(UserbotSG.mailing_card)
        return
    try:
        await service.update_mailing(
            UUID(str(manager.dialog_data.get("mailing_id"))),
            _tenant(manager),  # type: ignore[arg-type]
            chat_ids=chat_ids,
            chat_access=access,
            session_id=row.id,
        )
        await _commit(manager)
        await notice_and_alert(manager, _("Готово."), alert=False)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
    await manager.switch_to(UserbotSG.mailing_card)


async def on_edit_schedule(
    message: Message, widget: Any, manager: DialogManager, value: str
) -> None:
    """G3: edit frequency±interval (validated interval<frequency by the service)."""
    if not _allowed(manager):
        return
    parts = value.replace(",", " ").split()
    try:
        frequency = int(parts[0])
        interval = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        await notice_and_alert(manager, _("Формат: частота разброс (в минутах), например 60 10."))
        return
    service = await _service(manager)
    try:
        await service.update_mailing(
            UUID(str(manager.dialog_data.get("mailing_id"))),
            _tenant(manager),  # type: ignore[arg-type]
            frequency_minutes=frequency,
            interval_minutes=interval,
        )
        await _commit(manager)
        await notice_and_alert(manager, _("Готово."), alert=False)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
    await manager.switch_to(UserbotSG.mailing_card)


async def on_mailing(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str
) -> None:
    if not _allowed(manager):
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    manager.dialog_data["mailing_id"] = str(item_id)
    await manager.switch_to(UserbotSG.mailing_card)


async def mailing_card_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return _denied()
    repo = UserbotRepository(await resolve(dialog_manager, AsyncSession))
    row = await repo.get_mailing(
        UUID(str(dialog_manager.dialog_data.get("mailing_id"))), _tenant(dialog_manager)
    )
    if row is None:
        return {**_denied(), "text": _("Рассылка не найдена.")}
    lines = [
        _("Статус: {status}").format(status=row.status),
        _("Чаты: {chats}").format(chats=", ".join(str(c) for c in row.chat_ids)),
        _("Частота: {f}±{i} мин").format(f=row.frequency_minutes, i=row.interval_minutes),
        _("Следующий запуск: {at}").format(at=row.next_run_at.isoformat()),
    ]
    if row.last_error:
        lines.append(_("Ошибка: {error}").format(error=row.last_error))
    return {
        "text": compose(dialog_manager, *lines),
        "can_edit": True,
        "can_pause": row.status == MAILING_STATUS_IDLE,
        "can_resume": row.status == MAILING_STATUS_PAUSED,
        "can_now": row.status == MAILING_STATUS_IDLE,
    }


async def _mailing_action(manager: DialogManager, action: str) -> None:
    if not _allowed(manager):
        return
    mailing_id = UUID(str(manager.dialog_data.get("mailing_id")))
    service = await _service(manager)
    try:
        if action == "pause":
            await service.set_paused(mailing_id, _tenant(manager), True)  # type: ignore[arg-type]
        elif action == "resume":
            await service.set_paused(mailing_id, _tenant(manager), False)  # type: ignore[arg-type]
        elif action == "now":
            await service.enqueue(mailing_id, _tenant(manager))
        elif action == "delete":
            await service.delete_mailing(mailing_id, _tenant(manager))  # type: ignore[arg-type]
        await _commit(manager)
        await notice_and_alert(manager, _("Готово."), alert=False)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))


async def on_pause(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    await _mailing_action(manager, "pause")
    await manager.switch_to(UserbotSG.mailing_card)


async def on_resume(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    await _mailing_action(manager, "resume")
    await manager.switch_to(UserbotSG.mailing_card)


async def on_send_now(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    await _mailing_action(manager, "now")
    await manager.switch_to(UserbotSG.mailing_card)


async def ask_delete_mailing(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    await manager.switch_to(UserbotSG.confirm_delete_mailing)


async def on_delete_mailing(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    await _mailing_action(manager, "delete")
    await manager.switch_to(UserbotSG.mailings)


# --- create wizard --------------------------------------------------------------------------


async def start_create(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        await callback.answer(_("Недостаточно прав для этого действия."), show_alert=True)
        return
    manager.dialog_data.pop("draft_chats", None)
    manager.dialog_data.pop("draft_text", None)
    await _drop_draft_media(manager)
    await manager.switch_to(UserbotSG.create_chats)


async def on_chats(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    if not _allowed(manager):
        return
    try:
        chat_ids = [int(part.strip()) for part in value.split(",") if part.strip()]
    except ValueError:
        chat_ids = []
    if not chat_ids or any(c >= 0 for c in chat_ids):
        await notice_and_alert(manager, error_text("invalid_chat_ids"))
        return
    service = await _service(manager)
    creds = await service.get_platform_credentials()
    session = await resolve(manager, AsyncSession)
    row = await UserbotRepository(session).get_session(
        UUID(str(manager.dialog_data.get("session_id"))), _tenant(manager)
    )
    proxy = await ProxyRepository(session).get(row.proxy_id) if row else None
    if creds is None or proxy is None or row is None or not row.encrypted_session:
        await notice_and_alert(manager, error_text("userbot_session_not_ready"))
        await manager.switch_to(UserbotSG.mailings)
        return
    if await _session_busy(manager, row.id):
        await notice_and_alert(manager, error_text("userbot_session_busy"))
        await manager.switch_to(UserbotSG.mailings)
        return
    # D4 consent: runtime availability + group membership before freezing chat_ids.
    client: AuthClient = auth_factory(creds[0], creds[1], proxy.url, row.encrypted_session)
    access: dict[str, int] = {}
    try:
        async with _ui_lease(manager, row.id) as lost:
            try:
                await client.connect()
                access = await _confirm_groups(client, chat_ids)
                if lost.is_set():
                    raise DomainError("Session busy", code="userbot_session_busy")
            finally:
                # F2: disconnect INSIDE the lease block (before release).
                try:
                    await client.disconnect()
                except Exception:  # noqa: BLE001
                    _log.debug("userbot_disconnect_failed")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        await manager.switch_to(UserbotSG.mailings)
        return
    except Exception as error:  # noqa: BLE001
        _log.warning("userbot_consent_check_failed", error_type=type(error).__name__)
        await notice_and_alert(
            manager, _("Группа недоступна: подтвердите подключение аккаунта к группе.")
        )
        await manager.switch_to(UserbotSG.mailings)
        return
    manager.dialog_data["draft_chats"] = chat_ids
    manager.dialog_data["draft_access"] = access
    await manager.switch_to(UserbotSG.create_text)


async def on_text(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    if not _allowed(manager):
        return
    manager.dialog_data["draft_text"] = value
    await manager.switch_to(UserbotSG.create_media)


async def on_media(message: Message, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    media_type = "text"
    file_id: str | None = None
    if message.photo:
        media_type, file_id = "photo", message.photo[-1].file_id
    elif message.document:
        media_type, file_id = "document", message.document.file_id
    elif message.video:
        media_type, file_id = "video", message.video.file_id
    if file_id is None:
        await notice_and_alert(manager, _("Пришлите фото, видео или документ."))
        return
    storage = await resolve(manager, cast(Any, StorageService))
    file = await _bot(manager).get_file(file_id)
    data = await _bot(manager).download_file(file.file_path)
    # W4 p.9: a re-upload replaces the draft — compensate the previous object.
    await _drop_draft_media(manager)
    ref = f"userbot/{uuid4().hex}"
    await storage.save(ref, data.read() if hasattr(data, "read") else bytes(data))
    _DRAFT_MEDIA[_chat_id(manager)] = ref
    manager.dialog_data["draft_media"] = {"type": media_type, "ref": ref}
    await manager.switch_to(UserbotSG.create_schedule)


async def on_skip_media(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    await _drop_draft_media(manager)
    await manager.switch_to(UserbotSG.create_schedule)


async def on_schedule(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    if not _allowed(manager):
        return
    parts = value.replace(",", " ").split()
    try:
        frequency = int(parts[0])
        interval = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        await notice_and_alert(manager, _("Формат: частота разброс (в минутах), например 60 10."))
        return
    media = manager.dialog_data.get("draft_media") or {}
    service = await _service(manager)
    try:
        row = await service.create_mailing(
            _tenant(manager),  # type: ignore[arg-type]
            UUID(str(manager.dialog_data.get("session_id"))),
            chat_ids=list(manager.dialog_data.get("draft_chats") or []),
            text=str(manager.dialog_data.get("draft_text") or ""),
            media_type=str(media.get("type") or "text"),
            media_ref=media.get("ref"),
            frequency_minutes=frequency,
            interval_minutes=interval,
            chat_access=dict(manager.dialog_data.get("draft_access") or {}),
        )
        await _commit(manager)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    # W4 p.9: media ownership moved to the DB row — never compensate it now.
    _DRAFT_MEDIA.pop(_chat_id(manager), None)
    manager.dialog_data.pop("draft_media", None)
    manager.dialog_data["mailing_id"] = row.id.hex
    await manager.switch_to(UserbotSG.preview, show_mode=ShowMode.DELETE_AND_SEND)


async def preview_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return _denied()
    repo = UserbotRepository(await resolve(dialog_manager, AsyncSession))
    row = await repo.get_mailing(
        UUID(str(dialog_manager.dialog_data.get("mailing_id"))), _tenant(dialog_manager)
    )
    if row is None:
        return {**_denied(), "text": _("Рассылка не найдена.")}
    chat_id = _chat_id(dialog_manager)
    if not dialog_manager.dialog_data.get("ub_preview_id"):
        try:
            if row.media_type != "text" and row.media_ref:
                # G17: preview the actual media (plain, no parse_mode), not just text.
                storage = await resolve(dialog_manager, cast(Any, StorageService))
                data = await storage.get(row.media_ref)
                filename = row.media_ref.rsplit("/", 1)[-1]
                sender = getattr(_bot(dialog_manager), f"send_{row.media_type}")
                sent = await sender(
                    chat_id, BufferedInputFile(data, filename=filename), caption=row.text or ""
                )
            else:
                sent = await _bot(dialog_manager).send_message(chat_id, row.text or "—")
        except Exception as error:  # noqa: BLE001
            _log.warning("userbot_preview_failed", error_type=type(error).__name__)
            return {"text": _("Не удалось отправить предпросмотр."), "can_now": False}
        dialog_manager.dialog_data["ub_preview_id"] = sent.message_id
        _track_preview(chat_id, int(sent.message_id))
    return {
        "text": compose(dialog_manager, _("Предпросмотр отправлен выше. Отправить сейчас?")),
        "can_now": row.status == MAILING_STATUS_IDLE,
    }


async def on_preview_done(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    await cleanup_userbot_previews(manager)
    manager.dialog_data.pop("ub_preview_id", None)
    await manager.switch_to(UserbotSG.mailings)


async def on_preview_now(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    await cleanup_userbot_previews(manager)
    manager.dialog_data.pop("ub_preview_id", None)
    await _mailing_action(manager, "now")
    await manager.switch_to(UserbotSG.mailings)


# --- dialog ---------------------------------------------------------------------------------


def _back(state: Any, id: str) -> SwitchTo:
    return SwitchTo(Format(_("Назад")), id=id, state=state)


def userbot_dialog() -> Dialog:
    return Dialog(
        Window(
            Format("{text}"),
            Select(
                Format("{item[1]}"),
                id="ub_tenant",
                item_id_getter=lambda item: item[0],
                items="items",
                on_click=on_tenant,
            ),
            Button(
                Format(_("Платформенные ключи Telegram")),
                id="ub_platform",
                on_click=on_platform_start,
                when="can_platform",
            ),
            Cancel(Format(_("Назад"))),
            state=UserbotSG.tenants,
            getter=tenants_getter,
        ),
        Window(
            Format("{text}"),
            Select(
                Format("{item[1]}"),
                id="ub_session",
                item_id_getter=lambda item: item[0],
                items="items",
                on_click=on_session,
            ),
            Column(
                SwitchTo(
                    Format(_("Добавить сессию")),
                    id="ub_add",
                    state=UserbotSG.phone_input,
                    when="can_edit",
                ),
            ),
            nav_menu_row(_back(UserbotSG.tenants, "ub_sess_back")),
            state=UserbotSG.sessions,
            getter=sessions_getter,
        ),
        Window(
            Format("{text}"),
            Column(
                SwitchTo(
                    Format(_("Рассылки")),
                    id="ub_mailings",
                    state=UserbotSG.mailings,
                    when="can_mailings",
                ),
                Button(
                    Format(_("Отозвать сессию")),
                    id="ub_revoke",
                    on_click=ask_revoke,
                    when="can_edit",
                ),
                Button(
                    Format(_("Сбросить зависшую блокировку")),
                    id="ub_reclaim",
                    on_click=on_reclaim_lease,
                    when="can_reclaim",
                ),
            ),
            nav_menu_row(_back(UserbotSG.sessions, "ub_card_back")),
            state=UserbotSG.session_card,
            parse_mode=ParseMode.HTML,
            getter=session_card_getter,
        ),
        Window(
            Format("{text}"),
            TextInput(id="ub_phone_in", type_factory=str, on_success=on_phone),
            nav_menu_row(_back(UserbotSG.sessions, "ub_phone_back")),
            state=UserbotSG.phone_input,
            getter=input_getter,
        ),
        Window(
            Format(_("Введите код из Telegram сообщением (оно будет удалено):")),
            TextInput(id="ub_code_in", type_factory=str, on_success=on_code),
            nav_menu_row(),
            state=UserbotSG.code_input,
        ),
        Window(
            Format(_("Введите пароль 2FA сообщением (оно будет удалено):")),
            TextInput(id="ub_pass_in", type_factory=str, on_success=on_password),
            nav_menu_row(),
            state=UserbotSG.password_input,
        ),
        Window(
            Format("{text}"),
            Select(
                Format("{item[1]}"),
                id="ub_mailing",
                item_id_getter=lambda item: item[0],
                items="items",
                on_click=on_mailing,
            ),
            Column(
                Button(
                    Format(_("Создать рассылку")),
                    id="ub_create",
                    on_click=start_create,
                    when="can_edit",
                ),
            ),
            nav_menu_row(_back(UserbotSG.session_card, "ub_mail_back")),
            state=UserbotSG.mailings,
            getter=mailings_getter,
        ),
        Window(
            Format("{text}"),
            Column(
                Button(Format(_("Пауза")), id="ub_pause", on_click=on_pause, when="can_pause"),
                Button(
                    Format(_("Возобновить")), id="ub_resume", on_click=on_resume, when="can_resume"
                ),
                Button(
                    Format(_("Отправить сейчас")), id="ub_now", on_click=on_send_now, when="can_now"
                ),
                Button(
                    Format(_("Изменить текст")),
                    id="ub_edit_text",
                    on_click=start_edit_text,
                    when="can_edit",
                ),
                Button(
                    Format(_("Изменить чаты")),
                    id="ub_edit_chats",
                    on_click=start_edit_chats,
                    when="can_edit",
                ),
                Button(
                    Format(_("Изменить частоту")),
                    id="ub_edit_schedule",
                    on_click=start_edit_schedule,
                    when="can_edit",
                ),
                Button(
                    Format(_("Удалить")), id="ub_del", on_click=ask_delete_mailing, when="can_edit"
                ),
            ),
            nav_menu_row(_back(UserbotSG.mailings, "ub_mcard_back")),
            state=UserbotSG.mailing_card,
            parse_mode=ParseMode.HTML,
            getter=mailing_card_getter,
        ),
        Window(
            Format(_("Новый текст уведомления:")),
            TextInput(id="ub_edit_text_in", type_factory=str, on_success=on_edit_text),
            nav_menu_row(_back(UserbotSG.mailing_card, "ub_edit_text_back")),
            state=UserbotSG.edit_text,
        ),
        Window(
            Format(
                _("Новые chat ID групп через запятую (только группы, аккаунт должен быть в них):")
            ),
            TextInput(id="ub_edit_chats_in", type_factory=str, on_success=on_edit_chats),
            nav_menu_row(_back(UserbotSG.mailing_card, "ub_edit_chats_back")),
            state=UserbotSG.edit_chats,
        ),
        Window(
            Format(_("Новая частота и разброс в минутах, например 60 10:")),
            TextInput(id="ub_edit_sched_in", type_factory=str, on_success=on_edit_schedule),
            nav_menu_row(_back(UserbotSG.mailing_card, "ub_edit_sched_back")),
            state=UserbotSG.edit_schedule,
        ),
        Window(
            Format(_("Chat ID групп через запятую (аккаунт должен быть добавлен в группы):")),
            TextInput(id="ub_chats_in", type_factory=str, on_success=on_chats),
            nav_menu_row(Button(Format(_("Назад")), id="ub_chats_back", on_click=on_create_cancel)),
            state=UserbotSG.create_chats,
        ),
        Window(
            Format(_("Текст уведомления (без кнопок):")),
            TextInput(id="ub_text_in", type_factory=str, on_success=on_text),
            nav_menu_row(_back(UserbotSG.create_chats, "ub_text_back")),
            state=UserbotSG.create_text,
        ),
        Window(
            Format(_("Пришлите медиа или пропустите:")),
            MessageInput(on_media, id="ub_media_in"),
            Row(
                Button(Format(_("Без медиа")), id="ub_skip_media", on_click=on_skip_media),
            ),
            nav_menu_row(_back(UserbotSG.create_text, "ub_media_back")),
            state=UserbotSG.create_media,
        ),
        Window(
            Format(_("Частота и разброс в минутах, например 60 10:")),
            TextInput(id="ub_sched_in", type_factory=str, on_success=on_schedule),
            nav_menu_row(_back(UserbotSG.create_media, "ub_sched_back")),
            state=UserbotSG.create_schedule,
        ),
        Window(
            Format("{text}"),
            Row(
                Button(
                    Format(_("Отправить сейчас")),
                    id="ub_prev_now",
                    on_click=on_preview_now,
                    when="can_now",
                ),
                Button(Format(_("В список")), id="ub_prev_done", on_click=on_preview_done),
            ),
            nav_menu_row(),
            state=UserbotSG.preview,
            getter=preview_getter,
        ),
        Window(
            Format(_("Отозвать сессию? Доставка прекратится, прокси уйдёт в карантин.")),
            Row(
                Button(Format(_("Да")), id="ub_revoke_yes", on_click=on_revoke),
            ),
            confirm_nav_row(UserbotSG.session_card, "ub_revoke_no"),
            state=UserbotSG.confirm_delete_session,
        ),
        Window(
            Format(_("Удалить рассылку?")),
            Row(
                Button(Format(_("Да")), id="ub_del_yes", on_click=on_delete_mailing),
            ),
            confirm_nav_row(UserbotSG.mailing_card, "ub_del_no"),
            state=UserbotSG.confirm_delete_mailing,
        ),
        getter=nav_texts_getter,
        on_close=_on_userbot_close,
    )
