"""1.0-form memory inside a 2.0 folder: audit, export, recall, index-gen.

The 2.0 audit rule change: a memory written wholly in 1.0 form (no key
starting ``x-memforge-``) inside a 2.0 folder is reported as a non-blocking
WARN (``not_canonical``) rather than a BLOCKER (the invariant-30 label
mirror checks). A file that already carries any ``x-memforge-`` key keeps
its current behaviour: a missing or differing mirror stays a BLOCKER
``label_mirror_mismatch``.
"""

from __future__ import annotations

import contextlib
import io
import shutil
from pathlib import Path

import pytest

from memforge import frontmatter
from memforge.bundle_audit import AuditFinding, file_findings
from memforge.bundle_migrate import folder_format
from memforge.cli import audit, index_gen, migrate
from memforge.export import export_okf
from memforge import recall

from tests._migrate_lab import (  # noqa: F401
    git_lab,
    memory_text,
    run_git,
    seed_store,
)
from tests._two_oh import (
    make_pair,
)
from tests.export_support import (
    build_store,
    mem,
    read_tree,
    tree_text,
)

_GIT_NEEDED = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

# ---------------------------------------------------------------------------
# 1. file_findings for a 1.0-form mapping
# ---------------------------------------------------------------------------


def _form_1_0_dict() -> dict:
    """A valid frontmatter dict in pure 1.0 form (no x-memforge- keys)."""
    return {
        "name": "Late",
        "uid": "mem-late-009",
        "description": "Late rule",
        "type": "feedback",
        "tier": "index",
        "status": "active",
        "sensitivity": "internal",
        "owner": "team",
        "created": "2026-01-02",
        "tags": ["t"],
    }


def test_file_findings_1_0_form_is_a_warn() -> None:
    """A 1.0-form mapping yields exactly one WARN not_canonical finding."""
    fm = _form_1_0_dict()
    findings = file_findings(fm, "late.md")
    assert len(findings) == 1
    f = findings[0]
    assert isinstance(f, AuditFinding)
    assert f.level == "WARN"
    assert f.code == "not_canonical"
    assert f.detail == "not canonical; the next write or okf-project fixes it"
    assert f.path == "late.md"
    assert f.code != "label_mirror_mismatch"
    assert f.code != "projection_drift"


def test_file_findings_1_0_form_without_a_label_is_a_warn() -> None:
    """Same 1.0-form mapping with no sensitivity key: still a single WARN."""
    fm = _form_1_0_dict()
    del fm["sensitivity"]
    findings = file_findings(fm, "nosens.md")
    assert len(findings) == 1
    f = findings[0]
    assert f.level == "WARN"
    assert f.code == "not_canonical"
    assert f.detail == "not canonical; the next write or okf-project fixes it"
    assert f.path == "nosens.md"


# ---------------------------------------------------------------------------
# 2. file_findings for a 2.0-form mapping with mirror issues
# ---------------------------------------------------------------------------


def _form_2_0_missing_prefixed_sens() -> dict:
    """A 2.0-form dict with x-memforge-* keys but no x-memforge-sensitivity."""
    return {
        "x-memforge-name": "Gap",
        "x-memforge-uid": "mem-gap-010",
        "x-memforge-status": "active",
        "sensitivity": "internal",
        "type": "feedback",
        "title": "Gap",
        "description": "Gap memory.",
    }


def _form_2_0_mismatched_sens() -> dict:
    """A 2.0-form dict with mismatched sensitivity values."""
    fm = _form_2_0_missing_prefixed_sens()
    fm["x-memforge-sensitivity"] = "internal"
    fm["sensitivity"] = "public"
    return fm


def test_file_findings_2_0_form_missing_mirror_is_a_blocker() -> None:
    """A 2.0-form mapping missing x-memforge-sensitivity: BLOCKER, not WARN."""
    fm = _form_2_0_missing_prefixed_sens()
    findings = file_findings(fm, "gap.md")
    # One BLOCKER finding, no not_canonical
    blocker = [f for f in findings if f.level == "BLOCKER"]
    assert len(blocker) == 1
    assert blocker[0].code == "label_mirror_mismatch"
    assert "x-memforge-sensitivity absent, bare sensitivity present" in blocker[0].detail
    assert blocker[0].path == "gap.md"
    warn = [f for f in findings if f.code == "not_canonical"]
    assert warn == []


def test_file_findings_2_0_form_mismatched_mirror_is_a_blocker() -> None:
    """A 2.0-form mapping where sensitivity values differ: BLOCKER."""
    fm = _form_2_0_mismatched_sens()
    findings = file_findings(fm, "gap.md")
    blocker = [f for f in findings if f.level == "BLOCKER"]
    assert len(blocker) == 1
    assert blocker[0].code == "label_mirror_mismatch"
    assert blocker[0].detail.startswith("sensitivity differs")
    assert blocker[0].path == "gap.md"
    warn = [f for f in findings if f.code == "not_canonical"]
    assert warn == []


# ---------------------------------------------------------------------------
# 3. audit_target integration: 1.0-form file goes to health, not violations
# ---------------------------------------------------------------------------


def _clean_two(tmp_path: Path) -> Path:
    """Return a clean 2.0 folder (same pattern as tests/test_audit_a2.py)."""
    pair = make_pair(tmp_path)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        index_gen.process(pair.one, "write")
    text = (pair.one / "MEMORY.md").read_text(encoding="utf-8")
    (pair.two / "MEMORY.md").write_text(text, encoding="utf-8", newline="\n")
    return pair.two


def _audit(folder: Path) -> dict:
    """Run audit_target and return its json blob. (Same as test_audit_a2.)"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _, blob = audit.audit_target(folder, stale_days=9999, fix=False, add_defaults=False, json_out=True)
    assert blob is not None
    return blob


def _put(folder: Path, rel: str, lines: list[str], body: str = "Body.\n") -> None:
    """Write a memory file with frontmatter lines and body. (Same as test_audit_a2.)"""
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + "\n".join(lines) + "\n---\n\n" + body, encoding="utf-8", newline="\n")


def _1_0_lines() -> list[str]:
    """Bare 1.0-form frontmatter lines (no x-memforge- keys)."""
    return [
        "name: Late",
        "uid: mem-late-009",
        "description: Late description",
        "type: feedback",
        "tier: index",
        "status: active",
        "sensitivity: internal",
        "owner: team",
        'created: "2026-01-02"',
        "tags: [t]",
    ]


def test_audit_target_1_0_form_file_is_health_not_violation(tmp_path: Path) -> None:
    """A 1.0-form file inside a 2.0 folder goes to health, not violations."""
    folder = _clean_two(tmp_path)
    _put(folder, "late.md", _1_0_lines())
    # Add a MEMORY.md pointer so the orphan rule is satisfied.
    mem_md = folder / "MEMORY.md"
    existing = mem_md.read_text(encoding="utf-8")
    mem_md.write_text(existing.rstrip("\n") + "\n- [Late](late.md): Late description\n", encoding="utf-8", newline="\n")

    blob = _audit(folder)
    health_lines = blob.get("health", [])
    violation_lines = blob.get("violations", [])

    # No violation for late.md
    assert not any("late.md" in v for v in violation_lines)
    # Health contains the not_canonical finding
    assert any("late.md: not_canonical: not canonical; the next write or okf-project fixes it" in h for h in health_lines)


# ---------------------------------------------------------------------------
# 4. audit main --strict: exit 0 for 1.0-form file, exit 1 for 2.0-form gap
# ---------------------------------------------------------------------------


def _canonical_lines_minus_sens(uid: str, name: str) -> list[str]:
    """2.0-form canonical lines but without x-memforge-sensitivity."""
    return [
        "type: project",
        f'title: "{name}"',
        f'description: "{name} memory."',
        'tags: ["t"]',
        "status: stable",
        "sensitivity: internal",
        f"x-memforge-name: {name}",
        f"x-memforge-uid: {uid}",
        "x-memforge-tier: index",
        "x-memforge-owner: team",
        'x-memforge-created: "2026-01-01"',
        "x-memforge-status: active",
    ]


@_GIT_NEEDED
def test_audit_main_strict_exits_0_for_a_1_0_form_file_and_1_for_a_2_0_form_mirror_gap(git_lab, capsys) -> None:
    """--strict exits 0 when only a 1.0-form file, and 1 after adding a 2.0 mirror gap."""
    store = seed_store(git_lab)
    assert migrate.main(["--memory-root", str(store)]) == 0
    capsys.readouterr()
    late_bytes = memory_text("Late", "mem-late-009", "Late rule", "Late body.").encode("utf-8")
    (store / "late.md").write_bytes(late_bytes)
    mem_md = store / "MEMORY.md"
    mem_md.write_bytes(mem_md.read_bytes() + b"\n- [Late](late.md): Late rule\n")
    run_git(git_lab, "add", "-A")
    run_git(git_lab, "commit", "-q", "-m", "late write")
    capsys.readouterr()
    assert audit.main(["--path", str(store), "--strict"]) == 0
    _put(store, "gap.md", _canonical_lines_minus_sens("mem-gap-010", "Gap"))
    mem_md.write_bytes(mem_md.read_bytes() + b"\n- [Gap](gap.md): Gap memory.\n")
    run_git(git_lab, "add", "-A")
    run_git(git_lab, "commit", "-q", "-m", "gap write")
    capsys.readouterr()
    assert audit.main(["--path", str(store), "--strict"]) == 1
    assert "gap.md: label_mirror_mismatch" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 5. Migration revert accepts a store with a 1.0-form file
# ---------------------------------------------------------------------------


@_GIT_NEEDED
def test_revert_accepts_a_store_with_a_1_0_form_file(git_lab, capsys) -> None:
    """After migrating, write a 1.0-form file; audit passes --strict; revert works."""
    repo = git_lab
    store = seed_store(repo)
    # Migrate to 2.0.
    assert migrate.main(["--memory-root", str(store)]) == 0
    capsys.readouterr()

    # Write a 1.0-form file as bytes.
    late_bytes = memory_text("Late", "mem-late-009", "Late rule", "Late body.").encode("utf-8")
    (store / "late.md").write_bytes(late_bytes)

    # Append pointer to MEMORY.md.
    mem_md = store / "MEMORY.md"
    mem_md.write_bytes(mem_md.read_bytes() + b"\n- [Late](late.md): Late rule\n")

    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "late write")

    # Audit with --strict: should pass (1.0-form file is only a WARN).
    assert audit.main(["--path", str(store), "--strict"]) == 0
    capsys.readouterr()

    # Dry-run revert: should print "revert: ready".
    assert migrate.main(["--memory-root", str(store), "--revert", "--dry-run"]) == 0
    assert "revert: ready" in capsys.readouterr().out

    # Real revert: should succeed and set format to 1.x.
    assert migrate.main(["--memory-root", str(store), "--revert"]) == 0
    capsys.readouterr()
    assert folder_format(store) == "1.x"

    # late.md bytes are unchanged.
    assert (store / "late.md").read_bytes() == late_bytes


# ---------------------------------------------------------------------------
# 6. Higher label wins for a 1.0-form file
# ---------------------------------------------------------------------------


def test_higher_label_wins_for_a_1_0_form_file(tmp_path: Path) -> None:
    """A 1.0-form file with restricted sensitivity is hidden at tier=public
    and at recall sensitivity_max=internal, and index-gen does not list it."""
    store = build_store(
        tmp_path / "store",
        {
            "pubone.md": mem("mem-2026-01-01-pubone", sens="public", name="Pubone"),
        },
        two_oh=True,
    )

    # Write a 1.0-form file with sensitivity: restricted.
    late_fm = {
        "name": "Latesecret",
        "uid": "mem-2026-01-02-latesecret",
        "description": "Latesecret restricted note",
        "type": "project",
        "tier": "index",
        "status": "active",
        "sensitivity": "restricted",
        "owner": "team",
        "created": "2026-01-02",
        "tags": ["t"],
    }
    late_text = frontmatter.render(late_fm, "SECRETBODY\n")
    (store / "late.md").write_bytes(late_text.encode("utf-8"))

    # Export at tier=public: late.md is excluded, pubone.md is present.
    out = tmp_path / "out"
    result = export_okf(store, out, tier="public")
    tree = read_tree(out)
    assert "late.md" not in tree
    assert "SECRETBODY" not in tree_text(out)
    # Positive signal: pubone is present.
    pubone_key = [k for k in tree if "pubone" in k]
    assert len(pubone_key) >= 1
    assert result.left_out == {"over_tier": 1}

    # Recall: restricted file not found when sensitivity_max=internal.
    payload = recall.build_index(store)
    hits_restricted = recall.recall("Latesecret restricted", [payload], sensitivity_max="internal")
    assert not any(h.uid == "mem-2026-01-02-latesecret" for h in hits_restricted)

    # Positive control: the entry exists in the payload.
    entries = payload.get("entries", {})
    uids = {v.get("uid") for v in entries.values() if isinstance(v, dict)}
    assert "mem-2026-01-02-latesecret" in uids

    # After index-gen process, no mention of Latesecret in MEMORY.md,
    # and Pubone IS mentioned.
    index_gen.process(store, "write")
    mem_md_text = (store / "MEMORY.md").read_text(encoding="utf-8")
    assert "Latesecret" not in mem_md_text
    assert "Pubone" in mem_md_text