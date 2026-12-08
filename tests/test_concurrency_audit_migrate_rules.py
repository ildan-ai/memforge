"""Tier 2 concurrency-audit tests for the migrate-only rule kinds.

The kinds `migrate memory deletion`, `migrate value change` and
`migrate direction repeat` fire only on a commit whose subject is
`memforge: migrate 2.0` or `memforge: migrate 1.x`: a migrate commit must
move the store between the 1.x and 2.0 forms without deleting a memory,
changing a value, or repeating the same direction inside the alternation
window.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from memforge.cli._concurrency_audit import tier2_findings
from tests._two_form import make_pair

_CONFIG_1X = 'spec_version: "1.0.0"\nmigrate:\n  auto: true\n'
_CONFIG_2_0 = 'spec_version: "2.0.0"\nmigrate:\n  auto: false\n'


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "core.symlinks", "false")
    mem = repo / "mem"
    mem.mkdir()
    return repo, mem


def _load(mem: Path, source: Path) -> None:
    for child in mem.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    shutil.copytree(source, mem, dirs_exist_ok=True)


def _config(mem: Path, text: str) -> None:
    path = mem / ".memforge" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _commit_at(repo: Path, subject: str, when: str) -> None:
    env = dict(os.environ)
    env["GIT_AUTHOR_DATE"] = when
    env["GIT_COMMITTER_DATE"] = when
    _git(repo, "add", "-A")
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", subject],
        check=True, capture_output=True, text=True, env=env,
    )


def _commit(repo: Path, subject: str, days_ago: float = 0.0) -> None:
    when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    _commit_at(repo, subject, when)


def _blockers(findings: list[tuple[str, str]], kind: str) -> list[str]:
    """BLOCKER messages of one kind for the commits under test (the seed
    commit is the fixture)."""
    return [
        message
        for severity, message in findings
        if severity == "BLOCKER" and kind in message and "('seed')" not in message
    ]


def _seed_1x(repo: Path, mem: Path, pair) -> None:
    _load(mem, pair.one)
    _config(mem, _CONFIG_1X)
    _commit(repo, "seed", days_ago=400.0)


def _seed_2_0(repo: Path, mem: Path, pair) -> None:
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "seed", days_ago=400.0)


def _edit(mem: Path, name: str, old: str, new: str) -> None:
    path = mem / name
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")


def _body_edit(mem: Path, name: str) -> None:
    path = mem / name
    path.write_text(
        path.read_text(encoding="utf-8") + "Extra line.\n",
        encoding="utf-8", newline="\n",
    )


def _short(repo: Path, rev: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--short=8", rev],
        check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


_PLAIN_NOTE = (
    "---\nname: Plain\ndescription: A plain note.\ntype: reference\ntier: detail\n"
    "---\n\nBody.\n"
)


@pytest.mark.parametrize("form", ["1x", "2.0"])
def test_migrate_commit_deleting_a_memory_blocks(lab, tmp_path, form) -> None:
    """A migrate commit that deletes a memory is a migrate memory deletion."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    if form == "1x":
        _seed_1x(repo, mem, pair)
        subject = "memforge: migrate 2.0"
    else:
        _seed_2_0(repo, mem, pair)
        subject = "memforge: migrate 1.x"
    (mem / "detail_c.md").unlink()
    _commit(repo, subject, days_ago=1.0)
    blockers = _blockers(tier2_findings(mem), "migrate memory deletion")
    assert any("detail_c.md" in message for message in blockers), blockers


@pytest.mark.parametrize("form", ["1x", "2.0"])
def test_migrate_commit_changing_a_value_blocks(lab, tmp_path, form) -> None:
    """A migrate commit that changes a memory's value is a migrate value change."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    if form == "1x":
        _seed_1x(repo, mem, pair)
        subject = "memforge: migrate 2.0"
        _edit(mem, "decision_a.md", "owner: team", "owner: other")
    else:
        _seed_2_0(repo, mem, pair)
        subject = "memforge: migrate 1.x"
        _edit(
            mem,
            "decision_a.md",
            "x-memforge-owner: team",
            "x-memforge-owner: other",
        )
    _commit(repo, subject, days_ago=1.0)
    assert _blockers(tier2_findings(mem), "migrate value change") != []


def test_migrate_commit_changing_a_value_type_blocks(lab, tmp_path) -> None:
    """A value that changes type (true to 1) is a change, though 1 == True in Python."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _edit(mem, "decision_a.md", "pinned: true", "pinned: 1")
    _commit(repo, "memforge: migrate 2.0", days_ago=1.0)
    assert _blockers(tier2_findings(mem), "migrate value change") != []


def test_clean_migration_has_no_migrate_blocker(lab, tmp_path) -> None:
    """A migration that only changes the store form and the two migrate keys
    must carry no migrate blocker of any kind."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0", days_ago=2.0)
    findings = tier2_findings(mem)
    for kind in ("migrate memory deletion", "migrate value change", "migrate direction repeat"):
        assert _blockers(findings, kind) == []
    assert _blockers(findings, "") == []


def test_migration_and_revert_alternate_cleanly(lab, tmp_path) -> None:
    """A migration to 2.0 and one back to 1.x alternate: no direction repeat."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0", days_ago=5.0)
    _load(mem, pair.one)
    _config(mem, _CONFIG_1X)
    _commit(repo, "memforge: migrate 1.x", days_ago=2.0)
    findings = tier2_findings(mem)
    for kind in ("migrate memory deletion", "migrate value change", "migrate direction repeat"):
        assert _blockers(findings, kind) == []


def test_same_direction_twice_inside_the_window_blocks(lab, tmp_path) -> None:
    """Two migrate commits in the same direction inside the window repeat."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0", days_ago=10.0)
    _body_edit(mem, "decision_a.md")
    _commit(repo, "memforge: migrate 2.0", days_ago=3.0)
    repeat = _blockers(tier2_findings(mem), "migrate direction repeat")
    assert len(repeat) == 1, repeat
    # Both subjects are equal, so the finding must name the second commit.
    assert repeat[0].startswith(f"commit {_short(repo, 'HEAD')} (")


def test_same_direction_after_the_window_is_clean(lab, tmp_path) -> None:
    """Two migrate commits in the same direction far apart do not repeat."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0", days_ago=70.0)
    _body_edit(mem, "decision_a.md")
    _commit(repo, "memforge: migrate 2.0", days_ago=20.0)
    assert _blockers(tier2_findings(mem), "migrate direction repeat") == []


def test_an_older_migrate_commit_outside_the_audit_window_still_counts(lab, tmp_path) -> None:
    """The alternation check sees a migrate commit older than the audit window."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0", days_ago=40.0)
    _body_edit(mem, "decision_a.md")
    _commit(repo, "memforge: migrate 2.0", days_ago=20.0)
    repeat = _blockers(tier2_findings(mem), "migrate direction repeat")
    assert len(repeat) == 1, repeat


def test_alternation_window_restarts_after_ninety_days(lab, tmp_path) -> None:
    """A repeat more than ninety days after the run's first migrate commit
    restarts the alternation window, so it is not a repeat."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0", days_ago=100.0)
    _body_edit(mem, "decision_a.md")
    _commit(repo, "memforge: migrate 1.x", days_ago=75.0)
    _body_edit(mem, "decision_a.md")
    _commit(repo, "memforge: migrate 2.0", days_ago=50.0)
    _body_edit(mem, "decision_a.md")
    _commit(repo, "memforge: migrate 1.x", days_ago=25.0)
    _body_edit(mem, "decision_a.md")
    _commit(repo, "memforge: migrate 1.x", days_ago=1.0)
    assert _blockers(tier2_findings(mem, audit_window_days=200), "migrate direction repeat") == []


def test_same_direction_inside_the_ninety_day_cap_blocks(lab, tmp_path) -> None:
    """A repeat within ninety days of the run's first migrate commit repeats."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0", days_ago=100.0)
    _body_edit(mem, "decision_a.md")
    _commit(repo, "memforge: migrate 1.x", days_ago=80.0)
    _body_edit(mem, "decision_a.md")
    _commit(repo, "memforge: migrate 1.x", days_ago=60.0)
    repeat = _blockers(tier2_findings(mem, audit_window_days=200), "migrate direction repeat")
    assert len(repeat) == 1, repeat


def test_a_commit_dated_before_its_parent_does_not_make_a_false_repeat(lab, tmp_path) -> None:
    """A child commit dated earlier than its parent is compared by real time,
    so the two migrate commits 90 days apart do not repeat."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0", days_ago=10.0)
    _body_edit(mem, "decision_a.md")
    _commit(repo, "memforge: migrate 2.0", days_ago=100.0)
    assert _blockers(tier2_findings(mem, audit_window_days=200), "migrate direction repeat") == []


def test_the_thirty_day_gap_is_inclusive(lab, tmp_path) -> None:
    """A repeat exactly thirty days after the previous migrate commit is still
    inside the window, so it repeats."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit_at(repo, "memforge: migrate 2.0", "2021-03-01T12:00:00+00:00")
    _body_edit(mem, "decision_a.md")
    _commit_at(repo, "memforge: migrate 2.0", "2021-03-31T12:00:00+00:00")
    repeat = _blockers(tier2_findings(mem, audit_window_days=20000), "migrate direction repeat")
    assert len(repeat) == 1, repeat


def test_one_second_past_thirty_days_restarts_the_window(lab, tmp_path) -> None:
    """A repeat one second past thirty days after the previous migrate commit
    is outside the window, so it does not repeat."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit_at(repo, "memforge: migrate 2.0", "2021-03-01T12:00:00+00:00")
    _body_edit(mem, "decision_a.md")
    _commit_at(repo, "memforge: migrate 2.0", "2021-03-31T12:00:01+00:00")
    repeat = _blockers(tier2_findings(mem, audit_window_days=20000), "migrate direction repeat")
    assert repeat == []


def test_equal_dated_migrate_commits_keep_their_history_order(lab, tmp_path) -> None:
    """Migrate commits sharing one timestamp are ordered by history, so the
    third commit is the one that repeats the direction."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    when = "2021-03-01T12:00:00+00:00"
    _body_edit(mem, "decision_a.md")
    _commit_at(repo, "memforge: migrate 2.0", when)
    _body_edit(mem, "decision_a.md")
    _commit_at(repo, "memforge: migrate 1.x", when)
    _body_edit(mem, "decision_a.md")
    _commit_at(repo, "memforge: migrate 1.x", when)
    repeat = _blockers(tier2_findings(mem, audit_window_days=20000), "migrate direction repeat")
    assert len(repeat) == 1, repeat
    assert repeat[0].startswith(f"commit {_short(repo, 'HEAD')} (")


def test_migrate_move_between_archive_names_is_not_a_deletion(lab, tmp_path) -> None:
    """A migration that moves archive/ to .archive/ deletes no memory."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0", days_ago=1.0)
    assert _blockers(tier2_findings(mem), "migrate memory deletion") == []


def test_uidless_memory_moved_between_archive_names_is_not_a_deletion(lab, tmp_path) -> None:
    """A memory without a uid that a migration moves between the archive
    folder names is neither a deletion nor a value change."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    (mem / "archive").mkdir(exist_ok=True)
    (mem / "archive" / "plain.md").write_text(_PLAIN_NOTE, encoding="utf-8", newline="\n")
    _commit(repo, "chore: add plain note", days_ago=399.0)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    (mem / ".archive").mkdir(exist_ok=True)
    (mem / ".archive" / "plain.md").write_text(_PLAIN_NOTE, encoding="utf-8", newline="\n")
    _commit(repo, "memforge: migrate 2.0", days_ago=1.0)
    findings = tier2_findings(mem)
    assert _blockers(findings, "migrate memory deletion") == []
    assert _blockers(findings, "migrate value change") == []


def test_unprefixed_deletion_has_no_migrate_kind(lab, tmp_path) -> None:
    """A deletion without the migrate prefix carries no migrate-kind finding."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    (mem / "detail_c.md").unlink()
    _commit(repo, "chore: remove a note", days_ago=1.0)
    assert _blockers(tier2_findings(mem), "migrate") == []


def test_migrate_with_unknown_argument_has_no_migrate_kind(lab, tmp_path) -> None:
    """`memforge: migrate 3.0` grants no migrate exemption."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    (mem / "detail_c.md").unlink()
    _commit(repo, "memforge: migrate 3.0", days_ago=1.0)
    assert _blockers(tier2_findings(mem), "migrate memory deletion") == []