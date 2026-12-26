"""Milestone-3 task 3 (stage A): the «Удалённые» windows of the catalog (dialog level).

Flow under test: a list window carries «🗑 Удалённые» -> the window of the soft-deleted records
(count in the heading, ``Multiselect`` «⬜ <name>» / «☑️ <name>») -> «♻️ Восстановить отмеченные»
restores the checked records (popup «Восстановлено: N … Активность не изменялась») or alerts
«Ничего не выбрано.». A delete blocked by active links alerts with the error text and keeps
the record. A forged «restore_selected» without ``products.delete`` is refused on the server.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.modules.iam.permissions import PRODUCTS_VIEW
from app.modules.iam.snapshot import PermissionSnapshot
from app.shared_kernel.domain.exceptions import DomainError, PermissionDeniedError
from app.shared_kernel.presentation.tg_master.common import error_text
from tests.unit._master_bot_env import Env, PopupRecorderBot, _tenant
from tests.unit.test_dialog_catalog import (
    FakeCatalog,
    _open_catalog,
    _product,
    _row,
    _snapshot,
)

pytestmark = pytest.mark.req("R-III.1")

DELETED_BTN = "🗑 Удалённые"
RESTORE_BTN = "♻️ Восстановить"
RESET_BTN = "🧹 Сбросить"
NOTHING_SELECTED = "Ничего не выбрано."
NO_ACTIVITY_CHANGE = "Активность не изменялась"

#: (list route from the catalog main window, widget id of the «Удалённые» button).
_DELETED_BUTTONS = (
    (("Разделы",), "sec_deleted"),
    (("Категории",), "cat_deleted"),
    (("Подкатегории",), "sub_deleted"),
    (("Позиции",), "prod_deleted"),
)


class DeletedCatalog(FakeCatalog):
    """In-memory fake with soft delete / restore of the four catalog entities."""

    def __init__(self, tenant_id: UUID) -> None:
        super().__init__(tenant_id)
        self.categories: dict[UUID, SimpleNamespace] = {}
        self.links: dict[UUID, list[UUID]] = {}
        self.deleted_by: dict[UUID, str] = {}  # entity id -> reason of the refused delete
        self.restored: dict[str, list[UUID]] = {}
        self.env: Env | None = None

    @staticmethod
    def _live(store: dict[UUID, SimpleNamespace]) -> list[SimpleNamespace]:
        return [row for row in store.values() if not getattr(row, "is_deleted", False)]

    @staticmethod
    def _tombstones(store: dict[UUID, SimpleNamespace]) -> list[SimpleNamespace]:
        return [row for row in store.values() if getattr(row, "is_deleted", False)]

    def _may_delete(self, tenant_id: UUID) -> None:
        self._check(tenant_id)
        if self.env is not None and not self.env.snapshot.decide("products.delete", tenant_id):
            raise PermissionDeniedError("products.delete", code="permission_denied")

    async def list_sections(
        self,
        actor: int,
        tenant_id: UUID,
        *,
        query: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        exclude_id: UUID | None = None,
    ) -> SimpleNamespace:
        """task-01f: same server-side page/query contract as the base fake, over live rows."""
        self._check(tenant_id)
        rows = self._live(self.sections)
        if exclude_id is not None:
            rows = [s for s in rows if s.id != exclude_id]
        if query:
            needle = query.casefold()
            rows = [s for s in rows if needle in " ".join(s.name_i18n.values()).casefold()]
        if limit is None:
            return SimpleNamespace(rows=rows, truncated=False)
        window = rows[offset : offset + limit]
        return SimpleNamespace(rows=window, truncated=len(rows) > offset + limit, limit=limit)

    async def list_categories(
        self, actor: int, tenant_id: UUID, *, section_id: UUID | None = None
    ) -> SimpleNamespace:
        self._check(tenant_id)
        return SimpleNamespace(rows=self._live(self.categories), truncated=False)

    async def list_subcategories(self, actor: int, tenant_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        return SimpleNamespace(rows=self._live(self.subcategories), truncated=False)

    async def list_products(self, actor: int, tenant_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        return SimpleNamespace(rows=self._live(self.products), truncated=False)

    async def get_category(self, actor: int, tenant_id: UUID, category_id: UUID) -> Any:
        return self._get(self.categories, category_id, "category_not_found")

    # --- lists of the tombstones ---------------------------------------------------------

    async def list_deleted_sections(self, actor: int, tenant_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        return SimpleNamespace(rows=self._tombstones(self.sections), truncated=False)

    async def list_deleted_categories(
        self, actor: int, tenant_id: UUID, *, section_id: UUID | None = None
    ) -> SimpleNamespace:
        self._check(tenant_id)
        return SimpleNamespace(rows=self._tombstones(self.categories), truncated=False)

    async def list_deleted_subcategories(self, actor: int, tenant_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        return SimpleNamespace(rows=self._tombstones(self.subcategories), truncated=False)

    async def list_deleted_products(self, actor: int, tenant_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        return SimpleNamespace(rows=self._tombstones(self.products), truncated=False)

    # --- delete: refused while active links exist ----------------------------------------

    def _delete(self, store: dict[UUID, SimpleNamespace], entity_id: UUID, tenant_id: UUID) -> None:
        self._may_delete(tenant_id)
        entity = store[entity_id]
        reason = self.deleted_by.get(entity_id)
        if reason:
            raise DomainError("In use", code=reason)
        entity.is_deleted = True
        entity.is_active = False

    async def delete_section(self, actor: int, tenant_id: UUID, section_id: UUID) -> None:
        self._delete(self.sections, section_id, tenant_id)

    async def delete_category(self, actor: int, tenant_id: UUID, category_id: UUID) -> None:
        self._delete(self.categories, category_id, tenant_id)

    async def delete_subcategory(self, actor: int, tenant_id: UUID, subcategory_id: UUID) -> None:
        self._delete(self.subcategories, subcategory_id, tenant_id)

    async def delete_product(self, actor: int, tenant_id: UUID, product_id: UUID) -> None:
        self._delete(self.products, product_id, tenant_id)

    # --- restore -------------------------------------------------------------------------

    def _restore_many(
        self, store: dict[UUID, SimpleNamespace], entity: str, tenant_id: UUID, ids: list[UUID]
    ) -> dict[str, list[UUID]]:
        self._may_delete(tenant_id)
        self.restored.setdefault(entity, []).extend(ids)
        ok = [entity_id for entity_id in ids if store[entity_id].is_deleted]
        for entity_id in ok:
            store[entity_id].is_deleted = False  # is_active is NOT changed by a restore
        skipped = [entity_id for entity_id in ids if entity_id not in ok]
        return {"ok": ok, "skipped": skipped}

    async def restore_many_sections(
        self, actor: int, tenant_id: UUID, ids: list[UUID]
    ) -> dict[str, list[UUID]]:
        return self._restore_many(self.sections, "sections", tenant_id, ids)

    async def restore_many_categories(
        self, actor: int, tenant_id: UUID, ids: list[UUID]
    ) -> dict[str, list[UUID]]:
        return self._restore_many(self.categories, "categories", tenant_id, ids)

    async def restore_many_subcategories(
        self, actor: int, tenant_id: UUID, ids: list[UUID]
    ) -> dict[str, list[UUID]]:
        return self._restore_many(self.subcategories, "subcategories", tenant_id, ids)

    async def restore_many_products(
        self, actor: int, tenant_id: UUID, ids: list[UUID]
    ) -> dict[str, list[UUID]]:
        return self._restore_many(self.products, "products", tenant_id, ids)


def _tombstone(tenant_id: UUID, name: str, **kw: Any) -> SimpleNamespace:
    return _row(tenant_id, name_i18n={"ru": name}, is_deleted=True, is_active=False, **kw)


def _scene(
    *, deleted: int = 2, live: bool = True
) -> tuple[Env, DeletedCatalog, Any, PopupRecorderBot]:
    tenant = _tenant("Shop", "shop-1")
    fake = DeletedCatalog(tenant.id)
    for index in range(1, deleted + 1):
        row = _tombstone(tenant.id, f"Старый {index}")
        fake.sections[row.id] = row
    if live:
        row = _row(tenant.id, name_i18n={"ru": "Живой"})
        fake.sections[row.id] = row
    bot = PopupRecorderBot()
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake, bot=bot)
    fake.env = env
    return env, fake, tenant, bot


async def _open_deleted_sections(env: Env, tenant: Any) -> None:
    await _open_catalog(env, tenant)
    await env.press("Разделы")
    await env.press(DELETED_BTN)


@pytest.mark.parametrize(("route", "widget_id"), _DELETED_BUTTONS)
async def test_lists_carry_the_deleted_button(route: tuple[str, ...], widget_id: str) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = DeletedCatalog(tenant.id)
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    for step in route:
        await env.press(step)
    assert DELETED_BTN in env.buttons()
    assert env.data_by_label(DELETED_BTN).endswith(widget_id)


async def test_deleted_sections_window_lists_only_tombstones() -> None:
    env, _, tenant, _ = _scene()
    await _open_deleted_sections(env, tenant)
    assert "Удалённые разделы" in env.text() and "2" in env.text()
    # B4: the heading carries the counter only; the names are the multiselect rows
    assert "Живой" not in env.text()
    rows = env.button_rows()
    assert [RESTORE_BTN, RESET_BTN] in rows
    assert rows[-1] == ["⬅️ Назад", "🏠 В меню"]
    assert env.data_by_label(RESTORE_BTN).endswith("restore_selected")
    assert env.data_by_label(RESET_BTN).endswith("reset_selected")
    assert "⬜ Старый 1" in env.buttons() and "⬜ Старый 2" in env.buttons()


async def test_restore_selected_undeletes_the_checked_records() -> None:
    env, fake, tenant, bot = _scene()
    await _open_deleted_sections(env, tenant)
    await env.press("⬜ Старый 1")
    await env.press("⬜ Старый 2")
    await env.press(RESTORE_BTN)
    text, alert = bot.popups[-1]
    assert alert is False, bot.popups
    assert "Восстановлено: 2" in text and NO_ACTIVITY_CHANGE in text
    assert fake.restored["sections"] and len(fake.restored["sections"]) == 2
    assert all(not row.is_deleted for row in fake.sections.values())
    # the restore flips ``is_deleted`` only: the restored records stay inactive
    assert not any(fake.sections[entity_id].is_active for entity_id in fake.restored["sections"])
    # the window shows the tombstones only: the restored records are gone from its items
    assert "Старый 1" not in env.buttons() and "Старый 2" not in env.buttons()
    await env.press("Назад")
    # the list of the live sections offers the restored records again (items are buttons)
    assert "Старый 1" in env.buttons() and "Старый 2" in env.buttons()


async def test_second_click_on_checked_item_unchecks_it() -> None:
    """The Multiselect item is a toggle: «☑️ <name>» is unchecked by a second click."""
    env, fake, tenant, bot = _scene()
    await _open_deleted_sections(env, tenant)
    await env.press("⬜ Старый 1")
    await env.press("☑️ Старый 1")
    assert "⬜ Старый 1" in env.buttons() and "☑️ Старый 1" not in env.buttons()
    await env.press(RESTORE_BTN)
    assert bot.popups[-1] == (NOTHING_SELECTED, True)
    assert fake.restored == {}


async def test_restore_with_empty_selection_alerts() -> None:
    env, fake, tenant, bot = _scene()
    await _open_deleted_sections(env, tenant)
    await env.press(RESTORE_BTN)
    assert bot.popups[-1] == (NOTHING_SELECTED, True)
    assert fake.restored == {}
    assert all(
        row.is_deleted for row in fake.sections.values() if row.name_i18n["ru"].startswith("Старый")
    )


async def test_reset_selection_clears_the_checked_items() -> None:
    env, fake, tenant, bot = _scene()
    await _open_deleted_sections(env, tenant)
    await env.press("⬜ Старый 1")
    assert "☑️ Старый 1" in env.buttons()
    await env.press(RESET_BTN)
    assert "⬜ Старый 1" in env.buttons() and "☑️ Старый 1" not in env.buttons()
    await env.press(RESTORE_BTN)
    assert bot.popups[-1] == (NOTHING_SELECTED, True)
    assert fake.restored == {}


async def test_selection_is_reset_when_the_window_is_entered() -> None:
    env, _, tenant, _ = _scene()
    await _open_deleted_sections(env, tenant)
    await env.press("⬜ Старый 1")
    assert "☑️ Старый 1" in env.buttons()
    await env.press("Назад")
    await env.press(DELETED_BTN)
    assert "⬜ Старый 1" in env.buttons() and "☑️ Старый 1" not in env.buttons()


#: (route to the card, entity id of the busy record, refusal code, expected text).
_BLOCKED_DELETE = (
    (("Разделы", ".*Живой.*"), "section", "section_not_empty", "В разделе есть категории"),
    (("Категории", ".*Связанная.*"), "category", "category_in_use", "подкатегории или размещения"),
    (
        ("Позиции", ".*Товар.*"),
        "product",
        "product_in_use",
        "Невозможно удалить позицию:",
    ),
)


@pytest.mark.parametrize(("route", "entity", "code", "expected"), _BLOCKED_DELETE)
async def test_delete_with_active_links_alerts_and_keeps_the_record(
    route: tuple[str, ...], entity: str, code: str, expected: str
) -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = DeletedCatalog(tenant.id)
    bot = PopupRecorderBot()
    if entity == "section":
        record = _row(tenant.id, name_i18n={"ru": "Живой"})
        fake.sections[record.id] = record
    elif entity == "category":
        record = _row(tenant.id, name_i18n={"ru": "Связанная"})
        fake.categories[record.id] = record
    else:
        record = _product(tenant.id, "Товар")
        fake.products[record.id] = record
    fake.deleted_by[record.id] = code
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake, bot=bot)
    fake.env = env
    await _open_catalog(env, tenant)
    for step in route:
        await env.press(step, regex=step.startswith(".*"))
    await env.press("🗑 Удалить")
    text, alert = bot.popups[-1]
    assert alert is True, bot.popups
    assert expected in text
    assert record.is_deleted is False and record.is_active is True


async def test_forged_restore_without_delete_permission_is_refused() -> None:
    env, fake, tenant, bot = _scene()
    await _open_deleted_sections(env, tenant)
    await env.press("⬜ Старый 1")
    # the right was revoked after the window had been opened; the click is forged
    env.snapshot = PermissionSnapshot(
        user_id=uuid4(),
        role_permissions={PRODUCTS_VIEW: frozenset({"admin"})},
        tenants=frozenset({tenant.id}),
    )
    await env.forge("restore_selected", "restore_selected", "restore_selected")
    text, alert = bot.popups[-1]
    assert alert is True, bot.popups
    assert "доступ" in text.lower() or "прав" in text.lower()
    assert fake.restored == {}
    assert all(
        row.is_deleted for row in fake.sections.values() if row.name_i18n["ru"].startswith("Старый")
    )


def test_in_use_error_texts_follow_the_spec() -> None:
    assert error_text("category_in_use") == (
        "В категории есть подкатегории или размещения — сначала перенесите или удалите их."
    )
    # The service formats the alert from the counters of ``DomainError.details``.
    assert error_text("product_in_use", items_on_sale=2, placements=0) == (
        "Невозможно удалить позицию: • товаров в продаже: 2 Сначала снимите товары."
    )
    assert error_text("product_in_use", items_on_sale=0, placements=3) == (
        "Невозможно удалить позицию: • активных размещений: 3 Сначала удалите размещения."
    )
    assert error_text("product_in_use", items_on_sale=1, placements=2) == (
        "Невозможно удалить позицию: • товаров в продаже: 1 • активных размещений: 2 "
        "Сначала снимите товары и удалите размещения."
    )


# --- fix-cycle 3 (R4): truncated list and the denied branch --------------------------------


async def test_deleted_window_hints_when_the_list_is_truncated() -> None:
    """``truncated=True`` - the window says that only the first records are shown."""
    env, fake, tenant, _ = _scene()
    rows = [row for row in fake.sections.values() if row.is_deleted]
    fake.list_deleted_sections = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(rows=rows, truncated=True)
    )
    await _open_deleted_sections(env, tenant)
    assert "Показаны первые" in env.text() and "2" in env.text()


async def test_deleted_window_keeps_the_denied_text() -> None:
    """A refused read (DomainError) renders the «Нет доступа.» text and no rows."""
    env, fake, tenant, _ = _scene()

    async def refused(actor: int, tenant_id: UUID) -> SimpleNamespace:
        raise DomainError("Denied", code="permission_denied")

    fake.list_deleted_sections = refused  # type: ignore[method-assign]
    await _open_deleted_sections(env, tenant)
    assert "Нет доступа" in env.text()
    assert [label for row in env.button_rows() for label in row if "Старый" in label] == []


# --- product_in_use: the FULL path keeps the counter lines -----------------------------------


async def test_product_in_use_alert_keeps_counter_lines_through_mutate() -> None:
    """``on_product_delete`` -> ``mutate`` -> alert: the counters of ``DomainError.details``
    must reach the text (regression: ``mutate`` used to call ``error_text(code)`` without
    them, so the «• …» lines were lost)."""
    tenant = _tenant("Shop", "shop-1")
    fake = DeletedCatalog(tenant.id)
    bot = PopupRecorderBot()
    product = _product(tenant.id, "Товар 1")
    fake.products[product.id] = product
    fake.env = env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake, bot=bot)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар 1.*", regex=True)

    async def refused(actor: int, tenant_id: UUID, product_id: UUID) -> None:
        raise DomainError(
            "In use",
            code="product_in_use",
            details={"items_on_sale": 1, "placements": 2},
        )

    fake.delete_product = refused  # type: ignore[method-assign]
    await env.press("🗑 Удалить")
    text, alert = bot.popups[-1]
    assert alert is True
    assert text == (
        "Невозможно удалить позицию: • товаров в продаже: 1 • активных размещений: 2 "
        "Сначала снимите товары и удалите размещения."
    )
    assert product.is_deleted is False
