"""Invariants 29, 30, and 31 over a built 2.0 bundle.

Spec references:
  - SPEC.md §"Invariants", items 29, 30, 31.
  - SPEC.md sect "Key families" -- projection rules.
  - OKF sect 11.1 -- bundle conformance.

Read-only checker: never writes, never follows symlinks, treats an
unreadable or undecodable live .md as a failure instead of raising.
"""

from __future__ import annotations

import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from memforge.bundle import (
    project_okf,
    read_memory,
)
from memforge.bundle_okf import check_okf, iter_live_files
from memforge.discovery import read_text_no_follow
from memforge.frontmatter import has_frontmatter, parse
from memforge.bundle_view import is_2_0_form


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AuditFinding:
    """One audit finding from the invariants check."""

    level: str  # "BLOCKER" | "WARN"
    code: str
    path: str  # folder-relative POSIX, "" when folder-wide
    detail: str


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _walk_live_md_paths(folder: Path) -> list[tuple[str, Path]]:
    """Yield ``(relpath, abspath)`` for every live .md file under *folder*."""
    results: list[tuple[str, Path]] = []
    for relpath in iter_live_files(folder):
        if not relpath.casefold().endswith(".md"):
            continue
        abspath = folder / relpath
        results.append((relpath, abspath))
    return results


def _read_text_safe(path: Path, relpath: str, folder: Path) -> str | None:
    """Read *path* as UTF-8, returning None on failure (unreadable)."""
    try:
        return read_text_no_follow(path, root=folder)
    except (OSError, UnicodeDecodeError):
        return None


def _is_memory_file(fm: dict) -> bool:
    """True when *fm* is a memory file according to ``read_memory``."""
    r = read_memory(fm)
    return bool(isinstance(r.values.get("name"), str) and isinstance(r.values.get("type"), str))


def _compute_competing_claims(
    folder: Path,
    live_md_paths: list[tuple[str, Path]],
) -> frozenset[str]:
    """Compute the set of competing-claim topics from live memories.

    Mirrors the call in bundle_build._compute_competing_claims exactly:
    non-archive memories only, parse, read_memory, call
    ``competing_claim_topics``.
    """
    from memforge.bundle import competing_claim_topics

    results: list[tuple[Any, str]] = []
    for relpath, abspath in live_md_paths:
        if relpath.startswith("archive/") or relpath.startswith(".archive/"):
            continue
        text = _read_text_safe(abspath, relpath, folder)
        if text is None:
            continue
        fm, body = parse(text)
        if not fm:
            continue
        r = read_memory(fm)
        results.append((r, body))
    return competing_claim_topics(results)


def _all_md_paths(folder: Path) -> list[str]:
    """Return every live .md path under *folder*, including root-level ones
    like MEMORY.md."""
    return [p for p in iter_live_files(folder) if p.casefold().endswith(".md")]


def _group_key(p: str) -> str:
    """NFC-normalized casefolded key for collision grouping."""
    return unicodedata.normalize("NFC", p).casefold()


def case_collision_groups(paths: Iterable[str]) -> list[list[str]]:
    """Group paths that collide under NFC-then-casefold.

    Returns a list of groups, each group containing more than one path.
    Each group is sorted; groups are sorted by the first path in each group.
    """
    groups: dict[str, list[str]] = {}
    for p in paths:
        key = _group_key(p)
        groups.setdefault(key, []).append(p)
    result: list[list[str]] = [sorted(v) for v in groups.values() if len(v) > 1]
    result.sort(key=lambda g: g[0])
    return result


# ---------------------------------------------------------------------------
# Public per-file rule
# ---------------------------------------------------------------------------


def file_findings(fm: dict, relpath: str, *, competing_claim: bool = False) -> list[AuditFinding]:
    """Return every per-file audit finding for one memory's frontmatter mapping.

    Parameters
    ----------
    fm:
        The parsed frontmatter mapping of one file.
    relpath:
        Folder-relative POSIX path of the file.
    competing_claim:
        Whether this memory belongs to a decision topic with a competing
        claim.  The audit cannot compute this from one file alone because it
        depends on the other members of the topic; ``audit_2_0`` computes it
        and passes it through.

    Returns
    -------
    list[AuditFinding]
        Every per-file finding for this file.  Returns ``[]`` for a mapping
        that is not a memory file.  A mapping with no ``x-memforge-`` key
        yields the single WARN ``not_canonical``.
    """
    if not _is_memory_file(fm):
        return []

    findings: list[AuditFinding] = []
    r = read_memory(fm)

    if not is_2_0_form(fm):
        # A file wholly in 1.0 form was written by a client that does not know 2.0.
        # The reader rules accept it (the higher label wins, so nothing is exposed)
        # and the next write or okf-project canonicalizes it. See SPEC section
        # "Bare mirror (v2.0.0+)".
        findings.append(AuditFinding(
            level="WARN",
            code="not_canonical",
            path=relpath,
            detail="not canonical; the next write or okf-project fixes it",
        ))
        return findings

    # -- Invariant 30: label mirroring and access_label_conflict -------------
    bare_sens = fm.get("sensitivity")
    pref_sens = fm.get("x-memforge-sensitivity")
    sens_present_bare = "sensitivity" in fm
    sens_present_pref = "x-memforge-sensitivity" in fm

    if not sens_present_bare and not sens_present_pref:
        findings.append(AuditFinding(
            level="BLOCKER",
            code="label_mirror_mismatch",
            path=relpath,
            detail="sensitivity absent in both forms",
        ))
    elif not sens_present_bare:
        findings.append(AuditFinding(
            level="BLOCKER",
            code="label_mirror_mismatch",
            path=relpath,
            detail="bare sensitivity absent, x-memforge-sensitivity present",
        ))
    elif not sens_present_pref:
        findings.append(AuditFinding(
            level="BLOCKER",
            code="label_mirror_mismatch",
            path=relpath,
            detail="x-memforge-sensitivity absent, bare sensitivity present",
        ))
    elif bare_sens != pref_sens:
        findings.append(AuditFinding(
            level="BLOCKER",
            code="label_mirror_mismatch",
            path=relpath,
            detail=f"sensitivity differs: bare={bare_sens!r}, x-memforge={pref_sens!r}",
        ))

    # access: both absent or both present and equal.
    bare_acc = fm.get("access")
    pref_acc = fm.get("x-memforge-access")
    acc_present_bare = "access" in fm
    acc_present_pref = "x-memforge-access" in fm

    if acc_present_bare and not acc_present_pref:
        findings.append(AuditFinding(
            level="BLOCKER",
            code="label_mirror_mismatch",
            path=relpath,
            detail="bare access present, x-memforge-access absent",
        ))
    elif acc_present_pref and not acc_present_bare:
        findings.append(AuditFinding(
            level="BLOCKER",
            code="label_mirror_mismatch",
            path=relpath,
            detail="x-memforge-access present, bare access absent",
        ))
    elif acc_present_bare and acc_present_pref and bare_acc != pref_acc:
        findings.append(AuditFinding(
            level="BLOCKER",
            code="label_mirror_mismatch",
            path=relpath,
            detail=f"access differs: bare={bare_acc!r}, x-memforge={pref_acc!r}",
        ))

    # access_label_conflict from read_memory.
    if r.unreadable:
        findings.append(AuditFinding(
            level="BLOCKER",
            code="access_label_conflict",
            path=relpath,
            detail="access label conflict",
        ))

    # -- Lifecycle conflicts from read_memory findings ----------------------
    # Skip access_label_conflict here -- it is already reported from
    # r.unreadable above, and emitting it from both places would
    # duplicate the finding.
    for finding in r.findings:
        if finding.code == "access_label_conflict":
            continue
        if finding.level in ("WARN", "BLOCKER"):
            findings.append(AuditFinding(
                level=finding.level,
                code=finding.code,
                path=relpath,
                detail=f"key {finding.key}: {finding.code}",
            ))

    # -- Invariant 31: projection drift ------------------------------------
    try:
        okf = project_okf(
            r,
            superseded_by_path=None,
            competing_claim=competing_claim,
        )
    except ValueError as e:
        findings.append(AuditFinding(
            level="BLOCKER",
            code="projection_error",
            path=relpath,
            detail=str(e),
        ))
        return findings

    projection_to_file_key: dict[str, str] = {
        "type": "type",
        "title": "title",
        "description": "description",
        "tags": "tags",
        "status": "status",
        "stale_after": "stale_after",
    }

    for okf_key, file_key in projection_to_file_key.items():
        computed = okf.get(okf_key)
        file_has = file_key in fm

        if not file_has:
            if computed is not None:
                findings.append(AuditFinding(
                    level="WARN",
                    code="projection_drift",
                    path=relpath,
                    detail=f"key {okf_key} is absent from file but projected as {computed!r}",
                ))
            continue

        file_value = fm.get(file_key)
        if computed is None:
            continue

        if file_value != computed:
            findings.append(AuditFinding(
                level="WARN",
                code="projection_drift",
                path=relpath,
                detail=f"key {okf_key}: file={file_value!r}, projected={computed!r}",
            ))

    return findings


# ---------------------------------------------------------------------------
# Main audit function
# ---------------------------------------------------------------------------


def audit_2_0(folder: Path) -> list[AuditFinding]:
    """Check invariants 29, 30, and 31 over a built 2.0 bundle.

    Parameters
    ----------
    folder:
        Path to the root of a built 2.0 bundle.

    Returns
    -------
    list[AuditFinding]
        All findings, sorted by (path, code).
    """
    findings: list[AuditFinding] = []

    live_md = _walk_live_md_paths(folder)

    # ==================================================================
    # Invariant 29: OKF §11.1 conformance
    # ==================================================================

    # (a) Include every failure from check_okf as a BLOCKER with prefix okf_.
    #     Report each unique (code, path, detail) only once so the same
    #     failure is never duplicated.
    okf_failures = check_okf(folder)
    seen_okf: set[tuple[str, str, str]] = set()
    for f in okf_failures:
        key = (f.code, f.path, f.detail)
        if key in seen_okf:
            continue
        seen_okf.add(key)
        findings.append(AuditFinding(
            level="BLOCKER",
            code=f"okf_{f.code}",
            path=f.path,
            detail=f.detail,
        ))

    # (b) Reserved names.
    for relpath, abspath in live_md:
        basename = os.path.basename(relpath)
        basename_cf = basename.casefold()
        if basename_cf not in ("index.md", "log.md"):
            continue
        text = _read_text_safe(abspath, relpath, folder)
        if text is None:
            continue
        fm, _ = parse(text)
        if not fm:
            continue
        if _is_memory_file(fm):
            findings.append(AuditFinding(
                level="BLOCKER",
                code="reserved_name",
                path=relpath,
                detail=f"memory file uses reserved name {basename!r}",
            ))

    # (c) Case collisions.
    all_md = _all_md_paths(folder)
    for group in case_collision_groups(all_md):
        findings.append(AuditFinding(
            level="BLOCKER",
            code="case_collision",
            path=group[0],
            detail=f"case collision: {', '.join(group)}",
        ))

    # (d) Root index.md missing or lacking okf_version.
    root_index_path = folder / "index.md"
    if not os.path.exists(root_index_path) or os.path.islink(root_index_path):
        findings.append(AuditFinding(
            level="BLOCKER",
            code="okf_version_missing",
            path="",
            detail="root index.md is missing",
        ))
    else:
        text = _read_text_safe(root_index_path, "index.md", folder)
        if text is None:
            findings.append(AuditFinding(
                level="BLOCKER",
                code="okf_version_missing",
                path="",
                detail="root index.md is unreadable",
            ))
        else:
            fm, _ = parse(text)
            if not fm:
                findings.append(AuditFinding(
                    level="BLOCKER",
                    code="okf_version_missing",
                    path="",
                    detail="root index.md frontmatter is missing or unparseable",
                ))
            else:
                okf_ver = fm.get("okf_version")
                if not isinstance(okf_ver, str) or not okf_ver:
                    findings.append(AuditFinding(
                        level="BLOCKER",
                        code="okf_version_missing",
                        path="",
                        detail="root index.md frontmatter lacks string okf_version",
                    ))

    # ==================================================================
    # Invariant 30 + 31: per-file rules via file_findings
    # ==================================================================

    # Compute competing claims across all (non-archive) live memories.
    competing_topics = _compute_competing_claims(folder, live_md)

    for relpath, abspath in live_md:
        text = _read_text_safe(abspath, relpath, folder)
        if text is None:
            continue
        fm, _ = parse(text)
        if not fm:
            continue

        # Competing claim for this memory (computed from all live memories).
        r = read_memory(fm)
        topic = r.values.get("decision_topic")
        competing = bool(isinstance(topic, str) and topic and topic in competing_topics)

        findings.extend(file_findings(fm, relpath, competing_claim=competing))

    # Sort by (path, code).
    findings.sort(key=lambda f: (f.path, f.code))
    return findings