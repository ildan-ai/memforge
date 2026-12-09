# Tell a 1.x writer whether it may write a store, from the ``spec_version``
# value in the store's ``.memforge/config.yaml``.
#
# Spec ref: §"Config file (`.memforge/config.yaml`)". A 1.x writer can only
# produce 1.x stores, so before it touches anything it must know the format of
# the store it was pointed at. The config is store content, i.e. untrusted
# input: it is read bounded (no pipe reads, a byte cap, UTF-8 only) and every
# value echoed into a message goes through :func:`visible`.
#
# Boundary: this check keeps a well-behaved 1.x tool from writing a store it does
# not understand. It is not access control. Someone who can edit files in the store
# can change the config, or write the memory files directly, so the check reads the
# working-tree config once per call and does not hold a lock between check and write.
# A changed marker that was committed is reported afterwards by the commit-log audit, as a
# config edit outside a `memforge: config` or `memforge: migrate` commit. A change made and
# undone without a commit leaves nothing for the audit to report.

from __future__ import annotations

import math
import os
import re
import stat
import sys
from pathlib import Path
from typing import Iterable, Optional

from memforge._terminal import visible
from memforge.frontmatter import MAX_FRONTMATTER_BYTES

__all__ = [
    "GENERATED_NAMES",
    "READ_NOTICE_MARK",
    "StoreRefused",
    "check_writable",
    "is_generated_name",
    "notice_if_2_x",
    "refuse_writes",
    "require_writable",
    "spec_major",
    "store_config_value",
    "store_is_2_x",
]

# The recall hook matches this phrase to forward the notice, so the notice text and the hook move together.
READ_NOTICE_MARK = "is a MemForge 2.x store"


class StoreRefused(OSError):
    """A writer was refused because of the store's format or config.  Subclasses OSError on
    purpose: callers that already treat OSError as "this store cannot be written" (the recall
    cache writer) then answer from memory and never fail."""

    exit_code = 2


_VERSION_RE = re.compile(
    r"([0-9]+)(?:\.[0-9]+){0,2}(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)


def spec_major(value: object) -> Optional[int]:
    """The major version of a config ``spec_version`` value, or None for the
    absent/None key of a 1.x store.

    bool is checked before int because it is an int subclass: True would
    otherwise read as major 1. Floats accept a whole-number config written
    unquoted by YAML (``1.0``), but reject NaN, infinities and negatives,
    which say nothing about a version. Strings are full-matched so trailing
    junk, surrounding whitespace and Unicode digits are refused rather than
    half-parsed. Anything that does not parse raises ValueError: the caller
    must not guess a format it cannot tell.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("not a version")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("not a version")
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            raise ValueError("not a version")
        return int(value)
    if isinstance(value, str):
        match = _VERSION_RE.fullmatch(value)
        if match is None:
            raise ValueError("not a version")
        try:
            return int(match.group(1))
        except ValueError:
            raise ValueError("not a version") from None
    raise ValueError("not a version")


class _ConfigUnreadable(Exception):
    """Private. `.reason` (str) says why the config cannot be read; `.path` is the config
    path (Path) or None."""

    def __init__(self, reason: str, path: "Path | None" = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.path = path


def _config_text(path: Path) -> str:
    """Read the config for the check, bounded the way untrusted store content
    is read everywhere else.

    Opened with non-blocking, no-controlling-terminal flags and checked with
    fstat before any byte is read, so a named pipe or device planted at
    config.yaml is refused as "not a regular file" instead of being read (a
    pipe would block the writer on a FIFO someone controls). Reading stops at
    one byte past the frontmatter limit, which is enough to call a file over
    the limit without holding it in memory.

    O_BINARY (Windows only) keeps the C runtime from translating newlines or
    stopping at a Ctrl-Z, so the check reads the same bytes every other reader
    of the config reads.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _ConfigUnreadable(str(exc), path) from exc
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise _ConfigUnreadable("it is not a regular file", path)
            limit = MAX_FRONTMATTER_BYTES + 1
            chunks: list[bytes] = []
            total = 0
            while total < limit:
                chunk = os.read(fd, limit - total)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
        except OSError as exc:
            raise _ConfigUnreadable(str(exc), path) from exc
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > MAX_FRONTMATTER_BYTES:
        raise _ConfigUnreadable(f"it is over the {MAX_FRONTMATTER_BYTES}-byte limit", path)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _ConfigUnreadable("it is not valid UTF-8", path) from exc


_isjunction = getattr(os.path, "isjunction", None)  # Python 3.12+; a junction is not a symbolic link


def _is_reparse_point(path: Path) -> bool:
    """True for a Windows reparse point (a junction or a link) on any Python version; False elsewhere or when ``path`` cannot be examined."""
    try:
        attributes = os.lstat(path).st_file_attributes  # type: ignore[attr-defined]
    except (OSError, AttributeError):
        return False
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _is_dead_link(path: Path) -> bool:
    """True when ``path`` is a link or junction that does not lead to a folder (a loop, or a missing target)."""
    is_link = os.path.islink(path) or (_isjunction is not None and _isjunction(path)) or _is_reparse_point(path)
    return is_link and not os.path.isdir(path)


def _find_config(folder: str | os.PathLike[str]) -> Optional[Path]:
    """The nearest ``.memforge/config.yaml`` at or above ``folder``, or None.

    Unlike the config loader's finder, an entry that EXISTS counts as the config whatever it is
    (a folder, a named pipe, a dangling link): the caller then fails to read it as a regular file
    and refuses the write, instead of reading "no config" as a 1.x store. An entry that cannot
    even be examined (a folder on the way cannot be searched) is the same refusal. A link or
    junction that survives resolution (a link loop on a platform whose resolver does not raise)
    is the same refusal. A .memforge entry that is a link or junction leading nowhere (a loop,
    or a missing target) is the same refusal.
    """
    try:
        here = Path(folder).resolve()
    except (OSError, RuntimeError) as exc:
        # A link loop on the way is a RuntimeError before Python 3.13 and an OSError after.
        raise _ConfigUnreadable(str(exc)) from exc
    for directory in [here, *here.parents]:
        # A resolved path contains no link or junction; a surviving one means resolution did not complete.
        if os.path.islink(directory) or (_isjunction is not None and _isjunction(directory)):
            raise _ConfigUnreadable("a link on the way could not be resolved")
        candidate = directory / ".memforge" / "config.yaml"
        try:
            os.lstat(candidate)
        except (FileNotFoundError, NotADirectoryError):
            if _is_dead_link(directory / ".memforge"):
                raise _ConfigUnreadable("the .memforge entry is a link that does not lead to a folder", directory / ".memforge")
            continue
        except OSError as exc:
            raise _ConfigUnreadable(str(exc), candidate) from exc
        return candidate
    return None


def store_config_value(folder: str | os.PathLike[str]) -> tuple[Optional[Path], object]:
    """The ``(config_path, raw_spec_version)`` for the store at ``folder``.

    Walks up from the folder with its own finder (:func:`_find_config`), so a
    subfolder of a store resolves to the store's config. Unlike the config
    loader's finder, an existing non-regular entry (a folder, a named pipe, a
    dangling link) is returned as the config, so the caller fails to read it
    as a regular file and refuses the write rather than treating it as absent.
    """
    path = _find_config(folder)
    if path is None:
        return (None, None)
    text = _config_text(path)
    from memforge.frontmatter import load_bounded

    try:
        loaded = load_bounded(text)
    except Exception as exc:
        raise _ConfigUnreadable("it cannot be parsed", path) from exc
    if text == "" or loaded is None:
        return (path, None)
    if not isinstance(loaded, dict):
        raise _ConfigUnreadable("it is not a mapping", path)
    return (path, loaded.get("spec_version"))


def _shown(raw: object) -> str:
    """A config value for a message: escaped, repr'd, and cut so a huge value
    cannot flood the terminal. ``...`` marks the cut."""
    text = visible(repr(raw))
    if len(text) > 64:
        return text[:64] + "..."
    return text


def _cut(reason: str) -> str:
    text = visible(reason)
    if len(text) > 120:
        return text[:120]
    return text


def check_writable(folder: str | os.PathLike[str], tool: str) -> None:
    """Raise :class:`StoreRefused` unless the store at ``folder`` is a 1.x
    store this 1.x writer may write.

    A missing config is a 1.x store (the field did not exist yet), so it
    passes. A config that cannot be read, or a ``spec_version`` that does not
    parse, refuses the write: the format cannot be told, and writing a 1.x
    file into a newer store would corrupt it. A major of 2 or more refuses
    with the upgrade instruction. Every message names the tool and ends with
    "Nothing was written." so the operator knows the store is untouched.
    """
    try:
        path, raw = store_config_value(folder)
    except _ConfigUnreadable as exc:
        where = visible(exc.path) if exc.path is not None else ".memforge/config.yaml"
        raise StoreRefused(
            f"error: {tool}: cannot read the store's config {where} "
            f"({_cut(exc.reason)}), so its format cannot be told. Nothing was written."
        ) from exc
    if path is None:
        return
    try:
        major = spec_major(raw)
    except ValueError:
        raise StoreRefused(
            f"error: {tool}: spec_version {_shown(raw)} in {visible(path)} is not a "
            'version, so the store\'s format cannot be told. Set it to a version such '
            'as "1.0.0" and run this again. Nothing was written.'
        ) from None
    if major is None or major < 2:
        return
    from memforge import __version__

    raise StoreRefused(
        f"error: {tool}: {visible(path)} says spec_version {_shown(raw)}, a MemForge "
        f"{major}.x store, and MemForge {__version__} writes 1.x stores only. Upgrade "
        "MemForge (pip install --upgrade ildan-memforge), then run this again. "
        "Nothing was written."
    )


def refuse_writes(folders: Iterable[str | os.PathLike[str]], tool: str) -> Optional[int]:
    """Check every folder BEFORE the caller touches anything.

    Prints the first refusal to standard error and returns its exit code, so
    the caller can ``return`` it before creating or changing a file. None
    means every folder is writable. Duplicate folders are checked once, since
    the second check would ask the same question of the same bytes.
    """
    seen: set[str] = set()
    for folder in folders:
        key = os.path.abspath(os.fspath(folder))
        if key in seen:
            continue
        seen.add(key)
        try:
            check_writable(folder, tool)
        except StoreRefused as exc:
            print(str(exc), file=sys.stderr)
            return 2
    return None


def require_writable(folder: str | os.PathLike[str], tool: str) -> None:
    """The raising form of :func:`check_writable`, for library code that wants
    the same refusal without an exit code."""
    check_writable(folder, tool)


def store_is_2_x(folder: str | os.PathLike[str]) -> bool:
    """True iff the store at ``folder`` has a config whose spec_version major
    is 2 or more.

    For readers, so it never raises: an unreadable config or a value that does
    not parse gives False. Readers keep reading a store they cannot classify;
    only writers refuse.
    """
    try:
        path, raw = store_config_value(folder)
    except Exception:
        return False
    if path is None:
        return False
    try:
        major = spec_major(raw)
    except ValueError:
        return False
    return major is not None and major >= 2


def _write_stderr_notice(text: str) -> None:
    """Write one line to standard error with a single descriptor write, never through the
    buffered stream. A failed buffered write leaves its bytes in the buffer and the
    interpreter flushes them again at exit, which fails and turns a notice into a changed
    exit code (a full pipe nobody drains, a full disk). A failed descriptor write leaves
    nothing behind, so any OSError is simply dropped. The stream is flushed first so
    earlier stderr output keeps its order; a stream with no descriptor of its own (a
    capture object) is written through directly."""
    stream = sys.stderr
    if stream is None:
        return
    try:
        stream.flush()
    except Exception:
        pass
    try:
        fd = stream.fileno()
    except Exception:
        fd = None
    if fd is None:
        try:
            stream.write(text + "\n")
            stream.flush()
        except Exception:
            pass
        return
    try:
        os.write(fd, (text + "\n").encode("utf-8", "replace"))
    except OSError:
        pass


def notice_if_2_x(folders: Iterable[str | os.PathLike[str]], tool: str) -> None:
    """The read-side counterpart of :func:`refuse_writes`: warn a 1.x reader
    meeting a 2.x store instead of refusing it.

    The notice goes to standard error only, so standard output and the exit
    code stay exactly what the read produced. One line is printed per distinct
    folder. The whole body is guarded so a reader keeps working on a store it
    cannot classify.
    """
    try:
        seen: set[str] = set()
        for folder in folders:
            key = os.path.abspath(os.fspath(folder))
            if key in seen:
                continue
            seen.add(key)
            if store_is_2_x(folder):
                from memforge import __version__

                _write_stderr_notice(
                    f"{tool}: {visible(folder)} {READ_NOTICE_MARK}; this MemForge {__version__} "
                    "does not read all of its format, so what it returns may be empty or "
                    "incomplete. Upgrade MemForge (pip install --upgrade ildan-memforge)."
                )
    except Exception:
        return None


GENERATED_NAMES: frozenset[str] = frozenset({"index.md", "log.md"})


def is_generated_name(name: str) -> bool:
    """True for the file names the tools generate, so callers can skip them
    when walking store content written by operators."""
    return name.lower() in GENERATED_NAMES

