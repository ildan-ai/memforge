"""OKF v0.3 index.md generator (SPEC.md §"Folder layout additions", OKF §8).

A pure function that builds ``index.md`` file text for every folder that holds
memory files in a MemForge 2.0 bundle. The caller supplies the entries and
receives a dict of ``{relpath: full_text}`` -- no file I/O, no side effects.
Deterministic: repeated calls with the same inputs produce equal output.

Spec references:
- SPEC.md §"Folder layout additions": ``index.md`` in every folder that
  holds memory files; root frontmatter with ``okf_version: "0.3"``, ``title``,
  ``description``, ``x-memforge-scope: local-store``; regeneration keeps
  existing root frontmatter.
- SPEC.md §"Index format": index ceiling (v2.0.0+).
- OKF §8: an index.md lists a directory's contents; a subdirectory index.md
  has no frontmatter; a root index.md may have frontmatter; the body has one
  or more sections, each under a heading.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Iterable, Mapping

try:
    import yaml
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "PyYAML is required for memforge.bundle_index. "
        "Install with: pip install PyYAML"
    ) from e

from memforge.bundle import read_memory
from memforge.cli._config import TIER_ORDER, tier_rank
from memforge.frontmatter import load_bounded

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class IndexFrontmatterError(ValueError):
    """The existing root ``index.md`` has malformed frontmatter.

    Raised when the block is a recognized (closed) ``---`` fence whose YAML
    does not parse as a mapping (e.g. a list, or an unparseable block), or
    whose content is a bare YAML scalar (``null``, ``~``, etc.) on a
    non-blank, non-comment line.
    """


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IndexEntry:
    """One memory file's location and frontmatter.

    ``relpath`` is the POSIX path relative to the bundle root.
    ``frontmatter`` is the raw frontmatter mapping as parsed from the file.
    """

    relpath: str
    frontmatter: Mapping[str, Any]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ROOT_DESCRIPTION = "MemForge memory store."

# Basenames (case-insensitive) that must never be listed (OKF §3.1).
_EXCLUDED_BASENAMES: frozenset[str] = frozenset(
    {"memory.md", "index.md", "log.md"}
)

# Value for x-memforge-scope in root frontmatter.
_SCOPE = "local-store"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ExistingBlockInfo:
    """Parsed info about an existing root frontmatter block.

    ``raw_text`` is the content between the opening and closing ``---``
    fences, preserved byte-for-byte (not normalized).  ``line_ending`` is
    ``"\\r\\n"`` or ``"\\n"`` as detected from the opening fence line.
    """

    raw_text: str
    line_ending: str


def _path_parts(relpath: str) -> list[str]:
    return PurePosixPath(relpath).parts


def _stem(relpath: str) -> str:
    return PurePosixPath(relpath).stem


def _should_ignore(relpath: str) -> bool:
    """True when the entry is outside the bundle or must be ignored.

    Ignored entries:
    - A path whose first part is ``archive`` (bare, no dot prefix).
    - A path with any dot-prefixed part (``.archive``, ``.hidden``, etc.).
    """
    parts = _path_parts(relpath)
    if not parts:
        return True
    if parts[0] == "archive":
        return True
    return any(p.startswith(".") for p in parts)


def _escape_label(label: str) -> str:
    """Escape a display label for safe use in Markdown link text and headings.

    Same escaping as ``_title_for``: backslash first, then ``[`` and ``]``;
    runs of ``\\r``/``\\n`` become one space; strip.
    """
    cleaned = re.sub(r"[\r\n]+", " ", label).strip()
    result = cleaned.replace("\\", "\\\\")
    result = result.replace("[", "\\[")
    result = result.replace("]", "\\]")
    return result


def _folder_of(relpath: str) -> str:
    """The folder part of a path relative to the bundle root.

    ``"topic/a.md"`` -> ``"topic/"``.
    ``"README.md"`` -> ``""`` (root).
    """
    p = PurePosixPath(relpath)
    parent = str(p.parent)
    if parent == ".":
        return ""
    return parent + "/"


def _ancestor_folders(folder: str) -> list[str]:
    """List every ancestor folder of ``folder``, excluding the folder itself.

    ``""`` (root) -> [].
    ``"topic/"`` -> [].
    ``"topic/deep/"`` -> ["topic/"].
    """
    if not folder:
        return []
    parts = folder.rstrip("/").split("/")
    result: list[str] = []
    for i in range(len(parts) - 1):
        result.append("/".join(parts[: i + 1]) + "/")
    return result


def _title_for(fm: Mapping[str, Any], relpath: str) -> str:
    """Resolve the display title for a memory entry.

    Priority:
    1. ``fm["title"]`` if a non-empty string.
    2. ``fm["x-memforge-name"]`` if a non-empty string.
    3. ``fm["name"]`` if a non-empty string.
    4. The file stem.

    Replace each run of ``\\r`` and ``\\n`` characters with one space, then
    strip. If the result is empty after collapsing, fall back to the stem.
    Escape ``\\`` first, then ``[`` and ``]``, with a backslash.
    """
    raw: Any = None
    for key in ("title", "x-memforge-name", "name"):
        val = fm.get(key)
        if isinstance(val, str) and val:
            raw = val
            break
    if raw is None:
        raw = _stem(relpath)

    # Collapse runs of \r and \n to a single space, then strip.
    cleaned = re.sub(r"[\r\n]+", " ", raw).strip()
    if not cleaned:
        cleaned = _stem(relpath)

    # Escape special characters for Markdown link text.
    result = cleaned.replace("\\", "\\\\")
    result = result.replace("[", "\\[")
    result = result.replace("]", "\\]")
    return result


def _link_to(relpath: str, from_folder: str) -> str:
    """Relative link from *from_folder* to the file at *relpath*.

    Each path segment is percent-encoded with ``urllib.parse.quote(s, safe="")``.
    """
    target = PurePosixPath(relpath)
    source = PurePosixPath(from_folder.rstrip("/")) if from_folder else PurePosixPath(".")
    try:
        relative = target.relative_to(source)
    except ValueError:
        # Compute manually when not under source.
        target_parts = target.parts
        source_parts = source.parts
        i = 0
        while (
            i < len(source_parts)
            and i < len(target_parts)
            and source_parts[i] == target_parts[i]
        ):
            i += 1
        up = [".."] * (len(source_parts) - i)
        down = list(target_parts[i:])
        relative = PurePosixPath(*up, *down)
    encoded = [_quote_segment(p) for p in relative.parts]
    return "/".join(encoded)


def _quote_segment(segment: str) -> str:
    return urllib.parse.quote(segment, safe="")


def _link_to_subfolder(name: str, from_folder: str) -> str:
    """Relative link from *from_folder* to subdirectory *name*.

    The link ends with ``/``. The link is relative to the folder that holds
    the index.md being written (``from_folder``), so only the subfolder name
    itself is needed.
    """
    return _quote_segment(name) + "/"


def _is_excluded_basename(relpath: str) -> bool:
    """True when the basename (casefolded) is a reserved name that must not be
    listed as a memory entry: MEMORY.md, index.md, log.md (any case)."""
    return PurePosixPath(relpath).name.casefold() in _EXCLUDED_BASENAMES


def _existing_keys(existing_block: str | None) -> frozenset[str]:
    """Return the keys present in an existing frontmatter block."""
    if existing_block is None or not existing_block.strip():
        return frozenset()
    try:
        loaded = load_bounded(existing_block)
    except yaml.YAMLError:
        return frozenset()
    # None (bare scalar like null/~) and non-dict both yield no known keys.
    if not isinstance(loaded, dict):
        return frozenset()
    return frozenset(loaded.keys())


def _load_existing_fm(existing_block: str | None) -> dict[str, Any] | None:
    """Load the existing frontmatter as a dict, or None on failure."""
    if existing_block is None or not existing_block.strip():
        return None
    try:
        loaded = load_bounded(existing_block)
    except yaml.YAMLError:
        return None
    if not isinstance(loaded, dict):
        return None
    return loaded


def _parse_existing_block(
    existing_root_index: str | None,
) -> _ExistingBlockInfo | None:
    """Extract the frontmatter block from an existing root index.md.

    Returns an ``_ExistingBlockInfo`` when a valid ``---`` … ``---`` pair is
    found and its content is a YAML mapping (or the empty/comment-only mapping).
    Returns ``None`` when there is no frontmatter block (no opening fence, or an
    opening ``---`` with no corresponding closing fence).

    Raises ``IndexFrontmatterError`` when the frontmatter is a recognised
    closed block whose content does not represent a YAML mapping:
    - unparseable YAML,
    - a YAML list or other non-mapping,
    - a bare YAML scalar (``null``, ``~``, etc.) on a non-blank, non-comment
      line.
    """
    if existing_root_index is None:
        return None

    text = existing_root_index

    # ---- Detect opening fence and line ending -------------------------------
    if text.startswith("---\r\n"):
        le = "\r\n"
        opening_len = 5
    elif text.startswith("---\n"):
        le = "\n"
        opening_len = 4
    else:
        return None

    remaining = text[opening_len:]

    # ---- Find the closing fence ---------------------------------------------
    # Scan line by line after the opening fence.  The FIRST line whose content
    # (without its trailing \n or \r\n) is exactly "---" closes the block.
    # A line like "---x" or " ---" or "----" does not close it.

    def _block_from_lines() -> tuple[int | None, str | None]:
        """Scan *remaining* line by line.

        Returns ``(close_byte_offset, block_text)`` where *block_text* is the
        content up to (not including) the closing fence line, or ``(None, None)``
        when no closing fence is found.  An empty block (closing fence right
        after opening) returns ``(0, "")``.
        """
        sep = "\r\n" if le == "\r\n" else "\n"
        pos = 0
        while pos < len(remaining):
            next_nl = remaining.find(sep, pos)
            line_end = next_nl if next_nl != -1 else len(remaining)
            if remaining[pos:line_end] == "---":
                # Found the closing fence.  Block is everything before *pos*.
                if pos == 0:
                    return 0, ""
                return 0, remaining[:pos]
            if next_nl == -1:
                break
            pos = next_nl + len(sep)
        return None, None

    close_offset, block = _block_from_lines()
    if close_offset is None:
        # No closing fence – not a frontmatter block.
        return None

    if block == "":
        # Empty block: closing fence is the very next line.
        return _ExistingBlockInfo(raw_text="", line_ending=le)

    # ---- Validate -----------------------------------------------------------
    try:
        loaded = load_bounded(block)
    except yaml.YAMLError as e:
        raise IndexFrontmatterError(
            f"existing root index.md frontmatter is unparseable: {e}"
        ) from None

    if loaded is not None and not isinstance(loaded, dict):
        raise IndexFrontmatterError(
            f"existing root index.md frontmatter is a {type(loaded).__name__}, "
            "not a mapping"
        )

    if loaded is None:
        # A bare YAML scalar (null, ~, …).  Only acceptable when every line
        # is blank or a comment.
        for line in block.split("\n"):
            cleaned = line.strip().rstrip("\r")
            if cleaned and not cleaned.startswith("#"):
                raise IndexFrontmatterError(
                    "existing root index.md frontmatter is null/None, "
                    "not a mapping"
                )
        # Empty or comment-only → treat as empty mapping below.

    return _ExistingBlockInfo(raw_text=block, line_ending=le)


def _render_root_frontmatter(
    title: str,
    description: str,
    existing_block: _ExistingBlockInfo | None,
) -> str:
    """Render the frontmatter *content* (text between fences) for root index.md.

    When *existing_block* is given, keep every byte between the fences
    unchanged.  Append only the missing keys among ``okf_version``, ``title``,
    ``description``, ``x-memforge-scope``, using the existing block's line
    ending.  Never remove a key.

    For the generated keys use ``okf_version: "0.3"`` (quoted), and write
    ``title`` and ``description`` with ``json.dumps(value, ensure_ascii=False)``
    (a valid YAML double-quoted string).

    The returned string ends with a line ending (``\\n`` for fresh frontmatter,
    or the existing block's line ending when one exists).
    """
    if existing_block is None:
        # Fresh frontmatter – use \n
        lines: list[str] = [
            'okf_version: "0.3"',
            f"title: {json.dumps(title, ensure_ascii=False)}",
            f"description: {json.dumps(description, ensure_ascii=False)}",
            f"x-memforge-scope: {_SCOPE}",
        ]
        return "\n".join(lines) + "\n"

    if not existing_block.raw_text:
        # Empty existing block – use its line ending for generated content.
        le = existing_block.line_ending
        lines: list[str] = [
            'okf_version: "0.3"',
            f"title: {json.dumps(title, ensure_ascii=False)}",
            f"description: {json.dumps(description, ensure_ascii=False)}",
            f"x-memforge-scope: {_SCOPE}",
        ]
        return le.join(lines) + le

    # Existing block: keep bytes verbatim.
    raw = existing_block.raw_text
    le = existing_block.line_ending

    known = _existing_keys(raw)

    # Append missing keys in the defined order.
    missing: list[str] = []
    if "okf_version" not in known:
        missing.append('okf_version: "0.3"')
    if "title" not in known:
        missing.append(f"title: {json.dumps(title, ensure_ascii=False)}")
    if "description" not in known:
        missing.append(f"description: {json.dumps(description, ensure_ascii=False)}")
    if "x-memforge-scope" not in known:
        missing.append(f"x-memforge-scope: {_SCOPE}")

    if not missing:
        return raw

    # If the kept bytes do not end with a line ending, insert one.
    if raw.endswith("\r\n") or raw.endswith("\n"):
        result = raw
    else:
        result = raw + le

    result += le.join(missing) + le
    return result


def _is_listable_entry(fm: Mapping[str, Any], ceiling_rank: int) -> bool:
    """Determine whether a memory entry passes the filtering rules for listing.

    An entry is excluded when:
    - ``read_memory(fm).unreadable`` is true (access conflict).
    - ``access`` is set (not None and not empty).
    - The higher of the bare and prefixed sensitivity labels (SPEC reader
      rule 3) ranks above the ceiling.

    The access checks mirror ``bundle.read_memory`` inline; the sensitivity
    label comes from it.
    """
    # -- Access conflict (unreadable) --
    bare_acc = fm.get("access")
    pref_acc = fm.get("x-memforge-access")
    if bare_acc is not None and pref_acc is not None and bare_acc != pref_acc:
        return False

    # -- Access set (not None and not empty) --
    if bare_acc is not None and bare_acc != "":
        return False
    if pref_acc is not None and pref_acc != "":
        return False

    # -- Sensitivity ceiling --
    sensitivity = read_memory(dict(fm)).sensitivity
    if not isinstance(sensitivity, str):
        sensitivity = "internal"
    try:
        rank = tier_rank(sensitivity)
    except Exception:
        rank = tier_rank("internal")
    if rank > ceiling_rank:
        return False

    return True


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def build_indexes(
    entries: Iterable[IndexEntry],
    *,
    root_title: str = "Memory Index",
    ceiling: str = "internal",
    existing_root_index: str | None = None,
) -> dict[str, str]:
    """Build ``index.md`` file text for every folder that qualifies.

    Parameters
    ----------
    entries:
        Memory file entries in the bundle. Each carries a POSIX relative path
        and its frontmatter mapping.
    root_title:
        The ``title`` frontmatter key for the root ``index.md``.
    ceiling:
        The highest sensitivity tier to include. Must be one of ``TIER_ORDER``.
    existing_root_index:
        When given, the current text of the root ``index.md``. Its frontmatter
        (if any) is kept unchanged, with only the four generated keys appended
        when missing.

    Returns
    -------
    dict[str, str]
        ``{relpath: full_file_text}``, for example
        ``{"index.md": ..., "topic/index.md": ..., "topic/deep/index.md": ...}``.
        Insertion order is sorted by key for determinism.

    Raises
    ------
    ValueError
        When *ceiling* is not one of ``TIER_ORDER``, or when an entry relpath
        is absolute, contains ``\\\\``, or has an empty, ``.`` or ``..`` part.
    IndexFrontmatterError
        When *existing_root_index* has a recognised frontmatter block that is
        not a YAML mapping or fails to parse.
    """
    if ceiling not in TIER_ORDER:
        raise ValueError(
            f"ceiling {ceiling!r} is not one of {TIER_ORDER}"
        )

    ceiling_rank = tier_rank(ceiling)

    # -- Parse existing root frontmatter --
    existing_block_info = _parse_existing_block(existing_root_index)
    root_le = existing_block_info.line_ending if existing_block_info else "\n"

    # -- Filter and classify entries --
    # Build: (folder, relpath, fm, is_listed, title, link)
    entry_infos: list[tuple[str, str, Mapping[str, Any], bool, str, str]] = []

    # Track seen relpaths for duplicate detection (after validation).
    _seen_relpaths: set[str] = set()

    for entry in entries:
        # ---- Relpath contract (validated FIRST, before ignore rules) -------
        relpath = entry.relpath
        if relpath.startswith("/"):
            raise ValueError(f"entry relpath {relpath!r} is absolute")
        if "\\" in relpath:
            raise ValueError(f"entry relpath {relpath!r} contains backslash")
        parts = relpath.split("/")
        for part in parts:
            if part in ("", ".", ".."):
                raise ValueError(
                    f"entry relpath {relpath!r} has invalid part {part!r}"
                )

        # ---- Duplicate relpath (after validation, before ignore rules) -------
        if relpath in _seen_relpaths:
            raise ValueError(
                f"duplicate entry relpath {relpath!r}"
            )
        _seen_relpaths.add(relpath)

        if _should_ignore(entry.relpath):
            continue
        if _is_excluded_basename(entry.relpath):
            continue

        fm = entry.frontmatter
        folder = _folder_of(relpath)
        is_listed = _is_listable_entry(fm, ceiling_rank)
        title = _title_for(fm, relpath)
        link = _link_to(relpath, folder)

        entry_infos.append((folder, relpath, fm, is_listed, title, link))

    # -- Determine qualifying folders --
    # Every folder that holds at least one entry (any entry that wasn't
    # globally ignored) qualifies, including intermediate parent folders.
    # The root always qualifies.
    qualifying: set[str] = {""}
    for folder, _, _, _, _, _ in entry_infos:
        qualifying.add(folder)
        qualifying.update(_ancestor_folders(folder))

    # -- Determine which subfolders get listed in their parent --
    # A subfolder is listed when it holds at least one *listed* memory at
    # any depth within it.
    # Build: parent_folder -> set of subfolder names (immediate children)
    listed_subdirs: dict[str, set[str]] = {}
    for folder, _, _, is_listed, _, _ in entry_infos:
        if not is_listed or not folder:
            continue
        parts = folder.rstrip("/").split("/")
        for i in range(len(parts)):
            parent = "/".join(parts[:i])
            parent = parent + "/" if parent else ""
            child = parts[i]
            listed_subdirs.setdefault(parent, set()).add(child)

    # -- Build output --
    result: dict[str, str] = {}

    for folder in sorted(qualifying, key=lambda f: (f.split("/"), f)):
        is_root = folder == ""

        # Memories directly in this folder.
        # (title, link, sort_key=casefold, sort_key2=raw_relpath)
        memories: list[tuple[str, str, str, str]] = []
        for ef, rp, _, is_listed, title, link in entry_infos:
            if ef == folder and is_listed:
                memories.append((title, link, title.casefold(), rp))

        # Subfolders of this folder.
        subs: list[tuple[str, str]] = []  # (name, link)
        for child in sorted(listed_subdirs.get(folder, set())):
            sub_link = _link_to_subfolder(child, folder)
            subs.append((_escape_label(child), sub_link))

        # Sort.
        # Memories: (title casefold, raw relpath) – tie-break uses relpath,
        # not the encoded link.
        memories.sort(key=lambda x: (x[2], x[3]))
        subs.sort(key=lambda x: (x[0].casefold(), x[0]))

        # Heading.
        if is_root:
            existing_fm = _load_existing_fm(
                existing_block_info.raw_text if existing_block_info else None
            )
            if existing_fm is not None and "title" in existing_fm:
                heading = str(existing_fm["title"])
            else:
                heading = root_title
        else:
            raw_name = folder.rstrip("/").rsplit("/", 1)[-1]
            heading = _escape_label(raw_name)

        # Body.
        body_lines: list[str] = [f"# {heading}"]
        if memories or subs:
            body_lines.append("")
            for title, link, _, _ in memories:
                body_lines.append(f"- [{title}]({link})")
            for name, link in subs:
                body_lines.append(f"- [{name}]({link})")
        body = "\n".join(body_lines) + "\n"

        # Assemble file.
        if is_root:
            fm_block = _render_root_frontmatter(
                root_title, ROOT_DESCRIPTION, existing_block_info
            )
            full = "---" + root_le + fm_block + "---" + root_le + body
        else:
            full = body

        index_path = folder + "index.md" if folder else "index.md"
        result[index_path] = full

    return dict(sorted(result.items()))