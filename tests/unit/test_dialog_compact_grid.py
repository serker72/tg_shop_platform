"""Compact button grid of the Master Bot windows (stage A of the compact-grid task).

Every window with static action buttons renders them two (or three) per row instead of a
one-per-row ``Column``; the navigation row is ALWAYS last and holds navigation only. The
windows are opened through the real routes of the shared Env; the expected emoji labels of
stage B are asserted as exact strings (``env.button_rows()``, no normalization).
"""

from __future__ import annotations

from typing import Any

import pytest
from aiogram.types import InlineKeyboardButton

from tests.unit._master_bot_env import SUPER, Env, Recorder, _tenant
from tests.unit.test_dialog_catalog import (
    FakeCatalog,
    _open_catalog,
    _product,
    _row,
    _snapshot,
)
from tests.unit.test_dialog_mailings import _mailing, _service
from tests.unit.test_dialog_mailings import _snapshot as _mailings_snapshot

#: Rows of dynamic list widgets (``Select`` items) are data-driven and not part of the static
#: grid. Callback data is packed by ``aiogram_dialog_ids`` (``<prefix>\x1d<widget_id>:<item>``).
_LIST_WIDGET_IDS = frozenset({"t_flag", "t_chat", "tz_preset", "tz_result", "prod_item"})

NAV_ROW = ["⬅️ Назад", "🏠 В меню"]


def _markup_rows(env: Env) -> list[list[InlineKeyboardButton]]:
    markup = env.messages.last_message().reply_markup
    assert markup is not None, "window without an inline keyboard"
    return [list(row) for row in markup.inline_keyboard]


def _is_list_row(row: list[InlineKeyboardButton]) -> bool:
    return bool(row) and all(
        (b.callback_data or "").partition("\x1d")[-1].partition(":")[0] in _LIST_WIDGET_IDS
        for b in row
    )


def _check_grid(env: Env, *, last_row: list[str] | None = None) -> list[str]:
    """Static rows hold >= 2 buttons; the navigation row is last and navigation-only."""
    rows = [row for row in _markup_rows(env) if not _is_list_row(row)]
    texts = [[b.text for b in row] for row in rows]
    if last_row is not None:
        assert texts[-1] == last_row, f"navigation row must be {last_row}, got {texts[-1]}"
        texts = texts[:-1]
    singles = [row for row in texts if len(row) < 2]
    assert not singles, f"rows with a single button: {singles}"
    return [label for row in texts for label in row]


async def _open_tenant(tenant: Any, env: Env) -> None:
    await env.start()
    await env.press("Магазины")
    await env.press(f".*{tenant.name}.*", regex=True)


async def _catalog_env() -> tuple[Env, Any]:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    section = _row(tenant.id, name_i18n={"ru": "Книги"})
    fake.sections[section.id] = section
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    # task-01b: no intermediate «Каталог» - the list windows open from the shop card.
    return env, tenant


async def test_main_menu_grid() -> None:
    """MainMenu.main: every row (sections) carries >= 2 buttons; no navigation row."""
    env = Env(SUPER)
    await env.start()
    _check_grid(env)


async def test_tenants_card_grid() -> None:
    tenant = _tenant("Shop", "shop")
    env = Env(SUPER, [tenant])
    await _open_tenant(tenant, env)
    _check_grid(env, last_row=NAV_ROW)


async def test_tenants_settings_grid() -> None:
    tenant = _tenant("Shop", "shop")
    env = Env(SUPER, [tenant])
    await _open_tenant(tenant, env)
    await env.press(".*Управление.*", regex=True)  # task-01b: «Настройки» is inside the subsection
    await env.press("Настройки")
    _check_grid(env, last_row=NAV_ROW)


async def test_tenants_confirm_grid() -> None:
    """Confirm window: [Да][Нет][В меню] in ONE row, «Да» is never a row of its own."""
    tenant = _tenant("Shop", "shop")
    env = Env(SUPER, [tenant], bot_control_service=Recorder(count_for_tenant=lambda _: 0))
    await _open_tenant(tenant, env)
    await env.press(".*Управление.*", regex=True)  # task-01b: «Удалить» is inside the subsection
    await env.press("Удалить")
    rows = env.button_rows()
    assert rows[-1] == ["✅ Да", "❌ Нет", "🏠 В меню"]
    assert ["✅ Да"] not in rows


async def test_catalog_main_grid() -> None:
    """task-01b: «Каталог» is gone - «Позиции» (the former main list) keeps the compact grid."""
    env, _ = await _catalog_env()
    await env.press("Позиции")
    _check_grid(env, last_row=NAV_ROW)


async def test_catalog_section_card_grid() -> None:
    env, _ = await _catalog_env()
    await env.press("Разделы")
    await env.press(".*Книги.*", regex=True)
    _check_grid(env, last_row=NAV_ROW)


async def test_catalog_product_card_grid() -> None:
    env, _ = await _catalog_env()
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    labels = _check_grid(env, last_row=NAV_ROW)
    expected = ("✏️ Имя", "💰 Цены", "📝 Описание", "🖼 Медиа", "📦 Товары", "🗑 Удалить")
    missing = [label for label in expected if label not in labels]
    assert not missing, f"missing labels {missing} in {labels}"


async def test_mailings_report_grid() -> None:
    tenant = _tenant("Shop", "shop")
    draft = _mailing(tenant.id, status="DRAFT", total_recipients=0, sent_count=0, blocked_count=0)
    service = _service(tenant.id, mailings=[draft])
    env = Env(_mailings_snapshot(tenant), [tenant], mailing_service=service)
    await _open_tenant(tenant, env)
    await env.press("Рассылки")
    await env.press("Шаблоны")
    await env.press(".*12\\.12.*", regex=True)
    _check_grid(env, last_row=NAV_ROW)
    # B1: the three report actions share ONE row (a DRAFT mailing shows all of them).
    assert env.button_rows()[-2] == ["🚀 Запустить", "✏️ Редактировать", "🗑 Удалить"]


# --- fix-wave review: main menu registry invariant and confirm rows -------------------------


def _main_section_ids() -> set[str]:
    from app.entrypoints.master_bot.menu import SECTION_PERMISSIONS

    return set(SECTION_PERMISSIONS) | {"my_tz"}


async def test_main_menu_shows_every_registry_section() -> None:
    """A1: the rendered menu holds exactly ``SECTION_PERMISSIONS`` + the timezone button."""
    from app.entrypoints.master_bot.menu import SECTION_PERMISSIONS

    env = Env(SUPER)
    await env.start()
    markup = env.messages.last_message().reply_markup
    assert markup is not None
    # Callback data is packed by ``aiogram_dialog_ids``: ``<prefix>\x1d<widget_id>``.
    ids = {
        (b.callback_data or "").partition("\x1d")[-1] for row in markup.inline_keyboard for b in row
    }
    assert ids == set(SECTION_PERMISSIONS) | {"my_tz"}


def _confirm_row(env: Env) -> list[str]:
    last = env.button_rows()[-1]
    assert last and last[0].startswith("✅ Да"), f"confirm row must start with «✅ Да»: {last}"
    assert last[1].startswith("❌ Нет"), f"second button must be «❌ Нет»: {last}"
    assert last[-1] == "🏠 В меню", f"last button must be «🏠 В меню»: {last}"
    return last


async def _tenants_confirm(tenant: Any) -> Env:
    env = Env(SUPER, [tenant], bot_control_service=Recorder(count_for_tenant=lambda _: 0))
    await _open_tenant(tenant, env)
    await env.press(".*Управление.*", regex=True)  # task-01b: «Удалить» is inside the subsection
    await env.press("Удалить")
    return env


async def _mailings_confirm(tenant: Any) -> Env:
    draft = _mailing(tenant.id, status="DRAFT", total_recipients=0, sent_count=0, blocked_count=0)
    service = _service(tenant.id, mailings=[draft])
    env = Env(_mailings_snapshot(tenant), [tenant], mailing_service=service)
    await _open_tenant(tenant, env)
    await env.press("Рассылки")
    await env.press("Шаблоны")
    await env.press(r".*12\.12.*", regex=True)
    await env.press("🗑 Удалить")
    return env


async def _roles_confirm(tenant: Any) -> Env:
    from tests.unit._master_bot_env import make_role
    from tests.unit.test_dialogs_rbac import ROLES_ADMIN, _open_card

    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Удалить")
    return env


@pytest.mark.parametrize(
    ("open_confirm", "title"),
    [
        (_tenants_confirm, "TenantsSG.confirm"),
        (_mailings_confirm, "MailingsSG.confirm_delete"),
        (_roles_confirm, "RolesSG.confirm"),
    ],
)
async def test_confirm_windows_render_yes_no_menu_in_one_row(open_confirm: Any, title: str) -> None:
    """B8: every confirm window ends with ``[✅ Да][❌ Нет][🏠 В меню]`` in ONE row."""
    tenant = _tenant("Shop", "shop")
    env = await open_confirm(tenant)
    rows = env.button_rows()
    row = _confirm_row(env)
    assert len(row) == 3 and not any(row == [row[0]] for row in rows), title
