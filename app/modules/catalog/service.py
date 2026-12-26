"""Catalog admin service (task-05, R-III.1 / R-III.4).

Every method re-checks the permission on the server (``PermissionService.require``)
and the tenant scope; ``when`` of the dialogs is cosmetics only. Localized texts are
written into the shop default language key (``tenant_settings.default_language_code``,
NULL -> global ``Language.is_default``), other keys are never touched; reads go through
``get_localized``. Audit rows (``product_change`` / ``price_change``) are written by
``SqlAuditLogger`` inside the operation transaction.

Restore contract (task-04 review): UNIQUE ``(product_id, subcategory_id)`` survives
soft-delete; re-placing a pair restores the tombstone and explicitly sets
``is_active=True`` (``BaseRepository.restore`` does not re-activate). Cross-tenant
``product_id`` / ``subcategory_id`` are validated here, not by ``BaseRepository.create``.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from decimal import Decimal
from typing import Any, Final, NamedTuple, Protocol
from uuid import UUID, uuid4

import structlog
from sqlalchemy import case, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.models import (
    Category,
    CategorySubcategory,
    Product,
    ProductItem,
    ProductPlacement,
    Section,
    Subcategory,
)
from app.modules.catalog.repository import (
    CategoryRepository,
    CategorySubcategoryRepository,
    ProductItemRepository,
    ProductPlacementRepository,
    ProductRepository,
    SectionRepository,
    SubcategoryRepository,
)
from app.modules.iam.models import (
    DEFAULT_LANGUAGE_CODE,
    DEFAULT_SHOP_CURRENCY,
    Language,
    Tenant,
    TenantSettings,
    User,
)
from app.modules.iam.permissions import (
    PRODUCTS_CREATE,
    PRODUCTS_DELETE,
    PRODUCTS_EDIT,
    PRODUCTS_VIEW,
)
from app.modules.logging.events import AuditEvent
from app.modules.logging.ports import AuditLogger
from app.shared_kernel.domain.base_entity import BusinessEntity
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    ValidationError,
)
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.domain.tenant import TenantScope
from app.shared_kernel.infrastructure.base_repository import (
    MAX_SCOPED_LIMIT,
    BaseRepository,
    ScopedPage,
)
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    log_display,
    unique_log_key,
)

__all__ = [
    "INVALID_PLACEMENT_DESCRIPTION",
    "INVALID_PRODUCT_PRICE",
    "INVALID_SORT_ORDER",
    "PLACEMENT_DESCRIPTION_MAX_CHARS",
    "PLACEMENT_SORT_ORDER_MAX",
    "PRICE_MAX",
    "PlacementCopyResult",
    "parse_price",
    "write_i18n",
    "CatalogService",
]

_log = structlog.get_logger(__name__)

#: Numeric(12,2): 10 integer digits max.
PRICE_MAX = Decimal("9999999999.99")
NAME_MAX_CHARS = 128
DESCRIPTION_MAX_CHARS = 4096
#: ``product_placements.sort_order`` (BF1): a non-negative integer, lower goes first.
PLACEMENT_SORT_ORDER_MAX: Final = 1_000_000
INVALID_SORT_ORDER: Final = "invalid_sort_order"
#: ``product_placements.description_override_i18n`` text limit (BF1 B6) = the Telegram caption
#: limit: the storefront truncates the description for the card, the stored text must fit.
PLACEMENT_DESCRIPTION_MAX_CHARS: Final = 1024
INVALID_PLACEMENT_DESCRIPTION: Final = "invalid_placement_description"
#: Fix-wave III, task 2: at least one positive price; the shop-currency price is required
#: for the storefront.
INVALID_PRODUCT_PRICE: Final = "invalid_product_price"
#: ``products`` price column of every shop currency (``tenant_settings.currency``).
PRICE_COLUMNS: Final[dict[str, str]] = {
    "RUB": "price_rub",
    "USD": "price_usd",
    "EUR": "price_eur",
}


class PlacementCopyResult(NamedTuple):
    """Counters of :meth:`CatalogService.copy_placement` (BF1): placements created or
    restored, and live pairs skipped (the product was already placed there)."""

    copied: int
    skipped: int


class _Permissions(Protocol):
    async def require(self, actor: int, slug: str, tenant_id: UUID | None = None) -> object: ...


def write_i18n(current: dict[str, str] | None, lang: str, text: str) -> dict[str, str]:
    """Write ``text`` into the ``lang`` key only; other keys are preserved untouched."""
    data = dict(current or {})
    data[lang] = text
    return data


#: Strict UI price form: 1-10 integer digits, optional comma/dot and 1-2 decimals.
#: Rejects underscores, signs, exponents and >2 decimal places (no silent rounding).
_PRICE_RE = re.compile(r"\d{1,10}(?:[.,]\d{1,2})?\Z")


def parse_price(value: str) -> Decimal:
    """Parse a UI price: strictly positive, <= PRICE_MAX, at most two decimal places.

    Only plain digits with an optional comma/dot fraction are accepted; ``1_0``,
    ``1e2``, ``-5`` and ``1.234`` are refused (no silent rounding).
    """
    text = value.strip()
    if not _PRICE_RE.fullmatch(text):
        raise ValidationError("Invalid price", code="invalid_price")
    price = Decimal(text.replace(",", "."))
    if price <= 0:
        raise ValidationError("Price must be positive", code="invalid_price")
    if price > PRICE_MAX:
        raise ValidationError("Price out of range", code="invalid_price")
    return price.quantize(Decimal("0.01"))


def _validate_price(value: Decimal) -> Decimal:
    """Service-side guard for API/bulk callers: finite, in range, scale <= 2."""
    if not value.is_finite() or value <= 0 or value > PRICE_MAX:
        raise ValidationError("Price out of range", code="invalid_price")
    scaled = value * 100
    if scaled != scaled.to_integral_value():
        raise ValidationError("Price has more than two decimal places", code="invalid_price")
    return value


def _base_price_kwargs(
    prices: tuple[Decimal | None, ...], clears: tuple[bool, ...]
) -> tuple[dict[str, Decimal], set[str]]:
    """Base price arguments of ``set_product_prices`` / ``bulk_set_product_prices`` (RUB,
    USD, EUR in order): ``(given columns, cleared columns)``; a column set and cleared at
    once is refused before any read."""
    given = {
        column: value
        for column, value in zip(("price_rub", "price_usd", "price_eur"), prices, strict=True)
        if value is not None
    }
    cleared = {
        column
        for column, flag in zip(("price_rub", "price_usd", "price_eur"), clears, strict=True)
        if flag
    }
    if cleared & given.keys():
        raise ValidationError("A price cannot be set and cleared at once", code="invalid_price")
    return given, cleared


def _validate_sort_order(value: int) -> int:
    """Service-side guard for API/bulk/UI callers: an integer in ``0..PLACEMENT_SORT_ORDER_MAX``."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError("Placement sort_order must be an integer", code=INVALID_SORT_ORDER)
    if not 0 <= value <= PLACEMENT_SORT_ORDER_MAX:
        raise ValidationError("Placement sort_order out of range", code=INVALID_SORT_ORDER)
    return value


def _validate_placement_description(text: str) -> str:
    """Placement description (BF1 B6): at most :data:`PLACEMENT_DESCRIPTION_MAX_CHARS`
    characters; ``""`` is the reset of the override."""
    if len(text) > PLACEMENT_DESCRIPTION_MAX_CHARS:
        raise ValidationError("Placement description too long", code=INVALID_PLACEMENT_DESCRIPTION)
    return text


def _validate_name(name: str) -> str:
    value = name.strip()
    if not value or len(value) > NAME_MAX_CHARS:
        raise ValidationError("Invalid name", code="invalid_name")
    return value


def _validate_description(text: str) -> str:
    if len(text) > DESCRIPTION_MAX_CHARS:
        raise ValidationError("Description too long", code="invalid_description")
    return text


#: Audit payload keys -> ``catalog_change`` action (the audit carries no verb). Ambiguous
#: payloads (``{"name": ...}`` = create OR rename, product update) pass ``log_action`` explicitly.
_CATALOG_LOG_VERBS: Final[Mapping[frozenset[str], str]] = {
    frozenset({"deleted"}): "delete",
    frozenset({"prices"}): "price_change",
    frozenset({"prices", "description"}): "price_change",
    frozenset({"is_active"}): "set_active",
    frozenset({"is_unlimited"}): "set_unlimited",
    frozenset({"media"}): "set_media",
    frozenset({"section_id"}): "move",
    frozenset({"subcategory_id"}): "create",
    frozenset({"restored", "subcategory_id"}): "restore",
    frozenset({"linked", "subcategory_id"}): "toggle_subcategory",
    frozenset({"description"}): "update_description",
    frozenset({"sort_order"}): "set_sort_order",
}
#: Verb of a placement audit written by ``copy_placement``: collected, one event per call.
_LOG_BULK_COPY = "copy"


def _localized(data: dict[str, str] | None, lang: str) -> str:
    """``<i18n JSON>[lang]``, else the first available language (tenant default language first)."""
    texts = data or {}
    return texts.get(lang) or (next(iter(texts.values())) if texts else "") or ""


class CatalogService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        permissions: _Permissions,
        audit: AuditLogger,
        storage: StorageService,
        tenant_log: TenantLogPublisher | None = None,
    ) -> None:
        self.session = session
        self.permissions = permissions
        self.audit = audit
        self.storage = storage
        self.sections = SectionRepository(session)
        self.categories = CategoryRepository(session)
        self.subcategories = SubcategoryRepository(session)
        self.links = CategorySubcategoryRepository(session)
        self.products = ProductRepository(session)
        self.placements = ProductPlacementRepository(session)
        self.items = ProductItemRepository(session)  # reserved for task-06 (product_items)
        self._noop = False
        #: Tenant log source (milestone III, stream ``catalog``); ``None`` -> nothing published.
        self._tenant_log = tenant_log
        #: Audits of ONE batch call (``bulk_*`` / ``copy_placement``) -> one event per call.
        self._pending_log: list[tuple[str, UUID, dict[str, Any]]] = []

    # --- guards ---------------------------------------------------------------------------

    async def _require(
        self, actor: int, tenant_id: UUID, slug: str, *, write: bool = False
    ) -> None:
        """Permission + tenant existence guard.

        An INACTIVE shop is still editable by admins: catalog management is allowed
        regardless of ``is_active`` (the customer-facing showcase is gated separately
        in task-07). Only a missing/soft-deleted tenant is refused here.
        """
        self._noop = False
        self._pending_log.clear()
        await self.permissions.require(actor, slug, tenant_id)
        tenant = (
            await self.session.scalars(select(Tenant).where(Tenant.id == tenant_id))
        ).one_or_none()
        if tenant is None or tenant.is_deleted:
            raise EntityNotFoundError("Tenant not found", code="tenant_not_found")

    async def _entity[T: BusinessEntity](
        self, repo: BaseRepository[T], tenant_id: UUID, entity_id: UUID, code: str
    ) -> T:
        entity = await repo.get_by_id(entity_id)
        # Every catalog entity declares a physical ``tenant_id`` column (task-04).
        if entity is None or getattr(entity, "tenant_id", None) != tenant_id:
            raise EntityNotFoundError("Entity not found", code=code)
        return entity

    async def _default_lang(self, tenant_id: UUID) -> str:
        code = (
            await self.session.scalars(
                select(TenantSettings.default_language_code).where(
                    TenantSettings.tenant_id == tenant_id
                )
            )
        ).one_or_none()
        if code:
            return code
        global_default = (
            await self.session.scalars(
                select(Language.code).where(
                    Language.is_default.is_(True),
                    Language.is_active.is_(True),
                    Language.is_deleted.is_(False),
                )
            )
        ).one_or_none()
        return global_default or DEFAULT_LANGUAGE_CODE

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        try:
            yield
            await self.session.commit()
        except SQLAlchemyError as exc:
            await self.session.rollback()
            _log.warning("catalog_save_failed", error=str(exc))
            raise DomainError("Catalog persistence failed", code="catalog_save_failed") from None
        except BaseException:
            await self.session.rollback()
            raise

    async def _audit(
        self,
        actor: int,
        tenant_id: UUID,
        action: str,
        entity_type: str,
        entity_id: UUID,
        payload: dict[str, Any],
        *,
        log_action: str | None = None,
        log: bool = True,
    ) -> None:
        await self.audit.record(
            self.session,
            AuditEvent(
                actor_type="user",
                actor_id=actor,
                action=action,
                tenant_id=tenant_id,
                entity_type=entity_type,
                entity_id=entity_id,
                payload=payload,
                result="success",
            ),
        )
        # Tenant log hook: every catalog audit is ONE ``catalog_change`` (stock units publish
        # their own stock_* events in service_items; batch calls are aggregated).
        if self._tenant_log is None or entity_type == "product_item" or not log:
            return
        verb = log_action or _CATALOG_LOG_VERBS.get(frozenset(payload) - {"bulk"}, "")
        if not verb:
            # A5 (fix-plan 1): an unmapped payload is a programming error - never silent.
            _log.warning(
                "catalog_log_verb_unresolved",
                action=action,
                entity_type=entity_type,
                keys=sorted(payload),
            )
            return
        if payload.get("bulk") or verb == _LOG_BULK_COPY:
            self._pending_log.append((entity_type, entity_id, dict(payload)))
            return
        if verb == "toggle_subcategory":
            verb = "link_subcategory" if payload.get("linked") else "unlink_subcategory"
        await self._publish_log(actor, tenant_id, verb, entity_type, entity_id, payload)

    async def _publish_log(
        self,
        actor: int,
        tenant_id: UUID,
        action: str,
        entity_type: str,
        entity_id: UUID,
        details: Mapping[str, Any],
    ) -> None:
        """Append ``catalog_change`` to ``tenant.logs`` inside the caller's transaction (no
        publisher / no enabled channel -> nothing)."""
        if self._tenant_log is None:
            return
        await self._tenant_log.publish(
            self.session,
            tenant_id=tenant_id,
            stream=LogStream.CATALOG,
            event_type=TenantLogEventType.CATALOG_CHANGE,
            payload={
                "action": action,
                "entity_type": entity_type,
                "entity_id": str(entity_id),
                "entity_title": await self.log_entity_title(tenant_id, entity_type, entity_id),
                "details": {k: v for k, v in details.items() if k != "bulk"},
                "actor_display": await self.log_actor_display(actor),
            },
            idempotency_key=unique_log_key(TenantLogEventType.CATALOG_CHANGE),
        )

    async def publish_batch_log(
        self, actor: int, tenant_id: UUID, action: str, *, changed: int
    ) -> None:
        """ONE ``catalog_change`` per batch call (``bulk_*`` / ``copy_placement``): the title is
        the first affected entity, ``details.count`` = number of entities changed."""
        pending, self._pending_log = self._pending_log, []
        if self._tenant_log is None or not pending or not changed:
            return
        await self._publish_log(
            actor,
            tenant_id,
            action,
            pending[0][0],
            pending[0][1],
            {"count": changed, "entity_ids": [str(eid) for _, eid, _ in pending], **pending[0][2]},
        )

    async def log_entity_title(self, tenant_id: UUID, entity_type: str, entity_id: UUID) -> str:
        """Localized title of a catalog entity on the shop default language (``name_i18n``)."""
        models: dict[str, type[Any]] = {
            "section": Section,
            "category": Category,
            "subcategory": Subcategory,
            "product": Product,
            "product_placement": ProductPlacement,
        }
        model = models.get(entity_type)
        if model is None:
            return str(entity_id)
        row = await self.session.get(model, entity_id)
        if row is None:
            return str(entity_id)
        lang = await self._default_lang(tenant_id)
        if model is ProductPlacement:
            row = await self.session.get(Product, row.product_id)
            if row is None:
                return str(entity_id)
        return _localized(getattr(row, "name_i18n", None), lang)

    async def log_actor_display(self, actor: int) -> str:
        """``@username`` of the staff actor, else ``id <telegram_id>``."""
        row = (
            await self.session.execute(
                select(User.telegram_user_name, User.telegram_user_id).where(
                    User.telegram_user_id == actor
                )
            )
        ).one_or_none()
        return log_display(username=row[0] if row is not None else None, telegram_id=actor)

    def _scope(self, tenant_id: UUID) -> TenantScope:
        return TenantScope(tenant_id=tenant_id)

    async def shop_language(self, actor: int, tenant_id: UUID) -> str:
        """Default language key of the shop (admin reads use it for ``get_localized``)."""
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        return await self._default_lang(tenant_id)

    # --- sections -------------------------------------------------------------------------

    async def list_sections(
        self,
        actor: int,
        tenant_id: UUID,
        *,
        query: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        exclude_id: UUID | None = None,
    ) -> ScopedPage[Section]:
        """Sections of the shop; task-01f: optional server-side page (``limit``/``offset``) and
        a case-insensitive substring ``query`` over the localized names (SQL, so the page
        window is correct). Without ``limit`` - the capped page as before."""
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        scope = self._scope(tenant_id)
        if limit is None:
            return await self.sections.list_for_tenant(scope)
        return await self.sections.search_for_tenant(
            scope, query=query, limit=limit, offset=offset, exclude_id=exclude_id
        )

    async def list_deleted_sections(self, actor: int, tenant_id: UUID) -> ScopedPage[Section]:
        """Tombstones of the shop (``is_deleted``): the «Удалённые» window of the catalog."""
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        return await self.sections.list_for_tenant(self._scope(tenant_id), only_deleted=True)

    async def get_section(self, actor: int, tenant_id: UUID, section_id: UUID) -> Section:
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        return await self._entity(self.sections, tenant_id, section_id, "section_not_found")

    async def create_section(self, actor: int, tenant_id: UUID, *, name: str) -> Section:
        await self._require(actor, tenant_id, PRODUCTS_CREATE, write=True)
        value = _validate_name(name)
        lang = await self._default_lang(tenant_id)
        async with self._transaction():
            section = await self.sections.create(
                Section(tenant_id=tenant_id, name_i18n=write_i18n(None, lang, value))
            )
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "section",
                section.id,
                {"name": value},
                log_action="create",
            )
            return section

    async def rename_section(
        self, actor: int, tenant_id: UUID, section_id: UUID, *, name: str
    ) -> Section:
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        section = await self._entity(self.sections, tenant_id, section_id, "section_not_found")
        value = _validate_name(name)
        lang = await self._default_lang(tenant_id)
        async with self._transaction():
            section.name_i18n = write_i18n(section.name_i18n, lang, value)
            await self.session.flush()
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "section",
                section.id,
                {"name": value},
                log_action="rename",
            )
            return section

    async def delete_section(self, actor: int, tenant_id: UUID, section_id: UUID) -> None:
        await self._require(actor, tenant_id, PRODUCTS_DELETE, write=True)
        section = await self._entity(self.sections, tenant_id, section_id, "section_not_empty")
        async with self._transaction():
            # The link check runs INSIDE the transaction (no TOCTOU between check and delete).
            count = await self.session.scalar(
                select(func.count())
                .select_from(Category)
                .where(Category.section_id == section_id, Category.is_deleted.is_(False))
            )
            if count:
                raise DomainError("Section has categories", code="section_not_empty")
            await self.sections.soft_delete(section)
            await self._audit(
                actor, tenant_id, "product_change", "section", section.id, {"deleted": True}
            )

    # --- categories -----------------------------------------------------------------------

    async def list_categories(
        self, actor: int, tenant_id: UUID, *, section_id: UUID | None = None
    ) -> ScopedPage[Category]:
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        if section_id is not None:
            return await self.categories.list_for_section(self._scope(tenant_id), section_id)
        return await self.categories.list_for_tenant(self._scope(tenant_id))

    async def list_deleted_categories(
        self, actor: int, tenant_id: UUID, *, section_id: UUID | None = None
    ) -> ScopedPage[Category]:
        """Tombstones of the shop, or of ONE section when the list was opened from it."""
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        if section_id is not None:
            return await self.categories.list_deleted(
                self._scope(tenant_id), Category.section_id == section_id
            )
        return await self.categories.list_for_tenant(self._scope(tenant_id), only_deleted=True)

    async def get_category(self, actor: int, tenant_id: UUID, category_id: UUID) -> Category:
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        return await self._entity(self.categories, tenant_id, category_id, "category_not_found")

    async def create_category(
        self, actor: int, tenant_id: UUID, *, section_id: UUID, name: str
    ) -> Category:
        await self._require(actor, tenant_id, PRODUCTS_CREATE, write=True)
        await self._entity(self.sections, tenant_id, section_id, "section_not_found")
        value = _validate_name(name)
        lang = await self._default_lang(tenant_id)
        async with self._transaction():
            category = await self.categories.create(
                Category(
                    tenant_id=tenant_id,
                    section_id=section_id,
                    name_i18n=write_i18n(None, lang, value),
                )
            )
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "category",
                category.id,
                {"name": value},
                log_action="create",
            )
            return category

    async def rename_category(
        self, actor: int, tenant_id: UUID, category_id: UUID, *, name: str
    ) -> Category:
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        category = await self._entity(self.categories, tenant_id, category_id, "category_not_found")
        value = _validate_name(name)
        lang = await self._default_lang(tenant_id)
        async with self._transaction():
            category.name_i18n = write_i18n(category.name_i18n, lang, value)
            await self.session.flush()
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "category",
                category.id,
                {"name": value},
                log_action="rename",
            )
            return category

    async def move_category(
        self, actor: int, tenant_id: UUID, category_id: UUID, *, section_id: UUID
    ) -> Category:
        """Moving a category between sections is an UPDATE of ``section_id``."""
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        category = await self._entity(self.categories, tenant_id, category_id, "category_not_found")
        await self._entity(self.sections, tenant_id, section_id, "section_not_found")
        if category.section_id == section_id:
            self._noop = True
            return category
        async with self._transaction():
            category.section_id = section_id
            await self.session.flush()
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "category",
                category.id,
                {"section_id": str(section_id)},
            )
            return category

    async def delete_category(self, actor: int, tenant_id: UUID, category_id: UUID) -> None:
        await self._require(actor, tenant_id, PRODUCTS_DELETE, write=True)
        category = await self._entity(self.categories, tenant_id, category_id, "category_not_found")
        async with self._transaction():
            # The link checks run INSIDE the transaction (no TOCTOU between check and delete).
            await self._require_category_free(category_id)
            # Soft delete keeps the M2M links: they come back with the restored category.
            await self.categories.soft_delete(category)
            await self._audit(
                actor, tenant_id, "product_change", "category", category.id, {"deleted": True}
            )

    async def _require_category_free(self, category_id: UUID) -> None:
        """Active subcategories (M2M) or active placements in them refuse the deletion."""
        linked = select(CategorySubcategory.subcategory_id).where(
            CategorySubcategory.category_id == category_id
        )
        count = await self.session.scalar(
            select(func.count())
            .select_from(Subcategory)
            .where(Subcategory.id.in_(linked), Subcategory.is_deleted.is_(False))
        )
        if count:
            raise DomainError("Category has subcategories", code="category_in_use")
        count = await self.session.scalar(
            select(func.count())
            .select_from(ProductPlacement)
            .where(
                ProductPlacement.subcategory_id.in_(linked), ProductPlacement.is_deleted.is_(False)
            )
        )
        if count:
            raise DomainError("Category has placements", code="category_in_use")

    async def category_subcategory_ids(
        self, actor: int, tenant_id: UUID, category_id: UUID
    ) -> Sequence[UUID]:
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        await self._entity(self.categories, tenant_id, category_id, "category_not_found")
        return await self.links.subcategory_ids(category_id, scope=self._scope(tenant_id))

    async def toggle_category_link(
        self, actor: int, tenant_id: UUID, category_id: UUID, subcategory_id: UUID, *, linked: bool
    ) -> None:
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        await self._entity(self.categories, tenant_id, category_id, "category_not_found")
        async with self._transaction():
            if linked:
                await self.links.link(
                    CategorySubcategory(
                        category_id=category_id,
                        subcategory_id=subcategory_id,
                        tenant_id=tenant_id,
                    ),
                    scope=self._scope(tenant_id),
                )
            else:
                await self.links.unlink(category_id, subcategory_id, scope=self._scope(tenant_id))
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "category",
                category_id,
                {"subcategory_id": str(subcategory_id), "linked": linked},
            )

    # --- subcategories --------------------------------------------------------------------

    async def list_subcategories(self, actor: int, tenant_id: UUID) -> ScopedPage[Subcategory]:
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        return await self.subcategories.list_for_tenant(self._scope(tenant_id))

    async def list_subcategories_paged(
        self,
        actor: int,
        tenant_id: UUID,
        *,
        query: str | None = None,
        limit: int | None,
        offset: int = 0,
        exclude_product_id: UUID | None = None,
    ) -> ScopedPage[Subcategory]:
        """task-01g: server-side page of subcategories (the placement multiselect); the
        already placed ones of ``exclude_product_id`` are excluded IN SQL, so the pages
        stay dense (the lesson of task-01f: client paging is not enough under MAX_SCOPED_LIMIT)."""
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        scope = self._scope(tenant_id)
        if limit is None:
            page = await self.subcategories.list_for_tenant(scope)
            if not query and exclude_product_id is None:
                return page
            return await self.subcategories.search_for_tenant(
                scope,
                query=query,
                limit=MAX_SCOPED_LIMIT,
                offset=0,
                exclude_product_id=exclude_product_id,
            )
        return await self.subcategories.search_for_tenant(
            scope, query=query, limit=limit, offset=offset, exclude_product_id=exclude_product_id
        )

    # --- task-01g: media of a subcategory (key only, like products.media) --------------------

    async def set_subcategory_media(
        self,
        actor: int,
        tenant_id: UUID,
        subcategory_id: UUID,
        *,
        data: bytes,
        extension: str,
    ) -> Subcategory:
        """Store the card photo of a subcategory (task-01g) - the same path as
        ``set_product_media``: the object is saved to the storage BEFORE the transaction (the
        DB never references a missing object), a failed transaction deletes the fresh
        object, a successful one deletes the previous photo best-effort. Right:
        ``products.edit`` (server-side)."""
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        subcategory = await self._entity(
            self.subcategories, tenant_id, subcategory_id, "subcategory_not_found"
        )
        old_key = (subcategory.media or {}).get("card_photo")
        key = f"catalog/subcategories/{tenant_id}/{uuid4().hex}.{extension}"
        await self.storage.save(key, data)
        try:
            async with self._transaction():
                subcategory.media = {"card_photo": key}
                await self.session.flush()
                await self._audit(
                    actor,
                    tenant_id,
                    "product_change",
                    "subcategory",
                    subcategory.id,
                    {"media": key},
                )
        except Exception:
            with suppress(Exception):
                await self.storage.delete(key)
            raise
        if old_key and old_key != key and old_key.startswith("catalog/"):
            with suppress(Exception):
                await self.storage.delete(old_key)
        return subcategory

    async def clear_subcategory_media(
        self, actor: int, tenant_id: UUID, subcategory_id: UUID
    ) -> Subcategory:
        """Drop the card photo reference; the object is deleted best-effort."""
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        subcategory = await self._entity(
            self.subcategories, tenant_id, subcategory_id, "subcategory_not_found"
        )
        old_key = (subcategory.media or {}).get("card_photo")
        async with self._transaction():
            subcategory.media = {}
            await self.session.flush()
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "subcategory",
                subcategory.id,
                {"media": None},
            )
        if old_key and old_key.startswith("catalog/"):
            with suppress(Exception):
                await self.storage.delete(old_key)
        return subcategory

    async def add_placements(
        self, actor: int, tenant_id: UUID, product_id: UUID, subcategory_ids: Sequence[UUID]
    ) -> list[ProductPlacement]:
        """task-01g: place the product into several subcategories atomically - all or nothing.

        Duplicates and already existing links are skipped (UNIQUE ``product_id,subcategory_id``
        is never violated); a foreign or missing subcategory raises ``subcategory_not_found``
        and the whole batch is rolled back. Audit: ONE ``catalog_change`` with ``count``."""
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        product = await self._entity(self.products, tenant_id, product_id, "product_not_found")
        wanted = list(dict.fromkeys(subcategory_ids))
        created: list[ProductPlacement] = []
        async with self._transaction():
            existing = set(
                (
                    await self.session.execute(
                        select(ProductPlacement.subcategory_id).where(
                            ProductPlacement.product_id == product.id,
                            ProductPlacement.is_deleted.is_(False),
                        )
                    )
                )
                .scalars()
                .all()
            )
            for subcategory_id in wanted:
                subcategory = await self._entity(
                    self.subcategories, tenant_id, subcategory_id, "subcategory_not_found"
                )
                if subcategory.id in existing:
                    continue
                # the same placement factory as ``create_placement`` (sort_order, restore)
                placement = await self._place(
                    actor,
                    tenant_id,
                    product,
                    subcategory.id,
                    overrides={},
                    description_i18n=None,
                    log=False,
                )
                if placement is not None:
                    created.append(placement)
            await self.session.flush()
            if created:
                count = len(created)
                await self._audit(
                    actor,
                    tenant_id,
                    "product_change",
                    "product",
                    product.id,
                    {"placements_added": count},
                    log_action="add_placements",
                )
        return created

    # --- task-01g: media of a subcategory (key only, like products.media) --------------------

    async def list_deleted_subcategories(
        self, actor: int, tenant_id: UUID
    ) -> ScopedPage[Subcategory]:
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        return await self.subcategories.list_for_tenant(self._scope(tenant_id), only_deleted=True)

    async def get_subcategory(
        self, actor: int, tenant_id: UUID, subcategory_id: UUID
    ) -> Subcategory:
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        return await self._entity(
            self.subcategories, tenant_id, subcategory_id, "subcategory_not_found"
        )

    async def create_subcategory(self, actor: int, tenant_id: UUID, *, name: str) -> Subcategory:
        await self._require(actor, tenant_id, PRODUCTS_CREATE, write=True)
        value = _validate_name(name)
        lang = await self._default_lang(tenant_id)
        async with self._transaction():
            subcategory = await self.subcategories.create(
                Subcategory(tenant_id=tenant_id, name_i18n=write_i18n(None, lang, value))
            )
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "subcategory",
                subcategory.id,
                {"name": value},
                log_action="create",
            )
            return subcategory

    async def rename_subcategory(
        self, actor: int, tenant_id: UUID, subcategory_id: UUID, *, name: str
    ) -> Subcategory:
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        subcategory = await self._entity(
            self.subcategories, tenant_id, subcategory_id, "subcategory_not_found"
        )
        value = _validate_name(name)
        lang = await self._default_lang(tenant_id)
        async with self._transaction():
            subcategory.name_i18n = write_i18n(subcategory.name_i18n, lang, value)
            await self.session.flush()
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "subcategory",
                subcategory.id,
                {"name": value},
                log_action="rename",
            )
            return subcategory

    async def delete_subcategory(self, actor: int, tenant_id: UUID, subcategory_id: UUID) -> None:
        await self._require(actor, tenant_id, PRODUCTS_DELETE, write=True)
        subcategory = await self._entity(
            self.subcategories, tenant_id, subcategory_id, "subcategory_not_found"
        )
        async with self._transaction():
            # The link check runs INSIDE the transaction (no TOCTOU between check and delete).
            count = await self.session.scalar(
                select(func.count())
                .select_from(ProductPlacement)
                .where(
                    ProductPlacement.subcategory_id == subcategory_id,
                    ProductPlacement.is_deleted.is_(False),
                )
            )
            if count:
                raise DomainError("Subcategory has placements", code="subcategory_in_use")
            # Soft delete keeps the M2M links (task 3): no physical unlink of a tombstone.
            await self.subcategories.soft_delete(subcategory)
            await self._audit(
                actor, tenant_id, "product_change", "subcategory", subcategory.id, {"deleted": True}
            )

    # --- products -------------------------------------------------------------------------

    async def list_products(self, actor: int, tenant_id: UUID) -> ScopedPage[Product]:
        """Positions in the shop order (task-01b, review F2):
        ``MIN(product_placements.sort_order)``
        of a product - the order saved via «↕️ Порядок» is visible here - then ``created_at, id``
        (products without placements go last). One aggregate SELECT; the page is untouched."""
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        page = await self.products.list_for_tenant(self._scope(tenant_id))
        scope = self._scope(tenant_id)
        min_order = await self.session.execute(
            select(ProductPlacement.product_id, func.min(ProductPlacement.sort_order))
            .where(
                ProductPlacement.tenant_id == scope.tenant_id,
                ProductPlacement.is_deleted.is_(False),
            )
            .group_by(ProductPlacement.product_id)
        )
        order = {pid: value for pid, value in min_order.all()}
        ranked = sorted(
            page.rows,
            key=lambda p: (order.get(p.id, PLACEMENT_SORT_ORDER_MAX + 1), p.created_at, p.id),
        )
        return ScopedPage(rows=ranked, truncated=page.truncated, limit=page.limit)

    async def list_deleted_products(self, actor: int, tenant_id: UUID) -> ScopedPage[Product]:
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        return await self.products.list_for_tenant(self._scope(tenant_id), only_deleted=True)

    async def get_product(self, actor: int, tenant_id: UUID, product_id: UUID) -> Product:
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        return await self._entity(self.products, tenant_id, product_id, "product_not_found")

    async def shop_currency(self, actor: int, tenant_id: UUID) -> str:
        """Currency of the shop (``tenant_settings.currency``, default RUB) - the one a
        product is priced in (fix-wave III, task 2). No storefront gate: an admin of a
        closed shop prices products too."""
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        return await self._shop_currency(tenant_id)

    async def _shop_currency(self, tenant_id: UUID) -> str:
        currency = await self.session.scalar(
            select(TenantSettings.currency).where(TenantSettings.tenant_id == tenant_id)
        )
        return currency or DEFAULT_SHOP_CURRENCY

    @staticmethod
    def _single_price_fields(
        currency: str, prices: Mapping[str, Decimal | None]
    ) -> dict[str, Decimal | None]:
        """Creation contract: exactly one positive price, in the shop currency column;
        the other two are ``None``. Prices are validated one by one (``invalid_price``)."""
        fields: dict[str, Decimal | None] = {}
        for column in PRICE_COLUMNS.values():
            value = prices.get(column)
            fields[column] = None if value is None else _validate_price(value)
        expected = PRICE_COLUMNS.get(currency)
        if expected is None:
            raise ValidationError(
                f"Unknown shop currency {currency!r}", code="unknown_shop_currency"
            )
        priced = sorted(column for column, value in fields.items() if value is not None)
        if priced != [expected]:
            raise ValidationError(
                f"Exactly one price is required, in the shop currency ({currency})",
                code=INVALID_PRODUCT_PRICE,
            )
        return fields

    async def create_product(
        self,
        actor: int,
        tenant_id: UUID,
        *,
        name: str,
        price_rub: Decimal | None = None,
        price_usd: Decimal | None = None,
        price_eur: Decimal | None = None,
        description: str | None = None,
    ) -> Product:
        """Create a product with ONE price in the shop currency (fix-wave III, task 2):
        the price of that currency is required and positive, the other two are ``None``
        (:data:`INVALID_PRODUCT_PRICE` otherwise). The shop currency is read ``FOR SHARE``
        inside the write transaction (the ``billing.currency_lock`` pattern): a concurrent
        currency change and the creation serialize on the settings row, so a product is
        never created in a currency the shop has just left (fix-wave III, task 2).
        """
        await self._require(actor, tenant_id, PRODUCTS_CREATE, write=True)
        value = _validate_name(name)
        lang = await self._default_lang(tenant_id)
        async with self._transaction():
            currency = (
                await self.session.scalar(
                    select(TenantSettings.currency)
                    .where(TenantSettings.tenant_id == tenant_id)
                    .with_for_update(read=True)
                )
                or DEFAULT_SHOP_CURRENCY
            )
            prices = self._single_price_fields(
                currency,
                {"price_rub": price_rub, "price_usd": price_usd, "price_eur": price_eur},
            )
            product = await self.products.create(
                Product(
                    tenant_id=tenant_id,
                    name_i18n=write_i18n(None, lang, value),
                    description_i18n=(
                        write_i18n(None, lang, _validate_description(description))
                        if description
                        else None
                    ),
                    **prices,
                )
            )
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "product",
                product.id,
                {"name": value, "prices": self._product_prices_payload(product)},
                log_action="create",
            )
            return product

    @staticmethod
    def _product_prices_payload(product: Product) -> dict[str, str | None]:
        return {
            "rub": None if product.price_rub is None else str(product.price_rub),
            "usd": None if product.price_usd is None else str(product.price_usd),
            "eur": None if product.price_eur is None else str(product.price_eur),
        }

    @staticmethod
    def _placement_prices_payload(placement: ProductPlacement) -> dict[str, str | None]:
        return {
            "rub": (
                None if placement.price_override_rub is None else str(placement.price_override_rub)
            ),
            "usd": (
                None if placement.price_override_usd is None else str(placement.price_override_usd)
            ),
            "eur": (
                None if placement.price_override_eur is None else str(placement.price_override_eur)
            ),
        }

    async def update_product(
        self,
        actor: int,
        tenant_id: UUID,
        product_id: UUID,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> Product:
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        product = await self._entity(self.products, tenant_id, product_id, "product_not_found")
        lang = await self._default_lang(tenant_id)
        payload: dict[str, Any] = {}
        async with self._transaction():
            if name is not None:
                product.name_i18n = write_i18n(product.name_i18n, lang, _validate_name(name))
                payload["name"] = name.strip()
            if description is not None:
                product.description_i18n = write_i18n(
                    product.description_i18n, lang, _validate_description(description)
                )
                payload["description"] = True
            if not payload:
                self._noop = True
                return product
            await self.session.flush()
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "product",
                product.id,
                payload,
                log_action="update",
            )
            return product

    async def set_product_prices(
        self,
        actor: int,
        tenant_id: UUID,
        product_id: UUID,
        *,
        price_rub: Decimal | None = None,
        price_usd: Decimal | None = None,
        price_eur: Decimal | None = None,
        clear_price_rub: bool = False,
        clear_price_usd: bool = False,
        clear_price_eur: bool = False,
    ) -> Product:
        """Set the price of one currency (fix-wave III, task 2): only the given columns
        change (``None`` = untouched), a value must be positive; the same values are a no-op.
        ``clear_price_*`` (fix-wave III review, variant A) resets that column to NULL; the
        price of the shop currency cannot be cleared (``base_price_clear_refused``), a
        column set and cleared at once is refused (``invalid_price``)."""
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        product = await self._entity(self.products, tenant_id, product_id, "product_not_found")
        given, cleared = _base_price_kwargs(
            (price_rub, price_usd, price_eur),
            (clear_price_rub, clear_price_usd, clear_price_eur),
        )
        if not given and not cleared:
            raise ValidationError("At least one price is required", code=INVALID_PRODUCT_PRICE)
        await self._refuse_base_price_clear(tenant_id, cleared)
        changes: dict[str, Decimal | None] = {
            column: _validate_price(value) for column, value in given.items()
        }
        changes.update({column: None for column in cleared})
        if all(getattr(product, column) == value for column, value in changes.items()):
            self._noop = True
            return product
        async with self._transaction():
            for column, value in changes.items():
                setattr(product, column, value)
            await self.session.flush()
            await self._audit(
                actor,
                tenant_id,
                "price_change",
                "product",
                product.id,
                {"prices": self._product_prices_payload(product)},
            )
            return product

    async def set_product_unlimited(
        self, actor: int, tenant_id: UUID, product_id: UUID, *, flag: bool
    ) -> Product:
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        product = await self._entity(self.products, tenant_id, product_id, "product_not_found")
        if product.is_unlimited == flag:
            self._noop = True
            return product
        async with self._transaction():
            product.is_unlimited = flag
            await self.session.flush()
            await self._audit(
                actor, tenant_id, "product_change", "product", product.id, {"is_unlimited": flag}
            )
            return product

    async def set_product_media(
        self, actor: int, tenant_id: UUID, product_id: UUID, *, data: bytes, extension: str = "jpg"
    ) -> Product:
        """Store the card photo via StorageService; ``media`` keeps the reference only.

        The object is saved before the DB transaction; a failed transaction deletes the
        fresh object (no orphan), a successful one deletes the previous photo best-effort.
        """
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        product = await self._entity(self.products, tenant_id, product_id, "product_not_found")
        old_key = (product.media or {}).get("card_photo")
        key = f"catalog/{tenant_id}/{uuid4().hex}.{extension}"
        await self.storage.save(key, data)
        try:
            async with self._transaction():
                product.media = {"card_photo": key}
                await self.session.flush()
                await self._audit(
                    actor, tenant_id, "product_change", "product", product.id, {"media": key}
                )
        except BaseException:
            with suppress(Exception):
                await self.storage.delete(key)
            raise
        if old_key and old_key != key:
            with suppress(Exception):
                await self.storage.delete(old_key)
        return product

    async def delete_product(self, actor: int, tenant_id: UUID, product_id: UUID) -> None:
        await self._require(actor, tenant_id, PRODUCTS_DELETE, write=True)
        product = await self._entity(self.products, tenant_id, product_id, "product_not_found")
        async with self._transaction():
            # Inside the transaction (no TOCTOU). Only items ON SALE block the deletion:
            # SOLD / ARCHIVED units are history and leave with the product.
            count = await self.session.scalar(
                select(func.count())
                .select_from(ProductItem)
                .where(
                    ProductItem.product_id == product_id,
                    ProductItem.is_deleted.is_(False),
                    ProductItem.status == "AVAILABLE",
                )
            )
            items_on_sale = int(count or 0)
            count = await self.session.scalar(
                select(func.count())
                .select_from(ProductPlacement)
                .where(
                    ProductPlacement.product_id == product_id,
                    ProductPlacement.is_deleted.is_(False),
                )
            )
            placements = int(count or 0)
            # Both counters are collected BEFORE the decision: the alert names each blocker.
            if items_on_sale or placements:
                raise DomainError(
                    "Product has items on sale or placements",
                    code="product_in_use",
                    details={"items_on_sale": items_on_sale, "placements": placements},
                )
            await self.products.soft_delete(product)
            await self._audit(
                actor, tenant_id, "product_change", "product", product.id, {"deleted": True}
            )

    # --- restore (task 3) -------------------------------------------------------------------

    async def _restore_entity(
        self,
        repo: BaseRepository[Any],
        tenant_id: UUID,
        entity_id: UUID,
        *,
        entity: str,
        code: str,
        actor: int,
    ) -> bool:
        """``is_deleted=false`` only (``is_active`` is untouched); ``False`` = skipped."""
        async with self._transaction():
            return await self._restore_in_transaction(
                repo, tenant_id, entity_id, entity=entity, code=code, actor=actor
            )

    async def _restore_in_transaction(
        self,
        repo: BaseRepository[Any],
        tenant_id: UUID,
        entity_id: UUID,
        *,
        entity: str,
        code: str,
        actor: int,
    ) -> bool:
        """One restore inside the caller's transaction; ``False`` = a live entity is skipped."""
        row = await repo.get_by_id(entity_id, include_deleted=True)
        if row is None or getattr(row, "tenant_id", None) != tenant_id:
            raise EntityNotFoundError(f"{entity} not found", code=code)
        if not getattr(row, "is_deleted", False):
            return False  # a live entity is not restored (quietly)
        await repo.restore(row)
        await self._audit(
            actor,
            tenant_id,
            "product_change",
            entity,
            row.id,
            {"restored": True},
            log_action="product_change",
        )
        return True

    async def _restore_many(
        self,
        repo: BaseRepository[Any],
        actor: int,
        tenant_id: UUID,
        ids: Sequence[UUID],
        *,
        entity: str,
    ) -> dict[str, list[UUID]]:
        """One permission check and ONE transaction for the whole batch; ``ok`` / ``skipped``
        by id (a live or unknown/foreign id is skipped, the batch is not interrupted)."""
        await self._require(actor, tenant_id, PRODUCTS_DELETE, write=True)
        code = f"{entity}_not_found"
        ok: list[UUID] = []
        skipped: list[UUID] = []
        async with self._transaction():
            for entity_id in ids:
                try:
                    restored = await self._restore_in_transaction(
                        repo, tenant_id, entity_id, entity=entity, code=code, actor=actor
                    )
                except EntityNotFoundError:
                    restored = False  # unknown / foreign id: skipped, the batch continues
                (ok if restored else skipped).append(entity_id)
        return {"ok": ok, "skipped": skipped}

    async def restore_section(self, actor: int, tenant_id: UUID, section_id: UUID) -> None:
        await self._require(actor, tenant_id, PRODUCTS_DELETE, write=True)
        self._noop = not await self._restore_entity(
            self.sections,
            tenant_id,
            section_id,
            entity="section",
            code="section_not_found",
            actor=actor,
        )

    async def restore_category(self, actor: int, tenant_id: UUID, category_id: UUID) -> None:
        await self._require(actor, tenant_id, PRODUCTS_DELETE, write=True)
        self._noop = not await self._restore_entity(
            self.categories,
            tenant_id,
            category_id,
            entity="category",
            code="category_not_found",
            actor=actor,
        )

    async def restore_subcategory(self, actor: int, tenant_id: UUID, subcategory_id: UUID) -> None:
        await self._require(actor, tenant_id, PRODUCTS_DELETE, write=True)
        self._noop = not await self._restore_entity(
            self.subcategories,
            tenant_id,
            subcategory_id,
            entity="subcategory",
            code="subcategory_not_found",
            actor=actor,
        )

    async def restore_product(self, actor: int, tenant_id: UUID, product_id: UUID) -> None:
        await self._require(actor, tenant_id, PRODUCTS_DELETE, write=True)
        self._noop = not await self._restore_entity(
            self.products,
            tenant_id,
            product_id,
            entity="product",
            code="product_not_found",
            actor=actor,
        )

    async def restore_many_sections(
        self, actor: int, tenant_id: UUID, ids: Sequence[UUID]
    ) -> dict[str, list[UUID]]:
        return await self._restore_many(self.sections, actor, tenant_id, ids, entity="section")

    async def restore_many_categories(
        self, actor: int, tenant_id: UUID, ids: Sequence[UUID]
    ) -> dict[str, list[UUID]]:
        return await self._restore_many(self.categories, actor, tenant_id, ids, entity="category")

    async def restore_many_subcategories(
        self, actor: int, tenant_id: UUID, ids: Sequence[UUID]
    ) -> dict[str, list[UUID]]:
        return await self._restore_many(
            self.subcategories, actor, tenant_id, ids, entity="subcategory"
        )

    async def restore_many_products(
        self, actor: int, tenant_id: UUID, ids: Sequence[UUID]
    ) -> dict[str, list[UUID]]:
        return await self._restore_many(self.products, actor, tenant_id, ids, entity="product")

    # --- placements -----------------------------------------------------------------------

    async def list_placements(
        self, actor: int, tenant_id: UUID, product_id: UUID
    ) -> ScopedPage[ProductPlacement]:
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        await self._entity(self.products, tenant_id, product_id, "product_not_found")
        return await self.placements.list_for_product(self._scope(tenant_id), product_id)

    async def get_placement(
        self, actor: int, tenant_id: UUID, placement_id: UUID
    ) -> ProductPlacement:
        await self._require(actor, tenant_id, PRODUCTS_VIEW)
        return await self._entity(self.placements, tenant_id, placement_id, "placement_not_found")

    async def _place(
        self,
        actor: int,
        tenant_id: UUID,
        product: Product,
        subcategory_id: UUID,
        *,
        overrides: dict[str, Any],
        description_i18n: dict[str, str] | None,
        log_bulk: bool = False,
        log: bool = True,
    ) -> ProductPlacement | None:
        """Create or restore one placement; ``None`` when a live pair already exists.

        Restore contract: the tombstone of the pair is restored and explicitly
        re-activated (``restore`` alone leaves ``is_active=False``); overrides and the
        description are reset to a clean slate first, then the caller's ``overrides``
        are applied (``create_placement`` passes none, ``copy_placement`` the source's).
        """
        await self._entity(self.subcategories, tenant_id, subcategory_id, "subcategory_not_found")
        existing = await self.placements.get_pair_any(product.id, subcategory_id)
        if existing is not None and not existing.is_deleted:
            return None
        if existing is not None:
            await self.placements.restore(existing)
            existing.is_active = True
            existing.price_override_rub = None
            existing.price_override_usd = None
            existing.price_override_eur = None
            for field, value in overrides.items():
                setattr(existing, field, value)
            existing.description_override_i18n = description_i18n
            await self.session.flush()

            if log:
                await self._audit(
                    actor,
                    tenant_id,
                    "product_change",
                    "product_placement",
                    existing.id,
                    {"restored": True, "subcategory_id": str(subcategory_id)},
                    log_action=_LOG_BULK_COPY if log_bulk else None,
                )
            return existing
        placement = await self.placements.create(
            ProductPlacement(
                tenant_id=tenant_id,
                product_id=product.id,
                subcategory_id=subcategory_id,
                description_override_i18n=description_i18n,
                **overrides,
            )
        )
        await self._audit(
            actor,
            tenant_id,
            "product_change",
            "product_placement",
            placement.id,
            {"subcategory_id": str(subcategory_id)},
            log_action=_LOG_BULK_COPY if log_bulk else None,
        )
        return placement

    async def create_placement(
        self, actor: int, tenant_id: UUID, product_id: UUID, subcategory_id: UUID
    ) -> ProductPlacement:
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        product = await self._entity(self.products, tenant_id, product_id, "product_not_found")
        async with self._transaction():
            placement = await self._place(
                actor, tenant_id, product, subcategory_id, overrides={}, description_i18n=None
            )
            if placement is None:
                raise DomainError("Placement already exists", code="placement_exists")
            return placement

    async def copy_placement(
        self,
        actor: int,
        tenant_id: UUID,
        placement_id: UUID,
        subcategory_ids: Sequence[UUID],
    ) -> PlacementCopyResult:
        """Copy a placement (overrides included) into selected subcategories; the product
        is never duplicated. One transaction, audit per placement; live pairs skipped,
        tombstones restored. Returns the created/restored and the skipped counts (BF1)."""
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        source = await self._entity(self.placements, tenant_id, placement_id, "placement_not_found")
        product = await self._entity(
            self.products, tenant_id, source.product_id, "product_not_found"
        )
        overrides = {
            "price_override_rub": source.price_override_rub,
            "price_override_usd": source.price_override_usd,
            "price_override_eur": source.price_override_eur,
            "sort_order": source.sort_order,
        }
        copied = skipped = 0
        async with self._transaction():
            for subcategory_id in dict.fromkeys(subcategory_ids):
                if subcategory_id == source.subcategory_id:
                    continue
                result = await self._place(
                    actor,
                    tenant_id,
                    product,
                    subcategory_id,
                    overrides=overrides,
                    description_i18n=(
                        dict(source.description_override_i18n)
                        if source.description_override_i18n
                        else None
                    ),
                    log_bulk=True,
                )
                if result is not None:
                    copied += 1
                else:
                    skipped += 1  # a live pair already exists
            await self.publish_batch_log(actor, tenant_id, "copy_placement", changed=copied)
        if not copied:
            self._noop = True
        return PlacementCopyResult(copied=copied, skipped=skipped)

    async def update_placement(
        self,
        actor: int,
        tenant_id: UUID,
        placement_id: UUID,
        *,
        price_rub: Decimal | None = None,
        price_usd: Decimal | None = None,
        price_eur: Decimal | None = None,
        clear_prices: bool = False,
        clear_price_rub: bool = False,
        clear_price_usd: bool = False,
        clear_price_eur: bool = False,
        description: str | None = None,
        sort_order: int | None = None,
    ) -> ProductPlacement:
        """Per-field override semantics: a value sets the override, ``clear_price_*``
        (or ``clear_prices`` for all three) resets it to NULL (base price); a
        ``description`` writes the default-language key, an empty string removes only
        that key (other languages survive; the column becomes NULL only when empty).
        ``sort_order`` (BF1) sets the storefront order (``0..PLACEMENT_SORT_ORDER_MAX``);
        it is audited as a ``sort_order`` payload key. A sort-only change is one
        ``catalog_change`` with the verb ``set_sort_order``; together with prices /
        description it rides their event."""
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        placement = await self._entity(
            self.placements, tenant_id, placement_id, "placement_not_found"
        )
        if price_rub is not None:
            price_rub = _validate_price(price_rub)
        if price_usd is not None:
            price_usd = _validate_price(price_usd)
        if price_eur is not None:
            price_eur = _validate_price(price_eur)
        if sort_order is not None:
            sort_order = _validate_sort_order(sort_order)
        prices_changed = (
            clear_prices
            or clear_price_rub
            or clear_price_usd
            or clear_price_eur
            or any(p is not None for p in (price_rub, price_usd, price_eur))
        )
        if description is not None:
            description = _validate_placement_description(description)
        # BF1 B4: the requested state already holds -> no audit, no tenant log (like
        # ``set_placement_active``): the same sort order; the same description text or a reset
        # of an override that is already absent in the default language.
        if (
            sort_order is not None
            and sort_order == placement.sort_order
            and not prices_changed
            and description is None
        ):
            self._noop = True
            return placement
        if description is not None and not prices_changed and sort_order is None:
            current = (placement.description_override_i18n or {}).get(
                await self._default_lang(tenant_id)
            )
            if (description == "" and current is None) or description == current:
                self._noop = True
                return placement
        async with self._transaction():
            if clear_prices or clear_price_rub:
                placement.price_override_rub = None
            if clear_prices or clear_price_usd:
                placement.price_override_usd = None
            if clear_prices or clear_price_eur:
                placement.price_override_eur = None
            if price_rub is not None:
                placement.price_override_rub = price_rub
            if price_usd is not None:
                placement.price_override_usd = price_usd
            if price_eur is not None:
                placement.price_override_eur = price_eur
            if description is not None:
                lang = await self._default_lang(tenant_id)
                if description:
                    placement.description_override_i18n = write_i18n(
                        placement.description_override_i18n, lang, description
                    )
                else:
                    data = dict(placement.description_override_i18n or {})
                    data.pop(lang, None)
                    placement.description_override_i18n = data or None
            if sort_order is not None:
                placement.sort_order = sort_order
            await self.session.flush()
            # BF1 A3: the audit / tenant log carries only what was requested - the prices snapshot
            # only with a price change (no «Цены: — / — / —» noise in description / sort events).
            payload: dict[str, Any] = {}
            if prices_changed:
                payload["prices"] = self._placement_prices_payload(placement)
            if description is not None:
                payload["description"] = True
            if sort_order is not None and not prices_changed and description is None:
                # BF1 (4): a sort-only change is its own ``catalog_change``; the verb comes from
                # the ``{"sort_order"}`` mapping (a literal payload, as the AST guard requires).
                await self._audit(
                    actor,
                    tenant_id,
                    "product_change",
                    "product_placement",
                    placement.id,
                    {"sort_order": sort_order},
                )
                return placement
            if sort_order is not None:
                payload["sort_order"] = sort_order
            await self._audit(
                actor,
                tenant_id,
                "price_change" if prices_changed else "product_change",
                "product_placement",
                placement.id,
                payload,
                # A5 (fix-plan 1): the keys are a subset of
                # ``{"prices", "description", "sort_order"}`` - the verb cannot be
                # resolved from them; nothing changed -> no tenant log event.
                log_action="price_change" if prices_changed else "update_description",
                log=prices_changed or description is not None,
            )
            return placement

    async def set_placement_active(
        self, actor: int, tenant_id: UUID, placement_id: UUID, *, flag: bool
    ) -> ProductPlacement:
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        placement = await self._entity(
            self.placements, tenant_id, placement_id, "placement_not_found"
        )
        if placement.is_active == flag:
            self._noop = True
            return placement
        async with self._transaction():
            placement.is_active = flag
            await self.session.flush()
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "product_placement",
                placement.id,
                {"is_active": flag},
            )
            return placement

    async def delete_placement(self, actor: int, tenant_id: UUID, placement_id: UUID) -> None:
        await self._require(actor, tenant_id, PRODUCTS_DELETE, write=True)
        placement = await self._entity(
            self.placements, tenant_id, placement_id, "placement_not_found"
        )
        async with self._transaction():
            await self.placements.soft_delete(placement)
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "product_placement",
                placement.id,
                {"deleted": True},
            )

    # --- bulk editing ---------------------------------------------------------------------

    async def _refuse_base_price_clear(self, tenant_id: UUID, cleared: set[str]) -> None:
        """Service guard (fix-wave III review, variant A): the price of the shop currency
        keeps the product priced - clearing it is refused before any mutation."""
        if (await self._shop_currency(tenant_id)).lower() in cleared:
            raise ValidationError(
                "The price of the shop currency cannot be cleared",
                code="base_price_clear_refused",
            )

    async def _bulk_products(
        self, actor: int, tenant_id: UUID, product_ids: Sequence[UUID]
    ) -> list[Product]:
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        if not product_ids:
            raise ValidationError("Nothing selected", code="nothing_selected")
        ids = list(dict.fromkeys(product_ids))
        rows = await self.products.list_by_ids(self._scope(tenant_id), ids)
        found = {p.id for p in rows}
        if any(pid not in found for pid in ids):
            raise EntityNotFoundError("Product not found", code="product_not_found")
        return list(rows)

    async def _bulk_placements(
        self, actor: int, tenant_id: UUID, placement_ids: Sequence[UUID]
    ) -> list[ProductPlacement]:
        await self._require(actor, tenant_id, PRODUCTS_EDIT, write=True)
        if not placement_ids:
            raise ValidationError("Nothing selected", code="nothing_selected")
        ids = list(dict.fromkeys(placement_ids))
        rows = await self.placements.list_by_ids(self._scope(tenant_id), ids)
        found = {p.id for p in rows}
        if any(pid not in found for pid in ids):
            raise EntityNotFoundError("Placement not found", code="placement_not_found")
        return list(rows)

    async def bulk_set_products_active(
        self, actor: int, tenant_id: UUID, product_ids: Sequence[UUID], *, flag: bool
    ) -> int:
        """One transaction for the batch, one audit row per entity."""
        products = await self._bulk_products(actor, tenant_id, product_ids)
        changed = 0
        async with self._transaction():
            for product in products:
                if product.is_active == flag:
                    continue
                product.is_active = flag
                changed += 1
                await self._audit(
                    actor,
                    tenant_id,
                    "product_change",
                    "product",
                    product.id,
                    {"is_active": flag, "bulk": True},
                )
            await self.session.flush()
            # A1 (fix-plan 1): ONE ``bulk_set_active`` event per call (``details.count``).
            if changed:
                await self.publish_batch_log(actor, tenant_id, "bulk_set_active", changed=changed)
        if not changed:
            self._noop = True
        return changed

    async def reorder_products(
        self, actor: int, tenant_id: UUID, product_ids: Sequence[UUID]
    ) -> int:
        """task-01b п.2: ONE batch for the whole list order.

        Every placement of the given products gets ``sort_order = index of its product``
        in ``product_ids`` (the existing ``product_placements.sort_order`` column, decision 1A:
        no migration). Placements of products outside the list are untouched. The right
        (``products.edit``), the tenant scope and the existence of every product are checked
        on the server; the order follows ``product_ids`` (review F1), all rows are written
        with ONE ``UPDATE ... WHERE product_id IN (...)`` in one transaction (review F11),
        and ONE ``catalog_change`` audit row (``reorder_products``, ``count``) feeds the
        tenant log (review F4).
        """
        products = await self._bulk_products(actor, tenant_id, product_ids)
        order = {pid: index for index, pid in enumerate(dict.fromkeys(product_ids))}
        changed = 0
        async with self._transaction():
            if order:
                result = await self.session.execute(
                    update(ProductPlacement)
                    .where(
                        ProductPlacement.tenant_id == tenant_id,
                        ProductPlacement.product_id.in_(order),
                        ProductPlacement.is_deleted.is_(False),
                    )
                    .values(
                        sort_order=case(
                            *(
                                (ProductPlacement.product_id == pid, index)
                                for pid, index in order.items()
                            ),
                            else_=ProductPlacement.sort_order,
                        )
                    )
                )
                changed = int(result.rowcount or 0)  # type: ignore[attr-defined]
            await self.session.flush()
            if changed:
                await self._audit(
                    actor,
                    tenant_id,
                    "product_change",
                    "product",
                    products[0].id,
                    {"reorder_products": True, "count": changed},
                    log_action="reorder_products",
                )
        if not changed:
            self._noop = True
        return changed

    async def bulk_set_product_prices(
        self,
        actor: int,
        tenant_id: UUID,
        product_ids: Sequence[UUID],
        *,
        price_rub: Decimal | None = None,
        price_usd: Decimal | None = None,
        price_eur: Decimal | None = None,
        clear_price_rub: bool = False,
        clear_price_usd: bool = False,
        clear_price_eur: bool = False,
    ) -> int:
        """Bulk product prices (fix-wave III, task 2): one currency, one price.

        A given value (> 0) is written to its column of every selected product; ``None``
        leaves the column untouched. ``clear_price_*`` (fix-wave III review, variant A)
        resets that column to NULL of every selected product; the price of the shop
        currency cannot be cleared (``base_price_clear_refused``), a column set and
        cleared at once is refused (``invalid_price``). One transaction, one audit row per
        product, the unchanged ``bulk_set_prices`` tenant-log event.
        """
        given, cleared = _base_price_kwargs(
            (price_rub, price_usd, price_eur),
            (clear_price_rub, clear_price_usd, clear_price_eur),
        )
        if not given and not cleared:
            raise ValidationError("Nothing to change", code="nothing_to_change")
        await self._refuse_base_price_clear(tenant_id, cleared)
        products = await self._bulk_products(actor, tenant_id, product_ids)
        for column, value in given.items():
            given[column] = _validate_price(value)
        async with self._transaction():
            for product in products:
                for column, value in given.items():
                    setattr(product, column, value)
                for column in cleared:
                    setattr(product, column, None)
                await self._audit(
                    actor,
                    tenant_id,
                    "price_change",
                    "product",
                    product.id,
                    {"prices": self._product_prices_payload(product), "bulk": True},
                )
            await self.session.flush()
            await self.publish_batch_log(actor, tenant_id, "bulk_set_prices", changed=len(products))
        return len(products)

    async def bulk_set_placements_active(
        self, actor: int, tenant_id: UUID, placement_ids: Sequence[UUID], *, flag: bool
    ) -> int:
        placements = await self._bulk_placements(actor, tenant_id, placement_ids)
        changed = 0
        async with self._transaction():
            for placement in placements:
                if placement.is_active == flag:
                    continue
                placement.is_active = flag
                changed += 1
                await self._audit(
                    actor,
                    tenant_id,
                    "product_change",
                    "product_placement",
                    placement.id,
                    {"is_active": flag, "bulk": True},
                )
            await self.session.flush()
            # A1 (fix-plan 1): ONE ``bulk_set_active`` event per call (``details.count``).
            if changed:
                await self.publish_batch_log(actor, tenant_id, "bulk_set_active", changed=changed)
        if not changed:
            self._noop = True
        return changed

    async def bulk_set_placement_prices(
        self,
        actor: int,
        tenant_id: UUID,
        placement_ids: Sequence[UUID],
        *,
        price_rub: Decimal | None = None,
        price_usd: Decimal | None = None,
        price_eur: Decimal | None = None,
        clear_price_rub: bool = False,
        clear_price_usd: bool = False,
        clear_price_eur: bool = False,
    ) -> int:
        """Bulk override prices (fix-wave III, task 2): one currency, one price.

        A given value (> 0) sets the override in that column of every selected placement;
        ``clear_price_*`` resets it to NULL (base price); a column without either is left
        as is. One transaction, one audit row per placement, the unchanged
        ``bulk_set_prices`` tenant-log event.
        """
        given = {"rub": price_rub, "usd": price_usd, "eur": price_eur}
        cleared = {"rub": clear_price_rub, "usd": clear_price_usd, "eur": clear_price_eur}
        if all(value is None and not cleared[code] for code, value in given.items()):
            raise ValidationError("Nothing to change", code="nothing_to_change")
        for code, value in given.items():
            if value is not None and cleared[code]:
                raise ValidationError(
                    "A price cannot be set and cleared at once", code="invalid_price"
                )
        placements = await self._bulk_placements(actor, tenant_id, placement_ids)
        for code, value in given.items():
            if value is not None:
                given[code] = _validate_price(value)
        async with self._transaction():
            for placement in placements:
                for code, value in given.items():
                    if value is not None:
                        setattr(placement, f"price_override_{code}", value)
                    elif cleared[code]:
                        setattr(placement, f"price_override_{code}", None)
                await self._audit(
                    actor,
                    tenant_id,
                    "price_change",
                    "product_placement",
                    placement.id,
                    {"prices": self._placement_prices_payload(placement), "bulk": True},
                )
            await self.session.flush()
            await self.publish_batch_log(
                actor, tenant_id, "bulk_set_prices", changed=len(placements)
            )
        return len(placements)
