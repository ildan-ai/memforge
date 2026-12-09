"""The audit waiver file suppresses a committed label change's finding only
under its own rules (SPEC.md "Audit invariants", R2 waivers)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from memforge.cli._concurrency_audit import label_audit, tier2_findings
from tests.export_support import build_store, mem
from tests.label_audit_support import (
    commit,
    git,
    init_repo,
    label_findings,
    seeded,
    store_of,
    write_mem,
)


def _lower(repo: Path) -> str:
    write_mem(repo, "m.md", "mem-1", sens="public")
    return commit(repo, "edit")


def _waive(repo: Path, *shas: str, subject: str = "memforge: waiver") -> str:
    (store_of(repo) / ".memforge").mkdir(exist_ok=True)
    lines = "".join(f"  - {sha}\n" for sha in shas)
    (store_of(repo) / ".memforge" / "audit-waivers.yaml").write_text(
        "waived_commits:\n" + lines, encoding="utf-8", newline="\n"
    )
    return commit(repo, subject)


def test_a_waiver_commit_clears_the_finding_and_is_reported(tmp_path: Path) -> None:
    repo = seeded(tmp_path)
    sha = _lower(repo)
    assert len(label_findings(repo)) == 1
    _waive(repo, sha)

    assert label_findings(repo) == []
    waived = [
        m
        for s, m in tier2_findings(store_of(repo))
        if s == "WARN" and "waived" in m
    ]
    assert any(sha[:8] in m for m in waived)


def test_a_waiver_for_another_commit_clears_nothing(tmp_path: Path) -> None:
    repo = seeded(tmp_path)
    _lower(repo)
    other = git(repo, "rev-parse", "HEAD~1")
    _waive(repo, other)

    assert len(label_findings(repo)) == 1


def test_a_waiver_in_a_commit_with_another_subject_is_itself_a_blocker(
    tmp_path: Path,
) -> None:
    repo = seeded(tmp_path)
    sha = _lower(repo)
    _waive(repo, sha, subject="memforge: relabel mem-1")

    blockers = [m for s, m in tier2_findings(store_of(repo)) if s == "BLOCKER"]

    assert any(
        "waiver edit on memory/.memforge/audit-waivers.yaml" in m for m in blockers
    )


def test_the_superseded_cutoff_does_not_waive_a_label_finding(
    tmp_path: Path,
) -> None:
    repo = seeded(tmp_path)
    _lower(repo)
    (store_of(repo) / ".memforge").mkdir(exist_ok=True)
    (store_of(repo) / ".memforge" / "audit-waivers.yaml").write_text(
        "superseded_transition_waived_before: '2999-01-01'\n",
        encoding="utf-8",
        newline="\n",
    )
    commit(repo, "memforge: waiver")

    assert len(label_findings(repo)) == 1


def test_a_waived_finding_is_not_collected_for_export(tmp_path: Path) -> None:
    repo = seeded(tmp_path)
    sha = _lower(repo)
    audit = label_audit(store_of(repo))
    assert audit.paths == {"m.md"}
    assert audit.uids == {"mem-1"}
    assert audit.unevaluated == []

    _waive(repo, sha)
    audit = label_audit(store_of(repo))
    assert audit.paths == set()
    assert audit.uids == set()


def test_a_branch_lowering_is_reported_once_not_again_on_the_merge(
    tmp_path: Path,
) -> None:
    repo = seeded(tmp_path)
    git(repo, "checkout", "-q", "-b", "side")
    write_mem(repo, "m.md", "mem-1", sens="public")
    commit(repo, "side edit")
    git(repo, "checkout", "-q", "main")
    write_mem(repo, "n.md", "mem-2", sens="internal")
    commit(repo, "main edit")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "side edit" in findings[0]
    assert "merge side" not in findings[0]


def test_a_lowering_made_by_the_merge_itself_is_reported_on_the_merge(
    tmp_path: Path,
) -> None:
    repo = seeded(tmp_path)
    git(repo, "checkout", "-q", "-b", "side")
    write_mem(repo, "n.md", "mem-2", sens="internal")
    commit(repo, "side edit")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    write_mem(repo, "m.md", "mem-1", sens="public")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "merge side")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "merge side" in findings[0]


def test_nothing_is_unevaluated_without_a_repository_or_without_a_commit(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain" / "memory"
    fm, body = mem("mem-1", sens="internal")
    build_store(plain, {"m.md": (fm, body)})
    assert label_audit(plain).unevaluated == []
    assert label_audit(plain).paths == set()

    empty = init_repo(tmp_path / "empty")
    write_mem(empty, "m.md", "mem-1", sens="internal")
    assert label_audit(store_of(empty)).unevaluated == []


def test_a_shallow_clone_cannot_be_judged(tmp_path: Path) -> None:
    repo = seeded(tmp_path)
    _lower(repo)
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", repo.as_uri(), str(clone)],
        check=True,
        capture_output=True,
    )
    audit = label_audit(clone / "memory")

    assert audit.unevaluated
    assert any("shallow" in r for r in audit.unevaluated)


def test_a_full_clone_is_judged(tmp_path: Path) -> None:
    repo = seeded(tmp_path)
    _lower(repo)
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", repo.as_uri(), str(clone)],
        check=True,
        capture_output=True,
    )
    audit = label_audit(clone / "memory")

    assert audit.unevaluated == []
    assert audit.paths == {"m.md"}