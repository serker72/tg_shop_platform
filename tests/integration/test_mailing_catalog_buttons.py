"""task-10: catalog buttons of internal mailings against real infrastructure.

The mailing command goes through the PRODUCTION SharedOutboxRelay (pattern of
test_shared_outbox.py::test_relay_production_queues_relay_mailings_and_commands,
no FakeBroker / direct publish) into the real ``bot.mailings`` consumer; the
delivered keyboard is then pressed via ``feed_update`` in the storefront router.
Also covers the Master Bot preview name resolution and the creation-time
validation (tenant-scoped, live-only) on the real DB.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram import Dispatcher
from aiogram.methods import DeleteMessage, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from faststream.rabbit import ExchangeType, RabbitExchange
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from app.core.config import Settings
from app.core.observability.broker import build_rabbit_broker
from app.entrypoints.bot_worker import mailings as worker
from app.entrypoints.bot_worker.scheduler import RELAY_QUEUES
from app.modules.bot_manager.models import Bot as ShopBot
from app.modules.bot_manager.models import Customer
from app.modules.catalog.models import (
    Category,
    CategorySubcategory,
    Product,
    ProductItem,
    ProductPlacement,
    Section,
    Subcategory,
)
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.iam.models import User as IamUser
from app.modules.mailings.models import (
    MAILING_STATUS_COMPLETED,
    MAILING_STATUS_QUEUED,
    Mailing,
    MailingDelivery,
)
from app.modules.mailings.presentation.tg_master import mailings as tg_mailings
from app.modules.mailings.publisher import MailingPublisher
from app.modules.mailings.repository import MailingRepository
from app.modules.mailings.service import MailingService
from app.modules.storefront.presentation.tg_client.catalog import build_catalog_router
from app.shared_kernel.domain.exceptions import ValidationError
from app.shared_kernel.infrastructure.outbox import (
    OUTBOX_QUEUE,
    SharedOutboxRelay,
    build_outbox_broker,
    outbox_messages,
)
from tests.integration._guards import guarded_rabbit_broker, guarded_rabbit_url

pytestmark = pytest.mark.integration

ACTOR = 777101


async def _seed(engine: AsyncEngine) -> SimpleNamespace:
    # W5-fix B7: self-healing for ALL tests of this file - a previously crashed
    # run may have leaked the fixed ACTOR user (unique telegram_user_id).
    async with engine.begin() as connection:
        # Leaked mailings of that user would block the user delete (FK mailings.created_by).
        leaked_creator = select(IamUser.id).where(IamUser.telegram_user_id == ACTOR)
        await connection.execute(
            delete(MailingDelivery).where(
                MailingDelivery.mailing_id.in_(
                    select(Mailing.id).where(Mailing.created_by.in_(leaked_creator))
                )
            )
        )
        await connection.execute(delete(Mailing).where(Mailing.created_by.in_(leaked_creator)))
        await connection.execute(delete(IamUser).where(IamUser.telegram_user_id == ACTOR))
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        session.add(TenantSettings(tenant_id=tenant.id, is_store_open=True))
        section = Section(tenant_id=tenant.id, name_i18n={"ru": "Раздел"})
        session.add(section)
        await session.flush()
        category = Category(tenant_id=tenant.id, section_id=section.id, name_i18n={"ru": "Кат"})
        subcategory = Subcategory(tenant_id=tenant.id, name_i18n={"ru": "Подкат"})
        session.add_all([category, subcategory])
        await session.flush()
        session.add(
            CategorySubcategory(
                category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant.id
            )
        )
        product = Product(
            tenant_id=tenant.id,
            name_i18n={"ru": "Товар"},
            price_rub=Decimal("10.00"),
            price_usd=Decimal("1.00"),
            price_eur=Decimal("1.00"),
        )
        session.add(product)
        await session.flush()
        placement = ProductPlacement(
            tenant_id=tenant.id, product_id=product.id, subcategory_id=subcategory.id
        )
        session.add(placement)
        session.add(
            ProductItem(
                tenant_id=tenant.id,
                product_id=product.id,
                media_type="photo",
                media={"files": [{"key": "catalog/items/b.jpg", "kind": "photo"}]},
                is_published=True,
                status="AVAILABLE",
            )
        )
        customer = Customer(tenant_id=tenant.id, telegram_user_id=91001)
        creator = IamUser(telegram_user_id=ACTOR)
        bot = ShopBot(
            tenant_id=tenant.id,
            telegram_bot_id=uuid4().int % 10**12 + 1,
            encrypted_token="123456:token",  # noqa: S106 - test fixture, not a real token
            token_hash=uuid4().hex,
        )
        session.add_all([customer, creator, bot])
        await session.commit()
        return SimpleNamespace(
            tenant_id=tenant.id,
            product_id=product.id,
            placement_id=placement.id,
            bot_id=bot.id,
            creator_id=creator.id,
        )


async def _cleanup(engine: AsyncEngine, ns: SimpleNamespace, mailing_id: Any) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            outbox_messages.delete().where(outbox_messages.c.timer_id == str(mailing_id))
        )
        await connection.execute(
            delete(MailingDelivery).where(MailingDelivery.mailing_id == mailing_id)
        )
        await connection.execute(delete(Mailing).where(Mailing.tenant_id == ns.tenant_id))
        await connection.execute(delete(ShopBot).where(ShopBot.tenant_id == ns.tenant_id))
        await connection.execute(delete(Customer).where(Customer.tenant_id == ns.tenant_id))
        await connection.execute(delete(Tenant).where(Tenant.id == ns.tenant_id))
        await connection.execute(delete(IamUser).where(IamUser.id == ns.creator_id))


async def test_mailing_product_button_via_real_relay_opens_card(
    engine: AsyncEngine, settings: Settings, redis_client: Any
) -> None:
    ns = await _seed(engine)
    outbox = build_outbox_broker(engine)
    mailing_id = uuid4()
    snapshot = [
        {
            "id": str(uuid4()),
            "label": "Товар",
            "button_type": "product",
            "target_value": str(ns.product_id),
        },
        {
            "id": str(uuid4()),
            "label": "Плохая",
            "button_type": "category",
            "target_value": str(uuid4()),
        },
    ]
    async with AsyncSession(engine) as session:
        mailing = Mailing(
            id=mailing_id,
            tenant_id=ns.tenant_id,
            bot_id=ns.bot_id,
            text="Привет",
            buttons_snapshot=snapshot,
            created_by=ns.creator_id,
            status=MAILING_STATUS_QUEUED,
        )
        session.add(mailing)
        await session.flush()
        repo = MailingRepository(session)
        mailing.total_recipients = await repo.freeze_recipients(mailing.id, ns.tenant_id)
        await MailingPublisher(outbox).publish_transactional(mailing.id, session)
        await session.commit()

    guarded_rabbit_url(settings)
    broker = guarded_rabbit_broker(build_rabbit_broker(settings), settings)
    loop = asyncio.get_running_loop()
    delivered: asyncio.Future[Any] = loop.create_future()
    report = AsyncMock()

    class _Bot:
        telegram_bot_id = 111

        def __init__(self) -> None:
            self.session = SimpleNamespace(close=AsyncMock())

        async def send_message(self, chat_id: int, text: str, reply_markup: Any = None) -> Any:
            if not delivered.done():
                delivered.set_result(reply_markup)
            return SimpleNamespace()

    fake = _Bot()
    worker.register_mailing_consumer(
        broker,
        session_factory=async_sessionmaker(engine, expire_on_commit=False),
        redis=redis_client,
        settings=Settings(_env_file=None),
        storage=AsyncMock(),
        bot_factory=lambda _t, _p: fake,
        report_sender=report,
    )
    command_queue = f"test.t10.cmd.{uuid4().hex}"
    fanout = RabbitExchange(command_queue, type=ExchangeType.FANOUT, auto_delete=True)
    relay = SharedOutboxRelay(
        outbox_broker=outbox,
        rabbit_broker=broker,
        engine=engine,
        queues=RELAY_QUEUES,
        exchanges={OUTBOX_QUEUE: fanout},
    )
    try:
        async with broker:
            await broker.start()
            assert await relay.run_once() >= 1
            markup = await asyncio.wait_for(delivered, 10)
        assert markup is not None
        buttons = [button for row in markup.inline_keyboard for button in row]
        assert len(buttons) == 1  # the invalid category button was skipped
        data = buttons[0].callback_data
        assert data == f"sf:mp:{ns.product_id.hex}"
        assert len(data.encode()) <= 64
        # the report carries the skipped-buttons counter (extended internal signature)
        assert report.await_count >= 1
        assert report.await_args is not None
        assert report.await_args.args[4] == 1
        async with AsyncSession(engine) as session:
            status = await session.scalar(select(Mailing.status).where(Mailing.id == mailing_id))
        assert status == MAILING_STATUS_COMPLETED

        # press the delivered button: the storefront opens the product card
        dispatcher = Dispatcher(disable_fsm=True)
        dispatcher.include_router(
            build_catalog_router(async_sessionmaker(engine, expire_on_commit=False), None)
        )
        bot_mock = AsyncMock()
        user = User(id=91001, is_bot=False, first_name="buyer", language_code="ru")
        chat = Chat(id=user.id, type="private")
        message = Message(
            message_id=1, date=datetime.now(UTC), chat=chat, from_user=user, text="экран"
        )
        update = Update(
            update_id=1,
            callback_query=CallbackQuery(
                id="cb", from_user=user, chat_instance="ci", data=data, message=message
            ),
        )
        await dispatcher.feed_update(
            bot_mock, update, bot_id=ns.bot_id, telegram_bot_id=111, tenant_id=ns.tenant_id
        )
        # F19 R29: the card is a NEW message; the mailing message is never edited/deleted.
        touched = [
            call.args[0]
            for call in bot_mock.await_args_list
            if call.args and isinstance(call.args[0], (EditMessageText, DeleteMessage))
        ]
        assert not touched
        sent = [
            call.args[0]
            for call in bot_mock.await_args_list
            if call.args and isinstance(call.args[0], SendMessage)
        ]
        assert sent and "Товар" in (sent[-1].text or "")
        markup = cast(Any, sent[-1].reply_markup)
        back = [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
            if button.text == "Назад"
        ]
        assert back == ["sf:mb"]
    finally:
        await _cleanup(engine, ns, mailing_id)


async def test_preview_resolves_catalog_button_name(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, is_store_open=True, default_language_code="ru"))
    product = Product(
        tenant_id=tenant.id,
        name_i18n={"ru": "Товар"},
        price_rub=Decimal("10.00"),
        price_usd=Decimal("1.00"),
        price_eur=Decimal("1.00"),
    )
    session.add(product)
    await session.flush()

    async def _resolve(_manager: Any, _kind: Any) -> Any:
        return session

    monkeypatch.setattr(tg_mailings, "resolve", _resolve)
    manager = SimpleNamespace(start_data={"tenant_id": str(tenant.id)})
    callback = AsyncMock()
    callback.data = f"preview_btn:product:{product.id}"
    await tg_mailings.preview_catalog_button(callback, cast(Any, manager))
    assert callback.answer.await_args is not None
    text = callback.answer.await_args.args[0]
    assert "Кнопка ведёт в Товар" in text
    assert callback.answer.await_args.kwargs["show_alert"] is True

    # an invalid target answers «недоступна», never crashes
    callback2 = AsyncMock()
    callback2.data = f"preview_btn:product:{uuid4()}"
    await tg_mailings.preview_catalog_button(callback2, cast(Any, manager))
    assert callback2.answer.await_args is not None
    assert "недоступна" in callback2.answer.await_args.args[0]


async def test_create_button_validation_is_scoped_and_live(session: AsyncSession) -> None:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    other = Tenant(name="Other", slug=f"shop-{uuid4().hex[:8]}")
    session.add_all([tenant, other])
    await session.flush()
    section = Section(tenant_id=tenant.id, name_i18n={"ru": "Раздел"})
    other_section = Section(tenant_id=other.id, name_i18n={"ru": "Чужой"})
    session.add_all([section, other_section])
    await session.flush()
    live = Category(tenant_id=tenant.id, section_id=section.id, name_i18n={"ru": "Живая"})
    deleted = Category(
        tenant_id=tenant.id,
        section_id=section.id,
        name_i18n={"ru": "Удалённая"},
        is_deleted=True,
    )
    foreign = Category(tenant_id=other.id, section_id=other_section.id, name_i18n={"ru": "Чужая"})
    session.add_all([live, deleted, foreign])
    await session.commit()  # release the savepoint before the service commits
    service = MailingService(
        session, permissions=AsyncMock(), publisher=AsyncMock(), storage=AsyncMock()
    )
    button = await service.create_button(
        ACTOR, tenant.id, label="К", button_type="category", target_value=str(live.id)
    )
    assert button.target_value == str(live.id)
    for target in (str(foreign.id), str(deleted.id), "42", str(uuid4())):
        with pytest.raises(ValidationError) as exc:
            await service.create_button(
                ACTOR, tenant.id, label="К", button_type="category", target_value=target
            )
        assert exc.value.code == "invalid_button_target"


async def test_preview_button_click_via_real_dispatcher_and_dishka(engine: AsyncEngine) -> None:
    """W5 п.18: REAL Dispatcher.feed_update + real dishka DI (no monkeypatched resolve).

    The production menu router routes ``preview_btn:product:<hex>``; a helper
    dialog carries ``start_data={'tenant_id': ...}`` exactly like the production
    mailing preview window, and ``resolve`` reads the AsyncSession from a real
    dishka REQUEST container bound to the test engine. Asserts the live-name
    alert, tenant isolation (foreign target) and the tombstone stub.
    """
    from aiogram.filters import Command
    from aiogram.fsm.state import State, StatesGroup
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.methods import AnswerCallbackQuery
    from aiogram_dialog import Dialog, DialogManager, StartMode, Window, setup_dialogs
    from aiogram_dialog.widgets.text import Const
    from dishka import Provider, Scope, make_async_container, provide
    from dishka.integrations.aiogram import setup_dishka

    from app.entrypoints.master_bot.menu import build_menu_router
    from app.shared_kernel.presentation.aiogram_dialog_ids import install_unique_intent_ids

    ns = await _seed(engine)
    async with AsyncSession(engine) as session:
        tomb = Product(
            tenant_id=ns.tenant_id,
            name_i18n={"ru": "Удалённый"},
            price_rub=Decimal("10.00"),
            price_usd=Decimal("1.00"),
            price_eur=Decimal("1.00"),
            is_deleted=True,
        )
        foreign_tenant = Tenant(name="Other", slug=f"shop-{uuid4().hex[:8]}")
        session.add_all([tomb, foreign_tenant])
        await session.flush()
        foreign = Product(
            tenant_id=foreign_tenant.id,
            name_i18n={"ru": "Чужой"},
            price_rub=Decimal("10.00"),
            price_usd=Decimal("1.00"),
            price_eur=Decimal("1.00"),
        )
        session.add(foreign)
        settings_row = await session.scalar(
            select(TenantSettings).where(TenantSettings.tenant_id == ns.tenant_id)
        )
        assert settings_row is not None
        settings_row.default_language_code = "ru"
        tomb_id, foreign_id, foreign_tenant_id = tomb.id, foreign.id, foreign_tenant.id
        await session.commit()

    class _SessionProvider(Provider):
        @provide(scope=Scope.REQUEST)
        async def session(self) -> AsyncIterator[AsyncSession]:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                yield session

    class _PreviewSG(StatesGroup):
        preview = State()

    async def _open(message: Message, dialog_manager: DialogManager) -> None:
        await dialog_manager.start(
            _PreviewSG.preview,
            data={tg_mailings.START_DATA_TENANT_KEY: str(ns.tenant_id)},
            mode=StartMode.RESET_STACK,
        )

    router = build_menu_router()
    router.message.register(_open, Command("preview_test"))
    router.include_router(Dialog(Window(Const("preview"), state=_PreviewSG.preview)))
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(router)
    install_unique_intent_ids()
    setup_dialogs(dispatcher)
    container = make_async_container(_SessionProvider())
    setup_dishka(container=container, router=dispatcher, auto_inject=True)

    bot = AsyncMock()
    user = User(id=91001, is_bot=False, first_name="moderator", language_code="ru")
    chat = Chat(id=user.id, type="private")

    async def _press(data: str) -> Any:
        message = Message(
            message_id=2, date=datetime.now(UTC), chat=chat, from_user=user, text="превью"
        )
        update = Update(
            update_id=2,
            callback_query=CallbackQuery(
                id="cb", from_user=user, chat_instance="ci", data=data, message=message
            ),
        )
        await dispatcher.feed_update(bot, update)
        answers = [
            call.args[0]
            for call in bot.await_args_list
            if call.args and isinstance(call.args[0], AnswerCallbackQuery)
        ]
        assert answers
        return answers[-1]

    try:
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=1,
                message=Message(
                    message_id=1,
                    date=datetime.now(UTC),
                    chat=chat,
                    from_user=user,
                    text="/preview_test",
                ),
            ),
        )
        answer = await _press(f"preview_btn:product:{ns.product_id.hex}")
        assert answer.text == "Кнопка ведёт в Товар"
        assert answer.show_alert is True
        # tenant isolation: a foreign product resolves to the stub
        answer = await _press(f"preview_btn:product:{foreign_id.hex}")
        assert answer.text == "Кнопка недоступна."
        # tombstone: an is_deleted product resolves to the stub
        answer = await _press(f"preview_btn:product:{tomb_id.hex}")
        assert answer.text == "Кнопка недоступна."
    finally:
        await container.close()
        await _cleanup(engine, ns, uuid4())
        async with engine.begin() as connection:
            await connection.execute(delete(Tenant).where(Tenant.id == foreign_tenant_id))


async def test_launch_after_template_delete_marks_tombstone_and_reports(
    engine: AsyncEngine,
) -> None:
    """F19 R28: a button deleted after the draft was saved is reported, not silently lost."""
    ns = await _seed(engine)
    outbox = build_outbox_broker(engine)
    mailing_id = uuid4()

    async def _exists(_t: str, _v: str) -> bool:
        return True

    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            category = await session.scalar(
                select(Category).where(Category.tenant_id == ns.tenant_id)
            )
            assert category is not None
            service = MailingService(
                session,
                permissions=AsyncMock(),
                publisher=MailingPublisher(outbox),
                storage=AsyncMock(),
            )
            button = await service.create_button(
                ACTOR,
                ns.tenant_id,
                label="Кат",
                button_type="category",
                target_value=str(category.id),
            )
            mailing = await service.create_mailing(
                ACTOR, ns.tenant_id, text="Привет", bot_id=ns.bot_id, button_ids=[button.id]
            )
            mailing_id = mailing.id
            await service.delete_button(ACTOR, ns.tenant_id, button.id)
            with capture_logs() as logs:
                launched = await service.launch(ACTOR, mailing.id)
            assert launched.status == MAILING_STATUS_QUEUED
            assert launched.buttons_snapshot[0]["dropped"] is True
            dropped = [entry for entry in logs if entry["event"] == "mailing_buttons_dropped"]
            assert len(dropped) == 1
            assert dropped[0]["count"] == 1
            assert dropped[0]["button_ids"] == [str(button.id)]
            # delivery: the tombstone is neither rendered nor counted as invalid
            keyboard, skipped = await worker.mailing_keyboard(
                launched.buttons_snapshot, target_exists=_exists, mailing_id=mailing.id
            )
            assert keyboard is None
            assert skipped == 0
            # the Master Bot card re-validation ignores tombstones
            assert await service.count_invalid_buttons(launched) == 0
            # creator report: the dropped count travels as the 6th argument
            report = AsyncMock()
            await worker._notify_creator(
                session,
                launched,
                settings=Settings(_env_file=None),
                report_sender=report,
                skipped_buttons=0,
            )
            assert report.await_args is not None
            assert report.await_args.args[4:] == (0, 1)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            stored = await session.scalar(select(Mailing).where(Mailing.id == mailing_id))
            assert stored is not None
            assert stored.buttons_snapshot[0]["dropped"] is True
    finally:
        await _cleanup(engine, ns, mailing_id)
