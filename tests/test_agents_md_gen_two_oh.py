"""Guards for the folder loader used by the docs generator.

The loader must read both the legacy 1.x memory layout and the canonical 2.0
layout identically, so pin flags, creation stamps and other frontmatter fields
survive the format change; a machine-written root index file must never be
picked up as a memory, an index-named hand-written memory must still load, and
a memory whose access labels disagree with itself must be skipped rather than
silently half-read. The legacy output is pinned by a golden snapshot so it does
not drift while the newer layout is supported.
"""

from __future__ import annotations

from pathlib import Path

from memforge.cli.agents_md_gen import load_memory_folder
from tests._two_oh import make_pair


def _summary(entries):
    return {
        e.path.name: (e.name, e.description, e.type, e.sensitivity, e.created, e.pinned)
        for e in entries
    }


def test_two_oh_matches_one_x(tmp_path: Path) -> None:
    """A canonical 2.0 folder must load exactly like the same 1.x folder."""
    pair = make_pair(tmp_path)
    entries1 = load_memory_folder(pair.one)
    entries2 = load_memory_folder(pair.two)
    assert set(_summary(entries1)) == {
        "decision_a.md",
        "decision_b.md",
        "detail_c.md",
        "restricted_d.md",
        "access_e.md",
    }
    assert _summary(entries1) == _summary(entries2)


def test_two_oh_keeps_pinned_and_created(tmp_path: Path) -> None:
    """The 2.0 reader must not drop pin flags or creation stamps."""
    pair = make_pair(tmp_path)
    entry = next(e for e in load_memory_folder(pair.two) if e.path.name == "decision_a.md")
    assert entry.pinned is True
    assert entry.created == "2026-01-01"
    assert entry.name == "Alpha"


def test_two_oh_generated_index_is_not_a_memory(tmp_path: Path) -> None:
    """A generated root index file must not be loaded as a memory."""
    pair = make_pair(tmp_path)
    entries = load_memory_folder(pair.two)
    assert not any(e.path.name == "index.md" for e in entries)


def test_one_x_memory_named_index_is_kept(tmp_path: Path) -> None:
    """A hand-written 1.x memory that happens to be named like the index loads."""
    text = "---\nname: Idx\ndescription: d\ntype: reference\n---\nbody\n"
    (tmp_path / "index.md").write_text(text, encoding="utf-8")
    entries = load_memory_folder(tmp_path)
    assert any(e.path.name == "index.md" for e in entries)


def test_access_conflict_memory_is_left_out(tmp_path: Path) -> None:
    """A 2.0 memory with conflicting access labels is unreadable and skipped."""
    pair = make_pair(tmp_path)
    text = (
        "---\n"
        'type: project\n'
        'title: "Epsilon"\n'
        'description: "Epsilon labelled."\n'
        "status: stable\n"
        "sensitivity: internal\n"
        "access: team-x\n"
        "x-memforge-name: Epsilon\n"
        "x-memforge-uid: u-e\n"
        "x-memforge-tier: index\n"
        "x-memforge-owner: team\n"
        'x-memforge-created: "2026-01-01"\n'
        "x-memforge-status: active\n"
        "x-memforge-sensitivity: internal\n"
        "x-memforge-access: team-y\n"
        "---\n"
        "Labelled.\n"
    )
    (pair.two / "access_e.md").write_text(text, encoding="utf-8")
    names = {e.path.name for e in load_memory_folder(pair.two)}
    assert "access_e.md" not in names
    assert names == {
        "decision_a.md",
        "decision_b.md",
        "detail_c.md",
        "restricted_d.md",
    }


def test_one_x_output_unchanged(tmp_path: Path) -> None:
    """The legacy reader's names and pin selection must not drift."""
    pair = make_pair(tmp_path)
    entries = load_memory_folder(pair.one)
    assert sorted(e.name for e in entries) == ["Alpha", "Beta", "Delta", "Epsilon", "Gamma"]
    assert [e.name for e in entries if e.pinned] == ["Alpha"]