"""Tests for memforge.bundle_links.archive-link conversion.

See SPEC.md §"Archive folder (v2.0.0+)" and §"Folder layout additions".
"""

from __future__ import annotations

import pytest

from memforge.bundle_links import (
    LinkChange,
    LinkConversion,
    convert_archive_links,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _convert(
    text: str,
    relpath: str = "",
    *,
    files: set[str] | None = None,
    uid_to_relpath: dict[str, str] | None = None,
) -> LinkConversion:
    """Shorthand for convert_archive_links with common defaults."""
    if files is None:
        files = set()
    if uid_to_relpath is None:
        uid_to_relpath = {}
    return convert_archive_links(text, relpath, files, uid_to_relpath)


def _noop(text: str, *, files: set[str] | None = None, uid_to_relpath: dict[str, str] | None = None) -> None:
    """Assert the converter returns the input unchanged (identically, not just
    by value, to catch spurious rewrites)."""
    result = _convert(text, files=files, uid_to_relpath=uid_to_relpath)
    assert result.text is text, "expected identical string object for no-op"
    assert result.changes == ()


# ---------------------------------------------------------------------------
# No-op cases
# ---------------------------------------------------------------------------


class TestNoChanges:
    def test_empty_string(self) -> None:
        _noop("")

    def test_plain_text(self) -> None:
        _noop("hello world")

    def test_link_to_live_file(self) -> None:
        _noop("[live](live.md)")

    def test_link_to_archive_missing(self) -> None:
        """A target pointing into archive/ but the file is not in 'files'
        is NOT converted."""
        result = _convert("[gone](archive/missing.md)", files={"archive/other.md"})
        assert result.text == "[gone](archive/missing.md)"
        assert result.changes == ()

    def test_external_scheme(self) -> None:
        _noop("[s](https://example.com/archive/x.md)")

    def test_mailto(self) -> None:
        _noop("[mail](mailto:user@example.com)")

    def test_fragment_only(self) -> None:
        _noop("[local](#local)")

    def test_absolute_path(self) -> None:
        _noop("[abs](/abs/archive/x.md)")

    def test_outside_folder(self) -> None:
        _noop("[out](../../archive/x.md)")

    def test_wikilink_live_wins(self) -> None:
        """[[x]] when both x.md (live) and archive/x.md exist -> unchanged."""
        result = _convert("[[x]]", files={"x.md", "archive/x.md"})
        assert result.text == "[[x]]"
        assert result.changes == ()

    def test_unknown_uid(self) -> None:
        _noop("[m](mem:u_unknown)")

    def test_non_archived_mem(self) -> None:
        _noop("[m](mem:u1)", uid_to_relpath={"u1": "live.md"})

    def test_masked_fence(self) -> None:
        masked = "```\n[old](archive/x.md)\n```"
        text = masked + "\n\nSee [old](archive/x.md).\n"
        result = _convert(text, files={"archive/x.md"})
        assert masked in result.text
        assert "See old." in result.text
        assert len(result.changes) == 1

    def test_masked_html_comment(self) -> None:
        masked = "<!-- [old](archive/x.md) -->"
        text = masked + "\n\nSee [old](archive/x.md).\n"
        result = _convert(text, files={"archive/x.md"})
        assert masked in result.text
        assert "See old." in result.text
        assert len(result.changes) == 1

    def test_masked_inline_code(self) -> None:
        masked = "text `[old](archive/x.md)` more"
        text = masked + "\n\nSee [old](archive/x.md).\n"
        result = _convert(text, files={"archive/x.md"})
        assert masked in result.text
        assert "See old." in result.text
        assert len(result.changes) == 1

    def test_masked_frontmatter(self) -> None:
        masked = "---\nrelated: \"[x](archive/x.md)\"\n---\nbody"
        text = masked + "\n\nSee [old](archive/x.md).\n"
        result = _convert(text, files={"archive/x.md"})
        assert masked in result.text
        assert "See old." in result.text
        assert len(result.changes) == 1

    def test_idempotent_noop(self) -> None:
        """No-change input stays identical."""
        for t in ["", "hello", "[live](live.md)"]:
            one = _convert(t)
            two = _convert(one.text)
            assert two.text is one.text
            assert two.changes == ()


# ---------------------------------------------------------------------------
# Inline links
# ---------------------------------------------------------------------------


class TestInlineLinks:
    def test_simple_archive_path(self) -> None:
        result = _convert("[old](archive/x.md)", files={"archive/x.md"})
        assert result.text == "old"
        assert len(result.changes) == 1
        c = result.changes[0]
        assert c.kind == "inline"
        assert c.original == "[old](archive/x.md)"
        assert c.replacement == "old"

    def test_relative_from_subfolder(self) -> None:
        result = _convert("[old](../archive/x.md)", relpath="topic/note.md", files={"archive/x.md"})
        assert result.text == "old"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "inline"

    def test_non_md_target(self) -> None:
        result = _convert("[pic](archive/a.png)", files={"archive/a.png"})
        assert result.text == "pic"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "inline"

    def test_percent_encoded(self) -> None:
        result = _convert("[x](archive/my%20note.md)", files={"archive/my note.md"})
        assert result.text == "x"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "inline"

    def test_angle_brackets(self) -> None:
        result = _convert("[x](<archive/x.md>)", files={"archive/x.md"})
        assert result.text == "x"
        assert len(result.changes) == 1

    def test_with_title(self) -> None:
        result = _convert('[old](archive/x.md "Title")', files={"archive/x.md"})
        assert result.text == "old"
        assert len(result.changes) == 1

    def test_fragment_stripped(self) -> None:
        result = _convert("[x](archive/x.md#sec)", files={"archive/x.md"})
        assert result.text == "x"
        assert len(result.changes) == 1

    def test_query_stripped(self) -> None:
        result = _convert("[x](archive/x.md?q=1)", files={"archive/x.md"})
        assert result.text == "x"
        assert len(result.changes) == 1


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------


class TestImages:
    def test_image_with_alt(self) -> None:
        result = _convert("![diagram](archive/a.png)", files={"archive/a.png"})
        assert result.text == "diagram"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "image"

    def test_image_empty_alt(self) -> None:
        result = _convert("![](archive/a.png)", files={"archive/a.png"})
        assert result.text == ""
        assert len(result.changes) == 1
        assert result.changes[0].kind == "image"
        assert result.changes[0].replacement == ""


# ---------------------------------------------------------------------------
# Wikilinks
# ---------------------------------------------------------------------------


class TestWikilinks:
    def test_bare_slug(self) -> None:
        result = _convert("[[x]]", files={"archive/x.md"})
        assert result.text == "x"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "wikilink"

    def test_with_label(self) -> None:
        result = _convert("[[x|Old note]]", files={"archive/x.md"})
        assert result.text == "Old note"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "wikilink"
        assert result.changes[0].replacement == "Old note"

    def test_with_anchor(self) -> None:
        result = _convert("[[x#sec]]", files={"archive/x.md"})
        assert result.text == "x"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "wikilink"

    def test_archive_prefix_in_slug(self) -> None:
        result = _convert("[[archive/x]]", files={"archive/x.md"})
        assert result.text == "x"
        assert len(result.changes) == 1

    def test_dot_archive_prefix(self) -> None:
        """[[.archive/x]] does not resolve when files has archive/x.md
        (the 2.0 folder uses .archive/ but this converter operates on the
        1.x folder where the archive is archive/)."""
        result = _convert("[[.archive/x]]\n\n[[archive/x]]", files={"archive/x.md"})
        assert result.text == "[[.archive/x]]\n\nx"
        assert len(result.changes) == 1

    def test_live_wins(self) -> None:
        result = _convert("[[x]]", files={"x.md", "archive/x.md"})
        assert result.text == "[[x]]"
        assert result.changes == ()


# ---------------------------------------------------------------------------
# mem: links
# ---------------------------------------------------------------------------


class TestMemLinks:
    def test_archived_mem(self) -> None:
        result = _convert("[m](mem:u1)", files={"archive/x.md"}, uid_to_relpath={"u1": "archive/x.md"})
        assert result.text == "m"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "mem"

    def test_live_mem(self) -> None:
        result = _convert("[m](mem:u1)", files={"x.md"}, uid_to_relpath={"u1": "x.md"})
        assert result.text == "[m](mem:u1)"
        assert result.changes == ()


# ---------------------------------------------------------------------------
# Reference-style links
# ---------------------------------------------------------------------------


class TestReferenceLinks:
    def test_label_ref(self) -> None:
        result = _convert(
            "[old][r]\n\n[r]: archive/x.md",
            files={"archive/x.md"},
        )
        assert result.text == "old\n\n"
        changes = {c.kind: c for c in result.changes}
        assert "reference" in changes
        assert changes["reference"].original == "[old][r]"
        assert changes["reference"].replacement == "old"
        assert "definition" in changes
        assert changes["definition"].replacement == ""

    def test_label_empty_ref(self) -> None:
        """[label][] where label matches an archived ref definition."""
        result = _convert(
            "[old][]\n\n[old]: archive/x.md",
            files={"archive/x.md"},
        )
        assert result.text == "old\n\n"
        assert len(result.changes) == 2

    def test_shortcut_ref(self) -> None:
        result = _convert(
            "[r]\n\n[r]: archive/x.md",
            files={"archive/x.md"},
        )
        assert result.text == "r\n\n"
        assert len(result.changes) == 2

    def test_definition_stays_if_still_referenced(self) -> None:
        """Two references to r, one inside a code span -> the prose one
        converts, the code-span one stays, and the definition stays
        (still referenced by the code-span text)."""
        result = _convert(
            "`[r]` and [r]\n\n[r]: archive/x.md",
            files={"archive/x.md"},
        )
        # The unmasked `[r]` becomes `r`.
        # The code-span `[r]` stays as-is.
        # The definition stays because `[r]` still appears (in the code span).
        assert "`[r]` and r" in result.text
        assert "[r]: archive/x.md" in result.text
        kinds = {c.kind for c in result.changes}
        assert "reference" in kinds
        assert "definition" not in kinds


# ---------------------------------------------------------------------------
# Masks
# ---------------------------------------------------------------------------


class TestMasks:
    def test_fence(self) -> None:
        masked = "```\n[old](archive/x.md)\n```"
        text = masked + "\n\nSee [old](archive/x.md).\n"
        result = _convert(text, files={"archive/x.md"})
        assert masked in result.text
        assert "See old." in result.text
        assert len(result.changes) == 1

    def test_tilde_fence(self) -> None:
        masked = "~~~\n[old](archive/x.md)\n~~~"
        text = masked + "\n\nSee [old](archive/x.md).\n"
        result = _convert(text, files={"archive/x.md"})
        assert masked in result.text
        assert "See old." in result.text
        assert len(result.changes) == 1

    def test_html_comment(self) -> None:
        masked = "<!-- [old](archive/x.md) -->"
        text = masked + "\n\nSee [old](archive/x.md).\n"
        result = _convert(text, files={"archive/x.md"})
        assert masked in result.text
        assert "See old." in result.text
        assert len(result.changes) == 1

    def test_inline_code(self) -> None:
        masked = "`[old](archive/x.md)`"
        text = masked + "\n\nSee [old](archive/x.md).\n"
        result = _convert(text, files={"archive/x.md"})
        assert masked in result.text
        assert "See old." in result.text
        assert len(result.changes) == 1

    def test_frontmatter(self) -> None:
        masked = "---\nrelated: \"[x](archive/x.md)\"\n---\nbody"
        text = masked + "\n\nSee [old](archive/x.md).\n"
        result = _convert(text, files={"archive/x.md"})
        assert masked in result.text
        assert "See old." in result.text
        assert len(result.changes) == 1

    def test_backtick_fence_with_info_string(self) -> None:
        """```` ```python ```` fence masks content inside."""
        masked = "```python\n[old](archive/x.md)\n```"
        text = masked + "\n\nSee [old](archive/x.md).\n"
        result = _convert(text, files={"archive/x.md"})
        assert masked in result.text
        assert "See old." in result.text
        assert len(result.changes) == 1

    def test_tilde_fence_with_info_string(self) -> None:
        """``~~ yaml`` fence masks content inside."""
        masked = "~~~ yaml\n[old](archive/x.md)\n~~~"
        text = masked + "\n\nSee [old](archive/x.md).\n"
        result = _convert(text, files={"archive/x.md"})
        assert masked in result.text
        assert "See old." in result.text
        assert len(result.changes) == 1


# ---------------------------------------------------------------------------
# LinkChange records
# ---------------------------------------------------------------------------


class TestLinkChangeRecords:
    def test_two_links(self) -> None:
        text = "[a](archive/x.md) and [b](archive/y.md)"
        files = {"archive/x.md", "archive/y.md"}
        result = _convert(text, files=files)
        assert len(result.changes) == 2
        assert result.changes[0].kind == "inline"
        assert result.changes[1].kind == "inline"

    def test_line_numbers(self) -> None:
        text = "first\n\n[old](archive/x.md)\n\nmore"
        result = _convert(text, files={"archive/x.md"})
        assert len(result.changes) == 1
        assert result.changes[0].line == 3


# ---------------------------------------------------------------------------
# Property: running the converter on its own output yields no further changes
# ---------------------------------------------------------------------------


class TestIdempotence:
    def _check(self, text: str, files: set[str], relpath: str = "") -> None:
        one = convert_archive_links(text, relpath, files, {})
        # First pass must actually change something.
        assert one.text != text, "first pass should have changed the text"
        assert one.changes, "first pass should have produced at least one change"
        two = convert_archive_links(one.text, relpath, files, {})
        assert two.changes == (), (
            f"second pass produced {len(two.changes)} change(s)"
        )
        # The second pass should return the identical string object.
        assert two.text is one.text

    def test_inline(self) -> None:
        self._check("[old](archive/x.md)", {"archive/x.md"})

    def test_image(self) -> None:
        self._check("![alt](archive/a.png)", {"archive/a.png"})

    def test_wikilink(self) -> None:
        self._check("[[x]]", {"archive/x.md"})

    def test_ref(self) -> None:
        self._check("[old][r]\n\n[r]: archive/x.md", {"archive/x.md"})

    def test_mixed(self) -> None:
        text = (
            "[a](archive/x.md) and [[b]] and "
            "![c](archive/c.png)"
        )
        self._check(text, {"archive/x.md", "archive/b.md", "archive/c.png"})

    def test_no_change(self) -> None:
        one = convert_archive_links("hello world", "", set(), {})
        two = convert_archive_links(one.text, "", set(), {})
        assert two.changes == ()
        assert two.text is one.text

    def test_percent_encoded(self) -> None:
        self._check("[x](archive/my%20note.md)", {"archive/my note.md"})


# ---------------------------------------------------------------------------
# Wikilinks are never reference links
# ---------------------------------------------------------------------------


class TestWikilinksNotReferences:
    def test_wikilink_not_shortcut_ref(self) -> None:
        """[[ref]] with [ref]: archive/x.md and archive/x.md in files:
        [[ref]] resolves as a wikilink by basename (archive/ref.md exists),
        and is not corrupted; the definition line stays."""
        result = _convert(
            "[[ref]]\n\n[ref]: archive/x.md",
            files={"archive/ref.md", "archive/x.md"},
        )
        # [[ref]] resolves as a wikilink -> "ref"
        assert result.text == "ref\n\n[ref]: archive/x.md"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "wikilink"

    def test_unresolved_wikilink_ignores_ref_definition(self) -> None:
        """[[ref]] with no matching file and a definition [ref]: archive/x.md:
        the wikilink stays as-is (shortcut ref must not match inside it),
        and the definition line also stays (no reference link used it)."""
        result = _convert(
            "[[ref]]\n\n[ref]: archive/x.md",
            files={"archive/x.md"},
        )
        assert result.text == "[[ref]]\n\n[ref]: archive/x.md"
        assert result.changes == ()


# ---------------------------------------------------------------------------
# Angle target with title
# ---------------------------------------------------------------------------


class TestAngleTargetWithTitle:
    def test_angle_bracket_with_title(self) -> None:
        """[a](<archive/x.md> \"T\") -> a"""
        result = _convert(
            '[a](<archive/x.md> "T")',
            files={"archive/x.md"},
        )
        assert result.text == "a"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "inline"

    def test_angle_bracket_with_spaces_in_path(self) -> None:
        """[a](<archive/my note.md>) with archive/my note.md -> a"""
        result = _convert(
            "[a](<archive/my note.md>)",
            files={"archive/my note.md"},
        )
        assert result.text == "a"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "inline"


# ---------------------------------------------------------------------------
# Reference label normalization everywhere
# ---------------------------------------------------------------------------


class TestLabelNormalization:
    def test_normalized_definition_matcher(self) -> None:
        """[R  Ref]: archive/x.md used by [x][r ref] -> converted and
        definition removed."""
        result = _convert(
            "[x][r ref]\n\n[R  Ref]: archive/x.md",
            files={"archive/x.md"},
        )
        assert result.text == "x\n\n"
        kinds = {c.kind for c in result.changes}
        assert "reference" in kinds
        assert "definition" in kinds

    def test_masked_label_protects_definition(self) -> None:
        """A masked `[R REF]` keeps the definition alive."""
        result = _convert(
            "`[R REF]`\n\n[R  Ref]: archive/x.md",
            files={"archive/x.md"},
        )
        assert "[R  Ref]: archive/x.md" in result.text
        assert result.changes == ()


# ---------------------------------------------------------------------------
# Indented definitions
# ---------------------------------------------------------------------------


class TestIndentedDefinitions:
    def test_three_spaces_definition(self) -> None:
        """'   [r]: archive/x.md' (3 spaces) used by [l][r] -> l,
        definition line removed."""
        result = _convert(
            "[l][r]\n   [r]: archive/x.md",
            files={"archive/x.md"},
        )
        assert result.text == "l\n"
        kinds = {c.kind for c in result.changes}
        assert "reference" in kinds
        assert "definition" in kinds

    def test_four_spaces_not_definition(self) -> None:
        """4 spaces is not a definition (unchanged)."""
        result = _convert(
            "[l][r]\n    [r]: archive/x.md",
            files={"archive/x.md"},
        )
        assert "[l][r]" in result.text
        assert "    [r]: archive/x.md" in result.text
        assert result.changes == ()


# ---------------------------------------------------------------------------
# Reference-style images
# ---------------------------------------------------------------------------


class TestReferenceImages:
    def test_full_ref_image(self) -> None:
        """![pic][r] with [r]: archive/a.png -> pic (kind image)."""
        result = _convert(
            "![pic][r]\n\n[r]: archive/a.png",
            files={"archive/a.png"},
        )
        assert result.text == "pic\n\n"
        assert len(result.changes) == 2
        image_change = [c for c in result.changes if c.kind == "image"]
        assert len(image_change) == 1
        assert image_change[0].replacement == "pic"

    def test_collapsed_ref_image(self) -> None:
        """![pic][] with [pic]: archive/a.png -> pic (kind image)."""
        result = _convert(
            "![pic][]\n\n[pic]: archive/a.png",
            files={"archive/a.png"},
        )
        assert result.text == "pic\n\n"
        assert len(result.changes) == 2
        image_change = [c for c in result.changes if c.kind == "image"]
        assert len(image_change) == 1
        assert image_change[0].replacement == "pic"

    def test_shortcut_image(self) -> None:
        """![pic] shortcut with [pic]: archive/a.png -> pic (kind image)."""
        result = _convert(
            "![pic]\n\n[pic]: archive/a.png",
            files={"archive/a.png"},
        )
        assert result.text == "pic\n\n"
        assert len(result.changes) == 2
        image_change = [c for c in result.changes if c.kind == "image"]
        assert len(image_change) == 1
        assert image_change[0].replacement == "pic"

    def test_no_leftover_brackets(self) -> None:
        """After conversion, no '!' or '[' remains from the image refs."""
        result = _convert(
            "![pic][r]\n\n[r]: archive/a.png",
            files={"archive/a.png"},
        )
        assert "!" not in result.text
        assert result.text.startswith("pic")


# ---------------------------------------------------------------------------
# Code-span masks per CommonMark
# ---------------------------------------------------------------------------


class TestCommonMarkCodeSpans:
    def test_double_backticks(self) -> None:
        """``[old](archive/x.md)`` inline unchanged."""
        result = _convert(
            "``[old](archive/x.md)``",
            files={"archive/x.md"},
        )
        assert result.text == "``[old](archive/x.md)``"
        assert result.changes == ()

    def test_triple_backticks(self) -> None:
        """```[old](archive/x.md)``` inline unchanged."""
        result = _convert(
            "```[old](archive/x.md)```",
            files={"archive/x.md"},
        )
        assert result.text == "```[old](archive/x.md)```"
        assert result.changes == ()

    def test_unmatched_backtick_does_not_mask(self) -> None:
        """A single unmatched backtick before a link does not mask it:
        `a [old](archive/x.md) -> `a old."""
        result = _convert(
            "`a [old](archive/x.md)",
            files={"archive/x.md"},
        )
        assert result.text == "`a old"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "inline"

    def test_long_alternating_backticks_returns_quickly(self) -> None:
        """2000 characters of alternating `a must not cause an infinite loop
        in _compute_code_span_masks.  A daemon worker thread bounds the wait
        so an infinite loop fails the test instead of hanging it."""
        import threading

        text = "`a" * 1000
        holder: list[LinkConversion | Exception] = []

        def worker() -> None:
            try:
                result = _convert(text, files={"archive/x.md"})
                holder.append(result)
            except Exception as exc:
                holder.append(exc)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join(timeout=5)
        assert not t.is_alive(), "converter did not return within 5 seconds"
        stored = holder[0]
        if isinstance(stored, Exception):
            raise stored
        # No link was converted — the backtick runs are all length 1
        # and never close, so they are literal.
        assert stored.text is text
        assert stored.changes == ()


# ---------------------------------------------------------------------------
# Unclosed fences
# ---------------------------------------------------------------------------


class TestUnclosedFences:
    def test_unclosed_fence_masks_to_end(self) -> None:
        """Unclosed fence: '```\n[old](archive/x.md)\n' unchanged."""
        text = "```\n[old](archive/x.md)\n"
        result = _convert(text, files={"archive/x.md"})
        assert result.text == text
        assert result.changes == ()

    def test_tilde_fence_insufficient_close(self) -> None:
        """A '~~~~' fence closed by '~~~' is not closed (needs at least 4)."""
        text = "~~~~\n[old](archive/x.md)\n~~~\n"
        result = _convert(text, files={"archive/x.md"})
        assert result.text == text
        assert result.changes == ()


# ---------------------------------------------------------------------------
# Masking bugs
# ---------------------------------------------------------------------------


class TestMaskBoundaries:
    """Bugfixes: closer must be a whole run of exactly N; masks start after
    frontmatter."""

    def test_closer_must_be_whole_run_of_exactly_n(self) -> None:
        """A run of 2 backticks is not a valid closer for a 1-backtick opener,
        so the link after it is prose and gets converted."""
        text = "\x60a [old](archive/x.md) \x60\x60b"
        result = _convert(text, files={"archive/x.md"})
        assert result.text == "\x60a old \x60\x60b"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "inline"

    def test_frontmatter_with_backtick_inside_does_not_leak(self) -> None:
        """Backticks inside frontmatter must not create code-span masks that
        extend past the frontmatter."""
        text = "---\nnote: \"`\"\n---\n[old](archive/x.md) `z`"
        result = _convert(text, files={"archive/x.md"})
        assert result.text == "---\nnote: \"`\"\n---\nold `z`"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "inline"

    def test_frontmatter_with_fence_inside_does_not_leak(self) -> None:
        """A fenced-code-like block inside frontmatter must not create a
        fence mask that extends past the frontmatter."""
        text = "---\nnote: |\n  ```\n---\n[old](archive/x.md)\n"
        result = _convert(text, files={"archive/x.md"})
        assert result.text == "---\nnote: |\n  ```\n---\nold\n"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "inline"

    def test_real_one_backtick_span_stays_masked(self) -> None:
        """A legitimate single-backtick code span still masks its content."""
        text = "`[old](archive/x.md)`"
        result = _convert(text, files={"archive/x.md"})
        assert result.text == text
        assert result.changes == ()

    # ------------------------------------------------------------------
    # Escaped backticks are not code-span delimiters
    # ------------------------------------------------------------------

    def test_escaped_backtick_opens_nothing(self) -> None:
        r"""A backtick preceded by an odd number of backslashes is escaped
        (literal) and cannot open a code span.
        text = \`a [old](archive/x.md) `b  ->  \`a old `b
        """
        text = "\\\x60a [old](archive/x.md) \x60b"
        expected = "\\\x60a old \x60b"
        result = _convert(text, files={"archive/x.md"})
        assert result.text == expected
        assert len(result.changes) == 1
        assert result.changes[0].kind == "inline"

    def test_double_backslash_backtick_is_real_span(self) -> None:
        """Two backslashes (even) mean the backtick is NOT escaped: a real
        code span.  text = \\`[old](archive/x.md)`   ->  unchanged."""
        text = "\\\\\x60[old](archive/x.md)\x60"
        result = _convert(text, files={"archive/x.md"})
        assert result.text == text
        assert result.changes == ()

    def test_escape_inside_code_span_does_not_close(self) -> None:
        r"""Backslash escapes do NOT work inside code spans, so in
        `\` [old](archive/x.md) the span closes at the second backtick
        (the backslash is literal), leaving the link as prose."""
        text = "\x60\\\x60 [old](archive/x.md)"  # `\` [old](archive/x.md)
        result = _convert(text, files={"archive/x.md"})
        assert result.text == "\x60\\\x60 old"
        assert len(result.changes) == 1
        assert result.changes[0].kind == "inline"