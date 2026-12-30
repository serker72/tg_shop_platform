"""Mailings repositories. They never commit: the caller owns the transaction.

Recipients are frozen at launch as ``PENDING`` delivery rows (R4-a); the consumer claims
the mailing with a conditional UPDATE (R2-a), iterates PENDING rows in keyset batches and
settles each to a terminal status. Counters aggregate from deliveries, never increments.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import delete, func, literal, select, text, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.bot_manager.models import Customer
from app.modules.mailings.models import (
    DELIVERY_STATUS_FAILED,
    DELIVERY_STATUS_PENDING,
    MAILING_STATUS_QUEUED,
    MAILING_STATUS_RUNNING,
    Mailing,
    MailingButton,
    MailingDelivery,
)

__all__ = ["MailingRepository"]


class MailingRepository:
    """Data access for button templates, mailings and per-recipient deliveries."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # --- button templates (tenant-scoped, hard delete) -----------------------------------

    async def add_button(self, button: MailingButton) -> MailingButton:
        self._session.add(button)
        await self._session.flush()
        return button

    async def list_buttons(self, tenant_id: UUID) -> list[MailingButton]:
        stmt = (
            select(MailingButton)
            .where(MailingButton.tenant_id == tenant_id)
            .order_by(MailingButton.created_at, MailingButton.id)
        )
        return list(await self._session.scalars(stmt))

    async def get_button(self, tenant_id: UUID, button_id: UUID) -> MailingButton | None:
        stmt = select(MailingButton).where(
            MailingButton.id == button_id, MailingButton.tenant_id == tenant_id
        )
        return (await self._session.scalars(stmt)).one_or_none()

    async def buttons_by_ids(self, tenant_id: UUID, ids: Sequence[UUID]) -> list[MailingButton]:
        if not ids:
            return []
        stmt = select(MailingButton).where(
            MailingButton.tenant_id == tenant_id, MailingButton.id.in_(list(ids))
        )
        return list(await self._session.scalars(stmt))

    async def delete_button(self, button: MailingButton) -> None:
        await self._session.execute(delete(MailingButton).where(MailingButton.id == button.id))
        await self._session.flush()

    # --- mailings ------------------------------------------------------------------------

    async def add(self, mailing: Mailing) -> Mailing:
        self._session.add(mailing)
        await self._session.flush()
        return mailing

    async def get(self, mailing_id: UUID, *, for_update: bool = False) -> Mailing | None:
        stmt = select(Mailing).where(Mailing.id == mailing_id)
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self._session.scalars(stmt)).one_or_none()

    async def page_for_tenant(
        self,
        tenant_id: UUID,
        *,
        limit: int,
        offset: int,
        statuses: Sequence[str] | None = None,
    ) -> list[Mailing]:
        """History page, newest first."""
        stmt = (
            select(Mailing)
            .where(Mailing.tenant_id == tenant_id)
            .order_by(Mailing.created_at.desc(), Mailing.id.desc())
        )
        if statuses is not None:
            stmt = stmt.where(Mailing.status.in_(tuple(statuses)))
        stmt = stmt.limit(limit).offset(offset)
        return list(await self._session.scalars(stmt))

    async def count_for_tenant(
        self, tenant_id: UUID, *, statuses: Sequence[str] | None = None
    ) -> int:
        stmt = select(func.count()).select_from(Mailing).where(Mailing.tenant_id == tenant_id)
        if statuses is not None:
            stmt = stmt.where(Mailing.status.in_(tuple(statuses)))
        return (await self._session.scalars(stmt)).one()

    async def delete_mailing(self, mailing: Mailing) -> None:
        """Hard delete; only DRAFT mailings reach this (no delivery rows exist yet)."""
        await self._session.execute(delete(Mailing).where(Mailing.id == mailing.id))
        await self._session.flush()

    # --- claim / heartbeat (R2-a) ----------------------------------------------------------

    async def claim(self, mailing_id: UUID, *, ttl_seconds: int, owner: UUID) -> Mailing | None:
        """Conditional takeover: QUEUED, or RUNNING with an expired claim. RETURNING.

        A live claim of another replica (fresh ``claimed_at``) is never stolen; the
        caller treats ``None`` as a no-op. Crash recovery is by TTL, no janitor.
        """
        expired = func.now() - timedelta(seconds=ttl_seconds)
        stmt = (
            update(Mailing)
            .where(
                Mailing.id == mailing_id,
                (Mailing.status == MAILING_STATUS_QUEUED)
                | (
                    (Mailing.status == MAILING_STATUS_RUNNING)
                    & ((Mailing.claimed_at.is_(None)) | (Mailing.claimed_at < expired))
                ),
            )
            .values(
                status=MAILING_STATUS_RUNNING,
                claimed_at=func.now(),
                claim_owner=owner,
                started_at=func.coalesce(Mailing.started_at, func.now()),
            )
            .returning(Mailing)
            .execution_options(populate_existing=True)
        )
        return (await self._session.scalars(stmt)).first()

    async def heartbeat(self, mailing_id: UUID, owner: UUID) -> None:
        """F2 fencing: only the current owner refreshes its own live claim."""
        await self._session.execute(
            update(Mailing)
            .where(
                Mailing.id == mailing_id,
                Mailing.status == MAILING_STATUS_RUNNING,
                Mailing.claim_owner == owner,
            )
            .values(claimed_at=func.now())
        )

    async def release_claim(self, mailing_id: UUID, owner: UUID) -> None:
        """Drop the claim so a bounded requeue can re-claim immediately (no TTL wait).

        F2 fencing: a stale worker cannot release a claim taken over by another replica.
        """
        await self._session.execute(
            update(Mailing)
            .where(
                Mailing.id == mailing_id,
                Mailing.status == MAILING_STATUS_RUNNING,
                Mailing.claim_owner == owner,
            )
            .values(claimed_at=None, claim_owner=None)
        )

    # --- recipients frozen at launch (R4-a) ------------------------------------------------

    async def freeze_recipients(self, mailing_id: UUID, tenant_id: UUID) -> int:
        """Insert PENDING deliveries for every active customer; return the frozen count."""
        stmt = (
            pg_insert(MailingDelivery)
            .from_select(
                ["id", "mailing_id", "customer_id", "status"],
                select(
                    text("gen_random_uuid()"),
                    literal(mailing_id),
                    Customer.id,
                    literal(DELIVERY_STATUS_PENDING),
                ).where(Customer.tenant_id == tenant_id, Customer.is_active.is_(true())),
            )
            .on_conflict_do_nothing(index_elements=["mailing_id", "customer_id"])
        )
        await self._session.execute(stmt)
        count = (
            select(func.count())
            .select_from(MailingDelivery)
            .where(
                MailingDelivery.mailing_id == mailing_id,
                MailingDelivery.status == DELIVERY_STATUS_PENDING,
            )
        )
        return (await self._session.scalars(count)).one()

    async def pending_batch(
        self, mailing_id: UUID, *, after_id: UUID | None, limit: int
    ) -> list[tuple[UUID, Customer]]:
        """PENDING deliveries joined with customers, keyset by delivery id."""
        stmt = (
            select(MailingDelivery.id, Customer)
            .join(Customer, Customer.id == MailingDelivery.customer_id)
            .where(
                MailingDelivery.mailing_id == mailing_id,
                MailingDelivery.status == DELIVERY_STATUS_PENDING,
            )
        )
        if after_id is not None:
            stmt = stmt.where(MailingDelivery.id > after_id)
        stmt = stmt.order_by(MailingDelivery.id).limit(limit)
        return [(row[0], row[1]) for row in (await self._session.execute(stmt)).all()]

    async def deactivate_customer(self, customer_id: UUID) -> None:
        """R1-a: a confirmed bot block stops further mailings to this customer."""
        await self._session.execute(
            update(Customer)
            .where(Customer.id == customer_id)
            .values(is_active=False, updated_at=func.now())
        )

    # --- deliveries ----------------------------------------------------------------------

    async def settle_delivery(
        self,
        delivery_id: UUID,
        status: str,
        *,
        error_message: str | None = None,
        sent_at: datetime | None = None,
    ) -> bool:
        """PENDING -> terminal only; a repeat never overwrites a terminal row."""
        result = await self._session.execute(
            update(MailingDelivery)
            .where(
                MailingDelivery.id == delivery_id,
                MailingDelivery.status == DELIVERY_STATUS_PENDING,
            )
            .values(status=status, error_message=error_message, sent_at=sent_at)
        )
        return bool(cast(Any, result).rowcount > 0)

    async def fail_remaining_pending(
        self, mailing_id: UUID, error: str, *, owner: UUID | None = None
    ) -> int:
        """Fail the still-PENDING deliveries; W1 fencing: only the live owner's mailing."""
        stmt = update(MailingDelivery).where(
            MailingDelivery.mailing_id == mailing_id,
            MailingDelivery.status == DELIVERY_STATUS_PENDING,
        )
        if owner is not None:
            stmt = stmt.where(
                MailingDelivery.mailing_id.in_(
                    select(Mailing.id).where(
                        Mailing.id == mailing_id,
                        Mailing.status == MAILING_STATUS_RUNNING,
                        Mailing.claim_owner == owner,
                    )
                )
            )
        result = await self._session.execute(
            stmt.values(status=DELIVERY_STATUS_FAILED, error_message=error)
        )
        return int(cast(Any, result).rowcount)

    async def aggregate(self, mailing_id: UUID) -> dict[str, int]:
        stmt = (
            select(MailingDelivery.status, func.count())
            .where(MailingDelivery.mailing_id == mailing_id)
            .group_by(MailingDelivery.status)
        )
        return {status: count for status, count in (await self._session.execute(stmt)).all()}

    async def finish(
        self, mailing_id: UUID, status: str, *, owner: UUID | None = None
    ) -> tuple[dict[str, int], bool]:
        """Aggregate counters and set the terminal status; return ``(counts, updated)``.

        F2/W1 fencing: only a RUNNING mailing is transitioned (never overwrites a
        terminal), and when ``owner`` is given only that owner's claim is finished.
        ``updated`` is False when no row matched (a stale worker): the caller must then
        skip the report and the ``mailings_total`` increment to avoid duplicates.
        """
        counts = await self.aggregate(mailing_id)
        stmt = update(Mailing).where(
            Mailing.id == mailing_id, Mailing.status == MAILING_STATUS_RUNNING
        )
        if owner is not None:
            stmt = stmt.where(Mailing.claim_owner == owner)
        result = await self._session.execute(
            stmt.values(
                sent_count=counts.get("SENT", 0),
                blocked_count=counts.get("BLOCKED", 0),
                failed_count=counts.get("FAILED", 0),
                status=status,
                finished_at=func.now(),
                claimed_at=None,
                claim_owner=None,
            )
        )
        return counts, bool(cast(Any, result).rowcount > 0)
