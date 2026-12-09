"""The deep layer must scan a folder whose path has two spellings.

detect-secrets slices realpath(file) by len(getcwd() + separator). On Windows
a folder reached through its 8.3 short name keeps that spelling as the working
directory while realpath expands it, so every file looks outside the working
directory and the scan reports nothing with exit 0. The scan therefore runs in
the folder's real path.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from memforge._programs import find_program
from memforge.cli import dlp_scan
from memforge.cli.dlp_scan import (_detect_secrets_in, _detect_secrets_on_staged,
                                   run_detect_secrets)

AWS_KEY = "aws_access_key_id = " + "AKIA" + "QA7E2ETESTKEY" + "Z4XW" + "\n"

needs_deep = pytest.mark.skipif(find_program("detect-secrets") is None,
                                reason="detect-secrets is not installed")


def _fake_detect_secrets(calls: list[str]):
    """Stand-in for subprocess.run that reports a finding only when realpath of
    the file lies under the working directory it was given, the way
    detect-secrets decides what to scan."""
    def run(argv, cwd=None, **_kwargs):
        calls.append(str(cwd))
        names = argv[argv.index("--") + 1:]
        results = {}
        prefix = str(cwd) + os.sep
        for name in names:
            if os.path.realpath(os.path.join(str(cwd), name)).startswith(prefix):
                results[name] = [{"type": "Stub", "line_number": 1}]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"results": results}), stderr="")
    return run


def test_scan_runs_in_the_real_path_of_a_folder_reached_by_another_spelling(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.md").write_text(AWS_KEY, encoding="utf-8")
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need a privilege here")
    calls: list[str] = []
    monkeypatch.setattr(dlp_scan.subprocess, "run", _fake_detect_secrets(calls))
    findings = _detect_secrets_in("detect-secrets", alias, [Path("a.md")])
    assert calls == [os.path.realpath(alias)]
    assert [f.file for f in findings] == [Path("a.md")]


def _short_form(path: Path) -> Path:
    import ctypes
    buffer = ctypes.create_unicode_buffer(1024)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, 1024)
    if size == 0:
        pytest.skip("this volume has no short names")
    short = Path(buffer.value)
    if str(short).lower() == str(path).lower():
        pytest.skip("this volume has no short names")
    return short


@pytest.fixture
def short_folder(tmp_path) -> Path:
    if os.name != "nt":
        pytest.skip("8.3 short names exist on Windows only")
    long_dir = tmp_path / "a long folder name with spaces"
    long_dir.mkdir()
    return long_dir


@needs_deep
def test_staged_content_is_scanned_under_a_short_name_temp_folder(short_folder, tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(_short_form(short_folder)))
    repo = tmp_path / "repo"
    repo.mkdir()
    findings = _detect_secrets_on_staged([(Path("note.md"), AWS_KEY.encode("utf-8"))], repo)
    assert [f.pattern for f in findings if f.file == Path("note.md")], findings
    assert not [f for f in findings if f.pattern == "deep_scan_failed"]


@needs_deep
def test_files_in_a_short_name_folder_are_scanned(short_folder):
    secret = short_folder / "note.md"
    secret.write_text(AWS_KEY, encoding="utf-8")
    short_file = _short_form(short_folder) / "note.md"
    findings = run_detect_secrets([short_file])
    assert [f.pattern for f in findings if f.file == short_file], findings
    assert not [f for f in findings if f.pattern == "deep_scan_failed"]
