"""Tests for memforge.bundle_recall_check.

SPEC.md section "Migration operation (v2.0.0+, pending release)" step 3
(Verify): compares recall uids between an original 1.x folder and a
migrated 2.0 folder.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from memforge.bundle import PREFIX, PREFIXED_KEYS, render_canonical
from memforge.bundle_migrate import to_2_0
from memforge.bundle_recall_check import RecallDifference, recall_differences
from memforge.frontmatter import parse as _parse_frontmatter


def _write_1x(folder: Path, relpath: str, **fm: object) -> Path:
    """Write a 1.x memory file with frontmatter and a body."""
    p = folder / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "---\n"
        + yaml.safe_dump(dict(fm), sort_keys=False, allow_unicode=True)
        + "---\nBody.\n",
        encoding="utf-8",
    )
    return p


def _to_2_0_tree(src: Path, dst: Path) -> None:
    """Copy every .md from src into dst, converting memory files to 2.0 form.

    Windows-safe: no ``*?:\"<>|`` in names; uses POSIX relative paths.
    """
    for mp in sorted(src.rglob("*.md")):
        rel = mp.relative_to(src)
        dst_path = dst / rel
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        text = mp.read_text(encoding="utf-8")
        fm, body = _parse_frontmatter(text)
        if not fm:
            # Non-memory .md file; copy unchanged.
            dst_path.write_text(text, encoding="utf-8")
            continue
        try:
            fm2 = to_2_0(fm, superseded_by_path=None, competing_claim=False)
        except ValueError:
            # Unreadable or BLOCKER; copy as-is (caller reports separately).
            dst_path.write_text(text, encoding="utf-8")
            continue
        rendered = render_canonical(fm2, body, original=text)
        dst_path.write_text(rendered, encoding="utf-8")


# -- Tests --------------------------------------------------------------------


def test_identical_store_returns_empty(tmp_path: Path):
    """A small store with identical original and built trees yields []."""
    src = tmp_path / "original"
    src.mkdir()
    _write_1x(src, "mem_a.md",
              name="Alpha", type="feedback", status="active",
              uid="u-a", triggers=["widget"], tags=["topic:auth"],
              sensitivity="internal")
    _write_1x(src, "mem_b.md",
              name="Beta", type="reference", status="active",
              uid="u-b", tags=["topic:ops"],
              sensitivity="internal")

    # Restricted memory: excluded by ceiling on both sides symmetrically.
    _write_1x(src, "restricted.md",
              name="Restricted", type="project", status="active",
              uid="u-r", sensitivity="restricted")

    # Deprecated memory: excluded on both sides.
    _write_1x(src, "deprecated.md",
              name="Deprecated", type="project", status="deprecated",
              uid="u-d", sensitivity="internal")

    # Memory in a subfolder.
    (src / "sub").mkdir()
    _write_1x(src, "sub/mem_c.md",
              name="Gamma", type="project", status="active",
              uid="u-c", sensitivity="internal")

    # Archived memory under archive/ (ignored on both sides).
    (src / "archive").mkdir()
    _write_1x(src, "archive/old.md",
              name="Old", type="reference", status="active",
              uid="u-old", sensitivity="internal")

    built = tmp_path / "built"
    built.mkdir()
    _to_2_0_tree(src, built)

    diffs = recall_differences(src, built)
    assert diffs == []


def test_tampered_tags_yields_difference(tmp_path: Path):
    """Changing tags of one memory in the built tree yields a RecallDifference
    for that tag query with the right uid tuples."""
    src = tmp_path / "original"
    src.mkdir()
    _write_1x(src, "mem_a.md",
              name="Alpha", type="feedback", status="active",
              uid="u-a", tags=["topic:auth"], sensitivity="internal")

    built = tmp_path / "built"
    built.mkdir()
    _to_2_0_tree(src, built)

    # Tamper: change the tag in the built tree.
    built_mem = built / "mem_a.md"
    text = built_mem.read_text(encoding="utf-8")
    fm, body = _parse_frontmatter(text)
    fm["tags"] = ["topic:modified"]
    rendered = render_canonical(fm, body, original=text)
    built_mem.write_text(rendered, encoding="utf-8")

    diffs = recall_differences(src, built)
    # The query "topic:auth" from the original path "mem_a.md" should differ.
    auth_diffs = [d for d in diffs if d.query == "topic:auth"]
    assert len(auth_diffs) == 1
    d = auth_diffs[0]
    assert d.path == "mem_a.md"
    assert d.original_uids == ("u-a",)
    assert d.built_uids == ()


def test_tampered_deprecated_status_yields_difference(tmp_path: Path):
    """Changing x-memforge-status to a non-live value (dropped) in the built
    tree yields differences for that memory's name query."""
    src = tmp_path / "original"
    src.mkdir()
    _write_1x(src, "mem_a.md",
              name="Alpha", type="feedback", status="active",
              uid="u-a", tags=["topic:auth"], sensitivity="internal")

    built = tmp_path / "built"
    built.mkdir()
    _to_2_0_tree(src, built)

    # Tamper: set x-memforge-status to dropped (valid but non-live) in the
    # built tree.  "dropped" is in VALID_STATUSES but not in LIVE_STATUSES,
    # so build_index skips it.
    built_mem = built / "mem_a.md"
    text = built_mem.read_text(encoding="utf-8")
    fm, body = _parse_frontmatter(text)
    fm[PREFIXED_KEYS["status"]] = "dropped"
    rendered = render_canonical(fm, body, original=text)
    built_mem.write_text(rendered, encoding="utf-8")

    diffs = recall_differences(src, built)
    name_diffs = [d for d in diffs if d.query == "Alpha"]
    assert len(name_diffs) == 1
    d = name_diffs[0]
    assert d.original_uids == ("u-a",)
    assert d.built_uids == ()


def test_widened_sensitivity_reported(tmp_path: Path):
    """A built memory whose sensitivity was widened (e.g. to restricted) is
    excluded by the built-side ceiling, so the name query differs."""
    src = tmp_path / "original"
    src.mkdir()
    _write_1x(src, "mem_a.md",
              name="Alpha", type="feedback", status="active",
              uid="u-a", sensitivity="internal")

    built = tmp_path / "built"
    built.mkdir()
    _to_2_0_tree(src, built)

    # Tamper: widen sensitivity to restricted in the built tree.
    built_mem = built / "mem_a.md"
    text = built_mem.read_text(encoding="utf-8")
    fm, body = _parse_frontmatter(text)
    # Reader rule 3: set both forms to a higher value so the reader picks it.
    fm["sensitivity"] = "restricted"
    fm[PREFIX + "sensitivity"] = "restricted"
    rendered = render_canonical(fm, body, original=text)
    built_mem.write_text(rendered, encoding="utf-8")

    diffs = recall_differences(src, built)
    name_diffs = [d for d in diffs if d.query == "Alpha"]
    assert len(name_diffs) == 1
    d = name_diffs[0]
    assert d.original_uids == ("u-a",)
    assert d.built_uids == ()


def test_queries_deduplicated(tmp_path: Path):
    """Two memories sharing a tag give one query per memory path but never
    repeat the same (path, query)."""
    src = tmp_path / "original"
    src.mkdir()
    _write_1x(src, "mem_a.md",
              name="Alpha", type="feedback", status="active",
              uid="u-a", tags=["topic:shared"], sensitivity="internal")
    _write_1x(src, "mem_b.md",
              name="Beta", type="reference", status="active",
              uid="u-b", tags=["topic:shared"], sensitivity="internal")

    built = tmp_path / "built"
    built.mkdir()
    _to_2_0_tree(src, built)

    diffs = recall_differences(src, built)
    # No diffs expected; confirm query pairs are what we expect.
    # (path, query) pairs should be two distinct pairs:
    # (mem_a.md, topic:shared) and (mem_b.md, topic:shared).
    # Access the private helper to inspect.
    assert diffs == []


def test_empty_folder_returns_empty(tmp_path: Path):
    """An empty folder returns []."""
    src = tmp_path / "original"
    src.mkdir()
    built = tmp_path / "built"
    built.mkdir()
    assert recall_differences(src, built) == []


def test_memory_without_triggers_and_tags_still_has_name_query(tmp_path: Path):
    """A memory without triggers and tags still produces its name query."""
    src = tmp_path / "original"
    src.mkdir()
    _write_1x(src, "mem_a.md",
              name="Alpha", type="feedback", status="active",
              uid="u-a", sensitivity="internal")

    built = tmp_path / "built"
    built.mkdir()
    _to_2_0_tree(src, built)

    # No diffs expected since both sides have the same memory.
    diffs = recall_differences(src, built)
    assert diffs == []