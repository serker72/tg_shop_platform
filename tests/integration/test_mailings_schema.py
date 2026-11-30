"""Mailings schema against the migrated test DB (task 13b, R-II.19 / S-II.18).

Layer 1 coverage: defaults, CHECK constraints, the UNIQUE delivery pair and the T1-a
customer reactivation on /start. Delivery/consumer scenarios land with the bot_worker
consumer layer of task 13b.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.bot_manager.models import Bot, Customer
from app.modules.bot_manager.repository import CustomerRepository
from app.modules.iam.models import Tenant, User
from app.modules.mailings.models import (
    DELIVERY_STATUS_SENT,
    MAILING_STATUS_DRAFT,
    Mailing,
    MailingButton,
    MailingDelivery,
)

pytestmark = pytest.mark.integration


async def _tenant(session: AsyncSession) -> Tenant:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid.uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    return tenant


async def _bot(session: AsyncSession, tenant: Tenant) -> Bot:
    bot = Bot(
        tenant_id=tenant.id,
        telegram_bot_id=uuid.uuid4().int % 10**12 + 1,
        encrypted_token="123456:token",  # noqa: S106 - test fixture, not a real token
        token_hash=uuid.uuid4().hex,
    )
    session.add(bot)
    await session.flush()
    return bot


async def _user(session: AsyncSession) -> User:
    user = User(telegram_user_id=uuid.uuid4().int % 10**12 + 1)
    session.add(user)
    await session.flush()
    return user


async def _mailing(session: AsyncSession, tenant: Tenant, bot: Bot, user: User) -> Mailing:
    mailing = Mailing(tenant_id=tenant.id, bot_id=bot.id, text="Hello", created_by=user.id)
    session.add(mailing)
    await session.flush()
    return mailing


@pytest.mark.req("R-II.19")
async def test_mailing_defaults(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    bot = await _bot(session, tenant)
    user = await _user(session)
    mailing = await _mailing(session, tenant, bot, user)
    assert mailing.status == MAILING_STATUS_DRAFT
    assert mailing.media_type == "text"
    assert mailing.media_ref is None
    assert mailing.buttons_snapshot == []
    assert (
        mailing.total_recipients
        == mailing.sent_count
        == mailing.blocked_count
        == mailing.failed_count
        == 0
    )
    assert mailing.created_at is not None
    assert mailing.started_at is None and mailing.finished_at is None

    button = MailingButton(
        tenant_id=tenant.id,
        label="Каталог",
        button_type="link",
        target_value="https://shop.example",
    )
    session.add(button)
    await session.flush()
    assert button.id is not None and button.created_at is not None


@pytest.mark.req("R-II.19")
async def test_mailing_check_constraints(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    bot = await _bot(session, tenant)
    user = await _user(session)
    with pytest.raises(IntegrityError, match="ck_mailings_status"):
        async with session.begin_nested():
            session.add(
                Mailing(
                    tenant_id=tenant.id,
                    bot_id=bot.id,
                    text="x",
                    created_by=user.id,
                    status="BOGUS",
                )
            )
            await session.flush()
    with pytest.raises(IntegrityError, match="ck_mailing_buttons_button_type"):
        async with session.begin_nested():
            session.add(
                MailingButton(tenant_id=tenant.id, label="x", button_type="bogus", target_value="1")
            )
            await session.flush()
    with pytest.raises(IntegrityError, match="ck_mailings_media_type"):
        async with session.begin_nested():
            session.add(
                Mailing(
                    tenant_id=tenant.id,
                    bot_id=bot.id,
                    text="x",
                    created_by=user.id,
                    media_type="audio",
                )
            )
            await session.flush()


@pytest.mark.req("R-II.19")
async def test_delivery_unique_pair(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    bot = await _bot(session, tenant)
    user = await _user(session)
    mailing = await _mailing(session, tenant, bot, user)
    customer = await CustomerRepository(session).upsert(tenant.id, 10001, "buyer")
    session.add(
        MailingDelivery(mailing_id=mailing.id, customer_id=customer.id, status=DELIVERY_STATUS_SENT)
    )
    await session.flush()
    with pytest.raises(IntegrityError, match="uq_mailing_deliveries_mailing_id_customer_id"):
        async with session.begin_nested():
            session.add(
                MailingDelivery(
                    mailing_id=mailing.id, customer_id=customer.id, status=DELIVERY_STATUS_SENT
                )
            )
            await session.flush()


@pytest.mark.req("S-II.18")
async def test_customer_upsert_reactivates(session: AsyncSession) -> None:
    """T1-a: is_active defaults to true; a blocked customer is reactivated by /start."""
    tenant = await _tenant(session)
    repo = CustomerRepository(session)
    customer = await repo.upsert(tenant.id, 10002, "buyer")
    assert customer.is_active is True
    customer.is_active = False
    await session.flush()
    again = await repo.upsert(tenant.id, 10002, "buyer-renamed")
    assert again.id == customer.id
    assert again.is_active is True
    assert again.username == "buyer-renamed"
    assert isinstance(again, Customer)
