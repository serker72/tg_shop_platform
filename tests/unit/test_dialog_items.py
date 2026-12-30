"""UI tests of the product-items dialogs (task-06): deny/forge patterns of task-05."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Document, Message, PhotoSize, Update, Video
from structlog.testing import capture_logs

from app.modules.catalog.service_items import CatalogItemsService, media_type_of
from app.shared_kernel.domain.exceptions import EntityNotFoundError, PermissionDeniedError
from app.shared_kernel.presentation.tg_master.common import CONTAINER_NAME, NOTICE_KEY
from tests.unit._master_bot_env import Env, FakeContainer, _tenant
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
        self.uploads: list[tuple[int, UUID, UUID, list[tuple[bytes, str]]]] = []
        self.error: Exception | None = None
        self.pending_error: Exception | None = None  # F11: no ``stock.manage`` -> refusal
        #: ``True`` = the caller has only ``stock.view_own`` (own units counted).
        self.own_only = False

    def _check(self, tenant_id: UUID) -> None:
        if tenant_id != self.tenant_id:
            raise EntityNotFoundError("Tenant not found", code="tenant_not_found")

    async def list_items(
        self, actor: int, tenant_id: UUID, product_id: UUID, *, sold_only: bool = False
    ) -> Any:
        self._check(tenant_id)
        rows = [u for u in self.units.values() if u.product_id == product_id]
        if sold_only:
            rows = [u for u in rows if u.status == "SOLD"]
        return SimpleNamespace(rows=rows, truncated=False)

    async def product_stock(self, actor: int, tenant_id: UUID, product_id: UUID) -> Any:
        """Stock counters of a product (fix-wave III, task 5): AVAILABLE / all not deleted."""
        self._check(tenant_id)
        rows = [u for u in self.units.values() if u.product_id == product_id and not u.is_deleted]
        return SimpleNamespace(
            available=len([u for u in rows if u.status == "AVAILABLE"]),
            total=len(rows),
            own_only=self.own_only,
        )

    async def list_pending(self, actor: int, tenant_id: UUID) -> Any:
        self._check(tenant_id)
        rows = [u for u in self.units.values() if not u.is_published]
        return SimpleNamespace(rows=rows, truncated=False)

    async def upload_item(
        self,
        actor: int,
        tenant_id: UUID,
        product_id: UUID,
        *,
        files: list[tuple[bytes, str]],
        description: str | None = None,
    ) -> SimpleNamespace:
        self._check(tenant_id)
        if self.error is not None:
            raise self.error
        self.uploads.append((actor, tenant_id, product_id, list(files)))
        kinds = [kind for _, kind in files]
        unit = _unit(
            tenant_id,
            product_id,
            media_type=media_type_of(kinds),
            media={"files": [{"key": f"k{i}", "kind": kind} for i, kind in enumerate(kinds)]},
            description=description,
        )
        self.units[unit.id] = unit
        return unit

    async def count_pending(self, actor: int, tenant_id: UUID) -> int:
        self._check(tenant_id)
        if self.pending_error is not None:
            raise self.pending_error
        return len([u for u in self.units.values() if not u.is_published])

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
    await env.press("Позиции")
    await env.press(f".*{product.name_i18n['ru']}.*", regex=True)
    await env.press("Товары")


def _env(tenant: SimpleNamespace, catalog: FakeCatalog, items: FakeItems) -> Env:
    storage = SimpleNamespace(
        get=AsyncMock(return_value=b"img"), save=AsyncMock(), delete=AsyncMock()
    )
    bot = AsyncMock()
    bot.download = AsyncMock(side_effect=_fake_download)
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


async def _fake_download(file_id: str, destination: Any = None, **_: Any) -> Any:
    """``bot.download`` fake: writes ``img:<file_id>`` into the destination buffer."""
    destination.write(b"img:" + file_id.encode())
    return destination


def _patch_delete(
    monkeypatch: pytest.MonkeyPatch, *, delay: float = 0.0, first: asyncio.Event | None = None
) -> list[int]:
    """Wrap ``Message.delete``: an optional latency (the race of review x2), a log of the
    deleted message ids (the harness bot mock does not expose them) and an optional event
    set on the FIRST delete - the owner's delete starts only after its buffer exists."""
    deleted: list[int] = []
    real = Message.delete

    async def delete(self: Message, **kwargs: Any) -> Any:
        deleted.append(self.message_id)
        if first is not None:
            first.set()
        if delay:
            await asyncio.sleep(delay)
        return await real(self, **kwargs)

    monkeypatch.setattr(Message, "delete", delete)
    return deleted


def _send_part(
    env: Env,
    message_id: int,
    *,
    media_group_id: str | None = None,
    kind: str = "photo",
    file_size: int = 1024,
    caption: str | None = None,
) -> asyncio.Task[Any]:
    """Feed one photo/video message as a CONCURRENT update (Telegram delivers album parts as
    separate updates; the owner handler waits for them while they are being processed).
    ``caption`` — подпись сообщения (task-01b п. 1: сохраняется в ``description`` единицы)."""
    client = env.client
    media: dict[str, Any]
    if kind == "document":
        media = {"document": Document(file_id=f"f{message_id}", file_unique_id=f"u{message_id}")}
    elif kind == "photo":
        media = {
            "photo": [
                PhotoSize(
                    file_id=f"f{message_id}",
                    file_unique_id=f"u{message_id}",
                    width=8,
                    height=8,
                    file_size=file_size,
                )
            ]
        }
    else:
        media = {
            "video": Video(
                file_id=f"f{message_id}",
                file_unique_id=f"u{message_id}",
                width=8,
                height=8,
                duration=1,
                file_size=file_size,
            )
        }
    message = Message(
        message_id=message_id,
        date=datetime.fromtimestamp(1234567890),
        chat=client.chat,
        from_user=client.user,
        media_group_id=media_group_id,
        caption=caption,
        **media,
    ).as_(client.bot)
    return asyncio.create_task(
        client.dp.feed_update(client.bot, Update(update_id=10000 + message_id, message=message))
    )


class _VirtualAlbumClock:
    """Deterministic time of the owner's wait (``ui._now`` / ``ui._pause``): no real sleeping.
    Every wait step of the owner first blocks until the test ``release()``s it (all wanted
    parts have been delivered by then), then advances the virtual clock by the requested
    seconds; ``on_pause`` may script one event per step (e.g. a trickle of new parts).
    ``first_pause`` tells the test that the owner has started waiting - the moment to feed
    the other parts. The production windows (1 s / 5 s) stay untouched."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.first_pause = asyncio.Event()
        self._release = asyncio.Event()
        self.on_pause: Callable[[], None] | None = None

    def monotonic(self) -> float:
        return self.now

    def release(self) -> None:
        self._release.set()

    async def pause(self, seconds: float) -> None:
        self.first_pause.set()
        await self._release.wait()
        self.now += seconds
        if self.on_pause is not None:
            self.on_pause()


async def _owner_starts_waiting(
    env: Env,
    clock: _VirtualAlbumClock,
    n: int,
    *,
    media_group_id: str,
    file_size: int = 1024,
    caption: str | None = None,
) -> asyncio.Task[Any]:
    """Start the part that creates the buffer (the owner) alone and return once it has begun
    its (virtual) wait: the parts fed afterwards are consumed by the middleware for sure.
    The deterministic replacement of "feed everything through gather and hope the window is
    still open under load"."""
    owner = _send_part(env, n, media_group_id=media_group_id, file_size=file_size, caption=caption)
    await clock.first_pause.wait()
    return owner


async def _open_upload(
    monkeypatch: pytest.MonkeyPatch, clock: _VirtualAlbumClock
) -> tuple[Env, FakeItems]:
    """The items dialog with the upload window open and the album clock made virtual: the
    owner waits only in virtual time, the production windows stay as they are."""
    from app.modules.catalog.presentation.tg_master import items as ui

    monkeypatch.setattr(ui, "_now", clock.monotonic)
    monkeypatch.setattr(ui, "_pause", clock.pause)
    ui._ALBUMS.clear()
    ui._ALBUM_CLOSED.clear()
    ui._ALBUM_FLUSHING.clear()
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press("➕ Загрузить")
    assert "Отправьте фото или видео" in env.text()
    cast(Any, env.client.bot).delete_message.reset_mock()
    return env, items


async def test_items_list_and_approve_flow() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    assert "Товары позиции" in env.text()
    await env.press(".*photo.*", regex=True)
    assert "Товар позиции" in env.text()
    # task-01b п.6: the plain card has no approve button - the queue decides.
    assert not any("Одобрить" in label for label in env.buttons())
    await env.press("В меню")
    await env.press("Магазины")
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press(".*Одобрения.*", regex=True)
    await env.press(".*photo.*", regex=True)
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
    assert "Товар не найден" in env.text()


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
    await env.press("📌 Закрепить")
    assert "Нет доступа." in env.text()
    assert not any("Одобрить" in label for label in env.buttons())


async def test_pending_queue_opens_from_catalog() -> None:
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    env = _env(tenant, catalog, items)
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press(".*Одобрения.*", regex=True)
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
    bot.download = AsyncMock(side_effect=_fake_download)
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
    assert "Товар позиции" in env.text()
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
    await env.press("📌 Закрепить")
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
    await env.press(".*Одобрения.*", regex=True)
    await env.press(".*photo.*", regex=True)
    await env.press("Одобрить")
    assert "Одобрения" in env.text()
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
    await env.press(".*Управление.*", regex=True)
    await env.press("Настройки")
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
    await env.press(".*Управление.*", regex=True)
    await env.press("Настройки")
    await env.press("📋 Текущие значения")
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
    # task-01b п.6: the plain card has no reject button - the queue decides.
    assert not any("Отклонить" in label for label in env.buttons())
    await env.press("В меню")
    await env.press("Магазины")
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press(".*Одобрения.*", regex=True)
    await env.press(".*photo.*", regex=True)
    await env.press("Отклонить")
    assert unit.id not in items.units
    assert "Одобрения" in env.text()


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
    await env.press(".*Управление.*", regex=True)
    await env.press("Настройки")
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


class _ClosedManager(SimpleNamespace):
    """A ``ManagerImpl`` after ``close_manager()``: ``middleware_data`` is gone (aiogram-dialog
    2.6, ``manager.py:621-627``) - what the old background flush ran into (F7)."""

    @property
    def middleware_data(self) -> dict[str, Any]:
        raise AttributeError("'ManagerImpl' object has no attribute '_data'")


async def test_album_flush_closed_manager_is_logged_and_notified() -> None:
    """F7 regression through the REAL ``mutate -> resolve``: a manager closed behind the
    flush's back surfaces as an error log + a notice - never a silent task death."""
    from app.modules.catalog.presentation.tg_master import items as ui

    ui._ALBUMS.clear()
    ui._ALBUM_CLOSED.clear()
    tenant = _tenant("Shop", "shop-1")
    items = FakeItems(tenant.id)
    manager = _ClosedManager(dialog_data={})
    entry = {"parts": [ui._Part(1, "f1", "photo", 1024)], "ctx": (1, tenant.id, uuid4())}
    with capture_logs() as logs:
        await ui._flush_album(cast(Any, manager), AsyncMock(), (1, "g-closed"), entry)
    assert items.uploads == []  # nothing uploaded
    failed = [log for log in logs if log.get("event") == "catalog_album_flush_failed"]
    assert failed and failed[0].get("exc_info")  # logged with the stack, not swallowed
    assert manager.dialog_data.get(NOTICE_KEY)  # the user is told
    assert (1, "g-closed") in ui._ALBUM_CLOSED and (1, "g-closed") not in ui._ALBUMS
    ui._ALBUM_CLOSED.clear()


async def test_album_flush_stale_context_is_a_warning() -> None:
    """The upload commits but the window is gone (``UnknownIntent`` on ``switch_to``): a
    warning, the unit exists, no crash - through the real ``mutate -> resolve``."""
    from aiogram_dialog.api.exceptions import UnknownIntent

    from app.modules.catalog.presentation.tg_master import items as ui

    ui._ALBUMS.clear()
    ui._ALBUM_CLOSED.clear()
    tenant = _tenant("Shop", "shop-1")
    items = FakeItems(tenant.id)
    manager = SimpleNamespace(
        middleware_data={CONTAINER_NAME: FakeContainer({CatalogItemsService: items})},
        dialog_data={},
        switch_to=AsyncMock(side_effect=UnknownIntent()),
    )
    entry = {
        "parts": [ui._Part(1, "f1", "photo", 1024), ui._Part(2, "f2", "photo", 1024)],
        "ctx": (1, tenant.id, uuid4()),
    }
    with capture_logs() as logs:
        await ui._flush_album(cast(Any, manager), AsyncMock(), (1, "g-stale"), entry)
    assert len(items.uploads) == 1 and len(items.uploads[0][3]) == 2
    assert [log for log in logs if log.get("event") == "catalog_album_flush_stale_context"]
    assert (1, "g-stale") in ui._ALBUM_CLOSED
    ui._ALBUM_CLOSED.clear()


async def test_album_three_photos_become_one_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    """S9 / R24: an album of 3 photos -> ONE unit with 3 files in the album order (the owner
    handler flushes inside its own update - the real ``mutate -> resolve`` path, no
    ``create_task``)."""
    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    owner = await _owner_starts_waiting(env, clock, 501, media_group_id="g3")
    await asyncio.gather(
        _send_part(env, 502, media_group_id="g3"), _send_part(env, 503, media_group_id="g3")
    )
    clock.release()
    await owner
    assert len(items.uploads) == 1
    files = items.uploads[0][3]
    assert [kind for _, kind in files] == ["photo", "photo", "photo"]
    assert [data for data, _ in files] == [b"img:f501", b"img:f502", b"img:f503"]  # album order
    assert next(iter(items.units.values())).media_type == "media_group"
    assert "Отправьте фото или видео" not in env.text()  # switched to the list


async def test_album_two_photos_and_video_become_one_mixed_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    owner = await _owner_starts_waiting(env, clock, 601, media_group_id="g-mixed")
    await asyncio.gather(
        _send_part(env, 602, media_group_id="g-mixed", kind="video"),
        _send_part(env, 603, media_group_id="g-mixed"),
    )
    clock.release()
    await owner
    assert len(items.uploads) == 1
    assert [kind for _, kind in items.uploads[0][3]] == ["photo", "video", "photo"]
    assert next(iter(items.units.values())).media_type == "mixed"


async def test_album_slow_download_does_not_cut_album(monkeypatch: pytest.MonkeyPatch) -> None:
    """R25: the parts are downloaded at the flush (the virtual clock makes the wait window
    irrelevant here), so downloads slower than the quiet window do not cut the album. The
    F7/F8 proof - a slow delete/context load with concurrent parts - is
    ``test_album_survives_slow_delete_and_slow_context_load``."""
    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)

    async def slow_download(file_id: str, destination: Any = None, **_: Any) -> Any:
        await asyncio.sleep(0.2)  # a LATENCY of the flush, not a window: nothing races it
        return await _fake_download(file_id, destination)

    cast(Any, env.client.bot).download = AsyncMock(side_effect=slow_download)
    owner = await _owner_starts_waiting(env, clock, 801, media_group_id="g-slow-dl")
    await asyncio.gather(
        _send_part(env, 802, media_group_id="g-slow-dl"),
        _send_part(env, 803, media_group_id="g-slow-dl"),
    )
    clock.release()
    await owner
    assert len(items.uploads) == 1 and len(items.uploads[0][3]) == 3


async def test_album_cap_flushes_what_arrived_in_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """R24: a group whose parts keep trickling in (one more part at the end of every wait
    step, each inside the quiet window) is flushed at ``ALBUM_MAX_SECONDS`` with what has
    arrived - the owner never waits for the whole trickle. Virtual clock with the production
    windows (1 s / 5 s): 1 + 5 parts. The trickle is appended directly (the middleware's
    consumption of real updates is covered by the other album tests)."""
    from app.modules.catalog.presentation.tg_master import items as ui

    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    owner = await _owner_starts_waiting(env, clock, 901, media_group_id="g-cap")
    key = (env.client.chat.id, "g-cap")
    trickle: list[int] = []

    def new_part() -> None:
        n = 902 + len(trickle)
        trickle.append(n)
        assert ui._album_append(key, ui._Part(n, f"f{n}", "photo", 1024)) is not None

    clock.on_pause = new_part
    clock.release()
    await owner
    expected = 1 + int(ui.ALBUM_MAX_SECONDS // ui.ALBUM_DELAY_SECONDS)
    assert len(trickle) == expected - 1
    assert len(items.uploads) == 1 and len(items.uploads[0][3]) == expected
    assert key in ui._ALBUM_CLOSED


async def test_album_late_part_after_flush_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    owner = await _owner_starts_waiting(env, clock, 951, media_group_id="g-late")
    await _send_part(env, 952, media_group_id="g-late")  # inside the window: buffered
    clock.release()
    await owner
    assert len(items.uploads) == 1 and len(items.uploads[0][3]) == 2
    await _send_part(env, 953, media_group_id="g-late")  # the group is closed: no new unit
    assert len(items.uploads) == 1


async def test_cleanup_hook_never_evicts_live_album_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Should-fix «не выселять живого владельца»: the cleanup hooks drop only STALE buffers.
    A buffer whose owner is still waiting survives («Назад»/``/start`` run after its flush
    in production anyway - the isolation lock): the album is uploaded, never lost silently.
    The hooks are called directly here to prove the owner's resilience."""
    from app.modules.catalog.presentation.tg_master import items as ui

    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    owner = await _owner_starts_waiting(env, clock, 851, media_group_id="g-live")
    await _send_part(env, 852, media_group_id="g-live")
    monkeypatch.setattr(ui, "_delete_preview", AsyncMock())
    manager = SimpleNamespace(
        middleware_data={"bot": AsyncMock(), "event_chat": SimpleNamespace(id=env.client.chat.id)}
    )
    await ui._drop_preview_and_timers(cast(Any, manager))  # back/cancel/upload-nav hook
    await ui._reset_item_previews(cast(Any, manager))  # /start RESET_STACK hook
    assert (env.client.chat.id, "g-live") in ui._ALBUMS  # the live owner was NOT evicted
    clock.release()
    await owner
    assert len(items.uploads) == 1 and len(items.uploads[0][3]) == 2  # the album is safe
    assert not ui._ALBUMS


async def test_cleanup_hook_drops_only_stale_album_buffers(monkeypatch: pytest.MonkeyPatch) -> None:
    """A buffer without a live owner (older than the wait cap) is dropped by the hooks; a
    live one - a waiting owner or a flush in progress - keeps the chat "live". Real clock
    here: the entries carry real ``first`` timestamps."""
    from app.modules.catalog.presentation.tg_master import items as ui

    ui._ALBUMS.clear()
    now = time.monotonic()
    ui._ALBUMS[(7, "g-stale")] = {"parts": [], "ts": 0.0, "first": 0.0}
    ui._ALBUMS[(7, "g-live")] = {"parts": [], "ts": now, "first": now}
    monkeypatch.setattr(ui, "_delete_preview", AsyncMock())
    manager = SimpleNamespace(middleware_data={"event_chat": SimpleNamespace(id=7)})
    await ui._drop_preview_and_timers(cast(Any, manager))
    assert (7, "g-stale") not in ui._ALBUMS and (7, "g-live") in ui._ALBUMS
    assert ui._album_live_in_chat(7)
    ui._ALBUMS.pop((7, "g-live"))
    assert not ui._album_live_in_chat(7)
    ui._ALBUM_FLUSHING.add(7)  # a flush in progress keeps the chat "live" too
    assert ui._album_live_in_chat(7)
    ui._ALBUM_FLUSHING.discard(7)


async def test_album_owner_without_access_closes_its_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner bails out before the flush (no access to the tenant): its group is closed,
    so the parts still coming are consumed instead of swelling a dead buffer; the user
    sees the refusal notice. No wait is involved (the owner never reaches it)."""
    from app.modules.catalog.presentation.tg_master import items as ui

    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    monkeypatch.setattr(ui, "load_tenant", AsyncMock(return_value=None))
    await asyncio.gather(
        _send_part(env, 861, media_group_id="g-denied"),
        _send_part(env, 862, media_group_id="g-denied"),
    )
    await _send_part(env, 863, media_group_id="g-denied")  # a later part: consumed (closed)
    key = (env.client.chat.id, "g-denied")
    assert key not in ui._ALBUMS and key in ui._ALBUM_CLOSED
    assert items.uploads == []
    assert not env.text().startswith("Отправьте")  # the refusal notice precedes the prompt


async def test_second_album_during_live_album_is_left_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new album sent while the chat's album is still being collected is NOT captured: its
    first part would queue behind the owner on the isolation lock and land in the list
    window - lost silently. It stays in the chat (not deleted, not buffered) for a resend."""
    from app.modules.catalog.presentation.tg_master import items as ui

    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    deleted = _patch_delete(monkeypatch)
    owner = await _owner_starts_waiting(env, clock, 871, media_group_id="g-first")
    await _send_part(env, 872, media_group_id="g-first")
    await _send_part(env, 873, media_group_id="g-second")  # another album, same chat
    assert (env.client.chat.id, "g-second") not in ui._ALBUMS
    clock.release()
    await owner
    assert len(items.uploads) == 1 and len(items.uploads[0][3]) == 2
    assert sorted(deleted) == [871, 872]  # the second album stays in the chat


async def test_album_download_failure_refuses_whole_album(monkeypatch: pytest.MonkeyPatch) -> None:
    """One failed part refuses the whole album with a notice (no half-album unit)."""
    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    calls = 0

    async def flaky(file_id: str, destination: Any = None, **_: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise TelegramAPIError(cast(Any, SimpleNamespace()), "download failed")
        return await _fake_download(file_id, destination)

    cast(Any, env.client.bot).download = AsyncMock(side_effect=flaky)
    owner = await _owner_starts_waiting(env, clock, 971, media_group_id="g-dl")
    await _send_part(env, 972, media_group_id="g-dl")
    clock.release()
    await owner
    assert items.uploads == []
    assert "Не удалось скачать альбом" in env.text()
    assert "Отправьте фото или видео товара" in env.text()  # the upload window stays


async def test_album_service_refusal_shows_notice_and_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    items.error = EntityNotFoundError("Product not found", code="product_not_found")
    owner = await _owner_starts_waiting(env, clock, 981, media_group_id="g-svc")
    await _send_part(env, 982, media_group_id="g-svc")
    env.messages.show_modes = []  # B2: the notice re-sends the window below the user's message
    from aiogram_dialog import ShowMode

    clock.release()
    await owner
    assert items.uploads == []
    assert not env.text().startswith("Отправьте")  # the refusal notice precedes the prompt
    assert "Отправьте фото или видео товара" in env.text()
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND


async def test_album_unexpected_failure_is_logged_and_notified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R24: any exception of the flush path -> ``catalog_album_flush_failed`` + a notice."""
    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    items.error = RuntimeError("storage down")
    owner = await _owner_starts_waiting(env, clock, 991, media_group_id="g-boom")
    await _send_part(env, 992, media_group_id="g-boom")
    env.messages.show_modes = []  # B2: the notice re-sends the window below the user's message
    from aiogram_dialog import ShowMode

    with capture_logs() as logs:
        clock.release()
        await owner
    failed = [log for log in logs if log.get("event") == "catalog_album_flush_failed"]
    assert failed and failed[0].get("exc_info")
    assert "Не удалось загрузить альбом" in env.text()
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND


async def test_shop_settings_show_pending_approval_count() -> None:
    """F11 / R26: «Ожидает одобрения: N» in the shop settings while units await approval;
    hidden at 0 (published units never count)."""
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    env = Env(
        _manage_snapshot(tenant), tenants=[tenant], catalog_service=catalog, items_service=items
    )
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press(".*Управление.*", regex=True)
    await env.press("Настройки")
    assert "Настройки магазина" in env.text() and "Ожидает одобрения" not in env.text()
    items.units[uuid4()] = _unit(tenant.id, product.id)  # «🕓»: uploaded under moderation
    items.units[uuid4()] = _unit(tenant.id, product.id, is_published=True)
    await env.press("Назад")  # settings -> «⚙️ Управление» (review F10)
    await env.press("Настройки")
    assert "Ожидает одобрения: 1" in env.text()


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
    wrappers over _drop_preview_and_timers - the same preview + album buffer drop."""
    from app.modules.catalog.presentation.tg_master import items as ui

    async def _check(hook: Any, *, with_event: bool) -> None:
        ui._ALBUMS.clear()
        dropped: list[Any] = []
        manager = SimpleNamespace(middleware_data={"event_chat": SimpleNamespace(id=1)})
        ui._ALBUMS[(1, "g-shared")] = {
            "parts": [("f1", "photo")],
            "ctx": (1, uuid4(), uuid4()),
            "ts": 0.0,
            "first": 0.0,
        }

        async def _drop(m: Any) -> None:
            dropped.append(m)

        monkeypatch.setattr(ui, "_delete_preview", _drop)
        if with_event:
            await hook(None, manager)
        else:
            await hook(manager)
        assert dropped == [manager]  # preview dropped
        assert (1, "g-shared") not in ui._ALBUMS  # the chat's album buffer dropped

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
    assert "Отправьте фото или видео товара" in env.text()  # the same window
    assert env.buttons().count("⬅️ Назад") == 1 and "🏠 В меню" in env.buttons()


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


async def test_album_survives_slow_delete_and_slow_context_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TP-1 regression (review x2): with a 0.3 s ``Message.delete`` and a 0.3 s slower
    ``load_tenant`` the 9fdca05 middleware let part 2 into the dialog (no buffer yet) where
    it queued on the isolation lock behind the owner -> ONE part was flushed, the rest were
    lost. Now the middleware buffers EVERY part and only the owner enters the window. The
    0.3 s stay real ON PURPOSE (they are the latency under test); the owner's wait itself is
    virtual, so the outcome does not depend on the CPU load: parts 2-3 are fed concurrently
    as soon as the owner's (slow) delete has started - which is after its buffer exists."""
    from app.modules.catalog.presentation.tg_master import items as ui
    from app.modules.iam.presentation.tg_master import common as iam_common

    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    first_delete = asyncio.Event()
    deleted = _patch_delete(monkeypatch, delay=0.3, first=first_delete)
    real_load = iam_common.load_tenant  # items.py imports it by name

    async def slow_load(manager: Any, tenant_id: Any) -> Any:
        await asyncio.sleep(0.3)
        return await real_load(manager, tenant_id)

    monkeypatch.setattr(ui, "load_tenant", slow_load)
    owner = _send_part(env, 521, media_group_id="g-slow")
    await first_delete.wait()  # the owner's delete started: its buffer exists
    await asyncio.gather(
        _send_part(env, 522, media_group_id="g-slow"), _send_part(env, 523, media_group_id="g-slow")
    )
    clock.release()
    await owner
    assert len(items.uploads) == 1  # ONE unit, nothing lost
    files = items.uploads[0][3]
    assert [data for data, _ in files] == [b"img:f521", b"img:f522", b"img:f523"]  # album order
    assert sorted(deleted) == [521, 522, 523]  # every part removed from the chat


async def test_album_oversized_part_refuses_whole_album(monkeypatch: pytest.MonkeyPatch) -> None:
    """TP-2: a part over the limit (Telegram ``file_size`` 11 MB) refuses the WHOLE album -
    never a unit with N-1 files; nothing is downloaded, the notice names the reason."""
    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    cast(Any, env.client.bot).download = AsyncMock(side_effect=AssertionError("no download"))
    owner = await _owner_starts_waiting(
        env, clock, 571, media_group_id="g-big", file_size=11 * 1024 * 1024
    )
    await asyncio.gather(
        _send_part(env, 572, media_group_id="g-big"), _send_part(env, 573, media_group_id="g-big")
    )
    clock.release()
    await owner
    assert items.uploads == []
    cast(Any, env.client.bot).download.assert_not_awaited()
    assert "Файл слишком большой" in env.text()
    assert "Отправьте фото или видео товара" in env.text()  # the upload window stays


async def test_album_late_part_of_closed_group_is_deleted_and_consumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TP-3: a part of an already flushed group is deleted AND consumed by the middleware -
    it never reaches the list window (no stray notice, no second unit). Explicit sequence
    instead of a race: both parts are delivered inside the (virtual) window, the flush and
    the closing of the group are awaited, only then the late part is fed."""
    from app.modules.catalog.presentation.tg_master import items as ui

    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    deleted = _patch_delete(monkeypatch)
    owner = await _owner_starts_waiting(env, clock, 961, media_group_id="g-closed")
    await _send_part(env, 962, media_group_id="g-closed")  # inside the window -> buffered
    clock.release()
    await owner
    assert len(items.uploads) == 1 and len(items.uploads[0][3]) == 2
    assert (env.client.chat.id, "g-closed") in ui._ALBUM_CLOSED
    before = env.text()
    await _send_part(env, 963, media_group_id="g-closed")  # late: deleted AND consumed
    assert len(items.uploads) == 1
    assert sorted(deleted) == [961, 962, 963]
    assert env.text() == before  # consumed: the window is not touched


async def test_shop_settings_hide_pending_count_without_stock_manage() -> None:
    """TP-4: no ``stock.manage`` -> ``count_pending`` refuses (DomainError) and the
    «Ожидает одобрения» line is hidden even though units await approval."""
    tenant = _tenant("Shop", "shop-1")
    manage = _manage_snapshot(tenant)
    snapshot = replace(
        manage, role_permissions={**manage.role_permissions, "stock.manage": frozenset()}
    )
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    items.units[uuid4()] = _unit(tenant.id, product.id)  # awaits approval
    items.pending_error = PermissionDeniedError("Forbidden", code="forbidden")
    env = Env(snapshot, tenants=[tenant], catalog_service=catalog, items_service=items)
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press(".*Управление.*", regex=True)
    await env.press("Настройки")
    assert "Настройки магазина" in env.text() and "Ожидает одобрения" not in env.text()


async def test_upload_window_rejection_is_logged_with_its_reason() -> None:
    """F9: every refusal of ``on_media`` is one ``catalog_item_upload_rejected`` event with the
    reason, the content type and the announced file size; the window stays open with the notice."""
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press("➕ Загрузить")
    from app.modules.catalog.presentation.tg_master import items as ui

    with patch.object(ui, "_log") as log, patch.object(ui, "_album_append") as append:
        await env.send("просто текст")
    append.assert_not_called()
    assert "Нужно фото или видео." in env.text()
    log.info.assert_called_once()
    assert log.info.call_args.args[0] == "catalog_item_upload_rejected"
    kwargs = log.info.call_args.kwargs
    assert kwargs["reason"] == "unsupported_content_type"
    assert kwargs["content_type"] == "text" and kwargs["file_size"] is None
    assert kwargs["tenant_id"] == str(tenant.id)


async def test_upload_single_and_album_use_delete_and_send_show_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F30: successful uploads re-send the list window at the bottom (DELETE_AND_SEND)."""
    from aiogram_dialog import ShowMode

    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press("➕ Загрузить")
    env.messages.show_modes = []
    await _send_part(env, 901, media_group_id=None)
    assert len(items.uploads) == 1
    assert "Товары позиции" in env.text()
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND

    clock = _VirtualAlbumClock()
    env_alb, items_alb = await _open_upload(monkeypatch, clock)
    env_alb.messages.show_modes = []
    owner = await _owner_starts_waiting(env_alb, clock, 911, media_group_id="g-f30")
    await _send_part(env_alb, 912, media_group_id="g-f30")
    clock.release()
    await owner
    assert len(items_alb.uploads) == 1 and len(items_alb.uploads[0][3]) == 2
    assert "Товары позиции" in env_alb.text()
    assert (env_alb.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND


async def test_upload_rejections_use_delete_and_send_show_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F30: every F9 rejection re-sends the upload window below the user's message."""
    from aiogram.exceptions import TelegramBadRequest
    from aiogram_dialog import ShowMode

    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    env = _env(tenant, catalog, items)
    await _open_items(env, tenant, product)
    await env.press("➕ Загрузить")

    # 1. unsupported_content_type
    env.messages.show_modes = []
    await env.send("просто текст")
    assert "Нужно фото или видео." in env.text()
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND

    # 2. file_size_over_limit (announced)
    env.messages.show_modes = []
    await _send_part(env, 921, media_group_id=None, file_size=11 * 1024 * 1024)
    assert "Файл слишком большой" in env.text()
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND

    # 3. download_failed
    env.messages.show_modes = []
    cast(Any, env.client.bot).download = AsyncMock(
        side_effect=TelegramBadRequest(cast(Any, SimpleNamespace()), "Bad Request: file is too big")
    )
    await _send_part(env, 922, media_group_id=None)
    assert "Не удалось скачать файл" in env.text()
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND

    # 4. downloaded_size_over_limit
    async def _big_download(file_id: str, destination: Any = None, **kwargs: Any) -> Any:
        destination.write(b"x" * (11 * 1024 * 1024))
        return destination

    env.messages.show_modes = []
    cast(Any, env.client.bot).download = AsyncMock(side_effect=_big_download)
    await _send_part(env, 923, media_group_id=None, file_size=1024)
    assert "Файл слишком большой" in env.text()
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND

    # 5. album problem (oversized part in album)
    clock = _VirtualAlbumClock()
    env_alb, items_alb = await _open_upload(monkeypatch, clock)
    env_alb.messages.show_modes = []
    owner = await _owner_starts_waiting(
        env_alb, clock, 931, media_group_id="g-f30-err", file_size=11 * 1024 * 1024
    )
    await _send_part(env_alb, 932, media_group_id="g-f30-err")
    clock.release()
    await owner
    assert items_alb.uploads == []
    assert "Файл слишком большой" in env_alb.text()
    assert (env_alb.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND


async def test_album_of_unsupported_content_is_rejected_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2: an album of documents (``media_group_id`` set, no photo/video). The FIRST part
    reaches the upload window for ONE rejection (notice + DELETE_AND_SEND re-send); the
    group is closed at once, so the second part is deleted and consumed by the middleware -
    never N popups and N re-sent windows."""
    from aiogram_dialog import ShowMode

    from app.modules.catalog.presentation.tg_master import items as ui

    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    deleted = _patch_delete(monkeypatch)
    env.messages.show_modes = []
    await _send_part(env, 1201, media_group_id="g-docs", kind="document")
    before = env.text()
    assert "Нужно фото или видео." in before and "Отправьте фото или видео товара" in before
    assert items.uploads == []
    assert len(env.messages.show_modes or []) == 1
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND
    assert (env.client.chat.id, "g-docs") in ui._ALBUM_CLOSED
    await _send_part(env, 1202, media_group_id="g-docs", kind="document")  # consumed
    assert sorted(deleted) == [1202]
    assert env.text() == before  # the window is not touched again
    assert len(env.messages.show_modes or []) == 1


_REAL_GET_DATA = MemoryStorage.get_data


async def _wait_for_predicate(predicate: Callable[[], bool], *, tries: int = 50) -> None:
    """Let the loop run until ``predicate()`` is true (bounded), e.g. until a concurrent
    update has parked on an awaited future."""
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


async def _yielding_get_data(self: MemoryStorage, key: Any) -> dict[str, Any]:
    """``MemoryStorage.get_data`` that yields to the loop first (``RedisStorage`` in
    production): concurrent album parts interleave inside the stack read of the middleware.
    Patched onto the class - the dialog stack of the open window stays in the instance."""
    await asyncio.sleep(0)
    return await _REAL_GET_DATA(self, key)


async def test_album_of_unsupported_content_concurrent_parts_rejected_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2 race: two document parts of one group processed CONCURRENTLY (a storage that
    yields on every read). The key is claimed synchronously before the first await, so
    both parts read ONE verdict: exactly one rejection, one re-sent window; the second
    part is deleted and consumed, and the verdict registry is left empty."""
    from aiogram_dialog import ShowMode

    from app.modules.catalog.presentation.tg_master import items as ui

    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    deleted = _patch_delete(monkeypatch)
    monkeypatch.setattr(MemoryStorage, "get_data", _yielding_get_data)
    env.messages.show_modes = []
    await asyncio.gather(
        _send_part(env, 1301, media_group_id="g-race", kind="document"),
        _send_part(env, 1302, media_group_id="g-race", kind="document"),
    )
    assert "Нужно фото или видео." in env.text()
    assert "Отправьте фото или видео товара" in env.text()
    assert items.uploads == []
    assert len(env.messages.show_modes or []) == 1
    assert (env.messages.show_modes or [])[-1] == ShowMode.DELETE_AND_SEND
    assert len(deleted) == 1 and deleted[0] in (1301, 1302)  # the loser, deleted + consumed
    assert not ui._ALBUM_UNSUPPORTED  # the verdict never outlives its update
    assert (env.client.chat.id, "g-race") in ui._ALBUM_CLOSED


async def test_unsupported_claim_survives_a_cancelled_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Info-1: a WAITER of the shared verdict future is cancelled while awaiting it. The
    future is shielded, so it is not cancelled with the waiter: the claimant still resolves
    it and pops the key (no registry leak, no InvalidStateError), the group is closed, and
    a third document of the same group is consumed as a late part instead of hanging."""
    from app.modules.catalog.presentation.tg_master import items as ui

    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    deleted = _patch_delete(monkeypatch)
    monkeypatch.setattr(MemoryStorage, "get_data", _yielding_get_data)
    claimant = _send_part(env, 1401, media_group_id="g-cancel", kind="document")
    await asyncio.sleep(0)  # the claimant has claimed the key (synchronously) and yielded
    assert (env.client.chat.id, "g-cancel") in ui._ALBUM_UNSUPPORTED
    waiter = _send_part(env, 1402, media_group_id="g-cancel", kind="document")
    await _wait_for_predicate(lambda: getattr(waiter, "_fut_waiter", None) is not None)
    # The update runs in the task of ``feed_update`` (the dispatcher does not spawn one):
    # cancel the task that awaits the claim - ``asyncio.shield`` keeps the future alive.
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await claimant  # the claimant completes despite the cancelled waiter
    assert "Нужно фото или видео." in env.text()
    assert items.uploads == []
    assert not ui._ALBUM_UNSUPPORTED  # popped - no leak
    assert (env.client.chat.id, "g-cancel") in ui._ALBUM_CLOSED
    await _send_part(env, 1403, media_group_id="g-cancel", kind="document")  # a late part
    assert sorted(deleted) == [1403]  # deleted + consumed, no hang, no second popup
    assert "Нужно фото или видео." in env.text()


async def test_live_owner_reopens_group_closed_by_a_concurrent_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Info-2: a document closes the group in the gap between the photo owner's closed-check
    and its append. The owner's append re-opens its own group (``reopen=True``), the later
    photos keep buffering and the flush creates the unit from the photos. The exact
    middleware interleaving (two storage awaits apart) is hard to drive deterministically,
    so the gap is REPLAYED: ``_album_append`` is wrapped to close the group right before the
    real call - the very state a concurrent document's verdict would leave there."""
    from app.modules.catalog.presentation.tg_master import items as ui

    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    key = (env.client.chat.id, "g-mixed")
    real_append = ui._album_append
    gap_played: list[int] = []

    def _append_after_gap(k: tuple[int, str], part: Any, **kwargs: Any) -> Any:
        if k == key and not gap_played:  # the owner is between its closed-check and append
            gap_played.append(part.message_id)
            ui._close_album(k)
        return real_append(k, part, **kwargs)

    monkeypatch.setattr(ui, "_album_append", _append_after_gap)
    owner = await _owner_starts_waiting(env, clock, 1501, media_group_id="g-mixed")
    assert gap_played == [1501]  # the gap was hit by the owner
    assert key not in ui._ALBUM_CLOSED  # re-opened by the live owner
    assert key in ui._ALBUMS
    await _send_part(env, 1502, media_group_id="g-mixed")  # buffered, not dropped
    clock.release()
    await owner
    assert len(items.uploads) == 1 and len(items.uploads[0][3]) == 2  # the unit: both photos
    assert key in ui._ALBUM_CLOSED  # closed by the flush, as usual

    # the in-dialog fallback (no middleware claim) keeps the late-part hygiene unchanged
    ui._ALBUMS.pop(key, None)
    assert ui._album_append(key, ui._Part(1503, "f1503", "photo", 1024)) is None

    # the registries are module-level state - leave nothing behind for the next test
    ui._ALBUMS.clear()
    ui._ALBUM_CLOSED.clear()
    assert not ui._ALBUM_UNSUPPORTED
