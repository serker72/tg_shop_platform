"""Integration tests of product items + moderation (task-06) against PostgreSQL.

Upload -> approval -> publication, the moderation OR read path, archiving excluded from
the purchase_pick predicate, tenant isolation of the approval queue, media-only DB CHECK
and SOLD immutability. The superuser-only global toggle guard is unit-tested separately.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.models import ProductItem
from app.modules.catalog.service import CatalogService
from app.modules.catalog.service_items import CatalogItemsService
from app.modules.iam.cache import PermissionCache
from app.modules.iam.models import Tenant, TenantSettings, User
from app.modules.iam.service import PermissionService
from app.modules.logging.audit import SqlAuditLogger
from app.modules.system.models import SystemSettings
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    PermissionDeniedError,
)

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.1")]

ACTOR = 950


class RecordingPermissions:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def require(self, actor: int, slug: str, tenant_id: UUID | None = None) -> None:
        self.calls.append(slug)


def make_items(session: AsyncSession) -> CatalogItemsService:
    return CatalogItemsService(
        session, permissions=RecordingPermissions(), audit=SqlAuditLogger(), storage=AsyncMock()
    )


def make_catalog(session: AsyncSession) -> CatalogService:
    return CatalogService(
        session, permissions=RecordingPermissions(), audit=SqlAuditLogger(), storage=AsyncMock()
    )


async def make_tenant(session: AsyncSession, *, moderation: bool = False) -> UUID:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}", requires_moderation=moderation)
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id))
    await session.flush()
    # stock.view_own: upload_item resolves the actor's users.id (no silent create).
    if (
        await session.scalars(select(User.id).where(User.telegram_user_id == ACTOR))
    ).one_or_none() is None:
        session.add(User(telegram_user_id=ACTOR))
        await session.flush()
    return tenant.id


async def make_product(session: AsyncSession, tenant_id: UUID) -> UUID:
    catalog = make_catalog(session)
    product = await catalog.create_product(
        ACTOR,
        tenant_id,
        name="P",
        price_rub=Decimal("1"),
        price_usd=Decimal("1"),
        price_eur=Decimal("1"),
    )
    return product.id


async def test_upload_approve_publish_tenant_flag(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session, moderation=True)
    product_id = await make_product(session, tenant_id)
    service = make_items(session)
    item = await service.upload_item(ACTOR, tenant_id, product_id, files=[(b"x", "photo")])
    assert item.is_published is False  # tenant moderation on
    pending = await service.list_pending(ACTOR, tenant_id)
    assert [i.id for i in pending.rows] == [item.id]
    approved = await service.approve_item(ACTOR, tenant_id, item.id)
    assert approved.is_published is True
    assert (await service.list_pending(ACTOR, tenant_id)).rows == []


async def test_global_flag_forces_moderation(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session, moderation=False)
    product_id = await make_product(session, tenant_id)
    await session.execute(update(SystemSettings).values(global_requires_moderation=True))
    service = make_items(session)
    item = await service.upload_item(ACTOR, tenant_id, product_id, files=[(b"x", "photo")])
    assert item.is_published is False  # global True overrides tenant False
    await session.execute(update(SystemSettings).values(global_requires_moderation=False))


async def test_no_moderation_publishes_immediately(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session, moderation=False)
    product_id = await make_product(session, tenant_id)
    service = make_items(session)
    item = await service.upload_item(ACTOR, tenant_id, product_id, files=[(b"x", "photo")])
    assert item.is_published is True


async def test_archive_excludes_purchase_pick(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session, moderation=False)
    product_id = await make_product(session, tenant_id)
    service = make_items(session)
    item = await service.upload_item(ACTOR, tenant_id, product_id, files=[(b"x", "photo")])
    await service.archive_item(ACTOR, tenant_id, item.id)
    pick = (
        await session.scalars(
            select(ProductItem).where(
                ProductItem.product_id == product_id,
                ProductItem.status == "AVAILABLE",
                ProductItem.is_published.is_(True),
                ProductItem.is_deleted.is_(False),
            )
        )
    ).all()
    assert list(pick) == []  # archived unit no longer purchasable
    assert item.status == "ARCHIVED"


async def test_queue_tenant_isolation(session: AsyncSession) -> None:
    tenant_a = await make_tenant(session, moderation=True)
    tenant_b = await make_tenant(session, moderation=True)
    product_a = await make_product(session, tenant_a)
    service = make_items(session)
    item = await service.upload_item(ACTOR, tenant_a, product_a, files=[(b"x", "photo")])
    assert (await service.list_pending(ACTOR, tenant_b)).rows == []
    with pytest.raises(EntityNotFoundError) as caught:
        await service.approve_item(ACTOR, tenant_b, item.id)
    assert caught.value.code == "item_not_found"


async def test_media_only_db_check(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session)
    product_id = await make_product(session, tenant_id)
    service = make_items(session)
    with pytest.raises(DomainError):
        await service.upload_item(ACTOR, tenant_id, product_id, files=[])
    count = await session.scalar(
        select(func.count()).select_from(ProductItem).where(ProductItem.product_id == product_id)
    )
    assert count == 0


async def test_sold_immutable_at_service(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session, moderation=False)
    product_id = await make_product(session, tenant_id)
    service = make_items(session)
    item = await service.upload_item(ACTOR, tenant_id, product_id, files=[(b"x", "photo")])
    item.status = "SOLD"
    await session.flush()
    with pytest.raises(DomainError) as caught:
        await service.archive_item(ACTOR, tenant_id, item.id)
    assert caught.value.code == "item_sold"


async def test_media_group_and_mixed_types(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session, moderation=False)
    product_id = await make_product(session, tenant_id)
    service = make_items(session)
    group = await service.upload_item(
        ACTOR, tenant_id, product_id, files=[(b"a", "photo"), (b"b", "photo")]
    )
    assert group.media_type == "media_group"
    mixed = await service.upload_item(
        ACTOR, tenant_id, product_id, files=[(b"a", "photo"), (b"b", "video")]
    )
    assert mixed.media_type == "mixed"


async def test_purchase_pick_excludes_unpublished_sold_deleted(session: AsyncSession) -> None:
    tenant_id = await make_tenant(session, moderation=True)
    product_id = await make_product(session, tenant_id)
    service = make_items(session)
    keep = await service.upload_item(ACTOR, tenant_id, product_id, files=[(b"k", "photo")])
    await service.approve_item(ACTOR, tenant_id, keep.id)
    await service.upload_item(ACTOR, tenant_id, product_id, files=[(b"u", "photo")])  # unpublished
    sold = await service.upload_item(ACTOR, tenant_id, product_id, files=[(b"s", "photo")])
    await service.approve_item(ACTOR, tenant_id, sold.id)
    sold.status = "SOLD"
    await session.flush()
    rejected = await service.upload_item(ACTOR, tenant_id, product_id, files=[(b"r", "photo")])
    await service.reject_item(ACTOR, tenant_id, rejected.id)
    pick = (
        await session.scalars(
            select(ProductItem).where(
                ProductItem.product_id == product_id,
                ProductItem.status == "AVAILABLE",
                ProductItem.is_published.is_(True),
                ProductItem.is_deleted.is_(False),
            )
        )
    ).all()
    assert [i.id for i in pick] == [keep.id]


async def test_media_non_empty_db_check_raw_insert(session: AsyncSession) -> None:
    """Exercise the DB CHECK itself (the service rejects empty files before the DB)."""
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    tenant_id = await make_tenant(session)
    product_id = await make_product(session, tenant_id)
    for bad in ("{}", "[]", "null", '""', "0", "false"):
        with pytest.raises(IntegrityError, match="ck_product_items_media_non_empty"):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "INSERT INTO product_items (id, tenant_id, product_id, media_type, "
                        "media, is_published, status) VALUES (gen_random_uuid(), :t, :p, "
                        "'photo', CAST(:m AS jsonb), true, 'AVAILABLE')"
                    ),
                    {"t": str(tenant_id), "p": str(product_id), "m": bad},
                )


async def test_approve_after_reject_not_found(session: AsyncSession) -> None:
    """Z1: a rejected (soft-deleted) unit must not be revivable via approve."""
    from app.shared_kernel.domain.exceptions import EntityNotFoundError

    tenant_id = await make_tenant(session, moderation=True)
    product_id = await make_product(session, tenant_id)
    service = make_items(session)
    item = await service.upload_item(ACTOR, tenant_id, product_id, files=[(b"x", "photo")])
    await service.reject_item(ACTOR, tenant_id, item.id)
    with pytest.raises(EntityNotFoundError) as caught:
        await service.approve_item(ACTOR, tenant_id, item.id)
    assert caught.value.code == "item_not_found"
    with pytest.raises(EntityNotFoundError):
        await service.archive_item(ACTOR, tenant_id, item.id)


async def test_album_upload_is_one_unit_with_all_parts(
    session: AsyncSession, redis_client: Any
) -> None:
    """S9 (F7/F8, service side): an album of 3 photos and one of 2 photos + a video -> ONE
    unit each with all files; ``count_pending`` is the F11 indicator. The dialog flow
    (``AlbumPartMiddleware`` buffers every part, the owner handler flushes once) is
    unit-tested in ``test_dialog_items.py``; here one upload call = one unit."""
    tenant_id = await make_tenant(session, moderation=True)
    product_id = await make_product(session, tenant_id)
    items = make_items(session)
    photos = await items.upload_item(
        ACTOR,
        tenant_id,
        product_id,
        files=[(b"p1", "photo"), (b"p2", "photo"), (b"p3", "photo")],
    )
    assert photos.media_type == "media_group" and len(photos.media["files"]) == 3
    mixed = await items.upload_item(
        ACTOR, tenant_id, product_id, files=[(b"p4", "photo"), (b"v1", "video")]
    )
    assert mixed.media_type == "mixed" and len(mixed.media["files"]) == 2
    stored = (
        await session.scalars(select(ProductItem.id).where(ProductItem.product_id == product_id))
    ).all()
    assert len(stored) == 2
    assert await items.count_pending(ACTOR, tenant_id) == 2
    await items.approve_item(ACTOR, tenant_id, photos.id)
    assert await items.count_pending(ACTOR, tenant_id) == 1
    # Units published at once (moderation off) never count - another tenant is isolated too.
    open_tenant = await make_tenant(session)
    open_product = await make_product(session, open_tenant)
    await items.upload_item(ACTOR, open_tenant, open_product, files=[(b"p", "photo")])
    assert await items.count_pending(ACTOR, open_tenant) == 0
    # An actor WITHOUT ``stock.manage`` must not read the F11 counter. The recording stub of
    # this module never refuses (it only logs the slug), so the gate is proven with the REAL
    # permission service: a user created here without any role is refused before the COUNT.
    assert cast(RecordingPermissions, items.permissions).calls[-1] == "stock.manage"
    stranger = ACTOR + 1
    session.add(User(telegram_user_id=stranger))
    await session.commit()  # the snapshot loader publishes only committed state
    strict = CatalogItemsService(
        session,
        permissions=PermissionService(session, PermissionCache(redis_client)),
        audit=SqlAuditLogger(),
        storage=AsyncMock(),
    )
    with pytest.raises(PermissionDeniedError) as caught:
        await strict.count_pending(stranger, tenant_id)
    assert caught.value.code == "permission_denied"
