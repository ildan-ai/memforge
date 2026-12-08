"""Revert on 2.0 stores that hold restricted or privileged memories.

The 2.0 MEMORY.md leaves out memories above the index ceiling.  A revert must
hand back a valid 1.x store, so it rebuilds MEMORY.md exactly as the 1.x
generator writes it, and its dry-run must say so before anything is built.
"""

from __future__ import annotations

import shutil

import pytest

from memforge.bundle import render_canonical
from memforge.bundle_migrate import folder_format, to_2_0
from memforge.bundle_preflight import audit_blockers_1x
from memforge.bundle_revert import plan_revert, revert
from memforge.cli import index_gen
from memforge.cli import resolve as resolve_cli
from memforge.cli._config import load_config
from memforge.cli.migrate import main as migrate_main
from memforge.migrate import migrate

from tests._migrate_lab import (  # noqa: F401
    _write,
    git_lab,
    memory_text,
    run_git,
    seed_store,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _commit(repo, message):
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", message)


def _labelled(name, uid, label, description, extra=""):
    text = memory_text(name, uid, description, name + " body.", extra=extra)
    return text.replace("sensitivity: internal", "sensitivity: " + label, 1)


def _labelled_2_0_store(repo, subfolder=None):
    """A store with one memory per label, migrated, with the 2.0 MEMORY.md."""
    store = seed_store(repo, subfolder)
    _write(store, "pub.md", _labelled("Pub", "mem-pub-006", "public", "Pub rule"))
    _write(store, "res.md", _labelled("Res", "mem-res-004", "restricted", "Res rule"))
    _write(store, "priv.md", _labelled("Priv", "mem-priv-005", "privileged", "Priv rule"))
    # The 1.x generator lists every memory, so the migration preflight passes.
    assert index_gen.process(store, "write") == 0
    _commit(repo, "add labelled memories")
    assert migrate(store).ok
    # The migration writes the 2.0 index, which leaves out what is above the index ceiling.
    assert index_gen.process(store, "check") == 0
    return store


def _memory_md(store):
    return (store / "MEMORY.md").read_bytes().decode("utf-8")


def test_the_2_0_index_leaves_the_restricted_pointers_out_before_the_revert(git_lab):
    store = _labelled_2_0_store(git_lab)

    text = _memory_md(store)

    assert "(alpha.md)" in text
    assert "(pub.md)" in text
    assert "(res.md)" not in text
    assert "(priv.md)" not in text


def test_revert_works_on_a_store_with_restricted_and_privileged_memories(git_lab):
    repo = git_lab
    store = _labelled_2_0_store(repo)
    assert plan_revert(store).refusals == ()

    out = revert(store)

    assert out.ok is True, (out.code, out.detail)
    assert folder_format(store) == "1.x"
    text = _memory_md(store)
    assert "(res.md)" in text
    assert "(priv.md)" in text
    assert "(pub.md)" in text
    assert audit_blockers_1x(store, load_config(store)) == []
    assert run_git(repo, "status", "--porcelain").strip() == ""
    assert run_git(repo, "log", "-1", "--format=%s").strip() == "memforge: migrate 1.x"


def test_the_reverted_memory_md_is_what_the_1x_generator_writes(git_lab, capsys):
    store = _labelled_2_0_store(git_lab)
    assert revert(store).ok is True
    capsys.readouterr()

    assert index_gen.process(store, "print") == 0
    printed = capsys.readouterr().out

    assert _memory_md(store).replace("\r\n", "\n") == printed.replace("\r\n", "\n")
    assert index_gen.process(store, "check") == 0


def test_a_store_in_a_subfolder_reverts_with_its_restricted_pointers(git_lab):
    store = _labelled_2_0_store(git_lab, "memories")

    out = revert(store)

    assert out.ok is True, (out.code, out.detail)
    assert "(res.md)" in _memory_md(store)
    assert index_gen.process(store, "check") == 0


def test_a_store_with_decision_topics_reverts_to_the_generators_memory_md(git_lab):
    repo = git_lab
    store = seed_store(repo)
    for slug, topic, body in (
        ("a-one", "pkg", "Use npm."),
        ("a-two", "pkg", "Use pnpm."),
        ("b-one", "editor", "Use vim."),
        ("b-two", "editor", "Use emacs."),
    ):
        text = memory_text(
            "Note " + slug,
            "mem-" + slug,
            "Claim " + slug,
            body,
            extra="decision_topic: " + topic + "\n",
        )
        _write(store, slug.replace("-", "_") + ".md", text)
    assert index_gen.process(store, "write") == 0
    _commit(repo, "add decision topics")
    assert migrate(store).ok
    # The migration leaves the index current, so a stale index after the resolve is the resolve's doing.
    assert index_gen.process(store, "check") == 0
    assert (
        resolve_cli.main(
            ["editor", "--memory-root", str(store), "--winner-uid", "mem-b-one"]
        )
        == 0
    )
    # The resolve changes the index: it is stale until the generator runs.
    assert index_gen.process(store, "check") == 1
    assert index_gen.process(store, "write") == 0
    _commit(repo, "regenerate index")
    assert (store / "b_two.md").is_file()

    out = revert(store)

    assert out.ok is True, (out.code, out.detail)
    assert (store / "archive" / "b_two.md").is_file()
    assert not (store / "b_two.md").exists()
    text = _memory_md(store)
    assert "## Competing claims" in text
    assert "pkg" in text
    assert "b_two.md" not in text
    assert index_gen.process(store, "check") == 0
    assert audit_blockers_1x(store, load_config(store)) == []


def _store_with_a_parentless_subfolder(repo):
    """A 2.0 store the 1.x audit refuses: a detail file with no README.md."""
    store = seed_store(repo)
    assert migrate(store).ok
    fm = {
        "name": "Detail",
        "uid": "mem-detail-007",
        "description": "Detail rule",
        "type": "feedback",
        "sensitivity": "internal",
        "status": "active",
        "tags": ["topic"],
    }
    body = "Detail body.\n**Why:** because.\n**How to apply:** always.\n"
    _write(store, "topic/detail.md", render_canonical(to_2_0(fm), body))
    assert index_gen.process(store, "write") == 0
    _commit(repo, "add detail")
    return store


def test_the_dry_run_predicts_a_refusal_the_revert_would_hit(git_lab, capsys):
    repo = git_lab
    store = _store_with_a_parentless_subfolder(repo)
    head = run_git(repo, "rev-parse", "HEAD").strip()

    plan = plan_revert(store)
    codes = [(r.code, r.detail) for r in plan.refusals]
    real = revert(store)

    assert real.ok is False
    assert real.code == "verify_failed"
    assert ("verify_failed", real.detail) in codes
    assert real.detail == "audit_blocker"
    assert run_git(repo, "rev-parse", "HEAD").strip() == head
    capsys.readouterr()
    assert migrate_main(["--memory-root", str(store), "--revert", "--dry-run"]) == 1
    printed = capsys.readouterr().out
    assert "revert: blocked" in printed
    assert "verify_failed: audit_blocker" in printed
    assert "revert: ready" not in printed


def test_the_dry_run_of_a_good_store_says_ready_and_leaves_no_trace(git_lab, capsys):
    repo = git_lab
    store = _labelled_2_0_store(repo)
    before = (
        run_git(repo, "status", "--porcelain", "--ignored"),
        run_git(repo, "rev-parse", "HEAD").strip(),
        run_git(repo, "worktree", "list"),
        run_git(repo, "count-objects", "-v"),
        _memory_md(store),
    )
    capsys.readouterr()

    rc = migrate_main(["--memory-root", str(store), "--revert", "--dry-run"])

    assert rc == 0
    assert "revert: ready" in capsys.readouterr().out
    assert before == (
        run_git(repo, "status", "--porcelain", "--ignored"),
        run_git(repo, "rev-parse", "HEAD").strip(),
        run_git(repo, "worktree", "list"),
        run_git(repo, "count-objects", "-v"),
        _memory_md(store),
    )
    assert folder_format(store) == "2.0"


def test_the_dry_run_of_a_store_in_a_subfolder_says_ready(git_lab):
    store = _labelled_2_0_store(git_lab, "memories")

    plan = plan_revert(store)

    assert plan.refusals == ()
    assert plan.memories_to_convert == 5


def test_the_dry_run_and_the_revert_both_refuse_a_dirty_config(git_lab):
    repo = git_lab
    store = _labelled_2_0_store(repo)
    config = store / ".memforge" / "config.yaml"
    config.write_bytes(config.read_bytes() + b"# edited and not committed\n")
    head = run_git(repo, "rev-parse", "HEAD").strip()

    plan = plan_revert(store)
    out = revert(store)

    assert [r.code for r in plan.refusals] == ["dirty_config"]
    assert out.code == "dirty_config"
    assert out.ok is False
    assert run_git(repo, "rev-parse", "HEAD").strip() == head
