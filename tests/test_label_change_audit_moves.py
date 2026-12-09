"""The Tier 2 audit follows a moved memory file and flags a label change
made by the move (SPEC.md "Audit invariants", sensitivity and access labels)."""

from __future__ import annotations

from pathlib import Path

from tests.label_audit_support import (
    commit,
    git,
    init_repo,
    label_findings,
    seeded,
    store_of,
    write_mem,
)

_SIX_LONG_LINES = [
    "Apple orchards along the ridge hold the first frost of the season.",
    "Boats drift past the breakwater while gulls circle the harbor mouth.",
    "Cedar smoke rises from the cabin chimney before the morning light.",
    "Daffodils line the footpath down to the old stone bridge each spring.",
    "Evening trains rattle over the viaduct on their way to the coast.",
    "Farmers bundle wheat at dusk and carry it to the granary by cart.",
]

_OTHER_SIX_LONG_LINES = [
    "Grapes ripen on the terrace wall above the village fountain square.",
    "Herons stand motionless in the shallows of the reedy river bend.",
    "Ice glazes the canal towpath until the lock keeper lights his lamp.",
    "Juniper berries perfume the hillside path behind the chapel gate.",
    "Kestrels hover over the meadow where the sheep graze in the fold.",
    "Lanterns swing from the ferry mast as the tide slips out to sea.",
]


def test_a_move_with_the_same_uid_and_a_lowering_is_flagged(tmp_path: Path) -> None:
    repo = seeded(tmp_path, sens="restricted")
    git(repo, "mv", "memory/m.md", "memory/n.md")
    write_mem(repo, "n.md", "mem-1", sens="public")
    commit(repo, "move")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "sensitivity lowering on memory/n.md" in findings[0]


def test_a_move_without_a_uid_and_a_lowering_is_flagged(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(
        repo,
        "m.md",
        None,
        sens="restricted",
        body="Body line one.\nBody line two.\nBody line three.\nBody line four.\n",
    )
    commit(repo, "seed")
    git(repo, "mv", "memory/m.md", "memory/n.md")
    write_mem(
        repo,
        "n.md",
        None,
        sens="public",
        body="Body line one.\nBody line two.\nBody line three.\nBody line four.\n",
    )
    commit(repo, "move")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "sensitivity lowering on memory/n.md" in findings[0]


def test_a_move_with_a_new_uid_and_a_lowering_is_flagged(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(
        repo,
        "m.md",
        "mem-1",
        sens="restricted",
        body="Body line one.\nBody line two.\nBody line three.\nBody line four.\n",
    )
    commit(repo, "seed")
    git(repo, "mv", "memory/m.md", "memory/n.md")
    write_mem(
        repo,
        "n.md",
        "mem-9",
        sens="public",
        body="Body line one.\nBody line two.\nBody line three.\nBody line four.\n",
    )
    commit(repo, "move")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "sensitivity lowering on memory/n.md" in findings[0]


def test_a_move_that_keeps_the_label_is_not_flagged(tmp_path: Path) -> None:
    repo = seeded(tmp_path, sens="restricted")
    git(repo, "mv", "memory/m.md", "memory/n.md")
    write_mem(repo, "n.md", "mem-1", sens="restricted")
    commit(repo, "move")

    assert git(repo, "show", "--name-status", "-M", "--format=", "HEAD").startswith("R")
    assert label_findings(repo) == []


# A memory re-created as a new memory is its author's declaration; the audit
# pairs only a move, so this limit is stated in the spec.
def test_a_rewrite_beyond_rename_similarity_is_a_new_memory(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(
        repo, "m.md", None, sens="restricted", body="\n".join(_SIX_LONG_LINES) + "\n"
    )
    commit(repo, "seed")
    git(repo, "rm", "-q", "memory/m.md")
    write_mem(
        repo,
        "other.md",
        None,
        sens="public",
        name="Other",
        body="\n".join(_OTHER_SIX_LONG_LINES) + "\n",
    )
    commit(repo, "replace")

    assert label_findings(repo) == []


def test_deleting_a_restricted_memory_is_not_a_label_change(tmp_path: Path) -> None:
    repo = seeded(tmp_path, sens="restricted")
    git(repo, "rm", "-q", "memory/m.md")
    commit(repo, "drop")

    assert label_findings(repo) == []


def test_a_move_into_the_archive_with_a_lowering_is_flagged(tmp_path: Path) -> None:
    repo = seeded(tmp_path, sens="restricted")
    (store_of(repo) / ".archive").mkdir()
    git(repo, "mv", "memory/m.md", "memory/.archive/m.md")
    write_mem(repo, ".archive/m.md", "mem-1", sens="public")
    commit(repo, "move")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "sensitivity lowering on memory/.archive/m.md" in findings[0]