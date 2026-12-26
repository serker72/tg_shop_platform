"""UI tests of the catalog admin dialogs (task-05, R-III.1).

Drives the real dialogs through aiogram-dialog test_tools; the service is a fake that
enforces the tenant scope server-side (foreign ids raise, like the real service).
CheckedMessageManager asserts callback_data <= 64 bytes on every rendered keyboard;
forged callbacks rewrite the callback_data of a rendered button.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.modules.catalog.service import PlacementCopyResult
from app.modules.iam.snapshot import PermissionSnapshot
from app.shared_kernel.domain.exceptions import DomainError, EntityNotFoundError, ValidationError
from tests.unit._master_bot_env import Env, _tenant

pytestmark = pytest.mark.req("R-III.1")

CATALOG_SLUGS = ("products.view", "products.create", "products.edit", "products.delete")


def _snapshot(tenant: SimpleNamespace, *, catalog: bool = True) -> PermissionSnapshot:
    perms: dict[str, frozenset[str]] = {}
    if catalog:
        for slug in CATALOG_SLUGS:
            perms[slug] = frozenset({"admin"})
    return PermissionSnapshot(
        user_id=uuid4(), role_permissions=perms, tenants=frozenset({tenant.id})
    )


def _row(tenant_id: UUID, **kw: Any) -> SimpleNamespace:
    base = {
        "id": uuid4(),
        "tenant_id": tenant_id,
        "is_active": True,
        "is_deleted": False,
        "name_i18n": {"ru": "Имя"},
        "media": {},
    }
    base.update(kw)
    return SimpleNamespace(**base)


class FakeCatalog:
    """In-memory catalog service fake with the real service's tenant checks."""

    def __init__(self, tenant_id: UUID) -> None:
        self.tenant_id = tenant_id
        self.sections: dict[UUID, SimpleNamespace] = {}
        self.subcategories: dict[UUID, SimpleNamespace] = {}
        self.products: dict[UUID, SimpleNamespace] = {}
        self.placements: dict[UUID, SimpleNamespace] = {}
        self.bulk_calls: list[tuple[list[UUID], bool]] = []
        self.copy_calls: list[tuple[UUID, list[UUID]]] = []
        self.update_calls: list[dict[str, Any]] = []
        self.bulk_placement_calls: list[tuple[list[UUID], bool]] = []
        #: BF1: live pairs the fake reports as skipped by ``copy_placement``.
        self.copy_skipped = 0

    def _check(self, tenant_id: UUID) -> None:
        if tenant_id != self.tenant_id:
            raise EntityNotFoundError("Tenant not found", code="tenant_not_found")

    def _get(
        self, store: dict[UUID, SimpleNamespace], entity_id: UUID, code: str
    ) -> SimpleNamespace:
        entity = store.get(entity_id)
        if entity is None or entity.tenant_id != self.tenant_id:
            raise EntityNotFoundError("Not found", code=code)
        return entity

    async def shop_language(self, actor: int, tenant_id: UUID) -> str:
        self._check(tenant_id)
        return "ru"

    async def shop_currency(self, actor: int, tenant_id: UUID) -> str:
        """Currency of the shop (fix-wave III, task 2); the single-price fake overrides it."""
        self._check(tenant_id)
        return getattr(self, "currency", "RUB")

    async def list_sections(
        self,
        actor: int,
        tenant_id: UUID,
        *,
        query: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        exclude_id: UUID | None = None,
    ) -> SimpleNamespace:
        """Sections of the tenant; task-01f: optional server-side page / substring query."""
        self._check(tenant_id)
        rows = list(self.sections.values())
        if exclude_id is not None:
            rows = [s for s in rows if s.id != exclude_id]
        if query:
            needle = query.casefold()
            rows = [s for s in rows if needle in " ".join(s.name_i18n.values()).casefold()]
        if limit is None:
            return SimpleNamespace(rows=rows, truncated=False)
        window = rows[offset : offset + limit]
        return SimpleNamespace(rows=window, truncated=len(rows) > offset + limit, limit=limit)

    async def get_section(self, actor: int, tenant_id: UUID, section_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        return self._get(self.sections, section_id, "section_not_found")

    async def create_section(self, actor: int, tenant_id: UUID, *, name: str) -> SimpleNamespace:
        self._check(tenant_id)
        section = _row(tenant_id, name_i18n={"ru": name})
        self.sections[section.id] = section
        return section

    async def list_subcategories(self, actor: int, tenant_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        return SimpleNamespace(rows=list(self.subcategories.values()), truncated=False)

    async def list_products(self, actor: int, tenant_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        return SimpleNamespace(rows=list(self.products.values()), truncated=False)

    async def get_product(self, actor: int, tenant_id: UUID, product_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        return self._get(self.products, product_id, "product_not_found")

    async def list_placements(
        self, actor: int, tenant_id: UUID, product_id: UUID
    ) -> SimpleNamespace:
        self._check(tenant_id)
        rows = [p for p in self.placements.values() if p.product_id == product_id]
        return SimpleNamespace(rows=rows, truncated=False)

    async def list_subcategories_paged(
        self,
        actor: int,
        tenant_id: UUID,
        *,
        query: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        exclude_product_id: UUID | None = None,
    ) -> SimpleNamespace:
        """task-01g: server-side page of subcategories; placed ones of a product excluded."""
        self._check(tenant_id)
        rows = sorted(self.subcategories.values(), key=lambda s: s.name_i18n["ru"])
        if exclude_product_id is not None:
            placed = {sc for p, sc in self.placements.values() if False} if False else set()
            placed = {
                pl.subcategory_id
                for pl in getattr(self, "placement_links", [])
                if pl.product_id == exclude_product_id
            }
            rows = [s for s in rows if s.id not in placed]
        if limit is None:
            return SimpleNamespace(rows=rows, truncated=False, limit=0)
        window = rows[offset : offset + limit]
        return SimpleNamespace(rows=window, truncated=len(rows) > offset + limit, limit=limit)

    async def set_subcategory_media(
        self,
        actor: int,
        tenant_id: UUID,
        subcategory_id: UUID,
        *,
        data: bytes,
        extension: str = "jpg",
    ) -> SimpleNamespace:
        """task-01g: the service saves the object; the DB keeps the key only."""
        self._check(tenant_id)
        key = f"catalog/subcategories/{tenant_id}/{uuid4().hex}.{extension}"
        self.subcategories[subcategory_id].media = {"card_photo": key}
        return self.subcategories[subcategory_id]

    async def clear_subcategory_media(
        self, actor: int, tenant_id: UUID, subcategory_id: UUID
    ) -> SimpleNamespace:
        self._check(tenant_id)
        self.subcategories[subcategory_id].media = {}
        return self.subcategories[subcategory_id]

    async def add_placements(
        self, actor: int, tenant_id: UUID, product_id: UUID, subcategory_ids: list[UUID]
    ) -> list[SimpleNamespace]:
        self._check(tenant_id)
        if any(sc not in self.subcategories for sc in subcategory_ids):
            raise DomainError("Subcategory not found", code="subcategory_not_found")
        out = []
        for sc in dict.fromkeys(subcategory_ids):
            out.append(SimpleNamespace(product_id=product_id, subcategory_id=sc))
        return out

    async def list_categories(
        self, actor: int, tenant_id: UUID, *, section_id: UUID | None = None
    ) -> SimpleNamespace:
        self._check(tenant_id)
        return SimpleNamespace(rows=[], truncated=False)

    async def update_placement(
        self, actor: int, tenant_id: UUID, placement_id: UUID, **kw: Any
    ) -> SimpleNamespace:
        self._check(tenant_id)
        placement = self._get(self.placements, placement_id, "placement_not_found")
        self.update_calls.append(dict(kw))
        for field in ("rub", "usd", "eur"):
            if kw.get(f"clear_price_{field}"):
                setattr(placement, f"price_override_{field}", None)
            elif kw.get(f"price_{field}") is not None:
                setattr(placement, f"price_override_{field}", kw[f"price_{field}"])
        if kw.get("sort_order") is not None:
            placement.sort_order = kw["sort_order"]
        if "description" in kw:  # the real service: value -> default key, "" -> remove it
            data = dict(placement.description_override_i18n or {})
            if kw["description"]:
                data["ru"] = kw["description"]
            else:
                data.pop("ru", None)
            placement.description_override_i18n = data or None
        return placement

    async def bulk_set_placements_active(
        self, actor: int, tenant_id: UUID, placement_ids: list[UUID], *, flag: bool
    ) -> int:
        self._check(tenant_id)
        for pid in placement_ids:
            self._get(self.placements, pid, "placement_not_found")
        self.bulk_placement_calls.append((list(placement_ids), flag))
        return len(placement_ids)

    async def bulk_set_placement_prices(
        self, actor: int, tenant_id: UUID, placement_ids: list[UUID], **kw: Any
    ) -> int:
        self._check(tenant_id)
        for pid in placement_ids:
            self._get(self.placements, pid, "placement_not_found")
        return len(placement_ids)

    async def get_placement(
        self, actor: int, tenant_id: UUID, placement_id: UUID
    ) -> SimpleNamespace:
        self._check(tenant_id)
        return self._get(self.placements, placement_id, "placement_not_found")

    async def copy_placement(
        self, actor: int, tenant_id: UUID, placement_id: UUID, subcategory_ids: list[UUID]
    ) -> PlacementCopyResult:
        self._check(tenant_id)
        self._get(self.placements, placement_id, "placement_not_found")
        self.copy_calls.append((placement_id, list(subcategory_ids)))
        skipped = min(self.copy_skipped, len(subcategory_ids))
        return PlacementCopyResult(copied=len(subcategory_ids) - skipped, skipped=skipped)

    async def bulk_set_products_active(
        self, actor: int, tenant_id: UUID, product_ids: list[UUID], *, flag: bool
    ) -> int:
        self._check(tenant_id)
        for pid in product_ids:
            self._get(self.products, pid, "product_not_found")
        self.bulk_calls.append((list(product_ids), flag))
        return len(product_ids)


def _product(tenant_id: UUID, name: str) -> SimpleNamespace:
    return _row(
        tenant_id,
        name_i18n={"ru": name},
        description_i18n=None,
        media={},
        price_rub=Decimal("10"),
        price_usd=Decimal("1"),
        price_eur=Decimal("1"),
        is_unlimited=False,
    )


def _placement(tenant_id: UUID, product_id: UUID, subcategory_id: UUID) -> SimpleNamespace:
    return _row(
        tenant_id,
        product_id=product_id,
        subcategory_id=subcategory_id,
        price_override_rub=None,
        price_override_usd=None,
        price_override_eur=None,
        description_override_i18n=None,
        sort_order=0,
    )


async def _open_catalog(env: Env, tenant: SimpleNamespace) -> None:
    """Карточка магазина (task-01b: промежуточный экран «Каталог» удалён)."""
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)


async def test_product_card_has_single_back_button() -> None:
    """F1: «Назад» вынесен из Column в нижний Row [Назад][В меню] — без дубля."""
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    assert env.buttons().count("⬅️ Назад") == 1
    assert "🏠 В меню" in env.buttons()


async def test_catalog_button_hidden_without_products_view() -> None:
    tenant = _tenant("Shop", "shop-1")
    env = Env(
        _snapshot(tenant, catalog=False), tenants=[tenant], catalog_service=FakeCatalog(tenant.id)
    )
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    assert not any(
        "Позиции" in label for label in env.buttons()
    )  # task-01b: кнопки каталога в карточке


async def test_section_create_flow() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Разделы")
    await env.press("➕ Добавить")
    await env.send("Раздел 1")
    assert any("Раздел 1" in label for label in env.buttons())
    assert len(fake.sections) == 1


async def test_cp_back_returns_to_name_step() -> None:
    """task-03: «Назад» from the create-prices step returns to the name step, not the list."""
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press("➕ Добавить")
    assert "Введите название позиции" in env.text()
    await env.send("Новый товар")
    assert "Введите название позиции" not in env.text()  # advanced to the prices step
    await env.press("Назад")
    assert "Введите название позиции" in env.text()


async def test_forged_section_item_rejected() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    section = _row(tenant.id, name_i18n={"ru": "Раздел"})
    fake.sections[section.id] = section
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Разделы")
    await env.forge("sec_item", section.id.hex, uuid4().hex)
    assert "Раздел не найден" in env.text()


async def test_forged_product_item_rejected() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.forge("prod_item", product.id.hex, uuid4().hex)
    assert "Позиция не найдена" in env.text()


async def test_bulk_activate_flow() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press("Массово")
    await env.press(".*Товар.*", regex=True)
    await env.press("Активировать")
    assert fake.bulk_calls == [([product.id], True)]
    assert "Готово" in env.text()


async def test_copy_placement_flow() -> None:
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
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press(".*Source.*", regex=True)
    await env.press("📋 Копировать")
    await env.press(".*Target.*", regex=True)
    await env.press("📋 Копировать")
    assert fake.copy_calls == [(placement.id, [target.id])]


async def test_forged_placement_item_rejected() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    sc = _row(tenant.id, name_i18n={"ru": "Sub"})
    fake.subcategories[sc.id] = sc
    placement = _placement(tenant.id, product.id, sc.id)
    fake.placements[placement.id] = placement
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.forge("pl_item", placement.id.hex, uuid4().hex)
    assert "Размещение не найдено" in env.text()


async def test_forged_bulk_item_rejected() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press("Массово")
    await env.forge("bulk_item", product.id.hex, uuid4().hex)
    await env.press("Активировать")
    assert "не найден" in env.text()
    assert fake.bulk_calls == []


async def test_override_prices_flow() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    sc = _row(tenant.id, name_i18n={"ru": "Sub"})
    fake.subcategories[sc.id] = sc
    placement = _placement(tenant.id, product.id, sc.id)
    fake.placements[placement.id] = placement
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press(".*Sub.*", regex=True)
    await env.press("Цены")
    # the currency choice: three buttons, the current override per currency («—» = none)
    buttons = env.buttons()
    for code in ("RUB", "USD", "EUR"):
        assert sum(code in b for b in buttons) == 1, (code, buttons)
    assert env.text().count("—") == 3
    await env.press(".*USD.*", regex=True)
    assert "USD" in env.text() and "-" in env.text()
    await env.send("5")
    assert fake.update_calls
    call = fake.update_calls[-1]
    assert call["price_usd"] == Decimal("5")
    assert call.get("clear_price_usd") is None
    assert call.get("price_rub") is None and call.get("price_eur") is None
    # after an edit the admin is back in the override price list of the placement
    text = env.text()
    assert "Позиция: Товар" in text
    assert "Цены размещения (override). Выберите валюту" in text
    assert "USD: 5" in text
    assert "Размещение:" not in text


async def test_override_prices_dash_resets_only_the_chosen_currency() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    sc = _row(tenant.id, name_i18n={"ru": "Sub"})
    fake.subcategories[sc.id] = sc
    placement = _placement(tenant.id, product.id, sc.id)
    placement.price_override_eur = Decimal("7")
    fake.placements[placement.id] = placement
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press(".*Sub.*", regex=True)
    await env.press("Цены")
    await env.press(".*EUR.*", regex=True)
    await env.send("-")
    assert fake.update_calls == [{"clear_price_eur": True}]
    assert placement.price_override_eur is None
    text = env.text()
    assert "Позиция: Товар" in text
    assert "Цены размещения (override). Выберите валюту" in text
    assert "EUR: —" in text
    assert "Размещение:" not in text


async def test_placement_bulk_activate_flow() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    sc = _row(tenant.id, name_i18n={"ru": "Sub"})
    fake.subcategories[sc.id] = sc
    placement = _placement(tenant.id, product.id, sc.id)
    fake.placements[placement.id] = placement
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press("Массово")
    await env.press(".*Sub.*", regex=True)
    await env.press("Активировать")
    assert fake.bulk_placement_calls == [([placement.id], True)]


async def test_deny_after_open_hides_buttons() -> None:
    """Entity removed after the card was opened: the card re-renders denied, no crash,
    edit buttons hidden (when-flags), no empty-text keyboards."""
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    assert "Удалить" in env.buttons()
    del fake.products[product.id]  # entity gone while the card is open
    await env.press("♾ Бесконечный")  # handler fails, stays on card -> re-render denied
    assert "Нет доступа" in env.text()
    assert "Удалить" not in env.buttons()
    assert "Переименовать" not in env.buttons()


# --- BF1 -------------------------------------------------------------------------------


async def _open_placement_card(env: Env, fake: FakeCatalog, tenant: Any, placement: Any) -> None:
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press(".*Sub.*", regex=True)
    assert "Размещение: Sub" in env.text()
    assert fake.placements[placement.id] is placement


def _placement_scene() -> tuple[Any, FakeCatalog, Any]:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    sc = _row(tenant.id, name_i18n={"ru": "Sub"})
    fake.subcategories[sc.id] = sc
    placement = _placement(tenant.id, product.id, sc.id)
    fake.placements[placement.id] = placement
    return tenant, fake, placement


async def test_placement_description_dash_resets_override() -> None:
    """D3: «-» (trimmed) -> ``description=""`` (reset to the product description)."""
    tenant, fake, placement = _placement_scene()
    placement.description_override_i18n = {"ru": "Старое"}
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_placement_card(env, fake, tenant, placement)
    assert "Описание: Старое" in env.text()
    await env.press("Описание")
    assert "«-» или пусто — сброс к описанию позиции" in env.text()
    await env.send("  -  ")
    assert fake.update_calls == [{"description": ""}]
    assert "Размещение: Sub" in env.text()  # back on the card
    assert "Описание:" not in env.text()
    # an ordinary text is still trimmed and written as is
    await env.press("Описание")
    await env.send("  Новое  ")
    assert fake.update_calls[-1] == {"description": "Новое"}
    # should-7 / A6: spaces only -> "" -> reset as well (the prompt says «или пусто»)
    await env.press("Описание")
    await env.send("   ")
    assert fake.update_calls[-1] == {"description": ""}
    assert "Описание:" not in env.text()


async def test_placement_description_too_long_is_refused_in_the_window() -> None:
    """B6: the service limit (1024, the caption limit) is a notice; the input window stays."""
    tenant, fake, placement = _placement_scene()
    original = fake.update_placement

    async def refusing(*args: Any, **kw: Any) -> Any:
        raise ValidationError(
            "Placement description too long", code="invalid_placement_description"
        )

    fake.update_placement = refusing  # type: ignore[method-assign]
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_placement_card(env, fake, tenant, placement)
    await env.press("Описание")
    await env.send("я" * 1025)
    assert "Описание слишком длинное (до 1024 символов)." in env.text()
    assert "Введите описание размещения" in env.text()  # still the input window
    fake.update_placement = original  # type: ignore[method-assign]


async def test_placement_sort_order_flow() -> None:
    """D5: «Порядок: N» -> input window; a bad input keeps it, a valid one updates."""
    tenant, fake, placement = _placement_scene()
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_placement_card(env, fake, tenant, placement)
    await env.press("Порядок: 0")
    assert "Порядок сортировки размещения" in env.text()
    assert "Введите целое число от 0 до 1000000 (меньше — выше в списке):" in env.text()
    assert env.buttons().count("⬅️ Назад") == 1 and "🏠 В меню" in env.buttons()
    for bad in ("abc", "+5", "-1", "1000001", "  ", "1.5"):
        await env.send(bad)
        assert "Некорректный порядок: целое число от 0 до 1000000." in env.text()
        assert "Введите целое число от 0 до 1000000" in env.text()  # still the input window
    assert fake.update_calls == []
    await env.send(" 7 ")
    assert fake.update_calls == [{"sort_order": 7}]
    assert "Порядок: 7" in env.buttons()  # the card shows the new value
    assert "Готово." in env.text()
    assert "Порядок сортировки размещения" not in env.text()
    # should-6: leading zeros are the number itself; a full-width digit is a decimal digit too
    await env.press("Порядок: 7")
    await env.send("007")
    assert fake.update_calls[-1] == {"sort_order": 7}
    await env.press("Порядок: 7")
    await env.send("５")
    assert fake.update_calls[-1] == {"sort_order": 5}
    assert "Порядок: 5" in env.buttons()


async def test_placement_sort_order_service_error_keeps_window() -> None:
    tenant, fake, placement = _placement_scene()
    original = fake.update_placement

    async def refusing(*args: Any, **kw: Any) -> Any:
        raise ValidationError("Placement sort_order out of range", code="invalid_sort_order")

    fake.update_placement = refusing  # type: ignore[method-assign]
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_placement_card(env, fake, tenant, placement)
    await env.press("Порядок: 0")
    await env.send("5")
    assert "Некорректный порядок: целое число от 0 до 1000000." in env.text()
    assert "Введите целое число от 0 до 1000000" in env.text()
    fake.update_placement = original  # type: ignore[method-assign]


async def _copy_two_targets(fake_skipped: int) -> str:
    tenant, fake, placement = _placement_scene()
    fake.copy_skipped = fake_skipped
    targets = [_row(tenant.id, name_i18n={"ru": f"Target{i}"}) for i in range(2)]
    for target in targets:
        fake.subcategories[target.id] = target
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_placement_card(env, fake, tenant, placement)
    await env.press("📋 Копировать")
    for target in targets:
        await env.press(f".*{target.name_i18n['ru']}", regex=True)
    await env.press("📋 Копировать")
    assert fake.copy_calls == [(placement.id, [t.id for t in targets])]
    assert "Готово." not in env.text() and "Без изменений." not in env.text()
    return env.text()


async def test_copy_placement_notice_counts() -> None:
    """D4: the list shows copied / skipped counters, or "nothing copied"."""
    text = await _copy_two_targets(0)
    assert "Скопировано размещений: 2" in text
    assert "Пропущено" not in text
    text = await _copy_two_targets(1)
    assert "Скопировано размещений: 1" in text
    assert "Пропущено (уже размещено): 1" in text
    text = await _copy_two_targets(2)
    assert "Ничего не скопировано: выбранные подкатегории уже содержат позицию." in text
    assert "Скопировано" not in text


def test_catalog_error_texts_follow_catalog_glossary() -> None:
    """Glossary: a catalog card is «Позиция», a stock unit is «Товар»."""
    from app.modules.catalog.presentation.tg_master.catalog import _error_messages

    texts = _error_messages()
    assert texts["product_not_found"] == "Позиция не найдена."
    assert texts["placement_exists"] == "Позиция уже размещена в этой подкатегории."
    assert texts["media_required"] == "Товар должен содержать медиа (фото или видео)."
    assert texts["item_not_found"] == "Товар не найден."
    assert texts["product_not_found"] != texts["item_not_found"]
