"""A 1.x read command meeting a 2.x store says so once on stderr only.

Pinned here: the notice text, its single-line and stderr-only shape, the
upgrade instruction each read command names, that stdout and the exit code
stay exactly what a 1.x store produces, that a store the reader cannot
classify stays silent, and that the notice cannot forge terminal output.
Writers are covered by the refuse tests, not this file.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from memforge.cli import agents_md_gen, audit, cluster_suggest, dedup, detect, index_gen, lint, query, recall as recall_cli, validate
from memforge.cli import audit_deep
from tests.terminal_support import hostile_name

MARK = "is a MemForge 2.x store"
UPGRADE = "pip install --upgrade ildan-memforge"

V2 = 'spec_version: "2.0.0"\n'
V1 = 'spec_version: "1.0.0"\n'


def _make_store(root: Path, config: str | None) -> Path:
    root.mkdir(parents=True)
    (root / "mem-alpha.md").write_text(
        "---\nname: mem-alpha\ndescription: alpha approach builds on postgres\n"
        "type: project\nuid: mem-alpha\nstatus: active\nsensitivity: public\n"
        "---\n\nbody about alpha\n",
        encoding="utf-8",
    )
    if config is not None:
        folder = root / ".memforge"
        folder.mkdir()
        (folder / "config.yaml").write_text(config, encoding="utf-8")
    return root


def _norm(text: str, root: Path) -> str:
    # The resolve variant first, or the resolved form inside the literal form would survive.
    forms = []
    for candidate in (root.resolve(), root):
        plain = str(candidate)
        for form in (plain, plain.replace("\\", "\\\\")):
            if form not in forms:
                forms.append(form)
    for form in forms:
        text = text.replace(form, "<R>")
    return text


def _run_case(case_runner, tmp_path, label, config, monkeypatch, capsys) -> tuple[int, str, str]:
    root = tmp_path / label
    store = _make_store(root / "store", config)
    rc = case_runner(store, root, monkeypatch)
    cap = capsys.readouterr()
    return rc, _norm(cap.out, root), _norm(cap.err, root)


def _recall(store: Path, tmp: Path, monkeypatch) -> int:
    return recall_cli.main(["--path", str(store), "--format", "json", "alpha"])


def _index_check(store: Path, tmp: Path, monkeypatch) -> int:
    monkeypatch.setattr(sys, "argv", ["memory-index-gen", "--check", "--path", str(store)])
    return index_gen.main()


def _index_print(store: Path, tmp: Path, monkeypatch) -> int:
    monkeypatch.setattr(sys, "argv", ["memory-index-gen", "--print", "--path", str(store)])
    return index_gen.main()


def _query(store: Path, tmp: Path, monkeypatch) -> int:
    monkeypatch.setattr(sys, "argv", ["memory-query", "--path", str(store)])
    return query.main()


def _lint(store: Path, tmp: Path, monkeypatch) -> int:
    return lint.main(["--path", str(store)])


def _validate(store: Path, tmp: Path, monkeypatch) -> int:
    return validate.main(["--path", str(store)])


def _audit_deep(store: Path, tmp: Path, monkeypatch) -> int:
    monkeypatch.setattr(sys, "argv", ["memory-audit-deep", "--path", str(store)])
    return audit_deep.main()


def _cluster_suggest(store: Path, tmp: Path, monkeypatch) -> int:
    monkeypatch.setattr(sys, "argv", ["memory-cluster-suggest", "--path", str(store)])
    return cluster_suggest.main()


def _dedup(store: Path, tmp: Path, monkeypatch) -> int:
    monkeypatch.setattr(sys, "argv", ["memory-dedup", "--path", str(store), "--dispatcher", "not-a-local-dispatcher"])
    return dedup.main()


def _detect(store: Path, tmp: Path, monkeypatch) -> int:
    return detect.main(["--path", str(store), "--no-lessons", "--dry-run", "--queue", str(tmp / "queue.json")])


def _audit(store: Path, tmp: Path, monkeypatch) -> int:
    return audit.main(["--path", str(store)])


CASES = [
    ("memory-recall", _recall),
    ("memory-index-gen-check", _index_check),
    ("memory-index-gen-print", _index_print),
    ("memory-query", _query),
    ("memory-lint", _lint),
    ("memory-validate", _validate),
    ("memory-audit-deep", _audit_deep),
    ("memory-cluster-suggest", _cluster_suggest),
    ("memory-dedup", _dedup),
    ("memforge-detect", _detect),
    ("memory-audit", _audit),
]


@pytest.mark.parametrize("label,runner", CASES, ids=[label for label, _ in CASES])
def test_a_read_command_names_the_upgrade_on_stderr(tmp_path, monkeypatch, capsys, label, runner):
    new = _run_case(runner, tmp_path, "new", V2, monkeypatch, capsys)
    old = _run_case(runner, tmp_path, "old", V1, monkeypatch, capsys)

    assert new[0] == old[0]
    assert new[1] == old[1]
    assert MARK in new[2]
    assert MARK not in old[2]
    assert new[2].count(MARK) == 1
    lines = new[2].splitlines(keepends=True)
    kept = [line for line in lines if MARK not in line]
    assert len(lines) == len(kept) + 1
    assert "".join(kept) == old[2]
    if label != "memory-audit":
        assert UPGRADE in new[2]
    else:
        # memory-audit printed its own line before the shared notice existed; a regression guard.
        assert "Upgrade MemForge" in new[2]


def test_recall_answers_the_same_on_a_2x_store(tmp_path, capsys):
    new_store = _make_store(tmp_path / "new" / "store", V2)
    old_store = _make_store(tmp_path / "old" / "store", V1)
    assert recall_cli.main(["--path", str(new_store), "--format", "json", "alpha"]) == 0
    new_out = capsys.readouterr().out
    assert recall_cli.main(["--path", str(old_store), "--format", "json", "alpha"]) == 0
    old_out = capsys.readouterr().out

    assert new_out != "" and "mem-alpha" in new_out
    assert _norm(new_out, tmp_path / "new") == _norm(old_out, tmp_path / "old")


def test_recall_prints_the_notice_in_a_real_process_on_stderr_only(tmp_path):
    src = str(Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["PYTHONPATH"] = src + os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else src
    env["PYTHONIOENCODING"] = "utf-8"

    def run(root: Path):
        store = _make_store(root / "store", V2 if root.name == "new" else V1)
        return subprocess.run(
            [sys.executable, "-m", "memforge.cli.recall", "--path", str(store), "--format", "json", "alpha"],
            capture_output=True, text=True, env=env, cwd=tmp_path,
        )

    new = run(tmp_path / "new")
    old = run(tmp_path / "old")

    assert new.returncode == 0 and old.returncode == 0
    assert MARK in new.stderr
    assert MARK not in new.stdout
    assert "mem-alpha" in new.stdout
    assert _norm(new.stdout, tmp_path / "new") == _norm(old.stdout, tmp_path / "old")
    assert MARK not in old.stderr


def test_recall_on_a_store_with_2x_keys_still_exits_zero_and_says_so(tmp_path, capsys):
    store = _make_store(tmp_path / "store", V2)
    (store / "mem-beta.md").write_text(
        "---\nx-memforge-name: mem-beta\ndescription: beta approach builds on redis\n"
        "type: project\nx-memforge-uid: mem-beta\nstatus: active\nsensitivity: public\n"
        "---\n\nbody about beta\n",
        encoding="utf-8",
    )

    rc = recall_cli.main(["--path", str(store), "--format", "json", "beta"])
    cap = capsys.readouterr()

    assert rc == 0
    assert MARK in cap.err
    assert cap.err.count(MARK) == 1


def test_recall_rebuild_without_a_query_prints_the_notice_and_a_bare_call_does_not(tmp_path, capsys):
    store = _make_store(tmp_path / "store", V2)

    assert recall_cli.main(["--path", str(store), "--rebuild"]) == 0
    assert MARK in capsys.readouterr().err
    assert recall_cli.main(["--path", str(store)]) == 0
    assert capsys.readouterr().err == ""


def test_validate_of_a_named_file_names_the_upgrade(tmp_path, capsys):
    """A file given on the command line is judged by the store that holds it."""
    new = _make_store(tmp_path / "new" / "store", V2)
    old = _make_store(tmp_path / "old" / "store", V1)

    new_rc = validate.main([str(new / "mem-alpha.md")])
    new_err = capsys.readouterr().err
    old_rc = validate.main([str(old / "mem-alpha.md")])
    old_err = capsys.readouterr().err

    assert new_rc == old_rc
    assert new_err.count(MARK) == 1
    assert MARK not in old_err


@pytest.mark.parametrize("config", [None, V1, 'spec_version: "0.4.0"\n', "spec_version: [\n", 'spec_version: "not a version"\n'])
def test_a_1x_store_prints_no_notice(tmp_path, monkeypatch, capsys, config):
    rc, out, err = _run_case(_recall, tmp_path, "store", config, monkeypatch, capsys)

    assert rc == 0
    assert "mem-alpha" in out
    assert MARK not in err


def test_notice_if_2_x_prints_one_line_per_distinct_store(tmp_path, capsys):
    from memforge.store_version import notice_if_2_x

    a = _make_store(tmp_path / "a", V2)
    b = _make_store(tmp_path / "b", V2)
    _make_store(tmp_path / "c", V1)

    notice_if_2_x([a, a, b, tmp_path / "c"], "tool-x")
    err = capsys.readouterr().err

    lines = err.splitlines()
    assert len(lines) == 2
    assert any(str(a) in line for line in lines)
    assert any(str(b) in line for line in lines)
    assert all(line.startswith("tool-x: ") for line in lines)
    assert capsys.readouterr().out == ""

    (a / "sub").mkdir()
    notice_if_2_x([a / "sub"], "tool-x")
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_notice_if_2_x_never_raises(tmp_path):
    from memforge.store_version import notice_if_2_x

    assert notice_if_2_x([None, 5, object()], "tool-x") is None
    assert notice_if_2_x([tmp_path / "missing"], "tool-x") is None
    assert notice_if_2_x([], "tool-x") is None


def test_the_notice_cannot_forge_terminal_output(tmp_path, capsys):
    from memforge.store_version import READ_NOTICE_MARK, notice_if_2_x

    try:
        store = _make_store(tmp_path / hostile_name("st\x1b[31mre"), V2)
    except OSError:
        pytest.skip("this platform refuses the hostile folder name")

    notice_if_2_x([store], "tool-x")
    captured = capsys.readouterr()

    assert "\x1b" not in captured.err
    assert READ_NOTICE_MARK in captured.err


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path.resolve() / "home"
    (home / ".claude" / "global-memory").mkdir(parents=True)
    (home / ".claude" / "global-memory" / "a.md").write_text(
        "---\nname: A\ndescription: store rule\ntype: feedback\nsensitivity: public\n---\nbody\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("MEMFORGE_MEMORY_PATH", raising=False)
    return home


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path.resolve() / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "CLAUDE.md").write_text("REPO-RULE-LINE\n", encoding="utf-8")
    return repo


def test_agents_md_gen_names_the_upgrade_and_writes_the_same_file(home, repo, tmp_path, monkeypatch, capsys):
    store = _make_store(tmp_path / "store", V1)
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))

    monkeypatch.setattr(sys, "argv", ["agents-md-gen", "--cwd", str(repo)])
    assert agents_md_gen.main() == 0
    first_text = (repo / "AGENTS.md").read_text(encoding="utf-8")
    first_err = capsys.readouterr().err

    (store / ".memforge" / "config.yaml").write_text(V2, encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["agents-md-gen", "--cwd", str(repo)])
    assert agents_md_gen.main() == 0
    second_text = (repo / "AGENTS.md").read_text(encoding="utf-8")
    second_err = capsys.readouterr().err

    def norm(text: str) -> str:
        return text.replace(str(store.resolve()), "<S>").replace(str(store), "<S>")

    assert norm(first_text) == norm(second_text)
    assert MARK not in first_err
    assert second_err.count(MARK) == 1


def _subprocess_env() -> dict:
    # Same PYTHONPATH setup as the real-process test above, so the child imports this checkout.
    src = str(Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["PYTHONPATH"] = src + os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else src
    env["PYTHONIOENCODING"] = "utf-8"
    return env


@pytest.mark.skipif(os.name == "nt", reason="closing a standard stream is POSIX only")
@pytest.mark.parametrize("config", [V2, V1], ids=["2x", "1x"])
def test_a_closed_stderr_pipe_never_changes_recall_exit_code(tmp_path, config):
    """Recall exits 0 with the stderr consumer gone, on a 2.x and on a 1.x store."""
    store = _make_store(tmp_path / "store", config)
    env = _subprocess_env()
    r, w = os.pipe()
    os.close(r)

    done = subprocess.run(
        [sys.executable, "-m", "memforge.cli.recall", "--path", str(store), "--format", "json", "alpha"],
        stdout=subprocess.PIPE, stderr=w, text=True, env=env, cwd=tmp_path,
    )
    os.close(w)

    assert done.returncode == 0
    assert "mem-alpha" in done.stdout


@pytest.mark.skipif(os.name == "nt", reason="closing a standard stream is POSIX only")
def test_a_closed_stderr_descriptor_keeps_the_notice_off_stdout(tmp_path):
    """With descriptor 2 closed, stdout is what a 1.x store gives and carries no notice."""
    env = _subprocess_env()

    def run(root: Path, config: str):
        # Through the shell so descriptor 2 is closed before the interpreter even starts.
        store = _make_store(root / "store", config)
        return subprocess.run(
            ["/bin/sh", "-c", 'exec 2>&-; exec "$0" -m memforge.cli.recall --path "$1" --format json alpha', sys.executable, str(store)],
            stdout=subprocess.PIPE, text=True, env=env, cwd=tmp_path,
        ), store

    new, new_store = run(tmp_path / "new", V2)
    old, old_store = run(tmp_path / "old", V1)

    assert new.returncode == 0 and old.returncode == 0
    assert "mem-alpha" in new.stdout and "mem-alpha" in old.stdout
    assert MARK not in new.stdout
    assert _norm(new.stdout, new_store) == _norm(old.stdout, old_store)


@pytest.mark.skipif(os.name == "nt", reason="closing a standard stream is POSIX only")
# memory-validate is left out: it writes its own result line to stderr, so with the consumer gone it fails on a 1.x store too, and the notice silencing stderr only spares it.
@pytest.mark.parametrize(
    "label,module",
    [("memory-query", "memforge.cli.query"), ("memory-lint", "memforge.cli.lint")],
    ids=["memory-query", "memory-lint"],
)
def test_a_closed_stderr_pipe_never_changes_the_exit_code_of_the_other_readers(tmp_path, label, module):
    """The notice leaves the exit code of query and lint as a 1.x store gives it."""
    env = _subprocess_env()
    r, w = os.pipe()
    os.close(r)

    new_store = _make_store(tmp_path / "new" / "store", V2)
    new = subprocess.run(
        [sys.executable, "-m", module, "--path", str(new_store)],
        stdout=subprocess.PIPE, stderr=w, text=True, env=env, cwd=tmp_path,
    )
    old_store = _make_store(tmp_path / "old" / "store", V1)
    old = subprocess.run(
        [sys.executable, "-m", module, "--path", str(old_store)],
        stdout=subprocess.PIPE, stderr=w, text=True, env=env, cwd=tmp_path,
    )
    os.close(w)

    # These readers may exit nonzero for their own reasons; the notice must not change that.
    assert new.returncode == old.returncode


@pytest.mark.skipif(os.name == "nt", reason="closing a standard stream is POSIX only")
def test_a_notice_written_after_descriptor_2_is_closed_does_not_change_the_exit_code(tmp_path):
    """Closing descriptor 2 mid-run, then printing a notice, still exits 0."""
    store = _make_store(tmp_path / "store", V2)
    drive = tmp_path / "drive.py"
    drive.write_text(
        "import os, sys\n"
        "from memforge.store_version import notice_if_2_x\n"
        "os.close(2)\n"
        "notice_if_2_x([sys.argv[1]], \"tool-x\")\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [sys.executable, str(drive), str(store)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        env=_subprocess_env(), cwd=tmp_path,
    )

    assert proc.returncode == 0
    assert proc.stdout == ""


@pytest.mark.skipif(os.name == "nt", reason="a non-blocking pipe is POSIX only")
def test_a_full_nonblocking_stderr_pipe_does_not_silence_later_stderr(tmp_path):
    """A notice that meets a briefly full pipe leaves stderr working for later output."""
    import fcntl

    store = _make_store(tmp_path / "store", V2)
    drive = tmp_path / "drive.py"
    drive.write_text(
        "import sys\n"
        "from memforge.store_version import notice_if_2_x\n"
        "notice_if_2_x([sys.argv[1]], \"tool-x\")\n"
        "sys.stdout.write(\"ready\\n\")\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        "sys.stderr.write(\"LATER DIAGNOSTIC\\n\")\n"
        "sys.stderr.flush()\n",
        encoding="utf-8",
    )

    r, w = os.pipe()
    # A full pipe makes the notice write fail; the consumer must still get later stderr.
    flags = fcntl.fcntl(w, fcntl.F_GETFL)
    fcntl.fcntl(w, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    try:
        while True:
            try:
                os.write(w, b"x" * 4096)
            except BlockingIOError:
                break
        proc = subprocess.Popen(
            [sys.executable, str(drive), str(store)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=w, text=True,
            env=_subprocess_env(), cwd=tmp_path,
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


@pytest.mark.skipif(os.name == "nt", reason="a non-blocking pipe is POSIX only")
@pytest.mark.parametrize("config", [V2, V1], ids=["2x", "1x"])
def test_a_never_drained_stderr_pipe_never_changes_recall_exit_code(tmp_path, config):
    """With stderr a full pipe nobody reads, recall still exits 0 and prints its result."""
    import fcntl

    store = _make_store(tmp_path / "store", config)
    r, w = os.pipe()
    # A full pipe that is never drained makes every stderr write fail; recall must not fail on it.
    flags = fcntl.fcntl(w, fcntl.F_GETFL)
    fcntl.fcntl(w, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    try:
        while True:
            try:
                os.write(w, b"x" * 4096)
            except BlockingIOError:
                break
        done = subprocess.run(
            [sys.executable, "-m", "memforge.cli.recall", "--path", str(store), "--format", "json", "alpha"],
            stdout=subprocess.PIPE, stderr=w, text=True, env=_subprocess_env(), cwd=tmp_path, timeout=60,
        )
    finally:
        os.close(w)
        os.close(r)

    assert done.returncode == 0
    assert "mem-alpha" in done.stdout


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full (Linux)")
@pytest.mark.parametrize("config", [V2, V1], ids=["2x", "1x"])
def test_a_full_disk_on_stderr_never_changes_recall_exit_code(tmp_path, config):
    """With stderr on a device that refuses every write, recall still exits 0."""
    store = _make_store(tmp_path / "store", config)
    # /dev/full fails every write with ENOSPC, the same failure a full disk gives stderr.
    with open("/dev/full", "wb") as full:
        done = subprocess.run(
            [sys.executable, "-m", "memforge.cli.recall", "--path", str(store), "--format", "json", "alpha"],
            stdout=subprocess.PIPE, stderr=full, text=True, env=_subprocess_env(), cwd=tmp_path, timeout=60,
        )

    assert done.returncode == 0
    assert "mem-alpha" in done.stdout
