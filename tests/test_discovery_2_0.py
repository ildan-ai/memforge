"""Tests for memforge.discovery: 2.0 folder recognition and archive-name pruning."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from memforge.bundle_migrate import FolderFormatError
from memforge.discovery import (
    folder_form,
    folder_is_2_0,
    is_generated_name,
    is_memory_file,
    walk_memory_files,
)
from memforge.paths import ARCHIVE_DIRNAME, ARCHIVE_DIRNAMES
from tests._two_oh import make_invalid_config, make_pair


# ---------------------------------------------------------------------------
# local helper
# ---------------------------------------------------------------------------


def _touch(path: Path, text: str = "stub\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. archive-name constants
# ---------------------------------------------------------------------------


def test_archive_names_constant() -> None:
    assert ARCHIVE_DIRNAME == "archive"
    assert ARCHIVE_DIRNAMES == ("archive", ".archive")


# ---------------------------------------------------------------------------
# 2. walk_memory_files prunes both archive names at any depth
# ---------------------------------------------------------------------------


def test_walk_prunes_both_archive_names_at_any_depth(tmp_path: Path) -> None:
    _touch(tmp_path / "keep.md")
    _touch(tmp_path / "archive" / "a.md")
    _touch(tmp_path / ".archive" / "b.md")
    _touch(tmp_path / "sub" / ".archive" / "c.md")
    _touch(tmp_path / "sub" / "archive" / "d.md")
    _touch(tmp_path / "sub" / "keep2.md")

    result = sorted(
        p.relative_to(tmp_path).as_posix() for p in walk_memory_files(tmp_path)
    )
    assert result == ["keep.md", "sub/keep2.md"]


# ---------------------------------------------------------------------------
# 3. is_memory_file rejects .archive (with-root and without-root)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("with_root", [True, False])
def test_is_memory_file_rejects_dot_archive(tmp_path: Path, with_root: bool) -> None:
    p = _touch(tmp_path / ".archive" / "x.md")
    if with_root:
        assert is_memory_file(p, tmp_path) is False
        assert is_memory_file(p.relative_to(tmp_path), tmp_path) is False
    else:
        assert is_memory_file(p) is False


# ---------------------------------------------------------------------------
# 4. root under a .archive folder still counts with root supplied
# ---------------------------------------------------------------------------


def test_root_under_a_dot_archive_folder_still_counts_with_root(tmp_path: Path) -> None:
    root = tmp_path / ".archive" / "mem"
    p = _touch(root / "x.md")
    assert is_memory_file(p, root) is True
    walked = list(walk_memory_files(root))
    assert len(walked) == 1
    assert walked[0].name == "x.md"


# ---------------------------------------------------------------------------
# 5. is_generated_name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,expected",
    [
        ("index.md", True),
        ("INDEX.md", True),
        ("Log.MD", True),
        ("log.md", True),
        ("MEMORY.md", False),
        ("index.md.bak", False),
        ("my_index.md", False),
        ("indexes.md", False),
        ("log.txt", False),
        ("", False),
    ],
)
def test_is_generated_name(name: str, expected: bool) -> None:
    assert is_generated_name(name) is expected


# ---------------------------------------------------------------------------
# 6. folder_form reads the config
# ---------------------------------------------------------------------------


def test_folder_form_reads_the_config(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    assert folder_form(pair.one) == "1.x"
    assert folder_form(pair.two) == "2.0"

    plain = tmp_path / "plain"
    plain.mkdir()
    assert folder_form(plain) == "1.x"

    # str paths work too
    assert folder_form(str(pair.two)) == "2.0"


# ---------------------------------------------------------------------------
# 7. folder_form lets a broken config raise
# ---------------------------------------------------------------------------


def test_folder_form_lets_a_broken_config_raise(tmp_path: Path) -> None:
    folder = make_invalid_config(tmp_path)
    with pytest.raises(FolderFormatError):
        folder_form(folder)


# ---------------------------------------------------------------------------
# 8. folder_is_2_0 is a quiet bool on a good folder
# ---------------------------------------------------------------------------


def test_folder_is_2_0_is_a_quiet_bool_on_a_good_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pair = make_pair(tmp_path)
    assert folder_is_2_0(pair.one) is False
    assert folder_is_2_0(pair.two) is True
    assert capsys.readouterr().err == ""


# ---------------------------------------------------------------------------
# 9. folder_is_2_0 warns once and reads as 1.x on a broken config
# ---------------------------------------------------------------------------


def test_folder_is_2_0_warns_once_and_reads_as_1x_on_a_broken_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = make_invalid_config(tmp_path)
    result = folder_is_2_0(folder)
    assert result is False

    err_lines = capsys.readouterr().err.splitlines()
    assert len(err_lines) == 1
    line = err_lines[0]
    assert line.startswith("memforge: warning:")
    assert line.endswith("as 1.x")
    assert "badconfig" in line


# ---------------------------------------------------------------------------
# 10. walk of the 2.0 folder matches the 1.x folder once generated files
#     are dropped
# ---------------------------------------------------------------------------


def test_walk_of_the_2_0_folder_matches_the_1_x_folder_once_generated_files_are_dropped(
    tmp_path: Path,
) -> None:
    pair = make_pair(tmp_path)

    def rel(root: Path) -> list[str]:
        return sorted(
            p.relative_to(root).as_posix() for p in walk_memory_files(root)
        )

    two = rel(pair.two)
    one = rel(pair.one)

    assert ".archive/old_f.md" not in two
    assert "archive/old_f.md" not in one

    # The walk does NOT hide generated files; a reader does that with is_generated_name
    assert "index.md" in two
    assert "topic/index.md" in two

    # Filtering out generated names should make the two agree
    one_filtered = [r for r in one if not is_generated_name(Path(r).name)]
    two_filtered = [r for r in two if not is_generated_name(Path(r).name)]
    assert two_filtered == one_filtered


# ---------------------------------------------------------------------------
# 11. a 1.x memory named index is kept (never hidden just because the name
#     matches a generated name)
# ---------------------------------------------------------------------------


def test_a_1_x_memory_named_index_is_kept(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    _touch(plain / "index.md")

    assert is_generated_name("index.md") is True
    assert folder_is_2_0(plain) is False
    assert [p.name for p in walk_memory_files(plain)] == ["index.md"]


# ---------------------------------------------------------------------------
# 12. import order does not matter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "first",
    [
        "memforge.discovery",
        "memforge.cli._config",
        "memforge.bundle_view",
        "memforge.bundle_migrate",
    ],
)
def test_import_order_does_not_matter(first: str, tmp_path: Path) -> None:
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(p for p in sys.path if p),
    }
    script = (
        f"import {first}\n"
        "import sys\n"
        "from memforge.discovery import folder_form, folder_is_2_0\n"
        "assert folder_form(sys.argv[1]) == '1.x'\n"
        "assert folder_is_2_0(sys.argv[1]) is False\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"first={first!r} failed: stdout={result.stdout!r} stderr={result.stderr!r}"
    )