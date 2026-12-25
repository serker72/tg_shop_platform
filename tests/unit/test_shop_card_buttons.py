"""Кнопки карточки магазина и быстрый вход (веха IV, task-01a, Этап A).

Контракт Этапа B (зафиксирован здесь):

* ``app.modules.iam.presentation.tg_master.tenants.single_shop_entry(snapshot, tenants)`` —
  магазин, который открывается сразу из главного меню (список ``TenantsSG.list`` при этом
  пропускается), либо ``None`` — обычный список. Быстрый вход срабатывает только для
  сотрудника без ``tenants.manage`` и без ``tenants.view_all`` (не суперпользователь),
  когда ему доступен ровно один магазин.
* ``app/entrypoints/master_bot/menu.py``: переход в раздел «Магазины» открывает
  ``TenantsSG.card`` с ``tenant_id`` этого магазина, если ``single_shop_entry`` вернул
  магазин, иначе — ``TenantsSG.list``.
* ``card_getter`` показывает кнопки управления магазином по гранулярным правам:
  «✏️ Имя» — ``shop.rename``, «⚙️ Настройки» — ``shop.settings``, «📋 Лог-каналы» —
  ``shop.log_channels``, «⏸ Деактивировать»/«▶️ Активировать» — ``shop.deactivate``,
  «🗑 Удалить»/«♻️ Восстановить» — ``shop.delete``. Держатель ``tenants.manage``
  (администратор) видит всё, как и раньше.
* Обработчики карточки (``t_rename``, ``t_settings``, ``t_log_channels``, ``deactivate``,
  ``delete``) повторяют проверку права на сервере: подделанный ``callback_data`` без права
  не доходит до сервиса и отвечает отказом (``denied_text()``).
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.modules.iam.permissions import (
    ACCOUNTING_MANAGE,
    BOTS_MANAGE,
    PRODUCTS_VIEW,
    ROLE_MODERATOR,
    ROLE_SELLER,
    SEED_ROLE_PERMISSIONS,
    SHOP_DEACTIVATE,
    SHOP_LOG_CHANNELS,
    SHOP_RENAME,
    SHOP_SETTINGS,
    TENANTS_MANAGE,
    TENANTS_VIEW_ALL,
)
from app.modules.iam.presentation.tg_master.tenants import single_shop_entry
from app.modules.iam.snapshot import PermissionSnapshot
from app.shared_kernel.presentation.tg_master.common import denied_text
from tests.unit._master_bot_env import SUPER, Env, _tenant

pytestmark = pytest.mark.req("R-IV.1")

#: Метки кнопок управления магазином в карточке (без эмодзи-якоря).
MANAGEMENT_LABELS = ("Имя", "Настройки", "Лог-каналы", "Деактивировать", "Удалить")
#: Методы ``TenantAdminService``, меняющие данные (``list_tenants`` — чтение).
MUTATIONS = frozenset(
    {
        "update",
        "update_settings",
        "set_timezone",
        "set_requires_moderation",
        "deactivate",
        "activate",
        "soft_delete",
        "restore",
    }
)


def _snapshot(
    tenant_ids: set[UUID], *, perms: frozenset[str] = frozenset(), role: str = ROLE_MODERATOR
) -> PermissionSnapshot:
    return PermissionSnapshot(
        user_id=uuid4(),
        tenants=frozenset(tenant_ids),
        role_permissions={slug: frozenset({role}) for slug in perms},
    )


def _management_buttons(env: Env) -> list[str]:
    """Видимые кнопки управления магазином (в порядке :data:`MANAGEMENT_LABELS`).

    task-01b: they live inside «⚙️ Управление»; ``env`` is expected to be in that window."""
    labels = env.buttons()
    return [label for label in MANAGEMENT_LABELS if label in labels]


async def _open_manage(env: Env) -> None:
    """task-01b: the management buttons are inside «⚙️ Управление» of the card."""
    await env.press(".*Управление.*", regex=True)


def _mutations(env: Env) -> list[str]:
    return [str(call[0]) for call in env.tenants.calls if call[0] in MUTATIONS]


async def _open_card(
    *,
    perms: frozenset[str] = frozenset(),
    role: str = ROLE_MODERATOR,
    tenant_allow: dict[UUID, frozenset[str]] | None = None,
    visible_ids: set[UUID] | None = None,
) -> tuple[Env, SimpleNamespace, list[SimpleNamespace]]:
    """Открыть карточку первого из двух магазинов (через список)."""
    shops = [_tenant("Shop A", "shop-a"), _tenant("Shop B", "shop-b")]
    snapshot = _snapshot({shop.id for shop in shops}, perms=perms, role=role)
    if tenant_allow:
        snapshot = PermissionSnapshot(
            user_id=snapshot.user_id,
            tenants=snapshot.tenants,
            role_permissions=snapshot.role_permissions,
            tenant_allow=tenant_allow,
        )
    visible = None
    if visible_ids is not None:
        visible = [shop for shop in shops if shop.id in visible_ids]
    env = Env(snapshot, shops, visible=visible)
    await env.start()
    await env.press("Магазины")
    await env.press("Shop A (shop-a)")
    return env, shops[0], shops


# --- быстрый вход: чистая функция -------------------------------------------------------


def test_single_shop_entry_returns_the_only_shop_of_a_scoped_employee() -> None:
    shop = _tenant("Shop A", "shop-a")
    snapshot = _snapshot({shop.id}, perms=frozenset({SHOP_SETTINGS}))
    assert single_shop_entry(snapshot, [shop]) is shop


def test_single_shop_entry_gives_the_list_for_two_shops() -> None:
    shops = [_tenant("Shop A", "shop-a"), _tenant("Shop B", "shop-b")]
    snapshot = _snapshot({shop.id for shop in shops}, perms=frozenset({SHOP_SETTINGS}))
    assert single_shop_entry(snapshot, shops) is None


def test_single_shop_entry_gives_the_list_without_shops() -> None:
    assert single_shop_entry(_snapshot(set()), []) is None


@pytest.mark.parametrize(
    "snapshot",
    [
        SUPER,
        PermissionSnapshot(
            user_id=uuid4(),
            role_permissions={TENANTS_VIEW_ALL: frozenset({"senior_moderator"})},
        ),
        PermissionSnapshot(
            user_id=uuid4(),
            role_permissions={
                TENANTS_VIEW_ALL: frozenset({"senior_moderator"}),
                TENANTS_MANAGE: frozenset({"admin"}),
            },
        ),
        PermissionSnapshot(
            user_id=uuid4(), role_permissions={TENANTS_MANAGE: frozenset({"admin"})}
        ),
    ],
    ids=["superuser", "view_all", "view_all+manage", "tenants_manage"],
)
def test_single_shop_entry_keeps_the_list_for_global_actors(
    snapshot: PermissionSnapshot,
) -> None:
    """Суперпользователь и держатели ``tenants.view_all`` / ``tenants.manage`` — без изменений."""
    shop = _tenant("Shop A", "shop-a")
    assert single_shop_entry(snapshot, [shop]) is None


# --- быстрый вход: диалог ----------------------------------------------------------------


async def test_scoped_employee_with_a_single_shop_opens_the_card_directly() -> None:
    shop = _tenant("Shop A", "shop-a")
    env = Env(_snapshot({shop.id}, perms=SEED_ROLE_PERMISSIONS[ROLE_MODERATOR]), [shop])
    await env.start()
    await env.press("Магазины")
    assert "Магазин: Shop A" in env.text()
    assert "Shop A (shop-a)" not in env.buttons()


async def test_seller_with_a_single_shop_opens_the_card_directly() -> None:
    shop = _tenant("Shop A", "shop-a")
    env = Env(
        _snapshot({shop.id}, perms=SEED_ROLE_PERMISSIONS[ROLE_SELLER], role=ROLE_SELLER), [shop]
    )
    await env.start()
    await env.press("Магазины")
    assert "Магазин: Shop A" in env.text()


async def test_scoped_employee_with_two_shops_gets_the_list() -> None:
    shops = [_tenant("Shop A", "shop-a"), _tenant("Shop B", "shop-b")]
    env = Env(_snapshot({shop.id for shop in shops}), shops)
    await env.start()
    await env.press("Магазины")
    assert "Магазины: 2" in env.text()
    assert "Shop A (shop-a)" in env.buttons()
    assert "Shop B (shop-b)" in env.buttons()


@pytest.mark.parametrize(
    "snapshot_factory",
    [
        lambda shop_id: SUPER,
        lambda shop_id: PermissionSnapshot(
            user_id=uuid4(),
            tenants=frozenset({shop_id}),
            role_permissions={TENANTS_VIEW_ALL: frozenset({"senior_moderator"})},
        ),
        lambda shop_id: PermissionSnapshot(
            user_id=uuid4(),
            tenants=frozenset({shop_id}),
            role_permissions={TENANTS_MANAGE: frozenset({"manager"})},
        ),
    ],
    ids=["superuser", "view_all", "tenants_manage"],
)
async def test_global_actors_keep_the_list_with_a_single_shop(
    snapshot_factory: Callable[[UUID], PermissionSnapshot],
) -> None:
    shop = _tenant("Shop A", "shop-a")
    env = Env(snapshot_factory(shop.id), [shop])
    await env.start()
    await env.press("Магазины")
    assert "Магазины: 1" in env.text()
    assert "Shop A (shop-a)" in env.buttons()


# --- видимость кнопок карточки по гранулярным правам ------------------------------------


async def test_card_without_shop_rights_hides_every_management_button() -> None:
    env, _, _ = await _open_card()
    assert "Магазин: Shop A" in env.text()
    assert "Управление" not in env.buttons()  # task-01b: nothing to manage -> no subsection
    assert _management_buttons(env) == []


@pytest.mark.parametrize(
    ("permission", "label"),
    [
        (SHOP_RENAME, "Имя"),
        (SHOP_SETTINGS, "Настройки"),
        (SHOP_LOG_CHANNELS, "Лог-каналы"),
        (SHOP_DEACTIVATE, "Деактивировать"),
    ],
)
async def test_each_granular_right_shows_only_its_own_button(permission: str, label: str) -> None:
    env, _, _ = await _open_card(perms=frozenset({permission}))
    await _open_manage(env)  # task-01b: the management buttons live in «⚙️ Управление»
    assert _management_buttons(env) == [label]


async def test_accounting_manage_shows_only_the_payment_button() -> None:
    env, _, _ = await _open_card(perms=frozenset({ACCOUNTING_MANAGE}))
    assert "Оплата" in env.buttons()
    assert "Боты" not in env.buttons()
    assert _management_buttons(env) == []


async def test_bots_manage_shows_only_the_bots_button() -> None:
    env, _, _ = await _open_card(perms=frozenset({BOTS_MANAGE}))
    assert "Боты" in env.buttons()
    assert "Оплата" not in env.buttons()
    assert _management_buttons(env) == []


async def test_moderator_card_shows_shop_buttons_but_not_delete() -> None:
    env, _, _ = await _open_card(perms=SEED_ROLE_PERMISSIONS[ROLE_MODERATOR])
    await _open_manage(env)
    assert _management_buttons(env) == ["Имя", "Настройки", "Лог-каналы", "Деактивировать"]


async def test_seller_card_shows_no_shop_management_buttons() -> None:
    env, _, _ = await _open_card(perms=SEED_ROLE_PERMISSIONS[ROLE_SELLER], role=ROLE_SELLER)
    assert _management_buttons(env) == []
    assert "Боты" not in env.buttons() and "Оплата" not in env.buttons()
    assert (
        "Позиции" in env.buttons()
    )  # свой сток продавцу доступен (task-01b: кнопки каталога в карточке)


async def test_superuser_card_shows_every_management_button() -> None:
    shop = _tenant("Shop A", "shop-a")
    env = Env(SUPER, [shop])
    await env.start()
    await env.press("Магазины")
    await env.press("Shop A (shop-a)")
    await _open_manage(env)
    assert _management_buttons(env) == list(MANAGEMENT_LABELS)


async def test_granular_right_is_checked_for_the_shop_of_the_card() -> None:
    """Право, выданное на один магазин, не показывает кнопку в карточке другого."""
    shop_a, shop_b = _tenant("Shop A", "shop-a"), _tenant("Shop B", "shop-b")
    snapshot = PermissionSnapshot(
        user_id=uuid4(),
        tenants=frozenset({shop_a.id, shop_b.id}),
        tenant_allow={shop_a.id: frozenset({SHOP_SETTINGS})},
    )
    env = Env(snapshot, [shop_a, shop_b])
    await env.start()
    await env.press("Магазины")
    await env.press("Shop A (shop-a)")
    await _open_manage(env)  # task-01b: the management buttons live in «⚙️ Управление»
    assert "Настройки" in env.buttons()
    await env.press("Назад")  # manage -> card
    await env.press("Назад")  # card -> list
    await env.press("Shop B (shop-b)")
    assert "Управление" not in env.buttons()  # no management right for shop B


async def test_seller_card_has_no_rights_even_when_the_only_shop_is_own() -> None:
    """Быстрый вход не подменяет права: у продавца кнопок управления магазином нет."""
    shop = _tenant("Shop A", "shop-a")
    env = Env(
        _snapshot({shop.id}, perms=SEED_ROLE_PERMISSIONS[ROLE_SELLER], role=ROLE_SELLER), [shop]
    )
    await env.start()
    await env.press("Магазины")
    assert "Магазин: Shop A" in env.text()
    assert "Управление" not in env.buttons()
    assert _management_buttons(env) == []


# --- серверная проверка права ------------------------------------------------------------


def _revoke(env: Env) -> None:
    """Права отозваны, а клавиатура карточки осталась от прежнего рендера."""
    env.snapshot = PermissionSnapshot(user_id=env.snapshot.user_id, tenants=env.snapshot.tenants)


async def test_forged_delete_click_without_the_right_calls_no_service() -> None:
    """Без права на удаление подделанный ``callback_data`` не доходит до сервиса."""
    env, shop, _ = await _open_card(perms=SEED_ROLE_PERMISSIONS[ROLE_MODERATOR])
    await _open_manage(env)  # rendered with the right; the forged click comes after the revoke
    _revoke(env)
    await env.forge("t_manage_back", "t_manage_back", "delete")
    assert _mutations(env) == []
    if "Да" in env.buttons():
        await env.press("Да")
    assert _mutations(env) == []
    assert env.bot.popups and env.bot.popups[-1][0] == denied_text()
    assert shop.is_deleted is False


async def test_forged_deactivate_click_without_the_right_calls_no_service() -> None:
    env, shop, _ = await _open_card(perms=SEED_ROLE_PERMISSIONS[ROLE_MODERATOR])
    await _open_manage(env)  # rendered with the right; the forged click comes after the revoke
    _revoke(env)
    await env.forge("t_manage_back", "t_manage_back", "deactivate")
    assert _mutations(env) == []
    if "Да" in env.buttons():
        await env.press("Да")
    assert _mutations(env) == []
    assert env.bot.popups and env.bot.popups[-1][0] == denied_text()
    assert shop.is_active is True


async def test_forged_rename_action_without_the_right_is_refused() -> None:
    """Переход в диалог переименования без ``shop.rename`` отклоняется на сервере."""
    env, _, _ = await _open_card(perms=frozenset({PRODUCTS_VIEW}))
    assert "Управление" not in env.buttons()  # task-01b: no management right -> no subsection
    await env.forge("t_card_back", "t_card_back", "t_rename")
    assert _mutations(env) == []  # a forged id of an unrendered window reaches no handler


async def test_forged_settings_action_without_the_right_is_refused() -> None:
    env, _, _ = await _open_card(perms=frozenset({PRODUCTS_VIEW}))
    assert "Управление" not in env.buttons()  # task-01b: no management right -> no subsection
    await env.forge("t_card_back", "t_card_back", "t_settings")
    assert _mutations(env) == []  # a forged id of an unrendered window reaches no handler


async def test_forged_log_channels_click_without_the_right_opens_nothing() -> None:
    env, _, _ = await _open_card(perms=SEED_ROLE_PERMISSIONS[ROLE_MODERATOR])
    await _open_manage(env)  # rendered with the right; the forged click comes after the revoke
    _revoke(env)
    await env.forge("t_manage_back", "t_manage_back", "t_log_channels")
    assert env.log_channels.calls == []
    assert env.bot.popups and env.bot.popups[-1][0] == denied_text()


async def test_tenants_manage_keeps_the_log_channels_of_the_card() -> None:
    """Держатель глобального ``tenants.manage`` не теряет доступ к лог-каналам карточки."""
    shop = _tenant("Shop A", "shop-a")
    env = Env(
        PermissionSnapshot(
            user_id=uuid4(),
            tenants=frozenset({shop.id}),
            role_permissions={TENANTS_MANAGE: frozenset({"manager"})},
        ),
        [shop],
        settings=SimpleNamespace(),
    )
    await env.start()
    await env.press("Магазины")
    await env.press("Shop A (shop-a)")
    await _open_manage(env)
    assert "Лог-каналы" in env.buttons()
    await env.press("Лог-каналы")
    assert env.log_channels.calls[0][0] == "list_channels"


# --- review F1: ``shop.log_channels`` opens the log channels of the own shop ----------------


async def test_moderator_with_shop_log_channels_opens_the_channels_of_the_own_shop() -> None:
    shop = _tenant("Shop A", "shop-a")
    env = Env(_snapshot({shop.id}, perms=frozenset({SHOP_LOG_CHANNELS})), [shop])
    await env.start()
    await env.press("Магазины")  # quick entry: the card
    await _open_manage(env)
    await env.press("Лог-каналы")
    assert env.log_channels.calls and env.log_channels.calls[0][0] == "list_channels"


async def test_shop_log_channels_of_another_shop_is_refused() -> None:
    shop_a, shop_b = _tenant("Shop A", "shop-a"), _tenant("Shop B", "shop-b")
    snapshot = PermissionSnapshot(
        user_id=uuid4(),
        tenants=frozenset({shop_a.id, shop_b.id}),
        tenant_allow={shop_a.id: frozenset({SHOP_LOG_CHANNELS})},
    )
    env = Env(snapshot, [shop_a, shop_b])
    await env.start()
    await env.press("Магазины")
    await env.press("Shop B (shop-b)")
    assert "Лог-каналы" not in env.buttons()
    await env.forge("t_card_back", "t_card_back", "t_log_channels")
    assert env.log_channels.calls == []
