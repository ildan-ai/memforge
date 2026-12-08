"""Tests that CRLF-terminated .md files are accepted after LF normalisation.

A memory file or a root index.md that ends its lines with CRLF (a Windows
checkout under git autocrlf, or an editor) must be read like its LF twin.
``export.split_frontmatter`` checks ``text.startswith(frontmatter._OPEN)``
where ``_OPEN`` is ``"---\\n"``, so a text that starts ``---\\r\\n`` is
rejected before its LF-normalised copy is made.

These tests MUST FAIL on the current source and pass once
``split_frontmatter`` accepts ``---\\r\\n``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from memforge.cli import okf_check
from memforge.export import export_okf

from tests.export_support import build_store, mem, read_tree


# ---------------------------------------------------------------------------
# Helper: rewrite every *.md file under *folder* to CRLF line endings.
# ---------------------------------------------------------------------------


def _crlf(folder: Path) -> int:
    """Rewrite every ``*.md`` file under *folder* (recursive) to CRLF.

    First replace any ``\\r\\n`` with ``\\n`` so no pair is doubled, then
    replace every ``\\n`` with ``\\r\\n``.  Returns the number of files
    rewritten.
    """
    count = 0
    for path in sorted(folder.rglob("*.md")):
        data = path.read_bytes()
        data = data.replace(b"\r\n", b"\n")
        data = data.replace(b"\n", b"\r\n")
        path.write_bytes(data)
        count += 1
    return count


# ---------------------------------------------------------------------------
# test_export_reads_a_crlf_store
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("two_oh", [False, True])
def test_export_reads_a_crlf_store(
    tmp_path: Path, two_oh: bool
) -> None:
    """A store whose memory files use CRLF line endings is exported normally."""
    store = build_store(
        tmp_path / "store",
        {
            "a.md": mem(
                "mem-2026-01-01-alpha-note",
                sens="public",
            ),
            "b.md": mem(
                "mem-2026-01-02-beta-note",
                sens="public",
            ),
        },
        two_oh=two_oh,
    )
    n = _crlf(store)
    assert n >= 2, f"_crlf rewrote {n} files, expected at least 2"

    result = export_okf(store, tmp_path / "out")

    assert result.total == 2
    assert result.included == 2
    assert result.left_out == {}

    tree = read_tree(tmp_path / "out")
    assert "a.md" in tree
    assert "b.md" in tree


# ---------------------------------------------------------------------------
# test_export_still_leaves_out_a_file_with_no_closing_fence
# ---------------------------------------------------------------------------


def test_export_still_leaves_out_a_file_with_no_closing_fence(
    tmp_path: Path,
) -> None:
    """A CRLF memory whose frontmatter is never closed is left out."""
    store = tmp_path / "store"
    build_store(
        store,
        {
            "good.md": mem(
                "mem-2026-01-01-alpha-note",
                sens="public",
            ),
        },
    )
    # CRLF frontmatter that never closes (no trailing "---")
    bad = store / "bad.md"
    bad.write_bytes(
        b"---\r\n"
        b"name: x\r\n"
        b"uid: mem-2026-01-03-gamma-note\r\n"
    )

    result = export_okf(store, tmp_path / "out")

    assert result.included == 1
    assert result.left_out == {"bad_frontmatter": 1}


# ---------------------------------------------------------------------------
# test_export_still_leaves_out_a_bare_cr_fence
# ---------------------------------------------------------------------------


def test_export_still_leaves_out_a_bare_cr_fence(
    tmp_path: Path,
) -> None:
    """A file whose line endings are bare CR (old Mac style) is left out."""
    store = tmp_path / "store"
    build_store(
        store,
        {
            "good.md": mem(
                "mem-2026-01-01-alpha-note",
                sens="public",
            ),
        },
    )
    # Pure CR delimiters, no LF anywhere in the file.
    bad = store / "bad.md"
    bad.write_bytes(b"---\rname: x\r---\rbody\r")

    result = export_okf(store, tmp_path / "out")

    assert result.included == 1
    assert result.left_out == {"bad_frontmatter": 1}


# ---------------------------------------------------------------------------
# test_okf_check_accepts_a_crlf_export
# ---------------------------------------------------------------------------


def test_okf_check_accepts_a_crlf_export(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A clean export whose files are CRLF passes okf-check cleanly."""
    # Import the helper from the sibling test module.
    from tests.test_okf_check import _good_export

    out = _good_export(tmp_path)
    n = _crlf(out)
    assert n >= 2

    rc = okf_check.main([str(out)])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == "okf-check: ok (scope=export)\n"
    assert captured.err == ""


# ---------------------------------------------------------------------------
# test_okf_check_accepts_a_crlf_store_root_index
# ---------------------------------------------------------------------------


def test_okf_check_accepts_a_crlf_store_root_index(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A store whose root index.md uses CRLF is not rejected with
    ``okf_version_missing``, and both LF and CRLF versions give identical
    output.
    """
    # Build a 2.0 store with two public memories, then export to obtain a
    # well-formed root index.md.
    store = tmp_path / "store"
    build_store(
        store,
        {
            "a.md": mem(
                "mem-2026-01-01-alpha-note",
                sens="public",
            ),
            "b.md": mem(
                "mem-2026-01-02-beta-note",
                sens="public",
            ),
        },
        two_oh=True,
    )
    out = tmp_path / "out"
    export_okf(store, out)

    # Copy the exported root index.md into the store (the store has none).
    index_bytes = (out / "index.md").read_bytes()
    store_index = store / "index.md"
    store_index.write_bytes(index_bytes)

    # First run: LF version.
    okf_check.main([str(store)])
    out_lf = capsys.readouterr()

    # Convert ONLY the store's index.md to CRLF (not the other .md files).
    raw = store_index.read_bytes()
    raw = raw.replace(b"\r\n", b"\n")
    raw = raw.replace(b"\n", b"\r\n")
    store_index.write_bytes(raw)

    # Second run: CRLF version.
    okf_check.main([str(store)])
    out_crlf = capsys.readouterr()

    # The CRLF version must not report okf_version_missing.
    assert "okf_version_missing" not in out_crlf.out

    # Both outputs must be identical.
    assert out_lf.out == out_crlf.out
    assert out_lf.err == out_crlf.err