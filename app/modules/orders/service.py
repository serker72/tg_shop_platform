"""Atomic purchase service (milestone III, task-08, R-III.1/S-III.1, R6, S5).

One transaction, all-or-nothing: lock the balance (FOR UPDATE +
populate_existing), check sufficiency, INSERT the order, append the PURCHASE
ledger row (reference ``order:<id>``), move the balance, pick the units and link
them. Finite products: N units ``ORDER BY is_fixed DESC, created_at ASC
FOR UPDATE SKIP LOCKED LIMIT N`` -> SOLD (kept, never deleted). Unlimited
(approved mechanics): quantity is fixed 1, ONE live published unit is picked
WITHOUT FOR UPDATE SKIP LOCKED and stays AVAILABLE. The ``balance_change``
audit row is written by SqlAuditLogger inside the transaction; the click-log is
best-effort after commit (S5: a logging failure never breaks the purchase).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import structlog
from sqlalchemy import Select, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing.currency_lock import tenant_currency_stmt
from app.modules.billing.models import ledger_reference
from app.modules.billing.service import BalanceService
from app.modules.bot_manager.models import Customer
from app.modules.catalog.models import (
    Category,
    CategorySubcategory,
    ProductItem,
    ProductPlacement,
    Section,
    Subcategory,
)
from app.modules.catalog.service_storefront import StorefrontService
from app.modules.iam.models import TenantSettings
from app.modules.logging.events import ActivityEvent, AuditEvent
from app.modules.logging.ports import ActivityLogger, AuditLogger
from app.modules.orders.models import Order, OrderItem
from app.shared_kernel.domain.exceptions import DomainError, EntityNotFoundError, ValidationError
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    log_display,
    tenant_log_idempotency_key,
)

__all__ = [
    "PURCHASE_MAX_QUANTITY",
    "PurchaseResult",
    "PurchaseService",
    "ensure_sufficient",
    "purchase_pick_stmt",
]

_log = structlog.get_logger(__name__)

#: Server-side cap of units per purchase (review B4, decision 3A).
PURCHASE_MAX_QUANTITY = 10


@dataclass(frozen=True, slots=True)
class PurchaseResult:
    """Outcome of a successful purchase: the order, the delivered units, remainder."""

    order: Order
    items: tuple[ProductItem, ...]
    balance_after: Decimal
    product_name: str


def purchase_pick_stmt(
    tenant_id: UUID, product_id: UUID, quantity: int, *, is_unlimited: bool
) -> Select[Any]:
    """The unit-selection statement (EXPLAIN-tested against
    ``ix_product_items_purchase_pick``, task-04 F4). The generic-plan EXPLAIN
    test compiles THIS statement with bind params (W5-fix B2: no SQL copy).

    Finite: ``FOR UPDATE SKIP LOCKED LIMIT N`` + ``populate_existing`` (a locked
    row must overwrite a stale identity-map object). Unlimited: plain
    ``LIMIT 1`` - no row lock, no SOLD (approved mechanics).
    """
    stmt = (
        select(ProductItem)
        .where(
            ProductItem.tenant_id == tenant_id,
            ProductItem.product_id == product_id,
            ProductItem.status == "AVAILABLE",
            # plain boolean forms: PG's partial-index predicate prover rejects
            # ``is_published IS TRUE`` against ``WHERE is_published``, so the planner
            # would fall back to ix_product_items_product_id + Sort (EXPLAIN-tested)
            ProductItem.is_published,
            ProductItem.is_active.is_(True),
            ~ProductItem.is_deleted,
        )
        .order_by(ProductItem.is_fixed.desc(), ProductItem.created_at.asc())
        .limit(1 if is_unlimited else quantity)
    )
    if not is_unlimited:
        stmt = stmt.with_for_update(skip_locked=True).execution_options(populate_existing=True)
    return stmt


def ensure_sufficient(amount: Decimal, total: Decimal) -> None:
    """Refuse a purchase the balance cannot cover (unit-tested)."""
    if amount < total:
        raise DomainError("Insufficient funds", code="insufficient_funds")


def _localized(value: Any, lang: str | None = None) -> str:
    """``name_i18n`` (JSONB {lang: title}) -> the title in the tenant default language
    (``lang``), else the Russian one, else any first one."""
    if isinstance(value, dict):
        wanted = (lang or "").strip() or "ru"
        return str(value.get(wanted) or value.get("ru") or next(iter(value.values()), "")).strip()
    return str(value or "").strip()


class PurchaseService:
    """Customer-facing purchase; no IAM permissions (the buyer is a Customer)."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        audit: AuditLogger,
        activity: ActivityLogger,
        tenant_log: TenantLogPublisher | None = None,
    ) -> None:
        self._session = session
        self._audit = audit
        self._activity = activity
        self._balances = BalanceService(session)
        #: Tenant log source (milestone III, stream ``clients``); ``None`` -> nothing published.
        self._tenant_log = tenant_log

    async def _get_or_create_customer(self, tenant_id: UUID, telegram_user_id: int) -> Customer:
        """The buyer's Customer row (UNIQUE (tenant_id, telegram_user_id) slot)."""
        await self._session.scalar(
            insert(Customer)
            .values(id=uuid4(), tenant_id=tenant_id, telegram_user_id=telegram_user_id)
            .on_conflict_do_nothing(constraint="uq_customers_tenant_id_telegram_user_id")
            .returning(Customer.id)
        )
        customer = await self._session.scalar(
            select(Customer).where(
                Customer.tenant_id == tenant_id, Customer.telegram_user_id == telegram_user_id
            )
        )
        if customer is None:  # pragma: no cover - the row exists after the upsert
            raise DomainError("Customer not found", code="customer_not_found")
        return customer

    async def _purchase_details(
        self,
        *,
        tenant_id: UUID,
        placement_id: UUID,
        items: tuple[Any, ...],
        lang: str | None = None,
    ) -> dict[str, Any]:
        """task-01c (remarks 8/9): the details of the delivered goods shared by the tenant
        log and the PG audit row: the full path ``раздел → категория → подкатегория``, the
        description / text of the delivered units and the MinIO keys of their media."""
        rows = (
            await self._session.execute(
                # A subcategory may sit in several categories (task-01g M2M): the path
                # follows the first category link of the placement's subcategory.
                select(Section, Category, Subcategory)
                .join(ProductPlacement, ProductPlacement.subcategory_id == Subcategory.id)
                .join(CategorySubcategory, CategorySubcategory.subcategory_id == Subcategory.id)
                .join(Category, Category.id == CategorySubcategory.category_id)
                .join(Section, Section.id == Category.section_id)
                .where(ProductPlacement.id == placement_id, ProductPlacement.tenant_id == tenant_id)
                .order_by(Category.sort_order, Category.id)
                .limit(1)
            )
        ).all()
        path = ""
        if rows:
            section, category, subcategory = rows[0]
            path = " → ".join(
                part
                for part in (
                    _localized(section.name_i18n, lang),
                    _localized(category.name_i18n, lang),
                    _localized(subcategory.name_i18n, lang),
                )
                if part
            )
        descriptions = [
            str(getattr(item, "description", "") or "").strip()
            for item in items
            if str(getattr(item, "description", "") or "").strip()
        ]
        media_keys: list[str] = []
        for item in items:
            media = getattr(item, "media", None)
            files = media.get("files") if isinstance(media, dict) else None
            for entry in files or []:
                if isinstance(entry, dict) and entry.get("key"):
                    media_keys.append(str(entry["key"]))
        return {
            "category_path": path,
            "item_description": "\n".join(dict.fromkeys(descriptions)),
            "item_media_keys": media_keys,
        }

    async def _publish_purchase_log(
        self,
        *,
        tenant_id: UUID,
        order: Order,
        customer: Customer,
        card: Any,
        placement_id: UUID,
        lang: str | None,
        total: Decimal,
        balance_after: Decimal,
        default_language: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        """Append ``purchase`` to ``tenant.logs`` INSIDE the purchase transaction.

        ``purchase_number`` = every order of the customer in this shop INCLUDING the current
        one (``COUNT(*)`` after the flush; the balance ``FOR UPDATE`` serializes the customer's
        purchases). Titles follow the tenant default language, not the buyer's locale. No
        publisher / no enabled channel -> nothing (the business result never depends on it).
        """
        if self._tenant_log is None:
            return
        purchase_number = int(
            await self._session.scalar(
                select(func.count())
                .select_from(Order)
                .where(Order.tenant_id == tenant_id, Order.customer_id == customer.id)
            )
            or 0
        )
        product_title = card.name
        if lang and lang != default_language:
            default_card = await StorefrontService(self._session).get_card(
                tenant_id, placement_id, default_language
            )
            if default_card is not None:
                product_title = default_card.name
        await self._tenant_log.publish(
            self._session,
            tenant_id=tenant_id,
            stream=LogStream.CLIENTS,
            event_type=TenantLogEventType.PURCHASE,
            payload={
                "order_id": str(order.id),
                "customer_id": str(customer.id),
                "customer_display": log_display(
                    username=customer.username, telegram_id=customer.telegram_user_id
                ),
                "product_id": str(card.product_id),
                "product_title": product_title,
                "quantity": order.quantity,
                "amount": str(total),
                "currency": order.currency,
                "balance_after": str(balance_after),
                "purchase_number": purchase_number,
                # task-01c (remark 8): path / description / media of the delivered goods
                **(details or {}),
            },
            idempotency_key=tenant_log_idempotency_key(TenantLogEventType.PURCHASE, order.id),
        )

    async def purchase(
        self,
        tenant_id: UUID,
        telegram_user_id: int,
        placement_id: UUID,
        quantity: int,
        *,
        telegram_bot_id: int = 0,
        lang: str | None = None,
        expected_total: Decimal | None = None,
    ) -> PurchaseResult:
        """Buy ``quantity`` units of the placement's product from the balance.

        Raises ``DomainError`` with codes: ``store_closed``, ``product_not_found``,
        ``invalid_quantity`` (unlimited is fixed 1), ``insufficient_funds``,
        ``not_enough_items`` (finite stock exhausted / locked), ``purchase_failed``,
        ``buy_disabled`` (the shop gate is off), ``invalid_price`` (legacy zero price),
        ``price_changed`` (the confirmed total / the shop currency changed since the showcase).
        Every failure rolls the whole transaction back: no order, no ledger row,
        no SOLD, no balance change.
        """
        if quantity < 1 or quantity > PURCHASE_MAX_QUANTITY:
            raise ValidationError("Quantity out of range", code="invalid_quantity")
        storefront = StorefrontService(self._session)
        ctx = await storefront.context(tenant_id)
        if ctx is None:
            raise DomainError("Store is closed", code="store_closed")
        # Server-side gate (review B5, decision 4A): browsing stays open, buying does not.
        buy_enabled = await self._session.scalar(
            select(TenantSettings.is_buy_enabled).where(TenantSettings.tenant_id == tenant_id)
        )
        if buy_enabled is False:
            raise DomainError("Purchases are disabled", code="buy_disabled")
        card = await storefront.get_card(tenant_id, placement_id, lang or ctx.default_language)
        if card is None:
            raise EntityNotFoundError("Product not found", code="product_not_found")
        if card.is_unlimited and quantity != 1:
            raise ValidationError("Unlimited quantity is fixed to 1", code="invalid_quantity")
        total = (card.price * quantity).quantize(Decimal("0.01"))
        # Legacy rows may carry a zero price (admin validation now refuses it):
        # a domain error, never a ledger IntegrityError (fix-wave 2).
        if card.price <= 0 or total <= 0:
            raise DomainError("Product price must be positive", code="invalid_price")
        # One-shot token value (review B6): the confirmed total must still hold.
        if expected_total is not None and total != expected_total:
            raise DomainError("Price changed since confirmation", code="price_changed")
        customer = await self._get_or_create_customer(tenant_id, telegram_user_id)
        try:
            # 0. (F1, fix-wave B2/B3) The order and the ledger row are the shop's money history:
            # read the currency FOR SHARE first - every money path locks ``tenant_settings`` (S)
            # before the balance (X), so the currency guard (FOR UPDATE + money history) cannot
            # commit in between. The storefront context above is a plain SELECT: a currency that
            # changed since then (the prices are in THAT currency) refuses the purchase.
            locked = await self._session.scalar(tenant_currency_stmt(tenant_id))
            if locked is not None and locked != ctx.currency:
                raise DomainError("Currency changed since the showcase", code="price_changed")
            currency = locked or ctx.currency
            # 1. Lock the balance and check sufficiency (FOR UPDATE + populate_existing).
            await self._balances.get_or_create(tenant_id, customer.id)
            balance = await self._balances.get_locked(tenant_id, customer.id)
            if balance is None:  # pragma: no cover - created above in this transaction
                raise DomainError("Balance not found", code="balance_not_found")
            ensure_sufficient(balance.amount, total)
            # 2. Order + PURCHASE ledger row + balance movement (same transaction).
            order = Order(
                id=uuid4(),
                tenant_id=tenant_id,
                customer_id=customer.id,
                product_id=card.product_id,
                quantity=quantity,
                is_unlimited=card.is_unlimited,
                currency=currency,
                unit_price=card.price,
                total_amount=total,
                status="PAID",
            )
            self._session.add(order)
            await self._session.flush()
            reference = ledger_reference("order", order.id)
            await self._balances.append(
                tenant_id=tenant_id,
                customer_id=customer.id,
                entry_type="PURCHASE",
                amount=-total,
                currency=currency,
                reference=reference,
            )
            # 3. Pick the units: finite -> SOLD, unlimited -> stays AVAILABLE.
            items = tuple(
                (
                    await self._session.scalars(
                        purchase_pick_stmt(
                            tenant_id, card.product_id, quantity, is_unlimited=card.is_unlimited
                        )
                    )
                ).all()
            )
            expected = 1 if card.is_unlimited else quantity
            if len(items) < expected:
                raise DomainError("Not enough items available", code="not_enough_items")
            for item in items:
                if not card.is_unlimited:
                    item.status = "SOLD"
                self._session.add(
                    OrderItem(
                        tenant_id=tenant_id,
                        order_id=order.id,
                        product_item_id=item.id,
                        is_unlimited=card.is_unlimited,
                    )
                )
            await self._session.flush()
            # Tenant log event (same transaction, before the commit; ``clients`` stream).
            # task-01c (Stage E, B): the details are computed ONCE per purchase and shared
            # by the tenant log and the PG audit row (one SELECT with the path joins).
            details = await self._purchase_details(
                tenant_id=tenant_id,
                placement_id=placement_id,
                items=items,
                lang=ctx.default_language,
            )
            await self._publish_purchase_log(
                tenant_id=tenant_id,
                order=order,
                customer=customer,
                card=card,
                placement_id=placement_id,
                lang=lang,
                total=total,
                balance_after=balance.amount,
                default_language=ctx.default_language,
                details=details,
            )
            # 4. Financial audit inside the transaction (errors roll everything back).
            remainder = balance.amount
            await self._audit.record(
                self._session,
                AuditEvent(
                    actor_type="user",
                    actor_id=telegram_user_id,
                    telegram_bot_id=telegram_bot_id or None,
                    action="balance_change",
                    tenant_id=tenant_id,
                    entity_type="order",
                    entity_id=order.id,
                    payload={
                        "amount": str(-total),
                        "currency": currency,
                        "balance_after": str(remainder),
                        "reference": reference,
                    },
                    result="success",
                ),
            )
            # task-01c (remark 9): the full purchase details go to the PG audit as well -
            # the row is the source of truth when the TG log group is deleted / unavailable.
            await self._audit.record(
                self._session,
                AuditEvent(
                    actor_type="user",
                    actor_id=telegram_user_id,
                    telegram_bot_id=telegram_bot_id or None,
                    action="purchase",
                    tenant_id=tenant_id,
                    entity_type="order",
                    entity_id=order.id,
                    payload={
                        "customer_id": str(customer.id),
                        "product_id": str(card.product_id),
                        "product_title": card.name,
                        "quantity": order.quantity,
                        "amount": str(total),
                        "currency": currency,
                        **details,
                    },
                    result="success",
                ),
            )
            await self._session.commit()
        except SQLAlchemyError as exc:
            await self._session.rollback()
            _log.warning("purchase_failed", error_type=type(exc).__name__)
            raise DomainError("Purchase failed", code="purchase_failed") from None
        except BaseException:
            await self._session.rollback()
            raise
        # 5. Click-log is best-effort AFTER commit (S5): a failure never breaks the purchase.
        try:
            self._activity.log(
                ActivityEvent(
                    telegram_bot_id=telegram_bot_id,
                    action_type="purchase",
                    tenant_id=tenant_id,
                    telegram_user_id=telegram_user_id,
                    entity_type="order",
                    entity_id=order.id,
                    order_id=order.id,
                    product_id=card.product_id,
                    metadata={"quantity": quantity, "total": str(total), "currency": currency},
                    result="success",
                )
            )
        except Exception as error:  # noqa: BLE001 - S5: the click-log must never break a purchase
            _log.warning("purchase_click_log_failed", error_type=type(error).__name__)
        return PurchaseResult(
            order=order, items=items, balance_after=remainder, product_name=card.name
        )
