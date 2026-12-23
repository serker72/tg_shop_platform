"""Static buttons of the Master Bot carry an emoji anchor (stage A of the buttons-emoji task).

The windows are opened through the real routes of the shared Env. Three invariants of stage B:

* compact grid — static rows of the candidate windows hold >= 2 buttons (the last static row may
  stay alone when the count is odd; Select rows, ``when``-hidden buttons and the navigation row
  are not part of the grid);
* emoji anchor — every static button of the listed windows starts with a non-letter symbol;
* agreed anchors — exact labels of the system settings and the product card.

Skipped (no UI fixture): BillingSG.providers / BillingSG.menu need ``PaymentSettingsService`` in
the Env container, ItemsSG.card and UserbotSG.mailing_card need unit / mailing fixtures.
"""

from __future__ import annotations

import inspect
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram_dialog.widgets.text import Format

from app.modules.catalog.presentation.tg_master.catalog import catalog_dialog
from app.modules.catalog.presentation.tg_master.states import CatalogSG
from app.modules.logging.query import ActivityQueryRepository, Page
from app.modules.userbot.presentation.tg_master import platform as ub_platform
from app.modules.userbot.service import UserbotService
from tests.unit._master_bot_env import SUPER, Env, _tenant, _user, make_role, strip_button_emoji
from tests.unit.test_dialog_compact_grid import _catalog_env, _markup_rows
from tests.unit.test_dialogs_log_channels import CLIENTS, _channel
from tests.unit.test_dialogs_log_channels import _env as _log_env
from tests.unit.test_dialogs_log_channels import _manager as _log_manager
from tests.unit.test_dialogs_log_channels import _open_list as _open_log_list
from tests.unit.test_dialogs_rbac import (
    ROLES_ADMIN,
    STAFF,
    _open_card,
    _staff_card,
)
from tests.unit.test_menu_button_deep import _fake_userbot, _patch_platform_menu

pytestmark = pytest.mark.req("R-II.4")

NAV = ("⬅️ Назад", "🏠 В меню")
#: Labels that stay without an emoji anchor (agreed exceptions of the audit).
NO_EMOJI_WHITELIST = frozenset(
    {
        "RUB",
        "USD",
        "EUR",  # currency codes
        "24 ч",
        "7 д",
        "30 д",  # period presets
        "Master Bot",  # brand
        "BotFather",  # brand
        "Redeem",
        "Convert",
        "Redeem все позиции",
        "Подтвердить redeem",
        "Подтвердить redeem всех",  # Binance brand terms
    }
)
_LETTER = re.compile(r"[^\W\d_]", re.UNICODE)
_WIDGET_ID = re.compile(r"\x1d([^:]+)")
_LIST_WIDGET_TYPES = frozenset({"Select", "Checkbox", "ScrollingGroup", "ListGroup"})


def _children(widget: Any) -> list[Any]:
    """Nested widgets: ``children`` of a plain widget, ``buttons`` of a Group/Row/Column."""
    return list(getattr(widget, "children", None) or getattr(widget, "buttons", None) or [])


def _list_ids(dialog: Any, state: Any) -> frozenset[str]:
    """Widget ids of the dynamic list widgets (Select rows are data-driven, not static)."""
    ids: set[str] = set()
    stack: list[Any] = _children(dialog.windows[state].keyboard)
    while stack:
        widget = stack.pop()
        if any(base.__name__ in _LIST_WIDGET_TYPES for base in type(widget).__mro__):
            ids.add(str(widget.widget_id))
        stack.extend(_children(widget))
    return frozenset(ids)


def _static_rows(env: Env, list_ids: frozenset[str] = frozenset()) -> list[list[str]]:
    rows = _markup_rows(env)
    return [
        [b.text for b in row]
        for row in rows
        if not all(
            (m := _WIDGET_ID.search(b.callback_data or "")) and m.group(1) in list_ids for b in row
        )
    ]


def _check_grid(env: Env, list_ids: frozenset[str] = frozenset()) -> None:
    texts = _static_rows(env, list_ids)
    assert texts and texts[-1] in (list(NAV), [NAV[0]]), f"navigation row must be last: {texts[-1]}"
    body = texts[:-1]
    singles = [row for row in body if len(row) < 2]
    odd_tail = len(body) > 1 and singles == [body[-1]] and len(body[-1]) == 1
    assert not singles or odd_tail, f"rows with a single static button: {singles}"


def _check_emoji_anchor(env: Env) -> None:
    plain = [
        label
        for row in _static_rows(env)
        for label in row
        if label not in NO_EMOJI_WHITELIST and _LETTER.search(label)
    ]
    missing = [label for label in plain if label == strip_button_emoji(label)]
    assert not missing, f"buttons without an emoji anchor: {missing}"


def _check_anchors(env: Env, *anchors: str) -> None:
    flat = [label for row in env.button_rows() for label in row]
    missing = [anchor for anchor in anchors if anchor not in flat]
    assert not missing, f"missing anchors {missing} in {flat}"


# --- openers (real Env routes) -------------------------------------------------------------


async def _open_settings() -> Env:
    # The agreed anchors include the superuser-only buttons (can_global).
    env = Env(SUPER)
    await env.start()
    await env.press("Настройки")
    return env


async def _open_binance_platform(monkeypatch: pytest.MonkeyPatch) -> Env:
    await _patch_platform_menu(monkeypatch)
    env = await _open_settings()
    await env.press("Binance")
    return env


async def _open_userbot_platform(monkeypatch: pytest.MonkeyPatch) -> Env:
    # The platform menu getter resolves ``UserbotService`` (not registered by Env): a fake service
    # with the only method the getter needs, the real ``resolve`` stays for every other type.
    service = SimpleNamespace(get_platform_credentials=AsyncMock(return_value=(12345, "hash")))
    real_resolve = ub_platform.resolve  # type: ignore[attr-defined]

    async def fake_resolve(manager: Any, kind: Any) -> Any:
        return service if kind is UserbotService else await real_resolve(manager, kind)

    monkeypatch.setattr(ub_platform, "resolve", fake_resolve)
    env = await _open_settings()
    await env.press("Ключи Telegram")
    return env


async def _open_ops() -> Env:
    env = Env(SUPER)
    await env.start()
    await env.press("Операции")
    return env


async def _open_bulk() -> Env:
    env, _ = await _catalog_env()
    await env.press("Позиции")
    await env.press("Массово")
    return env


async def _open_product_card() -> Env:
    env, _ = await _catalog_env()
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    return env


async def _open_staff_card() -> Env:
    env = Env(SUPER, [_tenant("Shop A", "shop-a")], users=[_user(STAFF)])
    await _staff_card(env)
    return env


async def _open_role_card() -> Env:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    await _open_card(env, "Custom \\(custom\\)")
    return env


async def _open_stream() -> Env:
    shop = _tenant("Shop A", "shop-a")
    env, _, _ = _log_env(
        _log_manager([shop]), [shop], channels=[_channel("clients", thread=7, enabled=True)]
    )
    await _open_log_list(env, shop)
    await env.press(CLIENTS)
    return env


async def _open_logs() -> Env:
    # Same wiring as test_dialog_logs: an empty activity repository + filter options.
    repo = AsyncMock(spec=ActivityQueryRepository)
    repo.search.return_value = Page([], None, None, False, 0)
    options = AsyncMock()
    options.page.return_value = ([], False)
    env = Env(SUPER, activity_repository=repo, filter_options=options)
    await env.start()
    await env.press("Логи")
    return env


async def _open_session_card(monkeypatch: pytest.MonkeyPatch) -> Env:
    tenant = _tenant("Shop", "shop")
    _fake_userbot(monkeypatch, tenant)
    env = Env(SUPER, tenants=[tenant])
    await env.start()
    await env.press("Группы")
    await env.press("Shop")
    await env.press(".*7999.*", regex=True)
    return env


# --- (1) compact grid: Group(width=2) candidates -------------------------------------------

_BULK_LIST_IDS = _list_ids(catalog_dialog(), CatalogSG.bulk)


@pytest.mark.parametrize(
    ("open_window", "list_ids"),
    [
        (_open_settings, frozenset()),  # SettingsSG.main
        (_open_ops, frozenset()),  # BinanceOpsSG.menu
        (_open_bulk, _BULK_LIST_IDS),  # CatalogSG.bulk
        (_open_staff_card, frozenset()),  # StaffSG.card
        (_open_role_card, frozenset()),  # RolesSG.card
        (_open_stream, frozenset()),  # LogChannelsSG.stream
    ],
)
async def test_candidate_windows_render_static_buttons_two_per_row(
    open_window: Any, list_ids: frozenset[str]
) -> None:
    env = await open_window()
    _check_grid(env, list_ids)


async def test_binance_platform_menu_grid(monkeypatch: pytest.MonkeyPatch) -> None:
    env = await _open_binance_platform(monkeypatch)
    _check_grid(env)


async def test_session_card_grid(monkeypatch: pytest.MonkeyPatch) -> None:
    env = await _open_session_card(monkeypatch)
    _check_grid(env)


# --- (2) emoji anchor invariant --------------------------------------------------------------


@pytest.mark.parametrize(
    "open_window",
    [
        _open_settings,  # SettingsSG.main
        _open_userbot_platform,  # UserbotPlatformSG.menu
        _open_product_card,  # CatalogSG.product_card
        _open_stream,  # LogChannelsSG.stream
        _open_staff_card,  # StaffSG.card
        _open_role_card,  # RolesSG.card
        _open_logs,  # LogsSG.list
    ],
)
async def test_static_buttons_carry_an_emoji_anchor(
    open_window: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    takes_monkeypatch = "monkeypatch" in inspect.signature(open_window).parameters
    env = await open_window(monkeypatch) if takes_monkeypatch else await open_window()
    _check_emoji_anchor(env)


async def test_session_card_buttons_carry_an_emoji_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    env = await _open_session_card(monkeypatch)
    _check_emoji_anchor(env)


# --- (3) agreed anchors -----------------------------------------------------------------------


async def test_system_settings_agreed_anchors() -> None:
    env = await _open_settings()
    _check_anchors(
        env,
        "🔧 Техработы",
        "⏱ TTL кэша прав",
        "🗄 user_activity",
        "🗄 audit_logs",
        "📁 Файловые логи",
        "🛡 Глобальная модерация",
        "🟡 Binance",
        "🔑 Ключи Telegram",
    )


def _button_id(state: Any, template: str) -> str:
    """Widget id of the ``Button(Format(template))`` of the window ``state`` (production dialog)."""
    stack: list[Any] = _children(catalog_dialog().windows[state].keyboard)  # type: ignore[attr-defined]
    while stack:
        widget = stack.pop()
        text = getattr(widget, "text", None)
        if isinstance(text, Format) and text.text == template:
            return str(widget.widget_id)
        stack.extend(_children(widget))
    raise AssertionError(f"no button with template {template!r}")


async def test_product_card_placements_and_items_are_distinct() -> None:
    env = await _open_product_card()
    rows = env.button_rows()
    placements = [
        (i, j) for i, row in enumerate(rows) for j, label in enumerate(row) if "Размещения" in label
    ]
    items = [
        (i, j) for i, row in enumerate(rows) for j, label in enumerate(row) if "Товары" in label
    ]
    assert len(placements) == 1 and len(items) == 1, (placements, items)
    placement = rows[placements[0][0]][placements[0][1]]
    item = rows[items[0][0]][items[0][1]]
    assert placement == "📍 Размещения" and item == "📦 Товары"
    assert placements[0] != items[0]
    # the callback id of the placements button is not changed by the relabeling
    widget_id = _button_id(CatalogSG.product_card, "{btn_placements}")
    assert env.data_by_label("📍 Размещения").endswith(widget_id)


# --- (4) logs: the sort button must have a label (audit «Замечания») -----------------------


async def test_logs_list_buttons_are_never_empty() -> None:
    env = await _open_logs()
    rows = env.button_rows()
    assert rows and all(b for row in rows for b in row), "empty button label in LogsSG.list"
