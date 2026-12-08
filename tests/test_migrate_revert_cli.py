"""Tests for ``memforge migrate --revert`` at the command line level.

Each test asserts one behavior with a positive signal, re-reading
``src/memforge/cli/migrate.py`` as the reference.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from memforge.bundle_migrate import folder_format
from memforge.cli.migrate import main

from tests._migrate_lab import (  # noqa: F401
    git_lab,
    run_git,
    seed_store,
    set_config,
    memory_text,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _migrated(repo: Path) -> Path:
    """Seed a 1.x store, migrate it through ``main``, and return the store."""
    store = seed_store(repo)
    assert main(["--memory-root", str(store)]) == 0
    return store


def _snapshot(repo: Path) -> tuple[str, str, str]:
    """A cheap before/after snapshot of the repository state."""
    return (
        run_git(repo, "status", "--porcelain", "--ignored"),
        run_git(repo, "rev-parse", "HEAD").strip(),
        run_git(repo, "worktree", "list"),
    )


# ---------------------------------------------------------------------------
# 1. The dry run: the plan on stdout, nothing changed
# ---------------------------------------------------------------------------


def test_revert_dry_run_prints_the_plan_and_changes_nothing(git_lab, capsys):
    repo = git_lab
    store = _migrated(repo)
    before = _snapshot(repo)

    rc = main(["--memory-root", str(store), "--revert", "--dry-run"])

    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert "format: 2.0" in lines
    assert "memories to convert to 1.0 form: 2" in lines
    assert "deprecated memories to move into archive/: 0" in lines
    assert "files in .archive/ to move back to archive/: 1" in lines
    assert "generated index.md files to remove: 1" in lines
    assert "links that can be restored: 1" in lines
    assert "revert: ready" in lines
    assert _snapshot(repo) == before
    assert folder_format(store) == "2.0"


# ---------------------------------------------------------------------------
# 2. The real run: what it did, on one line each
# ---------------------------------------------------------------------------


def test_revert_runs_and_says_what_it_did(git_lab, capsys):
    repo = git_lab
    store = _migrated(repo)

    rc = main(["--memory-root", str(store), "--revert"])

    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    reverted = [line for line in lines if line.startswith("reverted to the 1.x format (commit ")]
    assert len(reverted) == 1
    assert (
        "memories converted: 2; deprecated moved: 0; links restored: 1; "
        "links left as text: 0"
    ) in lines
    assert any(line.startswith("migrate.auto is now false") for line in lines)
    assert folder_format(store) == "1.x"
    commit_id = reverted[0].split("(commit ", 1)[1].rstrip(")")
    assert len(commit_id) == 12
    int(commit_id, 16)
    assert run_git(repo, "rev-parse", "HEAD").strip().startswith(commit_id)


# ---------------------------------------------------------------------------
# 3. Reverting a folder that is already 1.x
# ---------------------------------------------------------------------------


def test_revert_on_a_1x_folder_is_not_an_error(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)

    assert main(["--memory-root", str(store), "--revert"]) == 0
    assert "nothing to revert" in capsys.readouterr().out

    assert main(["--memory-root", str(store), "--revert", "--dry-run"]) == 0
    assert "nothing to revert" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 4. An existing archive folder blocks the revert
# ---------------------------------------------------------------------------


def test_revert_dry_run_blocked_by_an_existing_archive_folder(git_lab, capsys):
    repo = git_lab
    store = _migrated(repo)
    (store / "archive").mkdir()

    rc = main(["--memory-root", str(store), "--revert", "--dry-run"])

    assert rc == 1
    captured = capsys.readouterr()
    assert "revert: blocked" in captured.out
    assert "  archive_target_exists" in captured.out

    assert main(["--memory-root", str(store), "--revert"]) == 1
    assert "not reverted (archive_target_exists)" in capsys.readouterr().err
    assert folder_format(store) == "2.0"


# ---------------------------------------------------------------------------
# 5. The shared-store confirmation flag does not carry over to --revert
# ---------------------------------------------------------------------------


def test_the_confirmation_flag_does_not_apply_to_revert(git_lab, capsys):
    repo = git_lab
    store = _migrated(repo)

    rc = main(["--memory-root", str(store), "--revert", "--confirm-clients-upgraded"])

    assert rc == 2
    assert "does not apply to --revert" in capsys.readouterr().err
    assert folder_format(store) == "2.0"


# ---------------------------------------------------------------------------
# 6. A config that cannot be parsed
# ---------------------------------------------------------------------------


def test_unparseable_spec_version_in_the_revert_dry_run(git_lab, capsys):
    repo = git_lab
    store = _migrated(repo)
    set_config(store, 'spec_version: "abc"\n')

    rc = main(["--memory-root", str(store), "--revert", "--dry-run"])

    assert rc == 1
    captured = capsys.readouterr()
    assert "bad_spec_version" in captured.err
    assert "format: unknown" in captured.out


# ---------------------------------------------------------------------------
# 7. After the revert, the forward migration still runs by hand
# ---------------------------------------------------------------------------


def test_forward_command_still_works_after_a_revert(git_lab, capsys):
    repo = git_lab
    store = _migrated(repo)
    assert main(["--memory-root", str(store), "--revert"]) == 0
    capsys.readouterr()

    rc = main(["--memory-root", str(store)])

    assert rc == 0
    capsys.readouterr()
    assert folder_format(store) == "2.0"