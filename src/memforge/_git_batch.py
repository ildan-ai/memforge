"""One long-lived `git cat-file --batch` process per repository.

The history audit reads many objects: the file at each side of each commit, the
trees that show where a link sits. One git process per read costs more than the
read, so the audit asks a single process for every object, one request at a
time: a request line in, one answer out, and the next request only after the
answer was read. That order needs no polling of the pipes, so it behaves the
same on Windows, and it cannot fill both pipes at once.

An answer that cannot be trusted is an error, never an empty result: a reader
that exits, stops answering within `REQUEST_TIMEOUT` seconds, or answers out of
step raises `GitReaderError`. A missing object is a normal answer (`None`).
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections import OrderedDict
from typing import Optional, Sequence

# Seconds one request may take before the process is killed and the audit
# fails: a reader that stops answering must not pass the audit by silence.
REQUEST_TIMEOUT = 300.0
# Seconds between looks at the deadline.
_POLL = 0.5
# Bytes of object content kept for reuse, and the largest single object kept.
CACHE_BYTES = 64 * 1024 * 1024
CACHE_ITEM_BYTES = 4 * 1024 * 1024
# Largest blob read into memory: a memory or a link text. Git says how large an
# object is before it sends it, so a larger one is never read.
MAX_BLOB_BYTES = 16 * 1024 * 1024

_FULL_ID = re.compile(rb"^([0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_HEADER = re.compile(rb"^([0-9a-f]{40}|[0-9a-f]{64}) (blob|tree|commit|tag) ([0-9]+)$")


# A name no repository holds. After each answer it is asked for: git answers
# `missing` at once, so anything else on the pipe proves the stream is out of
# step (a second answer, a late one, or a partial one), whatever it looked like.
_SENTINEL = b"0" * 40


def git_text(data: bytes) -> str:
    """Text for bytes git printed (a path, a ref, an id). Bytes that are not
    UTF-8 become lone surrogates and come back unchanged from `git_bytes`.
    The same on every system: `os.fsdecode` uses another error handler on
    Windows and raises on such a name there."""
    return data.decode("utf-8", "surrogateescape")


def git_bytes(text: str) -> bytes:
    """The bytes `git_text` made `text` from."""
    return text.encode("utf-8", "surrogateescape")


class GitReaderError(RuntimeError):
    """The batch reader failed, so what it was asked for is unknown."""


class ObjectTooLarge(Exception):
    """The blob asked for is larger than the limit given with the request. The
    reader is still usable: it is restarted on the next request."""

    def __init__(self, oid: str, size: int) -> None:
        super().__init__(f"blob {oid[:12]} is {size} bytes")
        self.oid = oid
        self.size = size


def can_ask(spec: bytes) -> bool:
    """True when `spec` fits on one request line. A line break or a NUL ends or
    splits a request, so a name holding one is read by another route."""
    return bool(spec) and not (b"\n" in spec or b"\r" in spec or b"\0" in spec)


class GitBatchReader:
    """A `git cat-file --batch` process, started on the first request.

    `argv` is the whole command, `env` its environment. Close it with `close`
    (or use it as a context manager) on every exit path.
    """

    def __init__(self, argv: Sequence[str], env: dict[str, str],
                 timeout: Optional[float] = None) -> None:
        self._argv = list(argv)
        self._env = env
        self._timeout = timeout
        self._proc: Optional[subprocess.Popen] = None
        self._deadline: Optional[float] = None
        self._stop = threading.Event()
        self._watch_thread: Optional[threading.Thread] = None
        self._timed_out = False
        self._failed: Optional[str] = None

    def __enter__(self) -> "GitBatchReader":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- process life ------------------------------------------------------

    def _start(self) -> subprocess.Popen:
        if self._failed is not None:
            raise GitReaderError(self._failed)
        if self._proc is None:
            try:
                self._proc = subprocess.Popen(
                    self._argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, env=self._env,
                )
            except OSError as exc:
                self._failed = f"git cat-file --batch did not start ({type(exc).__name__})"
                raise GitReaderError(self._failed) from exc
            if self._watch_thread is None:
                self._watch_thread = threading.Thread(target=self._watch, daemon=True)
                self._watch_thread.start()
        return self._proc

    def _watch(self) -> None:
        while not self._stop.wait(_POLL):
            deadline = self._deadline
            if deadline is not None and time.monotonic() > deadline:
                self._timed_out = True
                self._kill()
                return

    def _kill(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def _fail(self, why: str) -> GitReaderError:
        """Stop the process and return the error to raise: after any failure
        the stream is out of step for good, so no later request is sent."""
        self._kill()
        if self._timed_out:
            why = (f"git cat-file --batch gave no answer within "
                   f"{self._timeout or REQUEST_TIMEOUT:g} seconds")
        self._failed = why
        self.close()
        return GitReaderError(why)

    def close(self) -> None:
        self._stop.set()
        self._stop_process()

    def _stop_process(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        finally:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

    # -- requests ----------------------------------------------------------

    def request(self, spec: bytes, max_blob: Optional[int] = None) -> Optional[tuple[str, str, bytes]]:
        """(object id, type, content) of what `spec` names, or None when git
        says it is missing or the name is ambiguous. Raises `GitReaderError`
        when the reader fails or answers out of step, and `ObjectTooLarge`
        when it is a blob over `max_blob` bytes (decided from the size git
        reports, before any content is read)."""
        if not can_ask(spec):
            raise ValueError("a request must be one line")
        proc = self._start()
        timeout = self._timeout if self._timeout is not None else REQUEST_TIMEOUT
        self._deadline = time.monotonic() + timeout
        try:
            return self._exchange(proc, spec, max_blob)
        finally:
            self._deadline = None

    def _exchange(self, proc: subprocess.Popen, spec: bytes, max_blob: Optional[int] = None) -> Optional[tuple[str, str, bytes]]:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(spec + b"\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            raise self._fail(self._gone(proc)) from None
        header = proc.stdout.readline(len(spec) + 256)
        if not header.endswith(b"\n"):
            raise self._fail(self._gone(proc) if not header else
                             "git cat-file --batch answered with a line that does not end")
        header = header[:-1]
        answer: Optional[tuple[str, str, bytes]] = None
        if header not in (spec + b" missing", spec + b" ambiguous"):
            found = _HEADER.match(header)
            if found is None:
                raise self._fail("git cat-file --batch answered out of step")
            if _FULL_ID.match(spec) and found.group(1) != spec.lower():
                # A request by object id is answered by that object, so
                # another id is the answer to some other request.
                raise self._fail("git cat-file --batch answered out of step")
            size = int(found.group(3))
            if max_blob is not None and found.group(2) == b"blob" and size > max_blob:
                # Stop the process instead of reading what is not wanted; the
                # next request starts a fresh one.
                self._kill()
                self._stop_process()
                raise ObjectTooLarge(found.group(1).decode("ascii"), size)
            body = _read_exactly(proc.stdout, size + 1)
            if body is None:
                raise self._fail(self._gone(proc))
            if body[-1:] != b"\n":
                raise self._fail("git cat-file --batch answered out of step")
            answer = (found.group(1).decode("ascii"), found.group(2).decode("ascii"), body[:-1])
        self._confirm(proc)
        return answer

    def _confirm(self, proc: subprocess.Popen) -> None:
        """Ask for the name no repository holds and read its answer: nothing
        else may be waiting on the pipe."""
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(_SENTINEL + b"\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            raise self._fail(self._gone(proc)) from None
        line = proc.stdout.readline(len(_SENTINEL) + 16)
        if not line:
            raise self._fail(self._gone(proc))
        if line != _SENTINEL + b" missing\n":
            raise self._fail("git cat-file --batch answered out of step")

    def _gone(self, proc: subprocess.Popen) -> str:
        try:
            code = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            return "git cat-file --batch stopped answering"
        return f"git cat-file --batch ended (exit status {code})"


def _read_exactly(stream, size: int) -> Optional[bytes]:
    """`size` bytes from `stream`, or None when it ends first."""
    chunks = []
    left = size
    while left > 0:
        chunk = stream.read(min(left, 1 << 20))
        if not chunk:
            return None
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


class ByteCache:
    """Recently read object content by object id, bounded in total bytes."""

    def __init__(self, limit: int = CACHE_BYTES, item_limit: int = CACHE_ITEM_BYTES) -> None:
        self._limit = limit
        self._item_limit = item_limit
        self._size = 0
        self._items: OrderedDict[str, bytes] = OrderedDict()

    def get(self, key: str) -> Optional[bytes]:
        value = self._items.get(key)
        if value is not None:
            self._items.move_to_end(key)
        return value

    def put(self, key: str, value: bytes) -> None:
        if len(value) > self._item_limit or key in self._items:
            return
        self._items[key] = value
        self._size += len(value)
        while self._size > self._limit and self._items:
            _, old = self._items.popitem(last=False)
            self._size -= len(old)
