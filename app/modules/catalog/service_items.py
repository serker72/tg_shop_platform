"""Catalog product-items service (task-06, R-III.1).

Media-only units (``photo``/``video``/``media_group``/``mixed``); bytes go to
StorageService (keys ``catalog/items/<tenant>/<uuid>/...``), only references live in the
``media`` JSONB. Effective moderation = ``system_settings.global_requires_moderation OR
tenants.requires_moderation`` read in the creation transaction: ``is_published`` is the
negation. SOLD units are immutable (no edit/archive/delete). Reuses the task-05
``CatalogService`` guards (permission + tenant + transaction + audit) and the
``set_product_media`` storage pattern (compensating delete on rollback).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import structlog
from sqlalchemy import select

from app.modules.catalog.models import Product, ProductItem
from app.modules.catalog.service import CatalogService, _localized, _validate_description
from app.modules.iam.models import Tenant, User
from app.modules.iam.permissions import (
    PRODUCTS_RESTOCK,
    STOCK_MANAGE,
    STOCK_VIEW,
    STOCK_VIEW_OWN,
)
from app.modules.system.models import SystemSettings
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from app.shared_kernel.infrastructure.base_repository import ScopedPage
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    unique_log_key,
)

__all__ = ["CatalogItemsService", "MEDIA_MAX_BYTES", "ProductStock", "media_type_of"]


@dataclass(frozen=True)
class ProductStock:
    """Stock counters of a product (fix-wave III, task 5): ``available`` = not deleted
    AVAILABLE units, ``total`` = every not deleted unit."""

    available: int
    total: int
    #: ``True`` = the caller has only ``stock.view_own``: the counters cover the caller's own
    #: units only (the card marks the line «(ваши)», fix-wave III, task 5).
    own_only: bool = False


_log = structlog.get_logger(__name__)

#: Service-level upload limit (the UI pre-checks the Telegram file_size against it).
MEDIA_MAX_BYTES = 10 * 1024 * 1024

#: A uploaded file: raw bytes + kind (``photo`` or ``video``).
MediaFile = tuple[bytes, str]


def media_type_of(kinds: Sequence[str]) -> str:
    """``media_type`` by content: one file -> its kind; several of one kind ->
    ``media_group``; a mix of photo and video -> ``mixed``."""
    if len(kinds) == 1:
        return kinds[0]
    if len(set(kinds)) > 1:
        return "mixed"
    return "media_group"


class CatalogItemsService(CatalogService):
    """Product-items lifecycle; inherits the catalog guards and repositories."""

    async def _effective_moderation(self, tenant_id: UUID) -> bool:
        """Both flags read together (one request session): global OR tenant."""
        global_flag = await self.session.scalar(select(SystemSettings.global_requires_moderation))
        tenant_flag = await self.session.scalar(
            select(Tenant.requires_moderation).where(Tenant.id == tenant_id)
        )
        return bool(global_flag) or bool(tenant_flag)

    async def _require_view(self, actor: int, tenant_id: UUID) -> bool:
        """OR gate of the stock visibility (stock.view_own feature): ``stock.view``
        (superusers pass it via the snapshot bypass) -> the whole stock; only
        ``stock.view_own`` -> own uploads. Returns ``True`` for the own-only mode.
        The rule lives here, NOT in ``PermissionSnapshot.decide``."""
        try:
            await self._require(actor, tenant_id, STOCK_VIEW)
        except PermissionDeniedError:
            await self._require(actor, tenant_id, STOCK_VIEW_OWN)
            return True
        return False

    async def _actor_user_id(self, actor: int) -> UUID:
        """users.id by the actor's Telegram id (mailings pattern); no silent create.
        Resolver convention (iam/models.py): only ``is_active AND NOT is_deleted``."""
        user_id = (
            await self.session.scalars(
                select(User.id).where(
                    User.telegram_user_id == actor,
                    User.is_active.is_(True),
                    User.is_deleted.is_(False),
                )
            )
        ).one_or_none()
        if user_id is None:
            raise EntityNotFoundError("User not found", code="user_not_found")
        return user_id

    async def effective_moderation(self, actor: int, tenant_id: UUID) -> bool:
        await self._require_view(actor, tenant_id)
        return await self._effective_moderation(tenant_id)

    async def upload_item(
        self,
        actor: int,
        tenant_id: UUID,
        product_id: UUID,
        *,
        files: Sequence[MediaFile],
        description: str | None = None,
    ) -> ProductItem:
        await self._require(actor, tenant_id, PRODUCTS_RESTOCK, write=True)
        uploader_id = await self._actor_user_id(actor)
        product = await self._entity(self.products, tenant_id, product_id, "product_not_found")
        if not files:
            raise ValidationError("Media is required", code="media_required")
        kinds = [kind for _, kind in files]
        if any(kind not in ("photo", "video") for kind in kinds):
            raise ValidationError("Unsupported media kind", code="invalid_media")
        for data, _kind in files:
            if not data:
                raise ValidationError("Empty media file", code="invalid_media")
            if len(data) > MEDIA_MAX_BYTES:
                raise ValidationError("Media file too large", code="media_too_large")
        if description is not None:
            description = _validate_description(description)
        media_type = media_type_of(kinds)
        item_uuid = uuid4()
        refs: list[dict[str, str]] = []
        keys: list[str] = []
        try:
            # The whole save loop is inside the compensation scope: a failure on the
            # N-th file rolls back the already saved 1..N-1 keys (no orphans).
            for index, (data, kind) in enumerate(files):
                if kind == "photo":
                    ext = "png" if data.startswith(b"\x89PNG\r\n\x1a\n") else "jpg"
                else:
                    ext = "mp4"
                key = f"catalog/items/{tenant_id}/{item_uuid}/{index}.{ext}"
                await self.storage.save(key, data)
                keys.append(key)
                refs.append({"key": key, "kind": kind})
            async with self._transaction():
                published = not await self._effective_moderation(tenant_id)
                item = await self.items.create(
                    ProductItem(
                        tenant_id=tenant_id,
                        product_id=product.id,
                        uploaded_by=uploader_id,
                        description=description,
                        media_type=media_type,
                        media={"files": refs},
                        is_fixed=False,
                        is_published=published,
                        status="AVAILABLE",
                    )
                )
                await self._audit(
                    actor,
                    tenant_id,
                    "product_change",
                    "product_item",
                    item.id,
                    {
                        "media_type": media_type,
                        "is_published": published,
                        **await self._unit_audit_details(tenant_id, item),
                    },
                )
                # Tenant log: ONE stock_upload per upload call (= one user batch), same tx.
                await self._publish_stock_upload(actor, tenant_id, product, keys)
        except BaseException:
            for key in keys:
                try:
                    await self.storage.delete(key)
                except Exception as error:  # noqa: BLE001 - best-effort compensation
                    _log.warning(
                        "catalog_item_media_orphan",
                        key=key,
                        error_type=type(error).__name__,
                    )
            raise
        return item

    async def get_item(self, actor: int, tenant_id: UUID, item_id: UUID) -> ProductItem:
        own_only = await self._require_view(actor, tenant_id)
        item = await self._entity(self.items, tenant_id, item_id, "item_not_found")
        if own_only and item.uploaded_by != await self._actor_user_id(actor):
            # Foreign or legacy (NULL author) unit: do not reveal its existence (fork 6).
            raise EntityNotFoundError("Item not found", code="item_not_found")
        return item

    async def _mutable_item(self, actor: int, tenant_id: UUID, item_id: UUID) -> ProductItem:
        """Lock the row (``FOR UPDATE`` + ``populate_existing``) so a concurrent purchase
        (task-08) cannot flip it to SOLD between the check and the mutation."""
        item = await self.items.get_locked(item_id)
        if item is None or item.tenant_id != tenant_id:
            raise EntityNotFoundError("Item not found", code="item_not_found")
        if item.status == "SOLD":
            raise DomainError("Sold item is immutable", code="item_sold")
        return item

    async def list_items(
        self, actor: int, tenant_id: UUID, product_id: UUID, *, sold_only: bool = False
    ) -> ScopedPage[ProductItem]:
        """Units of the product; ``sold_only`` - the read-only «Проданные» view (task-01b п.18)."""
        own_only = await self._require_view(actor, tenant_id)
        await self._entity(self.products, tenant_id, product_id, "product_not_found")
        conditions: list[Any] = [ProductItem.product_id == product_id]
        if sold_only:
            conditions.append(ProductItem.status == "SOLD")
        if own_only:
            # Author filter INSIDE the SQL window: cap/truncated stay honest.
            conditions.append(ProductItem.uploaded_by == await self._actor_user_id(actor))
        return await self.items.list_filtered(self._scope(tenant_id), *conditions)

    async def product_stock(self, actor: int, tenant_id: UUID, product_id: UUID) -> ProductStock:
        """Stock counters of ONE product for the card (fix-wave III, task 5): one aggregate
        query, soft-deleted units excluded. Gate: ``stock.view`` (whole stock) or
        ``stock.view_own`` (own units only, same rule as :meth:`list_items`).
        """
        own_only = await self._require_view(actor, tenant_id)
        await self._entity(self.products, tenant_id, product_id, "product_not_found")
        rows = await self.items.stock_by_products(
            self._scope(tenant_id),
            [product_id],
            uploaded_by=await self._actor_user_id(actor) if own_only else None,
        )
        available, total = rows.get(product_id, (0, 0))
        return ProductStock(available=available, total=total, own_only=own_only)

    async def list_pending(self, actor: int, tenant_id: UUID) -> ScopedPage[ProductItem]:
        """Approval queue: unpublished AVAILABLE units of the caller's tenant."""
        await self._require(actor, tenant_id, STOCK_MANAGE, write=True)
        return await self.items.list_filtered(
            self._scope(tenant_id),
            ProductItem.is_published.is_(False),
            ProductItem.status == "AVAILABLE",
        )

    async def count_pending(self, actor: int, tenant_id: UUID) -> int:
        """Number of units awaiting approval (the F11 indicator); the queue's own gate and
        predicate, as a SQL ``COUNT`` (not capped like the page)."""
        await self._require(actor, tenant_id, STOCK_MANAGE, write=True)
        return await self.items.count_filtered(
            self._scope(tenant_id),
            ProductItem.is_published.is_(False),
            ProductItem.status == "AVAILABLE",
        )

    async def approve_item(self, actor: int, tenant_id: UUID, item_id: UUID) -> ProductItem:
        await self._require(actor, tenant_id, STOCK_MANAGE, write=True)
        item = await self._mutable_item(actor, tenant_id, item_id)
        if item.status != "AVAILABLE":
            raise DomainError("Only AVAILABLE items can be approved", code="item_not_available")
        if item.is_published:
            self._noop = True
            return item
        async with self._transaction():
            item.is_published = True
            await self.session.flush()
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "product_item",
                item.id,
                {"approved": True, **await self._unit_audit_details(tenant_id, item)},
            )
            await self._publish_stock_change(actor, tenant_id, "approve", item, {})
            return item

    async def reject_item(self, actor: int, tenant_id: UUID, item_id: UUID) -> None:
        await self._require(actor, tenant_id, STOCK_MANAGE, write=True)
        item = await self._mutable_item(actor, tenant_id, item_id)
        if item.status != "AVAILABLE":
            raise DomainError("Only AVAILABLE items can be rejected", code="item_not_available")
        async with self._transaction():
            await self.items.soft_delete(item)
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "product_item",
                item.id,
                {"rejected": True, **await self._unit_audit_details(tenant_id, item)},
            )
            await self._publish_stock_change(actor, tenant_id, "reject", item, {"rejected": True})

    async def set_item_fixed(
        self, actor: int, tenant_id: UUID, item_id: UUID, *, flag: bool
    ) -> ProductItem:
        await self._require(actor, tenant_id, STOCK_MANAGE, write=True)
        item = await self._mutable_item(actor, tenant_id, item_id)
        if item.is_fixed == flag:
            self._noop = True
            return item
        async with self._transaction():
            item.is_fixed = flag
            await self.session.flush()
            await self._audit(
                actor,
                tenant_id,
                "product_change",
                "product_item",
                item.id,
                {
                    "is_fixed": flag,
                    **await self._unit_audit_details(tenant_id, item, with_description=False),
                },
            )
            await self._publish_stock_change(
                actor, tenant_id, "set_fixed", item, {"is_fixed": flag}
            )
            return item

    async def update_item_description(
        self, actor: int, tenant_id: UUID, item_id: UUID, *, description: str | None
    ) -> ProductItem:
        """Optional plain-text description (not i18n); ``None`` clears it. SOLD immutable."""
        await self._require(actor, tenant_id, STOCK_MANAGE, write=True)
        item = await self._mutable_item(actor, tenant_id, item_id)
        value = _validate_description(description) if description is not None else None
        if item.description == value:
            self._noop = True
            return item
        async with self._transaction():
            item.description = value
            await self.session.flush()
            await self._audit(
                actor, tenant_id, "product_change", "product_item", item.id, {"description": True}
            )
            await self._publish_stock_change(
                actor, tenant_id, "update_description", item, {"description": value}
            )
            return item

    async def archive_item(self, actor: int, tenant_id: UUID, item_id: UUID) -> ProductItem:
        await self._require(actor, tenant_id, STOCK_MANAGE, write=True)
        item = await self._mutable_item(actor, tenant_id, item_id)
        if item.status != "AVAILABLE":
            raise DomainError("Only AVAILABLE items can be archived", code="item_not_available")
        async with self._transaction():
            item.status = "ARCHIVED"
            await self.session.flush()
            await self._audit(
                actor, tenant_id, "product_change", "product_item", item.id, {"archived": True}
            )
            await self._publish_stock_change(actor, tenant_id, "archive", item, {})
            return item

    # --- tenant log sources (milestone III, stream ``catalog``) ---------------------------

    async def _unit_audit_details(
        self, tenant_id: UUID, item: Any, *, with_description: bool = True
    ) -> dict[str, Any]:
        """task-01c (decision 2A): the details of a unit operation written to the PG audit
        next to the minimal payload - the localized product title (tenant default language,
        the same source as the tenant log), the description / text of the unit and the MinIO
        keys of its media (the files themselves stay in the storage)."""
        details: dict[str, Any] = {
            "product_title": "",
            "item_media_keys": [],
        }
        if with_description:
            details["item_description"] = str(getattr(item, "description", "") or "")
        try:
            details["item_media_keys"] = [
                str(entry["key"])
                for entry in (getattr(item, "media", None) or {}).get("files", [])
                if isinstance(entry, dict) and entry.get("key")
            ]
            product_id = getattr(item, "product_id", None)
            if product_id is not None:
                details["product_title"] = await self.log_entity_title(
                    tenant_id, "product", product_id
                )
        except Exception:  # noqa: BLE001 - the audit details are best-effort, same tx
            _log.warning("unit_audit_details_unavailable", tenant_id=str(tenant_id))
        return details

    async def _publish_stock_upload(
        self, actor: int, tenant_id: UUID, product: Product, keys: Sequence[str]
    ) -> None:
        """ONE ``stock_upload`` per upload call = one user batch: an album is ONE call that
        creates ONE unit with several media files; single photos are separate units and
        separate calls (nothing to aggregate above the service). ``items_count`` = units
        created by the call; ``media_keys`` = first <=10 storage keys. Same transaction.
        """
        if self._tenant_log is None:
            return
        lang = await self._default_lang(tenant_id)
        await self._tenant_log.publish(
            self.session,
            tenant_id=tenant_id,
            stream=LogStream.STOCK,
            event_type=TenantLogEventType.STOCK_UPLOAD,
            payload={
                "product_id": str(product.id),
                "product_title": _localized(getattr(product, "name_i18n", None), lang),
                "items_count": 1,
                "media_keys": list(keys[:10]),
                "actor_display": await self.log_actor_display(actor),
            },
            idempotency_key=unique_log_key(TenantLogEventType.STOCK_UPLOAD),
        )

    async def _publish_stock_change(
        self, actor: int, tenant_id: UUID, action: str, item: ProductItem, details: dict[str, Any]
    ) -> None:
        """``stock_item_change`` (approve / reject / set_fixed / update_description / archive)
        inside the mutation transaction; ``details`` = reason / price / description fields."""
        if self._tenant_log is None:
            return
        await self._tenant_log.publish(
            self.session,
            tenant_id=tenant_id,
            stream=LogStream.STOCK,
            event_type=TenantLogEventType.STOCK_ITEM_CHANGE,
            payload={
                "action": action,
                "item_id": str(item.id),
                "product_title": await self.log_entity_title(tenant_id, "product", item.product_id),
                "actor_display": await self.log_actor_display(actor),
                "details": details,
            },
            idempotency_key=unique_log_key(TenantLogEventType.STOCK_ITEM_CHANGE),
        )
