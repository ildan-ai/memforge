"""Commit the 2.0 bundle as a migration commit (SPEC.md section "Migration
operation (v2.0.0+)", step 3 "Verify" commit sentence).

The commit object is NOT given a ref: the swap step owns that.

Every file path is handled as POSIX.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from memforge._programs import find_program_outside
from memforge.bundle_build import BuildError, BuiltTree, _git


# ---------------------------------------------------------------------------
# Public data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommitProblem:
    """One problem found before committing or during post-checks."""

    code: str
    path: str  # repo-relative POSIX path, "" when not path-specific
    detail: str


@dataclass(frozen=True)
class CommitOutcome:
    """Result of the commit step.

    ``commit`` is the full sha of the migration commit, or None when the
    commit did not succeed (either refused or failed).
    """

    commit: str | None
    problems: tuple[CommitProblem, ...]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _walk_no_links(root: Path) -> list[str]:
    """Walk *root* without following symlinks, return POSIX paths relative to
    *root* for every file encountered."""
    results: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for fn in sorted(filenames):
            abspath = Path(dirpath) / fn
            rel = os.path.relpath(abspath, root).replace(os.sep, "/")
            results.append(rel)
    return results


def _make_allowed_set(built: BuiltTree) -> frozenset[str]:
    """Build the set of repo-relative POSIX paths that the commit is allowed
    to touch.

    For each ``p`` in ``built.written``, ``<rel>/<p>`` (just ``p`` when
    ``built.rel == "."``).  When ``built.archive_moved``, also include every
    file under ``<built.folder>/.archive`` as both ``<rel>/archive/X`` and
    ``<rel>/.archive/X``.
    """
    allowed: set[str] = set()
    rel = built.rel

    for p in built.written:
        if rel == ".":
            allowed.add(p)
        else:
            allowed.add(f"{rel}/{p}")

    if built.archive_moved:
        archive_dir = built.folder / ".archive"
        if os.path.isdir(archive_dir):
            for relpath in _walk_no_links(archive_dir):
                if rel == ".":
                    allowed.add(f"archive/{relpath}")
                    allowed.add(f".archive/{relpath}")
                else:
                    allowed.add(f"{rel}/archive/{relpath}")
                    allowed.add(f"{rel}/.archive/{relpath}")

    return frozenset(allowed)


def _old_archive_paths(built: BuiltTree) -> frozenset[str]:
    """Return the repo-relative old archive paths (``<rel>/archive/X``).

    These paths are allowed only as deletions: the build removes the old
    ``archive/`` directory, so the commit may only record their deletion.  A
    staged path that still exists on disk is a re-created file, not a
    deletion, and must be rejected.
    """
    if not built.archive_moved:
        return frozenset()

    archive_dir = built.folder / ".archive"
    if not os.path.isdir(archive_dir):
        return frozenset()

    rel = built.rel
    paths: set[str] = set()
    for relpath in _walk_no_links(archive_dir):
        if rel == ".":
            paths.add(f"archive/{relpath}")
        else:
            paths.add(f"{rel}/archive/{relpath}")

    return frozenset(paths)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def commit_migration(built: BuiltTree) -> CommitOutcome:
    """Commit the migration worktree as ``memforge: migrate 2.0``.

    Returns a ``CommitOutcome``.  Every problem found before committing is
    collected; the commit is not attempted when any exists.

    Parameters
    ----------
    built:
        The :class:`BuiltTree` yielded by ``build()``.
    """
    problems: list[CommitProblem] = []

    # -- Locate git -----------------------------------------------------------
    git = find_program_outside("git", built.folder)
    if git is None:
        return CommitOutcome(
            commit=None,
            problems=(CommitProblem(
                code="git_error",
                path="",
                detail="git program not found",
            ),),
        )

    # -- Step 1: worktree state -----------------------------------------------
    try:
        status_result = _git(
            git, built.worktree,
            "status", "--porcelain=v1", "-z",
            "--untracked-files=all",
            # --no-renames so every record is "XY path" (rename = delete+add).
            "--no-renames",
        )
    except BuildError as e:
        return CommitOutcome(
            commit=None,
            problems=(CommitProblem(
                code="git_error",
                path="",
                detail=str(e.args[0]) if e.args else str(e),
            ),),
        )

    stdout = status_result.stdout
    if stdout:
        # Output is null-terminated lines like "?? foo.md\0" or " M bar.md\0".
        entries = stdout.split(b"\0")
        for entry in entries:
            if not entry:
                continue
            # First two bytes are the status (XY format).
            if len(entry) < 3:
                continue
            status_field = entry[:2]
            path_bytes = entry[3:]  # skip the space separator
            path_str = path_bytes.decode("utf-8", errors="replace")

            # Check for ?? (untracked) or any unstaged change (X column not
            # a space but Y is anything, or X is space and Y is not space).
            is_untracked = status_field == b"??"
            unstaged_working = (
                status_field[1:2] != b" "  # worktree column is not a space
            )
            # Also the case where both are tracked but worktree has a change
            # (XY where Y != space or ?).
            if is_untracked or unstaged_working:
                problems.append(CommitProblem(
                    code="worktree_not_staged",
                    path=path_str,
                    detail="",
                ))

    # -- Step 2: staged paths --------------------------------------------------
    try:
        diff_result = _git(
            git, built.worktree,
            "diff", "--cached", "--name-only", "-z", "--no-renames",
            built.base_commit,
        )
    except BuildError as e:
        return CommitOutcome(
            commit=None,
            problems=(CommitProblem(
                code="git_error",
                path="",
                detail=str(e.args[0]) if e.args else str(e),
            ),),
        )

    allowed_set = _make_allowed_set(built)
    old_archive = _old_archive_paths(built)

    # Build the set of staged paths.
    staged_raw = diff_result.stdout
    staged_paths: list[str] = []
    if staged_raw:
        for chunk in staged_raw.split(b"\0"):
            p = chunk.decode("utf-8", errors="replace").strip()
            if p:
                staged_paths.append(p)

    for staged_path in staged_paths:
        if staged_path not in allowed_set:
            problems.append(CommitProblem(
                code="unexpected_staged_path",
                path=staged_path,
                detail="",
            ))
        elif staged_path in old_archive and os.path.lexists(
            os.path.join(str(built.worktree), *staged_path.split("/"))
        ):
            problems.append(CommitProblem(
                code="unexpected_staged_path",
                path=staged_path,
                detail="old archive path is staged but not deleted",
            ))

    # Check that every written path is staged.
    rel = built.rel
    for p in built.written:
        expected = p if rel == "." else f"{rel}/{p}"
        if expected not in staged_paths:
            problems.append(CommitProblem(
                code="written_not_staged",
                path=expected,
                detail="",
            ))

    # -- If there are problems, do not commit ---------------------------------
    if problems:
        return CommitOutcome(commit=None, problems=tuple(problems))

    # -- Step 3: commit -------------------------------------------------------
    try:
        tree_before_result = _git(git, built.worktree, "write-tree")
    except BuildError as e:
        return CommitOutcome(
            commit=None,
            problems=(CommitProblem(
                code="git_error",
                path="",
                detail=str(e.args[0]) if e.args else str(e),
            ),),
        )
    tree_before = tree_before_result.stdout.decode("utf-8", errors="replace").strip()

    try:
        _git(
            git, built.worktree,
            "commit", "-m", "memforge: migrate 2.0",
            signing=True,
        )
    except BuildError as e:
        msg = str(e.args[0]) if e.args else str(e)
        return CommitOutcome(
            commit=None,
            problems=(CommitProblem(
                code="commit_failed",
                path="",
                detail=msg[:500],
            ),),
        )

    # -- Post-checks ----------------------------------------------------------

    # Read the commit sha.
    try:
        sha_result = _git(git, built.worktree, "rev-parse", "HEAD")
    except BuildError as e:
        return CommitOutcome(
            commit=None,
            problems=(CommitProblem(
                code="git_error",
                path="",
                detail=str(e.args[0]) if e.args else str(e),
            ),),
        )
    commit_sha = sha_result.stdout.decode("utf-8", errors="replace").strip()

    # Check parent.
    try:
        parent_result = _git(
            git, built.worktree,
            "rev-parse", "HEAD^1",
        )
    except BuildError:
        # No parent at all (should not happen, but handle gracefully).
        return CommitOutcome(
            commit=None,
            problems=(CommitProblem(
                code="commit_unexpected_parent",
                path="",
                detail="commit has no parent",
            ),),
        )
    parent_sha = parent_result.stdout.decode("utf-8", errors="replace").strip()

    if parent_sha != built.base_commit:
        return CommitOutcome(
            commit=None,
            problems=(CommitProblem(
                code="commit_unexpected_parent",
                path="",
                detail=f"parent {parent_sha} != base_commit {built.base_commit}",
            ),),
        )

    # Check the committed tree matches the staged tree (a hook may have
    # staged different content during the commit).
    try:
        head_tree_result = _git(git, built.worktree, "rev-parse", "HEAD^{tree}")
    except BuildError as e:
        return CommitOutcome(
            commit=None,
            problems=(CommitProblem(
                code="git_error",
                path="",
                detail=str(e.args[0]) if e.args else str(e),
            ),),
        )
    head_tree = head_tree_result.stdout.decode("utf-8", errors="replace").strip()
    if head_tree != tree_before:
        problems.append(CommitProblem(
            code="commit_tree_mismatch",
            path="",
            detail="committed tree differs from the staged tree",
        ))

    # Check diff-tree paths.
    try:
        tree_result = _git(
            git, built.worktree,
            "diff-tree", "--no-commit-id", "--name-only", "-r", "--no-renames",
            "-z", "HEAD",
        )
    except BuildError as e:
        return CommitOutcome(
            commit=None,
            problems=(CommitProblem(
                code="git_error",
                path="",
                detail=str(e.args[0]) if e.args else str(e),
            ),),
        )

    tree_raw = tree_result.stdout
    if tree_raw:
        for chunk in tree_raw.split(b"\0"):
            p = chunk.decode("utf-8", errors="replace").strip()
            if p and p not in allowed_set:
                problems.append(CommitProblem(
                    code="commit_unexpected_path",
                    path=p,
                    detail="",
                ))

    prefix = "archive" if built.rel == "." else f"{built.rel}/archive"
    if old_archive:
        try:
            head_result = _git(
                git, built.worktree,
                "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", prefix,
            )
        except BuildError as e:
            return CommitOutcome(
                commit=None,
                problems=(CommitProblem(
                    code="git_error",
                    path="",
                    detail=str(e.args[0]) if e.args else str(e),
                ),),
            )
        for chunk in head_result.stdout.split(b"\0"):
            p = chunk.decode("utf-8", errors="replace")
            if p and p in old_archive:
                problems.append(CommitProblem(
                    code="commit_unexpected_path",
                    path=p,
                    detail="old archive path present in the commit",
                ))

    # A commit hook may have changed the index (unstaged a file or staged
    # different content), so the commit may differ from the worktree that
    # verify checked.  A clean worktree prints nothing.
    try:
        post_status_result = _git(
            git, built.worktree,
            "status", "--porcelain=v1", "-z",
            "--untracked-files=all", "--no-renames",
        )
    except BuildError as e:
        return CommitOutcome(
            commit=None,
            problems=(CommitProblem(
                code="git_error",
                path="",
                detail=str(e.args[0]) if e.args else str(e),
            ),),
        )
    for chunk in post_status_result.stdout.split(b"\0"):
        if chunk and len(chunk) >= 4:
            problems.append(CommitProblem(
                code="commit_worktree_mismatch",
                path=chunk[3:].decode("utf-8", errors="replace"),
                detail="worktree differs from the commit",
            ))

    if problems:
        return CommitOutcome(commit=None, problems=tuple(problems))

    return CommitOutcome(commit=commit_sha, problems=())