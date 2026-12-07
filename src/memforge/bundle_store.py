"""I/O helpers for the OKF bundle profile writer rules.

Provides ``write_lock`` (writer rule 4) and ``committed_frontmatter`` (writer
rule 3 data source) as thin wrappers around OS-level locking and git
inspection.  The pure functions themselves live in :mod:`memforge.bundle`.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterator

from memforge import frontmatter
from memforge._programs import git_env
from memforge.cli._concurrency_audit import _committed_text, _find_git


def _repo_toplevel(git: str, start: Path) -> Path | None:
    """Return the git repository top-level for `start`, or None.

    Mirrors ``_concurrency_audit._git_toplevel`` but returns a resolved
    Path; the original is private and reused only where we already have a
    ``_Repo`` object. This function is a simpler standalone version.
    Uses ``git_env()`` so that a hostile ``GIT_DIR`` in the caller's
    environment does not subvert the lookup.
    """
    try:
        result = subprocess.run(
            [git, "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=True,
            env=git_env(),
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    top = result.stdout.strip()
    if not os.path.isabs(top):
        return None
    return Path(top).resolve()


def committed_frontmatter(folder: Path, path: Path) -> dict[str, Any] | None:
    """The frontmatter of ``path`` as committed at HEAD in the git repository
    that holds ``folder``, or ``None`` when there is no git, no repository,
    the file is not committed at HEAD, or it has no frontmatter.

    ``path`` is resolved relative to ``folder``; it need not be inside
    ``folder``, but it must be tracked in the same repository.

    Does **not** follow symlinks in any component below ``folder``: only
    ``folder`` itself is resolved.  The path below ``folder`` is computed
    lexically, so a directory symlink in the path is never traversed.
    ``_committed_text`` already refuses a committed link at the final entry,
    and git's tree lookup does not traverse a committed directory link, so a
    path that passes through a committed directory link returns ``None``.
    """
    folder = folder.resolve()

    # Compute the path below folder lexically (never follows symlinks).
    # If path is relative, join it with folder first, then normalize.
    if not os.path.isabs(str(path)):
        joined = os.path.join(str(folder), str(path))
        joined = os.path.normpath(joined)
    else:
        joined = os.path.normpath(str(path))

    rel = os.path.relpath(joined, str(folder))
    # Reject when the relative path is absolute or its FIRST COMPONENT
    # is exactly "..".  This correctly allows paths like "..notes/m.md"
    # while refusing true directory escapes like "../x.md".
    cls = PureWindowsPath if sys.platform == "win32" else PurePosixPath
    rel_parts = cls(rel).parts
    if os.path.isabs(rel) or (rel_parts and rel_parts[0] == ".."):
        return None

    git, _ = _find_git(folder)
    if git is None:
        return None

    top = _repo_toplevel(git, folder)
    if top is None:
        return None

    # The git-relative path = folder.resolve() relative to top, joined with rel.
    try:
        folder_rel = folder.resolve().relative_to(top)
    except ValueError:
        return None
    git_path = (folder_rel / rel).as_posix()

    text = _committed_text(git, top, git_path)
    if text is None:
        return None

    fm, _ = frontmatter.parse(text)
    if not fm:
        return None
    return fm


def _is_symlink(path: Path) -> bool:
    """True for any symbolic link, including a dangling one."""
    try:
        return stat.S_ISLNK(os.lstat(str(path)).st_mode)
    except FileNotFoundError:
        return False


def _is_dir(path: Path) -> bool:
    """True when *path* is a real directory (not a symlink to one)."""
    try:
        mode = os.lstat(str(path)).st_mode
        return stat.S_ISDIR(mode) and not stat.S_ISLNK(mode)
    except FileNotFoundError:
        return False


def _lock_windows(lock_file) -> None:
    """Take the exclusive lock, waiting as long as it takes as flock does.

    Same pattern as ``cli/audit_log._lock_windows`` — kept as a local copy
    to avoid refactoring that module.
    """
    import msvcrt  # type: ignore[import-untyped]

    lock_file.seek(0)
    while True:
        try:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EDEADLK):
                raise
            time.sleep(0.01)


_LOCK_OPEN_ATTEMPTS = 8


def _open_lock_at(dfd: int) -> int:
    """Open ``write.lock`` relative to *dfd*, creating it on first use.

    A plain ``O_CREAT`` open under a directory descriptor can raise
    ``FileNotFoundError`` when two first callers race on a name that does not
    exist yet (seen on Darwin).  So create with ``O_EXCL`` (the loser gets
    ``FileExistsError``) and then open the existing file without ``O_CREAT``.
    Both opens use ``O_NOFOLLOW`` so a symlink is refused (``ELOOP``, an
    ``OSError``).  The retry loop covers only the window where the file
    vanishes between the two opens; it is bounded and re-raises the last
    ``FileNotFoundError``, so a missing directory still fails loud.
    """
    last: FileNotFoundError | None = None
    for _ in range(_LOCK_OPEN_ATTEMPTS):
        try:
            return os.open(
                "write.lock",
                os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o644,
                dir_fd=dfd,
            )
        except FileExistsError:
            pass
        try:
            return os.open("write.lock", os.O_RDWR | os.O_NOFOLLOW, dir_fd=dfd)
        except FileNotFoundError as exc:
            last = exc
    assert last is not None
    raise last


@contextlib.contextmanager
def write_lock(folder: Path) -> Iterator[None]:
    """Exclusive OS lock on ``<folder>/.memforge/write.lock`` (writer rule 4).

    Creates ``.memforge`` if absent.  Refuses, with ``OSError``, when
    ``.memforge`` or ``write.lock`` is a symbolic link.  Opens the lock file
    race-safely (``O_NOFOLLOW``, ``os.fstat`` verification).  Never yields
    without holding the lock: a lock error raises ``OSError`` and nothing is
    yielded.

    Uses ``fcntl.flock`` on POSIX and ``msvcrt.locking`` on Windows, the
    same approach as ``cli/audit_log._append_lock``.
    """
    dot = folder / ".memforge"
    lock_path = dot / "write.lock"

    # Refuse symlinks before creating dot.
    if _is_symlink(dot):
        raise OSError(
            f"{dot} is a symbolic link; writer rule 4 requires a real folder"
        )
    dot.mkdir(parents=True, exist_ok=True)
    # The mkdir must produce a real directory.
    if not _is_dir(dot):
        raise OSError(
            f"{dot} is not a real directory; writer rule 4 requires a real folder"
        )
    if _is_symlink(lock_path):
        raise OSError(
            f"{lock_path} is a symbolic link; writer rule 4 requires a real file"
        )

    # Race-safe open on POSIX: open .memforge as a directory fd with
    # O_NOFOLLOW, then open write.lock relative to it so a race that
    # replaces .memforge with a symlink after the pre-check is caught.
    # Falls back to the pathname open when O_NOFOLLOW, O_DIRECTORY or
    # dir_fd support is missing (Windows).
    has_o_directory = hasattr(os, "O_DIRECTORY")
    has_o_nofollow = hasattr(os, "O_NOFOLLOW")
    lock_file = None
    fd = None
    dfd = None
    try:
        if (
            has_o_nofollow
            and has_o_directory
            and os.open in os.supports_dir_fd
        ):
            dfd = os.open(str(dot), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            fd = _open_lock_at(dfd)
        else:
            # Windows: no O_NOFOLLOW, no O_DIRECTORY or no dir_fd support;
            # keep the existing pathname open after the pre-checks above.
            # The pathname O_CREAT open does not show the directory-descriptor
            # first-use failure.
            open_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(lock_path), open_flags)
        # Verify the opened file is a regular file (race-safe after O_NOFOLLOW).
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(
                f"{lock_path} is not a regular file; writer rule 4 requires a real file"
            )
        lock_file = os.fdopen(fd, "a+")
        fd = None  # ownership transferred to lock_file

        # Acquire the lock.  Every failure here raises -- no fail-open path.
        try:
            import fcntl  # type: ignore[import-untyped]

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        except ImportError:
            # Non-POSIX: try Windows locking.
            _lock_windows(lock_file)
        yield
    finally:
        if dfd is not None:
            try:
                os.close(dfd)
            except OSError:
                pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if lock_file is not None:
            try:
                try:
                    import fcntl

                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except ImportError:
                    import msvcrt  # type: ignore[import-untyped]

                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
            lock_file.close()