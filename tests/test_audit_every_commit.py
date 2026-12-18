"""Tier 2 judges every commit reachable from HEAD, and a waiver baseline names
the commit below which older findings are accepted (SPEC.md "Audit invariants
for competing claims" and "Audit waivers").

A committer date is set by whoever pushes, so no date decides whether a commit
is judged. A history git shows only in part is reported, never passed silently.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from memforge.cli._concurrency_audit import run_concurrency_audit, tier2_findings
from tests._migrate_lab import git_lab, memory_text  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

OLD = "2020-01-01T00:00:00+00:00"
UNKNOWN = "0123456789abcdef0123456789abcdef01234567"


def _git(repo: Path, *args: str, date: str | None = None) -> str:
    env = dict(os.environ)
    if date:
        env["GIT_COMMITTER_DATE"] = date
        env["GIT_AUTHOR_DATE"] = date
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=env
    )
    return done.stdout.strip()


def _commit(repo: Path, message: str, date: str | None = None) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message, date=date)
    return _git(repo, "rev-parse", "HEAD")


def _put(repo: Path, name: str, text: str) -> None:
    (repo / name).write_bytes(text.encode("utf-8"))


def _beta(status: str = "active", rev: int = 0) -> str:
    extra = "superseded_by: [mem-alpha-001]\n" if status == "superseded" else ""
    return memory_text("Beta", "mem-beta-002", "Beta rule", f"Use beta {rev}.", status=status, extra=extra)


def _violate(repo: Path, date: str | None = None) -> str:
    """A plain commit that moves a memory to `superseded`: a Tier 2 BLOCKER."""
    _put(repo, "beta.md", _beta("superseded"))
    return _commit(repo, "tidy", date)


def _seeded(repo: Path) -> str:
    _put(repo, "alpha.md", memory_text("Alpha", "mem-alpha-001", "Alpha rule", "Use alpha."))
    _put(repo, "beta.md", _beta())
    return _commit(repo, "seed")


def _touch(repo: Path, rev: int, date: str | None = None) -> str:
    _put(repo, "alpha.md", memory_text("Alpha", "mem-alpha-001", "Alpha rule", f"Use alpha {rev}."))
    return _commit(repo, f"edit {rev}", date)


def _blockers(repo: Path) -> list[str]:
    return [m for s, m in tier2_findings(repo) if s == "BLOCKER"]


def _warns(repo: Path) -> list[str]:
    return [m for s, m in tier2_findings(repo) if s == "WARN"]


def _waive(repo: Path, body: str) -> str:
    (repo / ".memforge").mkdir(exist_ok=True)
    _put(repo, ".memforge/audit-waivers.yaml", body)
    return _commit(repo, "memforge: waiver")


# ---------------------------------------------------------------------------
# No date decides whether a commit is judged
# ---------------------------------------------------------------------------


def test_a_violation_below_a_backdated_commit_is_reported(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    bad = _violate(repo)
    _touch(repo, 1, OLD)  # one commit with an old date hides the walk below it

    assert any(bad[:8] in m for m in _blockers(repo))


def test_a_backdated_violation_is_reported(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    bad = _violate(repo, OLD)
    _put(repo, "beta.md", _beta("active", 1))
    _commit(repo, "restore beta")

    assert any(bad[:8] in m for m in _blockers(repo))


def test_the_findings_do_not_change_when_every_date_changes(git_lab, tmp_path) -> None:
    repo = git_lab
    _seeded(repo)
    _violate(repo, OLD)
    _touch(repo, 1, OLD)
    kinds_old = sorted(m.split(": ", 1)[1] for m in _blockers(repo))

    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    _git(other, "config", "user.email", "test@example.com")
    _git(other, "config", "user.name", "Test")
    _git(other, "config", "commit.gpgsign", "false")
    _seeded(other)
    _violate(other)
    _touch(other, 1)
    kinds_new = sorted(m.split(": ", 1)[1] for m in _blockers(other))

    assert kinds_old and kinds_old == kinds_new


def test_the_audit_walks_a_long_history_without_a_window(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    for rev in range(1, 40):
        _touch(repo, rev, OLD)
    bad = _violate(repo, OLD)
    _touch(repo, 99)

    blockers, _, _ = run_concurrency_audit(repo)
    assert any(bad[:8] in m for _, m in blockers)


# ---------------------------------------------------------------------------
# A merge: the branch commits are judged, and the merge is not blamed for them
# ---------------------------------------------------------------------------


def test_an_old_branch_commit_is_reported_once_on_its_own_commit(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    _git(repo, "checkout", "-q", "-b", "side")
    bad = _violate(repo, OLD)
    _git(repo, "checkout", "-q", "-")
    _touch(repo, 1)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")

    found = [m for m in _blockers(repo) if "superseded" in m]
    assert found, found
    assert all(m.startswith(f"commit {bad[:8]} ") for m in found), found


# ---------------------------------------------------------------------------
# A history git shows in part is reported
# ---------------------------------------------------------------------------


def test_a_shallow_clone_is_reported(git_lab, tmp_path) -> None:
    repo = git_lab
    _seeded(repo)
    _touch(repo, 1)
    _touch(repo, 2)
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", "--no-local", f"file://{repo}", str(clone)],
        check=True, capture_output=True,
    )

    warns = _warns(clone)
    assert any("shallow" in m and "NOT evaluated" in m for m in warns), warns


def test_a_complete_clone_is_not_reported_as_partial(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    _touch(repo, 1)

    assert not any("partial" in m or "shallow" in m for m in _warns(repo))


def test_a_replace_ref_does_not_hide_a_commit(git_lab) -> None:
    repo = git_lab
    first = _seeded(repo)
    bad = _violate(repo)
    tip = _touch(repo, 1)
    _git(repo, "replace", "--graft", tip, first)  # git now shows tip with no violating parent

    assert any(bad[:8] in m for m in _blockers(repo))
    assert any("replacement ref" in m and tip in m for m in _warns(repo))


def test_a_graft_file_does_not_hide_a_commit(git_lab) -> None:
    repo = git_lab
    first = _seeded(repo)
    bad = _violate(repo)
    tip = _touch(repo, 1)
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "grafts").write_text(f"{tip} {first}\n", encoding="utf-8")

    assert any(bad[:8] in m for m in _blockers(repo))
    assert any("graft file" in m for m in _warns(repo))


# ---------------------------------------------------------------------------
# The waiver baseline
# ---------------------------------------------------------------------------


def test_a_baseline_waives_older_findings_and_reports_a_count(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    bad = _violate(repo, OLD)
    newest = _touch(repo, 1)
    assert any(bad[:8] in m for m in _blockers(repo))
    _waive(repo, f'waived_through: "{newest}"\n')

    assert not any(bad[:8] in m for m in _blockers(repo))
    counted = [m for m in _warns(repo) if "waived through the baseline" in m]
    assert len(counted) == 1 and newest[:12] in counted[0] and "on 1 commit(s)" in counted[0]


def test_the_baseline_commit_itself_is_waived(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    bad = _violate(repo, OLD)
    assert any(bad[:8] in m for m in _blockers(repo))
    _waive(repo, f'waived_through: "{bad}"\n')

    assert not any(bad[:8] in m for m in _blockers(repo))


def test_a_finding_after_the_baseline_is_not_waived(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    old = _violate(repo, OLD)
    _put(repo, "beta.md", _beta("active", 1))
    base = _commit(repo, "restore beta")
    assert any(old[:8] in m for m in _blockers(repo))
    _waive(repo, f'waived_through: "{base}"\n')
    new = _violate(repo)

    blockers = _blockers(repo)
    assert any(new[:8] in m for m in blockers)
    assert not any(old[:8] in m for m in blockers)


@pytest.mark.parametrize(
    "value, reason",
    [
        ('"{short}"', "not a full commit id"),
        ('"{unknown}"', "not a commit of this repository"),
        ("true", "not a full commit id"),
        ("12345678901234567890123456789012345678", "not a full commit id"),
        ("", "not a full commit id"),
    ],
)
def test_a_baseline_that_is_not_a_known_full_id_waives_nothing(git_lab, value, reason) -> None:
    repo = git_lab
    _seeded(repo)
    bad = _violate(repo, OLD)
    newest = _touch(repo, 1)
    _waive(repo, f"waived_through: {value.format(short=newest[:12], unknown=UNKNOWN)}\n")

    assert any(bad[:8] in m for m in _blockers(repo))
    said = [m for m in _warns(repo) if "waived_through" in m and "waives nothing" in m]
    assert said and reason in said[0], said


def test_a_baseline_that_is_not_an_ancestor_of_head_waives_nothing(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    _git(repo, "checkout", "-q", "-b", "side")
    off = _touch(repo, 7)
    _git(repo, "checkout", "-q", "-")
    bad = _violate(repo, OLD)
    _waive(repo, f'waived_through: "{off}"\n')

    assert any(bad[:8] in m for m in _blockers(repo))
    assert any("not an ancestor of HEAD" in m for m in _warns(repo))


def test_a_baseline_that_is_not_committed_waives_nothing(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    bad = _violate(repo, OLD)
    newest = _touch(repo, 1)
    (repo / ".memforge").mkdir()
    _put(repo, ".memforge/audit-waivers.yaml", f'waived_through: "{newest}"\n')

    assert any(bad[:8] in m for m in _blockers(repo))


def test_a_baseline_written_outside_a_waiver_commit_is_a_blocker(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    _violate(repo, OLD)
    newest = _touch(repo, 1)
    (repo / ".memforge").mkdir()
    _put(repo, ".memforge/audit-waivers.yaml", f'waived_through: "{newest}"\n')
    sneaky = _commit(repo, "tidy the notes")

    # The edit gate fails the audit for good; the baseline is read as for any
    # other waiver entry, so it is the BLOCKER that makes the edit visible.
    assert any(sneaky[:8] in m and "waiver edit" in m for m in _blockers(repo))


def test_a_finding_on_a_commit_that_changes_the_waiver_file_is_never_waived(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    (repo / ".memforge").mkdir()
    _put(repo, ".memforge/audit-waivers.yaml", "reason: first\n")
    sneaky = _commit(repo, "tidy the notes")
    _waive(repo, f'waived_through: "{sneaky}"\n')

    assert any(sneaky[:8] in m and "waiver edit" in m for m in _blockers(repo))


def test_every_baseline_change_is_reported_with_its_commit(git_lab) -> None:
    repo = git_lab
    first = _seeded(repo)
    second = _touch(repo, 1)
    set_at = _waive(repo, f'waived_through: "{first}"\n')
    moved_at = _waive(repo, f'waived_through: "{second}"\n')
    removed_at = _waive(repo, "reason: none\n")

    warns = _warns(repo)
    assert any(set_at[:8] in m and "set the waiver baseline" in m and first[:12] in m for m in warns)
    assert any(
        moved_at[:8] in m and "moved the waiver baseline" in m and first[:12] in m and second[:12] in m
        for m in warns
    )
    assert any(removed_at[:8] in m and "removed the waiver baseline" in m for m in warns)


def test_the_baseline_does_not_waive_a_label_change(git_lab) -> None:
    repo = git_lab
    _put(repo, "alpha.md", memory_text("Alpha", "mem-alpha-001", "Alpha rule", "Use alpha.",
                                       extra="").replace("sensitivity: internal", "sensitivity: restricted"))
    _commit(repo, "seed")
    _put(repo, "alpha.md", memory_text("Alpha", "mem-alpha-001", "Alpha rule", "Use alpha."))
    lowered = _commit(repo, "relabel", OLD)
    newest = _touch(repo, 1)
    _waive(repo, f'waived_through: "{newest}"\n')

    assert any(lowered[:8] in m and "sensitivity lowering" in m for m in _blockers(repo))


def test_a_listed_commit_still_waives_a_label_change(git_lab) -> None:
    repo = git_lab
    _put(repo, "alpha.md", memory_text("Alpha", "mem-alpha-001", "Alpha rule", "Use alpha.")
         .replace("sensitivity: internal", "sensitivity: restricted"))
    _commit(repo, "seed")
    _put(repo, "alpha.md", memory_text("Alpha", "mem-alpha-001", "Alpha rule", "Use alpha."))
    lowered = _commit(repo, "relabel")
    _waive(repo, f"waived_commits:\n  - {lowered}\n")

    assert not any("sensitivity lowering" in m for m in _blockers(repo))


# ---------------------------------------------------------------------------
# superseded_transition_waived_before is retired
# ---------------------------------------------------------------------------


def test_the_date_cutoff_waives_nothing_and_says_so(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    bad = _violate(repo, OLD)
    _touch(repo, 1)
    _waive(repo, "superseded_transition_waived_before: 2999-01-01\n")

    assert any(bad[:8] in m for m in _blockers(repo))
    said = [m for m in _warns(repo) if "superseded_transition_waived_before" in m]
    assert said and "waived_through" in said[0] and "no longer honored" in said[0]


def test_the_audit_window_setting_no_longer_limits_the_walk(git_lab) -> None:
    repo = git_lab
    _seeded(repo)
    bad = _violate(repo, OLD)
    _touch(repo, 1)
    (repo / ".memforge").mkdir()
    _put(repo, ".memforge/config.yaml", "audit:\n  audit_window_days: 30\n")
    _commit(repo, "memforge: config")

    assert any(bad[:8] in m for m in _blockers(repo))
