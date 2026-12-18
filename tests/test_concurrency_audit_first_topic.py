"""Setting a first `decision_topic` is not a mutation (SPEC.md §"Audit invariants
for competing claims", Tier 2). Changing or removing an existing value is."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from memforge.cli._concurrency_audit import tier2_findings


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


def _member(uid: str, topic: str | None) -> str:
    lines = ["---", f"name: {uid}", f"description: {uid} fixture", "type: feedback", f"uid: {uid}", "status: active"]
    if topic is not None:
        lines.append(f"decision_topic: {topic}")
    return "\n".join(lines) + "\n---\n\nBody.\n"


@pytest.fixture
def store(tmp_path: Path) -> tuple[Path, Path]:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "a.md").write_text(_member("mem-a", "db-choice"), encoding="utf-8")
    (memory / "c.md").write_text(_member("mem-c", None), encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    return tmp_path, memory


def _mutation_blockers(memory: Path) -> list[str]:
    return [m for s, m in tier2_findings(memory) if s == "BLOCKER" and "decision_topic mutation" in m]


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def test_a_plain_commit_that_sets_a_first_topic_is_not_a_mutation(store):
    repo, memory = store
    (memory / "c.md").write_text(_member("mem-c", "db-choice"), encoding="utf-8")
    _commit(repo, "tag c with a topic")

    assert _mutation_blockers(memory) == []


def test_changing_an_existing_topic_is_a_mutation(store):
    repo, memory = store
    (memory / "a.md").write_text(_member("mem-a", "other-choice"), encoding="utf-8")
    _commit(repo, "move a to another topic")

    assert any("a.md" in m for m in _mutation_blockers(memory))


def test_removing_an_existing_topic_is_a_mutation(store):
    repo, memory = store
    (memory / "a.md").write_text(_member("mem-a", None), encoding="utf-8")
    _commit(repo, "drop the topic of a")

    assert any("a.md" in m for m in _mutation_blockers(memory))
