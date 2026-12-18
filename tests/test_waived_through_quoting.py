"""The baseline loader cannot see quotes, so the docs must not promise it can.

A full commit id that is not all digits reads as a string with or without
quotes, and the audit honors it either way. Only an all-digit id needs the
quotes (YAML reads it as a number). The DLP scan exempts the quoted form only,
which is the reason the docs ask for quotes.
"""

from __future__ import annotations

from pathlib import Path

from tests.test_audit_waiver import _load_waivers, _write_waivers

FULL = "24e1bfc8b68e496027b10765ef8206818d6d34c9"


def test_an_unquoted_full_commit_id_that_is_not_all_digits_is_honored(tmp_path: Path) -> None:
    _write_waivers(tmp_path, f"waived_through: {FULL}\n")

    assert _load_waivers(tmp_path).through == FULL


def test_an_uppercase_commit_id_is_honored_as_lowercase(tmp_path: Path) -> None:
    _write_waivers(tmp_path, f'waived_through: "{FULL.upper()}"\n')

    assert _load_waivers(tmp_path).through == FULL


def test_the_docs_do_not_say_an_unquoted_id_waives_nothing() -> None:
    root = Path(__file__).resolve().parent.parent
    for rel in ("docs/audit-every-commit.md", "spec/SPEC.md"):
        doc = root / rel
        if not doc.is_file():
            continue
        text = doc.read_text(encoding="utf-8")
        assert "is not in quotes" not in text, rel
