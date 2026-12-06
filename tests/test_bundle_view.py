"""Tests for memforge.bundle_view: the unified 1.0/2.0 frontmatter view.

Tests cover form detection, identity preservation for 1.0 files,
resolution of 2.0 and mixed-form mappings, conflict reporting,
and frozen-dataclass behaviour.
"""

from __future__ import annotations

import copy
import dataclasses

import pytest

from memforge.bundle_view import is_2_0_form, memory_view
from memforge.frontmatter import parse
from tests._two_oh import MEMORIES, make_mixed, make_pair


def test_1_0_form_returns_the_same_object():
    fm = {"name": "A", "status": "active", "tier": "index"}
    view = memory_view(fm)
    assert view.fm is fm
    assert view.result is None
    assert view.unreadable is False


def test_malformed_1_0_input_is_still_the_same_object():
    fm = {"name": "A", "status": "stable"}
    view = memory_view(fm)
    assert view.fm is fm
    assert view.fm["status"] == "stable"


def test_is_2_0_form():
    assert is_2_0_form({"x-memforge-uid": "u"}) is True
    assert is_2_0_form({"uid": "u"}) is False
    assert is_2_0_form({}) is False
    assert is_2_0_form({"x-memforge": 1}) is False
    assert is_2_0_form({1: "a"}) is False


def test_2_0_file_reads_back_with_1_0_names(tmp_path):
    pair = make_pair(tmp_path)
    path = pair.two / "decision_a.md"
    fm, _body = parse(path.read_text(encoding="utf-8"))
    view = memory_view(fm)
    assert view.fm is not fm
    assert view.fm["name"] == "Alpha"
    assert view.fm["uid"] == "u-a"
    assert view.fm["status"] == "active"
    assert view.fm["tier"] == "index"
    assert view.fm["pinned"] is True
    assert view.fm["decision_topic"] == "dt"
    assert view.fm["sensitivity"] == "internal"
    assert view.result is not None
    assert view.unreadable is False


def test_superseded_member_reads_status_and_uid_list(tmp_path):
    pair = make_pair(tmp_path)
    path = pair.two / "decision_b.md"
    fm, _body = parse(path.read_text(encoding="utf-8"))
    # Confirm that the raw parsed mapping has a string superseded_by (the OKF projection)
    raw_superseded_by = fm.get("superseded_by")
    assert isinstance(raw_superseded_by, str)
    view = memory_view(fm)
    assert view.fm["status"] == "superseded"
    assert view.fm["superseded_by"] == ["u-a"]


def test_2_0_equals_1_0_for_every_memory(tmp_path):
    pair = make_pair(tmp_path)
    mismatches: list[str] = []
    keys = (
        "name", "uid", "tier", "status", "pinned", "decision_topic",
        "superseded_by", "replaces", "sensitivity", "access", "owner",
        "description", "type",
    )
    for rel in MEMORIES:
        rel_2 = rel.replace("archive/", ".archive/", 1) if rel.startswith("archive/") else rel
        text1 = (pair.one / rel).read_text(encoding="utf-8")
        text2 = (pair.two / rel_2).read_text(encoding="utf-8")
        fm1, _body1 = parse(text1)
        fm2, _body2 = parse(text2)
        v1 = memory_view(fm1)
        v2 = memory_view(fm2)
        for key in keys:
            if key in v1.fm:
                if v2.fm.get(key) != v1.fm[key]:
                    mismatches.append(f"{rel}: key={key!r} v1={v1.fm[key]!r} v2={v2.fm.get(key)!r}")
        if ("access" in v2.fm) != ("access" in v1.fm):
            mismatches.append(f"{rel}: access presence differs (v1={'in' if 'access' in v1.fm else 'out'}, v2={'in' if 'access' in v2.fm else 'out'})")
    assert mismatches == [], "\n".join(mismatches)


def test_access_label_and_restricted_sensitivity_survive(tmp_path):
    pair = make_pair(tmp_path)
    path_e = pair.two / "access_e.md"
    fm_e, _body = parse(path_e.read_text(encoding="utf-8"))
    view_e = memory_view(fm_e)
    assert view_e.fm["access"] == "team-x"
    path_d = pair.two / "restricted_d.md"
    fm_d, _body = parse(path_d.read_text(encoding="utf-8"))
    view_d = memory_view(fm_d)
    assert view_d.fm["sensitivity"] == "restricted"


def test_access_label_conflict_is_unreadable():
    fm = {"x-memforge-uid": "u", "access": "a", "x-memforge-access": "b"}
    view = memory_view(fm)
    assert view.unreadable is True
    assert "access" not in view.fm
    assert any(f.code == "access_label_conflict" for f in view.result.findings)


def test_sensitivity_takes_the_higher_value_when_forms_differ():
    fm = {"x-memforge-uid": "u", "sensitivity": "public", "x-memforge-sensitivity": "restricted"}
    view = memory_view(fm)
    assert view.fm["sensitivity"] == "restricted"


def test_missing_sensitivity_reads_internal():
    fm = {"x-memforge-uid": "u"}
    view = memory_view(fm)
    assert view.fm["sensitivity"] == "internal"


def test_bare_okf_status_is_dropped():
    fm = {"x-memforge-uid": "u", "status": "stable"}
    view = memory_view(fm)
    assert "status" not in view.fm


def test_lifecycle_conflict_is_reported_and_prefixed_value_wins():
    fm = {"x-memforge-uid": "u", "status": "active", "x-memforge-status": "superseded"}
    view = memory_view(fm)
    assert view.fm["status"] == "superseded"
    assert any(
        f.code == "lifecycle_bare_conflict" and f.key == "status"
        for f in view.result.findings
    )


def test_mixed_folder_has_one_1_0_form_file(tmp_path):
    folder = make_mixed(tmp_path)
    text_c = (folder / "detail_c.md").read_text(encoding="utf-8")
    fm_c, _body = parse(text_c)
    assert is_2_0_form(fm_c) is False
    view_c = memory_view(fm_c)
    assert view_c.fm is fm_c
    text_a = (folder / "decision_a.md").read_text(encoding="utf-8")
    fm_a, _body = parse(text_a)
    assert is_2_0_form(fm_a) is True
    view_a = memory_view(fm_a)
    assert view_a.fm["uid"] == "u-a"


def test_view_does_not_change_its_input(tmp_path):
    pair = make_pair(tmp_path)
    path = pair.two / "decision_a.md"
    fm, _body = parse(path.read_text(encoding="utf-8"))
    before = copy.deepcopy(fm)
    memory_view(fm)
    assert fm == before


def test_view_is_frozen():
    view = memory_view({"name": "A"})
    with pytest.raises(dataclasses.FrozenInstanceError):
        view.unreadable = True  # type: ignore[misc]