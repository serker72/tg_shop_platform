"""po/mo sync guard (task-01c cycle-2 gr.2; W4 p.10 — CI gate in ``make check``).

A ``#, fuzzy`` header made ``pybabel compile`` a silent no-op ("catalog is
marked as fuzzy, skipping"), leaving a stale 21-entry .mo while the .po had
706 entries. The runtime loads the .mo, so every committed .po change must be
compiled and committed together. ``make check`` runs this guard FIRST
(``i18n-check``) so a stale catalog fails before the full unit suite.
"""

from pathlib import Path

import pytest
from babel.messages.mofile import read_mo
from babel.messages.pofile import read_po

_LOCALES_DIR = Path(__file__).resolve().parents[2] / "app" / "locales"
_CATALOGS = sorted(_LOCALES_DIR.glob("*/LC_MESSAGES"))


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
