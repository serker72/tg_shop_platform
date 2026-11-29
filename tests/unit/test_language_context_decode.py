"""Regression: _decode_context must reject malformed choices (task 13 fix-wave)."""

from __future__ import annotations

import json

import pytest

from app.modules.storefront.presentation.tg_client.router import _decode_context

pytestmark = pytest.mark.req("R-II.11")


def _raw(choices: object, generation: int = 7) -> bytes:
    return json.dumps({"g": generation, "choices": choices, "td": None, "gd": "ru"}).encode()


def test_valid_pairs_decode() -> None:
    ctx = _decode_context(_raw([["ru", "Russian"], ["en", "English"]]), 7)
    assert ctx is not None
    assert ctx.choices == (("ru", "Russian"), ("en", "English"))


@pytest.mark.parametrize(
    "choices",
    [
        "ab",  # bare JSON string must not be unpacked into ('a', 'b')
        ["ab"],  # list of 2-char strings must not be unpacked into pairs
        [["ru"]],  # pair of wrong length
        [["ru", "Russian", "extra"]],
        [[1, "Russian"]],  # non-str code
        [["ru", 2]],  # non-str name
        {"ru": "Russian"},  # dict, not a list/tuple
        42,
    ],
)
def test_malformed_choices_fall_back(choices: object) -> None:
    assert _decode_context(_raw(choices), 7) is None


def test_generation_mismatch_falls_back() -> None:
    assert _decode_context(_raw([["ru", "Russian"]], generation=7), 8) is None
