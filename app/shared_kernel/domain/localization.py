"""Localized JSONB content helper (milestone III contract, R-III.4).

Catalog texts are stored as JSONB ``{"<lang_code>": "<text>"}``. Reading always goes
through :func:`get_localized`; writing in III goes to the shop default language key
(``tenant_settings.default_language_code``). UI translations / auto-translation are IV
and require no schema change. This is content localization only - the gettext UI skeleton
(``app.core.i18n``) is a separate mechanism.
"""

from __future__ import annotations

__all__ = ["get_localized"]


def get_localized(data: dict[str, str] | None, lang: str, default_lang: str) -> str:
    """Return the text for ``lang``, falling back to the shop default, then to the
    first available value.

    Resolution: ``data.get(lang) or data.get(default_lang) or next(iter(data.values()), "")``.
    Empty values are treated as missing (``or`` semantics). ``None`` / empty dict -> ``""``.
    """
    if not data:
        return ""
    return data.get(lang) or data.get(default_lang) or next(iter(data.values()), "")
