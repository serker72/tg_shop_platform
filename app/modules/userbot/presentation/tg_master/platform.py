"""Platform Telegram api_id/api_hash screen - SUPERUSER ONLY (task-03, D3).

Mirrors the Binance platform screen: every getter/handler re-checks
``is_superuser`` on the server, the api_hash input message is deleted, the DB
column is EncryptedString; nothing secret enters FSM/dialog data or logs.
Key change audit matches BinancePlatformService.upsert (no audit record there;
only the fiat-rate change is audited) - kept consistent per task instruction.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from aiogram.enums import ParseMode
from aiogram.types import Message
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Cancel, Group, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _
from app.modules.iam.presentation.tg_master.common import snapshot_of
from app.modules.userbot.presentation.tg_master.states import UserbotPlatformSG
from app.modules.userbot.service import UserbotService
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    resolve,
)
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    nav_menu_row,
    nav_texts_getter,
)

_log = structlog.get_logger(__name__)


def _allowed(manager: DialogManager) -> bool:
    return bool(snapshot_of(manager).is_superuser)


async def _commit(manager: DialogManager) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    await (await resolve(manager, AsyncSession)).commit()


async def menu_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _("Недостаточно прав для этого действия."), "can_edit": False}
    service = await resolve(dialog_manager, UserbotService)
    creds = await service.get_platform_credentials()
    lines = [
        _("Telegram API (платформа): {state}").format(
            state=_("настроен") if creds else _("не настроен")
        ),
        f"api_id: {creds[0] if creds else '—'}",
        f"api_hash: {'••••' if creds else '—'}",
    ]
    notice = dialog_manager.dialog_data.pop("ub_platform_error", None)
    if notice:
        lines.append(str(notice))
    return {"text": "\n".join(lines), "can_edit": True}


async def input_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _("Недостаточно прав для этого действия.")}
    return {"text": _("Введите значение сообщением:")}


async def on_api_id(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    if not _allowed(manager):
        return
    try:
        api_id = int(value.strip())
    except ValueError:
        manager.dialog_data["ub_platform_error"] = _("api_id должен быть целым числом.")
        await manager.switch_to(UserbotPlatformSG.menu)
        return
    service = await resolve(manager, UserbotService)
    creds = await service.get_platform_credentials()
    try:
        await service.set_platform_credentials(
            api_id, creds[1] if creds else "", actor_id(manager), _superuser_checker(manager)
        )
        await _commit(manager)
    except DomainError:
        manager.dialog_data["ub_platform_error"] = _("Заполните api_id и api_hash.")
    await manager.switch_to(UserbotPlatformSG.menu)


async def on_api_hash(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    if not _allowed(manager):
        return
    try:
        service = await resolve(manager, UserbotService)
        creds = await service.get_platform_credentials()
        await service.set_platform_credentials(
            creds[0] if creds else 0, value.strip(), actor_id(manager), _superuser_checker(manager)
        )
        await _commit(manager)
    except DomainError:
        manager.dialog_data["ub_platform_error"] = _("Заполните api_id и api_hash.")
    finally:
        try:
            await message.delete()
        except Exception as error:  # noqa: BLE001 - deletion is best-effort
            _log.debug("secret_message_delete_failed", error_type=type(error).__name__)
    await manager.switch_to(UserbotPlatformSG.menu)


def _superuser_checker(manager: DialogManager) -> Callable[[int], Awaitable[None]]:
    """Server-side superuser re-check against the DB (not only the snapshot)."""

    async def check(actor: int) -> None:
        from sqlalchemy import select
        from sqlalchemy.ext.asyncio import AsyncSession

        from app.modules.iam.models import User as IamUser
        from app.shared_kernel.domain.exceptions import PermissionDeniedError

        session = await resolve(manager, AsyncSession)
        row = await session.scalar(
            select(IamUser).where(
                IamUser.telegram_user_id == actor,
                IamUser.is_superuser.is_(True),
                IamUser.is_active.is_(True),
                IamUser.is_deleted.is_(False),
            )
        )
        if row is None:
            raise PermissionDeniedError("Superuser required", code="permission_denied")

    return check


def _input_window(state: Any, widget_id: str, on_success: Any) -> Window:
    return Window(
        Format("{text}"),
        TextInput(id=widget_id, type_factory=str, on_success=on_success),
        nav_menu_row(
            SwitchTo(Format(_("⬅️ Назад")), id=f"{widget_id}_back", state=UserbotPlatformSG.menu)
        ),
        state=state,
        parse_mode=ParseMode.HTML,
        getter=input_getter,
    )


def userbot_platform_dialog() -> Dialog:
    return Dialog(
        Window(
            Format("{text}"),
            Group(
                SwitchTo(
                    Format(_("🔑 api_id")),
                    id="ubp_id",
                    state=UserbotPlatformSG.id_input,
                    when="can_edit",
                ),
                SwitchTo(
                    Format(_("🔐 api_hash")),
                    id="ubp_hash",
                    state=UserbotPlatformSG.hash_input,
                    when="can_edit",
                ),
                width=2,
            ),
            nav_menu_row(Cancel(Format(_("⬅️ Назад")))),
            state=UserbotPlatformSG.menu,
            parse_mode=ParseMode.HTML,
            getter=menu_getter,
        ),
        _input_window(UserbotPlatformSG.id_input, "ubp_id_in", on_api_id),
        _input_window(UserbotPlatformSG.hash_input, "ubp_hash_in", on_api_hash),
        getter=nav_texts_getter,
    )
