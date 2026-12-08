"""Tests for memforge.cli.okf_project on 2.0 folders (and one 1.x folder)."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from memforge.cli import okf_project
from memforge.frontmatter import parse
from tests._two_oh import _build_2_0, make_invalid_config, make_mixed, make_pair


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _snapshot(folder: Path) -> dict[str, bytes]:
    """Every file under ``folder`` as ``rel path -> bytes``.

    ``.memforge`` holds the write lock the tool itself creates, so it is not
    part of what a run may or may not change.
    """
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        if p.is_file() and ".memforge" not in p.relative_to(folder).parts
    }


def _drift(folder: Path, rel: str) -> None:
    """Replace the ``status: stable`` line of ``rel`` with ``deprecated``."""
    path = folder / rel
    data = path.read_bytes()
    assert data.count(b"\nstatus: stable\n") == 1, f"{rel} has no stable line"
    path.write_bytes(data.replace(b"\nstatus: stable\n", b"\nstatus: deprecated\n"))


def _read(folder: Path, name: str) -> dict:
    return parse((folder / name).read_text(encoding="utf-8"))[0]


def _git(folder: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(folder),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
    )


# ---------------------------------------------------------------------------
# Canonical folder and drift repair
# ---------------------------------------------------------------------------


def test_canonical_folder_is_a_noop(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    before = _snapshot(pair.two)

    assert okf_project.main([str(pair.two)]) == 0
    out = capsys.readouterr().out

    assert _snapshot(pair.two) == before
    assert "okf-project: 0 rewritten, 7 already canonical, 0 refused" in out


def test_drift_is_repaired(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    intact = (pair.two / "detail_c.md").read_bytes()
    before = _snapshot(pair.two)
    _drift(pair.two, "detail_c.md")

    assert okf_project.main([str(pair.two)]) == 0
    out = capsys.readouterr().out

    assert "projected detail_c.md" in out
    assert "1 rewritten" in out
    assert (pair.two / "detail_c.md").read_bytes() == intact
    after = _snapshot(pair.two)
    assert {k: v for k, v in after.items() if k != "detail_c.md"} == {
        k: v for k, v in before.items() if k != "detail_c.md"
    }

    assert okf_project.main([str(pair.two)]) == 0
    assert "0 rewritten" in capsys.readouterr().out


def test_one_x_folder_is_untouched(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    before = _snapshot(pair.one)

    assert okf_project.main([str(pair.one)]) == 0
    out = capsys.readouterr().out

    assert _snapshot(pair.one) == before
    assert "1.x folder" in out
    assert "nothing was changed" in out
    assert not (pair.one / ".memforge").exists()


# ---------------------------------------------------------------------------
# Named files and subfolders
# ---------------------------------------------------------------------------


def test_named_file_only(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    canonical_c = (pair.two / "detail_c.md").read_bytes()
    _drift(pair.two, "detail_c.md")
    _drift(pair.two, "restricted_d.md")

    assert okf_project.main([str(pair.two / "detail_c.md")]) == 0
    out = capsys.readouterr().out

    assert (pair.two / "detail_c.md").read_bytes() == canonical_c
    assert b"status: deprecated" in (pair.two / "restricted_d.md").read_bytes()
    assert "1 rewritten" in out


def test_subfolder_path_projects_only_that_folder(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    canonical_h = (pair.two / "topic" / "inner_h.md").read_bytes()
    _drift(pair.two, "topic/inner_h.md")
    _drift(pair.two, "detail_c.md")

    assert okf_project.main([str(pair.two / "topic")]) == 0
    capsys.readouterr()

    assert (pair.two / "topic" / "inner_h.md").read_bytes() == canonical_h
    assert b"status: deprecated" in (pair.two / "detail_c.md").read_bytes()


# ---------------------------------------------------------------------------
# Mixed form and generated or archived files
# ---------------------------------------------------------------------------


def test_mixed_form_file_is_canonicalized(tmp_path: Path, capsys):
    folder = make_mixed(tmp_path)
    before = _read(folder, "detail_c.md").get("x-memforge-updated")

    assert okf_project.main([str(folder)]) == 0
    out = capsys.readouterr().out

    fm = _read(folder, "detail_c.md")
    assert "x-memforge-name" in fm
    assert "name" not in fm
    assert "1 rewritten" in out
    if before is not None:
        assert fm["x-memforge-updated"] == before
    else:
        assert "x-memforge-updated" not in fm


def test_generated_and_archive_files_are_never_written(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    hand_edit = b"\nhand edit\n"
    index = pair.two / "index.md"
    index.write_bytes(index.read_bytes() + hand_edit)
    (pair.two / "log.md").write_bytes(b"generated log\n")
    (pair.two / "LOG.MD").write_bytes(b"generated log upper\n")
    (pair.two / "topic" / "Index.md").write_bytes(b"generated index\n")
    old_f = pair.two / ".archive" / "old_f.md"
    old_f.write_bytes(old_f.read_bytes() + hand_edit)
    archive_dir = pair.two / "archive"
    archive_dir.mkdir()
    canonical_c = (pair.two / "detail_c.md").read_bytes()
    _drift(pair.two, "detail_c.md")
    legacy = archive_dir / "legacy_g.md"
    legacy.write_bytes((pair.two / "detail_c.md").read_bytes())
    frozen = _snapshot(pair.two)

    assert okf_project.main([str(pair.two)]) == 0
    out = capsys.readouterr().out

    fm = _read(pair.two, "detail_c.md")
    assert fm["status"] == "stable"
    assert "1 rewritten" in out
    assert _snapshot(pair.two) == {**frozen, "detail_c.md": canonical_c}

    assert okf_project.main([str(pair.two / ".archive" / "old_f.md"), str(pair.two / "index.md")]) == 0
    out = capsys.readouterr().out
    assert _snapshot(pair.two) == {**frozen, "detail_c.md": canonical_c}
    assert "0 rewritten" in out


# ---------------------------------------------------------------------------
# The commit as the last known good state
# ---------------------------------------------------------------------------


def test_dropped_prefixed_key_is_restored_from_the_commit(tmp_path: Path, capsys):
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    pair = make_pair(tmp_path)
    _git(pair.two, "init", "-q")
    _git(pair.two, "add", "-A")
    _git(pair.two, "commit", "-q", "-m", "seed")

    data = (pair.two / "decision_a.md").read_bytes()
    assert data.count(b"x-memforge-pinned: true\n") == 1
    (pair.two / "decision_a.md").write_bytes(
        data.replace(b"x-memforge-pinned: true\n", b"")
    )

    assert okf_project.main([str(pair.two / "decision_a.md")]) == 0
    capsys.readouterr()

    fm = _read(pair.two, "decision_a.md")
    assert fm["x-memforge-pinned"] is True
    assert "x-memforge-updated" not in fm


def test_rename_against_the_commit_is_refused(tmp_path: Path, capsys):
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    pair = make_pair(tmp_path)
    _git(pair.two, "init", "-q")
    _git(pair.two, "add", "-A")
    _git(pair.two, "commit", "-q", "-m", "seed")

    path = pair.two / "detail_c.md"
    data = path.read_bytes()
    lines = data.split(b"\n")
    name_lines = [i for i, line in enumerate(lines) if line.startswith(b"x-memforge-name:")]
    assert len(name_lines) == 1
    lines[name_lines[0]] = b'x-memforge-name: Newname'
    edited = b"\n".join(lines)
    assert edited.count(b"\nstatus: stable\n") == 1
    path.write_bytes(edited.replace(b"\nstatus: stable\n", b"\nstatus: deprecated\n"))

    assert okf_project.main([str(path)]) == 1
    err = capsys.readouterr().err

    assert "new uid" in err
    assert path.read_bytes() == edited.replace(
        b"\nstatus: stable\n", b"\nstatus: deprecated\n"
    )


# ---------------------------------------------------------------------------
# Group projection
# ---------------------------------------------------------------------------


def _member(uid: str, name: str, body: str) -> tuple[dict, str]:
    return (
        {
            "name": name,
            "uid": uid,
            "description": name + " claim.",
            "type": "feedback",
            "tier": "index",
            "status": "active",
            "decision_topic": "the-topic",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
            "sensitivity": "internal",
        },
        body,
    )


def test_group_projection_is_repaired_for_unnamed_members(tmp_path: Path, capsys):
    folder = tmp_path / "two"
    _build_2_0(
        folder,
        {
            "feedback_a.md": _member("mem-a", "Alpha", "Use alpha.\n"),
            "feedback_b.md": _member("mem-b", "Beta", "Use beta.\n"),
        },
    )

    assert okf_project.main([str(folder / "feedback_a.md")]) == 0
    out = capsys.readouterr().out

    for name in ("feedback_a.md", "feedback_b.md"):
        assert _read(folder, name)["status"] == "draft"
    assert "2 rewritten" in out


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_access_label_conflict_is_refused_and_others_still_written(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    data = (pair.two / "access_e.md").read_bytes()
    assert data.count(b"\naccess: team-x\n") == 1
    (pair.two / "access_e.md").write_bytes(
        data.replace(b"\naccess: team-x\n", b"\naccess: team-y\n")
    )
    canonical_c = (pair.two / "detail_c.md").read_bytes()
    _drift(pair.two, "detail_c.md")
    frozen = (pair.two / "access_e.md").read_bytes()

    assert okf_project.main([str(pair.two)]) == 1
    err = capsys.readouterr().err

    assert "refused access_e.md" in err
    assert (pair.two / "access_e.md").read_bytes() == frozen
    assert (pair.two / "detail_c.md").read_bytes() == canonical_c


def test_broken_config_stops_before_any_write(tmp_path: Path, capsys):
    broken = make_invalid_config(tmp_path)
    pair = make_pair(tmp_path)
    _drift(pair.two, "detail_c.md")
    frozen = (pair.two / "detail_c.md").read_bytes()

    assert okf_project.main([str(pair.two), str(broken)]) == 2
    err = capsys.readouterr().err

    assert "nothing changed" in err
    assert (pair.two / "detail_c.md").read_bytes() == frozen


def test_missing_path_is_an_error(tmp_path: Path, capsys):
    assert okf_project.main([str(tmp_path / "absent")]) == 2
    assert "does not exist" in capsys.readouterr().err


def test_symlinked_memory_is_refused(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    try:
        os.symlink("detail_c.md", pair.two / "link_h.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    intact = (pair.two / "detail_c.md").read_bytes()

    assert okf_project.main([str(pair.two / "link_h.md")]) == 1
    capsys.readouterr()

    assert (pair.two / "detail_c.md").read_bytes() == intact
    assert os.path.islink(pair.two / "link_h.md")


def test_stale_after_without_offset_is_refused(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    path = pair.two / "detail_c.md"
    data = path.read_bytes()
    head, sep, rest = data.partition(b"\n---\n")
    assert sep, "no closing fence"
    path.write_bytes(head + b'\nstale_after: "2026-01-01T10:00:00"\n' + sep + rest)
    frozen = path.read_bytes()

    assert okf_project.main([str(path)]) == 1
    err = capsys.readouterr().err

    assert "refused detail_c.md" in err
    assert path.read_bytes() == frozen


# ---------------------------------------------------------------------------
# The write lock and the default folders
# ---------------------------------------------------------------------------


def test_write_lock_is_held_for_the_whole_run(tmp_path: Path, monkeypatch, capsys):
    pair = make_pair(tmp_path)
    real_holding = okf_project.holding
    real_write = okf_project.write_text_inside
    roots: list[Path] = []
    flag = {"inside": False}
    writes: list[Path] = []

    @contextlib.contextmanager
    def spy_holding(root):
        roots.append(Path(root))
        flag["inside"] = True
        with real_holding(root):
            yield
        flag["inside"] = False

    def spy_write(root, path, text):
        assert flag["inside"], "write happened outside the held lock"
        writes.append(Path(path))
        return real_write(root, path, text)

    monkeypatch.setattr(okf_project, "holding", spy_holding)
    monkeypatch.setattr(okf_project, "write_text_inside", spy_write)
    _drift(pair.two, "detail_c.md")

    assert okf_project.main([str(pair.two)]) == 0
    capsys.readouterr()

    assert [os.fspath(r) for r in roots] == [os.fspath(pair.two)]
    assert len(writes) >= 1


def test_no_argument_uses_the_default_folders(tmp_path: Path, monkeypatch, capsys):
    pair = make_pair(tmp_path)
    monkeypatch.setattr(
        okf_project,
        "default_memory_paths",
        lambda: [pair.one, pair.two, tmp_path / "absent"],
    )
    intact = (pair.two / "detail_c.md").read_bytes()
    _drift(pair.two, "detail_c.md")
    before_one = _snapshot(pair.one)

    assert okf_project.main([]) == 0
    out = capsys.readouterr().out

    assert (pair.two / "detail_c.md").read_bytes() == intact
    assert _snapshot(pair.one) == before_one
    assert "1.x folder" in out


# ---------------------------------------------------------------------------
# Byte level drift
# ---------------------------------------------------------------------------


def test_crlf_drifted_file_is_repaired(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    data = (pair.two / "detail_c.md").read_bytes()
    assert data.count(b"\nstatus: stable\n") == 1
    drifted = data.replace(b"\nstatus: stable\n", b"\nstatus: deprecated\n")
    (pair.two / "detail_c.md").write_bytes(drifted.replace(b"\n", b"\r\n"))

    assert okf_project.main([str(pair.two)]) == 0
    capsys.readouterr()

    fm = _read(pair.two, "detail_c.md")
    assert fm["status"] == "stable"


# ---------------------------------------------------------------------------
# Malformed front matter
# ---------------------------------------------------------------------------


def test_duplicate_front_matter_key_is_refused(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    path = pair.two / "detail_c.md"
    data = path.read_bytes()
    assert data.count(b"\nstatus: stable\n") == 1
    broken = data.replace(
        b"\nstatus: stable\n", b"\nstatus: stable\nstatus: deprecated\n"
    )
    path.write_bytes(broken)

    assert okf_project.main([str(path)]) == 1
    err = capsys.readouterr().err

    assert "refused detail_c.md" in err
    assert "duplicate" in err
    assert path.read_bytes() == broken


def test_unparseable_front_matter_is_refused(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    path = pair.two / "detail_c.md"
    data = path.read_bytes()
    assert data.count(b"\nstatus: stable\n") == 1
    broken = data.replace(b"\nstatus: stable\n", b"\nstatus: [unclosed\n")
    path.write_bytes(broken)

    assert okf_project.main([str(path)]) == 1
    err = capsys.readouterr().err

    assert "refused detail_c.md" in err
    assert "front matter is not valid" in err
    assert path.read_bytes() == broken


def test_named_file_without_front_matter_is_reported_as_skipped(tmp_path: Path, capsys):
    pair = make_pair(tmp_path)
    path = pair.two / "notes_n.md"
    path.write_bytes(b"just notes\n")

    assert okf_project.main([str(path)]) == 0
    out = capsys.readouterr().out

    assert "1 skipped (no front matter)" in out
    assert "0 rewritten" in out
    assert path.read_bytes() == b"just notes\n"


# ---------------------------------------------------------------------------
# Failure before the first write
# ---------------------------------------------------------------------------


def test_group_failure_before_any_write_changes_nothing(tmp_path, monkeypatch, capsys):
    pair = make_pair(tmp_path)
    _drift(pair.two, "detail_c.md")
    before = _snapshot(pair.two)

    def boom(*args, **kwargs):
        raise ValueError("simulated group failure")

    monkeypatch.setattr(okf_project, "recompute_group", boom)

    assert okf_project.main([str(pair.two)]) == 2
    err = capsys.readouterr().err

    assert "simulated group failure" in err
    assert "nothing changed" in err
    assert _snapshot(pair.two) == before


# ---------------------------------------------------------------------------
# A save made while the tool runs
# ---------------------------------------------------------------------------


def test_a_save_made_while_the_tool_runs_is_not_overwritten(tmp_path, monkeypatch, capsys):
    pair = make_pair(tmp_path)
    _drift(pair.two, "detail_c.md")
    target = pair.two / "detail_c.md"
    real = okf_project.recompute_group
    edited = target.read_bytes() + b"saved by an editor\n"

    def racing(*args, **kwargs):
        writes = real(*args, **kwargs)
        target.write_bytes(edited)
        return writes

    monkeypatch.setattr(okf_project, "recompute_group", racing)

    assert okf_project.main([str(target)]) == 1
    err = capsys.readouterr().err

    assert "changed while okf-project ran" in err
    assert target.read_bytes() == edited