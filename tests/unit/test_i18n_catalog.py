"""po/mo sync guard (task-01c cycle-2 gr.2; W4 p.10 — CI gate in ``make check``).

A ``#, fuzzy`` header made ``pybabel compile`` a silent no-op ("catalog is
marked as fuzzy, skipping"), leaving a stale 21-entry .mo while the .po had
706 entries. The runtime loads the .mo, so every committed .po change must be
compiled and committed together. ``make check`` runs this guard FIRST
(``i18n-check``) so a stale catalog fails before the full unit suite.

ru catalog guard (fix-wave III, review): the catalog source language IS Russian, so the
ru catalog is an identity one — every ``msgstr`` is its ``msgid``. A ``msgstr`` starting
with ``msgid "`` is a corrupted entry (a sed / merge artefact) shown to the admin verbatim.
"""

from pathlib import Path
from typing import cast

import pytest
from babel.messages.mofile import read_mo
from babel.messages.pofile import read_po

_LOCALES_DIR = Path(__file__).resolve().parents[2] / "app" / "locales"
_CATALOGS = sorted(_LOCALES_DIR.glob("*/LC_MESSAGES"))
_RU_PO = _LOCALES_DIR / "ru" / "LC_MESSAGES" / "messages.po"


def test_catalogs_discovered() -> None:
    assert any((c / "messages.po").exists() for c in _CATALOGS), (
        "no .po catalogs found — the guard would silently pass"
    )


@pytest.mark.parametrize("catalog", _CATALOGS, ids=lambda p: p.parent.name)
def test_mo_matches_po(catalog: Path) -> None:
    with (catalog / "messages.po").open("rb") as f:
        po = read_po(f)
    mo_path = catalog / "messages.mo"
    assert mo_path.exists(), f"missing compiled catalog: {mo_path}"
    with mo_path.open("rb") as f:
        mo = read_mo(f)
    assert not po.fuzzy, "fuzzy header makes pybabel compile a silent no-op"
    po_entries = {m.id: m.string for m in po if isinstance(m.id, str) and m.id and m.string}
    mo_entries = {m.id: m.string for m in mo if isinstance(m.id, str) and m.id}
    assert len(mo_entries) >= len(po_entries)
    for msgid, msgstr in po_entries.items():
        assert mo_entries.get(msgid) == msgstr, f"stale .mo for {msgid!r}"


# --- ru catalog: the source strings are Russian ----------------------------------------------


def _ru_entries() -> list[tuple[int, str, str]]:
    """``(lineno, msgid, msgstr)`` of every singular entry of the ru catalog."""
    with _RU_PO.open("rb") as f:
        po = read_po(f)
    return [
        (cast(int, m.lineno), m.id, m.string)
        for m in po
        if isinstance(m.id, str) and m.id and isinstance(m.string, str) and m.string
    ]


def _entry_id(value: object) -> str:
    """``lineno-msgid[:50]`` of a parametrized entry (readable ids, no escaping blow-up)."""
    return str(value)[:50]


def test_ru_catalog_has_entries() -> None:
    assert len(_ru_entries()) > 0, "empty ru catalog — the identity guard would silently pass"


@pytest.mark.parametrize(
    ("lineno", "msgid", "msgstr"),
    _ru_entries(),
    ids=_entry_id,
)
def test_ru_catalog_msgstr_equals_msgid(lineno: int, msgid: str, msgstr: str) -> None:
    """The ru catalog is an identity one: msgstr == msgid, and the msgstr never starts with
    the ``msgid "`` keyword (a corrupted entry, shown to the admin verbatim)."""
    assert msgstr == msgid, f"ru messages.po line {lineno}: msgstr != msgid"
    assert not msgstr.startswith('msgid "'), f"ru messages.po line {lineno}: corrupted msgstr"
