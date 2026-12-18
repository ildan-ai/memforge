"""Build a 2.0 bundle in a separate git worktree (SPEC.md §"Migration
operation (v2.0.0+)", step 2 "Build").

Every file path is handled as POSIX.  The working tree of the original folder
is never modified.  The worktree is removed when the context manager exits.

Refusals (checked before anything is created):
- ``already_2_0``   — ``folder_format`` says "2.0"
- ``no_git_repository``  — no git program, or ``_repo_toplevel`` is None
- ``no_commit``     — ``git rev-parse --verify -q HEAD^{commit}`` exits 1
- ``dirty_config``  — committed-or-untracked config.yaml has uncommitted changes
- ``archive_target_exists`` — ``.archive`` exists in the working tree or HEAD
"""

from __future__ import annotations

import contextlib
import os
import posixpath
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from memforge._programs import find_program_outside, git_env
from memforge.bundle import (
    competing_claim_topics,
    read_memory,
    render_canonical,
)
from memforge.bundle_index import IndexEntry, build_indexes
from memforge.bundle_links import convert_archive_links
from memforge.bundle_migrate import (
    FolderFormatError,
    folder_format,
    to_2_0,
    values_equal_by_meaning,
)
from memforge.bundle_preflight import _is_within
from memforge.bundle_store import _repo_toplevel
from memforge.cli._config import load_config, TIER_ORDER
from memforge.cli.index_gen import load_preamble
from memforge.discovery import read_bytes_no_follow, read_text_no_follow
from memforge.frontmatter import load_bounded, parse

try:
    import yaml
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "PyYAML is required for memforge.bundle_build. "
        "Install with: pip install PyYAML"
    ) from e


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class BuildRefused(ValueError):
    """The build is refused before any work begins.

    ``code`` is one of the D13 refusal codes.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class BuildError(RuntimeError):
    """A git or I/O operation failed during the build."""


# ---------------------------------------------------------------------------
# Public data type
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BuiltTree:
    """The result of a successful build.

    Attributes
    ----------
    worktree:
        The worktree root (the temp dir holding the ``.git`` worktree file).
    folder:
        The built folder inside the worktree (``<worktree>/<rel>``).
    rel:
        The folder path relative to the repo top (``"."`` when the top).
    repo_top:
        The repository's top-level directory.
    base_commit:
        The full HEAD sha the build started from.
    written:
        Folder-relative POSIX paths of every file that was written or created,
        sorted.
    archive_moved:
        Whether ``archive/`` was renamed to ``.archive/``.
    """

    worktree: Path
    folder: Path
    rel: str
    repo_top: Path
    base_commit: str
    written: tuple[str, ...] = field(default_factory=tuple)
    archive_moved: bool = False


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _git(git: str, top: Path, *args: str, network: bool = False, signing: bool = False) -> subprocess.CompletedProcess:
    """Run a git command and return the completed process. `network` lets
    git use a transport, for the one local clone that needs it; `signing` is
    for the call that creates a commit.

    Raises ``BuildError`` on failure with the first 500 characters of stderr.
    """
    try:
        result = subprocess.run(
            [git, "--literal-pathspecs", "-C", str(top), *args],
            capture_output=True,
            env=git_env(network=network, signing=signing, git=git if signing else None, repo=top),
        )
    except OSError as e:
        raise BuildError(
            f"git command failed to start: {e}"
        ) from None
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace")[:500]
        cmd_str = " ".join(str(a) for a in [git, *args])
        raise BuildError(
            f"git command {cmd_str!r} failed "
            f"(exit {result.returncode}): {stderr}"
        )
    return result


def _read_git(git: str, top: Path, *args: str) -> str:
    """Run git and return decoded stdout.  Raises ``BuildError`` on failure."""
    return _git(git, top, *args).stdout.decode("utf-8", errors="replace")


def _head_sha(git: str, top: Path) -> str:
    """Return the full SHA of HEAD."""
    return _read_git(git, top, "rev-parse", "HEAD").strip()


def _folder_rel(folder: Path, top: Path) -> str:
    """Return the POSIX relative path of *folder* from *top*, or ``"."``."""
    try:
        rel = folder.resolve().relative_to(top.resolve())
    except ValueError:
        raise BuildError(
            f"folder {folder} is not inside repository top {top}"
        ) from None
    if rel == Path("."):
        return "."
    return rel.as_posix()


def _file_walk(built: Path) -> list[str]:
    """Return every file path under *built*, folder-relative POSIX.

    Skips any path with a dot-prefixed directory part.
    ``archive/...`` IS included.
    """
    results: list[str] = []
    for dirpath, dirnames, filenames in os.walk(built, followlinks=False):
        # Sort for determinism, then prune dot-prefixed directories.
        dirnames.sort()
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in sorted(filenames):
            abspath = Path(dirpath) / fn
            rel = os.path.relpath(abspath, built).replace(os.sep, "/")
            parts = rel.split("/")
            if any(p.startswith(".") for p in parts[:-1]):
                continue
            results.append(rel)
    return results


def _write_inside(built_root: Path, relpath: str, text: str) -> None:
    """Write *text* to ``built_root / relpath``.

    Raises ``BuildError`` when:
    - *relpath* is absolute or contains ``..``
    - any existing component (including ``.memforge`` and the target itself)
      is a symbolic link
    - a created parent's realpath is outside *built_root*'s realpath

    Never follows links for existence checks.
    """
    if os.path.isabs(relpath):
        raise BuildError(f"relpath must not be absolute: {relpath}")

    norm = posixpath.normpath(relpath)
    if norm == ".":
        raise BuildError(f"relpath must not be '.'")
    norm_parts = norm.split("/")
    if any(p == ".." for p in norm_parts):
        raise BuildError(f"relpath must not contain '..': {relpath}")
    if any(p == "" for p in norm_parts):
        raise BuildError(f"relpath parts must not be empty: {relpath}")

    binary = getattr(os, "O_BINARY", 0)  # Windows only: stop the C runtime turning LF into CRLF

    data = text.encode("utf-8")

    if os.open in os.supports_dir_fd:
        # ── dir-fd path (POSIX) ─────────────────────────────────────────────
        root_fd = os.open(str(built_root), os.O_RDONLY | os.O_DIRECTORY)
        parent_fd: int = root_fd
        fds_to_close: list[int] = [root_fd]
        try:
            # Walk directory parts (everything before the final name).
            for part in norm_parts[:-1]:
                try:
                    part_fd = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=parent_fd,
                    )
                except FileNotFoundError:
                    os.mkdir(part, 0o755, dir_fd=parent_fd)
                    part_fd = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=parent_fd,
                    )
                except OSError as e:
                    raise BuildError(
                        f"cannot open {part} under {built_root}: {e}"
                    ) from e
                fds_to_close.append(part_fd)
                parent_fd = part_fd

            # Open the file.
            name = norm_parts[-1]
            try:
                fd = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | binary,
                    0o644,
                    dir_fd=parent_fd,
                )
            except OSError as exc:
                raise BuildError(
                    f"cannot open {norm} under {built_root}: {exc}"
                ) from exc
            fds_to_close.append(fd)
        except BaseException:
            for fdd in reversed(fds_to_close):
                try:
                    os.close(fdd)
                except OSError:
                    pass
            raise

        # Write.
        try:
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                if n == 0:
                    raise BuildError(
                        f"short write returned 0 for {norm}"
                    )
                view = view[n:]
        finally:
            for fdd in reversed(fds_to_close):
                try:
                    os.close(fdd)
                except OSError:
                    pass
    else:
        # ── Fallback (no dir_fd) ────────────────────────────────────────────
        # The check-then-open gap remains on such platforms.
        built_root_real = os.path.realpath(built_root)

        # Walk every existing component and reject symlinks.
        current = built_root
        for part in norm_parts:
            current = current / part
            if os.path.lexists(current) and os.path.islink(current):
                raise BuildError(
                    f"refusing to follow symlink at {current}"
                )

        # Create missing parent directories one at a time.
        parent = built_root
        for part in norm_parts[:-1]:
            parent = parent / part
            if not os.path.lexists(parent):
                os.mkdir(parent)
            parent_real = os.path.realpath(parent)
            if parent_real != built_root_real and not parent_real.startswith(
                built_root_real + os.sep
            ):
                raise BuildError(
                    f"parent {parent} (real: {parent_real}) is outside "
                    f"built_root {built_root_real}"
                )

        # Write the file with O_NOFOLLOW (no symlink following).
        target = built_root / norm
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | binary
        try:
            fd = os.open(str(target), flags, 0o644)
        except OSError as exc:
            raise BuildError(
                f"cannot open {norm} under {built_root}: {exc}"
            ) from exc
        try:
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                if n == 0:
                    raise BuildError(
                        f"short write returned 0 for {norm}"
                    )
                view = view[n:]
        finally:
            os.close(fd)


def _memory_files(built: Path, files: list[str]) -> list[tuple[str, Path]]:
    """Return ``(relpath, abspath)`` for every memory file under *built*.

    A memory file is ``.md`` (suffix any case) with frontmatter holding both
    ``name`` and ``type``.  Files under ``archive/`` are included.
    """
    results: list[tuple[str, Path]] = []
    for relpath in files:
        if not relpath.casefold().endswith(".md"):
            continue
        abspath = built / relpath
        if os.path.islink(abspath):
            continue
        try:
            text = read_text_no_follow(abspath, root=built)
        except (OSError, UnicodeDecodeError):
            continue
        fm, _ = parse(text)
        if not fm:
            continue
        if not isinstance(fm.get("name"), str) or not isinstance(fm.get("type"), str):
            continue
        results.append((relpath, abspath))
    return results


def _skip_dot_folder(relpath: str) -> bool:
    """True when *relpath* has a dot-prefixed directory component."""
    parts = relpath.split("/")
    return any(p.startswith(".") for p in parts[:-1])


def _uid_to_relpath(
    memory_files: list[tuple[str, Path]],
    built: Path,
) -> dict[str, str]:
    """Build a mapping from uid to folder-relative POSIX path.

    For every memory file (including those under ``archive/``), get the uid
    from ``read_memory(fm).values``.  Only non-empty strings are mapped.
    Raises ``BuildError`` when two files share the same uid.
    """
    uid_map: dict[str, str] = {}
    for relpath, abspath in memory_files:
        try:
            text = read_text_no_follow(abspath, root=built)
        except (OSError, UnicodeDecodeError):
            continue
        fm, _ = parse(text)
        if not fm:
            continue
        r = read_memory(fm)
        uid = r.values.get("uid")
        if isinstance(uid, str) and uid:
            if uid in uid_map:
                raise BuildError(
                    f"duplicate uid {uid!r} in {uid_map[uid]!r} and {relpath!r}"
                )
            uid_map[uid] = relpath
    return uid_map


def _compute_competing_claims(
    memory_files: list[tuple[str, Path]],
    built: Path,
) -> frozenset[str]:
    """Compute the set of competing-claim topics from non-archive memories."""
    results: list[tuple[Any, str]] = []
    for relpath, abspath in memory_files:
        if relpath.startswith("archive/") or relpath.startswith(".archive/"):
            continue
        text = read_text_no_follow(abspath, root=built)
        fm, body = parse(text)
        if not fm:
            continue
        r = read_memory(fm)
        results.append((r, body))
    return competing_claim_topics(results)


def _superseded_by_path(
    fm: dict,
    uid_to_relpath: dict[str, str],
) -> str | None:
    """Compute the OKF ``superseded_by`` path for a memory.

    When ``values.get("status") == "superseded"`` and
    ``values.get("superseded_by")`` is a non-empty list, take its first uid.
    If the uid maps to a relpath, return the target's POSIX path relative
    to the bundle root (the built folder), with no leading slash: the
    projection adds the leading slash, and OKF resolves a leading-slash
    value from the bundle root.  Return None when status is not
    ``superseded``, there is no usable first uid, the uid is unknown, or
    the target is under ``archive/`` or ``.archive/``.
    """
    r = read_memory(fm)
    if r.values.get("status") != "superseded":
        return None
    sup_by = r.values.get("superseded_by")
    if not isinstance(sup_by, list) or not sup_by:
        return None
    target_uid = sup_by[0]
    if not isinstance(target_uid, str) or not target_uid:
        return None
    target_rel = uid_to_relpath.get(target_uid)
    if target_rel is None:
        return None
    if target_rel.startswith("archive/") or target_rel.startswith(".archive/"):
        return None
    return target_rel


def _edit_config(built: Path) -> bool:
    """Edit or create ``<built>/.memforge/config.yaml``.

    Returns True when the file was written or changed.
    Raises ``BuildError`` on invalid config.
    """
    dot = built / ".memforge"
    config_path = dot / "config.yaml"

    if os.path.lexists(config_path):
        # Existing config: refuse symlink, unreadable, non-mapping.
        if os.path.islink(config_path):
            raise BuildError(
                f"{config_path} is a symbolic link; refusing to edit"
            )
        try:
            raw_bytes = read_bytes_no_follow(config_path, root=built)
        except OSError as exc:
            raise BuildError(
                f"cannot read {config_path}: {exc}"
            ) from None

        text = raw_bytes.decode("utf-8", errors="replace")

        # Parse before.
        fm_before = load_bounded(text)
        if not isinstance(fm_before, dict):
            raise BuildError(
                f"{config_path} does not contain a YAML mapping; "
                f"got {type(fm_before).__name__}"
            )

        # Replace existing top-level spec_version line.
        # Match the line content up to (but not including) the line-ending
        # characters, so the original line ending (LF or CRLF) is preserved.
        new_text, count = re.subn(
            r"^spec_version\s*:[^\r\n]*",
            "spec_version: \"2.0.0\"",
            text,
            count=1,
            flags=re.MULTILINE,
        )

        if count == 0:
            # No existing spec_version: append it.
            if not text.endswith("\n"):
                new_text = text + "\n" + "spec_version: \"2.0.0\"\n"
            else:
                new_text = text + "spec_version: \"2.0.0\"\n"

        # Parse after.
        fm_after = load_bounded(new_text)
        if not isinstance(fm_after, dict):
            raise BuildError(
                f"edited config is not a YAML mapping"
            )

        # Require mappings equal except spec_version, which must be "2.0.0".
        before_no_sv = {k: v for k, v in fm_before.items() if k != "spec_version"}
        after_no_sv = {k: v for k, v in fm_after.items() if k != "spec_version"}
        if before_no_sv != after_no_sv:
            raise BuildError(
                "editing config.yaml changed keys other than spec_version"
            )
        sv = fm_after.get("spec_version")
        if sv != "2.0.0":
            raise BuildError(
                f"spec_version must be \"2.0.0\", got {sv!r}"
            )

        if new_text == text:
            return False

        _write_inside(built, ".memforge/config.yaml", new_text)
        return True
    else:
        # Create new config.
        _write_inside(built, ".memforge/config.yaml", "spec_version: \"2.0.0\"\n")
        return True


def _build_index(built: Path, converted: list[tuple[str, Any]]) -> dict[str, str]:
    """Build index.md files for the converted folder.

    *converted* is the list of (relpath, new_fm) for converted memory files
    (not archived).
    """
    entries = [IndexEntry(relpath, new_fm) for relpath, new_fm in converted]
    preamble = load_preamble(built)
    root_title: str = preamble.get("title", "Memory Index")
    cfg = load_config(built)
    index_cfg = cfg.get("index", {})
    ceiling: str = index_cfg.get("sensitivity_max", "internal")
    if ceiling not in TIER_ORDER:
        raise BuildError(
            f"index.sensitivity_max {ceiling!r} is not one of {TIER_ORDER}"
        )

    existing_root_index: str | None = None
    root_index_path = built / "index.md"
    if os.path.lexists(root_index_path):
        try:
            existing_root_index = read_text_no_follow(root_index_path, root=built)
        except (OSError, UnicodeDecodeError):
            pass

    return build_indexes(
        entries,
        root_title=root_title,
        ceiling=ceiling,
        existing_root_index=existing_root_index,
    )


def convert_tree(
    built: Path, move_archive: Callable[[], None]
) -> tuple[list[str], bool]:
    """Convert the 1.x tree at *built* to the 2.0 form, in place.

    Returns ``(written, archive_moved)``: the folder-relative POSIX paths
    written or created (unsorted), and whether ``archive/`` was renamed.
    *move_archive* renames ``archive/`` to ``.archive/``; it is called
    once, only when ``archive/`` is a real directory, so the caller picks
    how (a git move inside a worktree, a plain rename in a scratch copy).
    Raises ``BuildError`` on a conversion that changes a value.
    """
    # -- Collect files ---------------------------------------------------
    files = _file_walk(built)
    memory_files = _memory_files(built, files)

    # -- uid_to_relpath ---------------------------------------------------
    uid_map = _uid_to_relpath(memory_files, built)

    # -- Competing claims (only non-archive) -----------------------------
    topics = _compute_competing_claims(memory_files, built)

    # -- B2 superseded_by paths and B1 conversion ------------------------
    written: list[str] = []
    converted_entries: list[tuple[str, Any]] = []

    for relpath, abspath in memory_files:
        if relpath.startswith("archive/") or relpath.startswith(".archive/"):
            continue
        if _skip_dot_folder(relpath):
            continue

        text = read_text_no_follow(abspath, root=built)
        fm, body = parse(text)
        if not fm:
            # Not a memory with frontmatter; archive-link conversion only.
            if relpath.casefold().endswith(".md") and not relpath.startswith("archive/"):
                conv = convert_archive_links(text, relpath, frozenset(files), uid_map)
                if conv.text != text:
                    _write_inside(built, relpath, conv.text)
                    written.append(relpath)
            continue

        # Compute superseded_by_path for B2.
        sb_path = _superseded_by_path(fm, uid_map)

        # Competing claim.
        r = read_memory(fm)
        topic = r.values.get("decision_topic")
        competing = bool(isinstance(topic, str) and topic and topic in topics)

        # B1: convert frontmatter.
        new_fm = to_2_0(fm, superseded_by_path=sb_path, competing_claim=competing)
        if not values_equal_by_meaning(fm, new_fm):
            raise BuildError(
                f"values not equal by meaning after conversion: {relpath}"
            )
        text2 = render_canonical(new_fm, body, original=text)

        # B1: archive-link conversion.
        conv = convert_archive_links(text2, relpath, frozenset(files), uid_map)
        text3 = conv.text

        # Write only when changed.
        if text3 != text:
            _write_inside(built, relpath, text3)
            written.append(relpath)

        converted_entries.append((relpath, new_fm))

    # -- Every other .md file: archive-link conversion only ---------------
    for relpath in files:
        if not relpath.casefold().endswith(".md"):
            continue
        if relpath.startswith("archive/") or relpath.startswith(".archive/"):
            continue
        if _skip_dot_folder(relpath):
            continue
        # Skip memory files already processed.
        is_memory = any(relpath == mr[0] for mr in memory_files)
        if is_memory:
            continue

        abspath = built / relpath
        if os.path.islink(abspath):
            continue
        try:
            text = read_text_no_follow(abspath, root=built)
        except (OSError, UnicodeDecodeError):
            continue

        conv = convert_archive_links(text, relpath, frozenset(files), uid_map)
        if conv.text != text:
            _write_inside(built, relpath, conv.text)
            written.append(relpath)

    # -- D6 archive rename -----------------------------------------------
    archive_moved = False
    archive_dir = built / "archive"
    dot_archive_dir = built / ".archive"
    if os.path.isdir(archive_dir) and not os.path.islink(archive_dir):
        move_archive()
        archive_moved = True

    # -- D14 config ------------------------------------------------------
    config_changed = _edit_config(built)
    if config_changed:
        written.append(".memforge/config.yaml")

    # -- index.md --------------------------------------------------------
    indexes = _build_index(built, converted_entries)
    for idx_path, idx_text in indexes.items():
        target = built / idx_path
        existing = None
        if os.path.lexists(target):
            try:
                existing = read_text_no_follow(target, root=built)
            except (OSError, UnicodeDecodeError):
                pass
        if idx_text != existing:
            _write_inside(built, idx_path, idx_text)
            written.append(idx_path)

    return written, archive_moved


# ---------------------------------------------------------------------------
# Build context manager
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def build(folder: Path) -> Iterator[BuiltTree]:
    """Build the 2.0 bundle in a separate git worktree.

    Yields a :class:`BuiltTree` describing the result.  On exit (normal or
    exception) the worktree and temp directory are cleaned up.  Any exception
    during the build itself propagates after cleanup.

    Parameters
    ----------
    folder:
        Path to a MemForge 1.x memory folder.

    Yields
    ------
    BuiltTree
        The built tree metadata and written paths.

    Raises
    ------
    BuildRefused
        One of the D13 refusal codes.
    BuildError
        A git or I/O operation failed.
    """
    exc_info: tuple | None = None
    wt: str | None = None
    tmp_dir: str | None = None

    try:
        # -- Refusal checks (D13) -------------------------------------------

        # already_2_0
        try:
            fmt = folder_format(folder)
        except FolderFormatError:
            raise  # let FolderFormatError propagate
        if fmt == "2.0":
            raise BuildRefused(
                "already_2_0",
                f"{folder} is already a 2.0 folder",
            )

        # no_git_repository
        git = find_program_outside("git", folder)
        if git is None:
            raise BuildRefused(
                "no_git_repository",
                "git program not found or inside the folder",
            )
        top = _repo_toplevel(git, folder)
        if top is None:
            raise BuildRefused(
                "no_git_repository",
                "folder is not inside a git repository",
            )

        # no_commit
        result = subprocess.run(
            [git, "--literal-pathspecs", "-C", str(top), "rev-parse", "--verify", "-q", "HEAD^{commit}"],
            capture_output=True,
            env=git_env(),
        )
        if result.returncode == 1 and not result.stderr.strip():
            raise BuildRefused(
                "no_commit",
                "repository has no commits",
            )
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace")[:500]
            raise BuildError(
                f"git rev-parse HEAD^{{commit}} failed "
                f"(exit {result.returncode}): {stderr}"
            )

        head_sha_val = _head_sha(git, top)
        folder_rel = _folder_rel(folder, top)
        folder_real = os.path.realpath(folder)
        top_real = os.path.realpath(top)

        # dirty_config
        if folder_rel == ".":
            config_pathspec = ".memforge/config.yaml"
        else:
            config_pathspec = f"{folder_rel}/.memforge/config.yaml"
        result = subprocess.run(
            [git, "--literal-pathspecs", "-C", str(top), "status",
             "--porcelain=v1", "--untracked-files=all", "--ignored",
             "--", config_pathspec],
            capture_output=True,
            env=git_env(),
        )
        if result.stdout and result.stdout.strip():
            raise BuildRefused(
                "dirty_config",
                f"config.yaml has uncommitted changes: "
                f"{result.stdout.decode('utf-8', errors='replace').strip()[:200]}",
            )

        # archive_target_exists: .archive in working tree or HEAD
        if folder_rel == ".":
            archive_pathspec = ".archive"
        else:
            archive_pathspec = f"{folder_rel}/.archive"

        # Check working tree (use folder_real, not top_real)
        if os.path.lexists(os.path.join(folder_real, ".archive")):
            raise BuildRefused(
                "archive_target_exists",
                f".archive exists in the working tree",
            )
        # Check HEAD
        result = subprocess.run(
            [git, "--literal-pathspecs", "-C", str(top), "ls-tree",
             "--name-only", "HEAD", "--", archive_pathspec],
            capture_output=True,
            env=git_env(),
        )
        if result.stdout and result.stdout.strip():
            raise BuildRefused(
                "archive_target_exists",
                f".archive exists in HEAD commit",
            )

        # -- Temp dir and worktree ------------------------------------------

        # Check temp dir location before creating.
        system_tmp = os.path.realpath(tempfile.gettempdir())
        if _is_within(system_tmp, folder_real) or _is_within(system_tmp, top_real):
            raise BuildError(
                "temporary directory is inside the folder or its repository; "
                "set TMPDIR elsewhere"
            )

        tmp_dir_obj = tempfile.mkdtemp(prefix="memforge-build-")
        tmp_dir_real = os.path.realpath(tmp_dir_obj)
        tmp_dir = tmp_dir_obj

        # Verify AFTER creation.
        if _is_within(tmp_dir_real, folder_real) or _is_within(tmp_dir_real, top_real):
            raise BuildError(
                "temporary directory is inside the folder or its repository; "
                "set TMPDIR elsewhere"
            )

        wt_path = os.path.join(tmp_dir_obj, "wt")
        _git(git, top, "worktree", "add", "--detach", wt_path, head_sha_val)

        # Determine the built folder.
        if folder_rel == ".":
            built = Path(wt_path)
        else:
            built = Path(wt_path) / folder_rel

        # Ensure the built folder exists.
        built.mkdir(parents=True, exist_ok=True)

        def _git_move_archive() -> None:
            if folder_rel == ".":
                archive_git_src = "archive"
                archive_git_dst = ".archive"
            else:
                archive_git_src = f"{folder_rel}/archive"
                archive_git_dst = f"{folder_rel}/.archive"
            _git(git, wt_path, "mv", "--", archive_git_src, archive_git_dst)

        written, archive_moved = convert_tree(built, _git_move_archive)

        # -- Stage -----------------------------------------------------------
        if folder_rel == ".":
            stage_pathspec = "."
        else:
            stage_pathspec = folder_rel
        _git(git, wt_path, "add", "-A", "--", stage_pathspec)

        # -- Yield result ----------------------------------------------------
        yield BuiltTree(
            worktree=Path(wt_path),
            folder=built,
            rel=folder_rel,
            repo_top=top,
            base_commit=head_sha_val,
            written=tuple(sorted(written)),
            archive_moved=archive_moved,
        )

    except BaseException as exc:
        exc_info = (type(exc), exc, exc.__traceback__ if hasattr(exc, "__traceback__") else None)
        raise

    finally:
        # -- Cleanup ---------------------------------------------------------
        # Variables ``git``, ``top``, ``wt_path``, ``tmp_dir`` are set only
        # after the D13 refusal checks; guard against NameError in finally.
        cleanup_messages: list[str] = []
        _git_name: str | None = None
        _top_path: Path | None = None
        try:
            _git_name = git
            _top_path = top
        except NameError:
            pass

        import shutil

        # 1. git worktree remove --force (collect failure)
        if _git_name is not None and _top_path is not None:
            try:
                wt_path_val = wt_path
            except NameError:
                wt_path_val = None
            if wt_path_val is not None and os.path.isdir(wt_path_val):
                try:
                    _git(_git_name, _top_path, "worktree", "remove", "--force", wt_path_val)
                except (BuildError, Exception) as e:
                    cleanup_messages.append(
                        f"failed to remove worktree {wt_path_val}: {e}"
                    )

        # 2. shutil.rmtree WITHOUT ignore_errors (collect failure other than
        #    FileNotFoundError)
        try:
            tmp_dir_val = tmp_dir
        except NameError:
            tmp_dir_val = None
        if tmp_dir_val is not None:
            try:
                shutil.rmtree(tmp_dir_val)
            except FileNotFoundError:
                pass
            except Exception as e:
                cleanup_messages.append(
                    f"failed to remove temp directory {tmp_dir_val}: {e}"
                )

        # 3. git worktree prune (collect failure)
        if _git_name is not None and _top_path is not None:
            try:
                _git(_git_name, _top_path, "worktree", "prune")
            except (BuildError, Exception) as e:
                cleanup_messages.append(
                    f"failed to prune worktrees: {e}"
                )

        if cleanup_messages and exc_info is None:
            raise BuildError("; ".join(cleanup_messages))