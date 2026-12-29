"""task-01h: ``StorefrontService.search_products`` against the real DB (Stage A).

Contract (Stage B): ``search_products(tenant_id, query, *, currency, limit, offset) ->
CatalogPage(entries=ProductEntry, page, pages, total)`` where ``query`` is the parsed
``CatalogQuery`` (text / price_min / price_max); AND of the criteria, ILIKE on
``name_i18n``/``description_i18n`` (case-insensitive substring), the price in the shop
currency = placement override if set, else the product base price; only live rows
(``tenant_id``, ``is_active``, ``is_deleted``); server-side ``limit``/``offset``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.models import Product, ProductPlacement
from app.modules.catalog.service_storefront import StorefrontService
from app.modules.storefront.presentation.tg_client.search import parse_catalog_query
from tests.integration.test_storefront_empty_branches import _branch, _product, _shop

pytestmark = pytest.mark.req("R-IV.1")


async def _placed(
    session: AsyncSession, tenant_id: UUID, product: Product, *, override: Decimal | None = None
) -> ProductPlacement:
    """Place ``product`` in the only subcategory of a fresh branch with an optional override."""
    branch = await _branch(session, tenant_id, uuid4().hex[:6], items=1)
    placement = ProductPlacement(
        tenant_id=tenant_id,
        product_id=product.id,
        subcategory_id=branch.subcategory_id,
        price_override_rub=override,
    )
    session.add(placement)
    await session.flush()
    return placement


async def _search(
    session: AsyncSession, tenant_id: UUID, raw: str, *, currency: str = "RUB", **kw: Any
) -> list[str]:
    """The storefront search = the filtered catalog tree: every live branch lists only the
    positions matching ``raw`` (``list_sections`` -> ... -> ``list_products(query=...)``)."""
    service = StorefrontService(session)
    query = parse_catalog_query(raw)
    names: list[str] = []
    sections = await service.list_sections(tenant_id, "ru", query=query)
    assert sections is not None
    for section in sections.entries:
        categories = await service.list_categories(tenant_id, section.id, "ru", query=query)
        assert categories is not None
        for category in categories.entries:
            subcategories = await service.list_subcategories(
                tenant_id, category.id, "ru", query=query
            )
            assert subcategories is not None
            for subcategory in subcategories.entries:
                products = await service.list_products(tenant_id, subcategory.id, "ru", query=query)
                assert products is not None
                names.extend(str(e.name) for e in products.entries)
    return sorted(names)


async def test_search_by_name_is_case_insensitive_substring(session: AsyncSession) -> None:
    tenant = await _shop(session)
    a = await _product(session, tenant, "СмартФон X")
    b = await _product(session, tenant, "Ноутбук")
    await _placed(session, tenant, a)
    await _placed(session, tenant, b)
    names = await _search(session, tenant, "смартфон")
    assert names == ["СмартФон X"]


async def test_search_by_description_matches(session: AsyncSession) -> None:
    tenant = await _shop(session)
    a = await _product(session, tenant, "A")
    b = await _product(session, tenant, "B")
    a.description_i18n = {"ru": "флагманский экран"}
    await session.flush()
    await _placed(session, tenant, a)
    await _placed(session, tenant, b)
    names = await _search(session, tenant, "флагман")
    assert names == ["A"]


async def test_search_by_exact_price(session: AsyncSession) -> None:
    tenant = await _shop(session)
    a = await _product(session, tenant, "A")
    b = await _product(session, tenant, "B")
    b.price_rub = Decimal("20.00")
    await session.flush()
    await _placed(session, tenant, a)
    await _placed(session, tenant, b)
    names = await _search(session, tenant, "10")
    assert names == ["A"]


async def test_search_by_price_range_is_inclusive_and_uses_override(
    session: AsyncSession,
) -> None:
    tenant = await _shop(session)
    a = await _product(session, tenant, "A")  # base 10, override 150
    b = await _product(session, tenant, "B")  # base 10
    await _placed(session, tenant, a, override=Decimal("150.00"))
    await _placed(session, tenant, b)
    names = await _search(session, tenant, "10-150")
    assert names == ["A", "B"]
    names = await _search(session, tenant, "100-150")
    assert names == ["A"]
    names = await _search(session, tenant, "151-200")
    assert names == []


async def test_search_combines_text_and_price(session: AsyncSession) -> None:
    tenant = await _shop(session)
    a = await _product(session, tenant, "Телефон Pro")
    b = await _product(session, tenant, "Телефон Lite")
    b.price_rub = Decimal("50.00")
    await session.flush()
    await _placed(session, tenant, a)
    await _placed(session, tenant, b)
    names = await _search(session, tenant, "телефон 10-20")
    assert names == ["Телефон Pro"]


async def test_search_respects_tenant_and_live_filters(session: AsyncSession) -> None:
    tenant = await _shop(session)
    other = await _shop(session)
    a = await _product(session, tenant, "A")
    await _placed(session, tenant, a)
    foreign = await _product(session, other, "A")
    await _placed(session, other, foreign)
    inactive = await _product(session, tenant, "A inactive")
    await _placed(session, tenant, inactive)
    deleted = await _product(session, tenant, "A deleted")
    await _placed(session, tenant, deleted)
    await session.execute(update(Product).where(Product.id == inactive.id).values(is_active=False))
    await session.execute(update(Product).where(Product.id == deleted.id).values(is_deleted=True))
    await session.flush()
    names = await _search(session, tenant, "a")
    assert names == ["A"]


async def test_filtered_tree_hides_branches_without_matches(session: AsyncSession) -> None:
    """A section/category/subcategory without a matching position disappears under the filter."""
    tenant = await _shop(session)
    a = await _product(session, tenant, "Телефон Pro")
    await _placed(session, tenant, a)
    b = await _product(session, tenant, "Ноутбук")
    await _placed(session, tenant, b)
    service = StorefrontService(session)
    query = parse_catalog_query("телефон")
    sections = await service.list_sections(tenant, "ru", query=query)
    assert sections is not None and len(sections.entries) == 1
    categories = await service.list_categories(tenant, sections.entries[0].id, "ru", query=query)
    assert categories is not None and len(categories.entries) == 1
    subcategories = await service.list_subcategories(
        tenant, categories.entries[0].id, "ru", query=query
    )
    assert subcategories is not None
    products = await service.list_products(tenant, subcategories.entries[0].id, "ru", query=query)
    assert products is not None and [e.name for e in products.entries] == ["Телефон Pro"]


async def test_search_uses_the_trgm_index(session: AsyncSession) -> None:
    """A3: the text predicate is served by the GIN trigram index of the migration."""
    tenant = await _shop(session)
    a = await _product(session, tenant, "Телефон Pro")
    await _placed(session, tenant, a)
    service = StorefrontService(session)
    await service.list_sections(tenant, "ru", query=parse_catalog_query("телефон"))
    plan = (
        await session.execute(
            text(
                "EXPLAIN SELECT 1 FROM products WHERE catalog_search_text(name_i18n, "
                "description_i18n) ILIKE '%телефон%'"
            )
        )
    ).all()
    joined = " ".join(str(row[0]) for row in plan)
    assert "gin" in joined.lower() or "Bitmap" in joined, joined


async def test_search_trgm_indexes_exist(session: AsyncSession) -> None:
    rows = (
        await session.execute(
            text("SELECT indexname FROM pg_indexes WHERE indexname = 'ix_products_search_text_gin'")
        )
    ).all()
    assert [r[0] for r in rows] == ["ix_products_search_text_gin"]
