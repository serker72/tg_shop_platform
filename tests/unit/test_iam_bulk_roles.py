"""Unit tests of the milestone IV RBAC delta (TZ §46.7): bulk roles and source display.

Covers ``R-IV.1`` (bulk role assign/revoke contract) and the registry of the milestone IV
requirements ``R-IV.1``–``R-IV.9`` (``R-IV.2``–``R-IV.9`` are deferred and carry no test
marker — see ``tests/unit/test_traceability.py``).
"""

from __future__ import annotations

import dataclasses
import inspect
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.modules.iam import admin_service as svc
from app.modules.iam.effective_permissions import EffectivePermission, OverrideRef, RoleRef
from app.modules.iam.permissions import PRODUCTS_VIEW, ROLE_MODERATOR
from app.modules.iam.presentation.tg_master.effective import _Describer
from app.modules.iam.snapshot import DecisionSource
from tests.traceability import REQUIREMENTS

#: Primary task of every deferred milestone IV requirement (``scope_note`` must name it).
MILESTONE_IV_TASKS: dict[str, str] = {
    "R-IV.3": "task-03",
    "R-IV.4": "task-04",
    "R-IV.5": "task-05",
    "R-IV.6": "task-06",
    "R-IV.7": "task-08",
    "R-IV.8": "task-09",
    "R-IV.9": "task-12",
}


# --- traceability registry (milestone IV) ------------------------------------------------


def test_milestone_iv_registry_complete() -> None:
    expected = {f"R-IV.{n}" for n in range(1, 10)}
    missing = expected - REQUIREMENTS.keys()
    assert not missing, f"milestone IV codes missing in tests/traceability.py: {sorted(missing)}"
    for code in sorted(expected):
        req = REQUIREMENTS[code]
        assert re.fullmatch(r"R-IV\.[1-9]", code), code
        assert req.title and req.title == req.title.strip(), code
        assert req.customer_text and req.customer_text == req.customer_text.strip(), code
        assert "\n" not in req.customer_text, code
        assert any("А" <= char <= "я" for char in req.customer_text), code


def test_milestone_iv_statuses_and_scope_notes() -> None:
    active = REQUIREMENTS["R-IV.1"]
    assert active.status == "auto"
    assert "milestone-4/task-01" in active.scope_note
    assert "tests/unit/test_iam_bulk_roles.py" in active.scope_note
    assert "tests/integration/test_iam_bulk_roles.py" in active.scope_note
    r_iv_2 = REQUIREMENTS["R-IV.2"]
    assert r_iv_2.status == "auto"
    assert "milestone-4/task-02" in r_iv_2.scope_note
    for code, task in MILESTONE_IV_TASKS.items():
        req = REQUIREMENTS[code]
        assert req.status == "deferred", code
        assert req.scope_note, f"{code}: deferred requirement needs a scope_note"
        assert task in req.scope_note, (code, task)
        assert "milestone-4/" in req.scope_note, code
        assert "ТЗ §" in req.scope_note, code


# --- BulkRoleResult / AccessAdminService contract -----------------------------------------


@pytest.mark.req("R-IV.1")
def test_bulk_role_result_is_frozen_slotted_with_tuples() -> None:
    role_id = uuid4()
    result = svc.BulkRoleResult(role_id=role_id, applied=(101, 202), skipped=(303,))
    assert result.role_id == role_id
    assert result.applied == (101, 202)
    assert result.skipped == (303,)
    assert isinstance(result.applied, tuple) and isinstance(result.skipped, tuple)
    assert not hasattr(result, "__dict__")
    assert [field.name for field in dataclasses.fields(result)] == [
        "role_id",
        "applied",
        "skipped",
    ]
    field_name = "applied"
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(result, field_name, (1,))


@pytest.mark.req("R-IV.1")
def test_access_admin_service_exposes_bulk_role_methods() -> None:
    expected = ["self", "actor_telegram_id", "telegram_user_ids", "role_id"]
    for name in ("assign_role_bulk", "revoke_role_bulk"):
        method = getattr(svc.AccessAdminService, name)
        assert list(inspect.signature(method).parameters) == expected, name
    # Approved decision 1: the bulk operations live on AccessAdminService only.
    assert not hasattr(svc.RoleAdminService, "assign_role_bulk")
    assert not hasattr(svc.RoleAdminService, "revoke_role_bulk")


# --- permission source display (effective.py) ---------------------------------------------


class _Queries:
    """Stub of :class:`IamAdminQueries` for the granter lookup."""

    def __init__(self, brief: tuple[int, str | None] | None) -> None:
        self._brief = brief

    async def user_brief(self, user_id: UUID) -> tuple[int, str | None] | None:
        return self._brief


def _describer(brief: tuple[int, str | None] | None = None) -> _Describer:
    manager: Any = SimpleNamespace()
    queries: Any = _Queries(brief)
    return _Describer(manager, queries)


def _entry(
    permission_slug: str,
    *,
    allowed: bool,
    source: DecisionSource,
    roles: tuple[RoleRef, ...] = (),
    override: OverrideRef | None = None,
) -> EffectivePermission:
    return EffectivePermission(
        permission_slug=permission_slug,
        tenant_id=None,
        allowed=allowed,
        source=source,
        roles=roles,
        override=override,
    )


@pytest.mark.req("R-IV.1")
async def test_permission_source_display_names_the_role() -> None:
    moderator = RoleRef(slug=ROLE_MODERATOR, name="Модератор магазина")
    item = _entry(PRODUCTS_VIEW, allowed=True, source=DecisionSource.ROLE, roles=(moderator,))
    assert await _describer().source(item) == "роль: Модератор магазина"
    rendered = await _describer().entry(item)
    assert rendered.startswith("✅ ")
    assert rendered.endswith("роль: Модератор магазина")


@pytest.mark.req("R-IV.1")
async def test_permission_source_display_override_allow_full_details() -> None:
    ref = OverrideRef(
        is_granted=True,
        tenant_id=None,
        expires_at=None,
        granted_by_user_id=uuid4(),
        reason="временная помощь",
    )
    item = _entry(
        PRODUCTS_VIEW,
        allowed=True,
        source=DecisionSource.OVERRIDE_ALLOW_GLOBAL,
        override=ref,
    )
    text = await _describer((501, "helper")).source(item)
    assert text == (
        "персонально: разрешено, все магазины, бессрочно, выдал: @helper (501), "
        "причина: временная помощь"
    )


@pytest.mark.req("R-IV.1")
async def test_permission_source_display_override_deny_with_expiry_and_no_granter() -> None:
    ref = OverrideRef(
        is_granted=False,
        tenant_id=None,
        expires_at=datetime(2030, 1, 2, 3, 4, tzinfo=UTC),
        granted_by_user_id=None,
        reason=None,
    )
    item = _entry(
        PRODUCTS_VIEW,
        allowed=False,
        source=DecisionSource.OVERRIDE_DENY_GLOBAL,
        override=ref,
    )
    text = await _describer().source(item)
    assert text == ("персонально: запрещено, все магазины, до 2030-01-02 03:04 UTC, выдал: —")
    rendered = await _describer().entry(item)
    assert rendered.startswith("⛔ ")
    assert "персонально: запрещено" in rendered
