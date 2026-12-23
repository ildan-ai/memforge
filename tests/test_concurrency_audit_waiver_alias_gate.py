"""Tier 2 (commit-log) gates on the audit-waiver file and on `topic_aliases`
(SPEC.md §"Audit waivers", §"Multi-agent concurrency: competing claims",
§"Audit invariants for competing claims")."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from memforge.cli._concurrency_audit import _load_waivers, tier2_findings


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )


def _member(uid: str, *, topic: str | None, status: str = "active", extra: str = "") -> str:
    lines = [
        "---",
        f"name: {uid}",
        f"description: {uid} fixture",
        "type: feedback",
        f"uid: {uid}",
        f"status: {status}",
    ]
    if topic is not None:
        lines.append(f"decision_topic: {topic}")
    return "\n".join(lines) + "\n" + extra + "---\n\nBody.\n"


@pytest.fixture
def store(tmp_path: Path) -> tuple[Path, Path]:
    """A repo whose memory folder holds two one-member groups, `db-choice`
    (a.md, its anchor) and `cache` (d.md, its anchor), and an unrelated c.md."""
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "a.md").write_text(_member("mem-a", topic="db-choice"), encoding="utf-8")
    (memory / "d.md").write_text(_member("mem-d", topic="cache"), encoding="utf-8")
    (memory / "c.md").write_text(_member("mem-c", topic=None), encoding="utf-8")
    _commit(tmp_path, "seed")
    return tmp_path, memory


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _waiver_file(memory: Path) -> Path:
    return memory / ".memforge" / "audit-waivers.yaml"


def _write_waiver(memory: Path, shas: list[str]) -> None:
    path = _waiver_file(memory)
    path.parent.mkdir(parents=True, exist_ok=True)
    listed = "".join(f"\n  - {s}" for s in shas) or " []"
    path.write_text(f"reason: migration-era commits\nwaived_commits:{listed}\n", encoding="utf-8")


def _supersede_a(memory: Path) -> None:
    (memory / "a.md").write_text(
        _member("mem-a", topic="db-choice", status="superseded",
                extra="superseded_by: [mem-x]\n"),
        encoding="utf-8",
    )


def _edit_c(memory: Path) -> None:
    (memory / "c.md").write_text(
        _member("mem-c", topic=None).replace("Body.", "Edited."), encoding="utf-8"
    )


def _severity(findings, severity: str) -> list[str]:
    return [m for s, m in findings if s == severity]


# ---------- waiver-file commits ----------


def test_waiver_added_without_prefix_is_a_blocker(store):
    repo, memory = store
    _write_waiver(memory, [])
    _commit(repo, "memory: filesystem write")

    blockers = _severity(tier2_findings(memory), "BLOCKER")
    assert any("waiver edit" in m and "audit-waivers.yaml" in m for m in blockers)


def test_waiver_changed_and_deleted_without_prefix_are_blockers(store):
    repo, memory = store
    _write_waiver(memory, [])
    _commit(repo, "memforge: waiver")
    _write_waiver(memory, ["0000000deadbeef"])
    changed = _commit(repo, "update waivers")
    _waiver_file(memory).unlink()
    deleted = _commit(repo, "memforge: config")

    blockers = _severity(tier2_findings(memory), "BLOCKER")
    assert any("waiver edit" in m and changed[:8] in m for m in blockers)
    assert any("waiver edit" in m and deleted[:8] in m for m in blockers)


def test_waiver_commit_with_another_file_is_a_blocker(store):
    repo, memory = store
    _write_waiver(memory, [])
    _edit_c(memory)
    _commit(repo, "memforge: waiver")

    blockers = _severity(tier2_findings(memory), "BLOCKER")
    assert any("waiver edit" in m and "audit-waivers.yaml" in m for m in blockers)


def test_waiver_prefix_needs_a_word_boundary(store):
    repo, memory = store
    _write_waiver(memory, [])
    _commit(repo, "memforge: waivers")

    blockers = _severity(tier2_findings(memory), "BLOCKER")
    assert any("waiver edit" in m for m in blockers)


def test_waiver_only_commit_with_prefix_passes(store):
    repo, memory = store
    _write_waiver(memory, [])
    _commit(repo, "memforge: waiver")
    _write_waiver(memory, ["0000000deadbeef"])
    _commit(repo, "memforge: waiver add migration commit")
    _waiver_file(memory).unlink()
    _commit(repo, "memforge: waiver")

    findings = tier2_findings(memory)
    assert _severity(findings, "BLOCKER") == []
    assert _severity(findings, "MAJOR") == []


def test_waiver_cannot_waive_the_commit_that_introduced_it(store):
    """An unprefixed commit adds the waiver file and supersedes a.md; a later,
    well-formed waiver commit lists its full id. Only the waiver edit is
    accepted."""
    repo, memory = store
    _write_waiver(memory, [])
    _supersede_a(memory)
    evil = _commit(repo, "bulk edit")
    _write_waiver(memory, [evil])
    _commit(repo, "memforge: waiver")

    findings = tier2_findings(memory)
    blockers = _severity(findings, "BLOCKER")
    assert not any("waiver edit" in m for m in blockers)
    assert any("status->superseded transition" in m and evil[:8] in m for m in blockers)


def test_waiver_cannot_waive_a_later_waiver_commit(store):
    """A later commit that changes the waiver file: listing its full id accepts
    the waiver edit and none of its other findings."""
    repo, memory = store
    _write_waiver(memory, [])
    _commit(repo, "memforge: waiver")
    _write_waiver(memory, ["0000000deadbeef"])
    _supersede_a(memory)
    later = _commit(repo, "tidy")
    _write_waiver(memory, [later])
    _commit(repo, "memforge: waiver")

    blockers = _severity(tier2_findings(memory), "BLOCKER")
    assert not any("waiver edit" in m for m in blockers)
    assert any("superseded_by write" in m and later[:8] in m for m in blockers)


def test_committed_waiver_still_waives_an_ordinary_commit(store):
    repo, memory = store
    _supersede_a(memory)
    evil = _commit(repo, "migration")
    _write_waiver(memory, [evil[:8]])
    _commit(repo, "memforge: waiver")

    findings = tier2_findings(memory)
    assert _severity(findings, "BLOCKER") == []
    assert any("waived" in m and evil[:8] in m for m in _severity(findings, "WARN"))
    assert not any("work-tree" in m for m in _severity(findings, "WARN"))


# ---------- a waiver edit is accepted only by its full commit id ----------


def _ungated_waiver_edit(repo: Path, memory: Path) -> str:
    _write_waiver(memory, [])
    return _commit(repo, "memory: filesystem write")


def _list_in_waiver_commit(repo: Path, memory: Path, *entries: str) -> str:
    _write_waiver(memory, list(entries))
    return _commit(repo, "memforge: waiver")


def _waiver_edit_blockers(memory: Path, sha: str) -> list[str]:
    blockers = _severity(tier2_findings(memory), "BLOCKER")
    return [m for m in blockers if "waiver edit" in m and sha[:8] in m]


@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_listed_waiver_edit_is_accepted_with_its_own_warning(store, quote):
    repo, memory = store
    bad = _ungated_waiver_edit(repo, memory)
    _list_in_waiver_commit(repo, memory, f"{quote}{bad}{quote}")

    for _ in range(2):
        findings = tier2_findings(memory)
        assert _severity(findings, "BLOCKER") == []
        warns = _severity(findings, "WARN")
        own = [m for m in warns if "waiver edit" in m]
        assert len(own) == 1
        for part in (bad[:8], "memory: filesystem write",
                     "memory/.memforge/audit-waivers.yaml", "`waived_commits`",
                     "full commit id"):
            assert part in own[0]
        assert any("1 commit-log invariant finding(s) waived" in m and bad[:8] in m
                   for m in warns)


@pytest.mark.parametrize(
    "entry",
    [lambda sha: sha[:8], lambda sha: sha[:39], lambda sha: sha.upper(),
     lambda sha: sha + "0"],
    ids=["short", "one-short", "upper-case", "one-long"],
)
def test_waiver_edit_needs_the_exact_full_id(store, entry):
    repo, memory = store
    bad = _ungated_waiver_edit(repo, memory)
    _list_in_waiver_commit(repo, memory, entry(bad))

    assert _waiver_edit_blockers(memory, bad)


def test_listing_only_in_an_older_version_does_not_accept(store):
    repo, memory = store
    bad = _ungated_waiver_edit(repo, memory)
    _list_in_waiver_commit(repo, memory, bad)
    _list_in_waiver_commit(repo, memory)

    assert _waiver_edit_blockers(memory, bad)


@pytest.mark.parametrize("staged", [False, True], ids=["work-tree", "staged"])
def test_uncommitted_listing_does_not_accept(store, staged):
    repo, memory = store
    bad = _ungated_waiver_edit(repo, memory)
    _write_waiver(memory, [bad])
    if staged:
        _git(repo, "add", "-A")

    assert _waiver_edit_blockers(memory, bad)


def test_baseline_never_accepts_a_waiver_edit(store):
    repo, memory = store
    bad = _ungated_waiver_edit(repo, memory)
    _waiver_file(memory).write_text(f'waived_through: "{bad}"\n', encoding="utf-8")
    _commit(repo, "memforge: waiver")

    assert _waiver_edit_blockers(memory, bad)


@pytest.mark.parametrize("name", ["audit-waivers.yml", "waivers.yaml"])
def test_listing_in_another_file_does_not_accept(store, name):
    repo, memory = store
    bad = _ungated_waiver_edit(repo, memory)
    (memory / ".memforge" / name).write_text(f"waived_commits:\n  - {bad}\n", encoding="utf-8")
    _commit(repo, "add a list")

    assert _waiver_edit_blockers(memory, bad)


def test_listing_behind_a_link_does_not_accept(store):
    repo, memory = store
    bad = _ungated_waiver_edit(repo, memory)
    (memory / "list.yaml").write_text(f"waived_commits:\n  - {bad}\n", encoding="utf-8")
    _waiver_file(memory).unlink()
    try:
        _waiver_file(memory).symlink_to(Path("..", "list.yaml"))
    except OSError:
        pytest.skip("symbolic links are not available")
    _commit(repo, "memforge: waiver")

    assert _waiver_edit_blockers(memory, bad)


def test_ungated_commit_that_adds_a_listing_is_itself_reported(store):
    """The commit cannot name itself, so its own waiver edit stays until a
    later commit lists it."""
    repo, memory = store
    first = _ungated_waiver_edit(repo, memory)
    _write_waiver(memory, [first])
    second = _commit(repo, "tidy")

    findings = tier2_findings(memory)
    assert not _waiver_edit_blockers(memory, first)
    assert any(second[:8] in m and "waiver edit" in m for m in _severity(findings, "BLOCKER"))


def test_listed_merge_commit_waiver_edit_is_accepted(store):
    repo, memory = store
    _git(repo, "checkout", "-q", "-b", "side")
    _edit_c(memory)
    _commit(repo, "side work")
    _git(repo, "checkout", "-q", "-")
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    _write_waiver(memory, [])
    merge = _commit(repo, "Merge side")
    assert _waiver_edit_blockers(memory, merge)

    _list_in_waiver_commit(repo, memory, merge)

    assert _severity(tier2_findings(memory), "BLOCKER") == []


def test_listed_commit_keeps_every_other_finding(store):
    repo, memory = store
    _write_waiver(memory, [])
    (memory / ".memforge" / "config.yaml").write_text("{}\n", encoding="utf-8")
    _supersede_a(memory)
    bad = _commit(repo, "bulk edit")
    before = _severity(tier2_findings(memory), "BLOCKER")
    _list_in_waiver_commit(repo, memory, bad)

    after = _severity(tier2_findings(memory), "BLOCKER")
    assert any("config edit" in m for m in after)
    assert any("status->superseded transition" in m for m in after)
    assert after == [m for m in before if "waiver edit" not in m]


# ---------- only the waiver committed at HEAD counts ----------


def test_untracked_waiver_waives_nothing(store):
    repo, memory = store
    _supersede_a(memory)
    evil = _commit(repo, "migration")
    _write_waiver(memory, [evil])

    assert _load_waivers(memory).commits == frozenset()
    findings = tier2_findings(memory)
    assert any("status->superseded transition" in m for m in _severity(findings, "BLOCKER"))
    assert any("work-tree" in m and "audit-waivers.yaml" in m for m in _severity(findings, "WARN"))


def test_locally_edited_waiver_waives_nothing(store):
    repo, memory = store
    _supersede_a(memory)
    evil = _commit(repo, "migration")
    _write_waiver(memory, ["0000000deadbeef"])
    _commit(repo, "memforge: waiver")
    _write_waiver(memory, [evil])

    assert _load_waivers(memory).commits == frozenset({"0000000deadbeef"})
    findings = tier2_findings(memory)
    assert any("status->superseded transition" in m for m in _severity(findings, "BLOCKER"))
    assert any("work-tree" in m and "audit-waivers.yaml" in m for m in _severity(findings, "WARN"))


def test_committed_link_as_waiver_file_waives_nothing(store, tmp_path_factory):
    repo, memory = store
    _supersede_a(memory)
    evil = _commit(repo, "migration")
    outside = tmp_path_factory.mktemp("outside") / "w.yaml"
    outside.write_text(f"waived_commits:\n  - {evil}\n", encoding="utf-8")
    _waiver_file(memory).parent.mkdir(parents=True)
    _waiver_file(memory).symlink_to(outside)
    _commit(repo, "memforge: waiver")

    assert _load_waivers(memory).commits == frozenset()
    assert any("status->superseded transition" in m
               for m in _severity(tier2_findings(memory), "BLOCKER"))


def test_locally_deleted_waiver_is_reported(store):
    repo, memory = store
    _write_waiver(memory, ["0000000deadbeef"])
    _commit(repo, "memforge: waiver")
    _waiver_file(memory).unlink()

    findings = tier2_findings(memory)
    assert any("work-tree" in m and "audit-waivers.yaml" in m for m in _severity(findings, "WARN"))


# ---------- topic_aliases on a current anchor ----------


def _alias_a(memory: Path, aliases: str = "[cache]") -> None:
    (memory / "a.md").write_text(
        _member("mem-a", topic="db-choice", extra=f"topic_aliases: {aliases}\n"),
        encoding="utf-8",
    )


def test_alias_added_without_prefix_is_a_major(store):
    repo, memory = store
    _alias_a(memory)
    _commit(repo, "link the cache topic")

    majors = _severity(tier2_findings(memory), "MAJOR")
    assert any("alias edit" in m and "a.md" in m for m in majors)


def test_alias_removed_in_block_list_spelling_without_prefix_is_a_major(store):
    repo, memory = store
    _alias_a(memory, "\n  - cache")
    _commit(repo, "memforge: alias db-choice")
    _alias_a(memory, "[]")
    _commit(repo, "cleanup")

    majors = _severity(tier2_findings(memory), "MAJOR")
    assert len([m for m in majors if "alias edit" in m]) == 1


def test_alias_commit_with_another_file_is_a_major(store):
    repo, memory = store
    _alias_a(memory)
    _edit_c(memory)
    _commit(repo, "memforge: alias db-choice")

    majors = _severity(tier2_findings(memory), "MAJOR")
    assert any("alias edit" in m and "a.md" in m for m in majors)


def test_alias_commit_for_another_topic_is_a_major(store):
    repo, memory = store
    _alias_a(memory)
    _commit(repo, "memforge: alias cache")

    majors = _severity(tier2_findings(memory), "MAJOR")
    assert any("alias edit" in m and "a.md" in m for m in majors)


def test_alias_single_file_commit_for_its_topic_passes(store):
    repo, memory = store
    _alias_a(memory)
    _commit(repo, "memforge: alias db-choice")
    (memory / "d.md").write_text(
        _member("mem-d", topic="cache", extra="topic_aliases: [db-choice]\n"),
        encoding="utf-8",
    )
    _commit(repo, "memforge: alias cache")

    findings = tier2_findings(memory)
    assert _severity(findings, "MAJOR") == []
    assert _severity(findings, "BLOCKER") == []


def test_alias_in_the_resolve_commit_for_its_topic_passes(store):
    repo, memory = store
    _alias_a(memory)
    _commit(repo, "memforge: resolve db-choice")

    findings = tier2_findings(memory)
    assert _severity(findings, "MAJOR") == []
    assert _severity(findings, "BLOCKER") == []


def test_alias_on_a_memory_that_is_not_a_current_anchor_is_not_flagged(store):
    repo, memory = store
    (memory / "c.md").write_text(
        _member("mem-c", topic=None, extra="topic_aliases: [cache]\n"), encoding="utf-8"
    )
    _commit(repo, "notes")

    assert not any("alias edit" in m for m in _severity(tier2_findings(memory), "MAJOR"))
