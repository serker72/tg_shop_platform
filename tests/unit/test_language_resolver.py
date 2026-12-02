"""Customer language resolver: every branch of the fallback chain (task 12)."""

from __future__ import annotations

import pytest

from app.modules.iam.language_resolver import resolve_language
from app.modules.iam.models import DEFAULT_LANGUAGE_CODE

pytestmark = pytest.mark.req("R-II.10")

ACTIVE = frozenset({"ru", "en", "lv"})


def test_exact_match() -> None:
    assert resolve_language("en", None, active_codes=ACTIVE) == "en"


def test_normalises_case_and_whitespace() -> None:
    assert resolve_language(" EN ", None, active_codes=ACTIVE) == "en"


def test_primary_subtag() -> None:
    assert resolve_language("pt-br", None, active_codes={"ru", "pt"}) == "pt"


def test_exact_match_beats_primary_subtag() -> None:
    assert resolve_language("pt-br", None, active_codes={"pt", "pt-br"}) == "pt-br"


def test_tenant_default() -> None:
    assert resolve_language("de", "lv", active_codes=ACTIVE) == "lv"


def test_tenant_default_beats_global_default() -> None:
    assert resolve_language(None, "lv", active_codes=ACTIVE, global_default="en") == "lv"


def test_global_default() -> None:
    assert resolve_language(None, None, active_codes=ACTIVE, global_default="en") == "en"


def test_fallback_constant() -> None:
    assert DEFAULT_LANGUAGE_CODE == "ru"
    assert resolve_language(None, None, active_codes={"en"}) == DEFAULT_LANGUAGE_CODE


def test_dead_user_language_is_ignored() -> None:
    assert resolve_language("de", None, active_codes=ACTIVE, global_default="en") == "en"


def test_dead_subtag_falls_through_to_tenant_default() -> None:
    assert resolve_language("en-gb", "lv", active_codes={"ru", "lv"}) == "lv"


def test_dead_tenant_default_is_ignored() -> None:
    assert resolve_language(None, "de", active_codes=ACTIVE, global_default="lv") == "lv"


def test_dead_global_default_is_ignored() -> None:
    assert resolve_language(None, None, active_codes={"ru"}, global_default="en") == "ru"


def test_empty_live_set_falls_back_to_constant() -> None:
    assert resolve_language("en", "lv", active_codes=set(), global_default="en") == "ru"
