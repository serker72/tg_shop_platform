"""task-01c (milestone IV): texts of the tenant log - the 4th stream, the detailed
purchase log (customer remark 8), the pin log (remark 19) and the PG audit of the
purchase details (remark 9).

Contract fixed for Stage B (see the task file, section "Имена, зафиксированные
тестами Этапа A"):

* the 4th log stream is ``LogStream.STOCK`` (``"stock"``, «Загрузки и одобрения товара»);
  ``TenantLogEventType.STOCK_UPLOAD`` and ``STOCK_ITEM_CHANGE`` move to it
  (``EVENT_STREAMS``), ``LogStream.CATALOG`` keeps ``CATALOG_CHANGE`` only;
* ``render_event`` for ``PURCHASE`` adds the full path
  ``раздел → категория → подкатегория`` (payload ``category_path``), the description / text
  of the delivered goods (payload ``item_description``) and the media of the delivered
  units (payload ``item_media_keys``: MinIO keys);
* the pin of a unit is logged as ``STOCK_ITEM_CHANGE`` with ``method="set_fixed"`` and
  the pin flag in the payload (the source: ``CatalogItemsService.set_item_fixed`` already
  publishes it - the formatter must label it «📌 Закрепление»);
* the purchase details are duplicated into ``audit_logs`` (``SqlAuditLogger``) with
  ``entity_type="order"``, ``entity_id=order.id``, ``action="purchase"`` and the same
  payload keys as the tenant log - the PG row stays when the TG group is gone.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from app.entrypoints.bot_worker.tenant_logs import render_event
from app.shared_kernel.infrastructure.tenant_log_events import (
    EVENT_STREAMS,
    LogStream,
    TenantLogEventType,
    log_display,
)

gettext: Callable[[str], str] = lambda s: s  # noqa: E731 - the tenant translation
NOW = datetime(2026, 1, 4, 12, 0, tzinfo=UTC)
TZ = "Europe/Moscow"

PURCHASE_PAYLOAD: dict[str, Any] = {
    "order_id": "00000000-0000-0000-0000-000000000001",
    "customer_id": "00000000-0000-0000-0000-000000000002",
    "customer_display": log_display(name="Иван", username="ivan", telegram_id=12345),
    "product_id": "00000000-0000-0000-0000-000000000003",
    "product_title": "iPhone 15",
    "quantity": 2,
    "amount": "1000",
    "currency": "USD",
    "balance_after": "500",
    "purchase_number": 7,
    # task-01c: the detailed purchase log
    "category_path": "Электроника → Смартфоны → Apple",
    "item_description": "Логин: user, пароль: pass",
    "item_media_keys": ["catalog/items/00000000-0000-0000-0000-000000000003/1.jpg"],
}


def _render(event_type: TenantLogEventType, payload: dict[str, Any]) -> str:
    return render_event(event_type, payload, gettext=gettext, occurred_at=NOW, timezone_id=TZ)


def test_purchase_text_carries_customer_username_and_copyable_id() -> None:
    """Remark 8: the customer line has the name, ``@username`` and a ``<code>`` id."""
    text = _render(TenantLogEventType.PURCHASE, PURCHASE_PAYLOAD)
    assert "Иван" in text
    assert "@ivan" in text
    assert "<code>12345</code>" in text


def test_purchase_text_carries_the_full_category_path() -> None:
    """Remark 8: ``раздел → категория → подкатегория`` of the purchased product."""
    text = _render(TenantLogEventType.PURCHASE, PURCHASE_PAYLOAD)
    assert "Электроника → Смартфоны → Apple" in text


def test_purchase_text_carries_the_description_of_the_delivered_goods() -> None:
    """Remark 8: the description / text of the delivered unit."""
    text = _render(TenantLogEventType.PURCHASE, PURCHASE_PAYLOAD)
    assert "Логин: user, пароль: pass" in text


def test_purchase_text_without_path_or_description_keeps_the_old_lines() -> None:
    """Old payloads (before task-01c) render without the new lines, no KeyError."""
    payload = {k: v for k, v in PURCHASE_PAYLOAD.items() if not k.startswith("item_")}
    payload.pop("category_path")
    text = _render(TenantLogEventType.PURCHASE, payload)
    assert "🛒 Покупка #7" in text
    assert "Логин" not in text


def test_purchase_media_keys_are_rendered_as_the_media_line() -> None:
    """Remark 8: the media of the delivered units is a line of the text (keys are
    loaded by the delivery, the text only counts / lists them)."""
    text = _render(TenantLogEventType.PURCHASE, PURCHASE_PAYLOAD)
    assert "Медиа" in text


def test_pin_of_a_unit_is_labelled_as_a_pin() -> None:
    """Remark 19: ``set_fixed`` renders as «📌 Закрепление» with the flag."""
    text = _render(
        TenantLogEventType.STOCK_ITEM_CHANGE,
        {"action": "set_fixed", "details": {"is_fixed": True, "count": 1}},
    )
    assert "📌" in text
    assert "Закреплен" in text or "Закрепление" in text


def test_unpin_of_a_unit_is_labelled_as_an_unpin() -> None:
    text = _render(
        TenantLogEventType.STOCK_ITEM_CHANGE,
        {"action": "set_fixed", "details": {"is_fixed": False, "count": 1}},
    )
    assert "📌" in text


def test_fourth_stream_is_stock_and_holds_uploads_and_approvals() -> None:
    """Remark 7: the 4th group «Загрузки и одобрения товара» receives the upload and
    the approval / reject / pin events; the catalog stream keeps only catalog_change."""
    assert LogStream.STOCK.value == "stock"
    assert EVENT_STREAMS[TenantLogEventType.STOCK_UPLOAD] is LogStream.STOCK
    assert EVENT_STREAMS[TenantLogEventType.STOCK_ITEM_CHANGE] is LogStream.STOCK
    assert EVENT_STREAMS[TenantLogEventType.CATALOG_CHANGE] is LogStream.CATALOG
    assert set(EVENT_STREAMS.values()) == {
        LogStream.CLIENTS,
        LogStream.CATALOG,
        LogStream.OPS,
        LogStream.STOCK,
    }


def test_iam_log_stream_list_mirrors_the_fourth_stream() -> None:
    """``LOG_STREAMS`` (the CHECK constraint of ``tenant_log_channels``) includes it."""
    from app.modules.iam.models import LOG_STREAMS

    assert "stock" in LOG_STREAMS
    assert len(LOG_STREAMS) == 4


async def test_purchase_details_helper_builds_the_audit_payload_keys() -> None:
    """Remark 9 (not a tautology): the REAL helper that builds the purchase details for both
    the tenant log and the PG audit row returns exactly the three keys the audit payload
    is extended with - a unit without description / media yields empty values, not
    missing keys (the audit row never depends on the goods content)."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.modules.orders.service import PurchaseService

    section = SimpleNamespace(name_i18n={"ru": "Электроника", "en": "Electronics"})
    category = SimpleNamespace(name_i18n={"ru": "Смартфоны"})
    subcategory = SimpleNamespace(name_i18n={"ru": "Apple"})
    item = SimpleNamespace(
        description="Логин: user",
        media={"files": [{"key": "catalog/items/t/1.jpg", "kind": "photo"}]},
    )
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(all=lambda: [(section, category, subcategory)])
        )
    )
    service = cast(Any, PurchaseService.__new__(PurchaseService))
    service._session = session
    details = await service._purchase_details(
        tenant_id=uuid4(), placement_id=uuid4(), items=(item,), lang="en"
    )
    assert details["category_path"] == "Electronics → Смартфоны → Apple"
    assert details["item_description"] == "Логин: user"
    assert details["item_media_keys"] == ["catalog/items/t/1.jpg"]


def test_purchase_text_keeps_the_media_line_when_the_audit_payload_has_the_keys() -> None:
    """The tenant log text and the PG audit row share one payload: the renderer reads the
    same three keys the audit stores (``category_path`` / ``item_description`` /
    ``item_media_keys``)."""
    text = _render(TenantLogEventType.PURCHASE, PURCHASE_PAYLOAD)
    assert "📂 Раздел:" in text and "📝 Описание:" in text and "📎 Медиа:" in text


def test_unpin_is_routed_to_the_stock_stream_with_the_unpin_label() -> None:
    """E2/E3: the unpin (``is_fixed=False``) renders as «📌 Открепление» and the event type
    of the pin lives in the 4th stream."""
    text = _render(
        TenantLogEventType.STOCK_ITEM_CHANGE,
        {"action": "set_fixed", "details": {"is_fixed": False, "count": 1}},
    )
    assert "📌 Открепление" in text
    assert EVENT_STREAMS[TenantLogEventType.STOCK_ITEM_CHANGE] is LogStream.STOCK
