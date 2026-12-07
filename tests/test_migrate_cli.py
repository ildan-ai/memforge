"""Tests for the ``memforge migrate`` command line."""

from __future__ import annotations

import os
import re
import shutil

import pytest

from tests._migrate_lab import (  # noqa: F401
    git_lab,
    memory_text,
    run_git,
    seed_store,
    set_config,
)
from memforge.bundle_migrate import folder_format
from memforge.cli.migrate import main

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _add_remote(repo) -> None:
    run_git(repo, "remote", "add", "origin", "https://example.invalid/repo.git")


def _snapshot(repo, store):
    return (
        run_git(repo, "status", "--porcelain", "--ignored"),
        run_git(repo, "rev-parse", "HEAD"),
        run_git(repo, "worktree", "list"),
        sorted(os.listdir(store)),
        run_git(repo, "tag"),
    )


def test_dry_run_prints_the_plan_and_changes_nothing(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    before = _snapshot(repo, store)

    rc = main(["--memory-root", str(store), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    lines = out.splitlines()
    for expected in (
        "format: 1.x",
        "memories: 2 live, 1 archived",
        "archive folder: archive/ would become .archive/",
        "store: single machine",
        "automatic migration: runs after the next write",
        "manual migration: ready",
    ):
        assert expected in lines
    assert _snapshot(repo, store) == before
    assert folder_format(store) == "1.x"


def test_dry_run_lists_each_refusal_once(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    (store / "index.md").write_bytes(
        memory_text("Idx", "mem-idx-004", "Index", "x").encode("utf-8")
    )
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "add reserved index")

    rc = main(["--memory-root", str(store), "--dry-run"])

    out = capsys.readouterr().out
    lines = out.splitlines()
    assert rc == 1
    assert "manual migration: blocked" in lines
    assert len([l for l in lines if l.startswith("  reserved_name")]) == 1
    # the unlisted index.md is both an orphan memory (audit blocker, reported first) and a reserved name
    assert "automatic migration: does not run (audit_blocker)" in lines


def test_dry_run_on_a_shared_store_names_the_flag(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    _add_remote(repo)

    rc = main(["--memory-root", str(store), "--dry-run"])

    out = capsys.readouterr().out
    lines = out.splitlines()
    assert rc == 0
    assert "store: shared (a remote or a signer list)" in lines
    assert "automatic migration: does not run (shared_store)" in lines
    assert any("--confirm-clients-upgraded" in l for l in lines)


def test_dry_run_on_a_migrated_store(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    set_config(store, 'spec_version: "2.0.0"\n')

    rc = main(["--memory-root", str(store), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "nothing to migrate" in out


def test_run_migrates_and_says_how_to_undo(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)

    rc = main(["--memory-root", str(store)])

    out = capsys.readouterr().out
    lines = out.splitlines()
    assert rc == 0
    assert any(l.startswith("migrated to MemForge 2.0 (commit ") for l in lines)
    assert "undo: memforge migrate --revert" in lines
    assert folder_format(store) == "2.0"
    head = run_git(repo, "rev-parse", "HEAD").strip()
    commit_line = next(
        l for l in lines if l.startswith("migrated to MemForge 2.0 (commit ")
    )
    commit_id = commit_line.split("commit ", 1)[1].rstrip(")")
    assert re.fullmatch(r"[0-9a-f]{12}", commit_id)
    assert head.startswith(commit_id)


def test_run_refused_shared_store_names_the_code_and_the_store_is_unchanged(
    git_lab, capsys
):
    repo = git_lab
    store = seed_store(repo)
    _add_remote(repo)
    before_head = run_git(repo, "rev-parse", "HEAD")

    rc = main(["--memory-root", str(store)])

    captured = capsys.readouterr()
    assert rc == 1
    assert "shared_store_unconfirmed" in captured.err
    assert "--dry-run" in captured.err
    assert "migrated" not in captured.out
    assert run_git(repo, "rev-parse", "HEAD") == before_head
    assert folder_format(store) == "1.x"


def test_run_with_the_confirmation_migrates_a_shared_store(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    _add_remote(repo)

    rc = main(["--memory-root", str(store), "--confirm-clients-upgraded"])

    assert rc == 0
    assert folder_format(store) == "2.0"


def test_run_on_a_migrated_store_is_not_an_error(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    assert main(["--memory-root", str(store)]) == 0
    capsys.readouterr()

    rc = main(["--memory-root", str(store)])

    out = capsys.readouterr().out
    assert rc == 0
    assert "nothing to migrate" in out


def test_blocked_store_exit_code_and_message(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    (store / "index.md").write_bytes(
        memory_text("Idx", "mem-idx-004", "Index", "x").encode("utf-8")
    )
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "add reserved index")
    before_head = run_git(repo, "rev-parse", "HEAD")

    rc = main(["--memory-root", str(store)])

    captured = capsys.readouterr()
    assert rc == 1
    # the unlisted index.md is both an orphan memory (audit blocker, reported first) and a reserved name
    assert "not migrated (audit_blocker)" in captured.err
    assert folder_format(store) == "1.x"
    assert run_git(repo, "rev-parse", "HEAD") == before_head


def test_memory_root_must_be_a_folder(git_lab, capsys):
    repo = git_lab

    rc = main(["--memory-root", str(repo / "no-such-folder")])

    captured = capsys.readouterr()
    assert rc == 2
    assert "is not a folder" in captured.err


def test_unparseable_spec_version_is_reported_on_stderr(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    set_config(store, 'spec_version: "abc"\n')

    rc = main(["--memory-root", str(store), "--dry-run"])

    captured = capsys.readouterr()
    assert rc == 1
    assert "bad_spec_version" in captured.err
    assert "format: unknown" in captured.out


def test_unknown_option_is_a_usage_error(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)

    with pytest.raises(SystemExit) as exc:
        main(["--memory-root", str(store), "--no-such-flag"])

    assert exc.value.code == 2