"""Public export and memory dlp scan find detect-secrets in the scripts
folder of the Python environment memforge runs from, even when PATH does
not name it; the guards stay."""

from __future__ import annotations

import os
import shutil
import sys
import sysconfig
from pathlib import Path

import pytest

from memforge._programs import find_program
from memforge.cli.export import main
from memforge.export import ExportError, export_okf
from memforge.cli import dlp_scan

from tests.export_support import mem, build_store
from tests.label_audit_support import commit, init_repo


REAL = find_program("detect-secrets")

pytestmark = [
    pytest.mark.skipif(os.name == "nt", reason="stand-in is a POSIX shell script"),
    pytest.mark.skipif(REAL is None, reason="detect-secrets is not installed"),
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _scripts(monkeypatch, folder):
    """Point sysconfig.get_path("scripts") at folder; delegate other names."""
    original = sysconfig.get_path

    def get_path(name, *args, **kwargs):
        if name == "scripts":
            return str(folder)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(sysconfig, "get_path", get_path)


def _path_only(monkeypatch, tmp_path, *dirs):
    """Set PATH to the given folders alone, or to a fresh empty folder."""
    if dirs:
        monkeypatch.setenv("PATH", os.pathsep.join(str(d) for d in dirs))
    else:
        empty = tmp_path / "emptybin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))


def _wrapper(folder):
    """Write an executable detect-secrets stand-in that runs the real one."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "detect-secrets"
    path.write_text(f'#!/bin/sh\nexec "{REAL}" "$@"\n', encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _git_folder(tmp_path):
    """A folder holding only a git stand-in, for a PATH that must still let
    the export read the history of a real repository."""
    folder = tmp_path / "gitbin"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "git"
    path.write_text(f'#!/bin/sh\nexec "{shutil.which("git")}" "$@"\n', encoding="utf-8")
    os.chmod(path, 0o755)
    return folder


def _store(tmp_path):
    """A store with one clean public memory."""
    return build_store(
        tmp_path / "store", {"clean.md": mem("mem-2026-01-01-clean-note", "clean")},
        two_oh=False,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_public_export_finds_detect_secrets_in_the_environment_scripts_folder(
    tmp_path, monkeypatch
):
    """export_okf finds detect-secrets in the environment scripts folder alone."""
    store = _store(tmp_path)
    _wrapper(tmp_path / "envbin")
    _scripts(monkeypatch, tmp_path / "envbin")
    _path_only(monkeypatch, tmp_path)
    out = tmp_path / "out"

    result = export_okf(store, out)

    assert result.included == 1


def test_cli_public_export_succeeds_from_the_scripts_folder(
    tmp_path, monkeypatch, capsys
):
    """The export CLI succeeds when only the scripts folder holds the program."""
    store = _store(tmp_path)
    _wrapper(tmp_path / "envbin")
    _scripts(monkeypatch, tmp_path / "envbin")
    _path_only(monkeypatch, tmp_path)
    out = tmp_path / "out"

    ret = main(["--okf", "--to", str(out), "--path", str(store)])

    assert ret == 0
    captured = capsys.readouterr()
    assert "exported 1 of 1 memories" in captured.out


def test_the_scripts_folder_program_wins_over_a_failing_one_on_path(
    tmp_path, monkeypatch
):
    """A working scripts-folder program beats a failing one earlier on PATH."""
    store = _store(tmp_path)
    _wrapper(tmp_path / "envbin")
    _scripts(monkeypatch, tmp_path / "envbin")
    pathbin = tmp_path / "pathbin"
    pathbin.mkdir()
    failing = pathbin / "detect-secrets"
    failing.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    os.chmod(failing, 0o755)
    _path_only(monkeypatch, tmp_path, pathbin)
    out = tmp_path / "out"

    result = export_okf(store, out)

    assert result.included == 1


def test_path_is_used_when_the_scripts_folder_holds_none(tmp_path, monkeypatch):
    """Without a scripts-folder program, the lookup still falls back to PATH."""
    store = _store(tmp_path)
    (tmp_path / "envbin").mkdir()
    _scripts(monkeypatch, tmp_path / "envbin")
    _wrapper(tmp_path / "pathbin")
    _path_only(monkeypatch, tmp_path, tmp_path / "pathbin")
    out = tmp_path / "out"

    result = export_okf(store, out)

    assert result.included == 1


def test_a_program_in_the_scripts_folder_inside_the_store_is_refused(
    tmp_path, monkeypatch
):
    """A scripts-folder program inside the memory folder is refused."""
    store = _store(tmp_path)
    _wrapper(store / "bin")
    _scripts(monkeypatch, store / "bin")
    _path_only(monkeypatch, tmp_path)
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_refused"
    assert not os.path.lexists(out)


def test_a_scripts_program_that_links_into_the_store_is_refused(
    tmp_path, monkeypatch
):
    """A scripts-folder program linking into the memory folder is refused."""
    store = _store(tmp_path)
    _wrapper(store / "real")
    envbin = tmp_path / "envbin"
    envbin.mkdir()
    try:
        (envbin / "detect-secrets").symlink_to(store / "real" / "detect-secrets")
    except OSError:
        pytest.skip("symlinks are not available here")
    _scripts(monkeypatch, envbin)
    _path_only(monkeypatch, tmp_path)
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_refused"


def test_a_relative_scripts_folder_is_ignored(tmp_path, monkeypatch):
    """A relative scripts folder is ignored, so the export refuses."""
    monkeypatch.chdir(tmp_path)
    store = _store(tmp_path)
    _wrapper(tmp_path / "relenv")
    _scripts(monkeypatch, "relenv")
    _path_only(monkeypatch, tmp_path)
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_unavailable"


def test_a_relative_path_entry_is_still_ignored(tmp_path, monkeypatch):
    """A relative PATH entry is still ignored by the environment lookup."""
    monkeypatch.chdir(tmp_path)
    store = _store(tmp_path)
    _wrapper(tmp_path / "relbin")
    empty_scripts = tmp_path / "envbin"
    empty_scripts.mkdir()
    _scripts(monkeypatch, empty_scripts)
    _path_only(monkeypatch, tmp_path, "relbin")
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_unavailable"


def test_the_scripts_folder_not_holding_the_program_still_refuses_without_it(
    tmp_path, monkeypatch
):
    """With neither folder holding the program, the export refuses."""
    store = _store(tmp_path)
    empty_scripts = tmp_path / "envbin"
    empty_scripts.mkdir()
    _scripts(monkeypatch, empty_scripts)
    _path_only(monkeypatch, tmp_path)
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_unavailable"


def test_memory_dlp_scan_finds_the_program_in_the_scripts_folder(
    tmp_path, monkeypatch
):
    """The memory dlp scan resolves the program from the scripts folder."""
    store = _store(tmp_path)
    _wrapper(tmp_path / "envbin")
    _scripts(monkeypatch, tmp_path / "envbin")
    _path_only(monkeypatch, tmp_path)

    found = dlp_scan._detect_secrets_program(store)

    assert os.path.realpath(found) == os.path.realpath(
        str(tmp_path / "envbin" / "detect-secrets")
    )


def test_memory_dlp_scan_refuses_the_scripts_program_inside_the_store(
    tmp_path, monkeypatch
):
    """The memory dlp scan refuses a scripts program inside the store."""
    store = _store(tmp_path)
    _wrapper(store / "bin")
    _scripts(monkeypatch, store / "bin")
    _path_only(monkeypatch, tmp_path)

    with pytest.raises(dlp_scan.ProgramInFolder):
        dlp_scan._detect_secrets_program(store)


def _repo_with_store(tmp_path):
    """A real git repository with one commit whose memory folder is a subfolder.

    Export reads the store's history before it scans, and refuses a repository
    whose history cannot be read, so an empty .git folder would stop it there."""
    repo = init_repo(tmp_path / "repo")
    store = build_store(repo / "mem", {"clean.md": mem("mem-2026-01-01-clean-note", "clean")}, two_oh=False)
    commit(repo, "store")
    return repo, store


def test_a_scanner_in_a_virtual_environment_inside_the_repository_is_refused(
    tmp_path, monkeypatch
):
    """detect-secrets in the scripts folder of an environment inside the
    repository holding the store is refused, exemption or not."""
    repo, store = _repo_with_store(tmp_path)
    _wrapper(repo / ".venv" / "bin")
    _scripts(monkeypatch, repo / ".venv" / "bin")
    monkeypatch.setattr(sys, "prefix", str(repo / ".venv"))
    _path_only(monkeypatch, tmp_path)
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_refused"
    assert not os.path.lexists(out)


def test_the_same_scanner_in_an_environment_outside_the_repository_is_found(
    tmp_path, monkeypatch
):
    """The same scripts-folder scanner in an environment outside the
    repository is found and the export succeeds."""
    repo, store = _repo_with_store(tmp_path)
    _wrapper(tmp_path / "envbin")
    _scripts(monkeypatch, tmp_path / "envbin")
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    _path_only(monkeypatch, tmp_path, _git_folder(tmp_path))
    out = tmp_path / "out"

    result = export_okf(store, out)

    assert result.included == 1


def test_other_programs_keep_the_environment_exemption_inside_the_repository(
    tmp_path, monkeypatch
):
    """A program that is not detect-secrets may still sit in the scripts
    folder of an environment inside the repository holding the store."""
    from memforge._programs import find_program_outside

    repo, store = _repo_with_store(tmp_path)
    tool = repo / ".venv" / "bin" / "tool"
    tool.parent.mkdir(parents=True, exist_ok=True)
    tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setattr(sys, "prefix", str(repo / ".venv"))
    _path_only(monkeypatch, tmp_path, repo / ".venv" / "bin")

    assert os.path.realpath(find_program_outside("tool", store)) == os.path.realpath(
        str(repo / ".venv" / "bin" / "tool")
    )


def test_a_symlink_named_detect_secrets_inside_the_store_is_refused(
    tmp_path, monkeypatch
):
    """A symlink named detect-secrets placed inside the memory folder is
    refused even though it points at the real scanner."""
    store = _store(tmp_path)
    tools = store / "tools"
    tools.mkdir()
    try:
        (tools / "detect-secrets").symlink_to(REAL)
    except OSError:
        pytest.skip("symlinks are not available here")
    _scripts(monkeypatch, tmp_path / "envbin")
    _path_only(monkeypatch, tmp_path, tools)
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_refused"
    assert not os.path.lexists(out)


def test_a_detect_secrets_reached_through_a_linked_folder_into_the_store_is_refused(
    tmp_path, monkeypatch
):
    """A folder symlinked onto a memory subfolder does not hide the program's
    location: the literal path passes through the link, so it is refused."""
    store = _store(tmp_path)
    inside = store / "tools"
    inside.mkdir()
    try:
        (inside / "detect-secrets").symlink_to(REAL)
    except OSError:
        pytest.skip("symlinks are not available here")
    link = tmp_path / "link"
    try:
        link.symlink_to(inside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    _scripts(monkeypatch, tmp_path / "envbin")
    _path_only(monkeypatch, tmp_path, link)
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_refused"
    assert not os.path.lexists(out)


def test_a_symlink_outside_the_store_to_the_real_scanner_is_still_found(
    tmp_path, monkeypatch
):
    """A symlink named detect-secrets outside the memory folder points at the
    real scanner and the export succeeds."""
    tools = tmp_path / "tools"
    tools.mkdir()
    try:
        (tools / "detect-secrets").symlink_to(REAL)
    except OSError:
        pytest.skip("symlinks are not available here")
    store = _store(tmp_path)
    _scripts(monkeypatch, tmp_path / "envbin")
    _path_only(monkeypatch, tmp_path, tools)
    out = tmp_path / "out"

    result = export_okf(store, out)

    assert result.included == 1


def test_a_linked_folder_inside_the_store_that_points_outside_is_refused(tmp_path, monkeypatch):
    """A folder link inside the memory folder that points at an outside folder
    holding a scanner is still a location inside the store: the literal path
    passes through the store, so it is refused."""
    store = _store(tmp_path)
    outside = tmp_path / "outside-tools"
    _wrapper(outside)
    link = store / "tools-link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    _scripts(monkeypatch, tmp_path / "envbin")
    _path_only(monkeypatch, tmp_path, link)
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_refused"
    assert not os.path.lexists(out)