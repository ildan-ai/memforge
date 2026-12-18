"""Run the migration operation of SPEC.md section "Migration operation
(v2.0.0+)".

The preconditions follow the section: ``migrate.auto`` gates the automatic
run, and a shared store (a repository with a remote, or a store with a signer
list) migrates only by hand.

- ``plan_migration`` is the read-only plan: it never writes a file and never
  creates a worktree.  It reports the folder format, whether the store is
  shared, the value of ``migrate.auto``, the preflight failures, and the
  memory counts.
- ``_migrate_auto`` reads ``migrate.auto`` from ``<folder>/.memforge/config.yaml``
  and fails closed: a value that is not a real boolean never enables an
  automatic migration silently.
- The build, verify and commit steps run through :mod:`memforge.bundle_build`,
  :mod:`memforge.bundle_verify` and :mod:`memforge.bundle_commit`.  The build
  works in a separate worktree and never touches the folder's working tree;
  a failed check leaves the folder unchanged.
- Between the build and the verify step, ``_regenerate_memory_md`` runs the
  2.0 index generator on the built folder, so MEMORY.md and every index.md
  in the migration commit are what the generator writes and the verify step
  checks them.
- ``swap`` fast-forwards the folder's branch to the migration commit while
  holding the folder's write lock, and keeps the paths a program wrote after
  the merge updated them as newer working-tree changes.
- ``record`` tags the pre-migration commit, installs the local exclude
  patterns, and writes the summary file and the mapping of the link text the
  build changed under ``.memforge/``.
- ``auto_migrate_after_write`` runs the operation automatically after a
  write, when the preconditions allow it.
"""

from __future__ import annotations

import contextlib
import dataclasses
import difflib
import io
import json
import os
import posixpath
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from memforge._programs import find_program_outside
from memforge._worktree_state import changed_paths
from memforge._terminal import visible
from memforge._sync_verify import LIST_DIR, LIST_FILES
from memforge.bundle_build import (
    BuildError,
    BuildRefused,
    BuiltTree,
    _git,
    _read_git,
    _file_walk,
    _folder_rel,
    _memory_files,
    build,
    convert_tree,
)
from memforge.bundle_linkcheck import LinkFailure, check_links
from memforge.bundle_migrate import FolderFormatError, folder_format
from memforge.bundle_preflight import (
    PreflightError,
    _head_tree,
    audit_blockers_1x,
    preflight,
)
from memforge.bundle_verify import verify_and_commit
from memforge.bundle_store import _repo_toplevel, write_lock
from memforge.cli._config import load_config
from memforge.discovery import read_bytes_no_follow, read_text_no_follow, write_text_inside
from memforge.frontmatter import MAX_FRONTMATTER_BYTES, load_bounded, parse

try:
    import yaml
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "PyYAML is required for memforge.migrate. "
        "Install with: pip install PyYAML"
    ) from e


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


PRE_TAG = "memforge-pre-2.0"
SUMMARY_PATH = ".memforge/migration-2.0.txt"
LINKS_PATH = ".memforge/migration-2.0-links.json"
STATE_PATH = ".memforge/migrate-state.json"
NOTICE_SECONDS = 24 * 60 * 60
LINKS_KEEP_SECONDS = 30 * 24 * 60 * 60
QUIET_SECONDS = 600
MAX_FAST_ATTEMPTS = 3


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Refusal:
    """One reason a migration run does not happen.

    ``code`` is a stable machine-readable identifier; ``detail`` is a short
    human-readable explanation, possibly empty.
    """

    code: str
    detail: str = ""


@dataclass(frozen=True)
class Plan:
    """The read-only result of planning a migration.

    Attributes
    ----------
    folder:
        The folder that was planned.
    format:
        ``"1.x"``, ``"2.0"``, or ``"unknown"`` when ``spec_version`` does not
        parse.
    shared:
        True when the repository has a remote or the store has a signer list;
        a shared store migrates only by hand.
    auto:
        ``"enabled"``, ``"disabled"`` or ``"invalid"``, the value of
        ``migrate.auto``.
    refusals:
        Reasons that stop every run, manual or automatic.
    live_memories:
        Memory files not under ``archive/``.
    archived_memories:
        Memory files under ``archive/``.
    archive_present:
        True when a top-level ``archive/`` folder exists.
    """

    folder: Path
    format: str
    shared: bool
    auto: str
    refusals: tuple[Refusal, ...]
    live_memories: int
    archived_memories: int
    archive_present: bool


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _is_own_path(folder: Path, *parts: str) -> bool:
    """True only when ``parts`` joined under *folder* resolves to itself.

    A link on an earlier component, the folder's ``.memforge`` folder or a
    parent of it, still redirects a read or a delete outside the store, and
    the answer from a config decides whether data moves; checking only the
    last component misses that, so the joined path is compared with its own
    resolution.
    """
    joined = os.path.join(os.path.realpath(folder), *parts)
    resolved = os.path.realpath(os.path.join(str(folder), *parts))
    return os.path.normcase(resolved) == os.path.normcase(joined)


def _migrate_auto(folder: Path) -> str:
    """Read ``migrate.auto`` from ``<folder>/.memforge/config.yaml``.

    Reads only the folder's own config, never a parent's.  Returns
    ``"enabled"`` when the file is absent, ``"disabled"`` when the value is a
    real ``False``, ``"enabled"`` when it is a real ``True`` or the key is
    absent or null, and ``"invalid"`` for anything else or for a config that
    cannot be read or parsed.  Fail closed: a value that is not a real boolean
    never enables migration silently.
    """
    path = folder / ".memforge" / "config.yaml"
    # A link on the .memforge folder or an ancestor redirects the read of
    # the config outside the store; the answer decides whether data moves.
    if not _is_own_path(folder, ".memforge", "config.yaml"):
        return "invalid"
    if not os.path.lexists(path):
        return "enabled"
    # A config reached through a link could name any file, and the answer
    # decides whether data moves, so it fails closed.
    if os.path.islink(path):
        return "invalid"

    try:
        # The shared reader: it never waits on a pipe and refuses what is not
        # a regular file, so a pipe in the config's place is "invalid".
        head = read_bytes_no_follow(path, limit=MAX_FRONTMATTER_BYTES + 1, root=folder)
    except OSError:
        return "invalid"
    if len(head) > MAX_FRONTMATTER_BYTES:
        return "invalid"
    try:
        text = head.decode("utf-8")
    except UnicodeDecodeError:
        return "invalid"

    try:
        data = load_bounded(text)
    except yaml.YAMLError:
        return "invalid"
    if not isinstance(data, dict):
        # The spec_version check reports a broken config separately.
        return "invalid"

    section = data.get("migrate")
    if section is None:
        return "enabled"
    if not isinstance(section, dict):
        return "invalid"

    value = section.get("auto")
    if value is None or value is True:
        return "enabled"
    if value is False:
        return "disabled"
    # A string, a number or anything else is not a decision the tool may
    # make silently.
    return "invalid"


def _has_remote(git: str, top: Path) -> bool:
    """True when the repository has any configured remote.

    A git failure returns True: the store cannot be proven to have no remote,
    so it is treated as shared.
    """
    try:
        out = _read_git(git, top, "remote")
    except BuildError:
        return True
    return bool(out.strip())


def _has_signer_list(git: str, top: Path, folder: Path) -> bool:
    """True when any signer-list file exists on disk or at HEAD.

    A signer list means commits are judged against it, so the store counts as
    shared and migrates only by hand.
    """
    for name in LIST_FILES:
        if os.path.lexists(folder / LIST_DIR / name):
            return True

    # Also check HEAD: the list may exist only in committed history, which
    # still marks the store as signed.
    rel = os.path.relpath(
        os.path.realpath(folder), os.path.realpath(top)
    ).replace(os.sep, "/")
    for name in LIST_FILES:
        if rel == ".":
            p = LIST_DIR + "/" + name
        else:
            p = rel + "/" + LIST_DIR + "/" + name
        try:
            out = _read_git(
                git, top, "ls-tree", "--name-only", "HEAD", "--", p
            )
        except BuildError:
            # Fail closed: an unreadable tree is treated as a signer list.
            return True
        if out.strip():
            return True
    return False


LINK_REPORT_CAP = 10


def format_link_failures(items: Sequence[tuple[str, int | None, str]]) -> str:
    """Text that names unresolved links: a count line, then one line per link.

    Each item is ``(path, line, detail)`` where detail reads ``kind target: reason``.
    At most ``LINK_REPORT_CAP`` links are listed; a final ``and K more`` line
    gives the rest.  Every field comes from a memory file, so each goes through
    ``visible``.
    """
    count = len(items)
    lines = [f"{count} unresolved link" + ("" if count == 1 else "s")]
    for path, line, detail in items[:LINK_REPORT_CAP]:
        where = visible(path) if line is None else f"{visible(path)}:{line}"
        lines.append(f"{where} {visible(detail)}")
    if count > LINK_REPORT_CAP:
        lines.append(f"and {count - LINK_REPORT_CAP} more")
    return "\n".join(lines)


def _frontmatter_line_counts(tree: Path) -> dict[str, int]:
    """Map each .md file under *tree* to the number of lines its frontmatter occupies.

    Zero for a file with no frontmatter or with an unreadable one.  Uses
    ``_file_walk``, ``read_text_no_follow(tree / relpath, root=tree)`` and
    ``parse``; a file that cannot be read (OSError, UnicodeDecodeError) is skipped.
    The count is ``text.count("\n")`` over the part of the LF-normalized text
    (``text.replace("\r\n", "\n").replace("\r", "\n")``) that comes before the
    body ``parse`` returns, when ``parse`` returned a non-empty mapping.
    """
    counts: dict[str, int] = {}
    for relpath in _file_walk(tree):
        if not relpath.casefold().endswith(".md"):
            continue
        try:
            text = read_text_no_follow(tree / relpath, root=tree)
        except (OSError, UnicodeDecodeError):
            continue
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        fm, body = parse(normalized)
        if not fm:
            counts[relpath] = 0
            continue
        if body:
            counts[relpath] = normalized[: len(normalized) - len(body)].count("\n")
        else:
            counts[relpath] = normalized.count("\n")
    return counts


def link_failures(folder: Path) -> tuple[LinkFailure, ...]:
    """The links the migration of *folder* would leave unresolved.

    Reads only the HEAD commit, the tree the real run builds from: the
    links are checked on a private scratch copy that goes through the same
    conversion (``convert_tree``, with a plain rename of ``archive/`` to
    ``.archive/``) and the same index generation as the real run, so a link
    the build rewrites or turns into text is not reported.  Never writes to
    *folder*; never runs the history audit.  Returns an empty tuple when
    there is no HEAD commit to read.  Raises ``BuildRefused`` with the code
    the real run would report (``build_error`` or ``memory_md_failed``) when
    the conversion or the index generator fails on the copy.  Line
    numbers are those of the file as committed: the build rewrites the
    frontmatter, so each reported line is moved back by the change in the
    frontmatter's length.  ``PreflightError`` from the copy propagates.
    """
    with _head_tree(folder) as head:
        if head is None:
            return ()
        tree, _ = head
        before = _frontmatter_line_counts(tree)
        try:
            convert_tree(tree, lambda: os.rename(tree / "archive", tree / ".archive"))
        except (BuildError, OSError) as exc:
            raise BuildRefused("build_error", str(exc)[:200]) from None
        problem = _run_index_gen(tree)
        if problem is not None:
            raise BuildRefused("memory_md_failed", problem)
        after = _frontmatter_line_counts(tree)
        found = check_links(tree)
    moved = [
        dataclasses.replace(
            f,
            line=max(1, f.line - (after.get(f.path, 0) - before.get(f.path, 0))),
        )
        for f in found
    ]
    return tuple(sorted(moved, key=lambda f: (f.path, f.line, f.kind, f.target)))


def _link_refusal(failures: Sequence[LinkFailure]) -> Refusal:
    """The ``unresolved_link`` refusal that names *failures*."""
    items = [(f.path, f.line, f"{f.kind} {f.target}: {f.reason}") for f in failures]
    return Refusal("unresolved_link", format_link_failures(items))


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def plan_migration(folder: Path, *, with_preflight: bool = True) -> Plan:
    """Build the read-only migration plan for *folder*.

    With ``with_preflight=False`` the preflight step is skipped, which keeps
    a cheap gate cheap when a caller only needs the early refusals.  The
    link check (``link_failures``) belongs to the preflight and is skipped
    with it.
    Never writes a file and never creates a worktree.  Each step returns
    early: the Plan carries the values known so far, with zero memory counts,
    ``archive_present`` False, ``shared`` False, and the ``auto`` value from
    ``_migrate_auto``.
    """
    auto = _migrate_auto(folder)

    # a. Folder format.
    try:
        fmt = folder_format(folder)
    except FolderFormatError as exc:
        return Plan(
            folder=folder,
            format="unknown",
            shared=False,
            auto=auto,
            refusals=(Refusal("bad_spec_version", str(exc)),),
            live_memories=0,
            archived_memories=0,
            archive_present=False,
        )

    # b. Already migrated.
    if fmt == "2.0":
        return Plan(
            folder=folder,
            format="2.0",
            shared=False,
            auto=auto,
            refusals=(Refusal("already_2_0", ""),),
            live_memories=0,
            archived_memories=0,
            archive_present=False,
        )

    # c. Git program, repository top and HEAD commit.
    git = find_program_outside("git", folder)
    if git is None:
        return Plan(
            folder=folder,
            format="1.x",
            shared=False,
            auto=auto,
            refusals=(Refusal("no_git_repository", ""),),
            live_memories=0,
            archived_memories=0,
            archive_present=False,
        )
    top = _repo_toplevel(git, folder)
    if top is None:
        return Plan(
            folder=folder,
            format="1.x",
            shared=False,
            auto=auto,
            refusals=(Refusal("no_git_repository", ""),),
            live_memories=0,
            archived_memories=0,
            archive_present=False,
        )
    try:
        _git(git, top, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    except BuildError:
        return Plan(
            folder=folder,
            format="1.x",
            shared=False,
            auto=auto,
            refusals=(Refusal("no_commit", ""),),
            live_memories=0,
            archived_memories=0,
            archive_present=False,
        )

    # d. Shared store: a remote or a signer list means migration by hand.
    shared = _has_remote(git, top) or _has_signer_list(git, top, folder)

    # e. Refusals: an existing migration target, then the preflight result.
    refusals: list[Refusal] = []
    if os.path.lexists(folder / ".archive"):
        refusals.append(Refusal("archive_target_exists", ""))
    try:
        if with_preflight:
            result = preflight(folder)
        else:
            # A caller that only needs the cheap gates must not pay for the
            # audit and DLP scan; migrate() re-plans with preflight itself.
            result = None
    except PreflightError as exc:
        refusals.append(Refusal("preflight_error", str(exc)[:200]))
    else:
        if result is not None:
            for failure in result.failures:
                refusals.append(
                    Refusal(failure.code, ", ".join(failure.paths[:5]))
                )

    # Preflight checks both the working tree and the HEAD tree, so the same
    # failure can come back twice; the plan lists each refusal once.
    seen: set[tuple[str, str]] = set()
    unique: list[Refusal] = []
    for refusal in refusals:
        key = (refusal.code, refusal.detail)
        if key not in seen:
            seen.add(key)
            unique.append(refusal)
    refusals = unique

    # e2. Links the build would leave unresolved.  The real run fails on these
    # only after an hour of verification on a long history; the copy of the
    # HEAD tree that finds them takes seconds.  An existing .archive or a
    # preflight error already stops the run, so the copy is not built then.
    if with_preflight and not any(
        r.code in ("archive_target_exists", "preflight_error") for r in refusals
    ):
        try:
            failed = link_failures(folder)
        except PreflightError as exc:
            refusals.append(Refusal("preflight_error", str(exc)[:200]))
        except BuildRefused as exc:
            refusals.append(Refusal(exc.code, str(exc)[:200]))
        else:
            if failed:
                refusals.append(_link_refusal(failed))

    # f. Memory counts, live and archived.
    files = _file_walk(folder)
    mems = _memory_files(folder, files)
    archived_memories = sum(
        1 for relpath, _ in mems if relpath.startswith("archive/")
    )
    live_memories = len(mems) - archived_memories
    archive_present = os.path.isdir(folder / "archive")

    return Plan(
        folder=folder,
        format="1.x",
        shared=shared,
        auto=auto,
        refusals=tuple(refusals),
        live_memories=live_memories,
        archived_memories=archived_memories,
        archive_present=archive_present,
    )


# ---------------------------------------------------------------------------
# Refusal logic
# ---------------------------------------------------------------------------


def auto_refusal(plan: Plan) -> Refusal | None:
    """The reason an AUTOMATIC run does not happen, or None when it may.

    A manual run is stopped only by ``plan.refusals``; the shared-store rule
    and the ``migrate.auto`` value stop only the automatic run.
    """
    if plan.format == "2.0":
        return Refusal("already_2_0", "")
    if plan.auto == "disabled":
        return Refusal("auto_disabled", "")
    if plan.auto == "invalid":
        return Refusal("auto_invalid", "migrate.auto must be true or false")
    if plan.shared:
        return Refusal(
            "shared_store",
            "has a remote or a signer list; run memforge migrate by hand",
        )
    if plan.refusals:
        return plan.refusals[0]
    return None


#: Where an old audit finding is explained and accepted; printed with every `audit_blocker`.
AUDIT_BLOCKER_DOC = "docs/audit-every-commit.md"


def refusal_notice(refusal: Refusal) -> str:
    """One-line notice for *refusal*, without the detail text.

    The detail may hold file names that do not belong on a single terminal
    line; the code alone tells the user where to look, and
    ``memforge migrate --dry-run`` prints the full plan.
    """
    notice = (
        f"memforge: store stays on the 1.x format ({refusal.code}); "
        f"run `memforge migrate --dry-run` for the plan"
    )
    if refusal.code == "audit_blocker":
        notice += f"; to accept an old finding, see {AUDIT_BLOCKER_DOC}"
    return notice


# ---------------------------------------------------------------------------
# Swap
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SwapResult:
    """The outcome of the fast-forward swap (SPEC step 4).

    ``ok`` is True only when the branch moved to the migration commit.  When
    it is False, ``code`` says why (``branch_moved``, ``merge_refused``,
    ``lock_failed`` or ``git_error``); ``code`` is ``""`` on success or, when
    ``ok``, one of the warnings ``status_unreadable`` or
    ``head_unreadable``.  ``detail`` carries a
    short explanation, and ``kept_newer`` holds the repo-relative POSIX paths
    a program wrote after the merge updated them; those stay as newer
    working-tree changes.
    """

    ok: bool
    code: str
    detail: str
    kept_newer: tuple[str, ...]


def _status_map(git: str, top: Path) -> dict[str, str]:
    """Map repo-relative POSIX path to its two-character porcelain status.

    Untracked files are included and renames are never reported as such, so
    the two runs around the merge compare like for like.  ``BuildError``
    propagates.
    """
    out = _git(
        git,
        top,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--no-renames",
    ).stdout
    result: dict[str, str] = {}
    for record in out.split(b"\0"):
        if len(record) < 4:
            continue
        path = record[3:].decode("utf-8", errors="replace")
        result[path] = record[:2].decode("utf-8", errors="replace")
    return result


def uncommitted_changes(folder: Path) -> int | None:
    """How many files under *folder* differ from the last commit (changed,
    added or untracked), or None when that cannot be read. The plan and the
    build read the last commit, so these are not part of either."""
    git = find_program_outside("git", folder)
    if git is None:
        return None
    try:
        top = _repo_toplevel(git, folder)
        if top is None:
            return None
        rel = _folder_rel(folder, top)
        prefix = "" if rel == "." else rel.rstrip("/") + "/"
        # Not `git status`: this runs under --dry-run, and status would run the
        # clean filter the repository's own config names.
        return sum(
            1 for path in changed_paths(git, top)
            if path.startswith(prefix) and not path.startswith(prefix + ".memforge/")
        )
    except (BuildError, OSError):
        return None


def _touched_paths(git: str, top: Path, base: str, commit: str) -> list[str]:
    """The repo-relative POSIX paths the migration commit changes from *base*.

    ``BuildError`` propagates.
    """
    out = _git(
        git, top, "diff", "--name-only", "-z", "--no-renames", base, commit
    ).stdout
    paths = [
        p.decode("utf-8", errors="replace")
        for p in out.split(b"\0")
        if p
    ]
    return sorted(paths)


def swap(built: BuiltTree, commit: str, folder: Path, git: str) -> SwapResult:
    """Fast-forward the folder's branch to *commit* (SPEC step 4, "Swap").

    Everything runs inside the folder's write lock; a lock that cannot be
    taken reports ``lock_failed`` and touches nothing.  The merge is
    ``--ff-only``: git itself refuses to overwrite a path with uncommitted
    changes, which is the protection the spec relies on, and that refusal is
    reported as ``merge_refused``.  Paths a program wrote after the merge
    updated them are kept as newer working-tree changes and returned in
    ``kept_newer``.
    """
    try:
        lock_ctx = write_lock(folder)
        lock_ctx.__enter__()
    except OSError as exc:
        return SwapResult(False, "lock_failed", str(exc)[:200], ())
    try:
        # The branch must still sit where the build started; otherwise the
        # tree that was built no longer matches what would be swapped in.
        head = _read_git(git, built.repo_top, "rev-parse", "HEAD").strip()
        if head != built.base_commit:
            return SwapResult(
                False,
                "branch_moved",
                "the branch moved while the migration was built",
                (),
            )

        try:
            touched = _touched_paths(
                git, built.repo_top, built.base_commit, commit
            )
            before = _status_map(git, built.repo_top)
        except BuildError as exc:
            return SwapResult(False, "git_error", str(exc)[:200], ())

        try:
            _git(git, built.repo_top, "merge", "--ff-only", "-q", commit)
        except BuildError as exc:
            # git refused to overwrite a path with uncommitted changes;
            # the branch still sits at base_commit.
            return SwapResult(False, "merge_refused", str(exc)[:200], ())

        try:
            head = _read_git(
                git, built.repo_top, "rev-parse", "HEAD"
            ).strip()
        except BuildError as exc:
            # The merge did happen; the caller records it and reports the
            # code as a warning.
            return SwapResult(True, "head_unreadable", str(exc)[:200], ())
        if head != commit:
            return SwapResult(
                False,
                "merge_refused",
                "the branch did not move to the migration commit",
                (),
            )

        try:
            after = _status_map(git, built.repo_top)
        except BuildError as exc:
            # The merge did happen; the caller records it and reports the
            # code as a warning.
            return SwapResult(True, "status_unreadable", str(exc)[:200], ())
        kept = sorted(
            p for p in touched if p in after and after[p] != before.get(p)
        )
        return SwapResult(True, "", "", tuple(kept))
    finally:
        lock_ctx.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# Record
# ---------------------------------------------------------------------------


def _walk_files(root: Path) -> list[str]:
    """Every file under *root*, as sorted POSIX paths relative to it.

    An empty list when *root* is not a directory (or is absent).
    """
    if not os.path.isdir(root):
        return []
    results: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for fn in sorted(filenames):
            rel = os.path.relpath(os.path.join(dirpath, fn), root)
            results.append(rel.replace(os.sep, "/"))
    return sorted(results)


def _exclude_patterns(rel: str) -> list[str]:
    """The info/exclude patterns for the local bookkeeping files.

    These files are local bookkeeping: they must not show as untracked
    changes or be swept into a commit.
    """
    prefix = "" if rel == "." else rel + "/"
    return [
        "/" + prefix + p
        for p in (SUMMARY_PATH, LINKS_PATH, STATE_PATH, ".memforge/write.lock")
    ]


def _add_excludes(git: str, top: Path, patterns: list[str]) -> None:
    """Append *patterns* to the repository's ``info/exclude`` file.

    A pattern already present as a line is written once.  Raises ``OSError``
    when the exclude file is a symbolic link or cannot be written.
    """
    raw = _read_git(git, top, "rev-parse", "--git-path", "info/exclude").strip()
    path = Path(raw) if os.path.isabs(raw) else top / raw
    # A link on an earlier component, the git folder itself or a parent of
    # it, redirects the create and the append outside the repository, so the
    # resolved path must be the one git itself names.
    common = _read_git(git, top, "rev-parse", "--git-common-dir").strip()
    common_abs = common if os.path.isabs(common) else os.path.join(str(top), common)
    expected = os.path.join(os.path.realpath(common_abs), "info", "exclude")
    if os.path.normcase(os.path.realpath(path)) != os.path.normcase(expected):
        raise OSError("exclude path does not resolve inside the git folder")
    # A linked info folder would send the append outside the repository.
    for part in (path, path.parent):
        if os.path.islink(part):
            raise OSError("exclude path goes through a symbolic link")
    os.makedirs(path.parent, exist_ok=True)

    existing_text = ""
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            existing_text = f.read()
    existing_lines = existing_text.splitlines()

    with open(path, "a", encoding="utf-8") as f:
        if existing_text and not existing_text.endswith("\n"):
            # Start on a fresh line so the first pattern is not glued to
            # whatever the file already held.
            f.write("\n")
        for pattern in patterns:
            if pattern in existing_lines:
                continue
            f.write(pattern + "\n")


def _link_hunks(git: str, built: BuiltTree) -> dict[str, list[dict]]:
    """The per-file mapping of the body text the build changed.

    That is how links into the archive became plain text: each hunk holds the
    removed and added lines, so a reader can find where a link moved to.
    Keys are folder-relative POSIX paths; a file with no hunk is left out.
    """
    result: dict[str, list[dict]] = {}
    for p in built.written:
        if not p.casefold().endswith(".md"):
            continue
        if posixpath.basename(p) in ("index.md", "MEMORY.md"):
            continue
        if any(part.startswith(".") for part in p.split("/")):
            continue
        repo_path = p if built.rel == "." else built.rel + "/" + p

        # A BuildError here means the file is new: nothing was replaced in it.
        try:
            old_text = _read_git(
                git, built.repo_top, "show", f"{built.base_commit}:{repo_path}"
            )
        except BuildError:
            continue
        try:
            new_text = read_text_no_follow(built.folder / p, root=built.folder)
        except (OSError, UnicodeDecodeError):
            continue

        old_fm, old_body = parse(old_text)
        old_lines = (old_body if old_fm else old_text).splitlines(keepends=True)
        new_fm, new_body = parse(new_text)
        new_lines = (new_body if new_fm else new_text).splitlines(keepends=True)

        ops = difflib.SequenceMatcher(
            None, old_lines, new_lines, autojunk=False
        ).get_opcodes()
        hunks: list[dict] = []
        for tag, i1, i2, j1, j2 in ops:
            if tag == "equal":
                continue
            hunks.append(
                {
                    "op": tag,
                    "old": old_lines[i1:i2],
                    "new": new_lines[j1:j2],
                }
            )
        if hunks:
            result[p] = hunks
    return result


def _summary_text(built: BuiltTree, hunks: dict[str, list[dict]]) -> str:
    """The summary file's text: counts by kind of change, naming no memory
    and no path."""
    rewritten = 0
    indexes = 0
    for p in built.written:
        if not p.casefold().endswith(".md"):
            continue
        if posixpath.basename(p) in ("index.md", "MEMORY.md"):
            indexes += 1
        elif not p.startswith(".memforge/"):
            rewritten += 1
    config_updated = 1 if ".memforge/config.yaml" in built.written else 0
    archive_moved = len(_walk_files(built.folder / ".archive")) if built.archive_moved else 0
    link_changes = sum(len(v) for v in hunks.values())
    return (
        "memforge migrate 2.0\n"
        f"memory files rewritten: {rewritten}\n"
        f"index files written: {indexes}\n"
        f"config updated: {config_updated}\n"
        f"archive files moved: {archive_moved}\n"
        f"link text changes: {link_changes}\n"
    )


def record(
    git: str,
    built: BuiltTree,
    folder: Path,
    hunks: dict[str, list[dict]],
) -> tuple[str, ...]:
    """Record the migration (SPEC step 5); called after a successful swap.

    Never raises: each step that fails adds a warning code and the run
    carries on.  Returns the codes, empty when all went well.
    """
    warnings: list[str] = []

    # The tag marks the pre-migration commit.  ``-f`` because a store that
    # migrated, reverted and migrated again moves the tag to the newest
    # pre-migration commit.
    try:
        _git(git, built.repo_top, "tag", "-f", PRE_TAG, built.base_commit)
    except BuildError:
        warnings.append("tag_failed")

    try:
        _add_excludes(git, built.repo_top, _exclude_patterns(built.rel))
    except (BuildError, OSError):
        warnings.append("exclude_failed")

    try:
        write_text_inside(
            folder,
            folder / ".memforge" / "migration-2.0.txt",
            _summary_text(built, hunks),
        )
    except OSError:
        warnings.append("summary_failed")

    try:
        write_text_inside(
            folder,
            folder / ".memforge" / "migration-2.0-links.json",
            json.dumps(
                {"version": 1, "base": built.base_commit, "files": hunks},
                indent=1,
                sort_keys=True,
            )
            + "\n",
        )
    except OSError:
        warnings.append("links_failed")
    # The links file is never committed; the exclude pattern keeps it local.

    return tuple(warnings)


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def _built_changes(git: str, built: BuiltTree) -> list[str]:
    """Folder-relative POSIX paths changed in the build worktree since the build
    staged it: tracked files that differ from the index (changed or removed) and
    new untracked files.  Anything under ``.memforge/`` is bookkeeping (the write
    lock the generator takes) and is skipped."""
    prefix = "" if built.rel == "." else built.rel + "/"
    raw = _read_git(git, built.worktree, "diff", "--name-only", "-z")
    raw += "\0" + _read_git(
        git, built.worktree, "ls-files", "--others", "--exclude-standard", "-z"
    )
    found: set[str] = set()
    for path in raw.split("\0"):
        if not path or not path.startswith(prefix):
            continue
        rel = path[len(prefix):]
        if rel.startswith(".memforge/"):
            continue
        found.add(rel)
    return sorted(found)


def _run_index_gen(folder: Path) -> str | None:
    """Run the 2.0 index generator on *folder*.

    Returns None on success, else a short problem text (possibly empty).
    """
    # Imported here: the generator's module is a call site of the automatic
    # migration in this module, so a top-level import would be circular.
    from memforge.cli import index_gen

    out = io.StringIO()
    err = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = index_gen.process(folder, "write")
    except Exception as exc:
        return type(exc).__name__
    # The generator's write lock leaves its file behind.  Staging the folder
    # again would commit it, so a lock file that cannot be removed stops the step.
    lock = os.path.join(folder, ".memforge", "write.lock")
    if os.path.isfile(lock):
        try:
            os.unlink(lock)
        except OSError:
            pass
    if os.path.lexists(lock):
        return "write_lock_left"
    if rc != 0:
        first = next((ln for ln in err.getvalue().splitlines() if ln.strip()), "")
        return first[:200]
    return None


def _regenerate_memory_md(
    git: str, built: BuiltTree
) -> tuple[BuiltTree | None, str]:
    """Write MEMORY.md in the build with the 2.0 generator, so the migration
    commit lists exactly what the index ceiling lets through (SPEC "Index
    ceiling"; the guide promises MEMORY.md and index.md leave out the same
    memories).  The generator also rebuilds every index.md, so the two files
    cannot disagree.

    Returns ``(built, "")`` with the generator's changed paths added to
    ``written`` and staged, or ``(None, detail)`` when the generator or the
    audit of its output fails.  A stale MEMORY.md is the exposure this step
    closes, so a failure stops the migration and the folder stays 1.x.  A
    MEMORY.md edited by hand is replaced like any generated one; the text
    stays in the commit the pre-migration tag marks.  A MEMORY.md that git
    would not commit fails the step.
    """
    problem = _run_index_gen(built.folder)
    if problem is not None:
        return None, problem
    changed = _built_changes(git, built)
    # Stage the whole folder again, as the build did: with core.autocrlf a file
    # the generator rewrote with other line ends reads as modified to git until
    # it is staged again, and the commit step refuses an unstaged path.
    _git(git, built.worktree, "add", "-A", "--", "." if built.rel == "." else built.rel)
    if changed:
        built = dataclasses.replace(
            built, written=tuple(sorted(set(built.written) | set(changed)))
        )
    # The commit must carry MEMORY.md: a file git ignores would be written
    # here and never committed, leaving the folder's own copy stale.
    try:
        _git(
            git,
            built.worktree,
            "ls-files",
            "--error-unmatch",
            "--",
            "MEMORY.md" if built.rel == "." else built.rel + "/MEMORY.md",
        )
    except BuildError:
        return None, "memory_md_not_committed"
    # The verify step's audit covers the OKF invariants only.  The full audit
    # checks that MEMORY.md points at every memory within the ceiling and that
    # every pointer resolves; the detail names no memory.
    if audit_blockers_1x(built.folder, load_config(built.folder)):
        return None, "audit_blocker"
    return built, ""


MIGRATED_NOTICE = "memforge: store migrated to MemForge 2.0 (undo: memforge migrate --revert)"


@dataclass(frozen=True)
class Outcome:
    """The outcome of one migration run.

    ``code`` is ``""`` on success, else the refusal or failure code that
    stopped or broke the run; ``detail`` carries a short explanation, and
    ``commit`` the migration commit when one exists.  ``attempted`` is True
    once a build was started, which is what the automatic backoff counts on.
    """

    ok: bool
    code: str
    detail: str = ""
    commit: str | None = None
    kept_newer: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    attempted: bool = False


# Refusals the plan raises from its scratch build.  They cost real work, so
# the automatic backoff counts them like a failed build.
_SCRATCH_BUILD_CODES = frozenset({"unresolved_link", "memory_md_failed", "build_error"})


def migrate(
    folder: Path,
    *,
    confirm_shared: bool = False,
    automatic: bool = False,
) -> Outcome:
    """Run the migration on *folder* (SPEC steps 2 to 5).

    ``automatic=True`` applies the automatic-run gate (``auto_refusal``)
    instead of the manual one; a shared store then migrates only by hand
    unless ``confirm_shared`` is set.  Returns an :class:`Outcome`; the
    only exceptions that escape are ``KeyboardInterrupt`` and ``SystemExit``.
    """
    plan = plan_migration(folder)

    # The reason to stop: manual runs are stopped by the plan's refusals,
    # with the shared-store confirmation as an extra manual gate; automatic
    # runs are stopped by the automatic gate alone.
    if automatic:
        reason = auto_refusal(plan)
    else:
        reason = plan.refusals[0] if plan.refusals else None
        if reason is None and plan.shared and not confirm_shared:
            reason = Refusal(
                "shared_store_unconfirmed",
                "this store has a remote or a signer list: confirm that "
                "every client that syncs it runs 2.0 or a recognizing 1.x "
                "release, then pass the confirmation flag",
            )
    if reason is not None:
        return Outcome(
            False, reason.code, reason.detail, attempted=reason.code in _SCRATCH_BUILD_CODES
        )

    git = find_program_outside("git", folder)
    if git is None:
        return Outcome(False, "no_git_repository", "")

    outcome: Outcome | None = None
    try:
        with build(folder) as built:
            regenerated, problem = _regenerate_memory_md(git, built)
            if regenerated is None:
                outcome = Outcome(
                    False, "memory_md_failed", problem, attempted=True
                )
            else:
                built = regenerated
                result = verify_and_commit(built)
                if result.commit is None:
                    # Sorted unique codes, at most five, then the unresolved
                    # links, capped: the notice stays short and the full list
                    # is in the failure records.
                    codes = sorted({f.code for f in result.failures})
                    detail = ", ".join(codes[:5])
                    unresolved = sorted(
                        (
                            (f.path, f.line, f.detail)
                            for f in result.failures
                            if f.code == "unresolved_link"
                        ),
                        key=lambda item: (item[0], item[1] or 0, item[2]),
                    )
                    if unresolved:
                        detail += "\n" + format_link_failures(unresolved)
                    outcome = Outcome(
                        False,
                        "verify_failed",
                        detail,
                        attempted=True,
                    )
                else:
                    hunks = _link_hunks(git, built)
                    sw = swap(built, result.commit, folder, git)
                    if not sw.ok:
                        outcome = Outcome(
                            False,
                            sw.code,
                            sw.detail,
                            commit=result.commit,
                            attempted=True,
                        )
                    else:
                        warnings = record(git, built, folder, hunks)
                        if sw.code:
                            warnings = warnings + (sw.code,)
                        outcome = Outcome(
                            True,
                            "",
                            "",
                            commit=result.commit,
                            kept_newer=sw.kept_newer,
                            warnings=warnings,
                            attempted=True,
                        )
    except BuildRefused as exc:
        # Refused before anything was created, so no build was attempted.
        return Outcome(False, exc.code, str(exc)[:200], attempted=False)
    except FolderFormatError as exc:
        return Outcome(False, "bad_spec_version", str(exc)[:200])
    except BuildError as exc:
        if outcome is not None and outcome.ok:
            # The migration happened; only the context manager's cleanup
            # failed, which the run reports as a warning, not a failure.
            outcome = dataclasses.replace(
                outcome, warnings=outcome.warnings + ("cleanup_failed",)
            )
        else:
            return Outcome(
                False, "build_error", str(exc)[:200], attempted=True
            )
    if outcome is None:
        # No assert: asserts vanish under -O, and the type checker alone
        # cannot rule out an exception before the first assignment.
        return Outcome(
            False, "build_error", "the build produced no result", attempted=True
        )
    return outcome


# ---------------------------------------------------------------------------
# Notices and bookkeeping
# ---------------------------------------------------------------------------


def migration_notice(folder: Path, now: float | None = None) -> str | None:
    """MIGRATED_NOTICE when the summary file is fresh, else None.

    Reads only ``<folder>/.memforge/migration-2.0.txt``: a regular file, not
    a symbolic link, whose mtime is less than ``NOTICE_SECONDS`` old.  The
    caller prints the notice to stderr from interactive commands only: hook
    and recall output must never carry it, because their consumers parse the
    output and a notice would corrupt it.
    """
    path = folder / ".memforge" / "migration-2.0.txt"
    # A link on an earlier component redirects the stat outside the store.
    if not _is_own_path(folder, ".memforge", "migration-2.0.txt"):
        return None
    if not os.path.isfile(path) or os.path.islink(path):
        return None
    if now is None:
        now = time.time()
    try:
        age = now - os.stat(path).st_mtime
    except OSError:
        return None
    if 0 <= age < NOTICE_SECONDS:
        return MIGRATED_NOTICE
    return None


def expire_link_mapping(folder: Path, now: float | None = None) -> bool:
    """Remove the link mapping when it is older than ``LINKS_KEEP_SECONDS``.

    The mapping is a 30-day convenience for readers of the old link text;
    after that it is removed so the folder does not keep it forever.  Returns
    True when the file was removed; any OSError returns False.
    """
    path = folder / ".memforge" / "migration-2.0-links.json"
    # A link on an earlier component redirects the read and the remove
    # outside the store.
    if not _is_own_path(folder, ".memforge", "migration-2.0-links.json"):
        return False
    try:
        if not os.path.isfile(path) or os.path.islink(path):
            return False
        if now is None:
            now = time.time()
        if now - os.stat(path).st_mtime < LINKS_KEEP_SECONDS:
            return False
        os.remove(path)
    except OSError:
        return False
    return True


def _read_state(folder: Path) -> tuple[int, float]:
    """Read ``(attempts, last_call)`` from the migrate-state file.

    Anything unexpected (missing file, a link, a short read, wrong types, a
    negative count) returns ``(0, 0.0)``: the state is advisory and a bad
    file must not break a run.
    """
    path = folder / ".memforge" / "migrate-state.json"
    # A link on an earlier component redirects the read outside the store.
    if not _is_own_path(folder, ".memforge", "migrate-state.json"):
        return (0, 0.0)
    if not os.path.isfile(path) or os.path.islink(path):
        return (0, 0.0)
    try:
        with open(path, "rb") as f:
            raw = f.read(4096)
        data = json.loads(raw)
    except (OSError, ValueError):
        return (0, 0.0)
    if not isinstance(data, dict):
        return (0, 0.0)
    attempts = data.get("attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int):
        return (0, 0.0)
    if attempts < 0:
        return (0, 0.0)
    last_call = data.get("last_call")
    if isinstance(last_call, bool) or not isinstance(last_call, (int, float)):
        return (0, 0.0)
    return (attempts, float(last_call))


def _ensure_excludes(folder: Path) -> None:
    """The bookkeeping files must be ignored by git before the first one is
    written, so an automatic run that fails or backs off never leaves an
    untracked change an auto-commit could sweep into a commit."""
    try:
        git = find_program_outside("git", folder)
        if git is None:
            return
        top = _repo_toplevel(git, folder)
        if top is None:
            return
        rel = _folder_rel(folder, top)
        _add_excludes(git, top, _exclude_patterns(rel))
    except (BuildError, OSError):
        pass


def _write_state(folder: Path, attempts: int, last_call: float) -> None:
    """Write the migrate-state file; an OSError is ignored on purpose.

    The state only backs the automatic-run backoff, so a failed write costs
    one lost backoff window, never a broken run.
    """
    _ensure_excludes(folder)
    try:
        write_text_inside(
            folder,
            folder / ".memforge" / "migrate-state.json",
            json.dumps({"attempts": attempts, "last_call": last_call}) + "\n",
        )
    except OSError:
        pass


def _clear_state(folder: Path) -> None:
    """Remove the migrate-state file after a successful run; OSError ignored.

    A left-over state file would make the next automatic run look more
    backed-off than it is.
    """
    path = folder / ".memforge" / "migrate-state.json"
    # A link on an earlier component redirects the remove outside the store.
    if not _is_own_path(folder, ".memforge", "migrate-state.json"):
        return
    if os.path.lexists(path) and not os.path.isdir(path):
        try:
            os.remove(path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Automatic run
# ---------------------------------------------------------------------------


def auto_migrate_after_write(
    root: str | os.PathLike[str],
    *,
    interactive: bool = True,
) -> Outcome:
    """Run the migration automatically after a write to *root*.

    Called by a writer after its write, when SPEC "When it runs" allows it
    (``migrate.auto`` not false, no remote, no signer list, preflight
    passes).  Never raises into the writer and never prints to stdout: the
    writer's own output must stay clean, so every notice goes to stderr and
    only when *interactive*.
    """
    folder = Path(root)
    try:
        # The preflight failures are still enforced: migrate() re-plans with
        # the preflight on, so the cheap gates here only decide whether the
        # cost of the audit and the DLP scan is paid at all.
        plan = plan_migration(folder, with_preflight=False)
        # The mapping exists only on a migrated store, and an automatic call
        # there is the only timer the 30-day rule has.
        if plan.format == "2.0":
            expire_link_mapping(folder)
        reason = auto_refusal(plan)
        if reason is not None:
            # An opt-out is a choice, not a problem to nag about, so the
            # already-migrated and disabled cases stay silent.
            if interactive and reason.code not in (
                "already_2_0",
                "auto_disabled",
            ):
                print(refusal_notice(reason), file=sys.stderr)
            return Outcome(False, reason.code, reason.detail)

        # Backoff (SPEC step 4): every call counts as an attempt and renews
        # the clock, so a writer that runs on every save cannot hammer the
        # build more than MAX_FAST_ATTEMPTS times in a row without a pause.
        now = time.time()
        attempts, last_call = _read_state(folder)
        quiet = (now - last_call) >= QUIET_SECONDS
        _write_state(folder, attempts, now)
        if attempts >= MAX_FAST_ATTEMPTS and not quiet:
            if interactive:
                print(refusal_notice(Refusal("migrate_backoff")), file=sys.stderr)
            return Outcome(False, "migrate_backoff", "")

        outcome = migrate(folder, automatic=True)
        if outcome.ok:
            _clear_state(folder)
            if interactive:
                print(MIGRATED_NOTICE, file=sys.stderr)
                if outcome.kept_newer:
                    print(
                        "memforge: kept newer working-tree changes at: "
                        + ", ".join(outcome.kept_newer),
                        file=sys.stderr,
                    )
        else:
            if outcome.attempted:
                _write_state(folder, attempts + 1, now)
            if interactive:
                print(refusal_notice(Refusal(outcome.code)), file=sys.stderr)
        return outcome
    except Exception as exc:
        # Never raise into the writer; the type name is enough for the
        # notice and the message may hold a path that must not be printed.
        if interactive:
            print(refusal_notice(Refusal("migrate_error")), file=sys.stderr)
        return Outcome(False, "migrate_error", type(exc).__name__)