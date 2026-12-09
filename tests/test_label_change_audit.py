"""The Tier 2 audit flags a lowered or changed label on a memory file
(SPEC.md "Audit invariants", sensitivity and access labels)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.label_audit_support import (
    commit,
    init_repo,
    label_findings,
    seeded,
    store_of,
    write_mem,
)


def test_lowering_on_both_keys_is_flagged(tmp_path: Path) -> None:
    repo = seeded(tmp_path, sens="restricted")
    write_mem(repo, "m.md", "mem-1", sens="public")
    commit(repo, "edit")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "sensitivity lowering on memory/m.md" in findings[0]
    assert "read as restricted before and public after" in findings[0]


def test_whole_file_rewrite_in_1_0_form_is_flagged(tmp_path: Path) -> None:
    repo = seeded(tmp_path, sens="restricted")
    write_mem(repo, "m.md", "mem-1", sens="public", two_oh=False)
    commit(repo, "edit")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "sensitivity lowering on memory/m.md" in findings[0]
    assert "read as restricted before and public after" in findings[0]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("restricted", "public"),
        ("privileged", "restricted"),
        ("internal", "public"),
        ("privileged", "internal"),
    ],
)
def test_every_lowering_is_flagged(tmp_path: Path, before: str, after: str) -> None:
    repo = seeded(tmp_path, sens=before)
    write_mem(repo, "m.md", "mem-1", sens=after)
    commit(repo, "edit")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "sensitivity lowering on memory/m.md" in findings[0]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("public", "internal"),
        ("internal", "restricted"),
        ("restricted", "privileged"),
        ("public", "privileged"),
    ],
)
def test_raising_is_never_flagged(tmp_path: Path, before: str, after: str) -> None:
    repo = seeded(tmp_path, sens=before)
    write_mem(repo, "m.md", "mem-1", sens=after)
    commit(repo, "edit")

    assert label_findings(repo) == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("team-x", "public"),
        ("team-x", None),
        (None, "team-x"),
        ("team-x", "team-y"),
    ],
)
def test_access_label_change_is_flagged(
    tmp_path: Path, before: str | None, after: str | None
) -> None:
    repo = seeded(tmp_path, sens="internal", access=before)
    write_mem(repo, "m.md", "mem-1", sens="internal", access=after)
    commit(repo, "edit")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "access label change on memory/m.md" in findings[0]


def test_unchanged_label_in_an_edited_file_is_not_flagged(tmp_path: Path) -> None:
    repo = seeded(tmp_path, sens="restricted")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body="Changed body.\n")
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "edit")

    assert label_findings(repo) == []


def test_lowering_in_one_of_two_files_names_only_that_file(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted")
    write_mem(repo, "n.md", "mem-2", sens="restricted")
    commit(repo, "seed")
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "edit")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "sensitivity lowering on memory/n.md" in findings[0]
    assert "memory/m.md" not in findings[0]


def test_lowering_on_one_key_is_left_to_the_mirror_check(tmp_path: Path) -> None:
    repo = seeded(tmp_path, sens="restricted")
    text = (store_of(repo) / "m.md").read_text(encoding="utf-8")
    lines = [
        line.replace("restricted", "public") if line.startswith("sensitivity: ") else line
        for line in text.splitlines()
    ]
    (store_of(repo) / "m.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8", newline="\n"
    )
    commit(repo, "edit")

    assert label_findings(repo) == []


@pytest.mark.parametrize(
    "subject",
    [
        "memforge: migrate 2.0",
        "memforge: resolve some-topic",
        "memforge: alias some-topic",
        "memforge: snooze some-topic",
        "memforge: config",
        "memforge: drop",
        "memforge: relabel mem-1",
    ],
)
def test_the_commit_subject_does_not_clear_a_lowering(
    tmp_path: Path, subject: str
) -> None:
    repo = seeded(tmp_path, sens="restricted")
    write_mem(repo, "m.md", "mem-1", sens="public")
    commit(repo, subject)

    assert any("sensitivity lowering on memory/m.md" in f for f in label_findings(repo))


@pytest.mark.parametrize(
    ("before", "after", "flagged"),
    [
        (None, "internal", False),
        ("internal", None, False),
        ("restricted", None, True),
        (None, "public", True),
    ],
)
def test_absent_label_reads_as_internal(
    tmp_path: Path, before: str | None, after: str | None, flagged: bool
) -> None:
    if before is None:
        repo = seeded(tmp_path, sens=None)
    else:
        repo = seeded(tmp_path, sens=before)
    write_mem(repo, "m.md", "mem-1", sens=after, two_oh=False)
    commit(repo, "edit")

    assert (len(label_findings(repo)) == 1) is flagged


def test_a_file_whose_frontmatter_is_gone_reads_as_internal(tmp_path: Path) -> None:
    repo = seeded(tmp_path, sens="restricted")
    (store_of(repo) / "m.md").write_text(
        "No frontmatter any more.\n", encoding="utf-8"
    )
    commit(repo, "edit")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "sensitivity lowering on memory/m.md" in findings[0]
    assert "read as restricted before and internal after" in findings[0]


def test_a_file_with_no_frontmatter_before_has_no_label_to_change(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    store_of(repo).mkdir(parents=True)
    (store_of(repo) / "m.md").write_text("Plain note.\n", encoding="utf-8")
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="public")
    commit(repo, "edit")

    assert label_findings(repo) == []


def test_a_value_outside_the_tiers_is_never_a_lowering_target(tmp_path: Path) -> None:
    repo = seeded(tmp_path, sens="restricted", two_oh=False)
    write_mem(repo, "m.md", "mem-1", sens="secret", two_oh=False)
    commit(repo, "edit")

    assert label_findings(repo) == []


def test_a_value_outside_the_tiers_lowered_to_a_known_tier_is_flagged(
    tmp_path: Path,
) -> None:
    repo = seeded(tmp_path, sens="secret", two_oh=False)
    write_mem(repo, "m.md", "mem-1", sens="public", two_oh=False)
    commit(repo, "edit")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "sensitivity lowering on memory/m.md" in findings[0]
    assert "read as a value outside the tiers before and public after" in findings[0]