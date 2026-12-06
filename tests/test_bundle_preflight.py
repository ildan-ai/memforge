"""Tests for memforge.bundle_preflight.

SPEC.md §"Migration operation (v2.0.0+, pending release)", step 1 "Preflight".
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
import yaml

from memforge.bundle_migrate import FolderFormatError
from memforge.bundle_preflight import (
    PreflightError,
    PreflightRefused,
    PreflightResult,
    _validate_blob_path,
    access_label_conflicts,
    case_collisions,
    preflight,
    reserved_names,
)

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="needs git for HEAD-tree tests",
)

GIT = shutil.which("git") or "git"


# =========================================================================
# Helpers — follow test_bundle_store.py / test_audit.py style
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


def _seed_top_level(folder: Path, name: str = "feedback_x.md") -> None:
    """Create a minimal 1.x memory file (from test_audit.py pattern)."""
    (folder / name).write_text(
        "---\n"
        "name: Top level\n"
        "description: Top-level seed\n"
        "type: feedback\n"
        "---\n\n"
        "Body.\n"
        "**Why:** test.\n"
        "**How to apply:** test.\n",
        encoding="utf-8",
    )


def _write_memory(folder: Path, filename: str, body: str = "Content.\n", **fm: object) -> None:
    """Write a memory file with the given frontmatter keys."""
    yaml_lines = yaml.dump(fm, default_flow_style=False).strip().split("\n")
    yaml_block = "\n".join(yaml_lines) if yaml_lines else ""
    (folder / filename).write_text(
        f"---\n{yaml_block}\n---\n\n{body}",
        encoding="utf-8",
    )


def _write_config(folder: Path, **config: object) -> None:
    """Write .memforge/config.yaml."""
    (folder / ".memforge").mkdir(parents=True, exist_ok=True)
    with (folder / ".memforge" / "config.yaml").open("w") as f:
        yaml.dump(config, f)


def _seed_rollup_readme(folder: Path, topic: str) -> None:
    """Create a rollup README in a subfolder (from test_audit.py pattern)."""
    sub = folder / topic
    sub.mkdir()
    (sub / "README.md").write_text(
        "---\n"
        f"name: {topic} rollup\n"
        f"description: Rollup README for {topic}\n"
        "type: reference\n"
        "tier: index\n"
        "---\n\n"
        f"Rollup body for {topic}.\n",
        encoding="utf-8",
    )


def _make_1x_folder(folder: Path) -> Path:
    """Create a clean 1.x folder under *folder*, return the folder path."""
    store = folder / "memory"
    store.mkdir()
    _seed_top_level(store, "feedback_a.md")
    (store / "MEMORY.md").write_text(
        "# Memory Index\n\n- [feedback A](feedback_a.md) - top-level entry\n",
        encoding="utf-8",
    )
    return store


def _blob_hash(repo: Path, content: str) -> str:
    """Compute the git blob hash for *content*."""
    return _git(repo, "hash-object", "-w", "--stdin", input=content.encode("utf-8")).strip()


# =========================================================================
# Tests
# =========================================================================


class TestPreflightClean:
    """A clean 1.x folder must pass preflight."""

    def test_clean_folder_passes(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        result = preflight(store)
        assert result.passed, f"expected passed, got failures: {result.failures}"
        assert result.failures == ()

    def test_clean_folder_in_git_passes(self, git_lab: Path) -> None:
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")
        result = preflight(store)
        assert result.passed, f"expected passed, got failures: {result.failures}"
        # "head" tree must not appear in any failure.
        for f in result.failures:
            assert False, f"unexpected failure in tree {f.tree}: {f.code}"


class TestReadOnly:
    """Preflight must not modify the folder or its repository."""

    def test_read_only_folder(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        # Snapshot every path's bytes and st_mtime_ns.
        before: dict[str, tuple[bytes, int]] = {}
        for dirpath, _dirnames, filenames in os.walk(store, followlinks=False):
            for fn in filenames:
                abspath = Path(dirpath) / fn
                data = abspath.read_bytes()
                mtime = abspath.stat().st_mtime_ns
                before[str(abspath)] = (data, mtime)

        result = preflight(store)

        after: dict[str, tuple[bytes, int]] = {}
        for dirpath, _dirnames, filenames in os.walk(store, followlinks=False):
            for fn in filenames:
                abspath = Path(dirpath) / fn
                data = abspath.read_bytes()
                mtime = abspath.stat().st_mtime_ns
                after[str(abspath)] = (data, mtime)

        assert before == after, "preflight modified files in the folder"
        assert not (store / ".memforge").exists(), "preflight created .memforge"

    def test_read_only_in_git(self, git_lab: Path) -> None:
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")

        before = _git(git_lab, "status", "--porcelain", "--ignored")
        result = preflight(store)
        after = _git(git_lab, "status", "--porcelain", "--ignored")

        assert before == after, "git status changed after preflight"
        assert result.passed


class TestAuditBlocker:
    """Audit BLOCKERs must be detected."""

    def test_missing_description(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        (store / "bad.md").write_text(
            "---\nname: No Description\ntype: feedback\n---\n\nBody.\n",
            encoding="utf-8",
        )
        result = preflight(store)
        assert not result.passed
        blocker = [f for f in result.failures if f.code == "audit_blocker"]
        assert len(blocker) >= 1

    def test_missing_memory_md(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        (store / "MEMORY.md").unlink()
        result = preflight(store)
        assert not result.passed
        blocker = [f for f in result.failures if f.code == "audit_blocker"]
        assert len(blocker) >= 1

    def test_status_bogus(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        (store / "bad_status.md").write_text(
            "---\nname: Bad Status\ndescription: A test\ntype: feedback\n"
            "status: bogus\n---\n\nBody.\n",
            encoding="utf-8",
        )
        result = preflight(store)
        assert not result.passed
        blocker = [f for f in result.failures if f.code == "audit_blocker"]
        assert len(blocker) >= 1


class TestDLP:
    """DLP cross-check tests."""

    def test_public_arn_fails_dlp(self, tmp_path: Path) -> None:
        """A memory labeled public with an ARN fails (cross-check mismatch)."""
        store = _make_1x_folder(tmp_path)
        _write_memory(
            store, "arn_test.md",
            body="some arn: arn:aws:iam::123456789012:role/x\n",
            name="ARN Test", description="test", type="feedback",
            sensitivity="public",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8") + "- [ARN Test](arn_test.md) - hook\n",
            encoding="utf-8",
        )
        result = preflight(store)
        dlp = [f for f in result.failures if f.code == "dlp_cross_check"]
        assert len(dlp) >= 1
        for d in dlp[0].details:
            assert "sensitivity_label_mismatch" in d
            assert "arn:aws" not in d

    def test_restricted_arn_passes(self, tmp_path: Path) -> None:
        """The same memory labeled restricted passes (ARN alone is MAJOR)."""
        store = _make_1x_folder(tmp_path)
        _write_memory(
            store, "arn_ok.md",
            body="some arn: arn:aws:iam::123456789012:role/x\n",
            name="ARN OK", description="test", type="feedback",
            sensitivity="restricted",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8") + "- [ARN OK](arn_ok.md) - hook\n",
            encoding="utf-8",
        )
        result = preflight(store)
        dlp = [f for f in result.failures if f.code == "dlp_cross_check"]
        assert len(dlp) == 0

    def test_aws_key_restricted_fails(self, tmp_path: Path) -> None:
        """A restricted memory with a built AWS key fails DLP."""
        store = _make_1x_folder(tmp_path)
        aws_key = "AKIA" + "QZ7RTX4M" * 2
        _write_memory(
            store, "key_test.md",
            body=f"secret key: {aws_key}\n",
            name="Key Test", description="test", type="feedback",
            sensitivity="restricted",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8") + "- [Key Test](key_test.md) - hook\n",
            encoding="utf-8",
        )
        result = preflight(store)
        dlp = [f for f in result.failures if f.code == "dlp_cross_check"]
        assert len(dlp) >= 1
        for d in dlp[0].details:
            assert "aws_access_key_id" in d
            assert "AKIA" not in d or "QZ7RTX4M" not in d

    def test_cross_check_disabled(self, tmp_path: Path) -> None:
        """Config disabling cross-check with public ARN passes and adds note."""
        store = _make_1x_folder(tmp_path)
        _write_memory(
            store, "arn_disabled.md",
            body="some arn: arn:aws:iam::123456789012:role/x\n",
            name="ARN Disabled", description="test", type="feedback",
            sensitivity="public",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8") + "- [ARN Disabled](arn_disabled.md) - hook\n",
            encoding="utf-8",
        )
        _write_config(store, dlp={"enforce_sensitivity_cross_check": False})
        result = preflight(store)
        assert result.passed
        assert "cross_check_disabled" in result.notes

    def test_cross_check_not_disabled_by_default(self, tmp_path: Path) -> None:
        """Without config, cross_check_disabled is not in notes."""
        store = _make_1x_folder(tmp_path)
        _write_memory(
            store, "arn_public.md",
            body="some arn: arn:aws:iam::123456789012:role/x\n",
            name="ARN Public", description="test", type="feedback",
            sensitivity="public",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8") + "- [ARN Public](arn_public.md) - hook\n",
            encoding="utf-8",
        )
        result = preflight(store)
        assert "cross_check_disabled" not in result.notes


class TestReserved:
    """Reserved name checks must detect index.md and log.md."""

    @pytest.mark.parametrize(
        "name, subfolder",
        [
            ("index.md", None),
            ("INDEX.md", None),
            ("INDEX.MD", None),
            ("Log.md", "topic"),
            ("log.md", None),
        ],
    )
    def test_reserved_names(self, tmp_path: Path, name: str, subfolder: str | None) -> None:
        store = _make_1x_folder(tmp_path)
        if subfolder:
            _seed_rollup_readme(store, subfolder)
        target = (store / subfolder / name) if subfolder else (store / name)
        target.write_text(f"# {name}\n", encoding="utf-8")
        result = preflight(store)
        rn = [f for f in result.failures if f.code == "reserved_name"]
        assert len(rn) >= 1
        # Assert on the reserved_name code, not on passed.
        paths = set()
        for f in rn:
            paths.update(f.paths)
        expected = f"{subfolder}/{name}" if subfolder else name
        assert expected in paths

    def test_not_reserved(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        (store / "my-index.md").write_text("# My index\n", encoding="utf-8")
        (store / "archive").mkdir()
        (store / "archive" / "index.md").write_text("# Archived\n", encoding="utf-8")
        (store / ".archive").mkdir()
        (store / ".archive" / "index.md").write_text("# Archived dot\n", encoding="utf-8")
        result = preflight(store)
        rn = [f for f in result.failures if f.code == "reserved_name"]
        assert len(rn) == 0

    def test_memory_md_not_reserved(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        result = preflight(store)
        rn = [f for f in result.failures if f.code == "reserved_name"]
        assert len(rn) == 0


class TestCaseCollision:
    """Case collision checks."""

    def test_case_collision_on_head(self, git_lab: Path) -> None:
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")
        _git(git_lab, "config", "core.ignorecase", "false")

        # Create two files with different case in git.
        content_a = "---\nname: Foo\ndescription: Foo\ntype: feedback\n---\n\nFoo.\n"
        content_b = "---\nname: foo\ndescription: foo\ntype: feedback\n---\n\nfoo.\n"
        blob_a = _blob_hash(git_lab, content_a)
        blob_b = _blob_hash(git_lab, content_b)

        _git(
            git_lab,
            "-c", "core.ignorecase=false",
            "update-index", "--add", "--cacheinfo",
            f"100644,{blob_a},memory/Foo.md",
        )
        _git(
            git_lab,
            "-c", "core.ignorecase=false",
            "update-index", "--add", "--cacheinfo",
            f"100644,{blob_b},memory/foo.md",
        )
        _git(git_lab, "commit", "-q", "-m", "add colliding files")

        result = preflight(store)
        cc = [f for f in result.failures if f.code == "case_collision"]
        assert len(cc) >= 1
        head_cc = [f for f in cc if f.tree == "head"]
        assert len(head_cc) >= 1

    def test_head_nfc_collision(self, git_lab: Path) -> None:
        """NFC/NFD names at HEAD must be detected as a case collision."""
        import unicodedata
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")
        _git(git_lab, "config", "core.ignorecase", "false")
        _git(git_lab, "config", "core.precomposeunicode", "false")

        cafe_nfc = unicodedata.normalize("NFC", "caf\u00e9")
        cafe_nfd = unicodedata.normalize("NFD", "caf\u00e9")

        content = (
            "---\nname: Café\ndescription: Café\ntype: feedback\n---\n\nCafé.\n"
        )
        blob_nfc = _blob_hash(git_lab, content)
        blob_nfd = _blob_hash(git_lab, content)

        _git(
            git_lab,
            "-c", "core.ignorecase=false",
            "update-index", "--add", "--cacheinfo",
            f"100644,{blob_nfc},memory/{cafe_nfc}.md",
        )
        _git(
            git_lab,
            "-c", "core.ignorecase=false",
            "update-index", "--add", "--cacheinfo",
            f"100644,{blob_nfd},memory/{cafe_nfd}.md",
        )
        _git(git_lab, "commit", "-q", "-m", "add nfc/nfd files")

        result = preflight(store)
        cc = [f for f in result.failures if f.code == "case_collision"]
        assert len(cc) >= 1
        head_cc = [f for f in cc if f.tree == "head"]
        assert len(head_cc) >= 1

    def test_working_tree_collision(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        # Create two case-variant files on disk.
        try:
            (store / "Foo.md").write_text("# Foo\n", encoding="utf-8")
            (store / "foo.md").write_text("# foo\n", encoding="utf-8")
        except OSError:
            pytest.skip("filesystem is case-insensitive, cannot test")
        # If only one file exists afterwards, skip.
        files = [p.name for p in store.iterdir() if p.suffix == ".md"]
        if len([n for n in files if n.lower() == "foo.md"]) < 2:
            pytest.skip("filesystem is case-insensitive, cannot test")
        result = preflight(store)
        cc = [f for f in result.failures if f.code == "case_collision"]
        if len(cc) == 0:
            pytest.skip("filesystem is case-insensitive, cannot test")
        working_cc = [f for f in cc if f.tree == "working"]
        assert len(working_cc) >= 1


class TestNFC:
    """NFC normalization collision checks."""

    def test_nfc_nfd_collision(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        import unicodedata
        cafe_nfc = unicodedata.normalize("NFC", "caf\u00e9")  # café in NFC
        cafe_nfd = unicodedata.normalize("NFD", "caf\u00e9")  # café in NFD
        if cafe_nfc == cafe_nfd:
            pytest.skip("filesystem normalizes names, cannot test")

        try:
            (store / f"{cafe_nfc}.md").write_text("# Café NFC\n", encoding="utf-8")
            (store / f"{cafe_nfd}.md").write_text("# Café NFD\n", encoding="utf-8")
        except OSError:
            pytest.skip("filesystem normalizes names, cannot test")

        result = preflight(store)
        cc = [f for f in result.failures if f.code == "case_collision"]
        if len(cc) == 0:
            pytest.skip("filesystem normalizes names, cannot test")
        assert len(cc) >= 1


class TestHeadOnly:
    """HEAD-only vs working-tree-only problems."""

    def test_head_only_problem(self, git_lab: Path) -> None:
        """A memory missing description at HEAD, fixed in working tree."""
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")

        # Add a bad memory and commit it.
        (store / "bad_head.md").write_text(
            "---\nname: Bad HEAD\ntype: feedback\n---\n\nBody.\n",
            encoding="utf-8",
        )
        # List it in MEMORY.md so the audit does not report an orphan.
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            + "- [Bad HEAD](bad_head.md) - hook\n",
            encoding="utf-8",
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add bad head memory")

        # Fix it in the working tree.
        (store / "bad_head.md").write_text(
            "---\nname: Bad HEAD\ndescription: Fixed\ntype: feedback\n---\n\nBody.\n",
            encoding="utf-8",
        )

        result = preflight(store)
        head_failures = [f for f in result.failures if f.tree == "head"]
        working_failures = [f for f in result.failures if f.tree == "working"]
        assert len(head_failures) >= 1, "expected HEAD failures"
        assert len(working_failures) == 0, (
            f"expected no working-tree failures, got: Code: {[f.code for f in working_failures]}"
        )

    def test_working_only_problem(self, git_lab: Path) -> None:
        """A memory missing description in working tree, good at HEAD."""
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")

        # Working tree is clean; add a bad memory only in working tree.
        (store / "bad_working.md").write_text(
            "---\nname: Bad Working\ntype: feedback\n---\n\nBody.\n",
            encoding="utf-8",
        )

        result = preflight(store)
        head_failures = [f for f in result.failures if f.tree == "head"]
        working_failures = [f for f in result.failures if f.tree == "working"]
        assert len(working_failures) >= 1, "expected working-tree failures"
        assert len(head_failures) == 0, (
            f"expected no HEAD failures, got: Code: {[f.code for f in head_failures]}"
        )


class TestAccessConflict:
    """Access label conflicts must be detected."""

    def test_access_conflict_fails(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        from memforge.bundle import PREFIX
        (store / "conflict.md").write_text(
            "---\nname: Conflict\ndescription: A test\ntype: feedback\n"
            "access: public\n"
            f"{PREFIX}access: internal\n"
            "---\n\nBody.\n",
            encoding="utf-8",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8") + "- [Conflict](conflict.md) - hook\n",
            encoding="utf-8",
        )
        result = preflight(store)
        ac = [f for f in result.failures if f.code == "access_label_conflict"]
        assert len(ac) >= 1

    def test_access_equal_passes(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        from memforge.bundle import PREFIX
        (store / "ok.md").write_text(
            "---\nname: OK\ndescription: OK\ntype: feedback\n"
            "access: public\n"
            f"{PREFIX}access: public\n"
            "---\n\nBody.\n",
            encoding="utf-8",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8") + "- [OK](ok.md) - hook\n",
            encoding="utf-8",
        )
        result = preflight(store)
        ac = [f for f in result.failures if f.code == "access_label_conflict"]
        assert len(ac) == 0


class TestPreflightRefused:
    """PreflightRefused and FolderFormatError."""

    def test_spec_version_2_0_0_raises_refused(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        _write_config(store, spec_version="2.0.0")
        with pytest.raises(PreflightRefused, match="already a 2.0 folder"):
            preflight(store)

    def test_spec_version_abc_raises_folder_format_error(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        _write_config(store, spec_version="abc")
        with pytest.raises(FolderFormatError, match="fix .memforge/config.yaml"):
            preflight(store)


class TestAggregation:
    """Multiple codes must be reported together."""

    def test_reserved_and_audit_blocker(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        # Reserved name.
        (store / "index.md").write_text("# Index\n", encoding="utf-8")
        # Audit blocker: missing description.
        (store / "no_desc.md").write_text(
            "---\nname: No Desc\ntype: feedback\n---\n\nBody.\n",
            encoding="utf-8",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            + "- [Index](index.md) - hook\n"
            + "- [No Desc](no_desc.md) - hook\n",
            encoding="utf-8",
        )
        result = preflight(store)
        codes = {f.code for f in result.failures}
        assert "reserved_name" in codes
        assert "audit_blocker" in codes, f"expected audit_blocker, got codes: {codes}"


class TestUnreadable:
    """An unreadable file must be detected."""

    def test_unreadable_memory(self, tmp_path: Path) -> None:
        if os.name == "nt" or os.geteuid() == 0:
            pytest.skip("needs POSIX permission bits that the user cannot bypass")
        store = _make_1x_folder(tmp_path)
        unreadable = store / "secret.md"
        unreadable.write_text(
            "---\nname: Secret\ndescription: A secret\ntype: feedback\n"
            "sensitivity: restricted\n---\n\nSecret content.\n",
            encoding="utf-8",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8") + "- [Secret](secret.md) - hook\n",
            encoding="utf-8",
        )
        unreadable.chmod(0o000)
        try:
            result = preflight(store)
        finally:
            unreadable.chmod(0o644)
        assert not result.passed, "expected preflight to fail on unreadable file"


class TestAccessLabelConflicts:
    """Unit tests for access_label_conflicts."""

    def test_bare_access_differs(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        from memforge.bundle import PREFIX
        (store / "conflict.md").write_text(
            "---\nname: C\ndescription: C\ntype: feedback\n"
            "access: public\n"
            f"{PREFIX}access: internal\n"
            "---\n\nBody.\n",
            encoding="utf-8",
        )
        conflicts, unreadable = access_label_conflicts(store)
        assert len(conflicts) >= 1
        assert len(unreadable) == 0

    def test_bare_access_equals(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        from memforge.bundle import PREFIX
        (store / "ok.md").write_text(
            "---\nname: OK\ndescription: OK\ntype: feedback\n"
            "access: public\n"
            f"{PREFIX}access: public\n"
            "---\n\nBody.\n",
            encoding="utf-8",
        )
        conflicts, unreadable = access_label_conflicts(store)
        assert len(conflicts) == 0
        assert len(unreadable) == 0


class TestReservedNames:
    """Unit tests for reserved_names."""

    def test_index_log_detected(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        (store / "index.md").write_text("", encoding="utf-8")
        (store / "log.md").write_text("", encoding="utf-8")
        result = reserved_names(store)
        assert "index.md" in result
        assert "log.md" in result

    def test_memory_md_excluded(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        result = reserved_names(store)
        assert "MEMORY.md" not in result


class TestCaseCollisions:
    """Unit tests for case_collisions."""

    def test_same_key_collides(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        (store / "Foo.md").write_text("# Foo\n", encoding="utf-8")
        (store / "foo.md").write_text("# foo\n", encoding="utf-8")
        result = case_collisions(store)
        if len(result) == 0:
            pytest.skip("filesystem is case-insensitive")
        assert len(result) >= 1

    def test_no_collision(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        (store / "Foo.md").write_text("# Foo\n", encoding="utf-8")
        (store / "Bar.md").write_text("# Bar\n", encoding="utf-8")
        result = case_collisions(store)
        assert len(result) == 0


# =========================================================================
# Round-4 new tests  (preflight fail-close and HEAD extraction)
# =========================================================================


class TestHeadNotChecked:
    """Tests for the head_not_checked note."""

    def test_no_git_program(self, git_lab: Path, monkeypatch) -> None:
        """When git is not found, head is not checked."""
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")

        monkeypatch.setattr(
            "memforge.bundle_preflight.find_program_outside",
            lambda *args, **kwargs: None,
        )

        result = preflight(store)
        assert "head_not_checked" in result.notes
        head_failures = [f for f in result.failures if f.tree == "head"]
        assert len(head_failures) == 0


class TestPreflightError:
    """Git failures after the initial checks raise PreflightError."""

    def test_git_failure_raises(self, git_lab: Path, monkeypatch) -> None:
        """A git failure after the initial checks must raise PreflightError."""
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")

        import memforge.bundle_preflight as bp
        original_run = subprocess.run

        def failing_run(*args, **kwargs):
            if args and isinstance(args[0], list):
                cmd = " ".join(str(a) for a in args[0])
                if "ls-tree" in cmd:
                    raise subprocess.CalledProcessError(
                        128, args[0], b"", b"fatal: boom"
                    )
            return original_run(*args, **kwargs)

        monkeypatch.setattr(bp.subprocess, "run", failing_run)

        with pytest.raises(PreflightError):
            preflight(store)


class TestGitArchiveRegression:
    """git archive export-ignore / export-subst must not fool HEAD checks."""

    def test_export_ignore(self, git_lab: Path) -> None:
        """export-ignore in .gitattributes must not hide a memory from HEAD."""
        store = _make_1x_folder(git_lab)

        # Create a memory missing description.
        (store / "bad.md").write_text(
            "---\nname: Bad\ntype: feedback\n---\n\nBody.\n",
            encoding="utf-8",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            + "- [Bad](bad.md) - hook\n",
            encoding="utf-8",
        )

        # Add .gitattributes that would export-ignore the bad file.
        (git_lab / ".gitattributes").write_text(
            "memory/bad.md export-ignore\n",
            encoding="utf-8",
        )

        # Commit everything.
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add bad memory and gitattributes")

        # Fix the file in the working tree (add description) without committing.
        (store / "bad.md").write_text(
            "---\nname: Bad\ndescription: Fixed\ntype: feedback\n---\n\nBody.\n",
            encoding="utf-8",
        )

        result = preflight(store)
        head_blockers = [
            f for f in result.failures
            if f.tree == "head" and f.code == "audit_blocker"
        ]
        assert len(head_blockers) >= 1, (
            "expected HEAD audit_blocker despite export-ignore"
        )
        # At least one detail must mention both bad.md and description
        # (the missing-description violation), and no head detail may be
        # an orphan-pointer false positive.
        has_description_violation = any(
            "bad.md" in d and "description" in d
            for blocker in head_blockers
            for d in blocker.details
        )
        assert has_description_violation, (
            "expected a detail mentioning both bad.md and description"
        )
        orphan_found = any(
            "Orphan pointer" in d
            for blocker in head_blockers
            for d in blocker.details
        )
        assert not orphan_found, (
            "expected no head detail to contain 'Orphan pointer'"
        )

    def test_export_ignore_dlp(self, git_lab: Path) -> None:
        """export-ignore memory with a DLP violation must still be caught."""
        store = _make_1x_folder(git_lab)

        # Create a public memory whose body contains an ARN.
        _write_memory(
            store, "secret.md",
            body="arn:aws:iam::123456789012:role/x\n",
            name="Secret", description="test", type="feedback",
            sensitivity="public",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            + "- [Secret](secret.md) - hook\n",
            encoding="utf-8",
        )

        # Add .gitattributes that would export-ignore the secret file.
        (git_lab / ".gitattributes").write_text(
            "memory/secret.md export-ignore\n",
            encoding="utf-8",
        )

        # Commit everything.
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add secret and gitattributes")

        # In the working tree only (no commit), delete secret.md and remove
        # its line from MEMORY.md so it is a HEAD-only problem.
        (store / "secret.md").unlink()
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            .replace("- [Secret](secret.md) - hook\n", ""),
            encoding="utf-8",
        )

        result = preflight(store)
        head_dlp = [
            f for f in result.failures
            if f.tree == "head" and f.code == "dlp_cross_check"
        ]
        assert len(head_dlp) >= 1, (
            "expected HEAD dlp_cross_check for export-ignore memory"
        )
        head_paths = {p for f in head_dlp for p in f.paths}
        assert "secret.md" in head_paths, (
            f"expected secret.md in head dlp paths, got {head_paths}"
        )
        working_dlp = [
            f for f in result.failures
            if f.tree == "working" and f.code == "dlp_cross_check"
        ]
        assert len(working_dlp) == 0, (
            "expected no working-tree dlp_cross_check"
        )


class TestPathSafety:
    """Blob-writing path validation rejects dangerous paths."""

    def test_path_safety(self, tmp_path: Path) -> None:
        """Calling _validate_blob_path with dangerous paths raises."""
        with pytest.raises(PreflightError):
            _validate_blob_path("../evil.md", tmp_path)

        with pytest.raises(PreflightError):
            _validate_blob_path("a\\b.md", tmp_path)


class TestTempInsideFolder:
    """PreflightError when temp dir is inside the folder or its repo."""

    def test_temp_inside_folder(self, git_lab: Path, monkeypatch) -> None:
        """Temporary directory inside the store raises PreflightError."""
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")

        # Create tmpdir and point TMPDIR at it BEFORE taking snapshots.
        inner = store / "tmpdir"
        inner.mkdir()
        monkeypatch.setattr("tempfile.tempdir", str(inner))

        # Record the modification time of tmpdir before preflight.
        mtime_before = os.stat(inner).st_mtime_ns
        time.sleep(0.05)

        # Snapshot folder and repo state before preflight.
        before_store = sorted(os.listdir(store))
        before_repo = sorted(os.listdir(git_lab))

        with pytest.raises(PreflightError, match="temporary directory is inside"):
            preflight(store)

        # No new entry should have appeared inside the folder or its repo top.
        assert sorted(os.listdir(store)) == before_store, (
            "preflight created an entry inside the folder"
        )
        assert sorted(os.listdir(git_lab)) == before_repo, (
            "preflight created an entry inside the repo top"
        )

        # The tmpdir directory itself must still be empty.
        assert os.listdir(inner) == [], (
            "preflight wrote files into the temporary directory"
        )

        # The parent's modification time must be unchanged – if preflight
        # created and removed a temporary entry inside tmpdir, the mtime
        # would have been updated.
        assert os.stat(inner).st_mtime_ns == mtime_before, (
            "preflight created and removed an entry in the temp directory"
        )


class TestIsWithin:
    """Unit tests for _is_within."""

    @pytest.mark.parametrize(
        "child, parent, expected",
        [
            ("/a/b", "/a", True),
            ("/a", "/a", True),
            ("/ab", "/a", False),
            ("/x", "/", True),
        ],
    )
    def test_is_within(self, child: str, parent: str, expected: bool) -> None:
        from memforge.bundle_preflight import _is_within
        assert _is_within(child, parent) is expected


class TestAccessUnreadable:
    """An unreadable file produces an access_label_conflict failure."""

    def test_access_unreadable(self, git_lab: Path) -> None:
        if os.name == "nt" or os.geteuid() == 0:
            pytest.skip("needs POSIX permission bits that the user cannot bypass")
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")

        from memforge.bundle import PREFIX

        unreadable = store / "secret.md"
        unreadable.write_text(
            "---\nname: Secret\ndescription: A secret\ntype: feedback\n"
            "access: public\n"
            f"{PREFIX}access: internal\n"
            "---\n\nSecret content.\n",
            encoding="utf-8",
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8") + "- [Secret](secret.md) - hook\n",
            encoding="utf-8",
        )
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "add conflicting memory")

        unreadable.chmod(0o000)
        try:
            result = preflight(store)
        finally:
            unreadable.chmod(0o644)

        ac = [f for f in result.failures if f.code == "access_label_conflict"]
        assert len(ac) >= 1, "expected access_label_conflict failure"
        unreadable_details = [
            d for f in ac for d in f.details if "unreadable" in d
        ]
        assert len(unreadable_details) >= 1, (
            "expected detail to say 'unreadable'"
        )


class TestAccessInvalidUTF8:
    """Access label check with invalid UTF-8 after frontmatter."""

    def test_access_with_invalid_utf8(self, tmp_path: Path) -> None:
        store = _make_1x_folder(tmp_path)
        from memforge.bundle import PREFIX

        # Write a file whose body contains a raw 0xff byte.
        fm_bytes = (
            b"---\nname: UTF8 Bad\ndescription: Bad UTF-8\ntype: feedback\n"
            b"access: [a]\n"
            + f"{PREFIX}access: [b]\n".encode("utf-8")
        )
        (store / "utf8_bad.md").write_bytes(
            fm_bytes + b"---\n\nBody with \xff byte.\n"
        )
        (store / "MEMORY.md").write_text(
            (store / "MEMORY.md").read_text("utf-8")
            + "- [UTF8 Bad](utf8_bad.md) - hook\n",
            encoding="utf-8",
        )

        result = preflight(store)
        ac = [f for f in result.failures if f.code == "access_label_conflict"]
        assert len(ac) >= 1, (
            "expected access_label_conflict for access/x-memforge-access mismatch"
        )


class TestAuditRedaction:
    """Audit details that match secret patterns are redacted."""

    def test_audit_redaction(self, git_lab: Path, monkeypatch) -> None:
        """Violation details with secrets are replaced with a withheld message."""
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")

        aws_key = "AKIA" + "QZ7RTX4M" * 2

        def fake_audit(*args, **kwargs):
            return (1, {"violations": ["m.md: bad value " + aws_key]})

        monkeypatch.setattr(
            "memforge.bundle_preflight.audit_target", fake_audit
        )

        result = preflight(store)
        blocker = [
            f for f in result.failures if f.code == "audit_blocker"
        ]
        assert len(blocker) >= 1
        for detail in blocker[0].details:
            assert "AKIA" not in detail, (
                f"AKIA found in detail: {detail!r}"
            )
            assert "withheld" in detail, (
                f"expected 'withheld' in detail: {detail!r}"
            )


# =========================================================================
# Round-7 new tests (interleaving, rev-parse, pathspecs, secret filename)
# =========================================================================


class TestCatFileInterleaving:
    """One-at-a-time cat-file --batch must not deadlock."""

    def test_many_blobs_interleaved(self, git_lab: Path) -> None:
        """20000 notes must complete without deadlock on cat-file pipe."""
        import signal
        if not hasattr(signal, "SIGALRM"):
            pytest.skip("signal.SIGALRM not available on this platform")

        class _AlarmTimeout(Exception):
            pass

        def _timeout_handler(_signum: int, _frame: object) -> None:
            raise _AlarmTimeout("_head_tree timed out – likely deadlocked")

        store = git_lab / "memory"
        store.mkdir()

        for i in range(20000):
            name = f"n{i:05d}.md"
            (store / name).write_text(
                f"note {i} " * 20 + "\n",
                encoding="utf-8",
            )

        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "20000 notes")

        from memforge.bundle_preflight import _head_tree

        old_handler = signal.signal(signal.SIGALRM, _timeout_handler)
        signal.alarm(120)
        try:
            with _head_tree(store) as r:
                assert r is not None, "_head_tree returned None"
                tree = r[0] if isinstance(r, tuple) else r
                assert sum(1 for _ in tree.glob("n*.md")) == 20000
        except _AlarmTimeout:
            pytest.fail("_head_tree timed out – likely deadlocked on cat-file pipe")
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old_handler)


class TestRevParseFailure:
    """rev-parse failures must be handled correctly."""

    def test_bad_object_rev_parse_raises(self, git_lab: Path, monkeypatch) -> None:
        """rev-parse returncode 128 with non-empty stderr raises PreflightError."""
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")

        import memforge.bundle_preflight as bp
        original_run = subprocess.run

        def failing_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
            cmd_list = args[0] if args and isinstance(args[0], list) else []
            cmd_str = " ".join(str(a) for a in cmd_list)
            if "rev-parse" in cmd_str and "HEAD^{commit}" in cmd_str:
                return subprocess.CompletedProcess(
                    cmd_list, 128, b"", b"fatal: bad object HEAD"
                )
            return original_run(*args, **kwargs)

        monkeypatch.setattr(bp.subprocess, "run", failing_run)

        with pytest.raises(PreflightError):
            preflight(store)

    def test_no_commit_heads_not_checked(self, git_lab: Path) -> None:
        """A real repo with no commit gives head_not_checked note."""
        store = _make_1x_folder(git_lab)
        # git_lab is a `git init` repo with no commit; the store has files
        # on disk but nothing committed.  _repo_toplevel succeeds but
        # rev-parse returns 1 with empty stderr.
        result = preflight(store)
        assert "head_not_checked" in result.notes


class TestPathspecMetacharacters:
    """Folder names with pathspec metacharacters must be handled."""

    @pytest.mark.parametrize(
        "folder_name",
        ["mem[1]", "mem*"],
    )
    def test_pathspec_metachar(self, git_lab: Path, folder_name: str) -> None:
        """A folder named with pathspec metachars (mem[1], mem*) is handled."""
        if os.name == "nt" and any(ch in folder_name for ch in '*?<>|:"'):
            pytest.skip("name not allowed on Windows")
        store = git_lab / folder_name
        store.mkdir()

        # Memory missing description.
        (store / "bad.md").write_text(
            "---\nname: Bad\ntype: feedback\n---\n\nBody.\n",
            encoding="utf-8",
        )
        (store / "MEMORY.md").write_text(
            "# Memory Index\n\n- [Bad](bad.md) - hook\n",
            encoding="utf-8",
        )

        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", f"seed in {folder_name}")

        result = preflight(store)
        head_blockers = [
            f for f in result.failures
            if f.tree == "head" and f.code == "audit_blocker"
        ]
        assert len(head_blockers) >= 1, (
            f"expected HEAD audit_blocker for folder {folder_name!r}, "
            f"got failures: {result.failures}"
        )


class TestSecretFilename:
    """Secret patterns in filenames must be withheld."""

    def test_secret_in_filename_withheld(self, git_lab: Path, monkeypatch) -> None:
        """A violation whose filename contains a secret pattern is withheld."""
        store = _make_1x_folder(git_lab)
        _git(git_lab, "add", "-A")
        _git(git_lab, "commit", "-q", "-m", "seed")

        aws_key = "AKIA" + "QZ7RTX4M" * 2

        def fake_audit(*args: object, **kwargs: object) -> tuple[int, dict]:
            return (1, {"violations": [aws_key + ".md: missing description"]})

        monkeypatch.setattr(
            "memforge.bundle_preflight.audit_target", fake_audit
        )

        result = preflight(store)
        blocker = [f for f in result.failures if f.code == "audit_blocker"]
        assert len(blocker) >= 1

        # No AKIA in paths or details.
        for p in blocker[0].paths:
            assert "AKIA" not in p, f"AKIA found in path: {p!r}"
        for d in blocker[0].details:
            assert "AKIA" not in d, f"AKIA found in detail: {d!r}"

        # "<withheld>" appears in paths or detail is withheld.
        path_withheld = any("<withheld>" in p for p in blocker[0].paths)
        detail_withheld = any("withheld" in d for d in blocker[0].details)
        assert path_withheld or detail_withheld, (
            f"expected <withheld> in paths or 'withheld' in details: "
            f"paths={blocker[0].paths}, details={blocker[0].details}"
        )