"""The history audit reads a repository through one long-lived git process.

What it finds must not change with it: the same findings, for odd file names,
missing objects, replaced objects, linked work trees and a reader that fails.
A walk over more commits must not start more processes.
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from memforge.cli import _concurrency_audit as audit
from memforge.cli._concurrency_audit import tier2_findings
from memforge._git_batch import git_text
from tests._migrate_lab import git_lab, memory_text  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=True, input=stdin
    )
    return done.stdout.decode("utf-8", "replace").strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _memory(rev: int, status: str = "active") -> str:
    extra = "superseded_by: [mem-alpha-001]\n" if status == "superseded" else ""
    return memory_text(
        "Beta", "mem-beta-002", "Beta rule", f"Use beta {rev}.", status=status, extra=extra
    )


def _history(repo: Path, commits: int) -> None:
    """`commits` plain commits that edit, add and delete memory files."""
    (repo / "docs").mkdir(exist_ok=True)
    for n in range(commits):
        (repo / "beta.md").write_bytes(_memory(n).encode("utf-8"))
        (repo / f"m{n}.md").write_bytes(_memory(n + 100).replace("mem-beta-002", f"mem-x-{n}").encode())
        (repo / "docs" / "note.txt").write_text(f"note {n}\n", encoding="utf-8")
        if n >= 2:
            (repo / f"m{n - 2}.md").unlink()
        _commit(repo, f"work {n}")


# ---------------------------------------------------------------------------
# A longer history starts no more processes
# ---------------------------------------------------------------------------


def _processes_for(repo: Path) -> int:
    made: list[list[str]] = []

    class Counting(subprocess.Popen):
        def __init__(self, args, *a, **k):
            made.append(list(args))
            super().__init__(args, *a, **k)

    real = subprocess.Popen
    subprocess.Popen = Counting  # type: ignore[misc]
    try:
        tier2_findings(repo)
    finally:
        subprocess.Popen = real  # type: ignore[misc]
    return len(made)


def test_a_longer_history_starts_no_more_git_processes(git_lab, tmp_path) -> None:
    short, long_ = git_lab, tmp_path / "long"
    long_.mkdir()
    for repo in (long_,):
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "commit.gpgsign", "false")
    _history(short, 4)
    _history(long_, 24)

    assert _processes_for(long_) == _processes_for(short)


# ---------------------------------------------------------------------------
# What the walk finds does not depend on how names are spelled
# ---------------------------------------------------------------------------


def _tree_commit(repo: Path, parent: str | None, entries: dict[bytes, bytes]) -> str:
    """Commit a top-level tree built from objects, so a name no file system
    accepts can still be committed."""
    lines = b""
    for name, text in entries.items():
        oid = _git(repo, "hash-object", "-w", "--stdin", stdin=text)
        lines += b"100644 blob " + oid.encode() + b"\t" + name + b"\0"
    tree = subprocess.run(
        ["git", "-C", str(repo), "mktree", "-z"], input=lines, capture_output=True, check=True
    ).stdout.decode().strip()
    args = ["commit-tree", tree, "-m", "set"]
    if parent:
        args += ["-p", parent]
    commit = _git(repo, *args)
    _git(repo, "update-ref", "HEAD", commit)
    return commit


ODD_NAMES = [
    b"plain.md",
    b"line\nbreak.md",
    b"carriage\rreturn.md",
    b'quote"d.md',
    b" padded .md",
    b"caf\xc3\xa9.md",
    b"not-utf8-\xff.md",
    b"-dash.md",
    b":colon.md",
    b"*.md",
]


def _violating_names(repo: Path, name: bytes) -> list[str]:
    first = _tree_commit(repo, None, {name: _memory(0).encode()})
    _tree_commit(repo, first, {name: _memory(1, "superseded").encode()})
    return [m for s, m in tier2_findings(repo) if s == "BLOCKER" and "superseded" in m]


@pytest.mark.parametrize("name", ODD_NAMES, ids=[repr(n) for n in ODD_NAMES])
def test_a_violation_on_an_odd_file_name_is_reported(git_lab, name) -> None:
    found = _violating_names(git_lab, name)

    assert len(found) == 2, found
    # The audit's own decode, not os.fsdecode, which raises on such a name on Windows.
    assert all(git_text(name) in m for m in found), found


# ---------------------------------------------------------------------------
# Protections the single calls had
# ---------------------------------------------------------------------------


def _violation_repo(repo: Path) -> tuple[str, str]:
    (repo / "beta.md").write_bytes(_memory(0).encode())
    first = _commit(repo, "seed")
    (repo / "beta.md").write_bytes(_memory(1, "superseded").encode())
    bad = _commit(repo, "tidy")
    return first, bad


def test_a_replaced_blob_does_not_hide_a_violation(git_lab) -> None:
    repo = git_lab
    first, bad = _violation_repo(repo)
    before = _git(repo, "rev-parse", f"{first}:beta.md")
    after = _git(repo, "rev-parse", f"{bad}:beta.md")
    _git(repo, "replace", after, before)  # git now shows the new version as the old one

    found = [m for s, m in tier2_findings(repo) if s == "BLOCKER"]

    assert any(bad[:8] in m and "superseded" in m for m in found), found


def test_a_missing_object_is_left_unread_and_the_walk_goes_on(git_lab) -> None:
    repo = git_lab
    _first, bad = _violation_repo(repo)
    _git(repo, "config", "gc.auto", "0")
    after = _git(repo, "rev-parse", f"{bad}:beta.md")
    loose = repo / ".git" / "objects" / after[:2] / after[2:]
    loose.chmod(0o600)
    loose.unlink()

    findings = tier2_findings(repo)

    assert not any("FAILED" in m for _, m in findings), findings


def test_a_linked_work_tree_is_judged_like_its_repository(git_lab, tmp_path) -> None:
    repo = git_lab
    _violation_repo(repo)
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "--detach", str(linked))

    assert tier2_findings(linked) == tier2_findings(repo)


# ---------------------------------------------------------------------------
# A reader that fails fails the audit
# ---------------------------------------------------------------------------


def _fake_reader(monkeypatch, tmp_path: Path, body: str) -> None:
    from memforge import _git_batch

    script = tmp_path / "fake_reader.py"
    script.write_text(body, encoding="utf-8")

    class Fake(_git_batch.GitBatchReader):
        def __init__(self, argv, env, timeout=None):
            super().__init__([sys.executable, str(script)], env, timeout)

    monkeypatch.setattr(audit, "GitBatchReader", Fake)


@pytest.mark.parametrize(
    "script",
    [
        "import sys\nsys.exit(1)\n",
        "import sys\nsys.stdin.buffer.readline()\nsys.stdout.buffer.write(b'nonsense\\n')\n",
    ],
    ids=["dies", "answers out of step"],
)
def test_a_failed_reader_is_a_blocker_and_nothing_passes(git_lab, monkeypatch, tmp_path, script) -> None:
    repo = git_lab
    _violation_repo(repo)
    _fake_reader(monkeypatch, tmp_path, script)
    recorded = audit.LabelAudit()

    findings = tier2_findings(repo, label_audit=recorded)

    assert any(s == "BLOCKER" and "FAILED" in m and "NOT evaluated" in m for s, m in findings)
    assert recorded.unevaluated


def test_the_reader_is_closed_when_the_walk_is_interrupted(git_lab, monkeypatch) -> None:
    from memforge import _git_batch

    repo = git_lab
    _violation_repo(repo)
    made: list[subprocess.Popen] = []

    class Recording(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(_git_batch.subprocess, "Popen", Recording)
    monkeypatch.setattr(audit, "_label_walk", interrupted)

    with pytest.raises(KeyboardInterrupt):
        tier2_findings(repo)

    readers = [p for p in made if "--batch" in p.args]
    assert readers and all(p.poll() is not None for p in readers)


# ---------------------------------------------------------------------------
# The changed files come from one listing and equal the single calls'
# ---------------------------------------------------------------------------


def _records(repo: Path) -> list[tuple[str, list[str]]]:
    rows = _git(repo, "log", "-z", "--topo-order", "--reverse", "--pretty=format:%H%x00%P%x00%s")
    fields = rows.split("\0")
    return [(fields[i], fields[i + 1].split()) for i in range(0, len(fields), 3)]


def test_the_streamed_changed_files_equal_the_single_calls(git_lab) -> None:
    repo = git_lab
    _history(repo, 3)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "nothing changes")
    _git(repo, "mv", "beta.md", "moved beta.md")
    (repo / "moved beta.md").write_bytes(_memory(2).encode())
    _commit(repo, "a rename")
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "side.md").write_bytes(_memory(7).encode())
    _commit(repo, "on the side")
    _git(repo, "checkout", "-q", "-")
    (repo / "main.md").write_bytes(_memory(8).encode())
    _commit(repo, "on main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "side")
    top = audit._git_toplevel("git", repo)
    records = _records(repo)
    listed = audit._Repo("git", top)
    single = audit._Repo("git", top)
    listed.commits = [sha for sha, _ in records]
    listed.first_parent = {sha: parents[0] for sha, parents in records if parents}
    single.renamed = {}
    found_rename = False
    try:
        audit._preload_changed_paths(listed, listed.commits)
        assert set(listed.changed) == {sha for sha, _ in records}
        for sha, parents in records:
            assert audit._changed_paths(listed, sha, parents) == audit._changed_paths(
                single, sha, parents
            ), sha
            if len(parents) == 1:
                renamed = audit._renamed(single, parents[0], sha)
                assert audit._renamed(listed, parents[0], sha) == renamed, sha
                found_rename = found_rename or bool(renamed)
        assert found_rename
    finally:
        listed.close()
        single.close()


class _Stream:
    """A byte stream read in one piece, then at its end."""

    def __init__(self, data: bytes) -> None:
        self.chunks = [data, b""]

    def read(self, _size: int) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""


_META = b":100644 100644 aaaa bbbb M\0"


def test_a_listing_that_runs_out_of_step_keeps_only_what_it_verified() -> None:
    sha = ["1" * 40, "2" * 40, "3" * 40]
    data = b"".join([
        b"\x01" + sha[0].encode() + b"\0\n", _META, b"a.md\0",
        b"\x01" + sha[1].encode() + b"\0",
        b"\x01" + sha[2].encode() + b"\0",
    ])
    held: dict[str, list[str]] = {}

    # The second header is not the commit expected second.
    last = audit._read_listing(_Stream(data), [sha[0], sha[2], sha[1]], held)

    assert held == {sha[0]: [("M", [b"a.md"])]}
    assert last is None


def test_a_file_named_like_a_header_is_a_file_name() -> None:
    sha = ["1" * 40, "2" * 40]
    data = b"".join([
        b"\x01" + sha[0].encode() + b"\0\n", _META, b"\x01" + sha[1].encode() + b"\0",
        _META, b"\n:colon\0",
        b"\x01" + sha[1].encode() + b"\0",
    ])
    held: dict[str, list[str]] = {}

    last = audit._read_listing(_Stream(data), [sha[0], sha[1]], held)

    assert held == {sha[0]: [("M", [b"\x01" + sha[1].encode()]), ("M", [b"\n:colon"])]}
    assert last == (sha[1], [])


# ---------------------------------------------------------------------------
# The similarity of a memory to a deleted one is the one difflib gives
# ---------------------------------------------------------------------------


def _texts(rng: random.Random, length: int, alphabet: str) -> tuple[str, str]:
    first = "".join(rng.choice(alphabet) for _ in range(length))
    second = list(first)
    for _ in range(rng.randint(0, length // 2)):
        at = rng.randrange(len(second) + 1)
        kind = rng.random()
        if kind < 0.4 and second:
            second[min(at, len(second) - 1)] = rng.choice(alphabet)
        elif kind < 0.7:
            second.insert(at, rng.choice(alphabet))
        elif second:
            del second[min(at, len(second) - 1)]
    if rng.random() < 0.3:
        second = [rng.choice(alphabet) for _ in range(rng.randint(1, length))]
    return first, "".join(second) or "a"


@pytest.mark.parametrize("length,alphabet", [(40, "ab"), (80, "abcdefgh"), (400, "abcdefghijklmnopqrstuvwxyz  ")])
def test_similarity_is_the_one_difflib_gives(length, alphabet) -> None:
    import difflib

    rng = random.Random(length)
    for _ in range(300):
        old, new = _texts(rng, length, alphabet)
        matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
        alo = rng.randint(0, len(old))
        ahi = rng.randint(alo, len(old))
        blo = rng.randint(0, len(new))
        bhi = rng.randint(blo, len(new))
        assert tuple(matcher.find_longest_match(alo, ahi, blo, bhi)) == audit._longest_match(
            old, new, alo, ahi, blo, bhi
        )
        assert audit._longest_match(old, new, alo, ahi, blo, bhi, audit._seed_index(new)) == audit._longest_match(
            old, new, alo, ahi, blo, bhi
        )
        assert audit._similar(old, new) == (matcher.ratio() >= audit._GRAVE_SIMILARITY)
        assert audit._similar(old, new, audit._seed_index(new)) == audit._similar(old, new)


_EDGE_TEXTS = [
    "", "a", "b", "ab", "aa",
    "a" * 300, "a" * 200, "a" * 299 + "b",
    "ab" * 500, "ab" * 400 + "c", "ba" * 450,
    "the same text, " * 40, "the same text, " * 40,
    "\U0001f600\U0001f601" * 60, "\U0001f601\U0001f600" * 70 + "x",
    "é" * 50, "é" * 50,
    "line one\nline two\r\nline three\n" * 20,
    "x" * 7, "x" * 8, "x" * 9, "y" + "x" * 8, "x" * 8 + "y",
]


@pytest.mark.parametrize("old", _EDGE_TEXTS)
@pytest.mark.parametrize("new", _EDGE_TEXTS)
def test_similarity_matches_difflib_on_edge_texts(old, new) -> None:
    import difflib

    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    assert audit._similar(old, new) == (matcher.ratio() >= audit._GRAVE_SIMILARITY)
    assert audit._similar(old, new, audit._seed_index(new)) == audit._similar(old, new)
    for alo, ahi, blo, bhi in ((0, len(old), 0, len(new)), (0, len(old) // 2, len(new) // 3, len(new))):
        assert tuple(matcher.find_longest_match(alo, ahi, blo, bhi)) == audit._longest_match(
            old, new, alo, ahi, blo, bhi
        )
        assert audit._longest_match(old, new, alo, ahi, blo, bhi, audit._seed_index(new)) == audit._longest_match(
            old, new, alo, ahi, blo, bhi
        )


# ---------------------------------------------------------------------------
# Another process may repack or commit while the reader is running
# ---------------------------------------------------------------------------


def test_the_reader_survives_a_repack_and_a_commit_made_while_it_runs(git_lab) -> None:
    from memforge._git_batch import GitBatchReader

    repo = git_lab
    first, _bad = _violation_repo(repo)
    loose = _git(repo, "rev-parse", f"{first}:beta.md")
    argv = ["git", "-C", str(repo), "cat-file", "--batch"]
    with GitBatchReader(argv, dict(os.environ)) as reader:
        before = reader.request(f"{first}:beta.md".encode())
        assert before is not None and before[0] == loose
        # Pack every object and delete the loose ones, then add a commit.
        _git(repo, "repack", "-a", "-d", "-q")
        _git(repo, "prune-packed")
        (repo / "later.md").write_bytes(_memory(5).encode())
        _commit(repo, "later")
        assert reader.request(f"{first}:beta.md".encode()) == before
        assert reader.request(f"{first}^{{tree}}".encode()) is not None
        assert reader.request(b"0123456789abcdef0123456789abcdef01234567") is None
