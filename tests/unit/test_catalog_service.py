"""Unit tests of the catalog admin service (task-05): permissions, tenant isolation,
i18n default-key writes, audit, restore contract, bulk operations. Repositories and the
session are fakes; the DB behaviour is covered by tests/integration/test_catalog_admin.py.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.modules.catalog.service import (
    INVALID_PLACEMENT_DESCRIPTION,
    INVALID_SORT_ORDER,
    PLACEMENT_DESCRIPTION_MAX_CHARS,
    PLACEMENT_SORT_ORDER_MAX,
    CatalogService,
    PlacementCopyResult,
    parse_price,
    write_i18n,
)
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
)

pytestmark = pytest.mark.req("R-III.1", "R-III.4", "S-III.4")

TENANT = uuid4()
OTHER = uuid4()
ACTOR = 501


class FakePermissions:
    def __init__(self, *, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list[tuple[int, str, Any]] = []

    async def require(self, actor: int, slug: str, tenant_id: Any = None) -> None:
        self.calls.append((actor, slug, tenant_id))
        if not self.allowed:
            raise PermissionDeniedError(slug, code="permission_denied")


def make_service(*, allowed: bool = True, lang: str = "ru") -> CatalogService:
    session = AsyncMock()
    tenant_row = SimpleNamespace(id=TENANT, is_active=True, is_deleted=False)
    scalars_result = MagicMock()
    scalars_result.one_or_none.return_value = tenant_row
    session.scalars.return_value = scalars_result
    session.scalar.return_value = 0
    service = CatalogService(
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
    cast(Any, service)._default_lang = AsyncMock(return_value=lang)
    return service


def _entity(**kw: Any) -> SimpleNamespace:
    base = {"id": uuid4(), "tenant_id": TENANT, "is_active": True, "is_deleted": False}
    base.update(kw)
    return SimpleNamespace(**base)


def _placement(**kw: Any) -> SimpleNamespace:
    base = {
        "price_override_rub": None,
        "price_override_usd": None,
        "price_override_eur": None,
        "description_override_i18n": None,
    }
    base.update(kw)
    return _entity(**base)


# --- pure helpers --------------------------------------------------------------------------


def test_write_i18n_touches_only_default_key() -> None:
    assert write_i18n({"en": "Old", "lv": "Vecais"}, "ru", "Новое") == {
        "en": "Old",
        "lv": "Vecais",
        "ru": "Новое",
    }
    assert write_i18n(None, "ru", "Текст") == {"ru": "Текст"}
    assert write_i18n({"ru": "Старое"}, "ru", "Новое") == {"ru": "Новое"}


@pytest.mark.parametrize(
    ("value", "expected"),
    [("1", Decimal("1.00")), ("1,5", Decimal("1.50")), ("0,01", Decimal("0.01"))],
)
def test_parse_price_valid(value: str, expected: Decimal) -> None:
    assert parse_price(value) == expected


@pytest.mark.parametrize(
    "value", ["-1", "abc", "", "10000000000", "1.234", "1_0", "1e2", "+5", "0", "0.00", "0,0"]
)
def test_parse_price_invalid(value: str) -> None:
    with pytest.raises(ValidationError):
        parse_price(value)


# --- permissions ---------------------------------------------------------------------------


async def test_methods_require_correct_slugs() -> None:
    service = make_service()
    cast(Any, service.sections).create.side_effect = lambda entity: entity
    await service.create_section(ACTOR, TENANT, name="Раздел")
    await service.list_sections(ACTOR, TENANT)
    cast(Any, service.sections).get_by_id.return_value = _entity(name_i18n={})
    await service.rename_section(ACTOR, TENANT, uuid4(), name="Новое")
    await service.delete_section(ACTOR, TENANT, uuid4())
    perms = cast(FakePermissions, service.permissions)
    slugs = [slug for _, slug, _ in perms.calls]
    assert slugs == ["products.create", "products.view", "products.edit", "products.delete"]
    assert all(tid == TENANT for _, _, tid in perms.calls)


async def test_permission_denied_blocks_mutation() -> None:
    service = make_service(allowed=False)
    with pytest.raises(PermissionDeniedError):
        await service.create_section(ACTOR, TENANT, name="Раздел")
    cast(Any, service.sections).create.assert_not_awaited()


# --- tenant isolation ----------------------------------------------------------------------


async def test_foreign_entity_is_not_found() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _entity(tenant_id=OTHER)
    with pytest.raises(EntityNotFoundError) as caught:
        await service.get_product(ACTOR, TENANT, uuid4())
    assert caught.value.code == "product_not_found"


async def test_create_placement_checks_subcategory_tenant() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _entity()
    cast(Any, service.subcategories).get_by_id.return_value = _entity(tenant_id=OTHER)
    with pytest.raises(EntityNotFoundError) as caught:
        await service.create_placement(ACTOR, TENANT, uuid4(), uuid4())
    assert caught.value.code == "subcategory_not_found"
    cast(Any, service.placements).create.assert_not_awaited()


# --- i18n + audit --------------------------------------------------------------------------


async def test_create_writes_default_language_key_and_audits() -> None:
    service = make_service(lang="en")
    cast(Any, service.sections).create.side_effect = lambda entity: entity
    section = await service.create_section(ACTOR, TENANT, name="Section")
    assert section.name_i18n == {"en": "Section"}
    cast(Any, service.audit).record.assert_awaited_once()
    event = cast(Any, service.audit).record.await_args.args[1]
    assert event.action == "product_change"
    assert event.entity_type == "section"
    assert event.tenant_id == TENANT


async def test_rename_preserves_other_language_keys() -> None:
    service = make_service(lang="ru")
    section = _entity(name_i18n={"en": "Old", "ru": "Старое"})
    cast(Any, service.sections).get_by_id.return_value = section
    result = await service.rename_section(ACTOR, TENANT, section.id, name="Новое")
    assert result.name_i18n == {"en": "Old", "ru": "Новое"}


async def test_price_change_audit_action() -> None:
    service = make_service()
    product = _entity(price_rub=Decimal("1"), price_usd=Decimal("1"), price_eur=Decimal("1"))
    cast(Any, service.products).get_by_id.return_value = product
    await service.set_product_prices(
        ACTOR,
        TENANT,
        product.id,
        price_rub=Decimal("2"),
        price_usd=Decimal("2"),
        price_eur=Decimal("2"),
    )
    event = cast(Any, service.audit).record.await_args.args[1]
    assert event.action == "price_change"


# --- restore contract ----------------------------------------------------------------------


async def test_create_placement_restores_tombstone_and_activates() -> None:
    service = make_service()
    product = _entity()
    cast(Any, service.products).get_by_id.return_value = product
    cast(Any, service.subcategories).get_by_id.return_value = _entity()
    tombstone = _placement(is_deleted=True, is_active=False)
    cast(Any, service.placements).get_pair_any.return_value = tombstone
    result = await service.create_placement(ACTOR, TENANT, product.id, uuid4())
    cast(Any, service.placements).restore.assert_awaited_once_with(tombstone)
    assert result.is_active is True
    cast(Any, service.placements).create.assert_not_awaited()


async def test_create_placement_live_pair_rejected() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _entity()
    cast(Any, service.subcategories).get_by_id.return_value = _entity()
    cast(Any, service.placements).get_pair_any.return_value = _entity()
    with pytest.raises(DomainError) as caught:
        await service.create_placement(ACTOR, TENANT, uuid4(), uuid4())
    assert caught.value.code == "placement_exists"


# --- bulk ----------------------------------------------------------------------------------


async def test_bulk_audits_every_entity_in_one_transaction() -> None:
    service = make_service()
    first, second = _entity(), _entity()
    cast(Any, service.products).list_by_ids.return_value = [first, second]
    changed = await service.bulk_set_products_active(
        ACTOR, TENANT, [first.id, second.id], flag=False
    )
    assert changed == 2
    assert first.is_active is False and second.is_active is False
    assert cast(Any, service.audit).record.await_count == 2
    cast(Any, service.session).commit.assert_awaited_once()


async def test_bulk_empty_selection_rejected() -> None:
    service = make_service()
    with pytest.raises(ValidationError) as caught:
        await service.bulk_set_products_active(ACTOR, TENANT, [], flag=True)
    assert caught.value.code == "nothing_selected"


async def test_bulk_foreign_product_aborts_batch() -> None:
    service = make_service()
    first = _entity()
    cast(Any, service.products).list_by_ids.return_value = [first]
    with pytest.raises(EntityNotFoundError):
        await service.bulk_set_product_prices(
            ACTOR,
            TENANT,
            [first.id, uuid4()],
            price_rub=Decimal("1"),
            price_usd=Decimal("1"),
            price_eur=Decimal("1"),
        )
    cast(Any, service.session).commit.assert_not_awaited()


# --- review fixes: validation, overrides, restore, links -----------------------------------


async def test_set_product_prices_rejects_bad_scale() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _entity()
    with pytest.raises(ValidationError) as caught:
        await service.set_product_prices(
            ACTOR,
            TENANT,
            uuid4(),
            price_rub=Decimal("1.234"),
            price_usd=Decimal("1"),
            price_eur=Decimal("1"),
        )
    assert caught.value.code == "invalid_price"
    cast(Any, service.session).commit.assert_not_awaited()


async def test_update_placement_partial_clear() -> None:
    service = make_service()
    placement = _placement(
        price_override_rub=Decimal("5"),
        price_override_usd=Decimal("2"),
        price_override_eur=Decimal("3"),
    )
    cast(Any, service.placements).get_by_id.return_value = placement
    await service.update_placement(
        ACTOR, TENANT, placement.id, price_rub=Decimal("9"), clear_price_usd=True
    )
    assert placement.price_override_rub == Decimal("9")
    assert placement.price_override_usd is None
    assert placement.price_override_eur == Decimal("3")  # untouched


async def test_update_placement_empty_description_keeps_other_keys() -> None:
    service = make_service(lang="ru")
    placement = _placement(description_override_i18n={"ru": "Старое", "en": "Old"})
    cast(Any, service.placements).get_by_id.return_value = placement
    await service.update_placement(ACTOR, TENANT, placement.id, description="")
    assert placement.description_override_i18n == {"en": "Old"}


async def test_restore_resets_overrides() -> None:
    service = make_service()
    cast(Any, service.products).get_by_id.return_value = _entity()
    cast(Any, service.subcategories).get_by_id.return_value = _entity()
    tombstone = _placement(
        is_deleted=True,
        is_active=False,
        price_override_rub=Decimal("5"),
        price_override_usd=Decimal("2"),
        price_override_eur=Decimal("3"),
        description_override_i18n={"ru": "Old"},
    )
    cast(Any, service.placements).get_pair_any.return_value = tombstone
    result = await service.create_placement(ACTOR, TENANT, uuid4(), uuid4())
    assert result.price_override_rub is None
    assert result.description_override_i18n is None
    assert result.is_active is True


async def test_delete_subcategory_keeps_links() -> None:
    """Task 3: no physical unlink — the M2M links return with the restored subcategory."""
    service = make_service()
    cast(Any, service.subcategories).get_by_id.return_value = _entity()
    cast(Any, service.links).category_ids.return_value = [uuid4()]
    await service.delete_subcategory(ACTOR, TENANT, uuid4())
    cast(Any, service.links).unlink.assert_not_awaited()
    cast(Any, service.subcategories).soft_delete.assert_awaited_once()


async def test_bulk_set_placement_prices_per_field() -> None:
    """``None`` leaves the override untouched (fix-wave III, task 2); an explicit
    ``clear_price_*`` resets it to NULL."""
    service = make_service()
    first = _placement(
        price_override_rub=Decimal("5"),
        price_override_usd=Decimal("2"),
        price_override_eur=Decimal("3"),
    )
    cast(Any, service.placements).list_by_ids.return_value = [first]
    count = await service.bulk_set_placement_prices(
        ACTOR, TENANT, [first.id], price_rub=Decimal("9"), price_usd=None, price_eur=None
    )
    assert count == 1
    assert first.price_override_rub == Decimal("9")
    assert first.price_override_usd == Decimal("2")
    assert first.price_override_eur == Decimal("3")
    event = cast(Any, service.audit).record.await_args.args[1]
    assert event.action == "price_change" and event.entity_type == "product_placement"


# --- media: success / rollback / compensating delete ---------------------------------------


async def test_set_product_media_success_deletes_old() -> None:
    service = make_service()
    product = _entity(media={"card_photo": "old/key"})
    cast(Any, service.products).get_by_id.return_value = product
    await service.set_product_media(ACTOR, TENANT, product.id, data=b"photo")
    storage = cast(Any, service.storage)
    storage.save.assert_awaited_once()
    new_key = storage.save.await_args.args[0]
    assert product.media == {"card_photo": new_key}
    storage.delete.assert_awaited_once_with("old/key")


async def test_set_product_media_rollback_compensates() -> None:
    service = make_service()
    product = _entity(media={})
    cast(Any, service.products).get_by_id.return_value = product
    cast(Any, service.session).commit.side_effect = SQLAlchemyError("boom")
    with pytest.raises(DomainError) as caught:
        await service.set_product_media(ACTOR, TENANT, product.id, data=b"photo")
    assert caught.value.code == "catalog_save_failed"
    storage = cast(Any, service.storage)
    new_key = storage.save.await_args.args[0]
    storage.delete.assert_awaited_once_with(new_key)  # orphan cleaned up


# --- BF1: placement sort_order and copy counters ------------------------------------------


@pytest.mark.parametrize("value", [-1, PLACEMENT_SORT_ORDER_MAX + 1, True, 1.5, "5"])
async def test_update_placement_rejects_bad_sort_order(value: Any) -> None:
    service = make_service()
    placement = _placement(sort_order=0)
    cast(Any, service.placements).get_by_id.return_value = placement
    with pytest.raises(ValidationError) as caught:
        await service.update_placement(ACTOR, TENANT, placement.id, sort_order=value)
    assert caught.value.code == INVALID_SORT_ORDER
    assert placement.sort_order == 0
    cast(Any, service.session).commit.assert_not_awaited()
    cast(Any, service.audit).record.assert_not_awaited()


async def test_update_placement_sort_order_saved_and_audited() -> None:
    service = make_service()
    placement = _placement(sort_order=3)
    cast(Any, service.placements).get_by_id.return_value = placement
    # sort_order alone: one audit with the {"sort_order"} payload only (A3: no prices snapshot)
    await service.update_placement(ACTOR, TENANT, placement.id, sort_order=PLACEMENT_SORT_ORDER_MAX)
    assert placement.sort_order == PLACEMENT_SORT_ORDER_MAX
    event = cast(Any, service.audit).record.await_args.args[1]
    assert event.action == "product_change"
    assert event.payload == {"sort_order": PLACEMENT_SORT_ORDER_MAX}
    # together with prices: one audit record carrying both parts
    await service.update_placement(
        ACTOR, TENANT, placement.id, price_rub=Decimal("5"), sort_order=0
    )
    assert placement.sort_order == 0
    event = cast(Any, service.audit).record.await_args.args[1]
    assert event.action == "price_change"
    assert event.payload["sort_order"] == 0


async def test_copy_placement_returns_copied_and_skipped() -> None:
    service = make_service()
    source = _entity(
        product_id=uuid4(),
        subcategory_id=uuid4(),
        price_override_rub=None,
        price_override_usd=None,
        price_override_eur=None,
        description_override_i18n=None,
        sort_order=4,
    )
    cast(Any, service.placements).get_by_id.return_value = source
    product = _entity()
    cast(Any, service.products).get_by_id.return_value = product
    cast(Any, service.subcategories).get_by_id.return_value = _entity()
    live, free = uuid4(), uuid4()
    cast(Any, service.placements).get_pair_any.side_effect = lambda product_id, subcategory_id: (
        _entity() if subcategory_id == live else None
    )
    # the source's own subcategory is neither copied nor counted as skipped
    result = await service.copy_placement(
        ACTOR, TENANT, source.id, [live, free, source.subcategory_id]
    )
    assert result == PlacementCopyResult(copied=1, skipped=1)
    created = cast(Any, service.placements).create.await_args.args[0]
    assert created.sort_order == 4 and created.subcategory_id == free
    assert service._noop is False


async def test_update_placement_sort_order_publishes_catalog_change() -> None:
    """BF1 (4): a sort-only change publishes ONE ``catalog_change`` (stream ``catalog``) with its
    own verb; prices + sort_order stay one ``price_change`` carrying the order."""
    service = make_service()
    placement = _placement(sort_order=0)
    cast(Any, service.placements).get_by_id.return_value = placement
    publish = AsyncMock(return_value=True)
    cast(Any, service)._tenant_log = SimpleNamespace(publish=publish)
    cast(Any, service).log_entity_title = AsyncMock(return_value="Ключ")
    cast(Any, service).log_actor_display = AsyncMock(return_value="@admin")

    await service.update_placement(ACTOR, TENANT, placement.id, sort_order=5)
    publish.assert_awaited_once()
    assert publish.await_args is not None
    call = publish.await_args.kwargs
    assert call["tenant_id"] == TENANT
    assert call["stream"] is LogStream.CATALOG
    assert call["event_type"] is TenantLogEventType.CATALOG_CHANGE
    assert call["idempotency_key"].startswith("catalog_change:")
    assert call["payload"] == {
        "action": "set_sort_order",
        "entity_type": "product_placement",
        "entity_id": str(placement.id),
        "entity_title": "Ключ",
        "details": {"sort_order": 5},  # A3: no prices snapshot in a sort-only event
        "actor_display": "@admin",
    }

    await service.update_placement(
        ACTOR, TENANT, placement.id, price_rub=Decimal("5"), sort_order=1
    )
    assert publish.await_args is not None
    call = publish.await_args.kwargs
    assert call["payload"]["action"] == "price_change"
    assert call["payload"]["details"]["sort_order"] == 1


# --- BF1 fix-wave: B4 no-op, B6 description limit, verbs of combined changes ----------------


def _publishing_service(placement: Any) -> tuple[CatalogService, AsyncMock]:
    service = make_service()
    cast(Any, service.placements).get_by_id.return_value = placement
    publish = AsyncMock(return_value=True)
    cast(Any, service)._tenant_log = SimpleNamespace(publish=publish)
    cast(Any, service).log_entity_title = AsyncMock(return_value="Ключ")
    cast(Any, service).log_actor_display = AsyncMock(return_value="@admin")
    return service, publish


def _last_payload(publish: AsyncMock) -> dict[str, Any]:
    assert publish.await_args is not None
    payload: dict[str, Any] = publish.await_args.kwargs["payload"]
    return payload


async def test_update_placement_same_values_are_noop() -> None:
    """B4: the same sort order / the same description / a reset of an absent override -> no-op
    (no audit, no tenant log, no commit), like ``set_placement_active``."""
    service = make_service(lang="ru")
    placement = _placement(sort_order=5, description_override_i18n={"ru": "Текст"})
    cast(Any, service.placements).get_by_id.return_value = placement
    await service.update_placement(ACTOR, TENANT, placement.id, sort_order=5)
    assert service._noop is True
    await service.update_placement(ACTOR, TENANT, placement.id, description="Текст")
    assert service._noop is True
    placement.description_override_i18n = None
    await service.update_placement(ACTOR, TENANT, placement.id, description="")
    assert service._noop is True
    cast(Any, service.audit).record.assert_not_awaited()
    cast(Any, service.session).commit.assert_not_awaited()
    assert placement.sort_order == 5 and placement.description_override_i18n is None


async def test_update_placement_description_limit() -> None:
    """B6: at most 1024 characters (the Telegram caption limit); a longer text is refused."""
    service = make_service()
    placement = _placement()
    cast(Any, service.placements).get_by_id.return_value = placement
    await service.update_placement(
        ACTOR, TENANT, placement.id, description="я" * PLACEMENT_DESCRIPTION_MAX_CHARS
    )
    assert placement.description_override_i18n == {"ru": "я" * PLACEMENT_DESCRIPTION_MAX_CHARS}
    with pytest.raises(ValidationError) as caught:
        await service.update_placement(
            ACTOR, TENANT, placement.id, description="я" * (PLACEMENT_DESCRIPTION_MAX_CHARS + 1)
        )
    assert caught.value.code == INVALID_PLACEMENT_DESCRIPTION
    cast(Any, service.session).commit.assert_awaited_once()


async def test_update_placement_combined_changes_keep_their_verbs() -> None:
    """should-6: description + sort -> ``update_description``; prices + sort -> ``price_change``;
    a description-only event carries no prices snapshot (A3)."""
    placement = _placement(sort_order=0)
    service, publish = _publishing_service(placement)
    await service.update_placement(ACTOR, TENANT, placement.id, description="Текст", sort_order=2)
    assert _last_payload(publish)["action"] == "update_description"
    assert _last_payload(publish)["details"] == {"description": True, "sort_order": 2}
    await service.update_placement(
        ACTOR, TENANT, placement.id, price_rub=Decimal("5"), sort_order=3
    )
    assert _last_payload(publish)["action"] == "price_change"
    assert _last_payload(publish)["details"]["sort_order"] == 3
    assert "prices" in _last_payload(publish)["details"]
    await service.update_placement(ACTOR, TENANT, placement.id, description="Ещё")
    assert _last_payload(publish)["action"] == "update_description"
    assert _last_payload(publish)["details"] == {"description": True}


async def test_copy_placement_source_only_is_noop() -> None:
    """should-8: the source's own subcategory is neither copied nor skipped."""
    service = make_service()
    source = _entity(
        product_id=uuid4(),
        subcategory_id=uuid4(),
        price_override_rub=None,
        price_override_usd=None,
        price_override_eur=None,
        description_override_i18n=None,
        sort_order=0,
    )
    cast(Any, service.placements).get_by_id.return_value = source
    cast(Any, service.products).get_by_id.return_value = _entity()
    result = await service.copy_placement(ACTOR, TENANT, source.id, [source.subcategory_id])
    assert result == PlacementCopyResult(copied=0, skipped=0)
    assert service._noop is True
