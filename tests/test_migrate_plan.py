"""Tests for memforge.migrate.plan_migration and auto_refusal.

The read-only plan: it reports the folder format, shared state, the
``migrate.auto`` value, the preflight refusals and the memory counts, and it
never writes a file.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

import memforge.migrate
from memforge.migrate import Plan, Refusal, auto_refusal, plan_migration
from tests._migrate_lab import (  # noqa: F401
    git_lab,
    memory_text,
    run_git,
    seed_store,
    set_config,
)

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="needs git",
)


def codes(plan: Plan) -> list[str]:
    """The refusal codes of *plan*, in order."""
    return [r.code for r in plan.refusals]


# =========================================================================
# The clean store
# =========================================================================


def test_clean_store_plan(git_lab: Path) -> None:
    store = seed_store(git_lab)
    plan = plan_migration(store)
    assert plan.format == "1.x"
    assert plan.refusals == ()
    assert plan.live_memories == 2
    assert plan.archived_memories == 1
    assert plan.archive_present is True
    assert plan.shared is False
    assert plan.auto == "enabled"
    assert auto_refusal(plan) is None


def test_plan_is_read_only(git_lab: Path) -> None:
    store = seed_store(git_lab)
    before = (
        run_git(git_lab, "status", "--porcelain", "--ignored"),
        run_git(git_lab, "rev-parse", "HEAD"),
        sorted(os.listdir(store)),
        sorted(os.listdir(store / ".memforge")),
        run_git(git_lab, "worktree", "list"),
    )
    plan = plan_migration(store)
    after = (
        run_git(git_lab, "status", "--porcelain", "--ignored"),
        run_git(git_lab, "rev-parse", "HEAD"),
        sorted(os.listdir(store)),
        sorted(os.listdir(store / ".memforge")),
        run_git(git_lab, "worktree", "list"),
    )
    assert after == before
    # Positive signal: the plan really ran and read the memories.
    assert plan.live_memories == 2


def test_subfolder_store_plan(git_lab: Path) -> None:
    store = seed_store(git_lab, "memories")
    plan = plan_migration(store)
    assert plan.refusals == ()
    assert plan.live_memories == 2
    assert plan.archived_memories == 1


# =========================================================================
# Refusals from the preflight
# =========================================================================


def test_audit_blocker_is_a_refusal(git_lab: Path) -> None:
    store = seed_store(git_lab)
    broken = memory_text(
        "Alpha", "mem-alpha-001", "Alpha rule", "Use alpha."
    ).replace("description: Alpha rule\n", "")
    (store / "alpha.md").write_bytes(broken.encode("utf-8"))
    run_git(git_lab, "add", "-A")
    run_git(git_lab, "commit", "-q", "-m", "seed edit")

    plan = plan_migration(store)
    assert "audit_blocker" in codes(plan)
    # Each refusal is listed once, even when the working tree and the HEAD
    # tree both fail the same check.
    assert len(set((r.code, r.detail) for r in plan.refusals)) == len(
        plan.refusals
    )


def test_reserved_name_is_a_refusal(git_lab: Path) -> None:
    store = seed_store(git_lab)
    (store / "index.md").write_bytes(
        memory_text("Idx", "mem-idx-004", "Index", "x").encode("utf-8")
    )
    run_git(git_lab, "add", "-A")
    run_git(git_lab, "commit", "-q", "-m", "add index")

    plan = plan_migration(store)
    assert "reserved_name" in codes(plan)


def test_archive_target_exists_is_a_refusal(git_lab: Path) -> None:
    store = seed_store(git_lab)
    archive = store / ".archive"
    archive.mkdir()
    (archive / "keep.md").write_bytes(
        memory_text("Keep", "mem-keep-005", "Kept", "x").encode("utf-8")
    )

    plan = plan_migration(store)
    assert "archive_target_exists" in codes(plan)


# =========================================================================
# Format and early refusals
# =========================================================================


def test_unparseable_spec_version(git_lab: Path) -> None:
    store = seed_store(git_lab)
    set_config(store, 'spec_version: "abc"\n')
    plan = plan_migration(store)
    assert plan.format == "unknown"
    assert codes(plan)[0] == "bad_spec_version"


def test_two_oh_folder_is_already_migrated(git_lab: Path) -> None:
    store = seed_store(git_lab)
    set_config(store, 'spec_version: "2.0.0"\n')
    plan = plan_migration(store)
    assert plan.format == "2.0"
    assert codes(plan)[0] == "already_2_0"
    assert auto_refusal(plan).code == "already_2_0"


def test_not_a_repository(git_lab: Path) -> None:
    plain = git_lab.parent / "plain"
    plain.mkdir()
    (plain / "alpha.md").write_bytes(
        memory_text(
            "Alpha",
            "mem-alpha-001",
            "Alpha rule",
            "Use alpha. See [old](archive/old.md).",
        ).encode("utf-8")
    )
    plan = plan_migration(plain)
    assert "no_git_repository" in codes(plan)


def test_repository_without_a_commit(git_lab: Path) -> None:
    empty = git_lab.parent / "empty"
    empty.mkdir()
    run_git(empty, "init", "-q")
    plan = plan_migration(empty)
    assert "no_commit" in codes(plan)


# =========================================================================
# The migrate.auto value
# =========================================================================


@pytest.mark.parametrize(
    ("config_text", "expected"),
    [
        ('spec_version: "1.0.0"\n', "enabled"),
        ('spec_version: "1.0.0"\nmigrate:\n  auto: true\n', "enabled"),
        ('spec_version: "1.0.0"\nmigrate:\n  auto: false\n', "disabled"),
        ('spec_version: "1.0.0"\nmigrate:\n  auto: "false"\n', "invalid"),
        ('spec_version: "1.0.0"\nmigrate:\n  auto: 0\n', "invalid"),
        ('spec_version: "1.0.0"\nmigrate: 3\n', "invalid"),
        ('spec_version: "1.0.0"\nmigrate:\n  auto: null\n', "enabled"),
    ],
)
def test_migrate_auto_values(
    git_lab: Path, config_text: str, expected: str
) -> None:
    store = seed_store(git_lab)
    set_config(store, config_text)
    plan = plan_migration(store)
    assert plan.auto == expected
    if expected == "disabled":
        assert auto_refusal(plan).code == "auto_disabled"
    if expected == "invalid":
        assert auto_refusal(plan).code == "auto_invalid"


# =========================================================================
# Shared stores
# =========================================================================


def test_remote_makes_the_store_shared(git_lab: Path) -> None:
    store = seed_store(git_lab)
    run_git(git_lab, "remote", "add", "origin", "https://example.invalid/x.git")
    plan = plan_migration(store)
    assert plan.shared is True
    assert auto_refusal(plan).code == "shared_store"
    # A manual run is still possible: no refusal at all.
    assert plan.refusals == ()


@pytest.mark.parametrize(
    "list_name",
    ["allowed_signers", "allowed_gpg_fingerprints", "allowed_identities"],
)
def test_signer_list_makes_the_store_shared(
    git_lab: Path, list_name: str
) -> None:
    store = seed_store(git_lab)
    (store / ".memforge" / list_name).write_bytes(
        b"# one comment line\n"
    )
    plan = plan_migration(store)
    assert plan.shared is True


def test_committed_signer_list_removed_from_disk_still_counts(
    git_lab: Path,
) -> None:
    store = seed_store(git_lab)
    (store / ".memforge" / "allowed_signers").write_bytes(
        b"# one comment line\n"
    )
    run_git(git_lab, "add", "-A")
    run_git(git_lab, "commit", "-q", "-m", "add signers")
    (store / ".memforge" / "allowed_signers").unlink()
    plan = plan_migration(store)
    # The list is found at HEAD; the history audit may or may not add a
    # refusal for the removed file, so only the shared state is asserted.
    assert plan.shared is True


# =========================================================================
# The automatic gate
# =========================================================================


def _plan(**overrides: object) -> Plan:
    base: dict[str, object] = {
        "folder": Path("."),
        "format": "1.x",
        "shared": False,
        "auto": "enabled",
        "refusals": (),
        "live_memories": 0,
        "archived_memories": 0,
        "archive_present": False,
    }
    base.update(overrides)
    return Plan(**base)  # type: ignore[arg-type]


def test_auto_refusal_order() -> None:
    blockers = (Refusal("audit_blocker", ""),)
    assert auto_refusal(_plan(auto="disabled", shared=True, refusals=blockers)) == Refusal("auto_disabled", "")
    assert auto_refusal(_plan(auto="invalid")) == Refusal(
        "auto_invalid", "migrate.auto must be true or false"
    )
    assert auto_refusal(_plan(shared=True)).code == "shared_store"
    assert auto_refusal(_plan(refusals=blockers)) == Refusal("audit_blocker", "")
    assert auto_refusal(_plan()) is None
    assert auto_refusal(_plan(format="2.0")).code == "already_2_0"


# =========================================================================
# The cheap plan
# =========================================================================


def test_cheap_plan_skips_preflight(git_lab: Path, monkeypatch) -> None:
    store = seed_store(git_lab)

    def _boom(folder: Path) -> object:
        raise AssertionError("preflight must not run")

    monkeypatch.setattr(memforge.migrate, "preflight", _boom)

    plan = plan_migration(store, with_preflight=False)
    assert plan.refusals == ()
    assert plan.live_memories == 2

    # The positive control: with the preflight on, the patched function is
    # in the path and the run stops.
    with pytest.raises(AssertionError):
        plan_migration(store)


# =========================================================================
# A linked config is never followed
# =========================================================================


def test_a_linked_config_is_not_followed(git_lab: Path) -> None:
    store = seed_store(git_lab)
    outside = git_lab.parent / "outside.yaml"
    outside.write_bytes(
        ('spec_version: "1.0.0"\nmigrate:\n  auto: true\n').encode("utf-8")
    )
    config = store / ".memforge" / "config.yaml"
    config.unlink()
    try:
        config.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("no symlink privilege")

    plan = plan_migration(store)

    assert plan.auto == "invalid"
    assert auto_refusal(plan).code == "auto_invalid"