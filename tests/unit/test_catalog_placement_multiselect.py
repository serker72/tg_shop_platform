"""Мультивыбор подкатегорий при размещении: окно CatalogSG.placement_subcategories (task-01g, Эта

Контракт Этапа B (зафиксирован здесь):

* Окно ``CatalogSG.placement_subcategories`` (вход из карточки позиции «📦 Разместить»,
  ``when="can_edit"``): ``Multiselect`` ``pl_sub:<hex>`` (серверная страница
  ``list_subcategories_paged(..., exclude_product_id=product_id)``, пагинация
  ``pl_prev``/``pl_next``), «✅ Выбрать все» ``pl_all``, «⬜ Снять все» ``pl_none``,
  «💾 Подтвердить» ``pl_confirm``; черновик выбора — ``dialog_data["placement_draft"]``
  (список hex-id, общий для страниц).
* ``pl_confirm`` → один вызов ``CatalogService.add_placements(actor, tenant_id, product_id,
  subcategory_ids)``; отмена/«Назад» — без вызова; без выбранных — notice, без вызова.
* ``add_placements`` — атомарный: дублей и существующих связей не создаёт, чужая
  подкатегория → ``subcategory_not_found`` и ни одной записи; право ``products.edit``.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from app.shared_kernel.domain.exceptions import DomainError
from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_dialog_catalog import FakeCatalog, _row, _snapshot

pytestmark = pytest.mark.req("R-IV.1")


class PlacementCatalog(FakeCatalog):
    """FakeCatalog + paged subcategories + atomic ``add_placements`` (task-01g contract)."""

    def __init__(self, tenant_id: UUID) -> None:
        super().__init__(tenant_id)
        self.placement_calls: list[tuple[UUID, list[UUID]]] = []
        self.added: list[tuple[UUID, UUID]] = []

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
        self._check(tenant_id)
        rows = sorted(self.subcategories.values(), key=lambda s: s.name_i18n["ru"])
        if exclude_product_id is not None:
            placed = {sc for p, sc in self.added if p == exclude_product_id}
            rows = [s for s in rows if s.id not in placed]
        if limit is None:
            return SimpleNamespace(rows=rows, truncated=False, limit=0)
        window = rows[offset : offset + limit]
        return SimpleNamespace(rows=window, truncated=len(rows) > offset + limit, limit=limit)

    async def create_placement(
        self, actor: int, tenant_id: UUID, product_id: UUID, subcategory_id: UUID
    ) -> SimpleNamespace:
        self._check(tenant_id)
        if (product_id, subcategory_id) not in self.added:
            self.added.append((product_id, subcategory_id))
        return SimpleNamespace(product_id=product_id, subcategory_id=subcategory_id)

    async def add_placements(
        self, actor: int, tenant_id: UUID, product_id: UUID, subcategory_ids: list[UUID]
    ) -> list[SimpleNamespace]:
        self._check(tenant_id)
        self.placement_calls.append((product_id, list(subcategory_ids)))
        wanted = list(dict.fromkeys(subcategory_ids))
        if any(sc not in self.subcategories for sc in wanted):
            raise DomainError("Subcategory not found", code="subcategory_not_found")
        out = []
        for sc in wanted:
            if (product_id, sc) not in self.added:
                self.added.append((product_id, sc))
            out.append(SimpleNamespace(product_id=product_id, subcategory_id=sc))
        return out


def _scene(count: int = 3) -> tuple[Env, Any, PlacementCatalog, Any, list[Any]]:
    tenant = _tenant("Shop", "shop-1")
    fake = PlacementCatalog(tenant.id)
    product = _row(
        tenant.id,
        name_i18n={"ru": "Товар"},
        description_i18n=None,
        media={},
        price_rub=None,
        price_usd=None,
        price_eur=None,
        is_unlimited=False,
    )
    fake.products[product.id] = product
    subs = [_row(tenant.id, name_i18n={"ru": f"Подкатегория {i}"}) for i in range(1, count + 1)]
    for sc in subs:
        fake.subcategories[sc.id] = sc
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    return env, tenant, fake, product, subs


async def _open_placement_window(env: Env, tenant: Any, product: Any) -> None:
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press("Позиции")
    await env.press(f".*{product.name_i18n['ru']}.*", regex=True)
    await env.press(".*Размещения.*", regex=True)
    await env.press("📦 Разместить")


async def test_multiselect_confirm_is_one_atomic_batch() -> None:
    """2.1/2.2: выбранные подкатегории сохраняются одним вызовом ``add_placements``."""
    env, tenant, fake, product, subs = _scene()
    await _open_placement_window(env, tenant, product)
    await env.press(".*Подкатегория 1.*", regex=True)
    await env.press(".*Подкатегория 3.*", regex=True)
    await env.press(".*Подтвердить.*", regex=True)
    assert len(fake.placement_calls) == 1
    assert sorted(fake.placement_calls[0][1]) == sorted([subs[0].id, subs[2].id])


async def test_multiselect_select_all_and_clear_all() -> None:
    """2.1: «Выбрать все» / «Снять все» управляют черновиком; пустой выбор — без записи."""
    env, tenant, fake, product, subs = _scene()
    await _open_placement_window(env, tenant, product)
    await env.press(".*Выбрать все.*", regex=True)
    await env.press(".*Снять все.*", regex=True)
    await env.press(".*Подтвердить.*", regex=True)
    assert fake.placement_calls == []  # nothing selected -> no service call


async def test_multiselect_cancel_writes_nothing() -> None:
    """Отмена — без вызова сервиса."""
    env, tenant, fake, product, subs = _scene()
    await _open_placement_window(env, tenant, product)
    await env.press(".*Подкатегория 2.*", regex=True)
    await env.press("Назад")
    assert fake.placement_calls == []


async def test_multiselect_needs_products_edit() -> None:
    """2.3: без ``products.edit`` кнопка «Разместить» скрыта."""
    env, tenant, fake, product, subs = _scene()
    env.snapshot = replace(
        env.snapshot,
        role_permissions={
            k: v for k, v in env.snapshot.role_permissions.items() if k != "products.edit"
        },
    )
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press("Позиции")
    await env.press(f".*{product.name_i18n['ru']}.*", regex=True)
    assert not any("Разместить" in label for label in env.buttons())


async def test_multiselect_draft_survives_paging() -> None:
    """Выбор на странице 1 сохраняется при переходе на страницу 2 и обратно."""
    from app.modules.catalog.presentation.tg_master.catalog import PAGE_HEIGHT as PAGE

    env, tenant, fake, product, subs = _scene(PAGE + 1)
    await _open_placement_window(env, tenant, product)
    await env.press(".*Подкатегория 1.*", regex=True)
    await env.press("➡️ Далее")
    await env.press(f".*Подкатегория {PAGE + 1}.*", regex=True)
    await env.press("⬅️ Назад")
    await env.press(".*Подтвердить.*", regex=True)
    assert len(fake.placement_calls) == 1
    assert sorted(fake.placement_calls[0][1]) == sorted([subs[0].id, subs[PAGE].id])
