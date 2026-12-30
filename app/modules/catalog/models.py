"""Catalog models (milestone III, task-04): sections -> categories -> subcategories
(M2M), products placed into subcategories, and media-only product items.

Conventions: ``BusinessEntity, Base``; physical ``tenant_id`` FK + index in every
business table; texts are ``Text``; Python ``default=`` mirrors ``server_default``;
localized fields are JSONB ``{"<lang_code>": "<text>"}`` read via
:func:`app.shared_kernel.domain.localization.get_localized`.

FK policy: RESTRICT for reference data / history, CASCADE for pure links. Products are
never duplicated physically: placement into subcategories goes through
``product_placements`` only (no FK from products to subcategories).
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared_kernel.domain.base_entity import BusinessEntity
from app.shared_kernel.infrastructure.database import Base

__all__ = [
    "PRODUCT_ITEM_STATUSES",
    "PRODUCT_MEDIA_TYPES",
    "Category",
    "CategorySubcategory",
    "Product",
    "ProductItem",
    "ProductPlacement",
    "Section",
    "Subcategory",
]

#: ``product_items.media_type`` values (media-only items, no text-only units).
PRODUCT_MEDIA_TYPES: tuple[str, ...] = ("photo", "video", "media_group", "mixed")
#: ``product_items.status`` values; SOLD rows are kept for disputes/statistics in IV.
PRODUCT_ITEM_STATUSES: tuple[str, ...] = ("AVAILABLE", "SOLD", "ARCHIVED")


class Section(BusinessEntity, Base):
    """Top-level catalog section of a shop. ``name_i18n`` is JSONB ``{lang: text}``."""

    __tablename__ = "sections"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name_i18n: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )


class Category(BusinessEntity, Base):
    """Category inside a section. ``section_id`` is mutable (moving = UPDATE);
    RESTRICT guards only a physical purge of a section still in use."""

    __tablename__ = "categories"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    section_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("sections.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    name_i18n: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )


class Subcategory(BusinessEntity, Base):
    """Per-tenant unified subcategory directory; linked to categories via M2M
    ``category_subcategories`` (a subcategory may belong to several categories)."""

    __tablename__ = "subcategories"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name_i18n: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    #: task-01g: StorageService references (``{"card_photo": key}``); the object lives in
    #: MinIO/S3, the DB keeps the key only.
    media: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )


class CategorySubcategory(Base):
    """Category <-> subcategory association (composite PK, no surrogate id, no
    timestamps) - the ``RolePermission`` pattern. Rows are only inserted and deleted.
    ``tenant_id`` is a physical column for scoped reads; ``category_id`` lookups use the
    primary key, ``subcategory_id`` has its own index. CASCADE on both links: a pure
    association never blocks a physical purge."""

    __tablename__ = "category_subcategories"

    category_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("categories.id", ondelete="CASCADE"),
        primary_key=True,
    )
    subcategory_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("subcategories.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


class Product(BusinessEntity, Base):
    """Sellable position. Prices in RUB/USD/EUR are set manually (no auto-conversion),
    ``Numeric(12,2)`` / ``Decimal``, CHECK >= 0 (NULL passes the CHECK). Fix-wave III, task 2:
    the columns are NULLable. A product has >= 1 price; the price in the shop currency
    (``tenant_settings.currency``) is mandatory for the storefront; the other two may be
    filled for a future currency change (a change is refused while an active product has no
    price in the new currency). ``media`` holds StorageService references
    of the product card: a JSONB object or array of references (the upload service owns
    the exact shape). ``is_unlimited`` follows the milestone III contract
    (overrides TZ:475). No FK to subcategories: placement only via ``product_placements``.
    """

    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price_rub >= 0", name="price_rub_non_negative"),
        # task-01h: GIN trigram index for the storefront text search (the IMMUTABLE helper
        # ``catalog_search_text`` and the extension are created by the migration)
        Index(
            "ix_products_search_text_gin",
            text("catalog_search_text(name_i18n, description_i18n) gin_trgm_ops"),
            postgresql_using="gin",
        ),
        CheckConstraint("price_usd >= 0", name="price_usd_non_negative"),
        CheckConstraint("price_eur >= 0", name="price_eur_non_negative"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name_i18n: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    description_i18n: Mapped[dict[str, str] | None] = mapped_column(JSONB, nullable=True)
    media: Mapped[Any] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    price_rub: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    price_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    price_eur: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    is_unlimited: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )


class ProductPlacement(BusinessEntity, Base):
    """Placement of a product into a subcategory (one row per pair). Effective
    price/description = override if set, else the product base value (read logic lives
    in the services). Activity is the mixin ``is_active``. CASCADE from products (pure
    link), RESTRICT from subcategories (reference data).

    ``UNIQUE (product_id, subcategory_id)`` survives soft-delete: the tombstone keeps
    the pair occupied, so re-placing the same pair is ``restore`` of the existing row,
    never a second INSERT (the ``Tenant.slug`` / ``Language.code`` precedent).
    ``restore`` does not re-activate the row (``is_active`` stays ``False``);
    re-activation is an explicit ``is_active=True`` decision of the service (task-05)."""

    __tablename__ = "product_placements"
    __table_args__ = (UniqueConstraint("product_id", "subcategory_id"),)

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
    )
    subcategory_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("subcategories.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    price_override_rub: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    price_override_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    price_override_eur: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    description_override_i18n: Mapped[dict[str, str] | None] = mapped_column(JSONB, nullable=True)


class ProductItem(BusinessEntity, Base):
    """Media-only stock unit of a product. ``description`` is plain text (not i18n).
    ``media`` is JSONB of StorageService/file references and must not be empty.
    ``is_published`` has no default: the value is decided by effective moderation
    (global OR tenant) at creation time. RESTRICT from products keeps SOLD history
    for IV. The partial index ``ix_product_items_purchase_pick`` serves the purchase
    selection ``ORDER BY is_fixed DESC, created_at`` over AVAILABLE published live rows.
    ``uploaded_by`` is the uploader (staff user); ON DELETE SET NULL keeps historical
    units after an account deletion (legacy rows stay NULL - no backfill).
    """

    __tablename__ = "product_items"
    __table_args__ = (
        CheckConstraint(
            "media_type IN ('photo', 'video', 'media_group', 'mixed')", name="media_type"
        ),
        CheckConstraint(
            "jsonb_typeof(media) IN ('object', 'array') "
            "AND media <> '{}'::jsonb AND media <> '[]'::jsonb",
            name="media_non_empty",
        ),
        CheckConstraint("status IN ('AVAILABLE', 'SOLD', 'ARCHIVED')", name="status"),
        Index(
            "ix_product_items_purchase_pick",
            "product_id",
            text("is_fixed DESC"),
            "created_at",
            postgresql_where=text("status = 'AVAILABLE' AND is_published AND NOT is_deleted"),
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("products.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_type: Mapped[str] = mapped_column(Text, nullable=False)
    media: Mapped[Any] = mapped_column(JSONB, nullable=False)
    is_fixed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    is_published: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
