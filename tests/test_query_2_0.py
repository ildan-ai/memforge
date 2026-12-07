"""memory-query must treat 1.x and canonical 2.0 folders identically.

The 2.0 form adds generated index files, a dot-prefixed archive folder and
migrated frontmatter keys; discovery and CLI output must hide those
differences so callers see the same hits either way.
"""

from __future__ import annotations

import json
import sys

from memforge.cli import query
from tests._two_oh import make_invalid_config, make_pair


def _run(monkeypatch, capsys, *args: str) -> str:
    """Run the CLI once and return stdout, asserting a clean exit."""
    monkeypatch.setattr(sys, "argv", ["memory-query", *args])
    assert query.main() == 0
    return capsys.readouterr().out


def test_markdown_equal_between_forms(tmp_path, monkeypatch, capsys):
    """Each filter must produce byte-identical markdown on both folder forms."""
    pair = make_pair(tmp_path)
    for extra in [
        [],
        ["--status", "active"],
        ["--status", "superseded"],
        ["--pinned"],
        ["--tier", "detail"],
        ["--owner", "team"],
        ["--type", "feedback"],
    ]:
        # Capture one run at a time: capsys holds only the latest output.
        one = _run(monkeypatch, capsys, "--path", str(pair.one), *extra)
        two = _run(monkeypatch, capsys, "--path", str(pair.two), *extra)
        assert one == two, extra


def test_unfiltered_markdown_golden_1x(tmp_path, monkeypatch, capsys):
    """The unfiltered 1.x listing has a fixed shape (sorted by rel path)."""
    pair = make_pair(tmp_path)
    golden = "\n".join(
        [
            "# memory-query results (7 hits)",
            "",
            "- [Alpha](decision_a.md): Alpha decision.",
            "- [Beta](decision_b.md): Beta decision.",
            "- [Delta](restricted_d.md): Delta restricted.",
            "- [Epsilon](access_e.md): Epsilon labelled.",
            "- [Eta](topic/inner_h.md): Eta in a subfolder.",
            "- [Gamma](detail_c.md): Gamma detail.",
            "- [Topic](topic/README.md): Topic rollup.",
        ]
    ) + "\n"
    out = _run(monkeypatch, capsys, "--path", str(pair.one))
    assert out == golden


def test_two_oh_skips_generated_and_archive(tmp_path):
    """Generated indexes and archive files must not appear as hits in 2.0."""
    pair = make_pair(tmp_path)
    assert sorted(h.rel for h in query.discover(pair.two)) == sorted(
        h.rel for h in query.discover(pair.one)
    )


def test_json_values_equal_between_forms(tmp_path, monkeypatch, capsys):
    """Core frontmatter fields must match between forms once migrated."""
    pair = make_pair(tmp_path)
    seen = []
    for folder in (pair.one, pair.two):
        out = _run(
            monkeypatch, capsys, "--path", str(folder), "--format", "json"
        )
        items = json.loads(out)
        seen.append(
            sorted(
                (
                    item["rel"],
                    item["frontmatter"]["name"],
                    item["frontmatter"]["uid"],
                    item["frontmatter"]["tier"],
                    item["frontmatter"]["status"],
                    item["frontmatter"].get("pinned", False),
                    item["frontmatter"]["owner"],
                )
                for item in items
            )
        )
    assert seen[0] == seen[1]


def test_access_conflict_is_left_out(tmp_path):
    """A memory whose access label conflicts with the store is not a hit."""
    pair = make_pair(tmp_path)
    path = pair.two / "access_e.md"
    text = path.read_text(encoding="utf-8")
    assert "\naccess: team-x\n" in text
    path.write_text(
        text.replace("\naccess: team-x\n", "\naccess: team-y\n", 1),
        encoding="utf-8",
        newline="\n",
    )
    rels = [h.rel for h in query.discover(pair.two)]
    assert "access_e.md" not in rels
    assert "decision_a.md" in rels


def test_1x_folder_keeps_memory_named_index(tmp_path):
    """In a 1.x folder, index.md is a real memory, not a generated file."""
    folder = tmp_path / "plain"
    folder.mkdir()
    (folder / "index.md").write_text(
        "---\nname: Index memory\ntype: reference\ndescription: A memory named index.\n---\nBody.\n",
        encoding="utf-8",
        newline="\n",
    )
    assert [h.rel for h in query.discover(folder)] == ["index.md"]


def test_1x_folder_prunes_dot_archive(tmp_path):
    """The dot-prefixed archive folder is skipped in every form."""
    folder = tmp_path / "plain2"
    (folder / ".archive").mkdir(parents=True)
    (folder / ".archive" / "old.md").write_text(
        "---\nname: Old\ntype: reference\ndescription: Old memory.\n---\nOld body.\n",
        encoding="utf-8",
        newline="\n",
    )
    (folder / "live.md").write_text(
        "---\nname: Live\ntype: reference\ndescription: Live memory.\n---\nLive body.\n",
        encoding="utf-8",
        newline="\n",
    )
    assert [h.rel for h in query.discover(folder)] == ["live.md"]


def test_broken_config_reads_as_1x_and_warns(tmp_path, capsys):
    """An unparsable spec_version falls back to 1.x reading with a warning."""
    folder = make_invalid_config(tmp_path)
    hits = query.discover(folder)
    assert "Alpha" in [h.fm["name"] for h in hits]
    err = capsys.readouterr().err
    assert "reading" in err
    assert "as 1.x" in err


def test_1x_hit_frontmatter_is_parsed_object_unchanged(tmp_path):
    """1.x hits expose the parsed frontmatter, not raw migration metadata."""
    pair = make_pair(tmp_path)
    for hit in query.discover(pair.one):
        assert not [k for k in hit.fm if k.startswith("x-memforge-")]
        assert isinstance(hit.fm["name"], str)