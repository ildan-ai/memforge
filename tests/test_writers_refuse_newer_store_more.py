"""Every remaining 1.x writer refuses a store whose `.memforge/config.yaml`
says `spec_version: "2.0.0"`: exit code 2, one stderr line naming the tool and
saying it writes 1.x stores only and that nothing was written, and the store
byte-identical afterwards. The same command on a 1.x store does its normal
work (the positive control, with a visible effect asserted).

Part B of two; the shape mirrors `tests/test_writers_refuse_newer_store.py`
without importing from it. Cases here: memory-link-rewriter (rename, upgrade),
memory-rollup create, memory-promote (either side the 2.0 store),
memforge-resolve, memforge-migrate-claim-block, the memory-watch commit path,
and the recall index cache.

Each shared case is a builder `(tmp_path, monkeypatch) -> (rc, folders,
effect)`: it seeds the store(s), snapshots them, runs the command once, and
returns the command's exit code, the folders to snapshot, and `effect(folders)`,
which is true exactly when the real work happened. The before snapshots ride
along on the effect function (`effect.before`, folder -> snapshot) so the
refusal test can prove the store is byte-identical without the builder growing
a second return value.
"""

from __future__ import annotations

import functools
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memforge import recall
from memforge.cli import link_rewriter
from memforge.cli import migrate_claim_block
from memforge.cli import promote
from memforge.cli import recall as recall_cli
from memforge.cli import resolve
from memforge.cli import rollup
from memforge.frontmatter import parse
from memforge.store_version import StoreRefused

# watch.py imports watchdog at module import time and exits when it is missing,
# so probe for it first and skip the whole module cleanly if absent.
if importlib.util.find_spec("watchdog") is None:
    pytest.skip("watchdog not installed", allow_module_level=True)

from memforge.cli import watch  # noqa: E402


TWO = 'spec_version: "2.0.0"\n'
ONE = 'spec_version: "1.0.0"\n'


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")


def _config(folder: Path, text: str) -> None:
    """Write `.memforge/config.yaml` in the store at `folder`."""
    path = folder / ".memforge" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _snapshot(folder: Path) -> dict[str, bytes]:
    """Every file under `folder` (`.git` skipped) as posix relpath -> bytes."""
    out: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        parts = Path(dirpath).relative_to(folder).parts
        if ".git" in parts:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            path = Path(dirpath) / name
            out[path.relative_to(folder).as_posix()] = path.read_bytes()
    return out


def _memory_text(name: str, uid: str) -> str:
    return (
        "---\n"
        f"name: {name}\n"
        f"description: fixture {name} memory\n"
        "type: feedback\n"
        f"uid: {uid}\n"
        "status: active\n"
        "sensitivity: internal\n"
        "---\n"
        f"\nBody for {name}.\n"
    )


def _write_memory(folder: Path, name: str, uid: str) -> None:
    (folder / f"{name}.md").write_bytes(_memory_text(name, uid).encode("utf-8"))


def _seed(folder: Path) -> None:
    """A small valid 1.x store: MEMORY.md pointing at two memory files."""
    (folder / "MEMORY.md").write_bytes(
        "# Memory Index\n"
        "\n"
        "- [Alpha](a.md): alpha memory\n"
        "- [Thing](feedback_thing.md): a thing\n".encode("utf-8")
    )
    _write_memory(folder, "a", "mem-a")
    _write_memory(folder, "feedback_thing", "mem-thing")


# ---------- case builders: (tmp_path, monkeypatch, *, refuse) -> (rc, folders, effect) ----------


def _case_rename(tmp_path: Path, monkeypatch, *, refuse: bool):
    folder = tmp_path / "store"
    folder.mkdir()
    _seed(folder)
    _config(folder, TWO if refuse else ONE)
    monkeypatch.setattr(sys, "argv", [
        "memory-link-rewriter", "--path", str(folder), "rename",
        str(folder / "a.md"), str(folder / "b.md"),
    ])
    folders = [folder]
    before = {f: _snapshot(f) for f in folders}
    rc = link_rewriter.main()

    def effect(folders):
        store = folders[0]
        return (store / "b.md").exists() and not (store / "a.md").exists()

    effect.before = before
    return rc, folders, effect


def _case_upgrade(tmp_path: Path, monkeypatch, *, refuse: bool):
    folder = tmp_path / "store"
    folder.mkdir()
    _seed(folder)
    # A memory that links to another memory of the folder by path; the target
    # has a uid, so `upgrade` rewrites the link to mem:<uid> form.
    (folder / "feedback_thing.md").write_bytes(
        (_memory_text("thing", "mem-thing")
         + "\nSee [alpha](a.md) for the alpha memory.\n").encode("utf-8")
    )
    _config(folder, TWO if refuse else ONE)
    monkeypatch.setattr(sys, "argv", [
        "memory-link-rewriter", "--path", str(folder), "upgrade",
    ])
    folders = [folder]
    before = {f: _snapshot(f) for f in folders}
    rc = link_rewriter.main()

    def effect(folders):
        text = (folders[0] / "feedback_thing.md").read_bytes()
        return b"mem:mem-a" in text and b"](a.md)" not in text

    effect.before = before
    return rc, folders, effect


def _case_rollup(tmp_path: Path, monkeypatch, *, refuse: bool):
    folder = tmp_path / "store"
    folder.mkdir()
    _seed(folder)
    _write_memory(folder, "b", "mem-b")
    _init_repo(folder)
    _config(folder, TWO if refuse else ONE)
    # Keep the create off the subprocess link-rewriter path, the way
    # tests/test_rollup.py does; the fallback move is what is under test.
    monkeypatch.setattr(rollup, "find_link_rewriter", lambda: None)
    monkeypatch.setattr(sys, "argv", [
        "memory-rollup", "--path", str(folder), "create", "--slug", "s",
        str(folder / "a.md"), str(folder / "b.md"),
    ])
    folders = [folder]
    before = {f: _snapshot(f) for f in folders}
    rc = rollup.main()

    def effect(folders):
        return (folders[0] / "s").is_dir()

    effect.before = before
    return rc, folders, effect


def _promote_fixture(tmp_path: Path, refuse_side: str | None):
    """Two git repositories as tests/test_promote.py builds them, the source
    seeded, plus `m.md` and its pointer line. `refuse_side` names which folder
    gets the 2.0 config ("source", "target") or None for both 1.x."""
    source = tmp_path / "src"
    target = tmp_path / "tgt"
    _init_repo(source)
    _init_repo(target)
    _seed(source)
    (source / "m.md").write_bytes(_memory_text("moved", "mem-moved").encode("utf-8"))
    index = source / "MEMORY.md"
    index.write_bytes(index.read_bytes() + b"- [Moved](m.md): moved memory\n")
    _config(source, TWO if refuse_side == "source" else ONE)
    _config(target, TWO if refuse_side == "target" else ONE)
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "seed")
    return source, target


def _case_promote_source(tmp_path: Path, monkeypatch, *, refuse: bool):
    source, target = _promote_fixture(tmp_path, "source" if refuse else None)
    folders = [source, target]
    before = {f: _snapshot(f) for f in folders}
    rc = promote.main([
        "m.md", "--source", str(source), "--target", str(target), "--yes",
    ])

    def effect(folders):
        src, tgt = folders
        return (tgt / "m.md").exists() and not (src / "m.md").exists()

    effect.before = before
    return rc, folders, effect


def _case_promote_target(tmp_path: Path, monkeypatch, *, refuse: bool):
    source, target = _promote_fixture(tmp_path, "target" if refuse else None)
    folders = [source, target]
    before = {f: _snapshot(f) for f in folders}
    rc = promote.main([
        "m.md", "--source", str(source), "--target", str(target), "--yes",
    ])

    def effect(folders):
        src, tgt = folders
        return (tgt / "m.md").exists() and not (src / "m.md").exists()

    effect.before = before
    return rc, folders, effect


def _resolve_member(folder: Path, name: str, uid: str) -> None:
    (folder / f"{name}.md").write_bytes(
        (
            "---\n"
            f"name: {name}\n"
            f"description: fixture {name}\n"
            "type: feedback\n"
            f"uid: {uid}\n"
            "status: active\n"
            "sensitivity: internal\n"
            "decision_topic: the-topic\n"
            "---\n"
            f"\nBody for {name}.\n"
        ).encode("utf-8")
    )


def _case_resolve(tmp_path: Path, monkeypatch, *, refuse: bool):
    # The git fixture and two-member group of tests/test_resolve.py: the repo
    # is the parent, the store is the `memory` subfolder.
    repo = tmp_path / "repo"
    _init_repo(repo)
    memory = repo / "memory"
    memory.mkdir()
    _resolve_member(memory, "feedback_a", "mem-a")
    _resolve_member(memory, "feedback_b", "mem-b")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    _config(memory, TWO if refuse else ONE)
    folders = [memory]
    before = {f: _snapshot(f) for f in folders}
    rc = resolve.main([
        "the-topic", "--memory-root", str(memory), "--winner-uid", "mem-b",
    ])

    def effect(folders):
        fm, _ = parse((folders[0] / "feedback_a.md").read_text(encoding="utf-8"))
        return fm.get("status") == "superseded"

    effect.before = before
    return rc, folders, effect


_LEGACY_MEMORY_MD = (
    "# Memory Index\n"
    "\n"
    "- [Alpha](a.md): alpha memory\n"
    "- [Thing](feedback_thing.md): a thing\n"
    "\n"
    "```yaml\n"
    "# memforge:competing-claims:begin\n"
    "- decision_topic: the-topic\n"
    "  status: competing\n"
    "  members:\n"
    "    - uid: mem-thing\n"
    "      status: active\n"
    "      file_path: feedback_thing.md\n"
    "# memforge:competing-claims:end\n"
    "```\n"
)


def _case_migrate(tmp_path: Path, monkeypatch, *, refuse: bool):
    folder = tmp_path / "store"
    folder.mkdir()
    _seed(folder)
    (folder / "MEMORY.md").write_bytes(_LEGACY_MEMORY_MD.encode("utf-8"))
    _config(folder, TWO if refuse else ONE)
    folders = [folder]
    before = {f: _snapshot(f) for f in folders}
    rc = migrate_claim_block.main(["--memory-root", str(folder)])

    def effect(folders):
        text = (folders[0] / "MEMORY.md").read_bytes()
        return b"  state: competing" in text and b"  status: competing" not in text

    effect.before = before
    return rc, folders, effect


def _cases(refuse: bool):
    return [
        ("rename", functools.partial(_case_rename, refuse=refuse),
         "memory-link-rewriter rename"),
        ("upgrade", functools.partial(_case_upgrade, refuse=refuse),
         "memory-link-rewriter upgrade"),
        ("rollup-create", functools.partial(_case_rollup, refuse=refuse),
         "memory-rollup create"),
        ("promote-source-2x", functools.partial(_case_promote_source, refuse=refuse),
         "memory-promote"),
        ("promote-target-2x", functools.partial(_case_promote_target, refuse=refuse),
         "memory-promote"),
        ("resolve", functools.partial(_case_resolve, refuse=refuse),
         "memforge-resolve"),
        ("migrate-claim-block", functools.partial(_case_migrate, refuse=refuse),
         "memforge-migrate-claim-block"),
    ]


REFUSAL_CASES = _cases(True)
ONE_X_CASES = [
    (name, builder, tool)
    for name, builder, tool in _cases(False)
    if name != "promote-target-2x"  # one positive control per command
]


# ---------- the shared refusal test and its 1.x positive control ----------


@pytest.mark.parametrize("case", REFUSAL_CASES, ids=[c[0] for c in REFUSAL_CASES])
def test_writer_refuses_a_2_0_store(case, tmp_path: Path, monkeypatch, capsys):
    name, builder, tool = case
    rc, folders, effect = builder(tmp_path, monkeypatch)

    assert rc == 2
    err = capsys.readouterr().err
    lines = [line for line in err.splitlines() if line.strip()]
    assert len(lines) == 1, err
    assert tool in lines[0]
    assert "writes 1.x stores only" in lines[0]
    assert "Nothing was written." in lines[0]
    assert not effect(folders)
    for folder in folders:
        assert _snapshot(folder) == effect.before[folder], name


@pytest.mark.parametrize("case", ONE_X_CASES, ids=[c[0] for c in ONE_X_CASES])
def test_writer_still_works_on_a_1_x_store(case, tmp_path: Path, monkeypatch):
    name, builder, tool = case
    rc, folders, effect = builder(tmp_path, monkeypatch)

    assert rc == 0, (name, tool)
    assert effect(folders), (name, tool)


# ---------- the watcher (its own shape: no exit code from _commit) ----------


def _watch_repo(tmp_path: Path, refuse: bool) -> Path:
    repo = tmp_path / "watchrepo"
    _init_repo(repo)
    (repo / "seed.md").write_bytes(b"seed\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    (repo / "new.md").write_bytes(b"a new memory\n")
    _config(repo, TWO if refuse else ONE)
    return repo


def test_watcher_debouncer_refuses_a_2_0_store(tmp_path: Path, capsys):
    repo = _watch_repo(tmp_path, refuse=True)
    before = _git(repo, "rev-list", "--count", "HEAD").stdout.strip()

    watch.CommitDebouncer(repo, 10, True)._commit()

    assert _git(repo, "rev-list", "--count", "HEAD").stdout.strip() == before
    assert "?? new.md" in _git(repo, "status", "--porcelain").stdout
    err = capsys.readouterr().err
    assert "not committing" in err
    assert "writes 1.x stores only" in err


def test_watcher_debouncer_commits_a_1_x_store(tmp_path: Path):
    repo = _watch_repo(tmp_path, refuse=False)

    watch.CommitDebouncer(repo, 10, True)._commit()

    assert _git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "2"
    committed = _git(repo, "show", "--name-only", "--format=", "HEAD").stdout
    assert "new.md" in committed


def test_watch_main_refuses_a_2_0_store(tmp_path: Path, monkeypatch, capsys):
    repo = _watch_repo(tmp_path, refuse=True)
    monkeypatch.setattr(sys, "argv", ["memory-watch", "--path", str(repo)])

    class _NoObserver:
        """Stands in for the real observer: starting one means the store was not refused."""

        def schedule(self, *args, **kwargs) -> None:
            return None

        def start(self) -> None:
            raise AssertionError("an observer was started on a store that must be refused")

    monkeypatch.setattr(watch, "Observer", _NoObserver)

    rc = watch.main()

    assert rc == 2
    err = capsys.readouterr().err
    assert "skip:" in err
    assert "writes 1.x stores only" in err


# ---------- the recall index cache (its own shape: raised / returned) ----------


def _recall_store(tmp_path: Path, refuse: bool) -> Path:
    store = tmp_path / "recallstore"
    store.mkdir()
    _seed(store)
    _config(store, TWO if refuse else ONE)
    return store


def test_recall_write_index_refuses_a_2_0_store(tmp_path: Path):
    store = _recall_store(tmp_path, refuse=True)
    payload = recall.build_index(store)

    with pytest.raises(StoreRefused):
        recall.write_index(store, payload)

    assert not (store / ".memforge" / "recall-index.json").exists()


def test_recall_write_index_writes_a_1_x_store(tmp_path: Path):
    store = _recall_store(tmp_path, refuse=False)
    payload = recall.build_index(store)

    out = recall.write_index(store, payload)

    assert out == store / ".memforge" / "recall-index.json"
    assert out.exists()


def test_recall_current_index_reads_a_2_0_store_without_creating_the_cache(
    tmp_path: Path,
):
    store = _recall_store(tmp_path, refuse=True)

    payload, _warning = recall.current_index(store)

    assert isinstance(payload, dict)
    assert not (store / ".memforge" / "recall-index.json").exists()


def test_recall_cli_force_rebuild_answers_a_2_0_store_without_the_cache(
    tmp_path: Path,
):
    store = _recall_store(tmp_path, refuse=True)

    rc = recall_cli.main([
        "--path", str(store), "--rebuild", "--force-rebuild", "thing",
    ])

    assert rc == 0
    assert not (store / ".memforge" / "recall-index.json").exists()