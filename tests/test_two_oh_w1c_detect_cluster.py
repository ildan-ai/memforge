"""Tests for detect/cluster_suggest reading of 2.0-form memory folders."""

from __future__ import annotations

from pathlib import Path

from memforge.cli.cluster_suggest import discover_top_level
from memforge.cli.detect import _build_rule_catalog
from tests._two_oh import make_pair


def test_rule_catalog_two_oh_matches_one_x(tmp_path: Path) -> None:
    """The 2.0 catalog must equal the 1.x one; before the fix the 2.0 name
    field is read under its legacy key, so the catalog comes back empty."""
    pair = make_pair(tmp_path)
    two = sorted(_build_rule_catalog([pair.two]))
    one = sorted(_build_rule_catalog([pair.one]))
    assert two == one
    assert two
    assert "Alpha: Alpha decision." in two


def test_rule_catalog_two_oh_skips_generated_and_dot_archive(tmp_path: Path) -> None:
    """Generated index files and archived memories must not leak into the
    2.0 rule catalog."""
    pair = make_pair(tmp_path)
    rules = _build_rule_catalog([pair.two])
    assert not any(line.startswith("Memory Index") for line in rules)
    assert not any(line.startswith("Zeta:") for line in rules)


def test_rule_catalog_one_x_keeps_index_named_memory(tmp_path: Path) -> None:
    """A 1.x memory named index.md is real content and must stay in the
    catalog; only generated indexes are excluded."""
    (tmp_path / "index.md").write_text(
        "---\nname: Idx\ndescription: d\ntype: reference\n---\nbody\n",
        encoding="utf-8",
    )
    assert _build_rule_catalog([tmp_path]) == ["Idx: d"]


def test_rule_catalog_access_conflict_left_out(tmp_path: Path) -> None:
    """A memory whose access labels disagree between legacy and 2.0 keys is
    ambiguous and must be dropped from the 2.0 catalog, not reported."""
    pair = make_pair(tmp_path)
    (pair.two / "access_e.md").write_text(
        "---\n"
        "type: project\n"
        'title: "Epsilon"\n'
        'description: "Epsilon labelled."\n'
        "status: stable\n"
        "sensitivity: internal\n"
        "access: team-x\n"
        "x-memforge-name: Epsilon\n"
        "x-memforge-uid: u-e\n"
        "x-memforge-tier: index\n"
        "x-memforge-owner: team\n"
        'x-memforge-created: "2026-01-01"\n'
        "x-memforge-status: active\n"
        "x-memforge-sensitivity: internal\n"
        "x-memforge-access: team-y\n"
        "---\n"
        "Labelled.\n",
        encoding="utf-8",
    )
    assert not any(
        line.startswith("Epsilon:") for line in _build_rule_catalog([pair.two])
    )
    assert "Epsilon: Epsilon labelled." in _build_rule_catalog([pair.one])


def test_cluster_suggest_reads_the_same_tags_in_both_forms(tmp_path: Path) -> None:
    """Pinning test: tag split (topic vs other) is identical across folder
    forms; only the generated index entry may differ."""
    pair = make_pair(tmp_path)

    def tags(folder: Path) -> dict[str, tuple[set[str], set[str]]]:
        return {
            rec.name: (rec.topic_tags, rec.other_tags)
            for rec in discover_top_level(folder)
        }

    one_tags = tags(pair.one)
    two_tags = tags(pair.two)
    two_tags.pop("index.md", None)
    assert two_tags == one_tags
    assert one_tags["decision_a.md"] == (set(), {"t"})