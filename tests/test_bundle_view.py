"""Tests for memforge.bundle_view: the unified 1.0/2.0 frontmatter view.

Tests cover form detection, identity preservation for 1.0 files,
resolution of 2.0 and mixed-form mappings, conflict reporting,
and frozen-dataclass behaviour.
"""

from __future__ import annotations

import copy
import dataclasses

import pytest

from memforge.bundle_view import folder_uid_map, is_2_0_form, memory_view, uid_resolver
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


def test_resolver_gives_the_winner_uid_not_the_stem(tmp_path):
    pair = make_pair(tmp_path)
    uid_map = folder_uid_map(pair.two)
    path = pair.two / "decision_b.md"
    fm, _body = parse(path.read_text(encoding="utf-8"))
    view = memory_view(fm, path_to_uid=uid_resolver(uid_map, "decision_b.md"))
    assert view.fm["superseded_by"] == ["u-a"]
    assert not any(f.code == "lifecycle_bare_conflict" for f in view.result.findings)
    default = memory_view(fm)
    assert any(
        f.code == "lifecycle_bare_conflict" and f.key == "superseded_by"
        for f in default.result.findings
    )


def test_folder_uid_map(tmp_path):
    pair = make_pair(tmp_path)
    m = folder_uid_map(pair.two)
    assert m["decision_a.md"] == "u-a"
    assert m[".archive/old_f.md"] == "u-f"
    assert m["topic/inner_h.md"] == "u-h"
    assert "index.md" not in m
    assert "topic/index.md" not in m
    for key in m:
        assert "\\" not in key
    assert folder_uid_map(pair.one)["archive/old_f.md"] == "u-f"


def test_resolver_paths():
    m = {
        "a/x.md": "u-x",
        "y.md": "u-y",
        "a/sub/z.md": "u-z",
        "topic/a.md": "u-ta",
        "a.md": "u-ra",
        ".archive/old.md": "u-o",
    }
    r = uid_resolver(m, "a/w.md")
    assert r("x.md") == "u-x"
    assert r("sub/z.md") == "u-z"
    assert r("../y.md") == "u-y"
    assert r("./x.md") == "u-x"
    assert r("/y.md") == "u-y"
    assert r("/a/x.md") == "u-x"
    # A leading slash is from the root only: "/x.md" is not "a/x.md".
    assert r("/x.md") is None
    assert r("missing.md") is None
    assert r("../../y.md") is None
    assert r("/../y.md") is None
    assert r("") is None
    assert r("/a\\x.md") is None
    assert r("//y.md") is None
    t = uid_resolver(m, "topic/new.md")
    assert t("/topic/a.md") == "u-ta"
    assert t("a.md") == "u-ta"
    # "/a.md" is the root file, never topic/a.md.
    assert t("/a.md") == "u-ra"
    assert uid_resolver(m, "b.md")("/.archive/old.md") == "u-o"
    assert uid_resolver(m, "b.md")("../y.md") is None


def test_subfolder_memory_resolves_a_rooted_path_from_the_root(tmp_path):
    pair = make_pair(tmp_path)
    uid_map = folder_uid_map(pair.two)
    fm = {
        "x-memforge-uid": "u-new",
        "x-memforge-status": "superseded",
        "x-memforge-superseded-by": ["u-a"],
        "status": "deprecated",
        "superseded_by": "/decision_a.md",
    }
    view = memory_view(fm, path_to_uid=uid_resolver(uid_map, "topic/new.md"))
    assert view.fm["superseded_by"] == ["u-a"]
    assert not any(f.code == "lifecycle_bare_conflict" for f in view.result.findings)
    fm2 = {
        "x-memforge-uid": "u-new2",
        "x-memforge-status": "superseded",
        "x-memforge-superseded-by": ["u-a"],
        "status": "deprecated",
        "superseded_by": "../decision_a.md",
    }
    view2 = memory_view(fm2, path_to_uid=uid_resolver(uid_map, "topic/new.md"))
    assert view2.fm["superseded_by"] == ["u-a"]
    assert not any(f.code == "lifecycle_bare_conflict" for f in view2.result.findings)


def test_percent_encoded_target_resolves():
    m = {"a b.md": "u-ab"}
    fm = {
        "x-memforge-uid": "u",
        "x-memforge-status": "superseded",
        "x-memforge-superseded-by": ["u-ab"],
        "status": "deprecated",
        "superseded_by": "/a%20b.md",
    }
    view = memory_view(fm, path_to_uid=uid_resolver(m, "c.md"))
    assert not any(f.code == "lifecycle_bare_conflict" for f in view.result.findings)


def test_missing_target_falls_back_to_the_stem_default():
    m = {}
    fm = {
        "x-memforge-uid": "u",
        "x-memforge-status": "superseded",
        "x-memforge-superseded-by": ["u-a"],
        "status": "deprecated",
        "superseded_by": "/gone.md",
    }
    view = memory_view(fm, path_to_uid=uid_resolver(m, "c.md"))
    assert any(
        f.code == "lifecycle_bare_conflict" and f.key == "superseded_by"
        for f in view.result.findings
    )
    assert view.fm["superseded_by"] == ["u-a"]


def test_1_0_form_ignores_the_resolver():
    fm = {"name": "A"}
    calls: list[str] = []
    view = memory_view(fm, path_to_uid=lambda p: calls.append(p))  # type: ignore[arg-type, return-value]
    assert view.fm is fm
    assert calls == []