"""Every link in live .md files resolves within a built 2.0 bundle.

Spec references:
  - SPEC.md §"Archive folder (v2.0.0+)": link resolution rules.
  - SPEC.md §"Folder layout additions": link forms read by readers.
  - SPEC.md invariant 28: pointer forms.

Read-only checker: never writes, never follows symlinks, treats an
unreadable or undecodable live .md as a failure (code ``unreadable``)
instead of raising.
"""

from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import AbstractSet

# Import PRIVATE helpers from memforge.bundle_links. These imports are
# load-bearing: they must change together with that module. If that module
# is refactored, update the import list here to match.
from memforge.bundle_links import (
    _LINK_RE,
    _IMAGE_RE,
    _WIKILINK_RE,
    _REF_DEF_RE,
    _compute_masks,
    _is_masked,
    _clean_target,
    _resolve_to_abs,
    _is_mem_uri,
    _find_all_ref_spans,
    _line_number,
    _norm_label,
)
from memforge.bundle import read_memory
from memforge.bundle_okf import iter_live_files
from memforge.discovery import read_text_no_follow
from memforge.frontmatter import parse


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LinkFailure:
    """One link that could not be resolved."""

    path: str  # file holding the link
    line: int  # 1-based line in the file
    kind: str  # "inline" | "image" | "reference" | "definition" | "wikilink" | "mem" | "file"
    target: str  # the raw target as written (wikilink token, mem uid, or link target)
    reason: str  # "missing" | "escapes_folder" | "archived" | "unknown_uid" | "ambiguous"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _collect_live_files(folder: Path) -> tuple[set[str], set[str], dict[str, str], set[str]]:
    """Walk *folder* once and collect live files, live dirs, and uid-to-path.

    Returns (live_files, live_dirs, uid_to_relpath, ambiguous_uids) where each
    path is POSIX folder-relative.  Only .md files with frontmatter holding uid
    contribute to uid_to_relpath.  ambiguous_uids holds every uid claimed by
    more than one live non-archive file.  Uses the shared ``iter_live_files``
    walker.
    """
    live_files: set[str] = set()
    live_dirs: set[str] = set()
    uid_to_relpath: dict[str, str] = {}
    ambiguous_uids: set[str] = set()

    # Every parent directory of a live file is a live directory.
    # Also include live directories that are empty (walk them too).
    all_live = iter_live_files(folder)
    for relpath in all_live:
        live_files.add(relpath)
        parts = relpath.split("/")
        for i in range(len(parts) - 1):
            parent = "/".join(parts[:i + 1])
            live_dirs.add(parent)

    # Collect uid-to-path from .md files only.
    for relpath in sorted(live_files):
        if not relpath.casefold().endswith(".md"):
            continue
        if _has_archive_prefix(relpath):
            continue
        abspath = folder / relpath
        try:
            text = read_text_no_follow(abspath, root=folder)
        except (OSError, UnicodeDecodeError):
            continue
        fm, _ = parse(text)
        if not fm:
            continue
        r = read_memory(fm)
        uid = r.values.get("uid")
        if isinstance(uid, str) and uid:
            if uid in uid_to_relpath and uid_to_relpath[uid] != relpath:
                ambiguous_uids.add(uid)
            uid_to_relpath[uid] = relpath
    return live_files, live_dirs, uid_to_relpath, ambiguous_uids


def _has_dot_component(path: str) -> bool:
    """True when any component of *path* starts with '.'."""
    return any(p.startswith(".") for p in path.split("/"))


def _has_archive_prefix(path: str) -> bool:
    """True when the first component of *path* is archive or .archive."""
    parts = path.split("/")
    return bool(parts) and parts[0] in ("archive", ".archive")


def _wikilink_matches(
    token: str,
    live_files: AbstractSet[str],
) -> list[str]:
    """Find live files matching a wikilink token.

    Returns a list of matching folder-relative paths (may be empty).
    """
    # Strip anchor suffix.
    clean_token = token.split("#")[0].strip()

    if "/" in clean_token:
        candidate = clean_token if clean_token.casefold().endswith(".md") else clean_token + ".md"
        normed = posixpath.normpath(candidate)
        if normed.startswith("../") or normed.startswith(".."):
            return []
        if normed in live_files:
            return [normed]
        return []

    # No slash: match by basename.
    basename_target = clean_token if clean_token.casefold().endswith(".md") else clean_token + ".md"
    matching = sorted(
        f for f in live_files if posixpath.basename(f) == basename_target
    )
    return matching


def _check_link_target(
    target: str,
    raw_target: str,
    relpath: str,
    line: int,
    kind: str,
    failures: list[LinkFailure],
    live_files: set[str],
    live_dirs: set[str],
    live_uids: set[str],
    uid_to_relpath: dict[str, str],
    ambiguous_uids: set[str],
) -> None:
    """Check a single inline/image link target and append failures."""
    # Check mem: URI.
    uid = _is_mem_uri(target)
    if uid is not None:
        if uid not in live_uids:
            failures.append(LinkFailure(
                path=relpath,
                line=line,
                kind="mem",
                target=target,
                reason="unknown_uid",
            ))
        elif uid in ambiguous_uids:
            failures.append(LinkFailure(
                path=relpath,
                line=line,
                kind="mem",
                target=target,
                reason="ambiguous",
            ))
        return

    # Check as path.
    resolved = _resolve_to_abs(relpath, target)
    if resolved is None:
        failures.append(LinkFailure(
            path=relpath,
            line=line,
            kind=kind,
            target=raw_target.strip() or target,
            reason="escapes_folder",
        ))
        return

    # Check archived.
    if _has_archive_prefix(resolved):
        failures.append(LinkFailure(
            path=relpath,
            line=line,
            kind=kind,
            target=raw_target.strip() or target,
            reason="archived",
        ))
        return

    # Check dot components (non-archive).
    if _has_dot_component(resolved) and not _has_archive_prefix(resolved):
        failures.append(LinkFailure(
            path=relpath,
            line=line,
            kind=kind,
            target=raw_target.strip() or target,
            reason="missing",
        ))
        return

    # Check existence.
    resolved_stripped = resolved.rstrip("/")
    if resolved in live_files or resolved in live_dirs:
        return
    if resolved_stripped in live_files or resolved_stripped in live_dirs:
        return

    failures.append(LinkFailure(
        path=relpath,
        line=line,
        kind=kind,
        target=raw_target.strip() or target,
        reason="missing",
    ))


# ---------------------------------------------------------------------------
# Main check function
# ---------------------------------------------------------------------------


def check_links(folder: Path) -> list[LinkFailure]:
    """Check every link in every live .md file under *folder*.

    Frontmatter, fenced code, inline code spans and HTML comments are skipped
    through ``_compute_masks``.

    Parameters
    ----------
    folder:
        Path to the root of a built 2.0 bundle.

    Returns
    -------
    list[LinkFailure]
        All link failures found, sorted by (path, line, kind, target).
    """
    failures: list[LinkFailure] = []

    # Collect live files and directories once.
    live_files, live_dirs, uid_to_relpath, ambiguous_uids = _collect_live_files(folder)

    # Set of uids that are live.
    live_uids: set[str] = set(uid_to_relpath.keys())

    wikilink_files = {p for p in live_files if not _has_archive_prefix(p)}

    # Walk live .md files in sorted order using the shared walker.
    live_md_files: list[tuple[str, Path]] = []
    for relpath in iter_live_files(folder):
        if not relpath.casefold().endswith(".md"):
            continue
        live_md_files.append((relpath, folder / relpath))

    for relpath, abspath in sorted(live_md_files, key=lambda x: x[0]):
        try:
            text = read_text_no_follow(abspath, root=folder)
        except (OSError, UnicodeDecodeError):
            failures.append(LinkFailure(
                path=relpath,
                line=1,
                kind="file",
                target="",
                reason="unreadable",
            ))
            continue

        masks = _compute_masks(text)

        # -- Collect reference definitions and track which are used --
        ref_defs: dict[str, tuple[int, int, str]] = {}
        for m in _REF_DEF_RE.finditer(text):
            def_start = m.start()
            if _is_masked(def_start, masks):
                continue
            ref_name = _norm_label(m.group(1))
            raw_target = m.group(2)
            if ref_name not in ref_defs:
                ref_defs[ref_name] = (def_start, m.end(), raw_target)

        # Scan for reference links.
        full_refs, collapsed_refs, shortcut_refs = _find_all_ref_spans(text)

        # Build set of normalized ref names that are actually used outside masks.
        used_refs: set[str] = set()
        for start, _end, _label, raw_ref in full_refs:
            if not _is_masked(start, masks):
                used_refs.add(_norm_label(raw_ref))
        for start, _end, label, _raw_ref in collapsed_refs:
            if not _is_masked(start, masks):
                used_refs.add(_norm_label(label))
        for start, _end, label in shortcut_refs:
            if not _is_masked(start, masks):
                used_refs.add(_norm_label(label))

        # Check each used reference definition's target.
        for ref_name in list(ref_defs.keys()):
            if ref_name not in used_refs:
                continue
            def_start, def_end, raw_target = ref_defs[ref_name]
            def_line = _line_number(text, def_start)
            target = _clean_target(raw_target)
            if target is None:
                continue

            # Check it as a path/mem target.
            uid = _is_mem_uri(target)
            if uid is not None:
                if uid not in live_uids:
                    failures.append(LinkFailure(
                        path=relpath,
                        line=def_line,
                        kind="definition",
                        target=raw_target.strip() or target,
                        reason="unknown_uid",
                    ))
                elif uid in ambiguous_uids:
                    failures.append(LinkFailure(
                        path=relpath,
                        line=def_line,
                        kind="definition",
                        target=raw_target.strip() or target,
                        reason="ambiguous",
                    ))
                continue

            resolved = _resolve_to_abs(relpath, target)
            if resolved is None:
                failures.append(LinkFailure(
                    path=relpath,
                    line=def_line,
                    kind="definition",
                    target=raw_target.strip() or target,
                    reason="escapes_folder",
                ))
                continue

            if _has_archive_prefix(resolved):
                failures.append(LinkFailure(
                    path=relpath,
                    line=def_line,
                    kind="definition",
                    target=raw_target.strip() or target,
                    reason="archived",
                ))
                continue

            if _has_dot_component(resolved):
                failures.append(LinkFailure(
                    path=relpath,
                    line=def_line,
                    kind="definition",
                    target=raw_target.strip() or target,
                    reason="missing",
                ))
                continue

            resolved_stripped = resolved.rstrip("/")
            if resolved in live_files or resolved in live_dirs:
                continue
            if resolved_stripped in live_files or resolved_stripped in live_dirs:
                continue

            failures.append(LinkFailure(
                path=relpath,
                line=def_line,
                kind="definition",
                target=raw_target.strip() or target,
                reason="missing",
            ))

        # -- Scan for images --
        for m in _IMAGE_RE.finditer(text):
            start = m.start()
            if _is_masked(start, masks):
                continue
            raw_target = m.group(2)
            target = _clean_target(raw_target)
            if target is None:
                continue
            line = _line_number(text, start)
            _check_link_target(
                target, raw_target, relpath, line, "image", failures,
                live_files, live_dirs, live_uids, uid_to_relpath,
                ambiguous_uids,
            )

        # -- Scan for inline links --
        for m in _LINK_RE.finditer(text):
            start = m.start()
            if _is_masked(start, masks):
                continue
            raw_target = m.group(2)
            target = _clean_target(raw_target)
            if target is None:
                continue
            line = _line_number(text, start)
            _check_link_target(
                target, raw_target, relpath, line, "inline", failures,
                live_files, live_dirs, live_uids, uid_to_relpath,
                ambiguous_uids,
            )

        # -- Scan for wikilinks --
        for m in _WIKILINK_RE.finditer(text):
            start = m.start()
            if _is_masked(start, masks):
                continue
            raw_token = m.group(1).strip()
            token = raw_token.split("#", 1)[0].strip()
            line = _line_number(text, start)
            matches = _wikilink_matches(token, wikilink_files)
            if not matches:
                failures.append(LinkFailure(
                    path=relpath,
                    line=line,
                    kind="wikilink",
                    target=raw_token,
                    reason="missing",
                ))

    # Sort results.
    failures.sort(key=lambda f: (f.path, f.line, f.kind, f.target))
    return failures