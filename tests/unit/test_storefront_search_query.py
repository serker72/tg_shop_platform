"""task-01h Stage A: parsing of the client catalog search query.

Target module (Stage B): ``app/modules/storefront/presentation/tg_client/search.py`` with

* ``parse_catalog_query(text: str) -> CatalogQuery``
* ``CatalogQuery(text: str, price_min: Decimal | None, price_max: Decimal | None, has_price: bool)``

Rules fixed here:

* plain text -> a substring search (``text`` as typed, stripped; ``has_price=False``);
* a bare number -> an exact price (``price_min == price_max``);
* ``100-500`` / ``от 100`` / ``до 500`` / ``100-`` -> an inclusive range;
* text + price (``iphone 100-500``) combine (AND);
* a decimal comma is accepted (``100,50``) and normalised to a dot;
* an ill-formed price (letters, ``500-100``, ``abc-def``) is NOT an error: the whole input
  stays a text query (simple, consistent rule; the user sees «Ничего не найдено.» rather
  than a parsing complaint).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.modules.storefront.presentation.tg_client.search import (
    MAX_SEARCH_QUERY_LEN,
    CatalogQuery,
    parse_catalog_query,
)


def test_plain_text_is_a_substring_query() -> None:
    assert parse_catalog_query("iphone") == CatalogQuery("iphone", None, None, False)


def test_text_is_stripped_and_case_kept() -> None:
    q = parse_catalog_query("  СмартФон  ")
    assert q.text == "СмартФон" and not q.has_price


def test_bare_number_is_an_exact_price() -> None:
    q = parse_catalog_query("100")
    assert q == CatalogQuery("", Decimal("100"), Decimal("100"), True)


def test_dash_range_is_inclusive() -> None:
    q = parse_catalog_query("100-500")
    assert q == CatalogQuery("", Decimal("100"), Decimal("500"), True)


def test_open_ended_ranges() -> None:
    assert parse_catalog_query("от 100") == CatalogQuery("", Decimal("100"), None, True)
    assert parse_catalog_query("до 500") == CatalogQuery("", None, Decimal("500"), True)
    assert parse_catalog_query("100-") == CatalogQuery("", Decimal("100"), None, True)


def test_text_and_price_combine() -> None:
    q = parse_catalog_query("iphone 100-500")
    assert q == CatalogQuery("iphone", Decimal("100"), Decimal("500"), True)


def test_decimal_comma_is_normalised() -> None:
    q = parse_catalog_query("100,50")
    assert q == CatalogQuery("", Decimal("100.50"), Decimal("100.50"), True)


@pytest.mark.parametrize(
    "raw",
    ["abc", "iphone", "500-100", "abc-def", "цена сто", "1O0", "-500", "от", "до"],
)
def test_ill_formed_price_falls_back_to_text(raw: str) -> None:
    """Anything that is not a clear price keeps the whole input as a text query."""
    q = parse_catalog_query(raw)
    assert q.text == raw.strip() and q.price_min is None and q.price_max is None
    assert q.has_price is False


def test_empty_input_is_an_empty_query() -> None:
    assert parse_catalog_query("") == CatalogQuery("", None, None, False)
    assert parse_catalog_query("   ") == CatalogQuery("", None, None, False)


# --- task-01h Stage E (review 4A) -----------------------------------------------------------


def test_from_x_to_y_is_an_inclusive_range() -> None:
    q = parse_catalog_query("от 100 до 500")
    assert q == CatalogQuery("", Decimal("100"), Decimal("500"), True)


def test_reversed_from_x_to_y_stays_text() -> None:
    q = parse_catalog_query("от 500 до 100")
    assert q.text == "от 500 до 100" and not q.has_price


def test_two_bare_numbers_are_not_a_price() -> None:
    """``100 200`` is ill-formed: the whole line stays a text query."""
    for raw in ("100 200", "iphone 100 200"):
        q = parse_catalog_query(raw)
        assert q.text == raw and q.price_min is None and q.price_max is None
        assert q.has_price is False


def test_max_search_query_len_is_64() -> None:
    assert MAX_SEARCH_QUERY_LEN == 64
