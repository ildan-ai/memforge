"""Tests for memforge.bundle_write.recompute_group.

``recompute_group`` returns the writes that refresh the competing-claim
projection of every member of a topic and of the topics merged with it, after
the caller's own pending writes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from memforge import bundle_write as bw
from memforge import frontmatter
from memforge.bundle_write import recompute_group, writer_fm
from memforge.frontmatter import parse
from tests._two_oh import MEMORIES, make_alias_pair, make_pair


@pytest.fixture(autouse=True)
def _gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests exercise projection; the lock gate has its own test file."""
    monkeypatch.setattr(bw, "_require_held", lambda root: None)


# ---------------------------------------------------------------------------
# Local helpers
# ---------------------------------------------------------------------------


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _apply(writes: list[tuple[Path, str]]) -> None:
    for path, text in writes:
        _write(path, text)


def _live(name: str, uid: str, body_slug: str = "x") -> dict:
    return {
        "name": name,
        "uid": uid,
        "description": name + " claim.",
        "type": "feedback",
        "tier": "index",
        "status": "active",
        "decision_topic": "dt",
        "sensitivity": "internal",
        "owner": "team",
        "created": "2026-01-01",
        "tags": ["t"],
    }


def _two_oh_folder(tmp_path: Path, members: dict[str, tuple[dict, str]]) -> Path:
    folder = tmp_path / "store"
    _write(folder / ".memforge" / "config.yaml", 'spec_version: "2.0.0"\n')
    for rel, (fm, body) in members.items():
        _write(folder / rel, frontmatter.render(dict(fm), body))
    return folder


def _names(writes) -> list[str]:
    return [p.name for p, _ in writes]


# =========================================================================
# recompute_group
# =========================================================================


def test_alias_merged_group_projects_draft_on_both_topics(tmp_path: Path) -> None:
    al = make_alias_pair(tmp_path)
    writes = recompute_group(al, "ta", write_date=None)
    assert _names(writes) == ["topic_a.md", "topic_b.md"]
    for path, text in writes:
        fm, _ = parse(text)
        assert fm["status"] == "draft"
        assert fm["x-memforge-status"] == "active"
    _apply(writes)
    assert recompute_group(al, "ta", write_date=None) == []


def test_a_settled_group_and_unrelated_members_are_left_alone(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    assert recompute_group(pair.two, "dt", write_date=None) == []
    text = (pair.two / "detail_c.md").read_text(encoding="utf-8")
    assert "status: stable" in text
    _write(pair.two / "detail_c.md", text.replace("status: stable", "status: draft", 1))
    assert recompute_group(pair.two, "dt", write_date=None) == []


def test_resolve_style_pending_writes_settle_the_projection(tmp_path: Path) -> None:
    a = _live("Alpha", "u-a")
    b = _live("Beta", "u-b")
    folder = _two_oh_folder(tmp_path, {"a.md": (a, "Use alpha.\n"), "b.md": (b, "Use beta.\n")})

    writes = recompute_group(folder, "dt", write_date=None)
    assert _names(writes) == ["a.md", "b.md"]
    for _path, text in writes:
        fm, _ = parse(text)
        assert fm["status"] == "draft"
        assert fm["x-memforge-status"] == "active"
    _apply(writes)

    pending = {}
    for rel in ("a.md", "b.md"):
        text = (folder / rel).read_text(encoding="utf-8")
        fm, body = parse(text)
        pending[folder / rel] = (dict(writer_fm(fm)), body)
    wa = dict(pending[folder / "a.md"][0])
    wa["replaces"] = ["u-b"]
    wa["ever_multi_member"] = True
    wb = dict(pending[folder / "b.md"][0])
    wb["status"] = "superseded"
    wb["superseded_by"] = ["u-a"]
    wb["ever_multi_member"] = True
    pending = {folder / "a.md": (wa, pending[folder / "a.md"][1]), folder / "b.md": (wb, pending[folder / "b.md"][1])}

    writes = recompute_group(folder, "dt", pending=pending, write_date="2026-05-06")
    assert _names(writes) == ["a.md", "b.md"]
    texts = dict(writes)
    fm_a, _ = parse(texts[folder / "a.md"])
    assert fm_a["status"] == "stable"
    assert fm_a["x-memforge-status"] == "active"
    assert fm_a["x-memforge-replaces"] == ["u-b"]
    assert fm_a["x-memforge-ever-multi-member"] is True
    assert fm_a["x-memforge-updated"] == "2026-05-06"
    fm_b, _ = parse(texts[folder / "b.md"])
    assert fm_b["status"] == "deprecated"
    assert fm_b["x-memforge-status"] == "superseded"
    assert fm_b["x-memforge-superseded-by"] == ["u-a"]
    assert fm_b["superseded_by"] == "/a.md"
    assert fm_b["x-memforge-updated"] == "2026-05-06"
    for _path, text in writes:
        assert "draft" not in text


def test_ending_a_competing_claim_refreshes_the_alias_topic_too(tmp_path: Path) -> None:
    al = make_alias_pair(tmp_path)
    _apply(recompute_group(al, "ta", write_date=None))
    text_a = (al / "topic_a.md").read_text(encoding="utf-8")
    fm_a, _ = parse(text_a)
    pending = {al / "topic_a.md": (dict(writer_fm(fm_a)), "Claim B.\n")}
    writes = recompute_group(al, "ta", pending=pending, write_date=None)
    assert _names(writes) == ["topic_a.md", "topic_b.md"]
    for _path, text in writes:
        fm, _ = parse(text)
        assert fm["status"] == "stable"


def test_moving_a_memory_to_another_topic_refreshes_both_groups(tmp_path: Path) -> None:
    """A pending move from one topic to another refreshes the old topic's remaining members and the new topic's existing members, whichever topic the caller names."""
    members = {
        "a1.md": (dict(_live("A1", "u-a1"), decision_topic="ta"), "Claim a1.\n"),
        "a2.md": (dict(_live("A2", "u-a2"), decision_topic="ta"), "Claim a2.\n"),
        "b1.md": (dict(_live("B1", "u-b1"), decision_topic="tb"), "Claim b1.\n"),
    }
    folder = _two_oh_folder(tmp_path, members)
    _apply(recompute_group(folder, "ta", write_date=None))
    _apply(recompute_group(folder, "tb", write_date=None))
    for name in ("a1.md", "a2.md", "b1.md"):
        fm, _ = parse((folder / name).read_text(encoding="utf-8"))
        assert fm["status"] == ("draft" if name != "b1.md" else "stable")
    fm_a1, body_a1 = parse((folder / "a1.md").read_text(encoding="utf-8"))
    moved = dict(writer_fm(fm_a1))
    moved["decision_topic"] = "tb"
    pending = {folder / "a1.md": (moved, body_a1)}
    for topic in ("ta", "tb"):
        writes = recompute_group(folder, topic, pending=pending, write_date=None)
        assert _names(writes) == ["a1.md", "a2.md", "b1.md"]
        texts = dict(writes)
        assert parse(texts[folder / "a2.md"])[0]["status"] == "stable"
        assert parse(texts[folder / "b1.md"])[0]["status"] == "draft"
        assert parse(texts[folder / "a1.md"])[0]["status"] == "draft"


def test_1x_folder_returns_only_the_pending_writes(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    path = pair.one / "decision_a.md"
    text = path.read_text(encoding="utf-8")
    fm, _ = parse(text)
    writes = recompute_group(
        pair.one, "dt", pending={path: (dict(fm), "New body.\n")}, write_date="2026-05-06"
    )
    assert writes == [(path, frontmatter.render(dict(fm), "New body.\n", original=text))]
    assert not (pair.one / ".memforge").exists()


def test_projection_path_is_relative_to_the_bundle_root(tmp_path: Path) -> None:
    winner = _live("Winner", "u-w")
    loser = _live("Loser", "u-l")
    loser["status"] = "superseded"
    loser["superseded_by"] = ["u-w"]
    folder = _two_oh_folder(
        tmp_path, {"sub/winner.md": (winner, "W.\n"), "loser.md": (loser, "L.\n")}
    )
    fm, body = parse((folder / "loser.md").read_text(encoding="utf-8"))
    writes = recompute_group(
        folder, "dt", pending={folder / "loser.md": (dict(writer_fm(fm)), body)}, write_date=None
    )
    texts = dict(writes)
    out_fm, _ = parse(texts[folder / "loser.md"])
    assert out_fm["superseded_by"] == "/sub/winner.md"


def test_a_member_in_an_archive_folder_is_never_rewritten(tmp_path: Path) -> None:
    a = _live("Alpha", "u-a")
    old = _live("Old", "u-o")
    folder = _two_oh_folder(tmp_path, {"a.md": (a, "A.\n"), ".archive/old.md": (old, "O.\n")})
    writes = recompute_group(folder, "dt", write_date=None)
    assert ".archive" not in [p.parent.name for p, _ in writes]
    assert "old.md" not in _names(writes)


def test_an_unreadable_member_is_skipped_and_an_unreadable_pending_write_raises(
    tmp_path: Path,
) -> None:
    a = _live("Alpha", "u-a")
    bad = _live("Bad", "u-x")
    bad["access"] = "team-a"
    bad["x-memforge-access"] = "team-b"
    folder = _two_oh_folder(tmp_path, {"a.md": (a, "A.\n"), "bad.md": (bad, "B.\n")})
    assert "bad.md" not in _names(recompute_group(folder, "dt", write_date=None))
    with pytest.raises(ValueError, match="access label conflict"):
        recompute_group(
            folder, "dt", pending={folder / "bad.md": (dict(bad), "B.\n")}, write_date=None
        )


def test_generated_index_files_are_not_memories(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    writes = recompute_group(
        pair.two,
        "dt",
        pending={
            pair.two / "decision_a.md": (
                dict(writer_fm(parse((pair.two / "decision_a.md").read_text(encoding="utf-8"))[0])),
                "Use alpha.\n",
            )
        },
        write_date=None,
    )
    assert _names(writes) == ["decision_a.md"]


def test_pending_write_for_a_new_file_is_returned(tmp_path: Path) -> None:
    a = _live("Alpha", "u-a")
    folder = _two_oh_folder(tmp_path, {"a.md": (a, "A.\n")})
    new = _live("Newer", "u-n")
    writes = recompute_group(
        folder, "dt", pending={folder / "n.md": (new, "N.\n")}, write_date="2026-05-06"
    )
    assert "n.md" in _names(writes)
    texts = dict(writes)
    fm_n, _ = parse(texts[folder / "n.md"])
    assert fm_n["x-memforge-uid"] == "u-n"
    assert fm_n["x-memforge-updated"] == "2026-05-06"
    fm_a, _ = parse(texts[folder / "a.md"])
    assert fm_a["status"] == "draft"


def test_a_pending_generated_file_is_refused(tmp_path: Path) -> None:
    folder = _two_oh_folder(tmp_path, {"a.md": (_live("Alpha", "u-a"), "A.\n")})
    for name in ("index.md", "LOG.md"):
        with pytest.raises(ValueError, match="generated file"):
            recompute_group(
                folder,
                "dt",
                pending={folder / name: (_live("Idx", "u-i"), "I.\n")},
                write_date=None,
            )


def test_a_pending_archive_write_is_rendered_without_a_draft_projection(tmp_path: Path) -> None:
    folder = _two_oh_folder(
        tmp_path,
        {"a.md": (_live("Alpha", "u-a"), "A.\n"), "b.md": (_live("Beta", "u-b"), "B.\n")},
    )
    old = _live("Old", "u-o")
    writes = recompute_group(
        folder, "dt", pending={folder / ".archive" / "old.md": (old, "O.\n")}, write_date=None
    )
    by_name = {p.name: text for p, text in writes}
    assert "old.md" in by_name
    assert parse(by_name["old.md"])[0]["status"] == "stable"
    assert parse(by_name["a.md"])[0]["status"] == "draft"


def test_a_1_x_memory_named_index_is_an_ordinary_pending_write(tmp_path: Path) -> None:
    folder = tmp_path / "one"
    path = folder / "index.md"
    text = frontmatter.render(_live("Idx", "u-i"), "I.\n")
    _write(path, text)
    fm, body = parse(text)
    writes = recompute_group(
        folder, "dt", pending={path: (dict(fm), "New.\n")}, write_date="2026-05-06"
    )
    assert writes == [(path, frontmatter.render(dict(fm), "New.\n", original=text))]