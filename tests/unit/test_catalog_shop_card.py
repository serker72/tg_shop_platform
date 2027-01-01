"""Карточка магазина без «Каталога»: «⚙️ Управление» и «✅ Одобрения» (task-01b, Этап A).

Контракт Этапа B (зафиксирован здесь):

* Окно ``CatalogSG.main`` («🛍 Каталог») и кнопка ``open_catalog`` карточки удалены. Карточка
  ``TenantsSG.card`` открывает напрямую (с ``tenant_id``): «Разделы» → ``CatalogSG.sections``,
  «Категории» → ``CatalogSG.categories``, «Подкатегории» → ``CatalogSG.subcategories``,
  «Позиции» → ``CatalogSG.products``, «✅ Одобрения» → ``ItemsSG.pending``. Все пять кнопок —
  по ``products.view`` для магазина карточки (флаг ``can_catalog``).
* Новое окно ``TenantsSG.manage`` («⚙️ Управление») содержит «⚙️ Настройки», «📋 Лог-каналы»,
  «⏸ Деактивировать», «🗑 Удалить», «✏️ Имя» по прежним флагам ``can_*``. Кнопка «⚙️ Управление»
  видима, если есть хотя бы одно из ``shop.rename`` / ``shop.settings`` / ``shop.log_channels``
  / ``shop.deactivate`` / ``shop.delete`` или глобальный ``tenants.manage``.
* Обработчики повторяют проверку права на сервере (подделанный ``callback_data`` → отказ).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from app.modules.catalog.presentation.tg_master.catalog import catalog_dialog
from app.modules.catalog.presentation.tg_master.states import CatalogSG
from app.modules.iam.permissions import (
    PRODUCTS_VIEW,
    SHOP_DEACTIVATE,
    SHOP_DELETE,
    SHOP_LOG_CHANNELS,
    SHOP_RENAME,
    SHOP_SETTINGS,
    TENANTS_MANAGE,
)
from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_dialog_catalog import FakeCatalog, _snapshot
from tests.unit.test_dialog_items import FakeItems

pytestmark = pytest.mark.req("R-IV.1")

#: Кнопки навигации по каталогу на верхнем уровне карточки (без эмодзи).
CATALOG_ENTRIES = ("Разделы", "Категории", "Подкатегории", "Позиции", "Одобрения")
#: Кнопки подраздела «⚙️ Управление» (без эмодзи).
MANAGE_BUTTONS = ("Настройки", "Лог-каналы", "Деактивировать", "Удалить", "Имя")
ALL_SHOP_RIGHTS = frozenset(
    {SHOP_RENAME, SHOP_SETTINGS, SHOP_LOG_CHANNELS, SHOP_DEACTIVATE, SHOP_DELETE}
)


def _snapshot_with(shop: Any, perms: frozenset[str] | set[str]) -> Any:
    return replace(
        _snapshot(shop),
        role_permissions={slug: frozenset({"admin"}) for slug in perms},
    )


async def _open_card(perms: frozenset[str] | set[str]) -> tuple[Env, Any]:
    shop = _tenant("Shop A", "shop-a")
    env = Env(
        _snapshot_with(shop, perms),
        [shop],
        catalog_service=FakeCatalog(shop.id),
        items_service=FakeItems(shop.id),
    )
    await env.start()
    await env.press("Магазины")
    await env.press(".*Shop A.*", regex=True)
    return env, shop


# --- верхний уровень карточки: навигация по каталогу ---------------------------------------


async def test_card_has_catalog_entries_and_no_catalog_screen() -> None:
    """Разделы/Категории/Подкатегории/Позиции/✅ Одобрения — в карточке; «🛍 Каталог» удалён."""
    env, _ = await _open_card({PRODUCTS_VIEW} | ALL_SHOP_RIGHTS)
    labels = env.buttons()
    for label in CATALOG_ENTRIES:
        assert label in labels, label
    assert not any("Каталог" in label for label in labels)
    assert CatalogSG.main not in {
        getattr(w, "state", None) for w in catalog_dialog().windows.values()
    }


async def test_catalog_entries_open_their_windows_directly() -> None:
    """Кнопки карточки ведут в окна каталога, минуя промежуточный экран."""
    env, _ = await _open_card({PRODUCTS_VIEW} | ALL_SHOP_RIGHTS)
    for label, heading in (
        ("Разделы", "Разделы"),
        ("Категории", "Категории"),
        ("Подкатегории", "Подкатегории"),
        ("Позиции", "Позиции"),
    ):
        await env.press(f".*{label}.*", regex=True)
        assert heading in env.text()
        await env.press("В меню")
        await env.press("Магазины")
        await env.press(".*Shop A.*", regex=True)


async def test_approvals_entry_opens_the_renamed_queue() -> None:
    """«✅ Одобрения» открывает очередь одобрений (``ItemsSG.pending``)."""
    env, _ = await _open_card({PRODUCTS_VIEW} | ALL_SHOP_RIGHTS)
    await env.press(".*Одобрения.*", regex=True)
    assert "Одобрения" in env.text()
    assert "Очередь одобрения" not in env.text()


async def test_without_products_view_no_catalog_entries() -> None:
    """Без ``products.view`` на магазин карточки пяти кнопок каталога нет."""
    env, _ = await _open_card(ALL_SHOP_RIGHTS)
    labels = env.buttons()
    assert not any(label in labels for label in CATALOG_ENTRIES)


# --- «⚙️ Управление» (решение 2А) -----------------------------------------------------------


@pytest.mark.parametrize(
    ("perm", "buttons"),
    [
        (SHOP_RENAME, ("Имя",)),
        (SHOP_SETTINGS, ("Настройки",)),
        (SHOP_LOG_CHANNELS, ("Лог-каналы",)),
        (SHOP_DEACTIVATE, ("Деактивировать",)),
        (SHOP_DELETE, ("Удалить",)),
        (TENANTS_MANAGE, MANAGE_BUTTONS),
    ],
)
async def test_manage_entry_is_visible_with_any_management_right(
    perm: str, buttons: tuple[str, ...]
) -> None:
    """Кнопка «⚙️ Управление» видима при любом ``shop.*`` или ``tenants.manage``."""
    env, _ = await _open_card({perm})
    assert "Управление" in env.buttons()
    await env.press(".*Управление.*", regex=True)
    labels = env.buttons()
    for label in buttons:
        assert label in labels, label
    assert not any(label in labels for label in CATALOG_ENTRIES)


async def test_manage_buttons_are_not_on_the_card_top_level() -> None:
    """На верхнем уровне карточки кнопок управления магазином больше нет."""
    env, _ = await _open_card(ALL_SHOP_RIGHTS)
    labels = env.buttons()
    assert not any(label in labels for label in MANAGE_BUTTONS)


async def test_manage_entry_hidden_without_any_management_right() -> None:
    """Без прав управления и без ``products.view`` — кнопки «⚙️ Управление» нет."""
    env, _ = await _open_card(frozenset())
    assert "Управление" not in env.buttons()


async def test_manage_entry_visible_with_only_products_view_for_diagnostics() -> None:
    """Только ``products.view`` (Продавец/Модератор) — «⚙️ Управление» открывает диагностику."""
    env, _ = await _open_card({PRODUCTS_VIEW})
    assert "Управление" in env.buttons()
    await env.press(".*Управление.*", regex=True)
    assert "🩺 Диагностика" in env.buttons()


async def test_back_from_the_manage_subsections_returns_to_manage() -> None:
    """review F10: «Назад» of «Настройки»/«Имя» returns to «⚙️ Управление», not to the card."""
    env, _ = await _open_card(ALL_SHOP_RIGHTS | {PRODUCTS_VIEW})
    await env.press(".*Управление.*", regex=True)
    await env.press("Настройки")
    await env.press("Назад")
    assert "Управление" not in env.buttons() and "Настройки" in env.buttons()
    await env.press("Имя")
    await env.press("Назад")
    assert "Настройки" in env.buttons() and "Разделы" not in env.buttons()
