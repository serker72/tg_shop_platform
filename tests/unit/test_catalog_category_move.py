"""Перенос категории: окно CatalogSG.category_move с пагинацией и поиском (task-01f, Этап A).

Контракт Этапа B (зафиксирован здесь):

* ``category_move_getter``: список разделов без жёсткого cap 100 — пагинация по
  ``PAGE_HEIGHT`` (``catalog.PAGE_HEIGHT``), фильтр по подстроке названия без учёта регистра
  из ``dialog_data["category_move_query"]``; ``can_clear``/``btn_search_clear`` для кнопки
  «✖️ Сбросить» (``cm_search_clear``), когда фильтр задан; запрос сохраняется при смене
  страниц, при вводе нового запроса страница сбрасывается на первую.
* Окно ``CatalogSG.category_move``: ``TextInput`` ``cm_search`` (ввод подстроки) + кнопка
  ``cm_search_clear`` + пагинатор ``cm_page`` со ``Select`` ``cm_pick:<hex>``.
* ``on_category_move`` после успешного ``move_category`` записывает новый раздел в
  ``dialog_data["section_id"]`` (обратно в карточку категории «Назад» ведёт в новый раздел);
  ``item=None`` (нет выбранного раздела) — отказ ``denied_text()`` без вызова сервиса.
* ``category_card_getter``: ``can_edit`` = право ``products.edit`` для магазина; без права
  кнопка «➡️ В раздел» (``cat_move``) скрыта.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.modules.catalog.presentation.tg_master.catalog import PAGE_HEIGHT
from app.modules.iam.permissions import PRODUCTS_EDIT
from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_dialog_catalog import FakeCatalog, _row, _snapshot

pytestmark = pytest.mark.req("R-III.4")

QUERY_KEY = "category_move_query"
PAGE = PAGE_HEIGHT


class MoveCatalog(FakeCatalog):
    """FakeCatalog + categories: the category card and list read them."""

    def __init__(self, tenant_id: UUID) -> None:
        super().__init__(tenant_id)
        self.categories: dict[UUID, SimpleNamespace] = {}
        self.moves: list[tuple[UUID, UUID]] = []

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
        """Server-side page + case-insensitive substring over the localized names; the
        current section is excluded in the "SQL" (before the page window)."""
        self._check(tenant_id)
        rows = sorted(self.sections.values(), key=lambda s: s.name_i18n["ru"].casefold())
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
        rows = list(self.categories.values())
        self.last_categories_section = section_id
        if section_id is not None:
            rows = [c for c in rows if c.section_id == section_id]
        return SimpleNamespace(rows=rows, truncated=False)

    async def get_category(self, actor: int, tenant_id: UUID, category_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        return self.categories[category_id]

    async def move_category(
        self, actor: int, tenant_id: UUID, category_id: UUID, *, section_id: UUID
    ) -> SimpleNamespace:
        self._check(tenant_id)
        category = self.categories[category_id]
        noop = category.section_id == section_id
        category.section_id = section_id
        if noop:
            self._noop = True
        else:
            self.moves.append((category_id, section_id))
            category.section_id = section_id
        return SimpleNamespace(section_id=section_id, noop=noop)


def _scene(section_count: int = PAGE + 2) -> tuple[Env, Any, MoveCatalog, Any, list[Any]]:
    """Карточка магазина с категорией в разделе «Раздел 0» и ``section_count`` разделами."""
    tenant = _tenant("Shop", "shop-1")
    fake = MoveCatalog(tenant.id)
    sections = [
        _row(tenant.id, name_i18n={"ru": f"Раздел {i}"}) for i in range(1, section_count + 1)
    ]
    for section in sections:
        fake.sections[section.id] = section
    current = _row(tenant.id, name_i18n={"ru": "Раздел 0"})
    fake.sections[current.id] = current
    category = _row(tenant.id, name_i18n={"ru": "Проза"}, section_id=current.id)
    fake.categories[category.id] = category
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    return env, tenant, fake, category, sections


async def _open_category_card(env: Env, tenant: Any, category: Any) -> None:
    """Карточка магазина → Категории → карточка категории."""
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press("Категории")
    await env.press(f".*{category.name_i18n['ru']}.*", regex=True)


def _row_labels(env: Env) -> list[str]:
    """Подписи строк списка разделов (маркер активности + имя, без кнопок навигации)."""
    return [label for label in env.buttons() if " Раздел " in label]


# --- UI-поток: карточка категории → «➡️ В раздел» → выбор раздела ----------------------------


async def test_category_card_move_button_needs_products_edit() -> None:
    """2.3: «➡️ В раздел» видна только с products.edit."""
    env, tenant, fake, category, _ = _scene(section_count=3)
    env.snapshot = replace(
        env.snapshot,
        role_permissions={
            k: v for k, v in env.snapshot.role_permissions.items() if k != PRODUCTS_EDIT
        },
    )
    await _open_category_card(env, tenant, category)
    assert "В раздел" not in env.buttons()


async def test_category_move_updates_section_context_after_move() -> None:
    """2.2: после успешного переноса dialog_data["section_id"] — новый раздел."""
    env, tenant, fake, category, sections = _scene(section_count=3)
    await _open_category_card(env, tenant, category)
    await env.press("В раздел")
    assert "Раздел 1" in env.text() or any("Раздел" in b for b in env.buttons())
    target = sections[1]
    await env.forge(f"cm_pick:{target.id.hex}", target.id.hex, target.id.hex)
    assert fake.moves == [(category.id, target.id)]
    assert env.text().startswith("<b>Магазин:")


async def test_category_move_with_a_forged_section_id_is_refused() -> None:
    """item=None (раздел не выбран): отказ без вызова сервиса."""
    env, tenant, fake, category, _ = _scene(section_count=2)
    await _open_category_card(env, tenant, category)
    await env.press("В раздел")
    # a Select always passes an item; a forged callback with an invalid section id is refused
    first = next(iter(fake.sections))
    await env.forge(f"cm_pick:{first.hex}", first.hex, "not-a-uuid")
    assert fake.moves == []
    assert env.bot.popups and env.bot.popups[-1][0] == "Элемент не найден."


# --- 2.1: серверная пагинация по PAGE_HEIGHT + поиск + сброс фильтра -----------------------


async def _type_query(env: Env, text: str) -> None:
    """The search TextInput of the window (``cm_search``) receives ``text``."""
    await env.send(text)


async def test_category_move_list_is_paged_by_page_height() -> None:
    """Список разделов пагинируется на сервере по PAGE_HEIGHT; «➡️ Далее»/「⬅️ Назад» листают."""
    env, tenant, fake, category, sections = _scene(PAGE + 2)
    await _open_category_card(env, tenant, category)
    await env.press("В раздел")
    assert "Записи 1–" in env.text()
    labels = _row_labels(env)
    assert len(labels) == PAGE
    assert not any("Раздел 0" in label for label in labels)  # the current section is not offered
    await env.press("➡️ Далее")
    assert len(_row_labels(env)) == 2 and "Записи " in env.text()
    await env.press("⬅️ Назад")
    assert _row_labels(env) == labels


async def test_category_move_search_filters_case_insensitively() -> None:
    """Поиск: подстрока без регистра по любому имени; пусто → «Ничего не найдено.»"""
    env, tenant, fake, category, sections = _scene(3)
    fake.sections[sections[0].id] = _row(
        tenant.id, name_i18n={"ru": "Раздел 1", "en": "Fantasy"}, is_active=True
    )
    await _open_category_card(env, tenant, category)
    await env.press("В раздел")
    await _type_query(env, "FANTASY")
    assert _row_labels(env) == ["🟢 Раздел 1"]
    await _type_query(env, "нет-такого")
    assert _row_labels(env) == [] and "Ничего не найдено." in env.text()
    assert "✖️ Сбросить" in env.buttons()


async def test_category_move_search_query_survives_page_switch() -> None:
    """B8: запрос сохраняется при переключении страниц (совпадений < PAGE_HEIGHT)."""
    env, tenant, fake, category, sections = _scene(PAGE + 2)
    # PAGE + 1 matches («Раздел 1» + PAGE renamed): two pages with the query kept
    for i, section in enumerate(sections[:PAGE], start=1):
        fake.sections[section.id] = _row(tenant.id, name_i18n={"ru": f"Раздел 1{i}"})
    await _open_category_card(env, tenant, category)
    await env.press("В раздел")
    await _type_query(env, "Раздел 1")
    first = _row_labels(env)
    assert len(first) == PAGE  # a full first page
    await env.press("➡️ Далее")
    assert len(_row_labels(env)) == 1  # the query is still applied on page 2
    await env.press("⬅️ Назад")
    assert _row_labels(env) == first


async def test_category_move_new_query_resets_to_the_first_page() -> None:
    """Новый запрос сбрасывает страницу на первую."""
    env, tenant, fake, category, sections = _scene(PAGE + 2)
    await _open_category_card(env, tenant, category)
    await env.press("В раздел")
    await env.press("➡️ Далее")
    await _type_query(env, "Раздел 1")
    assert "Записи 1–" in env.text()  # back to the first page
    assert _row_labels(env) == ["🟢 Раздел 1", "🟢 Раздел 10"]  # scene of PAGE + 2 sections


async def test_category_move_search_clear_button_resets_filter() -> None:
    """«✖️ Сбросить» очищает запрос и открывает полный список с первой страницы."""
    env, tenant, fake, category, sections = _scene(PAGE + 2)
    await _open_category_card(env, tenant, category)
    await env.press("В раздел")
    await _type_query(env, "Раздел 1")
    await env.press("✖️ Сбросить")
    assert len(_row_labels(env)) == PAGE and "Записи 1–" in env.text()
    assert "✖️ Сбросить" not in env.buttons()


async def test_category_move_shows_inactive_sections_with_a_grey_marker() -> None:
    """3A: неактивные разделы показываются с маркером ⚪ (как в списках каталога)."""
    env, tenant, fake, category, sections = _scene(2)
    fake.sections[sections[1].id] = _row(tenant.id, name_i18n={"ru": "Раздел 2"}, is_active=False)
    await _open_category_card(env, tenant, category)
    await env.press("В раздел")
    assert _row_labels(env) == ["🟢 Раздел 1", "⚪ Раздел 2"]


# --- B6/B7: контекст раздела и отказ без id ----------------------------------------------


async def test_category_move_back_after_move_leads_to_the_new_section_list() -> None:
    """B6: section_id = новый раздел после переноса; «Назад» — список нового раздела."""
    env, tenant, fake, category, sections = _scene(2)
    target = sections[1]
    await _open_category_card(env, tenant, category)
    await env.press("В раздел")
    await env.forge(f"cm_pick:{target.id.hex}", target.id.hex, target.id.hex)
    assert fake.moves == [(category.id, target.id)]
    # the category lives in the new section now -> «Назад» shows it in the NEW section list
    assert category.section_id == target.id
    await env.press("Назад")  # card -> categories of the NEW section
    assert "Проза" in env.buttons()
    assert fake.last_categories_section == target.id


async def test_category_move_without_a_section_id_is_not_found() -> None:
    """B7: пустой id (item=None) → «Элемент не найден.» без вызова сервиса."""
    env, tenant, fake, category, sections = _scene(2)
    await _open_category_card(env, tenant, category)
    await env.press("В раздел")
    first = next(iter(fake.sections))
    await env.forge(f"cm_pick:{first.hex}", first.hex, "")
    assert fake.moves == []
    assert env.bot.popups and env.bot.popups[-1][0] == "Элемент не найден."


async def test_category_move_window_renders_the_denied_branch_without_key_error() -> None:
    """Regression (KeyError 'page_info'): the DomainError branch of ``category_move_getter``
    must carry EVERY key the window renders/evaluates - ``page_info``, pager buttons,
    search hint - otherwise aiogram-dialog fails on ``Format("{page_info}")``."""

    env, tenant, fake, category, sections = _scene(2)
    await _open_category_card(env, tenant, category)
    # the card renders fine; the move window's list is refused (a DomainError in the getter)
    # -> the ``_denied`` branch must still render every Format()/when() key of the window
    fake.tenant_id = uuid4()  # any later ``_check`` -> tenant_not_found
    await env.press("В раздел")  # SwitchTo -> category_move -> getter -> DomainError branch
    assert "Нет доступа." in env.text()
    assert "Записи" not in env.text()


def test_denied_branches_of_the_new_windows_carry_every_rendered_key() -> None:
    """Static guard: the DomainError branches of the task-01f/01g windows return the full
    key set their templates render/evaluate (``Format(...)`` / ``when=...``)."""
    import inspect

    from app.modules.catalog.presentation.tg_master import catalog as catalog_ui

    required = {
        "category_move_getter": {
            "page_info",
            "btn_prev",
            "btn_next",
            "search_hint",
            "btn_search_clear",
        },
        "subcategory_media_getter": {"url_hint", "btn_media_clear"},
        "placement_subcategories_getter": {
            "btn_prev",
            "btn_next",
            "btn_all",
            "btn_none",
            "btn_confirm",
        },
    }
    for name, keys in required.items():
        src = inspect.getsource(getattr(catalog_ui, name))
        assert "_denied(" in src, name
        for key in keys:
            assert f'"{key}"' in src or f"{key}=" in src, (name, key)
