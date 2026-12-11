#!/usr/bin/env python3
"""PostToolUse restore hook: put back the frontmatter Claude Code rewrote.

Measured with Claude Code 2.1.345: for a `.md` file under its
`autoMemoryDirectory`, the Write and Edit tools rewrite the frontmatter
BEFORE the bytes reach disk. Every top-level key except `name` and
`description` is moved under a `metadata:` mapping (which gains
`node_type: memory`, `originSessionId` and `modified`), a missing `name`
becomes `name: ""`, any other `name` becomes a slug of itself, and where the file already had the same key under
`metadata`, the NESTED value wins and the top-level value is lost. The body
is kept. MemForge reads the top level, so the memory then has no name, type
or tags. A file whose `metadata:` block already holds an `originSessionId`
is left alone: Claude Code then only updates `metadata.modified`.

This hook runs AFTER the write, when the damage is already on disk, but the
payload still carries what the model MEANT to write:

  - Write: `tool_input.content`.
  - Edit: `tool_response.originalFile` with `tool_response.oldString`
    replaced by `tool_response.newString` (once, or everywhere when
    `tool_response.replaceAll` is true).

From the two texts it computes the repaired file: the meant header, with
Claude Code's own keys (node_type/originSessionId/modified) under
`metadata:`, and the body on disk. Those keys are what makes Claude Code
leave the file alone on the NEXT edit, so the repair sticks. If the body or
the header values on disk are not the meant ones, something changed the file
after the tool wrote it, and the file is left as it stands.

Chaining: afterwards, ALWAYS (restored or not, in scope or not, error or
not), any command this hook was started with runs with the same payload on
stdin. Claude Code runs the hooks of one event in parallel, so a commit hook
registered beside this one could commit the file before it is restored;
passing the commit hook's command as arguments runs it after.

Fail-open, like every hook here: exit 0 always, nothing on stdout from this
hook itself, and one stderr line when an unexpected error, or a file that does
not match the payload, leaves a header unrestored. It must never block or raise.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

#: Upper bound on a file this hook will read and repair. Memory files are
#: prose with a small frontmatter block; a few megabytes is already far past
#: anything legitimate. Same bound, and the same reason, as the write gate.
MAX_VALIDATED_BYTES = 4 * 1024 * 1024

#: How long to wait for the store's write lock. Another MemForge command can hold
#: it across a git commit; waiting past Claude Code's own hook timeout would get
#: this hook killed before it starts the chained command.
LOCK_WAIT_SECONDS = 5

#: The keys a repaired `metadata:` block carries, in this order, so the next
#: Claude Code edit sees the shape it wrote itself and leaves the file alone.
_METADATA_KEYS: tuple[str, ...] = ("node_type", "originSessionId", "modified")


def _report_internal_error(exc: BaseException) -> None:
    """One stderr line naming the error class. The hook still exits 0 and
    still runs any chained command; the line is there so a repair that did
    not happen is not mistaken for one that was not needed."""
    print(
        f"restore-memory-header: internal error ({type(exc).__name__}); "
        "header not restored",
        file=sys.stderr,
    )


def _memory_roots() -> list[Path]:
    """Memory roots. An explicit env override WINS over the package default.

    Same shape as the write gate's resolver. It deliberately does NOT print
    the override announcement the gate prints: this hook's stderr contract is
    one line on an internal error and silence otherwise, so an operator can
    assert on it.
    """
    env = os.environ.get("MEMFORGE_MEMORY_ROOTS", "")
    roots = [Path(p).expanduser() for p in env.split(os.pathsep) if p.strip()]
    if roots:
        return roots
    try:
        from memforge.paths import default_memory_paths  # type: ignore

        return [Path(p) for p in default_memory_paths()]
    except Exception as exc:
        _report_internal_error(exc)
        return []


def _memory_scope(file_path: str) -> tuple[Path, Path] | None:
    """The (root, path) this hook may repair, or None when out of scope.

    The parent is resolved and the last component is not, so a file that is
    itself a symlink stays a symlink at `path` and the library's no-follow
    read refuses it instead of silently patching the target.
    """
    if not file_path.endswith(".md"):
        return None
    if os.path.basename(file_path) == "MEMORY.md":
        return None  # folder index, not a memory; no frontmatter by spec
    try:
        named = Path(file_path).expanduser()
        path = named.parent.resolve() / named.name
    except Exception:
        return None
    for root in _memory_roots():
        try:
            resolved_root = root.expanduser().resolve()
            path.relative_to(resolved_root)
        except Exception:
            continue
        return resolved_root, path
    return None


def _meant_text(data: dict[str, Any]) -> str | None:
    """What the model MEANT to write, from the hook payload."""
    tool = data.get("tool_name", "")
    tool_input = data.get("tool_input") or {}
    file_path = tool_input.get("file_path")
    if not isinstance(file_path, str) or not file_path:
        return None

    if tool == "Write":
        content = tool_input.get("content")
        return content if isinstance(content, str) else None

    if tool == "Edit":
        response = data.get("tool_response") or {}
        original = response.get("originalFile")
        old = response.get("oldString")
        new = response.get("newString")
        if not all(isinstance(part, str) for part in (original, old, new)):
            return None
        if old not in original:
            return None
        if not new and not old.endswith("\n") and old + "\n" in original:
            old += "\n"  # deleting a whole line takes its line break too
        if response.get("replaceAll") is True:
            return original.replace(old, new)
        return original.replace(old, new, 1)

    return None


def _header_lines(text: str) -> list[str]:
    """The frontmatter lines of ``text``, from the opening fence up to (not
    including) the closing one."""
    lines = text.split("\n")
    return lines[: lines.index("---", 1)]


def _with_claude_code_keys(header: list[str], own: dict[str, Any], kept: dict[str, Any]) -> list[str]:
    """``header`` with Claude Code's own keys (``own``) under ``metadata:``.

    These keys are what stops Claude Code from rewriting the file on the next
    edit: a `metadata:` block that holds an `originSessionId` is left alone
    (only `metadata.modified` changes). Keys the block already has (``kept``)
    stay as they are. A block written on one line (`metadata: {...}`) is not
    edited; the hook restores that file after each edit instead. The result can
    read differently from ``header`` where the header is written in an unusual
    way, so the caller checks it.
    """
    missing = [k for k in _METADATA_KEYS if isinstance(own.get(k), str) and k not in kept]
    if "metadata:" in header:
        at = header.index("metadata:") + 1
        following = header[at] if at < len(header) else ""
        indent = following[: len(following) - len(following.lstrip(" "))] or "  "
        block: list[str] = []
    elif kept or any(line.startswith("metadata:") for line in header):
        return header
    else:
        at, indent, block = len(header), "  ", ["metadata:"]
    block += [f"{indent}{key}: {json.dumps(own[key])}" for key in missing]
    return header[:at] + block + header[at:]


#: Access labels have no order, so neither of two can be called stricter.
_ACCESS_LABELS = {"access", "x-memforge-access"}
_LABELS = {"sensitivity", "x-memforge-sensitivity", *_ACCESS_LABELS}

#: Where an edited text has curly quotes, Claude Code writes the new text with
#: curly quotes but passes it to the hook with straight ones.
_STRAIGHT_QUOTES = str.maketrans("\u2018\u2019\u201c\u201d", "''\"\"")


def _slug(name: Any) -> str:
    """The form Claude Code gives a memory's `name`."""
    return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-") if name is not None else ""


def _straight(value: Any) -> Any:
    """``value`` with straight quotes when it is text, for comparing only."""
    return value.translate(_STRAIGHT_QUOTES) if isinstance(value, str) else value


def _is_stale(fm_disk: dict[str, Any], fm_meant: dict[str, Any]) -> bool:
    """True when the file does not hold the meant header, at the top level or
    moved under `metadata:`: a later write is on disk, and this payload must
    not undo it. Keys Claude Code sets itself say nothing either way. A key
    that was also meant under `metadata:` reads there as that nested value,
    which replaced the top-level one; a label is restored over that value only
    when it is the stricter one, since a newer write could hold it too."""
    from memforge.cli._config import tier_rank

    nested = fm_meant.get("metadata")
    expected = {**fm_meant}
    if isinstance(nested, dict):
        moved = {key: value for key, value in nested.items() if key not in fm_disk}
        expected.update(moved)
        for key in _LABELS & moved.keys() & fm_meant.keys():
            stricter = key not in _ACCESS_LABELS and tier_rank(fm_meant[key]) > tier_rank(moved[key])
            if fm_meant[key] != moved[key] and not stricter:
                return True
    held = {**fm_disk["metadata"], **fm_disk}
    unreliable = {"metadata", *_METADATA_KEYS}
    if held.get("name") in ("", _slug(expected.get("name"))):
        unreliable.add("name")  # Claude Code's placeholder, or its form of the meant name
    return any(
        _straight(held.get(key)) != _straight(expected.get(key))
        for key in held.keys() | expected.keys()
        if key not in unreliable
    )


def _reads_as(text: str, fm_meant: dict[str, Any], body: str) -> bool:
    """True when ``text`` parses to the meant top-level keys and ``body``."""
    from memforge.frontmatter import parse

    fm, read_body = parse(text)
    fm = fm or {}
    return read_body == body and all(fm.get(key) == value for key, value in fm_meant.items() if key != "metadata")


def _left_rewritten(text: str, meant: str) -> bool:
    """True when ``text`` still lacks, at the top level, a key that was meant
    to be there and that Claude Code moved."""
    from memforge.frontmatter import parse

    fm = parse(text)[0] or {}
    meta = fm.get("metadata")
    if not isinstance(meta, dict) or meta.get("node_type") != "memory":
        return False
    fm_meant = parse(meant.replace("\r\n", "\n").replace("\r", "\n"))[0] or {}
    return any(key not in fm for key in fm_meant)


def _hoist_type(base: str) -> str:
    """Insert `type: <value>` as the first frontmatter line when the top
    level has no `type` but `metadata.type` is a valid one.

    A memory written in Claude Code's own shape nests its type; MemForge
    reads the top level, so the nested valid type is hoisted to it.
    """
    from memforge.frontmatter import VALID_TYPES, parse

    fm, _body = parse(base)
    if not fm or "type" in fm:
        return base
    meta = fm.get("metadata")
    if not isinstance(meta, dict) or meta.get("type") not in VALID_TYPES:
        return base
    lines = base.split("\n")
    if not lines or lines[0] != "---":
        return base
    return "\n".join([lines[0], f"type: {meta['type']}"] + lines[1:])


def repaired(disk: str, meant: str) -> str:
    """The text the file SHOULD hold, given what is on disk and what the
    model meant to write. Pure: no I/O, no environment.

    Returns `disk` unchanged unless the disk file was demonstrably rewritten
    by Claude Code (a frontmatter mapping whose `metadata` carries
    `node_type: memory`) and the meant text describes the same body. When it
    does, the header is taken from the meant text (values, comments, quoting
    and order) with Claude Code's own keys under `metadata:`, and the body is
    the one on disk.
    """
    from memforge.frontmatter import parse

    meant = meant.replace("\r\n", "\n").replace("\r", "\n")
    fm_disk, body_disk = parse(disk)
    if not fm_disk:
        return disk
    meta = fm_disk.get("metadata")
    if not isinstance(meta, dict) or meta.get("node_type") != "memory":
        return disk  # not rewritten by Claude Code

    fm_meant, body_meant = parse(meant)
    if _straight(body_meant).strip("\n") != _straight(body_disk).strip("\n"):
        return disk  # something else changed the file since
    if not fm_meant or _is_stale(fm_disk, fm_meant):
        return disk

    base = disk
    if any(key != "metadata" and fm_disk.get(key) != value for key, value in fm_meant.items()):
        kept = fm_meant.get("metadata")
        header = _header_lines(meant)
        for candidate in (_with_claude_code_keys(header, meta, kept if isinstance(kept, dict) else {}), header):
            text = "\n".join([*candidate, "---", body_disk])
            if _reads_as(text, fm_meant, body_disk):
                base = text
                break
    return _hoist_type(base)


@contextlib.contextmanager
def _write_lock(root: Path) -> Iterator[None]:
    """The store's write lock, with a bounded wait where the platform has an
    alarm (not on Windows). The alarm is off before anything is written."""
    from memforge.bundle_write import holding

    if not hasattr(signal, "SIGALRM"):
        with holding(root):
            yield
        return

    def give_up(signum: int, frame: object) -> None:
        raise TimeoutError

    signal.signal(signal.SIGALRM, give_up)
    signal.alarm(LOCK_WAIT_SECONDS)
    try:
        with holding(root):
            signal.alarm(0)
            # An alarm that had just gone off must not raise during the write.
            signal.signal(signal.SIGALRM, lambda signum, frame: None)
            yield
    finally:
        signal.alarm(0)


def _restore_from_payload(data: dict[str, Any]) -> None:
    """Repair one file, if the payload names one this hook covers."""
    meant = _meant_text(data)
    if meant is None:
        return
    tool_input = data.get("tool_input") or {}
    file_path = tool_input.get("file_path") or ""
    scope = _memory_scope(file_path)
    if scope is None:
        return
    root, path = scope
    if path.stat().st_size > MAX_VALIDATED_BYTES:
        return  # same bound, and the same reason, as the write gate

    from memforge.discovery import read_text_no_follow, write_text_inside

    # Most edits need no repair, and those must not wait for the lock.
    disk = read_text_no_follow(path, root=root)
    text = repaired(disk, meant)
    if text != disk:
        with _write_lock(root):
            disk = read_text_no_follow(path, root=root)
            text = repaired(disk, meant)
            if text != disk:
                write_text_inside(root, path, text)
    if _left_rewritten(text, meant):
        print(
            "restore-memory-header: the file does not match what was written; header not restored",
            file=sys.stderr,
        )


def _run_chained(payload_bytes: bytes) -> None:
    """Run the command this hook was started with, with the payload on stdin.

    ALWAYS, including when nothing was restored, the file is out of scope, or
    an error happened: see the module docstring for why the ordering matters.
    """
    if len(sys.argv) <= 1:
        return
    try:
        subprocess.run(sys.argv[1:], input=payload_bytes, check=False)
    except OSError as exc:
        print(
            f"restore-memory-header: chained command did not start ({type(exc).__name__})",
            file=sys.stderr,
        )


def main() -> int:
    payload_bytes = sys.stdin.buffer.read()
    try:
        data = json.loads(payload_bytes.decode("utf-8") or "{}")
        if isinstance(data, dict):
            _restore_from_payload(data)
    except Exception as exc:
        _report_internal_error(exc)
    _run_chained(payload_bytes)
    return 0  # unconditionally: a restore hook must never block


if __name__ == "__main__":
    sys.exit(main())
