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
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage
from aiogram_dialog.widgets.kbd import Start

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
#: States of the «Удалённые» windows of the catalog (task 3, stage B); absent until then.
_DELETED_WINDOW_STATES = (
    "sections_deleted",
    "categories_deleted",
    "subcategories_deleted",
    "products_deleted",
)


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
        TenantsSG.manage,
        TenantsSG.current_values,
    },
    "staff": {
        StaffSG.card,
        StaffSG.tenants,
        StaffSG.roles,
        StaffSG.confirm,
        StaffSG.timezone_presets,
        StaffSG.timezone_results,
    },
    "roles": {
        RolesSG.card,
        RolesSG.rename,
        RolesSG.permissions,
        RolesSG.confirm,
        RolesSG.bulk_assign,
    },
    "overrides": {OverridesSG.list, OverridesSG.item, OverridesSG.delete},
    "effective": {EffectiveSG.list, EffectiveSG.tenant, EffectiveSG.shop},
    "settings": {
        SettingsSG.confirm,
        SettingsSG.edit,
        SettingsSG.retention_confirm,
        SettingsSG.current_values,
    },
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
    "mailings": {
        MailingsSG.menu,
        MailingsSG.send_menu,
        MailingsSG.list,
        MailingsSG.report,
        MailingsSG.confirm_delete,
    },
    "buttons": {MailingButtonsSG.list, MailingButtonsSG.card, MailingButtonsSG.confirm_delete},
    "catalog": {
        # task-01b: промежуточный экран «🛍 Каталог» (CatalogSG.main) удалён.
        # task-01b: окно сортировки «↕️ Порядок» списка позиций (состояние объявляет Этап B).
        *{
            state
            for state in (
                getattr(CatalogSG, "products_sort", None),
                getattr(CatalogSG, "subcategory_media", None),
                getattr(CatalogSG, "placement_subcategories", None),
            )
            if state is not None
        },
        CatalogSG.sections,
        CatalogSG.section_card,
        CatalogSG.categories,
        CatalogSG.category_card,
        CatalogSG.category_move,
        CatalogSG.category_links,
        CatalogSG.subcategories,
        CatalogSG.subcategory_card,
        CatalogSG.products,
        CatalogSG.diagnostics,
        CatalogSG.product_diagnostics,
        CatalogSG.product_card,
        CatalogSG.product_rename,
        CatalogSG.product_description,
        CatalogSG.product_prices,
        CatalogSG.product_price_currency,
        CatalogSG.product_media,
        CatalogSG.placements,
        CatalogSG.placement_card,
        CatalogSG.placement_price_currency,
        CatalogSG.placement_prices,
        CatalogSG.placement_description,
        CatalogSG.placement_sort_order,
        CatalogSG.bulk,
        CatalogSG.bulk_prices_currency,
        CatalogSG.bulk_prices,
        CatalogSG.placement_bulk,
        CatalogSG.placement_bulk_prices_currency,
        CatalogSG.placement_bulk_prices,
        # task 3: the windows of the soft-deleted records (declared by stage B)
        *{
            state
            for state in (getattr(CatalogSG, name, None) for name in _DELETED_WINDOW_STATES)
            if state is not None
        },
    },
    "items": {ItemsSG.list, ItemsSG.sold, ItemsSG.pending, ItemsSG.card, ItemsSG.description},
    "billing": {
        BillingSG.providers,
        BillingSG.menu,
        BillingSG.url_input,
        BillingSG.store_input,
        BillingSG.key_input,
        BillingSG.secret_input,
        BillingSG.fee_input,
        # task-01d: настройка сумм быстрого пополнения внутри «Оплаты»
        # (E2, A9/B8: мёртвые BillingSG.ops / BillingSG.binance удалены — Start-кнопки ведут
        # напрямую в BinanceOpsSG.menu и BinancePlatformSG.menu).
        *((state,) if (state := getattr(BillingSG, "quick_amounts", None)) is not None else ()),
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
        BinanceOpsSG.allowlist_entry,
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

# task-01d: the «👥 Покупатели» dialog (stage B).
from app.modules.billing.presentation.tg_master.buyers import (  # noqa: E402
    BuyersSG,
    buyers_dialog,
)

_C_STATES["buyers"] = {
    state
    for state in (
        getattr(BuyersSG, "list", None),
        getattr(BuyersSG, "search", None),
        # task-02: buyer card, mute form and sanctions history windows.
        getattr(BuyersSG, "card", None),
        getattr(BuyersSG, "mute", None),
        getattr(BuyersSG, "sanctions", None),
    )
    if state is not None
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

_FACTORIES["buyers"] = buyers_dialog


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


def _all_widgets(widget: Any, seen: set[int] | None = None) -> list[Any]:
    seen = seen if seen is not None else set()
    if id(widget) in seen:
        return []
    seen.add(id(widget))
    out = [widget]
    for child in _children(widget):
        out.extend(_all_widgets(child, seen))
    return out


def _all_widget_ids(window: Any) -> set[str]:
    return {
        widget.widget_id
        for widget in _all_widgets(window)
        if isinstance(getattr(widget, "widget_id", None), str)
    }


def test_billing_dialog_exposes_ops_and_binance_windows() -> None:
    """task-01d (E2, A9/B8): «Операции» and «Бинанс» are Start buttons from «💳 Оплата»
    to BinanceOpsSG.menu and BinancePlatformSG.menu (superuser-only); dead proxy windows removed."""
    dialog: Any = billing_dialog()
    menu_ids = _all_widget_ids(dialog.windows[BillingSG.menu])
    assert getattr(BillingSG, "ops", None) is None
    assert getattr(BillingSG, "binance", None) is None
    starts = [
        widget
        for widget in _all_widgets(dialog.windows[BillingSG.menu])
        if isinstance(widget, Start)
    ]
    target_states = {
        getattr(widget, "state", None)
        or getattr(getattr(widget, "start_data", None), "state", None)
        for widget in starts
    }
    assert BinanceOpsSG.menu in target_states
    assert BinancePlatformSG.menu in target_states
    assert {"b_ops", "b_binance"} <= menu_ids


def test_platform_binance_menu_keeps_adjustment_button() -> None:
    dialog: Any = binance_platform_dialog()
    assert "bp_adj" in _all_widget_ids(dialog.windows[BinancePlatformSG.menu])


def test_main_menu_ops_section_is_kept() -> None:
    from app.entrypoints.master_bot import menu as menu_module

    assert "ops" in menu_module._SUPERUSER_SECTIONS
    assert menu_module._SECTION_DIALOGS["ops"] is BinanceOpsSG.menu


def test_buyers_section_is_wired() -> None:
    """task-01d + task-02: «👥 Покупатели» dialog states (list, search, card, mute, sanctions)."""
    assert buyers_dialog is not None and BuyersSG is not None
    dialog: Any = buyers_dialog()
    assert BuyersSG.list in dialog.windows
    assert BuyersSG.search in dialog.windows
    assert BuyersSG.card in dialog.windows
    assert BuyersSG.mute in dialog.windows
    assert BuyersSG.sanctions in dialog.windows


def test_matrix_total_is_159_windows() -> None:
    """156 + 3 окна task-02: BuyersSG.card, BuyersSG.mute, BuyersSG.sanctions."""
    """Count REAL windows carrying wiz_menu across the dialog factories (minus the
    category-a wizard windows), not the declared _C_STATES sizes.

    task-01b: −1 ``CatalogSG.main`` (промежуточный «Каталог» удалён), +1 ``TenantsSG.manage``
    («⚙️ Управление»), +1 ``CatalogSG.products_sort`` («↕️ Порядок»), +1 ``ItemsSG.sold``
    («Проданные», task-01b), +1 ``CatalogSG.products_sort_item`` (карточка элемента
       сортировки, вариант 1, удалена в task-01i → −1), +2
    ``CatalogSG.subcategory_media`` и ``CatalogSG.placement_subcategories`` (task-01g)
    → 147.
    task-01d (E2, A9/B8): +1 окно «Оплаты» (``quick_amounts``; мёртвые ``ops`` и ``binance``
    удалены) + 2 окна «Покупателей» (``BuyersSG.list``, ``BuyersSG.search``) → 150.
    task-01e: +2 окна рассылок (``MailingsSG.menu``, ``MailingsSG.send_menu``)
    + 2 окна текущих значений (``SettingsSG.current_values``, ``TenantsSG.current_values``)
    → 154.
    task-01b п.5: +2 окна диагностики (``CatalogSG.diagnostics``, ``CatalogSG.product_diagnostics``)
    → 156.
    task-02: +3 окна санкций в «Покупателях» (``BuyersSG.card``, ``BuyersSG.mute``,
    ``BuyersSG.sanctions``) → 159."""
    total = 0
    for name, factory in _FACTORIES.items():
        dialog: Any = factory()
        with_menu = {w.state for w in dialog.windows.values() if _has_menu_button(w)}
        total += len(with_menu - _A_STATES.get(name, set()))
    assert total == 159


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
    await _open_shop(env, "📢 Рассылки")
    assert "🏠 В меню" in env.buttons()
    await env.press("В меню")
    assert "Магазины" in env.buttons()
    assert "Часовой пояс" in env.buttons()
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
    await _open_shop(env, "📢 Рассылки")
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
    await _open_shop(env, "📢 Рассылки")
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
    await _open_shop(env, "📢 Рассылки")
    await _reach_preview(env)
    await env.press("В меню")  # per-wizard cleanup AND run_reset_cleanups both fire
    assert bot.delete_message.await_count == 1  # second run sees an empty registry
    assert "Магазины" in env.buttons()


async def test_menu_button_absent_on_first_level_roots() -> None:
    env = Env(SUPER, users=[_user(ACTOR)])
    await env.start()
    assert "🏠 В меню" not in env.buttons()  # MainMenu
    for section in (
        "Магазины",
        "Персонал",
        "Роли",
        "Настройки",
        "Логи",
        "Прокси",
        "Группы",
    ):
        if section not in env.buttons():
            continue
        await env.press(section)
        assert "🏠 В меню" not in env.buttons(), section
        await env.press("Назад")


# --- F20 (task-02): Binance ops / Allowlist / IA menu A --------------------------------------


class _Mgr:
    """Minimal DialogManager stub for handler-level calls."""

    def __init__(self) -> None:
        self.dialog_data: dict[str, Any] = {}
        self.middleware_data: dict[str, Any] = {}
        self.event = None
        self.start_data: dict[str, Any] = {"tenant_id": str(uuid4())}
        self.switched: list[Any] = []
        self.started: list[tuple[Any, dict[str, Any]]] = []

    async def switch_to(self, state: Any) -> None:
        self.switched.append(state)

    async def start(self, state: Any, *, data: dict[str, Any] | None = None, **_kw: Any) -> None:
        self.started.append((state, data or {}))

    async def done(self) -> None:
        self.switched.append("done")


def _ids(widget: Any) -> set[str]:
    ids: set[str] = set()
    widget_id = getattr(widget, "widget_id", None)
    if isinstance(widget_id, str):
        ids.add(widget_id)
    for child in _children(widget):
        ids |= _ids(child)
    return ids


def _walk(widget: Any) -> list[Any]:
    """The widget and all its descendants (windows -> columns / rows -> buttons)."""
    out = [widget]
    for child in _children(widget):
        out.extend(_walk(child))
    return out


def _arg(mock: AsyncMock, index: int = 1) -> Any:
    call = mock.await_args
    assert call is not None
    return call.args[index]


_TRON = "T" + "a" * 33
_STELLAR = "G" + "A" * 55


def _address(coin: str = "USDT", network: str = "TRX", address: str = _TRON) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(), coin=coin, network=network, address=address, address_tag=None, label="L"
    )


def _ops_harness(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[Any],
    add_error: Exception | None = None,
    mock_helpers: bool = True,
) -> tuple[Any, Any, SimpleNamespace, AsyncMock, AsyncMock]:
    from app.modules.billing.presentation.tg_master import platform_ops as ops

    service = SimpleNamespace(
        list_allowlist=AsyncMock(return_value=rows),
        add_allowlist=AsyncMock(side_effect=add_error),
        get_allowlist_entry=AsyncMock(return_value=rows[0] if rows else None),
        delete_allowlist=AsyncMock(return_value=True),
    )

    async def _resolve(manager: Any, kind: Any) -> Any:
        return service

    alert, toast = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ops, "_allowed", lambda m: True)
    monkeypatch.setattr(ops, "actor_id", lambda m: 7)
    monkeypatch.setattr(ops, "resolve", _resolve)
    if mock_helpers:  # False: the real helpers write NOTICE_KEY (TP-2 checks the notice)
        monkeypatch.setattr(ops, "notice_and_alert", alert)
    return ops, cast(Any, _Mgr()), service, alert, toast


@pytest.mark.parametrize(
    ("coin", "network", "expected"),
    [
        ("USDT", "TRC20", ("USDT", "TRX")),
        ("xlm", "Stellar", ("XLM", "XLM")),
        ("TRX", "TRX", ("TRX", "TRX")),
    ],
)
def test_f20_allowlist_aliases_normalize(
    coin: str, network: str, expected: tuple[str, str]
) -> None:
    from app.modules.billing.binance_ops import normalize_allowlist

    assert normalize_allowlist(coin, network) == expected


def test_f20_allowlist_wrong_pair_is_refused() -> None:
    from app.modules.billing.binance_ops import normalize_allowlist
    from app.shared_kernel.domain.exceptions import ValidationError

    with pytest.raises(ValidationError) as wrong_network:
        normalize_allowlist("XLM", "TRX")
    assert wrong_network.value.code == "network_mismatch"
    with pytest.raises(ValidationError) as unknown_coin:
        normalize_allowlist("DOGE", "DOGE")
    assert unknown_coin.value.code == "unsupported_coin"


def test_f20_tron_address_cannot_be_stored_as_xlm() -> None:
    from app.modules.billing.binance_ops import validate_address
    from app.shared_kernel.domain.exceptions import ValidationError

    assert validate_address("TRX", f" {_TRON} ") == _TRON  # stripped, case preserved
    assert validate_address("XLM", _STELLAR) == _STELLAR
    with pytest.raises(ValidationError) as tron_as_xlm:
        validate_address("XLM", _TRON)
    assert tron_as_xlm.value.code == "address_format"
    with pytest.raises(ValidationError) as stellar_as_tron:
        validate_address("TRX", _STELLAR)
    assert stellar_as_tron.value.code == "address_format"
    with pytest.raises(ValidationError) as stellar_seed:
        validate_address("XLM", "S" + "A" * 55)  # a secret seed is never a deposit address
    assert stellar_seed.value.code == "address_format"  # review TP-3


async def test_f20_service_validates_before_the_registry() -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.modules.billing.binance_ops import BinanceOpsService
    from app.shared_kernel.domain.exceptions import ValidationError

    service = BinanceOpsService(cast(AsyncSession, SimpleNamespace()))
    with pytest.raises(ValidationError) as refused:
        await service.add_allowlist(
            coin="XLM", network="XLM", address=_TRON, address_tag=None, label="L", actor=1
        )
    assert refused.value.code == "address_format"


async def test_f20_allowlist_refusal_is_alerted_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.shared_kernel.domain.exceptions import DomainError

    ops, manager, service, alert, toast = _ops_harness(
        monkeypatch, rows=[], add_error=DomainError("dup", code="duplicate_address")
    )
    await ops.on_allowlist_add(None, None, manager, f"USDT TRX {_TRON} Main")
    assert _arg(alert) == "Адрес уже в allowlist."
    assert manager.switched == [BinanceOpsSG.allowlist]  # stays in the allowlist context
    toast.assert_not_awaited()


async def test_f20_allowlist_short_input_is_alerted(monkeypatch: pytest.MonkeyPatch) -> None:
    ops, manager, _service, alert, _toast = _ops_harness(monkeypatch, rows=[])
    await ops.on_allowlist_add(None, None, manager, "USDT TRX")
    assert _arg(alert) == "Формат: COIN NETWORK ADDRESS LABEL [TAG]"
    assert manager.switched == [BinanceOpsSG.allowlist]


async def test_f20_allowlist_add_success_notices_in_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TP-2: a text input has no callback to toast - the success is a notice (``NOTICE_KEY``)
    that the list window shows once."""
    from app.shared_kernel.presentation.tg_master.common import NOTICE_KEY

    ops, manager, service, _alert, _toast = _ops_harness(monkeypatch, rows=[], mock_helpers=False)
    await ops.on_allowlist_add(None, None, manager, f"USDT TRC20 {_TRON} Main")
    service.add_allowlist.assert_awaited_once()
    assert manager.dialog_data[NOTICE_KEY] == "Адрес добавлен в allowlist."
    assert manager.switched == [BinanceOpsSG.allowlist]
    data = await ops.allowlist_getter(manager)
    assert data["text"].startswith("Адрес добавлен в allowlist.")
    assert NOTICE_KEY not in manager.dialog_data


async def test_f20_allowlist_list_is_not_duplicated_in_the_heading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _address()
    ops, manager, _service, _alert, _toast = _ops_harness(monkeypatch, rows=[row])
    data = await ops.allowlist_getter(manager)
    assert [i["id"] for i in data["items"]] == [str(row.id)] and _TRON in data["items"][0]["line"]
    assert _TRON not in data["text"]


async def test_f20_address_click_opens_card_and_delete_is_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _address()
    ops, manager, service, alert, toast = _ops_harness(monkeypatch, rows=[row])
    await ops.on_allowlist_open(None, None, manager, str(row.id))
    assert manager.dialog_data["bo_al_id"] == str(row.id)
    assert manager.switched == [BinanceOpsSG.allowlist_entry]
    service.delete_allowlist.assert_not_awaited()  # a click never deletes
    card = await ops.allowlist_entry_getter(manager)
    assert _TRON in card["text"] and card["can_edit"] is True
    await ops.on_allowlist_entry_delete(None, None, manager)
    service.delete_allowlist.assert_awaited_once_with(row.id, actor=7)
    assert _arg(alert) == "Адрес удалён из allowlist."  # notice_and_alert -> alert
    assert manager.switched[-1] == BinanceOpsSG.allowlist


async def test_f20_withdraw_offers_only_coins_with_allowlist_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _address("XLM", "XLM", _STELLAR),
        _address("USDT", "TRX"),
        _address("DOGE", "DOGE"),  # not a supported pair
        _address("USDT", "ETH"),  # not the fixed network of the coin
    ]
    ops, manager, _service, _alert, _toast = _ops_harness(monkeypatch, rows=rows)
    data = await ops.withdraw_coin_getter(manager)
    assert [i["id"] for i in data["items"]] == ["USDT", "XLM"]
    assert [i["line"] for i in data["items"]] == ["USDT TRX", "XLM"]  # full names
    assert ops.coin_label("XLM", "XLM") == "XLM" and ops.coin_label("USDT", "TRX") == "USDT TRX"


async def test_f20_withdraw_without_allowlist_addresses_hints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops, manager, _service, _alert, _toast = _ops_harness(monkeypatch, rows=[])
    data = await ops.withdraw_coin_getter(manager)
    assert data["items"] == [] and "Нет адресов в allowlist" in data["text"]


@pytest.mark.parametrize("value", ["abc", "0", "-5"])
async def test_f20_withdraw_bad_amount_stays_in_context(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    ops, manager, _service, alert, _toast = _ops_harness(monkeypatch, rows=[])
    await ops.on_withdraw_amount(None, None, manager, value)
    assert _arg(alert) == "Некорректная сумма."
    assert manager.switched == [BinanceOpsSG.withdraw_amount]  # not the menu
    assert await ops.amount_getter(manager) == {"text": "Введите сумму сообщением:"}


async def test_f20_withdraw_forged_coin_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.shared_kernel.presentation.tg_master.common import denied_text

    ops, manager, _service, alert, _toast = _ops_harness(monkeypatch, rows=[])
    await ops.on_withdraw_coin(None, None, manager, "DOGE")
    assert _arg(alert) == denied_text()
    assert manager.switched == [] and "bo_coin" not in manager.dialog_data


async def test_f20_platform_rate_and_toggle_refusals_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.billing.presentation.tg_master import platform as plat
    from app.modules.billing.presentation.tg_master.states import BinancePlatformSG

    service = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(is_enabled=False, api_key="", api_secret="")),
        set_fiat_rate=AsyncMock(),
        upsert=AsyncMock(),
    )

    async def _resolve(manager: Any, kind: Any) -> Any:
        return service

    alert, notice = AsyncMock(), AsyncMock()
    monkeypatch.setattr(plat, "_allowed", lambda m: True)
    monkeypatch.setattr(plat, "actor_id", lambda m: 7)
    monkeypatch.setattr(plat, "resolve", _resolve)
    monkeypatch.setattr(plat, "answer_alert", alert)
    monkeypatch.setattr(plat, "notice_and_alert", notice)
    manager = cast(Any, _Mgr())
    await plat._on_rate(cast(Any, None), manager, "RUB", "abc")
    assert _arg(alert) == "Некорректный курс: нужно конечное число больше нуля."
    assert manager.dialog_data["binance_error"] and manager.switched == [BinancePlatformSG.menu]
    await plat.on_toggle(None, None, manager)
    assert alert.await_count == 2 and "Binance не настроен" in _arg(alert)
    service.upsert.assert_not_awaited()
    notice.assert_not_awaited()  # a refusal keeps its copy in the status line, no stale notice
    await plat._on_rate(cast(Any, None), manager, "RUB", "90")
    service.set_fiat_rate.assert_awaited_once()
    notice.assert_awaited_once_with(manager, "Курс сохранён.", alert=False)  # review TP-2
    service.get.return_value = SimpleNamespace(is_enabled=True, api_key="k", api_secret="s")
    await plat.on_toggle(None, None, manager)
    service.upsert.assert_awaited_once()
    assert notice.await_count == 2 and _arg(notice) == "Готово."


async def test_f20_platform_success_notice_is_shown_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """TP-2/TP-6: the success of a text input is a notice (``NOTICE_KEY``) that ``menu_getter``
    shows once; nothing stale leaks into a later render of the dialog."""
    from app.modules.billing.presentation.tg_master import platform as plat
    from app.shared_kernel.presentation.tg_master.common import NOTICE_KEY

    service = SimpleNamespace(
        get=AsyncMock(
            return_value=SimpleNamespace(
                is_enabled=True, api_key="k", api_secret="s", fiat_rates={}
            )
        ),
        set_fiat_rate=AsyncMock(),
    )

    async def _resolve(manager: Any, kind: Any) -> Any:
        return service

    monkeypatch.setattr(plat, "_allowed", lambda m: True)
    monkeypatch.setattr(plat, "actor_id", lambda m: 7)
    monkeypatch.setattr(plat, "resolve", _resolve)
    manager = cast(Any, _Mgr())  # a text event: answer_alert has nothing to answer
    await plat._on_rate(cast(Any, None), manager, "RUB", "90")
    assert manager.dialog_data[NOTICE_KEY] == "Курс сохранён."
    data = await plat.menu_getter(manager)
    assert data["text"].startswith("Курс сохранён.") and NOTICE_KEY not in manager.dialog_data
    assert "Курс сохранён." not in (await plat.menu_getter(manager))["text"]


def test_f20_ops_is_a_top_level_superuser_section() -> None:
    from app.entrypoints.master_bot import menu
    from app.modules.iam.snapshot import PermissionSnapshot
    from tests.unit._master_bot_env import VIEWER

    assert menu._SECTION_DIALOGS["ops"] == BinanceOpsSG.menu
    assert menu.visible_sections(SUPER)["ops"] is True
    assert menu.visible_sections(VIEWER)["ops"] is False
    assert menu.visible_sections(PermissionSnapshot(user_id=uuid4()))["ops"] is False
    assert "ops" not in menu.MENU_PERMISSIONS  # a superuser-only section has no slug


async def test_f20_owner_opens_ops_from_the_main_menu() -> None:
    env = Env(SUPER)  # no users -> /start opens the main menu (no timezone onboarding)
    await env.start()
    assert "Операции" in env.buttons()
    await env.press("Операции")
    assert "Binance операции" in env.text()
    assert "Allowlist" in env.buttons()


async def test_f20_non_superuser_has_no_ops_button() -> None:
    from tests.unit._master_bot_env import VIEWER

    env = Env(VIEWER)
    await env.start()
    assert "Операции" not in env.buttons()


def test_f20_platform_dialog_holds_configurations_only() -> None:
    dialog: Any = binance_platform_dialog()
    ids = set().union(*(_ids(w) for w in dialog.windows.values()))
    assert "bp_ops" not in ids  # «Операции» moved to the main menu
    assert {"bp_key", "bp_secret", "bp_rub", "bp_eur", "bp_toggle", "bp_adj"} <= ids


def test_f20_platform_telegram_keys_live_in_settings() -> None:
    from app.modules.userbot.presentation.tg_master.userbot import userbot_dialog

    settings: Any = settings_dialog()
    main = next(w for w in settings.windows.values() if w.state == SettingsSG.main)
    ids = _ids(main)
    assert "userbot_platform" in ids and "binance_platform" in ids
    ub: Any = userbot_dialog()
    root = next(w for w in ub.windows.values() if w.state == UserbotSG.tenants)
    assert "ub_platform" not in _ids(root)


async def test_f20_payment_systems_button_opens_the_provider_choice() -> None:
    from app.shared_kernel.presentation.tg_master.tenant_card import tenant_card_action

    action = tenant_card_action("t_btcpay")  # the id stays as an alias (stable callback_data)
    assert action is not None and action.label() == "💳 Оплата"
    manager = cast(Any, _Mgr())
    tenant_id = uuid4()
    await action.open(manager, tenant_id)
    assert manager.started == [(BillingSG.providers, {"tenant_id": str(tenant_id)})]
    dialog: Any = billing_dialog()
    providers = next(w for w in dialog.windows.values() if w.state == BillingSG.providers)
    assert {"b_pick_btcpay", "b_pick_cryptobot", "b_pick_binance", "b_prov_back"} <= _ids(providers)
    params = next(w for w in dialog.windows.values() if w.state == BillingSG.menu)
    back = next(w for w in _walk(params) if getattr(w, "widget_id", None) == "b_back")
    assert back.state == BillingSG.providers  # «Назад» -> the provider list


async def test_f20_provider_pick_opens_its_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.billing.presentation.tg_master import settings as billing

    service = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(is_enabled=True)))

    async def _resolve(manager: Any, kind: Any) -> Any:
        return service

    monkeypatch.setattr(billing, "_allowed", lambda m, tenant_id: True)
    monkeypatch.setattr(billing, "resolve", _resolve)
    manager = cast(Any, _Mgr())
    manager.dialog_data["billing_provider"] = "btcpay"
    data = await billing.providers_getter(manager)
    assert data["can_edit"] is True and "BTCPay: включён" in data["text"]
    # stage B (buttons-emoji): the agreed provider anchors.
    assert data["prov_binance"] == "🟡 Binance" and data["prov_cryptobot"] == "💠 CryptoBot"
    await billing._pick_provider("binance")(None, None, manager)
    assert manager.dialog_data["billing_provider"] == "binance"
    assert manager.switched == [BillingSG.menu]


@pytest.mark.parametrize("handler", ["open", "delete"])
async def test_f20_forged_non_uuid_entry_id_is_refused_in_place(
    monkeypatch: pytest.MonkeyPatch, handler: str
) -> None:
    """TP-1: ``Select`` does not check the item against the list - a forged ``bo_al_pick`` /
    ``bo_al_del`` with a non-UUID id is refused in place, never a ValueError in the handler."""
    ops, manager, service, alert, _toast = _ops_harness(monkeypatch, rows=[_address()])
    if handler == "open":
        await ops.on_allowlist_open(None, None, manager, "not-a-uuid")
    else:
        manager.dialog_data["bo_al_id"] = "not-a-uuid"
        await ops.on_allowlist_entry_delete(None, None, manager)
    assert _arg(alert) == "Контекст операции потерян. Выберите адрес заново."
    assert manager.switched == [BinanceOpsSG.allowlist]
    assert "bo_al_id" not in manager.dialog_data  # review TP-B: a forged id never lingers
    service.get_allowlist_entry.assert_not_awaited()
    service.delete_allowlist.assert_not_awaited()


async def test_f20_address_card_refuses_non_superuser(monkeypatch: pytest.MonkeyPatch) -> None:
    """TP-3: the new card window is gated server-side like every other one."""
    ops, manager, service, _alert, _toast = _ops_harness(monkeypatch, rows=[_address()])
    monkeypatch.setattr(ops, "_allowed", lambda m: False)
    manager.dialog_data["bo_al_id"] = "any"
    data = await ops.allowlist_entry_getter(manager)
    assert data == {"text": "Недостаточно прав для этого действия.", "can_edit": False}
    service.get_allowlist_entry.assert_not_awaited()
    await ops.on_allowlist_entry_delete(None, None, manager)
    service.delete_allowlist.assert_not_awaited()
    assert manager.switched == []


async def test_f20_withdraw_coin_refusal_is_shown_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """TP-A: ``withdraw_coin_getter`` composes the pending notice (a forged ``bo_wc`` refusal is
    seen in the window) and consumes it, so nothing stale leaks into the next window."""
    from app.shared_kernel.presentation.tg_master.common import NOTICE_KEY, denied_text

    ops, manager, _service, _alert, _toast = _ops_harness(monkeypatch, rows=[], mock_helpers=False)
    await ops.on_withdraw_coin(None, None, manager, "DOGE")
    assert manager.dialog_data[NOTICE_KEY] == denied_text() and manager.switched == []
    data = await ops.withdraw_coin_getter(manager)
    assert data["text"].startswith(denied_text()) and data["items"] == []
    assert NOTICE_KEY not in manager.dialog_data
    assert (await ops.amount_getter(manager))["text"] == "Введите сумму сообщением:"


async def test_f20_platform_stale_error_is_not_reshown(monkeypatch: pytest.MonkeyPatch) -> None:
    """TP-C: the early ``row is None`` return of ``menu_getter`` drops ``binance_error`` - a
    refused «Включить» is not shown again after the API key is saved."""
    from app.modules.billing.presentation.tg_master import platform as plat

    service = SimpleNamespace(
        get=AsyncMock(return_value=None), set_fiat_rate=AsyncMock(), upsert=AsyncMock()
    )

    async def _resolve(manager: Any, kind: Any) -> Any:
        return service

    monkeypatch.setattr(plat, "_allowed", lambda m: True)
    monkeypatch.setattr(plat, "resolve", _resolve)
    manager = cast(Any, _Mgr())
    await plat.on_toggle(None, None, manager)
    assert manager.dialog_data["binance_error"]  # refused: no row, no keys
    data = await plat.menu_getter(manager)
    assert "не настроен" in data["text"] and "binance_error" not in manager.dialog_data
    service.get.return_value = SimpleNamespace(
        is_enabled=False, api_key="k", api_secret="s", fiat_rates={}
    )
    data = await plat.menu_getter(manager)
    assert "Binance не настроен" not in data["text"]
