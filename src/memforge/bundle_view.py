"""One shared view of a memory's frontmatter for readers, in either form.

A 1.0-form file (no ``x-memforge-`` key) is returned as the same object, so a
reader's 1.x behavior is unchanged down to identity. A 2.0 or mixed-form file is
resolved through :func:`memforge.bundle.read_memory`, the one place reader rules
1-7 live, and handed back with the MemForge values under their 1.0 names.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from memforge.bundle import PREFIX, ReadResult, read_memory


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


def memory_view(fm: Mapping[str, Any]) -> View:
    """Resolve ``fm`` into a :class:`View`.

    1.0 form: ``View(fm=fm, result=None, unreadable=False)`` with ``view.fm is fm``.

    2.0 or mixed form: ``view.fm`` is a new dict holding the original keys, then the
    resolved MemForge values under their 1.0 names, then the resolved ``sensitivity``
    (and ``access`` when one is set). A bare ``status`` or ``superseded_by`` that is
    only the OKF projection is not MemForge state, so it is dropped unless the
    resolved values carry the key. A conflicting access label is never surfaced:
    the bare ``access`` key is dropped and ``unreadable`` is True.
    """
    if not is_2_0_form(fm):
        return View(fm=fm, result=None, unreadable=False)
    result = read_memory(dict(fm))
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