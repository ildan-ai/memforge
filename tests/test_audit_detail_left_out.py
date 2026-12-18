"""A top-level `tier: detail` file that no index lists is counted, never named.

It has no MEMORY.md pointer, and a 2.0 index.md lists it only under the index
ceiling. A restricted one above the ceiling, or any one in a 1.x folder (which
has no index.md), would otherwise be reported nowhere.
"""

from __future__ import annotations

from pathlib import Path

from tests._two_oh import make_pair
from tests.test_audit_a2 import _audit, _canonical_lines, _clean_two, _put


def _hidden(folder: Path, name: str, sensitivity: str) -> None:
    _put(
        folder,
        name,
        _canonical_lines(
            "u-" + name[:-3],
            "Secret topic",
            tier="detail",
            sensitivity=(f"sensitivity: {sensitivity}", f"x-memforge-sensitivity: {sensitivity}"),
        ),
    )


def test_a_restricted_top_level_detail_file_is_counted_without_its_name(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _hidden(folder, "hidden.md", "restricted")

    blob = _audit(folder)

    assert "index.md leaves out 1 top-level tier: detail file(s) above the index ceiling 'internal'" in blob["health"]
    counted = [line for line in blob["health"] if "leaves out" in line and "detail" in line]
    assert len(counted) == 1 and "hidden" not in counted[0] and "Secret" not in counted[0]
    assert blob["orphan_files"] == []


def test_a_detail_file_within_the_ceiling_is_not_counted(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _hidden(folder, "visible.md", "internal")

    blob = _audit(folder)

    assert not [line for line in blob["health"] if "leaves out" in line and "detail" in line]


def test_two_restricted_detail_files_are_counted_together(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _hidden(folder, "one.md", "restricted")
    _hidden(folder, "two.md", "privileged")

    assert "index.md leaves out 2 top-level tier: detail file(s) above the index ceiling 'internal'" in _audit(folder)["health"]


def test_a_1x_folder_reports_a_restricted_top_level_detail_file_as_listed_nowhere(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    before = _audit(pair.one)["health"]
    (pair.one / "hidden.md").write_text(
        "---\nname: Hidden\ndescription: Hidden.\ntype: reference\ntier: detail\n"
        "sensitivity: restricted\ntags:\n- topic:t\nowner: operator\nstatus: active\n"
        "created: '2026-01-01'\n---\n\nBody.\n",
        encoding="utf-8",
        newline="\n",
    )

    blob = _audit(pair.one)

    assert not [line for line in before if "listed in no index" in line]
    lines = [line for line in blob["health"] if "listed in no index" in line]
    assert lines == [
        "1 top-level tier: detail file(s) above the default index ceiling 'internal' "
        "are listed in no index: a 1.x folder has no index.md"
    ]
    assert "hidden" not in lines[0]
