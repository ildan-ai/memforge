"""Tests for memory-index-gen writing and checking generated index.md files."""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path

import pytest

from memforge import bundle_write as bw
from memforge.cli import index_gen
from tests._two_oh import make_pair


def _run(folder, mode, capsys):
    capsys.readouterr()
    rc = index_gen.process(folder, mode)
    out = capsys.readouterr()
    return rc, out.out, out.err


# The write lock file is created by any 2.0 write, so it is not content.
def _snapshot(folder):
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if os.path.isfile(p) and p.name != "write.lock"
    }


def _rename_alpha(folder):
    path = folder / "decision_a.md"
    text = path.read_bytes().decode("utf-8")
    path.write_bytes(text.replace("Alpha", "Alpha Two", 1).encode("utf-8"))


def test_write_on_a_fresh_2_0_folder_changes_no_index_file(tmp_path: Path, capsys):
    """Pins: write mode on an already current 2.0 folder rewrites no index.md file but still writes MEMORY.md."""
    pair = make_pair(tmp_path)
    two = pair.two
    before = _snapshot(two)
    rc, out, _ = _run(two, "write", capsys)
    assert rc == 0
    for rel in ("index.md", "topic/index.md"):
        assert (two / rel).read_bytes() == before[rel]
    assert os.path.isfile(two / "MEMORY.md")
    wrote = [line for line in out.splitlines() if line.startswith("WROTE")]
    assert any("MEMORY.md" in line and "(" in line for line in wrote)
    assert not any("index.md" in line for line in wrote)


def test_write_recreates_a_missing_index_and_check_reports_it_first(tmp_path: Path, capsys):
    """Pins: check reports missing index.md files and write recreates them byte-identical."""
    pair = make_pair(tmp_path)
    two = pair.two
    before = {rel: (two / rel).read_bytes() for rel in ("index.md", "topic/index.md")}
    os.unlink(two / "topic" / "index.md")
    os.unlink(two / "index.md")
    rc, out, _ = _run(two, "check", capsys)
    assert rc == 1
    assert "index.md missing" in out
    assert out.count("index.md missing") == 2
    rc, out, _ = _run(two, "write", capsys)
    assert rc == 0
    assert out.count("WROTE") >= 2
    for rel in ("index.md", "topic/index.md"):
        line = next(l for l in out.splitlines() if l.startswith("WROTE") and rel in l.replace("\\", "/"))
        assert "index.md" in line
        assert (two / rel).read_bytes() == before[rel]
    rc, out, _ = _run(two, "check", capsys)
    assert rc == 0
    assert "OK" in out


def test_check_reports_a_drifted_index_even_when_memory_md_is_current(tmp_path: Path, capsys):
    """Pins: a drifted index.md makes check fail even though MEMORY.md matches, with only index drift lines."""
    pair = make_pair(tmp_path)
    two = pair.two
    rc, out, _ = _run(two, "write", capsys)
    assert rc == 0
    rc, out, _ = _run(two, "check", capsys)
    assert rc == 0
    path = two / "topic" / "index.md"
    path.write_bytes(path.read_bytes() + b"extra\n")
    rc, out, _ = _run(two, "check", capsys)
    assert rc == 1
    assert "index.md differs" in out
    bad = [l for l in out.splitlines() if l.startswith("DRIFT ") and "index.md" not in l]
    assert bad == []


def test_write_follows_a_changed_memory_title(tmp_path: Path, capsys):
    """Pins: write mode rebuilds index.md from the current memory frontmatter titles."""
    pair = make_pair(tmp_path)
    two = pair.two
    path = two / "decision_a.md"
    text = path.read_bytes().decode("utf-8")
    path.write_bytes(text.replace("Alpha", "Alpha Renamed", 1).encode("utf-8"))
    rc, out, _ = _run(two, "write", capsys)
    assert rc == 0
    root = (two / "index.md").read_bytes().decode("utf-8")
    assert "[Alpha Renamed](decision_a.md)" in root
    assert "OK" in _run(two, "check", capsys)[1]


def test_root_frontmatter_is_preserved_with_crlf(tmp_path: Path, capsys):
    """Pins: a CRLF root index.md keeps its frontmatter block, extra keys and CRLF endings across write mode."""
    pair = make_pair(tmp_path)
    two = pair.two
    _rename_alpha(two)
    original = (two / "index.md").read_bytes()
    crlf = original.replace(b"\n", b"\r\n")
    head, sep, rest = crlf.partition(b"---\r\n")
    assert head == b"" and sep
    edited = sep + b'x-custom: "kept"\r\n' + rest
    (two / "index.md").write_bytes(edited)
    rc, _, _ = _run(two, "write", capsys)
    assert rc == 0
    data = (two / "index.md").read_bytes()
    assert data.startswith(b"---\r\n")
    assert b'x-custom: "kept"\r\n' in data
    assert b"okf_version" in data
    end = data.find(b"---\r\n", len(b"---\r\n"))
    block = data[: end + len(b"---\r\n")]
    assert b"\n" not in block.replace(b"\r\n", b"")
    assert b"[Alpha Two](decision_a.md)" in data


def test_stale_index_of_a_folder_without_memories_is_removed(tmp_path: Path, capsys):
    """Pins: an index.md of a folder with no memories is reported stale and removed by write mode."""
    pair = make_pair(tmp_path)
    two = pair.two
    os.unlink(two / "topic" / "README.md")
    os.unlink(two / "topic" / "inner_h.md")
    rc, out, _ = _run(two, "check", capsys)
    assert rc == 1
    assert "topic/index.md" in out.replace("\\", "/")
    assert "(index.md stale)" in out
    rc, out, _ = _run(two, "write", capsys)
    assert rc == 0
    assert any(l.startswith("REMOVED") and "index.md" in l for l in out.splitlines())
    assert not os.path.exists(two / "topic" / "index.md")
    root = (two / "index.md").read_bytes().decode("utf-8")
    assert "topic/" not in root
    assert os.path.isfile(two / "index.md")


def test_ceiling_labelled_and_archived_memories_are_not_listed(tmp_path: Path, capsys):
    """Pins: restricted, access-labelled and archived memories never appear in a written index.md."""
    pair = make_pair(tmp_path)
    two = pair.two
    _rename_alpha(two)
    rc, _, _ = _run(two, "write", capsys)
    assert rc == 0
    root = (two / "index.md").read_bytes().decode("utf-8")
    assert "Alpha Two" in root
    assert "Delta" not in root
    assert "Epsilon" not in root
    assert "Zeta" not in root
    assert list((two / ".archive").rglob("index.md")) == []


def test_write_holds_the_folder_lock(tmp_path: Path, capsys, monkeypatch):
    """Pins: the 2.0 write holds the folder write lock while writing index.md files and releases it after."""
    pair = make_pair(tmp_path)
    two = pair.two
    key = os.path.normcase(os.path.realpath(str(two)))
    seen: list[bool] = []
    original = index_gen._write_okf_indexes

    def wrapper(folder, texts):
        seen.append(key in getattr(bw._HELD, "roots", set()))
        return original(folder, texts)

    monkeypatch.setattr(index_gen, "_write_okf_indexes", wrapper)
    rc, _, _ = _run(two, "write", capsys)
    assert rc == 0
    assert seen == [True]
    assert key not in getattr(bw._HELD, "roots", set())


def test_1x_folder_gets_no_index_file_and_prints_the_same(tmp_path: Path, capsys):
    """Pins: a 1.x folder gets no index.md, one WROTE line, and MEMORY.md equals the print output."""
    pair = make_pair(tmp_path)
    one = pair.one
    rc, out, _ = _run(one, "write", capsys)
    assert rc == 0
    assert list(one.rglob("index.md")) == []
    assert len([l for l in out.splitlines() if l.startswith("WROTE")]) == 1
    capsys.readouterr()
    rc = index_gen.process(one, "print")
    assert rc == 0
    printed = capsys.readouterr().out
    assert (one / "MEMORY.md").read_bytes().decode("utf-8").replace("\r\n", "\n") == printed.replace("\r\n", "\n")
    rc, _, _ = _run(one, "check", capsys)
    assert rc == 0


def test_malformed_root_frontmatter_fails_closed_and_writes_nothing(tmp_path: Path, capsys):
    """Pins: an unparseable root index.md frontmatter fails the write and changes nothing at all."""
    pair = make_pair(tmp_path)
    two = pair.two
    (two / "index.md").write_bytes(b"---\n- a\n- b\n---\n# x\n")
    memory = two / "MEMORY.md"
    if os.path.exists(memory):
        os.unlink(memory)
    before = _snapshot(two)
    rc, _, err = _run(two, "write", capsys)
    assert rc == 1
    assert "index.md" in err
    assert _snapshot(two) == before
    assert not os.path.exists(memory)
    rc, _, _ = _run(two, "check", capsys)
    assert rc == 1


def test_symlinked_index_is_refused_and_the_target_is_left_alone(tmp_path: Path, capsys):
    """Pins: a symlinked index.md is refused, its target is untouched and it is not removed as stale."""
    pair = make_pair(tmp_path)
    two = pair.two
    outside = tmp_path / "outside.md"
    outside.write_bytes(b"keep\n")
    os.unlink(two / "topic" / "index.md")
    try:
        os.symlink(outside, two / "topic" / "index.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need a privilege here")
    rc, _, err = _run(two, "write", capsys)
    assert rc == 1
    assert outside.read_bytes() == b"keep\n"
    assert err != ""
    assert os.path.islink(two / "topic" / "index.md")


def test_audit_add_defaults_is_still_refused_on_a_2_0_folder(tmp_path: Path, capsys):
    """Pins: audit --add-defaults still refuses a 2.0 folder with a clear message and changes nothing."""
    from memforge.cli.audit import audit_target

    pair = make_pair(tmp_path)
    two = pair.two
    before = _snapshot(two)
    capsys.readouterr()
    with contextlib.redirect_stdout(io.StringIO()):
        audit_target(two, stale_days=9999, fix=False, add_defaults=True, json_out=False)
    err = capsys.readouterr().err
    assert "--add-defaults" in err
    assert "2.0" in err
    assert _snapshot(two) == before


def test_broken_config_prints_no_extra_warning_in_write_mode(tmp_path: Path, capsys):
    """Pins: write mode on a 1.x folder with a broken config adds exactly one warning over print mode, as before 2.0 index emission."""
    folder = tmp_path / "broken"
    (folder / ".memforge").mkdir(parents=True)
    (folder / ".memforge" / "config.yaml").write_bytes(b'spec_version: "bad"\n')
    (folder / "a.md").write_bytes(
        b"---\nname: A\ndescription: d\ntype: reference\ntier: index\n---\nx\n"
    )
    rc, _, printed_err = _run(folder, "print", capsys)
    assert rc == 0
    rc, out, written_err = _run(folder, "write", capsys)
    assert rc == 0
    assert "WROTE" in out
    assert "reading" in printed_err
    # Write mode probes the folder format once more than print mode; the 2.0 emission adds none.
    assert written_err.count("reading") == printed_err.count("reading") + 1


def test_format_is_probed_once_per_run(tmp_path: Path, capsys, monkeypatch):
    """Pins: process decides 2.0 once, so a folder cannot be 1.x for the lock decision and 2.0 for the write."""
    two = make_pair(tmp_path).two
    calls: list[str] = []
    original = index_gen._is_2_0_quiet

    def counting(folder):
        calls.append(str(folder))
        return original(folder)

    monkeypatch.setattr(index_gen, "_is_2_0_quiet", counting)
    rc, out, _ = _run(two, "write", capsys)
    assert rc == 0
    assert "WROTE" in out
    assert len(calls) == 1


def test_unlink_inside_refuses_a_folder_that_is_a_symlink(tmp_path: Path):
    """Pins: removing an index.md never follows a symlinked folder on the way, and leaves the file it points at."""
    root = tmp_path / "store"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    victim = outside / "index.md"
    victim.write_bytes(b"keep\n")
    try:
        os.symlink(outside, root / "linked", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need a privilege here")
    if not (os.unlink in os.supports_dir_fd and os.open in os.supports_dir_fd):
        pytest.skip("the folder-relative unlink needs dir_fd")
    with pytest.raises(OSError):
        index_gen._unlink_inside(root, root / "linked" / "index.md")
    assert victim.read_bytes() == b"keep\n"


def test_unlink_inside_checks_containment_without_dir_fd(tmp_path: Path, monkeypatch):
    """Pins: where dir_fd is unavailable, removing an index.md still refuses a symlinked folder on the way."""
    root = tmp_path / "store"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    victim = outside / "index.md"
    victim.write_bytes(b"keep\n")
    try:
        os.symlink(outside, root / "linked", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need a privilege here")
    monkeypatch.setattr(os, "supports_dir_fd", set())
    with pytest.raises(OSError):
        index_gen._unlink_inside(root, root / "linked" / "index.md")
    assert victim.read_bytes() == b"keep\n"
