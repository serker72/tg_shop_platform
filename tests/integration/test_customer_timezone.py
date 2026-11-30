"""customers.timezone via CustomerRepository.set_timezone (task 12a, R-II.17)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.bot_manager.models import Customer
from app.modules.bot_manager.repository import CustomerRepository
from tests.integration.test_iam_models import _tenant

pytestmark = [pytest.mark.integration, pytest.mark.req("R-II.17", "S-II.16")]


async def test_set_timezone_valid_and_null_by_default(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    repo = CustomerRepository(session)
    customer = await repo.upsert(tenant.id, 8801, "ann", "ru")
    assert customer.timezone is None  # nullable, NULL by default
    updated = await repo.set_timezone(tenant.id, 8801, "Europe/Moscow")
    assert updated is not None and updated.id == customer.id
    assert updated.timezone == "Europe/Moscow"
    assert updated.language_code == "ru"  # the language choice is untouched


async def test_set_timezone_invalid_raises_and_keeps_value(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    repo = CustomerRepository(session)
    await repo.upsert(tenant.id, 8802, "bob", None)
    await repo.set_timezone(tenant.id, 8802, "UTC")
    with pytest.raises(ValueError):
        await repo.set_timezone(tenant.id, 8802, "Europe/Atlantis")
    stored = await session.scalar(
        select(Customer.timezone).where(
            Customer.tenant_id == tenant.id, Customer.telegram_user_id == 8802
        )
    )
    assert stored == "UTC"


async def test_set_timezone_missing_customer_returns_none(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    assert await CustomerRepository(session).set_timezone(tenant.id, 999_999, "UTC") is None


async def test_set_timezone_tenant_isolation(session: AsyncSession) -> None:
    first = await _tenant(session)
    second = await _tenant(session)
    repo = CustomerRepository(session)
    await repo.upsert(first.id, 8803, "carol", None)
    other = await repo.upsert(second.id, 8803, "carol", None)
    updated = await repo.set_timezone(first.id, 8803, "Asia/Tokyo")
    assert updated is not None and updated.timezone == "Asia/Tokyo"
    assert updated.id != other.id
    untouched = await session.scalar(
        select(Customer.timezone).where(
            Customer.tenant_id == second.id, Customer.telegram_user_id == 8803
        )
    )
    assert untouched is None


async def test_upsert_after_set_timezone_keeps_timezone(session: AsyncSession) -> None:
    """A later /start upsert never overwrites the stored timezone (set_timezone docstring)."""
    tenant = await _tenant(session)
    repo = CustomerRepository(session)
    await repo.upsert(tenant.id, 8804, "dave", "ru")
    await repo.set_timezone(tenant.id, 8804, "Asia/Tokyo")
    again = await repo.upsert(tenant.id, 8804, "dave2", "en")
    assert again.timezone == "Asia/Tokyo"
    assert (again.username, again.language_code) == ("dave2", "en")
