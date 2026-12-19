"""Unit tests of ``get_localized`` (JSONB i18n content helper, R-III.4)."""

from __future__ import annotations

import pytest

from app.shared_kernel.domain.localization import get_localized

pytestmark = pytest.mark.req("R-III.4", "S-III.4")


def test_requested_language_wins() -> None:
    data = {"ru": "Товар", "en": "Product", "lv": "Prece"}
    assert get_localized(data, "en", "ru") == "Product"
    assert get_localized(data, "ru", "en") == "Товар"


def test_fallback_to_default_language() -> None:
    data = {"ru": "Товар", "en": "Product"}
    assert get_localized(data, "lv", "ru") == "Товар"
    assert get_localized(data, "de", "en") == "Product"


def test_fallback_to_first_available_value() -> None:
    data = {"lv": "Prece", "en": "Product"}
    assert get_localized(data, "de", "ru") == "Prece"


@pytest.mark.parametrize("data", [None, {}])
def test_empty_or_none_returns_empty_string(data: dict[str, str] | None) -> None:
    assert get_localized(data, "ru", "ru") == ""


def test_empty_values_are_treated_as_missing() -> None:
    # ``or`` semantics of the contract formula: an empty value falls through to the
    # default language, then to the first available value (which may itself be empty).
    assert get_localized({"ru": "", "en": "Product"}, "lv", "en") == "Product"
    assert get_localized({"en": "Product", "ru": ""}, "ru", "ru") == "Product"
    assert get_localized({"ru": "", "en": ""}, "ru", "en") == ""
    assert get_localized({"ru": "", "en": "Product"}, "ru", "ru") == ""
