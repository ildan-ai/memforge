"""YAML frontmatter parser using yaml.safe_load.

Closes the BLOCKER from the 2026-05-07 code-review-panel: hand-rolled
regex/split parsers across 9 tools enabled RBAC bypass, DLP evasion, and
spec-v0.4 fragility. This module is the single replacement.

Public API:
    parse(text)            -> (frontmatter_dict, body_str)
    has_frontmatter(text)  -> bool
    render(fm, body)       -> text

Frontmatter delimiter is `---` on its own line, opening at the start of file
and closing the block. Anything else is treated as no-frontmatter.
"""

from __future__ import annotations

import datetime
from typing import Any

try:
    import yaml
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "PyYAML is required for memforge.frontmatter. "
        "Install with: pip install PyYAML"
    ) from e


def _stringify_dates(value: Any) -> Any:
    """yaml.safe_load auto-converts ISO date / datetime literals to Python
    date / datetime objects. Memory tooling consumes date fields as ISO
    strings; convert back here so callers don't see surprise object types.
    Recurses into dicts and lists.
    """
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _stringify_dates(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_stringify_dates(v) for v in value]
    return value


#: Largest YAML document the tools load, in UTF-8 bytes. Matches the head that
#: recall and index-gen read from a memory file, so every tool agrees on which
#: files have usable frontmatter.
MAX_FRONTMATTER_BYTES = 65536

#: Most nodes (mappings, sequences, keys and scalars) a loaded YAML document
#: may hold once its aliases are followed. PyYAML shares one object between an
#: anchor and its aliases, so a few hundred bytes of nested aliases stand for
#: billions of nodes that every later traversal would visit one by one.
MAX_FRONTMATTER_NODES = 10_000

#: Most levels of nesting a YAML document may have, in its text and in the
#: value its aliases build: its own mapping is level 1 and each value sits one
#: level below its container. Without this a deeply nested block is refused
#: only when Python's recursion limit stops the loader, which takes about a
#: second per file on Python 3.10, and an alias chain can build a value deep
#: enough to stop a caller that walks it.
MAX_FRONTMATTER_DEPTH = 64


class FrontmatterLimitError(yaml.YAMLError):
    """A YAML document is over a size, node-count or nesting limit.

    A YAMLError, so a caller that already treats a syntax error as unparseable
    frontmatter treats this the same way.
    """


class _DepthLimitedLoader(yaml.SafeLoader):
    """SafeLoader that stops composing past MAX_FRONTMATTER_DEPTH."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._depth = 0

    def compose_node(self, parent: Any, index: Any) -> Any:
        self._depth += 1
        try:
            if self._depth > MAX_FRONTMATTER_DEPTH:
                raise FrontmatterLimitError(
                    f"YAML nests deeper than the {MAX_FRONTMATTER_DEPTH}-level limit"
                )
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1


def load_bounded(text: str) -> Any:
    """yaml.safe_load for untrusted input, with the limits above enforced.

    Raises FrontmatterLimitError before any caller can traverse a document
    that is too large, expands past the node limit through aliases (including
    an alias to its own ancestor), or nests past the depth limit.
    Every other load failure is a yaml.YAMLError.
    """
    if len(text.encode("utf-8")) > MAX_FRONTMATTER_BYTES:
        raise FrontmatterLimitError(
            f"YAML is over the {MAX_FRONTMATTER_BYTES}-byte limit"
        )
    try:
        loaded = yaml.load(text, Loader=_DepthLimitedLoader)
    except RecursionError:
        raise FrontmatterLimitError("YAML is over the nesting limit") from None
    except ValueError as e:
        # PyYAML builds dates and numbers with plain constructors, so a value
        # such as `2024-13-45` surfaces as ValueError, not YAMLError.
        raise yaml.YAMLError(f"invalid value: {e}") from None

    # Count on the way in, not on the way out: a container that would take the
    # total past the limit is never pushed, so the work stays bounded even
    # when aliases make the document a graph with shared or cyclic parts.
    # The depth is checked here too: the loader bounds how deep the text
    # nests, but an alias to a nested anchor puts that whole anchor one level
    # below the alias, so a chain of them builds a value deep enough to stop
    # any caller that walks it recursively.
    remaining = MAX_FRONTMATTER_NODES - 1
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
            raise FrontmatterLimitError(
                f"YAML expands past the {MAX_FRONTMATTER_NODES}-node limit"
            )
        if children and depth >= MAX_FRONTMATTER_DEPTH:
            raise FrontmatterLimitError(
                f"YAML nests deeper than the {MAX_FRONTMATTER_DEPTH}-level limit"
            )
        pending.extend((child, depth + 1) for child in children)
    return loaded


_OPEN = "---\n"


def _close_fence_index(text: str) -> int:
    """Return the index of the `\\n` that begins the closing fence line, or -1.

    The close fence is `---` ALONE on its own line (SPEC §12-13), so we require
    a `\\n---` followed by either a newline or end-of-file. A bare `\\n---`
    substring (e.g. `\\n--- trailing text` or a 4-dash `\\n----`) is NOT a fence
    and must not split the block, otherwise trailing text leaks into the body
    (closes frontmatter-01).
    """
    start = len(_OPEN)
    n = len(text)
    while True:
        idx = text.find("\n---", start)
        if idx == -1:
            return -1
        after = idx + 4  # position just past "\n---"
        if after == n or text[after] == "\n":
            return idx
        start = idx + 1


def has_frontmatter(text: str) -> bool:
    """True iff text starts with `---\\n` and has a closing `---` on its own
    line (`\\n---` followed by a newline or end-of-file).

    Line endings are LF-normalized first so a CRLF-terminated file
    (`\\r\\n---\\r\\n`) is recognized. The package's read paths open in text mode
    (universal-newline translation), but a caller handing parse() a string from
    a non-normalizing source (bytes decoded directly) would otherwise get a
    silent no-parse (closes frontmatter-01)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.startswith(_OPEN):
        return False
    return _close_fence_index(text) != -1


def parse(text: str) -> tuple[dict[str, Any], str]:
    """Split frontmatter and body.

    Returns (frontmatter_dict, body_str). When no frontmatter is present,
    returns ({}, text). YAML parsing uses safe_load (no arbitrary types).

    Line endings are LF-normalized before splitting so a CRLF-terminated file
    parses correctly (frontmatter-01); the returned body is therefore
    LF-normalized, matching the package's text-mode read paths.
    """
    if not has_frontmatter(text):
        return {}, text

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    end = _close_fence_index(text)
    block = text[len(_OPEN):end]

    after = end + 4  # past "\n---"
    if after < len(text) and text[after] == "\n":
        after += 1
    body = text[after:]

    try:
        fm = load_bounded(block) or {}
    except yaml.YAMLError:
        return {}, text

    if not isinstance(fm, dict):
        return {}, text

    return _stringify_dates(fm), body


def _short_yaml_err(e: "yaml.YAMLError") -> str:
    """Concise one-line locator for a YAML parse failure.

    Prefers PyYAML's problem_mark (1-indexed line/column within the frontmatter
    block) over the multi-line default str(e), so a write-gate deny message
    stays terminal-readable."""
    mark = getattr(e, "problem_mark", None)
    if mark is not None:
        return f"frontmatter line {mark.line + 1}, column {mark.column + 1}"
    first = (str(e).splitlines() or [""])[0]
    return first or e.__class__.__name__


def validate_frontmatter(text: str) -> tuple[bool, str | None]:
    """Granular pre-write validation of a memory file's frontmatter block.

    Unlike parse(), which silently collapses every failure mode to ({}, text),
    this distinguishes them so a write-boundary gate can REJECT a malformed
    write and name the cause. This is the agent-neutral primitive any adapter
    (git pre-commit, a CC PreToolUse shim, editor-on-save) calls before
    accepting a memory write; no adapter reimplements YAML parsing.

    Returns (ok, reason):
      - (True, None)  : no RECOGNIZED frontmatter block (no `---` fence, or an
                        opening `---` with no closing `---` on its own line --
                        either way not invariant 27's concern, it is invariant
                        1's), OR a recognized block whose YAML parses as a
                        mapping (an EMPTY block is the benign empty mapping).
      - (False, msg)  : a recognized (closed) `---` fence whose block is
                        MALFORMED: a YAML parse error (the recurring
                        unquoted-colon break) or a non-mapping scalar/list.

    Deliberately mirrors has_frontmatter()/parse()'s leniency: an opening `---`
    with no recognized closing fence is treated as "no frontmatter" (exactly as
    parse() does), NOT a parse violation, so validate never false-positives on a
    plain markdown file that opens with a `---` thematic break, and an empty
    frontmatter block is accepted as the empty mapping (parse() returns {} for
    it). Presence of a valid block on a memory file is invariant 1's job, not
    this gate's. (Resolves the 0.9.0 panel BLOCKER: empty/degenerate fences must
    not HARD-fail.)
    """
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    if not has_frontmatter(norm):
        # No fence, or an unclosed/unrecognized one: invariant 1's concern, not
        # invariant 27's. parse() treats this as no-frontmatter; so do we.
        return True, None

    end = _close_fence_index(norm)  # guaranteed != -1 by has_frontmatter()
    block = norm[len(_OPEN):end]
    try:
        loaded = load_bounded(block)
    except FrontmatterLimitError as e:
        return False, f"frontmatter is over a parser limit and is not read: {e}"
    except yaml.YAMLError as e:
        return False, (
            "frontmatter YAML failed to parse, most likely an UNQUOTED COLON "
            "(an unquoted `:` followed by a space) inside a value such as "
            "`description:` or `name:` (a bare `#`, or a leading `>`/`|`, can "
            "also break it); reword to remove the `:`-space or wrap the whole "
            f"value in single quotes. Parser detail: {_short_yaml_err(e)}"
        )

    if loaded is None:
        # An empty (whitespace-only) frontmatter block is the empty mapping --
        # benign and syntactically valid. Emptiness (missing required fields) is
        # a SOFT/audit concern, not a parse-gate failure.
        return True, None

    if not isinstance(loaded, dict):
        return False, (
            f"frontmatter parsed as {type(loaded).__name__}, not a mapping; the "
            "block must be `key: value` pairs in block style (one per line)"
        )

    return True, None


VALID_TYPES: tuple[str, ...] = ("user", "feedback", "project", "reference")

#: Every field the spec requires at v0.4.0 (SPEC.md, "Required in v0.4.0").
V04_REQUIRED_FIELDS: tuple[str, ...] = (
    "name", "description", "type", "uid", "tier", "tags", "owner", "status",
    "created",
)

#: The subset a write-boundary gate should enforce. Deliberately NARROWER than
#: V04_REQUIRED_FIELDS: `uid`, `tier`, `tags`, `owner`, `status` and `created`
#: are all DERIVABLE after the fact by `memory-frontmatter-backfill`, so
#: rejecting a write for missing them would wedge the editor on every
#: first-write while buying nothing a later backfill cannot fix. `name`,
#: `description` and `type` are not derivable by any tool: `type` is a semantic
#: classification, which is why backfill refuses to invent one, and why
#: nested-only files accumulate unnoticed.
NON_DERIVABLE_FIELDS: tuple[str, ...] = ("name", "description", "type")


#: The key prefix of a 2.0-form memory. Mirrors memforge.bundle.PREFIX, which this module
#: cannot import at load time (bundle imports this module); a test pins the two together.
_TWO_OH_KEY_PREFIX = "x-memforge-"


def _resolve_for_required_fields(fm: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Return the mapping the required-field rule reads, and whether it is 2.0-form.

    A 1.0-form mapping is returned as the same object, so 1.x behavior is unchanged
    down to identity. A 2.0 or mixed-form mapping is resolved through the reader
    rules (SPEC.md "Reader rules"), so a required 1.0 key is satisfied by its
    prefixed form. The bare OKF `title` is a projection and never stands in for
    `name`. Raises whatever the resolver raises; the caller decides.
    A 1.0-form mapping never imports the 2.0 reader.
    """
    if not any(isinstance(key, str) and key.startswith(_TWO_OH_KEY_PREFIX) for key in fm):
        return fm, False
    from memforge.bundle_view import memory_view  # local: import cycle

    return dict(memory_view(fm).fm), True


def validate_required_fields(
    text: str,
    required: "tuple[str, ...] | list[str]" = NON_DERIVABLE_FIELDS,
) -> tuple[bool, str | None]:
    """Check required-field CONFORMANCE, the complement of validate_frontmatter.

    validate_frontmatter() answers "does this block parse"; its docstring is
    explicit that missing required fields are "a SOFT/audit concern, not a
    parse-gate failure". Every adapter depends on that contract, so this is a
    separate primitive rather than a stricter mode of that one.

    Two field sets ship (see the constants above): NON_DERIVABLE_FIELDS, the
    default and the right choice for a write-boundary gate, and
    V04_REQUIRED_FIELDS for full spec conformance in audit or CI. The default is
    the narrow set on purpose: a gate that denies on derivable fields fails
    noisily for no benefit, and a gate people disable is worth nothing.

    `type` gets a dedicated message because it is the recurring real-world
    failure: an agent harness may write `metadata:` / `  type: <x>`, which is
    NOT the spec's top-level `type:`. It parses, so a parse gate passes it, and
    no backfill can repair it, so it accumulates silently.

    Mirrors validate_frontmatter()'s leniency: a file with no recognized
    frontmatter is invariant 1's concern, not this gate's, and returns ok.

    In a 2.0-form memory the rule is applied to the resolved values: a
    required 1.0 key is satisfied by its `x-memforge-` form, or by its bare OKF key where the spec
    carries it unchanged (`type`, `description`, `tags`); the OKF `title` never stands in for `name`.

    Returns (ok, reason); reason names the offending field on failure.
    """
    ok, why = validate_frontmatter(text)
    if not ok:
        return False, why

    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    if not has_frontmatter(norm):
        return True, None

    fm, _ = parse(norm)

    try:
        fm, two_oh = _resolve_for_required_fields(fm)
    except Exception as exc:  # fail closed: a gate that cannot read the file must not pass it
        return False, (
            "frontmatter could not be resolved for the required-field check "
            f"({type(exc).__name__}); fix the frontmatter and retry"
        )

    for field in required:
        value = fm.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            if field == "type":
                nested = ""
                meta = fm.get("metadata")
                if isinstance(meta, dict) and meta.get("type"):
                    nested = (
                        f" A nested `metadata.type: {meta['type']}` IS present; "
                        "the spec requires `type` as a TOP-LEVEL key. Add "
                        f"`type: {meta['type']}` at the top level (leaving the "
                        "nested copy in place is fine)."
                    )
                return False, (
                    "missing required frontmatter field `type` (one of "
                    f"{', '.join(VALID_TYPES)}).{nested}"
                )
            hint = ""
            if two_oh and field == "name":
                hint = " (a 2.0-form memory stores it as `x-memforge-name`)"
            return False, f"missing required frontmatter field `{field}`{hint}"

    declared = fm.get("type")
    if "type" in required and declared not in VALID_TYPES:
        return False, (
            f"frontmatter `type: {declared!r}` is not one of "
            f"{', '.join(VALID_TYPES)}"
        )

    return True, None


#: Frontmatter fields from the retired per-memory signing scheme. A rewrite
#: keeps their text as written; nothing verifies or writes them.
LEGACY_FIELDS = ("identity", "signature")


def _legacy_spans(block: str) -> dict[str, tuple[int, int]]:
    """Line span [start, end) of each legacy field in a block-style frontmatter mapping.

    Spans come from the YAML parser's own key positions, so a quoted key or a
    flow-style value is found the same way the loader finds it.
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
        if key.value in LEGACY_FIELDS:
            while end > start + 1 and not lines[end - 1].strip():
                end -= 1
            spans[key.value] = (start, end)
    return spans


def _restore_legacy_fields(yaml_text: str, original: str) -> str:
    """Put each legacy field's lines from `original` back in place of its re-rendered lines."""
    if not has_frontmatter(original):
        return yaml_text
    original = original.replace("\r\n", "\n").replace("\r", "\n")
    block = original[len(_OPEN):_close_fence_index(original)]
    source, rendered = block.split("\n"), yaml_text.split("\n")
    old, new = _legacy_spans(block), _legacy_spans(yaml_text)
    # Last field first, so an earlier span's line numbers stay valid.
    for key in sorted(old.keys() & new.keys(), key=lambda k: new[k][0], reverse=True):
        rendered[new[key][0]:new[key][1]] = source[old[key][0]:old[key][1]]
    return "\n".join(rendered)


def render(frontmatter: dict[str, Any], body: str, *, original: str | None = None) -> str:
    """Serialize a frontmatter dict + body back to a memory file string.

    Pass the file's current text as `original` when rewriting an existing
    file: the legacy `identity` and `signature` fields then keep their lines
    exactly as written instead of being re-serialized (a YAML round trip
    requotes timestamps and may rewrap long values).

    YAML emitted with sort_keys=False, allow_unicode=True, and
    default_flow_style=False so the top-level mapping is ALWAYS block style
    (one key per line), matching the spec (§frontmatter, block style) and every
    hand-authored memory file. With the PyYAML default (None), a scalar-only
    mapping auto-collapses to an inline flow line (`{name: x, type: feedback}`),
    diverging from the on-disk contract (frontmatter-render-01).
    """
    if not frontmatter:
        return body
    yaml_text = yaml.safe_dump(
        frontmatter,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=10_000,
    )
    if original is not None:
        yaml_text = _restore_legacy_fields(yaml_text, original)
    return f"---\n{yaml_text}---\n{body}"
