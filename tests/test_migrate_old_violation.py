"""A 1.x store with an old audit violation in its history: the audit now judges
every commit, so the migration stops on it until the store records a baseline
(SPEC.md "Audit waivers", `waived_through`)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from memforge.bundle_migrate import folder_format
from memforge.migrate import migrate

from tests._migrate_lab import (  # noqa: F401
    git_lab,
    memory_text,
    run_git,
    seed_store,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

OLD = "2020-01-01T00:00:00+00:00"


def _write(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


def _beta(status: str) -> str:
    extra = "superseded_by: [mem-alpha-001]\n" if status == "superseded" else ""
    return memory_text("Beta", "mem-beta-002", "Beta rule", "Use beta.", status=status, extra=extra)


def _old_violation(repo: Path, store: Path, monkeypatch) -> str:
    """A plain commit, dated years back, that moves a memory to `superseded`,
    then a plain commit that restores it: HEAD is clean, the history is not."""
    monkeypatch.setenv("GIT_COMMITTER_DATE", OLD)
    monkeypatch.setenv("GIT_AUTHOR_DATE", OLD)
    _write(store / "beta.md", _beta("superseded"))
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "tidy")
    bad = run_git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    monkeypatch.delenv("GIT_AUTHOR_DATE")
    _write(store / "beta.md", _beta("active"))
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "restore beta")
    return bad


def _baseline(repo: Path, store: Path, commit: str) -> None:
    (store / ".memforge").mkdir(exist_ok=True)
    _write(store / ".memforge" / "audit-waivers.yaml", f'waived_through: "{commit}"\n')
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "memforge: waiver")


def test_an_old_violation_stops_the_migration(git_lab, monkeypatch) -> None:
    repo = git_lab
    store = seed_store(repo)
    _old_violation(repo, store, monkeypatch)

    out = migrate(store)

    assert out.code == "audit_blocker"
    assert folder_format(store) == "1.x"


def test_a_baseline_lets_the_store_migrate(git_lab, monkeypatch) -> None:
    repo = git_lab
    store = seed_store(repo)
    _old_violation(repo, store, monkeypatch)
    _baseline(repo, store, run_git(repo, "rev-parse", "HEAD").strip())

    out = migrate(store)

    assert out.ok is True and out.code == ""
    assert folder_format(store) == "2.0"


def test_a_baseline_older_than_the_violation_does_not_let_the_store_migrate(git_lab, monkeypatch) -> None:
    repo = git_lab
    store = seed_store(repo)
    before = run_git(repo, "rev-parse", "HEAD").strip()
    _old_violation(repo, store, monkeypatch)
    _baseline(repo, store, before)

    out = migrate(store)

    assert out.code == "audit_blocker"
    assert folder_format(store) == "1.x"


def test_strict_audit_fails_on_an_old_violation_until_a_baseline_is_committed(git_lab, monkeypatch, capsys) -> None:
    from memforge.cli import audit

    repo = git_lab
    store = seed_store(repo)
    assert audit.main(["--path", str(store), "--strict"]) == 0
    _old_violation(repo, store, monkeypatch)
    capsys.readouterr()

    assert audit.main(["--path", str(store), "--strict"]) == 1
    assert "status->superseded transition on beta.md" in capsys.readouterr().out

    _baseline(repo, store, run_git(repo, "rev-parse", "HEAD").strip())
    assert audit.main(["--path", str(store), "--strict"]) == 0
    assert "waived through the baseline" in capsys.readouterr().out
