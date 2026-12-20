"""Bulk role assignment/revocation (milestone IV task-01, TZ §46.7) on real PG + Redis."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.iam import admin_service as svc
from app.modules.iam.cache import PermissionCache
from app.modules.iam.models import (
    Permission,
    Role,
    TenantModerator,
    UserPermissionOverride,
    UserRole,
)
from app.modules.iam.permissions import (
    ORDERS_VIEW,
    PRODUCTS_EDIT,
    PRODUCTS_VIEW,
    ROLE_ADMIN,
    ROLE_MODERATOR,
    ROLE_SENIOR_MODERATOR,
    ROLES_MANAGE,
    TENANTS_VIEW_ALL,
    USERS_MANAGE,
)
from app.modules.iam.service import PERMISSION_DENIED, PermissionService
from app.modules.iam.snapshot import DecisionSource
from app.modules.logging.models import AuditLog
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from tests.integration.test_iam_admin_service import (
    Ref,
    assert_consistent,
    audit_count,
    make_user,
    perms,  # noqa: F401, F811 - fixture
    services,  # noqa: F401, F811 - fixture
    tg_id,
)

pytestmark = [pytest.mark.integration, pytest.mark.req("R-IV.1")]


async def perm_gen(redis_client: Any, telegram_user_id: int) -> int:
    """``user:{tg}:perm_gen``: the per-user cache generation bumped by an invalidation."""
    raw = await redis_client.get(PermissionCache.user_generation_key(telegram_user_id))
    return 0 if raw is None else int(raw)


async def custom_role(services: dict[str, Any], admin: Ref, *slugs: str) -> uuid.UUID:  # noqa: F811
    role = await services["role"].create(
        admin.telegram_user_id, name="Custom", slug=f"r_{uuid.uuid4().hex[:8]}"
    )
    role_uuid: uuid.UUID = role.id
    await services["role"].set_permissions(admin.telegram_user_id, role_uuid, list(slugs))
    return role_uuid


async def make_shop(services: dict[str, Any], admin: Ref) -> uuid.UUID:  # noqa: F811
    row = await services["tenant"].create(
        admin.telegram_user_id, name="Shop", slug=f"blk-{uuid.uuid4().hex[:8]}"
    )
    tenant_uuid: uuid.UUID = row.id
    return tenant_uuid


async def role_assignments(session: AsyncSession, user_id: uuid.UUID) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(UserRole).where(UserRole.user_id == user_id)
        )
        or 0
    )


async def moderators(session: AsyncSession, user_id: uuid.UUID) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(TenantModerator)
            .where(TenantModerator.user_id == user_id)
        )
        or 0
    )


async def audit_rows(session: AsyncSession, action: str, actor: int) -> list[AuditLog]:
    rows = await session.scalars(
        select(AuditLog).where(AuditLog.action == action, AuditLog.actor_id == actor)
    )
    return list(rows.all())


async def test_assign_role_bulk_dedupes_users_invalidates_cache_and_audits(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    perms: PermissionService,  # noqa: F811
    redis_client: Any,
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    first = await make_user(session)
    second = await make_user(session)
    first_tg, second_tg = first.telegram_user_id, second.telegram_user_id
    gen_first = await perm_gen(redis_client, first_tg)
    gen_second = await perm_gen(redis_client, second_tg)
    assert not await perms.has_permission(first_tg, PRODUCTS_VIEW)  # warms the cache

    result = await services["access"].assign_role_bulk(
        admin.telegram_user_id, [first_tg, first_tg, second_tg], role
    )

    assert result.role_id == role
    assert result.applied == (first_tg, second_tg)  # dedup keeps the order
    assert result.skipped == ()
    assert await perms.has_permission(first_tg, PRODUCTS_VIEW)
    assert await perms.has_permission(second_tg, PRODUCTS_VIEW)
    await assert_consistent(perms, first_tg)
    assert services["access"].cache_invalidated is True
    assert await perm_gen(redis_client, first_tg) == gen_first + 1
    assert await perm_gen(redis_client, second_tg) == gen_second + 1

    rows = await audit_rows(session, "iam.user_role.assign_bulk", admin.telegram_user_id)
    assert len(rows) == 1
    audit = rows[0]
    assert audit.entity_type == "role"
    assert str(audit.entity_id) == str(role)
    payload = json.dumps(audit.payload or {}, ensure_ascii=False)
    assert "applied" in payload and "skipped" in payload
    assert str(first_tg) in payload and str(second_tg) in payload


async def test_assign_role_bulk_skips_already_assigned_and_invalidates_applied_only(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    perms: PermissionService,  # noqa: F811
    redis_client: Any,
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    assigned = await make_user(session)
    fresh = await make_user(session)
    await services["access"].assign_role(admin.telegram_user_id, assigned.telegram_user_id, role)
    gen_assigned = await perm_gen(redis_client, assigned.telegram_user_id)
    gen_fresh = await perm_gen(redis_client, fresh.telegram_user_id)

    result = await services["access"].assign_role_bulk(
        admin.telegram_user_id,
        [assigned.telegram_user_id, fresh.telegram_user_id],
        role,
    )

    assert result.applied == (fresh.telegram_user_id,)
    assert result.skipped == (assigned.telegram_user_id,)
    assert await perm_gen(redis_client, assigned.telegram_user_id) == gen_assigned
    assert await perm_gen(redis_client, fresh.telegram_user_id) == gen_fresh + 1
    assert await perms.has_permission(fresh.telegram_user_id, PRODUCTS_VIEW)
    assert await audit_count(session, "iam.user_role.assign_bulk", admin.telegram_user_id) == 1


async def test_assign_role_bulk_all_assigned_is_a_noop(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    redis_client: Any,
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    target = await make_user(session)
    await services["access"].assign_role(admin.telegram_user_id, target.telegram_user_id, role)
    generation = await perm_gen(redis_client, target.telegram_user_id)

    result = await services["access"].assign_role_bulk(
        admin.telegram_user_id, [target.telegram_user_id], role
    )

    assert result.role_id == role
    assert result.applied == ()
    assert result.skipped == (target.telegram_user_id,)
    assert await audit_count(session, "iam.user_role.assign_bulk", admin.telegram_user_id) == 0
    assert await perm_gen(redis_client, target.telegram_user_id) == generation


async def test_revoke_role_bulk_applies_skips_and_works_for_deleted_role(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    perms: PermissionService,  # noqa: F811
    redis_client: Any,
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    first = await make_user(session)
    second = await make_user(session)
    without = await make_user(session)
    for target in (first, second):
        await services["access"].assign_role(admin.telegram_user_id, target.telegram_user_id, role)
    await services["role"].deactivate(admin.telegram_user_id, role)
    await services["role"].soft_delete(admin.telegram_user_id, role)
    gen_first = await perm_gen(redis_client, first.telegram_user_id)
    gen_second = await perm_gen(redis_client, second.telegram_user_id)
    gen_without = await perm_gen(redis_client, without.telegram_user_id)

    result = await services["access"].revoke_role_bulk(
        admin.telegram_user_id,
        [
            first.telegram_user_id,
            without.telegram_user_id,
            second.telegram_user_id,
            without.telegram_user_id,
        ],
        role,
    )

    assert result.role_id == role
    assert result.applied == (first.telegram_user_id, second.telegram_user_id)
    assert result.skipped == (without.telegram_user_id,)
    assert await role_assignments(session, first.id) == 0
    assert await role_assignments(session, second.id) == 0
    assert not await perms.has_permission(first.telegram_user_id, PRODUCTS_VIEW)
    assert await perm_gen(redis_client, first.telegram_user_id) == gen_first + 1
    assert await perm_gen(redis_client, second.telegram_user_id) == gen_second + 1
    assert await perm_gen(redis_client, without.telegram_user_id) == gen_without

    rows = await audit_rows(session, "iam.user_role.revoke_bulk", admin.telegram_user_id)
    assert len(rows) == 1
    assert rows[0].entity_type == "role"
    assert str(rows[0].entity_id) == str(role)
    payload = json.dumps(rows[0].payload or {}, ensure_ascii=False)
    assert str(first.telegram_user_id) in payload
    assert str(second.telegram_user_id) in payload
    assert str(without.telegram_user_id) in payload


async def test_bulk_roles_reject_empty_user_list(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    access = services["access"]
    for name in ("assign_role_bulk", "revoke_role_bulk"):
        with pytest.raises(ValidationError) as info:
            await getattr(access, name)(admin.telegram_user_id, [], role)
        assert info.value.code == svc.EMPTY_TELEGRAM_USER_ID_LIST


async def test_bulk_roles_reject_more_users_than_the_batch_cap(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    perms: PermissionService,  # noqa: F811
    redis_client: Any,
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    too_many = [tg_id() for _ in range(svc.MAX_BULK_ROLE_USERS + 1)]
    access = services["access"]
    for name in ("assign_role_bulk", "revoke_role_bulk"):
        with pytest.raises(ValidationError) as info:
            await getattr(access, name)(admin.telegram_user_id, too_many, role)
        assert info.value.code == svc.BULK_ROLE_TOO_MANY_USERS
    assert await audit_count(session, "iam.user_role.assign_bulk", admin.telegram_user_id) == 0

    # The cap applies to the DEDUPLICATED batch: many repeats of one id are one target.
    target = await make_user(session)
    generation = await perm_gen(redis_client, target.telegram_user_id)
    result = await access.assign_role_bulk(
        admin.telegram_user_id, [target.telegram_user_id] * (svc.MAX_BULK_ROLE_USERS + 50), role
    )
    assert result.applied == (target.telegram_user_id,)
    assert await perm_gen(redis_client, target.telegram_user_id) == generation + 1
    assert await perms.has_permission(target.telegram_user_id, PRODUCTS_VIEW)


async def test_revoke_role_bulk_all_skipped_is_a_noop(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    redis_client: Any,
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    without = await make_user(session)
    generation = await perm_gen(redis_client, without.telegram_user_id)

    result = await services["access"].revoke_role_bulk(
        admin.telegram_user_id, [without.telegram_user_id], role
    )

    assert result.role_id == role
    assert result.applied == ()
    assert result.skipped == (without.telegram_user_id,)
    assert await audit_count(session, "iam.user_role.revoke_bulk", admin.telegram_user_id) == 0
    assert await perm_gen(redis_client, without.telegram_user_id) == generation


@pytest.mark.parametrize("kind", ["unknown", "deleted", "self", "superuser"])
async def test_revoke_role_bulk_invalid_target_rolls_back_entire_batch(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    perms: PermissionService,  # noqa: F811
    redis_client: Any,
    kind: str,
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    valid = await make_user(session)
    await services["access"].assign_role(admin.telegram_user_id, valid.telegram_user_id, role)
    if kind == "unknown":
        invalid_tg = tg_id()
    elif kind == "deleted":
        deleted = await make_user(session)
        await services["user"].soft_delete(admin.telegram_user_id, deleted.telegram_user_id)
        invalid_tg = deleted.telegram_user_id
    elif kind == "self":
        invalid_tg = admin.telegram_user_id
    else:
        root = await make_user(session, superuser=True)
        invalid_tg = root.telegram_user_id
    expected = EntityNotFoundError if kind in ("unknown", "deleted") else PermissionDeniedError
    generation = await perm_gen(redis_client, valid.telegram_user_id)

    with pytest.raises(expected):
        await services["access"].revoke_role_bulk(
            admin.telegram_user_id, [valid.telegram_user_id, invalid_tg], role
        )

    assert await role_assignments(session, valid.id) == 1
    assert await audit_count(session, "iam.user_role.revoke_bulk", admin.telegram_user_id) == 0
    assert await perm_gen(redis_client, valid.telegram_user_id) == generation
    assert await perms.has_permission(valid.telegram_user_id, PRODUCTS_VIEW)


@pytest.mark.parametrize(
    ("kind", "expected_error", "expected_code"),
    [
        ("unknown", EntityNotFoundError, svc.USER_NOT_FOUND),
        ("deleted", EntityNotFoundError, svc.USER_NOT_FOUND),
        ("self", PermissionDeniedError, svc.SELF_MODIFICATION_FORBIDDEN),
        ("superuser", PermissionDeniedError, svc.SUPERUSER_PROTECTED),
    ],
)
async def test_assign_role_bulk_invalid_target_rolls_back_entire_batch(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    perms: PermissionService,  # noqa: F811
    redis_client: Any,
    kind: str,
    expected_error: type[DomainError],
    expected_code: str,
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    valid = await make_user(session)
    if kind == "unknown":
        invalid_tg = tg_id()
    elif kind == "deleted":
        deleted = await make_user(session)
        await services["user"].soft_delete(admin.telegram_user_id, deleted.telegram_user_id)
        invalid_tg = deleted.telegram_user_id
    elif kind == "self":
        invalid_tg = admin.telegram_user_id
    else:
        root = await make_user(session, superuser=True)
        invalid_tg = root.telegram_user_id
    generation = await perm_gen(redis_client, valid.telegram_user_id)

    with pytest.raises(expected_error) as info:
        await services["access"].assign_role_bulk(
            admin.telegram_user_id, [valid.telegram_user_id, invalid_tg], role
        )

    assert info.value.code == expected_code
    assert await role_assignments(session, valid.id) == 0
    assert await audit_count(session, "iam.user_role.assign_bulk", admin.telegram_user_id) == 0
    assert await perm_gen(redis_client, valid.telegram_user_id) == generation
    assert not await perms.has_permission(valid.telegram_user_id, PRODUCTS_VIEW)


async def test_bulk_roles_require_roles_manage_not_users_manage(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    perms: PermissionService,  # noqa: F811
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    target = await make_user(session)
    await services["access"].assign_role(admin.telegram_user_id, target.telegram_user_id, role)
    senior = await make_user(session, role=ROLE_SENIOR_MODERATOR)  # no roles.manage
    users_manager = await make_user(session)
    await services["access"].upsert_override(
        admin.telegram_user_id, users_manager.telegram_user_id, USERS_MANAGE, is_granted=True
    )
    assert await perms.has_permission(users_manager.telegram_user_id, USERS_MANAGE)
    assert not await perms.has_permission(users_manager.telegram_user_id, ROLES_MANAGE)

    for actor in (senior, users_manager):
        for name in ("assign_role_bulk", "revoke_role_bulk"):
            with pytest.raises(PermissionDeniedError) as info:
                await getattr(services["access"], name)(
                    actor.telegram_user_id, [target.telegram_user_id], role
                )
            assert info.value.code == PERMISSION_DENIED
        assert await audit_count(session, "iam.user_role.assign_bulk", actor.telegram_user_id) == 0
        assert await audit_count(session, "iam.user_role.revoke_bulk", actor.telegram_user_id) == 0
    assert await role_assignments(session, target.id) == 1  # untouched


async def test_assign_role_bulk_blocks_privilege_escalation(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    perms: PermissionService,  # noqa: F811
    redis_client: Any,
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    limited = await make_user(session)  # roles.manage only, via override
    permission = (
        await session.scalars(select(Permission).where(Permission.slug == ROLES_MANAGE))
    ).one()
    session.add(
        UserPermissionOverride(
            user_id=limited.id,
            permission_id=permission.id,
            is_granted=True,
            granted_by_id=admin.id,
        )
    )
    await session.commit()
    role = await custom_role(services, admin, PRODUCTS_EDIT)
    target = await make_user(session)
    generation = await perm_gen(redis_client, target.telegram_user_id)
    assert await perms.has_permission(limited.telegram_user_id, ROLES_MANAGE)

    with pytest.raises(PermissionDeniedError) as info:
        await services["access"].assign_role_bulk(
            limited.telegram_user_id, [target.telegram_user_id], role
        )

    assert info.value.code == svc.PRIVILEGE_ESCALATION
    assert await role_assignments(session, target.id) == 0
    assert await audit_count(session, "iam.user_role.assign_bulk", limited.telegram_user_id) == 0
    assert await perm_gen(redis_client, target.telegram_user_id) == generation


async def test_assign_role_bulk_rejects_unknown_or_inactive_role(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    redis_client: Any,
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    target = await make_user(session)
    generation = await perm_gen(redis_client, target.telegram_user_id)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    await services["role"].deactivate(admin.telegram_user_id, role)

    for role_uuid in (uuid.uuid4(), role):
        with pytest.raises(EntityNotFoundError) as info:
            await services["access"].assign_role_bulk(
                admin.telegram_user_id, [target.telegram_user_id], role_uuid
            )
        assert info.value.code == svc.ROLE_NOT_FOUND

    assert await role_assignments(session, target.id) == 0
    assert await audit_count(session, "iam.user_role.assign_bulk", admin.telegram_user_id) == 0
    assert await perm_gen(redis_client, target.telegram_user_id) == generation


async def test_effective_report_shows_role_and_override_sources(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    perms: PermissionService,  # noqa: F811
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    role = await custom_role(services, admin, PRODUCTS_VIEW)
    role_slug = await session.scalar(select(Role.slug).where(Role.id == role))
    target = await make_user(session)
    tg = target.telegram_user_id
    await services["access"].assign_role_bulk(admin.telegram_user_id, [tg], role)
    await services["access"].upsert_override(
        admin.telegram_user_id, tg, ORDERS_VIEW, is_granted=True, reason="temporary help"
    )
    shop = await make_shop(services, admin)
    await services["access"].assign_moderator(admin.telegram_user_id, tg, shop)
    await services["access"].upsert_override(
        admin.telegram_user_id, tg, PRODUCTS_EDIT, is_granted=False, tenant_id=shop
    )

    report = await perms.effective_permissions(tg)

    role_entry = report.get(PRODUCTS_VIEW)
    assert role_entry is not None
    assert (role_entry.allowed, role_entry.source) == (True, DecisionSource.ROLE)
    assert [(r.slug, r.name) for r in role_entry.roles] == [(role_slug, "Custom")]
    assert role_entry.override is None

    override_entry = report.get(ORDERS_VIEW)
    assert override_entry is not None
    assert (override_entry.allowed, override_entry.source) == (
        True,
        DecisionSource.OVERRIDE_ALLOW_GLOBAL,
    )
    assert override_entry.override is not None
    assert override_entry.override.is_granted is True
    assert override_entry.override.reason == "temporary help"

    shop_entry = report.get(PRODUCTS_EDIT, shop)
    assert shop_entry is not None
    assert (shop_entry.allowed, shop_entry.source) == (
        False,
        DecisionSource.OVERRIDE_DENY_TENANT,
    )
    assert shop_entry.override is not None
    assert shop_entry.override.tenant_id == shop
    assert shop_entry.override.is_granted is False
    await assert_consistent(perms, tg)


async def test_assign_role_bulk_with_view_all_drops_shop_assignments(
    session: AsyncSession,
    services: dict[str, Any],  # noqa: F811
    perms: PermissionService,  # noqa: F811
) -> None:
    admin = await make_user(session, role=ROLE_ADMIN)
    shop = await make_shop(services, admin)
    role = await custom_role(services, admin, TENANTS_VIEW_ALL)
    first = await make_user(session, role=ROLE_MODERATOR)
    second = await make_user(session, role=ROLE_MODERATOR)
    for target in (first, second):
        await services["access"].assign_moderator(
            admin.telegram_user_id, target.telegram_user_id, shop
        )
    assert await moderators(session, first.id) == 1
    assert await moderators(session, second.id) == 1

    result = await services["access"].assign_role_bulk(
        admin.telegram_user_id, [first.telegram_user_id, second.telegram_user_id], role
    )

    assert result.applied == (first.telegram_user_id, second.telegram_user_id)
    assert await moderators(session, first.id) == 0
    assert await moderators(session, second.id) == 0
    rows = await session.scalars(
        select(AuditLog.payload).where(
            AuditLog.action == "iam.moderator.unassign",
            AuditLog.entity_id.in_([first.id, second.id]),
        )
    )
    reasons = {(row or {}).get("before", {}).get("reason") for row in rows.all()}
    assert reasons == {"global_access"}
    await assert_consistent(perms, first.telegram_user_id)
