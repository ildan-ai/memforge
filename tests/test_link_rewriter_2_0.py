"""Tests for the link-rewriter check path over 2.0-form memory folders.

The folder index must resolve memories through the unified frontmatter view
so 2.0 files keep their uid and name, generated index files and archived
memories are excluded, and check output matches the 1.x report exactly.
"""

from __future__ import annotations

from pathlib import Path

from memforge.cli import link_rewriter
from tests._two_oh import make_invalid_config, make_mixed, make_pair


_VALID_LINK = "\nSee [alpha](mem:u-a).\n"


def _append(folder: Path, rel: str, text: str) -> None:
    path = folder / rel
    path.write_text(
        path.read_text(encoding="utf-8") + text,
        encoding="utf-8",
        newline="\n",
    )


def _check(root: Path, capsys) -> tuple[int, str]:
    idx = link_rewriter.index_folder(root)
    rc = link_rewriter.cmd_check(idx)
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines(keepends=True) if not ln.startswith("======")]
    return rc, "".join(lines)


def test_mem_uri_resolves_on_2_0(tmp_path, capsys):
    pair = make_pair(tmp_path)
    _append(pair.two, "detail_c.md", _VALID_LINK)
    rc, out = _check(pair.two, capsys)
    assert rc == 0
    assert "broken mem:uid" not in out
    assert "u-a" in link_rewriter.index_folder(pair.two).by_uid


def test_broken_mem_uri_still_reported_on_2_0(tmp_path, capsys):
    pair = make_pair(tmp_path)
    _append(pair.two, "detail_c.md", "\nSee [gone](mem:u-missing).\n")
    rc, out = _check(pair.two, capsys)
    assert rc == 1
    assert "1 broken mem:uid links" in out
    assert "mem:u-missing" in out


def test_check_equivalent_across_forms(tmp_path, capsys):
    pair = make_pair(tmp_path)
    _append(pair.one, "detail_c.md", _VALID_LINK)
    _append(pair.two, "detail_c.md", _VALID_LINK)
    rc1, out1 = _check(pair.one, capsys)
    rc2, out2 = _check(pair.two, capsys)
    assert (rc1, out1) == (rc2, out2)


def test_2_0_index_excludes_generated_and_archive(tmp_path, capsys):
    pair = make_pair(tmp_path)
    idx = link_rewriter.index_folder(pair.two)
    assert sorted(m.relpath.as_posix() for m in idx.memories) == [
        "access_e.md",
        "decision_a.md",
        "decision_b.md",
        "detail_c.md",
        "restricted_d.md",
        "topic/README.md",
        "topic/inner_h.md",
    ]
    assert sorted(m.uid for m in idx.memories) == [
        "u-a",
        "u-b",
        "u-c",
        "u-d",
        "u-e",
        "u-g",
        "u-h",
    ]
    _rc, out = _check(pair.two, capsys)
    assert "Tier=index: 5" in out
    assert "Tier=detail: 2" in out


def test_1x_folder_keeps_memory_named_index(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    (store / "index.md").write_text(
        "---\nuid: mem-idx\nname: index\ntier: index\n---\nA real memory.\n",
        encoding="utf-8",
        newline="\n",
    )
    assert [m.relpath.as_posix() for m in link_rewriter.index_folder(store).memories] == ["index.md"]


def test_1x_golden_check_output(tmp_path, capsys):
    pair = make_pair(tmp_path)
    _append(pair.one, "detail_c.md", _VALID_LINK)
    rc, out = _check(pair.one, capsys)
    assert rc == 0
    assert out == "  Files indexed: 7\n  With UID: 7\n  Tier=index: 5\n  Tier=detail: 2\n\n"


def test_alias_set_reads_2_0_name_and_uid(tmp_path):
    pair = make_pair(tmp_path)
    for folder in (pair.one, pair.two):
        m = link_rewriter.index_folder(folder).by_uid["u-a"]
        aliases = link_rewriter._build_alias_set(m)
        assert {"decision_a", "Alpha", "u-a"} <= aliases


def test_mixed_form_folder_indexes_both(tmp_path):
    folder = make_mixed(tmp_path)
    idx = link_rewriter.index_folder(folder)
    assert "u-c" in idx.by_uid
    assert "u-a" in idx.by_uid


def test_invalid_config_warns_and_still_indexes(tmp_path, capsys):
    folder = make_invalid_config(tmp_path)
    idx = link_rewriter.index_folder(folder)
    err = capsys.readouterr().err
    assert len(idx.memories) == 7
    assert "reading" in err
    assert "as 1.x" in err

def test_rename_writes_a_link_with_forward_slashes(tmp_path):
    (tmp_path / "a.md").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("[a](a.md)\n", encoding="utf-8")
    idx = link_rewriter.index_folder(tmp_path)
    assert link_rewriter.cmd_rename(idx, tmp_path / "a.md", tmp_path / "tools" / "a.md", dry_run=False) == 0
    assert (tmp_path / "b.md").read_text(encoding="utf-8") == "[a](tools/a.md)\n"
