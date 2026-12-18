"""Unit tests of the mailing constructor / atomic launch (task 13b, R-II.19)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from structlog.testing import capture_logs

from app.modules.bot_manager.repository import BotRepository
from app.modules.iam.models import User
from app.modules.iam.permissions import MAILINGS_MANAGE
from app.modules.mailings import service as svc
from app.modules.mailings.models import (
    MAILING_STATUS_DRAFT,
    MAILING_STATUS_QUEUED,
    Mailing,
)
from app.modules.mailings.publisher import MailingPublisher
from app.modules.mailings.repository import MailingRepository
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)

pytestmark = pytest.mark.req("R-II.19")

ACTOR = 4242


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    tenant = SimpleNamespace(id=uuid4(), is_active=True, is_deleted=False)
    session = AsyncMock()
    result = Mock()
    result.one_or_none.return_value = tenant
    session.scalars.return_value = result
    repo = AsyncMock(spec=MailingRepository)
    bots = AsyncMock(spec=BotRepository)
    monkeypatch.setattr(svc, "MailingRepository", lambda _s: repo)
    monkeypatch.setattr(svc, "BotRepository", lambda _s: bots)
    permissions = AsyncMock()
    publisher = AsyncMock(spec=MailingPublisher)
    publisher.supports_transactional = True
    storage = AsyncMock()
    service = svc.MailingService(
        session, permissions=permissions, publisher=publisher, storage=storage
    )
    return SimpleNamespace(
        tenant=tenant,
        session=session,
        repo=repo,
        bots=bots,
        permissions=permissions,
        publisher=publisher,
        storage=storage,
        service=service,
    )


async def test_create_button_validates_link_url_and_checks_right(env: SimpleNamespace) -> None:
    with pytest.raises(ValidationError, match="http"):
        await env.service.create_button(
            ACTOR, env.tenant.id, label="Shop", button_type="link", target_value="ftp://x"
        )
    env.permissions.require.assert_awaited_with(ACTOR, MAILINGS_MANAGE, env.tenant.id)
    env.repo.add_button.assert_not_awaited()


async def test_create_button_stub_type_is_allowed(env: SimpleNamespace) -> None:
    """contest stays a IV stub; catalog types are validated against entities (task-10)."""
    env.repo.add_button.side_effect = lambda button: button
    button = await env.service.create_button(
        ACTOR, env.tenant.id, label="Конкурс", button_type="contest", target_value="42"
    )
    assert button.button_type == "contest" and button.target_value == "42"


async def test_create_mailing_requires_own_tenant_bot(env: SimpleNamespace) -> None:
    env.bots.get_for_tenant.return_value = None
    with pytest.raises(EntityNotFoundError):
        await env.service.create_mailing(ACTOR, env.tenant.id, text="Hi", bot_id=uuid4())
    env.bots.get_for_tenant.assert_awaited_once()
    assert env.bots.get_for_tenant.await_args.args[0] == env.tenant.id


async def test_create_mailing_photo_size_limit(env: SimpleNamespace) -> None:
    env.bots.get_for_tenant.return_value = SimpleNamespace(id=uuid4())
    env.repo.buttons_by_ids.return_value = []
    with pytest.raises(ValidationError) as exc:
        await env.service.create_mailing(
            ACTOR,
            env.tenant.id,
            text="Hi",
            bot_id=uuid4(),
            media_type="photo",
            media=b"x" * (svc.PHOTO_MAX_BYTES + 1),
            media_filename="a.jpg",
        )
    assert exc.value.code == "media_too_large"
    env.storage.save.assert_not_awaited()


async def test_create_mailing_saves_media_under_tenant_key(env: SimpleNamespace) -> None:
    env.bots.get_for_tenant.return_value = SimpleNamespace(id=uuid4())
    env.repo.buttons_by_ids.return_value = []

    def _add(mailing: Mailing) -> Mailing:
        if mailing.id is None:
            mailing.id = uuid4()
        return mailing

    env.repo.add.side_effect = _add
    mailing = await env.service.create_mailing(
        ACTOR,
        env.tenant.id,
        text="Hi",
        bot_id=uuid4(),
        media_type="photo",
        media=b"img",
        media_filename="a.jpg",
    )
    key = env.storage.save.await_args.args[0]
    assert key == f"mailings/{env.tenant.id}/{mailing.id}/a.jpg"
    assert mailing.media_ref == key
    env.session.commit.assert_awaited_once()


async def test_create_mailing_rejects_inactive_or_deleted_creator(env: SimpleNamespace) -> None:
    """F3: the creator resolver follows the iam convention (is_active AND NOT is_deleted);
    a filtered-out user is refused with user_not_found, nothing is persisted."""
    env.bots.get_for_tenant.return_value = SimpleNamespace(id=uuid4())
    env.repo.buttons_by_ids.return_value = []
    tenant_result = Mock()
    tenant_result.one_or_none.return_value = env.tenant
    creator_result = Mock()
    creator_result.one_or_none.return_value = None  # inactive/deleted filtered out in SQL
    env.session.scalars.side_effect = [tenant_result, creator_result]
    with pytest.raises(EntityNotFoundError) as exc:
        await env.service.create_mailing(ACTOR, env.tenant.id, text="Hi", bot_id=uuid4())
    assert exc.value.code == "user_not_found"
    stmt = env.session.scalars.await_args_list[1].args[0]
    expected = select(User.id).where(
        User.telegram_user_id == ACTOR,
        User.is_active.is_(True),
        User.is_deleted.is_(False),
    )
    assert stmt.compile().string == expected.compile().string
    env.repo.add.assert_not_awaited()
    env.session.commit.assert_not_awaited()


def _draft(tenant_id: object, snapshot: list[dict[str, object]]) -> Mailing:
    mailing = Mailing(tenant_id=tenant_id, bot_id=uuid4(), text="Hi", created_by=uuid4())
    mailing.id = uuid4()
    mailing.status = MAILING_STATUS_DRAFT
    mailing.buttons_snapshot = snapshot
    return mailing


async def test_launch_refreshes_snapshot_and_appends_outbox_atomically(
    env: SimpleNamespace,
) -> None:
    button_id = uuid4()
    gone_id = uuid4()
    mailing = _draft(
        env.tenant.id,
        [
            {
                "id": str(button_id),
                "label": "old",
                "button_type": "link",
                "target_value": "https://old",
            },
            {
                "id": str(gone_id),
                "label": "gone",
                "button_type": "link",
                "target_value": "https://gone",
            },
        ],
    )
    env.repo.get.return_value = mailing
    env.repo.buttons_by_ids.return_value = [
        SimpleNamespace(id=button_id, label="new", button_type="link", target_value="https://new")
    ]
    env.repo.freeze_recipients.return_value = 7

    with capture_logs() as logs:
        launched = await env.service.launch(ACTOR, mailing.id)

    assert launched.status == MAILING_STATUS_QUEUED
    assert launched.total_recipients == 7
    # F19 R28: the deleted template stays as a tombstone (reported, never delivered).
    assert launched.buttons_snapshot == [
        {
            "id": str(button_id),
            "label": "new",
            "button_type": "link",
            "target_value": "https://new",
        },
        {
            "id": str(gone_id),
            "label": "gone",
            "button_type": "link",
            "target_value": "https://gone",
            "dropped": True,
        },
    ]
    dropped = [entry for entry in logs if entry["event"] == "mailing_buttons_dropped"]
    assert len(dropped) == 1
    assert dropped[0]["count"] == 1
    assert dropped[0]["button_ids"] == [str(gone_id)]
    env.publisher.publish_transactional.assert_awaited_once_with(mailing.id, env.session)
    env.session.commit.assert_awaited_once()


async def test_relaunch_is_idempotent(env: SimpleNamespace) -> None:
    mailing = _draft(env.tenant.id, [])
    mailing.status = MAILING_STATUS_QUEUED
    env.repo.get.return_value = mailing
    again = await env.service.launch(ACTOR, mailing.id)
    assert again is mailing
    env.publisher.publish_transactional.assert_not_awaited()
    env.session.commit.assert_not_awaited()


async def test_launch_without_deleted_templates_logs_nothing(env: SimpleNamespace) -> None:
    """F19 R28: no tombstones -> no ``mailing_buttons_dropped`` warning."""
    button_id = uuid4()
    entry = {"id": str(button_id), "label": "b", "button_type": "link", "target_value": "https://b"}
    mailing = _draft(env.tenant.id, [dict(entry)])
    env.repo.get.return_value = mailing
    env.repo.buttons_by_ids.return_value = [
        SimpleNamespace(id=button_id, label="b", button_type="link", target_value="https://b")
    ]
    env.repo.freeze_recipients.return_value = 1
    with capture_logs() as logs:
        launched = await env.service.launch(ACTOR, mailing.id)
    assert launched.buttons_snapshot == [entry]
    assert svc.dropped_button_count(launched.buttons_snapshot) == 0
    assert not [item for item in logs if item["event"] == "mailing_buttons_dropped"]


async def test_launch_requires_permission(env: SimpleNamespace) -> None:
    mailing = _draft(env.tenant.id, [])
    env.repo.get.return_value = mailing
    env.permissions.require.side_effect = PermissionDeniedError("denied", code="permission_denied")
    with pytest.raises(PermissionDeniedError):
        await env.service.launch(ACTOR, mailing.id)
    env.publisher.publish_transactional.assert_not_awaited()


async def test_update_button_validates_and_saves(env: SimpleNamespace) -> None:
    button = SimpleNamespace(
        id=uuid4(), label="old", button_type="link", target_value="https://old.example"
    )
    env.repo.get_button.return_value = button
    with pytest.raises(ValidationError, match="http"):
        await env.service.update_button(
            ACTOR,
            env.tenant.id,
            button.id,
            label="Shop",
            button_type="link",
            target_value="ftp://x",
        )
    env.session.commit.assert_not_awaited()
    updated = await env.service.update_button(
        ACTOR,
        env.tenant.id,
        button.id,
        label=" New ",
        button_type="link",
        target_value="https://new.example",
    )
    assert updated is button
    assert (button.label, button.target_value) == ("New", "https://new.example")
    env.session.commit.assert_awaited_once()
    env.permissions.require.assert_awaited_with(ACTOR, MAILINGS_MANAGE, env.tenant.id)


async def test_update_button_logs_destructive_operation(env: SimpleNamespace) -> None:
    button = SimpleNamespace(
        id=uuid4(), label="old", button_type="link", target_value="https://old.example"
    )
    env.repo.get_button.return_value = button
    with capture_logs() as logs:
        await env.service.update_button(
            ACTOR,
            env.tenant.id,
            button.id,
            label="New",
            button_type="link",
            target_value="https://new.example",
        )
    entry = next(e for e in logs if e["event"] == "mailing_button_updated")
    assert entry["button_id"] == str(button.id)
    assert entry["actor"] == ACTOR


async def test_update_button_foreign_tenant_button_not_found(env: SimpleNamespace) -> None:
    env.repo.get_button.return_value = None
    button_id = uuid4()
    with pytest.raises(EntityNotFoundError):
        await env.service.update_button(
            ACTOR,
            env.tenant.id,
            button_id,
            label="Shop",
            button_type="link",
            target_value="https://x.example",
        )
    env.repo.get_button.assert_awaited_once_with(env.tenant.id, button_id)
    env.session.commit.assert_not_awaited()


async def test_delete_mailing_draft_removes_row_and_media(env: SimpleNamespace) -> None:
    mailing = _draft(env.tenant.id, [])
    mailing.media_ref = "mailings/t/m/a.jpg"
    env.repo.get.return_value = mailing
    env.storage.delete.side_effect = RuntimeError("minio down")  # best-effort cleanup
    with capture_logs() as logs:
        await env.service.delete_mailing(ACTOR, mailing.id)
    env.repo.delete_mailing.assert_awaited_once_with(mailing)
    env.session.commit.assert_awaited_once()
    env.storage.delete.assert_awaited_once_with("mailings/t/m/a.jpg")
    assert any(e["event"] == "mailing_deleted" for e in logs)
    entry = next(e for e in logs if e["event"] == "mailing_media_cleanup_failed")
    assert entry["media_ref"] == "mailings/t/m/a.jpg"
    assert entry["error_type"] == "RuntimeError"


async def test_delete_mailing_rejects_non_draft(env: SimpleNamespace) -> None:
    mailing = _draft(env.tenant.id, [])
    mailing.status = MAILING_STATUS_QUEUED
    env.repo.get.return_value = mailing
    with pytest.raises(ValidationError) as exc:
        await env.service.delete_mailing(ACTOR, mailing.id)
    assert exc.value.code == "mailing_not_draft"
    env.repo.delete_mailing.assert_not_awaited()
    env.session.commit.assert_not_awaited()


async def test_delete_mailing_requires_permission(env: SimpleNamespace) -> None:
    mailing = _draft(env.tenant.id, [])
    env.repo.get.return_value = mailing
    env.permissions.require.side_effect = PermissionDeniedError("denied", code="permission_denied")
    with pytest.raises(PermissionDeniedError):
        await env.service.delete_mailing(ACTOR, mailing.id)
    env.repo.delete_mailing.assert_not_awaited()


async def test_update_draft_db_failure_keeps_same_key_media_object(
    env: SimpleNamespace,
) -> None:
    """Wave D (A2): the deterministic key equals old_ref on a same-filename re-upload;
    a rolled-back transaction must NOT delete the object the row still references."""
    mailing = _draft(env.tenant.id, [])
    mailing.media_type = "photo"
    mailing.media_ref = f"mailings/{env.tenant.id}/{mailing.id}/a.jpg"
    env.repo.get.return_value = mailing
    env.bots.get_for_tenant.return_value = SimpleNamespace(id=mailing.bot_id)
    env.repo.buttons_by_ids.return_value = []
    env.session.commit.side_effect = SQLAlchemyError("boom")
    with pytest.raises(DomainError) as exc:
        await env.service.update_draft(
            ACTOR,
            mailing.id,
            text="New",
            bot_id=mailing.bot_id,
            media_type="photo",
            media=b"img",
            media_filename="a.jpg",
        )
    assert exc.value.code == "mailing_save_failed"
    env.storage.save.assert_awaited_once_with(mailing.media_ref, b"img")
    env.storage.delete.assert_not_awaited()  # the object survives the rollback
    env.session.rollback.assert_awaited()


async def test_update_draft_db_failure_still_deletes_new_key_object(
    env: SimpleNamespace,
) -> None:
    """A genuinely new object (different filename) is still cleaned up on failure."""
    mailing = _draft(env.tenant.id, [])
    mailing.media_type = "photo"
    mailing.media_ref = f"mailings/{env.tenant.id}/{mailing.id}/a.jpg"
    env.repo.get.return_value = mailing
    env.bots.get_for_tenant.return_value = SimpleNamespace(id=mailing.bot_id)
    env.repo.buttons_by_ids.return_value = []
    env.session.commit.side_effect = SQLAlchemyError("boom")
    with pytest.raises(DomainError):
        await env.service.update_draft(
            ACTOR,
            mailing.id,
            text="New",
            bot_id=mailing.bot_id,
            media_type="photo",
            media=b"img",
            media_filename="b.jpg",
        )
    new_key = f"mailings/{env.tenant.id}/{mailing.id}/b.jpg"
    env.storage.delete.assert_awaited_once_with(new_key)


async def test_launch_rollback_leaves_no_dropped_warning(env: SimpleNamespace) -> None:
    """TP-3: ``mailing_buttons_dropped`` is logged only after a committed launch."""
    mailing = _draft(
        env.tenant.id,
        [{"id": str(uuid4()), "label": "gone", "button_type": "link", "target_value": "https://g"}],
    )
    env.repo.get.return_value = mailing
    env.repo.buttons_by_ids.return_value = []
    env.repo.freeze_recipients.side_effect = SQLAlchemyError("boom")
    with capture_logs() as logs, pytest.raises(DomainError) as exc:
        await env.service.launch(ACTOR, mailing.id)
    assert exc.value.code == "mailing_save_failed"
    env.session.rollback.assert_awaited_once()
    assert not [entry for entry in logs if entry["event"] == "mailing_buttons_dropped"]
