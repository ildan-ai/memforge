"""Tests for memforge.cli.dedup over 1.0 and canonical 2.0 memory folders.

Covers catalog collection parity between the two forms, generated-index
exclusion, unreadable-memory exclusion under cloud egress, broken-config
fallback, and the raw-dict cloud-egress ceiling pin.
"""

from __future__ import annotations

from pathlib import Path

from memforge.cli import dedup
from memforge.frontmatter import parse, render
from tests._two_oh import make_invalid_config, make_pair

GOLDEN_LINES = [
    "1 | access_e.md | [project] Epsilon: [redacted: access_restricted; not cloud-eligible]",
    "2 | decision_a.md | [feedback] Alpha: Alpha decision.",
    "3 | decision_b.md | [feedback] Beta: Beta decision.",
    "4 | detail_c.md | [reference] Gamma: Gamma detail.",
    "5 | restricted_d.md | [project] Delta: [redacted: sensitivity_above_ceiling; not cloud-eligible]",
    "6 | topic/inner_h.md | [reference] Eta: Eta in a subfolder.",
]


def test_1x_golden(tmp_path):
    """A 1.0-form folder catalogues the five memories with redacted descriptions under cloud dispatch."""
    pair = make_pair(tmp_path)
    files, lines, _warnings = dedup.collect_catalog(pair.one, False, 0, True)
    assert [p.name for p in files] == [
        "access_e.md",
        "decision_a.md",
        "decision_b.md",
        "detail_c.md",
        "restricted_d.md",
        "inner_h.md",
    ]
    assert lines == GOLDEN_LINES


def test_2_0_catalog_equals_1x(tmp_path):
    """The canonical 2.0 folder yields the identical catalog as the 1.0 folder for every mode."""
    pair = make_pair(tmp_path)
    for cloud in (False, True):
        for redact in (True, False):
            files_2, lines_2, warn_2 = dedup.collect_catalog(pair.two, redact, 0, cloud)
            files_1, lines_1, warn_1 = dedup.collect_catalog(pair.one, redact, 0, cloud)
            assert [p.name for p in files_2] == [p.name for p in files_1]
            assert lines_2 == lines_1
            assert warn_2 == warn_1


def test_2_0_generated_index_not_catalogued(tmp_path):
    """The generated root index.md in a 2.0 folder is not treated as a memory."""
    pair = make_pair(tmp_path)
    files, _lines, _warnings = dedup.collect_catalog(pair.two, False, 0)
    assert "index.md" not in [p.name for p in files]


def test_1x_folder_keeps_memory_named_index(tmp_path):
    """A hand-written index.md memory in a 1.0 folder is still catalogued."""
    folder = tmp_path / "plain"
    folder.mkdir()
    text = render({"name": "Idx", "type": "reference", "description": "A real memory."}, "Body.\n")
    (folder / "index.md").write_text(text, encoding="utf-8", newline="\n")
    files, lines, _warnings = dedup.collect_catalog(folder, False, 0)
    assert "index.md" in [p.name for p in files]
    assert any("Idx" in line for line in lines)


def test_unreadable_memory_left_out_even_for_cloud(tmp_path):
    """A memory with conflicting bare/prefixed access labels is excluded from the catalog in both modes."""
    pair = make_pair(tmp_path)
    path = pair.two / "access_e.md"
    text = path.read_text(encoding="utf-8")
    assert "x-memforge-access: team-x" in text
    broken = text.replace("x-memforge-access: team-x", "x-memforge-access: team-y")
    assert broken != text
    path.write_text(broken, encoding="utf-8", newline="\n")
    for cloud in (False, True):
        files, lines, _warnings = dedup.collect_catalog(pair.two, False, 0, cloud)
        names = [p.name for p in files]
        assert "access_e.md" not in names
        assert not any("Epsilon" in line for line in lines)
        assert not any("Labelled" in line for line in lines)
        assert set(names) == {
            "decision_a.md",
            "decision_b.md",
            "detail_c.md",
            "restricted_d.md",
            "inner_h.md",
        }


def test_broken_config_reads_as_1x_and_warns(tmp_path, capsys):
    """A folder with an unreadable spec_version is catalogued as 1.0 form and warns on stderr."""
    folder = make_invalid_config(tmp_path)
    files, _lines, _warnings = dedup.collect_catalog(folder, False, 0)
    assert len(files) == 6
    assert "warning" in capsys.readouterr().err


def test_cloud_egress_ceiling_from_bare_mirrors(tmp_path):
    """cloud_egress_eligible on the raw parsed mapping flags restricted sensitivity and access labels."""
    pair = make_pair(tmp_path)
    fm_d, _body = parse((pair.two / "restricted_d.md").read_text(encoding="utf-8"))
    fm_e, _body = parse((pair.two / "access_e.md").read_text(encoding="utf-8"))
    fm_a, _body = parse((pair.two / "decision_a.md").read_text(encoding="utf-8"))
    assert dedup.cloud_egress_eligible(fm_d) == "sensitivity_above_ceiling"
    assert dedup.cloud_egress_eligible(fm_e) == "access_restricted"
    assert dedup.cloud_egress_eligible(fm_a) is None