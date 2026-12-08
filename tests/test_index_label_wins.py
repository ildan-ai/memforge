"""Tests: SPEC reader rule 3 (sensitivity label wins) in index listing.

When bare ``sensitivity`` and prefixed ``x-memforge-sensitivity`` differ, the
higher label under the tier order wins.  ``_is_listable_entry`` reads only the
bare key, so these tests FAIL on the current source and pass once the listing
uses the higher label through ``read_memory``'s rule-3 logic.

Each unit test uses a helper ``_listed(entries, ceiling="internal")`` that calls
``build_indexes(entries, ceiling=ceiling)["index.md"]``.  Every test also lists
a plain control memory ``ctl.md`` (name "Ctl", both labels "public") and asserts
it IS in the index so the test double-checks the build itself is functional.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from memforge.bundle_index import IndexEntry, build_indexes


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def entry(relpath: str, **fm) -> IndexEntry:
    """Shorthand to build an IndexEntry from keyword arguments."""
    return IndexEntry(relpath=relpath, frontmatter=fm)


def _listed(
    entries: list[IndexEntry], *, ceiling: str = "internal"
) -> str:
    """Run build_indexes with ``ceiling`` and return the root index.md text."""
    return build_indexes(entries, ceiling=ceiling)["index.md"]


def _control() -> IndexEntry:
    """A plain public memory that MUST appear in every index (positive signal)."""
    return entry(
        "ctl.md",
        name="Ctl",
        sensitivity="public",
        **{"x-memforge-sensitivity": "public"},
    )


# ---------------------------------------------------------------------------
# Unit tests: the higher sensitivity label wins between bare and prefixed
# ---------------------------------------------------------------------------


def test_prefixed_label_higher_than_bare_is_not_listed():
    """Bare ``sensitivity: public``, prefixed ``x-memforge-sensitivity: restricted``:
    the higher label (restricted) wins, so the memory is NOT listed at the
    default (internal) ceiling.
    """
    entries = [
        _control(),
        entry(
            "pub.md",
            name="Pub",
            sensitivity="public",
            **{"x-memforge-sensitivity": "restricted"},
        ),
    ]
    text = _listed(entries)
    assert "- [Ctl](ctl.md)" in text
    assert "[Pub]" not in text
    assert "pub.md" not in text


def test_bare_label_higher_than_prefixed_is_not_listed():
    """Bare ``sensitivity: restricted``, prefixed ``x-memforge-sensitivity: public``:
    the higher label (restricted) wins, so the memory is NOT listed at the
    default (internal) ceiling.
    """
    entries = [
        _control(),
        entry(
            "pub.md",
            name="Pub",
            sensitivity="restricted",
            **{"x-memforge-sensitivity": "public"},
        ),
    ]
    text = _listed(entries)
    assert "- [Ctl](ctl.md)" in text
    assert "[Pub]" not in text
    assert "pub.md" not in text


def test_equal_labels_are_listed():
    """Both bare and prefixed are ``public``: the memory IS listed."""
    entries = [
        _control(),
        entry(
            "pub.md",
            name="Pub",
            sensitivity="public",
            **{"x-memforge-sensitivity": "public"},
        ),
    ]
    text = _listed(entries)
    assert "- [Ctl](ctl.md)" in text
    assert "- [Pub](pub.md)" in text


def test_the_ceiling_still_admits_the_higher_label():
    """Bare ``public``, prefixed ``restricted``, ceiling ``restricted``: listed,
    because ``restricted <= restricted`` passes.
    """
    entries = [
        _control(),
        entry(
            "pub.md",
            name="Pub",
            sensitivity="public",
            **{"x-memforge-sensitivity": "restricted"},
        ),
    ]
    text = _listed(entries, ceiling="restricted")
    assert "- [Ctl](ctl.md)" in text
    assert "- [Pub](pub.md)" in text


def test_prefixed_only_label_over_the_ceiling_is_not_listed():
    """Only ``x-memforge-sensitivity: restricted`` (no bare key): the prefixed label is read, so the memory is over the default ceiling and not listed."""
    entries = [
        _control(),
        entry(
            "pub.md",
            name="Pub",
            **{"x-memforge-sensitivity": "restricted"},
        ),
    ]
    text = _listed(entries)
    assert "- [Ctl](ctl.md)" in text
    assert "[Pub]" not in text
    assert "pub.md" not in text


def test_an_unknown_label_never_beats_a_known_one():
    """Bare ``sensitivity: bogus`` (out-of-vocabulary, ranks -1), prefixed
    ``x-memforge-sensitivity: public`` (rank 0): the higher is ``public``, so
    the memory IS listed at the default ceiling.  An unknown label ranks lowest.
    """
    entries = [
        _control(),
        entry(
            "pub.md",
            name="Pub",
            sensitivity="bogus",
            **{"x-memforge-sensitivity": "public"},
        ),
    ]
    text = _listed(entries)
    assert "- [Ctl](ctl.md)" in text
    assert "- [Pub](pub.md)" in text


def test_privileged_beats_restricted_under_a_restricted_ceiling():
    """Bare ``sensitivity: restricted``, prefixed ``x-memforge-sensitivity: privileged``:
    the higher label (privileged) wins, so the memory is NOT listed even under
    a restricted ceiling (privileged > restricted).
    """
    entries = [
        _control(),
        entry(
            "pub.md",
            name="Pub",
            sensitivity="restricted",
            **{"x-memforge-sensitivity": "privileged"},
        ),
    ]
    text = _listed(entries, ceiling="restricted")
    assert "- [Ctl](ctl.md)" in text
    assert "[Pub]" not in text
    assert "pub.md" not in text


# ---------------------------------------------------------------------------
# Internal helper (reused from test_index_gen_okf_index.py)
# ---------------------------------------------------------------------------


def _run(folder, mode, capsys):
    from memforge.cli import index_gen

    capsys.readouterr()
    rc = index_gen.process(folder, mode)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_index_gen_leaves_a_tampered_label_out(tmp_path: Path, capsys):
    """End-to-end: a 2.0 memory whose ``x-memforge-sensitivity`` is edited to a
    higher label than its bare ``sensitivity`` is not listed in index.md after ``index_gen.process(folder, "write")``.

    Positive control: ``detail_c.md`` (bare ``internal``, prefixed ``internal``)
    is listed before the edit.  After editing the prefixed key to ``restricted``
    (keeping the bare ``internal``), the memory disappears from both indexes.
    """
    from tests._two_oh import make_pair

    pair = make_pair(tmp_path)
    two = pair.two

    capsys.readouterr()

    # --- Positive control: original detail_c.md is listed ---
    rc, _, _ = _run(two, "write", capsys)
    assert rc == 0

    root_index = (two / "index.md").read_text(encoding="utf-8")
    assert "[Gamma](detail_c.md)" in root_index

    # --- Tamper: raise x-memforge-sensitivity above bare ---
    detail_path = two / "detail_c.md"
    original_bytes = detail_path.read_bytes()

    # The bare key is ``sensitivity: internal``, the prefixed is
    # ``x-memforge-sensitivity: internal``.  Change the prefixed only.
    count = original_bytes.count(b"x-memforge-sensitivity: internal")
    assert count == 1, f"expected exactly one prefixed sensitivity line, found {count}"

    tampered = original_bytes.replace(
        b"x-memforge-sensitivity: internal",
        b"x-memforge-sensitivity: restricted",
    )
    # Verify the bare sensitivity is untouched.
    assert b"\nsensitivity: internal\n" in tampered
    assert b"\nsensitivity: restricted" not in tampered

    detail_path.write_bytes(tampered)

    # --- After write, Gamma must be gone from index and MEMORY.md ---
    rc, _, _ = _run(two, "write", capsys)
    assert rc == 0

    root_index = (two / "index.md").read_text(encoding="utf-8")
    assert "[Gamma](detail_c.md)" not in root_index
    assert "detail_c.md" not in root_index

    # Other memories are still listed.
    assert "[Alpha](decision_a.md)" in root_index