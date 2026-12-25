"""RBAC вехи IV, task-01a: гранулярные права магазина и роль «Продавец».

Контракт Этапа B (зафиксирован здесь):

* ``app.modules.iam.permissions``:
  - ``SHOP_RENAME = "shop.rename"`` — «✏️ Имя» карточки магазина;
  - ``SHOP_SETTINGS = "shop.settings"`` — «⚙️ Настройки» и часовой пояс магазина;
  - ``SHOP_LOG_CHANNELS = "shop.log_channels"`` — «📋 Лог-каналы»;
  - ``SHOP_DEACTIVATE = "shop.deactivate"`` — «⏸ Деактивировать» / «▶️ Активировать»;
  - ``SHOP_DELETE = "shop.delete"`` — «🗑 Удалить» / «♻️ Восстановить»;
  - ``SHOP_MANAGEMENT_PERMISSIONS`` — ``frozenset`` из этих пяти slug'ов;
  - ``ROLE_SELLER = "seller"``, роль «Продавец» в ``SEED_ROLES``;
  - права роли «Продавец»: ``products.view/create/edit/delete``, ``products.restock``,
    ``stock.view_own`` / ``stock.view`` / ``stock.manage``, ``payouts.request``,
    ``accounting.view`` — и ничего из прав модератора/администратора;
  - «Модератор» и «Старший модератор» получают ``shop.rename`` / ``shop.settings`` /
    ``shop.log_channels`` / ``shop.deactivate``, ``payouts.request`` и ``accounting.view``;
  - ``shop.delete`` остаётся у администратора (и у персональных override).

Оплата (``accounting.manage``) и боты (``bots.manage``) уже гранулярные per-shop права —
их Этап B не меняет.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.modules.iam.effective_permissions import RoleRef, UserStatus, build_report
from app.modules.iam.permissions import (
    ACCOUNTING_MANAGE,
    ACCOUNTING_VIEW,
    BOTS_MANAGE,
    GLOBAL_PERMISSIONS,
    LOGS_VIEW,
    MAILINGS_MANAGE,
    MODERATORS_MANAGE,
    ORDERS_MANAGE,
    ORDERS_VIEW,
    PAYOUTS_APPROVE,
    PAYOUTS_REQUEST,
    PREORDERS_MANAGE,
    PRODUCTS_CREATE,
    PRODUCTS_DELETE,
    PRODUCTS_EDIT,
    PRODUCTS_RESTOCK,
    PRODUCTS_VIEW,
    PROXIES_MANAGE,
    REVIEWS_MANAGE,
    ROLE_ADMIN,
    ROLE_MODERATOR,
    ROLE_SELLER,
    ROLE_SENIOR_MODERATOR,
    ROLES_MANAGE,
    SEED_PERMISSION_SLUGS,
    SEED_ROLE_PERMISSIONS,
    SEED_ROLES,
    SETTINGS_MANAGE,
    SHOP_DEACTIVATE,
    SHOP_DELETE,
    SHOP_LOG_CHANNELS,
    SHOP_MANAGEMENT_PERMISSIONS,
    SHOP_RENAME,
    SHOP_SETTINGS,
    STOCK_MANAGE,
    STOCK_VIEW,
    STOCK_VIEW_OWN,
    TENANTS_MANAGE,
    TENANTS_VIEW_ALL,
    USERS_MANAGE,
    USERS_VIEW,
)
from app.modules.iam.snapshot import DecisionSource, PermissionSnapshot

pytestmark = pytest.mark.req("R-IV.1")

#: Права роли «Продавец»: только свой сток + запрос выплаты + своя бухгалтерия.
SELLER_STOCK = frozenset(
    {
        PRODUCTS_VIEW,
        PRODUCTS_CREATE,
        PRODUCTS_EDIT,
        PRODUCTS_DELETE,
        PRODUCTS_RESTOCK,
        STOCK_VIEW_OWN,
        STOCK_VIEW,
        STOCK_MANAGE,
    }
)
SELLER_PAYOUT = frozenset({PAYOUTS_REQUEST, ACCOUNTING_VIEW})
#: Права «Модератора», которых у «Продавца» быть не должно.
MODERATOR_ONLY = (
    frozenset(
        {
            ORDERS_VIEW,
            ORDERS_MANAGE,
            PAYOUTS_APPROVE,
            BOTS_MANAGE,
            MAILINGS_MANAGE,
            REVIEWS_MANAGE,
            PREORDERS_MANAGE,
            USERS_VIEW,
            USERS_MANAGE,
            LOGS_VIEW,
            TENANTS_MANAGE,
            TENANTS_VIEW_ALL,
            MODERATORS_MANAGE,
            ROLES_MANAGE,
            SETTINGS_MANAGE,
            PROXIES_MANAGE,
            ACCOUNTING_MANAGE,
        }
    )
    | SHOP_MANAGEMENT_PERMISSIONS
)


def _shop() -> SimpleNamespace:
    return SimpleNamespace(id=uuid4())


def _seller_snapshot(shop_id: UUID) -> PermissionSnapshot:
    return PermissionSnapshot(
        user_id=uuid4(),
        tenants=frozenset({shop_id}),
        role_permissions={
            slug: frozenset({ROLE_SELLER}) for slug in SEED_ROLE_PERMISSIONS[ROLE_SELLER]
        },
    )


def _moderator_snapshot(shop_id: UUID) -> PermissionSnapshot:
    return PermissionSnapshot(
        user_id=uuid4(),
        tenants=frozenset({shop_id}),
        role_permissions={
            slug: frozenset({ROLE_MODERATOR}) for slug in SEED_ROLE_PERMISSIONS[ROLE_MODERATOR]
        },
    )


# --- каталог прав ------------------------------------------------------------------------


def test_granular_shop_permissions_are_declared_and_seeded() -> None:
    assert SHOP_RENAME == "shop.rename"
    assert SHOP_SETTINGS == "shop.settings"
    assert SHOP_LOG_CHANNELS == "shop.log_channels"
    assert SHOP_DEACTIVATE == "shop.deactivate"
    assert SHOP_DELETE == "shop.delete"
    assert SHOP_MANAGEMENT_PERMISSIONS == frozenset(
        {SHOP_RENAME, SHOP_SETTINGS, SHOP_LOG_CHANNELS, SHOP_DEACTIVATE, SHOP_DELETE}
    )
    assert SHOP_MANAGEMENT_PERMISSIONS <= SEED_PERMISSION_SLUGS


def test_granular_shop_permissions_are_tenant_scoped() -> None:
    """Права магазина проверяются в разрезе магазина: глобальными они не являются."""
    assert SHOP_MANAGEMENT_PERMISSIONS.isdisjoint(GLOBAL_PERMISSIONS)


def test_admin_gets_every_granular_shop_permission() -> None:
    assert SHOP_MANAGEMENT_PERMISSIONS <= SEED_ROLE_PERMISSIONS[ROLE_ADMIN]


# --- роль «Продавец» ---------------------------------------------------------------------


def test_seller_role_is_seeded() -> None:
    assert ROLE_SELLER == "seller"
    assert (ROLE_SELLER, "Продавец") in SEED_ROLES
    assert [slug for slug, _ in SEED_ROLES] == [
        ROLE_ADMIN,
        ROLE_SENIOR_MODERATOR,
        ROLE_MODERATOR,
        ROLE_SELLER,
    ]
    assert ROLE_SELLER in SEED_ROLE_PERMISSIONS
    assert SEED_ROLE_PERMISSIONS[ROLE_SELLER] <= SEED_PERMISSION_SLUGS


def test_seller_role_owns_only_own_stock_payout_and_accounting_rights() -> None:
    assert SEED_ROLE_PERMISSIONS[ROLE_SELLER] == SELLER_STOCK | SELLER_PAYOUT


def test_seller_role_has_no_moderator_or_admin_rights() -> None:
    assert SEED_ROLE_PERMISSIONS[ROLE_SELLER].isdisjoint(MODERATOR_ONLY)


def test_seller_role_is_not_a_global_shop_viewer() -> None:
    """«Продавец» работает только со своими магазинами (``tenant_moderators``)."""
    assert TENANTS_VIEW_ALL not in SEED_ROLE_PERMISSIONS[ROLE_SELLER]
    assert TENANTS_MANAGE not in SEED_ROLE_PERMISSIONS[ROLE_SELLER]


# --- «Модератор» / «Старший модератор» ---------------------------------------------------


@pytest.mark.parametrize("role", [ROLE_MODERATOR, ROLE_SENIOR_MODERATOR])
def test_moderator_roles_get_granular_shop_rights(role: str) -> None:
    perms = SEED_ROLE_PERMISSIONS[role]
    assert {SHOP_RENAME, SHOP_SETTINGS, SHOP_LOG_CHANNELS, SHOP_DEACTIVATE} <= perms
    assert SHOP_DELETE not in perms  # удаление магазина — только у администратора


@pytest.mark.parametrize("role", [ROLE_MODERATOR, ROLE_SENIOR_MODERATOR])
def test_moderator_roles_can_request_payouts_and_read_accounting(role: str) -> None:
    perms = SEED_ROLE_PERMISSIONS[role]
    assert {PAYOUTS_REQUEST, ACCOUNTING_VIEW} <= perms
    assert {PAYOUTS_APPROVE, ACCOUNTING_MANAGE}.isdisjoint(perms)


def test_moderator_is_still_senior_without_view_all() -> None:
    senior = SEED_ROLE_PERMISSIONS[ROLE_SENIOR_MODERATOR]
    assert TENANTS_VIEW_ALL in senior
    assert SEED_ROLE_PERMISSIONS[ROLE_MODERATOR] == senior - {TENANTS_VIEW_ALL}


# --- решение по праву (PermissionSnapshot) -----------------------------------------------


def test_granular_shop_right_is_granted_only_for_the_assigned_shop() -> None:
    own, foreign = _shop(), _shop()
    snapshot = _moderator_snapshot(own.id)
    for slug in (SHOP_RENAME, SHOP_SETTINGS, SHOP_LOG_CHANNELS, SHOP_DEACTIVATE):
        assert snapshot.decide(slug, own.id).allowed
        denied = snapshot.decide(slug, foreign.id)
        assert not denied.allowed
        assert denied.source is DecisionSource.NO_TENANT_ACCESS


def test_granular_shop_rights_do_not_open_global_sections() -> None:
    """Права магазина не заменяют глобальные: создание/список магазинов — ``tenants.manage``."""
    own = _shop()
    snapshot = _moderator_snapshot(own.id)
    assert not snapshot.decide(TENANTS_MANAGE).allowed
    assert not snapshot.decide(TENANTS_VIEW_ALL).allowed
    assert not snapshot.decide(MODERATORS_MANAGE).allowed


def test_seller_has_no_shop_management_rights_even_for_the_own_shop() -> None:
    own = _shop()
    snapshot = _seller_snapshot(own.id)
    assert snapshot.decide(STOCK_MANAGE, own.id).allowed
    for slug in SHOP_MANAGEMENT_PERMISSIONS:
        decision = snapshot.decide(slug, own.id)
        assert not decision.allowed
        assert decision.source is DecisionSource.NOT_GRANTED


def test_seller_sees_only_the_assigned_shop_stock() -> None:
    own, foreign = _shop(), _shop()
    snapshot = _seller_snapshot(own.id)
    assert snapshot.decide(STOCK_VIEW_OWN, own.id).allowed
    assert snapshot.decide(PRODUCTS_CREATE, own.id).allowed
    denied = snapshot.decide(STOCK_VIEW_OWN, foreign.id)
    assert not denied.allowed
    assert denied.source is DecisionSource.NO_TENANT_ACCESS


def test_granular_shop_right_can_be_overridden_per_shop() -> None:
    own, other = _shop(), _shop()
    snapshot = PermissionSnapshot(
        user_id=uuid4(),
        tenants=frozenset({own.id, other.id}),
        tenant_allow={own.id: frozenset({SHOP_DEACTIVATE})},
    )
    assert snapshot.decide(SHOP_DEACTIVATE, own.id).allowed
    assert not snapshot.decide(SHOP_DEACTIVATE, other.id).allowed


def test_superuser_passes_every_granular_shop_permission() -> None:
    snapshot = PermissionSnapshot(user_id=uuid4(), is_superuser=True)
    for slug in SHOP_MANAGEMENT_PERMISSIONS:
        assert snapshot.decide(slug, uuid4()).allowed


# --- отчёт «фактические права» -----------------------------------------------------------


def test_effective_report_shows_seller_role_as_the_source_of_stock_rights() -> None:
    own = _shop()
    report = build_report(
        telegram_user_id=501,
        snapshot=_seller_snapshot(own.id),
        status=UserStatus.ACTIVE,
        roles=(RoleRef(slug=ROLE_SELLER, name="Продавец"),),
    )
    stock = report.get(STOCK_MANAGE, own.id)
    assert stock is not None and stock.allowed
    assert stock.source is DecisionSource.ROLE
    assert [role.slug for role in stock.roles] == [ROLE_SELLER]

    payout = report.get(PAYOUTS_REQUEST, own.id)
    assert payout is not None and payout.allowed

    settings = report.get(SHOP_SETTINGS, own.id)
    assert settings is not None and not settings.allowed
    assert settings.source is DecisionSource.NOT_GRANTED


def test_effective_report_shows_moderator_shop_rights_per_shop() -> None:
    own = _shop()
    report = build_report(
        telegram_user_id=501,
        snapshot=_moderator_snapshot(own.id),
        status=UserStatus.ACTIVE,
        roles=(RoleRef(slug=ROLE_MODERATOR, name="Модератор"),),
    )
    settings = report.get(SHOP_SETTINGS, own.id)
    assert settings is not None and settings.allowed
    assert settings.source is DecisionSource.ROLE

    delete = report.get(SHOP_DELETE, own.id)
    assert delete is not None and not delete.allowed
