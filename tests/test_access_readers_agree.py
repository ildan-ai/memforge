"""Every reader of `access` gives the same answer for the same value.

A value that is present but cannot be read as labels is restricted for every
viewer, whatever tier or teams the viewer holds. A missing or empty value is
visible. recall, lint, dedup and index generation share one reading.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from memforge import recall
from memforge.cli import dedup, index_gen, lint

UNREADABLE = [
    "{team: x}", "{}", "5", "0", "true", "false", "[1]", "[true]", "[null]",
    "[[a]]", "[{a: b}]", "[public, 5]", "[internal, {a: b}]",
]
EMPTY = ["[]", "''", "null", "[public]", "[internal]"]
# (viewer_tier, viewer_teams): the strongest viewers the filter can express.
VIEWERS = [("privileged", ["x", "team:x"]), (None, ["x", "team:x"]), ("internal", [])]


def _write(folder: Path, key: str, value: str | None, two_oh: bool) -> Path:
    if two_oh:
        lines = [
            "name: m",
            "type: reference",
            "description: zebra crossing facts",
            "status: stable",
            "x-memforge-status: active",
            "x-memforge-uid: m-uid",
            "x-memforge-name: m",
        ]
    else:
        lines = [
            "name: m",
            "type: reference",
            "description: zebra crossing facts",
            "status: active",
            "uid: m-uid",
        ]
    if value is not None:
        lines.append(f"{key}: {value}")
    path = folder / "m.md"
    path.write_text("---\n" + "\n".join(lines) + "\n---\nbody\n", encoding="utf-8")
    return path


def _fm_for_cloud(path: Path) -> dict:
    fm = yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])
    if "access" not in fm and "x-memforge-access" in fm:
        fm["access"] = fm["x-memforge-access"]
    return fm


def _readers(folder: Path, path: Path, viewer) -> dict:
    mf = index_gen.load_memory_file(path, folder)
    fm = _fm_for_cloud(path)
    return {
        "recall": bool(recall.recall("zebra crossing", [recall.build_index(folder)])),
        "lint": lint.cloud_egress_eligible(fm) is None,
        "dedup": dedup.cloud_egress_eligible(fm) is None,
        "index": bool(index_gen.apply_rbac_filter([mf], viewer[0], viewer[1])),
    }


@pytest.mark.parametrize("value", UNREADABLE)
@pytest.mark.parametrize("viewer", VIEWERS)
@pytest.mark.parametrize("key, two_oh", [("access", False), ("x-memforge-access", True)])
def test_unreadable_is_restricted_for_every_reader(tmp_path, value, viewer, key, two_oh):
    path = _write(tmp_path, key, value, two_oh)
    readers = _readers(tmp_path, path, viewer)
    assert readers == {"recall": False, "lint": False, "dedup": False, "index": False}


@pytest.mark.parametrize("value", EMPTY + [None])
@pytest.mark.parametrize("viewer", [VIEWERS[0], VIEWERS[2]])
@pytest.mark.parametrize("key, two_oh", [("access", False), ("x-memforge-access", True)])
def test_missing_or_empty_is_visible_to_every_reader(tmp_path, value, viewer, key, two_oh):
    path = _write(tmp_path, key, value, two_oh)
    readers = _readers(tmp_path, path, viewer)
    assert readers == {"recall": True, "lint": True, "dedup": True, "index": True}


@pytest.mark.parametrize("value", UNREADABLE + EMPTY)
def test_index_labels_match_recall_labels(tmp_path, value):
    path = _write(tmp_path, "access", value, False)
    assert index_gen.load_memory_file(path, tmp_path).access_labels == recall._access_labels(
        yaml.safe_load(f"v: {value}\n")["v"]
    )


def test_text_and_list_values_keep_their_meaning():
    assert recall._access_labels(" Public , Team:X ") == ["public", "team:x"]
    assert recall._access_labels([" Counsel ", ""]) == ["counsel"]
    assert index_gen._access_labels({"access": "a, B"}) == ["a", "b"]
    assert index_gen._access_labels({}) == []

# A list that holds an open label beside a restricting one is restricted: the
# open label does not cancel the other. recall cannot see a viewer's tier, so it
# denies every one of these; the index must deny them to any viewer whose tier
# is below the restricting label.
MIXED = ["[public, counsel]", "[internal, counsel]", "[public, mystery]", "[counsel, public]"]
BELOW = [("internal", []), ("public", ["x", "team:x"])]


@pytest.mark.parametrize("value", MIXED)
@pytest.mark.parametrize("viewer", BELOW)
@pytest.mark.parametrize("key, two_oh", [("access", False), ("x-memforge-access", True)])
def test_an_open_label_does_not_cancel_a_restricting_one(tmp_path, value, viewer, key, two_oh):
    path = _write(tmp_path, key, value, two_oh)
    readers = _readers(tmp_path, path, viewer)
    assert readers["recall"] is False
    assert readers["index"] is False


def _hits(folder: Path) -> bool:
    return bool(recall.recall("zebra crossing", [recall.build_index(folder)]))


def test_more_labels_than_the_index_keeps_means_restricted(tmp_path):
    labels = ", ".join(["public"] * 32 + ["counsel"])
    _write(tmp_path, "access", f"[{labels}]", False)
    assert _hits(tmp_path) is False


def test_a_label_list_at_the_limit_is_still_read_in_full(tmp_path):
    labels = ", ".join(["public"] * 32)
    _write(tmp_path, "access", f"[{labels}]", False)
    assert _hits(tmp_path) is True


def test_an_index_entry_with_an_odd_access_value_is_restricted(tmp_path):
    _write(tmp_path, "access", None, False)
    payload = recall.build_index(tmp_path)
    for odd in ([5], "counsel", {"a": 1}, ["public", None], 0, None):
        for entry in payload["entries"].values():
            entry["access"] = odd
        clean = recall._sanitize_payload(dict(payload, entries=dict(payload["entries"])), str(tmp_path))
        assert recall.recall("zebra crossing", [clean]) == [], odd


# `sensitivity: no` is the boolean false in YAML, and 0, [] and {} are falsy too:
# a present but unreadable value is the most restricted tier, not `internal`.
UNREADABLE_SENS = ["no", "false", "0", "[]", "{}", "[internal]", "{a: b}", "5", "true", "off"]
BLANK_SENS = ["null", "''", None]


def _sens_readers(folder: Path, path: Path) -> dict:
    mf = index_gen.load_memory_file(path, folder)
    fm = _fm_for_cloud(path)
    payload = recall.build_index(folder)
    return {
        "recall": bool(recall.recall("zebra crossing", [payload], sensitivity_max="internal")),
        "lint": lint.cloud_egress_eligible(fm) is None,
        "dedup": dedup.cloud_egress_eligible(fm) is None,
        "index": index_gen._ceiling_ok(mf.raw_frontmatter.get("sensitivity"), "internal"),
    }


@pytest.mark.parametrize("value", UNREADABLE_SENS)
def test_an_unreadable_sensitivity_is_restricted_for_every_reader(tmp_path, value):
    path = _write(tmp_path, "sensitivity", value, False)
    assert _sens_readers(tmp_path, path) == {
        "recall": False, "lint": False, "dedup": False, "index": False,
    }


@pytest.mark.parametrize("value", BLANK_SENS)
def test_a_missing_or_blank_sensitivity_still_means_internal(tmp_path, value):
    path = _write(tmp_path, "sensitivity", value, False)
    readers = _sens_readers(tmp_path, path)
    assert readers["recall"] is True and readers["lint"] is True and readers["dedup"] is True
