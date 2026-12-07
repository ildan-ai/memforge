"""Tests that the Tier 1 concurrency audit reads 2.0-form memory folders the
same as 1.x ones.

Every test pairs a 1.x folder with the same memories in canonical 2.0 form
(``tests._two_oh``) and asserts the audit gives the same answer on both, so a
migration cannot change which competing-claim violations are reported.
"""

from __future__ import annotations

import copy
import shutil
from pathlib import Path

import pytest

from memforge.bundle import render_canonical
from memforge.bundle_migrate import to_2_0
from memforge.cli._concurrency_audit import collect_state, run_concurrency_audit
from memforge.frontmatter import render
from tests._two_oh import (
    MEMORIES,
    make_alias_pair,
    make_invalid_config,
    make_mixed,
    make_pair,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _member_uids(groups: dict[str, list]) -> list[str]:
    return sorted(fm["uid"] for _, fm, _ in groups.get("dt", []))


# ---------------------------------------------------------------------------
# 1. collect_state parity
# ---------------------------------------------------------------------------


def test_collect_state_equivalent_on_pair(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    groups_one, by_uid_one = collect_state(pair.one)
    groups_two, by_uid_two = collect_state(pair.two)

    assert sorted(groups_one) == ["dt"]
    assert sorted(groups_two) == ["dt"]

    # The 1.x set is the reference: archive/old_f.md (u-f) is in neither.
    assert "u-f" not in by_uid_one
    assert "u-f" not in by_uid_two
    assert sorted(by_uid_one) == sorted(by_uid_two)

    assert _member_uids(groups_one) == _member_uids(groups_two)

    # No by_uid entry came from a generated index.md: those carry no name.
    assert all("name" in fm for fm in by_uid_one.values())
    assert all("name" in fm for fm in by_uid_two.values())


# ---------------------------------------------------------------------------
# 2-3. Tier 1 parity on a clean pair
# ---------------------------------------------------------------------------


def test_tier1_equivalent_on_pair(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    result_one = run_concurrency_audit(pair.one, skip_tier2=True)
    result_two = run_concurrency_audit(pair.two, skip_tier2=True)
    assert result_two == ([], [], [])
    assert result_one == result_two


def test_no_invalid_status_blocker_on_2_0(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    blockers, _majors, _warns = run_concurrency_audit(pair.two, skip_tier2=True)
    assert not any("invalid status value" in message for _, message in blockers)


# ---------------------------------------------------------------------------
# 4. archive folders stay out of the audit in both forms
# ---------------------------------------------------------------------------


def test_archive_dot_dir_not_audited(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    bad = "---\nname: Bad\nuid: u-bad\nstatus: bogus\ntype: feedback\n---\n\nbody\n"

    _write(pair.two / ".archive" / "bad.md", bad)
    blockers, _majors, _warns = run_concurrency_audit(pair.two, skip_tier2=True)
    assert blockers == []
    _groups, by_uid = collect_state(pair.two)
    assert "u-bad" not in by_uid

    # The 1.x form is unchanged: archive/ was already excluded there.
    _write(pair.one / "archive" / "bad.md", bad)
    blockers_one, _majors_one, _warns_one = run_concurrency_audit(pair.one, skip_tier2=True)
    assert blockers_one == []
    _groups_one, by_uid_one = collect_state(pair.one)
    assert "u-bad" not in by_uid_one


# ---------------------------------------------------------------------------
# 5-6. Tier 1 BLOCKERs fire identically on 2.0 folders
# ---------------------------------------------------------------------------


def test_asymmetric_supersession_same_blocker_on_2_0(tmp_path: Path) -> None:
    memories = copy.deepcopy(MEMORIES)
    fm_a, body_a = memories["decision_a.md"]
    del fm_a["replaces"]
    fm_b, body_b = memories["decision_b.md"]

    one = tmp_path / "one"
    _write(one / "decision_a.md", render(dict(fm_a), body_a))
    _write(one / "decision_b.md", render(dict(fm_b), body_b))

    two = tmp_path / "two"
    _write(two / ".memforge" / "config.yaml", 'spec_version: "2.0.0"\n')
    for rel in ("decision_a.md", "decision_b.md"):
        fm, body = memories[rel]
        new_fm = to_2_0(
            dict(fm),
            superseded_by_path="decision_a.md" if fm.get("superseded_by") else None,
            competing_claim=False,
        )
        _write(two / rel, render_canonical(new_fm, body))

    blockers_one, _majors_one, _warns_one = run_concurrency_audit(one, skip_tier2=True)
    blockers_two, _majors_two, _warns_two = run_concurrency_audit(two, skip_tier2=True)

    asym_one = [m for _, m in blockers_one if m.startswith("asymmetry:")]
    asym_two = [m for _, m in blockers_two if m.startswith("asymmetry:")]
    assert len(asym_one) == 1
    assert len(asym_two) == 1
    assert asym_one == asym_two


def test_ever_multi_member_two_actives_same_blocker_on_2_0(tmp_path: Path) -> None:
    base = {
        "type": "feedback",
        "tier": "index",
        "sensitivity": "internal",
        "owner": "team",
        "created": "2026-01-01",
        "tags": ["t"],
        "decision_topic": "dt",
    }
    memories: dict[str, tuple[dict, str]] = {
        "first.md": (
            {
                "name": "First",
                "uid": "u-1",
                "description": "First claim.",
                "status": "active",
                "ever_multi_member": True,
                **base,
            },
            "First body.\n",
        ),
        "second.md": (
            {
                "name": "Second",
                "uid": "u-2",
                "description": "Second claim.",
                "status": "active",
                **base,
            },
            "Second body.\n",
        ),
    }

    one = tmp_path / "one"
    for rel, (fm, body) in memories.items():
        _write(one / rel, render(dict(fm), body))

    two = tmp_path / "two"
    _write(two / ".memforge" / "config.yaml", 'spec_version: "2.0.0"\n')
    for rel, (fm, body) in memories.items():
        new_fm = to_2_0(dict(fm), superseded_by_path=None, competing_claim=True)
        _write(two / rel, render_canonical(new_fm, body))

    blockers_one, _majors_one, _warns_one = run_concurrency_audit(one, skip_tier2=True)
    blockers_two, _majors_two, _warns_two = run_concurrency_audit(two, skip_tier2=True)

    marker = "ever_multi_member is true but 2 active members"
    assert any(marker in m for _, m in blockers_one)
    assert any(marker in m for _, m in blockers_two)
    assert [m for _, m in blockers_one] == [m for _, m in blockers_two]


# ---------------------------------------------------------------------------
# 7. generated names are skipped only in a 2.0 folder
# ---------------------------------------------------------------------------


def test_generated_names_skipped_only_in_2_0(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    log_fm = {
        "name": "Log",
        "uid": "u-log",
        "decision_topic": "dt",
        "status": "active",
        "type": "feedback",
    }
    text = render(dict(log_fm), "Log body.\n")

    # A 2.0 folder skips its generated file names.
    _write(pair.two / "topic" / "log.md", text)
    _groups, by_uid_two = collect_state(pair.two)
    assert "u-log" not in by_uid_two

    # A 1.x folder may hold a memory named index.md; it is never hidden.
    _write(pair.one / "index.md", text)
    _groups_one, by_uid_one = collect_state(pair.one)
    assert "u-log" in by_uid_one


# ---------------------------------------------------------------------------
# 8-10. mixed, broken-config and alias folders
# ---------------------------------------------------------------------------


def test_mixed_folder_reads_both_forms(tmp_path: Path) -> None:
    folder = make_mixed(tmp_path)
    result = run_concurrency_audit(folder, skip_tier2=True)
    assert result == ([], [], [])
    _groups, by_uid = collect_state(folder)
    assert "u-c" in by_uid


def test_invalid_config_reads_as_1x_with_warning(tmp_path: Path, capsys) -> None:
    folder = make_invalid_config(tmp_path)
    groups, _by_uid = collect_state(folder)
    assert "dt" in groups
    assert "warning" in capsys.readouterr().err


def test_alias_pair_has_two_groups(tmp_path: Path) -> None:
    folder = make_alias_pair(tmp_path)
    groups, _by_uid = collect_state(folder)
    assert sorted(groups) == ["ta", "tb"]
    blockers, _majors, _warns = run_concurrency_audit(folder, skip_tier2=True)
    assert blockers == []


@pytest.mark.parametrize("ancestor", [".archive"])
def test_ancestor_archive_directory_does_not_hide_the_store(tmp_path: Path, ancestor: str) -> None:
    folder = tmp_path / ancestor / "store"
    folder.mkdir(parents=True)
    _write(folder / "bad.md", "---\nname: Bad\nuid: u-bad\nstatus: bogus\ntype: feedback\n---\n\nbody\n")
    blockers, _majors, _warns = run_concurrency_audit(folder, skip_tier2=True)
    assert any("invalid status value 'bogus'" in message for _, message in blockers)
    _groups, by_uid = collect_state(folder)
    assert "u-bad" in by_uid


def test_one_x_ancestor_named_archive_does_not_hide_the_store(tmp_path: Path) -> None:
    """A 1.x store below a directory named archive is audited: only archive folders below the store are pruned."""
    folder = tmp_path / "archive" / "store"
    folder.mkdir(parents=True)
    _write(folder / "bad.md", "---\nname: Bad\nuid: u-bad\nstatus: bogus\ntype: feedback\n---\n\nbody\n")
    blockers, _majors, _warns = run_concurrency_audit(folder, skip_tier2=True)
    assert any("invalid status value 'bogus'" in message for _, message in blockers)
    _groups, by_uid = collect_state(folder)
    assert "u-bad" in by_uid


def test_two_oh_store_under_an_ancestor_named_archive_is_audited(tmp_path: Path) -> None:
    """Unlike 1.x, a 2.0 store below a directory named archive is still audited."""
    pair = make_pair(tmp_path)
    moved = tmp_path / "archive" / "store"
    moved.parent.mkdir(parents=True)
    shutil.copytree(pair.two, moved)
    _write(moved / "bad.md", "---\nname: Bad\nuid: u-bad\nstatus: bogus\ntype: feedback\n---\n\nbody\n")

    blockers, _majors, _warns = run_concurrency_audit(moved, skip_tier2=True)
    assert any("invalid status value 'bogus'" in message for _, message in blockers)

    _groups, by_uid = collect_state(moved)
    assert "u-bad" in by_uid
    assert "u-a" in by_uid