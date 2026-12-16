"""Store-scope behaviour of the memory DLP scan."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from memforge.cli import dlp_scan
from tests.test_dlp_two_oh import ARN, _two_oh_text


def _run(tmp_path, monkeypatch, store, capsys, extra):
    rc, out, _ = _run_all(tmp_path, monkeypatch, store, capsys, extra)
    return rc, out


def _run_all(tmp_path, monkeypatch, store, capsys, extra):
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))
    (tmp_path / "work").mkdir(exist_ok=True)
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["memory-dlp-scan", *([] if "--paths" in extra else ["--memory-folders"]), "--no-detect-secrets", *extra])
    rc = dlp_scan.main()
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


CROSS_CHECK_OFF = "dlp:\n  enforce_sensitivity_cross_check: false\n"


def test_strict_scan_reports_a_finding_in_archive(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    _write(store / "ok.md", _two_oh_text("internal", "Plain note.\n"))
    _write(store / "archive" / "old.md", "Role " + ARN + "\n")
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict-major"])
    assert rc == 1
    assert "old.md" in out


def test_strict_scan_reports_a_finding_in_a_non_markdown_file(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    _write(store / "ok.md", _two_oh_text("internal", "Plain note.\n"))
    _write(store / "notes.txt", "Role " + ARN + "\n")
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict-major"])
    assert rc == 1
    assert "notes.txt" in out


def test_working_folder_config_cannot_switch_off_a_store_check(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    _write(store / "m.md", _two_oh_text("public", "Role " + ARN + "\n"))
    _write(tmp_path / "work" / ".memforge" / "config.yaml", CROSS_CHECK_OFF)
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict"])
    assert rc == 1
    assert "sensitivity_label_mismatch" in out


def test_store_config_can_switch_off_its_own_check(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    _write(store / "m.md", _two_oh_text("public", "Role " + ARN + "\n"))
    _write(store / ".memforge" / "config.yaml", CROSS_CHECK_OFF)
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict"])
    assert rc == 0
    assert "sensitivity_label_mismatch" not in out

def test_archive_label_mismatch_is_not_raised(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    _write(store / "archive" / "old.md", _two_oh_text("public", "Role " + ARN + "\n"))
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict"])
    assert rc == 0
    assert "aws_arn" in out and "old.md" in out
    assert "sensitivity_label_mismatch" not in out


def test_a_nested_archive_folder_in_a_live_topic_is_still_judged(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    _write(store / "topic" / "archive" / "m.md", _two_oh_text("public", "Role " + ARN + "\n"))
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict"])
    assert rc == 1
    assert "sensitivity_label_mismatch" in out


@pytest.mark.parametrize("config", [
    "dlp: [\n",
    "spec_version: \"99.0.0\"\ndlp:\n  enforce_sensitivity_cross_check: false\n",
    "dlp:\n  enforce_sensitivity_cross_check: false\npad: " + "v" * 70000 + "\n",
], ids=["unparseable", "newer_than_the_tool", "over_the_size_limit"])
def test_unusable_store_config_keeps_the_check_on_and_is_reported(tmp_path, monkeypatch, capsys, config):
    store = tmp_path / "store"
    _write(store / "m.md", _two_oh_text("public", "Role " + ARN + "\n"))
    _write(store / ".memforge" / "config.yaml", config)
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict"])
    assert rc == 1
    assert "sensitivity_label_mismatch" in out
    assert out.count("[store_config_unusable]") == 1


def test_only_the_store_that_switches_the_check_off_is_exempt(tmp_path, monkeypatch, capsys):
    off, on = tmp_path / "off", tmp_path / "on"
    for store in (off, on):
        _write(store / "m.md", _two_oh_text("public", "Role " + ARN + "\n"))
    _write(off / ".memforge" / "config.yaml", CROSS_CHECK_OFF)
    rc, out = _run(tmp_path, monkeypatch, os.pathsep.join([str(off), str(on)]), capsys, ["--strict"])
    assert rc == 1
    assert out.count("[sensitivity_label_mismatch]") == 1
    assert str(on) in out.split("[sensitivity_label_mismatch]")[0].splitlines()[-1]


def test_a_named_loose_file_is_not_exempted_by_the_working_folder(tmp_path, monkeypatch, capsys):
    loose = tmp_path / "loose" / "m.md"
    _write(loose, _two_oh_text("public", "Role " + ARN + "\n"))
    _write(tmp_path / "work" / ".memforge" / "config.yaml", CROSS_CHECK_OFF)
    rc, out = _run(tmp_path, monkeypatch, tmp_path / "unused", capsys, ["--paths", str(loose)])
    assert "sensitivity_label_mismatch" in out


def test_a_named_file_in_a_store_follows_that_stores_config(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    _write(store / "m.md", _two_oh_text("public", "Role " + ARN + "\n"))
    _write(store / ".memforge" / "config.yaml", CROSS_CHECK_OFF)
    rc, out = _run(tmp_path, monkeypatch, tmp_path / "unused", capsys, ["--paths", str(store / "m.md"), "--strict"])
    assert rc == 0
    assert "sensitivity_label_mismatch" not in out


def test_a_binary_file_is_one_finding_and_its_bytes_are_still_scanned(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    store.mkdir()
    (store / "blob.bin").write_bytes(b"\x89PNG\x00\xff\xfe\nRole " + ARN.encode() + b"\n")
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict-major"])
    assert rc == 1
    assert out.count("[nul_bytes]") + out.count("[invalid_utf8]") == 1
    assert "[aws_arn]" in out and "blob.bin" in out


def test_a_file_over_the_size_cap_is_reported_and_its_tail_is_not_read(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    store.mkdir()
    filler = ("a" * 63 + "\n").encode()
    assert dlp_scan.MAX_SCAN_BYTES % len(filler) == 0
    (store / "big.txt").write_bytes(filler * (dlp_scan.MAX_SCAN_BYTES // len(filler)) + b"Role " + ARN.encode() + b"\n")
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict-major"])
    assert rc == 1
    assert "[file_truncated_for_scan]" in out
    assert "[aws_arn]" not in out


def test_a_cut_inside_a_multibyte_character_is_not_reported_as_bad_utf8(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dlp_scan, "MAX_SCAN_BYTES", 10)
    store = tmp_path / "store"
    store.mkdir()
    (store / "t.txt").write_bytes("abcdefghi\u00e9tail".encode("utf-8"))
    rc, out = _run(tmp_path, monkeypatch, store, capsys, [])
    assert "[file_truncated_for_scan]" in out
    assert "[invalid_utf8]" not in out


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_named_pipe_in_a_store_is_reported_not_read(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    store.mkdir()
    os.mkfifo(store / "pipe")
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict"])
    assert rc == 1
    assert "[unreadable_file]" in out


def test_version_control_entries_are_skipped_out_loud_and_never_read_as_clean(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    _write(store / "ok.md", _two_oh_text("internal", "Plain note.\n"))
    _write(store / ".git" / "notes.txt", "Role " + ARN + "\n")
    _write(store / "sub" / ".git", "gitdir: elsewhere\n")
    _write(store / "sub" / "__pycache__" / "x.txt", "Role " + ARN + "\n")
    rc, out, err = _run_all(tmp_path, monkeypatch, store, capsys, ["--strict-major"])
    assert rc == 0
    assert out.splitlines()[0] == "DLP: clean (0 findings)"
    assert "version-control and cache entries not scanned" in out.splitlines()[1]
    for entry in (".git", "sub/.git", "sub/__pycache__"):
        assert f"not scanned: {store / entry}" in err


def test_any_other_dot_folder_is_scanned(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    _write(store / ".hidden" / "notes.txt", "Role " + ARN + "\n")
    rc, out, err = _run_all(tmp_path, monkeypatch, store, capsys, ["--strict-major"])
    assert rc == 1
    assert str(Path(".hidden", "notes.txt")) in out
    assert "not scanned" not in err


def test_a_store_with_nothing_skipped_still_reads_clean(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    _write(store / "ok.md", _two_oh_text("internal", "Plain note.\n"))
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict-major"])
    assert rc == 0
    assert "DLP: clean (0 findings)" in out


def test_a_named_memory_folder_that_is_missing_is_not_clean(tmp_path, monkeypatch, capsys):
    rc, out, err = _run_all(tmp_path, monkeypatch, tmp_path / "typo", capsys, ["--strict-major"])
    assert rc == 1
    assert "clean" not in out
    assert "[not_scanned]" in out and "does not exist" in out and "does not exist" in err


def test_nothing_from_a_scanned_file_reaches_the_terminal_raw(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    # Windows refuses control characters in a name, so there only the content carries them.
    named, folder = ("a.txt", "b") if os.name == "nt" else ("a\x1b]0;title\x07.txt", "b\x1b[31m")
    _write(store / named, "\x1b[2JRole " + ARN + "\x1b]52;c;x\x07\n")
    _write(store / "sub" / folder / "x.bin", "x")
    (store / ".git").mkdir()
    rc, out, err = _run_all(tmp_path, monkeypatch, store, capsys, [])
    assert "[aws_arn]" in out
    assert "\x1b" not in out and "\x1b" not in err
    assert "\x07" not in out and "\x07" not in err


def test_a_named_memory_path_that_is_a_file_is_not_clean(tmp_path, monkeypatch, capsys):
    not_a_folder = tmp_path / "afile"
    not_a_folder.write_text("hi\n", encoding="utf-8")
    rc, out, err = _run_all(tmp_path, monkeypatch, not_a_folder, capsys, ["--strict-major"])
    assert rc == 1
    assert "clean" not in out
    assert "[not_scanned]" in out and "not a folder" in out and "not a folder" in err


def test_an_unusable_config_is_reported_for_a_store_of_only_archived_files(tmp_path, monkeypatch, capsys):
    store = tmp_path / "holder" / "store"
    _write(store / "archive" / "old.md", _two_oh_text("public", "Plain note.\n"))
    _write(tmp_path / "holder" / ".memforge" / "config.yaml", "dlp: [\n")
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict-major"])
    assert rc == 1
    assert out.count("[store_config_unusable]") == 1


def _gap_file_cut_short(tmp_path, monkeypatch):
    monkeypatch.setattr(dlp_scan, "MAX_SCAN_BYTES", 10)
    store = tmp_path / "store"
    _write(store / "t.txt", "abcdefghijklmnop\n")
    return store


def _gap_symlink(tmp_path, monkeypatch):
    store = tmp_path / "store"
    _write(store / "ok.md", _two_oh_text("internal", "Plain note.\n"))
    _write(tmp_path / "outside.txt", "x\n")
    os.symlink(tmp_path / "outside.txt", store / "link.txt")
    return store


def _gap_unusable_config(tmp_path, monkeypatch):
    store = tmp_path / "store"
    _write(store / "ok.md", _two_oh_text("internal", "Plain note.\n"))
    _write(store / ".memforge" / "config.yaml", "dlp: [\n")
    return store


def _gap_missing_folder(tmp_path, monkeypatch):
    return tmp_path / "typo"


@pytest.mark.parametrize("make_store", [
    _gap_file_cut_short, _gap_symlink, _gap_unusable_config, _gap_missing_folder,
], ids=["cut_short", "symlink", "unusable_config", "missing_folder"])
def test_each_unexpected_gap_is_a_major_finding(tmp_path, monkeypatch, capsys, make_store):
    store = make_store(tmp_path, monkeypatch)
    rc, out = _run(tmp_path, monkeypatch, store, capsys, ["--strict-major"])
    assert rc == 1
    assert "MAJOR (" in out and "BLOCKER (" not in out
    assert "clean" not in out
    rc, _ = _run(tmp_path, monkeypatch, store, capsys, ["--strict"])
    assert rc == 0


def test_the_deep_layer_failing_to_run_is_not_clean(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    _write(store / "ok.md", _two_oh_text("internal", "Plain note.\n"))
    monkeypatch.setattr(dlp_scan, "find_program_outside", lambda *a, **k: "/nonexistent/detect-secrets")
    monkeypatch.setattr(sys, "argv", ["memory-dlp-scan", "--memory-folders", "--strict"])
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))
    monkeypatch.chdir(tmp_path)
    rc = dlp_scan.main()
    out = capsys.readouterr().out
    assert rc == 1
    assert "[deep_scan_failed]" in out and "clean" not in out
