"""memory-watch runs the automatic migration after its own commit (SPEC.md
§"Migration operation", "When it runs": a 2.0 write to the folder has
committed)."""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

import pytest

# watch.py imports watchdog at module import time and sys.exit(2)s (raises
# SystemExit, not ImportError) when it is missing, so importorskip cannot catch
# it. Probe for watchdog first and skip the whole module cleanly if absent.
if importlib.util.find_spec("watchdog") is None:
    pytest.skip("watchdog not installed", allow_module_level=True)

from memforge.cli import watch  # noqa: E402
from memforge.bundle_migrate import folder_format

from tests._migrate_lab import (  # noqa: F401
    git_lab,
    run_git,
    seed_store,
    set_config,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _edit_alpha(store: Path) -> None:
    alpha = store / "alpha.md"
    alpha.write_bytes(alpha.read_bytes() + "\nMore detail.\n".encode("utf-8"))


def _debounce_commit(store: Path) -> None:
    watch.CommitDebouncer(store, debounce_ms=10, quiet=True)._commit()


def test_a_watch_commit_migrates_a_1x_store(git_lab):
    store = seed_store(git_lab)
    _edit_alpha(store)
    _debounce_commit(store)
    assert folder_format(store) == "2.0"
    subjects = run_git(store, "log", "--format=%s").splitlines()
    assert subjects[0] == "memforge: migrate 2.0"
    assert subjects[1].startswith("memory: filesystem write (")


def test_the_migration_is_silent(git_lab, capsys):
    store = seed_store(git_lab)
    _edit_alpha(store)
    _debounce_commit(store)
    cap = capsys.readouterr()
    assert cap.out == ""
    assert cap.err == ""


def test_the_migration_adds_no_output_beyond_the_watchers_own_commit_line(git_lab, capsys):
    store = seed_store(git_lab)
    _edit_alpha(store)
    watch.CommitDebouncer(store, debounce_ms=10, quiet=False)._commit()
    cap = capsys.readouterr()
    assert folder_format(store) == "2.0"
    assert cap.err == ""
    assert cap.out.count("\n") == 1
    assert cap.out.startswith("[memory-watch] committed in ")
    assert "store migrated" not in cap.out


def test_an_opted_out_store_stays_1x(git_lab):
    store = seed_store(git_lab)
    set_config(store, 'spec_version: "1.0.0"\nmigrate:\n  auto: false\n')
    run_git(store, "add", "-A")
    run_git(store, "commit", "-q", "-m", "memforge: config")
    _edit_alpha(store)
    _debounce_commit(store)
    assert folder_format(store) == "1.x"
    assert run_git(store, "log", "--format=%s").splitlines()[0].startswith(
        "memory: filesystem write ("
    )


def test_a_store_that_fails_preflight_stays_1x_and_the_commit_stands(git_lab):
    store = seed_store(git_lab)
    from tests._migrate_lab import memory_text

    orphan = store / "orphan.md"
    orphan.write_bytes(
        memory_text(
            "Orphan", "mem-orphan-004", "Orphan rule", "Use orphan."
        ).encode("utf-8")
    )
    _edit_alpha(store)
    _debounce_commit(store)
    assert folder_format(store) == "1.x"
    assert run_git(store, "log", "--format=%s").splitlines()[0].startswith(
        "memory: filesystem write ("
    )
    assert "orphan.md" in run_git(store, "show", "--name-only", "--format=", "HEAD").split()


def test_a_failing_migration_never_raises_into_the_watcher(git_lab, monkeypatch):
    store = seed_store(git_lab)
    _edit_alpha(store)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("memforge.migrate.auto_migrate_after_write", boom)
    _debounce_commit(store)
    assert run_git(store, "log", "--format=%s").splitlines()[0].startswith(
        "memory: filesystem write ("
    )
    assert folder_format(store) == "1.x"


def test_the_trigger_fires_once_per_real_commit_and_not_interactive(git_lab, monkeypatch):
    store = seed_store(git_lab)
    calls = []

    def recorder(folder, **kwargs):
        calls.append((folder, kwargs))

    monkeypatch.setattr("memforge.cli.watch.after_write", recorder)

    _debounce_commit(store)
    assert calls == []
    assert folder_format(store) == "1.x"

    _edit_alpha(store)
    _debounce_commit(store)
    assert len(calls) == 1
    assert calls[0][0] == store
    assert calls[0][1] == {"interactive": False}