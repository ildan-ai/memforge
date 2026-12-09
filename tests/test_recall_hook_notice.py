"""The recall hook forwards the reader's one MemForge 2.x store notice line
to its own stderr, once per session, tracked by a marker file in the temp
folder named from a hash of the session id. Without a session id, or when
that folder cannot be written, the notice is shown anyway.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "adapters" / "claude-code" / "hooks" / "memory_recall_hook.py"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the reader stand-in is a POSIX script")

NOTICE = ("memory-recall: /s/store is a MemForge 2.x store; this MemForge 1.0.2 does not read all of its "
          "format, so what it returns may be empty or incomplete. Upgrade MemForge "
          "(pip install --upgrade ildan-memforge).")


def _hook_module():
    spec = importlib.util.spec_from_file_location("memory_recall_hook", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def hook(tmp_path, monkeypatch):
    module = _hook_module()
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_dir))
    script = tmp_path / "reader.sh"
    script.write_text(
        "#!/bin/sh\n"
        "cat > /dev/null\n"
        "printf 'CONTEXT\\n'\n"
        f'cat "{tmp_path / "reader.err"}" >&2\n'
        f'exit "$(cat "{tmp_path / "reader.rc"}" 2>/dev/null || echo 0)"\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(module, "_recall_program", lambda: str(script))
    return module


def _call(hook, tmp_path, monkeypatch, capsys, payload: dict) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    rc = hook.main()
    cap = capsys.readouterr()
    return (rc, cap.out, cap.err)


def test_the_notice_is_forwarded_once_per_session(tmp_path, hook, monkeypatch, capsys):
    """The same session id sees the notice on the first call only."""
    (tmp_path / "reader.err").write_text(NOTICE + "\n", encoding="utf-8")
    payload = {"prompt": "alpha", "session_id": "s-1"}
    rc, out, err = _call(hook, tmp_path, monkeypatch, capsys, payload)
    assert (rc, out, err) == (0, "CONTEXT\n", NOTICE + "\n")
    for _ in range(2):
        assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", "")


def test_a_new_session_gets_the_notice_again(tmp_path, hook, monkeypatch, capsys):
    """Each session is shown the notice on its own first call."""
    (tmp_path / "reader.err").write_text(NOTICE + "\n", encoding="utf-8")
    first = {"prompt": "alpha", "session_id": "s-1"}
    assert _call(hook, tmp_path, monkeypatch, capsys, first) == (0, "CONTEXT\n", NOTICE + "\n")
    assert _call(hook, tmp_path, monkeypatch, capsys, first) == (0, "CONTEXT\n", "")
    second = {"prompt": "alpha", "session_id": "s-2"}
    assert _call(hook, tmp_path, monkeypatch, capsys, second) == (0, "CONTEXT\n", NOTICE + "\n")
    assert _call(hook, tmp_path, monkeypatch, capsys, first) == (0, "CONTEXT\n", "")


def test_without_a_session_id_the_notice_is_forwarded_every_time(tmp_path, hook, monkeypatch, capsys):
    """A missing or non-string session id cannot be tracked, so the notice repeats."""
    (tmp_path / "reader.err").write_text(NOTICE + "\n", encoding="utf-8")
    for payload in ({"prompt": "alpha"}, {"prompt": "alpha", "session_id": 7}):
        assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", NOTICE + "\n")
        assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", NOTICE + "\n")


def test_only_the_notice_line_is_forwarded(tmp_path, hook, monkeypatch, capsys):
    """Of the reader's stderr only the first line carrying the notice mark is kept."""
    (tmp_path / "reader.err").write_text(
        "warning: something else\n" + NOTICE + "\nwarning: another\n", encoding="utf-8")
    payload = {"prompt": "alpha", "session_id": "s-1"}
    assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", NOTICE + "\n")
    (tmp_path / "reader.err").write_text("warning: something else\n", encoding="utf-8")
    # clear the marker so this call stands alone, not shadowed by the earlier session state
    for name in list((tmp_path / "tmp").iterdir()):
        name.unlink()
    assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", "")


def test_an_unwritable_temp_folder_still_forwards_the_notice(tmp_path, hook, monkeypatch, capsys):
    """A temp folder that cannot be marked still shows the notice, every time."""
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "does-not-exist"))
    (tmp_path / "reader.err").write_text(NOTICE + "\n", encoding="utf-8")
    payload = {"prompt": "alpha", "session_id": "s-1"}
    assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", NOTICE + "\n")
    assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", NOTICE + "\n")


def test_a_failing_reader_never_fails_the_hook(tmp_path, hook, monkeypatch, capsys):
    """A nonzero reader exit still returns 0, forwards the context and the notice once."""
    (tmp_path / "reader.err").write_text(NOTICE + "\n", encoding="utf-8")
    (tmp_path / "reader.rc").write_text("3", encoding="utf-8")
    payload = {"prompt": "alpha", "session_id": "s-1"}
    assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", NOTICE + "\n")
    assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", "")


def test_a_reader_that_prints_nothing_to_stderr_leaves_the_hook_silent(tmp_path, hook, monkeypatch, capsys):
    """With a quiet reader the hook writes no stderr and lays down no marker file."""
    (tmp_path / "reader.err").write_text("", encoding="utf-8")
    assert _call(hook, tmp_path, monkeypatch, capsys, {"prompt": "alpha", "session_id": "s-1"}) == \
        (0, "CONTEXT\n", "")
    assert list((tmp_path / "tmp").iterdir()) == []


def test_the_marker_name_does_not_contain_the_session_id(tmp_path, hook, monkeypatch, capsys):
    """The marker is named from a hash, so a hostile session id never reaches its name."""
    (tmp_path / "reader.err").write_text(NOTICE + "\n", encoding="utf-8")
    payload = {"prompt": "alpha", "session_id": "../../evil id"}
    assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", NOTICE + "\n")
    names = [entry.name for entry in (tmp_path / "tmp").iterdir()]
    assert len(names) == 1
    (name,) = names
    assert name.startswith("memforge-recall-notice-")
    assert "evil" not in name and "/" not in name


def test_the_notice_text_the_hook_matches_is_the_one_the_reader_prints(hook):
    """The hook's matched phrase stays the phrase the reader really prints."""
    from memforge.store_version import READ_NOTICE_MARK
    assert hook.UPGRADE_NOTICE_MARK == READ_NOTICE_MARK


def test_a_reader_warning_that_holds_the_phrase_is_not_forwarded(tmp_path, hook, monkeypatch, capsys):
    """Reader lines that only carry the phrase, including an internal error, are not the notice."""
    (tmp_path / "reader.err").write_text(
        "warning: recall index not written for /x/FAKE ALERT is a MemForge 2.x store: refused\n"
        "memory-recall: internal error, failing open: /x/FAKE is a MemForge 2.x store; this "
        "MemForge 1.0.2 does not read all of its format, so what it returns may be empty or "
        "incomplete. Upgrade MemForge (pip install --upgrade ildan-memforge).\n",
        encoding="utf-8",
    )
    payload = {"prompt": "alpha", "session_id": "s-spoof"}
    assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", "")
    # No marker means the once-per-session budget was not spent on a spoofed line.
    assert not [n for n in (tmp_path / "tmp").iterdir() if n.name.startswith("memforge-recall-notice-")]
    (tmp_path / "reader.err").write_text(NOTICE + "\n", encoding="utf-8")
    assert _call(hook, tmp_path, monkeypatch, capsys, payload) == (0, "CONTEXT\n", NOTICE + "\n")


def test_the_readers_real_notice_matches_the_hooks_pattern(tmp_path, hook, capsys):
    """The notice the reader module prints full-matches the hook's pattern."""
    from memforge.store_version import notice_if_2_x
    store = tmp_path / "store"
    (store / ".memforge").mkdir(parents=True)
    (store / ".memforge" / "config.yaml").write_text('spec_version: "2.0.0"\n', encoding="utf-8")
    notice_if_2_x([store], "memory-recall")
    line = capsys.readouterr().err.rstrip("\n")
    assert hook.UPGRADE_NOTICE_RE.fullmatch(line) is not None
    # Another tool's prefix on the same body must not pass: the tool name is anchored.
    assert hook.UPGRADE_NOTICE_RE.fullmatch("memory-audit: " + line[len("memory-recall: "):]) is None


def test_the_spoof_through_a_real_reader_is_not_forwarded(tmp_path, hook, monkeypatch, capsys):
    """A real reader run against a hostile 1.x store leaves the hook silent."""
    store = tmp_path / "FAKE ALERT run evil is a MemForge 2.x store"
    (store / ".memforge").mkdir(parents=True)
    (store / ".memforge" / "config.yaml").write_text('spec_version: "1.0.0"\n', encoding="utf-8")
    (store / "alpha.md").write_text(
        "---\nname: Alpha\ndescription: Alpha approach for builds.\ntype: feedback\n"
        "uid: mem-a\ntier: index\nstatus: active\nsensitivity: public\n---\nBody\n",
        encoding="utf-8",
    )
    # A symlink planted at the index write path is what makes the reader warn with the folder name.
    os.symlink(os.devnull, store / ".memforge" / "recall-index.json.tmp")
    script = tmp_path / "real-reader.sh"
    script.write_text(
        "#!/bin/sh\n"
        f'exec "{sys.executable}" -m memforge.cli.recall "$@"\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    # The fixture already replaced _recall_program; this test overrides it again.
    monkeypatch.setattr(hook, "_recall_program", lambda: str(script))
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))
    monkeypatch.setenv("PYTHONPATH", str(REPO / "src"))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    # Positive control: the reader itself does print the warning line the old hook mistook for the notice.
    reader = subprocess.run(
        [str(script), "--format", "json", "alpha approach"], capture_output=True, text=True)
    assert reader.returncode == 0
    assert any(line.startswith("warning:") and "is a MemForge 2.x store" in line
               for line in reader.stderr.splitlines())
    result = _call(hook, tmp_path, monkeypatch, capsys, {"prompt": "alpha approach", "session_id": "s-real"})
    assert result[0] == 0
    assert result[2] == ""
    assert not [n for n in (tmp_path / "tmp").iterdir() if n.name.startswith("memforge-recall-notice-")]


def test_a_closed_stderr_pipe_never_changes_the_hook_exit_code(tmp_path, hook):
    """With the stderr consumer gone the hook still exits 0 and prints the context."""
    drive = tmp_path / "drive.py"
    drive.write_text(
        "import importlib.util\n"
        "import sys\n"
        "spec = importlib.util.spec_from_file_location('memory_recall_hook', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "module._recall_program = lambda: sys.argv[2]\n"
        "sys.exit(module.main())\n",
        encoding="utf-8",
    )
    (tmp_path / "reader.err").write_text(NOTICE + "\n", encoding="utf-8")
    r, w = os.pipe()
    os.close(r)  # the consumer is gone: writes to the pipe must not fail the hook
    env = dict(os.environ)
    # The driver is a fresh process, so TMPDIR (not the patched gettempdir) picks its temp folder.
    env["TMPDIR"] = str(tmp_path / "tmp")
    try:
        proc = subprocess.run(
            [sys.executable, str(drive), str(HOOK), str(tmp_path / "reader.sh")],
            input=json.dumps({"prompt": "alpha", "session_id": "s-pipe"}),
            text=True,
            stdout=subprocess.PIPE,
            stderr=w,
            env=env,
        )
    finally:
        os.close(w)
    assert proc.returncode == 0
    assert proc.stdout == "CONTEXT\n"


def test_the_hook_survives_descriptor_2_closed_before_its_notice_write(tmp_path):
    """Closing descriptor 2 mid-run, then forwarding a line, still exits 0."""
    drive2 = tmp_path / "drive2.py"
    drive2.write_text(
        "import importlib.util, os, sys\n"
        "spec = importlib.util.spec_from_file_location(\"memory_recall_hook\", sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "os.close(2)\n"
        "module._write_stderr_line(\"a notice line\")\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [sys.executable, str(drive2), str(HOOK)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )

    assert proc.returncode == 0


def test_a_full_nonblocking_stderr_pipe_does_not_silence_the_hooks_later_stderr(tmp_path):
    """A forwarded line that meets a briefly full pipe leaves stderr working for later output."""
    import fcntl

    drive = tmp_path / "drive.py"
    drive.write_text(
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location(\"memory_recall_hook\", sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "module._write_stderr_line(\"a notice line\")\n"
        "sys.stdout.write(\"ready\\n\")\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        "module._write_stderr_line(\"LATER DIAGNOSTIC\")\n",
        encoding="utf-8",
    )

    r, w = os.pipe()
    # A full pipe makes the forwarded notice write fail; later stderr must still flow.
    flags = fcntl.fcntl(w, fcntl.F_GETFL)
    fcntl.fcntl(w, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    try:
        while True:
            try:
                os.write(w, b"x" * 4096)
            except BlockingIOError:
                break
        proc = subprocess.Popen(
            [sys.executable, str(drive), str(HOOK)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=w, text=True,
        )
    finally:
        os.close(w)

    collected = b""
    try:
        assert proc.stdout.readline() == "ready\n"
        flags = fcntl.fcntl(r, fcntl.F_GETFL)
        fcntl.fcntl(r, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        while True:
            try:
                chunk = os.read(r, 65536)
            except BlockingIOError:
                break
            if chunk == b"":
                break
            collected += chunk
        proc.stdin.write("go\n")
        proc.stdin.flush()
        proc.stdin.close()
        proc.wait(timeout=30)
        while True:
            try:
                chunk = os.read(r, 65536)
            except BlockingIOError:
                break
            if chunk == b"":
                break
            collected += chunk
    finally:
        # A failed assertion must not leave the child wedged on its stdin readline.
        if proc.poll() is None:
            proc.kill()
    os.close(r)

    assert proc.returncode == 0
    assert b"LATER DIAGNOSTIC" in collected


def test_a_never_drained_stderr_pipe_never_changes_the_hook_exit_code(tmp_path, hook):
    """With stderr a full pipe nobody reads, the hook exits 0 and prints the context."""
    import fcntl

    drive = tmp_path / "drive.py"
    drive.write_text(
        "import importlib.util\n"
        "import sys\n"
        "spec = importlib.util.spec_from_file_location('memory_recall_hook', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "module._recall_program = lambda: sys.argv[2]\n"
        "sys.exit(module.main())\n",
        encoding="utf-8",
    )
    (tmp_path / "reader.err").write_text(NOTICE + "\n", encoding="utf-8")
    r, w = os.pipe()
    # A full pipe that is never drained makes every stderr write fail; the hook must not fail on it.
    flags = fcntl.fcntl(w, fcntl.F_GETFL)
    fcntl.fcntl(w, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    env = dict(os.environ)
    # The driver is a fresh process, so TMPDIR (not the patched gettempdir) picks its temp folder.
    env["TMPDIR"] = str(tmp_path / "tmp")
    try:
        while True:
            try:
                os.write(w, b"x" * 4096)
            except BlockingIOError:
                break
        proc = subprocess.run(
            [sys.executable, str(drive), str(HOOK), str(tmp_path / "reader.sh")],
            input=json.dumps({"prompt": "alpha", "session_id": "s-pipe"}),
            text=True,
            stdout=subprocess.PIPE,
            stderr=w,
            env=env,
            timeout=60,
        )
    finally:
        os.close(w)
        os.close(r)
    assert proc.returncode == 0
    assert proc.stdout == "CONTEXT\n"


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full (Linux)")
def test_a_full_disk_on_stderr_never_changes_the_hook_exit_code(tmp_path, hook):
    """With stderr on a device that refuses every write, the hook exits 0."""
    drive = tmp_path / "drive.py"
    drive.write_text(
        "import importlib.util\n"
        "import sys\n"
        "spec = importlib.util.spec_from_file_location('memory_recall_hook', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "module._recall_program = lambda: sys.argv[2]\n"
        "sys.exit(module.main())\n",
        encoding="utf-8",
    )
    (tmp_path / "reader.err").write_text(NOTICE + "\n", encoding="utf-8")
    env = dict(os.environ)
    # The driver is a fresh process, so TMPDIR (not the patched gettempdir) picks its temp folder.
    env["TMPDIR"] = str(tmp_path / "tmp")
    # /dev/full fails every write with ENOSPC, the same failure a full disk gives stderr.
    with open("/dev/full", "wb") as full:
        proc = subprocess.run(
            [sys.executable, str(drive), str(HOOK), str(tmp_path / "reader.sh")],
            input=json.dumps({"prompt": "alpha", "session_id": "s-full"}),
            text=True,
            stdout=subprocess.PIPE,
            stderr=full,
            env=env,
            timeout=60,
        )
    assert proc.returncode == 0
    assert proc.stdout == "CONTEXT\n"
