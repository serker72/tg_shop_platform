"""Фото подкатегории в карточке Master Bot и загрузка медиа по URL (task-01g, Этап A).

Контракт Этапа B (зафиксирован здесь):

* Карточка подкатегории (``CatalogSG.subcategory_card``): «📷 Фото» ``subcat_media`` и
  «🗑 Удалить фото» ``subcat_media_clear`` (``when="can_edit"`` → ``products.edit``);
  окно ``CatalogSG.subcategory_media`` принимает URL через ``TextInput`` ``subcat_media_url``
  (http/https) — бот скачивает (``MediaFetcher``), сохраняет через ``StorageService`` и
  вызывает ``CatalogService.set_subcategory_media(actor, tenant_id, subcategory_id, key=...)``.
* Удаление → ``clear_subcategory_media``; старый объект — best-effort delete.
* Для карточки товара и единицы — тот же URL-ввод (``media_url`` / ``item_media_url``):
  невалидная схема → notice с кодом ``media_url_scheme`` без вызова сервиса.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.shared_kernel.domain.media_fetch import MediaError
from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_dialog_catalog import FakeCatalog, _row, _snapshot

pytestmark = pytest.mark.req("R-IV.1")


class MediaCatalog(FakeCatalog):
    def __init__(self, tenant_id: UUID, storage: Any | None = None) -> None:
        super().__init__(tenant_id)
        self.media_calls: list[tuple[str, UUID, str | None]] = []
        self.storage = storage  # best-effort delete of the previous object

    async def get_subcategory(self, actor: int, tenant_id: UUID, subcategory_id: UUID) -> Any:
        self._check(tenant_id)
        return self.subcategories[subcategory_id]

    async def set_subcategory_media(
        self,
        actor: int,
        tenant_id: UUID,
        subcategory_id: UUID,
        *,
        data: bytes,
        extension: str = "jpg",
    ) -> Any:
        self._check(tenant_id)
        key = f"catalog/subcategories/{tenant_id}/{uuid4().hex}.{extension}"
        if self.storage is not None:
            await self.storage.save(key, data)
        self.media_calls.append(("set", subcategory_id, key))
        self.subcategories[subcategory_id].media = {"card_photo": key}
        return self.subcategories[subcategory_id]

    async def clear_subcategory_media(
        self, actor: int, tenant_id: UUID, subcategory_id: UUID
    ) -> Any:
        self._check(tenant_id)
        self.media_calls.append(("clear", subcategory_id, None))
        old = self.subcategories[subcategory_id].media.get("card_photo")
        self.subcategories[subcategory_id].media = {}
        if old and self.storage is not None:
            await self.storage.delete(old)
        return self.subcategories[subcategory_id]


def _scene() -> tuple[Env, Any, MediaCatalog, Any]:
    tenant = _tenant("Shop", "shop-1")
    fake = MediaCatalog(tenant.id)
    sc = _row(tenant.id, name_i18n={"ru": "Фэнтези"}, media={})
    fake.subcategories[sc.id] = sc
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    fake.storage = env.storage
    return env, tenant, fake, sc


async def _open_subcategory_card(env: Env, tenant: Any, sc: Any) -> None:
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press("Подкатегории")
    await env.press(f".*{sc.name_i18n['ru']}.*", regex=True)


async def test_subcategory_card_media_buttons_need_products_edit() -> None:
    """1.2: без ``products.edit`` кнопок «📷 Фото»/«🗑 Удалить фото» нет."""
    tenant = _tenant("Shop", "shop-1")
    fake = MediaCatalog(tenant.id)
    sc = _row(
        tenant.id, name_i18n={"ru": "Фэнтези"}, media={"card_photo": "catalog/subcategories/x.jpg"}
    )
    fake.subcategories[sc.id] = sc
    snapshot = replace(
        _snapshot(tenant),
        role_permissions={
            k: v for k, v in _snapshot(tenant).role_permissions.items() if k != "products.edit"
        },
    )
    env = Env(snapshot, tenants=[tenant], catalog_service=fake)
    fake.storage = env.storage
    await _open_subcategory_card(env, tenant, sc)
    assert not any(label in ("📷 Фото", "🗑 Удалить фото") for label in env.buttons())


async def test_subcategory_photo_by_url_is_stored_as_a_key() -> None:
    """1.1/1.2/3.3: URL → скачивание → StorageService → в БД только ключ."""
    env, tenant, fake, sc = _scene()
    await _open_subcategory_card(env, tenant, sc)
    await env.press("📷 Фото")
    await env.send("https://example.com/sub.jpg")
    assert len(fake.media_calls) == 1 and fake.media_calls[0][0] == "set"
    key = fake.media_calls[0][2] or ""
    assert key.startswith("catalog/subcategories/") and key.endswith(".jpg")
    assert env.storage.saved == [key]


async def test_subcategory_photo_url_with_a_forbidden_scheme_is_refused() -> None:
    """3.2: ftp/file → отказ ``media_url_scheme`` без скачивания и записи."""
    env, tenant, fake, sc = _scene()
    await _open_subcategory_card(env, tenant, sc)
    await env.press("📷 Фото")
    await env.send("ftp://example.com/sub.jpg")
    assert fake.media_calls == [] and env.storage.saved == []
    assert env.media_fetcher.fetched == []  # refused before any network call
    # a text input shows the notice IN the window (no callback alert for typed text)
    assert "http" in env.text()


async def test_subcategory_photo_clear_removes_the_key() -> None:
    """1.2: «Удалить фото» → ``clear_subcategory_media``; старый объект — best-effort delete."""
    env, tenant, fake, sc = _scene()
    sc.media = {"card_photo": "catalog/subcategories/old.jpg"}
    await _open_subcategory_card(env, tenant, sc)
    await env.press("🗑 Удалить фото")
    assert fake.media_calls == [("clear", sc.id, None)]
    assert "catalog/subcategories/old.jpg" in env.storage.deleted


async def test_media_fetcher_errors_are_shown_as_a_notice() -> None:
    """3.3: ошибка сети/лимита → понятный notice, без записи."""
    env, tenant, fake, sc = _scene()
    env.media_fetcher.error = MediaError("too large", code="media_too_large")
    await _open_subcategory_card(env, tenant, sc)
    await env.press("📷 Фото")
    await env.send("https://example.com/big.jpg")
    assert fake.media_calls == []
    assert "Не удалось скачать" in env.text() or "большой" in env.text()
