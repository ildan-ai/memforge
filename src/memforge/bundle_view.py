"""One shared view of a memory's frontmatter for readers, in either form.

A 1.0-form file (no ``x-memforge-`` key) is returned as the same object, so a
reader's 1.x behavior is unchanged down to identity. A 2.0 or mixed-form file is
resolved through :func:`memforge.bundle.read_memory`, the one place reader rules
1-7 live, and handed back with the MemForge values under their 1.0 names.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from memforge.bundle import PREFIX, ReadResult, read_memory
from memforge.discovery import read_text_no_follow, walk_md_files
from memforge.frontmatter import parse


@dataclass(frozen=True)
class View:
    """What a reader sees: ``fm`` (1.0-named), the reader result, and the access flag.

    ``result`` is None for a 1.0-form file. ``unreadable`` marks the access-label
    conflict (reader rule 5): recall, index generation and export leave the memory out.
    """

    fm: Mapping[str, Any]
    result: ReadResult | None
    unreadable: bool


def is_2_0_form(fm: Mapping[str, Any]) -> bool:
    """True iff any key carries the ``x-memforge-`` prefix."""
    return any(isinstance(key, str) and key.startswith(PREFIX) for key in fm)


_FRONTMATTER_HEAD = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)(?:\r?\n---[ \t]*(?:\r?\n|\Z)|\Z)", re.DOTALL)


def folder_holds_2_0_form(folder: Path) -> bool:
    """True iff a memory file under ``folder`` carries an ``x-memforge-`` frontmatter
    key in any YAML spelling.

    A reader uses this to notice a folder written in 2.0 form whose version
    marker was lost or rolled back, so that it keeps the 2.0 default ceiling.

    A file whose frontmatter names the prefix but does not parse counts as
    evidence (fail closed); a file that cannot be read does not, so a genuine
    1.x store keeps 1.0 behavior. The prefix appearing in a
    value or in the body does not count. Archive folders, ``MEMORY.md`` and
    symlinks are not read.
    """
    from memforge.discovery import read_bytes_no_follow, walk_memory_files
    from memforge.frontmatter import MAX_FRONTMATTER_BYTES
    from memforge.frontmatter import parse as parse_frontmatter

    base = Path(folder)
    for path in walk_memory_files(base):
        try:
            data = read_bytes_no_follow(path, limit=MAX_FRONTMATTER_BYTES, root=base)
        except OSError:
            # An unreadable file shows nothing about its form and cannot be surfaced by
            # a reader either; the tools report it themselves. It is no evidence.
            continue
        text = data.decode("utf-8", errors="replace")
        head = _FRONTMATTER_HEAD.match(text)
        if head is None:
            continue
        block = head.group(1)
        # Only a double-quoted scalar can spell the prefix with an escape, and an escape
        # needs a backslash: parse every block that names the prefix or holds one.
        if PREFIX not in block and "\\" not in block:
            continue
        # The prefix, or a backslash that could spell it, is in the frontmatter: a parsed
        # mapping must carry the prefix as a key (an indented, quoted, escaped or
        # flow-style key counts; a value that mentions it does not). A block that names
        # the prefix but does not parse to a mapping cannot be ruled out; one that
        # only holds a backslash and does not parse is not read as a memory, so it
        # is no evidence.
        names_prefix = PREFIX in block
        try:
            fm, _body = parse_frontmatter(text)
        except Exception:
            if names_prefix:
                return True
            continue
        if is_2_0_form(fm) or (not fm and names_prefix):
            return True
    return False


def memory_view(
    fm: Mapping[str, Any],
    *,
    path_to_uid: Callable[[str], str | None] | None = None,
) -> View:
    """Resolve ``fm`` into a :class:`View`.

    1.0 form: ``View(fm=fm, result=None, unreadable=False)`` with ``view.fm is fm``.

    2.0 or mixed form: ``view.fm`` is a new dict holding the original keys, then the
    resolved MemForge values under their 1.0 names, then the resolved ``sensitivity``
    (and ``access`` when one is set). A bare ``status`` or ``superseded_by`` that is
    only the OKF projection is not MemForge state, so it is dropped unless the
    resolved values carry the key. A conflicting access label is never surfaced:
    the bare ``access`` key is dropped and ``unreadable`` is True.

    ``path_to_uid`` resolves a projected ``superseded_by`` path to a uid; None keeps
    ``read_memory``'s default (the file stem). Use :func:`uid_resolver` for a real folder.
    """
    if not is_2_0_form(fm):
        return View(fm=fm, result=None, unreadable=False)
    if path_to_uid is None:
        result = read_memory(dict(fm))
    else:
        result = read_memory(dict(fm), path_to_uid)
    merged: dict[str, Any] = {**fm, **result.values}
    for key in ("status", "superseded_by"):
        if key not in result.values:
            merged.pop(key, None)
    merged["sensitivity"] = result.sensitivity
    if result.access is not None:
        merged["access"] = result.access
    else:
        merged.pop("access", None)
    return View(fm=merged, result=result, unreadable=result.unreadable)


def folder_uid_map(root: str | Path) -> dict[str, str]:
    """Map each memory file's POSIX path under ``root`` to its uid.

    Both archive folder names are included, because a replacement may sit in either.
    A file that cannot be read or parsed, or that has no uid, is left out. Build the map
    once per folder and reuse it for every file with :func:`uid_resolver`.
    """
    base = Path(root)
    uids: dict[str, str] = {}
    for path in walk_md_files(base):
        try:
            fm, _body = parse(read_text_no_follow(path, root=base))
        except Exception:  # an unreadable or malformed file simply has no uid
            continue
        uid = memory_view(fm).fm.get("uid") if fm else None
        if isinstance(uid, str) and uid:
            uids.setdefault(path.relative_to(base).as_posix(), uid)
    return uids


def uid_resolver(uid_map: Mapping[str, str], rel_path: str) -> Callable[[str], str | None]:
    """Build the ``path_to_uid`` callable for the memory at ``rel_path`` (POSIX, under the root).

    A projected ``superseded_by`` path follows OKF's link rule: a value starting with ``/``
    resolves from the bundle root; any other value resolves from the directory of the file
    that holds it. The result is normalized and looked up in ``uid_map``. A path that leaves
    the root, is empty, or holds a backslash gives None, and ``read_memory`` then falls back
    to its default.
    """
    folder = posixpath.dirname(rel_path)

    def resolve(target: str) -> str | None:
        if not target or "\\" in target:
            return None
        if target.startswith("/"):
            candidate = target[1:]
        else:
            candidate = posixpath.join(folder, target)
        norm = posixpath.normpath(candidate)
        if norm in (".", "..") or norm.startswith("../") or norm.startswith("/"):
            return None
        return uid_map.get(norm)

    return resolve