"""Catalog create-wizard unified nav row (task-06): rows of the six create windows,
step-wise/edit «Назад» semantics, draft cleanup and the single /start items-preview hook.

Reuses the fakes/driving helpers of test_dialog_catalog; cleanup is asserted against the
stored catalog dialog_data (FSM storage walk, like test_wizard_nav_row).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram_dialog import DialogManager

from app.modules.catalog.presentation.tg_master import items as items_ui
from app.shared_kernel.presentation.tg_master import wizard_nav
from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_dialog_catalog import (
    FakeCatalog,
    _open_catalog,
    _placement,
    _product,
    _row,
    _snapshot,
)

pytestmark = pytest.mark.req("R-III.1")

_ROW = {"Назад", "В список", "В меню"}
_FIRST = {"Назад", "В меню"}


def _catalog_data(env: Env) -> dict[str, Any]:
    storage = env.client.dp.fsm.storage
    assert isinstance(storage, MemoryStorage)
    found: dict[str, Any] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if "dialog_data" in node and "state" in node:
                found.update(node["dialog_data"])
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    for record in storage.storage.values():
        walk(record.data)
    return found


def _env(tenant: Any, fake: FakeCatalog) -> Env:
    return Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)


async def _section_form(env: Env, tenant: Any) -> None:
    await _open_catalog(env, tenant)
    await env.press("Разделы")
    await env.press("➕ Добавить")


async def test_section_form_create_row_and_back() -> None:
    tenant = _tenant("Shop", "shop-1")
    env = _env(tenant, FakeCatalog(tenant.id))
    await _section_form(env, tenant)
    assert "Введите название раздела" in env.text()
    assert _ROW <= set(env.buttons())
    await env.press("Назад")
    assert any("Раздел" in b or "➕ Добавить" in b for b in env.buttons())


async def test_section_form_edit_back_returns_to_card() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    section = _row(tenant.id, name_i18n={"ru": "Раздел"})
    fake.sections[section.id] = section
    env = _env(tenant, fake)
    await _open_catalog(env, tenant)
    await env.press("Разделы")
    await env.press(".*Раздел.*", regex=True)
    await env.press(".*ереименовать.*", regex=True)
    assert "Новое название раздела" in env.text()
    assert _ROW <= set(env.buttons())
    await env.press("Назад")
    assert "Новое название раздела" not in env.text()  # back on the card, not the list
    assert any("ереименовать" in b for b in env.buttons())  # card action present


async def test_product_name_first_step_row() -> None:
    tenant = _tenant("Shop", "shop-1")
    env = _env(tenant, FakeCatalog(tenant.id))
    await _open_catalog(env, tenant)
    await env.press("Товары")
    await env.press("➕ Добавить")
    assert "Введите название товара" in env.text()
    buttons = set(env.buttons())
    assert _FIRST <= buttons and "В список" not in buttons


async def test_product_name_back_cleans_draft() -> None:
    tenant = _tenant("Shop", "shop-1")
    env = _env(tenant, FakeCatalog(tenant.id))
    await _open_catalog(env, tenant)
    await env.press("Товары")
    await env.press("➕ Добавить")
    await env.send("Новый товар")
    await env.press("Назад")  # prices -> name: the draft is kept
    assert "new_name" in _catalog_data(env)
    await env.press("Назад")  # name -> list: the draft is cleaned
    data = _catalog_data(env)
    assert "new_name" not in data and "prices" not in data


async def test_product_prices_row_and_back_to_name() -> None:
    tenant = _tenant("Shop", "shop-1")
    env = _env(tenant, FakeCatalog(tenant.id))
    await _open_catalog(env, tenant)
    await env.press("Товары")
    await env.press("➕ Добавить")
    await env.send("Новый товар")
    assert "Введите название товара" not in env.text()
    assert _ROW <= set(env.buttons())
    await env.press("Назад")
    assert "Введите название товара" in env.text()


async def test_product_prices_list_cleanup() -> None:
    tenant = _tenant("Shop", "shop-1")
    env = _env(tenant, FakeCatalog(tenant.id))
    await _open_catalog(env, tenant)
    await env.press("Товары")
    await env.press("➕ Добавить")
    await env.send("Новый товар")
    await env.press("В список")
    data = _catalog_data(env)
    assert "new_name" not in data and "prices" not in data and "price_mode" not in data


async def test_product_prices_menu_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.catalog.presentation.tg_master import catalog as cat

    tenant = _tenant("Shop", "shop-1")
    calls: list[int] = []
    orig = cat._cleanup_create

    async def spy(manager: Any) -> None:
        calls.append(1)
        await orig(manager)

    monkeypatch.setattr(cat, "_cleanup_create", spy)
    env = _env(tenant, FakeCatalog(tenant.id))
    await _open_catalog(env, tenant)
    await env.press("Товары")
    await env.press("➕ Добавить")
    await env.send("Новый товар")
    await env.press("В меню")
    assert "Панель управления платформой" in env.text()
    assert calls  # the cleanup actually ran, not just the menu text


async def test_placement_pick_first_step_row() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    sc = _row(tenant.id, name_i18n={"ru": "Sub"})
    fake.subcategories[sc.id] = sc
    env = _env(tenant, fake)
    await _open_catalog(env, tenant)
    await env.press("Товары")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press("➕ Разместить")
    assert "Выберите подкатегорию" in env.text()
    buttons = set(env.buttons())
    assert _FIRST <= buttons and "В список" not in buttons
    await env.press("Назад")
    assert "Выберите подкатегорию" not in env.text()


async def test_placement_copy_row_and_back_to_card() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    source = _row(tenant.id, name_i18n={"ru": "Source"})
    target = _row(tenant.id, name_i18n={"ru": "Target"})
    fake.subcategories[source.id] = source
    fake.subcategories[target.id] = target
    placement = _placement(tenant.id, product.id, source.id)
    fake.placements[placement.id] = placement
    env = _env(tenant, fake)
    await _open_catalog(env, tenant)
    await env.press("Товары")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press(".*Source.*", regex=True)
    await env.press("Копировать в подкатегории")
    assert _ROW <= set(env.buttons())
    await env.press("Назад")
    assert "Отметьте подкатегории" not in env.text()  # back on the placement card
    assert "Копировать в подкатегории" in env.buttons()  # card action present


async def test_start_items_preview_uses_single_registry_hook() -> None:
    assert items_ui._reset_item_previews in wizard_nav._reset_cleanups
    chat_id = 4242
    items_ui._PREVIEWS[chat_id] = [11, 12]
    bot = AsyncMock()
    manager = AsyncMock(spec=DialogManager)
    manager.middleware_data = {"bot": bot, "event_chat": AsyncMock(id=chat_id)}
    await wizard_nav.run_reset_cleanups(manager)
    assert bot.delete_message.await_count == 2
    assert chat_id not in items_ui._PREVIEWS


async def test_cleanup_keeps_navigation_ids() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    env = _env(tenant, fake)
    await _open_catalog(env, tenant)
    await env.press("Товары")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press("➕ Разместить")
    await env.press("Назад")
    data = _catalog_data(env)
    assert data.get("product_id") == product.id.hex  # navigation context preserved


async def test_section_edit_list_pops_edit_flag() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    section = _row(tenant.id, name_i18n={"ru": "Раздел"})
    fake.sections[section.id] = section
    env = _env(tenant, fake)
    await _open_catalog(env, tenant)
    await env.press("Разделы")
    await env.press(".*Раздел.*", regex=True)
    await env.press(".*ереименовать.*", regex=True)
    assert "edit_section" in _catalog_data(env)
    await env.press("В список")
    assert "edit_section" not in _catalog_data(env)
    assert "➕ Добавить" in env.buttons()  # on the sections list


async def test_placement_copy_list_cleans_copy_ids() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    source = _row(tenant.id, name_i18n={"ru": "Source"})
    target = _row(tenant.id, name_i18n={"ru": "Target"})
    fake.subcategories[source.id] = source
    fake.subcategories[target.id] = target
    placement = _placement(tenant.id, product.id, source.id)
    fake.placements[placement.id] = placement
    env = _env(tenant, fake)
    await _open_catalog(env, tenant)
    await env.press("Товары")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press(".*Source.*", regex=True)
    await env.press("Копировать в подкатегории")
    await env.press(".*Target.*", regex=True)  # toggle -> copy_ids draft
    assert "copy_ids" in _catalog_data(env)
    await env.press("В список")
    assert "copy_ids" not in _catalog_data(env)


async def test_product_create_reentry_after_cleanup_is_fresh() -> None:
    tenant = _tenant("Shop", "shop-1")
    env = _env(tenant, FakeCatalog(tenant.id))
    await _open_catalog(env, tenant)
    await env.press("Товары")
    await env.press("➕ Добавить")
    await env.send("Новый товар")
    await env.press("В список")
    await env.press("➕ Добавить")
    assert "Введите название товара" in env.text()
    assert "new_name" not in _catalog_data(env)


async def test_start_cancels_active_album_no_phantom_unit() -> None:
    chat_id = 5150
    task = SimpleNamespace(cancel=Mock())
    items_ui._ALBUMS[(chat_id, "g1")] = {
        "files": [(b"x", "photo")],
        "task": task,
        "manager": AsyncMock(),
        "ctx": (1, uuid4(), uuid4()),
        "ts": 0.0,
    }
    bot = AsyncMock()
    manager = AsyncMock(spec=DialogManager)
    manager.middleware_data = {"bot": bot, "event_chat": AsyncMock(id=chat_id)}
    await wizard_nav.run_reset_cleanups(manager)
    assert (chat_id, "g1") not in items_ui._ALBUMS
    task.cancel.assert_called_once()  # flush timer cancelled -> no phantom upload_item


async def test_items_upload_row() -> None:
    from tests.unit.test_dialog_items import FakeItems, _open_items, _unit
    from tests.unit.test_dialog_items import _env as _items_env

    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _items_env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press("➕ Загрузить")
    assert "Отправьте фото или видео" in env.text()
    buttons = set(env.buttons())
    assert {"Назад", "В меню"} <= buttons and "В список" not in buttons
    await env.press("Назад")
    assert "Отправьте фото или видео" not in env.text()
