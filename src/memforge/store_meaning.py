"""Resolve a frontmatter mapping in either key form (bare 1.0 names or the
``x-memforge-`` names) into MemForge values under their 1.x names, so the
audit's commit-log checks compare meaning rather than text.

This module does no file I/O.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from memforge.cli._config import TIER_ORDER
from memforge.constants import VALID_STATUSES

PREFIX = "x-memforge-"

#: The 1.0 keys the spec moves under the prefix, mapped 1.0 name to prefixed
#: name (the MemForge-keys list in the key families). Underscores become
#: hyphens; ``sensitivity`` and ``access`` are not here because the spec keeps
#: them bare, and neither are ``type``/``description``/``tags``/``stale_after``
#: because the OKF table carries them unchanged.
PREFIXED_KEYS: dict[str, str] = {
    name: PREFIX + name.replace("_", "-")
    for name in (
        "name",
        "uid",
        "tier",
        "owner",
        "created",
        "updated",
        "last_reviewed",
        "status",
        "superseded_by",
        "supersedes",
        "aliases",
        "pinned",
        "triggers",
        "always",
        "do_not_inject",
        "dynamic_supplement",
        "references_global",
        "referenced_by_global",
        "decision_topic",
        "replaces",
        "topic_aliases",
        "ever_multi_member",
        "agent_session",
        "on_behalf_of",
    )
}

#: The lifecycle keys (the key families, reader rule 4): the keys that
#: change only through the operation that owns them, so a bare/prefixed
#: disagreement on one of these is an audit WARN rather than a silent
#: bare-key win.
LIFECYCLE_KEYS: tuple[str, ...] = (
    "uid",
    "status",
    "superseded_by",
    "supersedes",
    "replaces",
    "decision_topic",
    "ever_multi_member",
)

#: MemForge ``status`` vocabulary (1.0) projected onto OKF's three values
#: (the ``status`` row in the key families).
OKF_STATUS: dict[str, str] = {
    "active": "stable",
    "proposed": "draft",
    "gated": "draft",
    "superseded": "deprecated",
    "dropped": "deprecated",
    "archived": "deprecated",
}

#: The OKF ``status`` values, which are disjoint from MemForge's six (rule 1):
#: one of these in bare ``status`` is the projection, never MemForge state.
_OKF_ONLY_STATUSES = frozenset(OKF_STATUS.values())

#: OKF keys the projection owns; a bare key in this set is never "unknown".
_OKF_KEYS = frozenset({"type", "title", "description", "tags", "stale_after"})

#: Keys that stay bare in 2.0 form (the key families, "Keys that stay
#: bare") plus the OKF keys that double as MemForge values unchanged.
_BARE_KEYS = _OKF_KEYS | {"sensitivity", "access", "identity", "signature"}


@dataclass(frozen=True)
class Finding:
    """One audit report from the reader: a level, a spec code and the key."""

    level: str
    code: str
    key: str


@dataclass(frozen=True)
class ReadResult:
    """What the reader resolved out of one frontmatter mapping.

    ``values`` holds MemForge values keyed by their 1.0 names (including
    ``stale_after``, which is read from the bare key and copied verbatim by
    the OKF projection). ``unreadable`` marks the access-label conflict:
    recall, index generation and export must leave the memory out.
    """

    values: dict[str, Any]
    sensitivity: str
    access: str | None
    unknown: tuple[str, ...]
    legacy: dict[str, Any]
    findings: tuple[Finding, ...]
    unreadable: bool


def _tier_rank(label: Any) -> int:
    """Rank a sensitivity label under TIER_ORDER; an out-of-vocabulary value
    ranks lowest so a known label always wins a rule-3 maximum (rule 7 leaves
    the out-of-vocabulary value itself to audit, as in 1.0)."""
    if label in TIER_ORDER:
        return TIER_ORDER.index(label)
    return -1


def _path_stem(path: str) -> str:
    """The file stem of a bundle path, the uid's lookup key (reader rule 4)."""
    return PurePosixPath(path).stem


def read_memory(
    fm: dict[str, Any],
    path_to_uid: Callable[[str], str | None] = lambda path: _path_stem(path),
) -> ReadResult:
    """Resolve one frontmatter mapping into MemForge values, per the reader
    rules (the normative reader-rules section).

    ``path_to_uid`` resolves a bare ``superseded_by`` path to the uid it
    names; the reader does no file I/O. The default derives the uid from the
    path stem, which is the lookup key the spec names. Returns a
    :class:`ReadResult`; a 1.0-form file (all bare keys) reads back unchanged.
    """
    values: dict[str, Any] = {}
    findings: list[Finding] = []
    unreadable = False

    # -- status: rules 1, 4 and 7 ------------------------------------------
    # MemForge's six statuses and OKF's three are disjoint. An OKF value in
    # bare `status` is the projection and is never MemForge state; a MemForge
    # value in bare `status` is 1.0-form input, unless rule 4 lets the
    # prefixed value win; anything else is rule 7, a BLOCKER as in 1.0.
    bare_status = fm.get("status")
    pref_status = fm.get(PREFIXED_KEYS["status"])
    pref_is_valid = isinstance(pref_status, str) and pref_status in VALID_STATUSES
    if pref_status is not None and not pref_is_valid:
        # Rule 7 applies to the prefixed key in every branch: an unknown
        # `x-memforge-status` is a BLOCKER even when bare `status` holds an
        # OKF value or a valid MemForge value.
        findings.append(Finding("BLOCKER", "unknown_status", PREFIXED_KEYS["status"]))
    status_value: Any = pref_status
    if isinstance(bare_status, str) and bare_status in VALID_STATUSES:
        if pref_status is None:
            # 1.0-form input with no prefixed form: it becomes the value.
            status_value = bare_status
        elif pref_status != bare_status:
            # Rule 4: 1.0-form input differing from its prefixed value; the
            # prefixed value wins and audit reports the conflict.
            findings.append(Finding("WARN", "lifecycle_bare_conflict", "status"))
    elif isinstance(bare_status, str) and bare_status in _OKF_ONLY_STATUSES:
        # The projection in bare form: not MemForge state, never a conflict.
        pass
    elif bare_status is not None:
        # Rule 7: a value outside the key's vocabulary is a BLOCKER, as in
        # 1.0; the bare value still stands because 1.0 has no prefixed form.
        findings.append(Finding("BLOCKER", "unknown_status", "status"))
        status_value = bare_status
    if status_value is not None:
        values["status"] = status_value

    # -- superseded_by: rules 2 and 4 --------------------------------------
    # A list of uids is 1.0-form input; a path string is the projection,
    # converted back to its one-item uid list before any comparison.
    bare_sup = fm.get("superseded_by")
    pref_sup = fm.get(PREFIXED_KEYS["superseded_by"])
    if isinstance(bare_sup, list):
        sup_value: Any = bare_sup
        if pref_sup is not None and pref_sup != bare_sup:
            findings.append(Finding("WARN", "lifecycle_bare_conflict", "superseded_by"))
            sup_value = pref_sup
    elif isinstance(bare_sup, str):
        # A path string is the projection (rule 2), never MemForge state:
        # percent-decode it, then convert it to its one-item uid list for
        # the rule-4 comparison only. Without a prefixed
        # `x-memforge-superseded-by` the key is absent from `values`.
        decoded = urllib.parse.unquote(bare_sup)
        uid = path_to_uid(decoded)
        # A path the resolver cannot place (outside the bundle, e.g.
        # `.archive/`) still names one replacement; its stem is the best
        # available lookup key.
        projected = [uid if uid is not None else _path_stem(decoded)]
        if pref_sup is not None and pref_sup != projected:
            findings.append(Finding("WARN", "lifecycle_bare_conflict", "superseded_by"))
        sup_value = pref_sup
    elif bare_sup is not None:
        sup_value = bare_sup
    else:
        sup_value = pref_sup
    if sup_value is not None:
        values["superseded_by"] = sup_value

    # -- the other lifecycle keys: rule 4 ----------------------------------
    for name in LIFECYCLE_KEYS:
        if name in ("status", "superseded_by"):
            continue
        bare = fm.get(name)
        pref = fm.get(PREFIXED_KEYS[name])
        if bare is not None:
            if pref is not None and pref != bare:
                findings.append(Finding("WARN", "lifecycle_bare_conflict", name))
                values[name] = pref
            else:
                values[name] = bare
        elif pref is not None:
            values[name] = pref

    # -- the non-lifecycle MemForge keys: rule 6 ---------------------------
    # A bare non-lifecycle key is 1.0-form input; it wins over a differing
    # prefixed value and moves under the prefix on the next write.
    for name, prefixed in PREFIXED_KEYS.items():
        if name in ("status", "superseded_by") or name in LIFECYCLE_KEYS:
            continue
        bare = fm.get(name)
        pref = fm.get(prefixed)
        if bare is not None:
            values[name] = bare
        elif pref is not None:
            values[name] = pref

    # -- the shared keys: type, description, tags --------------------------
    # The OKF table carries these unchanged, so the bare key is both the OKF
    # key and the MemForge value; there is no prefixed form to conflict with.
    for name in ("type", "description", "tags"):
        if name in fm:
            values[name] = fm[name]

    # -- sensitivity: rule 3 -----------------------------------------------
    bare_sens = fm.get("sensitivity")
    pref_sens = fm.get(PREFIX + "sensitivity")
    if bare_sens is not None and pref_sens is not None:
        if bare_sens == pref_sens:
            sensitivity = bare_sens
        else:
            # Rule 3: when both forms differ, use the higher value under the
            # tier ordering -- the reader never widens access.
            sensitivity = (
                bare_sens if _tier_rank(bare_sens) >= _tier_rank(pref_sens) else pref_sens
            )
    elif bare_sens is not None:
        sensitivity = bare_sens
    elif pref_sens is not None:
        sensitivity = pref_sens
    else:
        # Rule 3: absent means `internal`, as in 1.0.
        sensitivity = "internal"

    # -- access: rule 5 ----------------------------------------------------
    bare_acc = fm.get("access")
    pref_acc = fm.get(PREFIX + "access")
    access: str | None
    if bare_acc is not None and pref_acc is not None and bare_acc != pref_acc:
        # Labels have no order, so a disagreement is unresolvable: the memory
        # MUST be treated as unreadable (recall, index generation and export
        # leave it out) and audit reports the BLOCKER. No label is surfaced,
        # because either choice would fabricate a policy.
        findings.append(Finding("BLOCKER", "access_label_conflict", "access"))
        access = None
        unreadable = True
    elif bare_acc is not None:
        access = bare_acc
    elif pref_acc is not None:
        access = pref_acc
    else:
        access = None

    # -- stale_after: OKF's key and meaning, read from the bare key --------
    if "stale_after" in fm:
        values["stale_after"] = fm["stale_after"]

    # -- legacy and unknown keys -------------------------------------------
    legacy = {key: fm[key] for key in ("identity", "signature") if key in fm}
    # Unknown keys are preserved through a round trip, so their values ride
    # along in `values` under their original names; canonical_frontmatter
    # writes them from there, in their original order.
    unknown = tuple(
        key
        for key in fm
        if key not in _BARE_KEYS
        and key not in PREFIXED_KEYS
        and key not in (PREFIX + "sensitivity", PREFIX + "access")
        and key not in PREFIXED_KEYS.values()
        and key not in ("status", "superseded_by")
    )
    for key in unknown:
        values[key] = fm[key]

    return ReadResult(
        values=values,
        sensitivity=sensitivity,
        access=access,
        unknown=unknown,
        legacy=legacy,
        findings=tuple(findings),
        unreadable=unreadable,
    )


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


def values_equal_by_meaning(a: dict, b: dict) -> bool:
    """True when read_memory(a) and read_memory(b) give equal values, sensitivity and access."""
    ra = read_memory(a)
    rb = read_memory(b)
    return ra.values == rb.values and ra.sensitivity == rb.sensitivity and ra.access == rb.access
