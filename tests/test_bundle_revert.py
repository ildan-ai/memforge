"""End-to-end tests for the revert: a 2.0 folder back to 1.x.

Each test asserts one behavior with a positive signal, re-reading
``src/memforge/bundle_revert.py`` and ``src/memforge/migrate.py`` as the
reference.  The revert follows the same build, verify and swap steps as
the migration, in the reverse direction, and commits as
``memforge: migrate 1.x``.
"""

from __future__ import annotations

import json  # noqa: F401
import os
import shutil
import time
from pathlib import Path  # noqa: F401

import pytest
import yaml

from memforge import bundle_revert as rev
from memforge import frontmatter
from memforge import migrate as mig  # noqa: F401
from memforge.bundle import render_canonical
from memforge.bundle_migrate import folder_format, to_2_0
from memforge.bundle_preflight import audit_blockers_1x
from memforge.bundle_revert import build_revert, plan_revert, revert
from memforge.cli._config import load_config
from memforge.migrate import LINKS_PATH, PRE_TAG, SUMMARY_PATH, migrate

from tests._migrate_lab import (  # noqa: F401
    git_lab,
    memory_text,
    run_git,
    seed_store,
    set_config,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _migrated(repo, subfolder=None):
    """A seeded 1.x store that has been migrated to 2.0."""
    store = seed_store(repo, subfolder)
    assert migrate(store).ok
    return store


def _commit(repo, message):
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", message)


def _two_oh_text(name, uid, status, body):
    """One memory file's text in 2.0 form."""
    fm = {
        "name": name,
        "uid": uid,
        "description": name + " rule",
        "type": "feedback",
        "sensitivity": "internal",
        "status": status,
        "tags": ["topic"],
    }
    return render_canonical(to_2_0(fm), body)


def _add_memory(repo, store, name, uid, filename, body):
    """Write one memory in 2.0 form, list it in MEMORY.md and commit it."""
    text = _two_oh_text(
        name, uid, "active", body + "\n**Why:** because.\n**How to apply:** always.\n"
    )
    (store / filename).write_bytes(text.encode("utf-8"))
    index = store / "MEMORY.md"
    current = index.read_text(encoding="utf-8")
    current = current + f"- [{name}]({filename}): {name} rule\n"
    index.write_bytes(current.encode("utf-8"))
    _commit(repo, "add " + name)


# ---------------------------------------------------------------------------
# 1. The happy path
# ---------------------------------------------------------------------------


def test_revert_round_trip(git_lab):
    repo = git_lab
    store = _migrated(repo)
    post = run_git(repo, "rev-parse", "HEAD").strip()

    out = revert(store)

    assert out.ok is True
    assert out.code == ""
    assert out.attempted is True
    assert (
        run_git(repo, "log", "-1", "--format=%s").strip()
        == "memforge: migrate 1.x"
    )
    assert run_git(repo, "rev-parse", "HEAD^").strip() == post
    assert run_git(repo, "rev-parse", "HEAD").strip() == out.commit
    assert folder_format(store) == "1.x"
    assert os.path.isfile(store / "archive" / "old.md")
    assert not os.path.exists(store / ".archive")
    assert not os.path.exists(store / "index.md")
    alpha_text = (store / "alpha.md").read_text(encoding="utf-8")
    assert "x-memforge-" not in alpha_text
    assert run_git(repo, "status", "--porcelain").strip() == ""
    assert len(run_git(repo, "worktree", "list").strip().splitlines()) == 1
    assert out.detail == (
        "memories converted: 2; deprecated moved: 0; "
        "links restored: 1; links left as text: 0"
    )


def test_revert_restores_the_link_the_migration_made_plain(git_lab):
    repo = git_lab
    store = _migrated(repo)
    before = (store / "alpha.md").read_text(encoding="utf-8")
    assert "See old." in before
    assert "[old](archive/old.md)" not in before

    out = revert(store)

    assert out.ok is True
    after = (store / "alpha.md").read_text(encoding="utf-8")
    assert "Use alpha. See [old](archive/old.md)." in after


def test_a_mapping_hunk_aiming_out_of_the_store_is_not_restored(git_lab):
    repo = git_lab
    store = _migrated(repo)
    # A second plain line the edited mapping can aim at, distinct from the
    # line the migration itself flattened.
    text = (store / "alpha.md").read_text(encoding="utf-8")
    (store / "alpha.md").write_bytes(
        text.replace(
            "Use alpha. See old.\n",
            "Use alpha. See old.\nSee old.\n",
        ).encode("utf-8")
    )
    _commit(repo, "edit alpha")
    links_path = store / ".memforge" / "migration-2.0-links.json"
    mapping = json.loads(links_path.read_text(encoding="utf-8"))
    mapping["files"]["alpha.md"].append(
        {
            "op": "replace",
            "old": ["See [old](../../archive/evil.md).\n"],
            "new": ["See old.\n"],
        }
    )
    links_path.write_bytes(json.dumps(mapping).encode("utf-8"))

    with build_revert(store) as tree:
        # The dry-run reports the counts on the tree: one refused hunk keeps
        # the whole file's links as text, so both hunks of alpha.md are
        # counted as not restorable.
        assert tree.links_restored == 0
        assert tree.links_unrestored == 2


def test_a_mapping_with_only_the_migrations_own_hunk_is_restored(git_lab):
    repo = git_lab
    store = _migrated(repo)

    with build_revert(store) as tree:
        # The dry-run reports the counts on the tree: the migration's own
        # archive/old.md hunk is the only one and is put back.
        assert tree.links_restored == 1
        assert tree.links_unrestored == 0


def test_revert_sets_the_config_and_removes_the_records(git_lab):
    repo = git_lab
    store = _migrated(repo)

    out = revert(store)

    assert out.ok is True
    config = yaml.safe_load(
        (store / ".memforge" / "config.yaml").read_text(encoding="utf-8")
    )
    assert config == {"spec_version": "1.0.0", "migrate": {"auto": False}}
    assert not os.path.exists(store / SUMMARY_PATH)
    assert not os.path.exists(store / LINKS_PATH)
    assert not os.path.exists(store / ".memforge" / "migrate-state.json")
    assert run_git(repo, "tag", "--list", PRE_TAG).strip() == PRE_TAG


def test_the_pre_migration_spec_version_comes_back(git_lab):
    repo = git_lab
    store = seed_store(repo)
    (store / ".memforge" / "config.yaml").write_bytes(b'spec_version: "1.5"\n')
    _commit(repo, "memforge: config")
    assert migrate(store).ok

    out = revert(store)

    assert out.ok is True
    config = yaml.safe_load(
        (store / ".memforge" / "config.yaml").read_text(encoding="utf-8")
    )
    assert config["spec_version"] == "1.5"
    assert config["migrate"]["auto"] is False


def test_a_memory_added_after_the_migration_is_converted(git_lab):
    repo = git_lab
    store = _migrated(repo)
    _add_memory(repo, store, "Gamma", "mem-gamma-005", "gamma.md", "Use gamma.")

    out = revert(store)

    assert out.ok is True
    text = (store / "gamma.md").read_text(encoding="utf-8")
    assert "x-memforge-" not in text
    fm, _ = frontmatter.parse(text)
    assert fm["uid"] == "mem-gamma-005"
    assert out.detail.startswith("memories converted: 3")


def test_the_one_x_audit_accepts_the_result(git_lab):
    repo = git_lab
    store = _migrated(repo)

    out = revert(store)

    assert out.ok is True
    assert audit_blockers_1x(store, load_config(store)) == []
    assert plan_revert(store).format == "1.x"


# ---------------------------------------------------------------------------
# 2. Deprecated memories move into the archive
# ---------------------------------------------------------------------------


def test_a_dropped_memory_moves_into_the_archive_and_its_links_follow(git_lab):
    repo = git_lab
    store = _migrated(repo)
    beta = _two_oh_text(
        "Beta",
        "mem-beta-002",
        "dropped",
        "Use beta.\n**Why:** because.\n**How to apply:** always.\n",
    )
    (store / "beta.md").write_bytes(beta.encode("utf-8"))
    alpha = _two_oh_text(
        "Alpha",
        "mem-alpha-001",
        "active",
        "Use alpha. See [beta](beta.md).\n**Why:** because.\n**How to apply:** always.\n",
    )
    (store / "alpha.md").write_bytes(alpha.encode("utf-8"))
    _commit(repo, "drop beta")

    out = revert(store)

    assert out.ok is True
    assert os.path.isfile(store / "archive" / "beta.md")
    assert not os.path.exists(store / "beta.md")
    alpha_text = (store / "alpha.md").read_text(encoding="utf-8")
    assert "[beta](archive/beta.md)" in alpha_text
    index_text = (store / "MEMORY.md").read_text(encoding="utf-8")
    assert "beta.md" not in index_text
    assert "alpha.md" in index_text
    assert "deprecated moved: 1" in out.detail


# ---------------------------------------------------------------------------
# 3. Direction alternation and refusals
# ---------------------------------------------------------------------------


def test_revert_then_migrate_again_alternates_the_direction(git_lab):
    repo = git_lab
    store = _migrated(repo)

    assert revert(store).ok is True
    out = migrate(store)

    assert out.ok is True
    assert folder_format(store) == "2.0"
    subjects = run_git(repo, "log", "--format=%s", "-3").strip().splitlines()
    assert subjects == [
        "memforge: migrate 2.0",
        "memforge: migrate 1.x",
        "memforge: migrate 2.0",
    ]


def test_a_1x_folder_is_not_reverted(git_lab):
    repo = git_lab
    store = seed_store(repo)
    before = run_git(repo, "rev-parse", "HEAD").strip()

    out = revert(store)

    assert out.code == "not_2_0"
    assert out.attempted is False
    assert run_git(repo, "rev-parse", "HEAD").strip() == before


def test_an_existing_archive_folder_refuses(git_lab):
    repo = git_lab
    store = _migrated(repo)
    before = run_git(repo, "rev-parse", "HEAD").strip()
    (store / "archive").mkdir()

    out = revert(store)

    assert out.code == "archive_target_exists"
    assert run_git(repo, "rev-parse", "HEAD").strip() == before
    assert folder_format(store) == "2.0"


def test_a_dirty_config_refuses(git_lab):
    repo = git_lab
    store = _migrated(repo)
    path = store / ".memforge" / "config.yaml"
    path.write_bytes(path.read_bytes() + b"\n# local edit\n")

    out = revert(store)

    assert out.code == "dirty_config"


def test_a_moved_branch_discards_the_build(git_lab, monkeypatch):
    repo = git_lab
    store = _migrated(repo)
    real_commit = rev._commit_revert

    def wrapper(tree, git):
        result = real_commit(tree, git)
        run_git(repo, "commit", "-q", "--allow-empty", "-m", "other")
        return result

    monkeypatch.setattr(rev, "_commit_revert", wrapper)

    out = revert(store)

    assert out.code == "branch_moved"
    assert folder_format(store) == "2.0"
    assert run_git(repo, "log", "-1", "--format=%s").strip() == "other"


def test_a_dirty_touched_file_refuses_the_merge(git_lab):
    repo = git_lab
    store = _migrated(repo)
    path = store / "alpha.md"
    path.write_bytes(path.read_bytes() + b"Edited after the commit.\n")

    out = revert(store)

    assert out.code == "merge_refused"
    assert "Edited after the commit." in path.read_text(encoding="utf-8")
    assert folder_format(store) == "2.0"


def test_a_failed_verification_leaves_the_store_unchanged(git_lab, monkeypatch):
    repo = git_lab
    store = _migrated(repo)
    monkeypatch.setattr(rev, "_verify_revert", lambda tree, git: ["audit_blocker"])

    out = revert(store)

    assert out.code == "verify_failed"
    assert out.detail == "audit_blocker"
    assert (
        run_git(repo, "log", "-1", "--format=%s").strip()
        == "memforge: migrate 2.0"
    )
    assert folder_format(store) == "2.0"
    assert len(run_git(repo, "worktree", "list").strip().splitlines()) == 1


def test_an_access_label_conflict_refuses_before_any_change(git_lab):
    repo = git_lab
    store = _migrated(repo)
    path = store / "alpha.md"
    text = path.read_text(encoding="utf-8")
    marker = "\n---\n"
    assert text.count(marker) == 1
    new_text = text.replace(
        marker,
        "\naccess: team-a\nx-memforge-access: team-b\n---\n",
        1,
    )
    path.write_bytes(new_text.encode("utf-8"))
    _commit(repo, "conflicting labels")
    before = run_git(repo, "rev-parse", "HEAD").strip()

    out = revert(store)

    assert out.code == "unreadable_memory"
    assert run_git(repo, "rev-parse", "HEAD").strip() == before


# ---------------------------------------------------------------------------
# 4. Links
# ---------------------------------------------------------------------------


def test_a_link_that_was_already_broken_does_not_block_the_revert(git_lab):
    repo = git_lab
    store = _migrated(repo)
    _add_memory(
        repo, store, "Delta", "mem-delta-006", "delta.md", "See [x](missing.md)."
    )

    out = revert(store)

    assert out.ok is True


def test_an_old_link_mapping_is_not_used(git_lab):
    repo = git_lab
    store = _migrated(repo)
    old = time.time() - 40 * 24 * 60 * 60
    os.utime(store / LINKS_PATH, (old, old))

    out = revert(store)

    assert out.ok is True
    alpha_text = (store / "alpha.md").read_text(encoding="utf-8")
    assert "See old." in alpha_text
    assert "archive/old.md)" not in alpha_text


def test_two_archive_names_that_collide_refuse(git_lab):
    repo = git_lab
    store = _migrated(repo)
    assert os.path.isfile(store / ".archive" / "old.md")
    old = _two_oh_text(
        "Old2",
        "mem-old2-007",
        "dropped",
        "Gone twice.\n**Why:** because.\n**How to apply:** always.\n",
    )
    (store / "old.md").write_bytes(old.encode("utf-8"))
    _commit(repo, "add a second old")
    before = run_git(repo, "rev-parse", "HEAD").strip()

    out = revert(store)

    assert out.code == "archive_collision"
    assert folder_format(store) == "2.0"
    assert run_git(repo, "rev-parse", "HEAD").strip() == before


# ---------------------------------------------------------------------------
# 5. The plan
# ---------------------------------------------------------------------------


def test_dry_run_plan_counts_and_changes_nothing(git_lab):
    repo = git_lab
    store = _migrated(repo)
    snapshot = (
        run_git(repo, "status", "--porcelain", "--ignored"),
        run_git(repo, "rev-parse", "HEAD").strip(),
        run_git(repo, "worktree", "list"),
    )

    plan = plan_revert(store)

    assert plan.format == "2.0"
    assert plan.refusals == ()
    assert plan.memories_to_convert == 2
    assert plan.deprecated_to_move == 0
    assert plan.archive_files == 1
    assert plan.index_files == 1
    assert plan.mapping_links == 1
    assert snapshot == (
        run_git(repo, "status", "--porcelain", "--ignored"),
        run_git(repo, "rev-parse", "HEAD").strip(),
        run_git(repo, "worktree", "list"),
    )
    plain = seed_store(repo, "plain")
    assert plan_revert(plain).refusals[0].code == "not_2_0"


# ---------------------------------------------------------------------------
# 6. A store in a subfolder
# ---------------------------------------------------------------------------


def test_a_subfolder_store_reverts(git_lab):
    repo = git_lab
    store = _migrated(repo, "memories")

    out = revert(store)

    assert out.ok is True
    assert os.path.isfile(store / "archive" / "old.md")
    assert folder_format(store) == "1.x"


# ---------------------------------------------------------------------------
# 7. A live index.md the tool did not generate
# ---------------------------------------------------------------------------


def test_a_hand_written_index_is_never_deleted(git_lab):
    repo = git_lab
    store = _migrated(git_lab)
    (store / "index.md").write_bytes(
        b"---\ntitle: My own notes\n---\nhand written\n"
    )
    _commit(repo, "hand written index")
    before = run_git(repo, "rev-parse", "HEAD").strip()

    out = revert(store)

    assert out.code == "foreign_index"
    assert folder_format(store) == "2.0"
    assert (store / "index.md").read_text(encoding="utf-8") == (
        "---\ntitle: My own notes\n---\nhand written\n"
    )
    assert run_git(repo, "rev-parse", "HEAD").strip() == before
    codes = [r.code for r in plan_revert(store).refusals]
    assert "foreign_index" in codes


def test_the_plan_sees_an_archive_folder_in_head(git_lab):
    repo = git_lab
    store = _migrated(git_lab)
    (store / "archive").mkdir()
    (store / "archive" / "kept.md").write_bytes(b"kept for later\n")
    _commit(repo, "add archive")
    shutil.rmtree(store / "archive")
    assert not os.path.exists(store / "archive")

    plan = plan_revert(store)

    assert "archive_target_exists" in [r.code for r in plan.refusals]
    assert revert(store).code == "archive_target_exists"