"""UI tests of the stock availability (fix-wave III, task 5).

A. The product card of the Master Bot shows the stock line of a finite product as
   «В наличии: X / Y» (X = AVAILABLE units, Y = all not deleted units) and «В наличии: ∞»
   for an unlimited one.
B. The «Товары позиции» list marks a unit by its status: ✅ AVAILABLE, 💸 SOLD, 🗄 ARCHIVED,
   ▫️ any other inactive status; ✅ never marks an unavailable unit.
C. A finite product without units shows «В наличии: 0 / 0».
"""

from __future__ import annotations

import re
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

import pytest

from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_dialog_catalog import FakeCatalog, _product, _snapshot
from tests.unit.test_dialog_items import FakeItems, _unit

pytestmark = pytest.mark.req("R-III.1")

STOCK_LINE = re.compile(r"В наличии: (?P<value>.+?)(?:\n|$)")


def _units(
    tenant_id: UUID, product_id: UUID, *, statuses: list[str], deleted: int = 0
) -> list[SimpleNamespace]:
    """Units of a product: one per given status, plus ``deleted`` soft-deleted AVAILABLE ones."""
    rows = [
        _unit(tenant_id, product_id, status=status, is_published=True, description=status)
        for status in statuses
    ]
    rows += [
        _unit(tenant_id, product_id, is_deleted=True, description=f"deleted-{i}")
        for i in range(deleted)
    ]
    return rows


def _env(
    *,
    product: SimpleNamespace | None = None,
    units: list[SimpleNamespace] | None = None,
) -> tuple[Env, SimpleNamespace]:
    """Catalog env of one shop with the product and its units registered in the fakes."""
    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = product if product is not None else _product(tenant.id, "Товар")
    product.tenant_id = tenant.id  # the fake catalog is scoped to this shop
    catalog.products[product.id] = product
    for unit in units or []:
        unit.tenant_id = tenant.id
        items.units[unit.id] = unit
    base = _snapshot(tenant)
    snapshot = replace(
        base,
        role_permissions={
            **base.role_permissions,
            "stock.view": frozenset({"admin"}),
            "stock.manage": frozenset({"admin"}),
        },
    )
    env = Env(snapshot, tenants=[tenant], catalog_service=catalog, items_service=items)
    return env, product


async def _open_card(env: Env, product: SimpleNamespace) -> None:
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(".*Shop.*", regex=True)
    await env.press("Позиции")
    await env.press(f".*{product.name_i18n['ru']}.*", regex=True)
    assert "Позиция:" in env.text()


def _stock_value(text: str) -> str:
    match = STOCK_LINE.search(text)
    assert match is not None, f"no stock line in the card:\n{text}"
    return match.group("value").strip()


# --- A. the product card ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("available", "expected"),
    [(0, "0 / 6"), (2, "2 / 6"), (6, "6 / 6")],
)
async def test_card_stock_finite_product(available: int, expected: str) -> None:
    """X of Y: X counts only AVAILABLE units, Y every not deleted unit of the product."""
    tenant = _tenant("Shop", "shop-1")
    product = _product(tenant.id, "Товар")
    units = [
        _unit(
            tenant.id,
            product.id,
            status="AVAILABLE" if i < available else ("SOLD" if i % 2 else "ARCHIVED"),
            description=f"u{i}",
        )
        for i in range(6)
    ]
    env, product = _env(product=product, units=units)
    await _open_card(env, product)
    assert _stock_value(env.text()) == expected


async def test_card_stock_ignores_deleted_units() -> None:
    """A soft-deleted unit counts neither as available nor into the total."""
    tenant = _tenant("Shop", "shop-1")
    product = _product(tenant.id, "Товар")
    units = _units(tenant.id, product.id, statuses=["AVAILABLE", "SOLD", "ARCHIVED"], deleted=2)
    env, product = _env(product=product, units=units)
    await _open_card(env, product)
    assert _stock_value(env.text()) == "1 / 3"


@pytest.mark.parametrize("with_units", [True, False], ids=["with-units", "no-units"])
async def test_card_stock_unlimited_product(with_units: bool) -> None:
    """An unlimited product shows «В наличии: ∞» regardless of its units."""
    tenant = _tenant("Shop", "shop-1")
    product = _product(tenant.id, "Товар")
    product.is_unlimited = True
    units = _units(tenant.id, product.id, statuses=["AVAILABLE", "SOLD"]) if with_units else []
    env, product = _env(product=product, units=units)
    await _open_card(env, product)
    assert _stock_value(env.text()) == "∞"


# --- B. the «Товары позиции» list ------------------------------------------------------

LIST_STATUSES = ["AVAILABLE", "SOLD", "ARCHIVED", "HIDDEN"]


def _unit_labels(env: Env) -> dict[str, list[str]]:
    """Button labels of the units list by status (the status marker of the label, task-01b).

    The label is ``<📌?><marker> DD.MM.YYYY · <id8> · <media_type> <desc>``: the status
    is recognised by its marker (✅/🕓 AVAILABLE, 💸 SOLD, 🗄 ARCHIVED, ▫️ other)."""
    markers = {"✅": "AVAILABLE", "🕓": "AVAILABLE", "💸": "SOLD", "🗄": "ARCHIVED", "▫️": "HIDDEN"}
    labels: dict[str, list[str]] = {}
    for button in env.buttons():
        status = next((code for mark, code in markers.items() if button.startswith(mark)), None)
        if status is not None and " · " in button:  # unit rows carry the date/id separator
            labels.setdefault(status, []).append(button)
    return labels


async def _open_units_list() -> Env:
    """The «Товары позиции» list of a product with one unit per ``LIST_STATUSES`` status."""
    tenant = _tenant("Shop", "shop-1")
    product = _product(tenant.id, "Товар")
    env, product = _env(
        product=product, units=_units(tenant.id, product.id, statuses=LIST_STATUSES)
    )
    await _open_card(env, product)
    await env.press("Товары")
    assert "Товары позиции" in env.text()
    return env


@pytest.mark.parametrize(
    ("status", "marker"),
    [
        ("AVAILABLE", "✅"),
        ("SOLD", "💸"),
        ("ARCHIVED", "🗄"),
        ("HIDDEN", "▫️"),
    ],
)
async def test_units_list_status_marker(status: str, marker: str) -> None:
    """Every unit of the list carries the marker of its status."""
    env = await _open_units_list()
    labels = _unit_labels(env)
    assert len(labels.get(status, [])) == 1, labels
    assert marker in labels[status][0], labels[status][0]


async def test_units_list_only_available_is_checked() -> None:
    """✅ marks only AVAILABLE units; an unavailable one never carries it."""
    env = await _open_units_list()
    labels = _unit_labels(env)
    assert "✅" in labels["AVAILABLE"][0]
    for status, buttons in labels.items():
        if status != "AVAILABLE":
            for button in buttons:
                assert "✅" not in button, button


# --- C. a finite product without units -------------------------------------------------


async def test_card_stock_finite_product_without_units() -> None:
    env, product = _env()
    await _open_card(env, product)
    assert _stock_value(env.text()) == "0 / 0"
