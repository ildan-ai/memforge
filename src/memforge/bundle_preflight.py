"""Preflight checks before a 1.x -> 2.0 migration.

SPEC.md §"Migration operation (v2.0.0+, pending release)", step 1 "Preflight".

Checks: audit BLOCKERs, DLP cross-check, reserved names, case collisions,
access label conflicts.  Every check runs on the working tree and, when the
folder is inside a git repository with a HEAD commit, also on the HEAD tree
extracted via git ls-tree / cat-file --batch into a temporary directory.
No file, folder or lock is created in the folder or its repository.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

from memforge._programs import find_program_outside, git_env
from memforge.bundle import read_memory
from memforge.bundle_migrate import folder_format, FolderFormatError
from memforge.bundle_store import _repo_toplevel  # private helpers imported per precedent in bundle_store.py
from memforge.cli._config import load_config
from memforge.cli.audit import audit_target
from memforge.cli.dlp_scan import (  # private helpers; see bundle_store.py for the precedent
    _read_for_scan,
    _decode_for_scan,
    _scan_decoded,
    check_sensitivity_mismatch,
    _cross_check_enabled,
    _privileged_floor_engaged,
    scan_text,
)
from memforge.frontmatter import parse


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class PreflightError(RuntimeError):
    """Preflight could not complete a check."""


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PreflightFailure:
    """One preflight failure.

    ``tree`` is ``"working"`` or ``"head"``.  A DLP detail follows the form
    ``<relpath>:<line_no>: <pattern>`` and MUST NOT contain the finding's
    excerpt (it may hold a secret).
    """

    code: str
    tree: str
    paths: tuple[str, ...]
    details: tuple[str, ...]


@dataclass(frozen=True)
class PreflightResult:
    """The result of a preflight run."""

    failures: tuple[PreflightFailure, ...]
    notes: tuple[str, ...]

    @property
    def passed(self) -> bool:
        """True when there are no failures."""
        return len(self.failures) == 0


class PreflightRefused(ValueError):
    """The folder is already 2.0; preflight is refused."""


# ---------------------------------------------------------------------------
# Helpers shared across checks
# ---------------------------------------------------------------------------


def _should_prune(dirname: str) -> bool:
    """True when *dirname* should be pruned during the MD walk.

    Prunes dot-prefixed directories (``.git``, ``.memforge``, ``.archive``,
    ``.github``, …) and ``__pycache__``.  The top-level ``archive/`` folder is
    pruned by the caller (its name does not start with a dot).
    """
    return dirname.startswith(".") or dirname == "__pycache__"


def _walk_md_relative(root: Path) -> list[tuple[str, Path]]:
    """Yield ``(relpath, abspath)`` for every ``.md`` file under ``root``.

    Excludes the top-level ``archive/`` folder and any path with a dot-prefixed
    directory component (``.git``, ``.memforge``, ``.archive``, ``.github``,
    …).  Symlinks are not followed.
    """
    results: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # Prune dot-prefixed directories at every level;
        # also prune top-level archive/.
        dirnames[:] = [
            d
            for d in dirnames
            if not _should_prune(d)
            and not (dirpath == str(root) and d == "archive")
        ]
        for fn in sorted(filenames):
            if not fn.casefold().endswith(".md"):
                continue
            abspath = Path(dirpath) / fn
            if os.path.islink(abspath):
                continue
            rel = Path(os.path.relpath(abspath, root)).as_posix()
            results.append((rel, abspath))
    return results


def _key_for(relpath_posix: str) -> str:
    """NFC-normalized casefolded key for the reserved/collision D5 map."""
    return unicodedata.normalize("NFC", relpath_posix).casefold()


def _is_reserved_basename(key: str) -> bool:
    """True when the key (basename) is ``index.md`` or ``log.md``."""
    return key in ("index.md", "log.md")


# Regex to extract file paths from audit violation strings.
# Violations are typically like "fname: missing 'description'" or "fname: ...".
# We extract the first component before ": ".
# Also accept paths with "/".
_AUDIT_VIOLATION_FILE_RE = re.compile(r"^([^:]+\.md):\s")


def _withhold(s: str) -> str | None:
    """Return ``"<withheld>"`` if *s* matches a secret pattern, else ``None``."""
    findings = scan_text(s, Path("<result>"))
    if findings:
        return "<withheld>"
    return None


# ---------------------------------------------------------------------------
# HEAD-tree extraction
# ---------------------------------------------------------------------------


def _is_within(child: str, parent: str) -> bool:
    """Return True when *child* is at or inside *parent* (both realpaths).

    ``ValueError`` from ``os.path.commonpath`` (different drives on Windows)
    is caught and returns False.
    """
    try:
        c = os.path.normcase(os.path.normpath(child))
        p = os.path.normcase(os.path.normpath(parent))
        return c == p or os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def _validate_blob_path(relpath: str, tmp: Path) -> None:
    """Validate that writing *relpath* under *tmp* is safe.

    Raises ``PreflightError`` when the path is absolute, contains a backslash
    or NUL byte, has a ``.`` or ``..`` component, starts with a drive letter,
    or would resolve outside *tmp*.
    """
    if os.path.isabs(relpath):
        raise PreflightError(f"blob path is absolute: {relpath!r}")
    if "\\" in relpath:
        raise PreflightError(f"blob path contains backslash: {relpath!r}")
    if "\0" in relpath:
        raise PreflightError(f"blob path contains NUL: {relpath!r}")
    parts = relpath.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise PreflightError(f"blob path has invalid component {part!r}: {relpath!r}")
    if re.match(r"^[A-Za-z]:", relpath):
        raise PreflightError(f"blob path starts with a drive letter: {relpath!r}")
    target = tmp / relpath
    target_real = os.path.realpath(target)
    tmp_real = os.path.realpath(tmp)
    if not target_real.startswith(tmp_real + os.sep):
        raise PreflightError(f"blob path escapes temporary directory: {relpath!r}")


@contextlib.contextmanager
def _head_tree(folder: Path) -> Iterator[tuple[Path, list[str]] | None]:
    """Yield a path to the HEAD tree and the folder-relative file paths, or
    ``None`` when there is no git, no repository, no HEAD commit, or the
    folder is outside the top.

    The tree lives in a ``tempfile.TemporaryDirectory`` that is cleaned up
    when the context manager exits.  Every git failure after the initial
    checks raises ``PreflightError``.
    """
    git = find_program_outside("git", folder)
    if git is None:
        yield None
        return
    top = _repo_toplevel(git, folder)
    if top is None:
        # Distinguish "no .git at all" from "repo exists but cannot be read".
        dirpath = folder
        found_dotgit = False
        while True:
            if os.path.lexists(dirpath / ".git"):
                found_dotgit = True
                break
            parent = dirpath.parent
            if parent == dirpath:
                break
            dirpath = parent
        if found_dotgit:
            raise PreflightError(
                "git repository exists but could not be read"
            )
        yield None
        return
    try:
        result = subprocess.run(
            [git, "--literal-pathspecs", "-C", str(top), "rev-parse", "--verify", "-q", "HEAD^{commit}"],
            capture_output=True,
            env=git_env(),
        )
    except OSError as e:
        raise PreflightError(
            f"git rev-parse failed to start: {e}"
        ) from None

    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        if result.returncode == 1 and not stderr:
            # No commit yet; not an error.
            yield None
            return
        raise PreflightError(
            f"git rev-parse --verify HEAD^{{commit}} failed "
            f"(exit {result.returncode}): {stderr or '(empty)'}"
        )

    try:
        folder_rel = folder.resolve().relative_to(top.resolve())
    except ValueError:
        yield None
        return
    rel = folder_rel.as_posix() if folder_rel != Path(".") else "."

    # Refuse before creating anything: check that the system temp dir is not
    # inside the folder or its repository.
    base = os.path.realpath(tempfile.gettempdir())
    folder_real = os.path.realpath(folder)
    top_real = os.path.realpath(top)

    if _is_within(base, folder_real) or _is_within(base, top_real):
        raise PreflightError(
            "temporary directory is inside the folder or its repository; "
            "set TMPDIR elsewhere"
        )

    with tempfile.TemporaryDirectory(prefix="memforge-preflight-", dir=base) as tmp_dir:
        tmp = Path(tmp_dir)
        tmp_real = os.path.realpath(tmp)

        # Second check: after creation, the actual temp dir must still be
        # outside the folder and its repository.
        if _is_within(tmp_real, folder_real) or _is_within(tmp_real, top_real):
            raise PreflightError(
                "temporary directory is inside the folder or its repository; "
                "set TMPDIR elsewhere"
            )

        # List tree entries: <mode> SP <type> SP <oid> TAB <path>, NUL-terminated.
        try:
            result = subprocess.run(
                [git, "--literal-pathspecs", "-C", str(top), "ls-tree", "-r", "-z", "--full-tree", "HEAD", "--", rel],
                env=git_env(),
                capture_output=True,
                check=True,
            )
        except subprocess.CalledProcessError as e:
            stderr = e.stderr.decode("utf-8", errors="replace")[:500]
            raise PreflightError(
                f"git ls-tree failed: {e.cmd!r} stderr: {stderr}"
            ) from None

        raw = result.stdout
        decoded = raw.decode("utf-8", errors="surrogateescape")
        entries = [e for e in decoded.split("\0") if e]

        # Parse records; collect paths and blob oids.
        paths: list[str] = []
        blob_data: list[tuple[str, str]] = []  # (oid, relpath)

        for entry in entries:
            # <mode> SP <type> SP <oid> TAB <path>
            tab_idx = entry.index("\t")
            meta, tree_path = entry[:tab_idx], entry[tab_idx + 1:]
            parts = meta.split(" ")
            mode, obj_type, oid = parts[0], parts[1], parts[2]

            # Compute folder-relative path.
            if rel != ".":
                prefix = rel + "/"
                if tree_path.startswith(prefix):
                    relpath = tree_path[len(prefix) :]
                else:
                    raise PreflightError(
                        f"ls-tree returned path {tree_path!r} "
                        f"that does not start with folder prefix {prefix!r}"
                    )
            else:
                relpath = tree_path

            paths.append(relpath)
            if mode in ("100644", "100755") and obj_type == "blob":
                blob_data.append((oid, relpath))

        head_tree = (tmp / rel) if rel != "." else tmp

        # Write blobs via git cat-file --batch.
        if blob_data:
            try:
                proc = subprocess.Popen(
                    [git, "--literal-pathspecs", "-C", str(top), "cat-file", "--batch"],
                    env=git_env(),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                )
            except OSError as e:
                raise PreflightError(
                    f"git cat-file --batch failed to start: {e}"
                ) from None

            assert proc.stdin is not None
            assert proc.stdout is not None

            try:
                for oid, relpath in blob_data:
                    proc.stdin.write(f"{oid}\n".encode("utf-8"))
                    proc.stdin.flush()

                    header_line = proc.stdout.readline()
                    if not header_line:
                        raise PreflightError(
                            f"git cat-file --batch: unexpected EOF for object {oid}"
                        )

                    header = header_line.decode("utf-8", errors="replace").strip()

                    # header: <oid> <type> <size>  OR  <oid> missing
                    h_parts = header.split(" ")
                    if len(h_parts) == 2 and h_parts[1] == "missing":
                        raise PreflightError(
                            f"git cat-file --batch: object {oid} is missing"
                        )

                    reply_oid = h_parts[0]
                    obj_type_batch = h_parts[1]
                    size = int(h_parts[2])

                    if reply_oid != oid:
                        raise PreflightError(
                            f"git cat-file --batch: expected oid {oid}, got {reply_oid}"
                        )

                    if obj_type_batch != "blob":
                        raise PreflightError(
                            f"git cat-file --batch: object {oid} is type "
                            f"{obj_type_batch}, expected blob"
                        )

                    # Read exactly size bytes (loop to handle short reads).
                    content = b""
                    remaining = size
                    while remaining > 0:
                        chunk = proc.stdout.read(remaining)
                        if not chunk:
                            raise PreflightError(
                                f"git cat-file --batch: short read for object "
                                f"{oid}, expected {size} bytes, got {len(content)}"
                            )
                        content += chunk
                        remaining -= len(chunk)

                    # Read the trailing newline separator.
                    _sep = proc.stdout.read(1)

                    # Path safety.
                    _validate_blob_path(relpath, tmp)

                    target = head_tree / relpath
                    target.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        with open(target, "xb") as f:
                            f.write(content)
                    except FileExistsError:
                        # Case-insensitive collision: keep the first, record nothing.
                        pass

                proc.stdin.close()
                proc.wait()
                if proc.returncode != 0:
                    raise PreflightError(
                        f"git cat-file --batch exited with code {proc.returncode}"
                    )
            except BaseException:
                proc.kill()
                proc.wait()
                raise

        yield head_tree, paths


# ---------------------------------------------------------------------------
# Check functions
# ---------------------------------------------------------------------------


def audit_blockers_1x(tree: Path, cfg: dict) -> list[str]:
    """Run ``audit_target`` and return the ``"violations"`` list.

    SPEC.md §"Migration operation (v2.0.0+, pending release)", preflight
    step: "audit reports no BLOCKER under the 1.x rules".

    Staleness is not a violation (``stale_days=90``, the CLI default).
    Returns the blob's ``"violations"`` list (empty when the blob is None and
    the count is 0; if the count is nonzero and no blob, returns
    ``[f"audit reported {count} violations"]``).
    """
    audit_cfg = cfg.get("audit", {})
    export_tier = audit_cfg.get("default_export_tier")
    enforce_export = bool(audit_cfg.get("enforce_sensitivity_export_gate", True))
    recall_cfg = cfg.get("recall", {})
    max_always_count = int(recall_cfg.get("max_always_count", 8))
    max_always_description_chars = int(recall_cfg.get("max_always_description_chars", 600))

    # Redirect stdout to suppress audit output.
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        count, blob = audit_target(
            tree,
            stale_days=90,
            fix=False,
            add_defaults=False,
            json_out=True,
            export_tier=export_tier,
            enforce_sensitivity_export_gate=enforce_export,
            max_always_count=max_always_count,
            max_always_description_chars=max_always_description_chars,
        )

    if blob is not None:
        return list(blob.get("violations", []))
    if count == 0:
        return []
    return [f"audit reported {count} violations"]


def dlp_failures(tree: Path, cfg: dict) -> tuple[list[tuple[str, str]], bool]:
    """Run DLP scanning over every ``.md`` file under ``tree``.

    Returns a pair ``(failures, cross_check_disabled)`` where each failure is
    ``(relpath, detail_string)`` for every BLOCKER finding.  The detail string
    follows the form ``<relpath>:<line_no>: <pattern>`` and MUST NOT contain
    the finding's excerpt.

    Walks with ``os.walk``, pruning top-level ``archive/``, dot-prefixed
    directories and ``__pycache__``.

    DLP composition mirrors ``dlp_scan.main`` exactly (minus the CLI).
    """
    config_xcheck = bool(cfg.get("dlp", {}).get("enforce_sensitivity_cross_check", True))

    cross_check_active = _cross_check_enabled(False, config_xcheck)
    findings_list: list[tuple[str, str]] = []

    def onerror(exc: OSError) -> None:
        """Record an unreadable directory as a BLOCKER detail."""
        path = exc.filename or "<unknown>"
        try:
            rel = os.path.relpath(path, tree)
        except ValueError:
            rel = str(path)
        findings_list.append((rel, f"{rel}: unreadable_dir"))

    for dirpath, dirnames, filenames in os.walk(tree, onerror=onerror, followlinks=False):
        # Prune top-level archive/ and dot-prefixed dirs and __pycache__
        # at every level -- same rule as _walk_md_relative.
        rel_dir = os.path.relpath(dirpath, tree)
        if rel_dir == ".":
            dirnames[:] = [
                d
                for d in dirnames
                if not _should_prune(d) and d != "archive"
            ]
        else:
            dirnames[:] = [
                d
                for d in dirnames
                if not _should_prune(d)
            ]

        for fn in sorted(filenames):
            if not fn.casefold().endswith(".md"):
                continue
            fpath = Path(dirpath) / fn
            # Do not skip symlinks before _read_for_scan; let it report them
            # (MAJOR, so filtered out by BLOCKER-only logic).
            rel = Path(os.path.relpath(fpath, tree)).as_posix()

            # Compose exactly as dlp_scan.main does (minus CLI and detect-secrets).
            raw, problems = _read_for_scan(fpath, root=tree)
            for p in problems:
                if p.severity == "BLOCKER":
                    findings_list.append((rel, f"{rel}:{p.line_no}: {p.pattern}"))
            if raw is None:
                continue

            text, undecodable = _decode_for_scan(raw, fpath)
            for p in undecodable:
                if p.severity == "BLOCKER":
                    findings_list.append((rel, f"{rel}:{p.line_no}: {p.pattern}"))

            notes, per_file = _scan_decoded(text, fpath)
            for p in notes:
                if p.severity == "BLOCKER":
                    findings_list.append((rel, f"{rel}:{p.line_no}: {p.pattern}"))
            for p in per_file:
                if p.severity == "BLOCKER":
                    findings_list.append((rel, f"{rel}:{p.line_no}: {p.pattern}"))

            if cross_check_active or _privileged_floor_engaged(per_file):
                mismatch = check_sensitivity_mismatch(text, fpath, per_file)
                if mismatch is not None and mismatch.severity == "BLOCKER":
                    findings_list.append(
                        (rel, f"{rel}:{mismatch.line_no}: {mismatch.pattern}")
                    )

    cross_check_disabled = not cross_check_active
    return findings_list, cross_check_disabled


def _should_include_d5_path(p: str) -> bool:
    """True when *p* passes the D5 filter for name checks.

    Keep a path only when its last part ends in ``.md`` under casefold, it
    has no dot-prefixed directory part, and its first part is not ``archive``
    when it has more than one part.
    """
    parts = p.split("/")
    if any(part.startswith(".") for part in parts[:-1]):
        return False
    if len(parts) > 1 and parts[0] == "archive":
        return False
    if not parts[-1].casefold().endswith(".md"):
        return False
    return True


def _reserved_in(paths: Iterable[str]) -> list[str]:
    """Find paths whose basename key is ``index.md`` or ``log.md``.

    Applies the D5 filter (see :func:`_should_include_d5_path`).
    ``MEMORY.md`` is never reserved.  Returns sorted relpath strings.
    """
    reserved: list[str] = []
    for p in paths:
        if not _should_include_d5_path(p):
            continue
        basename = p.split("/")[-1]
        if basename == "MEMORY.md":
            continue
        if _is_reserved_basename(_key_for(basename)):
            reserved.append(p)
    return sorted(reserved)


def _collisions_in(paths: Iterable[str]) -> list[list[str]]:
    """Find groups of distinct paths whose D5 key collides.

    Applies the D5 filter (see :func:`_should_include_d5_path`).
    Returns a list of groups, each a sorted list of relpath strings.
    """
    key_to_paths: dict[str, list[str]] = {}
    for p in paths:
        if not _should_include_d5_path(p):
            continue
        key = _key_for(p)
        key_to_paths.setdefault(key, []).append(p)
    return [sorted(paths) for paths in key_to_paths.values() if len(paths) > 1]


def reserved_names(tree: Path) -> list[str]:
    """Find paths whose basename key is ``index.md`` or ``log.md``.

    Uses the disk walk.  See :func:`_reserved_in` for the HEAD-tree variant.
    """
    relpaths = [relpath for relpath, _ in _walk_md_relative(tree)]
    return _reserved_in(relpaths)


def case_collisions(tree: Path) -> list[list[str]]:
    """Find groups of distinct paths whose D5 key collides.

    Uses the disk walk.  See :func:`_collisions_in` for the HEAD-tree variant.
    """
    relpaths = [relpath for relpath, _ in _walk_md_relative(tree)]
    return _collisions_in(relpaths)


def access_label_conflicts(tree: Path) -> tuple[list[str], list[str]]:
    """Find ``.md`` files (except ``MEMORY.md``) whose ``access`` label and
    ``x-memforge-access`` label disagree.

    A conflict means the memory is unreadable under reader rule 5.
    Uses D5 walk.  Returns ``(conflict_relpaths, unreadable_relpaths)``.
    Files that cannot be read at all are returned as unreadable (not as
    conflicts).  Symlinks are skipped (not a failure).
    """
    conflicts: list[str] = []
    unreadable: list[str] = []
    for relpath, abspath in _walk_md_relative(tree):
        if os.path.basename(relpath) == "MEMORY.md":
            continue

        raw, problems = _read_for_scan(abspath, root=tree)
        if raw is None:
            # Symlink (_read_for_scan returns None with a MAJOR
            # symlink_not_scanned) — skip, not a failure, matching D2.
            is_symlink = any(
                getattr(p, "pattern", None) == "symlink_not_scanned"
                for p in problems
            )
            if is_symlink:
                continue
            # Unreadable for any other reason: record as a failure.
            unreadable.append(relpath)
            continue

        text = raw.decode("utf-8", errors="replace")
        fm, _ = parse(text)
        if not fm:
            continue
        r = read_memory(fm)
        if r.unreadable:
            conflicts.append(relpath)

    return sorted(conflicts), sorted(unreadable)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _paths_from_violations(violations: list[str]) -> list[str]:
    """Extract file paths from audit violation strings.

    Each violation string may name a file (``"fname.md: ..."``) or be a
    non-file message (``"MEMORY.md missing"``).  Return file paths when they
    can be extracted, otherwise the whole violation string is a detail but not
    a path.
    """
    paths: list[str] = []
    for v in violations:
        m = _AUDIT_VIOLATION_FILE_RE.match(v)
        if m:
            paths.append(m.group(1))
    return paths


def _run_checks_on(
    tree: Path,
    tree_label: str,
    cfg: dict,
    failures: list[PreflightFailure],
    skip_name_checks: bool = False,
) -> list[str]:
    """Run every check on ``tree`` and append failures to ``failures``.

    When *skip_name_checks* is true the reserved-name and case-collision
    checks are skipped (they are computed from git ``ls-tree`` for the HEAD
    tree, not from the disk).  Returns any cross-check-disabled note from DLP.
    """
    notes: list[str] = []

    # -- audit blockers --
    audit_violations = audit_blockers_1x(tree, cfg)
    if audit_violations:
        paths = _paths_from_violations(audit_violations)
        failures.append(
            PreflightFailure(
                code="audit_blocker",
                tree=tree_label,
                paths=tuple(sorted(paths)) if paths else (),
                details=tuple(audit_violations),
            )
        )

    # -- DLP --
    dlp_findings, cross_check_disabled = dlp_failures(tree, cfg)
    if cross_check_disabled:
        notes.append("cross_check_disabled")
    if dlp_findings:
        failures.append(
            PreflightFailure(
                code="dlp_cross_check",
                tree=tree_label,
                paths=tuple(sorted(set(p for p, _ in dlp_findings))),
                details=tuple(d for _, d in dlp_findings),
            )
        )

    if not skip_name_checks:
        # -- reserved names --
        reserved = reserved_names(tree)
        if reserved:
            failures.append(
                PreflightFailure(
                    code="reserved_name",
                    tree=tree_label,
                    paths=tuple(reserved),
                    details=(),
                )
            )

        # -- case collisions --
        collisions = case_collisions(tree)
        if collisions:
            flat_paths: list[str] = []
            for group in collisions:
                flat_paths.extend(group)
            failures.append(
                PreflightFailure(
                    code="case_collision",
                    tree=tree_label,
                    paths=tuple(sorted(flat_paths)),
                    details=(),
                )
            )

    # -- access label conflicts --
    conflicts, unreadable = access_label_conflicts(tree)
    if conflicts:
        failures.append(
            PreflightFailure(
                code="access_label_conflict",
                tree=tree_label,
                paths=tuple(conflicts),
                details=(),
            )
        )
    if unreadable:
        failures.append(
            PreflightFailure(
                code="access_label_conflict",
                tree=tree_label,
                paths=tuple(unreadable),
                details=tuple(
                    f"{p}: unreadable, access labels not checked"
                    for p in unreadable
                ),
            )
        )

    return notes


def preflight(folder: Path) -> PreflightResult:
    """Run the preflight checks for a migration from 1.x to 2.0.

    SPEC.md §"Migration operation (v2.0.0+, pending release)", step 1.

    Parameters
    ----------
    folder:
        Path to a MemForge 1.x memory folder.

    Returns
    -------
    PreflightResult
        All collected failures and notes.

    Raises
    ------
    PreflightError
        When a git operation that must succeed fails.
    FolderFormatError
        When the folder's ``spec_version`` cannot be parsed.
    PreflightRefused
        When the folder is already format 2.0.
    """
    fmt = folder_format(folder)
    if fmt == "2.0":
        raise PreflightRefused(
            f"{folder} is already a 2.0 folder; preflight is not applicable"
        )

    cfg = load_config(folder)
    failures: list[PreflightFailure] = []
    all_notes: list[str] = []

    # Check working tree.
    notes_working = _run_checks_on(folder, "working", cfg, failures)
    all_notes.extend(notes_working)

    # Check HEAD tree when available.
    with _head_tree(folder) as head_data:
        if head_data is not None:
            head_tree, head_paths = head_data
            # Run all checks on the extracted HEAD tree, but skip the D5
            # name checks (reserved_name and case_collision) because on a
            # case-insensitive / normalising filesystem the extracted tree
            # collapses colliding names into one file.  We get those from
            # git ls-tree directly (see head_paths).
            notes_head = _run_checks_on(
                head_tree, "head", cfg, failures, skip_name_checks=True,
            )
            all_notes.extend(notes_head)

            # D5 name checks: read names from git, not from disk.
            reserved = _reserved_in(head_paths)
            if reserved:
                failures.append(
                    PreflightFailure(
                        code="reserved_name",
                        tree="head",
                        paths=tuple(reserved),
                        details=(),
                    )
                )
            collisions = _collisions_in(head_paths)
            if collisions:
                flat_paths: list[str] = []
                for group in collisions:
                    flat_paths.extend(group)
                failures.append(
                    PreflightFailure(
                        code="case_collision",
                        tree="head",
                        paths=tuple(sorted(flat_paths)),
                        details=(),
                    )
                )
        else:
            all_notes.append("head_not_checked")

    # Withhold secrets from all failures.
    withheld_failures: list[PreflightFailure] = []
    for f in failures:
        new_paths: list[str] = []
        for p in f.paths:
            w = _withhold(p)
            new_paths.append(w if w is not None else p)
        new_details: list[str] = []
        for d in f.details:
            if _withhold(d) is not None:
                new_details.append(
                    "violation text withheld (matched a secret pattern)"
                )
            else:
                new_details.append(d)
        withheld_failures.append(
            PreflightFailure(
                code=f.code,
                tree=f.tree,
                paths=tuple(new_paths),
                details=tuple(new_details),
            )
        )

    # Deduplicate notes.
    seen_notes: set[str] = set()
    unique_notes: list[str] = []
    for n in all_notes:
        if n not in seen_notes:
            seen_notes.add(n)
            unique_notes.append(n)

    return PreflightResult(
        failures=tuple(withheld_failures),
        notes=tuple(unique_notes),
    )