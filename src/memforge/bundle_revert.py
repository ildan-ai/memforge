"""Revert a migration: turn a 2.0 folder back into a 1.0 folder.

SPEC.md §"Migration operation (v2.0.0+)" §"Revert": the
revert follows the same build, verify and swap steps as the migration, in
the reverse direction, and does not use ``git revert``.  It converts every
memory, including memories created after the migration, back to 1.0 form;
moves deprecated memories into ``archive/`` and renames ``.archive/`` back
to ``archive/``; restores links from the link mapping; rebuilds ``MEMORY.md`` as the
1.x generator writes it; sets ``migrate.auto: false``; verifies with the
1.x audit, which recognizes the
migration commit prefixes; and commits as ``memforge: migrate 1.x``.

The per-file helpers are pure; `build_revert` does the file work in a
separate git worktree and never touches the folder's working tree.
"""

from __future__ import annotations

import contextlib
import dataclasses
import difflib
import json
import os
import posixpath
import re
import shutil
import stat
import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from memforge import frontmatter
from memforge._programs import find_program_outside
from memforge._worktree_state import WorktreeStateError, changed_paths
from memforge.bundle import OKF_STATUS, read_memory
from memforge.bundle_build import (
    BuildError,
    BuiltTree,
    _folder_rel,
    _git,
    _read_git,
    _write_inside,
)
from memforge.bundle_linkcheck import check_links
from memforge.bundle_links import (
    _IMAGE_RE,
    _LINK_RE,
    _clean_target,
    _compute_masks,
    _is_masked,
    _resolve_to_abs,
    _WIKILINK_RE,
    convert_archive_links,
)
from memforge.bundle_migrate import (
    FolderFormatError,
    _parse_spec_version,
    folder_format,
    to_1_0,
    values_equal_by_meaning,
)
from memforge.bundle_preflight import _is_within, audit_blockers_1x
from memforge.bundle_store import _repo_toplevel
from memforge.bundle_verify import _remove_worktree
from memforge.bundle_view import is_2_0_form
from memforge.cli._config import load_config
from memforge.discovery import read_text_no_follow
from memforge.frontmatter import load_bounded
from memforge.migrate import (
    LINKS_KEEP_SECONDS,
    LINKS_PATH,
    PRE_TAG,
    STATE_PATH,
    SUMMARY_PATH,
    Outcome,
    Refusal,
    _is_own_path,
    swap,
)

try:
    import yaml
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "PyYAML is required for memforge.bundle_revert. "
        "Install with: pip install PyYAML"
    ) from e


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: The MemForge statuses that project to OKF ``deprecated``.  A live memory
#: in one of these states moves to ``archive/`` on revert (the mirror of the
#: migration moving ``archive/`` members back to the top level).
DEPRECATED_STATUSES = frozenset(
    s for s, okf in OKF_STATUS.items() if okf == "deprecated"
)

#: The ``spec_version`` written back when the pre-migration value is unknown.
DEFAULT_1X_SPEC_VERSION = "1.0.0"

#: The commit message of the revert commit.  The 1.x audit recognizes this
#: prefix, so the verification the spec asks for runs on the committed tree.
REVERT_COMMIT_MESSAGE = "memforge: migrate 1.x"

#: A full commit id as git prints it (SHA-1 or SHA-256).
_COMMIT_ID_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class RevertRefused(ValueError):
    """The revert is refused before anything is changed.

    ``code`` is a stable identifier.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Per-file helpers
# ---------------------------------------------------------------------------


def is_deprecated_memory(fm: dict) -> bool:
    """True when the memory's projected OKF status is ``deprecated``.

    A live memory in this state moves to ``archive/`` on revert.
    """
    return read_memory(fm).values.get("status") in DEPRECATED_STATUSES


def convert_memory_text(text: str) -> tuple[str, bool]:
    """Convert one memory file's text from 2.0 (or mixed) form to 1.0 form.

    Returns ``(new_text, converted)``.  A file without frontmatter, or one
    already in 1.0 form, is left byte for byte.

    Raises
    ------
    RevertRefused
        When the frontmatter cannot be converted (``unreadable_memory``).
    BuildError
        When the conversion is not equal to the original by meaning.
    """
    fm, body = frontmatter.parse(text)
    if not fm or not is_2_0_form(fm):
        # A 1.0-form file is left byte for byte; rewriting it could only
        # lose the author's formatting.
        return (text, False)
    try:
        fm1 = to_1_0(fm)
    except ValueError as exc:
        raise RevertRefused("unreadable_memory", str(exc)) from exc
    if not values_equal_by_meaning(fm, fm1):
        raise BuildError(
            "values not equal by meaning after conversion to 1.0 form"
        )
    return (frontmatter.render(fm1, body, original=text), True)


def _is_generated_index(fm: dict) -> bool:
    """True when an ``index.md`` is one the generator wrote.

    The generator writes sub-folder indexes without frontmatter, and the
    root index carries ``x-memforge-scope``; anything else is a file the
    user wrote under the reserved name.
    """
    return not fm or "x-memforge-scope" in fm


# ---------------------------------------------------------------------------
# Link restoration and retargeting
# ---------------------------------------------------------------------------


def _without_link_syntax(text: str) -> str:
    """Return *text* with every link replaced by its plain display text.

    Images lose the ``![...](...)`` wrapper and keep the alt text; inline
    links keep their label; wikilinks keep the part after ``|`` when one
    is present, else the token before any ``#``, stripped.  This mirrors
    what the migration turned into plain text, so it is the check for
    whether a hunk's ``old`` differs from ``new`` in link syntax alone.
    """

    def display(m: re.Match) -> str:
        token, label = m.group(1), m.group(2)
        if label is not None:
            return label.strip()
        return token.split("#", 1)[0].strip()

    text = _IMAGE_RE.sub(lambda m: m.group(1), text)
    text = _LINK_RE.sub(lambda m: m.group(1), text)
    return _WIKILINK_RE.sub(display, text)


def _canonical_archive_path(resolved: str) -> str:
    """Return *resolved* with a first part of ``.archive`` spelled ``archive``.

    The rename of ``.archive`` back to ``archive`` is part of the revert,
    so a target that resolves into ``.archive`` before the rename points
    into ``archive`` after it.
    """
    parts = resolved.split("/")
    if parts and parts[0] == ".archive":
        parts[0] = "archive"
    return "/".join(parts)


def _targets_point_into_archive(
    text: str,
    folder: str,
    archive_files: frozenset[str],
) -> bool:
    """True when every link target in *text* is one the migration converted.

    The migration only turned three kinds of link into plain text, so only
    those may be restored, and the mapping file that carries the hunks is
    writable by anyone, so every target is treated as untrusted input.  A
    target is accepted only when it resolves, from the memory file's own
    folder, to a path named in *archive_files* exactly, or is a ``mem:``
    uid, which is location independent.

    An image or inline link target is cleaned first; a target the cleaner
    ignores is refused.  A cleaned target with a backslash, a leading
    ``/`` or a drive prefix is refused; otherwise it is resolved from
    *folder* and must land on a path in *archive_files* without climbing
    out of the store.  A wikilink token must be a bare name matching a
    file name in *archive_files*, or a relative slash path resolving into
    *archive_files*.  Leading ``..`` parts are never dropped: a target
    that leaves the store is refused, not reinterpreted.
    """
    for m in list(_IMAGE_RE.finditer(text)) + list(_LINK_RE.finditer(text)):
        cleaned = _clean_target(m.group(2))
        # A mem: URI is location independent, so it always points into the
        # archive; anything else must reach archive/ as a relative path.
        if cleaned is None:
            return False
        if re.fullmatch(r"mem:[A-Za-z0-9_\-]+", cleaned):
            continue
        if (
            "\\" in cleaned
            or cleaned.startswith("/")
            or re.match(r"^[A-Za-z]:", cleaned)
        ):
            return False
        resolved = posixpath.normpath(posixpath.join(folder, cleaned))
        if resolved == "." or resolved == ".." or resolved.startswith("../"):
            return False
        if _canonical_archive_path(resolved) not in archive_files:
            return False
    for m in _WIKILINK_RE.finditer(text):
        token = m.group(1).split("#", 1)[0].strip()
        if (
            not token
            or re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", token)
            or token.startswith("/")
            or "\\" in token
        ):
            return False
        norm = posixpath.normpath(token)
        if norm == ".." or norm.startswith("../"):
            return False
        if token.lower().endswith(".md"):
            candidate = token
        else:
            candidate = token + ".md"
        if "/" in token:
            resolved = posixpath.normpath(candidate)
            if _canonical_archive_path(resolved) not in archive_files:
                return False
        else:
            name = posixpath.basename(candidate)
            if not any(
                posixpath.basename(p) == name for p in archive_files
            ):
                return False
    return True


def _archive_listing(built: Path, moves: dict[str, str]) -> frozenset[str]:
    """Every file that will sit under ``archive/`` after the revert.

    The result is a frozenset of store-relative POSIX paths in exact case,
    any extension: every file under ``built/.archive`` spelled as
    ``archive/...`` (the rename the revert performs), plus every value of
    *moves* (the deprecated live memories that move into ``archive/``).
    Symbolic links are never followed or listed.
    """
    dot_archive = built / ".archive"
    listing: set[str] = set(moves.values())
    if os.path.isdir(dot_archive) and not os.path.islink(dot_archive):
        for dirpath, dirnames, filenames in os.walk(
            dot_archive, followlinks=False
        ):
            dirnames.sort()
            dirnames[:] = [
                d
                for d in dirnames
                if not os.path.islink(os.path.join(dirpath, d))
            ]
            for fn in sorted(filenames):
                abspath = os.path.join(dirpath, fn)
                if os.path.islink(abspath):
                    continue
                rel = os.path.relpath(abspath, dot_archive).replace(
                    os.sep, "/"
                )
                listing.add("archive/" + rel)
    return frozenset(listing)


def restore_links(
    body: str,
    hunks: list[dict],
    folder: str,
    archive_files: frozenset[str],
) -> tuple[str, int, int]:
    """Put back link text the migration changed to plain labels.

    *hunks* is the list recorded for one file in the link mapping: each a
    dict with ``"op"``, ``"old"`` (list of str lines) and ``"new"`` (list of
    str lines).  Returns ``(new_body, restored, unrestored)``.

    *folder* is the memory file's own folder, store-relative POSIX: ``""``
    for the store root, ``"a/b"`` for a nested one.  *archive_files* is a
    frozenset of store-relative POSIX paths of every file that will sit
    under ``archive/`` after the revert (exact case), for example
    ``"archive/old.md"`` or ``"archive/sub/pic.png"``; together the two
    say where a restored target may legitimately point.

    A hunk that deleted or inserted lines cannot be put back safely, so the
    whole file keeps its plain text.  A ``replace`` hunk is restored only
    when its ``new`` lines appear exactly once in the body: a line the user
    edited, or a text that now repeats, must not be guessed.  A hunk is
    honored only when its ``old`` differs from its ``new`` in link syntax
    alone, because the mapping file is writable by anyone and a hunk that
    swaps other text could rewrite a memory body with arbitrary content.
    Every target in a hunk's ``old`` must be one the migration converted:
    a link resolving, from the file's own folder, to a file named in
    ``archive/``, a bare wikilink name matching an archived file name, or
    a ``mem:`` uid, so a restored link cannot be aimed somewhere else.
    """
    if not hunks:
        return (body, 0, 0)

    for hunk in hunks:
        if not isinstance(hunk, dict):
            return (body, 0, len(hunks))
        if hunk.get("op") != "replace":
            return (body, 0, len(hunks))
        old = hunk.get("old")
        new = hunk.get("new")
        if not isinstance(old, list) or not all(
            isinstance(line, str) for line in old
        ):
            return (body, 0, len(hunks))
        if not isinstance(new, list) or not all(
            isinstance(line, str) for line in new
        ):
            return (body, 0, len(hunks))
        if not new:
            return (body, 0, len(hunks))
        # A hunk whose old and new differ by more than link syntax is not
        # something the migration could have written: honoring it would let
        # an edited mapping file rewrite a memory body with arbitrary text.
        if _without_link_syntax("".join(old)) != "".join(new):
            return (body, 0, len(hunks))
        # A target outside archive/ (or an ignored one that is not a mem:
        # URI) was not what the migration turned into plain text, and an
        # edited mapping file must not point restored links elsewhere.
        if not _targets_point_into_archive(
            "".join(old), folder, archive_files
        ):
            return (body, 0, len(hunks))

    lines = body.splitlines(keepends=True)
    restored = 0
    unrestored = 0
    for hunk in hunks:
        new = hunk["new"]
        old = hunk["old"]
        matches = [
            i for i in range(len(lines)) if lines[i : i + len(new)] == new
        ]
        if len(matches) == 1:
            i = matches[0]
            lines[i : i + len(new)] = old
            restored += 1
        else:
            unrestored += 1
    return ("".join(lines), restored, unrestored)


def retarget_links(
    text: str,
    relpath: str,
    moves: dict[str, str],
) -> tuple[str, int]:
    """Rewrite inline links in *text* whose target moved.

    *relpath* is the file's folder-relative POSIX path.  *moves* maps each
    old folder-relative path to its new folder-relative path.  Only inline
    links ``[label](target)`` outside masked regions (frontmatter, code,
    comments) are touched; links whose target does not resolve to a moved
    path are left alone.  The replacement target is a percent-encoded
    relative path from the file's directory, keeping any ``#fragment`` and
    the original bracketing and title form.

    Returns ``(new_text, count)`` with the number of links rewritten.
    """
    if not moves:
        return (text, 0)

    masks = _compute_masks(text)
    ops: list[tuple[int, int, str]] = []

    for m in _LINK_RE.finditer(text):
        if _is_masked(m.start(), masks):
            continue
        raw = m.group(2)
        cleaned = _clean_target(raw)
        if cleaned is None:
            continue
        resolved = _resolve_to_abs(relpath, cleaned)
        if resolved is None or resolved not in moves:
            continue

        # Split the raw target into the target token and the rest (title).
        stripped = raw.strip()
        if stripped.startswith("<"):
            close = stripped.find(">")
            token = stripped[1:close]
            rest = stripped[close + 1 :]
            angle = True
        else:
            parts = stripped.split(None, 1)
            token = parts[0]
            rest = (" " + parts[1]) if len(parts) > 1 else ""
            angle = False

        # Keep the fragment; only the path part is retargeted.
        frag = ""
        if "#" in token:
            frag = "#" + token.split("#", 1)[1]

        base_dir = posixpath.dirname(relpath) or "."
        new_rel = posixpath.relpath(moves[resolved], base_dir)
        quoted = urllib.parse.quote(new_rel, safe="/")
        new_token = quoted + frag
        new_raw = ("<" + new_token + ">" if angle else new_token) + rest

        replacement = "[" + m.group(1) + "](" + new_raw + ")"
        ops.append((m.start(), m.end(), replacement))

    # Apply from the last to the first so earlier offsets stay valid.
    new_text = text
    for start, end, replacement in sorted(ops, key=lambda op: -op[0]):
        new_text = new_text[:start] + replacement + new_text[end:]
    return (new_text, len(ops))


def drop_pointer_lines(
    text: str,
    relpath: str,
    moves: dict[str, str],
) -> tuple[str, int]:
    """Drop every whole line of *text* that links to a moved memory.

    A 1.x ``MEMORY.md`` lists live memories only, and a pointer to a file
    under ``archive/`` is an "orphan pointer" blocker in the 1.x audit.
    The revert moves deprecated memories into ``archive/``, so any line
    naming one must go; the memories themselves stay, in ``archive/``.

    *relpath* is the file's folder-relative POSIX path.  *moves* maps each
    old folder-relative path to its new folder-relative path.  A line is
    dropped when any of its inline links ``[label](target)`` outside masked
    regions (frontmatter, code, comments) resolves, the same way
    ``retarget_links`` resolves them, to a key of *moves*.  Other lines,
    including lines with no qualifying link, are kept byte for byte.

    Returns ``(new_text, dropped_line_count)``.
    """
    if not moves:
        return (text, 0)

    masks = _compute_masks(text)
    lines = text.splitlines(keepends=True)

    # Character offset where each line starts, so a match position can be
    # placed on its line.  Matches arrive in order, so one walking index
    # serves them all.
    starts: list[int] = []
    offset = 0
    for line in lines:
        starts.append(offset)
        offset += len(line)

    dropped: set[int] = set()
    line_idx = 0
    for m in _LINK_RE.finditer(text):
        while line_idx + 1 < len(starts) and m.start() >= starts[line_idx + 1]:
            line_idx += 1
        if _is_masked(m.start(), masks):
            continue
        cleaned = _clean_target(m.group(2))
        if cleaned is None:
            continue
        resolved = _resolve_to_abs(relpath, cleaned)
        if resolved is None or resolved not in moves:
            continue
        dropped.add(line_idx)

    if not dropped:
        return (text, 0)
    kept = [line for i, line in enumerate(lines) if i not in dropped]
    return ("".join(kept), len(dropped))


# ---------------------------------------------------------------------------
# Config editing
# ---------------------------------------------------------------------------


def pre_migration_spec_version(text: str | None) -> str:
    """Return the ``spec_version`` to write back on revert.

    *text* is the config text from the commit before the migration, or
    ``None`` when that is unknown.  A 1.x value from that text is kept
    verbatim; anything unreadable, missing or 2.x falls back to the
    default.  Never raises.
    """
    if text is None:
        return DEFAULT_1X_SPEC_VERSION
    try:
        data = load_bounded(text)
    except yaml.YAMLError:
        return DEFAULT_1X_SPEC_VERSION
    if not isinstance(data, dict):
        return DEFAULT_1X_SPEC_VERSION
    value = data.get("spec_version")
    if not isinstance(value, str) or not value:
        return DEFAULT_1X_SPEC_VERSION
    try:
        major = _parse_spec_version(value)
    except FolderFormatError:
        return DEFAULT_1X_SPEC_VERSION
    if major is None:
        # A 1.x value: keep it exactly as the folder had it.
        return value
    return DEFAULT_1X_SPEC_VERSION


def edit_config_for_revert(text: str, spec_version: str) -> str:
    """Edit the config text for the revert, touching nothing else.

    Sets ``spec_version`` to *spec_version* (quoted as JSON) and
    ``migrate.auto`` to ``false``.  Every other key is unchanged.  Raises
    ``BuildError`` when the config is not a mapping, when the ``migrate``
    section is not block form, or when the edit changed anything beyond
    the two keys.
    """
    before = load_bounded(text)
    if not isinstance(before, dict):
        raise BuildError("config.yaml does not contain a YAML mapping")

    # Detect the line ending so an appended line matches the file's style.
    nl = "\r\n" if "\r\n" in text else "\n"

    # -- spec_version -------------------------------------------------------
    # Replace the line content up to (but not including) the line-ending
    # characters, so the original line ending is preserved.
    new_text, count = re.subn(
        r"^spec_version\s*:[^\r\n]*",
        "spec_version: " + json.dumps(spec_version),
        text,
        count=1,
        flags=re.MULTILINE,
    )
    if count == 0:
        if not new_text.endswith("\n"):
            new_text = new_text + nl
        new_text = new_text + "spec_version: " + json.dumps(spec_version) + nl

    # -- migrate.auto -------------------------------------------------------
    header = re.search(
        r"^migrate[ \t]*:[ \t]*(#[^\r\n]*)?(\r?\n|$)",
        new_text,
        flags=re.MULTILINE,
    )
    if "migrate" not in before:
        if not new_text.endswith("\n"):
            new_text = new_text + nl
        new_text = new_text + "migrate:" + nl + "  auto: false" + nl
    elif header is None or not isinstance(before.get("migrate"), dict):
        # A flow-form or commented-out migrate section cannot be edited
        # line by line without risking other keys.
        raise BuildError(
            "the migrate section of config.yaml is not in block form; "
            "edit it by hand"
        )
    else:
        # Block-form mapping: the block is the run of lines after the
        # header line that are blank or indented.
        lines = new_text.splitlines(keepends=True)
        # Find the header line's index in new_text by its span.
        header_start = header.start()
        header_idx = new_text.count("\n", 0, header_start)
        auto_re = re.compile(r"^([ \t]+)auto[ \t]*:[^\r\n]*")
        auto_idx = None
        for i in range(header_idx + 1, len(lines)):
            line = lines[i]
            content = line.rstrip("\r\n")
            if content and not content.startswith((" ", "\t")):
                break
            if auto_re.match(content):
                auto_idx = i
                break
        if auto_idx is not None:
            # Keep the line's own ending when replacing its text.
            ending = lines[auto_idx][len(lines[auto_idx].rstrip("\r\n")) :]
            lines[auto_idx] = (
                auto_re.match(lines[auto_idx].rstrip("\r\n")).group(1)
                + "auto: false"
                + ending
            )
        else:
            lines.insert(header_idx + 1, "  auto: false" + nl)
        new_text = "".join(lines)

    # -- Check --------------------------------------------------------------
    after = load_bounded(new_text)
    if not isinstance(after, dict):
        raise BuildError("config.yaml does not contain a YAML mapping")
    if after.get("spec_version") != spec_version:
        raise BuildError(
            "editing config.yaml changed keys other than spec_version "
            "and migrate.auto"
        )
    if not isinstance(after.get("migrate"), dict):
        raise BuildError(
            "editing config.yaml changed keys other than spec_version "
            "and migrate.auto"
        )
    if after["migrate"].get("auto") is not False:
        raise BuildError(
            "editing config.yaml changed keys other than spec_version "
            "and migrate.auto"
        )

    # Compare the mappings ignoring the two edited keys.  The migrate key
    # is dropped entirely when its remaining mapping is empty on both
    # sides, so adding a fresh migrate section counts as no other change.
    def _strip(mapping: dict) -> dict:
        out = {k: v for k, v in mapping.items() if k != "spec_version"}
        migrate = out.get("migrate")
        if isinstance(migrate, dict):
            rest = {k: v for k, v in migrate.items() if k != "auto"}
            if rest:
                out["migrate"] = rest
            else:
                out.pop("migrate", None)
        return out

    if _strip(before) != _strip(after):
        raise BuildError(
            "editing config.yaml changed keys other than spec_version "
            "and migrate.auto"
        )

    return new_text


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RevertTree:
    """The result of a successful revert build.

    Attributes
    ----------
    built:
        The worktree metadata, as for a migration build.
    moves:
        Old folder-relative path to new path under ``archive/`` for each
        deprecated memory the revert moved.
    removed:
        Folder-relative POSIX paths of the generated ``index.md`` files the
        revert deleted, sorted.
    pairs:
        ``(path in the base tree, path in the new tree)`` for every memory
        file, archived or live.
    converted:
        How many memory files were rewritten to 1.0 form.
    moved:
        How many deprecated memories were moved into ``archive/``.
    links_restored:
        How many link-mapping hunks were put back.
    links_unrestored:
        How many link-mapping hunks could not be put back.
    links_before:
        ``(path, kind, target, reason)`` of each link failure the folder
        already had before the revert.  A link broken before the revert must
        not make the revert impossible: only links the revert broke count.
    archived_uids:
        The uids of the memories that sat in ``.archive/`` before the revert.
        A ``mem:`` link to one of them is what the migration turned into plain
        text, so restoring it is not a broken link.
    """

    built: BuiltTree
    moves: dict[str, str]
    removed: tuple[str, ...]
    pairs: tuple[tuple[str, str], ...]
    converted: int
    moved: int
    links_restored: int
    links_unrestored: int
    links_before: frozenset[tuple[str, str, str, str]] = frozenset()
    archived_uids: frozenset[str] = frozenset()


def _walk_md(root: Path) -> list[str]:
    """Return every ``.md`` path under *root*, folder-relative POSIX, sorted.

    The suffix is compared casefolded.  Dot-prefixed directories are tool
    state, not content, and are pruned, except ``.archive``: its members
    move back to ``archive/``, so they must be seen.  Symbolic links are
    never followed or listed.
    """
    results: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        kept: list[str] = []
        for d in dirnames:
            if os.path.islink(os.path.join(dirpath, d)):
                continue
            if d.startswith(".") and d != ".archive":
                continue
            kept.append(d)
        dirnames[:] = kept
        for fn in sorted(filenames):
            abspath = os.path.join(dirpath, fn)
            if os.path.islink(abspath):
                continue
            if not fn.casefold().endswith(".md"):
                continue
            results.append(
                os.path.relpath(abspath, root).replace(os.sep, "/")
            )
    return results


def _is_memory_fm(fm: dict) -> bool:
    """True when the frontmatter projects to a memory with name and type."""
    if not fm:
        return False
    values = read_memory(fm).values
    return isinstance(values.get("name"), str) and isinstance(
        values.get("type"), str
    )


def _render_1x_memory_md(folder: Path) -> str:
    """The MEMORY.md the 1.x generator writes for *folder*.

    *folder* already carries the 1.x ``spec_version``, so the generator applies
    no index ceiling: it lists every live memory, as it did before the
    migration, restricted and privileged ones included.  A memory the
    generator refuses is left out, as the generator leaves it out; the 1.x
    audit then reports it.
    """
    # Imported here: the generator's module pulls in the write path, which the
    # rest of this module does not need.
    from memforge.cli.index_gen import discover_index_files, render

    files = [mf for mf in discover_index_files(folder) if mf.refusal is None]
    return render(folder, files, None, None, None)


def _load_link_mapping(
    folder: Path, now: float
) -> tuple[str, dict[str, list[dict]]]:
    """Return ``(base, files)`` of the migration's link mapping, or ``("", {})``.

    ``base`` is the pre-migration commit the mapping names (``""`` when it is
    missing or is not a commit id) and ``files`` maps a file to its recorded
    hunks.  The mapping is only honored while the migration's keep window
    lasts, only when it sits at its own path (no link redirects the read), and
    only when it fits the read bound.  Anything unexpected, including a file
    over the read bound or text that does not parse, degrades to ``("", {})``:
    without a mapping the revert simply leaves links as they are.
    """
    if not _is_own_path(folder, ".memforge", "migration-2.0-links.json"):
        return ("", {})
    path = folder / LINKS_PATH
    if not os.path.isfile(path) or os.path.islink(path):
        return ("", {})
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return ("", {})
    if not 0 <= now - mtime < LINKS_KEEP_SECONDS:
        return ("", {})
    try:
        with open(path, "rb") as f:
            raw = f.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            return ("", {})
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return ("", {})
    if not isinstance(data, dict):
        return ("", {})
    if data.get("version") != 1 or not isinstance(data.get("files"), dict):
        return ("", {})
    base = data.get("base")
    if not isinstance(base, str) or not _COMMIT_ID_RE.fullmatch(base):
        base = ""
    files = data["files"]
    return (
        base,
        {
            k: v
            for k, v in files.items()
            if isinstance(k, str) and isinstance(v, list)
        },
    )


def _expected_hunks(
    base_text: str,
    relpath: str,
    base_files: frozenset[str],
    archived_paths: dict[str, str],
) -> list[dict]:
    """The hunks the migration recorded for the pre-migration file *base_text*.

    The migration rewrote links into the archive with
    :func:`convert_archive_links` and cut the body difference into hunks with
    ``difflib``; this repeats both on the pre-migration text.  *base_files* is
    every file of the folder then (folder-relative POSIX paths) and
    *archived_paths* maps the uid of each archived memory to its ``archive/``
    path.
    """
    old_fm, old_body = frontmatter.parse(base_text)
    converted = convert_archive_links(
        base_text, relpath, base_files, archived_paths
    ).text
    _, new_body = frontmatter.parse(converted)
    old_lines = (old_body if old_fm else base_text).splitlines(keepends=True)
    new_lines = (new_body if old_fm else converted).splitlines(keepends=True)
    ops = difflib.SequenceMatcher(
        None, old_lines, new_lines, autojunk=False
    ).get_opcodes()
    return [
        {"op": tag, "old": old_lines[i1:i2], "new": new_lines[j1:j2]}
        for tag, i1, i2, j1, j2 in ops
        if tag != "equal"
    ]


def _hunks_were_recorded(
    hunks: list[dict],
    base_text: str,
    relpath: str,
    base_files: frozenset[str],
    archived_paths: dict[str, str],
) -> bool:
    """True when every hunk is one the migration itself recorded.

    The mapping file is written outside git, so anyone who can write the
    folder can edit it.  Each hunk must equal a hunk the migration's own
    rewrite makes of the pre-migration file (:func:`_expected_hunks`): the
    ``old`` lines are real lines of that file, and the ``new`` lines are what
    the rewrite turned them into, so a restored link can only be one the
    migration took out.
    """
    expected = _expected_hunks(base_text, relpath, base_files, archived_paths)
    return all(hunk in expected for hunk in hunks)


def _pre_migration_text(
    git: str, top: Path, commit: str, rel: str, relpath: str
) -> str | None:
    """The text of *relpath* in the pre-migration *commit*, or None."""
    try:
        return _read_git(
            git, top, "show", f"{commit}:{_repo_path(rel, relpath)}"
        )
    except BuildError:
        return None


def _pre_migration_files(
    git: str, top: Path, commit: str, rel: str
) -> frozenset[str] | None:
    """The files of the folder at the pre-migration *commit*, or None.

    Folder-relative POSIX paths, any extension, without the paths the
    migration's own file walk skips (those under a dot-prefixed folder).
    """
    tree = commit if rel == "." else f"{commit}:{rel}"
    try:
        out = _git(
            git, top, "ls-tree", "-r", "--name-only", "-z", tree
        ).stdout
    except BuildError:
        return None
    names = (
        chunk.decode("utf-8", errors="replace") for chunk in out.split(b"\0")
    )
    return frozenset(
        name
        for name in names
        if name and not any(
            part.startswith(".") for part in name.split("/")[:-1]
        )
    )


def _config_status(git: str, top: Path, rel: str) -> str:
    """The stripped ``git status`` of the folder's config file, or ``""``.

    *rel* is the folder's path relative to the repository top (``"."`` at the
    top).  Anything but the empty string means the config has uncommitted
    changes, and the revert refuses to build on it.
    """
    if rel == ".":
        config_pathspec = ".memforge/config.yaml"
    else:
        config_pathspec = f"{rel}/.memforge/config.yaml"
    # Not `git status`: the plan runs under --dry-run, and status would run the
    # clean filter the repository's own config names.
    try:
        return ", ".join(sorted(changed_paths(git, top, config_pathspec, ignored=True)))
    except WorktreeStateError as exc:
        raise BuildError(str(exc)) from None


@contextlib.contextmanager
def build_revert(
    folder: Path, *, links_folder: Path | None = None
) -> Iterator[RevertTree]:
    """Build the reverted 1.x tree in a separate git worktree.

    Yields a :class:`RevertTree` describing the staged result.  On exit
    (normal or exception) the worktree and the temp directory are removed.
    The folder's working tree is never modified.

    Parameters
    ----------
    folder:
        Path to a MemForge 2.0 memory folder.
    links_folder:
        Where the link mapping is read from; *folder* when None.  The plan
        rehearses in a copy of the repository, which does not hold the
        mapping (it is never committed).

    Yields
    ------
    RevertTree
        The staged revert metadata.

    Raises
    ------
    RevertRefused
        One of the revert refusal codes, checked before anything is created.
    BuildError
        A git or I/O operation failed.
    """
    git: str | None = None
    top: Path | None = None
    wt: str | None = None
    tmp_dir: str | None = None
    exc_info: tuple | None = None

    try:
        # -- Refusal checks (before anything is created) ---------------------

        # not_2_0; a FolderFormatError propagates untouched.
        if folder_format(folder) != "2.0":
            raise RevertRefused("not_2_0", f"{folder} is not a 2.0 folder")

        # no_git_repository
        git = find_program_outside("git", folder)
        if git is None:
            raise RevertRefused(
                "no_git_repository",
                "git program not found or inside the folder",
            )
        top = _repo_toplevel(git, folder)
        if top is None:
            raise RevertRefused(
                "no_git_repository",
                "folder is not inside a git repository",
            )

        # no_commit
        try:
            _git(git, top, "rev-parse", "--verify", "-q", "HEAD^{commit}")
        except BuildError as exc:
            raise RevertRefused(
                "no_commit", "repository has no commits"
            ) from exc

        folder_rel = _folder_rel(folder, top)
        rel = folder_rel
        folder_real = os.path.realpath(folder)
        top_real = os.path.realpath(top)

        # dirty_config
        status = _config_status(git, top, rel)
        if status:
            raise RevertRefused(
                "dirty_config",
                f"config.yaml has uncommitted changes: {status[:200]}",
            )

        # archive_target_exists: the rename target of .archive/ must be free,
        # both in the working tree and in the HEAD commit.
        if rel == ".":
            archive_pathspec = "archive"
        else:
            archive_pathspec = f"{rel}/archive"
        if os.path.lexists(os.path.join(folder_real, "archive")):
            raise RevertRefused(
                "archive_target_exists", "archive exists in the working tree"
            )
        if _read_git(
            git, top, "ls-tree", "--name-only", "HEAD", "--", archive_pathspec
        ).strip():
            raise RevertRefused(
                "archive_target_exists", "archive exists in the HEAD commit"
            )

        head = _read_git(git, top, "rev-parse", "HEAD").strip()

        # -- Temp dir and worktree -------------------------------------------

        # The temp dir must sit outside the folder and its repository, both
        # before and after creation: a resolved TMPDIR could still land
        # inside one of them.
        system_tmp = os.path.realpath(tempfile.gettempdir())
        if _is_within(system_tmp, folder_real) or _is_within(
            system_tmp, top_real
        ):
            raise BuildError(
                "temporary directory is inside the folder or its "
                "repository; set TMPDIR elsewhere"
            )

        tmp_dir = tempfile.mkdtemp(prefix="memforge-revert-")
        tmp_real = os.path.realpath(tmp_dir)
        if _is_within(tmp_real, folder_real) or _is_within(tmp_real, top_real):
            raise BuildError(
                "temporary directory is inside the folder or its "
                "repository; set TMPDIR elsewhere"
            )

        wt = os.path.join(tmp_dir, "wt")
        _git(git, top, "worktree", "add", "--detach", wt, head)
        if rel == ".":
            built = Path(wt)
        else:
            built = Path(wt) / rel

        # -- Collect files ----------------------------------------------------

        files = _walk_md(built)
        # The folder's own broken links are remembered as they are now: the
        # verification after the commit must blame only links this revert
        # broke, not ones it inherited.
        try:
            links_before = frozenset(
                (f.path, f.kind, f.target, f.reason) for f in check_links(built)
            )
        except OSError:
            links_before = frozenset()
        # The mapping lives in the real folder; the worktree only holds the
        # committed tree, which never contains it.
        link_base, mapping = _load_link_mapping(
            folder if links_folder is None else links_folder, time.time()
        )
        # The mapping is trusted only when it names the commit the migration
        # tagged: the file is not committed and anyone who can write the
        # folder can edit it.
        try:
            pre_commit = _read_git(
                git, top, "rev-parse", "--verify", "-q", f"{PRE_TAG}^{{commit}}"
            ).strip()
        except BuildError:
            pre_commit = ""
        mapping_trusted = bool(link_base) and link_base == pre_commit

        removed: list[str] = []
        moves: dict[str, str] = {}
        pairs: list[tuple[str, str]] = []
        converted = 0
        staged_texts: dict[str, tuple[str, str]] = {}
        originals: dict[str, str] = {}
        taken: set[str] = set()
        archived_paths: dict[str, str] = {}

        for relpath in files:
            is_arch = relpath.startswith(".archive/")
            try:
                text = read_text_no_follow(built / relpath, root=built)
            except (OSError, UnicodeDecodeError) as exc:
                raise RevertRefused("unreadable_file", relpath) from exc
            fm, _ = frontmatter.parse(text)

            # A generated index.md is deleted: a 1.x folder must not hold
            # it, because index.md is a reserved name for re-migration.
            # A file of that name the user wrote must survive: only the
            # generator's own indexes may be deleted.
            if not is_arch and os.path.basename(relpath).casefold() == "index.md":
                if not _is_generated_index(fm):
                    raise RevertRefused(
                        "foreign_index",
                        "an index.md that MemForge did not generate is in "
                        "the folder; move it away and run the revert again",
                    )
                removed.append(relpath)
                continue

            # Not a memory under .archive: git renames it with the folder,
            # so nothing is written for it here.
            if is_arch and not _is_memory_fm(fm):
                continue

            if _is_memory_fm(fm):
                if is_arch:
                    arch_uid = read_memory(fm).values.get("uid")
                    if isinstance(arch_uid, str) and arch_uid:
                        archived_paths[arch_uid] = "archive/" + relpath[
                            len(".archive/") :
                        ]
                new_text, did = convert_memory_text(text)
                if is_arch:
                    dest = "archive/" + relpath[len(".archive/"):]
                else:
                    dest = relpath
                if not is_arch and is_deprecated_memory(fm):
                    dest = "archive/" + relpath
                    moves[relpath] = dest
                if dest in taken:
                    # An archived memory renamed to the same place would
                    # silently overwrite another memory.
                    raise RevertRefused("archive_collision", dest)
                taken.add(dest)
                pairs.append((relpath, dest))
                if did:
                    converted += 1
                # An archived memory that did not need conversion is left
                # to the rename; there is nothing to write.
                if not is_arch or did:
                    staged_texts[relpath] = (new_text, dest)
                    originals[relpath] = text
            else:
                staged_texts[relpath] = (text, relpath)
                originals[relpath] = text

        # -- Link restoration and retargeting (live files only) ---------------

        # The archive listing is computed once: it is the same for every
        # live file whose links are restored.
        archive_listing = _archive_listing(built, moves)
        links_restored = 0
        links_unrestored = 0
        base_files = (
            _pre_migration_files(git, top, link_base, rel)
            if mapping_trusted
            else None
        )
        for relpath in files:
            if relpath.startswith(".archive/"):
                continue
            if relpath not in mapping or relpath not in staged_texts:
                continue
            new_text, dest = staged_texts[relpath]
            base_text = (
                _pre_migration_text(git, top, link_base, rel, relpath)
                if mapping_trusted
                else None
            )
            if (
                base_text is None
                or base_files is None
                or not _hunks_were_recorded(
                    mapping[relpath], base_text, relpath, base_files, archived_paths
                )
            ):
                links_unrestored += len(mapping[relpath])
                continue
            _, body = frontmatter.parse(new_text)
            # The body must still be the text's tail, or the frontmatter
            # boundary cannot be located reliably.
            if new_text.endswith(body):
                restored_body, ok, bad = restore_links(
                    body,
                    mapping[relpath],
                    posixpath.dirname(relpath),
                    archive_listing,
                )
                new_text = new_text[: len(new_text) - len(body)] + restored_body
                links_restored += ok
                links_unrestored += bad
            else:
                links_unrestored += len(mapping[relpath])
            staged_texts[relpath] = (new_text, dest)

        if moves:
            for relpath, (new_text, dest) in list(staged_texts.items()):
                # A moved memory's own body keeps its text; only files that
                # stay behind are touched: a MEMORY.md drops the pointer
                # lines of the memories that moved into the archive, and
                # every other file has its links retargeted.
                if relpath in moves or relpath.startswith(".archive/"):
                    continue
                if posixpath.basename(relpath) == "MEMORY.md":
                    new_text, _ = drop_pointer_lines(new_text, relpath, moves)
                else:
                    new_text, _ = retarget_links(new_text, relpath, moves)
                staged_texts[relpath] = (new_text, dest)

        # -- Write -------------------------------------------------------------

        written: list[str] = []

        # (a) Rename .archive back to archive first, so the staged writes
        # below land in the renamed folder and the deprecated memories
        # written to archive/ join it.
        archive_renamed = False
        dot_archive = built / ".archive"
        if os.path.isdir(dot_archive) and not os.path.islink(dot_archive):
            if rel == ".":
                archive_src = ".archive"
                archive_dst = "archive"
            else:
                archive_src = f"{rel}/.archive"
                archive_dst = f"{rel}/archive"
            _git(git, wt, "mv", "--", archive_src, archive_dst)
            archive_renamed = True

        # (b) Staged texts.  A destination that differs from the source is a
        # move: write the new location, then drop the old file.
        for old, (new_text, dest) in staged_texts.items():
            if new_text == originals[old] and dest == old:
                continue
            _write_inside(built, dest, new_text)
            written.append(dest)
            if dest != old:
                old_path = built / old
                # An archived source may already be gone: the rename in
                # step (a) moved it, so only a still-present file is removed.
                if not os.path.islink(old_path) and os.path.lexists(old_path):
                    os.remove(old_path)

        # (c) Generated index.md files.
        for relpath in removed:
            target = built / relpath
            if not os.path.islink(target) and os.path.lexists(target):
                os.remove(target)

        # (d) Config: put back the pre-migration spec_version.
        try:
            cfg_text = read_text_no_follow(
                built / ".memforge" / "config.yaml", root=built
            )
        except (OSError, UnicodeDecodeError) as exc:
            raise RevertRefused(
                "unreadable_file", ".memforge/config.yaml"
            ) from exc
        if rel == ".":
            cfg_path_in_repo = ".memforge/config.yaml"
        else:
            cfg_path_in_repo = f"{rel}/.memforge/config.yaml"
        pre = None
        try:
            pre = _read_git(git, top, "show", f"{PRE_TAG}:{cfg_path_in_repo}")
        except BuildError:
            pre = None
        new_cfg = edit_config_for_revert(cfg_text, pre_migration_spec_version(pre))
        _write_inside(built, ".memforge/config.yaml", new_cfg)
        written.append(".memforge/config.yaml")

        # (e) MEMORY.md, rebuilt as the 1.x generator writes it for the
        # reverted tree.  The 2.0 file leaves out the memories above the
        # index ceiling, which a 1.x folder must list, and it can name
        # memories the revert moved into archive/.
        _write_inside(built, "MEMORY.md", _render_1x_memory_md(built))

        # -- Stage ---------------------------------------------------------

        stage_pathspec = "." if rel == "." else rel
        _git(git, wt, "add", "-A", "--", stage_pathspec)

        # MEMORY.md counts as written only when git sees a change once it is
        # staged: line-ending handling can store the rebuilt file byte for byte
        # as the commit holds it, and listing such a file would fail the
        # "written but not staged" check.
        md_changed = _git(
            git,
            wt,
            "diff",
            "--cached",
            "--name-only",
            "-z",
            head,
            "--",
            _repo_path(rel, "MEMORY.md"),
        ).stdout.strip(b"\0")
        if md_changed:
            if "MEMORY.md" not in written:
                written.append("MEMORY.md")
        elif "MEMORY.md" in written:
            written.remove("MEMORY.md")

        # -- Yield result --------------------------------------------------

        yield RevertTree(
            built=BuiltTree(
                worktree=Path(wt),
                folder=built,
                rel=rel,
                repo_top=top,
                base_commit=head,
                written=tuple(sorted(written)),
                archive_moved=archive_renamed,
            ),
            moves=moves,
            removed=tuple(sorted(removed)),
            pairs=tuple(pairs),
            converted=converted,
            moved=len(moves),
            links_restored=links_restored,
            links_unrestored=links_unrestored,
            links_before=links_before,
            archived_uids=frozenset(archived_paths),
        )

    except BaseException as exc:
        exc_info = (
            type(exc),
            exc,
            exc.__traceback__ if hasattr(exc, "__traceback__") else None,
        )
        raise

    finally:
        # The four names are set only after the refusal checks; when an
        # early refusal raised, nothing exists to clean up.
        if git is not None and top is not None and wt is not None and tmp_dir is not None:
            messages = _remove_worktree(git, top, wt, tmp_dir)
            if messages and exc_info is None:
                raise BuildError("; ".join(messages))


# ---------------------------------------------------------------------------
# Commit, verify, swap
# ---------------------------------------------------------------------------


def _repo_path(rel: str, p: str) -> str:
    """Return the repo-relative POSIX path of the folder-relative path *p*.

    *rel* is the folder's path relative to the repository top (``"."`` when
    the folder sits at the top).
    """
    if rel == ".":
        return p
    return rel + "/" + p


def _walk_no_links(root: Path) -> list[str]:
    """Every file under *root*, as POSIX paths relative to it, sorted.

    Symbolic links are never followed; a link itself is still listed, so a
    rename the commit records is covered by the allowed set.
    """
    results: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for fn in sorted(filenames):
            abspath = os.path.join(dirpath, fn)
            results.append(
                os.path.relpath(abspath, root).replace(os.sep, "/")
            )
    return sorted(results)


def _allowed_paths(tree: RevertTree) -> frozenset[str]:
    """The repo-relative POSIX paths the revert commit may touch.

    Every written path, every deleted old location of a moved memory, every
    removed generated index, and, when ``.archive`` was renamed back, every
    file under the archive as both its old and its new location: the rename
    shows in the commit as a delete plus an add.
    """
    built = tree.built
    allowed: set[str] = set()
    for p in built.written:
        allowed.add(_repo_path(built.rel, p))
    for old in tree.moves:
        allowed.add(_repo_path(built.rel, old))
    for p in tree.removed:
        allowed.add(_repo_path(built.rel, p))
    archive_dir = built.folder / "archive"
    if os.path.isdir(archive_dir) and not os.path.islink(archive_dir):
        for x in _walk_no_links(archive_dir):
            allowed.add(_repo_path(built.rel, "archive/" + x))
            allowed.add(_repo_path(built.rel, ".archive/" + x))
    return frozenset(allowed)


def _commit_revert(tree: RevertTree, git: str) -> tuple[str | None, list[str]]:
    """Commit the revert worktree as ``memforge: migrate 1.x``.

    Returns ``(sha, problem_codes)``; the sha is ``None`` when any problem
    was found, and the commit is not attempted while a pre-commit problem
    exists.  The repository's own config and hooks run: no ``-c``, no
    ``-S``, no ``--no-verify``, no ``--allow-empty``.  The codes are stable
    strings; the paths behind them are in the failure records, not here.
    """
    built = tree.built
    wt = built.worktree
    codes: list[str] = []

    # -- Step 1: the worktree must hold nothing but the staged revert -------
    try:
        status = _git(
            git,
            wt,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            # --no-renames so every record is "XY path" and a rename shows
            # as a delete plus an add.
            "--no-renames",
        ).stdout
    except BuildError:
        return (None, ["git_error"])
    for record in status.split(b"\0"):
        if len(record) < 4:
            continue
        if record[:2] == b"??" or record[1:2] != b" ":
            codes.append("worktree_not_staged")

    # -- Step 2: only the revert's own paths may be staged, and all of them -
    try:
        diff = _git(
            git,
            wt,
            "diff",
            "--cached",
            "--name-only",
            "-z",
            "--no-renames",
            built.base_commit,
        ).stdout
    except BuildError:
        return (None, ["git_error"])
    staged = [
        chunk.decode("utf-8", errors="replace")
        for chunk in diff.split(b"\0")
        if chunk
    ]
    allowed = _allowed_paths(tree)
    for path in staged:
        if path not in allowed:
            codes.append("unexpected_staged_path")
    for p in built.written:
        if _repo_path(built.rel, p) not in staged:
            codes.append("written_not_staged")

    if codes:
        return (None, codes)

    # -- Step 3: write the tree, then commit --------------------------------
    try:
        tree_before = _read_git(git, wt, "write-tree").strip()
    except BuildError:
        codes.append("commit_failed")
        return (None, codes)
    try:
        _git(git, wt, "commit", "-m", REVERT_COMMIT_MESSAGE, signing=True)
    except BuildError:
        codes.append("commit_failed")
        return (None, codes)

    # -- Step 4: post-checks -------------------------------------------------
    try:
        sha = _read_git(git, wt, "rev-parse", "HEAD").strip()
    except BuildError:
        # The commit object cannot be read back; its effect is unproven.
        codes.append("commit_failed")
        return (None, codes)
    try:
        parent = _read_git(git, wt, "rev-parse", "HEAD^1").strip()
    except BuildError:
        parent = ""
    if parent != built.base_commit:
        codes.append("commit_unexpected_parent")
    try:
        head_tree = _read_git(git, wt, "rev-parse", "HEAD^{tree}").strip()
    except BuildError:
        head_tree = ""
    if head_tree != tree_before:
        codes.append("commit_tree_mismatch")
    try:
        changed = _git(
            git,
            wt,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "--no-renames",
            "-z",
            "HEAD",
        ).stdout
    except BuildError:
        changed = b""
    for chunk in changed.split(b"\0"):
        path = chunk.decode("utf-8", errors="replace")
        if path and path not in allowed:
            codes.append("commit_unexpected_path")
    try:
        post = _git(
            git,
            wt,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--no-renames",
        ).stdout
    except BuildError:
        post = b""
    # A clean worktree prints nothing; anything here means a hook or a
    # later process changed the worktree behind the commit's back.
    for chunk in post.split(b"\0"):
        if chunk:
            codes.append("commit_worktree_mismatch")

    if codes:
        return (None, codes)
    return (sha, [])


def _verify_revert(tree: RevertTree, git: str) -> list[str]:
    """Verify the committed 1.x tree in the worktree.

    Returns the sorted unique failure codes.  No code names a memory: a
    code never leaks a memory's path or name, and the full detail lives in
    the failure records.  The 1.x audit runs last, after the commit: it is
    the check that recognizes the ``memforge: migrate 1.x`` prefix, so it
    can only pass on a committed tree.
    """
    built = tree.built
    rel = built.rel
    codes: set[str] = set()

    if folder_format(built.folder) != "1.x":
        codes.add("format_not_1x")

    # The revert must have left migration off, or the folder would migrate
    # itself back on the next automatic run.
    try:
        cfg_text = read_text_no_follow(
            built.folder / ".memforge" / "config.yaml", root=built.folder
        )
        cfg = load_bounded(cfg_text)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        cfg = None
    migrate_section = cfg.get("migrate") if isinstance(cfg, dict) else None
    if not isinstance(migrate_section, dict) or migrate_section.get(
        "auto"
    ) is not False:
        codes.add("auto_not_false")

    # Each memory in the new tree must carry the old tree's meaning.
    for old, new in tree.pairs:
        try:
            old_text = _read_git(
                git, built.repo_top, "show", f"{built.base_commit}:{_repo_path(rel, old)}"
            )
            new_text = read_text_no_follow(built.folder / new, root=built.folder)
        except (OSError, UnicodeDecodeError, BuildError):
            codes.add("missing_memory")
            continue
        ofm, _ = frontmatter.parse(old_text)
        nfm, _ = frontmatter.parse(new_text)
        if is_2_0_form(nfm):
            codes.add("still_2_0_form")
        if not values_equal_by_meaning(ofm, nfm):
            codes.add("value_changed")
        elif read_memory(ofm).values.get("uid") != read_memory(nfm).values.get(
            "uid"
        ):
            codes.add("value_changed")

    # Every memory file must have survived the conversion.
    memories = 0
    for relpath in _walk_md(built.folder):
        try:
            text = read_text_no_follow(
                built.folder / relpath, root=built.folder
            )
        except (OSError, UnicodeDecodeError):
            continue
        fm, _ = frontmatter.parse(text)
        if _is_memory_fm(fm):
            memories += 1
    if memories != len(tree.pairs):
        codes.add("memory_count")

    # The archive rename, deprecated placement and reserved names.
    if os.path.lexists(built.folder / ".archive"):
        codes.add("archive_not_renamed")
    for relpath in _walk_md(built.folder):
        if relpath.startswith("archive/"):
            continue
        try:
            text = read_text_no_follow(
                built.folder / relpath, root=built.folder
            )
        except (OSError, UnicodeDecodeError):
            continue
        fm, _ = frontmatter.parse(text)
        if _is_memory_fm(fm) and is_deprecated_memory(fm):
            codes.add("deprecated_live")
        if os.path.basename(relpath).casefold() == "index.md":
            codes.add("index_left")

    # A link is a failure only when the revert broke it: a link that was
    # already broken before the revert is the folder's own state, and a
    # target that names a moved memory is what the retargeting wrote.
    moved_basenames: set[str] = set()
    for new in tree.moves.values():
        base = posixpath.basename(new)
        moved_basenames.add(base)
        moved_basenames.add(posixpath.splitext(base)[0])
    try:
        failures = check_links(built.folder)
    except OSError:
        codes.add("broken_link")
    else:
        for failure in failures:
            key = (failure.path, failure.kind, failure.target, failure.reason)
            if key in tree.links_before:
                continue
            if failure.reason == "archived":
                continue
            mem_uid = re.fullmatch(r"mem:([A-Za-z0-9_\-]+)", failure.target)
            if (
                failure.kind == "mem"
                and failure.reason == "unknown_uid"
                and mem_uid is not None
                and mem_uid.group(1) in tree.archived_uids
            ):
                continue
            target = urllib.parse.unquote(failure.target)
            if posixpath.basename(target) in moved_basenames:
                continue
            codes.add("broken_link")

    # The 1.x audit, including the history check that recognizes the
    # revert commit prefix.  It runs after the commit, on the committed
    # tree, which is the verification the spec asks for.
    blockers = audit_blockers_1x(built.folder, load_config(built.folder))
    if blockers:
        codes.add("audit_blocker")

    return sorted(codes)


def _record_revert(folder: Path) -> tuple[str, ...]:
    """Remove the migration's local bookkeeping after a successful swap.

    The summary, the link mapping and the state file describe a migration
    that no longer exists; leaving them would make the next plan or revert
    read stale records.  Each is removed only at its own path, only when it
    is a regular file, and a failure to remove any of them is reported once.
    """
    warnings: list[str] = []
    for path in (SUMMARY_PATH, LINKS_PATH, STATE_PATH):
        name = path.split("/")[-1]
        if not _is_own_path(folder, ".memforge", name):
            continue
        target = folder / path
        if not os.path.lexists(target) or os.path.isdir(target):
            continue
        try:
            os.remove(target)
        except OSError:
            # One code for the whole bookkeeping, however many failed.
            if "records_not_removed" not in warnings:
                warnings.append("records_not_removed")
    return tuple(warnings)


def revert(folder: Path) -> Outcome:
    """Revert *folder* from 2.0 back to 1.x (build, commit, verify, swap).

    Returns an :class:`Outcome`, the same type the migration returns, so a
    caller reports both directions the same way.  The only exceptions that
    escape are ``KeyboardInterrupt`` and ``SystemExit``.
    """
    git = find_program_outside("git", folder)
    if git is None:
        return Outcome(False, "no_git_repository", "")

    outcome: Outcome | None = None
    try:
        with build_revert(folder) as tree:
            sha, problems = _commit_revert(tree, git)
            if sha is None:
                # Sorted unique codes, at most five: the notice stays one
                # line and the full list is in the failure records.
                outcome = Outcome(
                    False,
                    "commit_failed",
                    ", ".join(sorted(set(problems))[:5]),
                    attempted=True,
                )
            else:
                failures = _verify_revert(tree, git)
                if failures:
                    outcome = Outcome(
                        False,
                        "verify_failed",
                        ", ".join(failures[:5]),
                        commit=sha,
                        attempted=True,
                    )
                else:
                    sw = swap(tree.built, sha, folder, git)
                    if not sw.ok:
                        outcome = Outcome(
                            False,
                            sw.code,
                            sw.detail,
                            commit=sha,
                            attempted=True,
                        )
                    else:
                        warnings = _record_revert(folder) + (
                            (sw.code,) if sw.code else ()
                        )
                        detail = (
                            f"memories converted: {tree.converted}; "
                            f"deprecated moved: {tree.moved}; "
                            f"links restored: {tree.links_restored}; "
                            f"links left as text: {tree.links_unrestored}"
                        )
                        outcome = Outcome(
                            True,
                            "",
                            detail,
                            commit=sha,
                            kept_newer=sw.kept_newer,
                            warnings=warnings,
                            attempted=True,
                        )
    except RevertRefused as exc:
        # Refused before anything was changed, so the folder is untouched.
        return Outcome(False, exc.code, str(exc)[:200])
    except FolderFormatError as exc:
        return Outcome(False, "bad_spec_version", str(exc)[:200])
    except BuildError as exc:
        if outcome is not None and outcome.ok:
            # The swap succeeded; only the worktree cleanup failed, which
            # the user must know about but which does not undo the revert.
            return dataclasses.replace(
                outcome, warnings=outcome.warnings + ("cleanup_failed",)
            )
        return Outcome(False, "build_error", str(exc)[:200], attempted=True)
    if outcome is None:
        # Unreachable in practice: the with-block either yields an outcome
        # or raises.  Guarded so the return type stays honest.
        return Outcome(False, "build_error", "the build produced no result", attempted=True)
    return outcome


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


def _remove_tree(path: str) -> None:
    """Delete *path*, read-only object files included (git writes them so)."""
    for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
        for name in filenames:
            target = os.path.join(dirpath, name)
            if not os.path.islink(target):
                try:
                    os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
    shutil.rmtree(path, ignore_errors=True)


def _git_setting(git: str, top: Path, key: str, fallback: str) -> str:
    """The effective value of git setting *key* in *top*, or *fallback*."""
    try:
        value = _read_git(git, top, "config", "--get", key).strip()
    except BuildError:
        value = ""
    return value or fallback


def _rehearse(
    folder: Path, git: str, top: Path
) -> tuple[tuple[Refusal, ...], int | None]:
    """Run the revert up to the swap in a throwaway clone of the repository.

    Returns ``(refusals, links_restored)``: the refusal the real revert would
    end with (empty when it would succeed) and how many link hunks it would
    restore (None when it could not get that far).  The clone lives in the
    system temp folder and is deleted, so the folder, its repository and its
    git metadata are never written, and the plan can still name a failure only
    the build, the commit or the 1.x audit reveals.  The clone takes none of
    the repository's own hooks or local settings except the commit identity.
    """
    result: tuple[tuple[Refusal, ...], int | None] | None = None
    tmp_dir: str | None = None
    try:
        rel = _folder_rel(folder, top)
        system_tmp = os.path.realpath(tempfile.gettempdir())
        if _is_within(system_tmp, os.path.realpath(folder)) or _is_within(
            system_tmp, os.path.realpath(top)
        ):
            raise BuildError(
                "temporary directory is inside the folder or its "
                "repository; set TMPDIR elsewhere"
            )
        tmp_dir = tempfile.mkdtemp(prefix="memforge-revert-plan-")
        clone = Path(tmp_dir) / "clone"
        _git(
            git,
            Path(tmp_dir),
            "clone",
            "--quiet",
            "--no-checkout",
            # --shared makes the clone read the repository's objects through
            # an alternates file instead of linking or copying them, so
            # nothing the clone writes or deletes, file modes included, can
            # reach the repository.
            "--shared",
            "--template=",
            "--",
            str(top),
            str(clone),
            network=True,
        )
        if rel == ".":
            _git(git, clone, "checkout", "--quiet", "--force", "HEAD")
        else:
            _git(git, clone, "checkout", "--quiet", "HEAD", "--", rel)
        for key, fallback in (
            ("user.name", "memforge plan"),
            ("user.email", "plan@example.invalid"),
        ):
            _git(git, clone, "config", key, _git_setting(git, top, key, fallback))
        clone_folder = clone if rel == "." else clone / rel
        with build_revert(clone_folder, links_folder=folder) as tree:
            sha, problems = _commit_revert(tree, git)
            if sha is None:
                result = (
                    (Refusal("commit_failed", ", ".join(sorted(set(problems))[:5])),),
                    None,
                )
            else:
                failures = _verify_revert(tree, git)
                if failures:
                    result = (
                        (Refusal("verify_failed", ", ".join(failures[:5])),),
                        tree.links_restored,
                    )
                else:
                    result = ((), tree.links_restored)
    except RevertRefused as exc:
        result = ((Refusal(exc.code, str(exc)[:200]),), None)
    except FolderFormatError as exc:
        result = ((Refusal("bad_spec_version", str(exc)[:200]),), None)
    except BuildError as exc:
        # A failure while the clone was being removed does not undo a result
        # that was already reached.
        if result is None:
            result = ((Refusal("build_error", str(exc)[:200]),), None)
    finally:
        if tmp_dir is not None:
            _remove_tree(tmp_dir)
    if result is None:
        result = ((Refusal("build_error", "the rehearsal produced no result"),), None)
    return result


@dataclass(frozen=True)
class RevertPlan:
    """The read-only result of planning a revert.

    Attributes
    ----------
    folder:
        The folder that was planned.
    format:
        ``"1.x"``, ``"2.0"``, or ``"unknown"`` when ``spec_version`` does
        not parse.
    refusals:
        Reasons that stop the revert before anything is built.
    memories_to_convert:
        Memory files in 2.0 or mixed form.
    deprecated_to_move:
        Live memories that would move into ``archive/``.
    archive_files:
        Files under ``.archive/``.
    index_files:
        Generated ``index.md`` files that would be removed.
    mapping_links:
        Recorded link text changes that can be restored.
    """

    folder: Path
    format: str
    refusals: tuple[Refusal, ...]
    memories_to_convert: int
    deprecated_to_move: int
    archive_files: int
    index_files: int
    mapping_links: int


def plan_revert(folder: Path) -> RevertPlan:
    """Build the read-only revert plan for *folder*.

    Never writes to the folder or its repository.  The cheap checks come first
    and each returns early with the values known so far; when they all pass,
    the whole revert is rehearsed in a throwaway clone (see :func:`_rehearse`),
    so a refusal only the build, the commit or the 1.x audit reveals shows
    here too.  A folder that cannot be parsed is reported as ``unknown``; a
    1.x folder has nothing to revert, which is a refusal, not an error.
    """
    try:
        fmt = folder_format(folder)
    except FolderFormatError as exc:
        return RevertPlan(
            folder=folder,
            format="unknown",
            refusals=(Refusal("bad_spec_version", str(exc)),),
            memories_to_convert=0,
            deprecated_to_move=0,
            archive_files=0,
            index_files=0,
            mapping_links=0,
        )

    if fmt == "1.x":
        # Nothing to revert: the folder is already in the target form.
        return RevertPlan(
            folder=folder,
            format="1.x",
            refusals=(Refusal("not_2_0", ""),),
            memories_to_convert=0,
            deprecated_to_move=0,
            archive_files=0,
            index_files=0,
            mapping_links=0,
        )

    refusals: list[Refusal] = []
    git = find_program_outside("git", folder)
    top = None
    if git is None:
        refusals.append(
            Refusal(
                "no_git_repository", "git program not found or inside the folder"
            )
        )
    else:
        top = _repo_toplevel(git, folder)
        if top is None:
            refusals.append(
                Refusal(
                    "no_git_repository", "folder is not inside a git repository"
                )
            )
    if git is not None and top is not None:
        try:
            _git(git, top, "rev-parse", "--verify", "-q", "HEAD^{commit}")
        except BuildError:
            refusals.append(Refusal("no_commit", "repository has no commits"))
    if os.path.lexists(os.path.join(os.path.realpath(folder), "archive")):
        # The rename target of .archive/ must be free for the revert to run.
        refusals.append(
            Refusal("archive_target_exists", "archive exists in the working tree")
        )
    if git is not None and top is not None:
        # Same HEAD check build_revert makes: the rename target must be
        # free in the committed tree, not only in the working tree.
        if fmt == "2.0":
            rel = _folder_rel(folder, top)
            archive_pathspec = "archive" if rel == "." else f"{rel}/archive"
            try:
                head_archive = _read_git(
                    git,
                    top,
                    "ls-tree",
                    "--name-only",
                    "HEAD",
                    "--",
                    archive_pathspec,
                ).strip()
            except BuildError:
                # A failed git call is not proof that there is no archive;
                # the plan fails closed and reports the check as refused.
                refusals.append(Refusal("archive_check_failed", ""))
            else:
                if head_archive and all(
                    r.code != "archive_target_exists" for r in refusals
                ):
                    refusals.append(Refusal("archive_target_exists", ""))

    memories_to_convert = 0
    deprecated_to_move = 0
    index_files = 0
    for relpath in _walk_md(folder):
        try:
            text = read_text_no_follow(folder / relpath, root=folder)
        except (OSError, UnicodeDecodeError):
            continue
        fm, _ = frontmatter.parse(text)
        if not relpath.startswith(".archive/"):
            if os.path.basename(relpath).casefold() == "index.md":
                index_files += 1
                if not _is_generated_index(fm):
                    if all(r.code != "foreign_index" for r in refusals):
                        refusals.append(Refusal("foreign_index", ""))
        if not _is_memory_fm(fm):
            continue
        if is_2_0_form(fm):
            memories_to_convert += 1
        if not relpath.startswith(".archive/") and is_deprecated_memory(fm):
            deprecated_to_move += 1

    archive_files = 0
    dot_archive = folder / ".archive"
    if os.path.isdir(dot_archive) and not os.path.islink(dot_archive):
        for _dirpath, _dirnames, filenames in os.walk(
            dot_archive, followlinks=False
        ):
            archive_files += len(filenames)

    mapping_links = sum(
        len(v) for v in _load_link_mapping(folder, time.time())[1].values()
    )

    if git is not None and top is not None and not refusals:
        config_status = _config_status(git, top, _folder_rel(folder, top))
        if config_status:
            refusals.append(
                Refusal(
                    "dirty_config",
                    f"config.yaml has uncommitted changes: {config_status[:200]}",
                )
            )
    if git is not None and top is not None and not refusals:
        rehearsed, restored = _rehearse(folder, git, top)
        refusals.extend(rehearsed)
        if restored is not None:
            mapping_links = restored

    return RevertPlan(
        folder=folder,
        format=fmt,
        refusals=tuple(refusals),
        memories_to_convert=memories_to_convert,
        deprecated_to_move=deprecated_to_move,
        archive_files=archive_files,
        index_files=index_files,
        mapping_links=mapping_links,
    )