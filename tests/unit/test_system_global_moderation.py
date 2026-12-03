"""Unit tests of the superuser-only global moderation toggle (task-06).

The guard is server-side: a settings.manage holder who is not a superuser is refused
before any change; a superuser passes. ``_change``/``_publish`` are stubbed so the test
isolates the authorization decision.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from app.modules.system.service import SystemSettingsService
from app.shared_kernel.domain.exceptions import PermissionDeniedError, ValidationError

pytestmark = pytest.mark.req("R-III.1")

ACTOR = 990


class FakePerm:
    def __init__(self, *, superuser: bool) -> None:
        self.superuser = superuser

    async def require(self, actor: int, slug: str, tenant_id: Any = None) -> None:
        return None

    async def get_snapshot(self, actor: int) -> SimpleNamespace:
        return SimpleNamespace(is_superuser=self.superuser)


def make_service(*, superuser: bool) -> SystemSettingsService:
    service = SystemSettingsService(
        cast(Any, AsyncMock()), cast(Any, FakePerm(superuser=superuser))
    )
    cast(Any, service)._change = AsyncMock(
        return_value=SimpleNamespace(global_requires_moderation=True)
    )
    cast(Any, service)._publish = AsyncMock()
    return service


async def test_non_superuser_refused_server_side() -> None:
    service = make_service(superuser=False)
    with pytest.raises(PermissionDeniedError):
        await service.set_global_requires_moderation(ACTOR, True)
    cast(Any, service)._change.assert_not_awaited()


async def test_superuser_allowed() -> None:
    service = make_service(superuser=True)
    await service.set_global_requires_moderation(ACTOR, True)
    cast(Any, service)._change.assert_awaited_once()
    values = cast(Any, service)._change.await_args.args[2]
    assert values == {"global_requires_moderation": True}


async def test_invalid_flag_rejected() -> None:
    service = make_service(superuser=True)
    with pytest.raises(ValidationError):
        await service.set_global_requires_moderation(ACTOR, "yes")  # type: ignore[arg-type]
