"""Repositories of the bot manager. They never commit: the caller owns the transaction."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Select, false, func, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.modules.bot_manager.models import (
    BOT_STATUS_INVALID_TOKEN,
    BOT_STATUSES,
    Bot,
    Customer,
    CustomerSanction,
)
from app.modules.iam.models import Language, Tenant
from app.shared_kernel.timezones import validate_timezone

__all__ = ["BotRepository", "CustomerRepository", "CustomerSanctionRepository"]


def _locked[S: Select[Any]](stmt: S) -> S:
    """``FOR UPDATE`` + ``populate_existing``: the locked row overwrites a stale object of
    the identity map (``expire_on_commit=False`` keeps objects of earlier transactions)."""
    return stmt.with_for_update().execution_options(populate_existing=True)


class BotRepository:
    """Data access for :class:`Bot`."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _one(self, stmt: Select[Bot], *, for_update: bool) -> Bot | None:
        if for_update:
            stmt = _locked(stmt)
        return (await self._session.scalars(stmt)).one_or_none()

    async def add(self, bot: Bot) -> Bot:
        """Add and flush (unique/CHECK violations surface here)."""
        self._session.add(bot)
        await self._session.flush()
        return bot

    async def get(
        self, bot_id: UUID, *, include_deleted: bool = False, for_update: bool = False
    ) -> Bot | None:
        stmt = select(Bot).where(Bot.id == bot_id)
        if not include_deleted:
            stmt = stmt.where(Bot.is_deleted.is_(false()))
        return await self._one(stmt, for_update=for_update)

    async def by_token_hash(
        self, token_hash: str, *, for_update: bool = False, refresh: bool = False
    ) -> Bot | None:
        """Lookup by ``token_hash`` (unique across all rows, soft-deleted included)."""
        stmt = select(Bot).where(Bot.token_hash == token_hash)
        return await self._one(
            stmt.execution_options(populate_existing=refresh), for_update=for_update
        )

    async def by_telegram_bot_id(
        self, telegram_bot_id: int, *, include_deleted: bool = False, for_update: bool = False
    ) -> Bot | None:
        """Lookup by Telegram ID; ``include_deleted=True`` finds a bot to restore."""
        stmt = select(Bot).where(Bot.telegram_bot_id == telegram_bot_id)
        if not include_deleted:
            stmt = stmt.where(Bot.is_deleted.is_(false()))
        return await self._one(stmt, for_update=for_update)

    async def list_for_tenants(self, tenant_ids: Collection[UUID] | None) -> list[Bot]:
        """Live bots of the given tenants; ``None`` means all tenants (global access)."""
        stmt = select(Bot).where(Bot.is_deleted.is_(false()))
        if tenant_ids is not None:
            if not tenant_ids:
                return []
            stmt = stmt.where(Bot.tenant_id.in_(list(tenant_ids)))
        stmt = stmt.order_by(Bot.created_at, Bot.id)
        return list(await self._session.scalars(stmt))

    async def snapshot_page_for_tenant(
        self, tenant_id: UUID, size: int, page: int
    ) -> tuple[list[Bot], int, int]:
        """Read count and a clamped page in one PostgreSQL statement/snapshot."""
        filters = (Bot.tenant_id == tenant_id, Bot.is_deleted.is_(false()))
        count = select(func.count()).select_from(Bot).where(*filters).scalar_subquery()
        pages = ((count + size - 1) // size).label("pages")
        bounds = select(pages).subquery()
        index = func.greatest(0, func.least(max(0, page), bounds.c.pages - 1))
        limited = (
            select(Bot)
            .where(*filters)
            .order_by(Bot.created_at, Bot.id)
            .limit(size)
            .offset(index * size)
            .correlate(bounds)
            .lateral()
        )
        bot = aliased(Bot, limited)
        stmt = (
            select(bot, index, bounds.c.pages)
            .select_from(bounds)
            .outerjoin(limited, true())
            .order_by(bot.created_at, bot.id)
        )
        result = (await self._session.execute(stmt)).all()
        return [row[0] for row in result if row[0] is not None], result[0][1], result[0][2]

    async def count_for_tenant(self, tenant_id: UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(Bot)
            .where(Bot.tenant_id == tenant_id, Bot.is_deleted.is_(false()))
        )
        return (await self._session.scalars(stmt)).one()

    async def page_for_tenant(self, tenant_id: UUID, *, limit: int, offset: int) -> list[Bot]:
        stmt = (
            select(Bot)
            .where(Bot.tenant_id == tenant_id, Bot.is_deleted.is_(false()))
            .order_by(Bot.created_at, Bot.id)
            .limit(limit)
            .offset(offset)
        )
        return list(await self._session.scalars(stmt))

    async def get_for_tenant(
        self, tenant_id: UUID, bot_id: UUID, *, for_update: bool = False
    ) -> Bot | None:
        stmt = select(Bot).where(
            Bot.id == bot_id, Bot.tenant_id == tenant_id, Bot.is_deleted.is_(false())
        )
        return await self._one(stmt, for_update=for_update)

    async def list_runnable(self) -> list[Bot]:
        """Live, enabled bots of live, enabled tenants whose token is not known to be invalid."""
        stmt = (
            select(Bot)
            .join(Tenant, Tenant.id == Bot.tenant_id)
            .where(
                Bot.is_deleted.is_(false()),
                Bot.is_active.is_(true()),
                Bot.status != BOT_STATUS_INVALID_TOKEN,
                Tenant.is_active.is_(true()),
                Tenant.is_deleted.is_(false()),
            )
            .order_by(Bot.created_at, Bot.id)
        )
        return list(await self._session.scalars(stmt))

    async def set_status(self, bot: Bot, status: str, *, error: str | None = None) -> Bot:
        """Set ``status`` / ``last_error`` and flush.

        ``status_changed_at`` moves only on a real transition (same status = no change).
        """
        if status not in BOT_STATUSES:
            raise ValueError(f"unknown bot status: {status!r}")
        if bot.status != status:
            bot.status = status
            bot.status_changed_at = datetime.now(UTC)
        bot.last_error = error
        await self._session.flush()
        return bot


class CustomerRepository:
    """Data access for :class:`Customer`."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert(
        self,
        tenant_id: UUID,
        telegram_user_id: int,
        username: str | None,
        language_code: str | None = None,
        *,
        first_bot_id: UUID | None = None,
    ) -> Customer:
        """Insert or refresh the customer row of ``(tenant_id, telegram_user_id)``.

        ``username`` is overwritten; ``first_bot_id`` is set once and never changed.
        ``language_code`` (Telegram ``language_code``, lower-cased) is stored only when it is a
        live language of ``languages`` (active, not deleted); an unknown code (``de``,
        ``pt-br``, ...) becomes ``NULL`` instead of an FK violation. ``NULL`` / unknown keeps
        the previous value of an existing row; the fallback chain is the language resolver's.
        """
        code = language_code.strip().lower() if language_code else None
        live_code: Any = (
            select(Language.code)
            .where(
                Language.code == code,
                Language.is_active.is_(true()),
                Language.is_deleted.is_(false()),
            )
            .scalar_subquery()
            if code
            else None
        )
        stmt = pg_insert(Customer).values(
            tenant_id=tenant_id,
            telegram_user_id=telegram_user_id,
            username=username,
            language_code=live_code,
            first_bot_id=first_bot_id,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[Customer.tenant_id, Customer.telegram_user_id],
            set_={
                "username": stmt.excluded.username,
                "language_code": func.coalesce(stmt.excluded.language_code, Customer.language_code),
                "first_bot_id": func.coalesce(Customer.first_bot_id, stmt.excluded.first_bot_id),
                # T1-a (task 13b): /start reactivates a customer blocked by a bot.
                "is_active": true(),
                "updated_at": func.now(),
            },
        )
        result = await self._session.scalars(
            stmt.returning(Customer), execution_options={"populate_existing": True}
        )
        return result.one()

    async def set_timezone(
        self, tenant_id: UUID, telegram_user_id: int, timezone: str
    ) -> Customer | None:
        """Store the customer's IANA timezone (task 12a); ``None`` when there is no row.

        ``timezone`` must be a valid IANA ID (:class:`ValueError` otherwise, nothing is
        written); the tenant scope comes from the key, never from user input. Kept apart
        from :meth:`upsert` so a ``/start`` never overwrites an explicit choice.
        """
        zone = validate_timezone(timezone)
        stmt = (
            update(Customer)
            .where(
                Customer.tenant_id == tenant_id,
                Customer.telegram_user_id == telegram_user_id,
            )
            .values(timezone=zone, updated_at=func.now())
            .returning(Customer)
        )
        result = await self._session.scalars(stmt, execution_options={"populate_existing": True})
        return result.one_or_none()

    async def set_language(
        self, tenant_id: UUID, telegram_user_id: int, language_code: str
    ) -> Customer | None:
        """Store an explicit language choice (round 3); ``None`` when there is no row.

        Only a live language code (active, not deleted) is written - the same guard as
        :meth:`upsert`; a dead code keeps the previous value (coalesce). Kept apart from
        :meth:`upsert` so a ``/start`` never overwrites an explicit choice.
        """
        code = language_code.strip().lower()
        if not code:
            raise ValueError("language code is required")
        live_code: Any = (
            select(Language.code)
            .where(
                Language.code == code,
                Language.is_active.is_(true()),
                Language.is_deleted.is_(false()),
            )
            .scalar_subquery()
        )
        stmt = (
            update(Customer)
            .where(
                Customer.tenant_id == tenant_id,
                Customer.telegram_user_id == telegram_user_id,
            )
            .values(
                language_code=func.coalesce(live_code, Customer.language_code),
                updated_at=func.now(),
            )
            .returning(Customer)
        )
        result = await self._session.scalars(stmt, execution_options={"populate_existing": True})
        return result.one_or_none()


class CustomerSanctionRepository:
    """Data access for :class:`CustomerSanction` (no commits: caller owns transaction)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, sanction: CustomerSanction) -> CustomerSanction:
        self._session.add(sanction)
        await self._session.flush()
        return sanction

    async def get_active(
        self,
        tenant_id: UUID,
        customer_id: UUID,
        *,
        now: datetime | None = None,
    ) -> CustomerSanction | None:
        moment = now if now is not None else datetime.now(UTC)
        stmt = select(CustomerSanction).where(
            CustomerSanction.tenant_id == tenant_id,
            CustomerSanction.customer_id == customer_id,
            CustomerSanction.revoked_at.is_(None),
            or_(
                CustomerSanction.expires_at.is_(None),
                CustomerSanction.expires_at > moment,
            ),
        )
        return await self._session.scalar(stmt)

    async def is_muted_by_telegram_id(
        self,
        tenant_id: UUID,
        telegram_user_id: int,
        *,
        now: datetime | None = None,
    ) -> bool:
        moment = now if now is not None else datetime.now(UTC)
        stmt = (
            select(CustomerSanction.id)
            .join(Customer, Customer.id == CustomerSanction.customer_id)
            .where(
                CustomerSanction.tenant_id == tenant_id,
                Customer.tenant_id == tenant_id,
                Customer.telegram_user_id == telegram_user_id,
                CustomerSanction.revoked_at.is_(None),
                or_(
                    CustomerSanction.expires_at.is_(None),
                    CustomerSanction.expires_at > moment,
                ),
            )
            .limit(1)
        )
        return (await self._session.scalar(stmt)) is not None

    async def active_mute_state(
        self,
        tenant_id: UUID,
        telegram_user_id: int,
        *,
        now: datetime | None = None,
    ) -> tuple[bool, datetime | None]:
        """Return ``(is_muted, expires_at)`` for an active mute (``None`` = permanent)."""
        moment = now if now is not None else datetime.now(UTC)
        stmt = (
            select(CustomerSanction.expires_at)
            .join(Customer, Customer.id == CustomerSanction.customer_id)
            .where(
                CustomerSanction.tenant_id == tenant_id,
                Customer.tenant_id == tenant_id,
                Customer.telegram_user_id == telegram_user_id,
                CustomerSanction.revoked_at.is_(None),
                or_(
                    CustomerSanction.expires_at.is_(None),
                    CustomerSanction.expires_at > moment,
                ),
            )
            .limit(1)
        )
        row = (await self._session.execute(stmt)).one_or_none()
        if row is None:
            return False, None
        return True, row[0]

    async def revoke_active(
        self,
        tenant_id: UUID,
        customer_id: UUID,
        *,
        revoked_by_user_id: UUID | None,
        revoked_at: datetime | None = None,
        active_only: bool = False,
    ) -> CustomerSanction | None:
        moment = revoked_at if revoked_at is not None else datetime.now(UTC)
        conditions = [
            CustomerSanction.tenant_id == tenant_id,
            CustomerSanction.customer_id == customer_id,
            CustomerSanction.revoked_at.is_(None),
        ]
        if active_only:
            conditions.append(
                or_(
                    CustomerSanction.expires_at.is_(None),
                    CustomerSanction.expires_at > moment,
                )
            )
        stmt = (
            update(CustomerSanction)
            .where(*conditions)
            .values(
                revoked_at=moment,
                revoked_by_user_id=revoked_by_user_id,
                updated_at=moment,
            )
            .returning(CustomerSanction)
        )
        result = await self._session.scalars(stmt, execution_options={"populate_existing": True})
        return result.one_or_none()

    async def list_for_customer(self, tenant_id: UUID, customer_id: UUID) -> list[CustomerSanction]:
        stmt = (
            select(CustomerSanction)
            .where(
                CustomerSanction.tenant_id == tenant_id,
                CustomerSanction.customer_id == customer_id,
            )
            .order_by(CustomerSanction.created_at.desc(), CustomerSanction.id.desc())
        )
        return list((await self._session.scalars(stmt)).all())
