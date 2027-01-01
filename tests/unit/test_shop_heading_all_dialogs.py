"""Единая HTML-шапка выбранного магазина во всех 55 окнах 8 диалогов Master Bot.

Этап A задачи ``task-01j``: тесты проверяют реальный рендер ``Window.render(dialog, manager)``
с настоящими геттерами и минимальными Fake-сервисами в ``FakeContainer``:

- ``TenantsSG`` (12 окон с шапкой + 4 платформенных без шапки);
- ``LogChannelsSG`` (4);
- ``BotsSG`` (6);
- ``BillingSG`` (8);
- ``BuyersSG`` (2);
- ``MailingsSG`` (10);
- ``MailingButtonsSG`` (6);
- ``AdjustmentSG`` (7 шагов после выбора ``adj_tenant`` + ``tenants`` без шапки).

Дополнительно проверяются:

- HTML-экранирование пользовательского ввода ``<x>&y`` на бывших ``plain``-окнах;
- отсутствие утечки чужого имени магазина при недоступном/удалённом ``tenant_id``;
- отсутствие импортов ``app.modules`` в
  ``app/shared_kernel/presentation/tg_master/shop_heading.py``;
- сохранение ре-экспорта ``shop_nav_getter`` и ``load_tenant_cached`` в
  ``app/modules/catalog/presentation/tg_master/common.py``.
"""

from __future__ import annotations

import ast
import importlib
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from aiogram.enums import ParseMode
from aiogram.fsm.state import State
from aiogram_dialog import Dialog
from aiogram_dialog.api.entities import EVENT_CONTEXT_KEY, Context
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.entrypoints.master_bot.middlewares import SNAPSHOT_KEY
from app.modules.billing.adjustments import AdjustmentService
from app.modules.billing.buyers import BuyersService
from app.modules.billing.presentation.tg_master.adjustments import adjustment_dialog
from app.modules.billing.presentation.tg_master.buyers import buyers_dialog
from app.modules.billing.presentation.tg_master.settings import billing_dialog
from app.modules.billing.presentation.tg_master.states import AdjustmentSG, BillingSG
from app.modules.billing.topup import PaymentSettingsService
from app.modules.bot_manager.presentation.tg_master.bots import bots_dialog
from app.modules.bot_manager.presentation.tg_master.states import BotsSG
from app.modules.bot_manager.service import BotControlService
from app.modules.catalog.presentation.tg_master import common as catalog_common
from app.modules.catalog.service_items import CatalogItemsService
from app.modules.iam.admin_service import TenantAdminService
from app.modules.iam.log_channel_service import TenantLogChannelService
from app.modules.iam.presentation.tg_master.log_channels import log_channels_dialog
from app.modules.iam.presentation.tg_master.queries import IamAdminQueries
from app.modules.iam.presentation.tg_master.states import LogChannelsSG, TenantsSG
from app.modules.iam.presentation.tg_master.tenants import tenants_dialog
from app.modules.mailings.presentation.tg_master.buttons import buttons_dialog
from app.modules.mailings.presentation.tg_master.mailings import mailings_dialog
from app.modules.mailings.presentation.tg_master.states import MailingButtonsSG, MailingsSG
from app.modules.mailings.service import MailingService
from app.modules.system.service import SystemSettingsService
from app.shared_kernel.presentation.tg_master.common import CONTAINER_NAME, NOTICE_KEY
from tests.unit._master_bot_env import FakeContainer, _tenant, _user

pytestmark = pytest.mark.req("R-IV.1")

SHOP_NAME = "Лавка <А> & Б"
OTHER_SHOP_NAME = "Чужой магазин СЕКРЕТ"
EXPECTED_HEADING = "<b>Магазин: Лавка &lt;А&gt; &amp; Б</b>"
XSS_RAW = "<x>&y"
XSS_ESCAPED = "&lt;x&gt;&amp;y"
ACTOR_ID = 1001
SHARED_HEADING_PATH = Path("app/shared_kernel/presentation/tg_master/shop_heading.py")

BuyersSG = importlib.import_module("app.modules.billing.presentation.tg_master.buyers").BuyersSG


def _snapshot(tenant_id: UUID | None, *, allowed: bool = True) -> SimpleNamespace:
    actor = _user(ACTOR_ID)
    tenant_ids = frozenset({tenant_id}) if allowed and tenant_id is not None else frozenset()
    return SimpleNamespace(
        user=actor,
        user_id=actor.id,
        telegram_user_id=ACTOR_ID,
        is_superuser=allowed,
        is_superadmin=allowed,
        has_global_access=allowed,
        tenant_ids=tenant_ids,
        permissions=frozenset(),
        decide=lambda *_a, **_kw: SimpleNamespace(
            allowed=allowed, reason="ok" if allowed else "no"
        ),
        can=lambda *_a, **_kw: allowed,
        can_global=lambda *_a, **_kw: allowed,
        has_tenant_access=lambda tid: allowed and tid == tenant_id,
        can_in_tenant=lambda tid, *_a, **_kw: allowed and tid == tenant_id,
    )


def _tenant_settings(tenant_id: UUID) -> SimpleNamespace:
    return SimpleNamespace(
        tenant_id=tenant_id,
        language="ru",
        currency="USD",
        timezone="UTC",
        support_chat="@support",
        reviews_chat="@reviews",
        info_chat="@info",
        chat_id=None,
        support_url=None,
        welcome_text="Добро пожаловать",
        captcha_enabled=False,
        is_store_open=True,
        is_buy_enabled=True,
        is_refill_enabled=True,
        is_referral_enabled=False,
        is_captcha_enabled=False,
        is_notifications_enabled=True,
        default_language_code="ru",
        support_chat_id="@support",
        news_chat_id="@news",
        is_topup_enabled=True,
        requires_moderation=False,
        quick_topup_amounts=[Decimal("10"), Decimal("25")],
    )


def _make_deps(
    tenant: SimpleNamespace,
    other_tenant: SimpleNamespace,
    *,
    allow_tenant: bool = True,
) -> tuple[dict[type, Any], dict[str, UUID]]:
    tid = tenant.id
    settings_obj = _tenant_settings(tid)
    bot_id = uuid4()
    mailing_id = uuid4()
    button_id = uuid4()
    now = datetime(2026, 1, 1, tzinfo=UTC)

    bot_row = SimpleNamespace(
        id=bot_id,
        tenant_id=tid,
        name="Shop Bot",
        telegram_bot_id=123456,
        username="shop_test_bot",
        display_name="Shop Bot",
        status="running",
        desired_state="running",
        is_active=True,
        is_enabled=True,
        last_error=None,
        last_error_at=None,
        proxy_id=None,
        webhook_url=None,
        updated_at=now,
        created_at=now,
    )
    button_row = SimpleNamespace(
        id=button_id,
        tenant_id=tid,
        label=XSS_RAW,
        kind="link",
        button_type="link",
        target=f"https://example.com/{XSS_RAW}",
        target_value=f"https://example.com/{XSS_RAW}",
        url=f"https://example.com/{XSS_RAW}",
        position=0,
        is_valid=True,
        is_active=True,
        created_at=now,
    )
    mailing_row = SimpleNamespace(
        id=mailing_id,
        tenant_id=tid,
        bot_id=bot_id,
        text=XSS_RAW,
        media_type="text",
        media_kind=None,
        media_file_id=None,
        media_count=0,
        media_items=[],
        button_ids=[button_id],
        buttons_snapshot=[],
        status="draft",
        total=10,
        sent=5,
        failed=0,
        blocked=0,
        total_recipients=10,
        sent_count=5,
        failed_count=0,
        blocked_count=0,
        created_at=now,
        started_at=None,
        finished_at=None,
        scheduled_at=None,
    )
    log_channel_row = SimpleNamespace(
        tenant_id=tid,
        stream="clients",
        chat_id=-1001234567890,
        thread_id=None,
        message_thread_id=None,
        is_enabled=True,
    )
    provider_row = SimpleNamespace(
        provider="btcpay",
        is_enabled=True,
        url="https://btcpay.example.com",
        store_id="store-1",
        api_key="secret",
        api_key_set=True,
        webhook_secret="whsec",
        webhook_secret_set=True,
        fee_percent=Decimal("1.5"),
        updated_at=now,
    )

    tenants_map = {other_tenant.id: other_tenant}
    if allow_tenant:
        tenants_map[tid] = tenant

    class FakeQueries:
        async def tenant(self, tenant_id: UUID) -> tuple[Any, Any] | None:
            found = tenants_map.get(tenant_id)
            if found is None:
                return None
            return (found, settings_obj if tenant_id == tid else _tenant_settings(tenant_id))

        async def tenant_settings(self, tenant_id: UUID) -> Any:
            return settings_obj if tenant_id in tenants_map else None

        async def tenants(self, **_kw: Any) -> list[Any]:
            return list(tenants_map.values())

        async def list_tenants(self, **_kw: Any) -> list[Any]:
            return list(tenants_map.values())

        async def deleted_tenants(self) -> list[Any]:
            return []

        async def live_languages(self) -> list[Any]:
            return [SimpleNamespace(code="ru", name="Русский", is_active=True)]

        async def tenant_log_channels(self, tenant_id: UUID) -> list[Any]:
            return [log_channel_row] if tenant_id in tenants_map else []

        async def log_channel(self, tenant_id: UUID, _stream: Any) -> Any:
            return log_channel_row if tenant_id in tenants_map else None

    class FakeTenantAdmin:
        async def list_tenants(self, *_a: Any, **_kw: Any) -> list[Any]:
            return list(tenants_map.values())

        async def get_settings(self, *_a: Any, **_kw: Any) -> Any:
            return settings_obj

        async def get_tenant(self, _actor: Any, tenant_id: UUID) -> Any:
            return tenants_map.get(tenant_id)

    class FakeLogChannels:
        async def list_channels(self, *_a: Any, **_kw: Any) -> list[Any]:
            return [log_channel_row]

        async def get_channel(self, *_a: Any, **_kw: Any) -> Any:
            return log_channel_row

        async def set_channel(self, *_a: Any, **_kw: Any) -> Any:
            return log_channel_row

        async def set_enabled(self, *_a: Any, **_kw: Any) -> Any:
            return log_channel_row

    class FakeBots:
        async def page_for_tenant(self, *_a: Any, **_kw: Any) -> SimpleNamespace:
            return SimpleNamespace(items=[bot_row], total=1, index=0, page_count=1, read_only=False)

        async def get_for_tenant(self, *_a: Any, **_kw: Any) -> Any:
            return bot_row

        async def proxy_display(self, *_a: Any, **_kw: Any) -> str:
            return "—"

        async def tenant_is_read_only(self, *_a: Any, **_kw: Any) -> bool:
            return False

        async def count_enabled_for_tenant(self, *_a: Any, **_kw: Any) -> int:
            return 1

        async def count_for_tenant(self, *_a: Any, **_kw: Any) -> int:
            return 1

    class FakeBilling:
        async def get(self, *_a: Any, **_kw: Any) -> Any:
            return provider_row

        async def list_providers(self, *_a: Any, **_kw: Any) -> list[Any]:
            return [provider_row]

        async def get_quick_topup_amounts(self, *_a: Any, **_kw: Any) -> list[Decimal]:
            return [Decimal("10"), Decimal("25")]

    class FakeBuyers:
        async def search(self, *_a: Any, **_kw: Any) -> SimpleNamespace:
            return SimpleNamespace(items=[], total=0, page=0, pages=1)

    class FakeMailings:
        async def list_mailings(self, *_a: Any, **_kw: Any) -> tuple[list[Any], int]:
            return [mailing_row], 1

        async def get_mailing(self, *_a: Any, **_kw: Any) -> Any:
            return mailing_row

        async def list_buttons(self, *_a: Any, **_kw: Any) -> list[Any]:
            return [button_row]

        async def list_bots(self, *_a: Any, **_kw: Any) -> list[Any]:
            return [bot_row]

        async def count_invalid_buttons(self, *_a: Any, **_kw: Any) -> int:
            return 0

    class FakeAdjustments:
        async def list_tenants(self, *_a: Any, **_kw: Any) -> list[Any]:
            return list(tenants_map.values())

        async def get_currency(self, *_a: Any, **_kw: Any) -> str:
            return "USD"

        async def get_balance_amount(self, *_a: Any, **_kw: Any) -> Decimal:
            return Decimal("50")

        async def find_customer(self, *_a: Any, **_kw: Any) -> SimpleNamespace:
            return SimpleNamespace(
                id=uuid4(),
                telegram_user_id=777001,
                username="buyer_one",
                first_name="Покупатель",
            )

        async def payment_exists(self, *_a: Any, **_kw: Any) -> bool:
            return False

    class FakeSystemSettings:
        async def get(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(global_requires_moderation=False)

        async def get_all(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {}

        async def get_effective(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(captcha_enabled=False)

    class FakeCatalogItems:
        async def count_pending(self, *_a: Any, **_kw: Any) -> int:
            return 0

        async def count_for_tenant(self, *_a: Any, **_kw: Any) -> int:
            return 0

    class FakeSession:
        pass

    settings_cfg = SimpleNamespace(
        log_bot_token=None,
        log_bot_enabled=False,
        default_language="ru",
        supported_languages=["ru", "en"],
    )
    deps: dict[type, Any] = {
        IamAdminQueries: FakeQueries(),
        TenantAdminService: FakeTenantAdmin(),
        TenantLogChannelService: FakeLogChannels(),
        BotControlService: FakeBots(),
        PaymentSettingsService: FakeBilling(),
        BuyersService: FakeBuyers(),
        MailingService: FakeMailings(),
        AdjustmentService: FakeAdjustments(),
        SystemSettingsService: FakeSystemSettings(),
        CatalogItemsService: FakeCatalogItems(),
        AsyncSession: FakeSession(),
        Settings: settings_cfg,
    }
    ids = {
        "bot_id": bot_id,
        "mailing_id": mailing_id,
        "button_id": button_id,
    }
    return deps, ids


def _make_manager(
    *,
    state: State,
    start_data: dict[str, Any],
    dialog_data: dict[str, Any],
    deps: dict[type, Any],
    tenant_id: UUID | None,
    allowed: bool = True,
) -> Any:
    container = FakeContainer(deps)
    ctx = Context(
        _intent_id="test-intent",
        _stack_id="test-stack",
        state=state,
        start_data=start_data,
        dialog_data=dict(dialog_data),
        widget_data={},
    )

    async def _send_message(*_a: Any, **_kw: Any) -> SimpleNamespace:
        return SimpleNamespace(message_id=1)

    event = SimpleNamespace(
        from_user=SimpleNamespace(id=ACTOR_ID, username="admin", full_name="Admin"),
        chat=SimpleNamespace(id=ACTOR_ID),
        bot=SimpleNamespace(send_message=_send_message),
    )
    event_context = SimpleNamespace(
        chat=event.chat,
        user=event.from_user,
        chat_id=event.chat.id,
        thread_id=None,
        business_connection_id=None,
    )
    middleware_data: dict[str, Any] = {
        CONTAINER_NAME: container,
        SNAPSHOT_KEY: _snapshot(tenant_id, allowed=allowed),
        EVENT_CONTEXT_KEY: event_context,
        "event_from_user": event.from_user,
        "event_chat": event.chat,
        "bot": event.bot,
    }

    async def _load_data() -> dict[str, Any]:
        return {}

    manager = SimpleNamespace(
        event=event,
        middleware_data=middleware_data,
        dialog_data=ctx.dialog_data,
        start_data=ctx.start_data,
        current_context=lambda: ctx,
        is_preview=lambda: False,
        has_context=lambda: True,
        find=lambda _wid: None,
        bg=lambda **_kw: None,
        load_data=_load_data,
    )
    middleware_data["dialog_manager"] = manager
    return manager


def _window_case_data(
    tenant: SimpleNamespace,
    other_tenant: SimpleNamespace,
    ids: dict[str, UUID],
    *,
    xss: bool = False,
) -> dict[tuple[str, State], tuple[Dialog, dict[str, Any], dict[str, Any]]]:
    tid_str = str(tenant.id)
    bot_id_str = str(ids["bot_id"])
    mailing_id_str = str(ids["mailing_id"])
    button_id_str = str(ids["button_id"])
    query = XSS_RAW if xss else "Europe"
    draft_text = XSS_RAW if xss else "Привет всем"
    draft_label = XSS_RAW if xss else "Открыть"
    draft_target = f"https://example.com/{XSS_RAW}" if xss else "https://example.com"
    new_name = XSS_RAW if xss else "Новое имя"
    pending_bot = {"token": "123:ABC", "username": f"bot_{XSS_RAW}" if xss else "shop_bot"}
    pending_button = ids["button_id"].hex
    adj_customer = {
        "id": str(uuid4()),
        "telegram_user_id": 777001,
        "username": "buyer_one",
    }
    adj_base = {
        "adj_tenant": tid_str,
        "adj_tenant_name": tenant.name,
        "adj_tenants": [(tid_str, tenant.name)],
        "adj_customer": adj_customer,
        "adj_op": "credit",
        "adj_sign": "+",
        "adj_amount": "15.00",
        "adj_reason": "Бонус",
        "adj_notice": "",
    }
    tenant_start = {"tenant_id": tid_str}
    tenant_dialog_data = {
        "tenant_id": tid_str,
        "new_name": new_name,
        "chat_field": "support_chat",
        "confirm": "rename",
        "timezone_query": query,
        "timezone_page": 0,
        "timezone_has_next": False,
    }
    log_data = {"stream": "clients"}
    bots_data = {"bot_id": bot_id_str, "page": 0, "pages": 1, "pending_bot": pending_bot}
    billing_data = {"billing_provider": "btcpay", "billing_error": ""}
    buyers_data = {"buyers_filter": "all", "buyers_page": 0, "buyers_pages": 1, "buyers_query": ""}
    mailings_data = {
        "bot_id": bot_id_str,
        "button_ids": [button_id_str],
        "draft_mailing_id": mailing_id_str,
        "draft_text": draft_text,
        "edit_mailing": False,
        "mailing_id": mailing_id_str,
        "media_hygiene": "",
        "media_token": "",
        "page": 0,
        "pages": 1,
        "preview_message_id": None,
    }
    buttons_data = {
        "draft_label": draft_label,
        "draft_target": draft_target,
        "draft_type": XSS_RAW if xss else "link",
        "edit_button": button_id_str,
        "pending_button": pending_button,
    }

    if xss:
        # Real plain windows receive user-originated text both through draft fields
        # and through NOTICE_KEY (escaped by ``confirm_getter`` / callers).
        tenant_dialog_data[NOTICE_KEY] = XSS_RAW
        bots_data[NOTICE_KEY] = XSS_RAW
        mailings_data[NOTICE_KEY] = XSS_RAW
        buttons_data[NOTICE_KEY] = XSS_RAW
    t_dlg = tenants_dialog()
    lc_dlg = log_channels_dialog()
    b_dlg = bots_dialog()
    bill_dlg = billing_dialog()
    buy_dlg = buyers_dialog()
    m_dlg = mailings_dialog()
    btn_dlg = buttons_dialog()
    adj_dlg = adjustment_dialog()

    return {
        # Platform / picker windows (must NOT show a shop heading)
        ("TenantsSG", TenantsSG.list): (t_dlg, {}, {}),
        ("TenantsSG", TenantsSG.deleted): (t_dlg, {}, {}),
        ("TenantsSG", TenantsSG.create_name): (t_dlg, {}, {}),
        ("TenantsSG", TenantsSG.create_slug): (t_dlg, {}, {}),
        ("AdjustmentSG", AdjustmentSG.tenants): (
            adj_dlg,
            {},
            {"adj_tenants": adj_base["adj_tenants"]},
        ),
        # TenantsSG (12 windows with shop heading)
        ("TenantsSG", TenantsSG.card): (t_dlg, tenant_start, tenant_dialog_data),
        ("TenantsSG", TenantsSG.manage): (t_dlg, tenant_start, tenant_dialog_data),
        ("TenantsSG", TenantsSG.current_values): (t_dlg, tenant_start, tenant_dialog_data),
        ("TenantsSG", TenantsSG.rename): (t_dlg, tenant_start, tenant_dialog_data),
        ("TenantsSG", TenantsSG.confirm): (t_dlg, tenant_start, tenant_dialog_data),
        ("TenantsSG", TenantsSG.settings): (t_dlg, tenant_start, tenant_dialog_data),
        ("TenantsSG", TenantsSG.language): (t_dlg, tenant_start, tenant_dialog_data),
        ("TenantsSG", TenantsSG.currency): (t_dlg, tenant_start, tenant_dialog_data),
        ("TenantsSG", TenantsSG.timezone_presets): (t_dlg, tenant_start, tenant_dialog_data),
        ("TenantsSG", TenantsSG.timezone_search): (t_dlg, tenant_start, tenant_dialog_data),
        ("TenantsSG", TenantsSG.timezone_results): (t_dlg, tenant_start, tenant_dialog_data),
        ("TenantsSG", TenantsSG.chat_input): (t_dlg, tenant_start, tenant_dialog_data),
        # LogChannelsSG (4)
        ("LogChannelsSG", LogChannelsSG.list): (lc_dlg, tenant_start, log_data),
        ("LogChannelsSG", LogChannelsSG.stream): (lc_dlg, tenant_start, log_data),
        ("LogChannelsSG", LogChannelsSG.chat_input): (lc_dlg, tenant_start, log_data),
        ("LogChannelsSG", LogChannelsSG.thread_input): (lc_dlg, tenant_start, log_data),
        # BotsSG (6)
        ("BotsSG", BotsSG.list): (b_dlg, tenant_start, bots_data),
        ("BotsSG", BotsSG.add_instruction): (b_dlg, tenant_start, bots_data),
        ("BotsSG", BotsSG.add_token): (b_dlg, tenant_start, bots_data),
        ("BotsSG", BotsSG.card): (b_dlg, tenant_start, bots_data),
        ("BotsSG", BotsSG.confirm): (b_dlg, tenant_start, bots_data),
        ("BotsSG", BotsSG.replace_token): (b_dlg, tenant_start, bots_data),
        # BillingSG (8)
        ("BillingSG", BillingSG.providers): (bill_dlg, tenant_start, billing_data),
        ("BillingSG", BillingSG.menu): (bill_dlg, tenant_start, billing_data),
        ("BillingSG", BillingSG.url_input): (bill_dlg, tenant_start, billing_data),
        ("BillingSG", BillingSG.store_input): (bill_dlg, tenant_start, billing_data),
        ("BillingSG", BillingSG.key_input): (bill_dlg, tenant_start, billing_data),
        ("BillingSG", BillingSG.secret_input): (bill_dlg, tenant_start, billing_data),
        ("BillingSG", BillingSG.fee_input): (bill_dlg, tenant_start, billing_data),
        ("BillingSG", BillingSG.quick_amounts): (bill_dlg, tenant_start, billing_data),
        # BuyersSG (2)
        ("BuyersSG", BuyersSG.list): (buy_dlg, tenant_start, buyers_data),
        ("BuyersSG", BuyersSG.search): (buy_dlg, tenant_start, buyers_data),
        # MailingsSG (10)
        ("MailingsSG", MailingsSG.menu): (m_dlg, tenant_start, mailings_data),
        ("MailingsSG", MailingsSG.send_menu): (m_dlg, tenant_start, mailings_data),
        ("MailingsSG", MailingsSG.list): (m_dlg, tenant_start, mailings_data),
        ("MailingsSG", MailingsSG.report): (m_dlg, tenant_start, mailings_data),
        ("MailingsSG", MailingsSG.create_text): (m_dlg, tenant_start, mailings_data),
        ("MailingsSG", MailingsSG.create_media): (m_dlg, tenant_start, mailings_data),
        ("MailingsSG", MailingsSG.create_buttons): (m_dlg, tenant_start, mailings_data),
        ("MailingsSG", MailingsSG.create_bot): (m_dlg, tenant_start, mailings_data),
        ("MailingsSG", MailingsSG.preview): (m_dlg, tenant_start, mailings_data),
        ("MailingsSG", MailingsSG.confirm_delete): (m_dlg, tenant_start, mailings_data),
        # MailingButtonsSG (6)
        ("MailingButtonsSG", MailingButtonsSG.list): (btn_dlg, tenant_start, buttons_data),
        ("MailingButtonsSG", MailingButtonsSG.create_label): (btn_dlg, tenant_start, buttons_data),
        ("MailingButtonsSG", MailingButtonsSG.create_type): (btn_dlg, tenant_start, buttons_data),
        ("MailingButtonsSG", MailingButtonsSG.create_target): (btn_dlg, tenant_start, buttons_data),
        ("MailingButtonsSG", MailingButtonsSG.card): (btn_dlg, tenant_start, buttons_data),
        ("MailingButtonsSG", MailingButtonsSG.confirm_delete): (
            btn_dlg,
            tenant_start,
            buttons_data,
        ),
        # AdjustmentSG (7 steps after adj_tenant)
        ("AdjustmentSG", AdjustmentSG.customer_input): (adj_dlg, {}, adj_base),
        ("AdjustmentSG", AdjustmentSG.direction): (adj_dlg, {}, adj_base),
        ("AdjustmentSG", AdjustmentSG.amount_input): (adj_dlg, {}, adj_base),
        ("AdjustmentSG", AdjustmentSG.reason_input): (adj_dlg, {}, adj_base),
        ("AdjustmentSG", AdjustmentSG.payment_input): (adj_dlg, {}, adj_base),
        ("AdjustmentSG", AdjustmentSG.confirm): (adj_dlg, {}, adj_base),
        ("AdjustmentSG", AdjustmentSG.result): (adj_dlg, {}, adj_base),
    }


def _all_window_keys() -> list[tuple[str, State]]:
    return [
        # TenantsSG (12)
        ("TenantsSG", TenantsSG.card),
        ("TenantsSG", TenantsSG.manage),
        ("TenantsSG", TenantsSG.current_values),
        ("TenantsSG", TenantsSG.rename),
        ("TenantsSG", TenantsSG.confirm),
        ("TenantsSG", TenantsSG.settings),
        ("TenantsSG", TenantsSG.language),
        ("TenantsSG", TenantsSG.currency),
        ("TenantsSG", TenantsSG.timezone_presets),
        ("TenantsSG", TenantsSG.timezone_search),
        ("TenantsSG", TenantsSG.timezone_results),
        ("TenantsSG", TenantsSG.chat_input),
        # LogChannelsSG (4)
        ("LogChannelsSG", LogChannelsSG.list),
        ("LogChannelsSG", LogChannelsSG.stream),
        ("LogChannelsSG", LogChannelsSG.chat_input),
        ("LogChannelsSG", LogChannelsSG.thread_input),
        # BotsSG (6)
        ("BotsSG", BotsSG.list),
        ("BotsSG", BotsSG.add_instruction),
        ("BotsSG", BotsSG.add_token),
        ("BotsSG", BotsSG.card),
        ("BotsSG", BotsSG.confirm),
        ("BotsSG", BotsSG.replace_token),
        # BillingSG (8)
        ("BillingSG", BillingSG.providers),
        ("BillingSG", BillingSG.menu),
        ("BillingSG", BillingSG.url_input),
        ("BillingSG", BillingSG.store_input),
        ("BillingSG", BillingSG.key_input),
        ("BillingSG", BillingSG.secret_input),
        ("BillingSG", BillingSG.fee_input),
        ("BillingSG", BillingSG.quick_amounts),
        # BuyersSG (2)
        ("BuyersSG", BuyersSG.list),
        ("BuyersSG", BuyersSG.search),
        # MailingsSG (10)
        ("MailingsSG", MailingsSG.menu),
        ("MailingsSG", MailingsSG.send_menu),
        ("MailingsSG", MailingsSG.list),
        ("MailingsSG", MailingsSG.report),
        ("MailingsSG", MailingsSG.create_text),
        ("MailingsSG", MailingsSG.create_media),
        ("MailingsSG", MailingsSG.create_buttons),
        ("MailingsSG", MailingsSG.create_bot),
        ("MailingsSG", MailingsSG.preview),
        ("MailingsSG", MailingsSG.confirm_delete),
        # MailingButtonsSG (6)
        ("MailingButtonsSG", MailingButtonsSG.list),
        ("MailingButtonsSG", MailingButtonsSG.create_label),
        ("MailingButtonsSG", MailingButtonsSG.create_type),
        ("MailingButtonsSG", MailingButtonsSG.create_target),
        ("MailingButtonsSG", MailingButtonsSG.card),
        ("MailingButtonsSG", MailingButtonsSG.confirm_delete),
        # AdjustmentSG (7)
        ("AdjustmentSG", AdjustmentSG.customer_input),
        ("AdjustmentSG", AdjustmentSG.direction),
        ("AdjustmentSG", AdjustmentSG.amount_input),
        ("AdjustmentSG", AdjustmentSG.reason_input),
        ("AdjustmentSG", AdjustmentSG.payment_input),
        ("AdjustmentSG", AdjustmentSG.confirm),
        ("AdjustmentSG", AdjustmentSG.result),
    ]


ALL_WINDOWS = _all_window_keys()
PLATFORM_WINDOWS = [
    ("TenantsSG", TenantsSG.list),
    ("TenantsSG", TenantsSG.deleted),
    ("TenantsSG", TenantsSG.create_name),
    ("TenantsSG", TenantsSG.create_slug),
    ("AdjustmentSG", AdjustmentSG.tenants),
]


def test_scope_covers_all_55_windows() -> None:
    assert len(ALL_WINDOWS) == 55


async def _render_window(
    dialog_name: str,
    state: State,
    *,
    allow_tenant: bool = True,
    xss: bool = False,
) -> tuple[str | None, Any]:
    tenant = _tenant(SHOP_NAME, "shop-1")
    other = _tenant(OTHER_SHOP_NAME, "shop-other")
    deps, ids = _make_deps(tenant, other, allow_tenant=allow_tenant)
    cases = _window_case_data(tenant, other, ids, xss=xss)
    dialog, start_data, dialog_data = cases[(dialog_name, state)]
    window = dialog.windows[state]
    manager = _make_manager(
        state=state,
        start_data=start_data,
        dialog_data=dialog_data,
        deps=deps,
        tenant_id=tenant.id,
        allowed=allow_tenant,
    )
    rendered = await window.render(dialog, manager)
    return rendered.text, rendered.parse_mode


def _state_short(state: State) -> str:
    return (state.state or "").split(":")[-1]


@pytest.mark.parametrize(
    ("dialog_name", "state"),
    ALL_WINDOWS,
    ids=[f"{name}:{_state_short(st)}" for name, st in ALL_WINDOWS],
)
async def test_shop_heading_all_55_windows(dialog_name: str, state: State) -> None:
    text, parse_mode = await _render_window(dialog_name, state)
    assert parse_mode == ParseMode.HTML, (
        f"{dialog_name}.{state.state} must render with parse_mode=HTML, got {parse_mode!r}"
    )
    assert text is not None
    lines = text.splitlines()
    assert lines and lines[0] == EXPECTED_HEADING, (
        f"{dialog_name}.{state.state} first line must be {EXPECTED_HEADING!r}, got {lines[:1]!r}"
    )
    assert text.count("Магазин:") == 1, (
        f"{dialog_name}.{state.state} duplicates 'Магазин:' heading: {text!r}"
    )


@pytest.mark.parametrize(
    ("dialog_name", "state"),
    PLATFORM_WINDOWS,
    ids=[f"{name}:{_state_short(st)}" for name, st in PLATFORM_WINDOWS],
)
async def test_platform_and_picker_windows_have_no_shop_heading(
    dialog_name: str, state: State
) -> None:
    text, _parse_mode = await _render_window(dialog_name, state)
    assert text is not None
    assert "Магазин:" not in text, (
        f"{dialog_name}.{state.state} must NOT render a shop heading: {text!r}"
    )


@pytest.mark.parametrize(
    ("dialog_name", "state"),
    [
        ("TenantsSG", TenantsSG.timezone_results),
        ("TenantsSG", TenantsSG.confirm),
        ("BotsSG", BotsSG.confirm),
        ("MailingsSG", MailingsSG.preview),
        ("MailingButtonsSG", MailingButtonsSG.create_type),
        ("MailingButtonsSG", MailingButtonsSG.create_target),
        ("MailingButtonsSG", MailingButtonsSG.card),
        ("MailingButtonsSG", MailingButtonsSG.confirm_delete),
    ],
    ids=lambda v: v if isinstance(v, str) else v.state.split(":")[1],
)
async def test_former_plain_windows_escape_user_input(dialog_name: str, state: State) -> None:
    text, parse_mode = await _render_window(dialog_name, state, xss=True)
    assert parse_mode == ParseMode.HTML
    assert text is not None
    assert XSS_RAW not in text, f"{dialog_name}.{state.state} leaked unescaped HTML: {text!r}"
    assert XSS_ESCAPED in text, (
        f"{dialog_name}.{state.state} did not render escaped user input {XSS_ESCAPED!r}: {text!r}"
    )


@pytest.mark.parametrize(
    ("dialog_name", "state"),
    [
        ("TenantsSG", TenantsSG.card),
        ("LogChannelsSG", LogChannelsSG.list),
        ("BotsSG", BotsSG.list),
        ("BillingSG", BillingSG.providers),
        ("BuyersSG", BuyersSG.list),
        ("MailingsSG", MailingsSG.menu),
        ("MailingButtonsSG", MailingButtonsSG.list),
        ("AdjustmentSG", AdjustmentSG.customer_input),
    ],
    ids=[
        "TenantsSG:card",
        "LogChannelsSG:list",
        "BotsSG:list",
        "BillingSG:providers",
        "BuyersSG:list",
        "MailingsSG:menu",
        "MailingButtonsSG:list",
        "AdjustmentSG:customer_input",
    ],
)
async def test_denied_tenant_shows_empty_heading_without_leak(
    dialog_name: str, state: State
) -> None:
    text, _parse_mode = await _render_window(dialog_name, state, allow_tenant=False)
    body = text or ""
    assert "Магазин:" not in body
    assert SHOP_NAME not in body
    assert OTHER_SHOP_NAME not in body


def test_shared_kernel_shop_heading_has_no_app_modules_imports() -> None:
    assert SHARED_HEADING_PATH.is_file(), f"Missing {SHARED_HEADING_PATH}"
    tree = ast.parse(SHARED_HEADING_PATH.read_text(encoding="utf-8"))
    forbidden: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "app.modules" or alias.name.startswith("app.modules."):
                    forbidden.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "app.modules" or node.module.startswith("app.modules."):
                forbidden.append(node.module)
    assert not forbidden, f"{SHARED_HEADING_PATH} must not import app.modules: {forbidden}"


def test_catalog_common_reexports_shop_nav_getter_and_load_tenant_cached() -> None:
    assert hasattr(catalog_common, "shop_nav_getter")
    assert hasattr(catalog_common, "load_tenant_cached")
    assert SHARED_HEADING_PATH.is_file(), f"Missing {SHARED_HEADING_PATH}"
    shared_mod = importlib.import_module("app.shared_kernel.presentation.tg_master.shop_heading")
    assert catalog_common.shop_nav_getter is shared_mod.shop_nav_getter
    assert catalog_common.load_tenant_cached is shared_mod.load_tenant_cached


@pytest.mark.parametrize(
    ("dialog_name", "state", "extra_data", "expected_parts"),
    [
        (
            "MailingsSG",
            MailingsSG.create_text,
            {"edit_mailing": True, "draft_text": f"<b>hello</b> {XSS_RAW}"},
            [f"&lt;b&gt;hello&lt;/b&gt; {XSS_ESCAPED}"],
        ),
        (
            "LogChannelsSG",
            LogChannelsSG.thread_input,
            {NOTICE_KEY: f"Notice {XSS_RAW}"},
            [f"Notice {XSS_ESCAPED}"],
        ),
        (
            "BotsSG",
            BotsSG.add_instruction,
            {NOTICE_KEY: f"Notice {XSS_RAW}"},
            [f"Notice {XSS_ESCAPED}"],
        ),
        (
            "BotsSG",
            BotsSG.add_token,
            {NOTICE_KEY: f"Notice {XSS_RAW}"},
            [f"Notice {XSS_ESCAPED}"],
        ),
        (
            "BotsSG",
            BotsSG.replace_token,
            {NOTICE_KEY: f"Notice {XSS_RAW}"},
            [f"Notice {XSS_ESCAPED}"],
        ),
        (
            "MailingButtonsSG",
            MailingButtonsSG.create_label,
            {NOTICE_KEY: f"Notice {XSS_RAW}"},
            [f"Notice {XSS_ESCAPED}"],
        ),
    ],
    ids=[
        "MailingsSG:create_text",
        "LogChannelsSG:thread_input",
        "BotsSG:add_instruction",
        "BotsSG:add_token",
        "BotsSG:replace_token",
        "MailingButtonsSG:create_label",
    ],
)
async def test_xss_regression_windows_escape_notice_and_draft(
    dialog_name: str,
    state: State,
    extra_data: dict[str, Any],
    expected_parts: list[str],
) -> None:
    tenant = _tenant(SHOP_NAME, "shop-1")
    other = _tenant(OTHER_SHOP_NAME, "shop-other")
    deps, ids = _make_deps(tenant, other, allow_tenant=True)
    cases = _window_case_data(tenant, other, ids, xss=False)
    dialog, start_data, dialog_data = cases[(dialog_name, state)]
    merged = {**dialog_data, **extra_data}
    manager = _make_manager(
        state=state,
        start_data=start_data,
        dialog_data=merged,
        deps=deps,
        tenant_id=tenant.id,
        allowed=True,
    )
    rendered = await dialog.windows[state].render(dialog, manager)
    assert rendered.parse_mode == ParseMode.HTML
    text = rendered.text or ""
    assert XSS_RAW not in text
    assert "<b>hello</b>" not in text
    assert "&amp;lt;" not in text
    for part in expected_parts:
        assert part in text


async def test_tenants_confirm_deleted_shop_escapes_notice_once() -> None:
    tenant = _tenant(SHOP_NAME, "shop-1", deleted=True)
    other = _tenant(OTHER_SHOP_NAME, "shop-other")
    deps, ids = _make_deps(tenant, other, allow_tenant=True)
    dialog, start_data, dialog_data = _window_case_data(tenant, other, ids)[
        ("TenantsSG", TenantsSG.confirm)
    ]
    merged = {**dialog_data, "confirm": "delete", NOTICE_KEY: f"Notice {XSS_RAW}"}
    manager = _make_manager(
        state=TenantsSG.confirm,
        start_data=start_data,
        dialog_data=merged,
        deps=deps,
        tenant_id=tenant.id,
        allowed=True,
    )
    rendered = await dialog.windows[TenantsSG.confirm].render(dialog, manager)
    assert rendered.parse_mode == ParseMode.HTML
    text = rendered.text or ""
    assert f"Notice {XSS_ESCAPED}" in text
    assert XSS_RAW not in text
    assert "&amp;lt;" not in text


async def test_billing_menu_escapes_url_store_id_and_billing_error() -> None:
    tenant = _tenant(SHOP_NAME, "shop-1")
    other = _tenant(OTHER_SHOP_NAME, "shop-other")
    deps, ids = _make_deps(tenant, other, allow_tenant=True)
    xss_provider = SimpleNamespace(
        provider="btcpay",
        is_enabled=True,
        url=f"https://example.com/{XSS_RAW}",
        store_id=f"store-{XSS_RAW}",
        api_key="secret",
        api_key_set=True,
        webhook_secret="whsec",
        webhook_secret_set=True,
        fee_percent=Decimal("1.5"),
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    class XssBilling:
        async def get(self, *_a: Any, **_kw: Any) -> Any:
            return xss_provider

    deps[PaymentSettingsService] = XssBilling()
    dialog, start_data, dialog_data = _window_case_data(tenant, other, ids)[
        ("BillingSG", BillingSG.menu)
    ]
    merged = {**dialog_data, "billing_error": f"Err {XSS_RAW}"}
    manager = _make_manager(
        state=BillingSG.menu,
        start_data=start_data,
        dialog_data=merged,
        deps=deps,
        tenant_id=tenant.id,
        allowed=True,
    )
    rendered = await dialog.windows[BillingSG.menu].render(dialog, manager)
    assert rendered.parse_mode == ParseMode.HTML
    text = rendered.text or ""
    assert XSS_RAW not in text
    assert f"URL: https://example.com/{XSS_ESCAPED}" in text
    assert f"Store ID: store-{XSS_ESCAPED}" in text
    assert f"Err {XSS_ESCAPED}" in text


async def test_deleted_tenant_without_tenants_manage_has_empty_heading() -> None:
    tenant = _tenant(SHOP_NAME, "shop-1", deleted=True)
    other = _tenant(OTHER_SHOP_NAME, "shop-other")
    deps, ids = _make_deps(tenant, other, allow_tenant=True)
    dialog, start_data, dialog_data = _window_case_data(tenant, other, ids)[
        ("TenantsSG", TenantsSG.card)
    ]
    manager = _make_manager(
        state=TenantsSG.card,
        start_data=start_data,
        dialog_data=dialog_data,
        deps=deps,
        tenant_id=tenant.id,
        allowed=True,
    )
    # In-scope for live shops, but no tenants.manage -> deleted shop must stay hidden.
    manager.middleware_data[SNAPSHOT_KEY].decide = lambda *_a, **_kw: SimpleNamespace(
        allowed=False, reason="no"
    )
    rendered = await dialog.windows[TenantsSG.card].render(dialog, manager)
    text = rendered.text or ""
    assert "Магазин:" not in text
    assert SHOP_NAME not in text


async def test_spoofed_other_tenant_id_shows_empty_heading_without_leak() -> None:
    tenant = _tenant(SHOP_NAME, "shop-1")
    other = _tenant(OTHER_SHOP_NAME, "shop-other")
    deps, ids = _make_deps(tenant, other, allow_tenant=True)
    dialog, _start_data, dialog_data = _window_case_data(tenant, other, ids)[
        ("LogChannelsSG", LogChannelsSG.list)
    ]
    manager = _make_manager(
        state=LogChannelsSG.list,
        start_data={"tenant_id": str(other.id)},
        dialog_data=dialog_data,
        deps=deps,
        tenant_id=tenant.id,
        allowed=True,
    )
    # Non-superuser actor scoped strictly to ``tenant.id`` must not see ``other.id``.
    snap = manager.middleware_data[SNAPSHOT_KEY]
    snap.is_superuser = False
    snap.is_superadmin = False
    snap.has_global_access = False
    rendered = await dialog.windows[LogChannelsSG.list].render(dialog, manager)
    text = rendered.text or ""
    assert "Магазин:" not in text
    assert OTHER_SHOP_NAME not in text


async def test_tenant_cache_normalizes_uuid_uppercase_and_hex() -> None:
    from app.shared_kernel.presentation.tg_master import shop_heading

    calls: list[Any] = []
    tenant = _tenant(SHOP_NAME, "shop-1")

    async def fake_loader(_manager: Any, tid: Any) -> tuple[Any, Any] | None:
        calls.append(tid)
        return (tenant, None)

    prev = shop_heading._tenant_loader
    shop_heading.register_tenant_loader(fake_loader)
    try:
        manager = SimpleNamespace(middleware_data={})
        assert await shop_heading.load_tenant_cached(manager, tenant.id) is not None
        assert await shop_heading.load_tenant_cached(manager, str(tenant.id).upper()) is not None
        assert await shop_heading.load_tenant_cached(manager, tenant.id.hex) is not None
        assert len(calls) == 1
        assert await shop_heading.load_tenant_cached(manager, "not-a-uuid") is None
        assert len(calls) == 1
        assert list(manager.middleware_data[shop_heading.TENANT_CACHE_KEY]) == [str(tenant.id)]
    finally:
        shop_heading._tenant_loader = prev


async def test_adjustment_non_superuser_gets_empty_heading_and_notice_is_escaped() -> None:
    tenant = _tenant(SHOP_NAME, "shop-1")
    other = _tenant(OTHER_SHOP_NAME, "shop-other")
    deps, ids = _make_deps(tenant, other, allow_tenant=True)
    dialog, start_data, dialog_data = _window_case_data(tenant, other, ids)[
        ("AdjustmentSG", AdjustmentSG.customer_input)
    ]
    denied_manager = _make_manager(
        state=AdjustmentSG.customer_input,
        start_data=start_data,
        dialog_data={**dialog_data, "adj_notice": f"Note {XSS_RAW}"},
        deps=deps,
        tenant_id=tenant.id,
        allowed=False,
    )
    denied_rendered = await dialog.windows[AdjustmentSG.customer_input].render(
        dialog, denied_manager
    )
    denied_text = denied_rendered.text or ""
    assert "Магазин:" not in denied_text
    assert SHOP_NAME not in denied_text

    ok_manager = _make_manager(
        state=AdjustmentSG.customer_input,
        start_data=start_data,
        dialog_data={**dialog_data, "adj_notice": f"Note {XSS_RAW}"},
        deps=deps,
        tenant_id=tenant.id,
        allowed=True,
    )
    ok_rendered = await dialog.windows[AdjustmentSG.customer_input].render(dialog, ok_manager)
    ok_text = ok_rendered.text or ""
    assert ok_rendered.parse_mode == ParseMode.HTML
    assert XSS_RAW not in ok_text
    assert f"Note {XSS_ESCAPED}" in ok_text
