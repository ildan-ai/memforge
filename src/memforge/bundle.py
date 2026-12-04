"""OKF bundle profile (SPEC.md §"OKF bundle profile (v2.0.0+, pending release)").

MemForge 2.0 folders are conformant OKF v0.3 bundles: MemForge keys move
under an ``x-memforge-`` prefix, an OKF projection is computed on every
write, and both forms coexist in one frontmatter mapping so a reader that
knows only 1.0 still reads the labels correctly. This module holds the pure
functions of that profile -- reading either form into MemForge values,
projecting the OKF keys, and rendering the canonical 2.0 form -- so that the
1.x code paths in :mod:`memforge.frontmatter` stay untouched until the
migration ships.

The reader deliberately does no file I/O: wherever the spec resolves a
bundle path to a uid, the caller supplies a resolver callable. Keeping the
rules pure makes them testable against both key families without a store.
"""

from __future__ import annotations

import datetime
import re
import urllib.parse
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Callable, Iterable

try:
    import yaml
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "PyYAML is required for memforge.bundle. "
        "Install with: pip install PyYAML"
    ) from e

from memforge import frontmatter
from memforge.cli._config import TIER_ORDER
from memforge.constants import VALID_STATUSES

#: The prefix every 1.0 MemForge key except the bare ones moves under
#: (SPEC.md §"Key families", MemForge keys).
PREFIX = "x-memforge-"

#: The 1.0 keys the spec moves under the prefix, mapped 1.0 name to prefixed
#: name (SPEC.md §"Key families", the MemForge-keys list). Underscores become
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

#: The lifecycle keys (SPEC.md §"Key families", reader rule 4): the keys that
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
#: (SPEC.md §"Key families", the ``status`` row).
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

#: Keys that stay bare in 2.0 form (SPEC.md §"Key families", "Keys that stay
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
    ``stale_after``, which the spec's OKF table reads from the bare key and
    the projection copies verbatim). ``unreadable`` marks the rule-5 access
    conflict: recall, index generation and export must leave the memory out.
    """

    values: dict[str, Any]
    sensitivity: str
    access: str | None
    unknown: tuple[str, ...]
    legacy: dict[str, Any]
    findings: tuple[Finding, ...]
    unreadable: bool


class _StrictLoader(frontmatter._DepthLimitedLoader):
    """The bounded loader that also rejects duplicate mapping keys.

    Writer rule 2: "Duplicate keys MUST be rejected on read." PyYAML's
    default silently keeps the last duplicate, which would let a write hide
    an earlier value; a duplicate is a malformed bundle, not a tiebreak.
    """

    def construct_mapping(self, node: Any, deep: bool = False) -> Any:
        seen: list[Any] = []
        for key_node, _ in node.value:
            try:
                key = self.construct_object(key_node, deep=deep)
            except Exception:
                continue  # an unconstructible key fails later, unchanged
            try:
                duplicate = key in seen
            except TypeError:
                duplicate = False  # an unhashable key fails at mapping build
            if duplicate:
                raise yaml.YAMLError(f"duplicate mapping key: {key!r}")
            seen.append(key)
        return super().construct_mapping(node, deep=deep)


def _check_expansion(loaded: Any) -> None:
    """Enforce the node and depth limits on a loaded document.

    The same on-the-way-in walk ``load_bounded`` uses: a container that would
    push the total past the node limit is never traversed, and an alias to a
    nested anchor cannot build a value deeper than the depth limit.
    """
    remaining = frontmatter.MAX_FRONTMATTER_NODES - 1
    pending = [(loaded, 1)]
    while pending:
        node, depth = pending.pop()
        if isinstance(node, dict):
            children = [*node.keys(), *node.values()]
        elif isinstance(node, (list, tuple, set)):
            children = list(node)
        else:
            continue
        remaining -= len(children)
        if remaining < 0:
            raise frontmatter.FrontmatterLimitError(
                f"YAML expands past the {frontmatter.MAX_FRONTMATTER_NODES}-node limit"
            )
        if children and depth >= frontmatter.MAX_FRONTMATTER_DEPTH:
            raise frontmatter.FrontmatterLimitError(
                f"YAML nests deeper than the {frontmatter.MAX_FRONTMATTER_DEPTH}-level limit"
            )
        pending.extend((child, depth + 1) for child in children)


def load_strict(text: str) -> Any:
    """``load_bounded`` that additionally rejects duplicate mapping keys.

    Same size, node and depth limits (none weakened -- writer rule 2 only
    adds the duplicate-key rejection on top of the 1.0 reader limits).
    Every failure is a ``yaml.YAMLError``, matching ``load_bounded``'s
    contract so callers can treat the two alike.
    """
    if len(text.encode("utf-8")) > frontmatter.MAX_FRONTMATTER_BYTES:
        raise frontmatter.FrontmatterLimitError(
            f"YAML is over the {frontmatter.MAX_FRONTMATTER_BYTES}-byte limit"
        )
    try:
        loaded = yaml.load(text, Loader=_StrictLoader)
    except RecursionError:
        raise frontmatter.FrontmatterLimitError("YAML is over the nesting limit") from None
    except ValueError as e:
        # Plain constructors build dates and numbers, so a bad literal
        # surfaces as ValueError, not YAMLError -- same as load_bounded.
        raise yaml.YAMLError(f"invalid value: {e}") from None
    _check_expansion(loaded)
    return loaded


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
    """Resolve one frontmatter mapping into MemForge values, per reader
    rules 1-7 (SPEC.md §"Reader rules (normative)").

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


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_DATETIME_RE = re.compile(
    # RFC 3339 date-time: a T separator (either case), seconds, an optional
    # fraction and an offset. A space separator or missing seconds is not
    # an RFC 3339 date-time and is rejected.
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?(Z|z|[+-]\d{2}:\d{2})\Z"
)


def _validate_stale_after(value: Any) -> str:
    """Validate an RFC 3339 date or date-time with an offset (OKF §5.5).

    The spec is normative that a writer MUST reject a date-time without an
    offset, so a naive datetime raises ``ValueError`` here rather than
    shipping an ambiguous instant.
    """
    if not isinstance(value, str):
        raise ValueError(f"stale_after must be a string, not {type(value).__name__}")
    text = value.strip()
    if _DATE_RE.fullmatch(text):
        datetime.date.fromisoformat(text)  # rejects 2024-13-45
        return text
    if _DATETIME_RE.fullmatch(text):
        # The regex guarantees an RFC 3339 shape; normalize the separator
        # case and the zulu offset for `fromisoformat`, which validates the
        # calendar/clock ranges.
        datetime.datetime.fromisoformat(
            text.replace("t", "T").replace("Z", "+00:00").replace("z", "+00:00")
        )
        return text
    raise ValueError(f"stale_after is not an RFC 3339 date or date-time with an offset: {value!r}")


def project_okf(
    result: ReadResult,
    *,
    superseded_by_path: str | None,
    competing_claim: bool,
) -> dict[str, Any]:
    """Compute the OKF keys from the MemForge values (SPEC.md §"Key families").

    The projection is recomputed on every write; a reader MUST NOT treat
    these keys as the source of any MemForge value. ``superseded_by`` is
    written only when the status projects to ``deprecated`` and the
    replacement is inside the bundle (``superseded_by_path`` given); it gets
    a leading ``/`` and is percent-encoded. ``competing_claim=True`` forces
    ``draft`` for every live member of the topic. ``generated`` and
    ``verified`` are never written.
    """
    okf: dict[str, Any] = {}
    if "type" in result.values:
        okf["type"] = result.values["type"]
    if "name" in result.values:
        okf["title"] = result.values["name"]
    if "description" in result.values:
        okf["description"] = result.values["description"]
    if "tags" in result.values:
        okf["tags"] = result.values["tags"]

    status = result.values.get("status", "active")
    projected = OKF_STATUS.get(status)
    if projected is not None:
        if competing_claim and projected in ("stable", "draft"):
            # Every live member of a topic with an unresolved competing
            # claim projects draft, whether or not it is snoozed.
            projected = "draft"
        okf["status"] = projected
        if projected == "deprecated" and superseded_by_path is not None:
            quoted = urllib.parse.quote(superseded_by_path, safe="/")
            okf["superseded_by"] = quoted if quoted.startswith("/") else "/" + quoted

    if "stale_after" in result.values:
        okf["stale_after"] = _validate_stale_after(result.values["stale_after"])
    return okf


def canonical_frontmatter(result: ReadResult, okf: dict[str, Any]) -> dict[str, Any]:
    """Assemble the canonical 2.0 frontmatter mapping (writer rule 1).

    Order: the OKF keys; bare ``sensitivity`` then bare ``access``; the
    legacy keys; the prefixed MemForge keys plus the prefixed labels; the
    unknown keys in their original order. An absent sensitivity is written
    explicitly as ``internal`` in both forms, so a 1.0-only reader never
    widens access by defaulting.
    """
    canonical: dict[str, Any] = {}
    canonical.update(okf)

    sensitivity = result.sensitivity if result.sensitivity is not None else "internal"
    canonical["sensitivity"] = sensitivity
    if result.access is not None:
        canonical["access"] = result.access

    canonical.update(result.legacy)

    for name, prefixed in PREFIXED_KEYS.items():
        if name in result.values:
            canonical[prefixed] = result.values[name]
    canonical[PREFIX + "sensitivity"] = sensitivity
    if result.access is not None:
        canonical[PREFIX + "access"] = result.access

    for key in result.unknown:
        canonical[key] = result.values[key]
    return canonical


# Strings PyYAML's YAML 1.1 resolver misses but the 1.1 spec resolves as
# booleans, so their plain form would read back as `true`/`false`.
_Y_N_BOOLEANS = frozenset({"y", "Y", "n", "N"})

# YAML 1.2 core-schema scalars that are not strings (plain form must be
# quoted so it reads back as the string it was written as).
_12_NULL = frozenset({"~", "null", "Null", "NULL"})
_12_BOOL = frozenset({"true", "True", "TRUE", "false", "False", "FALSE"})
_12_NUMBER = re.compile(
    r"[-+]?(0o[0-7]+|0x[0-9a-fA-F]+|[0-9]+)\Z"
    r"|[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?\Z"
    r"|[-+]?(\.inf|\.Inf|\.INF)\Z|\.(nan|NaN|NAN)\Z"
)
_12_INT = re.compile(r"[-+]?(0o[0-7]+|0x[0-9a-fA-F]+|[0-9]+)\Z")
_12_FLOAT = re.compile(r"[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?\Z")


def _reads_differently(s: str) -> bool:
    """True when the plain form of ``s`` would not read back as ``s``.

    Covers writer rule 2: any string whose plain form resolves differently
    under YAML 1.1 (PyYAML's resolver, plus the spec's single-letter
    booleans) or the YAML 1.2 core schema is quoted. The generic check --
    plain ``s`` must load back to exactly ``s`` -- also catches leading or
    trailing whitespace, `: `-sequences, comment openers, indicator-only
    forms and multi-line text, which plain style cannot carry faithfully.
    """
    if s in _Y_N_BOOLEANS or s in _12_NULL or s in _12_BOOL or _12_NUMBER.match(s):
        return True
    try:
        loaded = yaml.safe_load(s)
    except yaml.YAMLError:
        return True
    return not isinstance(loaded, str) or loaded != s


def _dump_scalar(value: Any, style: str | None = None) -> str:
    """One-line YAML scalar for ``value``, document markers stripped.

    PyYAML appends a `...` document end to a bare scalar document; the
    writer needs only the scalar itself.
    """
    out = yaml.dump(
        value, default_style=style, default_flow_style=True, width=10_000, allow_unicode=True
    )
    out = out.rstrip("\n")
    if out.endswith("..."):
        out = out[:-3].rstrip("\n")
    return out


def _dq(s: str) -> str:
    """A double-quoted YAML scalar of ``s``, with all escapes handled."""
    return _dump_scalar(s, style='"')


def _render_tag_items(tags: Any) -> str:
    """Render `tags` as quoted strings of their source text (writer rule 2)."""
    if not isinstance(tags, (list, tuple)):
        return _dq(tags) if isinstance(tags, str) else _dump_scalar(tags)
    return "[" + ", ".join(_dq(item) if isinstance(item, str) else _dump_scalar(item) for item in tags) + "]"


def _render_value(key: str, value: Any) -> str:
    """Render one frontmatter value per the writer's YAML rules."""
    if key in ("title", "description"):
        # Written as a quoted string of its source text, always.
        return _dq(value) if isinstance(value, str) else _dump_scalar(value)
    if key == "tags":
        return _render_tag_items(value)
    if isinstance(value, str):
        return value if not _reads_differently(value) else _dq(value)
    return _dump_scalar(value)  # bool -> true/false; null -> null; etc.


def _render_key(key: Any) -> str:
    """Render a mapping key; unknown keys may carry any scalar text."""
    if isinstance(key, str) and not _reads_differently(key):
        return key
    return _dump_scalar(key, style='"') if isinstance(key, str) else _dump_scalar(key)


def _render_line(key: Any, value: Any) -> str:
    return f"{_render_key(key)}: {_render_value(key if isinstance(key, str) else '', value)}"


def _key_spans(block: str) -> dict[str, tuple[int, int]]:
    """Line span [start, end) of each key in a block-style mapping.

    Same technique as ``frontmatter._legacy_spans``, generalized to every
    key so unchanged values keep their original lines (writer rule 1).
    """
    try:
        node = yaml.compose(block, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return {}
    if not isinstance(node, yaml.MappingNode) or node.flow_style:
        return {}
    lines = block.split("\n")
    starts = [key.start_mark.line for key, _ in node.value] + [len(lines)]
    spans: dict[str, tuple[int, int]] = {}
    for (key, _), start, end in zip(node.value, starts, starts[1:]):
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        spans[key.value] = (start, end)
    return spans


def _core_1_2(text: str) -> Any:
    """The value the YAML 1.2 core schema assigns a plain scalar token.

    PyYAML only implements YAML 1.1, so the 1.2 side of the "means the same
    under both" check (writer rule 1) is computed here for the scalar forms
    the core schema defines.
    """
    if text in _12_NULL:
        return None
    if text in _12_BOOL:
        return text in ("true", "True", "TRUE")
    if _12_INT.match(text):
        digits = text.lstrip("+-")
        if digits.startswith("0o"):
            return int(text, 8)
        if digits.startswith("0x"):
            return int(text, 16)
        return int(text)
    if _12_FLOAT.match(text):
        return float(text)
    if text in (".inf", ".Inf", ".INF"):
        return float("inf")
    if text in ("-.inf", "-.Inf", "-.INF"):
        return float("-inf")
    if text in (".nan", ".NaN", ".NAN"):
        return float("nan")
    return text


def _keep_original_lines(block: str, key: str, old: Any, new: Any) -> bool:
    """Whether an unchanged key's original lines may stand (writer rule 1).

    The value is not re-serialized when every scalar in the original YAML
    subtree is quoted (style ``'`` or ``\"``) or a block scalar (``|`` or
    ``>``), because those resolve identically under YAML 1.1 and 1.2 and the
    writer would emit the same text.  For plain scalars the old check
    applies: keep the lines only when the plain text means the same under
    both versions and the writer would reproduce it verbatim (so ``yes`` is
    still rewritten as ``true``).

    ``title``, ``description`` and ``tags`` override the general rule
    because writer rule 2 requires them to be written as quoted strings:
    for ``title`` and ``description`` the original is kept only when the
    scalar is double-quoted (style ``\"``); for ``tags`` it is kept only
    when every item is a double-quoted scalar.
    """
    if old != new:
        return False
    try:
        node = yaml.compose(block, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return False
    if not isinstance(node, yaml.MappingNode) or node.flow_style:
        return False
    # Locate the value node for this key.
    value_node: yaml.Node | None = None
    for key_node, val_node in node.value:
        if key_node.value == key:
            value_node = val_node
            break
    if value_node is None:
        return False
    return _value_nodes_keep_original(value_node, block, key)


def _tags_keeps_original(node: yaml.Node, block: str) -> bool:
    """True when ``tags`` may keep its original lines.

    Writer rule 2 requires tags to be written as quoted strings.  The
    original is kept only when every item is a double-quoted scalar
    (style ``\"``) and the value is unchanged.
    """
    if not isinstance(node, yaml.SequenceNode):
        # For a non-list tags value, fall through to the scalar check.
        return False
    if not node.value:
        return False
    for item in node.value:
        if not isinstance(item, yaml.ScalarNode) or item.style != '"':
            return False
    return True


def _value_nodes_keep_original(node: yaml.Node, block: str, key: str) -> bool:
    """True when *every* scalar under *node* may keep its original text.

    Quoted (``'`` / ``\"``) and block (``|`` / ``>``) scalars are always
    kept (except for ``title``, ``description`` and ``tags`` -- see
    :func:`_scalar_keeps_original` and :func:`_tags_keeps_original`).
    Plain scalars must pass the 1.1/1.2 compatibility check (same
    as the old ``_keep_original_lines`` logic).  For containers every child
    must pass.
    """
    if key == "tags":
        return _tags_keeps_original(node, block)
    if isinstance(node, yaml.ScalarNode):
        return _scalar_keeps_original(node, block, key)
    children: list[yaml.Node]
    if isinstance(node, yaml.SequenceNode):
        children = node.value
    elif isinstance(node, yaml.MappingNode):
        children = [v for _, v in node.value]
    else:
        return False
    if not children:
        return False
    return all(_value_nodes_keep_original(c, block, key) for c in children)


def _scalar_keeps_original(scalar_node: yaml.ScalarNode, block: str, key: str) -> bool:
    """Whether one ScalarNode may keep its original text.

    For ``title`` and ``description`` the original is kept only when the
    scalar is double-quoted (style ``\"``), because writer rule 2 requires
    these keys to be written as double-quoted strings.

    For all other keys quoted (``'`` / ``\"``) and block (``|`` / ``>``)
    scalars pass.  Plain scalars must mean the same under YAML 1.1 and 1.2
    and must not need quoting under writer rule 2.
    """
    style = scalar_node.style
    if key in ("title", "description"):
        return style == '"'
    if style in ("'", '"', '|', '>'):
        return True
    # Plain scalar: extract the exact token text from the block.
    token = block[scalar_node.start_mark.index:scalar_node.end_mark.index]
    if not token:
        return False
    try:
        as_1_1 = yaml.safe_load(token)
    except yaml.YAMLError:
        return False
    as_1_2 = _core_1_2(token)
    if type(as_1_1) is not type(as_1_2) or as_1_1 != as_1_2:
        return False
    # The canonical renderer must reproduce the exact token.
    return _render_value(key, as_1_1) == token


def _preserve_unchanged(yaml_text: str, original: str, fm: dict[str, Any]) -> str:
    """Keep each key's original lines when its name and parsed value are
    unchanged (writer rule 1, "unchanged values not re-serialized")."""
    if not frontmatter.has_frontmatter(original):
        return yaml_text
    original = original.replace("\r\n", "\n").replace("\r", "\n")
    block = original[len(frontmatter._OPEN):frontmatter._close_fence_index(original)]
    try:
        old_fm = frontmatter._stringify_dates(frontmatter.load_bounded(block) or {})
    except yaml.YAMLError:
        return yaml_text
    if not isinstance(old_fm, dict):
        return yaml_text
    old_spans, new_spans = _key_spans(block), _key_spans(yaml_text)
    # Last key first, so an earlier span's line numbers stay valid.
    for key in sorted(set(old_spans) & set(new_spans), key=lambda k: new_spans[k][0], reverse=True):
        if not _keep_original_lines(block, key, old_fm.get(key), fm.get(key)):
            continue
        old, new = old_spans[key], new_spans[key]
        source, rendered = block.split("\n"), yaml_text.split("\n")
        rendered[new[0]:new[1]] = source[old[0]:old[1]]
        yaml_text = "\n".join(rendered)
    return yaml_text


class ProtectedKeyError(ValueError):
    """Raised when a write attempts to deliberately remove a protected key
    by setting its prefixed form to ``None`` (writer rule 3).

    Protected keys are:
    - ``x-memforge-sensitivity`` and ``x-memforge-access``;
    - the prefixed form of every key in ``frontmatter.NON_DERIVABLE_FIELDS``;
    - the prefixed form of every key in ``LIFECYCLE_KEYS``.
    """


def _prefixed_nonderivable() -> frozenset[str]:
    """The prefixed forms of the non-derivable fields from frontmatter."""
    return frozenset(PREFIX + name for name in frontmatter.NON_DERIVABLE_FIELDS)


def _prefixed_lifecycle() -> frozenset[str]:
    """The prefixed forms of the lifecycle keys."""
    return frozenset(PREFIXED_KEYS[name] for name in LIFECYCLE_KEYS)


_PROTECTED_PREFIXED: frozenset[str] = frozenset(
    {PREFIX + "sensitivity", PREFIX + "access"}
    | _prefixed_nonderivable()
    | _prefixed_lifecycle()
)

#: Bare labels that may not be set to None — same protection as their prefixed
#: forms (writer rule 3).
_PROTECTED_BARE_LABELS: frozenset[str] = frozenset({"sensitivity", "access"})


def _is_null_protected(key: str, value: Any) -> bool:
    """True when *key* with a *value* of None would violate writer rule 3."""
    if value is not None:
        return False
    return key in _PROTECTED_PREFIXED or key in _PROTECTED_BARE_LABELS


def restore_dropped(
    new_fm: dict[str, Any],
    committed_fm: dict[str, Any] | None,
    *,
    write_date: str,
    new_uid: Callable[[], str],
) -> dict[str, Any]:
    """Writer rule 3: restore dropped ``x-memforge-`` keys from the last
    committed version.

    Parameters
    ----------
    new_fm:
        The frontmatter the writer proposes.
    committed_fm:
        The frontmatter of the same file as committed at HEAD, or ``None``
        when the file is new (not yet committed).
    write_date:
        ISO-8601 date string to set as ``x-memforge-updated``.
    new_uid:
        Callable returning a new uid string, used only when the name changes.

    Returns the frontmatter to write (does not mutate the inputs).

    Raises
    ------
    ProtectedKeyError
        When a deliberately removed key (set to ``None``) is protected.
    """
    # Build a shallow copy so we never mutate the input.
    result = dict(new_fm)

    # -- Name change: new memory with uid, inherited labels only ------------
    # Check before any restoration: a name change is a fork, not an edit.
    # Read the old and new name from either the prefixed (x-memforge-name)
    # or the bare (name) form (writer rule 3: a 1.0-form committed file has
    # bare keys only).
    if committed_fm is not None:
        old_name = committed_fm.get(PREFIXED_KEYS["name"])
        if old_name is None:
            old_name = committed_fm.get("name")
        new_name = new_fm.get(PREFIXED_KEYS["name"])
        if new_name is None:
            new_name = new_fm.get("name")
    else:
        old_name = new_name = None

    if committed_fm is not None and old_name is not None and new_name is not None and old_name != new_name:
        # Reject null-protected keys before proceeding (defensive).
        for key, value in list(result.items()):
            if _is_null_protected(key, value):
                raise ProtectedKeyError(
                    f"cannot remove protected key {key!r} by setting it to null"
                )

        # Remove keys set to None from the result (for non-protected keys).
        result = {k: v for k, v in result.items() if v is not None}

        # New memory: new uid, inherited sensitivity/access only.
        result[PREFIXED_KEYS["uid"]] = new_uid()

        # Inherit sensitivity/access from committed where new has neither form.
        # Read from committed's prefixed form first, else its bare form
        # (a 1.0-form committed file has bare keys only).
        for bare_key, prefixed_key in (("sensitivity", PREFIX + "sensitivity"),
                                       ("access", PREFIX + "access")):
            committed_val = committed_fm.get(prefixed_key)
            if committed_val is None:
                committed_val = committed_fm.get(bare_key)
            if committed_val is not None:
                has_bare = bare_key in new_fm
                has_prefixed = prefixed_key in new_fm
                if not has_bare and not has_prefixed:
                    result[prefixed_key] = committed_val

        result[PREFIXED_KEYS["updated"]] = write_date
        return result

    # -- Deliberate removal (null) ------------------------------------------
    for key, value in list(result.items()):
        if _is_null_protected(key, value):
            raise ProtectedKeyError(
                f"cannot remove protected key {key!r} by setting it to null"
            )

    # Remove keys set to None from the result.
    result = {k: v for k, v in result.items() if v is not None}

    # -- Restore dropped prefixed keys (rule 3) -----------------------------
    # Every x-memforge- key present in committed_fm and absent from new_fm
    # is copied in, except x-memforge-updated.
    if committed_fm is not None:
        for key, value in committed_fm.items():
            if not key.startswith(PREFIX):
                continue
            if key == PREFIXED_KEYS["updated"]:
                continue
            if key not in new_fm:
                # Only copy when the key was not already in new_fm at all
                # (a deliberate null was already handled above; that key
                # IS in new_fm with value None, so it is not "absent").
                result[key] = value

    # -- x-memforge-updated always set --------------------------------------
    result[PREFIXED_KEYS["updated"]] = write_date

    return result


def _competing_bodies(bodies: list[str]) -> bool:
    """True when at least two body texts differ (exact comparison)."""
    unique = set(bodies)
    return len(unique) >= 2


def competing_claim_topics(
    results: Iterable[tuple[ReadResult, str]],
) -> frozenset[str]:
    """Topics whose members project ``draft`` under writer rule 5.

    Takes an iterable of ``(ReadResult, body: str)`` pairs.

    A competing-claim pair is two live members of the same group whose bodies
    differ after stripping trailing whitespace from each line and
    leading/trailing blank lines.  A group qualifies when it has at least two
    live members with at least two distinct bodies.

    Groups include mutual topic aliases (reader-side contract item 1): an
    anchor is a group's unique ``active`` member; anchor A's ``topic_aliases``
    listing B and anchor B's listing A merge groups A and B; one-sided aliases
    do not merge.

    Returns the canonical topic (the slug from ``decision_topic``) of each
    qualifying group, plus every alias topic merged into it, so every member's
    projection can be found by its own topic.

    Unreadable results and invalid slugs are skipped.
    Snoozes do not matter here (rule 5: draft "whether or not it is snoozed").
    """
    from memforge.cli._concurrency_audit import _is_valid_slug

    LIVE = frozenset({"active", "proposed", "gated"})

    # Collect live members in one pass: topic -> [(body, status, aliases)]
    members: dict[str, list[tuple[str, str, list[str]]]] = {}
    for r, body in results:
        if r.unreadable:
            continue
        topic = r.values.get("decision_topic")
        if not isinstance(topic, str) or not topic:
            continue
        if not _is_valid_slug(topic):
            continue
        status = r.values.get("status", "active")
        if status not in LIVE:
            continue
        aliases = r.values.get("topic_aliases")
        if not isinstance(aliases, list):
            aliases = []
        members.setdefault(topic, []).append((body, status, aliases))

    # -- Mutual alias merging ------------------------------------------------
    # Build mutual-alias edges between topics where each anchor lists the
    # other.  An anchor is the unique "active" member of its topic group.
    alias_adj: dict[str, set[str]] = {}
    for topic, entries in members.items():
        # Find the unique active member (the anchor) for this topic.
        active_entries = [(b, a) for b, s, a in entries if s == "active"]
        if len(active_entries) != 1:
            continue  # no unique anchor
        _, anchor_aliases = active_entries[0]
        for alias in anchor_aliases:
            if not isinstance(alias, str) or not _is_valid_slug(alias):
                continue
            # Mutual check: does the alias topic also have a unique active
            # member that lists us back?
            alias_entries = members.get(alias)
            if alias_entries is None:
                continue
            alias_active = [(b, a) for b, s, a in alias_entries if s == "active"]
            if len(alias_active) != 1:
                continue
            _, alias_anchor_aliases = alias_active[0]
            if topic in alias_anchor_aliases:
                alias_adj.setdefault(topic, set()).add(alias)
                alias_adj.setdefault(alias, set()).add(topic)

    # Union-find to merge groups connected by mutual aliases.
    parent: dict[str, str] = {}

    def _find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    all_topics = set(members.keys())
    for t in all_topics:
        parent.setdefault(t, t)
    for a, neighbors in alias_adj.items():
        for b in neighbors:
            _union(a, b)

    # Regroup: root -> set of merged topics.
    merged: dict[str, set[str]] = {}
    for t in all_topics:
        root = _find(t)
        merged.setdefault(root, set()).add(t)

    # Collect bodies for each merged group and check for competing claims.
    result: set[str] = set()
    for root, topics in merged.items():
        bodies: list[str] = []
        for t in topics:
            for b, _, _ in members[t]:
                bodies.append(b)
        if _competing_bodies(bodies):
            result.update(topics)

    return frozenset(result)


def render_canonical(fm: dict[str, Any], body: str, *, original: str | None = None) -> str:
    """Serialize canonical frontmatter + body as YAML 1.2 (writer rule 2).

    ``title``, ``description`` and every ``tags`` item are double-quoted
    strings; booleans are written ``true``/``false``; any other string whose
    plain form reads back differently under YAML 1.1 or 1.2 is quoted. Pass
    the file's current text as ``original`` when rewriting an existing file:
    the legacy ``identity`` and ``signature`` fields then keep their lines
    byte for byte, and every key whose name and parsed value are unchanged
    keeps its original lines instead of being re-serialized.

    Output round-trips: rendering the parse of this output reproduces it.
    """
    if not fm:
        return body
    lines = [_render_line(key, value) for key, value in fm.items()]
    yaml_text = "\n".join(lines) + "\n"
    if original is not None:
        yaml_text = _preserve_unchanged(yaml_text, original, fm)
        yaml_text = frontmatter._restore_legacy_fields(yaml_text, original)
    return f"---\n{yaml_text}---\n{body}"