"""``result`` values of the click log that the «Логи» window can filter by.

The values are literals on purpose: ``captcha`` and ``maintenance`` are written by the storefront
and the click-log middleware of other modules, and ``logging`` must not import them. A unit test
keeps :data:`RESULT_VALUES` in sync with those constants.
"""

from typing import Final

__all__ = [
    "RESULT_ANY",
    "RESULT_CHOICES",
    "RESULT_ICONS",
    "RESULT_NONE",
    "RESULT_VALUES",
    "result_label",
]

#: Icon of a result value in the log line, the filter label and the filter buttons (one source).
RESULT_ICONS: Final = {
    "success": "✅",
    "captcha": "⚠",
    "maintenance": "⚠",
    "muted": "🚫",
    "rate_limited": "⏳",
}

#: Exact ``user_activity.result`` values offered as filter buttons: ``success`` is written by
#: the purchase activity (orders/service.py), ``captcha``/``maintenance``/``muted``/
#: ``rate_limited`` by the click log / storefront middlewares.
RESULT_VALUES: Final = ("success", "captcha", "maintenance", "muted", "rate_limited")
#: ``dialog_data["result"]`` sentinels of the filter editor: any non-empty / empty ``result``.
RESULT_ANY: Final = "any"
RESULT_NONE: Final = "none"


def result_label(value: str) -> str:
    """``<icon> <value>`` of a result (``✅ success``, ``⚠ captcha``); unknown values get ``⚠``."""
    return f"{RESULT_ICONS.get(value, '⚠')} {value}"


#: Everything the editor may store in ``dialog_data["result"]``.
RESULT_CHOICES: Final = frozenset({RESULT_ANY, RESULT_NONE, *RESULT_VALUES})
