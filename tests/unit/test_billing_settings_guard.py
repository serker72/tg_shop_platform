"""Unit tests of the BTCPay settings dialog guard (fix-wave D9).

A forged tenant_id outside the actor's scope must be rejected even when the
actor holds accounting.manage globally.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.modules.billing.presentation.tg_master import settings as billing_settings

pytestmark = pytest.mark.req("R-III.2")


class _Snapshot:
    def __init__(self, *, allowed: bool, scoped: bool, superuser: bool = False) -> None:
        self._allowed = allowed
        self._scoped = scoped
        self.is_superuser = superuser

    def decide(self, slug: str, tenant_id: Any = None) -> Any:
        return SimpleNamespace(allowed=self._allowed)

    def has_tenant_access(self, tenant_id: Any) -> bool:
        return self._scoped


def _manager(snapshot: Any, tenant_id: Any) -> Any:
    from app.entrypoints.master_bot.middlewares import SNAPSHOT_KEY

    return SimpleNamespace(
        middleware_data={SNAPSHOT_KEY: snapshot},
        start_data={"tenant_id": str(tenant_id)},
    )


def test_forged_tenant_id_is_rejected() -> None:
    tenant_id = uuid4()
    manager = _manager(_Snapshot(allowed=True, scoped=False), tenant_id)
    assert billing_settings._allowed(manager, tenant_id) is False


def test_scoped_moderator_is_allowed() -> None:
    tenant_id = uuid4()
    manager = _manager(_Snapshot(allowed=True, scoped=True), tenant_id)
    assert billing_settings._allowed(manager, tenant_id) is True


def test_superuser_is_allowed() -> None:
    tenant_id = uuid4()
    manager = _manager(_Snapshot(allowed=True, scoped=False, superuser=True), tenant_id)
    assert billing_settings._allowed(manager, tenant_id) is True


def test_missing_permission_is_rejected() -> None:
    tenant_id = uuid4()
    manager = _manager(_Snapshot(allowed=False, scoped=True), tenant_id)
    assert billing_settings._allowed(manager, tenant_id) is False


def test_missing_tenant_is_rejected() -> None:
    manager = _manager(_Snapshot(allowed=True, scoped=True), uuid4())
    assert billing_settings._allowed(manager, None) is False
