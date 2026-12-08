"""Tests for one migration run: swap, record, refusals and failure paths.

Each test asserts one behavior with a positive signal, re-reading
``src/memforge/migrate.py`` as the reference.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from memforge import migrate as mig
from memforge.bundle_build import BuildError, build
from memforge.bundle_migrate import folder_format
from memforge.bundle_verify import VerifyFailure, VerifyResult, verify_and_commit
from memforge._programs import find_program_outside
from memforge.migrate import PRE_TAG, migrate, swap

from tests._migrate_lab import (  # noqa: F401
    git_lab,
    memory_text,
    run_git,
    seed_store,
    set_config,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


# ---------------------------------------------------------------------------
# 1. The happy path: commit, tag, swap, move, rewrite
# ---------------------------------------------------------------------------


def test_migrate_commits_tags_and_swaps(git_lab):
    repo = git_lab
    store = seed_store(repo)
    before = run_git(repo, "rev-parse", "HEAD").strip()

    out = migrate(store)

    assert out.ok is True
    assert out.code == ""
    assert out.attempted is True
    assert run_git(repo, "rev-parse", "HEAD").strip() == out.commit
    assert (
        run_git(repo, "log", "-1", "--format=%s").strip()
        == "memforge: migrate 2.0"
    )
    assert run_git(repo, "rev-parse", "HEAD^").strip() == before
    assert run_git(repo, "rev-parse", PRE_TAG).strip() == before
    assert folder_format(store) == "2.0"
    assert os.path.isfile(store / ".archive" / "old.md")
    assert not os.path.isdir(store / "archive")
    alpha_text = (store / "alpha.md").read_text(encoding="utf-8")
    assert "x-memforge-uid: mem-alpha-001" in alpha_text
    # The bookkeeping files are ignored, so the tree is clean.
    assert run_git(repo, "status", "--porcelain").strip() == ""
    # The build worktree is gone again.
    assert len(run_git(repo, "worktree", "list").strip().splitlines()) == 1


# ---------------------------------------------------------------------------
# 2. A store inside a subfolder of the repository
# ---------------------------------------------------------------------------


def test_migrate_in_a_subfolder(git_lab):
    repo = git_lab
    store = seed_store(repo, "memories")

    out = migrate(store)

    assert out.ok is True
    assert folder_format(store) == "2.0"
    assert (
        run_git(repo, "ls-files", "memories/.archive/old.md").strip()
        == "memories/.archive/old.md"
    )
    # The exclude pattern carries the folder prefix.
    assert (
        run_git(
            repo, "check-ignore", "memories/.memforge/migration-2.0-links.json"
        ).strip()
        == "memories/.memforge/migration-2.0-links.json"
    )


# ---------------------------------------------------------------------------
# 3. The summary file counts every kind of change and names nothing
# ---------------------------------------------------------------------------


def test_summary_has_counts_and_names_nothing(git_lab):
    repo = git_lab
    store = seed_store(repo)

    out = migrate(store)

    assert out.ok is True
    text = (store / ".memforge" / "migration-2.0.txt").read_text(
        encoding="utf-8"
    ).replace("\r\n", "\n")
    assert text == (
        "memforge migrate 2.0\n"
        "memory files rewritten: 2\n"
        "index files written: 2\n"
        "config updated: 1\n"
        "archive files moved: 1\n"
        "link text changes: 1\n"
    )


# ---------------------------------------------------------------------------
# 4. The link mapping records the plain text that replaced the link
# ---------------------------------------------------------------------------


def test_link_mapping_records_the_plain_text(git_lab):
    repo = git_lab
    store = seed_store(repo)
    before = run_git(repo, "rev-parse", "HEAD").strip()

    out = migrate(store)

    assert out.ok is True
    data = json.loads(
        (store / ".memforge" / "migration-2.0-links.json").read_text(
            encoding="utf-8"
        )
    )
    assert data["version"] == 1
    assert data["base"] == before
    hunks = data["files"]["alpha.md"]
    assert len(hunks) == 1
    assert hunks[0]["op"] == "replace"
    assert hunks[0]["old"] == ["Use alpha. See [old](archive/old.md).\n"]
    assert hunks[0]["new"] == ["Use alpha. See old.\n"]
    # The mapping is local bookkeeping and is never committed.
    assert (
        run_git(repo, "ls-files", ".memforge/migration-2.0-links.json").strip()
        == ""
    )


# ---------------------------------------------------------------------------
# 5. A second run refuses with already_2_0
# ---------------------------------------------------------------------------


def test_second_run_reports_already_migrated(git_lab):
    repo = git_lab
    store = seed_store(repo)

    out = migrate(store)
    assert out.ok is True

    again = migrate(store)
    assert again.ok is False
    assert again.code == "already_2_0"
    assert again.attempted is False


# ---------------------------------------------------------------------------
# 6. A shared store migrates only after the confirmation
# ---------------------------------------------------------------------------


def test_shared_store_needs_the_confirmation(git_lab):
    repo = git_lab
    store = seed_store(repo)
    run_git(repo, "remote", "add", "origin", "https://example.invalid/x.git")
    before = run_git(repo, "rev-parse", "HEAD").strip()

    out = migrate(store)

    assert out.code == "shared_store_unconfirmed"
    assert out.attempted is False
    assert folder_format(store) == "1.x"
    assert run_git(repo, "rev-parse", "HEAD").strip() == before
    assert run_git(repo, "tag").strip() == ""

    confirmed = migrate(store, confirm_shared=True)
    assert confirmed.ok is True
    assert folder_format(store) == "2.0"


# ---------------------------------------------------------------------------
# 7. The automatic gate never migrates a shared store
# ---------------------------------------------------------------------------


def test_automatic_run_never_migrates_a_shared_store_even_when_confirmed(
    git_lab,
):
    repo = git_lab
    store = seed_store(repo)
    run_git(repo, "remote", "add", "origin", "https://example.invalid/x.git")

    out = migrate(store, automatic=True, confirm_shared=True)

    assert out.code == "shared_store"
    assert folder_format(store) == "1.x"


# ---------------------------------------------------------------------------
# 8. A preflight refusal stops before any build runs
# ---------------------------------------------------------------------------


def test_preflight_refusal_stops_before_any_build(git_lab, monkeypatch):
    repo = git_lab
    store = seed_store(repo)
    (store / "index.md").write_bytes(
        memory_text("Idx", "mem-idx-004", "Index", "x").encode("utf-8")
    )
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "add index")

    def no_build(folder):
        raise AssertionError("no build")

    monkeypatch.setattr(mig, "build", no_build)

    out = migrate(store)

    # the unlisted index.md is both an orphan memory (audit blocker, reported first) and a reserved name
    assert out.code == "audit_blocker"
    assert out.attempted is False


# ---------------------------------------------------------------------------
# 9. A branch that moved while the build ran discards the migration commit
# ---------------------------------------------------------------------------


def test_a_moved_branch_discards_the_build(git_lab, monkeypatch):
    repo = git_lab
    store = seed_store(repo)

    real = mig.verify_and_commit

    def moving(built):
        result = real(built)
        run_git(repo, "commit", "-q", "--allow-empty", "-m", "other")
        return result

    monkeypatch.setattr(mig, "verify_and_commit", moving)

    out = migrate(store)

    assert out.code == "branch_moved"
    assert out.attempted is True
    assert folder_format(store) == "1.x"
    assert run_git(repo, "tag").strip() == ""
    assert run_git(repo, "log", "-1", "--format=%s").strip() == "other"
    assert not os.path.exists(store / ".memforge" / "migration-2.0.txt")
    assert len(run_git(repo, "worktree", "list").strip().splitlines()) == 1


# ---------------------------------------------------------------------------
# 10. A dirty path the migration touches refuses the merge
# ---------------------------------------------------------------------------


def test_a_dirty_path_the_migration_touches_refuses_the_merge(git_lab):
    repo = git_lab
    store = seed_store(repo)
    with open(store / "alpha.md", "ab") as f:
        f.write("Edited after the commit.\n".encode("utf-8"))
    before = run_git(repo, "rev-parse", "HEAD").strip()

    out = migrate(store)

    assert out.code == "merge_refused"
    assert out.attempted is True
    alpha_text = (store / "alpha.md").read_text(encoding="utf-8")
    assert "Edited after the commit." in alpha_text
    assert folder_format(store) == "1.x"
    assert run_git(repo, "rev-parse", "HEAD").strip() == before


# ---------------------------------------------------------------------------
# 11. A dirty path the migration does not touch is kept
# ---------------------------------------------------------------------------


def test_a_dirty_path_the_migration_does_not_touch_is_kept(git_lab):
    repo = git_lab
    store = seed_store(repo)
    (store / "notes.txt").write_bytes(b"keep me\n")

    out = migrate(store)

    assert out.ok is True
    assert (store / "notes.txt").read_text(encoding="utf-8") == "keep me\n"
    assert run_git(repo, "status", "--porcelain").strip() == "?? notes.txt"


# ---------------------------------------------------------------------------
# 12. The swap keeps newer working-tree changes and reports them
# ---------------------------------------------------------------------------


def test_swap_reports_paths_written_after_the_merge(git_lab, monkeypatch):
    repo = git_lab
    store = seed_store(repo)
    git = find_program_outside("git", store)
    calls = []

    def fake(git_, top):
        calls.append(1)
        return {} if len(calls) == 1 else {"alpha.md": " M"}

    monkeypatch.setattr(mig, "_status_map", fake)

    with build(store) as built:
        res = verify_and_commit(built)
        assert res.commit
        sw = swap(built, res.commit, store, git)

    assert sw.ok is True
    assert sw.kept_newer == ("alpha.md",)
    assert run_git(repo, "rev-parse", "HEAD").strip() == res.commit


# ---------------------------------------------------------------------------
# 13. A write lock that cannot be taken stops the swap
# ---------------------------------------------------------------------------


def test_swap_reports_a_lock_that_cannot_be_taken(git_lab):
    repo = git_lab
    store = seed_store(repo)
    git = find_program_outside("git", store)

    target = repo.parent / "lockfile"
    target.write_bytes(b"lock target\n")
    try:
        (store / ".memforge" / "write.lock").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("no symlink privilege")

    with build(store) as built:
        res = verify_and_commit(built)
        sw = swap(built, res.commit, store, git)

    assert sw.ok is False
    assert sw.code == "lock_failed"
    assert folder_format(store) == "1.x"


# ---------------------------------------------------------------------------
# 14. An unreadable status after the merge is only a warning
# ---------------------------------------------------------------------------


def test_unreadable_status_after_the_merge_is_a_warning(git_lab, monkeypatch):
    repo = git_lab
    store = seed_store(repo)
    calls = []

    def fake(git_, top):
        calls.append(1)
        if len(calls) == 1:
            return {}
        raise BuildError("boom")

    monkeypatch.setattr(mig, "_status_map", fake)

    out = migrate(store)

    assert out.ok is True
    assert "status_unreadable" in out.warnings
    assert folder_format(store) == "2.0"


# ---------------------------------------------------------------------------
# 15. A failed record step is a warning, the run carries on
# ---------------------------------------------------------------------------


def test_a_record_failure_is_a_warning_not_a_failure(git_lab, monkeypatch):
    repo = git_lab
    store = seed_store(repo)

    def broken(git, top, patterns):
        raise OSError("no")

    monkeypatch.setattr(mig, "_add_excludes", broken)

    out = migrate(store)

    assert out.ok is True
    assert "exclude_failed" in out.warnings
    assert os.path.isfile(store / ".memforge" / "migration-2.0.txt")


# ---------------------------------------------------------------------------
# 16. A failed verification leaves the store unchanged
# ---------------------------------------------------------------------------


def test_verify_failure_leaves_the_store_unchanged(git_lab, monkeypatch):
    repo = git_lab
    store = seed_store(repo)
    before = run_git(repo, "rev-parse", "HEAD").strip()

    mig_result = VerifyResult(
        failures=(VerifyFailure("recall_mismatch", "", None, "x"),),
        commit=None,
    )

    def failing(built):
        return mig_result

    monkeypatch.setattr(mig, "verify_and_commit", failing)

    out = migrate(store)

    assert out.code == "verify_failed"
    assert out.detail == "recall_mismatch"
    assert out.attempted is True
    assert run_git(repo, "rev-parse", "HEAD").strip() == before
    assert folder_format(store) == "1.x"
    assert run_git(repo, "tag").strip() == ""


# ---------------------------------------------------------------------------
# 17. A linked git info folder is not written through
# ---------------------------------------------------------------------------


def test_a_linked_git_info_folder_is_not_written_through(git_lab):
    repo = git_lab
    store = seed_store(repo)
    elsewhere = repo.parent / "elsewhere"
    elsewhere.mkdir()
    shutil.rmtree(repo / ".git" / "info")
    try:
        (repo / ".git" / "info").symlink_to(elsewhere, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("no symlink privilege")

    out = migrate(store)

    assert out.ok is True
    # The positive control: the exclude guard ran and reported it.
    assert "exclude_failed" in out.warnings
    # Nothing was written outside the repository.
    assert os.listdir(elsewhere) == []


# ---------------------------------------------------------------------------
# 18. An unreadable HEAD after the merge is only a warning
# ---------------------------------------------------------------------------


def test_an_unreadable_head_after_the_merge_is_a_warning(git_lab, monkeypatch):
    repo = git_lab
    store = seed_store(repo)
    real_swap = mig.swap
    real_read = mig._read_git
    state = {"inside": False, "reads": 0}

    def wrapped_swap(built, commit, folder, git):
        state["inside"] = True
        try:
            return real_swap(built, commit, folder, git)
        finally:
            state["inside"] = False

    def fake_read(git, top, *args):
        if state["inside"] and "rev-parse" in args and "HEAD" in args:
            state["reads"] += 1
            if state["reads"] == 2:
                raise BuildError("boom")
        return real_read(git, top, *args)

    monkeypatch.setattr(mig, "swap", wrapped_swap)
    monkeypatch.setattr(mig, "_read_git", fake_read)

    out = migrate(store)

    assert out.ok is True
    assert "head_unreadable" in out.warnings
    assert folder_format(store) == "2.0"