"""Mailing constructor and atomic launch (task 13b, R-II.19).

Every mutation re-checks ``mailings.manage`` on the server for the mailing's tenant
(T2-a). Launch is one SQL transaction: refreshed ``buttons_snapshot``, ``total_recipients``,
status ``QUEUED`` and the ``bot.mailings`` command in the shared outbox
(``idempotency_key = mailing_id``: a relaunch never appends a duplicate command).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from typing import Any, Final, Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import structlog
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.i18n import DEFAULT_LOCALE
from app.modules.bot_manager.models import Bot
from app.modules.bot_manager.repository import BotRepository
from app.modules.catalog.repository import (
    CategoryRepository,
    ProductRepository,
    SubcategoryRepository,
)
from app.modules.iam.models import Language, Tenant, TenantSettings, User
from app.modules.iam.permissions import MAILINGS_MANAGE
from app.modules.mailings.models import (
    BUTTON_TYPE_LINK,
    MAILING_BUTTON_TYPES,
    MAILING_MEDIA_TYPES,
    MAILING_STATUS_DRAFT,
    MAILING_STATUS_QUEUED,
    Mailing,
    MailingButton,
)
from app.modules.mailings.publisher import MailingPublisher
from app.modules.mailings.repository import MailingRepository
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    ValidationError,
)
from app.shared_kernel.domain.localization import get_localized
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.domain.tenant import TenantScope
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    log_display,
    tenant_log_idempotency_key,
)
from app.shared_kernel.presentation.telegram_text import (
    CAPTION_MAX_CHARS as CAPTION_MAX_CHARS,
)
from app.shared_kernel.presentation.telegram_text import (
    TEXT_MAX_CHARS as TEXT_MAX_CHARS,
)
from app.shared_kernel.presentation.telegram_text import utf16_len

#: Telegram server-side upload limits (photo 10 MB, other media 50 MB).
PHOTO_MAX_BYTES: Final = 10 * 1024 * 1024
MEDIA_MAX_BYTES: Final = 50 * 1024 * 1024
# W5 п.14: Telegram text limits (4096 text / 1024 caption, UTF-16 code units)
# are re-exported from shared_kernel.
#: Button label limit (Telegram inline button text, bytes) and target length (F15).
LABEL_MAX_BYTES: Final = 64
TARGET_MAX_CHARS: Final = 2048
#: Catalog button types resolved against real entities (task-10); ``contest`` stays a IV stub.
CATALOG_BUTTON_TYPES: Final[tuple[str, ...]] = ("category", "subcategory", "product")
_CATALOG_REPOSITORIES: dict[str, Any] = {
    "category": CategoryRepository,
    "subcategory": SubcategoryRepository,
    "product": ProductRepository,
}

_log = structlog.get_logger(__name__)


class _Permissions(Protocol):
    async def require(self, actor: int, slug: str, tenant_id: UUID | None = None) -> object: ...


def _log_title(mailing: Mailing) -> str:
    """``mailings`` has no title column: the log title is the first line of the text."""
    lines = (mailing.text or "").strip().splitlines()
    return lines[0].strip()[:80] if lines else ""


def button_snapshot(button: MailingButton) -> dict[str, Any]:
    """Frozen representation stored in ``mailings.buttons_snapshot``."""
    return {
        "id": str(button.id),
        "label": button.label,
        "button_type": button.button_type,
        "target_value": button.target_value,
    }


#: F19 (R28): a template deleted after the draft was saved drops out of delivery, but its
#: snapshot entry stays as a tombstone with this key so the launch warning, the creator
#: report and the Master Bot card can show the count (no schema change: JSONB only).
SNAPSHOT_DROPPED_KEY: Final = "dropped"


def is_dropped_button(entry: Mapping[str, Any]) -> bool:
    """``True`` for a launch-time tombstone (template deleted) - never delivered."""
    return entry.get(SNAPSHOT_DROPPED_KEY) is True


def dropped_button_count(snapshot: Sequence[Mapping[str, Any]]) -> int:
    """Number of tombstones in a ``buttons_snapshot`` (F19 report / card line)."""
    return sum(1 for entry in snapshot if is_dropped_button(entry))


def validate_button_target_format(button_type: str, target_value: str) -> str:
    """Format-only checks: ``link`` - strict http/https URL; catalog types - UUID;
    ``contest`` - a non-empty stub (IV)."""
    value = target_value.strip()
    if not value:
        raise ValidationError("Button target is empty", code="invalid_button_target")
    if len(value) > TARGET_MAX_CHARS:
        raise ValidationError("Button target is too long", code="invalid_button_target")
    if button_type == BUTTON_TYPE_LINK:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValidationError("Link button needs an http(s) URL", code="invalid_button_url")
        if any(ch.isspace() for ch in value) or not value.isascii():
            raise ValidationError("Link button needs an http(s) URL", code="invalid_button_url")
        try:
            parts.netloc.encode("idna")
        except UnicodeError:
            raise ValidationError(
                "Link button needs an http(s) URL", code="invalid_button_url"
            ) from None
    if button_type in CATALOG_BUTTON_TYPES:
        try:
            UUID(value)
        except ValueError:
            raise ValidationError(
                "Button target must be a catalog entity UUID", code="invalid_button_target"
            ) from None
    return value


async def _catalog_button_row(
    session: AsyncSession, tenant_id: UUID, button_type: str, target_value: str
) -> Any:
    """Live tenant-scoped catalog row of a button target; ``None`` when invalid.

    Scoped read through the catalog repository (tenant filter in SQL, tombstones
    excluded); an inactive row counts as unavailable (task-10 p.1/p.4).
    """
    if button_type not in CATALOG_BUTTON_TYPES:
        return None
    try:
        target_id = UUID(target_value.strip())
    except ValueError:
        return None
    repo = _CATALOG_REPOSITORIES[button_type](session)
    rows = await repo.list_by_ids(TenantScope(tenant_id), [target_id])
    row = rows[0] if rows else None
    if row is None or not row.is_active or row.is_deleted:
        return None
    return row


async def catalog_button_target_exists(
    session: AsyncSession, tenant_id: UUID, button_type: str, target_value: str
) -> bool:
    """Delivery-time revalidation of a snapshot button (task-10 p.4)."""
    return await _catalog_button_row(session, tenant_id, button_type, target_value) is not None


async def resolve_catalog_button_name(
    session: AsyncSession, tenant_id: UUID, button_type: str, target_value: str
) -> str | None:
    """Localized entity name for the Master Bot preview (shop default language)."""
    row = await _catalog_button_row(session, tenant_id, button_type, target_value)
    if row is None:
        return None
    default = await session.scalar(
        select(TenantSettings.default_language_code).where(TenantSettings.tenant_id == tenant_id)
    )
    if default is None:
        default = await session.scalar(
            select(Language.code).where(
                Language.is_default.is_(True),
                Language.is_active.is_(True),
                Language.is_deleted.is_(False),
            )
        )
    lang = default or DEFAULT_LOCALE
    return get_localized(row.name_i18n, lang, lang) or "—"


async def validate_button_target(
    session: AsyncSession, tenant_id: UUID, button_type: str, target_value: str
) -> str:
    """Format + live scoped existence check for catalog targets (task-10 p.1)."""
    value = validate_button_target_format(button_type, target_value)
    if button_type in CATALOG_BUTTON_TYPES:
        if await _catalog_button_row(session, tenant_id, button_type, value) is None:
            raise ValidationError(
                "Button target does not exist in this shop", code="invalid_button_target"
            )
    return value


def _validate_text(text: str, media_type: str) -> None:
    if not text.strip():
        raise ValidationError("Mailing text is empty", code="invalid_mailing_text")
    limit = CAPTION_MAX_CHARS if media_type != "text" else TEXT_MAX_CHARS
    # W5 п.14: UTF-16 code units - an emoji-heavy text that passes len() would
    # still be rejected by Telegram at send time.
    if utf16_len(text) > limit:
        raise ValidationError("Mailing text is too long", code="invalid_mailing_text")


async def _validate_button_fields(
    session: AsyncSession, tenant_id: UUID, label: str, button_type: str, target_value: str
) -> tuple[str, str]:
    label = label.strip()
    if not label:
        raise ValidationError("Button label is empty", code="invalid_button_label")
    if len(label.encode()) > LABEL_MAX_BYTES:
        raise ValidationError("Button label is too long", code="invalid_button_label")
    if button_type not in MAILING_BUTTON_TYPES:
        raise ValidationError("Unknown button type", code="invalid_button_type")
    return label, await validate_button_target(session, tenant_id, button_type, target_value)


class MailingService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        permissions: _Permissions,
        publisher: MailingPublisher,
        storage: StorageService,
        tenant_log: TenantLogPublisher | None = None,
    ) -> None:
        self.session = session
        self.permissions = permissions
        self.publisher = publisher
        self.storage = storage
        self.repo = MailingRepository(session)
        self.bots = BotRepository(session)
        #: Tenant log source (milestone III, stream ``ops``); ``None`` -> nothing published.
        self._tenant_log = tenant_log

    async def _publish_started(self, actor: int, mailing: Mailing) -> None:
        """``mailing_started`` into ``tenant.logs`` INSIDE the launch transaction (the audience
        is frozen right before: ``audience_count`` = recipients). No publisher / no enabled
        channel -> nothing.
        """
        if self._tenant_log is None:
            return
        from app.modules.iam.models import User

        username = await self.session.scalar(
            select(User.telegram_user_name).where(User.telegram_user_id == actor)
        )
        payload: dict[str, Any] = {
            "mailing_id": str(mailing.id),
            "title": _log_title(mailing),
            "audience_count": mailing.total_recipients,
            "actor_display": log_display(username=username, telegram_id=actor),
        }
        # Fix-wave III, task 4: the media of the mailing goes with the start event (the
        # consumer attaches it); no media -> no keys, the bytes are read at delivery only.
        if mailing.media_ref and mailing.media_type in MAILING_MEDIA_TYPES:
            payload["media_ref"] = str(mailing.media_ref)
            payload["media_type"] = str(mailing.media_type)
        await self._tenant_log.publish(
            self.session,
            tenant_id=mailing.tenant_id,
            stream=LogStream.OPS,
            event_type=TenantLogEventType.MAILING_STARTED,
            payload=payload,
            idempotency_key=tenant_log_idempotency_key(
                TenantLogEventType.MAILING_STARTED, mailing.id
            ),
        )

    async def _require(self, actor: int, tenant_id: UUID, *, write: bool = False) -> Tenant:
        await self.permissions.require(actor, MAILINGS_MANAGE, tenant_id)
        stmt = select(Tenant).where(Tenant.id == tenant_id)
        if write:
            stmt = stmt.with_for_update(read=True).execution_options(populate_existing=True)
        tenant = (await self.session.scalars(stmt)).one_or_none()
        if tenant is None:
            raise EntityNotFoundError("Tenant not found", code="tenant_not_found")
        if write and (not tenant.is_active or tenant.is_deleted):
            raise DomainError("Tenant is read-only", code="tenant_inactive")
        return tenant

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        try:
            yield
            await self.session.commit()
        except SQLAlchemyError:
            await self.session.rollback()
            raise DomainError("Mailing persistence failed", code="mailing_save_failed") from None
        except BaseException:
            await self.session.rollback()
            raise

    # --- button templates ----------------------------------------------------------------

    async def create_button(
        self, actor: int, tenant_id: UUID, *, label: str, button_type: str, target_value: str
    ) -> MailingButton:
        await self._require(actor, tenant_id, write=True)
        label, target = await _validate_button_fields(
            self.session, tenant_id, label, button_type, target_value
        )
        async with self._transaction():
            return await self.repo.add_button(
                MailingButton(
                    tenant_id=tenant_id,
                    label=label,
                    button_type=button_type,
                    target_value=target,
                )
            )

    async def update_button(
        self,
        actor: int,
        tenant_id: UUID,
        button_id: UUID,
        *,
        label: str,
        button_type: str,
        target_value: str,
    ) -> MailingButton:
        """Edit a template; existing mailings keep their frozen ``buttons_snapshot``."""
        await self._require(actor, tenant_id, write=True)
        button = await self.repo.get_button(tenant_id, button_id)
        if button is None:
            raise EntityNotFoundError("Button not found", code="mailing_button_not_found")
        label, target = await _validate_button_fields(
            self.session, tenant_id, label, button_type, target_value
        )
        async with self._transaction():
            button.label = label
            button.button_type = button_type
            button.target_value = target
            await self.session.flush()
            _log.info(
                "mailing_button_updated",
                button_id=str(button.id),
                tenant_id=str(tenant_id),
                actor=actor,
            )
            return button

    async def list_buttons(self, actor: int, tenant_id: UUID) -> list[MailingButton]:
        await self._require(actor, tenant_id)
        return await self.repo.list_buttons(tenant_id)

    async def delete_button(self, actor: int, tenant_id: UUID, button_id: UUID) -> None:
        await self._require(actor, tenant_id, write=True)
        button = await self.repo.get_button(tenant_id, button_id)
        if button is None:
            raise EntityNotFoundError("Button not found", code="mailing_button_not_found")
        async with self._transaction():
            await self.repo.delete_button(button)

    # --- mailings ------------------------------------------------------------------------

    async def create_mailing(
        self,
        actor: int,
        tenant_id: UUID,
        *,
        text: str,
        bot_id: UUID,
        button_ids: Sequence[UUID] = (),
        media_type: str = "text",
        media: bytes | None = None,
        media_filename: str | None = None,
    ) -> Mailing:
        """Create a DRAFT; the sender bot is fixed here (T3-a) and never changed."""
        await self._require(actor, tenant_id, write=True)
        _validate_text(text, media_type)
        if media_type not in MAILING_MEDIA_TYPES:
            raise ValidationError("Unknown media type", code="invalid_media_type")
        bot = await self.bots.get_for_tenant(tenant_id, bot_id)
        if bot is None:
            raise EntityNotFoundError("Bot not found", code="bot_not_found")
        buttons = await self.repo.buttons_by_ids(tenant_id, button_ids)
        if len(buttons) != len(set(button_ids)):
            raise ValidationError("Button not found", code="mailing_button_not_found")
        by_id = {b.id: b for b in buttons}
        snapshot = [button_snapshot(by_id[bid]) for bid in button_ids]
        if media_type != "text":
            if media is None or not media_filename:
                raise ValidationError("Media payload is missing", code="invalid_media")
            limit = PHOTO_MAX_BYTES if media_type == "photo" else MEDIA_MAX_BYTES
            if len(media) > limit:
                raise ValidationError("Media is too large", code="media_too_large")
        elif media is not None:
            raise ValidationError("Unexpected media for text mailing", code="invalid_media")
        creator_id = (
            await self.session.scalars(
                select(User.id).where(
                    User.telegram_user_id == actor,
                    User.is_active.is_(True),
                    User.is_deleted.is_(False),
                )
            )
        ).one_or_none()
        if creator_id is None:
            raise EntityNotFoundError("User not found", code="user_not_found")
        mailing = Mailing(
            id=uuid4(),
            tenant_id=tenant_id,
            bot_id=bot_id,
            text=text,
            media_type=media_type,
            buttons_snapshot=snapshot,
            created_by=creator_id,
        )
        key = None
        if media is not None and media_filename:
            key = f"mailings/{tenant_id}/{mailing.id}/{media_filename}"
            await self.storage.save(key, media)  # outside the DB txn (F16)
            mailing.media_ref = key
        try:
            async with self._transaction():
                await self.repo.add(mailing)
                return mailing
        except BaseException:
            if key is not None:
                with suppress(Exception):
                    await self.storage.delete(key)
            raise

    async def list_bots(self, actor: int, tenant_id: UUID) -> list[Bot]:
        """Sender candidates (T3-a): live bots of the tenant, under ``mailings.manage``."""
        await self._require(actor, tenant_id)
        return await self.bots.list_for_tenants([tenant_id])

    async def update_draft(
        self,
        actor: int,
        mailing_id: UUID,
        *,
        text: str,
        bot_id: UUID,
        button_ids: Sequence[UUID] = (),
        media_type: str = "text",
        media: bytes | None = None,
        media_filename: str | None = None,
    ) -> Mailing:
        """Replace the content of a DRAFT (the "Редактировать" path of the preview)."""
        mailing = await self.repo.get(mailing_id, for_update=True)
        if mailing is None:
            raise EntityNotFoundError("Mailing not found", code="mailing_not_found")
        await self._require(actor, mailing.tenant_id, write=True)
        if mailing.status != MAILING_STATUS_DRAFT:
            raise ValidationError("Mailing is not a draft", code="mailing_not_draft")
        _validate_text(text, media_type)
        if media_type not in MAILING_MEDIA_TYPES:
            raise ValidationError("Unknown media type", code="invalid_media_type")
        bot = await self.bots.get_for_tenant(mailing.tenant_id, bot_id)
        if bot is None:
            raise EntityNotFoundError("Bot not found", code="bot_not_found")
        buttons = await self.repo.buttons_by_ids(mailing.tenant_id, button_ids)
        if len(buttons) != len(set(button_ids)):
            raise ValidationError("Button not found", code="mailing_button_not_found")
        by_id = {b.id: b for b in buttons}
        if media_type != "text":
            if media is None or not media_filename:
                raise ValidationError("Media payload is missing", code="invalid_media")
            limit = PHOTO_MAX_BYTES if media_type == "photo" else MEDIA_MAX_BYTES
            if len(media) > limit:
                raise ValidationError("Media is too large", code="media_too_large")
        elif media is not None:
            raise ValidationError("Unexpected media for text mailing", code="invalid_media")
        old_ref = mailing.media_ref
        new_key = None
        if media is not None and media_filename:
            new_key = f"mailings/{mailing.tenant_id}/{mailing.id}/{media_filename}"
            await self.storage.save(new_key, media)  # outside the DB txn (F16)
        try:
            async with self._transaction():
                mailing.text = text
                mailing.bot_id = bot_id
                mailing.media_type = media_type
                mailing.buttons_snapshot = [button_snapshot(by_id[bid]) for bid in button_ids]
                if new_key is not None:
                    mailing.media_ref = new_key
                elif media_type == "text":
                    mailing.media_ref = None
                await self.session.flush()
        except BaseException:
            # Wave D (A2): the deterministic key may equal old_ref (edit_saved re-uploads
            # the same object); deleting it would destroy the media of the rolled-back row.
            if new_key is not None and new_key != old_ref:
                try:
                    await self.storage.delete(new_key)
                except Exception as error:
                    _log.warning(
                        "mailing_media_cleanup_failed",
                        mailing_id=str(mailing.id),
                        media_ref=new_key,
                        error_type=type(error).__name__,
                    )
            raise
        if old_ref and old_ref != mailing.media_ref:
            try:  # best-effort orphan cleanup after commit (F16)
                await self.storage.delete(old_ref)
            except Exception as error:
                _log.warning(
                    "mailing_media_cleanup_failed",
                    mailing_id=str(mailing.id),
                    media_ref=old_ref,
                    error_type=type(error).__name__,
                )
        return mailing

    async def delete_mailing(self, actor: int, mailing_id: UUID) -> None:
        """Hard-delete a DRAFT (deliveries are frozen only at launch); media cleaned up."""
        mailing = await self.repo.get(mailing_id, for_update=True)
        if mailing is None:
            raise EntityNotFoundError("Mailing not found", code="mailing_not_found")
        await self._require(actor, mailing.tenant_id, write=True)
        if mailing.status != MAILING_STATUS_DRAFT:
            raise ValidationError("Mailing is not a draft", code="mailing_not_draft")
        old_ref = mailing.media_ref
        async with self._transaction():
            await self.repo.delete_mailing(mailing)
        _log.info("mailing_deleted", mailing_id=str(mailing.id), actor=actor)
        if old_ref:
            try:  # best-effort orphan cleanup after commit (F16)
                await self.storage.delete(old_ref)
            except Exception as error:
                _log.warning(
                    "mailing_media_cleanup_failed",
                    mailing_id=str(mailing.id),
                    media_ref=old_ref,
                    error_type=type(error).__name__,
                )

    async def get_mailing(self, actor: int, mailing_id: UUID) -> Mailing:
        mailing = await self.repo.get(mailing_id)
        if mailing is None:
            raise EntityNotFoundError("Mailing not found", code="mailing_not_found")
        await self._require(actor, mailing.tenant_id)
        return mailing

    async def list_mailings(
        self,
        actor: int,
        tenant_id: UUID,
        *,
        limit: int,
        offset: int,
        statuses: Sequence[str] | None = None,
    ) -> tuple[list[Mailing], int]:
        await self._require(actor, tenant_id)
        return (
            await self.repo.page_for_tenant(
                tenant_id, limit=limit, offset=offset, statuses=statuses
            ),
            await self.repo.count_for_tenant(tenant_id, statuses=statuses),
        )

    async def count_invalid_buttons(self, mailing: Mailing) -> int:
        """Live count of snapshot catalog buttons whose target is unavailable NOW (F19 card).

        The delivery-time counter lives only in the creator report; the Master Bot card
        re-runs the same scoped check against the current catalog rows.
        """
        count = 0
        for entry in mailing.buttons_snapshot:
            if is_dropped_button(entry):
                continue
            button_type = str(entry.get("button_type", ""))
            if button_type in CATALOG_BUTTON_TYPES and not await catalog_button_target_exists(
                self.session, mailing.tenant_id, button_type, str(entry.get("target_value", ""))
            ):
                count += 1
        return count

    async def launch(self, actor: int, mailing_id: UUID) -> Mailing:
        """Atomically: snapshot + total_recipients + QUEUED + outbox command; idempotent.

        F19 (R28): templates deleted (or recreated with another id) after the draft was
        saved become tombstones in ``buttons_snapshot`` + a ``mailing_buttons_dropped``
        warning (after the commit) instead of disappearing silently.
        """
        mailing = await self.repo.get(mailing_id, for_update=True)
        if mailing is None:
            raise EntityNotFoundError("Mailing not found", code="mailing_not_found")
        await self._require(actor, mailing.tenant_id, write=True)
        if mailing.status != MAILING_STATUS_DRAFT:
            # Already launched (or terminal): a repeated launch never duplicates anything.
            return mailing
        if not self.publisher.supports_transactional:
            raise DomainError(
                "Transactional outbox is unavailable", code="transactional_outbox_required"
            )
        dropped: list[dict[str, Any]] = []
        async with self._transaction():
            # Refresh the snapshot from the CURRENT templates; deleted ones become
            # tombstones (kept for the report, never delivered - F19 R28).
            ids = [UUID(entry["id"]) for entry in mailing.buttons_snapshot]
            current = {b.id: b for b in await self.repo.buttons_by_ids(mailing.tenant_id, ids)}
            dropped = [
                entry for entry in mailing.buttons_snapshot if UUID(entry["id"]) not in current
            ]
            mailing.buttons_snapshot = [
                button_snapshot(current[UUID(entry["id"])])
                if UUID(entry["id"]) in current
                else {**entry, SNAPSHOT_DROPPED_KEY: True}
                for entry in mailing.buttons_snapshot
            ]
            mailing.total_recipients = await self.repo.freeze_recipients(
                mailing.id, mailing.tenant_id
            )
            mailing.status = MAILING_STATUS_QUEUED
            await self.session.flush()
            await self.publisher.publish_transactional(mailing.id, self.session)
            # Tenant log event: same transaction as the RUN_MAILING command.
            await self._publish_started(actor, mailing)
            _log.info(
                "mailing_queued",
                mailing_id=str(mailing.id),
                total_recipients=mailing.total_recipients,
            )
        # TP-3: emitted only after the launch transaction committed - a rollback never
        # leaves a false "buttons dropped" warning behind.
        if dropped:
            _log.warning(
                "mailing_buttons_dropped",
                mailing_id=str(mailing.id),
                tenant_id=str(mailing.tenant_id),
                count=len(dropped),
                button_ids=[str(entry["id"]) for entry in dropped],
                labels=[str(entry.get("label", "")) for entry in dropped],
            )
        return mailing


__all__ = [
    "CATALOG_BUTTON_TYPES",
    "MEDIA_MAX_BYTES",
    "PHOTO_MAX_BYTES",
    "MailingService",
    "SNAPSHOT_DROPPED_KEY",
    "button_snapshot",
    "catalog_button_target_exists",
    "dropped_button_count",
    "is_dropped_button",
    "resolve_catalog_button_name",
    "validate_button_target",
    "validate_button_target_format",
]
