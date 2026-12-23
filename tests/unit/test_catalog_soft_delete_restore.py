"""Milestone-3 task 3 (stage A): soft delete / restore of the catalog (service level).

Conventions under test (the real repositories and the DB are covered by integration tests):

* an entity with ACTIVE links (``is_deleted IS false``) is not deleted — ``DomainError`` with
  the ``*_in_use`` / ``section_not_empty`` code, nothing written, no M2M unlink;
* deletion and restoration keep the CategorySubcategory links (no physical unlink);
* ``list_deleted_<entity>`` reads the tombstones of the caller's tenant only;
* ``restore_<entity>`` needs ``products.delete``, flips ``is_deleted`` only (``is_active`` is
  NOT touched) and is a no-op for a live entity;
* ``restore_many_<entity>`` restores one by one and reports ``ok`` / ``skipped``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.modules.catalog.service import CatalogService
from app.shared_kernel.domain.exceptions import DomainError, PermissionDeniedError
from app.shared_kernel.presentation.tg_master.common import error_text
from tests.unit.test_catalog_service import ACTOR, OTHER, TENANT, _entity, make_service

pytestmark = pytest.mark.req("R-III.1")

#: (service method, entity repository attribute, code of the "has active links" refusal).
_BLOCKED = (
    ("delete_section", "sections", "section_not_empty"),
    ("delete_category", "categories", "category_in_use"),
    ("delete_subcategory", "subcategories", "subcategory_in_use"),
    ("delete_product", "products", "product_in_use"),
)
_RESTORED = (
    ("section", "sections"),
    ("category", "categories"),
    ("subcategory", "subcategories"),
    ("product", "products"),
)


def _audited(service: CatalogService) -> AsyncMock:
    audit = AsyncMock()
    cast(Any, service)._audit = audit
    return audit


def _live(name: str, **kw: Any) -> Any:
    return _entity(name_i18n={"ru": name}, **kw)


@pytest.mark.parametrize(("method", "repo", "code"), _BLOCKED)
async def test_delete_blocked_by_active_links(method: str, repo: str, code: str) -> None:
    service = make_service()
    audit = _audited(service)
    entity = _live("Запись")
    cast(Any, getattr(service, repo)).get_by_id.return_value = entity
    cast(Any, service.session).scalar.return_value = 1  # one active child / placement / item
    with pytest.raises(DomainError) as caught:
        await getattr(service, method)(ACTOR, TENANT, entity.id)
    assert caught.value.code == code
    cast(Any, getattr(service, repo)).soft_delete.assert_not_awaited()
    cast(Any, service.links).unlink.assert_not_awaited()
    audit.assert_not_awaited()
    assert entity.is_deleted is False


@pytest.mark.parametrize(("method", "repo"), [(m, r) for m, r, _ in _BLOCKED])
async def test_delete_without_active_links_soft_deletes(method: str, repo: str) -> None:
    service = make_service()
    audit = _audited(service)
    entity = _live("Запись")
    cast(Any, getattr(service, repo)).get_by_id.return_value = entity
    cast(Any, service.session).scalar.return_value = 0
    await getattr(service, method)(ACTOR, TENANT, entity.id)
    cast(Any, getattr(service, repo)).soft_delete.assert_awaited_once_with(entity)
    audit.assert_awaited_once()
    perms = cast(Any, service.permissions)
    assert perms.calls == [(ACTOR, "products.delete", TENANT)]


@pytest.mark.parametrize(
    ("method", "repo"), [("delete_category", "categories"), ("delete_subcategory", "subcategories")]
)
async def test_delete_keeps_category_subcategory_links(method: str, repo: str) -> None:
    """No physical unlink: the M2M links come back together with the restored entity."""
    service = make_service()
    entity = _live("Запись")
    repo_mock = cast(Any, getattr(service, repo))
    repo_mock.get_by_id.return_value = entity
    links = cast(Any, service.links)
    if repo == "categories":
        links.subcategory_ids.return_value = [uuid4(), uuid4()]
    else:
        links.category_ids.return_value = [uuid4()]
    cast(Any, service.session).scalar.return_value = 0
    await getattr(service, method)(ACTOR, TENANT, entity.id)
    repo_mock.soft_delete.assert_awaited_once()
    links.unlink.assert_not_awaited()


@pytest.mark.parametrize(("entity", "repo"), _RESTORED)
async def test_list_deleted_reads_tombstones_of_the_own_tenant(entity: str, repo: str) -> None:
    service = make_service()
    tombstones = [_live("Удалённая 1"), _live("Удалённая 2")]
    for row in tombstones:
        row.is_deleted, row.is_active = True, False
    page = SimpleNamespace(rows=tombstones, truncated=False)
    repo_mock = cast(Any, getattr(service, repo))
    repo_mock.list_for_tenant.return_value = page
    result = await getattr(service, f"list_deleted_{repo}")(ACTOR, TENANT)
    assert result is page
    assert [row.is_deleted for row in result.rows] == [True, True]
    kwargs = repo_mock.list_for_tenant.await_args.kwargs
    assert kwargs.get("only_deleted") is True  # R3: the tombstones read needs no include_deleted
    scope = repo_mock.list_for_tenant.await_args.args[0]
    assert scope.tenant_id == TENANT
    assert cast(Any, service.permissions).calls == [(ACTOR, "products.view", TENANT)]


@pytest.mark.parametrize(("entity", "repo"), _RESTORED)
async def test_restore_undeletes_and_keeps_activity(entity: str, repo: str) -> None:
    service = make_service()
    audit = _audited(service)
    tombstone = _live("Запись")
    tombstone.is_deleted, tombstone.is_active = True, False
    repo_mock = cast(Any, getattr(service, repo))
    repo_mock.get_by_id.return_value = tombstone

    async def restore(row: Any) -> None:
        row.is_deleted = False  # BaseRepository.restore: is_active is left untouched

    repo_mock.restore.side_effect = restore
    await getattr(service, f"restore_{entity}")(ACTOR, TENANT, tombstone.id)
    repo_mock.restore.assert_awaited_once_with(tombstone)
    assert tombstone.is_deleted is False
    assert tombstone.is_active is False  # the business switch is not revived by the restore
    assert repo_mock.get_by_id.await_args.kwargs.get("include_deleted") is True
    assert cast(Any, service.permissions).calls == [(ACTOR, "products.delete", TENANT)]
    audit.assert_awaited_once()


@pytest.mark.parametrize(("entity", "repo"), _RESTORED)
async def test_restore_without_delete_permission_is_refused(entity: str, repo: str) -> None:
    service = make_service(allowed=False)
    tombstone = _live("Запись")
    tombstone.is_deleted, tombstone.is_active = True, False
    cast(Any, getattr(service, repo)).get_by_id.return_value = tombstone
    with pytest.raises(PermissionDeniedError):
        await getattr(service, f"restore_{entity}")(ACTOR, TENANT, tombstone.id)
    cast(Any, getattr(service, repo)).restore.assert_not_awaited()
    assert tombstone.is_deleted is True


@pytest.mark.parametrize(("entity", "repo"), _RESTORED)
async def test_restore_of_live_entity_changes_nothing(entity: str, repo: str) -> None:
    """A live entity is not restored: ``_NoChange`` (or a no-op flag), the row stays as is."""
    service = make_service()
    live = _live("Запись")
    cast(Any, getattr(service, repo)).get_by_id.return_value = live
    raised: BaseException | None = None
    try:
        await getattr(service, f"restore_{entity}")(ACTOR, TENANT, live.id)
    except Exception as error:  # noqa: BLE001 - the signal type is part of the contract
        raised = error
    assert raised is None or type(raised).__name__ == "_NoChange", raised
    cast(Any, getattr(service, repo)).restore.assert_not_awaited()
    assert live.is_deleted is False and live.is_active is True


@pytest.mark.parametrize(("entity", "repo"), _RESTORED)
async def test_restore_of_foreign_entity_is_not_found(entity: str, repo: str) -> None:
    service = make_service()
    tombstone = _live("Запись", tenant_id=OTHER, is_deleted=True, is_active=False)
    cast(Any, getattr(service, repo)).get_by_id.return_value = tombstone
    from app.shared_kernel.domain.exceptions import EntityNotFoundError

    with pytest.raises(EntityNotFoundError) as caught:
        await getattr(service, f"restore_{entity}")(ACTOR, TENANT, tombstone.id)
    assert caught.value.code == f"{entity}_not_found"
    cast(Any, getattr(service, repo)).restore.assert_not_awaited()


@pytest.mark.parametrize(("entity", "repo"), _RESTORED)
async def test_restore_many_reports_restored_and_skipped(entity: str, repo: str) -> None:
    service = make_service()
    deleted = _live("Удалённая", is_deleted=True, is_active=False)
    live = _live("Живая")
    repo_mock = cast(Any, getattr(service, repo))
    repo_mock.get_by_id.side_effect = lambda entity_id, **_: {deleted.id: deleted, live.id: live}[
        entity_id
    ]

    async def restore(row: Any) -> None:
        row.is_deleted = False

    repo_mock.restore.side_effect = restore
    result = await getattr(service, f"restore_many_{repo}")(ACTOR, TENANT, [deleted.id, live.id])
    assert list(result["ok"]) == [deleted.id]
    assert list(result["skipped"]) == [live.id]
    assert deleted.is_deleted is False and deleted.is_active is False
    assert live.is_active is True
    # ONE permission check for the whole batch
    assert cast(Any, service.permissions).calls == [(ACTOR, "products.delete", TENANT)]


@pytest.mark.parametrize(("entity", "repo"), _RESTORED)
async def test_restore_many_without_permission_restores_nothing(entity: str, repo: str) -> None:
    service = make_service(allowed=False)
    tombstone = _live("Удалённая", is_deleted=True, is_active=False)
    cast(Any, getattr(service, repo)).get_by_id.return_value = tombstone
    with pytest.raises(PermissionDeniedError):
        await getattr(service, f"restore_many_{repo}")(ACTOR, TENANT, [tombstone.id])
    cast(Any, getattr(service, repo)).restore.assert_not_awaited()


def test_catalog_service_exposes_delete_and_restore_api() -> None:
    """The names the dialog of stage B relies on (AttributeError until implemented)."""
    for entity, repo in _RESTORED:
        assert callable(getattr(CatalogService, f"list_deleted_{repo}"))
        assert callable(getattr(CatalogService, f"restore_{entity}"))
        assert callable(getattr(CatalogService, f"restore_many_{repo}"))


# --- product_in_use: the alert names its blockers ------------------------------------------


@pytest.mark.parametrize(
    ("items_on_sale", "placements", "hint"),
    [
        (2, 0, "товаров в продаже: 2"),
        (0, 3, "активных размещений: 3"),
        (1, 2, "товаров в продаже: 1"),
    ],
)
async def test_product_in_use_carries_both_counters(
    items_on_sale: int, placements: int, hint: str
) -> None:
    """Both counters are collected before the refusal: the alert names each blocker."""
    service = make_service()
    product = _live("Запись")
    cast(Any, service.products).get_by_id.return_value = product
    cast(Any, service.session).scalar.side_effect = [items_on_sale, placements]
    with pytest.raises(DomainError) as caught:
        await service.delete_product(ACTOR, TENANT, product.id)
    assert caught.value.code == "product_in_use"
    assert caught.value.details == {"items_on_sale": items_on_sale, "placements": placements}
    cast(Any, service.products).soft_delete.assert_not_awaited()
    assert hint in error_text("product_in_use", **caught.value.details)
