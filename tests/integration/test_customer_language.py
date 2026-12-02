"""customers.language_code via CustomerRepository.set_language (task 18, round 3)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.bot_manager.models import Customer
from app.modules.bot_manager.repository import CustomerRepository
from tests.integration.test_iam_models import _tenant

pytestmark = [pytest.mark.integration, pytest.mark.req("R-II.10")]


async def test_set_language_live_code_saves_and_touches_updated_at(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    repo = CustomerRepository(session)
    customer = await repo.upsert(tenant.id, 8901, "ann", None)
    assert customer.language_code is None
    updated = await repo.set_language(tenant.id, 8901, "ru")
    assert updated is not None and updated.id == customer.id
    assert updated.language_code == "ru"
    assert updated.updated_at >= customer.updated_at


async def test_set_language_dead_code_keeps_previous(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    repo = CustomerRepository(session)
    await repo.upsert(tenant.id, 8902, "bob", "ru")
    kept = await repo.set_language(tenant.id, 8902, "de")  # not a live language: coalesce
    assert kept is not None and kept.language_code == "ru"
    stored = await session.scalar(
        select(Customer.language_code).where(
            Customer.tenant_id == tenant.id, Customer.telegram_user_id == 8902
        )
    )
    assert stored == "ru"


async def test_set_language_normalizes_strip_and_lower(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    repo = CustomerRepository(session)
    await repo.upsert(tenant.id, 8903, "carol", None)
    updated = await repo.set_language(tenant.id, 8903, "  RU ")
    assert updated is not None and updated.language_code == "ru"


async def test_set_language_empty_code_raises_and_keeps_value(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    repo = CustomerRepository(session)
    await repo.upsert(tenant.id, 8904, "dave", "ru")
    with pytest.raises(ValueError):
        await repo.set_language(tenant.id, 8904, "   ")
    stored = await session.scalar(
        select(Customer.language_code).where(
            Customer.tenant_id == tenant.id, Customer.telegram_user_id == 8904
        )
    )
    assert stored == "ru"


async def test_set_language_missing_customer_returns_none(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    assert await CustomerRepository(session).set_language(tenant.id, 999_999, "ru") is None


async def test_set_language_tenant_isolation(session: AsyncSession) -> None:
    first = await _tenant(session)
    second = await _tenant(session)
    repo = CustomerRepository(session)
    await repo.upsert(first.id, 8905, "erin", None)
    other = await repo.upsert(second.id, 8905, "erin", None)
    updated = await repo.set_language(first.id, 8905, "ru")
    assert updated is not None and updated.language_code == "ru"
    assert updated.id != other.id
    untouched = await session.scalar(
        select(Customer.language_code).where(
            Customer.tenant_id == second.id, Customer.telegram_user_id == 8905
        )
    )
    assert untouched is None


async def test_upsert_after_set_language_keeps_choice(session: AsyncSession) -> None:
    """A later /start upsert never overwrites the explicit language choice."""
    tenant = await _tenant(session)
    repo = CustomerRepository(session)
    await repo.upsert(tenant.id, 8906, "fred", None)
    await repo.set_language(tenant.id, 8906, "ru")
    again = await repo.upsert(tenant.id, 8906, "fred2", None)
    assert again.language_code == "ru" and again.username == "fred2"
