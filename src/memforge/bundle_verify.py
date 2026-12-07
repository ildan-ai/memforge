"""Verify a built 2.0 bundle against its original 1.x tree, then optionally
commit (SPEC.md section "Migration operation (v2.0.0+, pending release)", step 3
"Verify").

Every file path is handled as POSIX, folder-relative unless stated otherwise.
The original folder's working tree, branch and index are never touched.

Read-only checks come first; the commit runs only when every check passes.
"""

from __future__ import annotations

import os
import posixpath
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from memforge._programs import find_program_outside
from memforge.bundle import read_memory
# Private import from bundle_build is load-bearing: it shares the same _git
# helper and BuildError so that cleanup behaviour is identical.
from memforge.bundle_build import BuildError, BuiltTree, _git
from memforge.bundle_audit import audit_2_0
from memforge.bundle_commit import commit_migration
from memforge.bundle_linkcheck import check_links
from memforge.bundle_migrate import values_equal_by_meaning
from memforge.bundle_okf import check_okf
from memforge.bundle_recall_check import recall_differences
from memforge.discovery import read_bytes_no_follow, read_text_no_follow
from memforge.frontmatter import parse


# ---------------------------------------------------------------------------
# Public data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifyFailure:
    """One verification failure."""

    code: str
    path: str  # folder-relative POSIX, "" when folder-wide
    line: int | None
    detail: str


@dataclass(frozen=True)
class VerifyResult:
    """Result of a verify-and-commit run."""

    failures: tuple[VerifyFailure, ...]
    commit: str | None  # full sha of the migration commit, None unless every
                        # check passed and the commit succeeded


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _is_memory_file(fm: dict) -> bool:
    """True when *fm* resolves to a memory file: string ``name`` and string
    ``type`` in ``read_memory(fm).values``."""
    r = read_memory(fm)
    v = r.values
    return isinstance(v.get("name"), str) and isinstance(v.get("type"), str)


def _memory_files_in_tree(
    tree_root: Path,
    files: list[str],
) -> list[tuple[str, Path]]:
    """Return ``(relpath, abspath)`` for every memory file under *tree_root*.

    A memory file is a ``.md`` file (suffix compared casefolded, symlinks
    skipped) whose frontmatter, parsed with ``memforge.frontmatter.parse``
    and resolved with ``read_memory(fm).values``, has string ``name`` and
    string ``type``.
    """
    results: list[tuple[str, Path]] = []
    for relpath in files:
        if not relpath.casefold().endswith(".md"):
            continue
        abspath = tree_root / relpath
        if os.path.islink(abspath):
            continue
        try:
            text = read_text_no_follow(abspath, root=tree_root)
        except (OSError, UnicodeDecodeError):
            continue
        fm, _ = parse(text)
        if not fm:
            continue
        if not _is_memory_file(fm):
            continue
        results.append((relpath, abspath))
    return results


def _live_paths(files: list[str]) -> list[str]:
    """Return paths whose path has no dot-prefixed directory component and
    does not start with ``archive/`` or ``.archive/``."""
    result: list[str] = []
    for p in files:
        parts = p.split("/")
        if any(comp.startswith(".") for comp in parts[:-1]):
            continue
        if parts[0] in ("archive", ".archive"):
            continue
        result.append(p)
    return result


def _archived_paths(files: list[str]) -> list[str]:
    """Return paths under ``archive/`` or ``.archive/``."""
    result: list[str] = []
    for p in files:
        if p.startswith("archive/") or p.startswith(".archive/"):
            result.append(p)
    return result


def _walk_tree(tree_root: Path) -> list[str]:
    """Return every file path under *tree_root*, folder-relative POSIX.

    Symlinks are skipped.  Dot-prefixed directories ARE descended so that
    ``.archive/`` content is included.  The caller uses ``_live_paths`` and
    ``_archived_paths`` to filter.
    """
    results: list[str] = []
    for dirpath, dirnames, filenames in os.walk(tree_root, followlinks=False):
        dirnames.sort()
        for fn in sorted(filenames):
            abspath = Path(dirpath) / fn
            if os.path.islink(abspath):
                continue
            rel = os.path.relpath(abspath, tree_root).replace(os.sep, "/")
            results.append(rel)
    return results


def _load_memories(
    tree_root: Path,
    files: list[str],
) -> dict[str, dict]:
    """Parse memory files among *files* and return ``{relpath: frontmatter}``.

    Reads each ``.md`` file under *tree_root* (UTF-8 via
    ``read_text_no_follow``).  Skips symlinks, unreadable files and files
    whose frontmatter does not resolve to a memory (string ``name`` and string
    ``type`` in ``read_memory(fm).values``).  Used in ``verify`` to load both
    the original and built tree once.
    """
    result: dict[str, dict] = {}
    for relpath in files:
        if not relpath.casefold().endswith(".md"):
            continue
        abspath = tree_root / relpath
        if os.path.islink(abspath):
            continue
        try:
            text = read_text_no_follow(abspath, root=tree_root)
        except (OSError, UnicodeDecodeError):
            continue
        fm, _ = parse(text)
        if not fm:
            continue
        if not _is_memory_file(fm):
            continue
        result[relpath] = fm
    return result


def _remove_worktree(
    git: str,
    top: Path,
    wt_path: str,
    tmp_dir: str,
) -> list[str]:
    """Remove the detached worktree and its temp directory.

    Returns a list of cleanup error messages (empty on success).  Does NOT
    raise, so the caller can use it in ``finally`` without masking an earlier
    exception.
    """
    cleanup_messages: list[str] = []

    # 1. git worktree remove --force
    if os.path.isdir(wt_path):
        try:
            _git(git, top, "worktree", "remove", "--force", wt_path)
        except (BuildError, Exception) as e:
            cleanup_messages.append(
                f"failed to remove worktree {wt_path}: {e}"
            )

    # 2. shutil.rmtree
    try:
        shutil.rmtree(tmp_dir)
    except FileNotFoundError:
        pass
    except Exception as e:
        cleanup_messages.append(
            f"failed to remove temp directory {tmp_dir}: {e}"
        )

    # 3. git worktree prune
    try:
        _git(git, top, "worktree", "prune")
    except (BuildError, Exception) as e:
        cleanup_messages.append(
            f"failed to prune worktrees: {e}"
        )

    return cleanup_messages


# ---------------------------------------------------------------------------
# Check implementations (one function per check in SPEC step 3 order)
# ---------------------------------------------------------------------------


def _check_audit_blockers(
    built: Path,
) -> list[VerifyFailure]:
    """Check 1: every BLOCKER from audit_2_0, skipping okf_* findings that
    are duplicates of what ``_check_okf`` reports.

    WARN findings are not failures.  Every failure code is prefixed
    ``audit_``.
    """
    # Codes that check_okf (bundle_okf.check_okf) can produce; mirrored here
    # so that duplicates from audit_2_0 are skipped without losing others
    # (e.g. ``okf_version_missing``) that audit_2_0 alone emits.
    _OKF_CODES: tuple[str, ...] = (
        "unreadable",
        "frontmatter_not_mapping",
        "index_frontmatter_in_subfolder",
        "index_body_malformed",
        "log_frontmatter",
        "log_heading_not_date",
    )

    failures: list[VerifyFailure] = []
    for finding in audit_2_0(built):
        if finding.level != "BLOCKER":
            continue
        if finding.code.startswith("okf_"):
            rest = finding.code[len("okf_"):]
            if rest in _OKF_CODES:
                continue
        failures.append(VerifyFailure(
            code=f"audit_{finding.code}",
            path=finding.path,
            line=None,
            detail=finding.detail,
        ))
    return failures


def _check_okf(built: Path) -> list[VerifyFailure]:
    """Check 2: every failure of check_okf."""
    failures: list[VerifyFailure] = []
    for okf_failure in check_okf(built):
        failures.append(VerifyFailure(
            code=f"okf_{okf_failure.code}",
            path=okf_failure.path,
            line=okf_failure.line,
            detail=okf_failure.detail,
        ))
    return failures


def _check_links(built: Path) -> list[VerifyFailure]:
    """Check 3: every unresolved link."""
    failures: list[VerifyFailure] = []
    for link_failure in check_links(built):
        failures.append(VerifyFailure(
            code="unresolved_link",
            path=link_failure.path,
            line=link_failure.line,
            detail=f"{link_failure.kind} {link_failure.target}: {link_failure.reason}",
        ))
    return failures


def _check_value_equality(
    orig_live_memories: dict[str, dict],
    built_live_memories: dict[str, dict],
) -> list[VerifyFailure]:
    """Check 5: for every live memory present in both trees,
    ``values_equal_by_meaning(fm_original, fm_built)``.
    """
    failures: list[VerifyFailure] = []

    common = sorted(set(orig_live_memories) & set(built_live_memories))

    for relpath in common:
        orig_fm = orig_live_memories[relpath]
        built_fm = built_live_memories[relpath]
        if not values_equal_by_meaning(orig_fm, built_fm):
            failures.append(VerifyFailure(
                code="value_changed",
                path=relpath,
                line=None,
                detail="",
            ))
    return failures


def _check_labels(
    orig_live_memories: dict[str, dict],
    built_live_memories: dict[str, dict],
) -> list[VerifyFailure]:
    """Check 6: for every live memory present in both trees, verify
    sensitivity and access label preservation.

    The built file must carry bare ``sensitivity`` and
    ``x-memforge-sensitivity``, both equal to the original effective
    sensitivity (absent original label means ``internal``).  If the original
    ``access`` is not None, both ``access`` and ``x-memforge-access`` must
    equal it; if None, neither access key may be present in the built file.
    """
    failures: list[VerifyFailure] = []

    common = sorted(set(orig_live_memories) & set(built_live_memories))

    for relpath in common:
        orig_fm = orig_live_memories[relpath]
        built_fm = built_live_memories[relpath]

        # Determine the original effective sensitivity and access.
        orig_ro = read_memory(orig_fm)
        orig_sensitivity = orig_ro.sensitivity  # already defaults to "internal"
        orig_access = orig_ro.access

        # Check sensitivity keys in the built file.
        bare_sens = built_fm.get("sensitivity")
        pref_sens = built_fm.get("x-memforge-sensitivity")

        if bare_sens != orig_sensitivity:
            failures.append(VerifyFailure(
                code="sensitivity_not_preserved",
                path=relpath,
                line=None,
                detail=f"bare sensitivity expected {orig_sensitivity!r}, got {bare_sens!r}",
            ))
        if pref_sens is None:
            failures.append(VerifyFailure(
                code="sensitivity_not_preserved",
                path=relpath,
                line=None,
                detail="x-memforge-sensitivity is absent",
            ))
        elif pref_sens != orig_sensitivity:
            failures.append(VerifyFailure(
                code="sensitivity_not_preserved",
                path=relpath,
                line=None,
                detail=f"x-memforge-sensitivity expected {orig_sensitivity!r}, got {pref_sens!r}",
            ))

        # Check access keys.
        if orig_access is not None:
            bare_acc = built_fm.get("access")
            pref_acc = built_fm.get("x-memforge-access")
            if bare_acc != orig_access:
                failures.append(VerifyFailure(
                    code="access_not_preserved",
                    path=relpath,
                    line=None,
                    detail=f"bare access expected {orig_access!r}, got {bare_acc!r}",
                ))
            if pref_acc != orig_access:
                failures.append(VerifyFailure(
                    code="access_not_preserved",
                    path=relpath,
                    line=None,
                    detail=f"x-memforge-access expected {orig_access!r}, got {pref_acc!r}",
                ))
        else:
            # Neither access key may be present.
            if "access" in built_fm:
                failures.append(VerifyFailure(
                    code="access_added",
                    path=relpath,
                    line=None,
                    detail="bare access present when original had none",
                ))
            if "x-memforge-access" in built_fm:
                failures.append(VerifyFailure(
                    code="access_added",
                    path=relpath,
                    line=None,
                    detail="x-memforge-access present when original had none",
                ))

    return failures


def _check_archived_bytes(
    built: Path,
    orig_files: list[str],
    built_files: list[str],
    original_tree: Path,
) -> list[VerifyFailure]:
    """Check 7: the set of paths and every file's BYTES under original
    ``archive/`` equal those under built ``.archive/``.

    Read bytes without following symlinks; skip symlinks on both sides.
    """
    failures: list[VerifyFailure] = []

    # Original archive side: "archive/..." -> strip prefix to get relative key.
    orig_archive_keys: dict[str, bytes] = {}
    for p in orig_files:
        if p.startswith("archive/"):
            key = p[len("archive/"):]
            abspath = original_tree / p
            if os.path.islink(abspath):
                continue
            try:
                # Read bytes without following symlinks.
                data = read_bytes_no_follow(abspath)
            except OSError:
                failures.append(VerifyFailure(
                    code="io_error",
                    path=p,
                    line=None,
                    detail="cannot read original archive file",
                ))
                continue
            orig_archive_keys[key] = data

    # Built archive side: ".archive/..." -> strip prefix.
    built_archive_keys: dict[str, bytes] = {}
    for p in built_files:
        if p.startswith(".archive/"):
            key = p[len(".archive/"):]
            abspath = built / p
            if os.path.islink(abspath):
                continue
            try:
                data = read_bytes_no_follow(abspath)
            except OSError:
                failures.append(VerifyFailure(
                    code="io_error",
                    path=p,
                    line=None,
                    detail="cannot read built archive file",
                ))
                continue
            built_archive_keys[key] = data

    # Compare.
    orig_keys = set(orig_archive_keys)
    built_keys = set(built_archive_keys)

    for key in sorted(orig_keys - built_keys):
        failures.append(VerifyFailure(
            code="archive_file_missing",
            path=posixpath.join(".archive", key),
            line=None,
            detail="",
        ))

    for key in sorted(built_keys - orig_keys):
        failures.append(VerifyFailure(
            code="archive_file_added",
            path=posixpath.join(".archive", key),
            line=None,
            detail="",
        ))

    for key in sorted(orig_keys & built_keys):
        if orig_archive_keys[key] != built_archive_keys[key]:
            failures.append(VerifyFailure(
                code="archive_file_changed",
                path=posixpath.join(".archive", key),
                line=None,
                detail="",
            ))

    return failures


def _check_recall_equivalence(
    original_tree: Path,
    built: Path,
) -> list[VerifyFailure]:
    """Check 8: call ``recall_differences`` and report each result as a failure.

    Detail is truncated to 300 characters.
    """
    failures: list[VerifyFailure] = []
    for diff in recall_differences(original_tree, built):
        original_uids_str = ", ".join(diff.original_uids)
        built_uids_str = ", ".join(diff.built_uids)
        detail = f"query={diff.query!r} original_uids=[{original_uids_str}] built_uids=[{built_uids_str}]"
        if len(detail) > 300:
            detail = detail[:297] + "..."
        failures.append(VerifyFailure(
            code="recall_mismatch",
            path=diff.path,
            line=None,
            detail=detail,
        ))
    return failures


def _check_counts_and_paths(
    orig_live_memories: dict[str, dict],
    orig_archived_memories: dict[str, dict],
    built_live_memories: dict[str, dict],
    built_archived_memories: dict[str, dict],
) -> list[VerifyFailure]:
    """Check 4: memory counts equal, every original live memory exists in the
    built tree, and no extra built live memory exists.  Same for archived
    memory counts.

    The path map is identity for live files and ``archive/X`` to
    ``.archive/X`` for archived files.
    """
    failures: list[VerifyFailure] = []

    orig_live_relpaths = set(orig_live_memories)
    built_live_relpaths = set(built_live_memories)

    # Live memory count.
    if len(orig_live_relpaths) != len(built_live_relpaths):
        failures.append(VerifyFailure(
            code="memory_count_changed",
            path="",
            line=None,
            detail=f"original {len(orig_live_relpaths)}, built {len(built_live_relpaths)}",
        ))

    # Every original live memory path exists in built tree.
    for orig_relpath in sorted(orig_live_relpaths):
        if orig_relpath not in built_live_relpaths:
            failures.append(VerifyFailure(
                code="memory_missing",
                path=orig_relpath,
                line=None,
                detail="",
            ))

    # No extra built live memory.
    for built_relpath in sorted(built_live_relpaths):
        if built_relpath not in orig_live_relpaths:
            failures.append(VerifyFailure(
                code="memory_added",
                path=built_relpath,
                line=None,
                detail="",
            ))

    # Archived memory count.
    if len(orig_archived_memories) != len(built_archived_memories):
        failures.append(VerifyFailure(
            code="archived_count_changed",
            path="",
            line=None,
            detail=f"original {len(orig_archived_memories)}, built {len(built_archived_memories)}",
        ))

    return failures


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def verify(built: BuiltTree) -> list[VerifyFailure]:
    """Read-only verification of the built tree against its original.

    Creates a second detached worktree of the original commit to compare
    against.  Every failure is collected; never stops at the first.

    Parameters
    ----------
    built:
        The :class:`BuiltTree` yielded by ``build()``.

    Returns
    -------
    list[VerifyFailure]
        All failures found, sorted by (path, line, code).
    """
    failures: list[VerifyFailure] = []
    built_folder = built.folder
    git = find_program_outside("git", built.folder)
    if git is None:
        return [
            VerifyFailure(
                code="git_error",
                path="",
                line=None,
                detail="git program not found",
            ),
        ]

    # -- Create a detached worktree of the original commit --------------------
    tmp_dir: str | None = None
    wt_path: str | None = None
    try:
        tmp_dir_obj = tempfile.mkdtemp(prefix="memforge-verify-")
        tmp_dir = tmp_dir_obj
        wt_path = os.path.join(tmp_dir_obj, "wt")
        try:
            _git(git, built.repo_top, "worktree", "add", "--detach", wt_path, built.base_commit)
        except BuildError as e:
            failures.append(VerifyFailure(
                code="git_error",
                path="",
                line=None,
                detail=str(e.args[0]) if e.args else str(e),
            ))
            return failures

        # Determine the original folder path inside the worktree.
        if built.rel == ".":
            original_tree = Path(wt_path)
        else:
            original_tree = Path(wt_path) / built.rel

        # -- Walk and load both trees once ------------------------------------
        try:
            built_files = _walk_tree(built_folder)
            orig_files = _walk_tree(original_tree)
        except OSError as e:
            failures.append(VerifyFailure(
                code="io_error",
                path="",
                line=None,
                detail=f"cannot walk tree: {e}",
            ))
            return failures

        orig_live_paths = _live_paths(orig_files)
        orig_archived_paths = _archived_paths(orig_files)
        built_live_paths = _live_paths(built_files)
        built_archived_paths = _archived_paths(built_files)

        orig_live_memories = _load_memories(original_tree, orig_live_paths)
        orig_archived_memories = _load_memories(original_tree, orig_archived_paths)
        built_live_memories = _load_memories(built_folder, built_live_paths)
        built_archived_memories = _load_memories(built_folder, built_archived_paths)

        # -- 1. Audit BLOCKERs (skip okf_*) ----------------------------------
        try:
            failures.extend(_check_audit_blockers(built_folder))
        except OSError as e:
            failures.append(VerifyFailure(
                code="io_error",
                path="",
                line=None,
                detail=f"audit check failed: {e}",
            ))

        # -- 2. OKF conformance -----------------------------------------------
        try:
            failures.extend(_check_okf(built_folder))
        except OSError as e:
            failures.append(VerifyFailure(
                code="io_error",
                path="",
                line=None,
                detail=f"okf check failed: {e}",
            ))

        # -- 3. Link resolution -----------------------------------------------
        try:
            failures.extend(_check_links(built_folder))
        except OSError as e:
            failures.append(VerifyFailure(
                code="io_error",
                path="",
                line=None,
                detail=f"link check failed: {e}",
            ))

        # -- 4. Counts and paths ----------------------------------------------
        try:
            failures.extend(_check_counts_and_paths(
                orig_live_memories, orig_archived_memories,
                built_live_memories, built_archived_memories,
            ))
        except OSError as e:
            failures.append(VerifyFailure(
                code="io_error",
                path="",
                line=None,
                detail=f"counts/paths check failed: {e}",
            ))

        # -- 5. Value equality ------------------------------------------------
        try:
            failures.extend(_check_value_equality(
                orig_live_memories, built_live_memories,
            ))
        except OSError as e:
            failures.append(VerifyFailure(
                code="io_error",
                path="",
                line=None,
                detail=f"value equality check failed: {e}",
            ))

        # -- 6. Labels --------------------------------------------------------
        try:
            failures.extend(_check_labels(
                orig_live_memories, built_live_memories,
            ))
        except OSError as e:
            failures.append(VerifyFailure(
                code="io_error",
                path="",
                line=None,
                detail=f"label check failed: {e}",
            ))

        # -- 7. Archived files bytes ------------------------------------------
        try:
            failures.extend(_check_archived_bytes(
                built_folder, orig_files, built_files, original_tree,
            ))
        except OSError as e:
            failures.append(VerifyFailure(
                code="io_error",
                path="",
                line=None,
                detail=f"archived bytes check failed: {e}",
            ))

        # -- 8. Recall equivalence --------------------------------------------
        try:
            failures.extend(_check_recall_equivalence(
                original_tree, built_folder,
            ))
        except OSError as e:
            failures.append(VerifyFailure(
                code="io_error",
                path="",
                line=None,
                detail=f"recall equivalence check failed: {e}",
            ))

    finally:
        # Clean up the original-tree worktree.  Collect messages without
        # raising so an earlier exception is not masked.
        cleanup_messages: list[str] = []
        if git is not None and wt_path is not None and tmp_dir is not None:
            cleanup_messages = _remove_worktree(git, built.repo_top, wt_path, tmp_dir)
        for msg in cleanup_messages:
            failures.append(VerifyFailure(
                code="cleanup_error",
                path="",
                line=None,
                detail=msg,
            ))

    # Sort by (path, line, code), matching the spec's determinism requirement.
    failures.sort(key=lambda f: (f.path, f.line if f.line is not None else 0, f.code))
    return failures


def verify_and_commit(built: BuiltTree) -> VerifyResult:
    """Verify the built tree, then commit when every check passes.

    Parameters
    ----------
    built:
        The :class:`BuiltTree` yielded by ``build()``.

    Returns
    -------
    VerifyResult
        Failures and the commit sha (None unless the commit succeeded).
    """
    failures = verify(built)
    if failures:
        return VerifyResult(failures=tuple(failures), commit=None)

    # Every check passed: commit.
    outcome = commit_migration(built)
    commit_problems: list[VerifyFailure] = []
    for problem in outcome.problems:
        commit_problems.append(VerifyFailure(
            code=problem.code,
            path=problem.path,
            line=None,
            detail=problem.detail,
        ))

    # Commit problems are already sorted by path in bundle_commit.
    commit_problems.sort(key=lambda f: (f.path, f.line if f.line is not None else 0, f.code))
    return VerifyResult(
        failures=tuple(commit_problems),
        commit=outcome.commit,
    )