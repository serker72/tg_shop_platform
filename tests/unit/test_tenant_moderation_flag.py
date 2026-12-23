"""Unit tests of TenantAdminService.set_requires_moderation (task-06 review X5)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.modules.iam.admin_service import TenantAdminService
from app.shared_kernel.domain.exceptions import ValidationError

pytestmark = pytest.mark.req("R-III.1")

ACTOR = 880


def make_service(*, current: bool = False) -> tuple[TenantAdminService, SimpleNamespace]:
    service = TenantAdminService.__new__(TenantAdminService)
    # The real tenant row always has a name (fix-wave III, task 4: ``shop_name`` of the log).
    tenant = SimpleNamespace(id=uuid4(), name="Shop", requires_moderation=current)
    service._session = AsyncMock()
    service._authorize = AsyncMock()  # type: ignore[method-assign]
    service._live_tenant = AsyncMock(return_value=tenant)  # type: ignore[method-assign]
    service._audit = AsyncMock()  # type: ignore[method-assign]
    service._ensure_clean_session = lambda: None  # type: ignore[method-assign]
    return service, tenant


async def test_enable_writes_flag_and_audits() -> None:
    service, tenant = make_service(current=False)
    result = await service.set_requires_moderation(ACTOR, tenant.id, True)
    assert result.requires_moderation is True
    cast(Any, service._live_tenant).assert_awaited_once_with(tenant.id, for_update=True)
    audit = cast(Any, service._audit).await_args
    assert audit.args[1] == "settings_change"
    assert audit.kwargs["after"] == {"requires_moderation": True}


async def test_disable_writes_flag() -> None:
    service, tenant = make_service(current=True)
    result = await service.set_requires_moderation(ACTOR, tenant.id, False)
    assert result.requires_moderation is False


async def test_non_bool_rejected() -> None:
    service, tenant = make_service()
    with pytest.raises(ValidationError):
        await service.set_requires_moderation(ACTOR, tenant.id, "yes")  # type: ignore[arg-type]
    cast(Any, service._audit).assert_not_awaited()
