"""A commit whose file git lists but cannot read is reported, never skipped.

An object missing from the store reads the same as a path that is not there,
so a change the audit never looked at passed without a word. The audit names
the commit and the file, says its label and authority changes were not
evaluated, and the export gate refuses on the same reason.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from memforge.cli._concurrency_audit import label_audit, tier2_findings
from memforge.export import ExportError, export_okf
from tests._migrate_lab import git_lab, memory_text  # noqa: F401
from tests.label_audit_support import commit, seeded, store_of, write_mem

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=True, input=stdin
    )
    return done.stdout.decode("utf-8", "replace").strip()


def _commit(repo: Path, message: str, *, stage: bool = True) -> str:
    if stage:
        _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _memory(rev: int, status: str = "active") -> str:
    extra = "superseded_by: [mem-alpha-001]\n" if status == "superseded" else ""
    return memory_text(
        "Beta", "mem-beta-002", "Beta rule", f"Use beta {rev}.", status=status, extra=extra
    )


def _lose(repo: Path, rev: str, path: str) -> None:
    """Remove the stored blob of `path` at `rev` from the object store."""
    _git(repo, "config", "gc.auto", "0")
    _git(repo, "config", "maintenance.auto", "false")
    oid = _git(repo, "rev-parse", f"{rev}:{path}")
    loose = repo / ".git" / "objects" / oid[:2] / oid[2:]
    if not loose.exists():
        pytest.fail(f"object {oid} is packed, not loose: the repository was repacked before the test removed it")
    loose.chmod(0o600)
    loose.unlink()


def _unread(findings: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [f for f in findings if "could not read" in f[1] or "could not be read" in f[1]]


def _two_commits(repo: Path) -> tuple[str, str]:
    (repo / "beta.md").write_bytes(_memory(0).encode())
    first = _commit(repo, "seed")
    (repo / "beta.md").write_bytes(_memory(1, "superseded").encode())
    bad = _commit(repo, "tidy")
    return first, bad


def test_a_change_whose_blob_is_gone_is_reported(git_lab) -> None:
    repo = git_lab
    _first, bad = _two_commits(repo)
    _lose(repo, bad, "beta.md")

    found = _unread(tier2_findings(repo))

    assert len(found) == 1, found
    severity, message = found[0]
    assert severity == "BLOCKER"
    assert message.startswith(f"commit {bad[:8]} ('tidy'): could not read beta.md at {bad[:8]}")
    assert "NOT evaluated" in message


def test_a_parent_side_blob_that_is_gone_is_reported(git_lab) -> None:
    repo = git_lab
    first, bad = _two_commits(repo)
    _lose(repo, first, "beta.md")

    found = [f for f in _unread(tier2_findings(repo)) if bad[:8] in f[1]]

    assert len(found) == 1, found
    assert found[0][1].startswith(
        f"commit {bad[:8]} ('tidy'): could not read beta.md at {first[:8]}"
    )


def test_both_sides_gone_are_named_in_one_finding(git_lab) -> None:
    repo = git_lab
    first, bad = _two_commits(repo)
    _lose(repo, first, "beta.md")
    _lose(repo, bad, "beta.md")

    found = [f for f in _unread(tier2_findings(repo)) if f[1].startswith(f"commit {bad[:8]}")]

    assert len(found) == 1, found
    assert first[:8] in found[0][1] and bad[:8] in found[0][1], found


def _blockers(findings: list[tuple[str, str]], sha: str) -> list[tuple[str, str]]:
    return [(s, m.replace(sha[:8], "<commit>")) for s, m in findings
            if s == "BLOCKER" and "could not read" not in m]


def test_an_unreadable_parent_side_keeps_every_finding_it_had(git_lab, tmp_path) -> None:
    sound = git_lab
    _first, sound_bad = _two_commits(sound)
    expected = _blockers(tier2_findings(sound), sound_bad)
    assert len(expected) == 2, expected

    damaged = tmp_path / "damaged"
    damaged.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "test@example.com"),
                 ("config", "user.name", "Test"), ("config", "commit.gpgsign", "false")):
        _git(damaged, *args)
    first, bad = _two_commits(damaged)
    _lose(damaged, first, "beta.md")
    found = tier2_findings(damaged)

    assert _blockers(found, bad) == expected
    assert any(s == "BLOCKER" and "could not read beta.md" in m for s, m in found), found


def test_a_blocker_and_an_unreadable_file_are_both_reported(git_lab) -> None:
    repo = git_lab
    (repo / "beta.md").write_bytes(_memory(0).encode())
    _commit(repo, "seed")
    (repo / "beta.md").write_bytes(_memory(1, "superseded").encode())
    (repo / "other.md").write_bytes(_memory(2).replace("mem-beta-002", "mem-other-3").encode())
    both = _commit(repo, "tidy")
    _lose(repo, both, "other.md")

    found = tier2_findings(repo)

    assert any(s == "BLOCKER" and "beta.md" in m and both[:8] in m for s, m in found), found
    assert any(s == "BLOCKER" and "could not read other.md" in m for s, m in found), found


def test_each_commit_and_file_is_reported_once_across_every_check(git_lab) -> None:
    repo = git_lab
    _first, bad = _two_commits(repo)
    _lose(repo, bad, "beta.md")

    messages = [m for _, m in _unread(tier2_findings(repo))]

    assert len(messages) == len(set(messages)) == 1, messages


def test_a_lowering_whose_blob_is_gone_stops_the_export(tmp_path: Path) -> None:
    repo = seeded(tmp_path)
    write_mem(repo, "m.md", "mem-1", sens="public")
    lowering = commit(repo, "edit")
    _lose(repo, lowering, "memory/m.md")

    audit = label_audit(store_of(repo))

    assert any("could not read memory/m.md" in reason for reason in audit.unevaluated), (
        audit.unevaluated
    )
    with pytest.raises(ExportError) as caught:
        export_okf(store_of(repo), tmp_path / "out")
    assert "could not be read in full" in str(caught.value)
    assert not (tmp_path / "out").exists()


def test_a_path_that_is_not_there_stays_silent(git_lab) -> None:
    repo = git_lab
    _two_commits(repo)
    (repo / "gone.md").write_bytes(_memory(5).replace("mem-beta-002", "mem-gone-9").encode())
    _commit(repo, "add")
    (repo / "gone.md").unlink()
    _commit(repo, "remove")

    findings = tier2_findings(repo)

    assert _unread(findings) == []


def test_a_submodule_entry_is_not_a_missing_blob(git_lab) -> None:
    repo = git_lab
    (repo / "beta.md").write_bytes(_memory(0).encode())
    _commit(repo, "seed")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub.md")
    _commit(repo, "link a repository", stage=False)
    _git(repo, "rm", "-q", "--cached", "sub.md")
    _commit(repo, "unlink it", stage=False)

    assert _unread(tier2_findings(repo)) == []


def test_a_symbolic_link_whose_blob_is_gone_is_reported_like_a_file(git_lab) -> None:
    repo = git_lab
    (repo / "beta.md").write_bytes(_memory(0).encode())
    _commit(repo, "seed")
    link = _git(repo, "hash-object", "-w", "--stdin", stdin=b"beta.md")
    _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{link},alias.md")
    added = _commit(repo, "add a link", stage=False)
    _lose(repo, added, "alias.md")

    found = _unread(tier2_findings(repo))

    assert found and all(s == "BLOCKER" and "alias.md" in m for s, m in found), found


def test_a_healthy_history_gives_the_findings_it_gave_before(git_lab) -> None:
    repo = git_lab
    _first, bad = _two_commits(repo)

    findings = tier2_findings(repo)

    assert [s for s, _ in findings] == ["BLOCKER", "BLOCKER"], findings
    assert all(bad[:8] in m and "superseded" in m for _, m in findings), findings


def test_many_missing_blobs_do_not_flood_the_report(git_lab) -> None:
    repo = git_lab
    (repo / "seed.md").write_bytes(_memory(0).encode())
    _commit(repo, "seed")
    for n in range(40):
        (repo / f"f{n}.md").write_bytes(
            _memory(n).replace("mem-beta-002", f"mem-f-{n}").encode()
        )
    many = _commit(repo, "many")
    for n in range(40):
        _lose(repo, many, f"f{n}.md")

    unread = _unread(tier2_findings(repo))

    assert 1 < len(unread) <= 25, len(unread)
    assert any("more file" in m for _, m in unread), unread
    reasons = label_audit(repo).unevaluated
    assert reasons and len(reasons) <= 25
