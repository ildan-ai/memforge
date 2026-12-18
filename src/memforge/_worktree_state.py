"""Which paths of a work tree differ from the index and HEAD, without a filter.

`git status` and `git diff` against the work tree run the clean filter and the
text conversion driver a path's attributes select, and the repository's own
config names the program behind each. A store copied from someone else could
therefore start a program when MemForge only wanted to know whether a file was
edited. This module answers the same question from the index, the committed
tree and the raw bytes of each file: `git hash-object --no-filters` never runs
a filter, and neither do `ls-files`, `ls-tree` or `diff-index --cached`.

Line endings are the one thing a clean filter would have undone that this does
not: a file whose only difference from the index is CRLF against LF counts as
unchanged, as it does for a checkout with `core.autocrlf`.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

from memforge._git_batch import git_bytes, git_text
from memforge._programs import git_env

# A file larger than this is reported as changed without being read.
_MAX_COMPARE_BYTES = 64 * 1024 * 1024


class WorktreeStateError(OSError):
    """git could not tell what changed."""


def _run(git: str, top: Path, *args: str, stdin: bytes | None = None) -> bytes:
    try:
        proc = subprocess.run(
            [git, "--literal-pathspecs", "-C", str(top), *args],
            input=stdin, capture_output=True, check=False, env=git_env(),
        )
    except OSError as exc:
        raise WorktreeStateError(f"git could not start: {exc}") from None
    if proc.returncode != 0:
        raise WorktreeStateError(
            f"git {args[0]} failed: {proc.stderr.decode('utf-8', 'replace')[:200]}"
        )
    return proc.stdout


def _names(raw: bytes) -> list[str]:
    return [git_text(item) for item in raw.split(b"\0") if item]


def _hash(git: str, top: Path, data: bytes) -> str:
    return _run(git, top, "hash-object", "--no-filters", "-t", "blob", "--stdin", stdin=data).decode().strip()


def _has_head(git: str, top: Path) -> bool:
    try:
        _run(git, top, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    except WorktreeStateError:
        return False
    return True


def _filemode(git: str, top: Path) -> bool:
    """Whether git trusts the executable bit (`core.filemode`, true unless set
    false; git sets it false when it initializes a repository on a file system
    without one, as on Windows)."""
    try:
        return _run(git, top, "config", "--type=bool", "--get", "core.filemode").strip() != b"false"
    except WorktreeStateError:
        return True


def _submodule_changed(git: str, sub: Path, oid: str, depth: int) -> bool:
    """True when the initialized submodule at `sub` is not at the commit the
    index records, or its own work tree is not clean. Compared the same way as
    the outer tree (HEAD and raw bytes), never with `git status` inside it: its
    config is the store's too. An unreadable submodule counts as changed."""
    if not os.path.lexists(sub / ".git"):
        return False  # not initialized: git status reports nothing either
    if depth > 8:
        return True
    try:
        head = _run(git, sub, "rev-parse", "--verify", "-q", "HEAD^{commit}").decode().strip()
        if head != oid:
            return True
        return bool(changed_paths(git, sub, _depth=depth + 1))
    except WorktreeStateError:
        return True


def _raw_content(path: Path) -> bytes | None:
    """The bytes git would store for `path`: the file, or a link's target."""
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            return git_bytes(os.readlink(path))
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_COMPARE_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


def changed_paths(
    git: str, top: Path, pathspec: str | None = None, *, ignored: bool = False, _depth: int = 0
) -> set[str]:
    """Repo-relative paths (under `pathspec`, as a literal path, when given)
    that are staged, edited or removed, or untracked (and, with `ignored`,
    ignored). A submodule that is initialized is reported when its HEAD is not
    the recorded commit or its own work tree is not clean. An executable-bit
    change counts when `core.filemode` is true. Raises `WorktreeStateError`
    when git cannot tell."""
    scope = ("--", pathspec) if pathspec is not None else ()
    changed: set[str] = set()

    # Index against HEAD.
    if _has_head(git, top):
        changed.update(_names(_run(
            git, top, "diff-index", "--cached", "--name-only", "-z", "--no-renames",
            "--no-ext-diff", "HEAD", *scope,
        )))
    else:
        changed.update(_names(_run(git, top, "ls-files", "-z", *scope)))

    # Work tree against the index, by raw bytes.
    pending: list[tuple[str, str, str]] = []
    submodules: list[tuple[str, str]] = []
    filemode = _filemode(git, top)
    for record in _run(git, top, "ls-files", "-s", "-z", *scope).split(b"\0"):
        if not record:
            continue
        head, _, name_bytes = record.partition(b"\t")
        mode, oid, stage = head.decode().split()
        name = git_text(name_bytes)
        if stage != "0":
            changed.add(name)
        elif mode == "160000":
            if name not in changed:
                submodules.append((name, oid))
        elif name not in changed:
            pending.append((mode, oid, name))
    for name, oid in submodules:
        if _submodule_changed(git, top / name, oid, _depth):
            changed.add(name)
    for mode, oid, name in pending:
        path = top / name
        data = _raw_content(path)
        if data is None or (mode == "120000") != os.path.islink(path):
            changed.add(name)
            continue
        same = _hash(git, top, data) == oid or (
            b"\r\n" in data and _hash(git, top, data.replace(b"\r\n", b"\n")) == oid
        )
        if same and filemode and mode in ("100644", "100755"):
            same = bool(path.lstat().st_mode & stat.S_IXUSR) == (mode == "100755")
        if not same:
            changed.add(name)

    # Untracked, and ignored.
    changed.update(_names(_run(git, top, "ls-files", "--others", "--exclude-standard", "-z", *scope)))
    if ignored:
        changed.update(_names(_run(
            git, top, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", *scope,
        )))
    return changed
