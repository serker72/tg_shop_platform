"""po/mo sync guard (task-01c cycle-2 gr.2).

A ``#, fuzzy`` header made ``pybabel compile`` a silent no-op ("catalog is
marked as fuzzy, skipping"), leaving a stale 21-entry .mo while the .po had
706 entries. The runtime loads the .mo, so every committed .po change must be
compiled and committed together.
"""

from pathlib import Path

from babel.messages.mofile import read_mo
from babel.messages.pofile import read_po

_LOCALES = Path(__file__).resolve().parents[2] / "app" / "locales" / "ru" / "LC_MESSAGES"


def test_ru_mo_matches_po() -> None:
    with (_LOCALES / "messages.po").open("rb") as f:
        po = read_po(f)
    with (_LOCALES / "messages.mo").open("rb") as f:
        mo = read_mo(f)
    assert not po.fuzzy, "fuzzy header makes pybabel compile a silent no-op"
    po_entries = {m.id: m.string for m in po if isinstance(m.id, str) and m.id and m.string}
    mo_entries = {m.id: m.string for m in mo if isinstance(m.id, str) and m.id}
    assert len(mo_entries) >= len(po_entries)
    for msgid, msgstr in po_entries.items():
        assert mo_entries.get(msgid) == msgstr, f"stale .mo for {msgid!r}"
