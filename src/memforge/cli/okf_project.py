"""okf-project - rewrite memories into the canonical 2.0 form.

The canonical writer for a 2.0 folder (SPEC "Writer rules").  Each named
memory, or every memory in the folder, is re-rendered so the OKF projection keys can be trusted again; this repairs projection
drift (invariant 31).  The file's own ``updated`` value is kept: a
canonicalizing write is not a content edit.  A 1.x folder is never touched;
``migrate`` owns it.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from memforge._terminal import terminal_safe, visible
from memforge.cli._after_write import after_write
from memforge.bundle import PREFIXED_KEYS, load_strict, read_memory, restore_dropped
from memforge.bundle_migrate import FolderFormatError
from memforge.bundle_store import committed_frontmatter
from memforge.bundle_write import holding, recompute_group, render_for_folder, writer_fm
from memforge.discovery import (
    LinkReadRefused,
    folder_form,
    is_generated_name,
    read_text_no_follow,
    walk_memory_files,
    write_text_inside,
)
from memforge.frontmatter import (
    _close_fence_index,
    has_frontmatter,
    parse,
)
from memforge.paths import ARCHIVE_DIRNAMES, default_memory_paths


@dataclass
class Report:
    """What one projection pass did, grouped by outcome."""

    written: list[Path] = field(default_factory=list)
    unchanged: list[Path] = field(default_factory=list)
    refused: list[tuple[Path, str]] = field(default_factory=list)
    skipped: list[Path] = field(default_factory=list)


def find_store_root(start: Path) -> Path:
    """The nearest ancestor of ``start`` holding ``.memforge/config.yaml``.

    Walking up keeps a subfolder argument working like the store root.  With
    no marker anywhere above, ``start`` itself is the best answer available.
    """
    current = os.path.abspath(os.fspath(start))
    while True:
        if os.path.isfile(os.path.join(current, ".memforge", "config.yaml")):
            return Path(current)
        parent = os.path.dirname(current)
        if parent == current:
            return Path(os.path.abspath(os.fspath(start)))
        current = parent


def _refuse_new_uid() -> str:
    # A rename through this tool would fork the memory instead of editing it.
    raise ValueError(
        "the name differs from the committed file; save it through the memory "
        "tools so it gets a new uid"
    )


def _sort_key(path: Path) -> str:
    return os.path.normcase(str(path))


def project(root: Path, paths: list[Path] | None = None) -> Report:
    """Rewrite ``paths`` (every memory when ``None``) under the 2.0 ``root``.

    The whole read-modify-write runs under one ``holding`` so a concurrent
    writer cannot slip between the read and the write.  Returns a
    :class:`Report`; nothing is written unless every target first proved it
    could be rendered (the probe render in step 2).
    """
    written: list[Path] = []
    unchanged: list[Path] = []
    refused: list[tuple[Path, str]] = []
    skipped: list[Path] = []
    walked = walk_memory_files(root) if paths is None else paths
    targets = sorted(set(walked), key=_sort_key)

    with holding(root):
        pending: dict[Path, tuple[dict, str]] = {}
        currents: dict[Path, str] = {}
        for path in targets:
            # Generated files and the index are emitted, never projected.
            if is_generated_name(path.name) or path.name == "MEMORY.md":
                continue
            if not path.name.endswith(".md"):
                continue
            try:
                rel_parts = path.relative_to(root).parts
            except ValueError:
                refused.append((path, "outside the store"))
                continue
            if any(part in ARCHIVE_DIRNAMES for part in rel_parts[:-1]):
                continue
            try:
                text = read_text_no_follow(path, root=root)
            except (LinkReadRefused, OSError, UnicodeDecodeError) as exc:
                refused.append((path, str(exc)))
                continue
            fm, body = parse(text)
            if has_frontmatter(text):
                # parse() collapses every failure to an empty mapping; the strict
                # load names the cause and rejects duplicate keys (writer rule 2).
                norm = text.replace("\r\n", "\n").replace("\r", "\n")
                block = norm[len("---\n") : _close_fence_index(norm)]
                try:
                    loaded = load_strict(block)
                except yaml.YAMLError as exc:
                    refused.append((path, f"front matter is not valid: {exc}"))
                    continue
                if loaded is not None and not isinstance(loaded, dict):
                    refused.append((path, "front matter is not a mapping"))
                    continue
            if not fm:
                skipped.append(path)
                continue
            try:
                result = read_memory(dict(fm))
                if result.unreadable:
                    raise ValueError("access label conflict")
                blockers = [f for f in result.findings if f.level == "BLOCKER"]
                if blockers:
                    raise ValueError(f"BLOCKER finding {blockers[0].code}")
                updated = result.values.get("updated")
                committed = committed_frontmatter(root, path)
                restored = restore_dropped(
                    dict(fm),
                    committed,
                    write_date=str(updated) if updated is not None else "1970-01-01",
                    new_uid=_refuse_new_uid,
                )
                # Keep the file's own updated value: this is not a content edit.
                if updated is not None:
                    restored[PREFIXED_KEYS["updated"]] = updated
                else:
                    restored.pop(PREFIXED_KEYS["updated"], None)
                fm_1x = dict(writer_fm(restored))
                # Probe render: surface every unwritable memory now, before any
                # file in the batch changes.
                render_for_folder(
                    root, fm_1x, body, original=text, committed_fm=None, write_date=None
                )
            except ValueError as exc:
                refused.append((path, str(exc)))
                continue
            pending[path] = (fm_1x, body)
            currents[path] = text

        if pending:
            # An empty topic seed is fine: every pending member seeds its own
            # topic, so unnamed group members with drifted projections are
            # rewritten here too (writer rule 5).
            writes = recompute_group(root, "", pending=pending, write_date=None)
            for path, new_text in writes:
                # Defense in depth: a generated or archived file is never
                # written by this tool, however it entered the batch.
                if is_generated_name(path.name):
                    continue
                try:
                    rel_parts = path.relative_to(root).parts
                except ValueError:
                    continue
                if any(part in ARCHIVE_DIRNAMES for part in rel_parts[:-1]):
                    continue
                try:
                    current = read_text_no_follow(path, root=root)
                except (LinkReadRefused, OSError, UnicodeDecodeError) as exc:
                    refused.append((path, str(exc)))
                    continue
                if path in currents and current != currents[path]:
                    refused.append((path, "changed while okf-project ran; run it again"))
                    continue
                if new_text == current:
                    # Only named targets count as "already canonical"; an
                    # unchanged bystander is not reportable progress.
                    if path in currents:
                        unchanged.append(path)
                    continue
                try:
                    write_text_inside(root, path, new_text)
                except OSError as exc:
                    refused.append((path, str(exc)))
                    continue
                written.append(path)

    return Report(
        written=sorted(written, key=_sort_key),
        unchanged=sorted(unchanged, key=_sort_key),
        refused=sorted(refused, key=lambda item: _sort_key(item[0])),
        skipped=sorted(skipped, key=_sort_key),
    )


@terminal_safe
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="memforge okf-project",
        description=(
            "Rewrite memories into the canonical 2.0 form, repairing "
            "projection drift. Never touches generated files or archives."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="memory files or folders (default: every configured memory folder)",
    )
    args = parser.parse_args(argv)

    # key -> {"root": Path, "whole": bool, "files": set[Path]}
    requests: dict[str, dict] = {}
    if not args.paths:
        for path in default_memory_paths():
            if os.path.isdir(path):
                key = os.path.normcase(str(path))
                requests[key] = {"root": Path(path), "whole": True, "files": set()}
    else:
        for raw in args.paths:
            path = os.path.abspath(os.path.expanduser(raw))
            if not os.path.isfile(path) and not os.path.isdir(path):
                print(
                    f"error: {visible(raw)} does not exist; nothing changed.",
                    file=sys.stderr,
                )
                return 2
            if os.path.isdir(path):
                root = find_store_root(Path(path))
                if Path(path) == root:
                    key = os.path.normcase(str(root))
                    requests[key] = {"root": root, "whole": True, "files": set()}
                else:
                    key = os.path.normcase(str(root))
                    entry = requests.setdefault(
                        key, {"root": root, "whole": False, "files": set()}
                    )
                    entry["files"].update(walk_memory_files(Path(path)))
            else:
                root = find_store_root(Path(os.path.dirname(path)))
                key = os.path.normcase(str(root))
                entry = requests.setdefault(
                    key, {"root": root, "whole": False, "files": set()}
                )
                entry["files"].add(Path(path))

    # Refuse a broken folder before anything is written anywhere.
    forms: dict[str, str] = {}
    for key, entry in requests.items():
        try:
            forms[key] = folder_form(entry["root"])
        except FolderFormatError as exc:
            print(
                f"error: {visible(exc)}; nothing changed.",
                file=sys.stderr,
            )
            return 2

    had_error = False
    total_written = total_unchanged = total_refused = total_skipped = 0
    for key, entry in requests.items():
        root = entry["root"]
        form = forms[key]
        if form == "1.x":
            print(
                f"{visible(root)} is a 1.x folder; okf-project only writes 2.0 "
                "folders, so nothing was changed. Run memforge migrate to move "
                "it to 2.0."
            )
            continue
        try:
            report = project(root, None if entry["whole"] else sorted(entry["files"]))
        # recompute_group raises before the first write, so nothing changed.
        except (FolderFormatError, OSError, ValueError) as exc:
            print(
                f"error: {visible(exc)}; nothing changed for {visible(root)}.",
                file=sys.stderr,
            )
            had_error = True
            continue

        def rel(path: Path) -> str:
            try:
                return path.relative_to(root).as_posix()
            except ValueError:
                return str(path)

        for path in report.written:
            print(f"projected {visible(rel(path))}")
        for path, reason in report.refused:
            print(f"refused {visible(rel(path))}: {visible(reason)}", file=sys.stderr)
        total_written += len(report.written)
        total_unchanged += len(report.unchanged)
        total_refused += len(report.refused)
        total_skipped += len(report.skipped)
        after_write(root)

    summary = (
        f"okf-project: {total_written} rewritten, "
        f"{total_unchanged} already canonical, {total_refused} refused"
    )
    if total_skipped > 0:
        summary += f", {total_skipped} skipped (no front matter)"
    print(summary)
    if had_error:
        return 2
    return 1 if total_refused else 0