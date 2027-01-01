"""«👥 Покупатели» (task-01d): tenant-scoped search over ``customers``.

* search by ``telegram_user_id`` (pure digits) or by ``username`` (case-insensitive,
  an optional leading ``@`` is stripped);
* activity filters: ``all`` (no condition), ``purchased`` (there are ``orders``),
  ``topped`` (there are ``DEPOSIT`` rows in ``balance_transactions``);
* server-side pagination (``page`` is 0-based, clamped to the last page).

``build_query`` is pure (no DB access) so it is unit-tested by compiling the SQL.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing.models import BalanceTransaction
from app.modules.bot_manager.models import Customer, CustomerSanction
from app.modules.orders.models import Order

__all__ = [
    "BUYERS_FILTERS",
    "BUYERS_PAGE_SIZE",
    "BuyerRow",
    "BuyersService",
]

#: Filters of the «Покупатели» section.
BUYERS_FILTERS: tuple[str, ...] = ("all", "purchased", "topped", "muted")
#: Rows per page of the buyers list.
BUYERS_PAGE_SIZE = 10


@dataclass(frozen=True, slots=True)
class BuyerRow:
    """Lightweight projection returned by :class:`BuyersService`."""

    id: UUID
    telegram_user_id: int
    username: str | None
    is_muted: bool = False


class BuyersService:
    """Queries of the «Покупатели» window; ``session=None`` is allowed for pure ``build_query``."""

    def __init__(self, session: AsyncSession | None) -> None:
        self._session = session

    def build_query(
        self,
        tenant_id: UUID,
        query: str | None = None,
        filter: str | None = None,
        *,
        now: datetime | None = None,
    ) -> Any:
        """Tenant-scoped ``SELECT Customer`` with the search text and the activity filter."""
        stmt = select(Customer).where(Customer.tenant_id == tenant_id)
        text = (query or "").strip()
        if text:
            if text.isascii() and text.isdigit():
                stmt = stmt.where(Customer.telegram_user_id == int(text))
            else:
                name = text.lstrip("@").strip()
                if name:
                    escaped = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    stmt = stmt.where(Customer.username.ilike(f"%{escaped}%", escape="\\"))
        kind = (filter or "all").strip().lower()
        if kind == "purchased":
            stmt = stmt.where(
                Customer.id.in_(select(Order.customer_id).where(Order.tenant_id == tenant_id))
            )
        elif kind == "topped":
            stmt = stmt.where(
                Customer.id.in_(
                    select(BalanceTransaction.customer_id).where(
                        BalanceTransaction.tenant_id == tenant_id,
                        BalanceTransaction.type == "DEPOSIT",
                    )
                )
            )
        elif kind == "muted":
            moment = now if now is not None else datetime.now(UTC)
            stmt = stmt.where(
                Customer.id.in_(
                    select(CustomerSanction.customer_id).where(
                        CustomerSanction.tenant_id == tenant_id,
                        CustomerSanction.revoked_at.is_(None),
                        or_(
                            CustomerSanction.expires_at.is_(None),
                            CustomerSanction.expires_at > moment,
                        ),
                    )
                )
            )
        return stmt.order_by(Customer.telegram_user_id)

    async def _muted_ids(
        self,
        tenant_id: UUID,
        customer_ids: list[UUID],
        *,
        now: datetime | None = None,
    ) -> set[UUID]:
        if self._session is None or not customer_ids:
            return set()
        moment = now if now is not None else datetime.now(UTC)
        rows = await self._session.scalars(
            select(CustomerSanction.customer_id).where(
                CustomerSanction.tenant_id == tenant_id,
                CustomerSanction.customer_id.in_(customer_ids),
                CustomerSanction.revoked_at.is_(None),
                or_(
                    CustomerSanction.expires_at.is_(None),
                    CustomerSanction.expires_at > moment,
                ),
            )
        )
        return set(rows.all())

    async def get_customer(
        self,
        tenant_id: UUID,
        customer_id: UUID,
        *,
        now: datetime | None = None,
    ) -> BuyerRow | None:
        """Fetch a single tenant-scoped buyer with its active mute flag."""
        if self._session is None:
            return None
        row = await self._session.scalar(
            select(Customer).where(
                Customer.tenant_id == tenant_id,
                Customer.id == customer_id,
            )
        )
        if row is None:
            return None
        muted = await self._muted_ids(tenant_id, [row.id], now=now)
        return BuyerRow(
            id=row.id,
            telegram_user_id=row.telegram_user_id,
            username=row.username,
            is_muted=row.id in muted,
        )

    async def search(
        self,
        tenant_id: UUID,
        *,
        query: str | None = None,
        filter: str | None = None,
        page: int = 0,
        page_size: int = BUYERS_PAGE_SIZE,
    ) -> Any:
        """One page of the buyers list: ``items``, ``pages``, ``page`` (0-based, clamped)."""
        if page_size < 1:
            raise ValueError("page_size must be >= 1")
        if self._session is None:
            return SimpleNamespace(items=[], pages=0, page=0)
        moment = datetime.now(UTC)
        base = self.build_query(tenant_id, query=query, filter=filter, now=moment)
        total = int(
            await self._session.scalar(select(func.count()).select_from(base.subquery())) or 0
        )
        pages = (total + page_size - 1) // page_size
        current = max(0, min(pages - 1, int(page))) if pages else 0
        rows = (
            await self._session.scalars(base.limit(page_size).offset(current * page_size))
        ).all()
        muted = await self._muted_ids(tenant_id, [row.id for row in rows], now=moment)
        items = [
            BuyerRow(
                id=row.id,
                telegram_user_id=row.telegram_user_id,
                username=row.username,
                is_muted=row.id in muted,
            )
            for row in rows
        ]
        return SimpleNamespace(items=items, pages=pages, page=current)
