"""Convert links that resolve into archive/ to plain label text.

Spec references:
  - SPEC.md §"Archive folder (v2.0.0+)" — A link that resolves into .archive/
    is written as plain label text in the bundle.
  - SPEC.md §"Folder layout additions" — Links written by a conforming writer
    are relative Markdown links, percent-encoded; readers accept [[slug]].
  - SPEC.md invariant 28 — pointer forms (wikilink, markdown inline link);
    prose-only extraction (fenced code blocks, inline code spans, HTML comments
    excluded); also defines the frontmatter exclusion pattern.

No file access, no global mutation. Pure function.
"""

from __future__ import annotations

import posixpath
import re
import urllib.parse
from dataclasses import dataclass
from typing import AbstractSet, Mapping

from memforge.frontmatter import has_frontmatter, _close_fence_index

# ---------------------------------------------------------------------------
# Regex patterns
# ---------------------------------------------------------------------------

# Image: ![alt](target)
_IMAGE_RE = re.compile(r"!\[([^\]]*?)\]\(([^)\n]+?)\)")

# Inline link: [label](target). Negative lookbehind for ! to exclude images.
_LINK_RE = re.compile(r"(?<!!)\[([^\]\n]+?)\]\(([^)\n]+?)\)")

# Wikilink: [[token]], [[token|label]], [[token#anchor]]
# Token is the text before the first | or #, stripped.
_WIKILINK_RE = re.compile(r"\[\[([^\]|\n]+?)(?:\|([^\]\n]*?))?\]\]")

# Reference definition: [ref]: target (line-start, multiline mode)
# May have 0 to 3 leading spaces.
_REF_DEF_RE = re.compile(r"^ {0,3}\[([^\]]+)\]:\s*(.+?)\s*$", re.MULTILINE)

# Reference link: [label][ref] — groups 1=label, 2=ref name
# Negative lookbehind for ! to exclude images handled separately.
_REF_LINK_RE = re.compile(r"(?<!!)\[([^\]]*?)\]\[([^\]]*?)\]")

# Reference-style image: ![alt][ref]
_REF_IMAGE_RE = re.compile(r"!\[([^\]]*?)\]\[([^\]]*?)\]")

# URL scheme check
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")

# Mem URI: mem:<uid>
_MEM_URI_RE = re.compile(r"^mem:([A-Za-z0-9_\-]+)$")

# Fenced code blocks (mirror audit.py _FENCE_RE)
_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.S)

# HTML comments (mirror audit.py _HTML_COMMENT_RE)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LinkChange:
    """A single link that was converted in the text."""

    line: int  # 1-based line of the original text where the link started
    kind: str  # "inline" | "image" | "wikilink" | "mem" | "reference" | "definition"
    original: str  # the exact original link text
    replacement: str  # "" for a removed definition line


@dataclass(frozen=True)
class LinkConversion:
    """Result of converting archive-resolving links in a text."""

    text: str
    changes: tuple[LinkChange, ...]


# ---------------------------------------------------------------------------
# Label normalization
# ---------------------------------------------------------------------------


def _norm_label(s: str) -> str:
    """Collapse internal whitespace runs to one space, strip, casefold."""
    return " ".join(s.split()).casefold()


# ---------------------------------------------------------------------------
# Mask computation
# ---------------------------------------------------------------------------


def _compute_code_span_masks(text: str) -> set[tuple[int, int]]:
    """Return a set of (start, end) spans for CommonMark inline code spans.

    A code span opens with a run of N backticks and closes at the next run of
    exactly N backticks (not part of a longer run). It may span lines within
    a paragraph. An opener with no matching closer is literal text, not a span.

    An opening backtick that is preceded by an odd number of consecutive
    backslashes is escaped (CommonMark: backslash-escaped backtick is a literal
    character) and cannot open a span. The rest of the run (if any) is treated
    as a run of length N-1 starting one character later. Backslash escapes do
    NOT apply to closing runs (CommonMark: backslash escapes do not work inside
    code spans).
    """

    def _is_escaped(pos: int) -> bool:
        """Return True if text[pos] is preceded by an odd number of backslashes."""
        bs = 0
        p = pos - 1
        while p >= 0 and text[p] == "\\":
            bs += 1
            p -= 1
        return bs % 2 == 1

    masks: set[tuple[int, int]] = set()
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "`":
            i += 1
            continue
        # If this backtick is backslash-escaped, it's literal. Treat the rest
        # of the run as a shorter run starting at i+1.
        if _is_escaped(i):
            i += 1
            continue
        # Count opening backticks
        j = i
        while j < n and text[j] == "`":
            j += 1
        opener_len = j - i
        # Search for a closing run of exactly opener_len backticks.
        # Scan forward run by run from j: find the next backtick, measure its
        # full run [c, e); if e - c == N it closes; otherwise continue from e.
        # NOTE: backslash escapes do NOT apply to closers (CommonMark: escapes
        # do not work inside code spans), so we don't call _is_escaped here.
        found = False
        pos = j
        while pos < n:
            if text[pos] != "`":
                pos += 1
                continue
            c = pos
            while pos < n and text[pos] == "`":
                pos += 1
            e = pos  # exclusive end of this backtick run
            if e - c == opener_len:
                # Valid code span: from i to e (inclusive of closing backticks)
                masks.add((i, e))
                i = e
                found = True
                break
            # Not a match — continue from the end of this run (never from
            # inside it).
        if not found:
            # No matching closer found — opener is literal text, not a span.
            i = j
    return masks


def _compute_fence_masks(text: str) -> set[tuple[int, int]]:
    """Return masks for fenced code blocks (``` and ~~~).

    Supports unclosed fences: a fence opens with >=3 backticks or tildes
    (at most 3 leading spaces) and closes at a later line holding only
    the same character repeated at least as many times (at most 3 leading
    spaces). An unclosed fence masks to the end of the text.
    """
    masks: set[tuple[int, int]] = set()
    lines = text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        line = lines[i]
        # Check for opening fence
        # CommonMark: 0-3 spaces, then 3+ backticks or tildes, then optional info string.
        # For backtick fences the info string must not contain a backtick.
        m = re.match(r"^ {0,3}(`{3,})([^`\n]*)$|^ {0,3}(~{3,})(.*)$", line)
        if not m:
            i += 1
            continue
        if m.group(1) is not None:
            fence_run = m.group(1)
        else:
            fence_run = m.group(3)
        fence_char = fence_run[0]
        fence_len = len(fence_run)
        start = sum(len(lines[j]) for j in range(i))
        # Find closing fence
        closed = False
        for j in range(i + 1, len(lines)):
            lm = re.match(r"^ {0,3}(" + re.escape(fence_char) + r"{" + str(fence_len) + r",})\s*$", lines[j])
            if lm:
                end = sum(len(lines[k]) for k in range(j)) + len(lines[j])
                masks.add((start, end))
                i = j + 1
                closed = True
                break
        if not closed:
            # Unclosed fence — mask to end of text
            masks.add((start, len(text)))
            break
    return masks


def _compute_masks(text: str) -> set[tuple[int, int]]:
    """Return a set of (start, end) spans that MUST be left unchanged.

    Masked regions: the leading YAML frontmatter block (when present), fenced
    code blocks (```` and ~~~), HTML comments (``<!-- -->``), and inline code
    spans (`` `...` ``).

    Spans are computed on the ORIGINAL text. They are exclusive on the right
    (like Python slices): ``text[start:end]`` is the masked region.
    """
    masks: set[tuple[int, int]] = set()

    # Leading frontmatter — compute first so we can offset subsequent scanners.
    fm_offset = 0
    if has_frontmatter(text):
        close_idx = _close_fence_index(text)
        if close_idx != -1:
            after = close_idx + 4  # past "\n---"
            if after < len(text) and text[after] == "\n":
                after += 1
            masks.add((0, after))
            fm_offset = after

    # Fenced code blocks (with unclosed fence support)
    # Only scan the portion after frontmatter; offset spans by fm_offset.
    if fm_offset == 0:
        fence_masks = _compute_fence_masks(text)
    else:
        fence_masks = {
            (s + fm_offset, e + fm_offset)
            for s, e in _compute_fence_masks(text[fm_offset:])
        }
    masks.update(fence_masks)

    # HTML comments — only scan the portion after frontmatter.
    if fm_offset == 0:
        for m in _HTML_COMMENT_RE.finditer(text):
            masks.add((m.start(), m.end()))
    else:
        for m in _HTML_COMMENT_RE.finditer(text[fm_offset:]):
            masks.add((m.start() + fm_offset, m.end() + fm_offset))

    # Inline code spans (CommonMark) — only scan the portion after frontmatter.
    if fm_offset == 0:
        code_masks = _compute_code_span_masks(text)
    else:
        code_masks = {
            (s + fm_offset, e + fm_offset)
            for s, e in _compute_code_span_masks(text[fm_offset:])
        }
    masks.update(code_masks)

    return masks


def _is_masked(pos: int, masks: set[tuple[int, int]]) -> bool:
    """Return True if *pos* falls inside any masked span."""
    return any(start <= pos < end for start, end in masks)


# ---------------------------------------------------------------------------
# Target resolution helpers
# ---------------------------------------------------------------------------


def _clean_target(raw_target: str) -> str | None:
    """Strip angle brackets, drop title, check scheme and absolute path.

    When the raw target starts with ``<``, take the text up to the first ``>``
    as the target (drop the brackets) and ignore the rest (title).
    Otherwise take the text up to the first whitespace.

    Returns cleaned target (with fragment and query stripped, unquoted) or
    None if the target should be ignored.
    """
    target = raw_target.strip()

    # Angle-bracketed target: <target> or <target> "title"
    if target.startswith("<"):
        close = target.find(">")
        if close == -1:
            return None
        target = target[1:close]
    elif not target:
        # A target of only spaces names nothing; the link check reports it.
        return ""
    else:
        # Drop trailing "title" part (anything after first whitespace)
        target = target.split(None, 1)[0]

    # Ignore targets with a URL scheme (except mem:)
    if _URL_SCHEME_RE.match(target) and not _MEM_URI_RE.match(target):
        return None

    # Ignore fragment-only targets
    if target.startswith("#"):
        return None

    # Ignore absolute paths
    if target.startswith("/"):
        return None

    # Strip fragment and query
    target = target.split("#", 1)[0]
    target = target.split("?", 1)[0]

    # Percent-decode
    target = urllib.parse.unquote(target)

    return target


def _resolve_to_abs(relpath: str, target: str) -> str | None:
    """Resolve *target* relative to the directory of *relpath*.

    Returns the normpath'd result, or None if the result escapes the folder.
    """
    base_dir = posixpath.dirname(relpath) if relpath else ""
    if not base_dir:
        resolved = posixpath.normpath(target)
    else:
        resolved = posixpath.normpath(posixpath.join(base_dir, target))

    if resolved.startswith("../") or resolved == "..":
        return None
    return resolved


def _is_archived(resolved: str, files: AbstractSet[str]) -> bool:
    """A path is archived when its first part is ``archive`` and in *files*."""
    parts = resolved.split("/")
    return bool(parts) and parts[0] == "archive" and resolved in files


def _line_number(text: str, pos: int) -> int:
    """Return the 1-based line number of *pos* in *text*."""
    return text[:pos].count("\n") + 1


# ---------------------------------------------------------------------------
# Wikilink resolution
# ---------------------------------------------------------------------------


def _wikilink_is_archived(token: str, files: AbstractSet[str]) -> bool | None:
    """Check if a wikilink token resolves to an archived path.

    Returns True/False, or None when no file matches.
    """
    if "/" in token:
        if not token.lower().endswith(".md"):
            candidate = token + ".md"
        else:
            candidate = token
        resolved = posixpath.normpath(candidate)
        if resolved.startswith("../") or resolved.startswith(".."):
            return None
        if resolved in files:
            return _is_archived(resolved, files)
        return None

    # No slash: match by basename.
    basename_target = token if token.lower().endswith(".md") else token + ".md"
    matching = [f for f in files if posixpath.basename(f) == basename_target]
    if not matching:
        return None
    return all(_is_archived(f, files) for f in matching)


def _wikilink_replacement(token: str, display: str | None) -> str:
    """Build plain-text replacement for an archived wikilink."""
    if display is not None:
        return display
    slug = token
    for prefix in (".archive/", "archive/"):
        if slug.startswith(prefix):
            slug = slug[len(prefix) :]
            break
    return slug


def _is_mem_uri(target: str) -> str | None:
    """If target is a mem: URI, return the uid; otherwise None."""
    m = _MEM_URI_RE.match(target)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Reference link scanning helpers
# ---------------------------------------------------------------------------


def _find_all_ref_spans(
    text: str,
) -> tuple[list[tuple[int, int, str, str]], list[tuple[int, int, str, str]], list[tuple[int, int, str]]]:
    """Scan *text* for all reference link forms.

    Returns three lists of (start, end, label, ref_name):
      - full references: [label][ref] (and image form ![label][ref])
      - collapsed refs:  [label][]   (and image form ![label][])
      - shortcut refs:   [ref]       (and image form ![ref])

    Shortcut refs exclude those inside other bracket constructs.
    """
    full_refs: list[tuple[int, int, str, str]] = []
    collapsed_refs: list[tuple[int, int, str, str]] = []
    shortcut_refs: list[tuple[int, int, str]] = []

    # Full references: [label][ref] and ![label][ref]
    # Require ref to be non-empty to avoid matching [label][] as a full ref.
    _ALL_FULL_REF_RE = re.compile(r"(?:(?<!!)\[([^\]]*?)\]|!\[([^\]]*?)\])\[([^\]]+?)\]")
    for m in _ALL_FULL_REF_RE.finditer(text):
        start = m.start()
        ref_part = m.group(3)
        if m.group(1) is not None:
            # Non-image: [label][ref]
            label = m.group(1)
            full_refs.append((start, m.end(), label, ref_part))
        else:
            # Image: ![label][ref]
            label = m.group(2)
            full_refs.append((start, m.end(), label, ref_part))

    # Collapsed refs: [label][] and ![label][]
    _ALL_COLLAPSED_RE = re.compile(r"(?:(?<!!)\[([^\]]*?)\]|!\[([^\]]*?)\])\[\]")
    for m in _ALL_COLLAPSED_RE.finditer(text):
        start = m.start()
        if m.group(1) is not None:
            label = m.group(1)
            collapsed_refs.append((start, m.end(), label, label))
        else:
            label = m.group(2)
            collapsed_refs.append((start, m.end(), label, label))

    # Build exclude spans for shortcut scan
    exclude_spans: set[tuple[int, int]] = set()
    for mo in _LINK_RE.finditer(text):
        exclude_spans.add((mo.start(), mo.end()))
    for mo in _IMAGE_RE.finditer(text):
        exclude_spans.add((mo.start(), mo.end()))
    for mo in _REF_DEF_RE.finditer(text):
        exclude_spans.add((mo.start(), mo.end()))
    for mo in _WIKILINK_RE.finditer(text):
        exclude_spans.add((mo.start(), mo.end()))
    for s, e, _, _ in full_refs:
        exclude_spans.add((s, e))
    for s, e, _, _ in collapsed_refs:
        exclude_spans.add((s, e))

    # Shortcut refs: [ref] and ![ref]
    # Match any [...] or ![alt] not in excluded spans, not followed by (...) or [...]
    _SHORTCUT_RE = re.compile(r"(?:(?<!!)\[([^\]\n]+?)\]|!\[([^\]]*?)\])")
    for m in _SHORTCUT_RE.finditer(text):
        start = m.start()
        if any(s <= start < e for s, e in exclude_spans):
            continue
        # Not followed by (
        after = m.end()
        rest_after = text[after:].lstrip()
        if rest_after.startswith("("):
            continue
        # Not followed by [
        rest2 = text[after:]
        if rest2.startswith("["):
            continue
        if m.group(1) is not None:
            shortcut_refs.append((start, m.end(), m.group(1)))
        else:
            shortcut_refs.append((start, m.end(), m.group(2)))

    return full_refs, collapsed_refs, shortcut_refs


# ---------------------------------------------------------------------------
# Main conversion
# ---------------------------------------------------------------------------


def convert_archive_links(
    text: str,
    relpath: str,
    files: AbstractSet[str],
    uid_to_relpath: Mapping[str, str],
) -> LinkConversion:
    """Convert links in *text* that resolve into ``archive/`` to plain text.

    Parameters
    ----------
    text : str
        The full text of a bundle file to process.
    relpath : str
        The file's folder-relative POSIX path (e.g. ``topic/note.md``).
    files : AbstractSet[str]
        Every file's folder-relative POSIX path in the folder, including files
        under ``archive/``, with any extension.
    uid_to_relpath : Mapping[str, str]
        Mapping from UID to folder-relative POSIX path of memory files.

    Returns
    -------
    LinkConversion
        The converted text and a tuple of changes.
    """
    if not text:
        return LinkConversion(text=text, changes=())

    masks = _compute_masks(text)

    # Collect all reference definitions that target archive/.
    # Map normalized ref name -> (def_start, def_end, original_text).
    archived_defs: dict[str, tuple[int, int, str, str]] = {}
    for m in _REF_DEF_RE.finditer(text):
        def_start = m.start()
        if _is_masked(def_start, masks):
            continue
        ref_name_raw = m.group(1)
        ref_name = _norm_label(ref_name_raw)
        raw_target = m.group(2)
        target = _clean_target(raw_target)
        if target is None:
            continue

        is_archived_target = False
        # Check as path link
        resolved = _resolve_to_abs(relpath, target)
        if resolved is not None and _is_archived(resolved, files):
            is_archived_target = True
        # Check as mem: URI
        if not is_archived_target:
            uid = _is_mem_uri(target)
            if uid is not None:
                uid_path = uid_to_relpath.get(uid)
                if uid_path is not None and _is_archived(uid_path, files):
                    is_archived_target = True

        if not is_archived_target:
            continue

        def_end = m.end()
        # Include the newline after the definition line (but not indentation before)
        if def_end < len(text) and text[def_end] == "\n":
            def_end += 1
        archived_defs[ref_name] = (def_start, def_end, m.group(), ref_name_raw)

    # ------------------------------------------------------------------
    # One left-to-right pass to collect all replacements.
    # Apply in reverse order so earlier positions stay valid.
    # ------------------------------------------------------------------
    ops: list[tuple[int, int, str]] = []  # (start, end, replacement)
    changes: list[LinkChange] = []

    # Helper to add a change+operation.
    def _add_op(start: int, end: int, kind: str, original: str, replacement: str) -> None:
        changes.append(LinkChange(
            line=_line_number(text, start),
            kind=kind,
            original=original,
            replacement=replacement,
        ))
        ops.append((start, end, replacement))

    # ---- Step 1: Images ----
    for m in _IMAGE_RE.finditer(text):
        start = m.start()
        if _is_masked(start, masks):
            continue
        target = _clean_target(m.group(2))
        if target is None:
            continue
        resolved = _resolve_to_abs(relpath, target)
        if resolved is not None and _is_archived(resolved, files):
            _add_op(start, m.end(), "image", m.group(), m.group(1))

    # ---- Step 2: Inline links and mem: links ----
    for m in _LINK_RE.finditer(text):
        start = m.start()
        if _is_masked(start, masks):
            continue
        label = m.group(1)
        target = _clean_target(m.group(2))
        if target is None:
            continue

        uid = _is_mem_uri(target)
        if uid is not None:
            uid_path = uid_to_relpath.get(uid)
            if uid_path is not None and _is_archived(uid_path, files):
                _add_op(start, m.end(), "mem", m.group(), label)
            continue

        resolved = _resolve_to_abs(relpath, target)
        if resolved is not None and _is_archived(resolved, files):
            _add_op(start, m.end(), "inline", m.group(), label)

    # ---- Step 3: Wikilinks ----
    for m in _WIKILINK_RE.finditer(text):
        start = m.start()
        if _is_masked(start, masks):
            continue
        raw_token = m.group(1).strip()
        # Token is the text before the first | or #, stripped.
        token = raw_token.split("#", 1)[0].strip()
        display = m.group(2)
        archived = _wikilink_is_archived(token, files)
        if archived is True:
            replacement = _wikilink_replacement(token, display)
            _add_op(start, m.end(), "wikilink", m.group(), replacement)

    # ---- Step 4: Reference-style images ----
    # ![alt][r], ![alt][], ![alt] shortcut
    full_refs, collapsed_refs, shortcut_refs = _find_all_ref_spans(text)

    # Full reference images: ![alt][r]
    for start, end, label, raw_ref in full_refs:
        if _is_masked(start, masks):
            continue
        if text[start] != "!":
            continue
        ref_name = _norm_label(raw_ref)
        if ref_name in archived_defs:
            _add_op(start, end, "image", text[start:end], label)

    # Collapsed reference images: ![alt][]
    for start, end, label, _raw_ref in collapsed_refs:
        if _is_masked(start, masks):
            continue
        if text[start] != "!":
            continue
        ref_name = _norm_label(label)
        if ref_name in archived_defs:
            _add_op(start, end, "image", text[start:end], label)

    # Shortcut images: ![alt]
    for start, end, label in shortcut_refs:
        if _is_masked(start, masks):
            continue
        if text[start] != "!":
            continue
        ref_name = _norm_label(label)
        if ref_name in archived_defs:
            _add_op(start, end, "image", text[start:end], label)

    # ---- Step 5: Reference links [label][ref] and [label][] ----
    for start, end, label, raw_ref in full_refs:
        if _is_masked(start, masks):
            continue
        if text[start] == "!":
            continue  # already handled above
        ref_name = _norm_label(raw_ref)
        if ref_name in archived_defs:
            _add_op(start, end, "reference", text[start:end], label)

    # ---- Step 6: Collapsed references [label][] ----
    for start, end, label, _raw_ref in collapsed_refs:
        if _is_masked(start, masks):
            continue
        if text[start] == "!":
            continue  # already handled above
        ref_name = _norm_label(label)
        if ref_name in archived_defs:
            _add_op(start, end, "reference", text[start:end], label)

    # ---- Step 7: Shortcut references [r] ----
    for start, end, label in shortcut_refs:
        if _is_masked(start, masks):
            continue
        if text[start] == "!":
            continue  # already handled above
        ref_name = _norm_label(label)
        if ref_name in archived_defs:
            _add_op(start, end, "reference", text[start:end], label)

    # ---- Step 8: Remove unused archived definitions ----
    # A definition is only removed when at least one reference link (full,
    # collapsed or shortcut — NOT a wikilink) that uses it was actually
    # converted, AND after conversion the text no longer contains any
    # remaining references to it.
    # Build the set of definitions that had a reference link converted.
    ref_defs_converted: set[str] = set()
    for _start, _end, _label, raw_ref in full_refs:
        ref_name = _norm_label(raw_ref)
        if ref_name in archived_defs:
            ref_defs_converted.add(ref_name)
    for _start, _end, _label, _raw_ref in collapsed_refs:
        ref_name = _norm_label(_label)
        if ref_name in archived_defs:
            ref_defs_converted.add(ref_name)
    for _start, _end, label in shortcut_refs:
        ref_name = _norm_label(label)
        if ref_name in archived_defs:
            ref_defs_converted.add(ref_name)

    # Build converted text to check for remaining references.
    converted_text = text
    for start, end, replacement in sorted(ops, key=lambda x: -x[0]):
        converted_text = converted_text[:start] + replacement + converted_text[end:]

    def _refs_in_text(txt: str) -> set[str]:
        """Return set of normalized ref names referenced in *txt*."""
        refs: set[str] = set()
        # Full refs [label][r] and ![label][r]
        # Require ref to be non-empty to avoid matching [label][].
        for m in re.finditer(r"\[([^\]]*?)\]\[([^\]]+?)\]", txt):
            refs.add(_norm_label(m.group(2)))
        for m in re.finditer(r"!\[([^\]]*?)\]\[([^\]]+?)\]", txt):
            refs.add(_norm_label(m.group(2)))
        # Collapsed [label][] and ![label][]
        for m in re.finditer(r"\[([^\]]*?)\]\[\]", txt):
            refs.add(_norm_label(m.group(1)))
        for m in re.finditer(r"!\[([^\]]*?)\]\[\]", txt):
            refs.add(_norm_label(m.group(1)))
        # Shortcut [r] and ![r]
        # Require content to not start with [ (to avoid matching [[ref]] at
        # position 0 which would give a distorted capture), but DON'T use
        # (?<!\[) lookbehind, because we want to match [ref] inside [[ref]]
        # at position 1 (capturing just ref).  Avoid matching definition
        # lines (colon after bracket).
        for m in re.finditer(r"\[([^\]\[][^\]\n]*?)\](?!\s*:)", txt):
            refs.add(_norm_label(m.group(1)))
        for m in re.finditer(r"!\[([^\]\[][^\]]*?)\](?!\s*:)", txt):
            refs.add(_norm_label(m.group(1)))
        return refs

    remaining_refs = _refs_in_text(converted_text)

    for ref_name in list(archived_defs.keys()):
        if ref_name not in ref_defs_converted:
            # No reference link was converted for this definition — keep it.
            continue
        if ref_name in remaining_refs:
            continue
        def_start, def_end, orig_text, _raw_name = archived_defs[ref_name]
        _add_op(def_start, def_end, "definition", orig_text, "")

    # ---- Apply all operations right-to-left ----
    result = text
    for start, end, replacement in sorted(ops, key=lambda x: -x[0]):
        result = result[:start] + replacement + result[end:]

    return LinkConversion(text=result, changes=tuple(changes))