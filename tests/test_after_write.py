"""The call every writer makes after its write: the automatic migration, then the notice.

The helper must migrate a 1.x store when SPEC allows it, print only to the
standard error stream, print the 24-hour notice afterwards, stay silent when it
is not interactive, and never raise into the writer.
"""

from __future__ import annotations

import shutil

import pytest

from memforge import migrate as mig
from memforge.bundle_migrate import folder_format
from memforge.cli._after_write import after_write
from memforge.migrate import MIGRATED_NOTICE

from tests._migrate_lab import (  # noqa: F401
    git_lab,
    run_git,
    seed_store,
    set_config,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def test_migrates_and_prints_to_stderr_only(git_lab, capsys):
    store = seed_store(git_lab)
    after_write(store)
    cap = capsys.readouterr()
    assert folder_format(store) == "2.0"
    assert cap.out == ""
    assert cap.err.strip() == MIGRATED_NOTICE


def test_a_later_call_prints_the_24_hour_notice_once_per_call(git_lab, capsys):
    store = seed_store(git_lab)
    after_write(store)
    capsys.readouterr()
    after_write(store)
    cap = capsys.readouterr()
    assert cap.out == ""
    assert cap.err.strip() == MIGRATED_NOTICE


def test_a_non_interactive_caller_gets_no_output_at_all(git_lab, capsys):
    store = seed_store(git_lab)
    after_write(store, interactive=False)
    assert folder_format(store) == "2.0"
    after_write(store, interactive=False)
    cap = capsys.readouterr()
    assert cap.out == ""
    assert cap.err == ""


def test_a_shared_store_is_left_alone_and_the_reason_is_named(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    run_git(repo, "remote", "add", "origin", "https://example.invalid/x.git")
    after_write(store)
    cap = capsys.readouterr()
    assert folder_format(store) == "1.x"
    assert cap.out == ""
    assert "(shared_store)" in cap.err


def test_an_opted_out_store_stays_silent(git_lab, capsys):
    store = seed_store(git_lab)
    set_config(store, 'spec_version: "1.0.0"\nmigrate:\n  auto: false\n')
    after_write(store)
    cap = capsys.readouterr()
    assert folder_format(store) == "1.x"
    assert cap.out == ""
    assert cap.err == ""


def test_it_never_raises_into_the_writer(git_lab, monkeypatch, capsys):
    store = seed_store(git_lab)
    calls = []

    def boom(root, **kwargs):
        calls.append(root)
        raise RuntimeError("boom")

    monkeypatch.setattr(mig, "auto_migrate_after_write", boom)
    assert after_write(store) is None
    assert calls == [store]
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "boom" not in cap.err


def test_a_failing_notice_does_not_raise_either(git_lab, monkeypatch):
    store = seed_store(git_lab)
    after_write(store)
    calls = []

    def boom(folder, now=None):
        calls.append(folder)
        raise OSError("boom")

    monkeypatch.setattr(mig, "migration_notice", boom)
    assert after_write(store) is None
    assert len(calls) == 1