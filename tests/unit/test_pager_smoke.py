"""Fix-wave E finding 3: one multi-page pager smoke per module with ScrollingGroup.

Checks the unified row ([В начало][Назад][N/M][Далее][В конец]), boundary hiding and
that clicking the N/M caption is a no-op (same page, same text, no mutations).
"""

from __future__ import annotations

from uuid import uuid4

from app.modules.bot_manager.models import PROXY_STATUS_ACTIVE, Bot
from app.modules.bot_manager.proxy_service import ProxySummary, ProxyVersion
from app.modules.iam.permissions import SEED_PERMISSIONS
from tests.unit._master_bot_env import ACTOR, SUPER, Env, _tenant, _user, make_role
from tests.unit.test_dialog_bots import _service as _bots_service
from tests.unit.test_dialog_proxies import _ADDRESS, _MOMENT
from tests.unit.test_dialog_proxies import _open as _proxies_open
from tests.unit.test_dialogs_rbac import (
    ROLES_ADMIN,
    STAFF,
    _effective,
    _overrides,
    _report,
    _row,
)

PAGER = {"В начало", "Назад", "Далее", "В конец"}


def _proxy(i: int) -> ProxySummary:
    return ProxySummary(
        id=uuid4(),
        label=f"P{i:02d}",
        masked_url=_ADDRESS,
        version=ProxyVersion(PROXY_STATUS_ACTIVE, _MOMENT),
        strike_count=0,
        bot_count=0,
        bot_limit=20,
        last_ban_at=None,
        purpose="store_bot",
        max_bindings=20,
        reserved=False,
    )


async def test_proxies_pool_pager_smoke() -> None:
    env, service = await _proxies_open(*[_proxy(i) for i in range(13)])  # height=6 -> 3 pages
    buttons = env.buttons()
    assert {"1/3", "Далее", "В конец"} <= set(buttons)
    assert not ({"В начало", "Назад"} & set(buttons))
    await env.press("Далее")
    assert {"В начало", "Назад", "2/3", "Далее", "В конец"} <= set(env.buttons())
    await env.press("В конец")
    buttons = env.buttons()
    assert "3/3" in buttons and not ({"Далее", "В конец"} & set(buttons))
    text = env.text()
    await env.press("3/3")  # N/M caption: no-op
    assert env.text() == text and env.buttons() == buttons
    service.ban.assert_not_awaited()
    await env.press("В начало")
    assert "1/3" in env.buttons()


async def test_roles_list_pager_smoke() -> None:
    env = Env(ROLES_ADMIN, roles=[make_role(f"R{i:02d}", f"r{i}") for i in range(13)])
    await env.start()
    await env.press("Роли")
    assert {"1/2", "Далее", "В конец"} <= set(env.buttons())
    assert not ({"В начало", "Назад"} & set(env.buttons()))
    await env.press("В конец")
    assert "2/2" in env.buttons() and "R12 (r12)" in env.buttons()
    assert not ({"Далее", "В конец"} & set(env.buttons()))
    text, buttons = env.text(), env.buttons()
    await env.press("2/2")
    assert env.text() == text and env.buttons() == buttons
    await env.press("В начало")
    assert "1/2" in env.buttons() and "R00 (r0)" in env.buttons()


async def test_overrides_list_pager_smoke() -> None:
    staff = _user(STAFF)
    env = Env(SUPER, users=[staff])
    env.overrides[staff.id] = [
        _row(slug, granted=True) for slug, _name in list(SEED_PERMISSIONS)[:13]
    ]
    await _overrides(env)
    assert {"1/2", "Далее", "В конец"} <= set(env.buttons())
    await env.press("В конец")
    assert "2/2" in env.buttons() and not ({"Далее", "В конец"} & set(env.buttons()))
    text, buttons = env.text(), env.buttons()
    await env.press("2/2")
    assert env.text() == text and env.buttons() == buttons
    assert env.access.calls == []
    await env.press("Назад")
    assert "1/2" in env.buttons()


async def test_tenants_list_pager_smoke() -> None:
    env = Env(SUPER, [_tenant(f"S{i:02d}", f"s{i}") for i in range(13)])
    await env.start()
    await env.press("Магазины")
    assert {"1/2", "Далее", "В конец"} <= set(env.buttons())
    await env.press("Далее")
    assert {"В начало", "Назад", "2/2"} <= set(env.buttons())
    assert not ({"Далее", "В конец"} & set(env.buttons()))
    text, buttons = env.text(), env.buttons()
    await env.press("2/2")
    assert env.text() == text and env.buttons() == buttons
    await env.press("В начало")
    assert "1/2" in env.buttons()


async def test_staff_list_pager_smoke() -> None:
    me = _user(ACTOR)
    me.timezone = "UTC"
    env = Env(SUPER, users=[me, *[_user(1000 + i) for i in range(13)]])
    await env.start()
    await env.press("Сотрудники")
    assert {"1/2", "Далее", "В конец"} <= set(env.buttons())
    await env.press("В конец")
    assert "2/2" in env.buttons() and not ({"Далее", "В конец"} & set(env.buttons()))
    text, buttons = env.text(), env.buttons()
    await env.press("2/2")
    assert env.text() == text and env.buttons() == buttons
    await env.press("В начало")
    assert "1/2" in env.buttons()


async def test_effective_shops_pager_smoke() -> None:
    shops = [_tenant(f"S{i:02d}", f"s{i}") for i in range(13)]
    env = Env(SUPER, shops, users=[_user(STAFF)])
    env.reports[STAFF] = _report(tenants=tuple(s.id for s in shops))
    await _effective(env)
    await env.press("Права в магазине")
    assert {"1/2", "Далее", "В конец"} <= set(env.buttons())
    await env.press("Далее")
    assert {"В начало", "Назад", "2/2"} <= set(env.buttons())
    assert not ({"Далее", "В конец"} & set(env.buttons()))
    text, buttons = env.text(), env.buttons()
    await env.press("2/2")
    assert env.text() == text and env.buttons() == buttons
    await env.press("В начало")
    assert "1/2" in env.buttons()


async def test_bots_single_page_has_no_pager() -> None:
    """Fix-wave E finding 4: a single page hides the pager entirely."""
    items = [
        Bot(
            id=uuid4(),
            status="stopped",
            is_active=False,
            name=f"B{i}",
            username=f"b{i}",
            telegram_bot_id=i,
        )
        for i in range(3)
    ]
    env = Env(SUPER, [_tenant("My shop", "my-shop")], bot_control_service=_bots_service(items))
    await env.start()
    await env.press("Магазины")
    await env.press("My shop (my-shop)")
    await env.press("🤖 Боты")
    assert any("B0" in b for b in env.buttons())
    assert not ((PAGER | {"1/1"}) & set(env.buttons()))
