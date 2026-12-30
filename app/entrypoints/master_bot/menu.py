"""Main menu skeleton (aiogram-dialog): section buttons visible by permissions.

"Shops", "Staff" (task 05) and "Roles" (task 06) open the IAM dialogs, "Settings" (task 07)
the system settings dialog; the other sections are built in tasks 08-09 and their buttons
only answer "in progress".
"""

from __future__ import annotations

from typing import Any, Final

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.markdown import hbold
from aiogram_dialog import Dialog, DialogManager, StartMode, Window
from aiogram_dialog.api.internal import CONTEXT_KEY
from aiogram_dialog.widgets.kbd import Button, Group, Row
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _
from app.entrypoints.master_bot.texts import Texts
from app.modules.billing.presentation.tg_master import BillingSG, billing_dialog
from app.modules.billing.presentation.tg_master.states import BinanceOpsSG
from app.modules.bot_manager.presentation.tg_master import bots_dialog
from app.modules.bot_manager.presentation.tg_master.proxies import proxies_dialog
from app.modules.bot_manager.presentation.tg_master.states import BotsSG, ProxiesSG
from app.modules.catalog.presentation.tg_master import catalog_dialog, items_dialog
from app.modules.iam.admin_service import TenantAdminService
from app.modules.iam.permissions import (
    LOGS_VIEW,
    PROXIES_MANAGE,
    ROLES_MANAGE,
    SETTINGS_MANAGE,
    TENANTS_VIEW_ALL,
)
from app.modules.iam.presentation.tg_master import (
    RolesSG,
    StaffSG,
    TenantsSG,
    effective_dialog,
    log_channels_dialog,
    overrides_dialog,
    roles_dialog,
    staff_dialog,
    tenants_dialog,
)
from app.modules.iam.presentation.tg_master import tenants as tenants_module
from app.modules.iam.presentation.tg_master.common import STAFF_VIEW_PERMISSIONS
from app.modules.iam.presentation.tg_master.staff import open_self_timezone, self_timezone_user
from app.modules.iam.snapshot import PermissionSnapshot
from app.modules.logging.presentation.tg_master import LogsSG, logs_dialog
from app.modules.mailings.presentation.tg_master import (
    MailingsSG,
    buttons_dialog,
    mailings_dialog,
)
from app.modules.mailings.presentation.tg_master.mailings import preview_catalog_button
from app.modules.system.presentation.tg_master import SettingsSG, settings_dialog
from app.modules.userbot.presentation.tg_master import (
    UserbotSG,
    userbot_dialog,
    userbot_platform_dialog,
)
from app.shared_kernel.presentation.tg_master.common import actor_id, resolve
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    register_menu_opener,
    run_reset_cleanups,
)

__all__ = ["MENU_PERMISSIONS", "MainMenu", "build_menu_router", "main_menu_getter"]

#: Section -> permissions any of which shows its button (shops/bots: also own shops).
SECTION_PERMISSIONS: Final[dict[str, tuple[str, ...]]] = {
    "shops": (TENANTS_VIEW_ALL,),
    # ``users.view``: single source with the server-side check of the staff dialog.
    "staff": STAFF_VIEW_PERMISSIONS,
    "roles": (ROLES_MANAGE,),
    "settings": (SETTINGS_MANAGE,),
    "logs": (LOGS_VIEW,),
    "proxies": (PROXIES_MANAGE,),
    "userbot": (SETTINGS_MANAGE,),
    # IA menu A (F20, 17.12): Owner-only operations (withdraw / redeem / convert /
    # allowlist) is a separate top-level superuser section; no permission slug.
    "ops": (),
}
MENU_PERMISSIONS: Final = frozenset(s for slugs in SECTION_PERMISSIONS.values() for s in slugs)
_SHOP_SECTIONS: Final = frozenset({"shops"})
#: Sections gated by ``is_superuser`` only (the server-side gate of the Binance dialogs).
_SUPERUSER_SECTIONS: Final = frozenset({"ops"})
#: Regular (non-superuser) sections in registry order: all but the last go two per row.
_GRID_SECTIONS: Final = tuple(s for s in SECTION_PERMISSIONS if s not in _SUPERUSER_SECTIONS)
#: Sections that already have a dialog (the rest answer "in progress").
_SECTION_DIALOGS: Final[dict[str, State]] = {
    "shops": TenantsSG.list,
    "staff": StaffSG.list,
    "roles": RolesSG.list,
    "settings": SettingsSG.main,
    "logs": LogsSG.list,
    "proxies": ProxiesSG.types,
    "userbot": UserbotSG.tenants,
    "ops": BinanceOpsSG.menu,
}


class MainMenu(StatesGroup):
    main = State()


def visible_sections(snapshot: PermissionSnapshot) -> dict[str, bool]:
    result = {}
    for section, slugs in SECTION_PERMISSIONS.items():
        if section in _SUPERUSER_SECTIONS:
            result[section] = bool(snapshot.is_superuser)
            continue
        allowed = any(snapshot.decide(slug).allowed for slug in slugs)
        if section in _SHOP_SECTIONS and snapshot.tenants:
            allowed = True
        result[section] = allowed
    return result


async def main_menu_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    from app.entrypoints.master_bot.middlewares import SNAPSHOT_KEY, has_panel_access

    snapshot: PermissionSnapshot = dialog_manager.middleware_data[SNAPSHOT_KEY]
    data: dict[str, Any] = {f"can_{k}": v for k, v in visible_sections(snapshot).items()}
    data.update(
        title=hbold(Texts.main_menu_title()),
        btn_shops=_("🏪 Магазины"),
        btn_staff=_("👥 Сотрудники"),
        btn_roles=_("🔑 Роли"),
        btn_settings=_("⚙️ Настройки"),
        btn_logs=_("📜 Логи"),
        btn_proxies=_("🌐 Прокси"),
        btn_userbot=_("🌍 Группы"),
        btn_ops=_("💱 Операции"),
        btn_timezone=_("🕐 Часовой пояс"),
        can_timezone=has_panel_access(snapshot),
    )
    return data


async def _section_soon(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await callback.answer(Texts.section_soon())


async def _preview_stub(callback: CallbackQuery) -> None:
    """Non-link preview buttons: an alert only, no navigation (task 13b)."""
    await callback.answer(_("Доступно в следующих версиях."), show_alert=True)


async def _open_section(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Re-check the section rights: ``when`` hides a button but a forged callback still
    reaches this handler."""
    from app.entrypoints.master_bot.middlewares import SNAPSHOT_KEY

    section = str(button.widget_id)
    if not visible_sections(manager.middleware_data[SNAPSHOT_KEY]).get(section, False):
        await callback.answer(Texts.no_access(), show_alert=True)  # a refusal is a modal alert
        return
    snapshot: PermissionSnapshot = manager.middleware_data[SNAPSHOT_KEY]
    if section in _SHOP_SECTIONS and tenants_module.is_quick_entry_actor(snapshot):
        # task-01a: an employee assigned to exactly ONE shop opens its card at once.
        service = await resolve(manager, TenantAdminService)
        shops = await service.list_tenants(actor_id(manager))
        shop = tenants_module.single_shop_entry(snapshot, shops)
        if shop is not None:
            await manager.start(TenantsSG.card, data={"tenant_id": str(shop.id)})
            return
    await manager.start(_SECTION_DIALOGS[section])


def _button(section: str) -> Button:
    handler = _open_section if section in _SECTION_DIALOGS else _section_soon
    return Button(Format(f"{{btn_{section}}}"), id=section, on_click=handler, when=f"can_{section}")


def build_main_menu_dialog() -> Dialog:
    return Dialog(
        Window(
            Format("{title}"),
            # Sections: two per row; the LAST regular section, the superuser-only sections
            # and the timezone button share one row (short labels), so the menu of a
            # superuser has no row of a single button. Source of sections: the
            # ``SECTION_PERMISSIONS`` registry (no hardcoded list here).
            Group(
                *(_button(section) for section in _GRID_SECTIONS[:-1]),
                width=2,
            ),
            Row(
                _button(_GRID_SECTIONS[-1]),
                *(
                    _button(section)
                    for section in SECTION_PERMISSIONS
                    if section in _SUPERUSER_SECTIONS
                ),
                Button(
                    Format("{btn_timezone}"),
                    id="my_tz",
                    on_click=open_self_timezone,
                    when="can_timezone",
                ),
            ),
            state=MainMenu.main,
            parse_mode=ParseMode.HTML,
            getter=main_menu_getter,
        )
    )


async def open_main_menu(manager: DialogManager) -> None:
    """«В меню» target of the wizard nav row (registered into shared_kernel).

    RESET_STACK skips Dialog.on_close: run the reset registry first so item/userbot
    previews, album timers, mailing previews and the userbot login context are dropped
    from ANY window (idempotent: a wizard cleanup may have run already).
    """
    await run_reset_cleanups(manager)
    await manager.start(MainMenu.main, mode=StartMode.RESET_STACK)


register_menu_opener(open_main_menu)


async def _start(message: Message, dialog_manager: DialogManager) -> None:
    """Offer staff onboarding on each /start until a timezone is saved."""
    # RESET_STACK skips Dialog.on_close: the unified reset registry drops wizard
    # drafts and item previews (items registers cleanup_chat_previews) first.
    await run_reset_cleanups(dialog_manager)
    user = await self_timezone_user(dialog_manager)
    if user is not None and getattr(user, "timezone", None) is None:
        await dialog_manager.start(StaffSG.onboarding, mode=StartMode.RESET_STACK)
        return
    await dialog_manager.start(MainMenu.main, mode=StartMode.RESET_STACK)


async def _outside_secret_input(message: Message, **data: Any) -> bool:
    from app.modules.billing.presentation.tg_master.states import BinancePlatformSG
    from app.modules.userbot.presentation.tg_master.states import UserbotPlatformSG, UserbotSG

    # The intent middleware loads the context before filters run; the manager is
    # injected later, and aiogram's raw FSM state is not the dialog state.
    context = data.get(CONTEXT_KEY)
    return context is None or context.state not in (
        BotsSG.add_token,
        BotsSG.replace_token,
        ProxiesSG.add_url,
        MailingsSG.create_media,
        BillingSG.key_input,
        BillingSG.secret_input,
        BinancePlatformSG.key_input,
        BinancePlatformSG.secret_input,
        UserbotSG.code_input,
        UserbotSG.password_input,
        UserbotPlatformSG.hash_input,
    )


def build_menu_router() -> Router:
    from app.modules.billing.presentation.tg_master.adjustments import adjustment_dialog
    from app.modules.billing.presentation.tg_master.buyers import buyers_dialog
    from app.modules.billing.presentation.tg_master.platform import binance_platform_dialog
    from app.modules.billing.presentation.tg_master.platform_ops import binance_ops_dialog

    router = Router(name="master_bot.menu")
    router.message.register(_start, CommandStart(), _outside_secret_input)
    router.include_router(build_main_menu_dialog())
    router.include_router(tenants_dialog())
    router.include_router(staff_dialog())
    router.include_router(roles_dialog())
    router.include_router(overrides_dialog())
    router.include_router(effective_dialog())
    router.include_router(log_channels_dialog())
    router.include_router(settings_dialog())
    router.include_router(logs_dialog())
    router.include_router(bots_dialog())
    router.include_router(proxies_dialog())
    router.include_router(buttons_dialog())
    router.include_router(mailings_dialog())
    router.include_router(catalog_dialog())
    router.include_router(items_dialog())
    router.include_router(billing_dialog())
    router.include_router(buyers_dialog())
    router.include_router(binance_platform_dialog())
    router.include_router(binance_ops_dialog())
    router.include_router(adjustment_dialog())
    router.include_router(userbot_dialog())
    router.include_router(userbot_platform_dialog())
    # task-10 p.3: catalog preview buttons resolve the target name; contest keeps the stub.
    router.callback_query.register(
        preview_catalog_button,
        F.data.startswith(
            ("preview_btn:category:", "preview_btn:subcategory:", "preview_btn:product:")
        ),
    )
    router.callback_query.register(_preview_stub, F.data.startswith("preview_btn:"))
    return router
