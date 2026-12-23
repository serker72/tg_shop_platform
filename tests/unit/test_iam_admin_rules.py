"""Pure business rules of the IAM admin services (no database)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from app.core.observability.metrics import build_metrics, render_metrics
from app.modules.iam import admin_service as svc
from app.modules.iam.admin_repository import OVERRIDE_SLOT_CONSTRAINT, build_override_upsert
from app.modules.iam.cache import InvalidationResult
from app.modules.iam.metrics import CacheInvalidationFailures
from app.modules.iam.models import SHOP_CURRENCIES
from app.modules.iam.permissions import GLOBAL_PERMISSIONS, PRODUCTS_VIEW
from app.shared_kernel.domain.exceptions import (
    EntityAlreadyExistsError,
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)

pytestmark = pytest.mark.req("R-II.2")

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _user(**kw: Any) -> Any:
    return SimpleNamespace(id=kw.get("id", uuid4()), is_superuser=kw.get("is_superuser", False))


def _session(**pending: Any) -> AsyncMock:
    session = AsyncMock()
    session.new, session.dirty, session.deleted = (), (), ()
    for key, value in pending.items():
        setattr(session, key, value)
    return session


def _service(
    session: AsyncMock, permissions: Any = None, failures: CacheInvalidationFailures | None = None
) -> svc.UserAdminService:
    return svc.UserAdminService(
        session,
        permissions or AsyncMock(),
        audit=AsyncMock(),
        repository=AsyncMock(),
        invalidation_failures=failures or CacheInvalidationFailures(),
    )


@pytest.mark.parametrize("slug", sorted(GLOBAL_PERMISSIONS))
def test_global_permission_tenant_override_rejected(slug: str) -> None:
    with pytest.raises(ValidationError) as info:
        svc.validate_override_scope(slug, uuid4())
    assert info.value.code == svc.GLOBAL_PERMISSION_TENANT_OVERRIDE
    svc.validate_override_scope(slug, None)


def test_tenant_override_of_regular_permission_allowed() -> None:
    svc.validate_override_scope(PRODUCTS_VIEW, uuid4())


@pytest.mark.parametrize("expires_at", [NOW, NOW - timedelta(seconds=1)])
def test_expires_at_must_be_future(expires_at: datetime) -> None:
    with pytest.raises(ValidationError) as info:
        svc.validate_expires_at(expires_at, NOW)
    assert info.value.code == svc.EXPIRES_AT_NOT_IN_FUTURE


def test_naive_expires_at_has_own_code() -> None:
    with pytest.raises(ValidationError) as info:
        svc.validate_expires_at(datetime(2030, 1, 1), NOW)  # noqa: DTZ001
    assert info.value.code == svc.INVALID_EXPIRES_AT


def test_expires_at_future_or_none_ok() -> None:
    svc.validate_expires_at(None, NOW)
    svc.validate_expires_at(NOW + timedelta(seconds=1), NOW)


def test_self_modification_forbidden() -> None:
    actor = _user()
    with pytest.raises(PermissionDeniedError) as info:
        svc.ensure_not_self(actor, actor)
    assert info.value.code == svc.SELF_MODIFICATION_FORBIDDEN
    svc.ensure_not_self(actor, _user())


def test_superuser_protected_from_non_superuser() -> None:
    with pytest.raises(PermissionDeniedError) as info:
        svc.ensure_superuser_protected(_user(), _user(is_superuser=True))
    assert info.value.code == svc.SUPERUSER_PROTECTED
    svc.ensure_superuser_protected(_user(is_superuser=True), _user(is_superuser=True))


def test_system_role_frozen() -> None:
    with pytest.raises(ValidationError) as info:
        svc.ensure_system_role_mutable(SimpleNamespace(is_system=True, slug="admin"), "x")  # type: ignore[arg-type]
    assert info.value.code == svc.SYSTEM_ROLE_PROTECTED
    svc.ensure_system_role_mutable(SimpleNamespace(is_system=False, slug="c"), "x")  # type: ignore[arg-type]


@pytest.mark.parametrize("slug", ["", "A", "-a", "a-", "a--b", "a_b", "x" * 65])
def test_bad_tenant_slug(slug: str) -> None:
    with pytest.raises(ValidationError) as info:
        svc.validate_tenant_slug(slug)
    assert info.value.code == svc.INVALID_TENANT_SLUG


@pytest.mark.parametrize("slug", ["", "Admin", "1x", "a-b"])
def test_bad_role_slug(slug: str) -> None:
    with pytest.raises(ValidationError) as info:
        svc.validate_role_slug(slug)
    assert info.value.code == svc.INVALID_ROLE_SLUG


@pytest.mark.parametrize("value", [0, -1, True])
def test_bad_telegram_id(value: int) -> None:
    with pytest.raises(ValidationError) as info:
        svc.validate_telegram_user_id(value)
    assert info.value.code == svc.INVALID_TELEGRAM_USER_ID


def test_names_and_usernames() -> None:
    assert svc.validate_name("  Shop ") == "Shop"
    with pytest.raises(ValidationError) as info:
        svc.validate_name("   ")
    assert info.value.code == svc.INVALID_NAME
    assert svc.normalize_username(" @john ") == "john"
    assert svc.normalize_username("@") is None
    assert svc.normalize_username(None) is None


@contextlib.asynccontextmanager
async def _noop_transaction(self: Any) -> AsyncIterator[None]:
    yield


def _tenant_service(
    monkeypatch: pytest.MonkeyPatch, order: list[str], on_language_change: Any = None
) -> tuple[svc.TenantAdminService, AsyncMock]:
    """TenantAdminService with the transaction/authorize/audit plumbing faked (task 13)."""
    repo = AsyncMock()
    settings = SimpleNamespace(
        id=uuid4(),
        default_language_code="ru",
        is_store_open=True,
        support_chat_id=None,
        news_chat_id=None,
        faq="",
    )
    repo.get_tenant_settings.return_value = settings
    repo.language_is_live.return_value = True
    service = svc.TenantAdminService(
        _session(),
        AsyncMock(),
        audit=AsyncMock(),
        repository=repo,
        on_language_change=on_language_change,
    )

    async def _auth(*a: Any, **k: Any) -> None:
        return None

    async def _live(*a: Any, **k: Any) -> None:
        return None

    async def _audit(*a: Any, **k: Any) -> None:
        order.append("audit")

    monkeypatch.setattr(svc._AdminService, "_transaction", _noop_transaction)
    monkeypatch.setattr(svc._AdminService, "_authorize", _auth)
    monkeypatch.setattr(svc._AdminService, "_live_tenant", _live)
    monkeypatch.setattr(svc._AdminService, "_audit", _audit)
    return service, repo


async def test_language_change_bumps_after_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    async def cb() -> None:
        order.append("callback")

    service, _ = _tenant_service(monkeypatch, order, cb)
    await service.update_settings(1, uuid4(), {"default_language_code": "en"})
    # audit runs inside the transaction (before commit); the bump only after it.
    assert order == ["audit", "callback"]


async def test_no_change_does_not_bump(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    async def cb() -> None:
        order.append("callback")

    service, _ = _tenant_service(monkeypatch, order, cb)
    with pytest.raises(svc._NoChange):
        await service.update_settings(1, uuid4(), {"default_language_code": "ru"})
    assert "callback" not in order


async def test_other_field_change_does_not_bump(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    async def cb() -> None:
        order.append("callback")

    service, _ = _tenant_service(monkeypatch, order, cb)
    await service.update_settings(1, uuid4(), {"is_store_open": False})
    assert "callback" not in order


async def test_language_change_bumps_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    async def cb() -> None:
        order.append("callback")

    service, _ = _tenant_service(monkeypatch, order, cb)
    await service.update_settings(
        1, uuid4(), {"default_language_code": "en", "is_store_open": False}
    )
    assert order.count("callback") == 1


def test_tenant_settings_validation() -> None:
    assert svc.validate_tenant_settings({"is_store_open": True, "support_chat_id": -100}) == {
        "is_store_open": True,
        "support_chat_id": -100,
    }
    bad_values: list[dict[str, Any]] = [
        {"faq": None},
        {"is_store_open": 1},
        {"news_chat_id": True},
        {"default_language_code": ""},
    ]
    for bad in bad_values:
        with pytest.raises(ValidationError) as info:
            svc.validate_tenant_settings(bad)
        assert info.value.code == svc.INVALID_SETTINGS


def test_tenant_settings_currency_validation() -> None:
    """BF1: only :data:`SHOP_CURRENCIES` members; anything else is ``invalid_currency``."""
    assert svc.TENANT_SETTINGS_FIELDS["currency"] == "currency"
    for code in SHOP_CURRENCIES:
        assert svc.validate_tenant_settings({"currency": code}) == {"currency": code}
    for bad in ("GBP", "usd", "", None, 1, True, ["RUB"]):
        with pytest.raises(ValidationError) as info:
            svc.validate_tenant_settings({"currency": bad})
        assert info.value.code == svc.INVALID_CURRENCY


async def test_currency_change_blocked_by_money_history(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    service, repo = _tenant_service(monkeypatch, order)
    settings = repo.get_tenant_settings.return_value
    settings.currency = "RUB"
    repo.tenant_has_money_history.return_value = True
    with pytest.raises(ValidationError) as info:
        await service.update_settings(1, uuid4(), {"currency": "USD"})
    assert info.value.code == svc.CURRENCY_LOCKED
    assert settings.currency == "RUB"
    assert order == []  # a refused change is not audited


async def test_currency_change_without_money_history_is_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo = _tenant_service(monkeypatch, [])
    settings = repo.get_tenant_settings.return_value
    settings.currency = "RUB"
    repo.tenant_has_money_history.return_value = False
    repo.tenant_has_unpriced_products.return_value = False
    records: list[dict[str, Any]] = []

    async def _audit(*args: Any, **kw: Any) -> None:
        # bound as a method: args == (self, actor, action)
        records.append({"actor": args[1], "action": args[2], **kw})

    monkeypatch.setattr(svc._AdminService, "_audit", _audit)
    await service.update_settings(7, uuid4(), {"currency": "USD", "is_store_open": False})
    assert settings.currency == "USD"
    repo.tenant_has_money_history.assert_awaited_once()
    assert records[0]["action"] == "iam.tenant.settings_update"
    assert records[0]["actor"] == 7
    assert records[0]["before"] == {"currency": "RUB", "is_store_open": True}
    assert records[0]["after"] == {"currency": "USD", "is_store_open": False}


async def test_same_currency_is_noop_without_money_history_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo = _tenant_service(monkeypatch, [])
    repo.get_tenant_settings.return_value.currency = "EUR"
    repo.tenant_has_money_history.return_value = True
    with pytest.raises(svc._NoChange):
        await service.update_settings(1, uuid4(), {"currency": "EUR"})
    repo.tenant_has_money_history.assert_not_awaited()


def test_money_history_tables_follow_the_model_names() -> None:
    """BF1 (1): the Core literals of the currency guard are the ``__tablename__`` of the money
    models (IAM does not import billing / orders - a renamed table is caught here)."""
    from app.modules.billing.models import BalanceTransaction, Payment
    from app.modules.iam.admin_repository import (
        _MONEY_HISTORY_TABLES,
        _MONEY_HISTORY_TENANT_IDS,
    )
    from app.modules.orders.models import Order

    assert _MONEY_HISTORY_TABLES == (
        Payment.__tablename__,
        BalanceTransaction.__tablename__,
        Order.__tablename__,
    )
    assert [c.table.name for c in _MONEY_HISTORY_TENANT_IDS] == list(_MONEY_HISTORY_TABLES)
    assert all(c.name == "tenant_id" for c in _MONEY_HISTORY_TENANT_IDS)


def test_products_table_literals_follow_the_model() -> None:
    """Fix-wave III, task 2: the Core literals of the unpriced-products guard are the
    ``products`` table and its NULLable price columns."""
    from app.modules.catalog.models import Product
    from app.modules.iam.admin_repository import _PRODUCTS_TABLE

    assert _PRODUCTS_TABLE.name == Product.__tablename__
    assert {c.name for c in _PRODUCTS_TABLE.c} == {
        "tenant_id",
        "is_deleted",
        "is_active",
        "price_rub",
        "price_usd",
        "price_eur",
    }
    assert all(
        Product.__table__.c[name].nullable for name in ("price_rub", "price_usd", "price_eur")
    )


def test_unpriced_products_guard_pins_the_statement_literals() -> None:
    """Fix-wave III (triage): only ACTIVE, not deleted products of the shop without a price in
    the new currency block the change - the three filters are pinned as compiled SQL."""
    from sqlalchemy.dialects import postgresql

    from app.modules.iam.admin_repository import tenant_has_unpriced_products_stmt

    stmt = cast(Any, tenant_has_unpriced_products_stmt(uuid4(), "USD"))
    sql = str(stmt.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "products.tenant_id = " in sql
    assert "products.is_deleted IS false" in sql
    assert "products.is_active IS true" in sql
    assert "products.price_usd IS NULL" in sql


def test_currency_unpriced_products_has_an_admin_text() -> None:
    """The refusal is shown to the administrator as a text (not the generic fallback)."""
    from app.modules.iam.presentation.tg_master.common import _error_messages
    from app.shared_kernel.presentation.tg_master.common import error_text

    text = error_text(svc.CURRENCY_UNPRICED_PRODUCTS)
    assert text == _error_messages()[svc.CURRENCY_UNPRICED_PRODUCTS]
    assert "Смена валюты отклонена" in text


def test_permission_slug_format() -> None:
    with pytest.raises(ValidationError) as info:
        svc.validate_permission_slugs(["products.view", "bad"])
    assert info.value.code == svc.PERMISSION_NOT_FOUND


def _integrity(sqlstate: str | None, constraint: str | None) -> IntegrityError:
    orig = SimpleNamespace(sqlstate=sqlstate, diag=SimpleNamespace(constraint_name=constraint))
    return IntegrityError("INSERT secret sql", {"p": "secret"}, orig)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("sqlstate", "constraint", "error_type", "code"),
    [
        ("23505", "uq_tenants_slug", EntityAlreadyExistsError, svc.TENANT_SLUG_TAKEN),
        ("23505", "uq_roles_slug", EntityAlreadyExistsError, svc.ROLE_SLUG_TAKEN),
        ("23505", "uq_users_telegram_user_id", EntityAlreadyExistsError, svc.USER_EXISTS),
        (
            "23505",
            "uq_user_roles_user_id_role_id",
            EntityAlreadyExistsError,
            svc.ROLE_ALREADY_ASSIGNED,
        ),
        (
            "23505",
            "uq_tenant_moderators_user_id_tenant_id",
            EntityAlreadyExistsError,
            svc.MODERATOR_ALREADY_ASSIGNED,
        ),
        ("23505", "uq_unknown", EntityAlreadyExistsError, svc.CONFLICT),
        ("23503", "fk_user_roles_role_id_roles", EntityNotFoundError, svc.ROLE_NOT_FOUND),
        ("23503", "fk_user_roles_user_id_users", EntityNotFoundError, svc.USER_NOT_FOUND),
        ("23503", "fk_x_tenant_id_tenants", EntityNotFoundError, svc.TENANT_NOT_FOUND),
        ("23503", "fk_weird", EntityAlreadyExistsError, svc.CONFLICT),
        ("23514", "ck_roles_system_is_live", EntityAlreadyExistsError, svc.CONFLICT),
        (None, None, EntityAlreadyExistsError, svc.CONFLICT),
    ],
)
def test_map_integrity_error(
    sqlstate: str | None, constraint: str | None, error_type: type, code: str
) -> None:
    error = svc.map_integrity_error(_integrity(sqlstate, constraint))
    assert type(error) is error_type and error.code == code
    assert "secret" not in str(error) and "uq_" not in str(error)


def test_override_upsert_targets_slot_constraint() -> None:
    stmt = build_override_upsert(
        user_id=uuid4(),
        permission_id=uuid4(),
        tenant_id=None,
        is_granted=False,
        expires_at=None,
        reason=None,
        granted_by_id=None,
    )
    sql = str(stmt.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert f"ON CONFLICT ON CONSTRAINT {OVERRIDE_SLOT_CONSTRAINT} DO UPDATE" in sql
    for column in ("is_granted", "expires_at", "reason", "granted_by_id", "updated_at"):
        assert f"{column} = " in sql
    assert "RETURNING" in sql and "(xmax = 0) AS inserted" in sql


async def test_foreign_pending_changes_rejected() -> None:
    session = _session(dirty={object()})
    service = _service(session)
    with pytest.raises(ValidationError) as info:
        async with service._transaction():
            pass
    assert info.value.code == svc.SESSION_NOT_CLEAN
    session.commit.assert_not_awaited()


async def test_invalidation_after_commit_without_retry_reports_failure() -> None:
    calls: list[str] = []
    session = _session()
    session.commit.side_effect = lambda: calls.append("commit")
    permissions = AsyncMock()

    async def invalidate(tg: int) -> InvalidationResult:
        calls.append(f"invalidate:{tg}")
        return InvalidationResult(ok=False)

    permissions.invalidate.side_effect = invalidate
    failures = CacheInvalidationFailures()
    service = _service(session, permissions, failures)
    async with service._transaction():
        calls.append("work")
    assert await service._invalidate([7]) is False
    assert calls == ["work", "commit", "invalidate:7"]
    assert service.cache_invalidated is False
    assert failures.by_scope == {"user": 1}

    permissions.invalidate_all.return_value = InvalidationResult(ok=True)
    async with service._transaction():
        pass
    assert service.cache_invalidated is True  # reset per call
    assert await service._invalidate(everything=True) is True


async def test_no_change_commits_read_and_skips_invalidation() -> None:
    session = _session()
    permissions = AsyncMock()
    service = _service(session, permissions)
    async with service._transaction():
        raise svc._NoChange
    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()
    assert await service._invalidate([7]) is True
    permissions.invalidate.assert_not_awaited()


async def test_error_rolls_back_without_commit() -> None:
    session = _session()
    service = _service(session)
    with pytest.raises(ValidationError):
        async with service._transaction():
            raise ValidationError("x")
    session.rollback.assert_awaited_once()
    session.commit.assert_not_awaited()


async def test_integrity_error_mapped_in_transaction() -> None:
    session = _session()
    service = _service(session)
    with pytest.raises(EntityAlreadyExistsError) as info:
        async with service._transaction():
            raise _integrity("23505", "uq_roles_slug")
    assert info.value.code == svc.ROLE_SLUG_TAKEN
    session.rollback.assert_awaited_once()


async def test_update_username_unchanged_is_plain_read() -> None:
    session = _session()
    repo = AsyncMock()
    repo.get_user_by_telegram_id.return_value = SimpleNamespace(telegram_user_name="john")
    service = svc.UserAdminService(session, AsyncMock(), audit=AsyncMock(), repository=repo)
    user = await service.update_username(5, "@john")
    assert user is not None and user.telegram_user_name == "john"
    repo.get_user_by_telegram_id.assert_awaited_once_with(5)
    session.commit.assert_not_awaited()


def test_invalidation_failures_metric_exported() -> None:
    text = render_metrics(build_metrics().registry).decode()
    assert "# TYPE iam_cache_invalidation_failures_total counter" in text
    for scope in ("all", "user"):
        assert f'iam_cache_invalidation_failures_total{{scope="{scope}"}}' in text
