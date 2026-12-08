"""Tier 1 reference fields (replaces, superseded_by, topic_aliases) and the Tier 2 status check never raise on hostile frontmatter."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from memforge.cli._concurrency_audit import run_concurrency_audit, tier2_findings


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


def _audit(store):
    blockers, _majors, _warns = run_concurrency_audit(store, skip_tier2=True)
    return [m for _, m in blockers]


def test_replaces_nested_list_entry_is_a_blocker(tmp_path):
    """A nested list inside a replaces entry is a blocker, never an exception."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - - mem-loser\n")
    )
    msgs = _audit(store)
    assert any("winner.md" in m and "replaces entry is not a uid string" in m for m in msgs)


def test_replaces_mapping_entry_is_a_blocker(tmp_path):
    """A mapping inside a replaces entry is a blocker, never an exception."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - key: mem-loser\n")
    )
    msgs = _audit(store)
    assert any("winner.md" in m and "replaces entry is not a uid string" in m for m in msgs)


def test_replaces_number_entry_is_a_blocker(tmp_path):
    """A number inside a replaces entry is a blocker, never an exception."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - 42\n")
    )
    msgs = _audit(store)
    assert any("winner.md" in m and "replaces entry is not a uid string" in m for m in msgs)


def test_superseded_by_nested_list_entry_is_a_blocker(tmp_path):
    """A nested list inside a superseded_by entry is a blocker, never an exception."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - mem-loser\n")
    )
    (store / "loser.md").write_bytes(
        _mem("mem-loser", "t", "superseded", "superseded_by:\n  - - mem-winner\n")
    )
    msgs = _audit(store)
    assert any("loser.md" in m and "superseded_by entry is not a uid string" in m for m in msgs)


def test_superseded_by_mapping_entry_is_a_blocker(tmp_path):
    """A mapping inside a superseded_by entry is a blocker, never an exception."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - mem-loser\n")
    )
    (store / "loser.md").write_bytes(
        _mem("mem-loser", "t", "superseded", "superseded_by:\n  - key: mem-winner\n")
    )
    msgs = _audit(store)
    assert any("loser.md" in m and "superseded_by entry is not a uid string" in m for m in msgs)


def test_winner_replaces_scalar_is_a_blocker_not_a_crash(tmp_path):
    """A scalar replaces value blocks on the winner and reports the loser asymmetry."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces: 5\n")
    )
    (store / "loser.md").write_bytes(
        _mem("mem-loser", "t", "superseded", "superseded_by:\n  - mem-winner\n")
    )
    msgs = _audit(store)
    assert any("winner.md" in m and "replaces is not a list" in m for m in msgs)
    assert any("asymmetry" in m and "loser.md" in m for m in msgs)


def test_alias_peer_with_scalar_topic_aliases_does_not_crash(tmp_path):
    """A scalar topic_aliases on one peer is a blocker message, never an exception."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "a.md").write_bytes(
        _mem("mem-a", "topic-a", "active", "topic_aliases:\n  - topic-b\n")
    )
    (store / "b.md").write_bytes(
        _mem("mem-b", "topic-b", "active", "topic_aliases: 5\n")
    )
    msgs = _audit(store)
    assert any("topic-b" in m and "topic_aliases is not a list" in m for m in msgs)


def test_string_uid_references_still_work(tmp_path):
    """Well-formed string uid references on both sides audit clean."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "winner.md").write_bytes(
        _mem("mem-winner", "t", "active", "ever_multi_member: true\nreplaces:\n  - mem-loser\n")
    )
    (store / "loser.md").write_bytes(
        _mem("mem-loser", "t", "superseded", "superseded_by:\n  - mem-winner\n")
    )
    assert _audit(store) == []


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )


def _member(uid: str, *, topic: str | None, status: str = "active",
            extra: str = "", body: str = "Body.",
            status_yaml: str | None = None) -> str:
    lines = [
        "---",
        f"name: {uid}",
        f"description: {uid} fixture",
        "type: feedback",
        f"uid: {uid}",
    ]
    if status_yaml is not None:
        lines.append(status_yaml)
    else:
        lines.append(f"status: {status}")
    if topic is not None:
        lines.append(f"decision_topic: {topic}")
    return "\n".join(lines) + "\n" + extra + f"---\n\n{body}\n"


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def store(tmp_path: Path) -> tuple[Path, Path]:
    """A repo whose memory folder holds a two-member group `db-choice`
    (a.md, b.md) and an unrelated c.md, committed as the seed on `main`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    memory = repo / "memory"
    memory.mkdir()
    (memory / "a.md").write_bytes(_member("mem-a", topic="db-choice").encode("utf-8"))
    (memory / "b.md").write_bytes(
        _member("mem-b", topic="db-choice", status_yaml="status:\n  - active").encode("utf-8")
    )
    (memory / "c.md").write_bytes(_member("mem-c", topic=None).encode("utf-8"))
    _commit(repo, "seed")
    return repo, memory


def test_moved_member_with_listed_status_is_a_blocker_not_a_crash(store):
    """A member whose status is a list still yields a deletion blocker, never an exception."""
    repo, memory = store
    (memory / "archive").mkdir()
    _git(repo, "mv", "memory/b.md", "memory/archive/b.md")
    _commit(repo, "tidy")

    findings = tier2_findings(memory)
    blockers = [m for s, m in findings if s == "BLOCKER"]
    assert any("group member deletion" in m and "b.md" in m for m in blockers)
