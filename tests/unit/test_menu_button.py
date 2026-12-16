"""Menu-button wave (milestone III): «В меню» on every nested master-bot window.

Structural matrix test: every category-c window of discovery.md carries the ``wiz_menu``
button; category-b roots and the forced staff onboarding do NOT. Behavioural tests drive
deep stacks through the shared Env harness (CheckedMessageManager enforces the 64-byte
callback limit) and assert RESET_STACK + reset-registry cleanup, including the idempotency
cases required by the user: a preview already deleted by hand (TelegramBadRequest) and a
double cleanup call (window -> open_main_menu).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage

from app.entrypoints.master_bot.menu import MainMenu, build_main_menu_dialog
from app.modules.billing.presentation.tg_master import billing_dialog
from app.modules.billing.presentation.tg_master.adjustments import adjustment_dialog
from app.modules.billing.presentation.tg_master.platform import binance_platform_dialog
from app.modules.billing.presentation.tg_master.platform_ops import binance_ops_dialog
from app.modules.billing.presentation.tg_master.states import (
    AdjustmentSG,
    BillingSG,
    BinanceOpsSG,
    BinancePlatformSG,
)
from app.modules.bot_manager.presentation.tg_master import bots_dialog
from app.modules.bot_manager.presentation.tg_master.proxies import proxies_dialog
from app.modules.bot_manager.presentation.tg_master.states import BotsSG, ProxiesSG
from app.modules.catalog.presentation.tg_master import catalog_dialog, items_dialog
from app.modules.catalog.presentation.tg_master.states import CatalogSG, ItemsSG
from app.modules.iam.presentation.tg_master import (
    RolesSG,
    StaffSG,
    TenantsSG,
    effective_dialog,
    overrides_dialog,
    roles_dialog,
    staff_dialog,
    tenants_dialog,
)
from app.modules.iam.presentation.tg_master.states import EffectiveSG, OverridesSG
from app.modules.logging.presentation.tg_master import LogsSG, logs_dialog
from app.modules.mailings.presentation.tg_master import (
    MailingsSG,
    buttons_dialog,
    mailings_dialog,
)
from app.modules.mailings.presentation.tg_master import mailings as ui
from app.modules.mailings.presentation.tg_master.states import MailingButtonsSG
from app.modules.system.presentation.tg_master import SettingsSG, settings_dialog
from app.modules.userbot.presentation.tg_master import (
    UserbotSG,
    userbot_dialog,
    userbot_platform_dialog,
)
from app.modules.userbot.presentation.tg_master.states import UserbotPlatformSG
from tests.unit._master_bot_env import ACTOR, SUPER, Env, _tenant, _user
from tests.unit.test_dialog_mailings import (
    _bot_row,
    _button,
    _reach_preview,
    _snapshot,
)
from tests.unit.test_dialog_mailings import _open as _open_shop
from tests.unit.test_dialog_mailings import (
    _service as _mail_service,
)

pytestmark = pytest.mark.req("R-II.4")

#: category c of discovery.md §3 minus staff.onboarding/onboarding_results (package 1-7).
_C_STATES: dict[str, set[Any]] = {
    "tenants": {
        TenantsSG.deleted,
        TenantsSG.card,
        TenantsSG.rename,
        TenantsSG.settings,
        TenantsSG.language,
        TenantsSG.currency,
        TenantsSG.timezone_presets,
        TenantsSG.timezone_search,
        TenantsSG.timezone_results,
        TenantsSG.chat_input,
        TenantsSG.confirm,
    },
    "staff": {
        StaffSG.card,
        StaffSG.tenants,
        StaffSG.roles,
        StaffSG.confirm,
        StaffSG.timezone_presets,
        StaffSG.timezone_results,
    },
    "roles": {RolesSG.card, RolesSG.rename, RolesSG.permissions, RolesSG.confirm},
    "overrides": {OverridesSG.list, OverridesSG.item, OverridesSG.delete},
    "effective": {EffectiveSG.list, EffectiveSG.tenant, EffectiveSG.shop},
    "settings": {SettingsSG.confirm, SettingsSG.edit, SettingsSG.retention_confirm},
    "logs": {LogsSG.filters, LogsSG.category, LogsSG.choices, LogsSG.input},
    "bots": {BotsSG.list, BotsSG.card, BotsSG.confirm, BotsSG.replace_token},
    "proxies": {
        ProxiesSG.list,
        ProxiesSG.card,
        ProxiesSG.add_purpose,
        ProxiesSG.edit_purpose,
        ProxiesSG.edit_capacity,
        ProxiesSG.confirm,
    },
    "mailings": {MailingsSG.list, MailingsSG.report, MailingsSG.confirm_delete},
    "buttons": {MailingButtonsSG.list, MailingButtonsSG.card, MailingButtonsSG.confirm_delete},
    "catalog": {
        CatalogSG.main,
        CatalogSG.sections,
        CatalogSG.section_card,
        CatalogSG.categories,
        CatalogSG.category_card,
        CatalogSG.category_move,
        CatalogSG.category_links,
        CatalogSG.subcategories,
        CatalogSG.subcategory_card,
        CatalogSG.products,
        CatalogSG.product_card,
        CatalogSG.product_rename,
        CatalogSG.product_description,
        CatalogSG.product_prices,
        CatalogSG.product_media,
        CatalogSG.placements,
        CatalogSG.placement_card,
        CatalogSG.placement_prices,
        CatalogSG.placement_description,
        CatalogSG.placement_sort_order,
        CatalogSG.bulk,
        CatalogSG.bulk_prices,
        CatalogSG.placement_bulk,
        CatalogSG.placement_bulk_prices,
    },
    "items": {ItemsSG.list, ItemsSG.pending, ItemsSG.card, ItemsSG.description},
    "billing": {
        BillingSG.menu,
        BillingSG.url_input,
        BillingSG.store_input,
        BillingSG.key_input,
        BillingSG.secret_input,
        BillingSG.fee_input,
    },
    "binance_platform": {
        BinancePlatformSG.menu,
        BinancePlatformSG.key_input,
        BinancePlatformSG.secret_input,
        BinancePlatformSG.rub_input,
        BinancePlatformSG.eur_input,
    },
    "binance_ops": {
        BinanceOpsSG.menu,
        BinanceOpsSG.allowlist,
        BinanceOpsSG.allowlist_input,
        BinanceOpsSG.withdraw_coin,
        BinanceOpsSG.withdraw_address,
        BinanceOpsSG.withdraw_amount,
        BinanceOpsSG.withdraw_confirm,
        BinanceOpsSG.redeem_list,
        BinanceOpsSG.redeem_confirm,
        BinanceOpsSG.redeem_all_confirm,
        BinanceOpsSG.convert_coin,
        BinanceOpsSG.convert_amount,
        BinanceOpsSG.convert_confirm,
        BinanceOpsSG.balances,
        BinanceOpsSG.result,
    },
    "adjustment": {
        AdjustmentSG.tenants,
        AdjustmentSG.customer_input,
        AdjustmentSG.direction,
        AdjustmentSG.amount_input,
        AdjustmentSG.reason_input,
        AdjustmentSG.payment_input,
        AdjustmentSG.confirm,
        AdjustmentSG.result,
    },
    "userbot": {
        UserbotSG.sessions,
        UserbotSG.session_card,
        UserbotSG.phone_input,
        UserbotSG.code_input,
        UserbotSG.password_input,
        UserbotSG.mailings,
        UserbotSG.mailing_card,
        UserbotSG.edit_text,
        UserbotSG.edit_chats,
        UserbotSG.edit_schedule,
        UserbotSG.create_chats,
        UserbotSG.create_text,
        UserbotSG.create_media,
        UserbotSG.create_schedule,
        UserbotSG.preview,
        UserbotSG.confirm_delete_session,
        UserbotSG.confirm_delete_mailing,
    },
    "userbot_platform": {
        UserbotPlatformSG.menu,
        UserbotPlatformSG.id_input,
        UserbotPlatformSG.hash_input,
    },
}

#: category b (MainMenu + 7 roots with Cancel->MainMenu) + excluded forced onboarding.
_B_STATES: set[Any] = {
    MainMenu.main,
    TenantsSG.list,
    StaffSG.list,
    RolesSG.list,
    SettingsSG.main,
    LogsSG.list,
    ProxiesSG.types,
    UserbotSG.tenants,
    StaffSG.onboarding,
    StaffSG.onboarding_results,
}

#: category a (wizard windows of pattern II, discovery §1) — also carry wiz_menu.
_A_STATES: dict[str, set[Any]] = {
    "tenants": {TenantsSG.create_name, TenantsSG.create_slug},
    "staff": {StaffSG.add},
    "roles": {RolesSG.create_name, RolesSG.create_slug},
    "overrides": {
        OverridesSG.module,
        OverridesSG.permission,
        OverridesSG.effect,
        OverridesSG.scope,
        OverridesSG.expires,
        OverridesSG.reason,
        OverridesSG.confirm,
    },
    "bots": {BotsSG.add_instruction, BotsSG.add_token},
    "proxies": {ProxiesSG.add_label, ProxiesSG.add_capacity, ProxiesSG.add_url},
    "catalog": {
        CatalogSG.section_form,
        CatalogSG.category_form,
        CatalogSG.subcategory_form,
        CatalogSG.product_name,
        CatalogSG.product_create_prices,
        CatalogSG.placement_pick,
        CatalogSG.placement_copy,
    },
    "items": {ItemsSG.upload},
    "mailings": {
        MailingsSG.create_text,
        MailingsSG.create_media,
        MailingsSG.create_buttons,
        MailingsSG.create_bot,
        MailingsSG.preview,
    },
    "buttons": {
        MailingButtonsSG.create_label,
        MailingButtonsSG.create_type,
        MailingButtonsSG.create_target,
    },
}

_FACTORIES = {
    "tenants": tenants_dialog,
    "staff": staff_dialog,
    "roles": roles_dialog,
    "overrides": overrides_dialog,
    "effective": effective_dialog,
    "settings": settings_dialog,
    "logs": logs_dialog,
    "bots": bots_dialog,
    "proxies": proxies_dialog,
    "mailings": mailings_dialog,
    "buttons": buttons_dialog,
    "catalog": catalog_dialog,
    "items": items_dialog,
    "billing": billing_dialog,
    "binance_platform": binance_platform_dialog,
    "binance_ops": binance_ops_dialog,
    "adjustment": adjustment_dialog,
    "userbot": userbot_dialog,
    "userbot_platform": userbot_platform_dialog,
}


def _children(widget: Any) -> list[Any]:
    out: list[Any] = []
    for attr in ("keyboard", "widgets", "buttons", "rows", "columns"):
        value = getattr(widget, attr, None)
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            out.extend(value)
        elif hasattr(value, "__dict__") and not isinstance(value, (str, int, bool)):
            out.append(value)
    return out


def _has_menu_button(widget: Any) -> bool:
    if getattr(widget, "widget_id", None) == "wiz_menu":
        return True
    return any(_has_menu_button(child) for child in _children(widget))


@pytest.mark.parametrize("name", sorted(_FACTORIES))
def test_menu_button_matrix_c_windows_have_button_b_windows_do_not(name: str) -> None:
    dialog: Any = _FACTORIES[name]()
    with_menu = {w.state for w in dialog.windows.values() if _has_menu_button(w)}
    expected = _C_STATES[name] | _A_STATES.get(name, set())
    assert with_menu == expected, f"extra: {with_menu - expected}, missing: {expected - with_menu}"
    assert not (with_menu & _B_STATES), f"forbidden «В меню»: {with_menu & _B_STATES}"


def test_main_menu_has_no_menu_button() -> None:
    dialog: Any = build_main_menu_dialog()
    assert not any(_has_menu_button(w) for w in dialog.windows.values())


def test_matrix_total_is_132_windows() -> None:
    """Count REAL windows carrying wiz_menu across the dialog factories (minus the
    category-a wizard windows), not the declared _C_STATES sizes."""
    total = 0
    for name, factory in _FACTORIES.items():
        dialog: Any = factory()
        with_menu = {w.state for w in dialog.windows.values() if _has_menu_button(w)}
        total += len(with_menu - _A_STATES.get(name, set()))
    assert total == 132


# --- behavioural: deep stacks -> MainMenu + empty dialog_data -------------------------------


def _contexts(env: Env) -> list[dict[str, Any]]:
    from aiogram.fsm.storage.memory import MemoryStorage

    storage = env.client.dp.fsm.storage
    assert isinstance(storage, MemoryStorage)
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if "dialog_data" in node and "state" in node:
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    for record in storage.storage.values():
        walk(record.data)
    return found


async def test_menu_button_from_mailings_list_resets_stack() -> None:
    tenant = _tenant("Shop", "shop")
    service = _mail_service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open_shop(env, "📨 Рассылки")
    assert "В меню" in env.buttons()
    await env.press("В меню")
    assert "Магазины" in env.buttons()
    assert "Мой часовой пояс" in env.buttons()
    assert all(not c["dialog_data"] for c in _contexts(env))


async def test_menu_button_from_mailings_preview_cleans_and_resets() -> None:
    """Mirror of test_wizard_nav_mailings_menu_from_preview: registry cleanup on «В меню»."""
    tenant = _tenant("Shop", "shop")
    service = _mail_service(
        tenant.id, buttons=[_button(), _button("Каталог", "category", "42")], bots=[_bot_row()]
    )
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9001)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open_shop(env, "📨 Рассылки")
    await _reach_preview(env)
    await env.press("В меню")
    bot.delete_message.assert_awaited_with(ACTOR, 9001)
    assert not ui._PREVIEW_IDS.get(ACTOR)
    assert "Магазины" in env.buttons()
    assert all(not c["dialog_data"] for c in _contexts(env))


async def test_menu_button_preview_already_deleted_is_idempotent() -> None:
    """User requirement: the preview was deleted by hand / expired (TelegramBadRequest) —
    «В меню» still returns to MainMenu without an exception; a second reset is a no-op."""
    tenant = _tenant("Shop", "shop")
    service = _mail_service(
        tenant.id, buttons=[_button(), _button("Каталог", "category", "42")], bots=[_bot_row()]
    )
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9002)
    bot.delete_message.side_effect = TelegramBadRequest(
        method=DeleteMessage(chat_id=ACTOR, message_id=9002),
        message="Bad Request: message to delete not found",
    )
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open_shop(env, "📨 Рассылки")
    await _reach_preview(env)
    await env.press("В меню")  # must not raise
    assert "Магазины" in env.buttons()
    assert all(not c["dialog_data"] for c in _contexts(env))
    # F7: permanent BadRequest dropped the id — the registry is empty, no eternal retry.
    assert not ui._PREVIEW_IDS.get(ACTOR)
    deletes = bot.delete_message.await_count
    await env.send("/start")  # double cleanup: the dropped id is NOT deleted again
    assert "Магазины" in env.buttons()
    assert bot.delete_message.await_count == deletes


async def test_menu_button_double_cleanup_window_then_open_main_menu() -> None:
    """Wizard window cleanup + the open_main_menu registry run twice — idempotent."""
    tenant = _tenant("Shop", "shop")
    service = _mail_service(
        tenant.id, buttons=[_button(), _button("Каталог", "category", "42")], bots=[_bot_row()]
    )
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9003)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open_shop(env, "📨 Рассылки")
    await _reach_preview(env)
    await env.press("В меню")  # per-wizard cleanup AND run_reset_cleanups both fire
    assert bot.delete_message.await_count == 1  # second run sees an empty registry
    assert "Магазины" in env.buttons()


async def test_menu_button_absent_on_first_level_roots() -> None:
    env = Env(SUPER, users=[_user(ACTOR)])
    await env.start()
    assert "В меню" not in env.buttons()  # MainMenu
    for section in (
        "Магазины",
        "Персонал",
        "Роли",
        "Настройки",
        "Логи",
        "Прокси",
        "Внешние группы",
    ):
        if section not in env.buttons():
            continue
        await env.press(section)
        assert "В меню" not in env.buttons(), section
        await env.press("Назад" if "Назад" in env.buttons() else "Закрыть")
