"""An `access` value that is present but cannot be read as labels is restricted.

A mapping, a number, a boolean or a nested value used to yield no labels, and
no labels means visible to everyone. Every reader must fail closed instead,
while a missing or empty value keeps its meaning (visible).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from memforge import recall
from memforge.cli import dedup, lint

UNREADABLE = [
    "{team: x}",
    "{}",
    "5",
    "true",
    "false",
    "[1]",
    "[true]",
    "[null]",
    "[[a]]",
    "[{a: b}]",
    "[public, 5]",
    "[internal, {a: b}]",
]
EMPTY = ["[]", "''", "null", "[public]", "[internal]"]


def _write(folder: Path, name: str, access_line: str | None) -> None:
    lines = [
        f"name: {name}",
        "type: reference",
        "description: zebra crossing facts",
        "status: active",
        f"uid: {name}-uid",
    ]
    if access_line is not None:
        lines.append(f"access: {access_line}")
    (folder / f"{name}.md").write_text(
        "---\n" + "\n".join(lines) + "\n---\nbody\n", encoding="utf-8"
    )


def _hit_names(folder: Path) -> list[str]:
    payload = recall.build_index(folder)
    return [h.name for h in recall.recall("zebra crossing", [payload])]


@pytest.mark.parametrize("value", UNREADABLE)
def test_unreadable_access_is_not_shown_by_recall(tmp_path, value):
    _write(tmp_path, "m", value)
    assert _hit_names(tmp_path) == []


@pytest.mark.parametrize("value", EMPTY + [None])
def test_missing_or_empty_access_stays_visible(tmp_path, value):
    _write(tmp_path, "m", value)
    assert _hit_names(tmp_path) == ["m"]


@pytest.mark.parametrize("value", UNREADABLE)
def test_unreadable_access_stays_off_the_cloud_path(value):
    fm = yaml.safe_load(f"access: {value}\n")
    assert lint.cloud_egress_eligible(fm) == "access_restricted"
    assert dedup.cloud_egress_eligible(fm) == "access_restricted"


@pytest.mark.parametrize("value", EMPTY)
def test_empty_access_stays_on_the_cloud_path(value):
    fm = yaml.safe_load(f"access: {value}\n")
    assert lint.cloud_egress_eligible(fm) is None
    assert dedup.cloud_egress_eligible(fm) is None
    assert lint.cloud_egress_eligible({}) is None
    assert dedup.cloud_egress_eligible({}) is None


def test_index_built_by_the_old_version_is_not_served(tmp_path):
    """A cache whose file fingerprint still matches must not keep the old answer."""
    _write(tmp_path, "m", "{team: x}")
    fresh = recall.build_index(tmp_path)
    uid = next(iter(fresh["entries"]))
    stale = json.loads(json.dumps(fresh))
    stale["version"] = recall.INDEX_VERSION - 1
    stale["entries"][uid]["access"] = []
    recall.write_index(tmp_path, stale)
    served, _ = recall.current_index(tmp_path)
    assert served["entries"][uid]["access"] != []
    assert [h.name for h in recall.recall("zebra crossing", [served])] == []