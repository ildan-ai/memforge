"""Tests for the deep audit's handling of canonical 2.0 folders."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from memforge.cli.audit_deep import audit, discover_files
from tests._two_oh import make_pair


def _copy(src: Path, tmp_path: Path, name: str) -> Path:
    dst = tmp_path / name
    shutil.copytree(src, dst)
    return dst


def _edit(folder: Path, rel: str, old: str, new: str) -> None:
    text = (folder / rel).read_text(encoding="utf-8")
    assert old in text
    (folder / rel).write_text(text.replace(old, new), encoding="utf-8")


def test_two_oh_uid_cross_references_are_checked(tmp_path: Path) -> None:
    """A mem:uid link to an unknown UID is a broken-link violation in a 2.0
    folder, exactly as in 1.x, and an untouched 2.0 folder audits the same as
    its 1.x counterpart (the rollup README finding included)."""
    pair = make_pair(tmp_path)

    two = _copy(pair.two, tmp_path, "broken_two")
    _edit(two, "detail_c.md", "mem:u-a", "mem:u-missing")
    assert any(
        "broken mem:uid link 'mem:u-missing'" in v for v in audit(two, {}, 90)
    )

    one = _copy(pair.one, tmp_path, "broken_one")
    _edit(one, "detail_c.md", "mem:u-a", "mem:u-missing")
    assert any(
        "broken mem:uid link 'mem:u-missing'" in v for v in audit(one, {}, 90)
    )

    # Do not assume emptiness: topic/README.md has no last_reviewed.
    assert audit(pair.two, {}, 90) == audit(pair.one, {}, 90)


def test_two_oh_uid_collision_is_found(tmp_path: Path) -> None:
    """A 2.0 x-memforge-uid duplicated across two memories is reported as a
    UID collision; the uid must not be invisible to the audit."""
    pair = make_pair(tmp_path)
    folder = _copy(pair.two, tmp_path, "collision")
    _edit(folder, "detail_c.md", "x-memforge-uid: u-c", "x-memforge-uid: u-a")

    assert any(
        v.startswith("UID collision 'u-a'") for v in audit(folder, {}, 90)
    )


def test_two_oh_superseded_by_unknown_uid(tmp_path: Path) -> None:
    """A 2.0 x-memforge-superseded-by pointing at a UID that exists nowhere is
    an unknown-UID reference violation."""
    pair = make_pair(tmp_path)
    folder = _copy(pair.two, tmp_path, "badref")
    _edit(
        folder,
        "decision_b.md",
        "x-memforge-superseded-by: [u-a]",
        "x-memforge-superseded-by: [u-nope]",
    )

    assert any(
        "decision_b.md: superseded_by references unknown UID 'u-nope'" in v
        for v in audit(folder, {}, 90)
    )


def test_two_oh_generated_index_and_archive_not_audited(tmp_path: Path) -> None:
    """Generated index.md files and the .archive/ subtree are invisible to the
    audit of a 2.0 folder, leaving the same rel set as the 1.x folder."""
    pair = make_pair(tmp_path)

    rels = [rec.rel for rec in discover_files(pair.two)]
    assert "index.md" not in rels
    assert "topic/index.md" not in rels
    assert not any(rel.startswith(".archive/") for rel in rels)

    assert {rec.rel for rec in discover_files(pair.two)} == {
        rec.rel for rec in discover_files(pair.one)
    }


def test_one_x_audit_unchanged(tmp_path: Path) -> None:
    """The audit of a 1.x folder is deterministic and returns plain strings,
    and a broken mem:uid link there still yields the golden violation."""
    pair = make_pair(tmp_path)

    first = audit(pair.one, {}, 90)
    assert first == audit(pair.one, {}, 90)
    assert isinstance(first, list)
    assert all(isinstance(v, str) for v in first)

    folder = _copy(pair.one, tmp_path, "golden")
    _edit(folder, "detail_c.md", "mem:u-a", "mem:u-missing")
    assert any(
        "broken mem:uid link 'mem:u-missing'" in v for v in audit(folder, {}, 90)
    )


def test_one_x_memory_named_index_is_kept(tmp_path: Path) -> None:
    """A 1.x folder holds no generated indexes, so a memory file named
    index.md there is a discovered memory, not a generated file to skip."""
    folder = tmp_path / "plain"
    folder.mkdir()
    (folder / "index.md").write_text(
        "---\nname: Idx\nuid: u-idx\ndescription: d\ntype: reference\n---\nbody\n",
        encoding="utf-8",
    )

    assert "index.md" in [rec.rel for rec in discover_files(folder)]


def test_two_oh_access_conflict_is_reported_not_silently_skipped(tmp_path: Path) -> None:
    """A 2.0 memory whose bare and prefixed access labels disagree is not
    audited as a memory, and the audit says so instead of reporting clean."""
    pair = make_pair(tmp_path)
    folder = _copy(pair.two, tmp_path, "conflict")
    text = (folder / "access_e.md").read_text(encoding="utf-8")
    text, n_bare = re.subn(r"(?m)^access:.*$", "access: team-x", text)
    text, n_prefixed = re.subn(
        r"(?m)^x-memforge-access:.*$", "x-memforge-access: team-y", text
    )
    assert n_bare == 1
    assert n_prefixed == 1
    (folder / "access_e.md").write_text(text, encoding="utf-8")

    violations = audit(folder, {}, 90)
    assert "access_e.md: conflicting access labels; file not audited" in violations
    assert "access_e.md" not in [rec.rel for rec in discover_files(folder)]