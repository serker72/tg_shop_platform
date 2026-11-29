"""Pure customer language resolution (task 12, R-II.10).

Chain: exact match -> primary subtag (``pt-br`` -> ``pt``) -> tenant default -> global
default (``Language.is_default``) -> :data:`DEFAULT_LANGUAGE_CODE`. Every candidate is
checked against the live languages only (``is_active AND NOT is_deleted``); the caller
loads them, so the resolver is unit-testable without a database.
"""

from __future__ import annotations

from collections.abc import Collection

from app.modules.iam.models import DEFAULT_LANGUAGE_CODE

__all__ = ["resolve_language"]


def resolve_language(
    user_code: str | None,
    tenant_default: str | None,
    *,
    active_codes: Collection[str],
    global_default: str | None = None,
) -> str:
    """Resolve the UI language of a customer.

    ``user_code`` is the stored ``customers.language_code`` or the Telegram
    ``language_code`` (case/whitespace are normalised); ``tenant_default`` is
    ``tenant_settings.default_language_code``; ``active_codes`` are the codes of the live
    languages; ``global_default`` is the code of the live ``Language.is_default`` row.
    A dead/unknown candidate is skipped; the last resort is :data:`DEFAULT_LANGUAGE_CODE`.
    """
    code = user_code.strip().lower() if user_code else None
    if code:
        if code in active_codes:
            return code
        primary = code.split("-", 1)[0]
        if primary in active_codes:
            return primary
    for candidate in (tenant_default, global_default):
        if candidate and candidate in active_codes:
            return candidate
    return DEFAULT_LANGUAGE_CODE
