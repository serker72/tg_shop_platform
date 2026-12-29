"""Client catalog search query (task-01h) - shared between the storefront service
(the SQL predicate) and the client bot (parsing of the typed line).

The client types one line; it is a substring of the product name/description and/or a
price in the shop currency:

* ``iphone``                                  -> text only
* ``100`` / ``100,50``                        -> exact price
* ``100-500`` / ``100-`` / ``от 100`` / ``до 500`` / ``от 100 до 500`` -> inclusive range
* ``iphone 100-500``                          -> text AND price

An ill-formed price (``500-100``, ``abc-def``, ``1O0``, ``-500``, a bare «от», two bare
numbers ``100 200``) is NOT an error: the whole input stays a text query, so the client
simply sees «Ничего не найдено.» instead of a parsing complaint. The decimal comma is
normalised to a dot.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

#: Longest accepted query; longer input is refused before any DB access.
MAX_SEARCH_QUERY_LEN: int = 64

_NUM = r"\d+(?:[.,]\d+)?"
_PRICE: re.Pattern[str] = re.compile(r"^\d+(?:[.,]\d+)?$")
_RANGE: re.Pattern[str] = re.compile(rf"^({_NUM})-({_NUM})?$")
_FROM_TO: re.Pattern[str] = re.compile(rf"^от\s+({_NUM})\s+до\s+({_NUM})$", re.IGNORECASE)
_FROM: re.Pattern[str] = re.compile(rf"^от\s+({_NUM})$", re.IGNORECASE)
_TO: re.Pattern[str] = re.compile(rf"^до\s+({_NUM})$", re.IGNORECASE)
_BARE_NUMBER: re.Pattern[str] = re.compile(r"^\d+(?:[.,]\d+)?$")


@dataclass(frozen=True, slots=True)
class CatalogQuery:
    """Parsed search query: ``text`` (a substring, case kept) and an inclusive price range."""

    text: str
    price_min: Decimal | None
    price_max: Decimal | None
    has_price: bool


def _dec(raw: str) -> Decimal:
    return Decimal(raw.replace(",", "."))


def parse_catalog_query(text: str) -> CatalogQuery:
    raw = (text or "").strip()
    if not raw:
        return CatalogQuery("", None, None, False)
    # multi-word ranges first (they are not token-wise parseable)
    if m := _FROM_TO.match(raw):
        low, high = _dec(m.group(1)), _dec(m.group(2))
        if low <= high:
            return CatalogQuery("", low, high, True)
    if m := _FROM.match(raw):
        return CatalogQuery("", _dec(m.group(1)), None, True)
    if m := _TO.match(raw):
        return CatalogQuery("", None, _dec(m.group(1)), True)
    words = raw.split()
    # two bare numbers without a range are ill-formed: the whole line stays a text query
    if sum(1 for w in words if _BARE_NUMBER.match(w)) > 1:
        return CatalogQuery(raw, None, None, False)
    price: tuple[Decimal | None, Decimal | None] | None = None
    text_parts: list[str] = []
    for word in words:
        if price is not None:
            text_parts.append(word)
            continue
        if _PRICE.match(word):
            price = (_dec(word), _dec(word))
            continue
        if m := _RANGE.match(word):
            low_bound: Decimal = _dec(m.group(1))
            high_bound: Decimal | None = _dec(m.group(2)) if m.group(2) else None
            if high_bound is None or low_bound <= high_bound:
                price = (low_bound, high_bound)
                continue
        text_parts.append(word)
    if price is None:
        return CatalogQuery(raw, None, None, False)
    return CatalogQuery(" ".join(text_parts), price[0], price[1], True)


__all__ = ["CatalogQuery", "MAX_SEARCH_QUERY_LEN", "parse_catalog_query"]
