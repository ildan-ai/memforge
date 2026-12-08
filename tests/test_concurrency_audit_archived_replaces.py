"""Tier 1 treats a replaces target held in an archive folder as present, never as live."""

from __future__ import annotations

import os

import pytest

from memforge.cli._concurrency_audit import (
    collect_archived_uids,
    collect_state,
    run_concurrency_audit,
)


def _mem(uid, topic, status, extra=""):
    return (
        "---\nname: "
        + uid
        + "\ndescription: fixture\ntype: feedback\nuid: "
        + uid
        + "\ndecision_topic: "
        + topic
        + "\nstatus: "
        + status
        + "\n"
        + extra
        + "---\n\nBody.\n"
    ).encode("utf-8")


def _store(tmp_path, archive_dir):
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - mem-loser\n")
    )
    adir = store / archive_dir
    adir.mkdir()
    (adir / "loser.md").write_bytes(
        _mem("mem-loser", "t", "superseded", "superseded_by:\n  - mem-winner\n")
    )
    return store


def _dangling(store):
    blockers, _, _ = run_concurrency_audit(store, skip_tier2=True)
    return [m for _, m in blockers if "dangling" in m]


def test_archived_loser_is_not_dangling(tmp_path):
    """A replaces target held in archive/ counts as found and is not dangling."""
    store = _store(tmp_path, "archive")
    assert _dangling(store) == []
    blockers, _, _ = run_concurrency_audit(store, skip_tier2=True)
    assert blockers == []


def test_dot_archived_loser_is_not_dangling(tmp_path):
    """A replaces target held in .archive/ counts as found and is not dangling."""
    store = _store(tmp_path, ".archive")
    assert _dangling(store) == []
    blockers, _, _ = run_concurrency_audit(store, skip_tier2=True)
    assert blockers == []


def test_uid_found_nowhere_is_dangling(tmp_path):
    """A replaces target with no live or archived file is reported as dangling."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - mem-loser\n")
    )
    dangling = _dangling(store)
    assert len(dangling) == 1
    assert "mem-loser" in dangling[0]


def test_cross_topic_replaces_to_archived_memory_still_blocks(tmp_path):
    """A cross topic replaces target held in archive/ is found but still blocks."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - mem-loser\n")
    )
    adir = store / "archive"
    adir.mkdir()
    (adir / "loser.md").write_bytes(
        _mem("mem-loser", "other", "superseded", "superseded_by:\n  - mem-winner\n")
    )
    blockers, _, _ = run_concurrency_audit(store, skip_tier2=True)
    assert any("cross-topic replaces forbidden" in m for _, m in blockers)
    assert _dangling(store) == []


def test_malformed_archived_file_is_dangling_not_a_crash(tmp_path):
    """An unreadable or unparsable archived file yields dangling, not a crash."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - mem-loser\n")
    )
    adir = store / "archive"
    adir.mkdir()
    (adir / "loser.md").write_bytes(b"---\nuid: [unclosed\n  : : :\n---\n")
    (adir / "binary.md").write_bytes(b"---\nuid: mem-loser\n\xff\xfe\n---\n")
    dangling = _dangling(store)
    assert len(dangling) == 1
    assert "mem-loser" in dangling[0]
    assert collect_archived_uids(store) == {}


def test_symlinked_archive_entry_outside_store_is_not_followed(tmp_path):
    """Symlinks inside archive folders are never followed, so their uids are not found."""
    if not hasattr(os, "symlink"):
        pytest.skip("cannot create symlinks here")
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - mem-loser\n")
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "loser.md").write_bytes(
        _mem("mem-loser", "t", "superseded", "superseded_by:\n  - mem-winner\n")
    )
    adir = store / "archive"
    adir.mkdir()
    try:
        os.symlink(outside / "loser.md", store / "archive" / "loser.md")
        os.symlink(outside, store / ".archive", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    assert collect_archived_uids(store) == {}
    dangling = _dangling(store)
    assert len(dangling) == 1
    assert "mem-loser" in dangling[0]


def test_archived_members_never_join_live_groups(tmp_path):
    """Archived memories appear in the archived uid map, never in live groups."""
    store = _store(tmp_path, "archive")
    groups, by_uid = collect_state(store)
    assert set(by_uid) == {"mem-winner"}
    assert len(groups["t"]) == 1
    assert set(collect_archived_uids(store)) == {"mem-loser"}


def test_hostile_archived_frontmatter_is_skipped_not_a_crash(tmp_path):
    """Oversized, over-nested and alias-expanding archived YAML is skipped without error."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - mem-loser\n")
    )
    adir = store / "archive"
    adir.mkdir()
    (adir / "huge.md").write_bytes(b"---\nuid: mem-loser\nk: " + b"a" * 3_000_000 + b"\n---\n")
    (adir / "deep.md").write_bytes(b"---\nuid: mem-loser\nk: " + b"[" * 5000 + b"]" * 5000 + b"\n---\n")
    alias = b"---\nuid: mem-loser\na: &a [1,2,3,4,5,6,7,8,9]\n"
    for prev, name in (("a", "b"), ("b", "c"), ("c", "d"), ("d", "e"), ("e", "f")):
        alias += (name.encode() + b": &" + name.encode() + b" [" + b",".join([b"*" + prev.encode()] * 9) + b"]\n")
    (adir / "alias.md").write_bytes(alias + b"---\n")
    assert collect_archived_uids(store) == {}
    dangling = _dangling(store)
    assert len(dangling) == 1
    assert "mem-loser" in dangling[0]


def test_archived_uid_claimed_under_two_topics_is_not_trusted(tmp_path):
    """A uid held by archived files of different topics is treated as not found."""
    store = _store(tmp_path, "archive")
    (store / "archive" / "other.md").write_bytes(
        _mem("mem-loser", "other", "superseded", "superseded_by:\n  - mem-winner\n")
    )
    assert "mem-loser" not in collect_archived_uids(store)
    dangling = _dangling(store)
    assert len(dangling) == 1
    assert "mem-loser" in dangling[0]
