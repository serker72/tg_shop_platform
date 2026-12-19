"""Unit tests of the product-items service (task-06): OR moderation matrix, media-only
validation, media_type by content, SOLD immutability, permissions, compensating delete.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.modules.catalog.models import ProductItem
from app.modules.catalog.service_items import CatalogItemsService, media_type_of
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)

pytestmark = pytest.mark.req("R-III.1")

TENANT = uuid4()
ACTOR = 701


class FakePermissions:
    def __init__(self, *, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list[tuple[str, Any]] = []

    async def require(self, actor: int, slug: str, tenant_id: Any = None) -> None:
        self.calls.append((slug, tenant_id))
        if not self.allowed:
            raise PermissionDeniedError(slug, code="permission_denied")


def make_service(*, allowed: bool = True) -> CatalogItemsService:
    session = AsyncMock()
    tenant_row = SimpleNamespace(id=TENANT, is_active=True, is_deleted=False)
    scalars_result = MagicMock()
    scalars_result.one_or_none.return_value = tenant_row
    session.scalars.return_value = scalars_result
    session.scalar.return_value = False
    service = CatalogItemsService(
        cast(Any, session),
        permissions=FakePermissions(allowed=allowed),
        audit=AsyncMock(),
        storage=AsyncMock(),
    )
    for name in (
        "sections",
        "categories",
        "subcategories",
        "links",
        "products",
        "placements",
        "items",
    ):
        setattr(service, name, AsyncMock())

    async def _locked(item_id: Any) -> Any:
        # Mirrors the real repository: tombstones are invisible to get_locked.
        row = await cast(Any, service.items).get_by_id(item_id)
        if row is None or getattr(row, "is_deleted", False):
            return None
        return row

    cast(Any, service.items).get_locked.side_effect = _locked
    return service


def _item(**kw: Any) -> SimpleNamespace:
    base = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "is_active": True,
        "is_deleted": False,
        "status": "AVAILABLE",
        "is_published": False,
        "is_fixed": False,
        "description": None,
        "media_type": "photo",
        "media": {"files": [{"key": "k", "kind": "photo"}]},
    }
    base.update(kw)
    return SimpleNamespace(**base)


# --- media_type by content -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("kinds", "expected"),
    [
        (["photo"], "photo"),
        (["video"], "video"),
        (["photo", "photo"], "media_group"),
        (["video", "video"], "media_group"),
        (["photo", "video"], "mixed"),
    ],
)
def test_media_type_of(kinds: list[str], expected: str) -> None:
    assert media_type_of(kinds) == expected


# --- OR moderation matrix ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("global_flag", "tenant_flag", "published"),
    [(False, False, True), (False, True, False), (True, False, False), (True, True, False)],
)
async def test_or_moderation_matrix(global_flag: bool, tenant_flag: bool, published: bool) -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _item()
    cast(Any, service.items).create.side_effect = lambda entity: entity
    cast(Any, service.session).scalar.side_effect = [global_flag, tenant_flag]
    item = await service.upload_item(ACTOR, TENANT, uuid4(), files=[(b"x", "photo")])
    assert item.is_published is published
    assert item.status == "AVAILABLE"


# --- media-only validation -----------------------------------------------------------------


async def test_upload_without_media_rejected() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _item()
    with pytest.raises(ValidationError) as caught:
        await service.upload_item(ACTOR, TENANT, uuid4(), files=[])
    assert caught.value.code == "media_required"
    cast(Any, service.items).create.assert_not_awaited()


async def test_upload_bad_kind_rejected() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _item()
    with pytest.raises(ValidationError) as caught:
        await service.upload_item(ACTOR, TENANT, uuid4(), files=[(b"x", "text")])
    assert caught.value.code == "invalid_media"


async def test_upload_rollback_compensates_storage() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _item()
    cast(Any, service.session).scalar.side_effect = [False, False]
    cast(Any, service.session).commit.side_effect = SQLAlchemyError("boom")
    with pytest.raises(DomainError):
        await service.upload_item(ACTOR, TENANT, uuid4(), files=[(b"x", "photo")])
    storage = cast(Any, service.storage)
    key = storage.save.await_args.args[0]
    storage.delete.assert_awaited_once_with(key)


# --- SOLD immutability ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "method",
    ["approve_item", "reject_item", "archive_item"],
)
async def test_sold_item_immutable(method: str) -> None:
    service = make_service()
    cast(Any, service.items).get_by_id.return_value = _item(status="SOLD")
    with pytest.raises(DomainError) as caught:
        await getattr(service, method)(ACTOR, TENANT, uuid4())
    assert caught.value.code == "item_sold"
    cast(Any, service.session).commit.assert_not_awaited()


async def test_sold_item_fixed_and_description_immutable() -> None:
    service = make_service()
    cast(Any, service.items).get_by_id.return_value = _item(status="SOLD")
    with pytest.raises(DomainError):
        await service.set_item_fixed(ACTOR, TENANT, uuid4(), flag=True)
    with pytest.raises(DomainError):
        await service.update_item_description(ACTOR, TENANT, uuid4(), description="x")


# --- lifecycle -----------------------------------------------------------------------------


async def test_approve_sets_published_and_audits() -> None:
    service = make_service()
    item = _item(is_published=False)
    cast(Any, service.items).get_by_id.return_value = item
    result = await service.approve_item(ACTOR, TENANT, item.id)
    assert result.is_published is True
    event = cast(Any, service.audit).record.await_args.args[1]
    assert event.action == "product_change" and event.entity_type == "product_item"


async def test_archive_only_available() -> None:
    service = make_service()
    cast(Any, service.items).get_by_id.return_value = _item(status="ARCHIVED")
    with pytest.raises(DomainError) as caught:
        await service.archive_item(ACTOR, TENANT, uuid4())
    assert caught.value.code == "item_not_available"
    cast(Any, service.items).get_by_id.return_value = _item(status="AVAILABLE")
    result = await service.archive_item(ACTOR, TENANT, uuid4())
    assert result.status == "ARCHIVED"


async def test_reject_soft_deletes() -> None:
    service = make_service()
    item = _item()
    cast(Any, service.items).get_by_id.return_value = item
    await service.reject_item(ACTOR, TENANT, item.id)
    cast(Any, service.items).soft_delete.assert_awaited_once_with(item)


# --- permissions ---------------------------------------------------------------------------


async def test_upload_requires_products_restock() -> None:
    service = make_service(allowed=False)
    with pytest.raises(PermissionDeniedError):
        await service.upload_item(ACTOR, TENANT, uuid4(), files=[(b"x", "photo")])
    cast(Any, service.items).create.assert_not_awaited()
    assert cast(FakePermissions, service.permissions).calls[-1][0] == "products.restock"


async def test_queue_requires_stock_manage() -> None:
    service = make_service()
    cast(Any, service.items).list_filtered.return_value = SimpleNamespace(rows=[], truncated=False)
    await service.list_pending(ACTOR, TENANT)
    perms = cast(FakePermissions, service.permissions)
    assert perms.calls[-1][0] == "stock.manage"


# --- review fixes (X4/Y6/Y8/Y9) -------------------------------------------------------------


async def test_upload_second_file_failure_compensates_first() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _item()
    cast(Any, service.storage).save.side_effect = [None, RuntimeError("boom")]
    with pytest.raises(RuntimeError):
        await service.upload_item(ACTOR, TENANT, uuid4(), files=[(b"a", "photo"), (b"b", "photo")])
    deleted = [c.args[0] for c in cast(Any, service.storage).delete.await_args_list]
    assert len(deleted) == 1 and deleted[0].endswith("0.jpg")
    cast(Any, service.items).create.assert_not_awaited()


async def test_upload_empty_bytes_rejected() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _item()
    with pytest.raises(ValidationError) as caught:
        await service.upload_item(ACTOR, TENANT, uuid4(), files=[(b"", "photo")])
    assert caught.value.code == "invalid_media"
    cast(Any, service.storage).save.assert_not_awaited()


async def test_upload_oversize_rejected_service_side() -> None:
    from app.modules.catalog.service_items import MEDIA_MAX_BYTES

    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _item()
    with pytest.raises(ValidationError) as caught:
        await service.upload_item(
            ACTOR, TENANT, uuid4(), files=[(b"x" * (MEDIA_MAX_BYTES + 1), "photo")]
        )
    assert caught.value.code == "media_too_large"


async def test_png_magic_gets_png_extension() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _item()
    cast(Any, service.session).scalar.side_effect = [False, False]
    png = b"\x89PNG\r\n\x1a\n" + b"rest"
    await service.upload_item(ACTOR, TENANT, uuid4(), files=[(png, "photo")])
    key = cast(Any, service.storage).save.await_args.args[0]
    assert key.endswith(".png")


@pytest.mark.parametrize("method", ["approve_item", "reject_item"])
async def test_archived_cannot_be_approved_or_rejected(method: str) -> None:
    service = make_service()
    archived = _item(status="ARCHIVED")
    cast(Any, service.items).get_by_id.return_value = archived
    with pytest.raises(DomainError) as caught:
        await getattr(service, method)(ACTOR, TENANT, archived.id)
    assert caught.value.code == "item_not_available"


def test_album_buffer_hygiene() -> None:
    """R25 buffer contract: parts are (file_id, kind) - no bytes before the flush; the first
    part creates the entry (the owner), later ones append; a flushed group is closed; TTL.
    Called by ``AlbumPartMiddleware`` for every photo/video part of the upload window."""
    import time

    from app.modules.catalog.presentation.tg_master import items as ui

    ui._ALBUMS.clear()
    ui._ALBUM_CLOSED.clear()
    key = (1, "g-unit")
    first = ui._album_append(key, ui._Part(1, "f1", "photo", None))
    assert first is not None and first[1] is True
    second = ui._album_append(key, ui._Part(2, "f2", "video", None))
    assert second is not None and second[1] is False and second[0] is first[0]
    parts = first[0]["parts"]
    assert [(p.message_id, p.file_id, p.kind) for p in parts] == [
        (1, "f1", "photo"),
        (2, "f2", "video"),
    ]
    ui._close_album(key)
    assert ui._album_append(key, ui._Part(3, "f3", "photo", None)) is None  # flushed group
    stale = (2, "g-stale")
    old = ui._album_append(stale, ui._Part(9, "f9", "photo", None))
    assert old is not None
    old[0]["ts"] = time.monotonic() - ui._ALBUM_TTL_SECONDS - 1
    assert ui._album_append((3, "g-new"), ui._Part(8, "f8", "photo", None)) is not None
    assert stale not in ui._ALBUMS  # TTL eviction
    ui._ALBUMS.clear()
    ui._ALBUM_CLOSED.clear()


async def test_tombstone_not_mutatable_via_locked_fake() -> None:
    service = make_service()
    deleted = _item(is_deleted=True)
    cast(Any, service.items).get_by_id.return_value = deleted
    with pytest.raises(EntityNotFoundError) as caught:
        await service.approve_item(ACTOR, TENANT, deleted.id)
    assert caught.value.code == "item_not_found"


@pytest.mark.parametrize(
    "method",
    ["approve_item", "reject_item", "archive_item"],
)
async def test_mutators_require_stock_manage(method: str) -> None:
    service = make_service(allowed=False)
    with pytest.raises(PermissionDeniedError):
        await getattr(service, method)(ACTOR, TENANT, uuid4())
    assert cast(FakePermissions, service.permissions).calls[-1][0] == "stock.manage"


async def test_fixed_and_description_require_stock_manage() -> None:
    service = make_service(allowed=False)
    with pytest.raises(PermissionDeniedError):
        await service.set_item_fixed(ACTOR, TENANT, uuid4(), flag=True)
    with pytest.raises(PermissionDeniedError):
        await service.update_item_description(ACTOR, TENANT, uuid4(), description="x")
    assert cast(FakePermissions, service.permissions).calls[-1][0] == "stock.manage"


# --- stock.view_own: OR visibility gate (R-III.5) -------------------------------------------

USER_ID = uuid4()
TENANT_ROW = SimpleNamespace(id=TENANT, is_active=True, is_deleted=False)


class OwnOnlyPermissions(FakePermissions):
    """Holder of stock.view_own WITHOUT stock.view."""

    async def require(self, actor: int, slug: str, tenant_id: Any = None) -> None:
        self.calls.append((slug, tenant_id))
        if slug == "stock.view":
            raise PermissionDeniedError(slug, code="permission_denied")


def _results(*rows: Any) -> list[MagicMock]:
    results = []
    for row in rows:
        result = MagicMock()
        result.one_or_none.return_value = row
        results.append(result)
    return results


def _own_service() -> CatalogItemsService:
    service = make_service()
    service.permissions = OwnOnlyPermissions()
    return service


@pytest.mark.req("R-III.5")
@pytest.mark.parametrize("author", [USER_ID, uuid4(), None])
async def test_get_item_own_only_visibility(author: Any) -> None:
    service = _own_service()
    item = _item(uploaded_by=author)
    cast(Any, service.items).get_by_id.return_value = item
    cast(Any, service.session).scalars.side_effect = _results(TENANT_ROW, USER_ID)
    if author == USER_ID:
        found = await service.get_item(ACTOR, TENANT, item.id)
        assert found.id == item.id
    else:
        with pytest.raises(EntityNotFoundError) as caught:
            await service.get_item(ACTOR, TENANT, item.id)
        assert caught.value.code == "item_not_found"  # foreign / legacy NULL hidden


@pytest.mark.req("R-III.5")
async def test_list_items_own_only_adds_sql_author_filter() -> None:
    service = _own_service()
    cast(Any, service.products).get_by_id.return_value = _item()
    cast(Any, service.items).list_filtered.return_value = SimpleNamespace(rows=[], truncated=False)
    cast(Any, service.session).scalars.side_effect = _results(TENANT_ROW, USER_ID)
    await service.list_items(ACTOR, TENANT, uuid4())
    args = cast(Any, service.items).list_filtered.await_args.args
    assert len(args) == 3  # scope + product filter + author filter (SQL, not post-filter)
    expected = (ProductItem.uploaded_by == USER_ID).compile()
    assert args[2].compile().string == expected.string
    assert args[2].right.effective_value == USER_ID  # bind value, not just the placeholder


@pytest.mark.req("R-III.5")
async def test_list_items_full_view_has_no_author_filter() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _item()
    cast(Any, service.items).list_filtered.return_value = SimpleNamespace(rows=[], truncated=False)
    await service.list_items(ACTOR, TENANT, uuid4())
    args = cast(Any, service.items).list_filtered.await_args.args
    assert len(args) == 2 and "uploaded_by" not in str(args[1])


@pytest.mark.req("R-III.5")
async def test_view_without_both_rights_denied() -> None:
    service = make_service(allowed=False)
    with pytest.raises(PermissionDeniedError):
        await service.list_items(ACTOR, TENANT, uuid4())
    assert cast(FakePermissions, service.permissions).calls[-1][0] == "stock.view_own"


@pytest.mark.req("R-III.5")
async def test_upload_fills_uploaded_by() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _item()
    cast(Any, service.items).create.side_effect = lambda entity: entity
    cast(Any, service.session).scalar.side_effect = [False, False]
    cast(Any, service.session).scalars.side_effect = _results(TENANT_ROW, USER_ID)
    item = await service.upload_item(ACTOR, TENANT, uuid4(), files=[(b"x", "photo")])
    assert item.uploaded_by == USER_ID


@pytest.mark.req("R-III.5")
async def test_upload_unknown_actor_user_rejected() -> None:
    service = make_service()
    cast(Any, service.session).scalars.side_effect = _results(TENANT_ROW, None)
    with pytest.raises(EntityNotFoundError) as caught:
        await service.upload_item(ACTOR, TENANT, uuid4(), files=[(b"x", "photo")])
    assert caught.value.code == "user_not_found"  # mailings pattern: no silent create
    cast(Any, service.items).create.assert_not_awaited()
