"""Tests for the automatic run after a write and its notices.

Covers ``auto_migrate_after_write``, the migrate-state bookkeeping behind
the backoff, the migration notice window and the expiry of the link
mapping.  The store fixtures come from ``tests._migrate_lab``.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import pytest

from tests._migrate_lab import (  # noqa: F401
    git_lab,
    memory_text,
    run_git,
    seed_store,
    set_config,
)
from memforge import migrate as mig
from memforge.bundle_migrate import folder_format
from memforge.migrate import (
    MIGRATED_NOTICE,
    LINKS_KEEP_SECONDS,
    NOTICE_SECONDS,
    QUIET_SECONDS,
    Outcome,
    auto_migrate_after_write,
    expire_link_mapping,
    migrate,
    migration_notice,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


# ---------------------------------------------------------------------------
# The happy path and its output discipline
# ---------------------------------------------------------------------------


def test_auto_migrates_and_prints_to_stderr_only(git_lab, capsys):
    store = seed_store(git_lab)
    out = auto_migrate_after_write(store)
    assert out.ok
    assert folder_format(store) == "2.0"
    cap = capsys.readouterr()
    assert cap.out == ""
    assert MIGRATED_NOTICE in cap.err
    assert not (store / ".memforge" / "migrate-state.json").exists()


def test_non_interactive_call_prints_nothing(git_lab, capsys):
    store = seed_store(git_lab)
    out = auto_migrate_after_write(store, interactive=False)
    assert out.ok
    cap = capsys.readouterr()
    assert cap.out == ""
    assert cap.err == ""
    assert folder_format(store) == "2.0"


# ---------------------------------------------------------------------------
# The cheap gates: shared store, opt-out, bad value, already migrated
# ---------------------------------------------------------------------------


def test_shared_store_gets_a_one_line_notice_and_no_preflight(
    git_lab, monkeypatch, capsys
):
    repo = git_lab
    store = seed_store(repo)
    run_git(repo, "remote", "add", "origin", "https://example.invalid/x.git")

    def refuse(folder, **kwargs):
        raise AssertionError("preflight must not run")

    monkeypatch.setattr(mig, "preflight", refuse)
    out = auto_migrate_after_write(store)
    assert out.code == "shared_store"
    err = capsys.readouterr().err
    assert err.strip().count("\n") == 0
    assert "(shared_store)" in err
    assert "memforge migrate --dry-run" in err
    assert folder_format(store) == "1.x"


def test_opt_out_is_silent(git_lab, capsys):
    store = seed_store(git_lab)
    set_config(store, 'spec_version: "1.0.0"\nmigrate:\n  auto: false\n')
    out = auto_migrate_after_write(store)
    assert out.code == "auto_disabled"
    assert capsys.readouterr().err == ""
    assert folder_format(store) == "1.x"


def test_a_value_that_is_not_a_boolean_is_named(git_lab, capsys):
    store = seed_store(git_lab)
    set_config(store, 'spec_version: "1.0.0"\nmigrate:\n  auto: "false"\n')
    out = auto_migrate_after_write(store)
    assert out.code == "auto_invalid"
    assert "(auto_invalid)" in capsys.readouterr().err
    assert folder_format(store) == "1.x"


def test_already_migrated_is_silent(git_lab, capsys):
    store = seed_store(git_lab)
    assert migrate(store).ok
    capsys.readouterr()  # discard the manual run's notice
    out = auto_migrate_after_write(store)
    assert out.code == "already_2_0"
    assert capsys.readouterr().err == ""


# ---------------------------------------------------------------------------
# Failures stay out of the writer
# ---------------------------------------------------------------------------


def test_a_failing_run_never_raises(git_lab, monkeypatch, capsys):
    store = seed_store(git_lab)

    def explode(folder, **kwargs):
        raise RuntimeError("secret path in message")

    monkeypatch.setattr(mig, "migrate", explode)
    out = auto_migrate_after_write(store)
    assert out.code == "migrate_error"
    assert out.detail == "RuntimeError"
    err = capsys.readouterr().err
    assert "migrate_error" in err
    assert "secret path" not in err


def test_preflight_failure_gets_a_notice(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    (store / "index.md").write_text(
        memory_text("Idx", "mem-idx-004", "Index", "x"), encoding="utf-8"
    )
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "add index")
    out = auto_migrate_after_write(store)
    # the unlisted index.md is both an orphan memory (audit blocker, reported first) and a reserved name
    assert out.code == "audit_blocker"
    assert "(audit_blocker)" in capsys.readouterr().err
    assert folder_format(store) == "1.x"


# ---------------------------------------------------------------------------
# Backoff: the migrate-state file
# ---------------------------------------------------------------------------


def test_three_fast_failures_start_the_backoff(git_lab, monkeypatch, capsys):
    store = seed_store(git_lab)
    calls: list[int] = []

    def failing(folder, **kwargs):
        calls.append(1)
        return Outcome(False, "merge_refused", "", attempted=True)

    monkeypatch.setattr(mig, "migrate", failing)
    for _ in range(3):
        auto_migrate_after_write(store, interactive=False)
    assert mig._read_state(store)[0] == 3
    out = auto_migrate_after_write(store, interactive=False)
    assert out.code == "migrate_backoff"
    assert len(calls) == 3


def test_a_quiet_period_allows_one_more_try(git_lab, monkeypatch, capsys):
    store = seed_store(git_lab)
    calls: list[int] = []

    def failing(folder, **kwargs):
        calls.append(1)
        return Outcome(False, "merge_refused", "", attempted=True)

    monkeypatch.setattr(mig, "migrate", failing)
    mig._write_state(store, 3, time.time() - QUIET_SECONDS - 5)
    auto_migrate_after_write(store, interactive=False)
    assert len(calls) == 1
    assert mig._read_state(store)[0] == 4


def test_success_clears_the_state(git_lab, monkeypatch, capsys):
    store = seed_store(git_lab)
    real = mig.migrate

    def failing(folder, **kwargs):
        return Outcome(False, "merge_refused", "", attempted=True)

    monkeypatch.setattr(mig, "migrate", failing)
    auto_migrate_after_write(store, interactive=False)
    assert mig._read_state(store)[0] == 1
    monkeypatch.setattr(mig, "migrate", real)
    out = auto_migrate_after_write(store, interactive=False)
    assert out.ok
    assert not (store / ".memforge" / "migrate-state.json").exists()


def test_state_file_is_ignored_by_git(git_lab, monkeypatch, capsys):
    repo = git_lab
    store = seed_store(repo)

    def failing(folder, **kwargs):
        return Outcome(False, "merge_refused", "", attempted=True)

    monkeypatch.setattr(mig, "migrate", failing)
    auto_migrate_after_write(store, interactive=False)
    assert (store / ".memforge" / "migrate-state.json").exists()
    assert run_git(repo, "status", "--porcelain").strip() == ""


def test_read_state_rejects_bad_content(git_lab):
    store = seed_store(git_lab)
    path = store / ".memforge" / "migrate-state.json"
    cases = [
        ("not json", (0, 0.0)),
        ('{"attempts": true, "last_call": 1}', (0, 0.0)),
        ('{"attempts": -1, "last_call": 1}', (0, 0.0)),
        ('{"attempts": 2, "last_call": "x"}', (0, 0.0)),
        ("[1, 2]", (0, 0.0)),
        ('{"attempts": 3, "last_call": 12.5}', (3, 12.5)),
    ]
    for content, expected in cases:
        path.write_bytes(content.encode("utf-8"))
        assert mig._read_state(store) == expected


# ---------------------------------------------------------------------------
# Notices and the link mapping
# ---------------------------------------------------------------------------


def test_notice_window(git_lab, capsys):
    store = seed_store(git_lab)
    assert migrate(store).ok
    capsys.readouterr()
    assert migration_notice(store) == MIGRATED_NOTICE
    assert (
        migration_notice(store, now=time.time() + NOTICE_SECONDS + 10) is None
    )
    # A clock before the file's time shows nothing.
    assert migration_notice(store, now=time.time() - 3600) is None
    os.remove(store / ".memforge" / "migration-2.0.txt")
    assert migration_notice(store) is None


def test_link_mapping_expires_after_thirty_days(git_lab, capsys):
    store = seed_store(git_lab)
    assert migrate(store).ok
    capsys.readouterr()
    links = store / ".memforge" / "migration-2.0-links.json"
    assert expire_link_mapping(store) is False
    assert links.exists()
    assert (
        expire_link_mapping(store, now=time.time() + LINKS_KEEP_SECONDS + 10)
        is True
    )
    assert not links.exists()
    assert (store / ".memforge" / "migration-2.0.txt").exists()


def test_an_automatic_call_expires_an_old_link_mapping(git_lab, capsys):
    store = seed_store(git_lab)
    assert migrate(store).ok
    capsys.readouterr()
    links = store / ".memforge" / "migration-2.0-links.json"
    old = time.time() - LINKS_KEEP_SECONDS - 86400
    os.utime(links, (old, old))
    auto_migrate_after_write(store, interactive=False)
    assert not links.exists()


# ---------------------------------------------------------------------------
# A dirty path is retried after the next write
# ---------------------------------------------------------------------------


def test_a_dirty_path_is_retried_after_the_next_write(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    alpha = store / "alpha.md"
    with open(alpha, "a", encoding="utf-8") as f:
        f.write("Edited after the commit.\n")
    out = auto_migrate_after_write(store)
    assert out.code == "merge_refused"
    assert mig._read_state(store)[0] == 1
    assert "(merge_refused)" in capsys.readouterr().err
    assert folder_format(store) == "1.x"
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "edit alpha")
    out2 = auto_migrate_after_write(store)
    assert out2.ok
    assert folder_format(store) == "2.0"


# ---------------------------------------------------------------------------
# A linked .memforge folder is not the store's own folder
# ---------------------------------------------------------------------------


def test_a_linked_memforge_folder_makes_the_auto_value_invalid(git_lab):
    store = seed_store(git_lab)
    outside = git_lab.parent / "outside_memforge"
    os.rename(store / ".memforge", outside)
    try:
        (store / ".memforge").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("no symlink privilege")
    from memforge.migrate import plan_migration

    assert plan_migration(store, with_preflight=False).auto == "invalid"


def _store_with_linked_dot_folder(git_lab):
    """A store whose .memforge folder is a link to a folder outside it."""
    store = seed_store(git_lab)
    outside = git_lab.parent / "outside_memforge"
    outside.mkdir()
    shutil.rmtree(store / ".memforge")
    try:
        (store / ".memforge").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("no symlink privilege")
    return store, outside


def test_expiry_never_deletes_through_a_linked_memforge_folder(git_lab):
    store, outside = _store_with_linked_dot_folder(git_lab)
    links = outside / "migration-2.0-links.json"
    links.write_text("{}", encoding="utf-8")
    old = time.time() - 40 * 86400
    os.utime(links, (old, old))
    assert expire_link_mapping(store, now=time.time()) is False
    assert os.path.isfile(links)
    # Positive control: the same call on a real folder returns True.
    os.remove(store / ".memforge")
    os.rename(outside, store / ".memforge")
    assert expire_link_mapping(store, now=time.time()) is True


def test_state_and_notice_ignore_a_linked_memforge_folder(git_lab):
    store, outside = _store_with_linked_dot_folder(git_lab)
    (outside / "migrate-state.json").write_text(
        '{"attempts": 2, "last_call": 5.0}', encoding="utf-8"
    )
    notice = outside / "migration-2.0.txt"
    notice.write_text("done", encoding="utf-8")
    fresh = time.time()
    os.utime(notice, (fresh, fresh))
    assert mig._read_state(store) == (0, 0.0)
    assert migration_notice(store) is None
    # Positive control: the real folder is read as usual.
    os.remove(store / ".memforge")
    os.rename(outside, store / ".memforge")
    assert mig._read_state(store) == (2, 5.0)
    assert migration_notice(store) == MIGRATED_NOTICE


def test_a_linked_memforge_folder_without_a_config_is_invalid(git_lab):
    # The outside folder is empty, so there is no config.yaml in it.
    store, outside = _store_with_linked_dot_folder(git_lab)
    from memforge.migrate import plan_migration

    assert plan_migration(store, with_preflight=False).auto == "invalid"


def test_a_blocked_automatic_call_does_not_expire_the_mapping(git_lab):
    store = seed_store(git_lab)
    set_config(store, 'spec_version: "1.0.0"\nmigrate:\n  auto: false\n')
    links = store / ".memforge" / "migration-2.0-links.json"
    links.write_text("{}", encoding="utf-8")
    old = time.time() - 40 * 86400
    os.utime(links, (old, old))
    out = auto_migrate_after_write(store, interactive=False)
    assert out.code == "auto_disabled"
    assert os.path.isfile(links)
    # Positive control: the file was old enough to expire.
    assert expire_link_mapping(store, now=time.time()) is True