"""Tests for memforge.bundle_commit.

SPEC.md section "Migration operation (v2.0.0+, pending release)", step 3
"Verify" commit sentence.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from memforge.bundle_build import build
from memforge.bundle_commit import (
    CommitOutcome,
    CommitProblem,
    commit_migration,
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


def _write_git_config(repo: Path, key: str, value: str) -> None:
    """Write a git config key in the repository."""
    _git(repo, "config", key, value)


def _store_with_archive(
    repo: Path,
    subfolder: str | None = None,
) -> Path:
    """Commit a 1.x store with archive/, return the store path.

    Two live memories (one with triggers and tags, one restricted),
    a subfolder memory, MEMORY.md, archive/ with one archived memory
    and one non-memory file, a live file linking to the archived memory,
    and .memforge/config.yaml.
    """
    if subfolder:
        store = repo / subfolder
    else:
        store = repo
    store.mkdir(parents=True, exist_ok=True)

    _write_memory(
        store, "memory_one.md",
        body="First memory body.\n",
        name="One", description="First memory", type="feedback",
        uid="mem-2024-01-01-one", sensitivity="internal",
        status="active",
        tags=["topic:alpha", "topic:beta"],
        triggers=["keyword_one", "keyword_two"],
    )
    _write_memory(
        store, "memory_two.md",
        body="Second memory body.\n",
        name="Two", description="Second memory", type="project",
        uid="mem-2024-01-02-two", sensitivity="restricted",
        status="active",
    )

    # A memory in a subfolder to ensure nested paths work.
    subdir = store / "subtopic"
    subdir.mkdir(exist_ok=True)
    _write_memory(
        subdir, "sub_memory.md",
        body="Subfolder content.\n",
        name="Sub", description="Subfolder", type="reference",
        uid="mem-2024-03-01-sub", sensitivity="internal",
        status="active",
    )

    # MEMORY.md
    (store / "MEMORY.md").write_text(
        "# Memory Index\n\n"
        "- [One](memory_one.md) - First memory\n"
        "- [Two](memory_two.md) - Second memory\n"
        "- [Sub](subtopic/sub_memory.md) - Subfolder\n",
        encoding="utf-8",
    )

    # archive/ with an archived memory and a non-memory file.
    archive = store / "archive"
    archive.mkdir()
    _write_memory(
        archive, "archived_old.md",
        body="Archived content.\n",
        name="Archived", description="Old archived", type="reference",
        uid="mem-2023-01-01-archived",
    )
    (archive / "notes.txt").write_text("This is not a memory file.\n", encoding="utf-8")

    # A live file that links to the archived memory.
    _write_memory(
        store, "referencer.md",
        body="See [old](archive/archived_old.md) for reference.\n",
        name="Referencer", description="Links to archive", type="reference",
        uid="mem-2024-04-01-ref",
    )
    (store / "MEMORY.md").write_text(
        (store / "MEMORY.md").read_text("utf-8")
        + "- [Referencer](referencer.md) - Links to archive\n",
        encoding="utf-8",
    )

    # .memforge/config.yaml
    _write_config(store, spec_version="1.5")

    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed 1.x store with archive")
    return store


# =========================================================================
# Tests
# =========================================================================


class TestCommitMigration:
    """commit_migration produces a valid migration commit or reports
    problems."""

    def test_success_root_store(self, git_lab: Path) -> None:
        """A root-level store commits successfully with the expected
        commit message, parent, and file set."""
        store = _store_with_archive(git_lab)
        base_sha = _git(git_lab, "rev-parse", "HEAD").strip()
        branch_head_before = base_sha
        status_before = _git(git_lab, "status", "--porcelain")
        before_tree = _git(git_lab, "ls-tree", "-r", base_sha)

        with build(store) as built:
            # Compute allowed set the same way the commit validator does.
            rel = built.rel
            allowed: set[str] = set()
            for p in built.written:
                if rel == ".":
                    allowed.add(p)
                else:
                    allowed.add(f"{rel}/{p}")
            if built.archive_moved:
                archive_dir = built.folder / ".archive"
                if archive_dir.is_dir():
                    for dirpath, dirnames, filenames in os.walk(
                        archive_dir, followlinks=False
                    ):
                        dirnames.sort()
                        for fn in sorted(filenames):
                            abspath = Path(dirpath) / fn
                            x = os.path.relpath(abspath, archive_dir).replace(
                                os.sep, "/"
                            )
                            if rel == ".":
                                allowed.add(f"archive/{x}")
                                allowed.add(f".archive/{x}")
                            else:
                                allowed.add(f"{rel}/archive/{x}")
                                allowed.add(f"{rel}/.archive/{x}")

            outcome = commit_migration(built)

            # Read the commit file set.
            commit_files_raw = _git(
                git_lab, "show", "--name-only", "--no-renames", "--format=",
                outcome.commit,
            ).strip()
            commit_files = set(
                f for f in commit_files_raw.splitlines() if f
            )

            assert outcome.commit is not None, (
                f"expected commit sha, got problems: {outcome.problems}"
            )
            assert len(outcome.problems) == 0

            # The commit file set must exactly equal the allowed set.
            assert commit_files == allowed, (
                f"commit files {commit_files} != allowed {allowed}; "
                f"diff missing: {allowed - commit_files}, "
                f"diff extra: {commit_files - allowed}"
            )

            # .archive/archived_old.md must be present.
            assert ".archive/archived_old.md" in commit_files, (
                ".archive/archived_old.md missing from commit"
            )

            # MEMORY.md must NOT be present.
            assert "MEMORY.md" not in commit_files, (
                "MEMORY.md should not be in commit"
            )

        # Check the commit parent.
        raw = _git(git_lab, "cat-file", "-p", outcome.commit)
        parent_line = ""
        subject_line = ""
        for line in raw.strip().splitlines():
            if line.startswith("parent "):
                parent_line = line
            if line == "memforge: migrate 2.0":
                subject_line = line
        assert parent_line == f"parent {base_sha}", (
            f"parent mismatch: {parent_line} != parent {base_sha}"
        )
        assert subject_line == "memforge: migrate 2.0", (
            "commit subject is not 'memforge: migrate 2.0'"
        )

        # The original repo's branch HEAD is unchanged.
        branch_head_after = _git(git_lab, "rev-parse", "HEAD").strip()
        assert branch_head_after == branch_head_before, (
            "original branch HEAD changed"
        )

        # The original repo's status is unchanged.
        status_after = _git(git_lab, "status", "--porcelain")
        assert status_after == status_before, (
            "original repo status changed"
        )

        # The original folder tree is unchanged.
        after_tree = _git(git_lab, "ls-tree", "-r", branch_head_before)
        assert before_tree == after_tree, "original repo tree changed"

    def test_success_subfolder_store(self, git_lab: Path) -> None:
        """A store at a subfolder commits successfully."""
        store = _store_with_archive(git_lab, subfolder="deep/sub")
        base_sha = _git(git_lab, "rev-parse", "HEAD").strip()
        status_before = _git(git_lab, "status", "--porcelain")

        with build(store) as built:
            # Compute allowed set the same way the commit validator does.
            rel = built.rel
            allowed: set[str] = set()
            for p in built.written:
                if rel == ".":
                    allowed.add(p)
                else:
                    allowed.add(f"{rel}/{p}")
            if built.archive_moved:
                archive_dir = built.folder / ".archive"
                if archive_dir.is_dir():
                    for dirpath, dirnames, filenames in os.walk(
                        archive_dir, followlinks=False
                    ):
                        dirnames.sort()
                        for fn in sorted(filenames):
                            abspath = Path(dirpath) / fn
                            x = os.path.relpath(abspath, archive_dir).replace(
                                os.sep, "/"
                            )
                            if rel == ".":
                                allowed.add(f"archive/{x}")
                                allowed.add(f".archive/{x}")
                            else:
                                allowed.add(f"{rel}/archive/{x}")
                                allowed.add(f"{rel}/.archive/{x}")

            outcome = commit_migration(built)

            # Read the commit file set.
            commit_files_raw = _git(
                git_lab, "show", "--name-only", "--no-renames", "--format=",
                outcome.commit,
            ).strip()
            commit_files = set(
                f for f in commit_files_raw.splitlines() if f
            )

            assert outcome.commit is not None, (
                f"expected commit sha, got problems: {outcome.problems}"
            )
            assert len(outcome.problems) == 0

            # The commit file set must exactly equal the allowed set.
            assert commit_files == allowed, (
                f"commit files {commit_files} != allowed {allowed}; "
                f"diff missing: {allowed - commit_files}, "
                f"diff extra: {commit_files - allowed}"
            )

            prefix = f"{rel}/" if rel != "." else ""
            # .archive/archived_old.md must be present.
            assert f"{prefix}.archive/archived_old.md" in commit_files, (
                ".archive/archived_old.md missing from commit"
            )

            # MEMORY.md must NOT be present.
            assert f"{prefix}MEMORY.md" not in commit_files, (
                "MEMORY.md should not be in commit"
            )

        # Verify parent and subject.
        raw = _git(git_lab, "cat-file", "-p", outcome.commit)
        assert f"parent {base_sha}" in raw, "parent mismatch"
        assert "memforge: migrate 2.0" in raw, (
            "commit subject is not 'memforge: migrate 2.0'"
        )

        # The original branch HEAD is unchanged.
        branch_head_after = _git(git_lab, "rev-parse", "HEAD").strip()
        assert branch_head_after == base_sha, "original branch HEAD changed"

        # Status unchanged.
        status_after = _git(git_lab, "status", "--porcelain")
        assert status_after == status_before, "original repo status changed"

    def test_worktree_removed_after_commit(self, git_lab: Path) -> None:
        """After commit_migration, the worktree is cleaned up by the build
        context manager, leaving only the main worktree."""
        store = _store_with_archive(git_lab)

        with build(store) as built:
            outcome = commit_migration(built)
            assert outcome.commit is not None

        # Only one worktree should remain.
        after_list = _git(git_lab, "worktree", "list", "--porcelain")
        after_count = after_list.count("worktree ")
        assert after_count == 1, (
            f"expected 1 worktree, got {after_count}: {after_list}"
        )

    def test_untracked_file_in_worktree(self, git_lab: Path) -> None:
        """An untracked file in the built worktree gives worktree_not_staged
        and no commit."""
        store = _make_1x_minimal(git_lab)

        with build(store) as built:
            # Create an untracked file in the worktree.
            (built.folder / "stray.md").write_text("stray\n", encoding="utf-8")

            outcome = commit_migration(built)

        assert outcome.commit is None, "commit should be None"
        codes = {p.code for p in outcome.problems}
        assert "worktree_not_staged" in codes, (
            f"expected worktree_not_staged, got {codes}"
        )
        # The path is folder-relative, but commit_migration reports
        # repo-relative or the worktree path as given by git status.
        paths = {p.path for p in outcome.problems}
        matching = [p for p in paths if "stray" in p]
        assert matching, f"no problem path contains 'stray': {paths}"

    def test_modified_but_unstaged(self, git_lab: Path) -> None:
        """A modified-but-unstaged built file gives worktree_not_staged."""
        store = _make_1x_minimal(git_lab)

        with build(store) as built:
            # Modify a file without staging.
            target = built.folder / "memory_one.md"
            target.write_text("changed content\n", encoding="utf-8")

            outcome = commit_migration(built)

        assert outcome.commit is None
        codes = {p.code for p in outcome.problems}
        assert "worktree_not_staged" in codes, (
            f"expected worktree_not_staged, got {codes}"
        )

    def test_unexpected_staged_path(self, git_lab: Path) -> None:
        """A stray file staged with git add gives unexpected_staged_path."""
        store = _make_1x_minimal(git_lab)

        with build(store) as built:
            # Add a file that was not written by the build.
            (built.folder / "intruder.md").write_text("intruder\n", encoding="utf-8")
            _git(built.worktree, "add", "intruder.md")

            outcome = commit_migration(built)

        assert outcome.commit is None
        codes = {p.code for p in outcome.problems}
        assert "unexpected_staged_path" in codes, (
            f"expected unexpected_staged_path, got {codes}"
        )

    def test_recreated_old_archive_path_staged(self, git_lab: Path) -> None:
        """A recreated old archive/ path that is staged is refused, not committed."""
        store = _store_with_archive(git_lab)

        with build(store) as built:
            # Recreate the old archive/ path with different content and stage it.
            old = built.folder / "archive" / "archived_old.md"
            old.parent.mkdir(exist_ok=True)
            old.write_text("tampered\n", encoding="utf-8")
            _git(built.worktree, "add", "-f", "--", str(old))

            outcome = commit_migration(built)

        assert outcome.commit is None
        bad = [
            p for p in outcome.problems
            if p.code == "unexpected_staged_path"
        ]
        assert bad, "expected unexpected_staged_path problems"
        matching = [
            p for p in bad
            if p.path.replace("\\", "/").endswith("archive/archived_old.md")
            and ".archive/" not in p.path.replace("\\", "/")
        ]
        assert matching, f"no problem path points at archive/archived_old.md: {bad}"

    def test_written_not_staged(self, git_lab: Path) -> None:
        """Unstage a written file: written_not_staged is reported."""
        store = _make_1x_minimal(git_lab)

        with build(store) as built:
            # Unstage a file that was written and staged by the build.
            _git(built.worktree, "reset", "-q", "--", "memory_one.md")

            outcome = commit_migration(built)

        assert outcome.commit is None
        codes = {p.code for p in outcome.problems}
        # The unstaged file may show as either written_not_staged or
        # worktree_not_staged (since unstaging also makes it show as modified).
        has_written_not_staged = "written_not_staged" in codes
        has_worktree_not_staged = "worktree_not_staged" in codes
        assert has_written_not_staged or has_worktree_not_staged, (
            f"expected written_not_staged or worktree_not_staged, got {codes}"
        )

    def test_commit_gpgsign_true(self, git_lab: Path, monkeypatch) -> None:
        """Repository config commit.gpgsign true with no signing key gives
        commit_failed and commit None."""
        store = _make_1x_minimal(git_lab)
        # Set gpgsign and gpg.format in the repo config only.
        _write_git_config(git_lab, "commit.gpgsign", "true")
        _write_git_config(git_lab, "gpg.format", "ssh")
        _write_git_config(git_lab, "gpg.ssh.program", str(git_lab / "nonexistent-signer"))

        with build(store) as built:
            outcome = commit_migration(built)

        assert outcome.commit is None, "commit should be None on gpg failure"
        codes = {p.code for p in outcome.problems}
        assert "commit_failed" in codes, (
            f"expected commit_failed, got {codes}"
        )

    def test_commit_failing_hook(self, git_lab: Path) -> None:
        """A failing pre-commit hook gives commit_failed (skip on Windows)."""
        if os.name == "nt":
            pytest.skip("hook tests not supported on Windows")

        store = _make_1x_minimal(git_lab)
        hooks_dir = git_lab / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook = hooks_dir / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)

        # The hook is in the main repository, not the worktree.  Git runs
        # hooks from the repository's hooks directory, not the worktree's.
        # However the worktree uses the same git directory, so hooks apply.

        with build(store) as built:
            outcome = commit_migration(built)

        assert outcome.commit is None, "commit should be None on hook failure"
        codes = {p.code for p in outcome.problems}
        assert "commit_failed" in codes, (
            f"expected commit_failed, got {codes}"
        )

    def test_passing_hook_executed(self, git_lab: Path) -> None:
        """A passing hook that appends a line to a file proves hooks ran
        (skip on Windows)."""
        if os.name == "nt":
            pytest.skip("hook tests not supported on Windows")

        store = _make_1x_minimal(git_lab)
        marker = git_lab / "hook-ran.txt"

        hooks_dir = git_lab / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook = hooks_dir / "pre-commit"
        hook.write_text(
            "#!/bin/sh\necho 'hook ran' >> " + str(marker) + "\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)

        with build(store) as built:
            outcome = commit_migration(built)

        assert outcome.commit is not None, (
            f"commit should succeed, got problems: {outcome.problems}"
        )
        # The hook should have written the marker file.
        assert marker.exists(), "hook did not run (marker file missing)"
        assert marker.read_text("utf-8").strip() == "hook ran", (
            "hook marker content unexpected"
        )

    def test_hook_recreating_old_archive_path_refused(self, git_lab: Path) -> None:
        """A hook that re-creates and stages an old archive/ path is caught
        after the commit (skip on Windows)."""
        if os.name == "nt":
            pytest.skip("hook tests not supported on Windows")

        store = _store_with_archive(git_lab)

        hooks_dir = git_lab / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook = hooks_dir / "pre-commit"
        hook.write_text(
            "#!/bin/sh\n"
            "mkdir -p archive\n"
            "echo tampered > archive/archived_old.md\n"
            "git add -f archive/archived_old.md\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)

        with build(store) as built:
            outcome = commit_migration(built)

        assert outcome.commit is None
        bad = [
            p for p in outcome.problems
            if p.code == "commit_unexpected_path"
        ]
        assert bad, f"expected commit_unexpected_path problems: {outcome.problems}"
        matching = [
            p for p in bad
            if p.path.replace("\\", "/").endswith("archive/archived_old.md")
            and ".archive/" not in p.path.replace("\\", "/")
        ]
        assert matching, f"no problem path points at archive/archived_old.md: {bad}"

    def test_hook_reverting_a_staged_file_refused(self, git_lab: Path) -> None:
        """A hook that reverts a staged file leaves the commit differing from
        the verified tree: refused (skip on Windows)."""
        if os.name == "nt":
            pytest.skip("hook tests not supported on Windows")

        store = _make_1x_minimal(git_lab)

        hooks_dir = git_lab / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook = hooks_dir / "pre-commit"
        hook.write_text(
            "#!/bin/sh\n"
            "git reset -q HEAD -- memory_one.md\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)

        with build(store) as built:
            outcome = commit_migration(built)

        assert outcome.commit is None
        bad = [
            p for p in outcome.problems
            if p.code == "commit_worktree_mismatch"
        ]
        assert bad, f"expected commit_worktree_mismatch problems: {outcome.problems}"
        matching = [
            p for p in bad
            if "memory_one.md" in p.path.replace("\\", "/")
        ]
        assert matching, f"no problem path points at memory_one.md: {bad}"

    def test_hook_modifying_and_staging_a_file_refused(self, git_lab: Path) -> None:
        """A hook that edits and stages a file changes the committed tree from
        the verified one: refused (skip on Windows)."""
        if os.name == "nt":
            pytest.skip("hook tests not supported on Windows")

        store = _make_1x_minimal(git_lab)

        hooks_dir = git_lab / ".git" / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook = hooks_dir / "pre-commit"
        hook.write_text(
            "#!/bin/sh\n"
            "echo hooked >> memory_one.md\n"
            "git add memory_one.md\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)

        with build(store) as built:
            outcome = commit_migration(built)

        assert outcome.commit is None
        bad = [
            p for p in outcome.problems
            if p.code == "commit_tree_mismatch"
        ]
        assert bad, f"expected commit_tree_mismatch problems: {outcome.problems}"


# =========================================================================
# Helpers for minimal stores
# =========================================================================


def _make_1x_minimal(repo: Path) -> Path:
    """Commit a minimal 1.x store with two memories and MEMORY.md, return
    the store path."""
    store = repo
    _write_memory(
        store, "memory_one.md",
        body="First memory body.\n",
        name="One", description="First memory", type="feedback",
        uid="mem-2024-01-01-one", sensitivity="internal",
        status="active",
    )
    _write_memory(
        store, "memory_two.md",
        body="Second memory body.\n",
        name="Two", description="Second memory", type="project",
        uid="mem-2024-01-02-two", sensitivity="internal",
        status="active",
    )
    (store / "MEMORY.md").write_text(
        "# Memory Index\n\n"
        "- [One](memory_one.md) - First memory\n"
        "- [Two](memory_two.md) - Second memory\n",
        encoding="utf-8",
    )
    _write_config(store, spec_version="1.5")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed 1.x store")
    return store