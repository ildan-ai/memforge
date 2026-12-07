"""Tests for memforge.bundle_build.

SPEC.md §"Migration operation (v2.0.0+, pending release)", step 2 "Build".
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from memforge.bundle_build import (
    BuildError,
    BuildRefused,
    BuiltTree,
    build,
)

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="needs git for worktree tests",
)

GIT = shutil.which("git") or "git"


# =========================================================================
# Helpers
# =========================================================================


def _git(repo: Path, *args: str, input: bytes | None = None) -> str:
    result = subprocess.run(
        [GIT, "-C", str(repo), *args],
        capture_output=True, text=False, check=True, timeout=60,
        input=input,
    )
    return result.stdout.decode("utf-8")


@pytest.fixture
def git_lab(tmp_path: Path, monkeypatch) -> Path:
    """A clean git repository with isolation.  Returns the repo root."""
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


def _write_memory(
    folder: Path,
    filename: str,
    body: str = "Content.\n",
    **fm: object,
) -> None:
    """Write a memory file with the given frontmatter keys."""
    yaml_block = yaml.dump(dict(fm), default_flow_style=False).strip()
    (folder / filename).write_text(
        f"---\n{yaml_block}\n---\n\n{body}",
        encoding="utf-8",
    )


def _write_config(folder: Path, **config: object) -> None:
    """Write .memforge/config.yaml."""
    (folder / ".memforge").mkdir(parents=True, exist_ok=True)
    with (folder / ".memforge" / "config.yaml").open("w") as f:
        yaml.dump(config, f)


def _make_1x_store(
    repo: Path,
    subfolder: str | None = None,
    add_archive: bool = False,
) -> Path:
    """Create a minimal 1.x store under repo, commit it, return the store path.

    Has memories with ``name``, ``description``, ``type``, a ``uid``,
    and a ``MEMORY.md`` listing them.
    """
    if subfolder:
        store = repo / subfolder
    else:
        store = repo
    store.mkdir(parents=True, exist_ok=True)

    _write_memory(
        store, "feedback_one.md",
        body="First memory body.\n",
        name="One", description="First memory", type="feedback",
        uid="mem-2024-01-01-one", sensitivity="internal",
        status="active",
    )
    _write_memory(
        store, "project_two.md",
        body="Second memory body.\n",
        name="Two", description="Second memory", type="project",
        uid="mem-2024-01-02-two", sensitivity="internal",
        status="active",
    )

    # MEMORY.md
    (store / "MEMORY.md").write_text(
        "# Memory Index\n\n"
        "- [One](feedback_one.md) - First memory\n"
        "- [Two](project_two.md) - Second memory\n",
        encoding="utf-8",
    )

    # Optionally add archive/ with a file
    if add_archive:
        archive = store / "archive"
        archive.mkdir()
        _write_memory(
            archive, "archived_x.md",
            body="Archived content.\n",
            name="Archived X", description="Archived", type="reference",
            uid="mem-2023-01-01-archived",
        )

    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed 1.x store")
    return store


# =========================================================================
# Tests
# =========================================================================


class TestRefusals:
    """D13 refusal checks must raise BuildRefused with the correct code."""

    def test_already_2_0(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        _write_config(store, spec_version="2.0.0")
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "set spec_version 2.0")
        with pytest.raises(BuildRefused) as exc:
            with build(store):
                pass
        assert exc.value.code == "already_2_0"

    def test_no_git_repository(self, tmp_path: Path) -> None:
        store = tmp_path / "nostore"
        store.mkdir()
        _write_memory(store, "test.md", name="Test", description="T", type="feedback")
        with pytest.raises(BuildRefused) as exc:
            with build(store):
                pass
        assert exc.value.code == "no_git_repository"

    def test_no_commit(self, git_lab: Path) -> None:
        store = git_lab / "memory"
        store.mkdir()
        _write_memory(store, "test.md", name="Test", description="T", type="feedback")
        with pytest.raises(BuildRefused) as exc:
            with build(store):
                pass
        assert exc.value.code == "no_commit"

    def test_dirty_config_modified(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        _write_config(store, spec_version="1.5", custom="key")
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add config")
        # Now modify it without committing.
        _write_config(store, spec_version="1.5", custom="changed")
        with pytest.raises(BuildRefused) as exc:
            with build(store):
                pass
        assert exc.value.code == "dirty_config"

    def test_dirty_config_untracked(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        # Create an untracked config file.
        _write_config(store, spec_version="1.5")
        with pytest.raises(BuildRefused) as exc:
            with build(store):
                pass
        assert exc.value.code == "dirty_config"

    def test_archive_target_exists_working(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        # Create .archive in working tree (not committed).
        (store / ".archive").mkdir()
        with pytest.raises(BuildRefused) as exc:
            with build(store):
                pass
        assert exc.value.code == "archive_target_exists"

    def test_archive_target_exists_committed(self, git_lab: Path) -> None:
        """A committed .archive/x.md inside the store raises."""
        store = _make_1x_store(git_lab, add_archive=True)
        # Also add .archive in HEAD.
        dot_archive = store / ".archive"
        dot_archive.mkdir()
        _write_memory(
            dot_archive, "old.md",
            body="Old.\n",
            name="Old", description="Old", type="reference",
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add .archive")
        with pytest.raises(BuildRefused) as exc:
            with build(store):
                pass
        assert exc.value.code == "archive_target_exists"


class TestWorkingTreeUnchanged:
    """The folder's working tree must not be touched during the build."""

    def test_working_tree_unchanged(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)

        def _walk_exclude_git(root: Path) -> list[tuple[str, bytes, int]]:
            """Walk *root* and return (abspath_str, bytes, mtime_ns) for
            every file whose path does NOT contain ``.git`` as a part."""
            results: list[tuple[str, bytes, int]] = []
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                # Prune .git directories to avoid snapshotting git internals.
                dirnames[:] = [d for d in dirnames if d != ".git"]
                for fn in filenames:
                    abspath = Path(dirpath) / fn
                    rel = str(abspath.relative_to(root))
                    if ".git" in rel.split(os.sep):
                        continue
                    data = abspath.read_bytes()
                    mtime = abspath.stat().st_mtime_ns
                    results.append((str(abspath), data, mtime))
            return sorted(results, key=lambda x: x[0])

        # Snapshot before.
        before = _walk_exclude_git(store)
        before_status = _git(git_lab, "status", "--porcelain", "--ignored")
        before_index = (git_lab / ".git" / "index").read_bytes()
        before_head = _git(git_lab, "rev-parse", "HEAD")
        before_refs = _git(git_lab, "for-each-ref")

        # Run build.
        with build(store) as bt:
            # Check inside the with block too.
            inside = _walk_exclude_git(store)
            inside_paths = {(p, d) for p, d, _ in inside}
            before_paths = {(p, d) for p, d, _ in before}
            assert inside_paths == before_paths, (
                "working tree changed inside the build"
            )
            inside_index = (git_lab / ".git" / "index").read_bytes()
            inside_head = _git(git_lab, "rev-parse", "HEAD")
            inside_refs = _git(git_lab, "for-each-ref")
            assert inside_index == before_index, ".git/index changed inside build"
            assert inside_head == before_head, "HEAD changed inside build"
            assert inside_refs == before_refs, "refs changed inside build"

        # After build.
        after = _walk_exclude_git(store)
        after_paths = {(p, d) for p, d, _ in after}
        before_paths = {(p, d) for p, d, _ in before}
        assert after_paths == before_paths, "working tree bytes changed after build"
        after_mtimes = {p: m for p, _, m in after}
        before_mtimes = {p: m for p, _, m in before}
        assert after_mtimes == before_mtimes, (
            "working tree modification times changed after build"
        )
        after_status = _git(git_lab, "status", "--porcelain", "--ignored")
        assert before_status == after_status, (
            "git status changed after build"
        )
        after_index = (git_lab / ".git" / "index").read_bytes()
        after_head = _git(git_lab, "rev-parse", "HEAD")
        after_refs = _git(git_lab, "for-each-ref")
        assert after_index == before_index, ".git/index changed after build"
        assert after_head == before_head, "HEAD changed after build"
        assert after_refs == before_refs, "refs changed after build"


class TestWorktreeIsolation:
    """Worktree must be outside folder and repo top, and removed after."""

    def test_worktree_outside_and_removed(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        before_list = _git(git_lab, "worktree", "list", "--porcelain")
        wt_paths_before = set()
        for line in before_list.splitlines():
            if line.startswith("worktree "):
                wt_paths_before.add(line.split(None, 1)[1])

        worktree_root: Path | None = None
        with build(store) as bt:
            worktree_root = bt.worktree
            # The worktree root must not be inside the store or the repo top.
            store_real = os.path.realpath(store)
            top_real = os.path.realpath(git_lab)
            wt_real = os.path.realpath(bt.worktree)
            # Check it's not inside store or top.
            common = os.path.commonpath
            assert not wt_real.startswith(store_real + os.sep), (
                "worktree is inside the store"
            )
            assert not wt_real.startswith(top_real + os.sep), (
                "worktree is inside the repo top"
            )
            # The built folder must exist.
            assert bt.folder.exists(), "built folder does not exist"
            assert bt.folder.is_dir(), "built folder is not a directory"

        # After exit: worktree must be gone.
        after_list = _git(git_lab, "worktree", "list", "--porcelain")
        wt_paths_after = set()
        for line in after_list.splitlines():
            if line.startswith("worktree "):
                wt_paths_after.add(line.split(None, 1)[1])
        assert wt_paths_after == wt_paths_before, (
            "worktree count changed after build expectedly"
        )
        if worktree_root is not None:
            assert not worktree_root.exists(), (
                f"worktree {worktree_root} still exists"
            )

    def test_worktree_clean_after_build(self, git_lab: Path) -> None:
        """After a build, only the main worktree remains and prune is clean."""
        store = _make_1x_store(git_lab)
        with build(store) as _:
            pass

        # Only one worktree should be listed (the main repo).
        after_list = _git(git_lab, "worktree", "list", "--porcelain")
        after_count = after_list.count("worktree ")
        assert after_count == 1, (
            f"expected 1 worktree, got {after_count}: {after_list}"
        )

        # prune --dry-run should print nothing.
        dry_run = _git(git_lab, "worktree", "prune", "--dry-run", "-v")
        assert dry_run.strip() == "", (
            f"prune --dry-run has output: {dry_run}"
        )


class TestMemoryConversion:
    """A memory is converted to 2.0 form."""

    def test_memory_converted(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        with build(store) as bt:
            # Read the converted file.
            target = bt.folder / "feedback_one.md"
            assert target.exists(), "converted file missing"
            text = target.read_text(encoding="utf-8")
            assert "x-memforge-uid" in text, "missing x-memforge-uid"
            assert "x-memforge-status" in text, "missing x-memforge-status"
            # Both sensitivity forms.
            assert "sensitivity: internal" in text, (
                "missing bare sensitivity"
            )
            assert "x-memforge-sensitivity: internal" in text, (
                "missing x-memforge-sensitivity"
            )
            # Title from name (always double-quoted by the canonical writer).
            assert 'title: "One"' in text, "missing title"
            # Status projected: active -> stable.
            assert "status: stable" in text, "missing projected status stable"

    def test_no_archive_memory_converted(self, git_lab: Path) -> None:
        """Archived memories keep their 1.0 form."""
        store = _make_1x_store(git_lab, add_archive=True)
        with build(store) as bt:
            # The archived file should be at .archive/
            dot_archive = bt.folder / ".archive"
            assert dot_archive.is_dir(), ".archive folder missing"
            archived_md = dot_archive / "archived_x.md"
            assert archived_md.exists(), "archived file missing in .archive"
            text = archived_md.read_text(encoding="utf-8")
            # Should still be in 1.0 form (no x-memforge- prefix).
            assert "x-memforge-uid" not in text, (
                "archived file was converted"
            )


class TestArchiveLinks:
    """Archive links in live memories become plain text."""

    def test_archive_link_to_plain(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab, add_archive=True)
        # Add a live memory that links to the archived file.
        _write_memory(
            store, "reference_archived.md",
            body="See [old](archive/archived_x.md) for reference.\n",
            name="Reference", description="Ref", type="reference",
            uid="mem-2024-02-01-ref",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            + "- [Reference](reference_archived.md) - Ref\n",
            encoding="utf-8",
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add reference memory")

        with build(store) as bt:
            target = bt.folder / "reference_archived.md"
            text = target.read_text(encoding="utf-8")
            assert "old" in text, "label text 'old' missing"
            assert "archive/archived_x.md" not in text, (
                "archive link was not converted"
            )
            assert "See old for reference." in text
            assert "[old]" not in text
            assert "archive/" not in text

    def test_memory_md_link_to_archive(self, git_lab: Path) -> None:
        """MEMORY.md link to an archived file becomes plain text."""
        store = _make_1x_store(git_lab, add_archive=True)
        # MEMORY.md already exists; add a link to the archived file.
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            + "- [Archived X](archive/archived_x.md) - was here\n",
            encoding="utf-8",
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "update MEMORY.md")

        with build(store) as bt:
            target = bt.folder / "MEMORY.md"
            text = target.read_text(encoding="utf-8")
            assert "archive/archived_x.md" not in text, (
                "archive link in MEMORY.md not converted"
            )
            assert "Archived X" in text, "label text missing"

    def test_live_link_unchanged(self, git_lab: Path) -> None:
        """A link to a live memory file stays as a link."""
        store = _make_1x_store(git_lab)
        # Add a memory linking to another live memory.
        _write_memory(
            store, "linker.md",
            body="See [One](feedback_one.md) for details.\n",
            name="Linker", description="Links", type="reference",
            uid="mem-2024-03-01-linker",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            + "- [Linker](linker.md) - Links\n",
            encoding="utf-8",
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add linker")

        with build(store) as bt:
            target = bt.folder / "linker.md"
            text = target.read_text(encoding="utf-8")
            assert "feedback_one.md" in text, "live link was modified"


class TestArchiveRename:
    """archive/ becomes .archive/."""

    def test_archive_renamed(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab, add_archive=True)
        with build(store) as bt:
            assert bt.archive_moved, "archive_moved is False"
            dot_archive = bt.folder / ".archive"
            assert dot_archive.is_dir(), ".archive folder missing"
            archive = bt.folder / "archive"
            assert not archive.exists(), "archive/ still exists"
            # Check that the archived file has identical bytes.
            old_text = (store / "archive" / "archived_x.md").read_bytes()
            new_text = (dot_archive / "archived_x.md").read_bytes()
            assert old_text == new_text, "archived file bytes differ"


class TestConfigEdit:
    """Config editing preserves all other bytes."""

    def test_config_line_replaced(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        # Create a config with a comment and another key.
        config_text = (
            "# Comment line\n"
            "spec_version: \"1.5\"\n"
            "custom_key: value\n"
        )
        (store / ".memforge").mkdir(parents=True, exist_ok=True)
        (store / ".memforge" / "config.yaml").write_text(config_text, encoding="utf-8")
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add config")

        with build(store) as bt:
            config_path = bt.folder / ".memforge" / "config.yaml"
            new_text = config_path.read_text(encoding="utf-8")
            lines = new_text.splitlines(keepends=True)
            # Only the spec_version line changed.
            assert any(
                "spec_version: \"2.0.0\"" in l for l in lines
            ), "spec_version not updated"
            assert any(
                "custom_key: value" in l for l in lines
            ), "custom_key was removed"
            assert any(
                "# Comment line" in l for l in lines
            ), "comment was removed"

    def test_config_absent_created(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        # No .memforge/config.yaml at all.
        with build(store) as bt:
            config_path = bt.folder / ".memforge" / "config.yaml"
            assert config_path.exists(), "config not created"
            text = config_path.read_text(encoding="utf-8")
            assert text == "spec_version: \"2.0.0\"\n", (
                f"unexpected config content: {text!r}"
            )


class TestIndexMd:
    """index.md is generated at the built root and in subfolders."""

    def test_index_md_generated(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        with build(store) as bt:
            index_path = bt.folder / "index.md"
            assert index_path.exists(), "index.md not generated"
            text = index_path.read_text(encoding="utf-8")
            assert "okf_version: \"0.3\"" in text, (
                "missing okf_version in frontmatter"
            )
            assert "x-memforge-scope: local-store" in text, (
                "missing x-memforge-scope"
            )
            # Listings should include the two memories.
            assert "feedback_one.md" in text, (
                "index.md missing memory listing"
            )
            assert "project_two.md" in text, (
                "index.md missing memory listing"
            )

    def test_subfolder_index(self, git_lab: Path) -> None:
        store = git_lab / "memories"
        _make_1x_store(git_lab, subfolder="memories")
        with build(store) as bt:
            index_path = bt.folder / "index.md"
            assert index_path.exists(), "root index.md missing"
            # The subfolder is at the root; root index.md should list.
            text = index_path.read_text(encoding="utf-8")
            assert "okf_version: \"0.3\"" in text, (
                "missing okf_version in subfolder root"
            )


def _okf_superseded_by(path: Path) -> object:
    """Return the superseded_by value from a built file's frontmatter."""
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text.split("---", 2)[1])
    return data.get("superseded_by")


class TestSupersededBy:
    """Superseded memories get a superseded_by path when the replacement is live."""

    def test_superseded_live_replacement(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        # Create a superseded memory that points to the first memory.
        _write_memory(
            store, "superseded_test.md",
            body="Superseded.\n",
            name="Superseded", description="Old", type="reference",
            uid="mem-2024-01-01-superseded", status="superseded",
            superseded_by=["mem-2024-01-01-one"],
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            + "- [Superseded](superseded_test.md) - Old\n",
            encoding="utf-8",
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add superseded memory")

        with build(store) as bt:
            target = bt.folder / "superseded_test.md"
            text = target.read_text(encoding="utf-8")
            # The superseded_by should point to feedback_one.md.
            assert "superseded_by:" in text, "missing superseded_by"
            assert "/feedback_one.md" in text or "feedback_one.md" in text, (
                "superseded_by not pointing to replacement"
            )
            # Status projected: superseded -> deprecated.
            assert "status: deprecated" in text, (
                "expected deprecated status"
            )

    def test_superseded_archived_replacement_no_path(self, git_lab: Path) -> None:
        """When the replacement is archived, no superseded_by path is written."""
        store = _make_1x_store(git_lab, add_archive=True)
        _write_memory(
            store, "superseded_archived.md",
            body="Superseded archived.\n",
            name="SupersededArch", description="Old Arch", type="reference",
            uid="mem-2024-04-01-superseded", status="superseded",
            superseded_by=["mem-2023-01-01-archived"],
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            + "- [SupersededArch](superseded_archived.md) - Old Arch\n",
            encoding="utf-8",
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add superseded archived")

        with build(store) as bt:
            target = bt.folder / "superseded_archived.md"
            text = target.read_text(encoding="utf-8")
            # The memory was converted: it has the x-memforge status header.
            assert "x-memforge-status: superseded" in text, (
                "superseded memory not converted: missing x-memforge-status"
            )
            # OKF status projection: superseded -> deprecated.
            assert "status: deprecated" in text, (
                "expected deprecated projected status"
            )
            # The OKF superseded_by should NOT be written (archived replacement).
            assert "superseded_by: /" not in text, (
                "superseded_by path was written for archived replacement"
            )
            # The bare superseded_by: key must be absent entirely.
            assert "superseded_by:" not in text, (
                "bare superseded_by: key present despite archived replacement"
            )


    def test_subfolder_memory_superseded_by_sibling(self, git_lab: Path) -> None:
        """superseded_by is a bundle-root path: a leading slash resolves from the root."""
        store = _make_1x_store(git_lab)
        (store / "topic").mkdir()
        _write_memory(
            store, "topic/a.md",
            name="A", description="Replacement", type="reference",
            uid="mem-2024-05-01-a", status="active",
        )
        _write_memory(
            store, "topic/b.md",
            name="B", description="Old", type="reference",
            uid="mem-2024-05-02-b", status="superseded",
            superseded_by=["mem-2024-05-01-a"],
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add topic memories")
        with build(store) as bt:
            assert _okf_superseded_by(bt.folder / "topic" / "b.md") == "/topic/a.md"

    def test_subfolder_memory_superseded_by_other_subfolder(self, git_lab: Path) -> None:
        """superseded_by is a bundle-root path: a leading slash resolves from the root."""
        store = _make_1x_store(git_lab)
        (store / "other").mkdir()
        (store / "topic").mkdir()
        _write_memory(
            store, "other/x.md",
            name="X", description="Replacement", type="reference",
            uid="mem-2024-05-03-x", status="active",
        )
        _write_memory(
            store, "topic/b.md",
            name="B", description="Old", type="reference",
            uid="mem-2024-05-02-b", status="superseded",
            superseded_by=["mem-2024-05-03-x"],
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add cross-subfolder memories")
        with build(store) as bt:
            assert _okf_superseded_by(bt.folder / "topic" / "b.md") == "/other/x.md"

    def test_root_memory_superseded_by_root_memory(self, git_lab: Path) -> None:
        """superseded_by is a bundle-root path: a leading slash resolves from the root."""
        store = _make_1x_store(git_lab)
        _write_memory(
            store, "superseded_test.md",
            name="Superseded", description="Old", type="reference",
            uid="mem-2024-01-01-superseded", status="superseded",
            superseded_by=["mem-2024-01-01-one"],
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add superseded root memory")
        with build(store) as bt:
            assert _okf_superseded_by(bt.folder / "superseded_test.md") == "/feedback_one.md"

    def test_superseded_by_path_with_space_is_percent_encoded(self, git_lab: Path) -> None:
        """superseded_by is a bundle-root path: a leading slash resolves from the root."""
        store = _make_1x_store(git_lab)
        (store / "topic").mkdir()
        _write_memory(
            store, "topic/My File.md",
            name="My File", description="Replacement", type="reference",
            uid="mem-2024-05-04-space", status="active",
        )
        _write_memory(
            store, "topic/b.md",
            name="B", description="Old", type="reference",
            uid="mem-2024-05-02-b", status="superseded",
            superseded_by=["mem-2024-05-04-space"],
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add spaced filename memories")
        with build(store) as bt:
            assert _okf_superseded_by(bt.folder / "topic" / "b.md") == "/topic/My%20File.md"


class TestCompetingClaims:
    """Live memories with same decision_topic and different bodies get draft status."""

    def test_competing_claims_draft(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        # Two memories with same decision_topic, different bodies.
        _write_memory(
            store, "claim_a.md",
            body="Option A body.\n",
            name="Option A", description="First option", type="reference",
            uid="mem-2024-05-01-a", status="active",
            decision_topic="choose-color",
        )
        _write_memory(
            store, "claim_b.md",
            body="Option B body.\n",
            name="Option B", description="Second option", type="reference",
            uid="mem-2024-05-01-b", status="active",
            decision_topic="choose-color",
        )
        (store / "MEMORY.md").write_text(
            "# Memory Index\n\n"
            "- [One](feedback_one.md) - First memory\n"
            "- [Two](project_two.md) - Second memory\n"
            "- [Option A](claim_a.md) - First option\n"
            "- [Option B](claim_b.md) - Second option\n",
            encoding="utf-8",
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add competing claims")

        with build(store) as bt:
            text_a = (bt.folder / "claim_a.md").read_text(encoding="utf-8")
            text_b = (bt.folder / "claim_b.md").read_text(encoding="utf-8")
            # Both should have status: draft (live members of competing topic).
            assert "status: draft" in text_a, (
                "claim_a not projected to draft"
            )
            assert "status: draft" in text_b, (
                "claim_b not projected to draft"
            )


class TestSubdirectoryFolder:
    """A store at a repo subdirectory (rel != '.') works."""

    def test_subdirectory_build(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab, subfolder="deep/memory")
        with build(store) as bt:
            assert bt.rel == "deep/memory", f"unexpected rel {bt.rel!r}"
            assert bt.folder.exists(), "built folder missing"
            # Check that files are at the right place.
            target = bt.folder / "feedback_one.md"
            assert target.exists(), "converted file missing in subdir"
            text = target.read_text(encoding="utf-8")
            assert "x-memforge-uid" in text, (
                "subfolder memory not converted"
            )
            # index.md should be in the subfolder.
            index_path = bt.folder / "index.md"
            assert index_path.exists(), "subfolder index.md missing"
            # .memforge/config.yaml should be in the subfolder.
            config_path = bt.folder / ".memforge" / "config.yaml"
            assert config_path.exists(), "subfolder config missing"


class TestSymlinkSafety:
    """Symlinks in the worktree must be rejected by _write_inside."""

    def test_symlink_dot_memforge_outside(
        self, git_lab: Path, tmp_path: Path
    ) -> None:
        """A committed symlink .memforge -> outside dir raises BuildError."""
        store = _make_1x_store(git_lab)
        outside_dir = tmp_path / "outside_memforge"
        outside_dir.mkdir()
        try:
            os.symlink(str(outside_dir), str(store / ".memforge"))
        except (OSError, NotImplementedError):
            if os.name == "nt":
                pytest.skip("cannot create symlinks on this platform")
            raise
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "symlink .memforge to outside")

        outside_before = set(os.listdir(str(outside_dir)))
        with pytest.raises(BuildError):
            with build(store):
                pass
        outside_after = set(os.listdir(str(outside_dir)))
        assert outside_before == outside_after, (
            "outside directory was modified"
        )

    def test_symlink_index_md_outside(
        self, git_lab: Path, tmp_path: Path
    ) -> None:
        """A committed symlink index.md -> ../outside.md raises BuildError."""
        store = _make_1x_store(git_lab)
        outside_md = tmp_path / "outside.md"
        outside_md.write_text("outside content\n", encoding="utf-8")
        try:
            os.symlink("../outside.md", str(store / "index.md"))
        except (OSError, NotImplementedError):
            if os.name == "nt":
                pytest.skip("cannot create symlinks on this platform")
            raise
        # A repository can default to core.symlinks=false, which would
        # check the link out as a plain file.
        _git(git_lab, "config", "core.symlinks", "true")
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "symlink index.md to outside")

        outside_before = outside_md.read_bytes()
        with pytest.raises(BuildError):
            with build(store):
                pass
        outside_after = outside_md.read_bytes()
        assert outside_before == outside_after, (
            "outside.md was modified"
        )


class TestDuplicateUid:
    """Two memory files with the same uid raise BuildError."""

    def test_duplicate_uid(self, git_lab: Path) -> None:
        store = _make_1x_store(git_lab)
        # Create a second memory with the same uid as an existing one.
        _write_memory(
            store, "duplicate.md",
            body="Duplicate uid.\n",
            name="Duplicate", description="Dup", type="feedback",
            uid="mem-2024-01-01-one",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            + "- [Duplicate](duplicate.md) - Dup\n",
            encoding="utf-8",
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add duplicate uid")

        with pytest.raises(BuildError, match="duplicate uid"):
            with build(store):
                pass


class TestValuesEqualByMeaning:
    """Conversion must preserve values by meaning."""

    def test_values_equal_by_meaning_fails(
        self, git_lab: Path, monkeypatch
    ) -> None:
        store = _make_1x_store(git_lab)
        before_list = _git(git_lab, "worktree", "list", "--porcelain")
        before_count = before_list.count("worktree ")

        import memforge.bundle_build as bb

        monkeypatch.setattr(bb, "values_equal_by_meaning", lambda a, b: False)

        with pytest.raises(BuildError, match="values not equal by meaning"):
            with build(store):
                pass

        # Worktree count must be back to the original.
        after_list = _git(git_lab, "worktree", "list", "--porcelain")
        after_count = after_list.count("worktree ")
        assert after_count == before_count, (
            f"worktree count changed from {before_count} to {after_count} "
            "after error"
        )
        # Store must be unchanged.
        status = _git(git_lab, "status", "--porcelain", "--ignored")
        assert not status.strip(), (
            f"repo has uncommitted changes after error: {status}"
        )


class TestCleanupOnError:
    """An exception during the build removes the worktree."""

    def test_cleanup_on_error(self, git_lab: Path, monkeypatch) -> None:
        store = _make_1x_store(git_lab)
        # Count worktrees before.
        before_list = _git(git_lab, "worktree", "list", "--porcelain")
        before_count = before_list.count("worktree ")

        import memforge.bundle_build as bb

        original = bb.to_2_0

        def failing_to_2_0(*args: object, **kwargs: object) -> object:
            raise RuntimeError("simulated conversion failure")

        monkeypatch.setattr(bb, "to_2_0", failing_to_2_0)

        with pytest.raises(RuntimeError, match="simulated conversion failure"):
            with build(store):
                pass

        # Worktree count must be back to the original.
        after_list = _git(git_lab, "worktree", "list", "--porcelain")
        after_count = after_list.count("worktree ")
        assert after_count == before_count, (
            f"worktree count changed from {before_count} to {after_count} "
            "after error"
        )
        # Store must be unchanged.
        status = _git(git_lab, "status", "--porcelain", "--ignored")
        assert not status.strip(), (
            f"repo has uncommitted changes after error: {status}"
        )


class TestDirFdPath:
    """_write_inside uses directory file descriptors on platforms that
    support them (POSIX)."""

    def test_dirfd_real_dir(self, git_lab: Path) -> None:
        """A build where .memforge is a real directory succeeds (dir-fd path)."""
        store = _make_1x_store(git_lab)
        # Ensure .memforge is a real directory.
        (store / ".memforge").mkdir(parents=True, exist_ok=True)
        (store / ".memforge" / "config.yaml").write_text(
            "spec_version: \"1.5\"\n", encoding="utf-8"
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add real .memforge dir")

        with build(store) as bt:
            config_path = bt.folder / ".memforge" / "config.yaml"
            assert config_path.exists()
            text = config_path.read_text(encoding="utf-8")
            assert "spec_version: \"2.0.0\"" in text

        assert not (store / ".memforge" / "config.yaml").read_text(
            encoding="utf-8"
        ).startswith("spec_version: \"2.0.0\""), (
            "original store was modified"
        )


class TestShortWrites:
    """_write_inside handles partial writes (short write) correctly."""

    def test_short_writes(self, git_lab: Path, monkeypatch) -> None:
        """A monkeypatched os.write that writes at most 3 bytes per call
        still produces the same output as a normal build."""
        import memforge.bundle_build as bb
        real_write = os.write

        def short_write(fd: int, b: bytes | memoryview) -> int:
            if isinstance(b, bytes):
                viewed: memoryview = memoryview(b)
            else:
                viewed = b
            to_write = min(3, viewed.nbytes)
            if to_write < viewed.nbytes:
                chunk = viewed[:to_write]
            else:
                chunk = viewed
            return real_write(fd, chunk)

        monkeypatch.setattr(bb.os, "write", short_write)

        store = _make_1x_store(git_lab)
        with build(store) as bt:
            # Check converted memory file.
            target = bt.folder / "feedback_one.md"
            assert target.exists()
            text = target.read_text(encoding="utf-8")
            assert "x-memforge-uid" in text
            # Check config.
            config_path = bt.folder / ".memforge" / "config.yaml"
            assert config_path.exists()
            assert "spec_version: \"2.0.0\"" in config_path.read_text(encoding="utf-8")


class TestCleanupAfterFailedWorktreeRemove:
    """When git worktree remove fails, cleanup still proceeds."""

    def test_failed_worktree_remove(self, git_lab: Path, monkeypatch) -> None:
        """Monkeypatch _git so worktree remove raises BuildError.
        After exit, the temp dir is gone, prune ran, and BuildError is raised."""
        import memforge.bundle_build as bb

        orig_git = bb._git

        def mock_git(git_cmd: str, top: Path, *args: str) -> subprocess.CompletedProcess:
            if len(args) >= 3 and args[0] == "worktree" and args[1] == "remove":
                raise BuildError("simulated worktree remove failure")
            return orig_git(git_cmd, top, *args)

        monkeypatch.setattr(bb, "_git", mock_git)

        store = _make_1x_store(git_lab)

        before_list = _git(git_lab, "worktree", "list", "--porcelain")
        before_count = before_list.count("worktree ")

        with pytest.raises(BuildError, match="failed to remove worktree"):
            with build(store):
                pass

        # After exit: only one worktree remains (prune ran after rmtree).
        after_list = _git(git_lab, "worktree", "list", "--porcelain")
        after_count = after_list.count("worktree ")
        assert after_count == before_count, (
            f"worktree count changed from {before_count} to {after_count}"
        )