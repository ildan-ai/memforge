"""Tests for the 2.0 invariants reported by memforge.cli.audit.audit_target.

Covers the blocker and health findings for canonical 2.0 folders: label
mirror mismatches, projection drift, reserved memory names, a missing root
index, lifecycle and access conflicts reported once each, the left-out count
line for MEMORY.md, raised index/recall ceilings, and the unchanged behavior
for 1.x folders including per-file checks of prefixed files.
"""

from __future__ import annotations

import contextlib
import io
from pathlib import Path

from memforge.cli.audit import audit_target
from memforge.cli.index_gen import process
from tests._two_oh import make_mixed, make_pair


def _audit(folder: Path) -> dict:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _, blob = audit_target(folder, stale_days=9999, fix=False, add_defaults=False, json_out=True)
    assert blob is not None
    return blob


def _clean_two(tmp_path: Path) -> Path:
    pair = make_pair(tmp_path)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        process(pair.one, "write")
    text = (pair.one / "MEMORY.md").read_text(encoding="utf-8")
    (pair.two / "MEMORY.md").write_text(text, encoding="utf-8", newline="\n")
    return pair.two


def _canonical_lines(
    uid: str,
    name: str,
    *,
    sensitivity: tuple[str, ...] = ("sensitivity: internal", "x-memforge-sensitivity: internal"),
    tier: str = "index",
    extra: tuple[str, ...] = (),
) -> list[str]:
    return [
        "type: project",
        f'title: "{name}"',
        f'description: "{name} memory."',
        'tags: ["t"]',
        "status: stable",
        *sensitivity,
        f"x-memforge-name: {name}",
        f"x-memforge-uid: {uid}",
        f"x-memforge-tier: {tier}",
        "x-memforge-owner: team",
        'x-memforge-created: "2026-01-01"',
        "x-memforge-status: active",
        *extra,
    ]


def _put(folder: Path, rel: str, lines: list[str], body: str = "Body.\n") -> None:
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + "\n".join(lines) + "\n---\n\n" + body, encoding="utf-8", newline="\n")


def _config(folder: Path, text: str) -> None:
    (folder / ".memforge").mkdir(parents=True, exist_ok=True)
    (folder / ".memforge" / "config.yaml").write_text(text, encoding="utf-8", newline="\n")


_MARKERS = (
    "label_mirror_mismatch",
    "projection_drift",
    "index_ceiling_raised",
    "recall_ceiling_raised",
    "MEMORY.md leaves out",
    "reserved_name",
    "okf_",
)


def _invariant_entries(blob: dict) -> list[str]:
    return [e for e in [*blob["violations"], *blob["health"]] if any(m in e for m in _MARKERS)]


def test_clean_2_0_folder_has_only_the_ceiling_note(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    blob = _audit(folder)
    assert _invariant_entries(blob) == [
        "MEMORY.md leaves out 1 tier: index file(s): 1 above the index ceiling 'internal', 0 with an access_label_conflict",
    ]


def test_bare_sensitivity_that_differs_is_a_blocker(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _put(
        folder,
        "mirror.md",
        _canonical_lines("u-m", "Mirror", sensitivity=("sensitivity: public", "x-memforge-sensitivity: internal")),
    )
    assert "mirror.md: label_mirror_mismatch: sensitivity differs: bare='public', x-memforge='internal'" in _audit(folder)["violations"]


def test_missing_prefixed_sensitivity_is_a_blocker(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _put(folder, "nopref.md", _canonical_lines("u-np", "Nopref", sensitivity=("sensitivity: internal",)))
    _put(folder, "nobare.md", _canonical_lines("u-nb", "Nobare", sensitivity=("x-memforge-sensitivity: internal",)))
    violations = _audit(folder)["violations"]
    assert "nopref.md: label_mirror_mismatch: x-memforge-sensitivity absent, bare sensitivity present" in violations
    assert "nobare.md: label_mirror_mismatch: bare sensitivity absent, x-memforge-sensitivity present" in violations


def test_access_in_one_form_only_is_a_blocker(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _put(folder, "acc.md", _canonical_lines("u-acc", "Acc", extra=("access: team-x",)))
    assert "acc.md: label_mirror_mismatch: bare access present, x-memforge-access absent" in _audit(folder)["violations"]


def test_equal_invalid_labels_in_both_forms_are_not_a_mirror_mismatch(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _put(
        folder,
        "badlabel.md",
        _canonical_lines("u-bl", "Badlabel", sensitivity=("sensitivity: secret", "x-memforge-sensitivity: secret")),
    )
    blob = _audit(folder)
    assert not [e for e in blob["violations"] if "badlabel.md" in e and "label_mirror_mismatch" in e]


def test_projection_drift_is_a_warning(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    lines = ['title: "Wrong"' if line == 'title: "Real"' else line for line in _canonical_lines("u-dr", "Real")]
    _put(folder, "drift.md", lines)
    blob = _audit(folder)
    assert "drift.md: projection_drift: key title: file='Wrong', projected='Real'" in blob["health"]
    assert not [v for v in blob["violations"] if "projection_drift" in v]


def test_uid_that_differs_from_its_stem_gives_no_false_lifecycle_conflict(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _put(
        folder,
        "topic/winner.md",
        _canonical_lines("u-win", "Winner", extra=("x-memforge-decision-topic: dt2", "x-memforge-replaces: [u-lose]")),
    )
    lines = _canonical_lines(
        "u-lose",
        "Loser",
        extra=("x-memforge-decision-topic: dt2", "x-memforge-superseded-by: [u-win]"),
    )
    lines = ["x-memforge-status: superseded" if line == "x-memforge-status: active" else line for line in lines]
    lines = ["status: deprecated" if line == "status: stable" else line for line in lines]
    lines.append("superseded_by: /topic/winner.md")
    _put(folder, "loser.md", lines)
    blob = _audit(folder)
    assert not [h for h in blob["health"] if "loser.md" in h and "lifecycle_bare_conflict" in h]
    assert not any("decision_b.md" in h and "lifecycle_bare_conflict" in h for h in blob["health"])


def test_a_real_lifecycle_conflict_is_reported_once(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    lines = [line for line in _canonical_lines("u-lc", "Lc") if line != "status: stable"] + ["status: gated"]
    _put(folder, "lc.md", lines)
    blob = _audit(folder)
    matches = [h for h in blob["health"] if "lc.md" in h and "lifecycle_bare_conflict" in h]
    assert len(matches) == 1


def test_access_label_conflict_is_reported_once(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _put(
        folder,
        "conflict.md",
        _canonical_lines("u-cf", "Conflict", extra=("access: team-a", "x-memforge-access: team-b")),
    )
    blob = _audit(folder)
    assert len([v for v in blob["violations"] if "conflict.md" in v and "access_label_conflict" in v]) == 1
    assert len([v for v in blob["violations"] if "conflict.md" in v and "label_mirror_mismatch" in v]) == 1


def test_missing_root_index_is_a_blocker(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    (folder / "index.md").unlink()
    assert "okf_version_missing: root index.md is missing" in _audit(folder)["violations"]


def test_a_memory_named_log_is_a_reserved_name_blocker(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _put(folder, "log.md", _canonical_lines("u-log", "Logbook"))
    assert "log.md: reserved_name: memory file uses reserved name 'log.md'" in _audit(folder)["violations"]


def test_left_out_count_includes_conflicts_and_skips_detail_files(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _put(
        folder,
        "conflict.md",
        _canonical_lines("u-cf", "Conflict", extra=("access: team-a", "x-memforge-access: team-b")),
    )
    _put(
        folder,
        "hidden_detail.md",
        _canonical_lines(
            "u-hd",
            "Hidden",
            tier="detail",
            sensitivity=("sensitivity: restricted", "x-memforge-sensitivity: restricted"),
        ),
    )
    assert (
        "MEMORY.md leaves out 2 tier: index file(s): 1 above the index ceiling 'internal', 1 with an access_label_conflict"
        in _audit(folder)["health"]
    )


def test_raised_ceilings_are_warnings(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _config(
        folder,
        'spec_version: "2.0.0"\nindex:\n  sensitivity_max: restricted\nrecall:\n  sensitivity_max: privileged\n',
    )
    blob = _audit(folder)
    assert "index_ceiling_raised: index.sensitivity_max is 'restricted', above the default 'internal'" in blob["health"]
    assert "recall_ceiling_raised: recall.sensitivity_max is 'privileged', above the default 'internal'" in blob["health"]
    assert not [h for h in blob["health"] if h.startswith("MEMORY.md leaves out")]


def test_ceilings_at_the_default_or_lower_are_quiet(tmp_path: Path) -> None:
    folder = _clean_two(tmp_path)
    _config(
        folder,
        'spec_version: "2.0.0"\nindex:\n  sensitivity_max: internal\nrecall:\n  sensitivity_max: public\n',
    )
    assert not [h for h in _audit(folder)["health"] if "ceiling_raised" in h]


def test_1x_folder_gets_no_2_0_findings(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    _config(pair.one, "index:\n  sensitivity_max: restricted\n")
    assert _invariant_entries(_audit(pair.one)) == []


def test_prefixed_file_in_a_1x_folder_is_checked_per_file(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    _put(
        pair.one,
        "stray.md",
        [
            "name: Stray",
            'description: "Stray."',
            "type: project",
            "sensitivity: public",
            "x-memforge-sensitivity: internal",
        ],
    )
    blob = _audit(pair.one)
    assert "stray.md: label_mirror_mismatch: sensitivity differs: bare='public', x-memforge='internal'" in blob["violations"]
    assert not [e for e in _invariant_entries(blob) if "okf_" in e or "reserved_name" in e or "MEMORY.md leaves out" in e]


def test_prefixed_file_with_an_access_conflict_in_a_1x_folder_still_gets_its_label_check(
    tmp_path: Path,
) -> None:
    pair = make_pair(tmp_path)
    _put(
        pair.one,
        "both.md",
        [
            "name: Both",
            'description: "Both."',
            "type: project",
            "sensitivity: public",
            "x-memforge-sensitivity: internal",
            "access: team-a",
            "x-memforge-access: team-b",
        ],
    )
    blob = _audit(pair.one)
    assert [v for v in blob["violations"] if "both.md" in v and "access_label_conflict" in v]
    assert "both.md: label_mirror_mismatch: sensitivity differs: bare='public', x-memforge='internal'" in blob["violations"]


def test_1_0_form_file_in_a_2_0_folder_is_reported_as_not_canonical(tmp_path: Path) -> None:
    tmp_path.joinpath("m").mkdir()
    folder = make_mixed(tmp_path / "m")
    blob = _audit(folder)
    assert "detail_c.md: not_canonical: not canonical; the next write or okf-project fixes it" in blob["health"]
    assert not any("detail_c.md" in v and "label_mirror_mismatch" in v for v in blob["violations"])
    assert not any(h.startswith("detail_c.md: projection_drift:") for h in blob["health"])


def test_a_failing_invariant_check_is_a_violation(tmp_path: Path, monkeypatch) -> None:
    folder = _clean_two(tmp_path)

    def _boom(_folder: Path) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("memforge.cli.audit.audit_2_0", _boom)
    assert any(v.startswith("2.0 invariants did not run (RuntimeError: boom)") for v in _audit(folder)["violations"])


def _generated_two(tmp_path: Path, *, conflict: bool = False) -> Path:
    # returns the 2.0 folder of make_pair with MEMORY.md written by the 2.0 index generator
    # (default ceiling internal), optionally with a tier: index memory whose access labels conflict
    pair = make_pair(tmp_path)
    if conflict:
        _put(
            pair.two,
            "conflict.md",
            _canonical_lines("u-cf", "Conflict", extra=("access: team-a", "x-memforge-access: team-b")),
        )
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        process(pair.two, "write")
    return pair.two


def test_a_memory_above_the_ceiling_is_not_an_orphan_when_the_2_0_generator_left_it_out(tmp_path: Path) -> None:
    blob = _audit(_generated_two(tmp_path))
    assert not [v for v in blob["violations"] if "Orphan file" in v and "restricted_d.md" in v]
    assert "restricted_d.md" not in blob["orphan_files"]
    assert any(h.startswith("MEMORY.md leaves out 1 tier: index file(s): 1 above") for h in blob["health"])


def test_a_memory_left_out_by_an_access_conflict_is_not_an_orphan(tmp_path: Path) -> None:
    blob = _audit(_generated_two(tmp_path, conflict=True))
    assert not [v for v in blob["violations"] if "Orphan file" in v and "conflict.md" in v]
    assert "conflict.md" not in blob["orphan_files"]
    assert [v for v in blob["violations"] if "conflict.md" in v and "access_label_conflict" in v]


def test_a_memory_within_the_ceiling_that_is_not_pointed_to_is_still_an_orphan(tmp_path: Path) -> None:
    folder = _generated_two(tmp_path)
    _put(folder, "late.md", _canonical_lines("u-late", "Late"))
    blob = _audit(folder)
    assert "Orphan file (no pointer): late.md" in blob["violations"]
    assert "late.md" in blob["orphan_files"]