"""Tests for memforge.bundle_index (pure index.md generator).

See SPEC.md §"Folder layout additions" and §"Index format" (index ceiling).
Each test uses plain dict frontmatter, no file I/O. ``read_memory`` is not
called; the filtering rules are replicated inline via ``_is_listable_entry``.
"""

from __future__ import annotations

import json
import urllib.parse
from typing import Any

import pytest

from memforge.bundle_index import (
    ROOT_DESCRIPTION,
    IndexEntry,
    IndexFrontmatterError,
    build_indexes,
)
from memforge.cli._config import TIER_ORDER


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def entry(relpath: str, **fm: Any) -> IndexEntry:
    """Shorthand to build an IndexEntry from keyword arguments."""
    return IndexEntry(relpath=relpath, frontmatter=fm)


def _root_fm_block() -> str:
    """The standard root frontmatter block content (between fences)."""
    return (
        'okf_version: "0.3"\n'
        f"title: {json.dumps('Memory Index', ensure_ascii=False)}\n"
        f"description: {json.dumps(ROOT_DESCRIPTION, ensure_ascii=False)}\n"
        "x-memforge-scope: local-store\n"
    )


def _root_index(*, heading: str = "Memory Index") -> str:
    """Full root index.md with default frontmatter and given heading."""
    return "---\n" + _root_fm_block() + "---\n" + f"# {heading}\n"


# ---------------------------------------------------------------------------
# Flat folder: two public/internal memories
# ---------------------------------------------------------------------------


def test_flat_folder():
    """Two public memories in root produce ``index.md`` with frontmatter
    (four keys, ``okf_version: "0.3"``), heading ``# Memory Index``, lines
    sorted by title casefold."""
    entries = [
        entry("plan.md", name="Plan", sensitivity="public"),
        entry("alpha.md", name="Alpha", sensitivity="internal"),
    ]
    result = build_indexes(entries)
    assert list(result.keys()) == ["index.md"]

    text = result["index.md"]
    assert text.startswith("---\n")
    assert 'okf_version: "0.3"' in text
    assert "title: " in text
    assert "description: " in text
    assert "x-memforge-scope: local-store" in text

    body = text.split("---\n", 2)[2] if text.count("---\n") >= 2 else ""
    lines = body.strip().split("\n")
    assert lines[0] == "# Memory Index"
    # Sorted by title casefold: "Alpha" before "Plan"
    assert lines[1] == ""
    assert lines[2] == "- [Alpha](alpha.md)"
    assert lines[3] == "- [Plan](plan.md)"


# ---------------------------------------------------------------------------
# Nested folders
# ---------------------------------------------------------------------------


def test_nested():
    """``topic/README.md``, ``topic/a.md``, ``topic/deep/b.md``:
    - Root index.md lists ``- [topic](topic/)``.
    - ``topic/index.md`` has no frontmatter, heading ``# topic``, lists
      README and a, then ``- [deep](deep/)``.
    - ``topic/deep/index.md`` exists."""
    entries = [
        entry("topic/README.md", name="Topic Summary", sensitivity="public"),
        entry("topic/a.md", name="Alpha", sensitivity="internal"),
        entry("topic/deep/b.md", name="Bravo", sensitivity="public"),
    ]
    result = build_indexes(entries)
    assert list(result.keys()) == [
        "index.md",
        "topic/deep/index.md",
        "topic/index.md",
    ]

    # Root index.md
    root = result["index.md"]
    assert "---\n" in root
    assert "# Memory Index" in root
    assert "- [topic](topic/)" in root

    # topic/index.md -- no frontmatter
    topic_idx = result["topic/index.md"]
    assert not topic_idx.startswith("---\n")
    assert topic_idx.startswith("# topic\n")
    # Lists README, Alpha, then subfolder deep
    lines = topic_idx.strip().split("\n")
    assert lines[0] == "# topic"
    assert lines[1] == ""
    assert lines[2] == "- [Alpha](a.md)"
    assert lines[3] == "- [Topic Summary](README.md)"
    assert lines[4] == "- [deep](deep/)"

    # topic/deep/index.md
    deep_idx = result["topic/deep/index.md"]
    assert not deep_idx.startswith("---\n")
    assert deep_idx.startswith("# deep\n")
    assert "- [Bravo](b.md)" in deep_idx


# ---------------------------------------------------------------------------
# Ceiling
# ---------------------------------------------------------------------------


def test_ceiling_default_excludes_restricted():
    """A ``restricted`` memory is not listed under the default ceiling
    (``internal``); a ``privileged`` one is also excluded."""
    entries = [
        entry("public.md", name="Public", sensitivity="public"),
        entry("internal.md", name="Internal", sensitivity="internal"),
        entry("restricted.md", name="Restricted", sensitivity="restricted"),
        entry("privileged.md", name="Privileged", sensitivity="privileged"),
    ]
    result = build_indexes(entries)
    root = result["index.md"]
    assert "- [Public](public.md)" in root
    assert "- [Internal](internal.md)" in root
    assert "- [Restricted]" not in root
    assert "- [Privileged]" not in root


def test_ceiling_restricted_includes_restricted():
    """With ``ceiling="restricted"``, a ``restricted`` memory IS listed, but
    ``privileged`` is still excluded."""
    entries = [
        entry("public.md", name="Public", sensitivity="public"),
        entry("restricted.md", name="Restricted", sensitivity="restricted"),
        entry("privileged.md", name="Privileged", sensitivity="privileged"),
    ]
    result = build_indexes(entries, ceiling="restricted")
    root = result["index.md"]
    assert "- [Public](public.md)" in root
    assert "- [Restricted](restricted.md)" in root
    assert "- [Privileged]" not in root


# ---------------------------------------------------------------------------
# Folder with only restricted memory: heading only, parent does not list it
# ---------------------------------------------------------------------------


def test_restricted_only_folder():
    """A folder whose only memory is restricted gets an index.md with the
    heading only, and its parent does NOT list it as a subfolder."""
    entries = [
        entry("public.md", name="Public", sensitivity="public"),
        entry("secret/note.md", name="Secret", sensitivity="restricted"),
    ]
    result = build_indexes(entries)
    # Root lists only Public
    root = result["index.md"]
    assert "- [Public](public.md)" in root
    assert "- [secret]" not in root

    # secret/index.md exists with heading only
    secret_idx = result.get("secret/index.md")
    assert secret_idx is not None
    assert secret_idx.strip() == "# secret"

    # With ceiling="restricted", the folder IS listed
    result2 = build_indexes(entries, ceiling="restricted")
    root2 = result2["index.md"]
    assert "- [Public](public.md)" in root2
    assert "- [secret](secret/)" in root2


# ---------------------------------------------------------------------------
# Access labels
# ---------------------------------------------------------------------------


def test_access_label_excludes():
    """A memory with ``access`` set (not None, not empty) is not listed."""
    entries = [
        entry("public.md", name="Public", sensitivity="public"),
        entry(
            "team.md",
            name="Team Only",
            sensitivity="internal",
            access="team-a",
        ),
    ]
    result = build_indexes(entries)
    root = result["index.md"]
    assert "- [Public](public.md)" in root
    assert "- [Team Only]" not in root


def test_access_conflict_excludes():
    """A bare access differing from ``x-memforge-access`` makes the entry
    unreadable (access conflict) and it is not listed."""
    entries = [
        entry(
            "conflict.md",
            name="Conflict",
            sensitivity="internal",
            access="team-a",
            **{"x-memforge-access": "team-b"},  # noqa
        ),
        entry("ok.md", name="Ok", sensitivity="public"),
    ]
    result = build_indexes(entries)
    root = result["index.md"]
    assert "- [Ok](ok.md)" in root
    assert "- [Conflict]" not in root


# ---------------------------------------------------------------------------
# Excluded names and ignored paths
# ---------------------------------------------------------------------------


def test_excluded_basenames():
    """MEMORY.md, index.md, and Log.md entries are never listed."""
    entries = [
        entry("MEMORY.md", name="Memory", sensitivity="public"),
        entry("index.md", name="Index", sensitivity="public"),
        entry("Log.md", name="Log", sensitivity="public"),
        entry("real.md", name="Real", sensitivity="public"),
    ]
    result = build_indexes(entries)
    root = result["index.md"]
    assert "- [Real](real.md)" in root
    assert "- [Memory]" not in root
    assert "- [Index]" not in root
    assert "- [Log]" not in root


def test_ignored_paths():
    """``archive/x.md``, ``.archive/x.md``, and ``.hidden/y.md`` entries are
    ignored entirely (no ``archive/index.md`` produced)."""
    entries = [
        entry("archive/x.md", name="Archived", sensitivity="public"),
        entry(".archive/x.md", name="Dot Archived", sensitivity="public"),
        entry(".hidden/y.md", name="Hidden", sensitivity="public"),
        entry("real.md", name="Real", sensitivity="public"),
    ]
    result = build_indexes(entries)
    assert list(result.keys()) == ["index.md"]
    root = result["index.md"]
    assert "- [Real](real.md)" in root
    assert "- [Archived]" not in root
    assert "- [Dot Archived]" not in root
    assert "- [Hidden]" not in root


# ---------------------------------------------------------------------------
# Title fallback chain and escaping
# ---------------------------------------------------------------------------


def test_title_fallback():
    """Title fallback: title, x-memforge-name, name, stem."""
    entries = [
        entry("a.md", title="Title Wins", sensitivity="public"),
        entry("b.md", **{"x-memforge-name": "XName Wins"}, sensitivity="public"),
        entry("c.md", name="Name Wins", sensitivity="public"),
        entry("d.md", sensitivity="public"),  # stem: d
    ]
    result = build_indexes(entries)
    root = result["index.md"]
    assert "- [Title Wins](a.md)" in root
    assert "- [XName Wins](b.md)" in root
    assert "- [Name Wins](c.md)" in root
    assert "- [d](d.md)" in root


def test_title_escaping():
    """Brackets, backslashes, newlines are escaped/collapsed."""
    entries = [
        entry(
            "escape.md",
            name="a [b] \\c",
            sensitivity="public",
        ),
        entry(
            "newline.md",
            name="line1\nline2",
            sensitivity="public",
        ),
    ]
    result = build_indexes(entries)
    root = result["index.md"]
    assert "- [a \\[b\\] \\\\c](escape.md)" in root
    assert "- [line1 line2](newline.md)" in root


def test_title_crlf_run():
    """A title with ``\\r\\n`` runs is collapsed to a single space."""
    entries = [
        entry(
            "crlf_run.md",
            name="one\r\ntwo",
            sensitivity="public",
        ),
        entry(
            "crlf_multi.md",
            name="a\r\n\r\nb",
            sensitivity="public",
        ),
    ]
    result = build_indexes(entries)
    root = result["index.md"]
    assert "- [one two](crlf_run.md)" in root
    assert "- [a b](crlf_multi.md)" in root


# ---------------------------------------------------------------------------
# Percent-encoding
# ---------------------------------------------------------------------------


def test_percent_encoding():
    """Spaces and unicode characters in paths are percent-encoded."""
    entries = [
        entry("my note.md", name="My Note", sensitivity="public"),
        entry("topic/\u00fc.md", name="Umlaut", sensitivity="public"),
    ]
    result = build_indexes(entries)
    root = result["index.md"]
    assert "- [My Note](my%20note.md)" in root
    assert "- [topic](topic/)" in root

    # topic/index.md should list the file with a percent-encoded link
    topic_idx = result["topic/index.md"]
    assert "- [Umlaut](%C3%BC.md)" in topic_idx


# ---------------------------------------------------------------------------
# Existing root frontmatter preservation
# ---------------------------------------------------------------------------


def test_existing_root_frontmatter_kept():
    """An existing root index.md with ``okf_version: "0.2"``, ``title: Mine``,
    ``license: CC-BY-4.0``, ``x-acme: 1`` and an old body keeps those four
    lines verbatim and in order, adds only ``description`` and
    ``x-memforge-scope``, heading from existing ``title``, old body gone."""
    existing = (
        "---\n"
        'okf_version: "0.2"\n'
        "title: Mine\n"
        "license: CC-BY-4.0\n"
        "x-acme: 1\n"
        "---\n"
        "# Old heading\n"
        "\n"
        "old body content\n"
    )
    entries = [
        entry("a.md", name="A", sensitivity="public"),
    ]
    result = build_indexes(
        entries,
        root_title="Should Not Be Used",
        existing_root_index=existing,
    )
    root = result["index.md"]

    # Frontmatter block should contain the original keys in order.
    fm_text = root.split("---\n")[1]
    lines = fm_text.strip().split("\n")
    # okf_version kept first, title second, license third, x-acme fourth
    assert lines[0] == 'okf_version: "0.2"'
    assert lines[1] == "title: Mine"
    assert lines[2] == "license: CC-BY-4.0"
    assert lines[3] == "x-acme: 1"
    # Then the two missing keys: description and x-memforge-scope
    # (okf_version and title are already present)
    assert lines[4] == f"description: {json.dumps(ROOT_DESCRIPTION, ensure_ascii=False)}"
    assert lines[5] == "x-memforge-scope: local-store"

    # Heading should be "Mine" (from existing title)
    body = root.split("---\n", 2)[2]
    assert body.startswith("# Mine\n")
    assert "old body content" not in root


def test_existing_root_frontmatter_crlf():
    """CRLF existing root frontmatter:

    Input ``"---\\r\\ntitle: Mine\\r\\nx-acme: 1\\r\\n\\r\\n---\\r\\nold\"``
    keeps the original bytes exactly.  The output starts with
    ``"---\\r\\ntitle: Mine\\r\\nx-acme: 1\\r\\n\\r\\n"`` and the appended
    keys end with ``\\r\\n``.
    """
    existing = "---\r\ntitle: Mine\r\nx-acme: 1\r\n\r\n---\r\nold\r\n"
    entries = [entry("a.md", name="A", sensitivity="public")]
    result = build_indexes(
        entries,
        root_title="Test",
        existing_root_index=existing,
    )
    root = result["index.md"]

    # The frontmatter part up to the second closing fence must start with
    # the original bytes preserved exactly.
    prefix = "---\r\ntitle: Mine\r\nx-acme: 1\r\n\r\n"
    assert root.startswith(prefix), f"expected prefix {prefix!r}, got {root[:60]!r}"

    # Appended keys (description, x-memforge-scope, okf_version is missing
    # since ``title`` is present but ``okf_version`` is not) must end with
    # \r\n.
    # Extract the frontmatter content between the two fences.
    fm_content = root[len("---\r\n") : root.index("\r\n---\r\n")]
    for line in fm_content.split("\r\n"):
        if line.startswith("description:") or line.startswith("x-memforge-scope:"):
            # The trailing \r\n is stripped by split, but the line itself
            # is part of the \r\n-delimited content.
            pass
    # Check that the last appended line ends with \r\n by verifying the
    # position of the closing fence.
    assert "\r\n---\r\n" in root
    # Verify the closing fence is preceded by \r\n (appended keys use that)
    # by extracting the content just before the closing fence.
    closing_pos = root.rindex("\r\n---\r\n")
    before_close = root[:closing_pos]
    last_line_start = before_close.rfind("\r\n") + 2 if "\r\n" in before_close else 0
    last_line = before_close[last_line_start:]
    # The last line should be x-memforge-scope (last appended key)
    assert last_line.startswith("x-memforge-scope: local-store")


def test_existing_root_frontmatter_trailing_blank_lf():
    """A trailing blank line in an LF block is kept byte for byte."""
    existing = "---\ntitle: X\n\n---\nbody\n"
    entries = [entry("a.md", name="A", sensitivity="public")]
    result = build_indexes(
        entries,
        root_title="Test",
        existing_root_index=existing,
    )
    root = result["index.md"]

    # The block "title: X\n\n" must appear verbatim after the opening fence.
    # The blank line after "title: X" is part of the kept block.
    assert "---\ntitle: X\n\n" in root, (
        "trailing blank line in block not preserved"
    )


def test_existing_root_frontmatter_list_raises():
    """A root index.md whose frontmatter block is a YAML list raises
    ``IndexFrontmatterError``."""
    existing = "---\n- a\n---\nbody\n"
    with pytest.raises(IndexFrontmatterError):
        build_indexes([], existing_root_index=existing)


def test_existing_root_frontmatter_unparseable_raises():
    """A root index.md with an unparseable frontmatter block raises
    ``IndexFrontmatterError``."""
    existing = "---\n[unclosed list\n---\nbody\n"
    with pytest.raises(IndexFrontmatterError):
        build_indexes([], existing_root_index=existing)


def test_existing_root_frontmatter_null_scalar_raises():
    """``\"---\\nnull\\n---\\nbody\\n\"`` raises ``IndexFrontmatterError``."""
    existing = "---\nnull\n---\nbody\n"
    with pytest.raises(IndexFrontmatterError):
        build_indexes([], existing_root_index=existing)


def test_existing_root_frontmatter_tilde_scalar_raises():
    """``\"---\\n~\\n---\\n\"`` raises ``IndexFrontmatterError``."""
    existing = "---\n~\n---\n"
    with pytest.raises(IndexFrontmatterError):
        build_indexes([], existing_root_index=existing)


def test_existing_root_frontmatter_comment_only_ok():
    """``\"---\\n# only a comment\\n---\\n\"`` does NOT raise; all four keys
    are appended."""
    existing = "---\n# only a comment\n---\n"
    entries = [entry("a.md", name="A", sensitivity="public")]
    result = build_indexes(
        entries,
        root_title="Test",
        existing_root_index=existing,
    )
    root = result["index.md"]
    # All four keys should be present since the comment block is treated as
    # an empty mapping.
    assert 'okf_version: "0.3"' in root
    assert 'title: "Test"' in root
    assert "x-memforge-scope: local-store" in root
    assert "description:" in root


def test_existing_root_frontmatter_unterminated():
    """``\"---\\ntitle: X\\nno closing fence\\n\"`` (unterminated) yields
    fresh frontmatter with ``title`` = the passed root title."""
    existing = "---\ntitle: X\nno closing fence\n"
    entries = [entry("a.md", name="A", sensitivity="public")]
    result = build_indexes(
        entries,
        root_title="My Title",
        existing_root_index=existing,
    )
    root = result["index.md"]
    # Fresh frontmatter generated with the passed root_title.
    assert root.startswith("---\n")
    assert 'okf_version: "0.3"' in root
    # The passed title "My Title" must be used, not the one from the
    # un-terminated block.
    assert "title: \"My Title\"" in root
    assert "description:" in root
    assert "x-memforge-scope: local-store" in root


# ---------------------------------------------------------------------------
# Relpath validation
# ---------------------------------------------------------------------------


def test_relpath_absolute_raises():
    """An absolute relpath (starts with ``/``) raises ``ValueError``."""
    with pytest.raises(ValueError, match="absolute"):
        build_indexes([entry("/abs.md", name="X", sensitivity="public")])


def test_relpath_backslash_raises():
    """A relpath containing ``\\\\`` raises ``ValueError``."""
    with pytest.raises(ValueError, match="backslash"):
        build_indexes([entry("a\\b.md", name="X", sensitivity="public")])


def test_relpath_double_slash_raises():
    """A relpath with ``//`` (empty part) raises ``ValueError``."""
    with pytest.raises(ValueError, match="invalid part"):
        build_indexes([entry("a//b.md", name="X", sensitivity="public")])


def test_relpath_dot_part_raises():
    """A relpath with ``./`` raises ``ValueError``."""
    with pytest.raises(ValueError, match="invalid part"):
        build_indexes([entry("./a.md", name="X", sensitivity="public")])


def test_relpath_dotdot_part_raises():
    """A relpath with ``../`` raises ``ValueError``."""
    with pytest.raises(ValueError, match="invalid part"):
        build_indexes([entry("../a.md", name="X", sensitivity="public")])


# ---------------------------------------------------------------------------
# Sort tie-break
# ---------------------------------------------------------------------------


def test_sort_tiebreak_raw_relpath():
    """Two memories titled ``Same`` at ``az.md`` and ``aé.md``: ``az.md``
    sorts first by raw path, ``aé.md`` sorts first by percent-encoded path.
    The index must sort by raw path -- ``az.md`` comes before ``aé.md``."""
    raw_first = sorted(["az.md", "aé.md"])[0]
    enc_first = sorted(
        ["az.md", "aé.md"], key=lambda p: urllib.parse.quote(p, safe="")
    )[0]
    assert raw_first != enc_first
    entries = [
        entry("az.md", title="Same", sensitivity="public"),
        entry("aé.md", title="Same", sensitivity="public"),
    ]
    result = build_indexes(entries)
    root = result["index.md"]
    lines = root.strip().split("\n")
    # After the heading, find the list lines
    list_lines = [l for l in lines if l.startswith("- [")]
    assert len(list_lines) == 2
    # Raw sort puts az.md first, so it appears before a%C3%A9.md
    assert list_lines[0] == "- [Same](az.md)"
    assert list_lines[1] == "- [Same](a%C3%A9.md)"


# ---------------------------------------------------------------------------
# Error cases
# ---------------------------------------------------------------------------


def test_bad_ceiling_raises():
    """A ceiling not in TIER_ORDER raises ``ValueError``."""
    with pytest.raises(ValueError):
        build_indexes([], ceiling="nonexistent")


# ---------------------------------------------------------------------------
# Determinism and trailing newline
# ---------------------------------------------------------------------------


def test_deterministic():
    """Two calls with the same inputs produce equal outputs."""
    entries = [
        entry("z.md", name="Z", sensitivity="public"),
        entry("a.md", name="A", sensitivity="public"),
    ]
    r1 = build_indexes(entries)
    r2 = build_indexes(entries)
    assert r1 == r2


def test_ends_with_trailing_newline():
    """Every generated file ends with exactly one trailing newline."""
    entries = [
        entry("a.md", name="A", sensitivity="public"),
        entry("b/b.md", name="B", sensitivity="public"),
    ]
    result = build_indexes(entries)
    for path, text in result.items():
        assert text.endswith("\n"), f"{path} does not end with newline"
        assert not text.endswith("\n\n"), f"{path} has extra trailing newline"


# ---------------------------------------------------------------------------
# Folder with no listed memories: heading only, no subfolder listing
# ---------------------------------------------------------------------------


def test_empty_folder_heading_only():
    """A folder with no listed memories still gets an index.md with heading
    only. A parent only lists subfolders that have LISTED memories."""
    entries = [
        entry("topic/secret.md", name="Secret", sensitivity="restricted"),
    ]
    result = build_indexes(entries)
    # Root does NOT list topic/ because the topic folder has no listed memories
    root = result["index.md"]
    assert "- [topic]" not in root

    # topic/index.md exists with heading only
    assert "topic/index.md" in result
    assert result["topic/index.md"].strip() == "# topic"


# ---------------------------------------------------------------------------
# Subfolder link from root
# ---------------------------------------------------------------------------


def test_top_level_memory_only():
    """Only top-level memory, no subfolders."""
    entries = [
        entry("welcome.md", name="Welcome", sensitivity="public"),
    ]
    result = build_indexes(entries)
    assert list(result.keys()) == ["index.md"]
    root = result["index.md"]
    assert "- [Welcome](welcome.md)" in root


# ---------------------------------------------------------------------------
# Closing fence: block scalar with "---x" inside does not close
# ---------------------------------------------------------------------------


def test_closing_fence_block_scalar_not_a_close():
    """``"---\\ntitle: X\\n---x\\n---\\nold\\n"``:
    an unindented ``---x`` line is not a closing fence, but the block
    ``title: X\\n---x\\n`` is not valid YAML, so ``IndexFrontmatterError``
    is raised."""
    existing = "---\ntitle: X\n---x\n---\nold\n"
    entries = [entry("a.md", name="A", sensitivity="public")]
    with pytest.raises(IndexFrontmatterError):
        build_indexes(
            entries,
            root_title="Memory Index",
            existing_root_index=existing,
        )


# ---------------------------------------------------------------------------
# Empty CRLF block: every frontmatter line ends with \r\n
# ---------------------------------------------------------------------------


def test_empty_crlf_block():
    """``---\\r\\n---\\r\\nold\\r\\n``: the opening fence ends with ``\\r\\n``
    and the block is empty.  Every frontmatter line in the output (the four
    generated keys and the closing fence) must end with ``\\r\\n``."""
    existing = "---\r\n---\r\nold\r\n"
    entries = [entry("a.md", name="A", sensitivity="public")]
    result = build_indexes(
        entries,
        root_title="Test",
        existing_root_index=existing,
    )
    root = result["index.md"]
    # The output must start with ---\r\n
    assert root.startswith("---\r\n")
    # Extract the frontmatter part (between opening and closing fences).
    # After the opening "---\r\n", the content ends with "\r\n---\r\n".
    after_open = root[len("---\r\n"):]
    close_pos = after_open.find("\r\n---\r\n")
    assert close_pos != -1
    content = after_open[:close_pos]
    # Every line in the content (which includes all four generated keys)
    # should be \r\n separated.
    for line in content.split("\r\n"):
        assert line, f"empty line in content {content!r}"
    # Also check that keys are present and use \r\n line endings.
    assert 'okf_version: "0.3"' in content
    assert 'title: "Test"' in content
    assert "x-memforge-scope: local-store" in content
    assert "description:" in content
    # The closing fence must be \r\n---\r\n (preceded by \r\n content).
    assert "\r\n---\r\n" in root


# ---------------------------------------------------------------------------
# Subfolder labels escaped
# ---------------------------------------------------------------------------


def test_subfolder_label_escape():
    """A memory at ``a]b/x.md`` produces:
    - root lists ``- [a\\]b](a%5Db/)``
    - ``a]b/index.md`` heading is ``# a\\]b``
    """
    entries = [
        entry("a]b/x.md", name="X", sensitivity="public"),
    ]
    result = build_indexes(entries)
    # Root should list the subfolder with escaped name
    root = result["index.md"]
    assert "- [a\\]b](a%5Db/)" in root
    # Subfolder index heading should be escaped
    sub_idx = result.get("a]b/index.md")
    assert sub_idx is not None
    assert sub_idx.strip().startswith("# a\\]b")


# ---------------------------------------------------------------------------
# Duplicate relpaths raise ValueError
# ---------------------------------------------------------------------------


def test_duplicate_relpath_raises():
    """Two entries with the same relpath ``x.md`` raise ``ValueError``."""
    entries = [
        entry("x.md", name="First", sensitivity="public"),
        entry("x.md", name="Second", sensitivity="public"),
    ]
    with pytest.raises(ValueError, match="duplicate entry relpath 'x.md'"):
        build_indexes(entries)