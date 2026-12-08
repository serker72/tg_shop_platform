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

from app.modules.catalog.service import CatalogService, parse_price, write_i18n
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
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


async def test_delete_subcategory_cleans_links() -> None:
    service = make_service()
    cast(Any, service.subcategories).get_by_id.return_value = _entity()
    cast(Any, service.links).category_ids.return_value = [uuid4()]
    await service.delete_subcategory(ACTOR, TENANT, uuid4())
    cast(Any, service.links).unlink.assert_awaited_once()


async def test_bulk_set_placement_prices_per_field() -> None:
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
    assert first.price_override_usd is None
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
