"""URL-загрузка медиа для карточки товара и единиц product_items (task-01g п.3.1, решение А).

Контракт: в существующих окнах (фото товара ``CatalogSG.product_media``, загрузка единицы
``ItemsSG.upload``) текстовая ссылка http/https принимается тем же ``MessageInput``:
``MediaFetcher`` (схема/редиректы/размер/тип/magic) -> ``StorageService`` -> в БД только ключ.
Для товара — ``set_product_media(data, extension)``; для единицы — обычная ветка одиночного
файла (``upload_item`` с байтами, уже скачанными по ссылке; Telegram не запрашивается повторно).
Невалидная схема и ошибка загрузчика — notice без записи; прочий текст — прежний отказ.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest

from app.shared_kernel.domain.media_fetch import MediaError
from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_dialog_catalog import FakeCatalog, _product, _snapshot
from tests.unit.test_dialog_items import FakeItems, _open_items

pytestmark = pytest.mark.req("R-IV.1")


class _ProductMediaCatalog(FakeCatalog):
    """FakeCatalog + set_product_media recording the extension (task-01g URL path)."""

    def __init__(self, tenant_id: UUID) -> None:
        super().__init__(tenant_id)
        self.media_calls: list[tuple[UUID, str]] = []

    async def set_product_media(
        self, actor: int, tenant_id: UUID, product_id: UUID, *, data: bytes, extension: str = "jpg"
    ) -> Any:
        self._check(tenant_id)
        self.media_calls.append((product_id, extension))
        self.products[product_id].media = {"card_photo": f"catalog/{tenant_id}/x.{extension}"}
        return self.products[product_id]


async def _open_product_media(env: Env, tenant: Any, product: Any) -> None:
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press("Позиции")
    await env.press(f".*{product.name_i18n['ru']}.*", regex=True)
    await env.press("🖼 Медиа")


# --- карточка товара -------------------------------------------------------------------------


async def test_product_card_photo_by_url_is_stored_as_a_key() -> None:
    """URL -> MediaFetcher -> set_product_media(extension по magic); в БД только ключ."""
    tenant = _tenant("Shop", "shop-1")
    fake = _ProductMediaCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_product_media(env, tenant, product)
    await env.send("https://example.com/card.jpg")
    assert fake.media_calls == [(product.id, "jpg")]
    assert product.media["card_photo"].endswith(".jpg")


async def test_product_card_url_with_a_forbidden_scheme_is_refused() -> None:
    """ftp:// -> отказ media_url_scheme без скачивания и записи."""
    tenant = _tenant("Shop", "shop-1")
    fake = _ProductMediaCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_product_media(env, tenant, product)
    await env.send("ftp://example.com/card.jpg")
    assert fake.media_calls == [] and env.media_fetcher.fetched == []
    assert "http" in env.text()


async def test_product_card_url_fetcher_error_shows_a_notice() -> None:
    """Ошибка загрузчика (лимит/сеть) -> notice без записи."""
    tenant = _tenant("Shop", "shop-1")
    fake = _ProductMediaCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    env.media_fetcher.error = MediaError("too large", code="media_too_large")
    await _open_product_media(env, tenant, product)
    await env.send("https://example.com/big.jpg")
    assert fake.media_calls == []
    assert "большой" in env.text()


# --- единицы product_items -------------------------------------------------------------------


async def test_item_photo_by_url_uploads_one_unit() -> None:
    """URL в окне загрузки -> единица с media-ключом (видео/фото по content_type)."""
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=catalog, items_service=items)
    await _open_items(env, tenant, product)
    await env.press("➕ Загрузить")  # the upload window
    await env.send("https://example.com/unit.jpg")
    assert len(items.uploads) == 1
    assert items.uploads[0][3] == [(env.media_fetcher.result.data, "photo")]


async def test_item_url_with_a_forbidden_scheme_is_refused() -> None:
    """ftp:// -> отказ без записи единицы."""
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=catalog, items_service=items)
    await _open_items(env, tenant, product)
    await env.press("➕ Загрузить")  # the upload window
    await env.send("ftp://example.com/unit.jpg")
    assert items.uploads == [] and env.media_fetcher.fetched == []
    # a refused text input keeps the window open with the refusal notice
    assert "http" in env.text() or "Нужно" in env.text()


async def test_item_plain_text_is_still_refused_as_not_media() -> None:
    """Прочий текст (не URL) -> прежний отказ «Нужно фото или видео.»."""
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=catalog, items_service=items)
    await _open_items(env, tenant, product)
    await env.press("➕ Загрузить")  # the upload window
    await env.send("просто текст")
    assert items.uploads == []
    assert "Нужно фото или видео." in env.text()
