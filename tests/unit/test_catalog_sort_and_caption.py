"""Сортировка «↕️ Порядок», caption альбома, подпись товара и «Проданные» (task-01b, Этап A).

Контракт Этапа B (зафиксирован здесь):

* **Сортировка (п. 2).** В списке позиций ``CatalogSG.products`` кнопка «↕️ Порядок»
  (``id="prod_sort"``) открывает окно ``CatalogSG.products_sort`` (новое состояние).
  В нём ``⬆️``/``⬇️`` (``id="prod_sort_up:<hex>"`` / ``"prod_sort_down:<hex>"``) меняют порядок
  в черновике ``dialog_data["sort_order_draft"]`` (список hex-id в новом порядке, общий для
  всех страниц; размер страницы — ``PAGE_HEIGHT`` из ``catalog.py``). БД не меняется до
  «💾 Сохранить» (``id="prod_sort_save"``) — один batch-вызов
  ``CatalogService.reorder_products(actor, tenant_id, product_ids: Sequence[UUID]) -> None``,
  который пишет порядок в существующий ``product_placements.sort_order`` каждой позиции списка
  (решение 1А: без миграции; позиция без размещений порядок не меняет).
  «Назад»/отмена — без записи. Черновик живёт до сохранения/выхода из окна.
* **Caption альбома (п. 1).** ``caption`` альбома (``media_group``) сохраняется в поле
  ``description`` единицы товара: ``CatalogItemsService.upload_item(..., description=...)``
  уже принимает его; диалог передаёт caption первой части альбома (``_Part.caption``).
* **Подпись товара (п. 3).** В списке ``ItemsSG.list`` вместо ``[media_group/AVAILABLE]``
  выводится «дата загрузки + ID» (``_created`` из ``media``/``created_at`` единицы), иконка
  статуса (✅/🕓/💸/🗄/▫️) сохраняется.
* **«Проданные» (п. 18).** В окне ``ItemsSG.list`` кнопка «Проданные» (``id="it_sold"``)
  открывает ``ItemsSG.sold`` — только просмотр: в окне нет кнопок удаления/очистки.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.modules.catalog.presentation.tg_master import catalog as catalog_ui
from app.modules.catalog.presentation.tg_master.catalog import PAGE_HEIGHT
from app.shared_kernel.domain.exceptions import DomainError
from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_dialog_catalog import FakeCatalog, _product, _row, _snapshot
from tests.unit.test_dialog_items import (
    FakeItems,
    _open_upload,
    _owner_starts_waiting,
    _send_part,
    _unit,
    _VirtualAlbumClock,
    _wait_for_predicate,
)

pytestmark = pytest.mark.req("R-IV.1")

#: Константа размера страницы каталога (импортирована, без магического числа).
PAGE = PAGE_HEIGHT


class SortCatalog(FakeCatalog):
    """Fake каталога с записью batch-вызова сортировки."""

    def __init__(self, tenant_id: Any) -> None:
        super().__init__(tenant_id)
        self.reorders: list[list[Any]] = []
        #: a DomainError raised by ``list_products`` (the denied branch of the sort window)
        self.error: DomainError | None = None
        #: the list is capped by ``MAX_SCOPED_LIMIT`` (``truncated=True``)
        self.truncate_products = False

    async def list_products(self, actor: int, tenant_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(rows=list(self.products.values()), truncated=self.truncate_products)

    async def reorder_products(self, actor: int, tenant_id: Any, product_ids: Any) -> None:
        self._check(tenant_id)
        self.reorders.append(list(product_ids))
        order = {pid: i for i, pid in enumerate(product_ids)}
        self.products = {
            pid: p for pid, p in sorted(self.products.items(), key=lambda kv: order.get(kv[0], 0))
        }


def _env_with_products(names: list[str]) -> tuple[Env, Any, SortCatalog, list[Any]]:
    tenant = _tenant("Shop", "shop-1")
    fake = SortCatalog(tenant.id)
    products = [_product(tenant.id, name) for name in names]
    for product in products:
        fake.products[product.id] = product
    env = Env(
        replace(
            _snapshot(tenant),
            role_permissions={
                **_snapshot(tenant).role_permissions,
                "products.edit": frozenset({"admin"}),
            },
        ),
        tenants=[tenant],
        catalog_service=fake,
    )
    return env, tenant, fake, products


async def _open_products(env: Env, tenant: Any) -> None:
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press("Позиции")


async def _open_sort(env: Env, tenant: Any) -> None:
    await _open_products(env, tenant)
    await env.press(".*Порядок.*", regex=True)


# --- п. 1–2: сортировка «↕️ Порядок» в одном окне (task-01i: ⬆️/⬇️ прямо в строке) --

SORT_PAGE_KEY = "sort_page"


def _sort_names(env: Env) -> list[str]:
    """Имена позиций в порядке, показанном окном сортировки (номер · имя)."""
    names: list[str] = []
    for label in env.buttons():
        for name in ("A", "B", "C", *(f"P{i}" for i in range(PAGE + 2))):
            if label.endswith(f"· {name}") or label.endswith(f" {name}"):
                names.append(name)
    return names


async def _move(env: Env, item: Any, *, up: bool) -> None:
    """Нажать ⬆️/⬇️ в строке ``item`` прямо в окне сортировки."""
    btn_id = "ps_u" if up else "ps_d"
    needle = f"ps_g:{item.id.hex}:{btn_id}"
    await env.forge(needle, needle, needle)


async def test_sort_window_renders_rows_with_up_down_buttons() -> None:
    """Строки «N · Название» с ⬆️/⬇️ в каждой строке (решение А: у крайних кнопка
    остаётся, но не меняет draft)."""
    env, tenant, fake, products = _env_with_products(["A", "B", "C"])
    await _open_sort(env, tenant)
    assert _sort_names(env) == ["A", "B", "C"]
    assert any(b.startswith("⬆️") for b in env.buttons())
    assert any(b.startswith("⬇️") for b in env.buttons())
    assert fake.reorders == []


async def test_sort_draft_moves_item_down_without_writing_db() -> None:
    """`⬇️` в строке меняет порядок в draft; сервис записи не вызывается."""
    env, tenant, fake, products = _env_with_products(["A", "B", "C"])
    await _open_sort(env, tenant)
    await _move(env, products[0], up=False)
    assert _sort_names(env) == ["B", "A", "C"]
    assert fake.reorders == []


async def test_sort_draft_moves_item_up() -> None:
    """`⬆️` в строке поднимает позицию в draft."""
    env, tenant, fake, products = _env_with_products(["A", "B", "C"])
    await _open_sort(env, tenant)
    await _move(env, products[2], up=True)
    assert _sort_names(env) == ["A", "C", "B"]
    assert fake.reorders == []


async def test_sort_move_at_the_edge_changes_nothing() -> None:
    """⬆️ у первого / ⬇️ у последнего — no-op: draft без изменений, без вызова сервиса."""
    env, tenant, fake, products = _env_with_products(["A", "B"])
    await _open_sort(env, tenant)
    await _move(env, products[0], up=True)
    await _move(env, products[1], up=False)
    assert _sort_names(env) == ["A", "B"]
    assert fake.reorders == []


async def test_sort_save_is_one_batch_call() -> None:
    """«💾 Сохранить» — один batch-вызов ``reorder_products`` со всем draft."""
    env, tenant, fake, products = _env_with_products(["A", "B", "C"])
    await _open_sort(env, tenant)
    await _move(env, products[0], up=False)
    await env.press(".*Сохранить.*", regex=True)
    assert len(fake.reorders) == 1
    assert list(fake.reorders[0]) == [products[1].id, products[0].id, products[2].id]


async def test_sort_cancel_writes_nothing() -> None:
    """«Назад» без сохранения — сервис записи не вызывается."""
    env, tenant, fake, _ = _env_with_products(["A", "B"])
    await _open_sort(env, tenant)
    await env.press("Назад")
    assert fake.reorders == []


async def test_sort_manual_pagination_and_records_info() -> None:
    """Ручная пагинация: ps_prev/ps_next, sort_page, «Записи N–M из K»."""
    names = [f"P{i}" for i in range(PAGE + 2)]
    env, tenant, fake, products = _env_with_products(names)
    await _open_sort(env, tenant)
    assert f"Записи 1–{PAGE} из {PAGE + 2}" in env.text()
    await env.forge("ps_next", "ps_next", "ps_next")
    assert f"Записи {PAGE + 1}–{PAGE + 2} из {PAGE + 2}" in env.text()
    await env.forge("ps_prev", "ps_prev", "ps_prev")
    assert f"Записи 1–{PAGE} из {PAGE + 2}" in env.text()
    assert fake.reorders == []


async def test_sort_draft_survives_page_switch() -> None:
    """Draft общий для страниц: после перелистывания порядок сохраняется."""
    names = [f"P{i}" for i in range(PAGE + 2)]
    env, tenant, fake, products = _env_with_products(names)
    await _open_sort(env, tenant)
    await _move(env, products[1], up=False)
    await env.forge("ps_next", "ps_next", "ps_next")
    await env.forge("ps_prev", "ps_prev", "ps_prev")
    assert _sort_names(env)[:3] == ["P0", "P2", "P1"]
    assert fake.reorders == []


async def test_sort_move_across_page_boundary_switches_page() -> None:
    """`⬇️` у последнего элемента страницы 1 переносит его на страницу 2 (sort_page → 1)."""
    names = [f"P{i}" for i in range(PAGE + 2)]
    env, tenant, fake, products = _env_with_products(names)
    await _open_sort(env, tenant)
    last_on_page1 = products[PAGE - 1]
    await _move(env, last_on_page1, up=False)
    # The element crossed the page boundary: the window follows it to page 2.
    assert f"Записи {PAGE + 1}–{PAGE + 2} из {PAGE + 2}" in env.text()
    assert _sort_names(env)[0] == last_on_page1.name_i18n["ru"]
    await env.press(".*Сохранить.*", regex=True)
    assert len(fake.reorders) == 1
    expected = list(products)
    expected[PAGE - 1], expected[PAGE] = expected[PAGE], expected[PAGE - 1]
    assert list(fake.reorders[0]) == [p.id for p in expected]


# --- п. 1: caption альбома -> description единицы ------------------------------------------


async def test_album_caption_is_saved_as_unit_description(monkeypatch: pytest.MonkeyPatch) -> None:
    """Caption альбома не теряется: у единицы ``description`` равен caption."""
    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    owner = await _owner_starts_waiting(env, clock, 501, media_group_id="g1", caption="Подпись")
    await _send_part(env, 502, media_group_id="g1")
    clock.release()
    await owner
    unit = next(iter(items.units.values()))
    assert unit.media_type == "media_group"
    assert unit.description == "Подпись"


async def test_single_photo_with_caption_saves_description(monkeypatch: pytest.MonkeyPatch) -> None:
    """Одиночное фото с caption тоже сохраняет описание."""
    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    await _send_part(env, 601, caption="Solo")
    await _wait_for_predicate(lambda: bool(items.units))
    assert next(iter(items.units.values())).description == "Solo"


async def test_photo_without_caption_keeps_description_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Файл без caption не пишет описание."""
    clock = _VirtualAlbumClock()
    env, items = await _open_upload(monkeypatch, clock)
    await _send_part(env, 602)
    await _wait_for_predicate(lambda: bool(items.units))
    assert next(iter(items.units.values())).description is None


# --- п. 3: подпись товара «дата загрузки + ID» ---------------------------------------------


async def test_items_list_label_shows_upload_date_and_id() -> None:
    """В списке товаров — дата загрузки и ID вместо [media_group/AVAILABLE]."""
    from tests.unit.test_dialog_items import _open_items

    tenant = _tenant("Shop", "shop-1")
    catalog = FakeCatalog(tenant.id)
    items = FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id, media_type="media_group", is_published=True)
    unit.created_at = datetime(2026, 12, 25, tzinfo=UTC)
    items.units[unit.id] = unit
    env = Env(
        replace(
            _snapshot(tenant),
            role_permissions={
                **_snapshot(tenant).role_permissions,
                "stock.view": frozenset({"admin"}),
            },
        ),
        tenants=[tenant],
        catalog_service=catalog,
        items_service=items,
    )
    await _open_items(env, tenant, product)
    labels = env.buttons()
    assert any("25.12.2026" in label and unit.id.hex[:8] in label for label in labels)
    assert not any("[media_group/" in label for label in labels)
    assert any("✅" in label for label in labels)


# --- п. 18: «Проданные» — только просмотр -------------------------------------------------


async def _open_items_list(product_name: str = "Товар") -> tuple[Env, FakeItems, Any]:
    from tests.unit.test_dialog_items import _open_items

    tenant = _tenant("Shop", "shop-1")
    catalog = FakeCatalog(tenant.id)
    items = FakeItems(tenant.id)
    product = _product(tenant.id, product_name)
    catalog.products[product.id] = product
    sold = _unit(tenant.id, product.id, status="SOLD", is_published=True)
    items.units[sold.id] = sold
    env = Env(
        replace(
            _snapshot(tenant),
            role_permissions={
                **_snapshot(tenant).role_permissions,
                "stock.manage": frozenset({"admin"}),
            },
        ),
        tenants=[tenant],
        catalog_service=catalog,
        items_service=items,
    )
    await _open_items(env, tenant, product)
    return env, items, sold


async def test_sold_button_opens_view_only_window() -> None:
    """«Проданные» открывает отдельное окно просмотра без удаления/очистки."""
    env, items, sold = await _open_items_list()
    await env.press(".*Проданные.*", regex=True)
    assert "Проданные" in env.text()
    labels = env.buttons()
    assert not any(label in labels for label in ("Удалить", "Очистить", "В архив"))
    assert not any(
        call[0] in {"delete_item", "archive_item", "clear_sold"}
        for call in getattr(items, "calls", [])
    )


# --- п. 6: карточка товара без кнопок одобрения -------------------------------------------


async def test_item_card_from_list_has_no_approve_reject_buttons() -> None:
    """В обычной карточке товара нет «✅ Одобрить»/«❌ Отклонить» — только статус."""
    env, items, sold = await _open_items_list()
    unit = sold
    await env.press(f".*{unit.id.hex[:8]}.*", regex=True)
    labels = env.buttons()
    assert "Одобрить" not in labels and "Отклонить" not in labels
    assert "Опубликована:" in env.text()


# --- п. 4: валюта магазина по умолчанию при массовом изменении цен -----------------------

#: Коды валют окна выбора (``PRICE_CODES`` из ``catalog.py``).
CURRENCY_CODES = ("RUB", "USD", "EUR")


def _bulk_env(currency: str | None) -> tuple[Env, Any, Any]:
    from tests.unit.test_catalog_bulk_single_price import BulkPriceCatalog, _priced

    tenant = _tenant("Shop", "shop-1")
    fake = BulkPriceCatalog(tenant.id, currency or "RUB")
    if currency is None:
        fake.currency = "XXX"  # неизвестная валюта магазина — нет в PRICE_CODES
    first = _priced(tenant.id, "Первый", RUB="10")
    second = _priced(tenant.id, "Второй", RUB="20", USD="2")
    fake.products[first.id] = first
    fake.products[second.id] = second
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    env.settings[tenant.id].currency = fake.currency
    return env, tenant, fake


async def _to_bulk_prices(env: Env, tenant: Any, fake: Any) -> None:
    from tests.unit.test_catalog_bulk_single_price import _to_bulk

    await _to_bulk(env, tenant, fake)
    await env.press("Цены выбранных")


async def test_bulk_price_currency_offers_the_shop_currency_first_with_marker() -> None:
    """Валюта магазина — первой с маркером ✅; остальные — после неё без маркера."""
    env, tenant, fake = _bulk_env("USD")
    await _to_bulk_prices(env, tenant, fake)
    labels = [label for label in env.buttons() if label.lstrip("✅ ") in CURRENCY_CODES]
    assert labels == ["✅ USD", "RUB", "EUR"]


async def test_bulk_price_currency_step_is_kept() -> None:
    """Шаг выбора валюты не пропущен: выбор записывается и ведёт к вводу цены."""
    env, tenant, fake = _bulk_env("USD")
    await _to_bulk_prices(env, tenant, fake)
    assert env.text().count("Цены выбранных позиций. Выберите валюту:") == 1
    await env.press("USD")
    assert "USD" in env.text() and "три цены" not in env.text()
    assert fake.bulk_price_calls == []
    await env.send("33")
    assert len(fake.bulk_price_calls) == 1
    assert fake.bulk_price_calls[0][1]["price_usd"] is not None


async def test_bulk_price_currency_without_shop_setting_falls_back_to_plain_list() -> None:
    """Валюта магазина неизвестна/отсутствует в PRICE_CODES — список без маркера."""
    env, tenant, fake = _bulk_env(None)
    await _to_bulk_prices(env, tenant, fake)
    labels = [label for label in env.buttons() if label in CURRENCY_CODES]
    assert labels == ["RUB", "USD", "EUR"]
    assert not any("✅" in label for label in env.buttons())


# --- п. 5: индикаторы активности 🟢/⚪ в списках -------------------------------------------


@pytest.mark.parametrize(
    ("entry", "collection", "lister", "heading"),
    [
        ("Разделы", "sections", "list_sections", "Разделы"),
        ("Категории", "categories", "list_categories", "Категории"),
        ("Подкатегории", "subcategories", "list_subcategories", "Подкатегории"),
    ],
)
async def test_section_lists_show_active_indicators(
    entry: str, collection: str, lister: str, heading: str
) -> None:
    """Активная запись — с 🟢, неактивная — с ⚪; остальное в подписи не меняется.

    ``FakeCatalog.list_categories`` возвращает пустой список, поэтому список каждого
    сущности подменяется на ``rows`` (два ряда: активный и неактивный)."""
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    active = _row(tenant.id, name_i18n={"ru": "Активный"})
    inactive = _row(tenant.id, name_i18n={"ru": "Скрытый"}, is_active=False)
    rows = [active, inactive]
    store = getattr(fake, collection, None)
    if store is not None:
        store.update({row.id: row for row in rows})
    setattr(fake, lister, AsyncMock(return_value=SimpleNamespace(rows=rows, truncated=False)))
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)
    await env.press(entry)
    assert heading in env.text()
    labels = env.buttons()
    assert next(label for label in labels if "Активный" in label).startswith("🟢")
    assert next(label for label in labels if "Скрытый" in label).startswith("⚪")


# --- review fix-wave (Этап E): server-side gates and draft hygiene --------------------------


async def test_forged_approve_outside_the_queue_calls_no_service() -> None:
    """F3: forged «Одобрить»/«Отклонить» outside the approvals queue is refused."""
    from tests.unit.test_dialog_items import _open_items as _open

    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    env = Env(
        replace(
            _snapshot(tenant),
            role_permissions={
                **_snapshot(tenant).role_permissions,
                "stock.manage": frozenset({"admin"}),
            },
        ),
        tenants=[tenant],
        catalog_service=catalog,
        items_service=items,
    )
    await _open(env, tenant, product)
    await env.press(f".*{unit.id.hex[:8]}.*", regex=True)
    await env.forge("it_fixed", "it_fixed", "it_approve")
    assert items.approved == []
    assert env.bot.popups and env.bot.popups[-1][0] == "Нет доступа."
    await env.forge("it_fixed", "it_fixed", "it_reject")
    assert unit.id in items.units


# --- task-01i Stage E (review A1/A3/A4/B2-B5) ----------------------------------------------


def test_sort_denied_branch_carries_every_rendered_key() -> None:
    """Static guard: every key the sort window renders (Format/when/items=) is present in
    ``_sort_denied_extra`` (the DomainError branch renders without KeyError)."""
    import re

    source = Path(catalog_ui.__file__).read_text(encoding="utf-8")
    end = source.index("state=CatalogSG.products_sort")
    window = source[source.rfind("Window(", 0, end) : end]
    keys = (
        set(re.findall(r'Format\("\{([a-z_]+)\}"\)', window))
        | set(re.findall(r'when="([a-z_]+)"', window))
        | set(re.findall(r'items="([a-z_]+)"', window))
    )
    extra = catalog_ui._sort_denied_extra()
    missing = sorted(
        k for k in keys if k not in extra and k not in ("shop_heading", "product_heading")
    )
    assert not missing, missing


async def test_sort_window_renders_in_the_denied_branch_without_key_error() -> None:
    """A DomainError from ``list_products`` renders «Нет доступа.» instead of KeyError."""
    env, tenant, fake, _ = _env_with_products(["A"])
    await _open_sort(env, tenant)
    fake.error = DomainError("boom")
    await env.forge("ps_u", "ps_u", "ps_u:x")
    assert "Нет доступа." in env.text()
    assert fake.reorders == []


async def test_sort_deleted_position_does_not_break_swap_or_page() -> None:
    """Draft [A, X(deleted), B]: ⬇️ on A swaps A and B (X is pruned in place), same page."""
    env, tenant, fake, products = _env_with_products(["A", "X", "B"])
    await _open_sort(env, tenant)
    del fake.products[products[1].id]
    await _move(env, products[0], up=False)
    assert _sort_names(env) == ["B", "A"]
    assert fake.reorders == []


async def test_sort_forged_move_of_an_unknown_hex_changes_nothing() -> None:
    """A forged ``prod_sort_down:<foreign hex>`` leaves the draft untouched."""
    env, tenant, fake, products = _env_with_products(["A", "B"])
    await _open_sort(env, tenant)
    await env.forge(
        f"ps_g:{products[0].id.hex}:ps_d",
        f"ps_g:{products[0].id.hex}:ps_d",
        f"ps_g:{'f' * 32}:ps_d",
    )
    assert _sort_names(env) == ["A", "B"]
    assert fake.reorders == []


async def test_sort_forged_save_without_right_calls_no_service() -> None:
    """Forged «💾 Сохранить» without ``products.edit`` is refused and writes nothing."""
    env, tenant, fake, products = _env_with_products(["A", "B"])
    await _open_products(env, tenant)
    env.snapshot = replace(env.snapshot, role_permissions={})
    await env.forge("prod_sort", "prod_back", "prod_sort")
    assert "Нет доступа." in env.text()
    # the forged save is sent from the products window (its «Назад» callback is rewritten)
    await env.forge("prod_back", "prod_back", "prod_sort_save")
    assert fake.reorders == []


async def test_sort_forged_save_when_truncated_is_refused() -> None:
    """Forged «💾 Сохранить» on a truncated list is refused, no reorder call."""
    env, tenant, fake, products = _env_with_products(["A", "B"])
    fake.truncate_products = True
    await _open_sort(env, tenant)
    await env.forge("prod_sort_back", "prod_sort_back", "prod_sort_save")
    assert fake.reorders == []


async def test_sort_page_counts_and_has_next() -> None:
    """Exactly PAGE_HEIGHT rows -> one page (no next); PAGE_HEIGHT+1 -> two pages."""
    env, tenant, fake, _ = _env_with_products([f"P{i}" for i in range(PAGE)])
    await _open_sort(env, tenant)
    assert f"Записи 1–{PAGE} из {PAGE}" in env.text()
    assert not any("➡️" in b for b in env.buttons())
    env2, tenant2, fake2, _ = _env_with_products([f"P{i}" for i in range(PAGE + 1)])
    await _open_sort(env2, tenant2)
    assert f"Записи 1–{PAGE} из {PAGE + 1}" in env2.text()
    assert any("➡️" in b for b in env2.buttons())


async def test_sort_page_is_clamped_when_the_list_shrinks() -> None:
    """A stale ``sort_page`` beyond the shrunk list is clamped on render."""
    env, tenant, fake, products = _env_with_products([f"P{i}" for i in range(PAGE + 2)])
    await _open_sort(env, tenant)
    await env.forge("ps_next", "ps_next", "ps_next")
    for product in products[PAGE:]:
        del fake.products[product.id]
    await env.forge("ps_prev", "ps_prev", "ps_prev")  # re-render with a stale page
    assert "Записи 1–" in env.text()


async def test_sort_empty_list_has_no_save_and_empty_page_info() -> None:
    env, tenant, fake, _ = _env_with_products([])
    await _open_sort(env, tenant)
    assert "Записи" not in env.text()
    assert not any("Сохранить" in b for b in env.buttons())
    assert fake.reorders == []


async def test_sort_truncated_page_info_shows_plus() -> None:
    """A capped list renders «Записи N–M из K+»."""
    env, tenant, fake, _ = _env_with_products(["A", "B"])
    fake.truncate_products = True
    await _open_sort(env, tenant)
    assert "из 2+" in env.text()


async def test_sort_up_across_boundary_returns_to_previous_page() -> None:
    """⬆️ on the first row of page 2 moves it to page 1 and the window follows."""
    env, tenant, fake, products = _env_with_products([f"P{i}" for i in range(PAGE + 2)])
    await _open_sort(env, tenant)
    await env.forge("ps_next", "ps_next", "ps_next")
    first_on_page2 = products[PAGE]
    await _move(env, first_on_page2, up=True)
    assert f"Записи 1–{PAGE} из {PAGE + 2}" in env.text()
    assert _sort_names(env)[PAGE - 1] == "P" + str(PAGE)


async def test_sort_long_name_is_shortened() -> None:
    env, tenant, fake, _ = _env_with_products(
        ["Очень длинное название позиции которое не должно ломать строку окна сортировки"]
    )
    await _open_sort(env, tenant)
    assert any("·" in b for b in env.buttons())


async def test_sort_entry_needs_products_edit() -> None:
    """F9: without ``products.edit`` «↕️ Порядок» is hidden; a forged save is refused."""
    env, tenant, fake, _ = _env_with_products(["A", "B"])
    env.snapshot = replace(
        env.snapshot,
        role_permissions={
            k: v for k, v in env.snapshot.role_permissions.items() if k != "products.edit"
        },
    )
    await _open_products(env, tenant)
    assert "Порядок" not in env.buttons()
    await env.forge("prod_bulk", "prod_bulk", "prod_sort")
    assert fake.reorders == []


async def test_sort_save_drops_positions_deleted_since_the_draft() -> None:
    """F5: a position deleted between the draft and «Сохранить» is dropped, the rest is saved."""
    env, tenant, fake, products = _env_with_products(["A", "B", "C"])
    await _open_sort(env, tenant)
    del fake.products[products[1].id]
    await env.press(".*Сохранить.*", regex=True)
    assert len(fake.reorders) == 1
    assert list(fake.reorders[0]) == [products[0].id, products[2].id]


async def test_sort_save_blocked_when_the_list_is_truncated() -> None:
    """F6: a truncated list (> MAX_SCOPED_LIMIT) shows the notice and hides «💾 Сохранить»."""
    env, tenant, fake, _ = _env_with_products(["A", "B"])
    original = fake.list_products

    async def truncated(actor: int, tenant_id: Any) -> Any:
        page = await original(actor, tenant_id)
        page.truncated = True
        return page

    fake.list_products = truncated  # type: ignore[method-assign]
    await _open_sort(env, tenant)
    assert "Показаны первые 100 записей." in env.text()
    assert "Сохранить" not in env.buttons()
    assert fake.reorders == []


async def test_sold_window_without_sold_units_is_empty_and_view_only() -> None:
    """F13: «Проданные» without sold units opens an empty view-only window."""
    from tests.unit.test_dialog_items import _open_items as _open

    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    items.units[_unit(tenant.id, product.id).id] = _unit(tenant.id, product.id)
    env = Env(
        replace(
            _snapshot(tenant),
            role_permissions={
                **_snapshot(tenant).role_permissions,
                "stock.manage": frozenset({"admin"}),
            },
        ),
        tenants=[tenant],
        catalog_service=catalog,
        items_service=items,
    )
    await _open(env, tenant, product)
    await env.press(".*Проданные.*", regex=True)
    assert "Проданных товаров нет." in env.text()
    labels = env.buttons()
    assert not any(label in labels for label in ("Удалить", "Очистить", "В архив"))


async def test_sort_window_inline_keyboard_has_three_buttons_per_row() -> None:
    """На странице из N позиций в inline_keyboard ровно N подряд строк по 3 кнопки
    [название, ⬆️, ⬇️] с callback_data вида ``ps_g:<hex>:ps_u`` / ``ps_d``."""
    env, tenant, _, products = _env_with_products(["A", "B", "C", "D"])
    await _open_sort(env, tenant)
    markup = env.messages.last_message().reply_markup
    assert markup is not None
    rows = markup.inline_keyboard
    item_rows = [row for row in rows if len(row) == 3 and row[1].text == "⬆️"]
    assert len(item_rows) == len(products)
    indices = [rows.index(row) for row in item_rows]
    assert indices == list(range(indices[0], indices[0] + len(products)))
    for i, (product, row) in enumerate(zip(products, item_rows, strict=True), start=1):
        assert row[0].text == f"{i} · {product.name_i18n['ru']}"
        assert row[1].text == "⬆️"
        assert row[2].text == "⬇️"
        assert f"ps_g:{product.id.hex}:ps_u" in (row[1].callback_data or "")
        assert f"ps_g:{product.id.hex}:ps_d" in (row[2].callback_data or "")


async def test_sort_unplaced_position_reorder_saves_and_persists_on_reload() -> None:
    """Неразмещённая позиция (без привязок к подкатегориям) переставляется вверх,
    сохраняется через ``reorder_products`` и остаётся на новой позиции при переоткрытии."""
    env, tenant, fake, products = _env_with_products(["Placed-1", "Placed-2", "Unplaced"])
    unplaced = products[2]

    def _row_labels() -> list[str]:
        markup = env.messages.last_message().reply_markup
        assert markup is not None
        return [
            row[0].text.split(" · ", 1)[1]
            for row in markup.inline_keyboard
            if len(row) == 3 and row[1].text == "⬆️"
        ]

    await _open_sort(env, tenant)
    await _move(env, unplaced, up=True)
    await _move(env, unplaced, up=True)
    assert _row_labels() == ["Unplaced", "Placed-1", "Placed-2"]

    await env.press(".*Сохранить.*", regex=True)
    expected_ids = [unplaced.id, products[0].id, products[1].id]
    assert fake.reorders == [expected_ids]

    await env.press(".*Порядок.*", regex=True)
    assert _row_labels() == ["Unplaced", "Placed-1", "Placed-2"]
