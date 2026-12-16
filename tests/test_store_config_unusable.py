"""A store config that cannot be used is a problem for that store.

Covers a config.yaml that is not a regular file, a bad number in a limit, and
the three tools that gate on a store's config (memory-audit, memforge-detect,
memory-dlp-scan) giving the same answer for each.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memforge.cli import audit, detect, dlp_scan
from memforge.cli._config import audit_limits, load_store_config

GATE_OFF = "audit:\n  enforce_sensitivity_export_gate: false\n"
MEMORY_MD = "# Memory Index\n\n- [Probe](probe.md): a probe memory\n"
PROBE_MD = (
    "---\nname: Probe\ndescription: a probe memory\ntype: reference\nuid: u-probe-1\n"
    "tier: index\nstatus: active\nsensitivity: restricted\nowner: team\n"
    "created: 2026-01-01\ntags: [t]\n---\nBody.\n"
)

fifo_only = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")


def _store(parent: Path) -> Path:
    store = parent / "store"
    store.mkdir(parents=True)
    (store / "MEMORY.md").write_text(MEMORY_MD, encoding="utf-8", newline="\n")
    (store / "probe.md").write_text(PROBE_MD, encoding="utf-8", newline="\n")
    return store


def _config(folder: Path, text: str) -> Path:
    config_dir = folder / ".memforge"
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / "config.yaml"
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _odd_config(store: Path, kind: str) -> None:
    config_dir = store / ".memforge"
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / "config.yaml"
    if kind == "folder":
        path.mkdir()
    elif kind == "dangling":
        path.symlink_to(store / "nowhere.yaml")
    elif kind == "loop":
        path.symlink_to("config.yaml")
    else:
        os.mkfifo(path)


ODD_KINDS = ["folder", "dangling", "loop", pytest.param("pipe", marks=fifo_only)]


@pytest.mark.parametrize("kind", ODD_KINDS)
def test_a_config_that_is_not_a_file_is_unusable_and_never_skipped(tmp_path, kind):
    store = _store(tmp_path / "parent")
    _config(tmp_path / "parent", GATE_OFF)
    _odd_config(store, kind)

    # In a child process with a time limit: a pipe must not hold the tool.
    code = (
        "import sys, json\n"
        "sys.path[:0] = json.loads(sys.argv[2])\n"
        "from pathlib import Path\n"
        "from memforge.cli._config import load_store_config\n"
        "cfg, problem = load_store_config(Path(sys.argv[1]))\n"
        "print(json.dumps([problem, cfg['audit']['enforce_sensitivity_export_gate']]))\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", code, str(store), json.dumps(sys.path)],
        capture_output=True, text=True, timeout=30,
    )
    problem, gate = json.loads(done.stdout)
    assert problem is not None and "config.yaml" in problem
    assert gate is True


@pytest.mark.parametrize("kind", ODD_KINDS)
def test_audit_fails_a_store_whose_config_is_not_a_file(tmp_path, capsys, kind):
    store = _store(tmp_path / "parent")
    _config(tmp_path / "parent", GATE_OFF)
    _odd_config(store, kind)

    rc = audit.main(["--path", str(store), "--strict", "--export-tier", "public"])

    out = capsys.readouterr().out
    assert rc == 1
    assert "config.yaml" in out


def test_a_bad_number_in_one_store_does_not_stop_the_audit_of_the_next(tmp_path, capsys):
    first = _store(tmp_path / "one")
    second = _store(tmp_path / "two")
    _config(first, "recall:\n  max_always_count: lots\n")
    (second / "bad.md").write_text("---\nname: bad\n---\nx\n", encoding="utf-8")

    rc = audit.main(["--path", str(first), "--path", str(second), "--strict"])

    out = capsys.readouterr().out
    assert rc == 1
    assert "whole numbers" in out
    assert str(second) in out and "bad.md" in out


def test_audit_limits_give_defaults_and_a_problem_for_a_bad_number():
    cfg, _ = load_store_config(Path("/nonexistent-store-for-test"))
    cfg["recall"]["max_always_count"] = "lots"

    count, chars, problem = audit_limits(cfg)

    assert (count, chars) == (8, 600)
    assert problem is not None


UNUSABLE = [
    ("parent", "dlp: [unclosed\n"),
    ("parent", 'spec_version: "3.0.0"\n' + GATE_OFF),
    ("parent", "- a\n- b\n"),
    ("store", "dlp: [unclosed\n"),
    ("store", "recall:\n  max_always_count: lots\n"),
]


@pytest.mark.parametrize("where, text", UNUSABLE)
def test_audit_detect_and_scan_agree_on_an_unusable_config(
    tmp_path, monkeypatch, capsys, where, text
):
    parent = tmp_path / "parent"
    store = _store(parent)
    _config(store if where == "store" else parent, text)
    monkeypatch.chdir(tmp_path)

    audit_rc = audit.main(["--path", str(store), "--strict"])
    audit_out = capsys.readouterr().out
    assert audit_rc == 1, audit_out
    assert "config.yaml" in audit_out

    queue = tmp_path / "queue.json"
    detect_rc = detect.main(["--path", str(store), "--no-lessons", "--queue", str(queue)])
    detect_err = capsys.readouterr().err
    assert detect_rc == 1
    assert "not checked this run: convention-drift, integrity" in detect_err
    items = json.loads(queue.read_text(encoding="utf-8"))
    assert not any(m.get("category") == "integrity" for m in items)

    if text.startswith("recall:"):
        return  # a limit is the audit's concern; the scan does not read it
    monkeypatch.setattr(sys, "argv", ["memory-dlp-scan", "--paths", str(store / "probe.md")])
    dlp_scan.main()
    assert "store_config_unusable" in capsys.readouterr().out
