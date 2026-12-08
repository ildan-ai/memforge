"""End to end: a 1.x store through the writers and the dispatcher to 2.0 and back.

The 2.0 inputs here come from the migration and the 2.0 tools, never from a
hand-built fixture.  The store holds one resolved decision topic, so the revert
path exercises the 1.x audit with a superseded memory under ``archive/``.
"""

from __future__ import annotations

import shutil
from types import SimpleNamespace

import pytest

from memforge.bundle_migrate import folder_format
from memforge.cli import _dispatch, audit, index_gen, recall, resolve, watch
from memforge.migrate import MIGRATED_NOTICE

from tests._migrate_lab import (  # noqa: F401
    _write,
    git_lab,
    memory_text,
    run_git,
    seed_store,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _index_write(store, monkeypatch) -> int:
    """Run the index generator in write mode on *store*, as its console script does."""
    monkeypatch.setattr("sys.argv", ["memory-index-gen", "--path", str(store)])
    return index_gen.main()


def _seed_competing(repo):
    """A committed 1.x store whose index is generated and holds two competing members."""
    store = seed_store(repo)
    _write(
        store,
        "gamma.md",
        memory_text("Gamma", "mem-gamma-004", "Gamma rule", "Use gamma.", extra="decision_topic: gt\n"),
    )
    _write(
        store,
        "delta.md",
        memory_text("Delta", "mem-delta-005", "Delta rule", "Use delta.", extra="decision_topic: gt\n"),
    )
    assert index_gen.process(store, "write") == 0
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "add competing")
    assert folder_format(store) == "1.x"
    return store


@pytest.fixture
def migrated(git_lab, capsys):
    """The competing store after the resolve writer ran and migrated it."""
    repo = git_lab
    store = _seed_competing(repo)
    capsys.readouterr()
    rc = resolve.main(["gt", "--memory-root", str(store), "--winner-uid", "mem-gamma-004"])
    cap = capsys.readouterr()
    return SimpleNamespace(repo=repo, store=store, rc=rc, out=cap.out, err=cap.err)


def test_resolve_writer_migrates_and_announces_on_stderr(migrated):
    assert migrated.rc == 0
    assert folder_format(migrated.store) == "2.0"
    assert MIGRATED_NOTICE in migrated.err
    assert MIGRATED_NOTICE not in migrated.out
    subjects = run_git(migrated.repo, "log", "--format=%s").splitlines()
    assert subjects[:2] == ["memforge: migrate 2.0", "memforge: resolve gt"]
    assert run_git(migrated.repo, "tag", "--list", "memforge-pre-2.0").strip() == "memforge-pre-2.0"
    assert (migrated.store / "index.md").is_file()
    assert (migrated.store / ".archive" / "old.md").is_file()


def test_index_writer_shows_the_notice_and_recall_does_not(migrated, monkeypatch, capsys):
    store = migrated.store
    capsys.readouterr()
    assert _index_write(store, monkeypatch) == 0
    cap = capsys.readouterr()
    assert MIGRATED_NOTICE in cap.err
    assert MIGRATED_NOTICE not in cap.out
    assert recall.main(["gamma rule", "--path", str(store)]) == 0
    cap = capsys.readouterr()
    assert "Gamma" in cap.out
    assert MIGRATED_NOTICE not in cap.out + cap.err


def test_watch_commit_migrates_a_1x_store_silently(git_lab, capsys):
    repo = git_lab
    store = _seed_competing(repo)
    _write(store, "beta.md", memory_text("Beta", "mem-beta-002", "Beta rule", "Use beta, again."))
    capsys.readouterr()
    watch.CommitDebouncer(repo, 0, True)._commit()
    cap = capsys.readouterr()
    assert cap.out == ""
    assert cap.err == ""
    assert folder_format(store) == "2.0"
    subjects = run_git(repo, "log", "--format=%s").splitlines()
    assert subjects[0] == "memforge: migrate 2.0"
    assert subjects[1].startswith("memory: filesystem write")


def test_audit_okf_check_and_export_on_the_migrated_store(migrated, tmp_path, capsys):
    store = migrated.store
    assert audit.main(["--strict", "--path", str(store)]) == 0
    assert _dispatch.main(["okf-check", str(store)]) == 0
    assert "okf-check: ok (scope=store)" in capsys.readouterr().out
    # The default tier is public: the internal memories stay home.
    assert _dispatch.main(["export", "--okf", "--path", str(store), "--to", str(tmp_path / "public")]) == 0
    assert "exported 0 of" in capsys.readouterr().out
    shared = tmp_path / "shared"
    argv = ["export", "--okf", "--tier", "internal", "--to-own-tools", "--path", str(store), "--to", str(shared)]
    assert _dispatch.main(argv) == 0
    assert "exported 4 of" in capsys.readouterr().out
    assert sorted(p.name for p in shared.iterdir()) == ["alpha.md", "beta.md", "delta.md", "gamma.md", "index.md"]
    assert _dispatch.main(["okf-check", str(shared)]) == 0
    assert "okf-check: ok (scope=export)" in capsys.readouterr().out


def test_okf_project_repairs_an_edited_okf_field(migrated, capsys):
    gamma = migrated.store / "gamma.md"
    text = gamma.read_text(encoding="utf-8")
    assert "\nstatus: stable\n" in text
    gamma.write_bytes(text.replace("\nstatus: stable\n", "\nstatus: draft\n").encode("utf-8"))
    capsys.readouterr()
    assert _dispatch.main(["okf-project", str(migrated.store)]) == 0
    out = capsys.readouterr().out
    assert "projected gamma.md" in out
    assert "okf-project: 1 rewritten, 3 already canonical, 0 refused" in out
    assert "\nstatus: stable\n" in gamma.read_text(encoding="utf-8")


def test_revert_after_a_resolved_topic_passes_the_1x_audit(migrated, monkeypatch, capsys):
    store, repo = migrated.store, migrated.repo
    capsys.readouterr()
    assert _dispatch.main(["migrate", "--revert", "--dry-run", "--memory-root", str(store)]) == 0
    out = capsys.readouterr().out
    assert "revert: ready" in out
    assert "deprecated memories to move into archive/: 1" in out
    assert _dispatch.main(["migrate", "--revert", "--memory-root", str(store)]) == 0
    assert "migrate.auto is now false" in capsys.readouterr().out
    assert folder_format(store) == "1.x"
    assert run_git(repo, "log", "-1", "--format=%s").strip() == "memforge: migrate 1.x"
    assert (store / "archive" / "delta.md").is_file()
    assert (store / "archive" / "old.md").is_file()
    assert not (store / ".archive" / "old.md").exists()
    assert audit.main(["--strict", "--path", str(store)]) == 0
    config = (store / ".memforge" / "config.yaml").read_text(encoding="utf-8")
    assert 'spec_version: "1.0.0"' in config
    assert "auto: false" in config
    # The opt-out holds: a writer after the revert does not migrate the folder again.
    capsys.readouterr()
    assert _index_write(store, monkeypatch) == 0
    assert folder_format(store) == "1.x"
    assert MIGRATED_NOTICE not in capsys.readouterr().err