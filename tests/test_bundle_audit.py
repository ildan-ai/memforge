"""Tests for memforge.bundle_audit (invariants 29, 30, 31).

See SPEC.md §"Invariants", items 29, 30, 31.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from memforge.bundle_audit import AuditFinding, audit_2_0, case_collision_groups, file_findings


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

GIT = shutil.which("git") or "git"

needs_git = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="needs git for end-to-end tests",
)


def _write(folder: Path, relpath: str, content: str) -> None:
    """Write *content* to ``folder / relpath``, creating parent dirs."""
    target = folder / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _write_memory(folder: Path, relpath: str, body: str = "content.\n", **fm) -> None:
    """Write a memory file with the given frontmatter keys."""
    yaml_lines = "\n".join(f"{k}: {v!r}" for k, v in fm.items())
    text = (
        f"---\n{yaml_lines}\n---\n{body}"
    )
    _write(folder, relpath, text)


def _codes(folder: Path) -> list[str]:
    """Return sorted (code, level) pairs."""
    return sorted((f.code, f.level) for f in audit_2_0(folder))


def _by_code(folder: Path) -> dict[str, list[AuditFinding]]:
    """Return findings grouped by code."""
    result: dict[str, list[AuditFinding]] = {}
    for f in audit_2_0(folder):
        result.setdefault(f.code, []).append(f)
    return result


def _git(repo: Path, *args: str) -> str:
    """Run git in *repo* and return stdout."""
    result = subprocess.run(
        [GIT, "-C", str(repo), *args],
        capture_output=True, text=False, check=True, timeout=60,
    )
    return result.stdout.decode("utf-8")


def _write_mem_file(folder: Path, filename: str, body: str = "Content.\n", **fm: object) -> None:
    """Write a memory file with the given frontmatter keys."""
    import yaml as _yaml
    yaml_block = _yaml.dump(dict(fm), default_flow_style=False).strip()
    target = folder / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"---\n{yaml_block}\n---\n\n{body}",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Helper: write a canonical 2.0 memory for drift-free audit tests
# ---------------------------------------------------------------------------


def _write_canonical(
    folder: Path,
    relpath: str,
    body: str = "Content.\n",
    superseded_by_path: str | None = None,
    competing_claim: bool = False,
    **fm1: object,
) -> None:
    """Write a memory that matches what the 2.0 build produces.

    Builds the 1.x frontmatter dict, migrates to 2.0 with
    ``memforge.bundle_migrate.to_2_0``, then renders with
    ``memforge.bundle.render_canonical``.
    """
    from memforge.bundle import render_canonical
    from memforge.bundle_migrate import to_2_0

    fm2 = to_2_0(fm1, superseded_by_path=superseded_by_path, competing_claim=competing_claim)
    text = render_canonical(fm2, body)
    _write(folder, relpath, text)


# ---------------------------------------------------------------------------
# Clean bundle
# ---------------------------------------------------------------------------


def test_clean_bundle(tmp_path: Path) -> None:
    """A minimal clean bundle passes with no findings."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "title: Index\n"
           "---\n"
           "# Index\n")
    assert audit_2_0(tmp_path) == []


# ---------------------------------------------------------------------------
# okf_* failures propagated from check_okf
# ---------------------------------------------------------------------------


def test_okf_failure_propagated(tmp_path: Path) -> None:
    """An OKF failure is propagated as a BLOCKER with okf_ prefix."""
    _write(tmp_path, "index.md",
           "---\n"
           "okf_version: \"0.3\"\n"
           "---\n"
           "# Index\n"
           "prose\n")
    _write(tmp_path, "bad.md",
           "---\n"
           "- list\n"
           "---\n"
           "body\n")
    findings = audit_2_0(tmp_path)
    okf_codes = [f.code for f in findings if f.code.startswith("okf_")]
    assert "okf_frontmatter_not_mapping" in okf_codes
    assert "okf_index_body_malformed" in okf_codes
    # All okf_ findings are BLOCKER.
    for f in findings:
        if f.code.startswith("okf_"):
            assert f.level == "BLOCKER"


# ---------------------------------------------------------------------------
# reserved_name
# ---------------------------------------------------------------------------


def test_reserved_name_index(tmp_path: Path) -> None:
    """A memory file named index.md triggers reserved_name."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_canonical(tmp_path, "sub/index.md",
                     name="Test", type="feedback",
                     uid="test-uid")
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "reserved_name" in codes


def test_reserved_name_log(tmp_path: Path) -> None:
    """A memory file named log.md triggers reserved_name."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_canonical(tmp_path, "log.md",
                     name="Test", type="feedback",
                     uid="test-uid")
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "reserved_name" in codes


# ---------------------------------------------------------------------------
# case_collision
# ---------------------------------------------------------------------------


def _filesystem_case_sensitive(dir: Path) -> bool:
    """Return True when the file system holding *dir* is case-sensitive: write probe.md and report whether PROBE.md is absent."""
    probe = dir / "probe.md"
    probe.write_text("")
    return not (dir / "PROBE.md").exists()


def test_case_collision(tmp_path: Path) -> None:
    """Two live .md files differing only by case trigger case_collision."""
    if not _filesystem_case_sensitive(tmp_path):
        pytest.skip("filesystem is not case-sensitive")
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write(tmp_path, "Foo.md", "# Content\n")
    _write(tmp_path, "foo.md", "# Content\n")
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "case_collision" in codes


def test_case_collision_differing_folder_case_is_collision(tmp_path: Path) -> None:
    """Foo.md in A/ and foo.md in a/ collide: invariant 29 compares whole paths under NFC then casefold."""
    if not _filesystem_case_sensitive(tmp_path):
        pytest.skip("file system is case-insensitive: A/Foo.md and a/foo.md are one file")
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write(tmp_path, "A/Foo.md", "# Content\n")
    _write(tmp_path, "a/foo.md", "# Content\n")
    findings = audit_2_0(tmp_path)
    collisions = [f for f in findings if f.code == "case_collision"]
    assert collisions


def test_same_name_in_different_folders_not_collision(tmp_path: Path) -> None:
    """foo.md in A/ and foo.md in B/ are different paths: no collision."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write(tmp_path, "A/foo.md", "# Content\n")
    _write(tmp_path, "B/foo.md", "# Content\n")
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "case_collision" not in codes


def test_case_collision_grouping_pure(tmp_path: Path) -> None:
    """Test the grouping function directly (no filesystem)."""
    paths = [
        "a.md",
        "A.md",
        "b.md",
        "B.md",
        "c.md",
    ]
    groups = case_collision_groups(paths)
    assert len(groups) == 2
    # Each group sorted.
    assert groups[0] == ["A.md", "a.md"]
    assert groups[1] == ["B.md", "b.md"]


def test_case_collision_nfc_nfd(tmp_path: Path) -> None:
    """An NFC/NFD pair is grouped as a collision."""
    cafe_nfc = "\u00c9.md"  # É composed (NFC)
    cafe_nfd = "E\u0301.md"  # É decomposed (NFD)
    paths = [cafe_nfc, cafe_nfd]
    groups = case_collision_groups(paths)
    assert len(groups) == 1
    assert sorted(groups[0]) == sorted(paths)


def test_case_collision_memory_vs_memforge(tmp_path: Path) -> None:
    """MEMORY.md vs memory.md is a case collision."""
    groups = case_collision_groups(["MEMORY.md", "memory.md"])
    assert len(groups) == 1


# ---------------------------------------------------------------------------
# okf_version_missing
# ---------------------------------------------------------------------------


def test_root_index_missing(tmp_path: Path) -> None:
    """A missing root index.md triggers okf_version_missing."""
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "okf_version_missing" in codes


def test_root_index_no_okf_version(tmp_path: Path) -> None:
    """A root index.md without okf_version triggers okf_version_missing."""
    _write(tmp_path, "index.md",
           "---\n"
           "title: Test\n"
           "---\n"
           "# Test\n")
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "okf_version_missing" in codes


def test_root_index_with_okf_version(tmp_path: Path) -> None:
    """A root index.md with okf_version passes."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    okf_related = [f for f in audit_2_0(tmp_path) if "okf" in f.code]
    assert okf_related == []


# ---------------------------------------------------------------------------
# Invariant 30: label mirror mismatch
# ---------------------------------------------------------------------------


def test_label_mirror_mismatch_sensitivity_absent_bare(tmp_path: Path) -> None:
    """Bare sensitivity absent while x-memforge-sensitivity is present."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_memory(tmp_path, "test.md",
                  name="Test", type="feedback",
                  uid="test-uid",
                  **{"x-memforge-sensitivity": "public"})
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "label_mirror_mismatch" in codes


def test_label_mirror_mismatch_sensitivity_absent_both(tmp_path: Path) -> None:
    """Both sensitivity forms absent in a 2.0-form file is a BLOCKER label_mirror_mismatch."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    # A memory with no sensitivity key in either form.
    _write_memory(tmp_path, "test.md",
                  name="Test", type="feedback",
                  uid="test-uid",
                  **{"x-memforge-uid": "test-uid"})
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "label_mirror_mismatch" in codes
    detail = [f.detail for f in findings if f.code == "label_mirror_mismatch"]
    assert any("sensitivity absent in both forms" in d for d in detail)


def test_label_mirror_mismatch_sensitivity_differ(tmp_path: Path) -> None:
    """Bare and x-memforge-sensitivity differ."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_memory(tmp_path, "test.md",
                  name="Test", type="feedback",
                  uid="test-uid",
                  sensitivity="internal",
                  **{"x-memforge-sensitivity": "public"})
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "label_mirror_mismatch" in codes


def test_label_mirror_mismatch_access_missing_one(tmp_path: Path) -> None:
    """Bare access present while x-memforge-access absent."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_memory(tmp_path, "test.md",
                  name="Test", type="feedback",
                  uid="test-uid",
                  sensitivity="internal",
                  **{"x-memforge-sensitivity": "internal"},
                  access="team-a")
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "label_mirror_mismatch" in codes


def test_access_both_absent_is_ok(tmp_path: Path) -> None:
    """Both access forms absent is fine when using canonical form."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_canonical(tmp_path, "test.md",
                     name="Test", type="feedback",
                     uid="test-uid", sensitivity="internal",
                     status="active")
    findings = audit_2_0(tmp_path)
    blockers = [f for f in findings if f.level == "BLOCKER"]
    warns = [f for f in findings if f.level == "WARN"]
    assert blockers == [], f"unexpected BLOCKER: {blockers}"
    assert warns == [], f"unexpected WARN: {warns}"


# ---------------------------------------------------------------------------
# access_label_conflict
# ---------------------------------------------------------------------------


def test_access_label_conflict(tmp_path: Path) -> None:
    """An access label conflict (bare != x-memforge) triggers BLOCKER."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_memory(tmp_path, "test.md",
                  name="Test", type="feedback",
                  uid="test-uid",
                  sensitivity="internal",
                  **{"x-memforge-sensitivity": "internal"},
                  access="team-a",
                  **{"x-memforge-access": "team-b"})
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "access_label_conflict" in codes


# ---------------------------------------------------------------------------
# Invariant 31: projection drift (WARN)
# ---------------------------------------------------------------------------


def test_canonical_memory_no_drift(tmp_path: Path) -> None:
    """A canonical 2.0 memory produces no projection drift."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_canonical(tmp_path, "test.md",
                     name="Test", type="feedback",
                     uid="test-uid", sensitivity="internal",
                     status="active")
    findings = audit_2_0(tmp_path)
    drift = [f for f in findings if f.code == "projection_drift"]
    assert drift == []


def test_drift_title(tmp_path: Path) -> None:
    """A mismatched title produces WARN projection_drift."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_canonical(tmp_path, "test.md",
                     name="Original", type="feedback",
                     uid="test-uid", sensitivity="internal",
                     status="active")
    # Introduce drift by replacing the title line.
    path = tmp_path / "test.md"
    text = path.read_text("utf-8")
    original_text = text
    text = text.replace('title: "Original"', 'title: "Changed"')
    assert text != original_text, "replace did not change text"
    path.write_text(text, encoding="utf-8")
    findings = audit_2_0(tmp_path)
    drift = [f for f in findings if f.code == "projection_drift"]
    assert len(drift) == 1
    assert "title" in drift[0].detail
    assert drift[0].level == "WARN"
    blockers = [f for f in findings if f.level == "BLOCKER"]
    assert len(blockers) == 0, f"unexpected BLOCKER findings: {blockers}"


def test_drift_status(tmp_path: Path) -> None:
    """A mismatched status produces WARN projection_drift."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_canonical(tmp_path, "test.md",
                     name="Test", type="feedback",
                     uid="test-uid", sensitivity="internal",
                     status="proposed")
    path = tmp_path / "test.md"
    text = path.read_text("utf-8")
    original_text = text
    # Replace the projected status line: a ``proposed`` memory renders
    # ``status: draft``.  Change it to ``status: stable`` to create drift.
    text = text.replace("status: draft", "status: stable")
    assert text != original_text, "replace did not change text"
    path.write_text(text, encoding="utf-8")
    findings = audit_2_0(tmp_path)
    drift = [f for f in findings if f.code == "projection_drift"]
    assert len(drift) == 1
    assert "status" in drift[0].detail
    assert drift[0].level == "WARN"


def test_canonical_with_stale_after_no_drift(tmp_path: Path) -> None:
    """A canonical memory with stale_after set produces no drift."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_canonical(tmp_path, "test.md",
                     name="Test", type="feedback",
                     uid="test-uid", sensitivity="internal",
                     status="active",
                     stale_after="2025-06-01")
    drift = [f for f in audit_2_0(tmp_path) if f.code == "projection_drift"]
    assert drift == []


def test_competing_claim_no_drift(tmp_path: Path) -> None:
    """Two memories sharing a competing-claim decision topic without a decision
    produce no drift when written with competing_claim=True."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    # Two memories with the same decision_topic, different bodies,
    # both without a decision (status active).  The build would write
    # them with competing_claim=True so that status projects to draft.
    _write_canonical(tmp_path, "proposal_a.md",
                     body="Option A details.\n",
                     name="Proposal A", type="feedback",
                     uid="mem-a", sensitivity="internal",
                     status="active",
                     decision_topic="which-framework",
                     competing_claim=True)
    _write_canonical(tmp_path, "proposal_b.md",
                     body="Option B details.\n",
                     name="Proposal B", type="feedback",
                     uid="mem-b", sensitivity="internal",
                     status="active",
                     decision_topic="which-framework",
                     competing_claim=True)
    drift = [f for f in audit_2_0(tmp_path) if f.code == "projection_drift"]
    assert drift == []


def test_competing_claim_false_drift(tmp_path: Path) -> None:
    """Two memories written without competing_claim=True produce drift
    when they share a competing-claim decision topic."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    # Same memories but written with competing_claim=False (the default),
    # so the file carries status: stable while the audit projects draft
    # for a competing topic -- two projection_drift WARNs on status.
    _write_canonical(tmp_path, "proposal_a.md",
                     body="Option A details.\n",
                     name="Proposal A", type="feedback",
                     uid="mem-a", sensitivity="internal",
                     status="active",
                     decision_topic="which-framework")
    _write_canonical(tmp_path, "proposal_b.md",
                     body="Option B details.\n",
                     name="Proposal B", type="feedback",
                     uid="mem-b", sensitivity="internal",
                     status="active",
                     decision_topic="which-framework")
    drift = [f for f in audit_2_0(tmp_path) if f.code == "projection_drift"]
    assert len(drift) == 2
    for d in drift:
        assert "status" in d.detail
        assert d.level == "WARN"


def test_projection_error(tmp_path: Path) -> None:
    """A memory with an invalid stale_after triggers projection_error."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_memory(tmp_path, "test.md",
                  name="Test", type="feedback",
                  uid="test-uid",
                  sensitivity="internal",
                  **{"x-memforge-sensitivity": "internal"},
                  stale_after="not-a-date")
    findings = audit_2_0(tmp_path)
    codes = [f.code for f in findings]
    assert "projection_error" in codes


# ---------------------------------------------------------------------------
# Dot folders ignored
# ---------------------------------------------------------------------------


def test_archive_folder_ignored(tmp_path: Path) -> None:
    """Files under .archive/ are not checked."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write(tmp_path, ".archive/old.md",
           "---\n"
           "name: Old\n"
           "type: feedback\n"
           "---\n"
           "body\n")
    assert audit_2_0(tmp_path) == []


# ---------------------------------------------------------------------------
# Symlink skipped
# ---------------------------------------------------------------------------


def test_symlink_skipped(tmp_path: Path) -> None:
    """A symlinked .md file is not checked."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write(tmp_path, "real.md", "# real\n")
    link = tmp_path / "link.md"
    try:
        os.symlink(tmp_path / "real.md", link)
    except (OSError, NotImplementedError):
        if os.name == "nt":
            pytest.skip("symlink creation failed on Windows")
        raise
    assert audit_2_0(tmp_path) == []


# ---------------------------------------------------------------------------
# Unreadable file
# ---------------------------------------------------------------------------


def _chmod_makes_unreadable(path: Path) -> bool:
    """Remove all permissions from *path*; return True when it is now unreadable.

    chmod 000 has no effect on Windows or for root on POSIX, so the caller
    skips the test when the file can still be opened.
    """
    try:
        os.chmod(path, 0o000)
    except OSError:
        return False
    try:
        with open(path, "rb"):
            pass
    except OSError:
        return True
    return False


def test_unreadable_file_reported(tmp_path: Path) -> None:
    """An unreadable live .md file is handled without raising."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    target = tmp_path / "unreadable.md"
    target.write_text("---\nname: Test\ntype: feedback\n---\nbody\n", encoding="utf-8")
    if not _chmod_makes_unreadable(target):
        os.chmod(target, 0o644)
        pytest.skip("file stays readable after chmod 000 (Windows or root)")
    try:
        # Should not raise, but may report findings.
        audit_2_0(tmp_path)  # noqa
    finally:
        os.chmod(target, 0o644)


# ---------------------------------------------------------------------------
# Sorted output
# ---------------------------------------------------------------------------


def test_sorted_output(tmp_path: Path) -> None:
    """Findings are sorted by (path, code)."""
    _write(tmp_path, "index.md",
           "---\n"
           "title: Test\n"
           "---\n"
           "# Test\n")
    _write(tmp_path, "z.md",
           "---\n"
           "- list\n"
           "---\n"  # frontmatter_not_mapping -> okf_frontmatter_not_mapping
           "body\n")
    _write(tmp_path, "a.md",
           "---\n"
           "- list\n"
           "---\n"  # frontmatter_not_mapping -> okf_frontmatter_not_mapping
           "body\n")
    findings = audit_2_0(tmp_path)
    keys = [(f.path, f.code) for f in findings]
    assert keys == sorted(keys)


# ---------------------------------------------------------------------------
# WARN vs BLOCKER
# ---------------------------------------------------------------------------


def test_warn_not_blocker(tmp_path: Path) -> None:
    """A WARN finding does not count as a failure-level finding."""
    findings = audit_2_0(tmp_path)
    blocker_codes = [f.code for f in findings if f.level == "BLOCKER"]
    warn_codes = [f.code for f in findings if f.level == "WARN"]
    # Both lists are returned for the caller to handle.
    # In a clean empty folder, expect okf_version_missing as BLOCKER.
    assert "okf_version_missing" in blocker_codes


# ---------------------------------------------------------------------------
# file_findings unit tests
# ---------------------------------------------------------------------------


def test_file_findings_non_memory() -> None:
    """file_findings returns [] for a non-memory mapping."""
    fm = {"title": "Not a memory"}
    assert file_findings(fm, "foo.md") == []


def test_file_findings_sensitivity_mismatch(tmp_path: Path) -> None:
    """label_mirror_mismatch on sensitivity difference."""
    fm = {"name": "T", "type": "feedback",
          "sensitivity": "internal",
          "x-memforge-sensitivity": "public"}
    findings = file_findings(fm, "test.md")
    mismatches = [f for f in findings if f.code == "label_mirror_mismatch"]
    assert len(mismatches) >= 1
    assert "differs" in mismatches[0].detail


def test_file_findings_sensitivity_absent_both(tmp_path: Path) -> None:
    """sensitivity absent in both forms."""
    fm = {"name": "T", "type": "feedback", "x-memforge-uid": "t-uid"}
    findings = file_findings(fm, "test.md")
    mismatches = [f for f in findings if f.code == "label_mirror_mismatch"]
    assert len(mismatches) >= 1
    assert "absent in both forms" in mismatches[0].detail


def test_file_findings_1_0_form_without_sensitivity_is_not_canonical() -> None:
    """A 1.0-form mapping without sensitivity yields a single WARN not_canonical."""
    fm = {"name": "T", "type": "feedback"}
    findings = file_findings(fm, "test.md")
    assert [(f.level, f.code) for f in findings] == [("WARN", "not_canonical")]


def test_file_findings_access_label_conflict(tmp_path: Path) -> None:
    """access_label_conflict from bare/prefixed access mismatch."""
    fm = {"name": "T", "type": "feedback",
          "access": "team-a",
          "x-memforge-access": "team-b",
          "sensitivity": "internal",
          "x-memforge-sensitivity": "internal"}
    findings = file_findings(fm, "test.md")
    conflicts = [f for f in findings if f.code == "access_label_conflict"]
    assert len(conflicts) == 1


def test_file_findings_invalid_bare_masked_by_valid_prefixed(tmp_path: Path) -> None:
    """invalid bare sensitivity masked by valid prefixed one still mismatches."""
    fm = {"name": "T", "type": "feedback",
          "sensitivity": "not-a-tier",
          "x-memforge-sensitivity": "internal"}
    findings = file_findings(fm, "test.md")
    mismatches = [f for f in findings if f.code == "label_mirror_mismatch"]
    assert len(mismatches) == 1
    assert mismatches[0].level == "BLOCKER"
    assert "differs" in mismatches[0].detail
    assert "not-a-tier" in mismatches[0].detail


def test_audit_2_0_invalid_bare_masked_by_valid_prefixed(tmp_path: Path) -> None:
    """audit_2_0 reports a bare label masked by a valid prefixed one."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "title: Index\n"
           "---\n"
           "# Index\n")
    _write(tmp_path, "mem.md",
           "---\n"
           "name: T\n"
           "type: feedback\n"
           "description: d\n"
           "sensitivity: not-a-tier\n"
           "x-memforge-sensitivity: internal\n"
           "---\n"
           "Body.\n")
    findings = audit_2_0(tmp_path)
    mismatches = [f for f in findings if f.code == "label_mirror_mismatch"]
    assert any(f.level == "BLOCKER" and f.path == "mem.md" for f in mismatches)


def test_file_findings_lifecycle_bare_conflict(tmp_path: Path) -> None:
    """lifecycle_bare_conflict WARN surfaced through file_findings.

    Build a mapping where bare ``status`` is a valid MemForge status
    (e.g. ``active``) that disagrees with ``x-memforge-status``; the
    reader emits a WARN ``lifecycle_bare_conflict`` finding.
    """
    fm = {"name": "T", "type": "feedback",
          "status": "active",
          "x-memforge-status": "proposed",
          "sensitivity": "internal",
          "x-memforge-sensitivity": "internal"}
    findings = file_findings(fm, "test.md")
    lifecycles = [f for f in findings if f.code == "lifecycle_bare_conflict"]
    assert len(lifecycles) == 1
    assert lifecycles[0].level == "WARN"
    assert "status" in lifecycles[0].detail


def test_file_findings_projection_drift_competing(tmp_path: Path) -> None:
    """projection_drift with competing_claim True vs False.

    A topic-wide ``draft`` projection is drift-free only when
    ``competing_claim=True`` is passed.  When False the same mapping
    produces a drift if the file holds a different status.
    """
    # A status ``active`` projects to ``stable`` (no competing claim),
    # but with competing_claim=True it projects to ``draft``.
    fm = {"name": "T", "type": "feedback",
          "status": "active",
          "x-memforge-status": "active",
          "sensitivity": "internal",
          "x-memforge-sensitivity": "internal"}
    # Without competing claim: status -> stable, file has active ->
    # drift if the bare key disagrees.  ``to_2_0`` writes ``status: stable``
    # in the bare key, so without drift we get no projection_drift.
    # With competing_claim=True: status -> draft, so if the bare key still
    # says ``stable`` the drift emerges.
    # Build the canonical form first so the bare key matches the projection.
    from memforge.bundle_migrate import to_2_0
    from memforge.bundle import render_canonical
    fm2 = to_2_0(fm, competing_claim=True)
    # Now feed the 2.0 frontmatter; it has status: draft in bare key.
    findings_competing = file_findings(fm2, "test.md", competing_claim=True)
    assert all(f.code != "projection_drift" for f in findings_competing), \
        f"unexpected drift: {findings_competing}"
    # Now with competing_claim=False, the projection says stable, so drift.
    findings_no_competing = file_findings(fm2, "test.md", competing_claim=False)
    drifts = [f for f in findings_no_competing if f.code == "projection_drift"]
    assert len(drifts) >= 1
    assert "status" in drifts[0].detail


def test_file_findings_same_as_audit_2_0(tmp_path: Path) -> None:
    """audit_2_0 returns the same per-file findings as file_findings
    for a single-memory bundle."""
    _write(tmp_path, "index.md",
           "---\n"
           'okf_version: "0.3"\n'
           "---\n"
           "# Index\n")
    _write_canonical(tmp_path, "test.md",
                     name="Same", type="feedback",
                     uid="test-uid", sensitivity="internal",
                     status="active")
    from memforge.frontmatter import parse
    text = (tmp_path / "test.md").read_text("utf-8")
    fm, _ = parse(text)
    assert fm is not None
    direct = file_findings(fm, "test.md")
    audit = audit_2_0(tmp_path)
    # Filter audit to per-file findings on test.md.
    audit_per_file = [f for f in audit if f.path == "test.md"]
    assert direct == audit_per_file, \
        f"file_findings={direct} does not match audit={audit_per_file}"


# ---------------------------------------------------------------------------
# End-to-end smoke test
# ---------------------------------------------------------------------------


@needs_git
def test_e2e_smoke(tmp_path: Path, monkeypatch) -> None:
    """Build a real store then check_okf, check_links and audit_2_0 report
    no BLOCKER and no failures."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    store = repo
    _write_mem_file(
        store, "feedback_one.md",
        body="First memory body.\n",
        name="One", description="First memory", type="feedback",
        uid="mem-2024-01-01-one", sensitivity="internal",
        status="active",
    )
    _write_mem_file(
        store, "sub/project_two.md",
        body="Second memory body.\n",
        name="Two", description="Second memory", type="project",
        uid="mem-2024-01-02-two", sensitivity="internal",
        status="active",
    )
    (store / "MEMORY.md").write_text(
        "# Memory Index\n\n"
        "- [One](feedback_one.md) - First memory\n"
        "- [Two](sub/project_two.md) - Second memory\n",
        encoding="utf-8",
    )
    archive = store / "archive"
    archive.mkdir()
    _write_mem_file(
        archive, "archived_x.md",
        body="Archived content.\n",
        name="Archived X", description="Archived", type="reference",
        uid="mem-2023-01-01-archived",
    )
    _write_mem_file(
        store, "link_to_archive.md",
        body="See [old](archive/archived_x.md) for reference.\n",
        name="Ref", description="ref", type="reference",
        uid="mem-2024-03-01-ref",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed store")
    from memforge.bundle_build import build
    from memforge.bundle_okf import check_okf
    from memforge.bundle_linkcheck import check_links

    with build(store) as bt:
        # Verify the build contains memories under sub/.
        sub_mds = [p for p in (bt.folder / "sub").iterdir() if p.suffix == ".md"]
        assert len(sub_mds) >= 1, "build has no memory under sub/"
        # check_okf reports no failures.
        okf_failures = check_okf(bt.folder)
        assert okf_failures == [], f"check_okf reported: {okf_failures}"
        # check_links reports no failures.
        link_failures = check_links(bt.folder)
        assert link_failures == [], f"check_links reported: {link_failures}"
        # audit_2_0 reports no BLOCKER findings.
        audit_findings = audit_2_0(bt.folder)
        blockers = [f for f in audit_findings if f.level == "BLOCKER"]
        assert blockers == [], f"audit reported BLOCKER findings: {blockers}"