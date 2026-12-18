"""A repository's own content filters and text-conversion drivers start nothing
when MemForge only reads.

A store's config can define `filter.<name>.clean` (and `.smudge`, `.process`)
and `diff.<name>.textconv`, and its `.gitattributes` selects them for any path.
Git runs them for `git status`, `git diff` against the work tree and `git add`.
The read paths therefore compare the work tree with raw bytes and never ask git
to apply an attribute. A command that writes a commit still runs filters, as git
does.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from memforge._worktree_state import changed_paths
from memforge.cli import _concurrency_audit as audit
from tests._migrate_lab import git_lab, memory_text, seed_store  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

posix_only = pytest.mark.skipif(os.name == "nt", reason="plants a shell script as the program")


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True)
    return done.stdout.decode("utf-8", "replace").strip()


def _plant_filters(repo: Path, tmp_path: Path) -> Path:
    """Select a filter and a textconv driver for every path, define them in the
    repository's config, and make git re-hash every tracked file. The marker
    file appears when either program runs."""
    marker = tmp_path / "program-ran"
    script = tmp_path / "planted.sh"
    script.write_text(f"#!/bin/sh\necho ran >> '{marker}'\ncat\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    (repo / ".gitattributes").write_text("* filter=planted diff=planted\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "attributes")
    for key in ("clean", "smudge", "process"):
        _git(repo, "config", f"filter.planted.{key}", str(script))
    _git(repo, "config", "diff.planted.textconv", str(script))
    # A file whose size and time still match the index is not re-read; move
    # both so a command that applies filters would run them.
    time.sleep(1.1)
    for path in repo.rglob("*"):
        if path.is_file() and ".git" not in path.relative_to(repo).parts:
            os.utime(path, None)
    os.utime(repo / ".git" / "index", (1, 1))
    return marker


@posix_only
def test_the_waiver_check_runs_no_clean_filter(git_lab, tmp_path) -> None:
    repo = git_lab
    waiver = repo / ".memforge" / "audit-waivers.yaml"
    waiver.parent.mkdir()
    waiver.write_text("waived_commits: []\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    marker = _plant_filters(repo, tmp_path)

    differs = audit._worktree_differs(shutil.which("git"), repo, ".memforge/audit-waivers.yaml")

    assert not marker.exists()
    assert differs is False


@posix_only
def test_memory_audit_runs_no_filter_or_text_conversion(git_lab, tmp_path, capsys) -> None:
    from memforge.cli.audit import main

    repo = git_lab
    (repo / "beta.md").write_text(
        memory_text("Beta", "mem-beta-002", "Beta rule", "Use beta.")
    )
    waiver = repo / ".memforge" / "audit-waivers.yaml"
    waiver.parent.mkdir()
    waiver.write_text("waived_commits: []\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    marker = _plant_filters(repo, tmp_path)

    main(["--strict", "--path", str(repo)])

    assert not marker.exists()


@posix_only
def test_memory_dlp_scan_runs_no_filter_or_text_conversion(git_lab, tmp_path, monkeypatch) -> None:
    from memforge.cli.dlp_scan import main

    repo = git_lab
    (repo / "beta.md").write_text(memory_text("Beta", "mem-beta-002", "Beta rule", "Use beta."))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    marker = _plant_filters(repo, tmp_path)
    (repo / "beta.md").write_text(memory_text("Beta", "mem-beta-002", "Beta rule", "Use beta 2."))
    _git(repo, "add", "beta.md")  # staging runs the planted filter, as git does
    marker.unlink(missing_ok=True)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "argv", ["memory-dlp-scan", "--staged"])

    main()

    assert not marker.exists()


@posix_only
def test_migrate_dry_run_runs_no_filter_or_text_conversion(git_lab, tmp_path, capsys) -> None:
    from memforge.cli.migrate import main

    repo = git_lab
    store = seed_store(repo)
    marker = _plant_filters(repo, tmp_path)

    main(["--memory-root", str(store), "--dry-run"])
    main(["--memory-root", str(store), "--revert", "--dry-run"])

    assert not marker.exists()


# --- the replacement answers what status answered ---------------------------------


def _committed(repo: Path) -> None:
    (repo / "a.md").write_text("a\n")
    (repo / "sub").mkdir()
    (repo / "sub" / "b.md").write_text("b\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")


def test_a_clean_tree_has_no_changed_path(git_lab) -> None:
    _committed(git_lab)

    assert changed_paths("git", git_lab) == set()


def test_edited_deleted_staged_untracked_and_ignored_paths_are_reported(git_lab) -> None:
    repo = git_lab
    _committed(repo)
    (repo / ".gitignore").write_text("skip.md\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore")
    (repo / "a.md").write_text("edited\n")
    (repo / "sub" / "b.md").unlink()
    (repo / "staged.md").write_text("s\n")
    _git(repo, "add", "staged.md")
    (repo / "loose.md").write_text("l\n")
    (repo / "skip.md").write_text("i\n")

    assert changed_paths("git", repo) == {"a.md", "sub/b.md", "staged.md", "loose.md"}
    assert changed_paths("git", repo, ignored=True) == {
        "a.md", "sub/b.md", "staged.md", "loose.md", "skip.md",
    }
    assert changed_paths("git", repo, "a.md") == {"a.md"}
    assert changed_paths("git", repo, "sub/b.md", ignored=True) == {"sub/b.md"}


def test_a_repository_with_no_commit_reports_what_is_staged_and_untracked(git_lab) -> None:
    repo = git_lab
    (repo / "x.md").write_text("x\n")
    _git(repo, "add", "x.md")
    (repo / "y.md").write_text("y\n")

    assert changed_paths("git", repo) == {"x.md", "y.md"}


def test_a_file_that_differs_only_in_line_endings_is_not_changed(git_lab) -> None:
    repo = git_lab
    _committed(repo)
    (repo / "a.md").write_bytes(b"a\r\n")

    assert changed_paths("git", repo) == set()


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_a_changed_link_is_reported(git_lab) -> None:
    repo = git_lab
    os.symlink("a.md", repo / "link.md")
    (repo / "a.md").write_text("a\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    assert changed_paths("git", repo) == set()

    (repo / "link.md").unlink()
    os.symlink("elsewhere.md", repo / "link.md")

    assert changed_paths("git", repo) == {"link.md"}


@pytest.mark.skipif(os.name == "nt", reason="needs an executable bit")
def test_an_executable_bit_change_is_reported_when_the_repository_tracks_modes(git_lab) -> None:
    repo = git_lab
    _committed(repo)
    _git(repo, "config", "core.filemode", "true")
    (repo / "a.md").chmod(0o755)

    assert changed_paths("git", repo) == {"a.md"}

    _git(repo, "config", "core.filemode", "false")
    assert changed_paths("git", repo) == set()


@pytest.fixture
def with_submodule(git_lab, tmp_path):
    inner = tmp_path / "inner"
    inner.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@example.com"), ("config", "user.name", "T")):
        subprocess.run(["git", "-C", str(inner), *args], check=True)
    (inner / "i.md").write_text("i\n")
    subprocess.run(["git", "-C", str(inner), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(inner), "commit", "-q", "-m", "inner"], check=True)
    repo = git_lab
    _committed(repo)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "protocol.file.allow=always", "submodule", "add", "-q",
         str(inner), "mod"], check=True, capture_output=True,
    )
    _git(repo, "commit", "-q", "-m", "add the submodule")
    return repo


def test_a_clean_submodule_is_not_reported(with_submodule) -> None:
    assert changed_paths("git", with_submodule) == set()


def test_an_edited_file_in_a_submodule_is_reported(with_submodule) -> None:
    (with_submodule / "mod" / "i.md").write_text("edited\n")

    assert changed_paths("git", with_submodule) == {"mod"}


def test_an_untracked_file_in_a_submodule_is_reported(with_submodule) -> None:
    (with_submodule / "mod" / "new.md").write_text("n\n")

    assert changed_paths("git", with_submodule) == {"mod"}


def test_a_submodule_at_another_commit_is_reported(with_submodule) -> None:
    mod = with_submodule / "mod"
    for args in (("config", "user.email", "t@example.com"), ("config", "user.name", "T")):
        subprocess.run(["git", "-C", str(mod), *args], check=True)
    (mod / "i.md").write_text("moved\n")
    subprocess.run(["git", "-C", str(mod), "commit", "-q", "-am", "move"], check=True)

    assert changed_paths("git", with_submodule) == {"mod"}


def test_a_submodule_that_was_never_initialized_is_not_reported(with_submodule, tmp_path) -> None:
    copy = tmp_path / "copy"
    subprocess.run(["git", "clone", "-q", str(with_submodule), str(copy)], check=True, capture_output=True)

    assert changed_paths("git", copy) == set()
