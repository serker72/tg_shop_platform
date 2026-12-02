"""Effective-limit summaries and add() validation of the split proxy pool (task 13a)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.config import ProxySettings
from app.modules.bot_manager.models import PROXY_PURPOSE_STORE_BOT, PROXY_PURPOSE_USERBOT, Proxy
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.modules.bot_manager.proxy_service import (
    INVALID_PROXY_CAPACITY,
    INVALID_PROXY_PURPOSE,
    ProxyPoolService,
)
from app.shared_kernel.domain.exceptions import DomainError

pytestmark = pytest.mark.req("R-II.18")

_MOMENT = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


class _Allow:
    async def require(self, telegram_user_id: int, slug: str, tenant_id: Any = None) -> None:
        assert slug == "proxies.manage"


def _service(max_bots: int = 20) -> ProxyPoolService:
    # No session/tracker: _summary and the pre-transaction validation are pure.
    return ProxyPoolService(
        cast(Any, None),
        ProxySettings(proxy_max_bots_per_ip=max_bots),
        cast(Any, None),
        permissions=_Allow(),
    )


def _proxy(**values: Any) -> Proxy:
    defaults: dict[str, Any] = {
        "id": uuid4(),
        "url": "socks5://proxy.invalid:1080",
        "url_hash": "hash",
        "status": "active",
        "strike_count": 0,
        "updated_at": _MOMENT,
        "purpose": PROXY_PURPOSE_STORE_BOT,
        "max_bindings": 20,
        "reserved_by": None,
    }
    defaults.update(values)
    return Proxy(**defaults)


@pytest.mark.parametrize(
    ("max_bots", "max_bindings", "expected"),
    [(20, 5, 5), (5, 20, 5), (20, 20, 20), (1, 1, 1)],
)
def test_store_effective_limit_is_least(max_bots: int, max_bindings: int, expected: int) -> None:
    summary = _service(max_bots)._summary(_proxy(max_bindings=max_bindings), 3)
    assert summary.bot_limit == expected
    assert summary.bot_count == 3  # real bot load, not clamped by the summary
    assert (summary.purpose, summary.max_bindings, summary.reserved) == (
        "store_bot",
        max_bindings,
        False,
    )


def test_userbot_occupancy_is_the_reservation_marker() -> None:
    service = _service()
    free = service._summary(_proxy(purpose=PROXY_PURPOSE_USERBOT, max_bindings=1), 7)
    assert (free.bot_count, free.bot_limit, free.reserved) == (0, 1, False)
    busy = service._summary(
        _proxy(purpose=PROXY_PURPOSE_USERBOT, max_bindings=1, reserved_by=uuid4()), 7
    )
    assert (busy.bot_count, busy.bot_limit, busy.reserved) == (1, 1, True)


async def test_add_rejects_unknown_purpose_before_touching_db() -> None:
    with pytest.raises(DomainError) as exc:
        await _service().add(
            "socks5://proxy.invalid:1080", None, 1, purpose="bogus", max_bindings=1
        )
    assert exc.value.code == INVALID_PROXY_PURPOSE


@pytest.mark.parametrize(
    ("purpose", "max_bindings"),
    [(PROXY_PURPOSE_USERBOT, 2), (PROXY_PURPOSE_USERBOT, 0), (PROXY_PURPOSE_STORE_BOT, 0)],
)
async def test_add_rejects_invalid_capacity_before_touching_db(
    purpose: str, max_bindings: int
) -> None:
    with pytest.raises(DomainError) as exc:
        await _service().add(
            "socks5://proxy.invalid:1080", None, 1, purpose=purpose, max_bindings=max_bindings
        )
    assert exc.value.code == INVALID_PROXY_CAPACITY


async def test_register_strike_never_punishes_userbot(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = _proxy(purpose=PROXY_PURPOSE_USERBOT, max_bindings=1, reserved_by=uuid4())

    async def fake_get(self: Any, proxy_id: Any, *, for_update: bool = False) -> Proxy:
        return proxy

    monkeypatch.setattr(ProxyRepository, "get", fake_get)

    class _Tracker:
        async def try_acquire_strike(self, proxy_id: Any, *, lease: Any = None) -> str:
            return "token"

    session = SimpleNamespace(
        new=set(), dirty=set(), deleted=set(), commit=AsyncMock(), rollback=AsyncMock()
    )
    service = ProxyPoolService(cast(Any, session), ProxySettings(), cast(Any, _Tracker()))
    result = await service.register_strike(proxy.id, "TelegramNetworkError")
    assert result.applied is False
    assert proxy.status == "active"
    assert proxy.strike_count == 0
    assert proxy.reserved_by is not None
    session.commit.assert_awaited_once()
