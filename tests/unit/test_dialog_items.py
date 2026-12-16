"""UI tests of the product-items dialogs (task-06): deny/forge patterns of task-05."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest

from app.shared_kernel.domain.exceptions import EntityNotFoundError
from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_dialog_catalog import FakeCatalog, _product, _snapshot

pytestmark = pytest.mark.req("R-III.1")


def _unit(tenant_id: UUID, product_id: UUID, **kw: Any) -> SimpleNamespace:
    base = {
        "id": uuid4(),
        "tenant_id": tenant_id,
        "product_id": product_id,
        "is_deleted": False,
        "is_active": True,
        "status": "AVAILABLE",
        "is_published": False,
        "is_fixed": False,
        "description": None,
        "media_type": "photo",
        "media": {"files": [{"key": "k", "kind": "photo"}]},
    }
    base.update(kw)
    return SimpleNamespace(**base)


class FakeItems:
    def __init__(self, tenant_id: UUID) -> None:
        self.tenant_id = tenant_id
        self.units: dict[UUID, SimpleNamespace] = {}
        self.approved: list[UUID] = []

    def _check(self, tenant_id: UUID) -> None:
        if tenant_id != self.tenant_id:
            raise EntityNotFoundError("Tenant not found", code="tenant_not_found")

    async def list_items(self, actor: int, tenant_id: UUID, product_id: UUID) -> Any:
        self._check(tenant_id)
        rows = [u for u in self.units.values() if u.product_id == product_id]
        return SimpleNamespace(rows=rows, truncated=False)

    async def list_pending(self, actor: int, tenant_id: UUID) -> Any:
        self._check(tenant_id)
        rows = [u for u in self.units.values() if not u.is_published]
        return SimpleNamespace(rows=rows, truncated=False)

    async def get_item(self, actor: int, tenant_id: UUID, item_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        unit = self.units.get(item_id)
        if unit is None or unit.tenant_id != self.tenant_id:
            raise EntityNotFoundError("Not found", code="item_not_found")
        return unit

    async def approve_item(self, actor: int, tenant_id: UUID, item_id: UUID) -> SimpleNamespace:
        unit = await self.get_item(actor, tenant_id, item_id)
        unit.is_published = True
        self.approved.append(item_id)
        return unit

    async def set_item_fixed(
        self, actor: int, tenant_id: UUID, item_id: UUID, *, flag: bool
    ) -> SimpleNamespace:
        unit = await self.get_item(actor, tenant_id, item_id)
        unit.is_fixed = flag
        return unit

    async def archive_item(self, actor: int, tenant_id: UUID, item_id: UUID) -> SimpleNamespace:
        unit = await self.get_item(actor, tenant_id, item_id)
        unit.status = "ARCHIVED"
        return unit

    async def reject_item(self, actor: int, tenant_id: UUID, item_id: UUID) -> None:
        await self.get_item(actor, tenant_id, item_id)
        del self.units[item_id]

    async def update_item_description(
        self, actor: int, tenant_id: UUID, item_id: UUID, *, description: str | None
    ) -> SimpleNamespace:
        unit = await self.get_item(actor, tenant_id, item_id)
        unit.description = description
        return unit


async def _open_items(env: Env, tenant: SimpleNamespace, product: SimpleNamespace) -> None:
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press(".*Каталог.*", regex=True)
    await env.press("Товары")
    await env.press(f".*{product.name_i18n['ru']}.*", regex=True)
    await env.press("Единицы")


def _env(tenant: SimpleNamespace, catalog: FakeCatalog, items: FakeItems) -> Env:
    storage = SimpleNamespace(
        get=AsyncMock(return_value=b"img"), save=AsyncMock(), delete=AsyncMock()
    )
    bot = AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(message_id=11)
    bot.send_video.return_value = SimpleNamespace(message_id=12)
    env = Env(
        replace(
            _snapshot(tenant),
            role_permissions={
                **_snapshot(tenant).role_permissions,
                "stock.view": frozenset({"admin"}),
                "stock.manage": frozenset({"admin"}),
            },
        ),
        tenants=[tenant],
        catalog_service=catalog,
        items_service=items,
        storage=storage,
        bot=bot,
    )
    env.preview_storage = storage  # type: ignore[attr-defined]
    return env


async def test_items_list_and_approve_flow() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    assert "Единицы товара" in env.text()
    await env.press(".*photo.*", regex=True)
    assert "Единица товара" in env.text()
    await env.press("Одобрить")
    assert items.approved == [unit.id]


async def test_forged_item_id_rejected() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.forge("it_item", unit.id.hex, uuid4().hex)
    assert "Единица не найдена" in env.text()


async def test_deny_after_delete_hides_buttons() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press(".*photo.*", regex=True)
    del items.units[unit.id]  # entity removed while the card is open
    await env.press("📌 Закрепить: вкл/выкл")
    assert "Нет доступа." in env.text()
    assert not any("Одобрить" in label for label in env.buttons())


async def test_pending_queue_opens_from_catalog() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    env = _env(tenant, catalog, items)
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press(".*Каталог.*", regex=True)
    await env.press("Очередь одобрения")
    assert "Очередь пуста." in env.text()


# --- review fixes (X1/X5/Y1/Y4/Y7) ----------------------------------------------------------


async def test_preview_fetches_storage() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press(".*photo.*", regex=True)
    storage = env.preview_storage  # type: ignore[attr-defined]
    storage.get.assert_awaited_with("k")


async def test_view_only_cannot_mutate() -> None:
    from app.modules.iam.snapshot import PermissionSnapshot

    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    snapshot = PermissionSnapshot(
        user_id=uuid4(),
        role_permissions={
            "products.view": frozenset({"admin"}),
            "stock.view": frozenset({"admin"}),
        },
        tenants=frozenset({tenant.id}),
    )
    storage = SimpleNamespace(get=AsyncMock(return_value=b"img"))
    bot = AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(message_id=11)
    env = Env(
        snapshot,
        tenants=[tenant],
        catalog_service=catalog,
        items_service=items,
        storage=storage,
        bot=bot,
    )
    await _open_items(env, tenant, product)
    await env.press(".*photo.*", regex=True)
    assert "Единица товара" in env.text()
    assert not any("Одобрить" in label for label in env.buttons())
    assert not any("В архив" in label for label in env.buttons())


async def test_fixed_toggle_success_flow() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press(".*photo.*", regex=True)
    await env.press("📌 Закрепить: вкл/выкл")
    assert unit.is_fixed is True


async def test_approve_from_pending_returns_to_queue() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press(".*Каталог.*", regex=True)
    await env.press("Очередь одобрения")
    await env.press(".*photo.*", regex=True)
    await env.press("Одобрить")
    assert "Очередь одобрения" in env.text()
    assert items.approved == [unit.id]


def _manage_snapshot(tenant: SimpleNamespace) -> Any:
    from app.modules.iam.snapshot import PermissionSnapshot

    perms = {
        slug: frozenset({"admin"})
        for slug in ("products.view", "stock.view", "stock.manage", "tenants.manage")
    }
    return PermissionSnapshot(
        user_id=uuid4(), role_permissions=perms, tenants=frozenset({tenant.id})
    )


async def test_shop_moderation_toggle_calls_service() -> None:
    tenant = _tenant("Shop", "shop-1")
    env = Env(_manage_snapshot(tenant), tenants=[tenant])
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press("Настройки магазина")
    await env.press("Включить модерацию")
    calls = [c for c in env.tenants.calls if c[0] == "set_requires_moderation"]
    assert calls and calls[-1][-1] is True


async def test_shop_moderation_forced_global_indicator() -> None:
    tenant = _tenant("Shop", "shop-1")
    env = Env(_manage_snapshot(tenant), tenants=[tenant])
    env.system_settings.global_requires_moderation = True
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press("Настройки магазина")
    assert "принудительно включена глобально" in env.text()


# --- fix-round 2 (Z4/Z5/Z6/Z8) --------------------------------------------------------------


async def test_description_flow() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press(".*photo.*", regex=True)
    await env.press("Описание")
    await env.send("Новое описание")
    assert unit.description == "Новое описание"
    assert "Новое описание" in env.text()


async def test_archive_from_card() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press(".*photo.*", regex=True)
    await env.press("В архив")
    assert unit.status == "ARCHIVED"


async def test_reject_from_card() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press(".*photo.*", regex=True)
    await env.press("Отклонить")
    assert unit.id not in items.units
    assert "Единицы товара" in env.text()


async def test_multi_file_preview_sends_album() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(
        tenant.id,
        product.id,
        media_type="media_group",
        media={"files": [{"key": "a", "kind": "photo"}, {"key": "b", "kind": "photo"}]},
    )
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    bot = env.client.bot
    bot.send_media_group = AsyncMock(  # type: ignore[method-assign]
        return_value=[SimpleNamespace(message_id=21), SimpleNamespace(message_id=22)]
    )
    await _open_items(env, tenant, product)
    await env.press(".*media_group.*", regex=True)
    bot.send_media_group.assert_awaited_once()


async def test_shop_moderation_disable_calls_service() -> None:
    tenant = _tenant("Shop", "shop-1")
    tenant.requires_moderation = True
    env = Env(_manage_snapshot(tenant), tenants=[tenant])
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press("Настройки магазина")
    await env.press("Выключить модерацию")
    calls = [c for c in env.tenants.calls if c[0] == "set_requires_moderation"]
    assert calls and calls[-1][-1] is False
    assert tenant.requires_moderation is False


async def test_forged_global_moderation_non_superuser_rejected() -> None:
    from tests.unit._master_bot_env import SUPER
    from tests.unit.test_dialog_settings import SETTINGS_ADMIN, _open

    env = Env(SUPER)
    await _open(env)
    env.snapshot = SETTINGS_ADMIN  # rights revoked after the keyboard was rendered
    await env.forge("global_moderation", "global_moderation", "global_moderation")
    assert all(c[0] != "set_global_requires_moderation" for c in env.system.calls)
    assert env.system_settings.global_requires_moderation is False


async def test_album_flush_after_dialog_exit_does_not_crash(monkeypatch: Any) -> None:
    from aiogram_dialog.api.exceptions import UnknownIntent

    from app.modules.catalog.presentation.tg_master import items as ui

    ui._ALBUMS.clear()
    ui._ALBUM_CLOSED.clear()
    key = (1, "g-exit")
    manager = SimpleNamespace(switch_to=AsyncMock(side_effect=UnknownIntent()))
    ui._ALBUMS[key] = {
        "files": [(b"a", "photo")],
        "ctx": (1, uuid4(), uuid4()),
        "manager": manager,
        "task": None,
        "ts": 0.0,
    }
    monkeypatch.setattr(ui, "ALBUM_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(ui, "mutate", AsyncMock(return_value=SimpleNamespace(ok=True)))
    await ui._flush_album(key)  # must not raise
    assert key in ui._ALBUM_CLOSED
    ui._ALBUMS.clear()
    ui._ALBUM_CLOSED.clear()


async def test_start_reset_deletes_preview() -> None:
    """Z3: /start (RESET_STACK) must delete the preview even though on_close is not run."""
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press(".*photo.*", regex=True)
    bot = cast(Any, env.client.bot)
    bot.send_photo.assert_awaited()
    bot.delete_message.reset_mock()
    await env.start()  # /start -> RESET_STACK via the real CommandStart handler
    deleted = [c.args for c in bot.delete_message.await_args_list]
    assert any(args[1] == 11 for args in deleted)
    from app.modules.catalog.presentation.tg_master import items as ui

    ui._PREVIEWS.clear()


async def test_cleanup_chat_previews_hook_with_real_registry() -> None:
    from app.modules.catalog.presentation.tg_master import items as ui

    ui._PREVIEWS[777] = [101, 102]
    bot = AsyncMock()
    await ui.cleanup_chat_previews(bot, 777)
    assert [c.args for c in bot.delete_message.await_args_list] == [(777, 101), (777, 102)]
    assert 777 not in ui._PREVIEWS
    await ui.cleanup_chat_previews(bot, 777)  # idempotent
    assert bot.delete_message.await_count == 2


async def test_on_close_and_cleanup_upload_share_drop_helper(monkeypatch: Any) -> None:
    """W5 п.13а: back/cancel (_on_close) and upload-nav (_cleanup_upload) are thin
    wrappers over _drop_preview_and_timers - the same preview drop + timer cancel."""
    from app.modules.catalog.presentation.tg_master import items as ui

    async def _check(hook: Any, *, with_event: bool) -> None:
        ui._ALBUMS.clear()
        cancelled: list[int] = []
        dropped: list[Any] = []
        manager = SimpleNamespace()
        ui._ALBUMS[(1, "g-shared")] = {
            "files": [],
            "ctx": (1, uuid4(), uuid4()),
            "manager": manager,
            "task": SimpleNamespace(cancel=lambda: cancelled.append(1)),
            "ts": 0.0,
        }

        async def _drop(m: Any) -> None:
            dropped.append(m)

        monkeypatch.setattr(ui, "_delete_preview", _drop)
        if with_event:
            await hook(None, manager)
        else:
            await hook(manager)
        assert dropped == [manager]  # preview dropped
        assert cancelled == [1]  # album timer cancelled
        assert (1, "g-shared") not in ui._ALBUMS

    await _check(ui._on_close, with_event=True)
    await _check(ui._cleanup_upload, with_event=False)
    ui._ALBUMS.clear()


async def test_upload_window_text_gets_notice_and_stays() -> None:
    """BF1 (D2): a text (or any non-media message) hits the notice branch of ``on_media``
    and the upload window stays open; the album buffer is not touched."""
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press("➕ Загрузить")
    assert "Отправьте фото или видео" in env.text()
    from app.modules.catalog.presentation.tg_master import items as ui

    with patch.object(ui, "_album_append") as append, patch.object(ui, "_flush_album") as flush:
        await env.send("просто текст")
    append.assert_not_called()
    flush.assert_not_called()
    assert "Нужно фото или видео." in env.text()
    assert "Отправьте фото или видео единицы" in env.text()  # the same window
    assert env.buttons().count("Назад") == 1 and "В меню" in env.buttons()


async def test_start_in_upload_window_resets_to_main_menu() -> None:
    """P9 / should-5: `/start` in the upload window behaves as in every TextInput window - it is
    NOT absorbed by the dialog; ``CommandStart`` resets the stack to the main menu."""
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press("➕ Загрузить")
    assert "Отправьте фото или видео" in env.text()
    await env.start()
    assert "Отправьте фото или видео" not in env.text()
    assert "Магазины" in env.buttons()  # the main menu, not the upload window
