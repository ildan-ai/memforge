"""The batch reader behind the history audit: one process, one request at a
time, and a reader that fails is an error and never an empty answer.

The child processes here are small scripts that speak (or break) the
`git cat-file --batch` protocol, so each failure is exact and needs no git.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from memforge import _git_batch
from memforge._git_batch import ByteCache, GitBatchReader, GitReaderError, can_ask

OID = "a" * 40
OTHER = "b" * 40

# A scripted reader: each line on stdin is one request, and `ANSWERS` says what
# to write back for the request with that number (1 is the first).
_SCRIPT = textwrap.dedent(
    '''
    import sys, time
    ANSWERS = {answers!r}
    out = sys.stdout.buffer
    count = 0
    for line in sys.stdin.buffer:
        count += 1
        spec = line.rstrip(b"\\n")
        if spec == b"0" * 40:
            out.write(spec + b" missing\\n")
            out.flush()
            continue
        what = ANSWERS.get(count, ANSWERS.get(0))
        if what == "echo":
            body = spec
            out.write(b"%s blob %d\\n%s\\n" % ({oid!r}, len(body), body))
        elif what == "missing":
            out.write(spec + b" missing\\n")
        elif what == "die":
            out.write(b"%s blob 99\\nshort" % {oid!r})
            out.flush()
            sys.exit(3)
        elif what == "hang":
            time.sleep(60)
        elif what == "garbage":
            out.write(b"not a header\\n")
        elif what == "no-end":
            out.write(b"%s blob 3\\nabcX" % {oid!r})
        elif what == "other-id":
            out.write(b"%s blob 1\\nx\\n" % {other!r})
        elif what == "extra":
            out.write(b"%s blob 1\\nx\\nstray\\n" % {oid!r})
        elif what == "big":
            body = b"x" * (3 * 1024 * 1024)
            out.write(b"%s blob %d\\n%s\\n" % ({oid!r}, len(body), body))
        out.flush()
    '''
)


def _reader(tmp_path: Path, answers: dict, timeout: float | None = None) -> GitBatchReader:
    script = tmp_path / "reader.py"
    script.write_text(
        _SCRIPT.format(answers=answers, oid=OID.encode(), other=OTHER.encode()), encoding="utf-8"
    )
    env = {"PATH": ""}
    # Python before 3.11 cannot start on Windows without SYSTEMROOT.
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return GitBatchReader([sys.executable, str(script)], env, timeout=timeout)


def test_a_request_gets_the_content_the_reader_names(tmp_path) -> None:
    with _reader(tmp_path, {0: "echo"}) as reader:
        assert reader.request(b"rev:one") == (OID, "blob", b"rev:one")
        assert reader.request(b"rev:two") == (OID, "blob", b"rev:two")


def test_a_missing_object_is_none_and_the_reader_goes_on(tmp_path) -> None:
    with _reader(tmp_path, {1: "missing", 0: "echo"}) as reader:
        assert reader.request(b"rev:gone") is None
        assert reader.request(b"rev:here") == (OID, "blob", b"rev:here")


def test_a_reader_that_dies_in_an_answer_is_an_error(tmp_path) -> None:
    reader = _reader(tmp_path, {0: "die"})
    with pytest.raises(GitReaderError, match="ended"):
        reader.request(b"rev:one")
    # After a failure no request is sent: the stream cannot be trusted.
    with pytest.raises(GitReaderError):
        reader.request(b"rev:two")


def test_a_reader_that_stops_answering_is_an_error(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(_git_batch, "_POLL", 0.05)
    reader = _reader(tmp_path, {0: "hang"}, timeout=0.3)
    with pytest.raises(GitReaderError, match="no answer"):
        reader.request(b"rev:one")


@pytest.mark.parametrize("what", ["garbage", "no-end", "other-id", "extra"])
def test_an_answer_out_of_step_is_an_error(tmp_path, what) -> None:
    spec = OID.encode() if what == "other-id" else b"rev:one"
    reader = _reader(tmp_path, {0: what})
    with pytest.raises(GitReaderError, match="out of step"):
        reader.request(spec)


def test_a_reader_that_never_starts_is_an_error(tmp_path) -> None:
    reader = GitBatchReader([str(tmp_path / "no-such-program")], {})
    with pytest.raises(GitReaderError, match="did not start"):
        reader.request(b"rev:one")


def test_a_large_answer_does_not_fill_the_pipes(tmp_path) -> None:
    with _reader(tmp_path, {0: "big"}) as reader:
        got = reader.request(b"rev:" + b"p" * 200_000)
        assert got is not None and len(got[2]) == 3 * 1024 * 1024


def test_close_ends_the_process(tmp_path, monkeypatch) -> None:
    made: list[subprocess.Popen] = []

    class Recording(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(_git_batch.subprocess, "Popen", Recording)
    reader = _reader(tmp_path, {0: "echo"})
    reader.request(b"rev:one")
    assert made[0].poll() is None
    reader.close()
    assert made[0].poll() is not None


@pytest.mark.parametrize("spec", [b"", b"a\nb", b"a\rb", b"a\0b"])
def test_a_name_that_is_not_one_line_is_not_asked(spec) -> None:
    assert not can_ask(spec)
    with pytest.raises(ValueError):
        GitBatchReader(["unused"], {}).request(spec)


def test_the_content_cache_is_bounded() -> None:
    cache = ByteCache(limit=10, item_limit=6)
    cache.put("a", b"123456")
    cache.put("b", b"1234")
    assert cache.get("a") == b"123456"      # reading keeps `a` the newest
    cache.put("c", b"12345")                # over the limit: the oldest go first
    assert cache.get("b") is None
    assert cache.get("a") is None
    assert cache.get("c") == b"12345"
    cache.put("d", b"1234567")              # larger than one item may be
    assert cache.get("d") is None
