"""Unit tests of the invoice deduplication and configurable quick top-up amounts (task-01d).

Contract (stage A):
- ``TopupService.create_topup`` reuses an active (``PENDING``) invoice of the same
  tenant/customer/amount/provider: the second call creates NO new ``Payment`` row and
  returns the same ``checkout_url``. An ``EXPIRED`` / ``PAID`` / ``FAILED`` invoice is
  not a duplicate.
- ``TenantSettings.quick_topup_amounts`` (JSONB, default ``[50, 100, 200]``) is validated
  by ``validate_tenant_settings`` (positive numbers, non-empty, at most 5 values) and is
  editable in the ``BillingSG`` dialog.
- The client bot no longer hardcodes ``(100, 500, 1000)`` and reads the shop settings.
"""

from __future__ import annotations

import inspect
import json
import re
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB

from app.modules.billing import topup as topup_module
from app.modules.billing.models import Payment
from app.modules.billing.presentation.tg_master import settings as billing_settings
from app.modules.billing.presentation.tg_master.states import BillingSG
from app.modules.billing.providers.base import InvoiceData
from app.modules.billing.topup import TopupService
from app.modules.catalog.service_storefront import StorefrontService
from app.modules.iam.admin_service import TENANT_SETTINGS_FIELDS, validate_tenant_settings
from app.modules.iam.models import TenantSettings
from app.shared_kernel.domain.exceptions import ValidationError

pytestmark = pytest.mark.req("R-IV.1")

TENANT = uuid4()
CUSTOMER = uuid4()


def _sql(stmt: Any) -> str:
    try:
        return str(
            stmt.compile(
                dialect=postgresql.dialect(),  # type: ignore[no-untyped-call]
                compile_kwargs={"literal_binds": True},
            )
        )
    except Exception:  # noqa: BLE001 - a fallback for exotic bind types
        return str(stmt)


class _Result:
    def __init__(self, row: Any) -> None:
        self._row = row

    def scalar_one_or_none(self) -> Any:
        return self._row

    def scalar(self) -> Any:
        return self._row

    def first(self) -> Any:
        return self._row

    def all(self) -> list[Any]:
        return [] if self._row is None else [self._row]

    def scalars(self) -> _Result:
        return self

    def __iter__(self) -> Any:
        return iter(self.all())


class _FakeSession:
    """Simulates the DB reads of ``create_topup`` over one existing payment.

    The SQL text is inspected so the dedup query really has to filter by tenant,
    customer, amount and status ``PENDING`` (a missing predicate breaks the test).
    """

    def __init__(self, existing: Any = None) -> None:
        self.existing = existing
        self.added: list[Any] = []
        self.commits = 0
        self.rollbacks = 0

    async def scalar(self, stmt: Any, *args: Any, **kwargs: Any) -> Any:
        return self._answer(stmt)

    async def scalars(self, stmt: Any, *args: Any, **kwargs: Any) -> _Result:
        return _Result(self._answer(stmt))

    async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> _Result:
        return _Result(self._answer(stmt))

    def _answer(self, stmt: Any) -> Any:
        sql = _sql(stmt)
        if "payments" in sql:
            existing = self.existing
            if existing is None or existing.status != "PENDING":
                return None
            if str(existing.tenant_id) not in sql:
                return None
            if str(existing.customer_id) not in sql:
                return None
            amounts = {str(existing.amount), format(existing.amount, "f")}
            if not any(value in sql for value in amounts):
                return None
            return existing
        if "tenant_settings" in sql:
            return "RUB"
        return None

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def flush(self) -> None:
        return None


class _FakeProvider:
    def __init__(self, url: str = "https://pay/new") -> None:
        self.url = url
        self.calls: list[tuple[Decimal, str, str]] = []

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        self.calls.append((amount, currency, payment_id))
        return InvoiceData(external_id=f"inv-{payment_id}", checkout_url=self.url)


def _wire(monkeypatch: pytest.MonkeyPatch, provider: Any) -> None:
    settings = SimpleNamespace(is_enabled=True, fee_percent=Decimal("0"))
    monkeypatch.setattr(
        topup_module.PaymentSettingsService, "get", AsyncMock(return_value=settings)
    )
    monkeypatch.setattr(StorefrontService, "context", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(topup_module, "build_provider", lambda s, **kw: provider)


def _service(session: _FakeSession) -> TopupService:
    return TopupService(cast("Any", session), outbox=SimpleNamespace(), audit=SimpleNamespace())


def _payment(**overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "customer_id": CUSTOMER,
        "provider": "btcpay",
        "external_id": "inv-old",
        "amount": Decimal("50.00"),
        "fee_percent": Decimal("0"),
        "currency": "RUB",
        "status": "PENDING",
        "checkout_url": "https://pay/existing",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _checkout_url(result: Any) -> Any:
    """Field-name-agnostic extraction of the checkout url of the service result."""
    if hasattr(result, "checkout_url"):
        return result.checkout_url
    nested = getattr(result, "payment", None)
    if nested is not None and hasattr(nested, "checkout_url"):
        return nested.checkout_url
    if isinstance(result, (tuple, list)):
        for item in result:
            if hasattr(item, "checkout_url"):
                return item.checkout_url
    return getattr(result, "url", None)


def _added_payments(session: _FakeSession) -> list[Payment]:
    return [row for row in session.added if isinstance(row, Payment)]


# --- deduplication behaviour ---------------------------------------------------------------


async def test_active_pending_invoice_is_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = _payment()
    session = _FakeSession(existing)
    provider = _FakeProvider("https://pay/new")
    _wire(monkeypatch, provider)

    result = await _service(session).create_topup(TENANT, CUSTOMER, Decimal("50.00"))

    assert _checkout_url(result) == "https://pay/existing"
    assert provider.calls == []  # no second provider invoice is created
    assert _added_payments(session) == []  # no second Payment row


@pytest.mark.parametrize("status", ["EXPIRED", "PAID", "FAILED"])
async def test_non_pending_invoice_is_not_a_duplicate(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    existing = _payment(status=status, external_id=f"inv-{status}")
    session = _FakeSession(existing)
    provider = _FakeProvider("https://pay/new")
    _wire(monkeypatch, provider)

    result = await _service(session).create_topup(TENANT, CUSTOMER, Decimal("50.00"))

    assert _checkout_url(result) == "https://pay/new"
    assert len(_added_payments(session)) == 1
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("amount", Decimal("75.00")),
        ("customer_id", uuid4()),
        ("tenant_id", uuid4()),
    ],
    ids=["amount", "customer", "tenant"],
)
async def test_other_amount_customer_or_tenant_creates_new_invoice(
    monkeypatch: pytest.MonkeyPatch, field: str, value: Any
) -> None:
    existing = _payment()
    session = _FakeSession(existing)
    provider = _FakeProvider("https://pay/new")
    _wire(monkeypatch, provider)

    kwargs: dict[str, Any] = {
        "tenant_id": TENANT,
        "customer_id": CUSTOMER,
        "amount": Decimal("50.00"),
    }
    kwargs[field] = value
    result = await _service(session).create_topup(
        kwargs["tenant_id"], kwargs["customer_id"], kwargs["amount"]
    )

    assert _checkout_url(result) == "https://pay/new"
    assert len(_added_payments(session)) == 1
    assert len(provider.calls) == 1


# --- TenantSettings.quick_topup_amounts ----------------------------------------------------


def _column_default(column: Any) -> Any:
    default = column.default
    if default is not None:
        arg = default.arg
        if callable(arg):
            # SQLAlchemy ORM wraps zero-arg callables into a context-taking form.
            try:
                value = arg()
            except TypeError:
                value = arg(None)
        else:
            value = arg
        if value is not None:
            return list(value)
    server_default = column.server_default
    if server_default is None:
        return None
    raw = str(getattr(server_default, "arg", server_default))
    raw = raw.replace("::jsonb", "").strip()
    if (raw.startswith("'") and raw.endswith("'")) or (raw.startswith('"') and raw.endswith('"')):
        raw = raw[1:-1]
    try:
        return json.loads(raw)
    except ValueError:
        match = re.search(r"\[[^\]]*\]", raw)
        return json.loads(match.group(0)) if match else None


def _numbers(values: Any) -> list[float]:
    return [float(value) for value in values]


def test_quick_topup_amounts_column_is_jsonb_with_default_50_100_200() -> None:
    column = TenantSettings.__table__.c.quick_topup_amounts
    assert isinstance(column.type, JSONB)
    assert _numbers(_column_default(column) or []) == [50.0, 100.0, 200.0]


def test_quick_topup_amounts_field_is_registered() -> None:
    assert "quick_topup_amounts" in TENANT_SETTINGS_FIELDS


@pytest.mark.parametrize(
    "amounts",
    [[50, 100, 200], [100], [10, 20, 30, 40, 50]],
    ids=["default", "single", "max-five"],
)
def test_quick_topup_amounts_accepts_positive_list(amounts: list[int]) -> None:
    result = validate_tenant_settings({"quick_topup_amounts": amounts})
    assert _numbers(result["quick_topup_amounts"]) == _numbers(amounts)


@pytest.mark.parametrize(
    "amounts",
    [
        [],
        [0],
        [-50],
        [50, -1],
        [50, 0, 100],
        [True],
        ["50"],
        None,
        "50,100",
        [10, 20, 30, 40, 50, 60],
    ],
    ids=[
        "empty",
        "zero",
        "negative",
        "mixed-negative",
        "mixed-zero",
        "bool",
        "string-item",
        "none",
        "not-a-list",
        "too-many",
    ],
)
def test_quick_topup_amounts_rejects_invalid_list(amounts: Any) -> None:
    with pytest.raises(ValidationError):
        validate_tenant_settings({"quick_topup_amounts": amounts})


# --- Master Bot: BillingSG quick-amounts window --------------------------------------------


class _FakeAdminService:
    def __init__(self) -> None:
        self.calls: list[tuple[int, Any, dict[str, Any]]] = []

    async def update_settings(self, actor: int, tenant_id: Any, changes: Any) -> Any:
        # Mirror the real service: the validation runs before the write.
        validated = validate_tenant_settings(changes)
        self.calls.append((actor, tenant_id, dict(validated)))
        return SimpleNamespace()


def _manager(tenant_id: Any = TENANT, actor: int = 501) -> Any:
    return SimpleNamespace(
        dialog_data={},
        start_data={"tenant_id": str(tenant_id)},
        middleware_data={"event_from_user": SimpleNamespace(id=actor)},
        switch_to=AsyncMock(),
    )


def _wire_billing(monkeypatch: pytest.MonkeyPatch, service: Any = None) -> _FakeAdminService:
    resolved: _FakeAdminService = service if service is not None else _FakeAdminService()

    async def _resolve(manager: Any, kind: Any) -> Any:
        return resolved

    monkeypatch.setattr(billing_settings, "_allowed", lambda manager, tenant_id: True)
    monkeypatch.setattr(billing_settings, "resolve", _resolve)
    return resolved


def _collect(widget: Any) -> list[Any]:
    out: list[Any] = []
    seen: set[int] = {id(widget)}
    stack = [widget]
    while stack:
        current = stack.pop()
        out.append(current)
        for attr in ("keyboard", "widgets", "buttons", "rows", "columns", "on_message"):
            value = getattr(current, attr, None)
            if value is None:
                continue
            children = (
                list(value)
                if isinstance(value, (list, tuple))
                else [value]
                if hasattr(value, "__dict__") and not isinstance(value, (str, int, bool))
                else []
            )
            for child in children:
                if id(child) not in seen:
                    seen.add(id(child))
                    stack.append(child)
    return out


def _widget_ids(window: Any) -> set[str]:
    ids: set[str] = set()
    for widget in _collect(window):
        widget_id = getattr(widget, "widget_id", None)
        if isinstance(widget_id, str):
            ids.add(widget_id)
    return ids


def test_billing_dialog_has_quick_amounts_window_and_button() -> None:
    dialog = billing_settings.billing_dialog()
    assert BillingSG.quick_amounts in dialog.windows
    assert "b_quick" in _widget_ids(dialog.windows[BillingSG.menu])
    assert "b_quick_in" in _widget_ids(dialog.windows[BillingSG.quick_amounts])


async def test_quick_amounts_input_saves_positive_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _wire_billing(monkeypatch)
    manager = _manager()

    await billing_settings.on_quick_amounts(None, None, manager, "50, 100, 200")

    assert len(service.calls) == 1
    actor, tenant_id, changes = service.calls[0]
    assert actor == 501 and tenant_id == TENANT
    assert _numbers(changes["quick_topup_amounts"]) == [50.0, 100.0, 200.0]
    manager.switch_to.assert_awaited_with(BillingSG.menu)


@pytest.mark.parametrize(
    "value",
    ["", "0, 100", "-50", "50, abc", "1, 2, 3, 4, 5, 6"],
    ids=["empty", "zero", "negative", "not-a-number", "too-many"],
)
async def test_quick_amounts_input_rejects_invalid_value(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    service = _wire_billing(monkeypatch)
    manager = _manager()

    await billing_settings.on_quick_amounts(None, None, manager, value)

    assert service.calls == []
    assert manager.dialog_data.get("billing_error")


# --- client bot reads configured amounts ---------------------------------------------------


def test_client_bot_uses_configured_amounts_instead_of_hardcoded_triplet() -> None:
    from app.modules.storefront.presentation.tg_client import catalog

    source = inspect.getsource(catalog)
    assert "(100, 500, 1000)" not in source
    assert "quick_topup_amounts" in source


# --- E2 / B9 targeted regression tests ---------------------------------------------------


async def test_active_invoice_filters_out_zombie_and_expired_rows() -> None:
    """B5: _active_invoice excludes checkout_url IS NULL, pending:*, and >PENDING_TTL_HOURS."""
    captured: list[str] = []

    class _CapturingSession:
        async def scalar(self, stmt: Any, *args: Any, **kwargs: Any) -> Any:
            captured.append(_sql(stmt))
            return None

    service = TopupService(cast("Any", _CapturingSession()), outbox=None, audit=cast("Any", None))
    assert await service._active_invoice(TENANT, CUSTOMER, Decimal("50.00"), "btcpay") is None
    assert len(captured) == 1
    sql = captured[0]
    assert "checkout_url IS NOT NULL" in sql
    assert "pending:%" in sql
    assert "NOT LIKE" in sql or "not like" in sql.lower()
    assert "created_at >=" in sql


async def test_concurrent_integrity_error_retries_until_winner_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5: IntegrityError before winner commits tx2 retries briefly and returns winner."""
    from sqlalchemy.exc import IntegrityError

    winner = _payment(checkout_url="https://pay/winner")
    calls = 0

    class _RaceSession:
        def __init__(self) -> None:
            self.rollbacks = 0
            self.added: list[Any] = []
            self._first_commit = True

        async def scalar(self, stmt: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            sql = _sql(stmt)
            if "tenant_settings" in sql:
                return "RUB"
            if "payments" in sql:
                calls += 1
                # Call 1: pre-insert check (None); Call 2: retry 1 (still None); Call 3: winner!
                return winner if calls >= 3 else None
            return None

        def add(self, obj: Any) -> None:
            self.added.append(obj)

        async def commit(self) -> None:
            if self._first_commit:
                self._first_commit = False
                raise IntegrityError("dup", {}, Exception("uq_payments_btcpay_pending"))

        async def rollback(self) -> None:
            self.rollbacks += 1

    session = _RaceSession()
    provider = _FakeProvider("https://pay/should-not-be-called")
    _wire(monkeypatch, provider)
    monkeypatch.setattr(topup_module, "_CONCURRENT_RETRY_DELAY_SECONDS", 0)
    result = await TopupService(
        cast("Any", session), outbox=None, audit=cast("Any", None)
    ).create_topup(TENANT, CUSTOMER, Decimal("50.00"))
    assert result.checkout_url == "https://pay/winner"
    assert session.rollbacks == 1
    assert provider.calls == []


async def test_concurrent_integrity_error_raises_domain_error_when_winner_stays_uncommitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5: bounded retries fail with DomainError(topup_in_progress), never raw IntegrityError."""
    from sqlalchemy.exc import IntegrityError

    from app.shared_kernel.domain.exceptions import DomainError

    class _StuckRaceSession:
        def __init__(self) -> None:
            self.rollbacks = 0

        async def scalar(self, stmt: Any, *args: Any, **kwargs: Any) -> Any:
            if "tenant_settings" in _sql(stmt):
                return "RUB"
            return None

        def add(self, obj: Any) -> None:
            return None

        async def commit(self) -> None:
            raise IntegrityError("dup", {}, Exception("uq_payments_btcpay_pending"))

        async def rollback(self) -> None:
            self.rollbacks += 1

    session = _StuckRaceSession()
    _wire(monkeypatch, _FakeProvider())
    monkeypatch.setattr(topup_module, "_CONCURRENT_RETRY_DELAY_SECONDS", 0)
    with pytest.raises(DomainError) as exc_info:
        await TopupService(cast("Any", session), outbox=None, audit=cast("Any", None)).create_topup(
            TENANT, CUSTOMER, Decimal("50.00")
        )
    assert exc_info.value.code == "topup_in_progress"
    assert session.rollbacks == 1


async def test_on_quick_amounts_catches_permission_denied_with_notice_and_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3/B7-catch: PermissionDeniedError shows notice_and_alert and does not crash."""
    from app.shared_kernel.domain.exceptions import PermissionDeniedError

    class _DeniedAdminService:
        async def update_settings(self, actor: int, tenant_id: Any, validated: Any) -> Any:
            raise PermissionDeniedError("no shop.settings")

    _wire_billing(monkeypatch, _DeniedAdminService())
    notices: list[str] = []

    async def _fake_notice(manager: Any, text: str) -> None:
        notices.append(text)

    monkeypatch.setattr(billing_settings, "notice_and_alert", _fake_notice)
    manager = _manager()

    await billing_settings.on_quick_amounts(None, None, manager, "50, 100")

    assert manager.dialog_data.get("billing_error")
    assert len(notices) == 1
    manager.switch_to.assert_awaited_with(BillingSG.menu)


@pytest.mark.parametrize(
    "raw",
    ["sNaN", "NaN", "Infinity", "-Infinity", "10.123", "0.5", "100001"],
)
def test_parse_amounts_and_update_settings_reject_bad_decimals(raw: str) -> None:
    parsed = billing_settings._parse_amounts(raw)
    if parsed is not None:
        with pytest.raises(ValidationError):
            validate_tenant_settings({"quick_topup_amounts": parsed})
    else:
        assert parsed is None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 0.5, 100001, 10.123])
def test_validate_tenant_settings_rejects_bad_numeric_values(bad: float) -> None:
    with pytest.raises(ValidationError):
        validate_tenant_settings({"quick_topup_amounts": [bad]})


def test_fractional_amount_accepted_and_parsed_as_decimal() -> None:
    assert billing_settings._parse_amounts("10.5, 25.75") == [10.5, 25.75]
    validated = validate_tenant_settings({"quick_topup_amounts": [10.5, 25.75, 10.50]})
    assert validated["quick_topup_amounts"] == [10.5, 25.75]
    assert Decimal(str(validated["quick_topup_amounts"][0])) == Decimal("10.5")
    assert Decimal(str(validated["quick_topup_amounts"][1])) == Decimal("25.75")


async def test_quick_amounts_getter_displays_current_shop_amounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeSettingsSvc:
        async def get_quick_topup_amounts(self, tenant_id: Any) -> list[int | float]:
            assert tenant_id == TENANT
            return [25, 75.5, 150]

    monkeypatch.setattr(billing_settings, "_allowed", lambda manager, tenant_id: True)

    async def _resolve(manager: Any, kind: Any) -> Any:
        return _FakeSettingsSvc()

    monkeypatch.setattr(billing_settings, "resolve", _resolve)
    data = await billing_settings.quick_amounts_getter(_manager())
    assert "25, 75.5, 150" in data["text"]


async def test_ops_and_binance_buttons_are_superuser_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiogram_dialog.widgets.kbd import Start

    dialog = billing_settings.billing_dialog()
    buttons = {
        w.widget_id: w for w in _collect(dialog.windows[BillingSG.menu]) if isinstance(w, Start)
    }
    assert "b_ops" in buttons and "b_binance" in buttons
    assert buttons["b_ops"].is_(data={"is_superuser": True}, manager=None) is True  # type: ignore[arg-type]
    assert buttons["b_ops"].is_(data={"is_superuser": False}, manager=None) is False  # type: ignore[arg-type]
    assert buttons["b_binance"].is_(data={"is_superuser": True}, manager=None) is True  # type: ignore[arg-type]
    assert buttons["b_binance"].is_(data={"is_superuser": False}, manager=None) is False  # type: ignore[arg-type]

    monkeypatch.setattr(billing_settings, "_allowed", lambda manager, tenant_id: True)
    monkeypatch.setattr(
        billing_settings,
        "_snapshot_or_none",
        lambda manager: SimpleNamespace(
            is_superuser=True, decide=lambda *a, **kw: SimpleNamespace(allowed=True)
        ),
    )

    class _FakeSvc:
        async def get(self, tenant_id: Any, provider: str = "btcpay") -> Any:
            return None

    async def _resolve(manager: Any, kind: Any) -> Any:
        return _FakeSvc()

    monkeypatch.setattr(billing_settings, "resolve", _resolve)
    menu_data = await billing_settings.menu_getter(_manager())
    assert menu_data["is_superuser"] is True

    monkeypatch.setattr(
        billing_settings,
        "_snapshot_or_none",
        lambda manager: SimpleNamespace(
            is_superuser=False, decide=lambda *a, **kw: SimpleNamespace(allowed=False)
        ),
    )
    menu_data_non_su = await billing_settings.menu_getter(_manager())
    assert menu_data_non_su["is_superuser"] is False
