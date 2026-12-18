"""memory-audit - health + integrity checks for MemForge memory folders.

Cross-platform Python rewrite of the prior bash implementation.

Default: audits the folders `memforge paths` prints that exist.
Integrity violations (orphans, bad frontmatter, cap violations) return
nonzero when --strict is set, so this script is CI-wireable.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

from memforge._terminal import terminal_safe, visible, without_surrogates
from memforge.discovery import (
    SymlinkWriteRefused,
    access_error,
    folder_form,
    is_generated_name,
    read_text_no_follow,
    walk_md_files,
    write_text_inside,
)
from memforge.frontmatter import has_frontmatter, parse
from memforge.paths import ARCHIVE_DIRNAMES
from memforge.bundle_migrate import FolderFormatError
from memforge.bundle import competing_claim_topics, read_memory
from memforge.bundle_audit import AuditFinding, audit_2_0, file_findings
from memforge.bundle_view import folder_uid_map, is_2_0_form, memory_view, uid_resolver
from memforge.cli._config import default_sensitivity_ceiling, tier_rank
from memforge.cli.index_gen import _ceiling_ok, index_line_fields
# S5: caps are single-sourced in memforge.constants so audit, validate, and
# index-gen cannot drift (closes the 150-vs-180 split).
from memforge.constants import MEMORY_MD_LINE_CAP, POINTER_LINE_BYTE_CAP


VALID_TYPES = {"user", "feedback", "project", "reference"}
VALID_SENSITIVITIES = {"public", "internal", "restricted", "privileged"}
SPEC_TIERS = {"index", "detail"}
#: Frontmatter fields the per-file audit reads as one text value.
_TEXT_FIELDS = ("name", "description", "type", "sensitivity", "tier", "status")


# ---------- helpers ----------


def _default_paths() -> list[Path]:
    """Default memory folders via the centralized, IDE/OS-neutral resolver.

    Existence-filtered for consistency with the sibling audit-deep / audit-log
    tools (ext-01): a non-Claude-Code user gets [] and the no-folders path
    rather than a per-folder '(directory does not exist, skipping)' banner.
    A folder that cannot be looked at is kept, so it is reported."""
    from memforge.paths import default_memory_paths

    return [p for p in default_memory_paths() if os.path.exists(p) or access_error(p)]


# A pointer reads in either form. The current form escapes `\`, `[`, `]`, `<` and
# the backtick in the title with a backslash and percent-encodes the path; the
# form written before that has neither. The current title alternatives do not
# overlap and neither takes an unescaped `[`, and an escaped `[` does not start a
# pointer, so a long run of backslashes or of opening brackets, escaped or not,
# cannot make the scan slow. A line the current pattern does
# not match is read with the older one, which takes a title and a path as the
# older form was read (a title may hold a `[` or end in a backslash). Every
# repeat is bounded, so a long run of brackets or parentheses cannot make that
# scan slow either.
_POINTER_RE = re.compile(r"(?<!\\)\[(?:[^\[\]\\]|\\.)+\]\(([^)]{1,4096}\.md)\)")
_LEGACY_POINTER_RE = re.compile(r"\[[^\]]{1,4096}\]\(([^)]{1,4096}\.md)\)")
_BULLET_POINTER_RE = re.compile(r"^- \[")
# A pointer emitted with NO hook text: `- [title](path.md)` and nothing after it.
# index_gen produces this shape when the title+path prefix exhausts the byte cap.
_BARE_POINTER_RE = re.compile(r"^- \[((?:[^\]\\]|\\.)+|[^\]]+)\]\(([^)]+\.md)\)\s*$")


def _pointer_paths(index_text: str) -> list[str]:
    """The link path of every pointer in MEMORY.md, as written, in either form."""
    found: list[str] = []
    for line in index_text.splitlines():
        matches = [m.group(1) for m in _POINTER_RE.finditer(line)]
        found.extend(matches or [m.group(1) for m in _LEGACY_POINTER_RE.finditer(line)])
    return found


def _pointer_targets(written: list[str], known: set[str]) -> list[str]:
    """The store path each written link path names, in order, read as a whole.

    The current generator percent-encodes a path, so a regenerated index reads
    decoded: when every decoded path is a file and no two are the same, that is
    the reading. A MEMORY.md written before that holds raw paths, and a raw path
    may hold a `%` of its own, so otherwise each path is read as written when
    that is a file and decoded when it is not.
    """
    decoded = [unquote(path) for path in written]
    if all(path in known for path in decoded) and len(set(decoded)) == len(decoded):
        return decoded
    return [path if path in known else unquote(path) for path in written]


def _disk_md_files(folder: Path, *, skip_generated: bool = False) -> list[str]:
    """Files comparable to MEMORY.md pointers.

    Returns top-level .md files (excluding MEMORY.md itself) plus rollup-
    subfolder README.md files. Per spec §"Rollup subfolders", a rollup
    README.md is a tier:index file that surfaces in the parent MEMORY.md;
    detail-tier files inside the same subfolder do NOT. The archive/ and
    .archive/ subfolders are excluded from recursion; with skip_generated,
    generated index.md and log.md files are left out too.

    Returns sorted POSIX-relative paths (subfolder READMEs as
    "<topic>/README.md"). Symlinked files and folders are not part of the
    store and are left out.
    """
    out: list[str] = []
    for p in sorted(folder.glob("*.md")):
        if p.name == "MEMORY.md" or os.path.islink(p) or (skip_generated and is_generated_name(p.name)):
            continue
        out.append(p.name)
    for sub in sorted(folder.iterdir()):
        if not os.path.isdir(sub) or os.path.islink(sub) or sub.name in ARCHIVE_DIRNAMES:
            continue
        readme = sub / "README.md"
        if os.path.isfile(readme) and not os.path.islink(readme):
            out.append(f"{sub.name}/README.md")
    return out


def _parentless_rollup_subfolders(
    folder: Path, reachable: Optional[set[str]] = None, *, skip_generated: bool = False
) -> list[tuple[str, int]]:
    """Subfolders holding UNREACHABLE .md files and no README.md rollup parent.

    `reachable` is the set of POSIX-relative paths already pointed at directly
    from MEMORY.md. Files in it are NOT counted: a detail file pointed at
    directly is reachable, merely non-canonical, and the caller already emits
    a health advisory steering it toward the rollup pattern. Counting it here
    too would raise an integrity violation for a memory that is not lost --
    a false positive the existing
    `test_no_orphan_pointer_for_subfolder_detail_file` correctly rejects.

    A subfolder is only reported when it has NO README.md and at least one
    file that nothing points at. Returns (subfolder_name, unreachable_count)
    pairs, sorted by name.

    WHY THIS EXISTS. `_disk_md_files()` above adds `<topic>/README.md` to the
    pointer-comparable set only `if os.path.isfile(readme)`. When the README is
    ABSENT the subfolder contributes nothing to that set, so the pointer/disk
    comparison has nothing to compare and raises nothing -- every file in it
    is silently unreachable from MEMORY.md while the audit reports clean.

    The spec is unambiguous that this is a violation: §"Folder layout" marks
    README.md "Required when subfolder exists", and §"Rollup subfolders"
    states detail files "are surfaced via the rollup README.md, which IS
    pointed to from MEMORY.md".

    Observed consequence before this check existed: a folder with 17
    subfolders holding 266 files had exactly ONE rollup parent; 266 memories
    were unreachable from the index and the audit passed. An audit that
    cannot see a whole class of loss is worse than one that reports nothing,
    because it converts an unknown into an assurance.

    Deliberately counts ANY .md file other than README.md rather than only
    files declaring `tier: detail`. A file that omits `tier` defaults to
    `index` per spec, and an index-tier file stranded in a parentless
    subfolder is *equally* unreachable -- gating on the tier value would let
    that case through untouched.
    """
    seen = reachable or set()
    out: list[tuple[str, int]] = []
    for sub in sorted(folder.iterdir()):
        if not os.path.isdir(sub):
            continue
        # Never descend a symlinked directory. index_gen guards this in five
        # places; audit.py had none, so this helper inherited the gap. A
        # symlink pointing outside the store (worst case `-> /`) would make
        # this walk enumerate an arbitrary tree, and glob("*.md") on it is a
        # cheap denial-of-service against the audit itself. It could also
        # report a "subfolder" that is not part of the store at all.
        # (threat-model finding, 2026-07-29.)
        if os.path.islink(sub):
            continue
        # Exclude archive/ (outside the rollup contract) AND any dot-directory
        # (tooling state: .git, .memforge, .memforge-rollup-history, ...).
        #
        # Scoped here rather than in `_disk_md_files()` on purpose. That
        # function's narrower `== "archive"` exclusion is pre-existing and
        # harmless there -- iterating a dot-dir that has no README simply adds
        # nothing to the pointer-comparable set. This check is what makes the
        # difference CONSEQUENTIAL: without the dot-dir filter it would raise
        # an integrity VIOLATION for `.git/` the moment any markdown appeared
        # inside it. Widening `_disk_md_files()` would change the
        # pointer-comparable set for every folder and needs its own
        # justification, so it is deliberately left alone.
        # (arch-review-critic finding, 2026-07-29: audit excluded only
        # `archive` while index_gen excluded `archive`, `.git`, `.memforge`.)
        if sub.name in ARCHIVE_DIRNAMES or sub.name.startswith("."):
            continue
        if os.path.isfile(sub / "README.md"):
            continue
        n = len([
            p for p in sub.glob("*.md")
            if p.name != "README.md"
            and f"{sub.name}/{p.name}" not in seen
            and not (skip_generated and is_generated_name(p.name))
        ])
        if n:
            out.append((sub.name, n))
    return out


_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
_MD_LINK_RE = re.compile(r"\]\(([^)#]+\.md)(?:#[^)]*)?\)")
# Spec invariant 28: pointers are read from PROSE ONLY. Fenced blocks, inline
# code spans, and HTML comments are stripped first, so a documentation example
# or a commented-out note cannot be mistaken for a membership claim.
_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.S)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_CODE_SPAN_RE = re.compile(r"`[^`\n]*`")


def _extract_rollup_pointer_targets(text: str) -> set[str]:
    """Every pointer target a rollup README.md cites, per spec invariant 28.

    The pointer set is CLOSED to exactly two forms, and this is a conformance
    requirement rather than an implementation choice: a wikilink `[[slug]]`
    (optionally `[[slug|label]]` / `[[slug#anchor]]`), and a markdown inline
    link whose target ends in `.md`. Any other textual mention of a filename,
    including a backticked bare filename in prose, is NOT a pointer and MUST
    NOT be counted. Closing the set is what makes the check deterministic and
    portable across adapters; an open set lets two conforming implementations
    disagree on the same folder, which an audit (binary) must never do.

    Within those two forms, extraction is deliberately UNANCHORED to any bullet
    or line prefix. A Members section written as
    "1. **Title** (`[label](file.md)`)." prose, rather than a leading `-`
    bullet, is a real and common convention, and an earlier bullet-anchored
    draft of this check produced a false all-unreachable reading against a
    wikilink-style rollup it could not parse at all. Anchoring to a bullet
    prefix is exactly that bug.

    An external URL ending in `.md` is not a folder-relative pointer and is
    excluded; resolving it against the folder would always read as dangling.
    """
    text = _FENCE_RE.sub(" ", text)
    text = _HTML_COMMENT_RE.sub(" ", text)
    text = _CODE_SPAN_RE.sub(" ", text)
    targets: set[str] = set()
    for m in _WIKILINK_RE.finditer(text):
        slug = m.group(1).strip()
        if slug:
            targets.add(f"{slug}.md")
    for m in _MD_LINK_RE.finditer(text):
        raw = m.group(1).strip()
        if raw.startswith(("http://", "https://")):
            # An external URL that happens to end in .md is not a
            # store-relative pointer; resolving it against the store would
            # always read as dangling. Excluded rather than false-flagged.
            continue
        if raw.startswith("./"):
            raw = raw[2:]
        if raw:
            targets.add(raw)
    return targets


def _rollup_readme_gaps(
    folder: Path, all_md_basenames: set[str], *, skip_generated: bool = False
) -> list[tuple[str, list[str], list[str], bool]]:
    """For every rollup subfolder that HAS a README.md, compare the README's
    pointer set against its sibling detail-file set, in BOTH directions.

    This closes the gap `_parentless_rollup_subfolders()` cannot see: that
    check only fires when a subfolder has NO README.md at all. A subfolder
    WITH a README.md that omits some siblings' pointers passes with zero
    violations, while those siblings are exactly as unreachable from MEMORY.md
    as a parentless subfolder's files are. Observed in practice: a rollup can
    omit most of its siblings, or carry pointers left behind by a file rename
    so that every pointer dangles, and the audit still reports clean.

    Returns (subfolder_name, unreachable_files, dangling_pointers,
    readme_unreadable) for every rollup with at least one gap in either
    direction, or whose README could not be read; a fully-covered rollup
    contributes nothing.

    FAIL-CLOSED on an unreadable README (threat-model BLOCKER, 2026-07-30). An
    earlier draft caught OSError and silently skipped the subfolder, which meant
    making a README unreadable (a permissions glitch, or a deliberate chmod 000)
    SUPPRESSED every finding for that folder. A check whose purpose is to find
    completeness gaps must never report clean because it could not look. An
    unreadable README is now itself a violation, and every sibling is reported
    unreachable because none can be proven reachable.

    - unreachable_files: sibling `.md` filenames (README.md excluded) that no
      pointer in the README resolves to, by basename. Compares SETS, never
      counts: a duplicate pointer alongside an omission yields a matching
      count while a memory is still lost. Reported in full and never
      truncated, because the point of this check is the specific slugs rather
      than a summary number.
    - dangling_pointers: README pointer basenames that resolve to NO `.md`
      file anywhere in the store. A pointer at a file in a DIFFERENT folder,
      or at store root, is a legitimate out-of-folder cross-reference and is
      deliberately NOT reported; only a target matching nothing anywhere is
      dangling, which is the pre-rename-filename case.

    Resolution is by basename; memory filenames are expected unique per store
    by convention, and uid is the true identity key. Excludes archive/,
    dot-directories, and symlinked directories, matching the hardening in
    `_parentless_rollup_subfolders()`: a symlinked directory must never be
    walked.
    """
    out: list[tuple[str, list[str], list[str]]] = []
    for sub in sorted(folder.iterdir()):
        if not os.path.isdir(sub) or os.path.islink(sub):
            continue
        if sub.name in ARCHIVE_DIRNAMES or sub.name.startswith("."):
            continue
        readme = sub / "README.md"
        if not os.path.isfile(readme):
            continue
        siblings = {
            p.name for p in sub.glob("*.md")
            if p.name != "README.md"
            and not (skip_generated and is_generated_name(p.name))
        }
        try:
            text = read_text_no_follow(readme, root=folder)
        except (OSError, UnicodeDecodeError):
            # Fail closed: cannot read the README, so cannot prove any sibling
            # is reachable. Report rather than skip.
            out.append((sub.name, sorted(siblings), [], True))
            continue

        pointer_targets = _extract_rollup_pointer_targets(text)
        # Resolution is by basename and NEVER opens the target, so a hostile or
        # corrupt pointer string cannot reach an OS call from here. A
        # threat-model pass flagged an embedded NUL as an unhandled-exception
        # risk; verified false, `Path(x).name` does not raise on a NUL, and such
        # a target simply matches no real file and is reported as dangling. No
        # guard is added rather than carrying dead defensive code.
        pointer_names = {Path(t).name for t in pointer_targets}

        unreachable = sorted(siblings - pointer_names)
        dangling = sorted(
            p for p in pointer_names
            if p not in siblings and p not in all_md_basenames
        )
        if unreachable or dangling:
            out.append((sub.name, unreachable, dangling, False))
    return out


def _all_md_files_recursive(folder: Path) -> set[str]:
    """All .md files under folder, POSIX-relative.

    Used to distinguish "pointer at truly-missing file" (integrity violation)
    from "pointer at subfolder detail file that exists but is non-canonical"
    (health advisory). Excludes MEMORY.md and the top-level archive/ and
    .archive/ subfolders (matching `_files_to_audit` semantics; a nested folder
    named "archive" deeper in the tree is NOT excluded).
    """
    out: set[str] = set()
    for p in walk_md_files(folder):
        if p.name == "MEMORY.md":
            continue
        rel = p.relative_to(folder)
        if rel.parts and rel.parts[0] in ARCHIVE_DIRNAMES:
            continue
        out.add(rel.as_posix())
    return out


def _files_to_audit(folder: Path, *, skip_generated: bool = False) -> list[str]:
    """All files whose frontmatter must be validated.

    Per spec §"Rollup subfolders": "Audit tools MUST recurse into rollup
    subfolders (excluding archive/) to validate frontmatter, but MUST NOT
    generate parent-MEMORY.md pointers for detail files." This function
    is the recursion target: top-level .md files (excluding MEMORY.md)
    plus every .md file inside any first-level subfolder (excluding
    archive/). The orphan-pointer check still runs against
    `_disk_md_files()`, which only includes pointer-comparable files.
    Both archive spellings (archive/, .archive/) are excluded; generated
    index.md and log.md are left out when skip_generated is set.

    Depth contract: this is intentionally ONE level deep (top-level + first-
    level subfolder), because the spec §"Rollup subfolders" rollup model is a
    single `<topic>/` directory of detail files. This is shallower than the
    rglob helpers (`_all_md_files_recursive`, the v0.4 concurrency
    `collect_state`), which are fully recursive for cross-file invariants (uid
    uniqueness, alias graphs) that must see the whole tree. A .md file two-plus
    levels deep is therefore walked by those helpers but NOT frontmatter-
    validated here; that is by design for the current rollup model (audit-03).
    Switch to rglob (excluding archive/) if a deeper nesting convention lands.

    Returns sorted POSIX-relative paths. Symlinked files and folders are not
    part of the store: auditing one would read (and, under --add-defaults,
    write) a file outside the folder.
    """
    out: list[str] = []
    for p in sorted(folder.glob("*.md")):
        if p.name == "MEMORY.md" or os.path.islink(p) or (skip_generated and is_generated_name(p.name)):
            continue
        out.append(p.name)
    for sub in sorted(folder.iterdir()):
        if not os.path.isdir(sub) or os.path.islink(sub) or sub.name in ARCHIVE_DIRNAMES:
            continue
        for p in sorted(sub.glob("*.md")):
            if os.path.islink(p) or (skip_generated and is_generated_name(p.name)):
                continue
            out.append(f"{sub.name}/{p.name}")
    # A folder the walk cannot list, at any depth, is audited as a file it
    # cannot read: the files in it are hidden from every check. So is a path
    # that cannot be looked at, as in a folder that can be listed but not
    # searched, where a subfolder cannot be told from a file.
    listed = set(out)
    for p in walk_md_files(folder):
        rel = p.relative_to(folder)
        if rel.parts[0] in ARCHIVE_DIRNAMES or rel.as_posix() in listed or (skip_generated and is_generated_name(p.name)):
            continue
        if os.path.isdir(p) or access_error(p):
            out.append(rel.as_posix())
    return out


#: Fields compared between the top level and a nested `metadata:` block.
#: Restricted to identity and lifecycle fields whose divergence changes how a
#: tool treats the memory. `description` and free-form fields are excluded: a
#: reworded description is normal editing, not a defect.
_DIVERGENCE_FIELDS: tuple[str, ...] = (
    "uid", "type", "tier", "status", "created", "sensitivity", "access",
)


def _metadata_divergence(fm: dict) -> list[str]:
    """Fields present BOTH at the top level and under `metadata:` with different
    values, as `field (top=X, metadata=Y)` strings.

    Some agent harnesses write their own canonical frontmatter shape, nesting the
    prior block under `metadata:` and synthesizing fresh top-level fields. The
    old values survive in the nested block, so nothing is lost, but every
    memforge tool reads ONLY the top level. The nested copy becomes invisible
    truth and the two can drift apart silently.

    That matters most for `uid`, which is the key `mem:uid` links resolve
    against: a regenerated top-level uid orphans every inbound reference while
    the original sits one level down, unread. `tier` divergence changes whether
    the memory appears in `MEMORY.md` at all, and `status` divergence can mean a
    memory reports itself active while the nested record says otherwise.
    """
    md = fm.get("metadata")
    if not isinstance(md, dict):
        return []
    out: list[str] = []
    for key in _DIVERGENCE_FIELDS:
        if key in fm and key in md and fm[key] != md[key]:
            out.append(f"{key} (top={fm[key]!r}, metadata={md[key]!r})")
    return out


def _has_topic_tag(fm: dict) -> bool:
    """True when frontmatter carries at least one `topic:` tag.

    Accepts the scalar form (`tags: topic:forge`) as well as the list form,
    because both parse as valid YAML and both appear in real corpora.
    """
    tags = fm.get("tags")
    if isinstance(tags, str):
        tags = [tags]
    if not isinstance(tags, list):
        return False
    return any(isinstance(t, str) and t.startswith("topic:") for t in tags)


def _file_has_why(body: str) -> bool:
    return "**Why:**" in body


def _file_has_apply(body: str) -> bool:
    return "**How to apply:**" in body


# v0.6.0 recall-field shape checks. The spec (§"Recall operation") makes
# `triggers`, `always`, and `do_not_inject` optional, but says a consumer MUST
# fall back to safe defaults AND a tool SHOULD emit an audit WARN when a field
# is present but malformed. These are WARN-only (health), never integrity
# BLOCKERs: a malformed recall field degrades recall, it does not corrupt the
# store.


def _recall_field_warnings(fname: str, fm: dict) -> list[str]:
    out: list[str] = []
    if "triggers" in fm:
        trig = fm.get("triggers")
        if not (isinstance(trig, list) and all(isinstance(t, str) for t in trig)):
            out.append(
                f"{fname}: triggers_malformed (present but not a list of strings; "
                "recall falls back to derived triggers)"
            )
    for field in ("always", "do_not_inject"):
        if field in fm and not isinstance(fm.get(field), bool):
            out.append(
                f"{fname}: {field}_malformed (present but not a boolean; "
                "recall treats it as the default false)"
            )
    return out


# v0.6.1 relative-date heuristic. The spec (§"project") says project memories
# MUST use absolute dates ("Thursday"/"next week" lose meaning as a memory
# ages). This is a high-precision WARN scoped to type:project only, per the
# design-panel guidance (deterministic, never fails audit, suggest an absolute
# date rather than rewrite). Kept tight to avoid false positives on legitimate
# rolling phrases ("current branch", "Q3 roadmap", "this quarter we close the
# round"). "this <period>" is intentionally NOT matched: it is overwhelmingly a
# legitimate rolling reference, not an aging absolute date (closes recall-02).
# Only "last"/"next" (unambiguously past/future relative offsets) are flagged.
# craft-04: covers number-WORDS, DIGITS ("2 weeks ago", "revisit in 3 days"),
# and last/next + (period | weekday). Bare weekday names ("we ship Thursday")
# are intentionally NOT matched: standalone weekday words are too common in
# legitimate prose to flag at high precision, so this heuristic is a deliberate
# high-precision subset and NOT a completeness guarantee (a clean run does not
# prove "no relative dates present").
_REL_DATE_RE = re.compile(
    r"\b(yesterday|tomorrow"
    r"|(last|next)\s+(week|month|quarter|year"
    r"|mon(day)?|tue(s|sday)?|wed(nesday)?|thu(r|rs|rsday)?|fri(day)?|"
    r"sat(urday)?|sun(day)?)"
    r"|(a|an|one|two|three|four|five|six|seven|eight|nine|ten|few|several|\d+)\s+"
    r"(day|days|week|weeks|month|months)\s+ago)\b",
    re.IGNORECASE,
)


def _relative_date_warning(fname: str, ftype: str, body: str) -> Optional[str]:
    if ftype != "project":
        return None
    m = _REL_DATE_RE.search(body)
    if not m:
        return None
    return (
        f"{fname} (project): relative date '{m.group(0)}' "
        "(project memories should use absolute dates; they lose meaning as the "
        "memory ages)"
    )


def _is_live_status(status: str) -> bool:
    """Live set per spec §'Status semantics': active|proposed|gated (and the
    absent default, which is active)."""
    return status in ("", "active", "proposed", "gated")


def _read_ledger(folder: Path) -> dict[str, str]:
    p = folder / ".last_used.json"
    if not os.path.isfile(p):
        return {}
    try:
        return json.loads(read_text_no_follow(p, root=folder))
    except (OSError, json.JSONDecodeError):
        return {}


def _parse_iso_z(ts: str) -> Optional[datetime]:
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


# ---------- core audit ----------


def _export_tier_gate(
    sens: str,
    export_tier: Optional[str],
    enforce: bool,
) -> Optional[str]:
    """Return a violation message if the declared sensitivity exceeds the
    export tier; None otherwise. Privileged-labeled files always block when
    export_tier is set below privileged, regardless of the enforce flag.
    """
    if export_tier is None:
        return None
    from memforge.cli._config import tier_rank
    sens_effective = sens if sens else "internal"
    sens_r = tier_rank(sens_effective)
    export_r = tier_rank(export_tier)
    if sens_r < 0:
        # Unrecognized sensitivity label: fail-closed. tier_rank returns -1 for
        # an unknown tier, which would otherwise be <= any real export tier and
        # silently clear the gate. An unknown label cannot be cleared for
        # export (closes audit-helper-01).
        return (
            f"unrecognized sensitivity '{sens_effective}' cannot be cleared "
            f"for export tier '{export_tier}'"
        )
    if sens_r <= export_r:
        return None
    is_privileged = sens_effective == "privileged"
    if not enforce and not is_privileged:
        return None
    # Annotate EVERY privileged block with the hard-floor note, not only when
    # enforcement is disabled. Privileged-always-blocks is the semantics firing
    # in both cases; omitting the note under the default (enforce=True) left a
    # partner unable to tell the file would block even with the gate disabled
    # (closes recall-04).
    suffix = " (privileged hard-floor)" if is_privileged else ""
    return (
        f"sensitivity '{sens_effective}' exceeds export tier "
        f"'{export_tier}'{suffix}"
    )


# Codes the per-file loop already reports, using the folder's uid map. The shared check
# resolves a projected superseded_by by file stem, which gives a false conflict when a
# uid differs from its stem, so its copy of these two is not used.
_LOOP_REPORTED_CODES = frozenset({"lifecycle_bare_conflict", "access_label_conflict"})


def _two_oh_finding_text(finding: AuditFinding) -> str:
    where = f"{finding.path}: " if finding.path else ""
    return f"{where}{finding.code}: {finding.detail}"


def audit_target(
    target: Path,
    *,
    stale_days: int,
    fix: bool,
    add_defaults: bool,
    json_out: bool,
    export_tier: Optional[str] = None,
    enforce_sensitivity_export_gate: bool = True,
    max_always_count: int = 8,
    max_always_description_chars: int = 600,
    config_problem: Optional[str] = None,
) -> tuple[int, Optional[dict]]:
    """Audit one folder. Returns (violation_count, optional json blob)."""
    print()
    print(f"====== {visible(target)} ======")

    if not os.path.isdir(target) and access_error(target) is None:
        print("  (directory does not exist, skipping)")
        return 0, None

    # A folder that cannot be listed would audit as an empty store and pass.
    try:
        os.scandir(target).close()
    except OSError as exc:
        unlisted = f"cannot list the memory folder: {exc}"
        print()
        print("  INTEGRITY VIOLATIONS (1):")
        print(f"    - {visible(unlisted)}")
        print()
        if not json_out:
            return 1, None
        return 1, {
            "target": str(target),
            "file_count": 0,
            "types": dict.fromkeys(("user", "feedback", "project", "reference", "other"), 0),
            "violations": [unlisted],
            "health": [],
            "stale": [],
            "orphan_files": [],
            "orphan_pointers": [],
        }

    memory_md = target / "MEMORY.md"
    violations: list[str] = []
    health: list[str] = []
    stale: list[str] = []
    orphan_files: list[str] = []
    orphan_ptrs: list[str] = []

    # A 2.0 folder generates index.md / log.md files that are not memories, and
    # spells its archive `.archive/`. A broken config is reported, not guessed:
    # the folder is audited as 1.x so the rest of the report still appears.
    two_oh = False
    try:
        two_oh = folder_form(target) == "2.0"
    except FolderFormatError as exc:
        violations.append(
            f".memforge/config.yaml: {exc}; the folder is audited as 1.x"
        )
    else:
        # A config the audit cannot use is not a reason to audit with weaker
        # settings and report clean: the settings it would have switched off
        # stay on, and the folder fails its integrity check.
        if config_problem is not None:
            violations.append(
                f".memforge/config.yaml: {config_problem}; the default settings were used"
            )

    # One pass over the folder so a projected superseded_by path resolves to the
    # replacement's uid, not to its file stem. A 1.x folder never needs it.
    uid_map = folder_uid_map(target) if two_oh else {}

    # The index ceiling and the counts of tier: index files it and access conflicts leave out
    # of MEMORY.md (invariant 7). A 1.x folder has no default ceiling.
    index_ceiling = default_sensitivity_ceiling(target, "index") if two_oh else None
    left_by_ceiling = 0
    left_by_conflict = 0
    # A top-level tier: detail file has no MEMORY.md pointer. A 2.0 index.md lists it unless the
    # ceiling leaves it out, and a 1.x folder has no index.md, so it is listed nowhere.
    detail_above_ceiling = 0
    left_out_files: set[str] = set()
    # In a 1.x folder only a file that carries an x-memforge- key is checked against the 2.0
    # invariants; every parsed file is kept so competing claims can be worked out.
    parsed_1x: list[tuple[str, dict, str]] = []

    type_counts = {"user": 0, "feedback": 0, "project": 0, "reference": 0, "other": 0}
    sens_counts = {"public": 0, "internal": 0, "restricted": 0, "privileged": 0, "missing": 0}
    missing_sens_files: list[str] = []
    # v0.6.1 always-set budget accumulation: (fname, description) for every live
    # memory carrying always: true. Checked against the configured budget after
    # the per-file loop.
    always_live: list[tuple[str, str]] = []
    file_count = 0

    # ---- MEMORY.md index checks ----
    index_text = ""
    if not os.path.isfile(memory_md) and access_error(memory_md) is None:
        violations.append("MEMORY.md missing")
    else:
        try:
            index_text = read_text_no_follow(memory_md, root=target)
        except (OSError, UnicodeDecodeError) as exc:
            # Fail closed: with no readable index, no file is proven reachable,
            # so every file is reported as an orphan below.
            violations.append(f"MEMORY.md: cannot read file: {exc}")
    if index_text:
        if has_frontmatter(index_text):
            violations.append("MEMORY.md has frontmatter (should be index only)")
        line_count = len(index_text.splitlines())
        if line_count > MEMORY_MD_LINE_CAP:
            health.append(
                f"[convention-drift] MEMORY.md is {line_count} lines "
                f"(>{MEMORY_MD_LINE_CAP} cap; SHOULD stay under it)"
            )
        long_pointer_lines = 0
        for line in index_text.splitlines():
            if _BULLET_POINTER_RE.match(line) and len(line.encode("utf-8")) > POINTER_LINE_BYTE_CAP:
                long_pointer_lines += 1
        if long_pointer_lines > 0:
            health.append(
                f"[convention-drift] MEMORY.md has {long_pointer_lines} pointer "
                f"lines >{POINTER_LINE_BYTE_CAP} bytes "
                f"(spec SHOULD stay under the {POINTER_LINE_BYTE_CAP}-byte cap; em-dashes cost 3 bytes each)"
            )
        # Bare-pointer tripwire. index_gen omits the hook entirely when the
        # `- [title](path): ` prefix leaves <= 3 bytes of the cap (see index_gen
        # `_bullet`). The line stays a correct, recall-lossless link, but it carries
        # no relevance text, so a reader loses its only in-index cue. That is
        # graceful degradation, not a build failure: hard-failing the generator over
        # one long title would trade a cosmetic loss for an availability loss. So it
        # is reported here with the byte accounting needed to fix it at the source.
        for line in index_text.splitlines():
            m = _BARE_POINTER_RE.match(line)
            if not m:
                continue
            title = m.group(1)
            prefix_bytes = len(f"{line.rstrip()}: ".encode("utf-8"))
            if prefix_bytes <= POINTER_LINE_BYTE_CAP - 3:
                # Room existed for a hook, so the omission means an empty
                # description: a different defect, already covered by the
                # frontmatter checks.
                continue
            health.append(
                f"[convention-drift] MEMORY.md pointer for '{title}' has no hook text: "
                f"the title+path prefix costs {prefix_bytes} bytes of the "
                f"{POINTER_LINE_BYTE_CAP}-byte cap, leaving no room. Shorten the title, "
                f"shorten the path, or move the memory behind a rollup README."
            )

    # ---- pointer / disk-file set comparison ----
    disk_set = set(_disk_md_files(target, skip_generated=two_oh))
    all_md_set = _all_md_files_recursive(target)
    pointers = _pointer_targets(_pointer_paths(index_text), disk_set | all_md_set)
    seen: dict[str, int] = {}
    for p in pointers:
        seen[p] = seen.get(p, 0) + 1
    for p, n in seen.items():
        if n > 1:
            violations.append(f"Duplicate pointer in MEMORY.md: {p}")
    pointer_set = set(pointers)
    all_md_basenames = {Path(p).name for p in all_md_set}

    # A subfolder with files but no README.md rollup parent contributes NOTHING
    # to disk_set, so the comparison below cannot see it. Raise it explicitly:
    # every file in such a subfolder is unreachable from MEMORY.md, which is
    # exactly the loss the orphan checks exist to catch (spec §"Folder layout":
    # README.md is "Required when subfolder exists").
    for sub_name, n_files in _parentless_rollup_subfolders(target, pointer_set, skip_generated=two_oh):
        violations.append(
            f"Rollup subfolder missing README.md: {sub_name}/ "
            f"({n_files} file(s) unreachable from MEMORY.md)"
        )

    # A rollup subfolder WITH a README.md is invisible to the parentless check
    # above and to the disk_set/pointer_set comparison below, which only ever
    # sees the README as a single unit and never its siblings. A README that
    # omits some siblings' pointers therefore passed with zero violations until
    # this check existed: the exact gap the parentless check does not cover.
    for sub_name, unreachable, dangling, unreadable in _rollup_readme_gaps(
        target, all_md_basenames, skip_generated=two_oh
    ):
        if unreadable:
            violations.append(
                f"Rollup README unreadable: {sub_name}/README.md could not be "
                f"read, so coverage cannot be verified (fail-closed); "
                f"{len(unreachable)} sibling file(s) treated as unreachable"
            )
        elif unreachable:
            violations.append(
                f"Rollup README incomplete: {sub_name}/README.md has no pointer "
                f"to {len(unreachable)} file(s): {', '.join(unreachable)}"
            )
        if dangling:
            violations.append(
                f"Rollup README dangling pointer: {sub_name}/README.md points "
                f"at {len(dangling)} file(s) that exist nowhere in the store: "
                f"{', '.join(dangling)}"
            )

    for f in sorted(disk_set - pointer_set):
        orphan_files.append(f)
        violations.append(f"Orphan file (no pointer): {f}")
    for p in sorted(pointer_set - disk_set):
        if p in all_md_set:
            # File exists inside a subfolder but is not a canonical rollup
            # README. Per spec §"Rollup subfolders" the canonical pattern is
            # to point MEMORY.md at `<topic>/README.md` (the rollup) and let
            # the rollup link the detail files. Non-canonical but the file
            # IS on disk, so this is a health advisory, not "no file".
            health.append(
                f"Pointer at subfolder detail file (consider rollup README): {p}"
            )
        else:
            orphan_ptrs.append(p)
            violations.append(f"Orphan pointer (no file): {p}")

    # ---- per-file frontmatter audit ----
    # Per spec §"Rollup subfolders", audit MUST recurse into rollup
    # subfolders (excluding archive/) for frontmatter validation. The
    # pointer comparison above stays scoped to disk_set (top-level + rollup
    # READMEs); only the per-file audit recurses to detail-tier files.
    now = datetime.now(timezone.utc)
    stale_cutoff = now.timestamp() - (stale_days * 86400)
    ledger = _read_ledger(target)

    for fname in _files_to_audit(target, skip_generated=two_oh):
        fpath = target / fname
        try:
            text = read_text_no_follow(fpath, root=target)
        except (OSError, UnicodeDecodeError):
            violations.append(f"{fname}: cannot read file")
            continue

        file_count += 1

        if not has_frontmatter(text):
            violations.append(f"{fname}: no frontmatter block")
            continue
        fm, body = parse(text)

        # parse() returns ({}, text) on YAML parse failure even when the
        # fence pattern is intact. Distinguish that from a present-but-
        # short frontmatter so the operator gets a single actionable
        # message instead of a missing-name/description/type trio.
        if not fm:
            violations.append(
                f"{fname}: frontmatter YAML failed to parse "
                "(check for unquoted special chars, unbalanced quotes, etc.)"
            )
            continue

        # Resolve 2.0 form to the 1.0 names the checks below read. A 1.0-form
        # file comes back as the same object, so 1.x output is unchanged.
        raw_fm = fm
        view = memory_view(
            fm, path_to_uid=uid_resolver(uid_map, fname) if two_oh else None
        )

        # A tier: index file is one MEMORY.md would list: not tier: detail, and a pointer-comparable path.
        in_index = fname in disk_set and view.fm.get("tier") != "detail"

        if not two_oh:
            parsed_1x.append((fname, raw_fm, body))

        if view.unreadable:
            if two_oh and in_index:
                left_by_conflict += 1
                left_out_files.add(fname)
            # Two access labels that disagree cannot be resolved without making
            # up a policy; every other check on this file would stack on top of
            # a blocker that needs a human decision.
            violations.append(
                f"{fname}: access_label_conflict: 'access' and 'x-memforge-access' "
                "disagree, so the memory is unreadable to recall, index generation "
                "and export"
            )
            continue
        fm = view.fm
        # A top-level tier: detail file has no MEMORY.md pointer (spec "Tier semantics"), so it is not an orphan.
        if fname in disk_set and "/" not in fname and fm.get("tier") == "detail":
            left_out_files.add(fname)
            # A 1.x folder has no ceiling, but the 2.0 form it migrates to applies the default.
            if not _ceiling_ok(fm.get("sensitivity"), index_ceiling if two_oh else "internal"):
                detail_above_ceiling += 1
        if two_oh and in_index and not _ceiling_ok(fm.get("sensitivity"), index_ceiling):
            left_by_ceiling += 1
            left_out_files.add(fname)
        if view.result is not None:
            for finding in view.result.findings:
                if finding.level == "WARN":
                    health.append(
                        f"{fname}: {finding.code} on '{finding.key}': a bare key "
                        "differs from its x-memforge- form; the prefixed value is used"
                    )

        # A list or mapping where one text value belongs cannot be looked up
        # in the enums below, and no check on this file means anything until
        # the field is fixed. Report it and move on to the next file.
        not_text = [
            f for f in _TEXT_FIELDS
            if fm.get(f) is not None and not isinstance(fm[f], str)
        ]
        if not_text:
            violations.extend(f"{fname}: field '{f}' must be text" for f in not_text)
            continue

        try:
            index_line_fields(fm, Path(fname).stem, fname)
        except ValueError as exc:
            violations.append(f"{fname}: {exc}; it is left out of MEMORY.md")

        name = fm.get("name", "")
        desc = fm.get("description", "")
        ftype = fm.get("type", "")
        sens = fm.get("sensitivity", "")

        if not name:
            violations.append(f"{fname}: missing 'name' in frontmatter")
        if not desc:
            violations.append(f"{fname}: missing 'description' in frontmatter")
        if not ftype:
            violations.append(f"{fname}: missing 'type' in frontmatter")

        if ftype in VALID_TYPES:
            type_counts[ftype] += 1
        elif ftype:
            violations.append(f"{fname}: invalid type '{ftype}'")
            type_counts["other"] += 1

        if sens == "":
            sens_counts["missing"] += 1
            missing_sens_files.append(fname)
        elif sens in VALID_SENSITIVITIES:
            sens_counts[sens] += 1
        else:
            violations.append(
                f"{fname}: invalid sensitivity '{sens}' "
                "(must be public|internal|restricted|privileged)"
            )

        gate_msg = _export_tier_gate(sens, export_tier, enforce_sensitivity_export_gate)
        if gate_msg:
            violations.append(f"{fname}: {gate_msg}")

        tier = fm.get("tier", "")
        if tier and tier not in SPEC_TIERS:
            health.append(
                f"{fname}: tier '{tier}' is not a spec tier (index|detail)"
            )

        if not body.strip():
            violations.append(f"{fname}: empty body")

        if ftype in ("feedback", "project"):
            if not _file_has_why(body):
                health.append(f"{fname} ({ftype}): missing **Why:** line")
            if not _file_has_apply(body):
                health.append(f"{fname} ({ftype}): missing **How to apply:** line")

        # Missing topic tag. `tags` is load-bearing in two places: recall folds it
        # into the trigger set alongside name + description, and index-gen derives
        # the MEMORY.md topic section from it. A file with no topic: tag is both
        # harder for recall to surface and lands in a flat "(no topic)" dump.
        #
        # This is reported rather than repaired because it cannot be repaired
        # reliably: `memory-frontmatter-backfill` infers a topic only from a named
        # subfolder or a filename matching its inline KNOWN_TOPICS set, so a
        # top-level file with an unrecognized name gets nothing and no tool
        # notices. That is how 59 untagged files accumulated in a real corpus
        # before an audit surfaced the class. Choosing the topic is a semantic
        # call; guessing one is worse than reporting none, because a wrong topic
        # files the memory where the operator will not look.
        if not _has_topic_tag(fm):
            health.append(
                f"{fname}: no topic: tag "
                f"(weakens recall triggers; lands in the MEMORY.md '(no topic)' section)"
            )

        # Top-level vs nested `metadata:` divergence. Reported once per file with
        # every diverging field named, rather than once per field, so a corpus
        # carrying the nested shape does not drown the rest of the output.
        #
        # HEALTH, not an integrity violation, deliberately: the file is still
        # well-formed and still parses, and a corpus that adopted an agent
        # harness's shape can carry many of these through no fault of its own.
        # Failing --strict on that would make the flag something operators
        # disable, which protects nothing.
        diverged = _metadata_divergence(fm)
        if diverged:
            health.append(
                f"{fname}: top-level frontmatter disagrees with nested metadata: "
                + "; ".join(diverged)
                + ". Tools read the TOP LEVEL; the nested copy is invisible to them."
            )

        # v0.6.0 recall-field shape + v0.6.1 relative-date heuristic (WARN-only).
        for w in _recall_field_warnings(fname, fm):
            health.append(f"[v0.6 WARN] {w}")
        rel = _relative_date_warning(fname, ftype, body)
        if rel:
            health.append(f"[v0.6 WARN] {rel}")

        # v0.6.1 always-set budget: accumulate live always:true memories.
        # Per spec §"Recall operation" post-condition 1, the always-set is
        # always:true AND do_not_inject:false (a do_not_inject memory is never
        # recall-injected, so it costs nothing per query). Exclude it.
        if (
            fm.get("always") is True
            and fm.get("do_not_inject") is not True
            and _is_live_status(fm.get("status", ""))
        ):
            always_live.append((fname, str(desc)))

        # Staleness: prefer the .last_used.json ledger when present, fall back
        # to mtime. The ledger is written by the read-tracker hook in the
        # Claude Code adapter.
        last_used_str = ledger.get(fname)
        if last_used_str:
            last_used = _parse_iso_z(last_used_str)
            if last_used and last_used.timestamp() < stale_cutoff:
                stale.append(f"{fname} (last_used {last_used_str})")
        else:
            try:
                mtime = fpath.stat().st_mtime
            except OSError:
                mtime = 0
            if mtime and mtime < stale_cutoff:
                # Display in UTC to match the UTC framing of stale_cutoff and the
                # ledger-branch 'Z' timestamps (craft-03). Local-time
                # fromtimestamp could show a date off by a day near midnight and
                # disagreed with the ledger branch.
                mtime_iso = datetime.fromtimestamp(mtime, timezone.utc).date().isoformat()
                if ledger:
                    stale.append(f"{fname} (mtime {mtime_iso}; never read)")
                else:
                    stale.append(f"{fname} (mtime {mtime_iso})")

    # MEMORY.md legitimately leaves these out (SPEC invariant 7), so they are not orphans.
    if left_out_files:
        left_out_texts = {f"Orphan file (no pointer): {f}" for f in left_out_files}
        violations[:] = [v for v in violations if v not in left_out_texts]
        orphan_files[:] = [f for f in orphan_files if f not in left_out_files]

    # ---- 2.0 invariants 29 to 31 and ceiling accounting ----
    two_oh_findings: list[AuditFinding] = []
    try:
        if two_oh:
            two_oh_findings = audit_2_0(target)
        else:
            prefixed = [(n, f) for n, f, _ in parsed_1x if is_2_0_form(f)]
            if prefixed:
                claim_topics = competing_claim_topics(
                    (read_memory(dict(f)), b) for _, f, b in parsed_1x
                )
                for n, f in prefixed:
                    topic = read_memory(dict(f)).values.get("decision_topic")
                    competing = isinstance(topic, str) and topic in claim_topics
                    two_oh_findings.extend(file_findings(f, n, competing_claim=competing))
    except Exception as exc:  # noqa: BLE001
        # A violation, not a note: a silent skip would pass a folder whose labels are wrong.
        violations.append(
            f"2.0 invariants did not run ({type(exc).__name__}: {exc}); "
            "they are unverified for this folder"
        )
    for finding in two_oh_findings:
        if finding.code in _LOOP_REPORTED_CODES:
            continue
        (violations if finding.level == "BLOCKER" else health).append(
            _two_oh_finding_text(finding)
        )
    if two_oh:
        if left_by_ceiling or left_by_conflict:
            health.append(
                f"MEMORY.md leaves out {left_by_ceiling + left_by_conflict} tier: index file(s): "
                f"{left_by_ceiling} above the index ceiling '{index_ceiling}', "
                f"{left_by_conflict} with an access_label_conflict"
            )
        if detail_above_ceiling:
            health.append(
                f"index.md leaves out {detail_above_ceiling} top-level tier: detail file(s) "
                f"above the index ceiling '{index_ceiling}'"
            )
        for section, code in (("index", "index_ceiling_raised"), ("recall", "recall_ceiling_raised")):
            ceiling = index_ceiling if section == "index" else default_sensitivity_ceiling(target, "recall")
            if ceiling is not None and tier_rank(ceiling) > tier_rank("internal"):
                health.append(
                    f"{code}: {section}.sensitivity_max is '{ceiling}', above the default 'internal'"
                )
    elif detail_above_ceiling:
        health.append(
            f"{detail_above_ceiling} top-level tier: detail file(s) above the default index ceiling "
            "'internal' are listed in no index: a 1.x folder has no index.md"
        )

    # ---- v0.6.1 always-set budget (advisory WARN, never BLOCKER) ----
    # The always-set is injected on every recall query, so it is the recurring
    # token cost. Spec §"Recall operation" asks operators to keep it small and
    # bounded. This is a WARN by design: existing repos may already exceed the
    # budget and MUST NOT fail audit on upgrade (design-panel decision; same
    # rationale as v0.3->v0.4 degraded mode).
    always_count = len(always_live)
    always_chars = sum(len(d) for _, d in always_live)
    if always_count > max_always_count:
        health.append(
            f"[v0.6 WARN] always-set has {always_count} live memories "
            f"(budget {max_always_count}); every always:true memory is injected "
            "on every recall query. Consider do_not_inject or demoting some."
        )
    if always_chars > max_always_description_chars:
        health.append(
            f"[v0.6 WARN] always-set descriptions total {always_chars} chars "
            f"(budget {max_always_description_chars}); this is the per-query "
            "recall floor. Tighten descriptions or shrink the always-set."
        )

    # ---- v0.4 multi-agent concurrency invariants ----
    # Tier 1 (HEAD-pure) is always run; Tier 2 (commit-log walk) is best-effort.
    try:
        from memforge.cli._concurrency_audit import run_concurrency_audit
        blockers_v04, majors_v04, warns_v04 = run_concurrency_audit(target)
        for _, msg in blockers_v04:
            violations.append(f"[v0.4] {without_surrogates(msg)}")
        for _, msg in majors_v04:
            health.append(f"[v0.4 MAJOR] {without_surrogates(msg)}")
        for _, msg in warns_v04:
            health.append(f"[v0.4 WARN] {without_surrogates(msg)}")
    # Never let the v0.4 audit kill the existing audit.
    except Exception as e:  # noqa: BLE001
        # A violation, not a health note: this pass holds the competing-claim
        # blockers, and one malformed file must not switch them off quietly.
        violations.append(
            f"[v0.4] concurrency audit did not run ({type(e).__name__}: {e}); "
            "its checks are unverified for this folder"
        )

    # ---- report ----
    print()
    print(
        f"  Files: {file_count}  | "
        f"user: {type_counts['user']}  feedback: {type_counts['feedback']}  "
        f"project: {type_counts['project']}  reference: {type_counts['reference']}  "
        f"other: {type_counts['other']}"
    )
    print(
        f"  Sensitivity: public: {sens_counts['public']}  internal: {sens_counts['internal']}  "
        f"restricted: {sens_counts['restricted']}  privileged: {sens_counts['privileged']}  "
        f"(missing: {sens_counts['missing']})"
    )
    print()

    if violations:
        print(f"  INTEGRITY VIOLATIONS ({len(violations)}):")
        for v in violations:
            print(f"    - {visible(v)}")
        print()

    if health:
        print(f"  HEALTH ({len(health)}):")
        for h in health:
            print(f"    - {visible(h)}")
        print()

    if stale:
        print(f"  STALE >{stale_days}d ({len(stale)}):")
        for s in stale:
            print(f"    - {visible(s)}")
        print()

    # ---- --add-defaults: insert sensitivity: internal where missing ----
    if add_defaults and two_oh:
        # A bare `sensitivity` written into a canonical 2.0 file would break its
        # form (rule 6 moves it under the prefix on the next write); until the
        # writers are 2.0-aware, refuse rather than corrupt the file.
        print(
            f"memory-audit: --add-defaults does not write 2.0 folders yet; "
            f"nothing was changed in {visible(target)}",
            file=sys.stderr,
        )
    elif add_defaults and missing_sens_files:
        print(f"  --add-defaults: {len(missing_sens_files)} file(s) missing sensitivity field")
        for f in missing_sens_files:
            print(f"    - {visible(f)}")
        try:
            ans = input("    Add 'sensitivity: internal' to all of the above? [y/N] ").strip().lower()
        except EOFError:
            ans = ""
        if ans in ("y", "yes"):
            for f in missing_sens_files:
                fpath = target / f
                try:
                    text = read_text_no_follow(fpath, root=target)
                except (OSError, UnicodeDecodeError) as exc:
                    print(f"      SKIPPED {visible(f)}: cannot read file: {visible(exc)}")
                    continue
                # Insert before the closing fence of the frontmatter block.
                lines = text.split("\n")
                new_lines: list[str] = []
                in_fm = False
                inserted = False
                for i, line in enumerate(lines):
                    if i == 0 and line.strip() == "---":
                        in_fm = True
                        new_lines.append(line)
                        continue
                    if in_fm and not inserted and line.strip() == "---":
                        new_lines.append("sensitivity: internal")
                        new_lines.append(line)
                        in_fm = False
                        inserted = True
                        continue
                    new_lines.append(line)
                # Only rewrite + report success when the closing fence was
                # actually found and the field inserted. If the insertion loop
                # never matched its closing `---` (the two fence-detection paths
                # are not guaranteed identical), report the anomaly instead of
                # claiming a write that did not change the file (closes
                # recall-03). This also avoids needless mtime churn on no-ops.
                if inserted:
                    try:
                        write_text_inside(target, fpath, "\n".join(new_lines))
                    except SymlinkWriteRefused as exc:
                        print(f"      SKIPPED {visible(f)}: {visible(exc)}")
                        continue
                    print(f"      wrote sensitivity: internal to {visible(f)}")
                else:
                    print(
                        f"      SKIPPED {visible(f)}: could not locate the frontmatter "
                        "closing fence; sensitivity field NOT added"
                    )
        else:
            print("    kept as-is (absence treated as internal at runtime).")
        print()

    # ---- --fix: remove orphan pointers with y/N prompt ----
    if fix and orphan_ptrs and os.path.isfile(memory_md):
        print("  --fix: orphan pointer removal")
        try:
            index_text = read_text_no_follow(memory_md, root=target)
        except (OSError, UnicodeDecodeError) as exc:
            print(f"  --fix: cannot read {memory_md}, nothing removed: {exc}")
            print()
        else:
            for p in orphan_ptrs:
                try:
                    ans = input(f"    Remove pointer '{p}' from {memory_md}? [y/N] ").strip().lower()
                except EOFError:
                    ans = ""
                if ans in ("y", "yes"):
                    pat = re.compile(r"^.*\(" + re.escape(p) + r"\).*$\n?", re.MULTILINE)
                    index_text, n = pat.subn("", index_text, count=1)
                    print(f"      removed ({n} line)." if n else "      not found (skipped).")
                else:
                    print("      kept.")
            try:
                write_text_inside(target, memory_md, index_text)
            except SymlinkWriteRefused as exc:
                print(f"      NOT WRITTEN: {exc}")
            print()

    blob: Optional[dict] = None
    if json_out:
        blob = {
            "target": str(target),
            "file_count": file_count,
            "types": type_counts,
            "violations": violations,
            "health": health,
            "stale": stale,
            "orphan_files": orphan_files,
            "orphan_pointers": orphan_ptrs,
        }

    return len(violations), blob


# ---------- CLI ----------


@terminal_safe
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="memory-audit",
        description=(
            "Health + integrity checks for MemForge memory folders. "
            "Defaults: the folders `memforge paths` prints that exist "
            "($MEMFORGE_MEMORY_PATH when set; else the Claude Code per-cwd memory "
            "and ~/.claude/global-memory/ when either exists; else "
            "~/.memforge/memory/ and ~/.memforge/global-memory/)."
        ),
    )
    p.add_argument("--path", action="append", type=Path, default=[],
                   help="Audit only this dir (repeatable; overrides defaults).")
    p.add_argument("--strict", action="store_true",
                   help="Exit 1 on any integrity violation.")
    p.add_argument("--json", dest="json_out", action="store_true",
                   help="Emit machine-readable JSON.")
    p.add_argument("--fix", action="store_true",
                   help="Prompt to remove orphan pointers from MEMORY.md.")
    p.add_argument("--add-defaults", action="store_true",
                   help="Prompt to add 'sensitivity: internal' to files missing the field.")
    p.add_argument("--stale-days", type=int, default=90,
                   help="Flag files older than N days (default: 90).")
    p.add_argument(
        "--export-tier",
        choices=["public", "internal", "restricted", "privileged"],
        default=None,
        help=(
            "v0.4 sensitivity export-tier gate: fail BLOCKER on any file whose "
            "declared sensitivity exceeds <tier>. Defaults to "
            "audit.default_export_tier from the audited folder's "
            ".memforge/config.yaml when set, "
            "otherwise the gate is no-op. Privileged files always block when "
            "the gate runs, regardless of config disable."
        ),
    )
    args = p.parse_args(argv)

    from memforge.cli._config import audit_limits, load_store_config

    targets: list[Path] = [pp.expanduser().resolve() for pp in args.path] or _default_paths()

    if not targets:
        # No total is printed: a zero would read as a pass for a store this
        # run never opened. A strict gate that checked nothing has not passed.
        from memforge.paths import default_memory_paths
        looked_for = ", ".join(str(d) for d in default_memory_paths())
        print(
            f"memory-audit: nothing audited. No --path was given and none of "
            f"the default memory folders exists ({looked_for}). "
            "Pass --path <folder> to audit another folder.",
            file=sys.stderr,
        )
        return 2 if args.strict else 0

    # A named folder that is not there was not audited. Same rule as above:
    # say so, print no total when nothing at all was audited, fail --strict.
    missing = [t for t in targets if not os.path.isdir(t) and access_error(t) is None]
    for t in missing:
        print(f"memory-audit: {t} does not exist or is not a folder; not audited.",
              file=sys.stderr)
    if len(missing) == len(targets):
        return 2 if args.strict else 0

    total_violations = 0
    json_reports: list[dict] = []

    for t in targets:
        cfg, config_problem = load_store_config(t)
        audit_cfg = cfg.get("audit", {})
        export_tier = args.export_tier or audit_cfg.get("default_export_tier")
        if export_tier == "":
            export_tier = None
        enforce_export = bool(audit_cfg.get("enforce_sensitivity_export_gate", True))

        max_always_count, max_always_description_chars, limits_problem = audit_limits(cfg)
        if limits_problem is not None:
            config_problem = "; ".join(p for p in (config_problem, limits_problem) if p)

        nv, blob = audit_target(
            t,
            stale_days=args.stale_days,
            fix=args.fix,
            add_defaults=args.add_defaults,
            json_out=args.json_out,
            export_tier=export_tier,
            enforce_sensitivity_export_gate=enforce_export,
            max_always_count=max_always_count,
            max_always_description_chars=max_always_description_chars,
            config_problem=config_problem,
        )
        total_violations += nv
        if blob is not None:
            json_reports.append(blob)

    if args.json_out:
        print()
        print("----- JSON -----")
        print(json.dumps(json_reports, indent=2))

    print()
    print(f"Total integrity violations across targets: {total_violations}")

    if args.strict and total_violations > 0:
        return 1
    if args.strict and missing:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
