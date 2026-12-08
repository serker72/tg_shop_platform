"""Integration: «Просмотр только своего стока» (stock.view_own), milestone III.

OR rule: stock.view (or the superuser bypass) -> the whole stock; only stock.view_own
-> own uploads, filtered INSIDE the SQL window (cap/truncated stay honest); foreign
and legacy (NULL author) units are item_not_found. uploaded_by is filled at upload and
becomes NULL when the author's users row is deleted (ON DELETE SET NULL). Manage
actions (approval queue / reject) and the purchase pick are NOT author-filtered.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.models import ProductItem
from app.modules.catalog.repository import ProductItemRepository
from app.modules.catalog.service_items import CatalogItemsService
from app.modules.iam.models import User
from app.modules.logging.audit import SqlAuditLogger
from app.shared_kernel.domain.exceptions import EntityNotFoundError, PermissionDeniedError
from app.shared_kernel.domain.tenant import TenantScope
from tests.integration.test_catalog_items import make_product, make_tenant

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.5")]

SELLER_A = 961
SELLER_B = 962


class SlugPermissions:
    """Allows exactly the listed slugs (per-shop nuance is covered by the IAM suite)."""

    def __init__(self, *slugs: str) -> None:
        self.slugs = set(slugs)

    async def require(self, actor: int, slug: str, tenant_id: UUID | None = None) -> None:
        if slug not in self.slugs:
            raise PermissionDeniedError(slug, code="permission_denied")


def make_service(session: AsyncSession, *slugs: str) -> CatalogItemsService:
    return CatalogItemsService(
        session, permissions=SlugPermissions(*slugs), audit=SqlAuditLogger(), storage=AsyncMock()
    )


async def make_user(session: AsyncSession, tg_id: int) -> UUID:
    user = User(telegram_user_id=tg_id)
    session.add(user)
    await session.flush()
    return user.id


def _unit(tenant_id: UUID, product_id: UUID, author: UUID | None) -> ProductItem:
    return ProductItem(
        tenant_id=tenant_id,
        product_id=product_id,
        uploaded_by=author,
        media_type="photo",
        media=[{"file_id": "x"}],
        is_published=True,
        status="AVAILABLE",
    )


async def test_upload_fills_uploaded_by(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session)
    product_id = await make_product(session, tenant_id)
    user_id = await make_user(session, SELLER_A)
    service = make_service(session, "products.restock")
    item = await service.upload_item(SELLER_A, tenant_id, product_id, files=[(b"a", "photo")])
    assert item.uploaded_by == user_id


async def test_view_own_lists_only_own_units(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session)
    product_id = await make_product(session, tenant_id)
    uid_a = await make_user(session, SELLER_A)
    uid_b = await make_user(session, SELLER_B)
    own = _unit(tenant_id, product_id, uid_a)
    foreign = _unit(tenant_id, product_id, uid_b)
    legacy = _unit(tenant_id, product_id, None)
    session.add_all([own, foreign, legacy])
    await session.flush()

    page = await make_service(session, "stock.view_own").list_items(SELLER_A, tenant_id, product_id)
    assert [i.id for i in page.rows] == [own.id]  # foreign AND legacy NULL are hidden
    assert page.truncated is False

    # stock.view alone or both rights -> the whole stock incl. legacy NULL.
    for slugs in (("stock.view",), ("stock.view", "stock.view_own")):
        page = await make_service(session, *slugs).list_items(SELLER_A, tenant_id, product_id)
        assert {i.id for i in page.rows} == {own.id, foreign.id, legacy.id}


async def test_view_own_card_foreign_and_legacy_not_found(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session)
    product_id = await make_product(session, tenant_id)
    uid_a = await make_user(session, SELLER_A)
    uid_b = await make_user(session, SELLER_B)
    own = _unit(tenant_id, product_id, uid_a)
    foreign = _unit(tenant_id, product_id, uid_b)
    legacy = _unit(tenant_id, product_id, None)
    session.add_all([own, foreign, legacy])
    await session.flush()

    service = make_service(session, "stock.view_own")
    for target in (foreign, legacy):
        with pytest.raises(EntityNotFoundError) as caught:
            await service.get_item(SELLER_A, tenant_id, target.id)
        assert caught.value.code == "item_not_found"  # existence is not revealed
    assert (await service.get_item(SELLER_A, tenant_id, own.id)).id == own.id
    full = make_service(session, "stock.view")
    assert (await full.get_item(SELLER_A, tenant_id, foreign.id)).id == foreign.id


async def test_no_view_rights_denied(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session)
    product_id = await make_product(session, tenant_id)
    uid_a = await make_user(session, SELLER_A)
    own = _unit(tenant_id, product_id, uid_a)
    session.add(own)
    await session.flush()
    service = make_service(session)  # neither stock.view nor stock.view_own
    with pytest.raises(PermissionDeniedError):
        await service.list_items(SELLER_A, tenant_id, product_id)
    with pytest.raises(PermissionDeniedError):
        await service.get_item(SELLER_A, tenant_id, own.id)


async def test_author_filter_before_cap_window(session: AsyncSession) -> None:
    """The author condition is a SQL WHERE (list_filtered pattern), not a post-filter:
    foreign rows never enter the limit+1 window, so ``truncated`` is honest."""
    tenant_id = await make_tenant(session)
    product_id = await make_product(session, tenant_id)
    uid_a = await make_user(session, SELLER_A)
    uid_b = await make_user(session, SELLER_B)
    session.add_all(
        [
            _unit(tenant_id, product_id, uid_b),
            _unit(tenant_id, product_id, uid_a),
            _unit(tenant_id, product_id, uid_b),
            _unit(tenant_id, product_id, uid_a),
            _unit(tenant_id, product_id, uid_a),
        ]
    )
    await session.flush()
    repo = ProductItemRepository(session)
    page = await repo.list_filtered(
        TenantScope(tenant_id=tenant_id), ProductItem.uploaded_by == uid_a, limit=2
    )
    assert page.limit == 2 and page.truncated is True
    assert len(page.rows) == 2
    assert all(i.uploaded_by == uid_a for i in page.rows)


async def test_manage_actions_not_author_filtered(session: AsyncSession) -> None:
    """stock.manage queue/reject ignore the author (fork 3): a view_own holder with
    stock.manage still sees and rejects foreign units."""
    tenant_id = await make_tenant(session, moderation=True)
    product_id = await make_product(session, tenant_id)
    await make_user(session, SELLER_A)
    uid_b = await make_user(session, SELLER_B)
    foreign = _unit(tenant_id, product_id, uid_b)
    foreign.is_published = False
    session.add(foreign)
    await session.flush()
    service = make_service(session, "stock.manage", "stock.view_own")
    pending = await service.list_pending(SELLER_A, tenant_id)
    assert [i.id for i in pending.rows] == [foreign.id]
    await service.reject_item(SELLER_A, tenant_id, foreign.id)
    assert foreign.is_deleted is True


async def test_uploaded_by_set_null_on_user_delete(session: AsyncSession) -> None:
    """ON DELETE SET NULL: deleting the author's users row keeps the unit alive."""
    tenant_id = await make_tenant(session)
    product_id = await make_product(session, tenant_id)
    user_id = await make_user(session, SELLER_A)
    service = make_service(session, "products.restock")
    item = await service.upload_item(SELLER_A, tenant_id, product_id, files=[(b"a", "photo")])
    item_id = item.id
    await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": str(user_id)})
    await session.flush()
    row = (
        await session.execute(
            select(ProductItem.uploaded_by, ProductItem.is_deleted).where(ProductItem.id == item_id)
        )
    ).one()
    assert row == (None, False)  # historical unit survives with a NULL author


async def test_superuser_sees_whole_stock(session: AsyncSession, redis_client: Any) -> None:
    """Real PermissionService: is_superuser bypasses every check (no roles at all)."""
    from app.modules.iam.cache import PermissionCache
    from app.modules.iam.service import PermissionService

    tenant_id = await make_tenant(session)
    product_id = await make_product(session, tenant_id)
    uid_b = await make_user(session, SELLER_B)
    session.add(User(telegram_user_id=SELLER_A, is_superuser=True))
    foreign = _unit(tenant_id, product_id, uid_b)
    legacy = _unit(tenant_id, product_id, None)
    session.add_all([foreign, legacy])
    await session.commit()  # the snapshot loader publishes only committed state
    service = CatalogItemsService(
        session,
        permissions=PermissionService(session, PermissionCache(redis_client)),
        audit=SqlAuditLogger(),
        storage=AsyncMock(),
    )
    page = await service.list_items(SELLER_A, tenant_id, product_id)
    assert {i.id for i in page.rows} == {foreign.id, legacy.id}
    assert (await service.get_item(SELLER_A, tenant_id, foreign.id)).id == foreign.id


async def test_view_own_only_real_decide(session: AsyncSession, redis_client: Any) -> None:
    """Real snapshot/decide: a custom role with ONLY stock.view_own + shop assignment."""
    from app.modules.iam.cache import PermissionCache
    from app.modules.iam.service import PermissionService

    tenant_id = await make_tenant(session)
    product_id = await make_product(session, tenant_id)
    uid_a = await make_user(session, SELLER_A)
    uid_b = await make_user(session, SELLER_B)
    own = _unit(tenant_id, product_id, uid_a)
    foreign = _unit(tenant_id, product_id, uid_b)
    session.add_all([own, foreign])
    role_id = uuid4()
    await session.execute(
        text("INSERT INTO roles (id, slug, name) VALUES (:id, :slug, 'Own')"),
        {"id": str(role_id), "slug": f"own_{uuid4().hex[:8]}"},
    )
    await session.execute(
        text(
            "INSERT INTO role_permissions (role_id, permission_id) "
            "SELECT :rid, id FROM permissions WHERE slug = 'stock.view_own'"
        ),
        {"rid": str(role_id)},
    )
    await session.execute(
        text(
            "INSERT INTO user_roles (id, user_id, role_id) VALUES (gen_random_uuid(), :uid, :rid)"
        ),
        {"uid": str(uid_a), "rid": str(role_id)},
    )
    await session.execute(
        text(
            "INSERT INTO tenant_moderators (id, user_id, tenant_id) "
            "VALUES (gen_random_uuid(), :uid, :tid)"
        ),
        {"uid": str(uid_a), "tid": str(tenant_id)},
    )
    await session.commit()
    service = CatalogItemsService(
        session,
        permissions=PermissionService(session, PermissionCache(redis_client)),
        audit=SqlAuditLogger(),
        storage=AsyncMock(),
    )
    page = await service.list_items(SELLER_A, tenant_id, product_id)
    assert [i.id for i in page.rows] == [own.id]
    with pytest.raises(EntityNotFoundError) as caught:
        await service.get_item(SELLER_A, tenant_id, foreign.id)
    assert caught.value.code == "item_not_found"
