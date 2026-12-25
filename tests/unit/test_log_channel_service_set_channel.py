"""F26 (TP-1): ``set_channel`` - ``UNSET`` (not given) keeps the topic of the same chat, an
explicit ``None`` resets it (audited), a new chat drops it; ``_NoChange`` when nothing changes."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.modules.iam.log_channel_service import UNSET, TenantLogChannelService, _NoChange
from app.modules.iam.models import TenantLogChannel
from app.modules.iam.permissions import SHOP_LOG_CHANNELS, TENANTS_MANAGE
from app.shared_kernel.domain.exceptions import PermissionDeniedError

CHAT, OTHER_CHAT, ACTOR = -1001234567890, -1009876543210, 501
TENANT = uuid4()


class _Repo:
    def __init__(self, channel: TenantLogChannel | None) -> None:
        self.channel = channel
        self.updates = 0

    async def get(self, tenant_id: Any, stream: str, for_update: bool = False) -> Any:
        return self.channel

    async def add(self, channel: TenantLogChannel) -> None:
        self.channel = channel

    async def update(self, channel: TenantLogChannel) -> None:
        self.updates += 1


class _Audit:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.records.append(kwargs)


def _existing(thread: int | None = 5) -> TenantLogChannel:
    return TenantLogChannel(
        tenant_id=TENANT, stream="clients", chat_id=CHAT, message_thread_id=thread, is_enabled=True
    )


def _service(
    monkeypatch: pytest.MonkeyPatch, channel: TenantLogChannel | None
) -> tuple[Any, _Repo, _Audit]:
    repo, audit = _Repo(channel), _Audit()
    service = TenantLogChannelService(
        cast("Any", None), cast("Any", None), audit=cast("Any", None), repository=cast("Any", repo)
    )

    @asynccontextmanager
    async def transaction() -> Any:  # the real one: commit; ``_NoChange`` -> commit the read only
        try:
            yield
        except _NoChange:
            pass

    monkeypatch.setattr(service, "_transaction", transaction)
    monkeypatch.setattr(service, "_authorize", AsyncMock())
    monkeypatch.setattr(service, "_live_tenant", AsyncMock())
    monkeypatch.setattr(service, "_audit", audit)
    return service, repo, audit


async def test_unset_keeps_the_topic_of_the_same_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    service, repo, audit = _service(monkeypatch, _existing(5))
    channel = await service.set_channel(ACTOR, TENANT, "clients", CHAT)  # UNSET by default
    assert channel.message_thread_id == 5 and channel.is_enabled is True
    assert repo.updates == 1 and audit.records == []  # nothing changed: no audit record


async def test_explicit_none_resets_the_topic_and_is_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo, audit = _service(monkeypatch, _existing(5))
    channel = await service.set_channel(ACTOR, TENANT, "clients", CHAT, None)
    assert channel.message_thread_id is None
    assert repo.updates == 1 and len(audit.records) == 1
    assert audit.records[0]["before"]["message_thread_id"] == 5
    assert audit.records[0]["after"]["message_thread_id"] is None


async def test_new_chat_drops_the_topic_even_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _repo, audit = _service(monkeypatch, _existing(5))
    channel = await service.set_channel(ACTOR, TENANT, "clients", OTHER_CHAT)
    assert channel.chat_id == OTHER_CHAT and channel.message_thread_id is None
    assert len(audit.records) == 1


async def test_explicit_topic_replaces_the_old_one(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _repo, audit = _service(monkeypatch, _existing(5))
    channel = await service.set_channel(ACTOR, TENANT, "clients", CHAT, 9)
    assert channel.message_thread_id == 9 and len(audit.records) == 1


async def test_new_channel_is_created_without_a_topic_for_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo, audit = _service(monkeypatch, None)
    channel = await service.set_channel(ACTOR, TENANT, "clients", CHAT)
    assert channel.is_enabled is True and channel.message_thread_id is None
    assert repo.channel is channel and len(audit.records) == 1


def test_unset_is_exported_and_distinct_from_none() -> None:
    from app.modules.iam import log_channel_service as module

    assert module.UNSET is UNSET and UNSET is not None and "UNSET" in module.__all__


# --- task-01a review F1: ``shop.log_channels`` per tenant OR ``tenants.manage`` ----------------


class _PerShopPermissions:
    """``require``: the granular right for ONE tenant, the global one when ``manage``."""

    def __init__(self, *, tenant_id: Any, granular: bool = True, manage: bool = False) -> None:
        self.tenant_id, self.granular, self.manage = tenant_id, granular, manage
        self.calls: list[tuple[str, Any]] = []

    async def require(self, actor: int, slug: str, tenant_id: Any = None) -> None:
        self.calls.append((slug, tenant_id))
        if slug == SHOP_LOG_CHANNELS and self.granular and tenant_id == self.tenant_id:
            return
        if slug == TENANTS_MANAGE and self.manage:
            return
        raise PermissionDeniedError("Denied", code="permission_denied")


def _auth_service(monkeypatch: pytest.MonkeyPatch, permissions: Any) -> TenantLogChannelService:
    service = TenantLogChannelService(cast("Any", None), permissions)
    actor = SimpleNamespace(is_active=True)
    monkeypatch.setattr(
        service, "_iam", SimpleNamespace(get_user_by_telegram_id=AsyncMock(return_value=actor))
    )
    return service


async def test_authorize_accepts_the_granular_right_of_the_tenant_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own, foreign = uuid4(), uuid4()
    permissions = _PerShopPermissions(tenant_id=own)
    service = _auth_service(monkeypatch, permissions)
    await service._authorize(1, own)
    assert permissions.calls == [(SHOP_LOG_CHANNELS, own)]
    with pytest.raises(PermissionDeniedError):
        await service._authorize(1, foreign)
    assert permissions.calls[1:] == [(SHOP_LOG_CHANNELS, foreign), (TENANTS_MANAGE, None)]


async def test_authorize_falls_back_to_tenants_manage(monkeypatch: pytest.MonkeyPatch) -> None:
    permissions = _PerShopPermissions(tenant_id=uuid4(), granular=False, manage=True)
    service = _auth_service(monkeypatch, permissions)
    await service._authorize(1, uuid4())
    assert [slug for slug, _ in permissions.calls] == [SHOP_LOG_CHANNELS, TENANTS_MANAGE]
