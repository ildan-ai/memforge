"""Defects the combined review found, each with the input that shows it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memforge.cli import detect, dlp_scan

MEMORY = (
    "---\nname: strong\ndescription: A distinctive rule about widgets\ntype: feedback\n"
    "sensitivity: internal\n---\nBody.\n**Why:** test.\n**How to apply:** always.\n"
)


def _store(root: Path) -> Path:
    store = root / "store"
    store.mkdir()
    (store / "feedback_strong.md").write_text(MEMORY, encoding="utf-8")
    (store / "MEMORY.md").write_text("- [strong](feedback_strong.md) : a rule\n", encoding="utf-8")
    return store


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_queue_that_is_a_pipe_is_unusable_and_does_not_hold_the_run(tmp_path):
    store = _store(tmp_path)
    queue = tmp_path / "queue.json"
    os.mkfifo(queue)
    code = (
        "import sys, json\n"
        "sys.path[:0] = json.loads(sys.argv[3])\n"
        "from memforge.cli import detect\n"
        "sys.exit(detect.main(['--path', sys.argv[1], '--no-lessons', '--queue', sys.argv[2]]))\n"
    )

    done = subprocess.run(
        [sys.executable, "-I", "-c", code, str(store), str(queue), json.dumps(sys.path)],
        capture_output=True, text=True, timeout=60,
    )

    assert done.returncode == 1
    assert "cannot use the queue" in done.stderr


def test_an_audit_error_is_shown_on_one_line(tmp_path, monkeypatch, capsys):
    store = _store(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("bad\nforged line")

    monkeypatch.setattr(detect, "audit_target", boom)
    detect.main(["--path", str(store), "--no-lessons", "--queue", str(tmp_path / "queue.json")])

    lines = capsys.readouterr().err.splitlines()
    assert not any(line.startswith("forged") for line in lines)
    assert any("audit failed on" in line and "bad\\x0aforged line" in line for line in lines)


def test_switching_the_label_check_off_does_not_hide_a_config_the_scan_cannot_use(
    tmp_path, monkeypatch, capsys
):
    store = tmp_path / "store"
    (store / ".memforge").mkdir(parents=True)
    (store / ".memforge" / "config.yaml").write_text("dlp: [unclosed\n", encoding="utf-8")
    (store / "m.md").write_text("---\nname: m\n---\nplain text\n", encoding="utf-8")
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))
    monkeypatch.setattr(
        sys, "argv", ["memory-dlp-scan", "--memory-folders", "--no-sensitivity-cross-check"]
    )

    dlp_scan.main()

    assert "store_config_unusable" in capsys.readouterr().out


def test_a_store_with_no_files_still_reports_a_config_it_cannot_use(tmp_path, monkeypatch, capsys):
    # The broken config is in a folder above an empty store, so no walked file
    # leads the scan to it.
    store = tmp_path / "parent" / "empty-store"
    store.mkdir(parents=True)
    (tmp_path / "parent" / ".memforge").mkdir()
    (tmp_path / "parent" / ".memforge" / "config.yaml").write_text("dlp: [unclosed\n", encoding="utf-8")
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))
    monkeypatch.setattr(sys, "argv", ["memory-dlp-scan", "--memory-folders"])

    dlp_scan.main()

    assert "store_config_unusable" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links")
def test_the_queue_temp_file_does_not_follow_a_planted_link(tmp_path):
    store = _store(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n", encoding="utf-8")
    queue = tmp_path / "queue.json"
    (tmp_path / "queue.tmp").symlink_to(victim)

    rc = detect.main(["--path", str(store), "--no-lessons", "--queue", str(queue)])

    assert rc == 0
    assert victim.read_text(encoding="utf-8") == "keep me\n"
    assert isinstance(json.loads(queue.read_text(encoding="utf-8")), list)
