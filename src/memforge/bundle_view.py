"""One shared view of a memory's frontmatter for readers, in either form.

A 1.0-form file (no ``x-memforge-`` key) is returned as the same object, so a
reader's 1.x behavior is unchanged down to identity. A 2.0 or mixed-form file is
resolved through :func:`memforge.bundle.read_memory`, the one place reader rules
1-7 live, and handed back with the MemForge values under their 1.0 names.
"""

from __future__ import annotations

import posixpath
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