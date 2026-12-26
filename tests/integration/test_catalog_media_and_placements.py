"""Медиа подкатегории и мультивыбор подкатегорий при размещении (task-01g, Этап A; integration).

Контракт Этапа B (зафиксирован здесь):

* ``Subcategory.media`` JSONB ``{"card_photo": key}`` (миграция от текущего head).
* ``CatalogService.set_subcategory_media(actor, tenant_id, subcategory_id, *, key)`` /
  ``clear_subcategory_media(actor, tenant_id, subcategory_id)`` — право ``products.edit``,
  аудит ``catalog_change``; после очистки ``media == {}``.
* ``CatalogService.add_placements(actor, tenant_id, product_id, subcategory_ids)`` — атомарно:
  все размещения или ни одного; существующие связи и дубли ``subcategory_ids`` не создают
  повторов (UNIQUE ``product_id, subcategory_id`` не нарушается); чужая/несуществующая
  подкатегория → ``DomainError("subcategory_not_found")`` и откат всей партии.
* ``CatalogService.list_subcategories_paged(actor, tenant_id, *, limit, offset,
  exclude_product_id=None)`` — серверная пагинация; ``exclude_product_id`` убирает уже
  размещённые подкатегории товара.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.models import ProductPlacement
from app.shared_kernel.domain.exceptions import DomainError, PermissionDeniedError
from tests.integration.test_catalog_admin import ACTOR, make_service, make_tenant


async def test_subcategory_media_is_stored_as_a_key_and_cleared(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    sc = await service.create_subcategory(ACTOR, tenant_id, name="With photo")
    updated = await service.set_subcategory_media(
        ACTOR, tenant_id, sc.id, data=b"\xff\xd8\xff\xe0", extension="jpg"
    )
    assert updated.media == {"card_photo": "subcat/abc.jpg"}
    cleared = await service.clear_subcategory_media(ACTOR, tenant_id, sc.id)
    assert cleared.media == {}


async def test_subcategory_media_needs_products_edit(session: AsyncSession) -> None:
    service, perms = make_service(session)
    tenant_id = await make_tenant(session)
    sc = await service.create_subcategory(ACTOR, tenant_id, name="No right")
    perms.deny.add("products.edit")
    with pytest.raises(PermissionDeniedError):
        await service.set_subcategory_media(
            ACTOR, tenant_id, sc.id, data=b"\xff\xd8\xff\xe0", extension="jpg"
        )
    with pytest.raises(PermissionDeniedError):
        await service.clear_subcategory_media(ACTOR, tenant_id, sc.id)


async def test_add_placements_is_atomic_and_deduplicates(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    product = await service.create_product(ACTOR, tenant_id, name="P", price_rub=None)
    a = await service.create_subcategory(ACTOR, tenant_id, name="A")
    b = await service.create_subcategory(ACTOR, tenant_id, name="B")
    await service.create_placement(ACTOR, tenant_id, product.id, a.id)
    placed = await service.add_placements(ACTOR, tenant_id, product.id, [a.id, b.id, b.id])
    assert {p.subcategory_id for p in placed} == {a.id, b.id}
    rows = (
        await session.execute(
            select(func.count())
            .select_from(ProductPlacement)
            .where(ProductPlacement.product_id == product.id)
        )
    ).scalar_one()
    assert rows == 2  # a (existing) + b; no duplicates


async def test_add_placements_rolls_back_the_whole_batch_on_a_foreign_subcategory(
    session: AsyncSession,
) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    other_tenant = await make_tenant(session)
    product = await service.create_product(ACTOR, tenant_id, name="P", price_rub=None)
    good = await service.create_subcategory(ACTOR, tenant_id, name="Good")
    foreign = await service.create_subcategory(ACTOR, other_tenant, name="Foreign")
    with pytest.raises(DomainError) as caught:
        await service.add_placements(ACTOR, tenant_id, product.id, [good.id, foreign.id])
    assert caught.value.code == "subcategory_not_found"
    rows = (
        await session.execute(
            select(func.count())
            .select_from(ProductPlacement)
            .where(ProductPlacement.product_id == product.id)
        )
    ).scalar_one()
    assert rows == 0  # partial success is forbidden


async def test_add_placements_without_the_right_is_refused(session: AsyncSession) -> None:
    service, perms = make_service(session)
    tenant_id = await make_tenant(session)
    product = await service.create_product(ACTOR, tenant_id, name="P", price_rub=None)
    sc = await service.create_subcategory(ACTOR, tenant_id, name="S")
    perms.deny.add("products.edit")
    with pytest.raises(PermissionDeniedError):
        await service.add_placements(ACTOR, tenant_id, product.id, [sc.id])


async def test_list_subcategories_paged_pages_on_the_server_and_excludes_placed(
    session: AsyncSession,
) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    product = await service.create_product(ACTOR, tenant_id, name="P", price_rub=None)
    created = [await service.create_subcategory(ACTOR, tenant_id, name=f"S{i}") for i in range(5)]
    await service.create_placement(ACTOR, tenant_id, product.id, created[0].id)
    page1 = await service.list_subcategories_paged(
        ACTOR, tenant_id, limit=2, offset=0, exclude_product_id=product.id
    )
    assert [s.id for s in page1.rows] == [s.id for s in created[1:3]] and page1.truncated is True
    page2 = await service.list_subcategories_paged(
        ACTOR, tenant_id, limit=2, offset=2, exclude_product_id=product.id
    )
    assert [s.id for s in page2.rows] == [s.id for s in created[3:5]] and page2.truncated is False
