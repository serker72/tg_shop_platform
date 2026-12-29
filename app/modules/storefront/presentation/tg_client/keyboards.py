"""Inline keyboards of the client bot (greeting, language choice, timezone profile)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.i18n import gettext as _
from app.shared_kernel.timezones import TIMEZONE_PRESETS

__all__ = [
    "LANG_CALLBACK_PREFIX",
    "PROFILE_BACK_CALLBACK",
    "PROFILE_CALLBACK",
    "PROFILE_LANG_CALLBACK",
    "PROFILE_LANG_SET_PREFIX",
    "PROFILE_TZ_CALLBACK",
    "SF_BUY_OK_PREFIX",
    "SF_BUY_PREFIX",
    "SF_BUY_QTY_PREFIX",
    "SF_CATEGORY_PREFIX",
    "SF_MAILING_BACK_CALLBACK",
    "SF_MAILING_CATEGORY_PREFIX",
    "SF_MAILING_PRODUCT_PREFIX",
    "SF_MAILING_SUBCATEGORY_PREFIX",
    "SF_PRODUCT_PREFIX",
    "SF_SECTIONS_CALLBACK",
    "SF_SECTIONS_PAGE_PREFIX",
    "SF_SECTION_PREFIX",
    "SF_SUBCATEGORY_PREFIX",
    "SF_TOPUP_CALLBACK",
    "SF_TOPUP_FROM_PRODUCT_PREFIX",
    "TZ_CALLBACK_PREFIX",
    "greeting_keyboard",
    "language_keyboard",
    "profile_keyboard",
    "profile_language_keyboard",
    "timezone_keyboard",
    "welcome_keyboard",
]

#: Callback-data prefix of a language choice button (``lang:<code>``).
LANG_CALLBACK_PREFIX: Final = "lang:"
#: Callback data of the profile button under the greeting (task 12a).
PROFILE_CALLBACK: Final = "profile:open"
#: Callback data of the back-to-greeting button of the profile screen.
PROFILE_BACK_CALLBACK: Final = "profile:back"
#: Callback-data prefix of a timezone preset button (``tz:<IANA>``).
TZ_CALLBACK_PREFIX: Final = "tz:"
#: Callback data of the profile "language" button (round 3: change via Profile).
PROFILE_LANG_CALLBACK: Final = "profile:lang"
#: Callback-data prefix of a language choice on the profile screen (``profile:lang:<code>``).
PROFILE_LANG_SET_PREFIX: Final = "profile:lang:"
#: Callback data of the profile "timezone" button (round 4: two-button profile).
PROFILE_TZ_CALLBACK: Final = "profile:tz"

# --- catalog storefront (task-07): prefixes of the catalog router screens -----------------
#: Callback data of the catalog root (sections, page 1); entry command is ``/catalog``.
SF_SECTIONS_CALLBACK: Final = "sf:open"
#: Callback-data prefix of a sections page (``sf:sec:<page>``, 1-based).
SF_SECTIONS_PAGE_PREFIX: Final = "sf:sec:"
#: Callback-data prefix of a section -> categories screen (``sf:s:<section_hex>:<page>``).
SF_SECTION_PREFIX: Final = "sf:s:"
#: Callback-data prefix of a category -> subcategories screen (``sf:c:<category_hex>:<page>``).
SF_CATEGORY_PREFIX: Final = "sf:c:"
#: Callback-data prefix of a subcategory -> products screen (``sf:sub:<subcategory_hex>:<page>``).
SF_SUBCATEGORY_PREFIX: Final = "sf:sub:"
#: Callback-data prefix of a product card (``sf:p:<placement_hex>``).
SF_PRODUCT_PREFIX: Final = "sf:p:"
#: Callback-data prefix of the mailing product entry (``sf:mp:<product_hex>``, task-10):
#: resolves the FIRST live placement at press time (sort_order, created_at, id).
SF_MAILING_PRODUCT_PREFIX: Final = "sf:mp:"
#: Callback-data prefix of a mailing category entry (``sf:mc:<category_hex>:<page>``, F19 R29):
#: the storefront screen is sent as a NEW message; the mailing is never edited.
SF_MAILING_CATEGORY_PREFIX: Final = "sf:mc:"
#: Callback-data prefix of a mailing subcategory entry (``sf:ms:<sub_hex>:<page>``, F19 R29).
SF_MAILING_SUBCATEGORY_PREFIX: Final = "sf:ms:"
#: Callback data of «Назад» on a screen opened from a mailing (F19 R29): the screen
#: message is removed, the untouched mailing message becomes the last one again.
SF_MAILING_BACK_CALLBACK: Final = "sf:mb"
#: Callback-data prefix of the buy entry (``sf:buy:<placement_hex>``) - task-08.
SF_BUY_PREFIX: Final = "sf:buy:"
#: Callback-data prefix of the quantity choice (``sf:buyq:<placement_hex>:<qty>``).
SF_BUY_QTY_PREFIX: Final = "sf:buyq:"
#: Callback-data prefix of the purchase confirmation (``sf:buyok:<placement_hex>:<qty>``).
SF_BUY_OK_PREFIX: Final = "sf:buyok:"
#: Callback data of the «Пополнить баланс» stub - task-09 point.
SF_TOPUP_CALLBACK: Final = "sf:topup"

# task-01h: the catalog search («🔎 Поиск» -> FSM input -> results page -> «Очистить поиск»)
SF_SEARCH_CALLBACK: Final = "sf:search"
SF_SEARCH_CLEAR_CALLBACK: Final = "sf:search:clear"
#: FSM-data key of the active search filter (the raw stripped line; ``None`` = no filter).
SEARCH_QUERY_KEY: Final = "catalog_query_text"
#: Callback-data prefix of «Пополнить баланс» on a product card
#: (``sf:topup:p:<placement_hex>``, 43 bytes): B2 - «Назад» of the top-up window
#: returns to that card (``sf:p:<placement_hex>``).
SF_TOPUP_FROM_PRODUCT_PREFIX: Final = "sf:topup:p:"


def language_keyboard(languages: Sequence[tuple[str, str]]) -> InlineKeyboardMarkup:
    """One button per live language: ``(code, name)`` pairs, name as the button text."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=name, callback_data=f"{LANG_CALLBACK_PREFIX}{code}")]
            for code, name in languages
        ]
    )


def greeting_keyboard(languages: Sequence[tuple[str, str]]) -> InlineKeyboardMarkup:
    """Language rows + catalog/profile rows under the greeting (task-07 follow-up)."""
    keyboard = language_keyboard(languages)
    keyboard.inline_keyboard.append(
        [InlineKeyboardButton(text=_("Каталог"), callback_data=SF_SECTIONS_CALLBACK)]
    )
    keyboard.inline_keyboard.append(
        [InlineKeyboardButton(text=_("Профиль"), callback_data=PROFILE_CALLBACK)]
    )
    return keyboard


def welcome_keyboard() -> InlineKeyboardMarkup:
    """Greeting of a customer with a stored language: catalog + profile, no language list.

    The catalog button is always shown (the profile-button precedent): the storefront
    gate is enforced server-side by the ``sf:open`` handler, never by hiding alone.
    """
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=_("Каталог"), callback_data=SF_SECTIONS_CALLBACK)],
            [InlineKeyboardButton(text=_("Профиль"), callback_data=PROFILE_CALLBACK)],
        ]
    )


def profile_keyboard() -> InlineKeyboardMarkup:
    """Round 4: the profile screen offers «Язык» and «Часовой пояс» + back to the greeting."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            # F18: the balance is the first text line - the top-up button sits under it;
            # the click-log middleware records ``sf:topup`` like any other callback.
            [InlineKeyboardButton(text=_("Пополнить баланс"), callback_data=SF_TOPUP_CALLBACK)],
            [InlineKeyboardButton(text=_("Язык"), callback_data=PROFILE_LANG_CALLBACK)],
            [InlineKeyboardButton(text=_("Часовой пояс"), callback_data=PROFILE_TZ_CALLBACK)],
            [InlineKeyboardButton(text=_("Назад"), callback_data=PROFILE_BACK_CALLBACK)],
        ]
    )


def timezone_keyboard() -> InlineKeyboardMarkup:
    """Whitelisted IANA presets (no manual input, decision of task 12a) + back to profile."""
    rows = [
        [InlineKeyboardButton(text=zone, callback_data=f"{TZ_CALLBACK_PREFIX}{zone}")]
        for zone in TIMEZONE_PRESETS
    ]
    rows.append([InlineKeyboardButton(text=_("Назад"), callback_data=PROFILE_CALLBACK)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def profile_language_keyboard(languages: Sequence[tuple[str, str]]) -> InlineKeyboardMarkup:
    """Active languages of the profile language screen + back to the profile (round 3)."""
    rows = [
        [InlineKeyboardButton(text=name, callback_data=f"{PROFILE_LANG_SET_PREFIX}{code}")]
        for code, name in languages
    ]
    rows.append([InlineKeyboardButton(text=_("Назад"), callback_data=PROFILE_CALLBACK)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def search_clear_keyboard() -> InlineKeyboardMarkup:
    """task-01h: «Очистить поиск» row shown in the list header while a filter is active."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=_("Очистить поиск"), callback_data=SF_SEARCH_CLEAR_CALLBACK)]
        ]
    )
