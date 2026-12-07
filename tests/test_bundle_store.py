"""Tests for memforge.bundle_store: write_lock and committed_frontmatter.

write_lock tests use OS-level file locking (POSIX flock).  committed_frontmatter
tests use a real git repository, following the pattern from
test_concurrency_audit_git_lookup.py.
"""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from memforge import bundle_store
from memforge.bundle_store import committed_frontmatter, write_lock

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("git") is None,
    reason="write_lock tests use POSIX flock; committed_frontmatter needs git",
)

GIT = shutil.which("git") or "git"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [GIT, "-C", str(repo), *args],
        capture_output=True, text=True, check=True, timeout=60,
    ).stdout


# =========================================================================
# write_lock
# =========================================================================


def test_write_lock_creates_lock_file(tmp_path: Path) -> None:
    lock_path = tmp_path / ".memforge" / "write.lock"
    with write_lock(tmp_path):
        assert lock_path.exists()
        assert lock_path.is_file()


def _holder(
    folder: Path, ready: multiprocessing.Event, release: multiprocessing.Event
) -> None:
    """Acquire the write lock, signal readiness, then wait for release."""
    from memforge.bundle_store import write_lock

    with write_lock(folder):
        ready.set()
        release.wait()


@pytest.mark.skipif(os.name == "nt", reason="POSIX flock only")
def test_write_lock_is_exclusive(tmp_path: Path) -> None:
    """A second process cannot acquire the lock while the first holds it.

    Uses an OS-level non-blocking flock probe on the lock file, so the test
    has no timing window at all — the child proves it holds an exclusive OS
    lock, and after the child exits the parent proves the lock is free.
    """
    import multiprocessing as mp
    import fcntl

    ready = mp.Event()
    release = mp.Event()
    p = mp.Process(target=_holder, args=(tmp_path, ready, release))
    p.start()

    lock_path = tmp_path / ".memforge" / "write.lock"

    try:
        # Wait until the child holds the lock.
        assert ready.wait(timeout=30), "child never acquired the lock"

        # Probe the lock file — the child must hold an exclusive OS lock.
        fd = os.open(lock_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

        # Let the child release the lock.
        release.set()
        p.join(timeout=30)
        assert p.exitcode == 0

        # After the child exits, the non-blocking exclusive lock must succeed.
        fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    except BaseException:
        release.set()
        p.join(timeout=30)
        raise


def test_dot_memforge_symlink_refused(tmp_path: Path) -> None:
    dot = tmp_path / ".memforge"
    fake = tmp_path / "fake_dot"
    fake.mkdir()
    dot.symlink_to(fake, target_is_directory=True)
    with pytest.raises(OSError, match="symbolic link"):
        with write_lock(tmp_path):
            pass


def test_write_lock_symlink_refused(tmp_path: Path) -> None:
    dot = tmp_path / ".memforge"
    dot.mkdir()
    lock_path = dot / "write.lock"
    fake = tmp_path / "fake_lock"
    fake.write_text("")
    lock_path.symlink_to(fake)
    with pytest.raises(OSError, match="symbolic link"):
        with write_lock(tmp_path):
            pass


def test_lock_file_symlink_race_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A symlink that appears after the up-front _is_symlink check must be
    refused at open time (O_NOFOLLOW or fstat)."""
    import platform
    if platform.system() == "Windows":
        pytest.skip("symlink test does not apply on Windows")

    dot = tmp_path / ".memforge"
    dot.mkdir()
    lock_path = dot / "write.lock"
    target = tmp_path / "target"
    target.write_text("innocent", encoding="utf-8")

    # Monkeypatch the pre-check helper so the symlink is not caught early.
    monkeypatch.setattr(bundle_store, "_is_symlink", lambda _: False)

    # Place the symlink after the module's pre-check would have looked.
    lock_path.symlink_to(target)

    with pytest.raises(OSError):
        with write_lock(tmp_path):
            pass

    # The target file must be untouched.
    assert target.read_text(encoding="utf-8") == "innocent"


def test_dot_memforge_symlink_race_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A .memforge symlink that replaces the real directory after the
    pre-check is caught by the O_DIRECTORY | O_NOFOLLOW open."""
    import platform
    if platform.system() == "Windows":
        pytest.skip("O_DIRECTORY test does not apply on Windows")
    if not hasattr(os, "O_DIRECTORY") or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("O_DIRECTORY/O_NOFOLLOW not available")

    # Monkeypatch the pre-check helpers so they pass.
    monkeypatch.setattr(bundle_store, "_is_symlink", lambda _: False)
    monkeypatch.setattr(bundle_store, "_is_dir", lambda _: True)

    dot = tmp_path / ".memforge"
    fake_target = tmp_path / "target"
    fake_target.mkdir()
    dot.mkdir(exist_ok=True)
    # Replace dot with a symlink to target just as we would open it.
    dot.rmdir()
    dot.symlink_to(fake_target, target_is_directory=True)

    with pytest.raises(OSError):
        with write_lock(tmp_path):
            pass

    # Nothing should be created in the fake target.
    assert not (fake_target / "write.lock").exists()


def test_write_lock_fail_open_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A lock error raises OSError and the body never runs."""
    import fcntl

    def _bad_flock(fd, op):
        raise OSError("Test lock failure")

    monkeypatch.setattr(fcntl, "flock", _bad_flock)
    body_ran = False
    with pytest.raises(OSError):
        with write_lock(tmp_path):
            body_ran = True
    assert not body_ran, "the body of write_lock ran despite the lock error"


# ---------------------------------------------------------------------------
# first-use create race
# ---------------------------------------------------------------------------


def _install_open(monkeypatch: pytest.MonkeyPatch, fake) -> None:
    """Replace os.open with *fake* and keep it eligible for the dir_fd branch."""
    monkeypatch.setattr(os, "open", fake)
    monkeypatch.setattr(os, "supports_dir_fd", set(os.supports_dir_fd) | {fake})


@pytest.mark.skipif(os.name == "nt", reason="needs the dir_fd open branch")
def test_first_use_create_race_is_absorbed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A competing first caller that creates write.lock between this
    caller's pre-checks and its open must not break the lock open."""
    raced = {"hit": False}
    real_open = os.open

    def fake(path, flags, mode=0o777, *, dir_fd=None):
        if path == "write.lock" and dir_fd is not None and not raced["hit"]:
            # The competitor wins the race: it creates the lock file first.
            os.close(
                real_open("write.lock", os.O_RDWR | os.O_CREAT, 0o644, dir_fd=dir_fd)
            )
            raced["hit"] = True
        # A plain O_CREAT open may see ENOENT from the kernel during the
        # race; only when O_EXCL is absent does this matter.
        if (
            path == "write.lock"
            and dir_fd is not None
            and flags & os.O_CREAT
            and not flags & os.O_EXCL
        ):
            raise FileNotFoundError(
                errno.ENOENT, "No such file or directory", "write.lock"
            )
        return real_open(path, flags, mode, dir_fd=dir_fd)

    _install_open(monkeypatch, fake)
    body_ran = False
    with write_lock(tmp_path):
        body_ran = True
    assert raced["hit"], "the fake never simulated the competing creator"
    assert body_ran, "the body did not run after the race was absorbed"
    assert (tmp_path / ".memforge" / "write.lock").is_file()


@pytest.mark.skipif(os.name == "nt", reason="needs the dir_fd open branch")
def test_lock_vanishing_between_opens_is_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The lock file vanishing between the two opens inside the retry loop
    must be absorbed, not surfaced as an error."""
    vanished = {"hit": False}
    real_open = os.open

    def fake(path, flags, mode=0o777, *, dir_fd=None):
        if path == "write.lock" and dir_fd is not None and not flags & os.O_CREAT:
            if not vanished["hit"]:
                # Delete the pre-existing file so the follow-up open sees
                # the vanish window once.
                os.unlink("write.lock", dir_fd=dir_fd)
                vanished["hit"] = True
        return real_open(path, flags, mode, dir_fd=dir_fd)

    _install_open(monkeypatch, fake)
    dot = tmp_path / ".memforge"
    dot.mkdir()
    (dot / "write.lock").write_text("", encoding="utf-8")
    body_ran = False
    with write_lock(tmp_path):
        body_ran = True
    assert body_ran, "the body did not run after the vanish was retried"
    assert vanished["hit"], "the fake never simulated the vanish"
    assert (dot / "write.lock").is_file()


@pytest.mark.skipif(os.name == "nt", reason="needs the dir_fd open branch")
def test_lock_open_retry_is_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A persistent failure must stop after the bounded attempt count, not
    spin forever."""
    calls: list[int] = []
    real_open = os.open

    def fake(path, flags, mode=0o777, *, dir_fd=None):
        if path == "write.lock" and dir_fd is not None:
            if flags & os.O_EXCL:
                # The exclusive create keeps failing, so the loop never
                # makes progress.
                raise FileExistsError(errno.EEXIST, "exists", "write.lock")
            calls.append(1)
            raise FileNotFoundError(errno.ENOENT, "gone", "write.lock")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    _install_open(monkeypatch, fake)
    with pytest.raises(FileNotFoundError):
        with write_lock(tmp_path):
            pass
    assert len(calls) == bundle_store._LOCK_OPEN_ATTEMPTS, (
        f"expected {bundle_store._LOCK_OPEN_ATTEMPTS} attempts, saw {len(calls)}"
    )


@pytest.mark.skipif(os.name == "nt", reason="symlink test does not apply on Windows")
def test_dangling_lock_symlink_race_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A dangling write.lock symlink planted after the pre-check must be
    refused without creating the missing target."""
    monkeypatch.setattr(bundle_store, "_is_symlink", lambda _p: False)
    dot = tmp_path / ".memforge"
    dot.mkdir()
    (dot / "write.lock").symlink_to(tmp_path / "missing_target")
    with pytest.raises(OSError):
        with write_lock(tmp_path):
            pass
    assert not (tmp_path / "missing_target").exists()


def test_fallback_open_used_without_dir_fd_support(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without dir_fd support the pathname open branch is used, and the
    lock still opens without a directory descriptor."""
    monkeypatch.setattr(os, "supports_dir_fd", set())
    real_open = os.open
    seen_dir_fds: list[int | None] = []

    def fake(path, flags, mode=0o777, *, dir_fd=None):
        if str(path).endswith("write.lock"):
            seen_dir_fds.append(dir_fd)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", fake)
    body_ran = False
    with write_lock(tmp_path):
        body_ran = True
    assert body_ran, "the body did not run on the pathname fallback"
    assert (tmp_path / ".memforge" / "write.lock").is_file()
    assert seen_dir_fds, "the lock open was never observed"
    assert all(fd is None for fd in seen_dir_fds), (
        f"dir_fd leaked into the fallback open: {seen_dir_fds[:3]}"
    )


@pytest.mark.skipif(os.name == "nt", reason="symlink test does not apply on Windows")
def test_fallback_refuses_lock_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The pathname fallback branch must refuse a write.lock symlink, both
    via the pre-check and via O_NOFOLLOW when the pre-check is bypassed."""
    monkeypatch.setattr(os, "supports_dir_fd", set())
    dot = tmp_path / ".memforge"
    dot.mkdir()
    target = tmp_path / "target"
    target.write_text("innocent", encoding="utf-8")
    (dot / "write.lock").symlink_to(target)

    # The pre-check catches the symlink before any open happens.
    with pytest.raises(OSError, match="symbolic link"):
        with write_lock(tmp_path):
            pass

    # On platforms without O_NOFOLLOW the fallback cannot refuse at open
    # time, so the second part does not apply there.
    if not hasattr(os, "O_NOFOLLOW"):
        return

    # With the pre-check bypassed, O_NOFOLLOW at open time is the last
    # line of defence and must still refuse.
    monkeypatch.setattr(bundle_store, "_is_symlink", lambda _p: False)
    with pytest.raises(OSError):
        with write_lock(tmp_path):
            pass
    # The symlink target must be untouched.
    assert target.read_text(encoding="utf-8") == "innocent"


def test_fresh_folder_two_threads_stress(tmp_path: Path) -> None:
    """Two threads racing on a fresh folder every round must never see a
    spurious error from the first-use path."""
    errors: list[BaseException] = []
    for i in range(150):
        folder = tmp_path / f"r{i}"
        folder.mkdir()
        barrier = threading.Barrier(2)

        def run() -> None:
            try:
                barrier.wait(timeout=30)
                with write_lock(folder):
                    pass
            except BaseException as exc:  # collected, judged after the round
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
            assert not t.is_alive(), "a lock thread never finished"
    assert not errors, f"races produced errors: {errors[:3]}"


_CHILD = (
    "import sys, pathlib, time\n"
    "from memforge.bundle_store import write_lock\n"
    "ready = pathlib.Path(sys.argv[3])\n"
    "ready.write_text('', encoding='utf-8')\n"
    "go = pathlib.Path(sys.argv[2])\n"
    "deadline = time.monotonic() + 60\n"
    "while not go.exists():\n"
    "    if time.monotonic() > deadline:\n"
    "        sys.exit(3)\n"
    "with write_lock(pathlib.Path(sys.argv[1])):\n"
    "    pass\n"
)


def test_fresh_folder_two_processes_stress(tmp_path: Path) -> None:
    """Two child processes racing on a fresh folder every round must both
    acquire the lock in turn without errors."""
    # The child imports memforge, so point PYTHONPATH at the package parent.
    package_parent = str(Path(bundle_store.__file__).resolve().parents[1])
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        package_parent + os.pathsep + existing if existing else package_parent
    )
    failures: list[tuple[int, str]] = []
    for i in range(20):
        folder = tmp_path / f"p{i}"
        folder.mkdir()
        go = tmp_path / f"go{i}"
        ready_paths = [tmp_path / f"ready{n}_{i}" for n in range(2)]
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", _CHILD, str(folder), str(go), str(ready)],
                env=env,
                stderr=subprocess.PIPE,
                text=True,
            )
            for ready in ready_paths
        ]
        # Wait until both children are up before releasing them together.
        deadline = time.monotonic() + 60
        while not all(ready.exists() for ready in ready_paths):
            if time.monotonic() > deadline:
                raise AssertionError(
                    "children never signalled readiness: "
                    f"missing {[str(r) for r in ready_paths if not r.exists()]}"
                )
            time.sleep(0.01)
        # Release both children at the same moment.
        go.write_text("", encoding="utf-8")
        for p in procs:
            _out, err = p.communicate(timeout=120)
            if p.returncode != 0:
                failures.append((p.returncode, err))
    assert not failures, f"child processes failed: {failures[:3]}"


# =========================================================================
# committed_frontmatter
# =========================================================================


@pytest.fixture
def git_lab(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """A git repository with one committed memory file."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")

    store = repo / "notes" / "memory"
    store.mkdir(parents=True)

    fm_text = (
        "---\n"
        "name: Test Memory\n"
        "description: A test\n"
        "type: feedback\n"
        "x-memforge-name: Test Memory\n"
        "x-memforge-status: active\n"
        "---\n"
        "body\n"
    )
    (store / "m.md").write_text(fm_text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo, store


def test_committed_file_returns_frontmatter(git_lab: tuple[Path, Path]) -> None:
    repo, store = git_lab
    fm = committed_frontmatter(store, store / "m.md")
    assert fm is not None
    assert fm.get("name") == "Test Memory"
    assert fm.get("type") == "feedback"


def test_uncommitted_file_returns_none(git_lab: tuple[Path, Path]) -> None:
    repo, store = git_lab
    new_file = store / "new.md"
    new_file.write_text("---\nname: New\n---\nbody\n", encoding="utf-8")
    fm = committed_frontmatter(store, new_file)
    assert fm is None


def test_folder_outside_git_returns_none(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    some_file = outside / "a.md"
    some_file.write_text("---\nname: X\n---\n", encoding="utf-8")
    fm = committed_frontmatter(outside, some_file)
    assert fm is None


def test_no_frontmatter_returns_none(git_lab: tuple[Path, Path]) -> None:
    repo, store = git_lab
    no_fm = store / "bare.md"
    no_fm.write_text("just text\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add bare")
    fm = committed_frontmatter(store, no_fm)
    assert fm is None


def test_committed_symlink_returns_none(git_lab: tuple[Path, Path]) -> None:
    """A committed symlink returns None (committed_frontmatter does not
    follow the final component's symlink, and _committed_text refuses a
    committed link)."""
    repo, store = git_lab
    # First commit a real file.
    real = store / "real.md"
    real.write_text(
        "---\nname: Real\nx-memforge-name: Real\nx-memforge-status: active\n---\nbody\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add real")

    # Now commit a symlink pointing at it.
    link = store / "link.md"
    link.symlink_to("real.md")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add symlink")

    fm = committed_frontmatter(store, link)
    # _committed_text sees the link as a symlink (mode 120000) and returns
    # None, so committed_frontmatter returns None.
    assert fm is None


def test_committed_through_directory_symlink_returns_none(
    git_lab: tuple[Path, Path],
) -> None:
    """A path that passes through a committed directory symlink must return
    None (committed_frontmatter does not follow symlinks in any component
    below the store folder)."""
    repo, store = git_lab
    # Commit a real file in a subdirectory.
    real_dir = store / "real"
    real_dir.mkdir()
    (real_dir / "m.md").write_text(
        "---\nname: Real\nx-memforge-name: Real\nx-memforge-status: active\n---\nbody\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add real/m.md")

    # Commit a directory symlink linkdir -> real.
    linkdir = store / "linkdir"
    linkdir.symlink_to("real", target_is_directory=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add linkdir symlink")

    # Access through the symlink must return None.
    fm = committed_frontmatter(store, store / "linkdir" / "m.md")
    assert fm is None

    # Direct access to real/m.md must still work.
    fm = committed_frontmatter(store, store / "real" / "m.md")
    assert fm is not None
    assert fm.get("name") == "Real"


def test_relative_path_resolves_against_folder(
    monkeypatch: pytest.MonkeyPatch, git_lab: tuple[Path, Path], tmp_path: Path
) -> None:
    """A relative Path('m.md') with the process working directory set
    elsewhere resolves to the store folder, not the cwd."""
    repo, store = git_lab
    # Move the process working directory to an unrelated folder.
    monkeypatch.chdir(tmp_path)
    # Passing a relative path should resolve it against store.
    rel = Path("m.md")
    fm = committed_frontmatter(store, rel)
    assert fm is not None
    assert fm.get("name") == "Test Memory"


def test_folder_name_starting_with_dotdot(
    git_lab: tuple[Path, Path],
) -> None:
    """A committed file inside a folder named '..notes' returns its
    frontmatter (the first component is '..notes', not '..')."""
    repo, store = git_lab
    dotdot_folder = store / "..notes"
    dotdot_folder.mkdir()
    fm_text = (
        "---\n"
        "name: DotDot Notes\n"
        "type: feedback\n"
        "x-memforge-name: DotDot Notes\n"
        "x-memforge-status: active\n"
        "---\n"
        "body\n"
    )
    (dotdot_folder / "m.md").write_text(fm_text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add ..notes/m.md")

    fm = committed_frontmatter(store, store / "..notes" / "m.md")
    assert fm is not None
    assert fm.get("name") == "DotDot Notes"


def test_escape_outside_folder_returns_none(
    git_lab: tuple[Path, Path],
) -> None:
    """A path that escapes the folder using '..' returns None."""
    repo, store = git_lab
    # Create a file outside the store for reference.
    outside_file = repo / "outside.md"
    outside_file.write_text(
        "---\nname: Outside\nx-memforge-name: Outside\nx-memforge-status: active\n---\nbody\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add outside.md")

    # The path store / ".." / "outside.md" = repo / "outside.md" which is
    # outside the store folder. Must return None.
    escaping = store / ".." / "outside.md"
    fm = committed_frontmatter(store, escaping)
    assert fm is None


# -------------------------------------------------------------------------
# git_env protection in _repo_toplevel
# -------------------------------------------------------------------------


def test_git_dir_environment_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A hostile GIT_DIR in the environment does not subvert the repository
    lookup."""
    import platform
    if platform.system() == "Windows":
        pytest.skip("symlink test does not apply on Windows")

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        [GIT, "-C", str(repo), "init", "-q"],
        capture_output=True, check=True, timeout=60,
    )
    subprocess.run(
        [GIT, "-C", str(repo), "config", "user.email", "test@example.com"],
        capture_output=True, check=True, timeout=60,
    )
    subprocess.run(
        [GIT, "-C", str(repo), "config", "user.name", "Test"],
        capture_output=True, check=True, timeout=60,
    )
    subprocess.run(
        [GIT, "-C", str(repo), "config", "commit.gpgsign", "false"],
        capture_output=True, check=True, timeout=60,
    )

    store = repo / "notes" / "memory"
    store.mkdir(parents=True)
    fm_text = "---\nname: T\nx-memforge-name: T\nx-memforge-status: active\n---\nbody\n"
    (store / "m.md").write_text(fm_text, encoding="utf-8")
    subprocess.run(
        [GIT, "-C", str(repo), "add", "-A"],
        capture_output=True, check=True, timeout=60,
    )
    subprocess.run(
        [GIT, "-C", str(repo), "commit", "-q", "-m", "seed"],
        capture_output=True, check=True, timeout=60,
    )

    # Set a hostile GIT_DIR pointing to a different repository.
    rogue = tmp_path / "rogue"
    rogue.mkdir()
    subprocess.run(
        [GIT, "-C", str(rogue), "init", "-q"],
        capture_output=True, check=True, timeout=60,
    )

    monkeypatch.setenv("GIT_DIR", str(rogue / ".git"))
    # GIT_WORK_TREE alone makes git treat the rogue folder as the work tree,
    # and without sanitization rev-parse --show-toplevel would return it.
    monkeypatch.setenv("GIT_WORK_TREE", str(rogue))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)

    fm = committed_frontmatter(store, store / "m.md")
    # Must still find the real repository, not the rogue one.
    assert fm is not None
    assert fm.get("name") == "T"