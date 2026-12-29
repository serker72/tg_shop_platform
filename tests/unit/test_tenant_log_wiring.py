"""Tenant log sources (milestone III, W2): every business point publishes the right stream /
event type / payload / idempotency key through a fake ``TenantLogPublisher`` (recorder), the
``None`` publisher (older tests / no wiring) publishes nothing, and the production DI
providers hand every touched service a REAL publisher over the container's ``OutboxBroker``.
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.entrypoints.bot_worker import mailings as mailing_worker
from app.entrypoints.bot_worker import scheduler
from app.modules.billing.adjustments import AdjustmentService
from app.modules.billing.ioc import BillingProvider
from app.modules.billing.tasks import register_billing_tasks
from app.modules.billing.topup import TopupService
from app.modules.catalog.ioc import CatalogProvider
from app.modules.catalog.service import _CATALOG_LOG_VERBS, CatalogService
from app.modules.catalog.service_items import CatalogItemsService
from app.modules.iam.admin_service import (
    _LOG_EVENTS,
    RoleAdminService,
    TenantAdminService,
    UserAdminService,
    _role_log_details,
)
from app.modules.iam.ioc import IamProvider
from app.modules.mailings.ioc import MailingsProvider
from app.modules.mailings.models import DELIVERY_STATUS_FAILED, DELIVERY_STATUS_SENT
from app.modules.orders.ioc import OrdersProvider
from app.modules.orders.service import PurchaseService
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    log_display,
    unique_log_key,
)

TENANT = uuid4()
ACTOR = 4242
CLIENT_BOT = Path("app/modules/storefront/presentation/tg_client/catalog.py")


pytestmark = pytest.mark.req("R-III.7")


class Recorder:
    """Fake TenantLogPublisher: records every publish and returns the scripted gate result."""

    def __init__(self, result: bool = True) -> None:
        self.calls: list[dict[str, Any]] = []
        self.result = result

    async def publish(self, session: Any, **kwargs: Any) -> bool:
        self.calls.append({"session": session, **kwargs})
        return self.result

    @property
    def last(self) -> dict[str, Any]:
        assert self.calls, "nothing was published"
        return self.calls[-1]


class _Result:
    def __init__(self, rows: Sequence[Any]) -> None:
        self._rows = list(rows)

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def all(self) -> list[Any]:
        return list(self._rows)

    def __iter__(self) -> Any:
        return iter(self._rows)


class FakeSession:
    """Scripted async session: fixed rows for ``scalars`` / ``execute`` / ``scalar`` / ``get``."""

    def __init__(
        self,
        *,
        scalars: Sequence[Any] = (),
        execute: Any = None,
        scalar: Any = None,
        get: Any = None,
    ) -> None:
        self._scalars = list(scalars)
        self._execute = execute
        self._scalar = scalar
        self._get = get
        self.statements: list[Any] = []
        self.commits = 0

    async def scalars(self, stmt: Any) -> _Result:
        self.statements.append(stmt)
        return _Result(self._scalars)

    async def execute(self, stmt: Any) -> _Result:
        self.statements.append(stmt)
        return _Result([self._execute] if self._execute is not None else [])

    async def scalar(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        return self._scalar

    async def get(self, model: Any, ident: Any) -> Any:
        return self._get(model, ident) if self._get is not None else None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None

    async def flush(self) -> None:
        return None


def _fake(**kwargs: Any) -> Any:
    """A scripted session typed ``Any`` (the services declare ``AsyncSession``)."""
    return FakeSession(**kwargs)


def _rec(result: bool = True) -> Any:
    return Recorder(result)


def _ns(**kwargs: Any) -> Any:
    return SimpleNamespace(**kwargs)


async def _noop(*_: Any, **__: Any) -> Any:
    return None


class _AuditNoop:
    async def record(self, session: Any, event: Any) -> None:
        return None


_AUDIT: Any = _AuditNoop()
_PERMISSIONS: Any = _ns(require=_noop, check=_noop)


# --- shared helpers -----------------------------------------------------------------------


def test_log_display_prefers_username_then_name_then_id() -> None:
    assert log_display(username="@alice", telegram_id=1) == "@alice <code>1</code>"
    assert log_display(username="  ", name="Bob", telegram_id=1) == "Bob <code>1</code>"
    assert log_display(username=None, name=None, telegram_id=555) == "<code>555</code>"
    assert log_display() == ""


def test_unique_log_key_carries_the_type_and_a_unique_component() -> None:
    first = unique_log_key(TenantLogEventType.CATALOG_CHANGE)
    second = unique_log_key("catalog_change")
    assert first.startswith("catalog_change:") and second.startswith("catalog_change:")
    assert first != second


# --- clients: purchase / topup ----------------------------------------------------------------


async def test_purchase_source_payload_key_and_count_including_current() -> None:
    rec = _rec()
    order_id, customer_id, product_id = uuid4(), uuid4(), uuid4()
    session = _fake(scalar=7)
    service = PurchaseService(session, audit=_AUDIT, activity=_ns(), tenant_log=rec)
    await service._publish_purchase_log(
        tenant_id=TENANT,
        order=_ns(id=order_id, quantity=2, currency="USD"),
        customer=_ns(id=customer_id, username=None, telegram_user_id=555),
        card=_ns(product_id=product_id, name="Key"),
        placement_id=uuid4(),
        lang=None,
        total=Decimal("5.00"),
        balance_after=Decimal("15.00"),
        default_language="ru",
    )
    call = rec.last
    assert call["session"] is session
    assert call["stream"] is LogStream.CLIENTS
    assert call["event_type"] is TenantLogEventType.PURCHASE
    assert call["tenant_id"] == TENANT
    assert call["idempotency_key"] == f"purchase:{order_id}"
    assert call["payload"] == {
        "order_id": str(order_id),
        "customer_id": str(customer_id),
        "customer_display": "<code>555</code>",
        "product_id": str(product_id),
        "product_title": "Key",
        "quantity": 2,
        "amount": "5.00",
        "currency": "USD",
        "balance_after": "15.00",
        "purchase_number": 7,
    }
    # task-01c (remark 8): the path / description / media of the delivered goods are passed
    # ready (``details=``) - the publisher called without them keeps the base payload.
    assert "category_path" not in call["payload"]
    # The count statement targets the orders of the tenant + customer.
    count_stmt = str(session.statements[0])
    assert (
        "count(" in count_stmt and "orders.tenant_id" in count_stmt and "customer_id" in count_stmt
    )


async def test_purchase_source_without_publisher_publishes_nothing() -> None:
    session = _fake(scalar=1)
    service = PurchaseService(session, audit=_AUDIT, activity=_ns())
    await service._publish_purchase_log(
        tenant_id=TENANT,
        order=_ns(id=uuid4(), quantity=1, currency="USD"),
        customer=_ns(id=uuid4(), username=None, telegram_user_id=1),
        card=_ns(product_id=uuid4(), name="Key"),
        placement_id=uuid4(),
        lang=None,
        total=Decimal("1.00"),
        balance_after=Decimal("1.00"),
        default_language="ru",
    )
    assert session.statements == []  # not even the COUNT: no publisher -> no work at all


async def test_topup_source_payload_provider_and_optional_txid() -> None:
    rec = _rec()
    payment_id, customer_id = uuid4(), uuid4()
    service = TopupService(
        _fake(execute=("alice", 555)), outbox=_ns(), audit=_AUDIT, tenant_log=rec
    )
    payment = _ns(
        id=payment_id,
        tenant_id=TENANT,
        customer_id=customer_id,
        provider="btcpay",
        amount=Decimal("10"),
        currency="USD",
    )
    await service._publish_topup_log(payment, Decimal("12.00"))
    call = rec.last
    assert call["stream"] is LogStream.CLIENTS
    assert call["event_type"] is TenantLogEventType.TOPUP
    assert call["idempotency_key"] == f"topup:{payment_id}"
    assert call["payload"] == {
        "payment_id": str(payment_id),
        "provider": "btcpay",
        "customer_id": str(customer_id),
        "customer_display": "@alice <code>555</code>",
        "amount": "10",
        "currency": "USD",
        "balance_after": "12.00",
    }
    # fix-plan 1 (txid): the on-chain id is ``external_id`` of a BINANCE deposit only.
    await service._publish_topup_log(
        _ns(**{**vars(payment), "provider": "binance", "external_id": "0xabc"}), 1
    )
    assert rec.last["payload"]["txid"] == "0xabc"
    assert rec.last["payload"]["balance_after"] == "1"
    await service._publish_topup_log(_ns(**{**vars(payment), "external_id": "0xabc"}), 2)
    assert "txid" not in rec.last["payload"]  # a non-Binance provider has no txid
    assert rec.last["payload"]["balance_after"] == "2"
    # Gate False is a normal path (no enabled channel): nothing raised, nothing logged.
    gate = _rec(result=False)
    service = TopupService(_fake(), outbox=_ns(), audit=_AUDIT, tenant_log=gate)
    await service._publish_topup_log(payment, 0)
    assert gate.calls and gate.result is False


async def test_balance_adjustment_source_payload_and_reference_key() -> None:
    rec = _rec()
    customer_id = uuid4()
    service = AdjustmentService(_fake(), audit=_AUDIT, tenant_log=rec)
    reference = "adjustment:11111111-1111-1111-1111-111111111111"
    await service._publish_log(
        tenant_id=TENANT,
        customer=_ns(id=customer_id, username="carol", telegram_user_id=7),
        amount=Decimal("-2.50"),
        currency="USD",
        reason="correction",  # ``adjust`` strips the reason before the audit / the log
        new_amount=Decimal("7.50"),
        reference=reference,
    )
    call = rec.last
    assert call["stream"] is LogStream.OPS
    assert call["event_type"] is TenantLogEventType.BALANCE_ADJUSTMENT
    assert call["idempotency_key"] == f"balance_adjustment:{reference}"
    assert call["payload"] == {
        "customer_id": str(customer_id),
        "customer_display": "@carol <code>7</code>",
        "amount": "-2.50",
        "currency": "USD",
        "reason": "correction",
        "new_balance": "7.50",
        "reference": reference,
    }


# --- ops: iam audit mapping (settings / role / staff) --------------------------------------


def _iam_service(rec: Any, session: Any, cls: Any = None) -> Any:
    return (cls or UserAdminService)(
        session, permissions=_PERMISSIONS, audit=_AUDIT, tenant_log=rec
    )


def test_iam_audit_mapping_table_covers_only_staff_roles_and_settings() -> None:
    mapped = set(_LOG_EVENTS)
    assert {
        "iam.user.create",
        "iam.user.deactivate",
        "iam.user.delete",
        "iam.user.restore",
        "iam.role.create",
        "iam.role.set_permissions",
        "iam.user_role.assign",
        "iam.user_role.assign_bulk",
        "iam.user_role.revoke_bulk",
        "iam.override.upsert",
        "iam.moderator.assign",
        "iam.tenant.settings_update",
    } <= mapped
    # Tenant / self-service / log-channel actions are NOT tenant log events.
    assert (
        not {
            "iam.tenant.create",
            "iam.tenant.update",
            "iam.user.timezone_update",
            "iam.user.update_username",
            "iam.tenant.log_channel_set",
        }
        & mapped
    )
    assert {event for event, _ in _LOG_EVENTS.values()} == {
        TenantLogEventType.SETTINGS_CHANGE,
        TenantLogEventType.ROLE_CHANGE,
        TenantLogEventType.STAFF_CHANGE,
    }


async def test_staff_change_from_user_create_audit() -> None:
    rec = _rec()
    user_id = uuid4()
    service = _iam_service(rec, _fake(scalars=[TENANT], execute=("boss", ACTOR)))
    await service._audit(
        ACTOR,
        "iam.user.create",
        entity_type="user",
        entity_id=user_id,
        after={
            "telegram_user_id": 777,
            "timezone": None,
            "telegram_user_name": None,
            "is_active": True,
            "is_deleted": False,
        },
    )
    call = rec.last
    assert call["stream"] is LogStream.OPS
    assert call["event_type"] is TenantLogEventType.STAFF_CHANGE
    assert call["tenant_id"] == TENANT  # global action -> the shop the staff is assigned to
    assert call["idempotency_key"].startswith("staff_change:")
    assert call["payload"]["action"] == "add"
    assert call["payload"]["staff_display"] == "@boss <code>4242</code>"
    assert call["payload"]["actor_display"] == "@boss <code>4242</code>"
    assert "timezone" not in call["payload"]["details"]
    assert call["payload"]["details"]["telegram_user_id"] == 777


async def test_unmapped_iam_actions_publish_nothing_and_no_tenant_means_no_event() -> None:
    rec = _rec()
    service = _iam_service(rec, _fake(scalars=[TENANT], execute=("boss", ACTOR)))
    await service._audit(ACTOR, "iam.user.timezone_update", entity_type="user", entity_id=uuid4())
    await service._audit(
        ACTOR,
        "iam.tenant.log_channel_set",
        entity_type="tenant_log_channel",
        entity_id=uuid4(),
        tenant_id=TENANT,
    )
    assert rec.calls == []

    orphan = _iam_service(_rec(), _fake(scalars=[]))  # staff without any shop
    await orphan._audit(
        ACTOR,
        "iam.user.deactivate",
        entity_type="user",
        entity_id=uuid4(),
        before={"is_active": True},
        after={"is_active": False},
    )
    assert orphan._tenant_log.calls == []


async def test_settings_change_payload_changed_fields_only() -> None:
    rec = _rec()
    service = _iam_service(rec, _fake(execute=("boss", ACTOR)), cls=TenantAdminService)
    await service._audit(
        ACTOR,
        "iam.tenant.settings_update",
        entity_type="tenant_settings",
        entity_id=uuid4(),
        tenant_id=TENANT,
        before={"is_buy_enabled": False, "currency": "USD"},
        after={"is_buy_enabled": True},
    )
    call = rec.last
    assert call["event_type"] is TenantLogEventType.SETTINGS_CHANGE
    assert call["stream"] is LogStream.OPS and call["tenant_id"] == TENANT
    assert call["idempotency_key"].startswith("settings_change:")
    assert call["payload"] == {
        "changes": {"is_buy_enabled": {"before": False, "after": True}},
        "actor_display": "@boss <code>4242</code>",
    }


async def test_role_change_payload_title_and_compact_details() -> None:
    rec = _rec()
    role_id = uuid4()
    service = _iam_service(
        rec,
        _fake(scalars=[TENANT], scalar="Manager", execute=("boss", ACTOR)),
        cls=RoleAdminService,
    )
    await service._audit(
        ACTOR,
        "iam.role.set_permissions",
        entity_type="role",
        entity_id=role_id,
        before={"permissions": ["products.view"]},
        after={"permissions": ["products.view", "products.edit"]},
    )
    call = rec.last
    assert call["event_type"] is TenantLogEventType.ROLE_CHANGE
    assert call["payload"] == {
        "action": "set_permissions",
        "entity_type": "role",
        "entity_title": "Manager",
        "details": {"granted": ["products.edit"], "revoked": []},
        "actor_display": "@boss <code>4242</code>",
    }
    assert _role_log_details("rename", {"name": "Old"}, {"name": "New"}) == {"name": "New"}
    assert _role_log_details("delete", {"is_deleted": False}, {"is_deleted": True}) == {
        "is_deleted": True
    }
    assert _role_log_details("assign_role", None, {"telegram_user_id": 5, "role": "admin"}) == {
        "role": "admin"
    }


# --- catalog: catalog_change mapping, batches, stock ---------------------------------------


def _catalog(rec: Any, session: Any, *, items: bool = False) -> Any:
    cls = CatalogItemsService if items else CatalogService
    return cls(session, permissions=_PERMISSIONS, audit=_AUDIT, storage=_ns(), tenant_log=rec)


async def test_catalog_change_verb_from_audit_payload_and_localized_title() -> None:
    rec = _rec()
    section_id, product_id = uuid4(), uuid4()
    titles: dict[Any, Any] = {
        section_id: _ns(name_i18n={"ru": "Игры", "en": "Games"}),
        product_id: _ns(name_i18n={"ru": "Ключ"}),
    }
    service = _catalog(
        rec, _fake(scalars=["ru"], execute=("manager", ACTOR), get=lambda _m, i: titles.get(i))
    )
    assert all(_CATALOG_LOG_VERBS.values())

    await service._audit(ACTOR, TENANT, "product_change", "section", section_id, {"deleted": True})
    call = rec.last
    assert call["stream"] is LogStream.CATALOG
    assert call["event_type"] is TenantLogEventType.CATALOG_CHANGE
    assert call["idempotency_key"].startswith("catalog_change:")
    assert call["payload"] == {
        "action": "delete",
        "entity_type": "section",
        "entity_id": str(section_id),
        "entity_title": "Игры",  # tenant default language
        "details": {"deleted": True},
        "actor_display": "@manager <code>4242</code>",
    }

    # Explicit verb where the payload is ambiguous ({"name"} = create OR rename).
    await service._audit(
        ACTOR,
        TENANT,
        "product_change",
        "section",
        section_id,
        {"name": "Games"},
        log_action="rename",
    )
    assert rec.last["payload"]["action"] == "rename"
    prices = {"rub": "1.00", "usd": None, "eur": None}
    await service._audit(ACTOR, TENANT, "price_change", "product", product_id, {"prices": prices})
    assert rec.last["payload"]["action"] == "price_change"
    assert rec.last["payload"]["entity_title"] == "Ключ"
    assert rec.last["payload"]["details"] == {"prices": prices}
    await service._audit(
        ACTOR,
        TENANT,
        "product_change",
        "category",
        uuid4(),
        {"subcategory_id": "s", "linked": False},
    )
    assert rec.last["payload"]["action"] == "unlink_subcategory"

    # Stock unit audits never become catalog_change (service_items publishes stock_* itself).
    before = len(rec.calls)
    await service._audit(
        ACTOR, TENANT, "product_change", "product_item", uuid4(), {"approved": True}
    )
    assert len(rec.calls) == before


async def test_catalog_batch_is_one_event_with_the_number_of_entities() -> None:
    rec = _rec()
    first, second, third = uuid4(), uuid4(), uuid4()
    titles: dict[Any, Any] = {
        first: _ns(name_i18n={"ru": "A"}),
        second: _ns(name_i18n={"ru": "Б"}),
        third: _ns(name_i18n={"ru": "В"}),
    }
    service = _catalog(
        rec, _fake(scalars=["ru"], execute=(None, ACTOR), get=lambda _m, i: titles.get(i))
    )
    for entity_id in (first, second, third):
        await service._audit(
            ACTOR,
            TENANT,
            "product_change",
            "product",
            entity_id,
            {"is_active": False, "bulk": True},
        )
    assert rec.calls == []  # collected, not published per entity
    await service.publish_batch_log(ACTOR, TENANT, "bulk_set_active", changed=3)
    call = rec.last
    assert call["payload"]["action"] == "bulk_set_active"
    assert call["payload"]["entity_type"] == "product"
    assert call["payload"]["entity_id"] == str(first)
    assert call["payload"]["entity_title"] == "A"
    assert call["payload"]["details"]["count"] == 3
    assert call["payload"]["details"]["is_active"] is False
    assert "bulk" not in call["payload"]["details"]
    assert len(call["payload"]["details"]["entity_ids"]) == 3
    assert call["payload"]["actor_display"] == f"<code>{ACTOR}</code>"
    # Nothing changed (or nothing pending) -> no event; the pending list is drained.
    await service.publish_batch_log(ACTOR, TENANT, "bulk_set_active", changed=0)
    assert len(rec.calls) == 1 and service._pending_log == []


async def test_stock_upload_is_one_event_per_upload_call_with_limited_media_keys() -> None:
    rec = _rec()
    product_id, item_id = uuid4(), uuid4()
    product = _ns(id=product_id, name_i18n={"ru": "Ключ"})
    service = _catalog(
        rec,
        _fake(scalars=["ru"], execute=("manager", ACTOR), get=lambda _m, _i: product),
        items=True,
    )
    keys = [f"catalog/items/{TENANT}/{item_id}/{i}.jpg" for i in range(12)]
    await service._publish_stock_upload(ACTOR, TENANT, product, keys)
    call = rec.last
    assert call["stream"] is LogStream.STOCK
    assert call["event_type"] is TenantLogEventType.STOCK_UPLOAD
    assert call["idempotency_key"].startswith("stock_upload:")
    assert (
        call["payload"]
        == {
            "product_id": str(product_id),
            "product_title": "Ключ",
            "items_count": 1,  # an album = ONE call = ONE unit with several media files
            "media_keys": keys[:10],
            "actor_display": "@manager <code>4242</code>",
        }
    )
    # A separate single photo is a separate unit and a separate event (unique keys).
    await service._publish_stock_upload(ACTOR, TENANT, product, keys[:1])
    assert rec.calls[0]["idempotency_key"] != rec.calls[1]["idempotency_key"]


@pytest.mark.parametrize(
    ("method", "details"),
    [
        ("approve", {}),
        ("reject", {"rejected": True}),
        ("set_fixed", {"is_fixed": True}),
        ("update_description", {"description": "Описание"}),
        ("archive", {}),
    ],
)
async def test_stock_item_change_payload(method: str, details: dict[str, Any]) -> None:
    rec = _rec()
    product_id, item_id = uuid4(), uuid4()
    product = _ns(name_i18n={"ru": "Ключ"})
    service = _catalog(
        rec, _fake(scalars=["ru"], execute=(None, ACTOR), get=lambda _m, _i: product), items=True
    )
    item = _ns(id=item_id, product_id=product_id)
    await service._publish_stock_change(ACTOR, TENANT, method, item, details)
    call = rec.last
    assert call["stream"] is LogStream.STOCK
    assert call["event_type"] is TenantLogEventType.STOCK_ITEM_CHANGE
    assert call["idempotency_key"].startswith("stock_item_change:")
    assert call["payload"] == {
        "action": method,
        "item_id": str(item_id),
        "product_title": "Ключ",
        "actor_display": f"<code>{ACTOR}</code>",
        "details": details,
    }


# --- ops: mailings finished -----------------------------------------------------------------


async def test_mailing_finished_payload_same_tx_and_lost_claim_skip() -> None:
    rec = _rec()
    mailing_id = uuid4()
    mailing = _ns(id=mailing_id, tenant_id=TENANT, text="Акция!\nВторая строка")
    session = _fake()
    counts = {DELIVERY_STATUS_SENT: 3, DELIVERY_STATUS_FAILED: 1}
    await mailing_worker._publish_finished(rec, session, mailing, "COMPLETED", counts, True)
    call = rec.last
    assert call["session"] is session
    assert call["stream"] is LogStream.OPS
    assert call["event_type"] is TenantLogEventType.MAILING_FINISHED
    assert call["idempotency_key"] == f"mailing_finished:{mailing_id}"
    assert call["payload"] == {
        "mailing_id": str(mailing_id),
        "title": "Акция!",  # mailings have no title column: first line of the text
        "sent": 3,
        "failed": 1,
        "blocked": 0,
        "status": "COMPLETED",
    }
    await mailing_worker._publish_finished(rec, session, mailing, "FAILED", {}, False)
    await mailing_worker._publish_finished(None, session, mailing, "FAILED", {}, True)
    assert len(rec.calls) == 1  # lost claim / no publisher -> nothing


def _mailing(mailing_id: Any, text: str = "Акция!\nВторая строка") -> Any:
    return _ns(
        id=mailing_id,
        tenant_id=TENANT,
        text=text,
        status="DRAFT",
        buttons_snapshot=[],
        total_recipients=0,
        # Fix-wave III, task 4: the real row always carries the media columns (text = no media).
        media_type="text",
        media_ref=None,
    )


def _mailing_service(rec: Any, session: Any, publisher: Any = None) -> Any:
    from app.modules.mailings.service import MailingService

    return MailingService(
        session,
        permissions=_PERMISSIONS,
        publisher=publisher if publisher is not None else _ns(),
        storage=_ns(),
        tenant_log=rec,
    )


async def test_mailing_started_payload_key_and_audience_count() -> None:
    """``MailingService._publish_started``: stream ``ops`` / ``mailing_started``, key
    ``mailing_started:<id>``, title = the FIRST line of the text clipped to 80 chars,
    ``audience_count`` = the frozen recipients, ``actor_display``; no publisher -> nothing."""
    rec = _rec()
    mailing_id = uuid4()
    session = _fake(scalar="manager")
    service = _mailing_service(rec, session)
    await service._publish_started(ACTOR, _mailing(mailing_id))
    call = rec.last
    assert call["session"] is session
    assert call["stream"] is LogStream.OPS
    assert call["event_type"] is TenantLogEventType.MAILING_STARTED
    assert call["idempotency_key"] == f"mailing_started:{mailing_id}"
    assert call["payload"] == {
        "mailing_id": str(mailing_id),
        "title": "Акция!",
        "audience_count": 0,
        "actor_display": "@manager <code>4242</code>",
    }
    # Only the first line, clipped to 80 chars; the audience is whatever ``launch`` froze.
    mailing = _mailing(mailing_id, text="я" * 100 + "\nхвост")
    mailing.total_recipients = 7
    await service._publish_started(ACTOR, mailing)
    assert rec.last["payload"]["title"] == "я" * 80
    assert rec.last["payload"]["audience_count"] == 7
    # No username -> ``id <telegram id>``; a blank text -> an empty title.
    await _mailing_service(rec, _fake(scalar=None))._publish_started(
        ACTOR, _mailing(mailing_id, text=" \n")
    )
    assert rec.last["payload"]["title"] == ""
    assert rec.last["payload"]["actor_display"] == f"<code>{ACTOR}</code>"
    # No publisher -> nothing is published.
    await _mailing_service(None, session)._publish_started(ACTOR, mailing)
    assert len(rec.calls) == 3


async def test_launch_publishes_mailing_started_in_the_command_transaction() -> None:
    """``launch``: the RUN_MAILING command and ``mailing_started`` go through the SAME session
    inside ONE launch transaction (a single commit); a repeated launch publishes nothing."""
    from unittest.mock import AsyncMock

    rec = _rec()
    mailing_id = uuid4()
    mailing = _mailing(mailing_id)
    tenant = _ns(id=TENANT, is_active=True, is_deleted=False)
    session = _fake(scalars=[tenant], scalar="manager")
    command = AsyncMock()
    service = _mailing_service(
        rec, session, publisher=_ns(supports_transactional=True, publish_transactional=command)
    )
    service.repo = _ns(
        get=AsyncMock(return_value=mailing),
        buttons_by_ids=AsyncMock(return_value=[]),
        freeze_recipients=AsyncMock(return_value=7),
    )
    launched = await service.launch(ACTOR, mailing_id)
    assert launched is mailing
    assert mailing.status == "QUEUED" and mailing.total_recipients == 7
    command.assert_awaited_once_with(mailing_id, session)
    call = rec.last
    assert call["session"] is session
    assert call["event_type"] is TenantLogEventType.MAILING_STARTED
    assert call["idempotency_key"] == f"mailing_started:{mailing_id}"
    assert call["payload"]["audience_count"] == 7
    assert call["payload"]["title"] == "Акция!"
    assert session.commits == 1  # one transaction: command + event + commit
    # A repeated launch (already QUEUED) neither re-publishes the command nor the event.
    assert await service.launch(ACTOR, mailing_id) is mailing
    assert command.await_count == 1 and len(rec.calls) == 1 and session.commits == 1


async def test_process_mailing_publishes_finished_in_finish_tx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``process_mailing`` publishes EXACTLY ONE ``mailing_finished`` after ``repo.finish`` and
    BEFORE the commit that fixes the final counts (same session); a lost claim publishes
    nothing; ``_fail_exhausted`` publishes ``status=FAILED`` and skips a foreign live claim."""
    from typing import cast
    from unittest.mock import AsyncMock

    class _TracedSession(FakeSession):
        trace: list[str]

        async def commit(self) -> None:
            self.trace.append("commit")
            self.commits += 1

    def _traced(**kwargs: Any) -> _TracedSession:
        traced = _TracedSession(**kwargs)
        traced.trace = []
        return traced

    trace: list[str] = []

    class _Traced(Recorder):
        async def publish(self, session: Any, **kwargs: Any) -> bool:
            trace.append("publish")
            return await super().publish(session, **kwargs)

    rec = _Traced()
    mailing_id, owner = uuid4(), uuid4()
    counts = {DELIVERY_STATUS_SENT: 2, DELIVERY_STATUS_FAILED: 1}
    mailing = _ns(
        id=mailing_id,
        tenant_id=TENANT,
        bot_id=uuid4(),
        text="Акция!\nВторая",
        media_ref=None,
        buttons_snapshot=[],
    )

    def _finish(*_args: Any, **_kwargs: Any) -> tuple[dict[str, int], bool]:
        trace.append("finish")
        return counts, True

    repo = _ns(
        claim=AsyncMock(return_value=mailing),
        pending_batch=AsyncMock(return_value=[]),
        finish=AsyncMock(side_effect=_finish),
        fail_remaining_pending=AsyncMock(),
        heartbeat=AsyncMock(),
    )
    monkeypatch.setattr(mailing_worker, "MailingRepository", lambda session: repo)
    notify = AsyncMock()
    monkeypatch.setattr(mailing_worker, "_notify_creator", notify)
    bot_row = _ns(is_deleted=False, proxy_id=None, encrypted_token="tok", telegram_bot_id=7)
    session = _traced(scalars=[bot_row])
    session.trace = trace  # ONE trace: session commits + repo.finish + the publisher
    bot = _ns(session=_ns(close=_noop))
    settings = _ns(proxy=_ns(tenants_use_proxy=False), mailing=_ns(batch_size=10))
    result = await mailing_worker.process_mailing(
        cast("Any", session),
        mailing_id,
        settings=settings,
        storage=_ns(),
        limiter=_ns(),
        bot_factory=lambda *_args: bot,
        owner=owner,
        tenant_log=cast("Any", rec),
    )
    assert result == "COMPLETED"
    repo.claim.assert_awaited_once_with(
        mailing_id, ttl_seconds=mailing_worker.CLAIM_TTL_SECONDS, owner=owner
    )
    repo.finish.assert_awaited_once_with(mailing_id, "COMPLETED", owner=owner)
    # finish -> publish -> the commit that fixes the counts: one transaction, same session.
    assert trace[-3:] == ["finish", "publish", "commit"]
    assert trace.count("publish") == 1
    call = rec.last
    assert call["session"] is session
    assert call["event_type"] is TenantLogEventType.MAILING_FINISHED
    assert call["idempotency_key"] == f"mailing_finished:{mailing_id}"
    assert call["payload"] == {
        "mailing_id": str(mailing_id),
        "title": "Акция!",
        "sent": 2,
        "failed": 1,
        "blocked": 0,
        "status": "COMPLETED",
    }
    notify.assert_awaited_once()

    # Lost claim (a takeover finished it first): no event, no report.
    lost, lost_rec = _traced(scalars=[bot_row]), _rec()
    repo.finish = AsyncMock(return_value=(counts, False))
    notify.reset_mock()
    before = len(trace)
    assert (
        await mailing_worker.process_mailing(
            session=cast("Any", lost),
            mailing_id=mailing_id,
            settings=settings,
            storage=_ns(),
            limiter=_ns(),
            bot_factory=lambda *_args: bot,
            owner=owner,
            tenant_log=lost_rec,
        )
        == "skipped"
    )
    assert lost_rec.calls == [] and "publish" not in trace[before:]
    notify.assert_not_awaited()

    # After the transient cap: the mailing is FAILED and the event says so (same session).
    class _Session(FakeSession):
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

    exhausted, rec3 = _Session(), _rec()
    stale = _ns(id=mailing_id, tenant_id=TENANT, text="Акция!", status="QUEUED", claim_owner=owner)
    repo3 = _ns(
        get=AsyncMock(return_value=stale),
        fail_remaining_pending=AsyncMock(),
        finish=AsyncMock(return_value=({}, True)),
    )
    monkeypatch.setattr(mailing_worker, "MailingRepository", lambda session: repo3)
    await mailing_worker._fail_exhausted(
        cast("Any", lambda: exhausted),
        mailing_id,
        settings=settings,
        report_sender=None,
        metrics=None,
        owner=owner,
        tenant_log=rec3,
    )
    repo3.finish.assert_awaited_once_with(mailing_id, "FAILED", owner=owner)
    assert exhausted.commits == 1
    assert rec3.last["session"] is exhausted
    assert rec3.last["payload"]["status"] == "FAILED"
    assert rec3.last["idempotency_key"] == f"mailing_finished:{mailing_id}"
    # Another worker's live claim is not touched.
    repo3.get = AsyncMock(
        return_value=_ns(
            id=mailing_id, tenant_id=TENANT, text="x", status="QUEUED", claim_owner=uuid4()
        )
    )
    repo3.finish.reset_mock()
    await mailing_worker._fail_exhausted(
        cast("Any", lambda: exhausted),
        mailing_id,
        settings=settings,
        report_sender=None,
        metrics=None,
        owner=owner,
        tenant_log=_rec(),
    )
    repo3.finish.assert_not_awaited()


# --- production wiring: every touched service gets a REAL publisher -------------------------


async def test_publish_log_uses_pre_resolved_tenants_for_user_delete() -> None:
    """A2 (fix-plan 1): ``iam.user.delete`` passes the shops resolved BEFORE the assignments
    are removed - one ``staff_change/remove`` per shop, no lookup at publish time."""
    from unittest.mock import AsyncMock

    rec = _rec()
    first, second = uuid4(), uuid4()
    service = _iam_service(rec, _fake(execute=("staff", 777)))
    service._log_tenants = AsyncMock(side_effect=AssertionError("must not be looked up again"))
    event_type, verb = _LOG_EVENTS["iam.user.delete"]
    await service._publish_log(
        event_type,
        verb,
        actor_telegram_id=ACTOR,
        entity_type="user",
        entity_id=uuid4(),
        tenant_id=None,
        before={},
        after={"is_deleted": True},
        log_tenants=[first, second],
    )
    assert [c["tenant_id"] for c in rec.calls] == [first, second]
    assert all(
        c["event_type"] is TenantLogEventType.STAFF_CHANGE and c["payload"]["action"] == "remove"
        for c in rec.calls
    )


async def test_bulk_set_active_publishes_one_event_per_call() -> None:
    """A1 (fix-plan 1): ``bulk_set_products_active`` -> ONE ``bulk_set_active`` event with
    ``details.count`` / ``is_active``; nothing changed -> no event."""
    from unittest.mock import AsyncMock

    product_id, other_id = uuid4(), uuid4()
    titles = {product_id: _ns(name_i18n={"ru": "Ключ"}), other_id: None}
    session = _fake(scalars=["ru"], execute=(None, ACTOR), get=lambda _m, i: titles.get(i))
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    products = [_ns(id=product_id, is_active=True), _ns(id=other_id, is_active=False)]

    rec = _rec()
    service = _catalog(rec, session)
    service._bulk_products = AsyncMock(return_value=products)
    changed = await service.bulk_set_products_active(
        ACTOR, TENANT, [p.id for p in products], flag=True
    )
    assert changed == 1 and len(rec.calls) == 1 and service._pending_log == []
    call = rec.last
    assert call["payload"]["action"] == "bulk_set_active"
    assert call["payload"]["entity_type"] == "product"
    assert call["payload"]["entity_id"] == str(other_id)
    assert call["payload"]["details"]["count"] == 1
    assert call["payload"]["details"]["is_active"] is True
    assert "bulk" not in call["payload"]["details"]

    rec2 = _rec()
    service2 = _catalog(rec2, session)
    service2._bulk_products = AsyncMock(return_value=products)
    assert (
        await service2.bulk_set_products_active(ACTOR, TENANT, [p.id for p in products], flag=True)
        == 0
    )
    assert rec2.calls == []


async def test_placement_audit_verb_is_explicit_and_unresolved_payload_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A5 (fix-plan 1): a description-only placement change is ``update_description``; a change
    without differences publishes nothing (``log=False``); an unmapped payload warns."""
    from unittest.mock import Mock

    import app.modules.catalog.service as catalog_service_mod

    placement_id = uuid4()
    titles = {placement_id: _ns(name_i18n={"ru": "Ключ"})}
    service = _catalog(
        _rec(), _fake(scalars=["ru"], execute=(None, ACTOR), get=lambda _m, i: titles.get(i))
    )
    await service._audit(
        ACTOR,
        TENANT,
        "product_change",
        "product",
        placement_id,
        {"prices": {"rub": "1.00"}, "description": True},
        log_action="update_description",
    )
    assert service._tenant_log.last["payload"]["action"] == "update_description"
    assert service._tenant_log.last["payload"]["details"] == {
        "prices": {"rub": "1.00"},
        "description": True,
    }
    before = len(service._tenant_log.calls)
    await service._audit(
        ACTOR,
        TENANT,
        "product_change",
        "product",
        placement_id,
        {"prices": {"rub": "1.00"}},
        log_action="update_description",
        log=False,
    )
    assert len(service._tenant_log.calls) == before
    fake_log = Mock()
    monkeypatch.setattr(catalog_service_mod, "_log", fake_log)
    await service._audit(ACTOR, TENANT, "product_change", "product", uuid4(), {"mystery": 1})
    fake_log.warning.assert_called_once()
    assert fake_log.warning.call_args.args[0] == "catalog_log_verb_unresolved"
    assert len(service._tenant_log.calls) == before


def test_every_catalog_audit_call_site_resolves_a_log_verb() -> None:
    """A5: every ``self._audit(...)`` call of :class:`CatalogService` passes ``log_action`` (or a
    non-literal payload requires it); a literal payload must map to a verb - nothing silent.

    D3 (fix-plan 3): ``log_action`` resolves the verb ONLY as a string literal. A conditional verb
    whose other branch is ``None`` (``copy_placement``: ``_LOG_BULK_COPY if log_bulk else None``)
    falls back to the payload mapping in that branch - so its literal payload keys must map to
    a verb on their own (exactly ``{"restored", "subcategory_id"}`` / ``{"subcategory_id"}`` do).
    """
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(CatalogService))
    unresolved: list[str] = []
    conditional: set[frozenset[str]] = set()
    calls = 0
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_audit"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "self"
        ):
            continue
        calls += 1
        keywords = {keyword.arg for keyword in node.keywords}
        verb = next(
            (keyword.value for keyword in node.keywords if keyword.arg == "log_action"), None
        )
        if isinstance(verb, ast.Constant) and isinstance(verb.value, str):
            continue  # an explicit literal verb is the only form resolved on its own (D3)
        if (
            isinstance(verb, ast.IfExp)
            and isinstance(verb.body, ast.Constant)
            and isinstance(verb.body.value, str)
            and isinstance(verb.orelse, ast.Constant)
            and isinstance(verb.orelse.value, str)
        ):
            continue  # both branches are literal verbs (``"price_change" if ... else "update..."``)
        payload = node.args[5] if len(node.args) > 5 else None
        keys = None
        if isinstance(payload, ast.Dict):
            keys = frozenset(
                key.value
                for key in payload.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            ) - {"bulk"}
        if (
            isinstance(verb, ast.IfExp)
            and isinstance(verb.orelse, ast.Constant)
            and verb.orelse.value is None
            and keys is not None
        ):
            conditional.add(keys)  # D3: the ``None`` branch relies on the payload mapping
        if keys is None or keys not in _CATALOG_LOG_VERBS:
            unresolved.append(f"line {node.lineno}: keywords={sorted(str(k) for k in keywords)}")
    assert calls > 10
    assert not unresolved, unresolved
    assert {keys: _CATALOG_LOG_VERBS[keys] for keys in conditional} == {
        frozenset({"restored", "subcategory_id"}): "restore",
        frozenset({"subcategory_id"}): "create",
    }


def _assert_real(service: Any, outbox: Any) -> None:
    publisher = service._tenant_log
    assert isinstance(publisher, TenantLogPublisher)
    assert publisher._broker is outbox  # noqa: SLF001 - the wiring guard looks through


def test_di_providers_wire_the_tenant_log_publisher() -> None:
    outbox = _ns()
    session, audit, storage = _ns(), _AUDIT, _ns()
    _assert_real(OrdersProvider().provide_purchase_service(session, audit, _ns(), outbox), outbox)
    _assert_real(BillingProvider().provide_adjustment_service(session, outbox), outbox)
    iam = IamProvider()
    _assert_real(iam.provide_tenant_admin_service(session, _PERMISSIONS, _ns(), outbox), outbox)
    _assert_real(iam.provide_user_admin_service(session, _PERMISSIONS, outbox), outbox)
    _assert_real(iam.provide_role_admin_service(session, _PERMISSIONS, outbox), outbox)
    _assert_real(iam.provide_access_admin_service(session, _PERMISSIONS, outbox), outbox)
    catalog = CatalogProvider()
    _assert_real(
        catalog.provide_catalog_service(session, _PERMISSIONS, audit, storage, outbox), outbox
    )
    _assert_real(
        catalog.provide_catalog_items_service(session, _PERMISSIONS, audit, storage, outbox), outbox
    )
    _assert_real(
        MailingsProvider().provide_mailing_service(session, _PERMISSIONS, _ns(), storage, outbox),
        outbox,
    )


def test_manual_construction_sites_pass_the_publisher() -> None:
    """Client-bot handlers, billing poll and the bot_worker consumer are built by hand:
    every ``PurchaseService`` / ``TopupService`` / ``BinanceTopupService`` call passes
    ``tenant_log=``; ``register_billing_tasks`` / the scheduler hand it over too."""
    tree = ast.parse(CLIENT_BOT.read_text(encoding="utf-8"))
    constructions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"PurchaseService", "TopupService", "BinanceTopupService"}
    ]
    # 6 sites: ``topup_txid_prompt`` reads the payment with a plain SELECT (F15 guard: no
    # service inside a ``session_factory.begin()`` block), so it constructs no service.
    assert len(constructions) >= 6
    for call in constructions:
        assert "tenant_log" in {kw.arg for kw in call.keywords}, ast.dump(call)[:200]
    assert "tenant_log=tenant_log" in inspect.getsource(register_billing_tasks)
    assert "tenant_log=tenant_log" in inspect.getsource(mailing_worker.register_mailing_consumer)
    scheduler_source = inspect.getsource(scheduler.scheduler_component)
    assert scheduler_source.count("tenant_log=TenantLogPublisher(outbox_broker)") == 2
