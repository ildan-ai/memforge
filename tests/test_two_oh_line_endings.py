"""Tests that the 2.0 writers produce LF line endings even under a simulation
of the Windows C runtime (where text-mode os.open and os.fdopen translate LF to
CRLF).  These tests must FAIL on the current source and pass once the writers
are fixed.
"""

from __future__ import annotations

import os
import shutil
import threading

import pytest

from memforge.bundle_build import _write_inside
from memforge.cli import _dispatch, index_gen, resolve
from memforge.cli import okf_project
from memforge.discovery import write_text_inside
from memforge.bundle_migrate import folder_format
from tests._two_oh import make_pair
from tests._migrate_lab import git_lab  # noqa: F401  (a pytest fixture)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def windows_open(monkeypatch, tmp_path):
    """Simulate the Windows C runtime for os.open/os.write.

    When os.O_BINARY is absent from flags, os.write translates LF -> CRLF.
    """
    had_bit = hasattr(os, "O_BINARY")
    bit = os.O_BINARY if had_bit else 0x40000000
    monkeypatch.setattr(os, "O_BINARY", bit, raising=False)

    real_open = os.open
    real_write = os.write

    text_fds: set[int] = set()

    def fake_open(path, flags, mode=0o777, *, dir_fd=None):
        effective_flags = flags
        if not had_bit:
            effective_flags = flags & ~bit
        open_kwargs = {}
        if dir_fd is not None:
            open_kwargs["dir_fd"] = dir_fd
        fd = real_open(path, effective_flags, mode, **open_kwargs)
        if flags & bit == 0:
            text_fds.add(fd)
        else:
            text_fds.discard(fd)
        return fd

    def fake_write(fd, data):
        if fd in text_fds and not had_bit:
            translated = bytes(data).replace(b"\n", b"\r\n")
            view = memoryview(translated)
            while view:
                n = real_write(fd, view)
                view = view[n:]
            return len(data)
        return real_write(fd, data)

    def fake_close(fd):
        text_fds.discard(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", fake_open)
    monkeypatch.setattr(os, "write", fake_write)
    real_close = os.close
    monkeypatch.setattr(os, "close", fake_close)

    # Keep os.supports_dir_fd happy on POSIX: add fake_open to the set.
    if real_open in os.supports_dir_fd:
        monkeypatch.setattr(
            os, "supports_dir_fd", set(os.supports_dir_fd) | {fake_open}
        )


@pytest.fixture
def windows_fdopen(monkeypatch):
    """Simulate Windows os.fdopen text-mode newline translation."""
    real_fdopen = os.fdopen

    def fake_fdopen(fd, mode, *args, **kwargs):
        if "b" not in mode and ("w" in mode or "a" in mode) and kwargs.get("newline") is None:
            kwargs["newline"] = "\r\n"
        return real_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", fake_fdopen)


# ---------------------------------------------------------------------------
# Positive controls: the simulations actually translate
# ---------------------------------------------------------------------------


def test_the_open_simulation_is_live(windows_open, tmp_path):
    """Prove the os.open/os.write simulation translates LF to CRLF."""
    p = tmp_path / "p"
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT)
    os.write(fd, b"a\n")
    os.close(fd)
    assert p.read_bytes() == b"a\r\n"

    # With O_BINARY, no translation.
    p2 = tmp_path / "p2"
    fd2 = os.open(str(p2), os.O_WRONLY | os.O_CREAT | os.O_BINARY)
    os.write(fd2, b"a\n")
    os.close(fd2)
    assert p2.read_bytes() == b"a\n"


def test_the_fdopen_simulation_is_live(windows_fdopen, tmp_path):
    """Prove the os.fdopen simulation translates LF to CRLF in text mode."""
    p = tmp_path / "p"
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("a\n")
    assert p.read_bytes() == b"a\r\n"


# ---------------------------------------------------------------------------
# _write_inside (bundle_build)
# ---------------------------------------------------------------------------


def test_build_write_leaves_lf_with_dir_fd(windows_open, tmp_path):
    """_write_inside via dir_fd must not translate LF to CRLF."""
    _write_inside(tmp_path, "sub/a.md", "---\nname: x\n---\nbody\n")
    data = (tmp_path / "sub" / "a.md").read_bytes()
    assert data == b"---\nname: x\n---\nbody\n"
    assert b"\r" not in data


def test_build_write_leaves_lf_in_the_fallback_branch(windows_open, tmp_path, monkeypatch):
    """Same as above but via the no-dir_fd fallback."""
    monkeypatch.setattr(os, "supports_dir_fd", set())
    _write_inside(tmp_path, "sub/a.md", "---\nname: x\n---\nbody\n")
    data = (tmp_path / "sub" / "a.md").read_bytes()
    assert data == b"---\nname: x\n---\nbody\n"
    assert b"\r" not in data


# ---------------------------------------------------------------------------
# write_text_inside (discovery)
# ---------------------------------------------------------------------------


def test_write_text_inside_writes_lf_in_a_2_0_folder(windows_fdopen, tmp_path):
    """write_text_inside must keep LF in a 2.0 folder."""
    memforge_dir = tmp_path / ".memforge"
    memforge_dir.mkdir()
    (memforge_dir / "config.yaml").write_bytes(b'spec_version: "2.0.0"\n')
    write_text_inside(tmp_path, tmp_path / "x.md", "a\nb\n")
    assert (tmp_path / "x.md").read_bytes() == b"a\nb\n"


def test_write_text_inside_keeps_the_platform_newline_in_a_1x_folder(windows_fdopen, tmp_path):
    """write_text_inside in a 1.x folder should still use platform newlines (CRLF)."""
    write_text_inside(tmp_path, tmp_path / "x.md", "a\nb\n")
    assert (tmp_path / "x.md").read_bytes() == b"a\r\nb\r\n"


def test_write_text_inside_with_a_broken_config_does_not_raise(windows_fdopen, tmp_path, capsys):
    """A broken config.yaml must not raise; 1.x behavior (CRLF) applies."""
    memforge_dir = tmp_path / ".memforge"
    memforge_dir.mkdir()
    (memforge_dir / "config.yaml").write_bytes(b"spec_version: [\n")
    # Should not raise.
    write_text_inside(tmp_path, tmp_path / "x.md", "a\nb\n")
    assert (tmp_path / "x.md").read_bytes() == b"a\r\nb\r\n"
    assert capsys.readouterr().err == ""


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_write_text_inside_does_not_block_on_a_pipe_config(windows_fdopen, tmp_path):
    """A named pipe planted as config.yaml is not read: the write finishes with the platform newline."""
    memforge_dir = tmp_path / ".memforge"
    memforge_dir.mkdir()
    pipe = memforge_dir / "config.yaml"
    os.mkfifo(pipe)
    worker = threading.Thread(
        target=write_text_inside, args=(tmp_path, tmp_path / "x.md", "a\nb\n"), daemon=True
    )
    worker.start()
    worker.join(10)
    stuck = worker.is_alive()
    if stuck:
        # Release a reader blocked in open() so the thread can end.
        try:
            os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        worker.join(5)
    assert not stuck, "write_text_inside blocked on a named pipe at .memforge/config.yaml"
    assert (tmp_path / "x.md").read_bytes() == b"a\r\nb\r\n"


def test_index_gen_writes_memory_md_with_lf_in_a_2_0_folder(windows_fdopen, tmp_path, capsys):
    """memory-index-gen writes MEMORY.md through write_text_inside; in a 2.0 folder it ends every line in LF."""
    two = make_pair(tmp_path).two
    assert index_gen.process(two, "write") == 0
    capsys.readouterr()
    data = (two / "MEMORY.md").read_bytes()
    assert data.count(b"\n") > 3
    assert b"\r" not in data


# ---------------------------------------------------------------------------
# okf_project
# ---------------------------------------------------------------------------


def test_okf_project_rewrites_with_lf(windows_fdopen, tmp_path, capsys):
    """okf_project must rewrite a drifted file without adding CR."""
    pair = make_pair(tmp_path)
    intact = (pair.two / "detail_c.md").read_bytes()
    # Introduce a drift in detail_c.md.
    data = (pair.two / "detail_c.md").read_bytes()
    assert data.count(b"\nstatus: stable\n") == 1
    (pair.two / "detail_c.md").write_bytes(
        data.replace(b"\nstatus: stable\n", b"\nstatus: deprecated\n")
    )
    capsys.readouterr()
    assert okf_project.main([str(pair.two)]) == 0
    out = capsys.readouterr().out
    assert "1 rewritten" in out
    assert (pair.two / "detail_c.md").read_bytes() == intact
    assert b"\r" not in (pair.two / "detail_c.md").read_bytes()


# ---------------------------------------------------------------------------
# End-to-end: migrate a store and verify the product
# ---------------------------------------------------------------------------


def _seed_competing(repo):
    """A committed 1.x store with a competing topic, index generated."""
    from tests._migrate_lab import _write, memory_text, run_git, seed_store

    store = seed_store(repo)
    _write(
        store,
        "gamma.md",
        memory_text(
            "Gamma", "mem-gamma-004", "Gamma rule", "Use gamma.",
            extra="decision_topic: gt\n",
        ),
    )
    _write(
        store,
        "delta.md",
        memory_text(
            "Delta", "mem-delta-005", "Delta rule", "Use delta.",
            extra="decision_topic: gt\n",
        ),
    )
    assert index_gen.process(store, "write") == 0
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "add competing")
    assert folder_format(store) == "1.x"
    return store


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_migrate_to_2_0_writes_lf_and_the_product_reads_it_back(
    git_lab, windows_open, windows_fdopen, capsys, tmp_path
):
    """The full resolve→migrate path must produce LF-only .md files under simulation."""
    store = _seed_competing(git_lab)
    capsys.readouterr()

    rc = resolve.main(["gt", "--memory-root", str(store), "--winner-uid", "mem-gamma-004"])
    assert rc == 0
    capsys.readouterr()

    assert folder_format(store) == "2.0"

    # Every .md file under the store (excluding .git) must be LF-only.
    # MEMORY.md predates the migration (the 1.x generator wrote it) and the migration leaves it as it was.
    checked = 0
    for p in store.rglob("*.md"):
        if ".git" in p.relative_to(store).parts or p.name == "MEMORY.md":
            continue
        assert b"\r" not in p.read_bytes(), f"{p} contains CR"
        checked += 1
    assert checked >= 5, f"only checked {checked} .md files"

    # okf-check passes.
    assert _dispatch.main(["okf-check", str(store)]) == 0

    # Export to own-tools preserves LF.
    shared = tmp_path / "shared"
    argv = [
        "export", "--okf", "--tier", "internal", "--to-own-tools",
        "--path", str(store), "--to", str(shared),
    ]
    assert _dispatch.main(argv) == 0
    out = capsys.readouterr().out
    assert "exported 4 of" in out