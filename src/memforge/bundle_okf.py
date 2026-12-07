"""OKF §11.1 conformance checker for a built 2.0 bundle.

Spec references:
  - SPEC.md §"Invariants", item 29: OKF §11.1 conformance.
  - OKF §11.1: the bundle-level conformance rules checked here.

Read-only checker: never writes, never follows symlinks, treats an
unreadable or undecodable live .md as a failure (code ``unreadable``)
instead of raising.
"""

from __future__ import annotations

import datetime
import os
import re
from dataclasses import dataclass
from pathlib import Path
from memforge.discovery import read_text_no_follow
from memforge.frontmatter import _close_fence_index, has_frontmatter, validate_frontmatter


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OkfFailure:
    """One OKF §11.1 conformance failure."""

    code: str
    path: str  # folder-relative POSIX
    line: int | None  # 1-based, None when not line-specific
    detail: str


# ---------------------------------------------------------------------------
# Shared walker: used by okf, linkcheck and audit modules.
# ---------------------------------------------------------------------------


def iter_live_files(folder: Path) -> list[str]:
    """Return sorted POSIX folder-relative paths of every live regular file.

    ``Live`` means a path none of whose directory components starts with ``.``.
    Symlinks (files and directories) are skipped.  Dot-prefixed directories are
    pruned in place so they are never descended into.
    """
    results: list[str] = []
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        # Prune dot-prefixed dirs in place so os.walk never descends into them.
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in sorted(filenames):
            abspath = Path(dirpath) / fn
            if os.path.islink(abspath):
                continue
            rel = os.path.relpath(abspath, folder).replace(os.sep, "/")
            # Reject paths with dot-prefixed directory components (safety net).
            if any(p.startswith(".") for p in rel.split("/")[:-1]):
                continue
            results.append(rel)
    return results


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

# Regex matching a fenced code block opener (``` or ~~~).
_FENCE_OPENER_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _walk_live_md(folder: Path) -> list[tuple[str, Path]]:
    """Yield ``(relpath, abspath)`` for every live .md file under *folder*.

    ``Live`` means a path none of whose directory components starts with '.'.
    Symlinks are not followed (skipped by os.walk followlinks=False).
    """
    results: list[tuple[str, Path]] = []
    for relpath in iter_live_files(folder):
        if not relpath.casefold().endswith(".md"):
            continue
        abspath = folder / relpath
        results.append((relpath, abspath))
    return results


def _body_start_line(text: str) -> int:
    """Return the 1-based line number of the first body line.

    Normalise CRLF and CR to LF first so line numbers are right for
    CRLF-terminated files.  Uses the same fence-finding primitive as
    frontmatter.parse.  Returns 1 when there is no frontmatter.
    """
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    if not has_frontmatter(norm):
        return 1
    idx = _close_fence_index(norm)
    if idx == -1:
        return 1
    after = idx + 4  # past "\n---"
    if after < len(norm) and norm[after] == "\n":
        after += 1
    return norm[:after].count("\n") + 1


def _is_acceptable_index_line(line: str) -> bool:
    """True when *line* is blank, a heading, or a list item (for index.md body).

    A list item is ``- `` or ``* `` after 0-3 leading spaces (CommonMark).
    """
    if not line.strip():
        return True
    if re.match(r"^ {0,3}#", line):
        return True
    if re.match(r"^ {0,3}[-*] ", line):
        return True
    return False


# ---------------------------------------------------------------------------
# Main check function
# ---------------------------------------------------------------------------


def check_okf(folder: Path) -> list[OkfFailure]:
    """Check OKF §11.1 conformance for every live .md file in *folder*.

    Each failure is collected; never stops at the first.

    Parameters
    ----------
    folder:
        Path to the root of a built 2.0 bundle.

    Returns
    -------
    list[OkfFailure]
        All conformance failures found, sorted by path then line.
    """
    failures: list[OkfFailure] = []

    live_files = _walk_live_md(folder)

    for relpath, abspath in live_files:
        try:
            text = read_text_no_follow(abspath, root=folder)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            failures.append(OkfFailure(
                code="unreadable",
                path=relpath,
                line=None,
                detail=str(exc),
            ))
            continue

        # -- Frontmatter validation (rule 1) --
        ok, reason = validate_frontmatter(text)
        if not ok:
            assert reason is not None
            failures.append(OkfFailure(
                code="frontmatter_not_mapping",
                path=relpath,
                line=1,
                detail=reason,
            ))

        basename = os.path.basename(relpath)
        basename_cf = basename.casefold()

        if basename_cf not in ("index.md", "log.md"):
            continue

        has_fm = has_frontmatter(text)

        # -- Reserved file checks --
        if basename_cf == "index.md":
            # index_frontmatter_in_subfolder: non-root index.md with frontmatter.
            parent = os.path.dirname(relpath)
            if parent and has_fm:
                failures.append(OkfFailure(
                    code="index_frontmatter_in_subfolder",
                    path=relpath,
                    line=1,
                    detail="index.md in a subfolder has a recognized frontmatter block",
                ))

        if basename_cf == "log.md":
            if has_fm:
                failures.append(OkfFailure(
                    code="log_frontmatter",
                    path=relpath,
                    line=1,
                    detail="log.md has a recognized frontmatter block",
                ))

        # -- Body checks --
        body_line_start = _body_start_line(text)
        lines = text.splitlines(keepends=False)
        fence_char: str | None = None
        fence_len = 0

        for i, line in enumerate(lines):
            line_no = i + 1

            # Only check body lines.
            if line_no < body_line_start:
                continue

            # Track fenced code blocks with CommonMark rules: a closer must
            # use the opener's fence character and be at least as long.
            m = _FENCE_OPENER_RE.match(line)
            if fence_char is None:
                if m:
                    marker = m.group(1)
                    fence_char = marker[0]
                    fence_len = len(marker)
                    # The fence opener line itself is skipped for content checks.
                    continue
            else:
                if (
                    m
                    and m.group(1)[0] == fence_char
                    and len(m.group(1)) >= fence_len
                    and line[m.end():].strip() == ""
                ):
                    fence_char = None
                    fence_len = 0
                # The fence closer line (or an inside-fence line) is skipped.
                continue

            if basename_cf == "index.md":
                if not _is_acceptable_index_line(line):
                    failures.append(OkfFailure(
                        code="index_body_malformed",
                        path=relpath,
                        line=line_no,
                        detail=f"non-heading, non-list line in index.md body: {line!r}",
                    ))

            elif basename_cf == "log.md":
                stripped = line.strip()
                if stripped.startswith("## "):
                    heading_text = stripped[3:].strip()
                    try:
                        datetime.date.fromisoformat(heading_text)
                    except (ValueError, TypeError):
                        failures.append(OkfFailure(
                            code="log_heading_not_date",
                            path=relpath,
                            line=line_no,
                            detail=f"log.md heading is not an ISO 8601 date: {heading_text!r}",
                        ))

    # Sort results by (path, line).
    failures.sort(key=lambda f: (f.path, f.line if f.line is not None else 0))
    return failures