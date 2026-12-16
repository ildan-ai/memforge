"""Tests for unresolved-link refusals in the migration plan."""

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
)
from memforge import migrate as mig
from memforge.bundle_migrate import folder_format
from memforge.cli.migrate import main
from memforge.migrate import (
    auto_migrate_after_write,
    migrate,
    plan_migration,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _snapshot(repo, store):
    return (
        run_git(repo, "status", "--porcelain", "--ignored"),
        run_git(repo, "rev-parse", "HEAD"),
        run_git(repo, "worktree", "list"),
        sorted(os.listdir(store)),
        run_git(repo, "tag"),
    )


def _commit_memory(repo, store, name, uid, body):
    text = memory_text(name.title(), uid, name.title() + " rule", body)
    (store / (name + ".md")).write_bytes(text.encode("utf-8"))
    bullet = (
        "- [" + name.title() + "](" + name + ".md): " + name.title() + " rule\n"
    )
    index = store / "MEMORY.md"
    index.write_bytes(index.read_bytes() + bullet.encode("utf-8"))
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "add " + name)
    return text


def _add_ghost_memory(repo, store, name, uid, body):
    _commit_memory(repo, store, name, uid, body)


def _item_lines(text):
    """The item lines after the summary line, stripped."""
    item = re.compile(r"^\S+:\d+ \S+ ")
    return [l.strip() for l in text.splitlines() if item.match(l.strip())]


def test_dry_run_reports_an_unresolved_wikilink(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    text = _commit_memory(
        repo, store, "gamma", "mem-gamma-005", "See [[ghost]]."
    )
    line = next(
        i + 1 for i, l in enumerate(text.splitlines()) if "[[ghost]]" in l
    )
    before = _snapshot(repo, store)

    rc = main(["--memory-root", str(store), "--dry-run"])

    out = capsys.readouterr().out
    lines = out.splitlines()
    assert rc == 1
    assert "manual migration: blocked" in lines
    assert "  unresolved_link: 1 unresolved link" in lines
    assert f"    gamma.md:{line} wikilink ghost: missing" in lines
    assert _snapshot(repo, store) == before
    assert folder_format(store) == "1.x"


def test_dry_run_does_not_report_what_the_build_rewrites(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    body = (
        "Kept [[beta]].\n"
        "Code `[[ghost]]` stays.\n"
        "```\n[[ghost]]\n```\n"
    )
    _add_ghost_memory(repo, store, "gamma", "mem-gamma-005", body)

    rc = main(["--memory-root", str(store), "--dry-run"])

    assert rc == 0
    assert "manual migration: ready" in capsys.readouterr().out


def test_dry_run_and_real_run_name_the_same_links(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    _add_ghost_memory(repo, store, "gamma", "mem-gamma-005", "[[ghost]] [x](missing.md)")
    _add_ghost_memory(repo, store, "delta", "mem-delta-006", "See [[ghost]].")

    assert main(["--memory-root", str(store), "--dry-run"]) == 1
    dry = _item_lines(capsys.readouterr().out)

    rc = main(["--memory-root", str(store)])
    real = _item_lines(capsys.readouterr().err)

    assert rc == 1
    assert real == dry
    assert len(real) == 3
    assert folder_format(store) == "1.x"


def test_the_real_run_agrees_when_the_plan_misses_a_link(
    git_lab, monkeypatch, capsys
):
    repo = git_lab
    store = seed_store(repo)
    _add_ghost_memory(repo, store, "gamma", "mem-gamma-005", "[[ghost]] [x](missing.md)")
    _add_ghost_memory(repo, store, "delta", "mem-delta-006", "See [[ghost]].")
    plan = plan_migration(store)
    refusal = next(r for r in plan.refusals if r.code == "unresolved_link")
    detail_lines = refusal.detail.splitlines()[1:]
    reduced = [l.strip().split(" ", 1)[1] for l in detail_lines]
    assert len(reduced) == 3
    capsys.readouterr()

    monkeypatch.setattr(mig, "link_failures", lambda folder: ())

    outcome = migrate(store)

    assert not outcome.ok
    assert outcome.code == "verify_failed"
    for item in reduced:
        assert item in outcome.detail
    capsys.readouterr()


def test_the_list_is_capped_at_ten(git_lab):
    repo = git_lab
    store = seed_store(repo)
    body = "\n".join(f"See [[ghost{i}]]." for i in range(12))
    _add_ghost_memory(repo, store, "gamma", "mem-gamma-005", body)

    plan = plan_migration(store)

    refusals = [r for r in plan.refusals if r.code == "unresolved_link"]
    assert len(refusals) == 1
    lines = refusals[0].detail.splitlines()
    assert lines[0] == "12 unresolved links"
    assert len(lines) == 12
    assert all(l.startswith("gamma.md:") for l in lines[1:-1])
    assert len(lines[1:-1]) == 10
    assert lines[-1] == "and 2 more"


def test_control_characters_in_a_target_are_escaped(git_lab):
    repo = git_lab
    store = seed_store(repo)
    _commit_memory(
        repo, store, "gamma", "mem-gamma-005", "See [[bad\x1bname]]."
    )

    plan = plan_migration(store)

    refusal = next(r for r in plan.refusals if r.code == "unresolved_link")
    assert r"\x1b" in refusal.detail
    assert "\x1b" not in refusal.detail


def test_automatic_run_gives_a_one_line_notice(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    _commit_memory(repo, store, "gamma", "mem-gamma-005", "See [[ghost]].")

    auto_migrate_after_write(store)

    err = capsys.readouterr().err
    lines = [l for l in err.splitlines() if l]
    assert lines == [
        "memforge: store stays on the 1.x format (unresolved_link); "
        "run `memforge migrate --dry-run` for the plan"
    ]
    assert folder_format(store) == "1.x"
    codes = [r.code for r in plan_migration(store, with_preflight=False).refusals]
    assert "unresolved_link" not in codes


def test_a_store_in_a_subfolder_is_checked_too(git_lab):
    repo = git_lab
    store = seed_store(repo, "mem")
    _commit_memory(repo, store, "gamma", "mem-gamma-005", "See [[ghost]].")

    plan = plan_migration(store)

    refusals = [r for r in plan.refusals if r.code == "unresolved_link"]
    assert len(refusals) == 1
    assert any(
        l.startswith("gamma.md:") for l in refusals[0].detail.splitlines()[1:]
    )


def test_a_store_the_build_can_rewrite_passes_both_runs(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)
    (store / "pic.png").write_bytes(b"x")
    _commit_memory(
        repo,
        store,
        "gamma",
        "mem-gamma-005",
        "See [[old]] and [o](archive/old.md) and [[alpha]] and [[alpha.md]] "
        "and ![i](pic.png) and [r][ref].\n\n[ref]: beta.md\n",
    )

    rc = main(["--memory-root", str(store), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "manual migration: ready" in out

    rc = main(["--memory-root", str(store)])

    assert rc == 0
    assert folder_format(store) == "2.0"


def test_the_dry_run_does_not_build_or_verify(git_lab, monkeypatch, capsys):
    repo = git_lab
    store = seed_store(repo)
    _commit_memory(repo, store, "gamma", "mem-gamma-005", "See [[ghost]].")

    def must_not_run(*args, **kwargs):
        raise AssertionError("must not run")

    monkeypatch.setattr(mig, "build", must_not_run)
    monkeypatch.setattr(mig, "verify_and_commit", must_not_run)
    monkeypatch.setattr(mig, "audit_blockers_1x", must_not_run)

    rc = main(["--memory-root", str(store), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 1
    assert "  unresolved_link: 1 unresolved link" in out


def test_no_link_check_when_an_archive_target_exists(git_lab, monkeypatch):
    repo = git_lab
    store = seed_store(repo)
    _commit_memory(repo, store, "gamma", "mem-gamma-005", "See [[ghost]].")
    (store / ".archive").mkdir()
    (store / ".archive" / "x.md").write_bytes(b"x")
    run_git(repo, "add", "-A", "-f")
    run_git(repo, "commit", "-q", "-m", "add archive")

    def must_not_run(folder):
        raise AssertionError("must not run")

    monkeypatch.setattr(mig, "link_failures", must_not_run)

    plan = plan_migration(store)

    codes = [r.code for r in plan.refusals]
    assert "archive_target_exists" in codes
    assert "unresolved_link" not in codes


def test_a_failing_generator_is_not_reported_as_ready(git_lab, monkeypatch, capsys):
    repo = git_lab
    store = seed_store(repo)
    monkeypatch.setattr(mig, "_run_index_gen", lambda folder: "boom")

    plan = plan_migration(store)

    refusal = next(r for r in plan.refusals if r.code == "memory_md_failed")
    assert refusal.detail == "boom"

    rc = main(["--memory-root", str(store), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 1
    assert "manual migration: blocked" in out.splitlines()

def test_build_error_detail_stays_on_one_line_in_the_plan(git_lab, capsys, monkeypatch):
    from memforge.bundle_build import BuildError

    repo = git_lab
    store = seed_store(repo)

    def refuse(*args, **kwargs):
        raise BuildError("bad name\nmanual migration: ready\n\x1b[2J")

    monkeypatch.setattr(mig, "convert_tree", refuse)

    rc = main(["--memory-root", str(store), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 1
    lines = out.splitlines()
    assert "manual migration: ready" not in [l.strip() for l in lines]
    blocked = lines.index("manual migration: blocked")
    assert len(lines[blocked + 1:]) == 1, lines
    assert lines[blocked + 1].startswith("  build_error: bad name")


def test_an_unresolved_link_counts_toward_the_automatic_backoff(git_lab):
    import json

    repo = git_lab
    store = seed_store(repo)
    _commit_memory(repo, store, "gamma", "mem-gamma-005", "See [[ghost]].")

    for _ in range(mig.MAX_FAST_ATTEMPTS):
        auto_migrate_after_write(store, interactive=False)
    state = json.loads((store / ".memforge" / "migrate-state.json").read_text())
    assert state["attempts"] == mig.MAX_FAST_ATTEMPTS

    outcome = auto_migrate_after_write(store, interactive=False)
    assert outcome.code == "migrate_backoff"


@pytest.mark.parametrize("target", [" ", "   ", "<>", "< >"])
def test_a_link_with_a_blank_target_is_reported_not_a_crash(git_lab, capsys, target):
    repo = git_lab
    store = seed_store(repo)
    _commit_memory(repo, store, "gamma", "mem-gamma-005", "See [x](" + target + ").")

    rc = main(["--memory-root", str(store), "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "manual migration: blocked" in out
    assert "unresolved_link" in out

    outcome = migrate(store)
    assert outcome.ok is False
    assert folder_format(store) == "1.x"


@pytest.mark.skipif(os.name == "nt", reason="needs a shell script")
def test_the_dry_run_does_not_run_a_program_named_in_the_stores_git_config(
    git_lab, tmp_path
):
    repo = git_lab
    store = seed_store(repo)
    marker = tmp_path / "fsmonitor-ran"
    hook = tmp_path / "fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\nprintf '\\0'\n", encoding="utf-8")
    hook.chmod(0o755)
    run_git(repo, "config", "core.fsmonitor", str(hook))
    before = run_git(repo, "status", "--porcelain")
    marker.unlink(missing_ok=True)  # the setup itself may have run it

    rc = main(["--memory-root", str(store), "--dry-run"])

    assert rc == 0
    assert not marker.exists()
    assert run_git(repo, "status", "--porcelain") == before


def test_the_dry_run_says_when_the_folder_has_uncommitted_changes(git_lab, capsys):
    repo = git_lab
    store = seed_store(repo)

    main(["--memory-root", str(store), "--dry-run"])
    assert "uncommitted" not in capsys.readouterr().out

    (store / "unsaved.md").write_text("not committed\n", encoding="utf-8")
    main(["--memory-root", str(store), "--dry-run"])
    out = capsys.readouterr().out
    assert "uncommitted change" in out
    assert "last commit" in out
