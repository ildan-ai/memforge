"""The 2.0 subcommands are registered in the `memforge` dispatcher.

A delegated subcommand (`migrate`, `okf-project`) parses its own arguments, so a
leading option such as `--dry-run` or `--help` must reach it unchanged.
"""

from __future__ import annotations

import shutil

import pytest

from memforge.bundle_migrate import folder_format
from memforge.cli import _dispatch

from tests._migrate_lab import git_lab, seed_store  # noqa: F401

NEEDS_GIT = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def test_help_lists_every_2_0_subcommand():
    text = _dispatch.build_parser().format_help()
    for name in ("migrate", "export", "okf-check", "okf-project"):
        assert name in text


@pytest.mark.parametrize(
    ("argv", "usage"),
    [
        (["migrate", "--help"], "usage: memforge migrate"),
        (["okf-project", "-h"], "usage: memforge okf-project"),
        (["export", "--help"], "usage: memforge export"),
        (["okf-check", "--help"], "usage: memforge okf-check"),
    ],
)
def test_a_subcommand_prints_its_own_usage(argv, usage, capsys):
    with pytest.raises(SystemExit) as exc:
        _dispatch.main(argv)
    assert exc.value.code == 0
    assert usage in capsys.readouterr().out


def test_migrate_help_names_its_flags(capsys):
    with pytest.raises(SystemExit):
        _dispatch.main(["migrate", "--help"])
    out = capsys.readouterr().out
    for flag in ("--dry-run", "--revert", "--confirm-clients-upgraded"):
        assert flag in out


@NEEDS_GIT
def test_migrate_gets_a_leading_option(git_lab, capsys):
    store = seed_store(git_lab)
    assert _dispatch.main(["migrate", "--dry-run", "--memory-root", str(store)]) == 0
    out = capsys.readouterr().out
    assert "format: 1.x" in out
    assert "manual migration: ready" in out


@NEEDS_GIT
def test_okf_project_on_a_1x_folder_points_at_migrate_and_does_not_migrate(git_lab, capsys):
    store = seed_store(git_lab)
    assert folder_format(store) == "1.x"
    assert _dispatch.main(["okf-project", str(store)]) == 0
    cap = capsys.readouterr()
    assert "is a 1.x folder" in cap.out
    # It wrote nothing, so the automatic migration does not run from here.
    assert folder_format(store) == "1.x"
    assert "migrated to MemForge 2.0" not in cap.err


def test_a_delegated_command_exit_code_is_returned(tmp_path, capsys):
    missing = tmp_path / "nope"
    assert _dispatch.main(["migrate", "--memory-root", str(missing)]) == 2
    assert "is not a folder" in capsys.readouterr().err


def test_an_exception_in_a_delegated_command_is_a_clean_error(monkeypatch, capsys):
    def boom(argv):
        raise RuntimeError("boom")

    monkeypatch.setitem(_dispatch._DELEGATED, "migrate", boom)
    assert _dispatch.main(["migrate", "--dry-run"]) == 1
    assert capsys.readouterr().err.startswith("memforge: boom")


def test_a_removed_command_still_answers_with_its_notice(capsys):
    assert _dispatch.main(["rotate-key"]) == 2
    assert "removed in 1.0" in capsys.readouterr().err


def test_no_command_prints_help_and_fails(capsys):
    assert _dispatch.main([]) == 1
    assert "usage: memforge" in capsys.readouterr().err