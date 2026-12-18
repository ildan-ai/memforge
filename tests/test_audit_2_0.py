"""Tests for auditing 2.0-form memory folders.

Canonical 2.0 memories carry their frontmatter under `x-memforge-` prefixed
keys, and generated index files plus the dot-spelled archive folder exist only
in that form. The audit must treat a migrated folder exactly like the 1.x
folder it came from: same file count, same violations, same health notes. A
reader that only understands bare keys would report every migrated memory as
missing its identity fields, which would make migration look like corruption.

The 1.x vs 2.0 comparisons share one generated MEMORY.md so both forms are
audited against identical pointers, isolating the frontmatter dialect as the
only difference.
"""

from __future__ import annotations

import contextlib
import io
from pathlib import Path

from memforge.bundle import render_canonical
from memforge.bundle_migrate import to_2_0
from memforge.cli.audit import audit_target
from memforge.cli.index_gen import process
from tests._two_oh import MEMORIES, make_invalid_config, make_mixed, make_pair


def _audit(folder: Path) -> dict:
    # stale_days is set high so staleness never contaminates the comparison.
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _, blob = audit_target(
            folder,
            stale_days=9999,
            fix=False,
            add_defaults=False,
            json_out=True,
        )
    assert blob is not None
    return blob


def _with_index(pair_folder_one: Path, *folders: Path) -> None:
    # Build the index once in the 1.x folder, then reuse the identical text so
    # both dialects are audited against the same pointer set.
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        process(pair_folder_one, "write")
    text = (pair_folder_one / "MEMORY.md").read_text(encoding="utf-8")
    for folder in folders:
        (folder / "MEMORY.md").write_text(text, encoding="utf-8", newline="\n")


# Findings only a 2.0 folder can have (the invariants 29 to 31 check and the ceiling notes);
# the 1.x audit has no counterpart, so the migration comparison leaves them out.
_INVARIANT_FINDING_MARKERS = (
    "label_mirror_mismatch",
    "projection_drift",
    "index_ceiling_raised",
    "recall_ceiling_raised",
    "MEMORY.md leaves out",
    "not_canonical",
)


def _is_invariant_finding(text: str) -> bool:
    return any(marker in text for marker in _INVARIANT_FINDING_MARKERS)


def _core(blob: dict) -> dict:
    # The comparable part of a blob. The concurrency pass's entries are dropped
    # from both lists: its health text embeds the folder path and its violations
    # belong to a separate reader.
    return {
        "violations": [
            v for v in blob["violations"]
            if not v.startswith("[v0.4") and not _is_invariant_finding(v)
        ],
        "health": [
            h for h in blob["health"]
            if not h.startswith("[v0.4") and not _is_invariant_finding(h)
        ],
        "file_count": blob["file_count"],
        "types": dict(blob["types"]),
        "orphan_files": list(blob["orphan_files"]),
        "orphan_pointers": list(blob["orphan_pointers"]),
    }


def test_2_0_form_is_read_not_reported_as_missing_fields(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)

    blob = _audit(pair.two)

    # The prefixed keys are the canonical form, so absent bare keys are not
    # absent fields.
    for fragment in ("missing 'name'", "missing 'type'", "missing 'description'"):
        assert not any(fragment in v for v in blob["violations"])


def test_generated_index_files_are_not_memories_in_2_0(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)

    blob = _audit(pair.two)

    # Generated indexes are tooling output, not memories; auditing them as
    # files would flag every migrated folder.
    for entry in [*blob["violations"], *blob["orphan_files"]]:
        assert "index.md" not in entry
    assert not any("no frontmatter block" in v for v in blob["violations"])


def test_dot_archive_is_not_audited(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)

    blob = _audit(pair.two)

    # The dot-spelled archive holds retired memories outside the audit contract.
    for entry in [*blob["violations"], *blob["health"]]:
        assert ".archive" not in entry
    assert blob["file_count"] == _audit(pair.one)["file_count"]


def test_2_0_audit_equals_1x_audit(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    _with_index(pair.one, pair.two)

    # Migration must be invisible to the audit: same counts, same findings.
    assert _core(_audit(pair.two)) == _core(_audit(pair.one))


def test_mixed_form_folder_audits_like_1x(tmp_path: Path) -> None:
    tmp_path.joinpath("m").mkdir()
    mixed = make_mixed(tmp_path / "m")
    tmp_path.joinpath("p").mkdir()
    p = make_pair(tmp_path / "p")
    _with_index(p.one, mixed)

    # One 1.0-form file among 2.0 files must not change the audit outcome.
    assert _core(_audit(mixed)) == _core(_audit(p.one))


def test_access_label_conflict_is_a_blocker_and_stops_checks_on_that_file(
    tmp_path: Path,
) -> None:
    pair = make_pair(tmp_path)
    (pair.two / "conflict.md").write_text(
        "---\n"
        "name: Conflict\n"
        "description: Two access labels that disagree.\n"
        "type: project\n"
        "x-memforge-uid: u-conflict\n"
        "x-memforge-owner: team\n"
        'x-memforge-created: "2026-01-01"\n'
        "x-memforge-status: active\n"
        "sensitivity: internal\n"
        "access: team-a\n"
        "x-memforge-access: team-b\n"
        "---\n"
        "\n"
        "Body.\n",
        encoding="utf-8",
        newline="\n",
    )
    tmp_path.joinpath("clean").mkdir()
    clean = make_pair(tmp_path / "clean")

    blob = _audit(pair.two)

    assert any(
        "conflict.md" in v and "access_label_conflict" in v for v in blob["violations"]
    )
    # The conflict is decisive: later checks on the same file would only stack
    # noise on top of a blocker that already requires a human decision.
    assert not any(
        "conflict.md" in v and ("missing" in v or "empty body" in v)
        for v in blob["violations"]
    )
    assert blob["file_count"] == _audit(clean.two)["file_count"] + 1


def test_bare_lifecycle_conflict_is_a_health_warning(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    (pair.two / "drift.md").write_text(
        "---\n"
        "name: Drift\n"
        "description: Bare and prefixed status disagree.\n"
        "type: project\n"
        "sensitivity: internal\n"
        "status: gated\n"
        "x-memforge-status: active\n"
        "x-memforge-uid: u-drift\n"
        "x-memforge-owner: team\n"
        'x-memforge-created: "2026-01-01"\n'
        "---\n"
        "\n"
        "Body.\n",
        encoding="utf-8",
        newline="\n",
    )

    blob = _audit(pair.two)

    # A bare key beside its prefixed twin is ambiguous but resolvable, so it
    # degrades recall confidence rather than breaking integrity.
    assert any(
        "drift.md" in h and "lifecycle_bare_conflict" in h for h in blob["health"]
    )
    assert not any(
        "drift.md" in v and "missing" in v for v in blob["violations"]
    )


def test_add_defaults_refuses_on_a_2_0_folder(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    pair = make_pair(tmp_path)
    root = pair.two
    before = {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }

    def _refuse(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("prompted")

    monkeypatch.setattr("builtins.input", _refuse)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        audit_target(
            root, stale_days=9999, fix=False, add_defaults=True, json_out=False
        )
    # Reading stderr after the call keeps the report path under capsys while
    # stdout alone is discarded.
    err = capsys.readouterr().err
    assert "--add-defaults" in err
    assert "2.0" in err

    after = {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }
    # A refusal must leave the canonical form byte-identical.
    assert after == before


def test_broken_spec_version_is_a_blocker(tmp_path: Path) -> None:
    folder = make_invalid_config(tmp_path)

    blob = _audit(folder)

    assert any(".memforge/config.yaml" in v for v in blob["violations"])


def test_1x_folder_with_a_memory_named_index_is_still_audited(tmp_path: Path) -> None:
    folder = make_pair(tmp_path).one
    (folder / "index.md").write_text(
        "---\n"
        "name: Index note\n"
        "description: A memory that happens to be named index.\n"
        "type: reference\n"
        "tier: index\n"
        "status: active\n"
        "sensitivity: internal\n"
        "uid: u-idx\n"
        "owner: team\n"
        "created: 2026-01-01\n"
        "tags: [t]\n"
        "---\n"
        "\n"
        "Body.\n",
        encoding="utf-8",
        newline="\n",
    )

    blob = _audit(folder)

    # In a 1.x folder index.md is an ordinary memory: counted, and reported
    # when nothing points at it.
    assert blob["file_count"] == 8
    assert "Orphan file (no pointer): index.md" in blob["violations"]


def test_1x_folder_dot_archive_is_not_audited(tmp_path: Path) -> None:
    folder = make_pair(tmp_path).one
    text = (folder / "archive" / "old_f.md").read_text(encoding="utf-8")
    dot_archive = folder / ".archive"
    dot_archive.mkdir()
    (dot_archive / "old_f.md").write_text(text, encoding="utf-8", newline="\n")

    tmp_path.joinpath("q").mkdir()
    untouched = make_pair(tmp_path / "q").one

    # A dot-spelled archive is not part of the store in either dialect.
    assert _audit(folder)["file_count"] == _audit(untouched)["file_count"]


def test_1x_audit_golden(tmp_path: Path) -> None:
    p = make_pair(tmp_path)
    _with_index(p.one)

    blob = _audit(p.one)

    assert blob["file_count"] == 7
    assert blob["types"] == {
        "user": 0,
        "feedback": 2,
        "project": 2,
        "reference": 3,
        "other": 0,
    }
    # detail_c.md is a top-level tier: detail file: it has no pointer, and that is allowed.
    assert blob["orphan_files"] == []
    assert blob["orphan_pointers"] == []
    assert [v for v in blob["violations"]] == [
        "Rollup README incomplete: topic/README.md has no pointer to 1 file(s): inner_h.md",
    ]

    def topic_note(fname: str) -> str:
        return (
            f"{fname}: no topic: tag (weakens recall triggers; lands in the "
            "MEMORY.md '(no topic)' section)"
        )

    # Files missing both required lines emit Why, How, then topic, in file
    # order; reference files emit topic alone. The file order follows the
    # audit's own Path sort, which differs between POSIX (README.md first)
    # and Windows (case-insensitive).
    types = {
        "access_e.md": "project",
        "decision_a.md": "feedback",
        "decision_b.md": "feedback",
        "detail_c.md": None,
        "restricted_d.md": "project",
        "topic/README.md": None,
        "topic/inner_h.md": None,
    }
    top = sorted(p.one / n for n in types if "/" not in n)
    sub = sorted(p.one / n for n in types if "/" in n)
    ordered = [q.relative_to(p.one).as_posix() for q in top + sub]
    expected: list[str] = []
    for fname in ordered:
        ftype = types[fname]
        if ftype is not None:
            expected.append(f"{fname} ({ftype}): missing **Why:** line")
            expected.append(f"{fname} ({ftype}): missing **How to apply:** line")
        expected.append(topic_note(fname))

    observed = [h for h in blob["health"] if not h.startswith("[v0.4")]
    assert observed == expected


def test_audit_does_not_warn_on_a_projected_superseded_by_when_uid_differs_from_stem(
    tmp_path: Path,
) -> None:
    pair = make_pair(tmp_path)

    blob = _audit(pair.two)

    # The fixture's replacement has uid `u-a` in file `decision_a.md`, so
    # resolving by file stem would disagree with the stored uid and warn on a
    # clean store.
    assert not any("lifecycle_bare_conflict" in h for h in blob["health"])


def test_audit_resolves_superseded_by_by_the_okf_path_rule(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    folder = pair.two

    fm_a, body_a = MEMORIES["decision_a.md"]
    decoy = dict(fm_a)
    decoy["uid"] = "u-decoy"
    decoy["name"] = "Decoy"
    del decoy["replaces"]
    decoy_fm = to_2_0(decoy, superseded_by_path=None, competing_claim=False)
    target = folder / "topic" / "decision_a.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_canonical(decoy_fm, body_a), encoding="utf-8", newline="\n")

    fm_b, body_b = MEMORIES["decision_b.md"]
    moved = dict(fm_b)
    moved["uid"] = "u-moved"
    moved["name"] = "Moved"
    rooted_fm = to_2_0(moved, superseded_by_path="decision_a.md", competing_claim=False)
    assert rooted_fm["superseded_by"] == "/decision_a.md"
    moved_path = folder / "topic" / "moved.md"
    moved_path.write_text(
        render_canonical(rooted_fm, body_b), encoding="utf-8", newline="\n"
    )

    blob = _audit(folder)

    # /decision_a.md is the bundle root's file (uid u-a), not the same-named
    # file beside the memory (uid u-decoy)
    assert not [
        h for h in blob["health"] if "topic/moved.md" in h and "lifecycle_bare_conflict" in h
    ]

    relative_fm = dict(rooted_fm)
    relative_fm["superseded_by"] = "decision_a.md"
    moved_path.write_text(
        render_canonical(relative_fm, body_b), encoding="utf-8", newline="\n"
    )

    blob2 = _audit(folder)

    # control: a relative path resolves beside the memory, so the check can fire
    assert [
        h for h in blob2["health"] if "topic/moved.md" in h and "lifecycle_bare_conflict" in h
    ]