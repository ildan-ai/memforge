"""Tests for memforge.bundle_verify."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from memforge.bundle_build import build
from memforge.bundle_verify import verify, verify_and_commit

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="needs git for worktree tests",
)

GIT = shutil.which("git") or "git"


def _git(repo: Path, *args: str, input: bytes | None = None) -> str:
    result = subprocess.run(
        [GIT, "-C", str(repo), *args],
        capture_output=True, text=False, check=True, timeout=60,
        input=input,
    )
    return result.stdout.decode("utf-8")


def _write_memory(folder: Path, filename: str, body: str = "Content.\n",
                  **fm: object) -> None:
    yaml_block = yaml.dump(dict(fm), default_flow_style=False).strip()
    (folder / filename).write_text(
        f"---\n{yaml_block}\n---\n\n{body}", encoding="utf-8",
    )


def _write_config(folder: Path, **config: object) -> None:
    (folder / ".memforge").mkdir(parents=True, exist_ok=True)
    with (folder / ".memforge" / "config.yaml").open("w") as f:
        yaml.dump(config, f)


@pytest.fixture
def git_lab(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _store_with_archive(repo: Path, subfolder: str | None = None) -> Path:
    """Commit a 1.x store with live memories, archive/, a live file linking
    to archived memory, and .memforge/config.yaml."""
    store = repo / subfolder if subfolder else repo
    store.mkdir(parents=True, exist_ok=True)

    _write_memory(store, "brainstorm.md", body="Ideas.\n",
        name="Brainstorm", description="Ideas", type="feedback",
        uid="mem-brainstorm-001", sensitivity="internal",
        status="active", triggers=["idea", "think"],
        tags=["creativity", "planning"])
    _write_memory(store, "classified.md", body="Secret.\n",
        name="Classified", description="Secret project", type="reference",
        uid="mem-classified-002", sensitivity="restricted", status="active")
    _write_memory(store, "team_only.md", body="Team-only.\n",
        name="TeamOnly", description="Team access", type="decision",
        uid="mem-team-003", sensitivity="internal", status="active",
        access="team-a")

    (store / "sub").mkdir(parents=True, exist_ok=True)
    _write_memory(store / "sub", "sub_memory.md", body="Sub.\n",
        name="SubMemory", description="Sub", type="reference",
        uid="mem-sub-004", sensitivity="internal", status="active")

    (store / "MEMORY.md").write_text(
        "# Index\n\n"
        "- [B](brainstorm.md)\n- [C](classified.md)\n"
        "- [T](team_only.md)\n- [S](sub/sub_memory.md)\n",
        encoding="utf-8")
    archive = store / "archive"
    archive.mkdir()
    _write_memory(archive, "old_ref.md", body="Archived.\n",
        name="OldRef", description="Old", type="reference",
        uid="mem-oldref-010")
    (archive / "notes.txt").write_text("Notes.\n", encoding="utf-8")
    _write_memory(store, "references_old.md",
        body="See [old](archive/old_ref.md) for details.\n",
        name="ReferencesOld", description="Refs", type="reference",
        uid="mem-refs-005", sensitivity="internal", status="active")
    (store / "MEMORY.md").write_text(
        (store / "MEMORY.md").read_text("utf-8")
        + "- [R](references_old.md)\n", encoding="utf-8")
    _write_config(store, spec_version="1.5")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return store


class TestCleanStore:
    def test_clean_root(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            failures = verify(bt)
        assert len(failures) == 0, str([(f.code, f.path) for f in failures])

    def test_clean_subfolder(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab, subfolder="memories")
        with build(store) as bt:
            failures = verify(bt)
        assert len(failures) == 0, str([(f.code, f.path) for f in failures])


class TestVerifyAndCommit:
    def test_returns_sha(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            result = verify_and_commit(bt)
        assert result.commit is not None
        assert len(result.commit) == 40

    def test_parent_and_subject(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        base = _git(git_lab, "rev-parse", "HEAD").strip()
        with build(store) as bt:
            result = verify_and_commit(bt)
        sha = result.commit
        assert sha is not None
        cat = _git(git_lab, "cat-file", "-p", sha)
        parent_line = next(l for l in cat.splitlines() if l.startswith("parent "))
        assert parent_line.split(None, 1)[1] == base
        msg_start = cat.index("\n\n") + 2
        assert cat[msg_start:].splitlines()[0] == "memforge: migrate 2.0"

    def test_allowed_paths(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            result = verify_and_commit(bt)
        sha = result.commit
        assert sha is not None
        shown = _git(git_lab, "show", "--name-only", "--no-renames",
                      "--format=", sha).splitlines()
        assert len(shown) > 0
        for p in shown:
            assert not p.startswith("../")

    def test_original_unchanged(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        before_status = _git(git_lab, "status", "--porcelain")
        before_head = _git(git_lab, "rev-parse", "HEAD").strip()
        before_bytes = {}
        for dirpath, dirs, files in os.walk(git_lab, followlinks=False):
            dirs[:] = [d for d in dirs if d != ".git"]
            for fn in sorted(files):
                full = Path(dirpath) / fn
                rel = os.path.relpath(full, git_lab).replace(os.sep, "/")
                if ".git" not in rel.split("/"):
                    before_bytes[rel] = full.read_bytes()
        with build(store) as bt:
            result = verify_and_commit(bt)
        assert result.commit is not None
        assert _git(git_lab, "status", "--porcelain") == before_status
        assert _git(git_lab, "rev-parse", "HEAD").strip() == before_head
        for dirpath, dirs, files in os.walk(git_lab, followlinks=False):
            dirs[:] = [d for d in dirs if d != ".git"]
            for fn in sorted(files):
                full = Path(dirpath) / fn
                rel = os.path.relpath(full, git_lab).replace(os.sep, "/")
                if ".git" not in rel.split("/"):
                    assert full.read_bytes() == before_bytes[rel]


class TestWorktreeCleanup:
    def test_verify_cleaned(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        before = _git(git_lab, "worktree", "list", "--porcelain").count("worktree ")
        with build(store) as bt:
            verify(bt)
        after = _git(git_lab, "worktree", "list", "--porcelain").count("worktree ")
        assert after == before

    def test_verify_and_commit_cleaned(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        before = _git(git_lab, "worktree", "list", "--porcelain").count("worktree ")
        with build(store) as bt:
            verify_and_commit(bt)
        after = _git(git_lab, "worktree", "list", "--porcelain").count("worktree ")
        assert after == before


# -- Tamper tests --------------------------------------------------------------


class TestTamperBrokenLink:
    def test_broken_link(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            idx = bt.folder / "index.md"
            t = idx.read_text("utf-8")
            t2 = t.replace("brainstorm.md", "nope.md")
            assert t2 != t
            idx.write_text(t2, encoding="utf-8")
            f = verify(bt)
        assert any(x.code == "unresolved_link" for x in f)


class TestTamperOkfVersionMissing:
    def test_okf_version_missing(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            idx = bt.folder / "index.md"
            t = idx.read_text("utf-8")
            t2 = t.replace('okf_version: "0.3"', "")
            assert t2 != t
            idx.write_text(t2, encoding="utf-8")
            f = verify(bt)
        assert any(x.code == "audit_okf_version_missing" for x in f)


class TestTamperSensitivityNotPreserved:
    def test_bare_changed(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            p = bt.folder / "brainstorm.md"
            t = p.read_text("utf-8")
            t2 = t.replace("\nsensitivity: internal\n",
                           "\nsensitivity: restricted\n", 1)
            assert t2 != t
            p.write_text(t2, encoding="utf-8")
            f = verify(bt)
        assert any(x.code == "sensitivity_not_preserved" for x in f)

    def test_prefixed_removed(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            p = bt.folder / "classified.md"
            t = p.read_text("utf-8")
            t2 = t.replace("x-memforge-sensitivity: restricted\n", "")
            assert t2 != t
            p.write_text(t2, encoding="utf-8")
            f = verify(bt)
        assert any(x.code == "sensitivity_not_preserved" for x in f)


class TestTamperAccessAdded:
    def test_access_added(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            p = bt.folder / "classified.md"
            t = p.read_text("utf-8")
            t2 = t.replace(
                "x-memforge-sensitivity: restricted",
                "x-memforge-sensitivity: restricted\naccess: team-b")
            assert t2 != t
            p.write_text(t2, encoding="utf-8")
            f = verify(bt)
        assert any(x.code == "access_added" for x in f)


class TestTamperAccessNotPreserved:
    def test_access_not_preserved(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            p = bt.folder / "team_only.md"
            t = p.read_text("utf-8")
            t2 = t.replace("\naccess: team-a\n", "\n", 1)
            assert t2 != t
            p.write_text(t2, encoding="utf-8")
            f = verify(bt)
        assert any(x.code == "access_not_preserved" for x in f)


class TestTamperMemoryMissing:
    def test_memory_missing(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            (bt.folder / "classified.md").unlink()
            f = verify(bt)
        assert any(x.code == "memory_missing" for x in f)
        assert any(x.code == "memory_count_changed" for x in f)


class TestTamperMemoryAdded:
    def test_memory_added(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            _write_memory(bt.folder, "extra.md", body="X.\n",
                name="Extra", description="X", type="feedback",
                uid="mem-extra-999")
            f = verify(bt)
        assert any(x.code == "memory_added" for x in f)
        assert any(x.code == "memory_count_changed" for x in f)


class TestTamperArchiveFileChanged:
    def test_archive_file_changed(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            p = bt.folder / ".archive" / "old_ref.md"
            t = p.read_text("utf-8")
            t2 = t.replace("Archived.", "Tweaked.")
            assert t2 != t
            p.write_text(t2, encoding="utf-8")
            f = verify(bt)
        assert any(x.code == "archive_file_changed" for x in f)


class TestTamperArchiveFileMissing:
    def test_archive_file_missing(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            (bt.folder / ".archive" / "old_ref.md").unlink()
            f = verify(bt)
        assert any(x.code == "archive_file_missing" for x in f)


class TestTamperArchiveFileAdded:
    def test_archive_file_added(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            (bt.folder / ".archive" / "extra.md").write_text(
                "---\nname: E\ntype: ref\n---\n\nE.\n", encoding="utf-8")
            f = verify(bt)
        assert any(x.code == "archive_file_added" for x in f)


class TestTamperValueChanged:
    def test_value_changed(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            p = bt.folder / "brainstorm.md"
            t = p.read_text("utf-8")
            t2 = t.replace(
                "x-memforge-status: active", "x-memforge-status: superseded")
            assert t2 != t
            p.write_text(t2, encoding="utf-8")
            f = verify(bt)
        assert any(x.code == "value_changed" for x in f)


class TestTamperRecallMismatch:
    def test_recall_mismatch(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            p = bt.folder / "brainstorm.md"
            t = p.read_text("utf-8")
            t2 = t.replace('tags: ["creativity", "planning"]',
                           'tags: ["other"]')
            assert t2 != t
            p.write_text(t2, encoding="utf-8")
            f = verify(bt)
        assert any(x.code == "recall_mismatch" for x in f)


class TestTamperIndexBodyMalformed:
    def test_index_body_malformed(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            idx = bt.folder / "index.md"
            idx.write_text(idx.read_text("utf-8") + "Rogue line.\n",
                           encoding="utf-8")
            f = verify(bt)
        assert any(x.code == "okf_index_body_malformed" for x in f)


class TestTamperTwoSimultaneous:
    def test_two_simultaneous(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            idx = bt.folder / "index.md"
            t = idx.read_text("utf-8")
            t2 = t.replace("brainstorm.md", "nope.md")
            assert t2 != t
            t3 = t2.replace('okf_version: "0.3"', "")
            assert t3 != t2
            idx.write_text(t3, encoding="utf-8")
            f = verify(bt)
        codes = {x.code for x in f}
        assert "unresolved_link" in codes
        assert "audit_okf_version_missing" in codes


# -- Verify never commits -------------------------------------------------------


class TestVerifyNeverCommits:
    def test_verify_no_commit(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        base = _git(git_lab, "rev-parse", "HEAD").strip()
        cnt = _git(git_lab, "rev-list", "--all", "--count").strip()
        with build(store) as bt:
            verify(bt)
            assert _git(bt.worktree, "rev-parse", "HEAD").strip() == bt.base_commit
        assert _git(git_lab, "rev-list", "--all", "--count").strip() == cnt
        assert _git(git_lab, "rev-parse", "HEAD").strip() == base

    def test_failing_verify_no_commit(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            idx = bt.folder / "index.md"
            t = idx.read_text("utf-8")
            t2 = t.replace("brainstorm.md", "nope.md")
            assert t2 != t
            idx.write_text(t2, encoding="utf-8")
            r = verify_and_commit(bt)
            assert r.commit is None
            assert len(r.failures) > 0
            assert _git(bt.worktree, "rev-parse", "HEAD").strip() == bt.base_commit


# -- Staging problem ------------------------------------------------------------


class TestStagingProblem:
    def test_untracked(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            (bt.folder / "stray.txt").write_text("stray\n", encoding="utf-8")
            r = verify_and_commit(bt)
        assert r.commit is None
        assert any(x.code == "worktree_not_staged" for x in r.failures)


# -- Recall equivalence ---------------------------------------------------------


class TestRecallEquivalencePositive:
    def test_recall_works(self, git_lab: Path) -> None:
        store = _store_with_archive(git_lab)
        with build(store) as bt:
            assert len(verify(bt)) == 0
            from memforge.recall import build_index, recall
            idx = build_index(bt.folder)
            hits = recall("Brainstorm", [idx], top_k=10,
                          char_budget=10**6, sensitivity_max="internal")
            assert "mem-brainstorm-001" in {h.uid for h in hits}
            hits2 = recall("idea", [idx], top_k=10,
                           char_budget=10**6, sensitivity_max="internal")
            assert "mem-brainstorm-001" in {h.uid for h in hits2}
            hits3 = recall("creativity", [idx], top_k=10,
                           char_budget=10**6, sensitivity_max="internal")
            assert "mem-brainstorm-001" in {h.uid for h in hits3}
            assert "mem-classified-002" not in {h.uid for h in hits}