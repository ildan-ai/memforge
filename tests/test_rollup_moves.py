"""memory-rollup add, sweep, and create/undo on a 2.0 folder."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from memforge import frontmatter, recall
from memforge.bundle import render_canonical
from memforge.bundle_migrate import to_2_0
from memforge.cli import _rollup_moves, index_gen, link_rewriter, rollup


FORMS = ["1.x", "2.0"]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _note(folder: Path, rel: str, body: str = "Body.\n", **over) -> Path:
    stem = Path(rel).stem
    fm = {
        "name": stem,
        "description": f"about {stem}",
        "type": "project",
        "uid": f"mem-{stem}",
        "tier": "index",
        "tags": ["topic:tools"],
        "owner": "operator",
        "status": "active",
        "sensitivity": "internal",
        "created": "2026-01-01",
        **over,
    }
    two = (folder / ".memforge" / "config.yaml").exists()
    if two:
        text = render_canonical(to_2_0(fm, superseded_by_path=None, competing_claim=False), body)
    else:
        text = frontmatter.render(fm, body)
    path = folder / rel
    _write(path, text)
    old = os.stat(path).st_mtime - 7 * 86400
    os.utime(path, (old, old))
    return path


def _folder(tmp_path: Path, form: str) -> Path:
    folder = tmp_path / "memory"
    folder.mkdir()
    if form == "2.0":
        _write(folder / ".memforge" / "config.yaml", 'spec_version: "2.0.0"\n')
    return folder.resolve()


def _snapshot(folder: Path) -> dict[str, bytes]:
    """Every file and folder, without the history folder and lock files."""
    out = {}
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder).as_posix()
        if rel.startswith((".memforge-rollup-history", ".memforge/")) and rel != ".memforge/config.yaml":
            continue
        out[rel] = path.read_bytes() if path.is_file() else b"<dir>"
    return out


def _check_links(folder: Path) -> None:
    assert link_rewriter.cmd_check(link_rewriter.index_folder(folder)) == 0


def _fm(path: Path) -> dict:
    return frontmatter.parse(path.read_text(encoding="utf-8"))[0]


def _linked_store(folder: Path) -> None:
    _note(folder, "a.md", "To [b](b.md), [out](stays.md), [[b]], [[stays]], [u](mem:mem-b).\n")
    _note(folder, "b.md", "Back to [a](./a.md#part) and [archived](.archive/old.md).\n[ref]: stays.md\n")
    _note(folder, "stays.md", "Into [a](a.md), [t](b.md \"title\"), [[a]].\n", tags=["topic:other"])
    _note(folder, ".archive/old.md", "Old, see [a](../a.md).\n", status="archived", tier="detail")


@pytest.mark.parametrize("form", FORMS)
def test_sweep_rewrites_links_and_undo_restores_bytes(tmp_path, form, capsys):
    folder = _folder(tmp_path, form)
    _linked_store(folder)
    before = _snapshot(folder)

    assert rollup.cmd_sweep(folder, 2, 24, dry_run=False) == 0

    a, b = folder / "tools" / "a.md", folder / "tools" / "b.md"
    assert "[b](b.md), [out](../stays.md), [[b]], [[stays]], [u](mem:mem-b)" in a.read_text()
    assert "[a](a.md#part)" in b.read_text()
    assert "[archived](../.archive/old.md)" in b.read_text()
    assert "[ref]: ../stays.md" in b.read_text()
    assert 'Into [a](tools/a.md), [t](tools/b.md "title"), [[a]].' in (folder / "stays.md").read_text()
    assert "[a](../tools/a.md)" in (folder / ".archive" / "old.md").read_text()
    assert _fm(a).get("x-memforge-tier", _fm(a).get("tier")) == "detail"
    readme = (folder / "tools" / "README.md").read_text()
    assert "- [a](a.md): about a" in readme and "- [b](b.md): about b" in readme
    _check_links(folder)

    assert rollup.cmd_undo(folder, "tools", dry_run=False) == 0
    assert _snapshot(folder) == before


def test_create_on_2_0_writes_canonical_readme_that_index_gen_lists(tmp_path, capsys):
    folder = _folder(tmp_path, "2.0")
    _note(folder, "a.md")
    _note(folder, "b.md", sensitivity="public")
    before = _snapshot(folder)

    rc = rollup.cmd_create(
        folder, "tools", [Path("a.md"), Path("b.md")], ["tools", "shell"], None, False, "Shell and tools."
    )

    assert rc == 0
    fm = _fm(folder / "tools" / "README.md")
    assert fm["sensitivity"] == fm["x-memforge-sensitivity"] == "internal"
    assert fm["tags"] == ["topic:tools", "topic:shell"]
    assert fm["description"] == "Shell and tools."
    assert index_gen.process(folder, "write") == 0
    index = (folder / "MEMORY.md").read_text()
    assert "(tools/README.md)" in index and "(a.md)" not in index
    (folder / "MEMORY.md").unlink()
    for generated in folder.rglob("index.md"):
        if generated.parent != folder:
            continue
        generated.unlink()
    assert rollup.cmd_undo(folder, "tools", dry_run=False) == 0
    after = _snapshot(folder)
    assert after == before


MARK = {"1.x": "do_not_inject", "2.0": "x-memforge-do-not-inject"}


def _indexes(folder: Path, work: Path, unmarked: bool) -> dict[str, bytes]:
    """The generated indexes of a copy of ``folder``, optionally with the mark removed."""
    shutil.copytree(folder, work)
    if unmarked:
        readme = work / "tools" / "README.md"
        lines = readme.read_bytes().splitlines(keepends=True)
        readme.write_bytes(b"".join(x for x in lines if b"inject:" not in x))
    assert index_gen.process(work, "write") == 0
    return {
        p.relative_to(work).as_posix(): p.read_bytes()
        for p in work.rglob("*.md")
        if p.name in ("MEMORY.md", "index.md")
    }


def _recalled(folder: Path) -> list[str]:
    return sorted(h.path for h in recall.recall("tools", [recall.build_index(folder)]))


@pytest.mark.parametrize("operation", ["create", "sweep"])
@pytest.mark.parametrize("form", FORMS)
def test_a_new_rollup_readme_is_left_out_of_recall_but_not_the_index(tmp_path, monkeypatch, form, operation):
    monkeypatch.setattr(rollup, "find_link_rewriter", lambda: None)
    folder = _folder(tmp_path, form)
    _note(folder, "a.md")
    _note(folder, "b.md")
    before = _snapshot(folder)

    if operation == "create":
        assert rollup.cmd_create(folder, "tools", [Path("a.md"), Path("b.md")], None, None, False) == 0
    else:
        assert rollup.cmd_sweep(folder, 2, 24, False) == 0

    assert _fm(folder / "tools" / "README.md").get(MARK[form]) is True
    assert _recalled(folder) == ["tools/a.md", "tools/b.md"]
    indexes = _indexes(folder, tmp_path / "marked", unmarked=False)
    assert b"(tools/README.md)" in indexes["MEMORY.md"]
    assert indexes == _indexes(folder, tmp_path / "unmarked", unmarked=True)

    assert rollup.cmd_undo(folder, "tools", False) == 0
    assert _snapshot(folder) == before


@pytest.mark.parametrize("form", FORMS)
def test_add_and_undo_keep_the_recall_mark_of_a_new_rollup(tmp_path, monkeypatch, form):
    monkeypatch.setattr(rollup, "find_link_rewriter", lambda: None)
    folder = _folder(tmp_path, form)
    _note(folder, "a.md")
    assert rollup.cmd_create(folder, "tools", [Path("a.md")], None, None, False) == 0
    _note(folder, "b.md")
    readme = folder / "tools" / "README.md"
    created = readme.read_bytes()

    assert rollup.cmd_add(folder, "tools", [Path("b.md")], False, "New words.") == 0

    assert _fm(readme).get(MARK[form]) is True
    assert "tools/README.md" not in _recalled(folder)
    assert rollup.cmd_undo(folder, "tools", False) == 0
    assert readme.read_bytes() == created


@pytest.mark.parametrize("operation", ["add", "sweep"])
@pytest.mark.parametrize("form", FORMS)
def test_an_existing_rollup_readme_is_not_given_the_recall_mark(tmp_path, form, operation):
    folder = _folder(tmp_path, form)
    readme = _note(folder, "tools/README.md", "# Tools\n", name="Tools")
    _note(folder, "a.md")

    if operation == "add":
        assert rollup.cmd_add(folder, "tools", [Path("a.md")], False, "New words.") == 0
    else:
        assert rollup.cmd_sweep(folder, 5, 24, False) == 0

    assert (folder / "tools" / "a.md").exists()
    assert b"inject" not in readme.read_bytes()


@pytest.mark.parametrize("form", FORMS)
def test_the_nested_metadata_tier_moves_with_the_top_level_one(tmp_path, form):
    folder = _folder(tmp_path, form)
    text = "---\nname: a\ndescription: |-\n  tier: index\ntier: index\nmetadata:\n  tier: index\ntags: [topic:tools]\n---\nx\n"
    _write(folder / "a.md", text)
    before = _snapshot(folder)

    assert rollup.cmd_sweep(folder, 1, 0, False) == 0

    moved = (folder / "tools" / "a.md").read_text()
    assert "\ntier: detail\nmetadata:\n  tier: detail\n" in moved
    assert "description: |-\n  tier: index\n" in moved
    assert _fm(folder / "tools" / "README.md")["type"] == "reference"
    assert rollup.cmd_undo(folder, "tools", False) == 0
    assert _snapshot(folder) == before


def test_a_metadata_mapping_on_one_line_moves_too(tmp_path):
    folder = _folder(tmp_path, "2.0")
    _write(folder / "a.md", "---\nx-memforge-tier: index\nmetadata: {created: '2026-01-01', tier: index}\ntags: [topic:tools]\n---\nx\n")
    before = _snapshot(folder)

    assert rollup.cmd_sweep(folder, 1, 0, False) == 0

    assert "created: '2026-01-01', tier: detail}" in (folder / "tools" / "a.md").read_text()
    assert rollup.cmd_undo(folder, "tools", False) == 0
    assert _snapshot(folder) == before


@pytest.mark.parametrize("form", FORMS)
def test_add_appends_under_unsorted_and_refreshes_count(tmp_path, form):
    folder = _folder(tmp_path, form)
    _note(folder, "tools/README.md", "## Kept\n\n- [old](old.md)\n\n### Unsorted\n\n## After\n",
          name="Tools", description="Rollup of 1 memories.")
    _note(folder, "tools/old.md", tier="detail")
    _note(folder, "new.md")
    before = _snapshot(folder)

    assert rollup.cmd_add(folder, "tools", [Path("new.md")], False) == 0

    text = (folder / "tools" / "README.md").read_text()
    assert "## Kept\n\n- [old](old.md)\n\n### Unsorted\n\n- [new](new.md): about new\n\n## After\n" in text
    assert "Rollup of 2 memories." in text
    _check_links(folder)
    assert rollup.cmd_undo(folder, "tools", False) == 0
    assert _snapshot(folder) == before


@pytest.mark.parametrize("form", FORMS)
def test_add_raises_readme_sensitivity_for_a_restricted_member(tmp_path, form, capsys):
    folder = _folder(tmp_path, form)
    _note(folder, "tools/README.md", "# Tools\n", name="Tools")
    _note(folder, "secret.md", sensitivity="restricted")

    assert rollup.cmd_add(folder, "tools", [Path("secret.md")], False, "New words.") == 0

    fm = _fm(folder / "tools" / "README.md")
    assert fm["sensitivity"] == "restricted"
    assert fm.get("x-memforge-sensitivity", "restricted") == "restricted"
    assert fm["description"] == "New words."
    assert "above the index ceiling" in capsys.readouterr().err


@pytest.mark.parametrize("existing", [False, True])
def test_a_restricted_note_never_hides_other_notes(tmp_path, capsys, existing):
    folder = _folder(tmp_path, "2.0")
    _note(folder, "secret.md", sensitivity="restricted")
    _note(folder, "plain.md")
    if existing:
        _note(folder, "tools/README.md", "# Tools\n", name="Tools")
        _note(folder, "tools/old.md", tier="detail")
    before = _snapshot(folder)

    if existing:
        rc = rollup.cmd_add(folder, "tools", [Path("secret.md")], False)
    else:
        rc = rollup.cmd_create(folder, "tools", [Path("secret.md"), Path("plain.md")], None, None, False)

    assert rc == 2
    assert "would drop out of MEMORY.md" in capsys.readouterr().err
    assert _snapshot(folder) == before


@pytest.mark.parametrize("form", FORMS)
def test_a_generated_index_follows_the_move_and_the_undo(tmp_path, form):
    folder = _folder(tmp_path, form)
    _linked_store(folder)
    assert index_gen.process(folder, "write") == 0
    before = _snapshot(folder)

    assert rollup.cmd_sweep(folder, 2, 24, False) == 0
    text = (folder / "MEMORY.md").read_text(encoding="utf-8")
    assert "(tools/README.md)" in text and "(a.md)" not in text

    assert rollup.cmd_undo(folder, "tools", False) == 0
    assert _snapshot(folder) == before


@pytest.mark.parametrize("fail_on", ["rename", "write"])
def test_a_failed_undo_can_be_run_again(tmp_path, monkeypatch, fail_on):
    from memforge.cli import _rollup_moves as moves_mod

    folder = _folder(tmp_path, "2.0")
    _linked_store(folder)
    before = _snapshot(folder)
    assert rollup.cmd_sweep(folder, 2, 24, False) == 0
    moved = folder / "tools" / "a.md"
    moved.write_bytes(moved.read_bytes() + b"Added later.\n")
    swept = _snapshot(folder)
    name = "_rename" if fail_on == "rename" else "replace_bytes"
    real = getattr(moves_mod, name)
    calls = []

    def broken(*args):
        calls.append(args)
        if len(calls) == 2:
            raise OSError("disk gone")
        return real(*args)

    monkeypatch.setattr(moves_mod, name, broken)
    assert rollup.cmd_undo(folder, "tools", False) == 2
    assert _snapshot(folder) == swept
    monkeypatch.undo()

    assert rollup.cmd_undo(folder, "tools", False) == 0
    after = _snapshot(folder)
    assert after.pop("a.md") == before.pop("a.md") + b"Added later.\n"
    assert after == before


def test_an_undo_stopped_during_cleanup_finishes_when_run_again(tmp_path, monkeypatch):
    folder = _folder(tmp_path, "2.0")
    _linked_store(folder)
    before = _snapshot(folder)
    assert rollup.cmd_sweep(folder, 2, 24, False) == 0
    real = Path.unlink

    def broken(path, *args, **kwargs):
        if path.name == "README.md":
            raise OSError("disk gone")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", broken)
    assert rollup.cmd_undo(folder, "tools", False) == 2
    monkeypatch.undo()

    assert rollup.cmd_undo(folder, "tools", False) == 0
    assert _snapshot(folder) == before


def test_a_stale_index_is_reported_by_the_exit_code(tmp_path, monkeypatch, capsys):
    folder = _folder(tmp_path, "2.0")
    _linked_store(folder)
    assert index_gen.process(folder, "write") == 0
    monkeypatch.setattr(index_gen, "process", lambda *args: 1)

    assert rollup.cmd_sweep(folder, 2, 24, False) == 1

    assert "the files moved, but memory-index-gen" in capsys.readouterr().err


def test_a_hand_kept_index_that_mentions_the_header_is_left_alone(tmp_path):
    folder = _folder(tmp_path, "2.0")
    _linked_store(folder)
    text = f"# Mine\n\nThe line `{index_gen.GENERATED_HEADER.splitlines()[0]}` marks a generated file.\n[a](a.md)\n"
    _write(folder / "MEMORY.md", text)
    before = _snapshot(folder)

    assert rollup.cmd_sweep(folder, 2, 24, False) == 0

    # Not regenerated; only its link follows the note.
    assert (folder / "MEMORY.md").read_text(encoding="utf-8") == text.replace("(a.md)", "(tools/a.md)")
    assert rollup.cmd_undo(folder, "tools", False) == 0
    assert _snapshot(folder) == before


def test_a_generated_header_on_the_first_line_is_still_a_generated_index(tmp_path):
    folder = _folder(tmp_path, "2.0")
    _linked_store(folder)
    _write(folder / "MEMORY.md", index_gen.GENERATED_HEADER + "- [a](a.md)\n")

    assert rollup.cmd_sweep(folder, 2, 24, False) == 0

    assert "(a.md)" not in (folder / "MEMORY.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("form", FORMS)
def test_sweep_skips_and_names_what_it_must_leave(tmp_path, form, capsys):
    folder = _folder(tmp_path, form)
    _note(folder, "a.md")
    _note(folder, "b.md")
    _note(folder, "pin.md", pinned=True)
    _note(folder, "bare.md", tags=["x"])
    _note(folder, "hidden.md", sensitivity="restricted")
    fresh = _note(folder, "fresh.md")
    os.utime(fresh)
    (folder / "link.md").symlink_to(folder / "a.md")

    assert rollup.cmd_sweep(folder, 2, 24, False) == 0

    out = capsys.readouterr().out
    for line in ("pin.md (pinned)", "bare.md (no topic tag)", "fresh.md (modified recently)",
                 "link.md (a symlink)", "1 restricted note(s) stay in the root"):
        assert line in out
    assert "hidden" not in out
    assert sorted(p.name for p in (folder / "tools").glob("[ab].md")) == ["a.md", "b.md"]
    assert (folder / "hidden.md").exists() and (folder / "fresh.md").exists()


@pytest.mark.parametrize("form", FORMS)
def test_second_sweep_changes_nothing(tmp_path, form, capsys):
    folder = _folder(tmp_path, form)
    _linked_store(folder)
    assert rollup.cmd_sweep(folder, 2, 24, False) == 0
    once = _snapshot(folder)
    records = len(list((folder / rollup.HISTORY_DIRNAME).iterdir()))

    assert rollup.cmd_sweep(folder, 2, 24, False) == 0

    assert _snapshot(folder) == once
    assert len(list((folder / rollup.HISTORY_DIRNAME).iterdir())) == records
    assert "nothing to move" in capsys.readouterr().out


def test_sweep_below_the_minimum_and_dry_run_write_nothing(tmp_path):
    folder = _folder(tmp_path, "2.0")
    _note(folder, "a.md")
    _note(folder, "b.md")
    before = _snapshot(folder)
    assert rollup.cmd_sweep(folder, 3, 24, False) == 0
    assert rollup.cmd_sweep(folder, 2, 24, True) == 0
    assert _snapshot(folder) == before
    assert not (folder / rollup.HISTORY_DIRNAME).exists()


def test_sweep_follows_any_tag_of_a_rollup_readme(tmp_path, capsys):
    folder = _folder(tmp_path, "2.0")
    _note(folder, "google/README.md", "# G\n", name="Google", tags=["topic:gmail", "topic:drive"])
    _note(folder, "drive/README.md", "# D\n", name="Drive", tags=["topic:drive"])
    _note(folder, "one/README.md", "# O\n", name="One", tags=["topic:both"])
    _note(folder, "two/README.md", "# T\n", name="Two", tags=["topic:both"])
    _note(folder, "mail.md", tags=["topic:gmail"])
    _note(folder, "disk.md", tags=["topic:drive"])
    _note(folder, "either.md", tags=["topic:both"])

    assert rollup.cmd_sweep(folder, 5, 24, False) == 0

    assert (folder / "google" / "mail.md").exists()
    assert (folder / "drive" / "disk.md").exists()
    assert (folder / "either.md").exists()
    assert "either.md (several rollups carry topic both)" in capsys.readouterr().out


def test_sweep_leaves_a_name_collision(tmp_path, capsys):
    folder = _folder(tmp_path, "2.0")
    _note(folder, "tools/README.md", "# Tools\n", name="Tools")
    _note(folder, "tools/a.md", "Theirs.\n", tier="detail")
    _note(folder, "a.md", "Mine.\n")
    before = _snapshot(folder)

    assert rollup.cmd_sweep(folder, 5, 24, False) == 0

    assert "a.md (name already in tools/)" in capsys.readouterr().out
    assert _snapshot(folder) == before
    assert rollup.cmd_add(folder, "tools", [Path("a.md")], False) == 2
    assert _snapshot(folder) == before


@pytest.mark.parametrize("fail_on", ["rename", "write"])
def test_failure_part_way_leaves_the_folder_as_it_was(tmp_path, monkeypatch, fail_on):
    from memforge.cli import _rollup_moves as moves_mod

    folder = _folder(tmp_path, "2.0")
    _linked_store(folder)
    before = _snapshot(folder)
    name = "_rename" if fail_on == "rename" else "replace_bytes"
    real = getattr(moves_mod, name)
    calls = []

    def broken(*args):
        calls.append(args)
        if len(calls) == (2 if fail_on == "rename" else 3):
            raise OSError("disk gone")
        return real(*args)

    monkeypatch.setattr(moves_mod, name, broken)
    assert rollup.cmd_sweep(folder, 2, 24, False) == 2
    assert _snapshot(folder) == before
    assert not list((folder / rollup.HISTORY_DIRNAME).glob("*.json"))


def test_a_name_taken_during_the_run_is_left_alone(tmp_path, monkeypatch):
    from memforge.cli import _rollup_moves as moves_mod

    folder = _folder(tmp_path, "2.0")
    _linked_store(folder)
    before = _snapshot(folder)
    real = moves_mod._rename

    def raced(root, old, new):
        if old == "b.md":
            _write(root / new, "theirs\n")
        return real(root, old, new)

    monkeypatch.setattr(moves_mod, "_rename", raced)

    assert rollup.cmd_sweep(folder, 2, 24, False) == 2

    assert (folder / "tools" / "b.md").read_text() == "theirs\n"
    after = _snapshot(folder)
    assert {k: v for k, v in after.items() if not k.startswith("tools")} == before


def test_a_run_killed_part_way_can_be_undone(tmp_path, monkeypatch):
    from memforge.cli import _rollup_moves as moves_mod

    folder = _folder(tmp_path, "2.0")
    _linked_store(folder)
    before = _snapshot(folder)
    real = moves_mod._rename
    calls = []

    def broken(*args):
        calls.append(args)
        if len(calls) == 2:
            raise OSError("killed")
        return real(*args)

    monkeypatch.setattr(moves_mod, "_rename", broken)
    monkeypatch.setattr(moves_mod, "revert", lambda *a, **k: (_ for _ in ()).throw(OSError("killed")))
    assert rollup.cmd_sweep(folder, 2, 24, False) == 2
    monkeypatch.undo()

    assert rollup.cmd_undo(folder, "tools", False) == 0
    assert _snapshot(folder) == before


@pytest.mark.parametrize("form", FORMS)
def test_undo_keeps_edits_made_after_the_run(tmp_path, form, capsys):
    folder = _folder(tmp_path, form)
    _linked_store(folder)
    assert rollup.cmd_sweep(folder, 2, 24, False) == 0
    moved = folder / "tools" / "a.md"
    moved.write_bytes(moved.read_bytes() + b"Added later.\n")
    stays = folder / "stays.md"
    stays.write_bytes(stays.read_bytes() + b"Also later, [b](tools/b.md).\n")
    _note(folder, "since.md", "New [a](tools/a.md).\n", tags=["topic:other"])
    readme = folder / "tools" / "README.md"
    readme.write_bytes(readme.read_bytes() + b"Hand written.\n")

    assert rollup.cmd_undo(folder, "tools", False) == 0

    text = (folder / "a.md").read_text()
    assert "Added later." in text and "[out](stays.md)" in text
    tier = _fm(folder / "a.md")
    assert tier.get("x-memforge-tier", tier.get("tier")) == "index"
    assert "Also later, [b](b.md)." in stays.read_text()
    assert "New [a](a.md)." in (folder / "since.md").read_text()
    saved = list((folder / rollup.HISTORY_DIRNAME).glob("*.README.saved"))
    assert len(saved) == 1 and b"Hand written." in saved[0].read_bytes()
    assert not (folder / "tools").exists()
    _check_links(folder)


def test_undo_of_create_waits_for_a_later_add(tmp_path, capsys):
    folder = _folder(tmp_path, "2.0")
    for name in ("a.md", "b.md", "c.md"):
        _note(folder, name)
    before = _snapshot(folder)
    assert rollup.cmd_create(folder, "tools", [Path("a.md"), Path("b.md")], None, None, False) == 0
    assert rollup.cmd_add(folder, "tools", [Path("c.md")], False) == 0

    assert rollup.cmd_undo(folder, "tools", False) == 0  # the add
    assert rollup.cmd_undo(folder, "tools", False) == 0  # the create
    assert _snapshot(folder) == before


def test_crlf_and_bom_survive_on_1x(tmp_path):
    folder = _folder(tmp_path, "1.x")
    _note(folder, "a.md")
    _note(folder, "b.md")
    _write(folder / "win.md", "\ufeff---\r\nname: win\r\ntags: [x]\r\n---\r\n[a](a.md)\r\n")
    before = _snapshot(folder)
    assert rollup.cmd_sweep(folder, 2, 24, False) == 0
    assert (folder / "win.md").read_bytes().endswith(b"[a](tools/a.md)\r\n")
    assert rollup.cmd_undo(folder, "tools", False) == 0
    assert _snapshot(folder) == before


@pytest.mark.parametrize(
    "change",
    [
        {"moved": [{"from": "../x.md", "to": "tools/../x.md"}]},
        {"edits": {"../outside.md": {"before": "", "after": "", "spans": []}}},
        {"timestamp": "../../escape"},
        {"made_dirs": [".."]},
    ],
)
def test_undo_refuses_a_tampered_record(tmp_path, change):
    folder = _folder(tmp_path, "2.0")
    _note(folder, "a.md")
    _note(folder, "b.md")
    assert rollup.cmd_sweep(folder, 2, 24, False) == 0
    record_path = next((folder / rollup.HISTORY_DIRNAME).glob("*.json"))
    record = json.loads(record_path.read_text())
    record_path.write_text(json.dumps({**record, **change}))
    before = _snapshot(folder)

    assert rollup.cmd_undo(folder, "tools", False) == 2

    assert _snapshot(folder) == before


def test_undo_on_2_0_reverses_a_record_written_on_1x(tmp_path):
    folder = _folder(tmp_path, "1.x")
    _note(folder, "a.md", "[s](stays.md)\n")
    _note(folder, "stays.md", "[a](a.md)\n")
    assert rollup.cmd_create(folder, "tools", [Path("a.md")], None, None, False) == 0
    _write(folder / ".memforge" / "config.yaml", 'spec_version: "2.0.0"\n')

    assert rollup.cmd_undo(folder, "tools", False) == 0

    assert "[s](stays.md)" in (folder / "a.md").read_text()
    assert "[a](a.md)" in (folder / "stays.md").read_text()
    assert not (folder / "tools").exists()


def test_superseded_by_path_follows_the_move(tmp_path):
    folder = _folder(tmp_path, "2.0")
    _note(folder, "a.md")
    old = folder / "old.md"
    _write(old, "---\nstatus: deprecated\nsuperseded_by: /a.md\nx-memforge-status: superseded\n---\nx\n")
    assert rollup.cmd_create(folder, "tools", [Path("a.md")], None, None, False) == 0
    assert "superseded_by: /tools/a.md\n" in old.read_text()


@pytest.mark.parametrize("name", ["index.md", "README.md", "MEMORY.md"])
def test_generated_and_index_names_are_never_moved(tmp_path, name):
    folder = _folder(tmp_path, "2.0")
    _write(folder / name, "x\n")
    assert rollup.cmd_create(folder, "tools", [Path(name)], None, None, False) == 2
    assert (folder / name).exists()


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("name", ["readme.md", "ReadMe.md"])
def test_a_note_named_like_the_rollup_readme_is_never_moved(tmp_path, form, name):
    """Where names ignore case, the new README.md would be written over it."""
    folder = _folder(tmp_path, form)
    _note(folder, name, "Only copy.\n")
    _note(folder, "a.md")
    _note(folder, "b.md")
    note = (folder / name).read_bytes()
    before = _snapshot(folder)

    assert rollup.cmd_create(folder, "tools", [Path(name), Path("a.md")], None, None, False) == 2
    assert _snapshot(folder) == before

    assert rollup.cmd_sweep(folder, 2, 24, False) == 0
    assert (folder / name).read_bytes() == note
    assert (folder / "tools" / "a.md").is_file()

    after = _snapshot(folder)
    assert rollup.cmd_add(folder, "tools", [Path(name)], False) == 2
    assert _snapshot(folder) == after


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_replacing_a_planted_link_does_not_copy_its_mode(tmp_path):
    folder = _folder(tmp_path, "2.0")
    _write(folder / "target.md", "t\n")
    (folder / "saved").symlink_to("target.md")
    link_mode = os.lstat(folder / "saved").st_mode & 0o777

    _rollup_moves.replace_bytes(folder, folder / "saved", b"new\n")

    assert not (folder / "saved").is_symlink()
    assert (folder / "saved").stat().st_mode & 0o777 != link_mode
    assert (folder / "target.md").read_bytes() == b"t\n"


@pytest.mark.parametrize("form", FORMS)
def test_a_folder_whose_readme_is_spelled_otherwise_is_not_a_rollup(tmp_path, form):
    """Where names ignore case it opened as README.md, got no pointer, and hid the note."""
    folder = _folder(tmp_path, form)
    _note(folder, "tools/readme.md", tier="detail")
    _note(folder, "new.md")
    before = _snapshot(folder)

    assert rollup.cmd_add(folder, "tools", [Path("new.md")], False) == 2
    assert rollup.cmd_sweep(folder, 1, 24, False) == 0
    assert _snapshot(folder) == before


def _planted(folder: Path, **record) -> Path:
    """A history record written by hand, as anyone who can commit could."""
    stamp = "20261222T120000Z"
    full = {
        "schema": "memforge-rollup-history/v2", "operation": "create", "timestamp": stamp,
        "slugs": ["tools"], "moved": [], "edits": {}, "made_dirs": [], "readmes": [], **record,
    }
    path = folder / rollup.HISTORY_DIRNAME / f"{stamp}-tools.json"
    _write(path, json.dumps(full))
    return path


def _copies(folder: Path) -> list[bytes]:
    return sorted(p.read_bytes() for p in (folder / rollup.HISTORY_DIRNAME).iterdir() if ".saved" in p.name)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("known", [False, True])
def test_undo_refuses_a_created_readme_that_no_note_moved_into(tmp_path, form, known):
    folder = _folder(tmp_path, form)
    _note(folder, "tools/README.md", "My own uncommitted note.\n")
    mine = (folder / "tools" / "README.md").read_bytes()
    readme = {"path": "tools/README.md", "created": True, "added": []}
    if known:
        readme["after"] = _digest(mine)
    _planted(folder, readmes=[readme])

    assert rollup.cmd_undo(folder, "tools", False) == 2
    assert (folder / "tools" / "README.md").read_bytes() == mine


def test_undo_refuses_a_1x_create_record_that_moved_nothing(tmp_path):
    folder = _folder(tmp_path, "1.x")
    _write(folder / "tools" / "README.md", "My own note.\n")
    record = {"schema": "memforge-rollup-history/v1", "operation": "create", "slug": "tools",
              "moved": [], "readme": str(folder / "tools" / "README.md")}
    _write(folder / rollup.HISTORY_DIRNAME / "20261222T120000Z-tools.json", json.dumps(record))

    assert rollup.cmd_undo(folder, "tools", False) == 2
    assert (folder / "tools" / "README.md").read_text() == "My own note.\n"


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("operation", ["create", "sweep"])
def test_undo_keeps_a_copy_of_an_untouched_readme_and_no_earlier_copy_is_lost(tmp_path, form, operation):
    folder = _folder(tmp_path, form)
    _note(folder, "a.md")
    if operation == "create":
        assert rollup.cmd_create(folder, "tools", [Path("a.md")], None, None, False) == 0
    else:
        assert rollup.cmd_sweep(folder, 1, 24, False) == 0
    readme = (folder / "tools" / "README.md").read_bytes()
    record = next((folder / rollup.HISTORY_DIRNAME).glob("*.json"))
    earlier = record.parent / f"{record.stem}.README.saved"
    earlier.write_bytes(b"earlier copy\n")

    assert rollup.cmd_undo(folder, "tools", False) == 0

    assert earlier.read_bytes() == b"earlier copy\n"
    assert readme in _copies(folder)
    assert not (folder / "tools").exists()


@pytest.mark.parametrize("form", FORMS)
def test_undo_lists_each_file_it_rewrites_or_removes_before_it_does(tmp_path, form, monkeypatch, capsys):
    folder = _folder(tmp_path, form)
    _linked_store(folder)
    assert index_gen.process(folder, "write") == 0
    assert rollup.cmd_sweep(folder, 2, 24, False) == 0
    expected = ["rewrite: stays.md", "rewrite: tools/a.md", "rewrite: .archive/old.md",
                "remove: tools/README.md", "regenerate: MEMORY.md"]
    if form == "2.0":
        expected += ["remove: tools/index.md", "regenerate: index.md"]
    before = _snapshot(folder)
    capsys.readouterr()

    assert rollup.cmd_undo(folder, "tools", True) == 0
    shown = capsys.readouterr().out
    assert [line for line in expected if line not in shown] == []
    assert _snapshot(folder) == before and _copies(folder) == []

    def stop(*args):
        raise OSError("stopped before the first write")

    monkeypatch.setattr(_rollup_moves, "replace_bytes", stop)
    assert rollup.cmd_undo(folder, "tools", False) == 2
    shown = capsys.readouterr().out
    assert [line for line in expected if line not in shown] == []
    assert _snapshot(folder) == before


@pytest.mark.parametrize("form", FORMS)
def test_a_planted_edit_cannot_drop_text_without_a_copy(tmp_path, form, capsys):
    folder = _folder(tmp_path, form)
    _note(folder, "a.md", "Text nobody committed.\n")
    mine = (folder / "a.md").read_bytes()
    edit = {"before": _digest(b""), "after": _digest(mine), "spans": [[0, "", mine.decode()]]}
    _planted(folder, edits={"a.md": edit})

    assert rollup.cmd_undo(folder, "tools", False) == 0

    assert (folder / "a.md").read_bytes() == b""
    assert "rewrite: a.md" in capsys.readouterr().out
    assert _copies(folder) == [mine]


@pytest.mark.parametrize("form", FORMS)
def test_lines_undo_strips_from_an_edited_readme_are_kept_in_a_copy(tmp_path, form, capsys):
    folder = _folder(tmp_path, form)
    _note(folder, "tools/README.md", "A line I wrote.\n")
    mine = (folder / "tools" / "README.md").read_bytes()
    _planted(
        folder,
        edits={"tools/README.md": {"before": "0", "after": "1", "spans": []}},
        readmes=[{"path": "tools/README.md", "created": False, "added": ["A line I wrote."]}],
    )

    assert rollup.cmd_undo(folder, "tools", False) == 0

    assert b"A line I wrote." not in (folder / "tools" / "README.md").read_bytes()
    assert "rewrite: tools/README.md" in capsys.readouterr().out
    assert _copies(folder) == [mine]


@pytest.mark.parametrize("form", FORMS)
def test_quiet_hours_zero_takes_a_note_dated_just_ahead_of_the_clock(tmp_path, form):
    folder = _folder(tmp_path, form)
    note = _note(folder, "a.md")
    ahead = time.time() + 60
    os.utime(note, (ahead, ahead))

    assert rollup.cmd_sweep(folder, 1, 0, False) == 0

    assert (folder / "tools" / "a.md").is_file()
