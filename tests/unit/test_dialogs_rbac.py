"""Master Bot RBAC dialogs via ``aiogram_dialog.test_tools`` (task 06): roles.

The environment (fake services, read queries, forged callbacks) is shared with the shops
and staff dialogs: :mod:`tests.unit._master_bot_env`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from aiogram_dialog.widgets.kbd.calendar_kbd import raw_from_date

from app.modules.iam.effective_permissions import (
    EffectivePermission,
    EffectivePermissionsReport,
    OverrideRef,
    RoleRef,
    UserStatus,
)
from app.modules.iam.permissions import (
    ACCOUNTING_MANAGE,
    LOGS_VIEW,
    PRODUCTS_CREATE,
    PRODUCTS_DELETE,
    PRODUCTS_EDIT,
    PRODUCTS_VIEW,
    ROLES_MANAGE,
    SEED_PERMISSION_SLUGS,
    SEED_PERMISSIONS,
    USERS_VIEW,
)
from app.modules.iam.presentation.tg_master.effective import PAGE_LIMIT, paginate
from app.modules.iam.presentation.tg_master.overrides import (
    _perm_name,
    end_of_day,
    parse_reason,
)
from app.modules.iam.presentation.tg_master.queries import OverrideRow
from app.modules.iam.presentation.tg_master.roles import (
    MODULES,
    PERMISSION_NAMES,
    module_of,
    module_titles,
    parse_role_slug,
    parse_telegram_ids,
)
from app.modules.iam.snapshot import DecisionSource, PermissionSnapshot
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.presentation.tg_master.common import (
    error_text,
)
from tests.unit._master_bot_env import (
    ACTOR,
    R4,
    SCENARIO,
    STAFF_READER,
    SUPER,
    VIEWER,
    Env,
    _tenant,
    _user,
    make_role,
)

#: Holds roles.manage only (enough for the whole roles section).
ROLES_ADMIN = PermissionSnapshot(
    user_id=uuid4(), role_permissions={ROLES_MANAGE: frozenset({"admin"})}
)


async def _open_card(env: Env, label: str) -> None:
    await env.start()
    await env.press("Роли")
    await env.press(label, regex=True)


# --- catalogue ---------------------------------------------------------------------------


def test_permission_modules_cover_catalogue() -> None:
    assert len(PERMISSION_NAMES) == 38
    assert sum(len(slugs) for slugs in MODULES.values()) == len(SEED_PERMISSIONS)
    assert set(MODULES) <= set(module_titles())
    assert all(module_of(s) == m for m, slugs in MODULES.items() for s in slugs)


def test_new_slugs_grouped_by_module() -> None:
    """Milestone II feedback: products.restock / stock.* / referrals.manage (20261214_1200)."""
    assert "products.restock" in MODULES["products"]
    assert MODULES["stock"] == ("stock.view", "stock.manage", "stock.view_own")
    assert "referrals.manage" in MODULES["referrals"]
    assert module_titles()["stock"] == "Сток"
    assert PERMISSION_NAMES["products.restock"] == "Загрузка / пополнение товаров"
    assert PERMISSION_NAMES["stock.view"] == "Просмотр стока"
    assert PERMISSION_NAMES["stock.manage"] == "Управление стоком / остатками"
    assert PERMISSION_NAMES["stock.view_own"] == "Просмотр только своего стока"
    assert PERMISSION_NAMES["referrals.manage"] == "Управление рефералами"


def test_products_permission_names_follow_catalog_glossary() -> None:
    """Terminology: a catalog card is «Позиция», a stock unit is «Товар».

    The names are what ``roles.py`` / ``overrides.py`` / ``effective.py`` render through
    ``PERMISSION_NAMES``; the other permission names are untouched.
    """
    assert PERMISSION_NAMES[PRODUCTS_VIEW] == "Просмотр позиций"
    assert PERMISSION_NAMES[PRODUCTS_CREATE] == "Создание позиций"
    assert PERMISSION_NAMES[PRODUCTS_EDIT] == "Редактирование позиций"
    assert PERMISSION_NAMES[PRODUCTS_DELETE] == "Удаление позиций"
    assert _perm_name(PRODUCTS_VIEW) == "Просмотр позиций"
    assert _perm_name(PRODUCTS_CREATE) == "Создание позиций"
    assert _perm_name(PRODUCTS_EDIT) == "Редактирование позиций"
    assert _perm_name("products.delete") == "Удаление позиций"
    assert _perm_name("products.restock") == "Загрузка / пополнение товаров"
    assert _perm_name("products.restock") == PERMISSION_NAMES["products.restock"]
    assert module_titles()["products"] == "Позиции"
    assert module_titles()["stock"] == "Сток"
    assert _perm_name("stock.view") == "Просмотр стока"  # unchanged by the glossary


def test_role_slug_parser_matches_service() -> None:
    assert parse_role_slug("  support_2 ") == "support_2"
    for bad in ("", "Support", "2nd", "with-dash", "a b"):
        with pytest.raises(ValueError):
            parse_role_slug(bad)


# --- section entry -----------------------------------------------------------------------


@R4
async def test_roles_section_needs_roles_manage() -> None:
    env = Env(VIEWER, roles=[make_role("Custom", "custom")])
    await env.start()
    assert "Роли" not in env.buttons()
    await env.forge("logs", "logs", "roles")
    assert "roles" not in env.queries.calls


@SCENARIO
async def test_roles_list_marks_system_and_inactive() -> None:
    env = Env(
        ROLES_ADMIN,
        roles=[
            make_role("Admin", "admin", system=True),
            make_role("Old", "old", active=False),
            make_role("Support", "support"),
        ],
    )
    await env.start()
    env.assert_html_heading("<b>Панель управления платформой</b>")
    await env.press("Роли")
    env.assert_html_heading("<b>Роли: 3</b>")
    assert env.text().splitlines()[1:] == [
        "🔒 — системная роль (набор прав только для просмотра)",
        "⏸ — деактивирована",
    ]
    assert {"🔒 Admin (admin)", "Old (old) ⏸", "Support (support)"} <= set(env.buttons())


async def test_role_card_escapes_dynamic_html_heading() -> None:
    env = Env(ROLES_ADMIN, roles=[make_role("<i>Поддержка</i> & QA", "support")])
    await _open_card(env, r"<i>Поддержка</i> & QA \(support\)")
    env.assert_html_heading("<b>Роль: &lt;i&gt;Поддержка&lt;/i&gt; &amp; QA</b>")
    assert "Slug: support" in env.text()


# --- create / rename ---------------------------------------------------------------------


@SCENARIO
async def test_create_role_opens_card() -> None:
    env = Env(ROLES_ADMIN)
    await env.start()
    await env.press("Роли")
    await env.press("Роль")
    await env.send("Поддержка")
    await env.send("Bad-Slug")  # rejected by TextInput, no service call
    assert error_text("invalid_role_slug") in env.text()
    assert env.roles.calls == []
    await env.send("support")
    assert ("create", ACTOR, "Поддержка", "support") in env.roles.calls
    assert "Готово." in env.text()
    assert "Роль: Поддержка" in env.text() and "Slug: support" in env.text()


@R4
async def test_create_role_slug_taken_is_localized() -> None:
    env = Env(ROLES_ADMIN)
    env.roles.errors["create"] = DomainError("taken", code="role_slug_taken")
    await env.start()
    await env.press("Роли")
    await env.press("Роль")
    await env.send("Поддержка")
    await env.send("support")
    assert error_text("role_slug_taken") in env.text()


@SCENARIO
async def test_create_role_slug_back_returns_name_step() -> None:
    """Milestone II feedback: «Назад» from the slug step returns to the name step."""
    env = Env(ROLES_ADMIN)
    await env.start()
    await env.press("Роли")
    await env.press("Роль")
    await env.send("Поддержка")
    assert "Введите slug роли" in env.text()
    await env.press("Назад")
    assert "Введите название новой роли" in env.text()
    assert env.roles.calls == []
    await env.send("Поддержка")
    await env.send("support")
    assert ("create", ACTOR, "Поддержка", "support") in env.roles.calls


@SCENARIO
async def test_rename_role() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Имя")
    await env.send("Renamed")
    assert ("rename", ACTOR, role.id, "Renamed") in env.roles.calls
    assert "Роль: Renamed" in env.text()


# --- permissions multiselect ---------------------------------------------------------------


@SCENARIO
async def test_multiselect_saves_exact_slugs() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    env.role_perms[role.id] = frozenset({PRODUCTS_VIEW, LOGS_VIEW})
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Права роли")
    assert "отмечено 2 из 38" in env.text()
    await env.press("✅ Просмотр позиций")  # uncheck
    await env.press("▫️ Создание позиций")  # check
    await env.press(".*Роли 0/1", regex=True)  # switch module, selection is kept
    assert "Модуль: Роли" in env.text()
    await env.press("▫️ Управление ролями")
    await env.press("Сохранить")
    assert env.roles.calls == [
        ("set_permissions", ACTOR, role.id, frozenset({PRODUCTS_CREATE, LOGS_VIEW, ROLES_MANAGE}))
    ]
    assert "Готово." in env.text() and "Роль: Custom" in env.text()


@R4
@pytest.mark.parametrize("code", ["privilege_escalation", "system_role_protected"])
async def test_set_permissions_error_is_localized(code: str) -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    env.roles.errors["set_permissions"] = DomainError("no", code=code)
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Права роли")
    await env.press("▫️ Создание позиций")
    await env.press("Сохранить")
    assert error_text(code) in env.text()
    assert "Модуль:" in env.text()  # stays on the editor


@SCENARIO
async def test_system_role_is_read_only() -> None:
    role = make_role("Admin", "admin", system=True)
    env = Env(ROLES_ADMIN, roles=[role])
    env.role_perms[role.id] = frozenset({PRODUCTS_VIEW, ROLES_MANAGE})
    await _open_card(env, "🔒 Admin \\(admin\\)")
    assert "Системная роль" in env.text()
    buttons = env.buttons()
    assert "🔑 Права роли" in buttons and "✏️ Имя" in buttons
    assert not {"Деактивировать", "Активировать", "Удалить"} & set(buttons)
    await env.press("Права роли")
    assert "только просмотр" in env.text()
    assert "Просмотр позиций" in env.text() and "Управление ролями" in env.text()
    assert "Сохранить" not in env.buttons()
    assert not any(b.startswith(("✅", "▫️")) for b in env.buttons())


@R4
async def test_forged_save_of_system_role_does_not_call_service() -> None:
    system = make_role("Admin", "admin", system=True)
    custom = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[system, custom])
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Права роли")
    await env.press("Назад")
    await env.press("Назад")
    await env.press("🔒 Admin \\(admin\\)", regex=True)
    await env.press("Права роли")
    await env.forge("r_perms_back", "r_perms_back", "r_save")
    assert env.roles.calls == []
    assert error_text("system_role_protected") in env.text()


# --- status and delete -------------------------------------------------------------------


@SCENARIO
async def test_deactivate_activate_and_delete_role() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Деактивировать")
    await env.press("Да")
    assert ("deactivate", ACTOR, role.id) in env.roles.calls
    assert "деактивирована" in env.text()
    await env.press("Активировать")
    assert ("activate", ACTOR, role.id) in env.roles.calls
    await env.press("Удалить")
    await env.press("Да")
    assert ("soft_delete", ACTOR, role.id) in env.roles.calls
    assert "Роли: 0" in env.text()


# --- forged callbacks without roles.manage -------------------------------------------------


@R4
async def test_forged_role_card_and_save_without_right_show_nothing() -> None:
    role = make_role("Secret role", "secret")
    env = Env(SUPER, roles=[role])
    env.role_perms[role.id] = frozenset({PRODUCTS_VIEW})
    await _open_card(env, "Secret role \\(secret\\)")
    await env.press("Права роли")
    env.snapshot = VIEWER  # the right was revoked (or the client is forged)
    env.queries.calls.clear()
    await env.forge("r_perms_back", "r_perms_back", "r_save")
    assert env.roles.calls == []
    assert not {"role", "role_permission_slugs", "roles"} & set(env.queries.calls)
    env.snapshot = SUPER
    await env.start()
    await env.press("Роли")
    env.snapshot = VIEWER
    env.queries.calls.clear()
    await env.forge("r_sel", "r_sel", "r_sel")  # card of a role, right revoked
    assert "Secret role" not in env.text()
    assert not {"role", "role_permission_slugs", "roles"} & set(env.queries.calls)
    assert env.roles.calls == []


# --- staff roles (part 2) ------------------------------------------------------------------

STAFF = 321


async def _staff_card(env: Env) -> None:
    await env.start()
    await env.press("Сотрудники")
    await env.press(f"— \\({STAFF}\\)", regex=True)


@SCENARIO
async def test_assign_and_revoke_staff_role() -> None:
    staff, role = _user(STAFF), make_role("Custom", "custom")
    env = Env(SUPER, users=[staff], roles=[role])
    env.access.handlers["assign_role"] = lambda *a: env.user_roles.setdefault(staff.id, {role.id})
    env.access.handlers["revoke_role"] = lambda *a: env.user_roles.pop(staff.id)
    await _staff_card(env)
    await env.press("🔑 Роли")
    await env.press("▫️ Custom (custom)")
    assert ("assign_role", ACTOR, STAFF, role.id) in env.access.calls
    assert "Готово." in env.text() and "✅ Custom (custom)" in env.buttons()
    await env.press("✅ Custom (custom)")
    assert "Снять роль «Custom» с сотрудника?" in env.text()
    assert not any(call[0] == "revoke_role" for call in env.access.calls)
    await env.press("Да")
    assert ("revoke_role", ACTOR, STAFF, role.id) in env.access.calls
    assert "▫️ Custom (custom)" in env.buttons()


@SCENARIO
async def test_assign_global_role_reports_dropped_shops() -> None:
    staff, role, shop = _user(STAFF), make_role("Senior", "senior"), _tenant("Shop A", "shop-a")
    env = Env(SUPER, [shop], users=[staff], roles=[role])
    env.moderated[staff.id] = [shop]
    env.access.handlers["assign_role"] = lambda *a: env.moderated.update({staff.id: []})
    await _staff_card(env)
    await env.press("🔑 Роли")
    await env.press("▫️ Senior (senior)")
    assert "Готово." in env.text()
    assert "Привязки к магазинам сняты" in env.text()


@R4
async def test_own_card_has_no_roles_and_overrides_buttons() -> None:
    staff = _user(ACTOR)
    staff.timezone = "UTC"
    env = Env(SUPER, users=[staff])
    await env.start()
    await env.press("Сотрудники")
    await env.press(f"— \\({ACTOR}\\)", regex=True)
    assert not {"🔑 Роли", "👤 Персональные"} & set(env.buttons())


@R4
async def test_forged_staff_roles_and_overrides_without_roles_manage() -> None:
    env = Env(STAFF_READER, users=[_user(STAFF)], roles=[make_role("Custom", "custom")])
    await _staff_card(env)
    assert not {"🔑 Роли", "👤 Персональные"} & set(env.buttons())
    env.queries.calls.clear()
    await env.forge("u_card_back", "u_card_back", "u_ovr")
    assert "user_overrides" not in env.queries.calls
    await env.forge("u_card_back", "u_card_back", "u_roles")
    assert "Нет доступа" in env.text() and "Custom" not in env.text()
    assert "user_role_ids" not in env.queries.calls
    assert env.access.calls == []


# --- personal overrides (part 2) ---------------------------------------------------------


def _row(slug: str, *, granted: bool, expired: bool = False, tenant: Any = None) -> OverrideRow:
    when = datetime.now(UTC) + timedelta(days=-1 if expired else 3)
    override = SimpleNamespace(
        id=uuid4(), tenant_id=tenant, is_granted=granted, expires_at=when, reason="аудит"
    )
    return OverrideRow(
        override=cast(Any, override),
        permission_slug=slug,
        granted_by_telegram_id=777,
        granted_by_username="boss",
        is_expired=expired,
    )


async def _overrides(env: Env) -> None:
    await _staff_card(env)
    await env.press("👤 Персональные")


async def _global_override(env: Env) -> None:
    await _overrides(env)
    await env.press("Право")
    await env.press("Роли")
    await env.press("Управление ролями")
    await env.press("Разрешить")


@SCENARIO
async def test_global_override_skips_shop_and_permanent() -> None:
    env = Env(SUPER, [_tenant("Shop A", "shop-a")], users=[_user(STAFF)])
    await _global_override(env)
    assert "Выберите последний день" in env.text()
    assert "Все магазины" not in env.buttons() and "Shop A (shop-a)" not in env.buttons()
    await env.press("Бессрочно")
    await env.press("Пропустить")
    await env.press("Сохранить")
    assert env.access.calls == [
        ("upsert_override", ACTOR, STAFF, ROLES_MANAGE, True, None, None, None)
    ]
    assert "Готово." in env.text() and "Действующие:" in env.text()


@SCENARIO
async def test_override_create_back_walks_each_step_and_keeps_draft() -> None:
    """Milestone II feedback: stepwise back through the whole create wizard; DRAFT
    is not popped on «Назад» - the final save carries every chosen value."""
    shop = _tenant("Shop A", "shop-a")
    env = Env(SUPER, [shop], users=[_user(STAFF)])
    await _overrides(env)
    await env.press("Право")
    await env.press("Позиции")
    await env.press("Просмотр позиций")
    assert "Разрешить" in env.buttons()  # effect
    await env.press("Назад")
    assert "Просмотр позиций" in env.buttons()  # permission
    await env.press("Просмотр позиций")
    await env.press("Разрешить")
    assert "Все магазины" in env.buttons()  # scope
    await env.press("Назад")
    assert "Разрешить" in env.buttons()  # effect
    await env.press("Разрешить")
    await env.press("Все магазины")
    assert "Бессрочно" in env.buttons()  # expires
    await env.press("Назад")
    assert "Все магазины" in env.buttons()  # scope
    await env.press("Все магазины")
    await env.press("Бессрочно")
    assert "Пропустить" in env.buttons()  # reason
    await env.press("Назад")
    assert "Бессрочно" in env.buttons()  # expires
    await env.press("Бессрочно")
    await env.press("Пропустить")
    assert "Сохранить" in env.buttons()  # confirm
    await env.press("Назад")
    assert "Пропустить" in env.buttons()  # reason
    await env.press("Пропустить")
    await env.press("Сохранить")
    assert env.access.calls == [
        ("upsert_override", ACTOR, STAFF, PRODUCTS_VIEW, True, None, None, None)
    ]


@SCENARIO
async def test_override_edit_back_from_effect_returns_item_card() -> None:
    """Edit enters the wizard at effect (on_edit): back goes to the item card."""
    shop = _tenant("Shop A", "shop-a")
    staff = _user(STAFF)
    env = Env(SUPER, [shop], users=[staff])
    env.overrides[staff.id] = [_row(ACCOUNTING_MANAGE, granted=True, tenant=shop.id)]
    await _overrides(env)
    await env.press("Управление бухгалтерией · Shop A")
    assert "accounting.manage" in env.text()
    await env.press("Изменить")
    assert "Разрешить" in env.buttons()  # edit enters directly at effect
    await env.press("Назад")
    assert "accounting.manage" in env.text()  # item card, not the permission step
    assert "Изменить" in env.buttons()


@SCENARIO
async def test_override_global_back_from_expires_skips_scope() -> None:
    """Global permissions skip the scope step: back from expires goes to effect."""
    env = Env(SUPER, users=[_user(STAFF)])
    await _global_override(env)
    assert "Бессрочно" in env.buttons()  # scope skipped for roles.manage
    assert "Все магазины" not in env.buttons()
    await env.press("Назад")
    assert "Разрешить" in env.buttons()  # effect, not scope
    assert "Все магазины" not in env.buttons()
    await env.press("Разрешить")
    assert "Бессрочно" in env.buttons()


@SCENARIO
async def test_override_create_repass_after_back_shows_scope_and_keeps_values() -> None:
    """Review fix: a repeated forward pass after «Назад» shows the scope step again
    (via_scope must not depend on the stale tenant key) and keeps the saved values."""
    shop = _tenant("Shop A", "shop-a")
    env = Env(SUPER, [shop], users=[_user(STAFF)])
    await _overrides(env)
    await env.press("Право")
    await env.press("Позиции")
    await env.press("Просмотр позиций")
    await env.press("Разрешить")
    await env.press("Shop A (shop-a)")
    today = datetime.now(UTC).date()
    raw = str(raw_from_date(today))
    await env.forge(raw, raw, raw)
    await env.send("аудит")
    assert "Сохранить" in env.buttons()  # confirm
    await env.press("Назад")  # reason
    await env.press("Назад")  # expires
    await env.press("Назад")  # scope
    assert "Все магазины" in env.buttons()
    await env.press("Назад")  # effect
    await env.press("Разрешить")
    assert "Все магазины" in env.buttons()  # scope shown again, not skipped
    await env.press("Shop A (shop-a)")
    await env.forge(raw, raw, raw)
    await env.send("аудит")
    await env.press("Сохранить")
    assert env.access.calls == [
        (
            "upsert_override",
            ACTOR,
            STAFF,
            PRODUCTS_VIEW,
            True,
            shop.id,
            end_of_day(today),
            "аудит",
        )
    ]


@SCENARIO
async def test_override_switch_global_to_scoped_permission_shows_scope() -> None:
    """Review fix: switching from a global slug to a scoped one after «Назад» must not
    inherit the global tenant="" - the scope step reappears and the save is tenant-scoped."""
    shop = _tenant("Shop A", "shop-a")
    env = Env(SUPER, [shop], users=[_user(STAFF)])
    await _overrides(env)
    await env.press("Право")
    await env.press("Роли")
    await env.press("Управление ролями")
    assert "Разрешить" in env.buttons()  # effect, global slug
    await env.press("Назад")  # permission
    await env.press("Назад")  # module
    await env.press("Позиции")
    await env.press("Просмотр позиций")
    await env.press("Разрешить")
    assert "Все магазины" in env.buttons()  # scope must reappear for the scoped slug
    await env.press("Shop A (shop-a)")
    await env.press("Бессрочно")
    await env.press("Пропустить")
    await env.press("Сохранить")
    assert env.access.calls == [
        ("upsert_override", ACTOR, STAFF, PRODUCTS_VIEW, True, shop.id, None, None)
    ]


@SCENARIO
async def test_override_switch_scoped_slug_same_module_reshows_scope() -> None:
    """Review fix: switching to another scoped slug of the SAME module after a shop was
    chosen must not inherit the stale tenant. on_module is NOT visited (DRAFT keeps the
    tenant), so only the pop in on_permission clears it: the scope step reappears and the
    save uses the newly chosen shop, not the silently inherited one."""
    shop_a, shop_b = _tenant("Shop A", "shop-a"), _tenant("Shop B", "shop-b")
    env = Env(SUPER, [shop_a, shop_b], users=[_user(STAFF)])
    await _overrides(env)
    await env.press("Право")
    await env.press("Позиции")
    await env.press("Просмотр позиций")
    await env.press("Разрешить")
    await env.press("Shop A (shop-a)")
    assert "Бессрочно" in env.buttons()  # expires, tenant=shop_a in DRAFT
    await env.press("Назад")  # scope
    await env.press("Назад")  # effect
    await env.press("Назад")  # permission (same module, on_module not visited)
    await env.press("Редактирование позиций")
    await env.press("Разрешить")
    assert "Все магазины" in env.buttons()  # scope shown again, not skipped
    assert "Бессрочно" not in env.buttons()
    await env.press("Shop B (shop-b)")
    await env.press("Бессрочно")
    await env.press("Пропустить")
    await env.press("Сохранить")
    assert env.access.calls == [
        ("upsert_override", ACTOR, STAFF, PRODUCTS_EDIT, True, shop_b.id, None, None)
    ]


@SCENARIO
async def test_tenant_override_in_scope_with_date_and_reason() -> None:
    own, foreign = _tenant("Shop A", "shop-a"), _tenant("Shop B", "shop-b")
    snapshot = PermissionSnapshot(
        user_id=uuid4(),
        role_permissions={ROLES_MANAGE: frozenset({"r"}), USERS_VIEW: frozenset({"r"})},
        tenants=frozenset({own.id}),
    )
    env = Env(snapshot, [own, foreign], visible=[own], users=[_user(STAFF)])
    await _overrides(env)
    await env.press("Право")
    await env.press("Позиции")
    await env.press("Просмотр позиций")
    await env.press("Запретить")
    assert "Все магазины" in env.buttons() and "Shop A (shop-a)" in env.buttons()
    assert "Shop B (shop-b)" not in env.buttons()
    await env.forge(str(own.id), str(own.id), str(foreign.id))
    assert error_text("tenant_not_found") in env.text()
    await env.press("Shop A (shop-a)")
    today = datetime.now(UTC).date()
    yesterday = today - timedelta(days=1)
    assert str(raw_from_date(yesterday)) not in str(env.messages.last_message().reply_markup)
    raw = str(raw_from_date(today))
    await env.forge(raw, raw, str(raw_from_date(yesterday)))
    assert error_text("expires_at_not_in_future") in env.text()
    assert env.access.calls == []
    await env.forge(raw, raw, raw)
    await env.send("временный запрет")
    await env.press("Сохранить")
    assert env.access.calls == [
        (
            "upsert_override",
            ACTOR,
            STAFF,
            PRODUCTS_VIEW,
            False,
            own.id,
            end_of_day(today),
            "временный запрет",
        )
    ]


@SCENARIO
async def test_overrides_list_split_edit_and_delete() -> None:
    staff = _user(STAFF)
    env = Env(SUPER, users=[staff])
    env.overrides[staff.id] = [
        _row(ROLES_MANAGE, granted=True),
        _row(PRODUCTS_VIEW, granted=False, expired=True),
    ]
    await _overrides(env)
    text = env.text()
    active, expired = text.index("Действующие:"), text.index("Истёкшие:")
    assert active < text.index("Управление ролями") < expired < text.index("Просмотр позиций")
    assert "@boss (777)" in text and "аудит" in text
    await env.press("Управление ролями · все магазины")
    await env.press("Изменить")
    await env.press("Запретить")
    assert "Все магазины" not in env.buttons()  # the slot is fixed
    await env.press("Бессрочно")
    await env.press("Пропустить")
    await env.press("Сохранить")
    assert ("upsert_override", ACTOR, STAFF, ROLES_MANAGE, False, None, None, None) in (
        env.access.calls
    )
    await env.press("⌛ Просмотр позиций · все магазины")
    await env.press("Удалить")
    await env.press("Да")
    assert ("remove_override", ACTOR, STAFF, PRODUCTS_VIEW, None) in env.access.calls


@R4
@pytest.mark.parametrize(
    "code",
    [
        "self_modification_forbidden",
        "privilege_escalation",
        "global_permission_tenant_override",
        "expires_at_not_in_future",
    ],
)
async def test_override_service_error_is_localized(code: str) -> None:
    env = Env(SUPER, users=[_user(STAFF)])
    env.access.errors["upsert_override"] = DomainError("no", code=code)
    await _global_override(env)
    await env.press("Бессрочно")
    await env.press("Пропустить")
    await env.press("Сохранить")
    assert error_text(code) in env.text()


@R4
@pytest.mark.parametrize("button", ["ov_sel", "ov_add"])
async def test_forged_override_callbacks_without_roles_manage(button: str) -> None:
    staff = _user(STAFF)
    env = Env(SUPER, users=[staff])
    env.overrides[staff.id] = [_row(ROLES_MANAGE, granted=True)]
    await _overrides(env)
    env.snapshot = STAFF_READER
    env.queries.calls.clear()
    await env.forge(button, button, button)
    assert "user_overrides" not in env.queries.calls
    assert "аудит" not in env.text()
    assert env.access.calls == []


def test_override_helpers() -> None:
    day = datetime(2030, 5, 17, tzinfo=UTC).date()
    assert end_of_day(day) == datetime(2030, 5, 17, 23, 59, 59, tzinfo=UTC)
    assert parse_reason("  ok ") == "ok"
    for bad in ("", "   ", "x" * 501):
        with pytest.raises(ValueError):
            parse_reason(bad)


# --- effective permissions (part 3) ------------------------------------------------------


def _entry(
    slug: str,
    source: DecisionSource,
    *,
    allowed: bool = True,
    tenant: Any = None,
    roles: tuple[RoleRef, ...] = (),
    override: OverrideRef | None = None,
) -> EffectivePermission:
    return EffectivePermission(
        permission_slug=slug,
        tenant_id=tenant,
        allowed=allowed,
        source=source,
        roles=roles,
        override=override,
    )


def _report(
    *entries: EffectivePermission,
    tenants: tuple[Any, ...] = (),
    expired: tuple[EffectivePermission, ...] = (),
    superuser: bool = False,
) -> EffectivePermissionsReport:
    return EffectivePermissionsReport(
        telegram_user_id=STAFF,
        status=UserStatus.ACTIVE,
        is_superuser=superuser,
        roles=(RoleRef("support", "Поддержка"),),
        tenants=tenants,
        permissions=entries,
        expired_overrides=expired,
    )


async def _effective(env: Env) -> None:
    await _staff_card(env)
    await env.press("Фактические")


@SCENARIO
async def test_effective_shows_role_and_override_sources() -> None:
    boss = _user(777)
    boss.telegram_user_name = "boss"
    env = Env(STAFF_READER, users=[_user(STAFF), boss])
    until = datetime(2030, 1, 2, 23, 59, 59, tzinfo=UTC)
    ref = OverrideRef(
        is_granted=False,
        tenant_id=None,
        expires_at=until,
        granted_by_user_id=boss.id,
        reason="аудит",
    )
    gone = OverrideRef(
        is_granted=True, tenant_id=None, expires_at=until, granted_by_user_id=None, reason=None
    )
    env.reports[STAFF] = _report(
        _entry(PRODUCTS_VIEW, DecisionSource.ROLE, roles=(RoleRef("support", "Поддержка"),)),
        _entry(LOGS_VIEW, DecisionSource.OVERRIDE_DENY_GLOBAL, allowed=False, override=ref),
        expired=(_entry(ROLES_MANAGE, DecisionSource.NOT_GRANTED, override=gone),),
    )
    await _effective(env)
    text = env.text()
    assert "Статус: активен" in text
    assert "✅ Просмотр позиций — роль: Поддержка" in text
    assert "⛔ Просмотр логов — персонально: запрещено" in text
    assert "до 2030-01-02 23:59 UTC" in text and "@boss (777)" in text and "аудит" in text
    assert text.index("Истёкшие") < text.index("⌛ Управление ролями")


@SCENARIO
async def test_effective_shop_in_scope_and_forged_foreign_shop() -> None:
    own, foreign = _tenant("Shop A", "shop-a"), _tenant("Shop B", "shop-b")
    snapshot = PermissionSnapshot(
        user_id=uuid4(),
        role_permissions={USERS_VIEW: frozenset({"r"})},
        tenants=frozenset({own.id}),
    )
    env = Env(snapshot, [own, foreign], visible=[own], users=[_user(STAFF)])
    env.reports[STAFF] = _report(
        _entry(PRODUCTS_VIEW, DecisionSource.ROLE, roles=(RoleRef("support", "Поддержка"),)),
        _entry(
            PRODUCTS_VIEW,
            DecisionSource.NO_TENANT_ACCESS,
            allowed=False,
            tenant=foreign.id,
        ),
        _entry(PRODUCTS_VIEW, DecisionSource.ROLE, tenant=own.id, roles=(RoleRef("s", "Sup"),)),
        tenants=(own.id, foreign.id),
    )
    await _effective(env)
    await env.press("🏪 По магазинам")
    assert "Shop A (shop-a)" in env.buttons() and "Shop B (shop-b)" not in env.buttons()
    await env.forge(str(own.id), str(own.id), str(foreign.id))
    assert error_text("tenant_not_found") in env.text()
    assert "Shop B" not in env.text()
    await env.press("Shop A (shop-a)")
    assert "Магазин: Shop A (shop-a)" in env.text()
    assert "✅ Просмотр позиций — роль: Sup" in env.text()
    assert "нет доступа к магазину" not in env.text()


@SCENARIO
async def test_effective_superuser_has_all_permissions() -> None:
    env = Env(SUPER, users=[_user(STAFF)])
    env.reports[STAFF] = _report(_entry("*", DecisionSource.SUPERUSER), superuser=True)
    await _effective(env)
    assert "Все права (суперпользователь)" in env.text()


@R4
async def test_forged_effective_without_users_view_shows_nothing() -> None:
    env = Env(SUPER, users=[_user(STAFF)])
    env.reports[STAFF] = _report(_entry(PRODUCTS_VIEW, DecisionSource.ROLE))
    await _staff_card(env)
    env.snapshot = ROLES_ADMIN  # roles.manage without users.view
    await env.forge("u_card_back", "u_card_back", "u_eff")
    assert env.permissions.calls == []
    await env.start()
    env.snapshot = SUPER
    await _effective(env)
    env.snapshot = ROLES_ADMIN
    env.permissions.calls.clear()
    await env.forge("ef_shops", "ef_shops", "ef_shops")
    assert env.permissions.calls == []
    assert "Просмотр позиций" not in env.text()


@SCENARIO
async def test_effective_long_report_is_paged_below_telegram_limit() -> None:
    env = Env(SUPER, users=[_user(STAFF)])
    ref = OverrideRef(
        is_granted=True, tenant_id=None, expires_at=None, granted_by_user_id=None, reason="x" * 400
    )
    entries = tuple(
        _entry(slug, DecisionSource.OVERRIDE_ALLOW_GLOBAL, override=ref)
        for slug, _name in SEED_PERMISSIONS
    )
    env.reports[STAFF] = _report(*entries)
    await _effective(env)
    seen = [env.text()]
    assert "Страница 1 из" in seen[0]
    while "›" in env.buttons():
        await env.press("›")
        seen.append(env.text())
    assert len(seen) > 1 and all(len(page) < 4096 for page in seen)
    assert sum(page.count("✅") for page in seen) == len(SEED_PERMISSIONS)
    await env.press("‹")
    assert f"Страница {len(seen) - 1} из {len(seen)}" in env.text()


def test_paginate_limits() -> None:
    pages = paginate(["a" * 10] * 5, limit=25)
    assert pages == ["a" * 10 + "\n" + "a" * 10] * 2 + ["a" * 10]
    assert paginate([]) == [""]
    assert len(paginate(["b" * (PAGE_LIMIT + 50)])[0]) == PAGE_LIMIT


# --- review fixes ------------------------------------------------------------------------


@R4
async def test_tenant_override_with_long_slug_fits_callback_limit() -> None:
    """``callback_data`` of an override button is its row id (env checks <= 64 bytes)."""
    staff, shop = _user(STAFF), _tenant("Shop A", "shop-a")
    env = Env(SUPER, [shop], users=[staff])
    env.overrides[staff.id] = [_row(ACCOUNTING_MANAGE, granted=True, tenant=shop.id)]
    await _overrides(env)
    await env.press("Управление бухгалтерией · Shop A")
    assert "accounting.manage" in env.text()
    await env.press("Удалить")
    await env.press("Да")
    assert ("remove_override", ACTOR, STAFF, ACCOUNTING_MANAGE, shop.id) in env.access.calls


@SCENARIO
async def test_save_keeps_inactive_and_unknown_permissions() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    env.role_perms[role.id] = frozenset({PRODUCTS_VIEW, LOGS_VIEW, "legacy.export"})
    env.live_slugs = SEED_PERMISSION_SLUGS - {LOGS_VIEW}
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Права роли")
    assert "Не редактируются здесь" in env.text()
    assert "legacy.export" in env.text() and "Просмотр логов (logs.view)" in env.text()
    await env.press("▫️ Создание позиций")
    await env.press(r".*Логи \d/1", regex=True)
    assert not any(b.startswith(("✅", "▫️")) for b in env.buttons())  # logs.view is inactive
    await env.press("Сохранить")
    assert env.roles.calls == [
        (
            "set_permissions",
            ACTOR,
            role.id,
            frozenset({PRODUCTS_VIEW, PRODUCTS_CREATE, LOGS_VIEW, "legacy.export"}),
        )
    ]


@SCENARIO
async def test_permissions_ui_shows_stock_group_and_new_slugs() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Права роли")
    buttons = env.buttons()
    assert "» Позиции 0/5" in buttons
    assert "Сток 0/3" in buttons
    assert "Рефералы 0/2" in buttons
    assert "▫️ Загрузка / пополнение товаров" in buttons  # products is the default module
    await env.press(r".*Сток \d/3", regex=True)
    buttons = env.buttons()
    assert "▫️ Просмотр стока" in buttons
    assert "▫️ Управление стоком / остатками" in buttons
    assert "▫️ Просмотр только своего стока" in buttons
    await env.press(r".*Рефералы \d/2", regex=True)
    buttons = env.buttons()
    assert "▫️ Просмотр рефералов" in buttons
    assert "▫️ Управление рефералами" in buttons


@SCENARIO
async def test_system_role_permissions_show_stock_group() -> None:
    role = make_role("Admin", "admin", system=True)
    env = Env(ROLES_ADMIN, roles=[role])
    env.role_perms[role.id] = SEED_PERMISSION_SLUGS
    await _open_card(env, "🔒 Admin \\(admin\\)")
    await env.press("Права роли")
    text = env.text()
    assert "Сток:" in text
    assert "• Просмотр стока" in text and "• Управление стоком / остатками" in text
    assert "• Загрузка / пополнение товаров" in text
    assert "• Управление рефералами" in text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("501, 502;503  504", [501, 502, 503, 504]),
        (" 501 ", [501]),
        ("501, 501", [501, 501]),
        ("", []),
        ("   ", []),
    ],
)
def test_parse_telegram_ids_accepts_separators_and_duplicates(
    text: str, expected: list[int]
) -> None:
    assert parse_telegram_ids(text) == expected


@pytest.mark.parametrize("text", ["abc", "501, abc", "1_000", "+123", "501.5", "١٢٣"])
def test_parse_telegram_ids_rejects_non_digit_tokens(text: str) -> None:
    with pytest.raises(ValueError):
        parse_telegram_ids(text)


@R4
async def test_bulk_window_opens_from_card_with_back_button() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    await _open_card(env, "Custom \\(custom\\)")
    assert "Массовое назначение" in env.buttons()
    await env.press("Массовое назначение")
    text = env.text()
    assert "Массовое назначение роли «Custom»" in text
    assert "Введите Telegram ID сотрудников через запятую или пробел." in text
    assert "Назначено:" not in text
    assert env._data("r_bulk_back")


@R4
async def test_bulk_assign_shows_counters_and_drops_stale_ones() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    env.access.handlers["assign_role_bulk"] = lambda actor, ids, role_id: SimpleNamespace(
        applied=(501, 502), skipped=(503,)
    )
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Массовое назначение")
    await env.send("501, 502; 503")
    assert "Назначено: 2, пропущено: 1." in env.text()
    assert env.access.calls == [("assign_role_bulk", ACTOR, [501, 502, 503], role.id)]

    env.access.handlers["assign_role_bulk"] = lambda actor, ids, role_id: SimpleNamespace(
        applied=(), skipped=(501, 502, 503)
    )
    await env.send("501 502 503")
    assert "Назначено: 0, пропущено: 3." in env.text()


@R4
async def test_bulk_assign_error_drops_previous_counters() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    env.access.handlers["assign_role_bulk"] = lambda actor, ids, role_id: SimpleNamespace(
        applied=(501,), skipped=()
    )
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Массовое назначение")
    await env.send("501")
    assert "Назначено: 1, пропущено: 0." in env.text()

    env.access.errors["assign_role_bulk"] = DomainError("no", code="conflict")
    await env.send("502")
    text = env.text()
    assert error_text("conflict") in text
    assert "Назначено:" not in text


@R4
async def test_invalid_bulk_ids_drops_previous_counters() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    env.access.handlers["assign_role_bulk"] = lambda actor, ids, role_id: SimpleNamespace(
        applied=(501, 502), skipped=(503,)
    )
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Массовое назначение")
    await env.send("501, 502, 503")
    assert "Назначено: 2, пропущено: 1." in env.text()

    await env.send("501, +502")
    text = env.text()
    assert "Некорректный Telegram ID." in text
    assert "Назначено:" not in text


@R4
async def test_bulk_assign_all_skipped_shows_no_changes() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    env.access._noop = True
    env.access.handlers["assign_role_bulk"] = lambda actor, ids, role_id: SimpleNamespace(
        applied=(), skipped=(501,)
    )
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Массовое назначение")
    await env.send("501")
    assert "Без изменений." in env.text()
    assert "Назначено: 0, пропущено: 1." in env.text()


@R4
async def test_invalid_bulk_ids_raise_an_alert_and_call_nothing() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Массовое назначение")
    await env.send("501, +502")
    assert "Некорректный Telegram ID." in env.text()
    assert env.access.calls == []


@R4
async def test_forged_bulk_callback_without_roles_manage_is_denied() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    await _open_card(env, "Custom \\(custom\\)")
    env.snapshot = VIEWER
    env.access.calls.clear()
    await env.forge("r_bulk", "r_bulk", "r_bulk")
    assert env.access.calls == []
    assert "Custom" not in env.text()


@R4
async def test_forged_checkbox_toggle_without_roles_manage_closes_dialog() -> None:
    role = make_role("Custom", "custom")
    env = Env(ROLES_ADMIN, roles=[role])
    await _open_card(env, "Custom \\(custom\\)")
    await env.press("Права роли")
    env.snapshot = VIEWER
    env.queries.calls.clear()
    await env.forge("r_perms", "r_perms", "r_perms")
    assert env.roles.calls == []
    assert not {"role", "role_permission_slugs"} & set(env.queries.calls)
    assert "Custom" not in env.text()


@R4
@pytest.mark.parametrize("kind", ["self", "superuser", "deleted"])
async def test_forged_staff_roles_of_protected_target_show_nothing(kind: str) -> None:
    target = _user(ACTOR if kind == "self" else STAFF, deleted=kind == "deleted")
    target.is_superuser = kind == "superuser"
    target.timezone = "UTC"
    env = Env(SUPER, users=[target], roles=[make_role("Custom", "custom")])
    await env.start()
    await env.press("Сотрудники")
    await env.press(f".*\\({target.telegram_user_id}\\).*", regex=True)
    assert "🔑 Роли" not in env.buttons()
    env.queries.calls.clear()
    await env.forge("u_card_back", "u_card_back", "u_roles")
    assert "Custom" not in env.text() and "user_role_ids" not in env.queries.calls
    await env.forge("u_card_back", "u_card_back", "u_ovr") if "u_card_back" in str(
        env.messages.last_message().reply_markup
    ) else None
    assert "user_overrides" not in env.queries.calls
    assert env.access.calls == []
