"""Tests for memforge.bundle_linkcheck (every link resolves).

See SPEC.md §"Archive folder (v2.0.0+)" and §"Folder layout additions".
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from memforge.bundle_linkcheck import LinkFailure, check_links


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

GIT = shutil.which("git") or "git"

needs_git = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="needs git for end-to-end tests",
)


def _write(folder: Path, relpath: str, content: str) -> None:
    """Write *content* to ``folder / relpath``, creating parent dirs."""
    target = folder / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _code(fm: dict | None = None) -> str:
    """Standard frontmatter block for a memory file."""
    if fm is None:
        fm = {"name": "Test", "type": "feedback", "uid": "test-uid"}
    lines = "\n".join(f"{k}: {v!r}" for k, v in fm.items())
    return f"---\n{lines}\n---\n"


def _write_memory(folder: Path, relpath: str, uid: str, body: str = "content.\n") -> None:
    """Write a memory file with minimal frontmatter."""
    text = (
        "---\n"
        f"name: {relpath}\n"
        "type: feedback\n"
        f"uid: {uid}\n"
        "---\n"
        f"{body}"
    )
    _write(folder, relpath, text)


def _git(repo: Path, *args: str) -> str:
    """Run git in *repo* and return stdout."""
    result = subprocess.run(
        [GIT, "-C", str(repo), *args],
        capture_output=True, text=False, check=True, timeout=60,
    )
    return result.stdout.decode("utf-8")


def _write_mem_file(folder: Path, filename: str, body: str = "Content.\n", **fm: object) -> None:
    """Write a memory file with the given frontmatter keys."""
    import yaml as _yaml
    yaml_block = _yaml.dump(dict(fm), default_flow_style=False).strip()
    target = folder / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"---\n{yaml_block}\n---\n\n{body}",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Clean bundle passes
# ---------------------------------------------------------------------------


def test_clean_bundle(tmp_path: Path) -> None:
    """A bundle with no links passes with no failures."""
    _write(tmp_path, "hello.md", "# Hello\nContent.\n")
    assert check_links(tmp_path) == []


def test_resolving_link(tmp_path: Path) -> None:
    """A link to a live file resolves fine."""
    _write(tmp_path, "a.md", "See [b](b.md).\n")
    _write(tmp_path, "b.md", "# B\n")
    assert check_links(tmp_path) == []


def test_resolving_directory_link(tmp_path: Path) -> None:
    """A link to a directory (with/without trailing slash) resolves."""
    _write(tmp_path, "sub/index.md", "# Sub\n")
    _write(tmp_path, "sub/a.md", "# A\n")
    _write(tmp_path, "root.md", "See [sub](sub/).\n")
    assert check_links(tmp_path) == []


def test_resolving_directory_link_no_slash(tmp_path: Path) -> None:
    """A link to a directory without trailing slash resolves."""
    _write(tmp_path, "sub/index.md", "# Sub\n")
    _write(tmp_path, "sub/a.md", "# A\n")
    _write(tmp_path, "root.md", "See [sub](sub).\n")
    assert check_links(tmp_path) == []


# ---------------------------------------------------------------------------
# missing
# ---------------------------------------------------------------------------


def test_link_missing(tmp_path: Path) -> None:
    """A link to a non-existent file is reported as missing."""
    _write(tmp_path, "a.md", "See [b](b.md).\n")
    failures = check_links(tmp_path)
    codes = [f.reason for f in failures]
    assert "missing" in codes


def test_image_missing(tmp_path: Path) -> None:
    """A link to a missing image is reported as missing."""
    _write(tmp_path, "a.md", "![img](img.png)\n")
    failures = check_links(tmp_path)
    reasons = [f.reason for f in failures]
    assert "missing" in reasons


# ---------------------------------------------------------------------------
# escapes_folder
# ---------------------------------------------------------------------------


def test_link_escapes_folder(tmp_path: Path) -> None:
    """A link that escapes the folder is reported."""
    _write(tmp_path, "a.md", "See [out](../../escape.md).\n")
    failures = check_links(tmp_path)
    reasons = [f.reason for f in failures]
    assert "escapes_folder" in reasons


# ---------------------------------------------------------------------------
# archived
# ---------------------------------------------------------------------------


def test_link_into_archive(tmp_path: Path) -> None:
    """A link into .archive/ is reported as archived."""
    _write(tmp_path, ".archive/old.md", "# Old\n")
    _write(tmp_path, "a.md", "See [old](.archive/old.md).\n")
    failures = check_links(tmp_path)
    reasons = [f.reason for f in failures]
    assert "archived" in reasons


def test_link_into_archive_root(tmp_path: Path) -> None:
    """A link into archive/ (without dot) is reported as archived."""
    _write(tmp_path, "archive/old.md", "# Old\n")
    _write(tmp_path, "a.md", "See [old](archive/old.md).\n")
    failures = check_links(tmp_path)
    reasons = [f.reason for f in failures]
    assert "archived" in reasons


# ---------------------------------------------------------------------------
# Dot component → missing (non-archive)
# ---------------------------------------------------------------------------


def test_link_into_hidden(tmp_path: Path) -> None:
    """A link into a .hidden folder is missing (not live)."""
    _write(tmp_path, ".hidden/secret.md", "# Secret\n")
    _write(tmp_path, "a.md", "See [secret](.hidden/secret.md).\n")
    failures = check_links(tmp_path)
    reasons = [f.reason for f in failures]
    assert "missing" in reasons


# ---------------------------------------------------------------------------
# External URLs and #anchors are skipped
# ---------------------------------------------------------------------------


def test_external_url_skipped(tmp_path: Path) -> None:
    """External URLs are skipped (not checked)."""
    _write(tmp_path, "a.md", "See [web](https://example.com).\n")
    assert check_links(tmp_path) == []


def test_anchor_only_skipped(tmp_path: Path) -> None:
    """Fragment-only links are skipped."""
    _write(tmp_path, "a.md", "See [local](#section).\n")
    assert check_links(tmp_path) == []


# ---------------------------------------------------------------------------
# Masks: fenced code, inline code, HTML comments, frontmatter
# ---------------------------------------------------------------------------


def test_link_in_fenced_code_skipped(tmp_path: Path) -> None:
    """A link inside a fenced code block is not checked."""
    _write(tmp_path, "a.md",
           "```\n"
           "[broken](missing.md)\n"
           "```\n")
    assert check_links(tmp_path) == []


def test_link_in_inline_code_skipped(tmp_path: Path) -> None:
    """A link inside inline code is not checked."""
    _write(tmp_path, "a.md",
           "See `[broken](missing.md)` for ref.\n")
    assert check_links(tmp_path) == []


def test_link_in_html_comment_skipped(tmp_path: Path) -> None:
    """A link inside an HTML comment is not checked."""
    _write(tmp_path, "a.md",
           "<!-- [broken](missing.md) -->\n")
    assert check_links(tmp_path) == []


def test_link_in_frontmatter_skipped(tmp_path: Path) -> None:
    """A link inside frontmatter is not checked."""
    _write(tmp_path, "a.md",
           "---\n"
           "related: \"[link](missing.md)\"\n"
           "---\n"
           "# A\n")
    assert check_links(tmp_path) == []


# ---------------------------------------------------------------------------
# mem: URI
# ---------------------------------------------------------------------------


def test_mem_known_uid(tmp_path: Path) -> None:
    """A mem: URI pointing to a known uid resolves."""
    _write_memory(tmp_path, "target.md", "uid-123")
    _write_memory(tmp_path, "source.md", "uid-456", body="See [t](mem:uid-123).\n")
    assert check_links(tmp_path) == []


def test_mem_unknown_uid(tmp_path: Path) -> None:
    """A mem: URI pointing to an unknown uid is reported."""
    _write_memory(tmp_path, "source.md", "uid-456", body="See [t](mem:uid-unknown).\n")
    failures = check_links(tmp_path)
    reasons = [f.reason for f in failures]
    assert "unknown_uid" in reasons


def test_mem_uid_in_archive_unknown(tmp_path: Path) -> None:
    """A mem: URI pointing to a uid that is in archive is unknown_uid."""
    _write_memory(tmp_path, ".archive/old.md", "uid-old")
    _write_memory(tmp_path, "source.md", "uid-456", body="See [t](mem:uid-old).\n")
    failures = check_links(tmp_path)
    reasons = [f.reason for f in failures]
    assert "unknown_uid" in reasons


def test_mem_uid_in_plain_archive_dir_unknown(tmp_path: Path) -> None:
    """A mem: URI pointing to a uid in archive/ is unknown_uid."""
    _write_memory(tmp_path, "archive/old.md", "uid-old")
    _write_memory(tmp_path, "source.md", "uid-456", body="See [t](mem:uid-old).\n")
    failures = check_links(tmp_path)
    reasons = [f.reason for f in failures]
    assert "unknown_uid" in reasons


def test_mem_uid_in_plain_archive_dir_definition_unknown(tmp_path: Path) -> None:
    """A mem: reference definition into archive/ is unknown_uid at the definition."""
    _write_memory(tmp_path, "archive/old.md", "uid-old")
    _write_memory(tmp_path, "source.md", "uid-456", body="See [t][r].\n\n[r]: mem:uid-old\n")
    failures = check_links(tmp_path)
    defs = [f for f in failures if f.kind == "definition"]
    assert len(defs) == 1
    assert defs[0].reason == "unknown_uid"


def test_mem_uid_live_beside_archive_dir_resolves(tmp_path: Path) -> None:
    """A mem: URI pointing to a live file next to archive/ resolves."""
    _write_memory(tmp_path, "archive/old.md", "uid-old")
    _write_memory(tmp_path, "live.md", "uid-live")
    _write_memory(tmp_path, "source.md", "uid-456", body="See [t](mem:uid-live).\n")
    assert check_links(tmp_path) == []


def test_mem_uid_claimed_by_two_files_ambiguous(tmp_path: Path) -> None:
    """A mem: URI whose uid is claimed by two files is ambiguous."""
    _write_memory(tmp_path, "one.md", "uid-dup")
    _write_memory(tmp_path, "two.md", "uid-dup")
    _write_memory(tmp_path, "source.md", "uid-456", body="See [t](mem:uid-dup).\n")
    failures = check_links(tmp_path)
    assert len(failures) == 1
    assert failures[0].kind == "mem"
    assert failures[0].reason == "ambiguous"
    assert failures[0].path == "source.md"


def test_mem_uid_claimed_by_two_files_definition_ambiguous(tmp_path: Path) -> None:
    """A mem: reference definition with an ambiguous uid is ambiguous."""
    _write_memory(tmp_path, "one.md", "uid-dup")
    _write_memory(tmp_path, "two.md", "uid-dup")
    _write_memory(tmp_path, "source.md", "uid-456", body="See [t][r].\n\n[r]: mem:uid-dup\n")
    failures = check_links(tmp_path)
    assert len(failures) == 1
    assert failures[0].kind == "definition"
    assert failures[0].reason == "ambiguous"


def test_mem_uid_unique_still_resolves(tmp_path: Path) -> None:
    """Distinct uids in separate files still resolve."""
    _write_memory(tmp_path, "one.md", "uid-one")
    _write_memory(tmp_path, "two.md", "uid-two")
    _write_memory(tmp_path, "source.md", "uid-456", body="See [t](mem:uid-one).\n")
    assert check_links(tmp_path) == []


# ---------------------------------------------------------------------------
# Wikilinks
# ---------------------------------------------------------------------------


def test_wikilink_resolves(tmp_path: Path) -> None:
    """A wikilink by basename resolves."""
    _write(tmp_path, "target.md", "# Target\n")
    _write(tmp_path, "source.md", "See [[target]].\n")
    assert check_links(tmp_path) == []


def test_wikilink_path_resolves(tmp_path: Path) -> None:
    """A wikilink by path resolves."""
    _write(tmp_path, "sub/target.md", "# Target\n")
    _write(tmp_path, "source.md", "See [[sub/target]].\n")
    assert check_links(tmp_path) == []


def test_wikilink_missing(tmp_path: Path) -> None:
    """A wikilink with no matching file is reported."""
    _write(tmp_path, "source.md", "See [[missing]].\n")
    failures = check_links(tmp_path)
    reasons = [f.reason for f in failures]
    assert "missing" in reasons


def test_wikilink_path_missing(tmp_path: Path) -> None:
    """A wikilink by path with no matching file is reported."""
    _write(tmp_path, "source.md", "See [[sub/missing]].\n")
    failures = check_links(tmp_path)
    reasons = [f.reason for f in failures]
    assert "missing" in reasons


def test_wikilink_path_into_plain_archive_dir_missing(tmp_path: Path) -> None:
    """A wikilink by path into archive/ is missing (not live)."""
    _write(tmp_path, "archive/old.md", "# Old\n")
    _write(tmp_path, "a.md", "See [[archive/old]].\n")
    failures = check_links(tmp_path)
    assert len(failures) == 1
    assert failures[0].kind == "wikilink"
    assert failures[0].reason == "missing"


def test_wikilink_basename_only_in_plain_archive_dir_missing(tmp_path: Path) -> None:
    """A wikilink by basename whose only match is in archive/ is missing."""
    _write(tmp_path, "archive/old.md", "# Old\n")
    _write(tmp_path, "a.md", "See [[old]].\n")
    failures = check_links(tmp_path)
    assert len(failures) == 1
    assert failures[0].kind == "wikilink"
    assert failures[0].reason == "missing"


def test_wikilink_basename_live_beside_archive_dir_resolves(tmp_path: Path) -> None:
    """A wikilink by basename matching a live file beside archive/ resolves."""
    _write(tmp_path, "archive/old.md", "# Old\n")
    _write(tmp_path, "old.md", "# Old\n")
    _write(tmp_path, "a.md", "See [[old]].\n")
    assert check_links(tmp_path) == []


def test_duplicate_reference_definition_first_wins_broken(tmp_path: Path) -> None:
    """Duplicate reference definitions: the first one is used and flagged."""
    _write(tmp_path, "b.md", "# B\n")
    _write(tmp_path, "a.md",
           "See [x][r].\n"
           "\n"
           "[r]: gone.md\n"
           "[r]: b.md\n")
    failures = check_links(tmp_path)
    assert len(failures) == 1
    assert failures[0].kind == "definition"
    assert failures[0].reason == "missing"
    assert failures[0].line == 3


def test_duplicate_reference_definition_first_wins_valid(tmp_path: Path) -> None:
    """Duplicate reference definitions: the first one resolving passes."""
    _write(tmp_path, "b.md", "# B\n")
    _write(tmp_path, "a.md",
           "See [x][r].\n"
           "\n"
           "[r]: b.md\n"
           "[r]: gone.md\n")
    assert check_links(tmp_path) == []


# ---------------------------------------------------------------------------
# Reference definitions checked only when used
# ---------------------------------------------------------------------------


def test_used_reference_definition_checked(tmp_path: Path) -> None:
    """A used reference definition with a bad target is flagged."""
    _write(tmp_path, "a.md",
           "[label][ref]\n"
           "\n"
           "[ref]: missing.md\n")
    failures = check_links(tmp_path)
    reasons = [f.reason for f in failures]
    assert "missing" in reasons


def test_unused_reference_definition_not_flagged(tmp_path: Path) -> None:
    """An unused reference definition is not flagged."""
    _write(tmp_path, "a.md",
           "[ref]: missing.md\n")
    assert check_links(tmp_path) == []


def test_undefined_reference_not_flagged(tmp_path: Path) -> None:
    """An undefined reference (no definition) is not flagged."""
    _write(tmp_path, "a.md",
           "[label][undefined]\n")
    assert check_links(tmp_path) == []


def test_definition_reported_at_definition_line(tmp_path: Path) -> None:
    """A reference definition failure reports the definition's line."""
    _write(tmp_path, "a.md",
           "start\n"
           "\n"
           "[label][ref]\n"
           "\n"
           "[ref]: missing.md\n")
    failures = check_links(tmp_path)
    defs = [f for f in failures if f.kind == "definition"]
    assert len(defs) == 1
    assert defs[0].line == 5


# ---------------------------------------------------------------------------
# Dot folders and symlinks
# ---------------------------------------------------------------------------


def test_archive_folder_not_scanned(tmp_path: Path) -> None:
    """Files under .archive/ are not scanned for links."""
    _write(tmp_path, ".archive/old.md",
           "See [broken](missing.md).\n")
    assert check_links(tmp_path) == []


def test_symlink_skipped(tmp_path: Path) -> None:
    """A symlink is not scanned."""
    _write(tmp_path, "real.md", "content.\n")
    link = tmp_path / "link.md"
    try:
        os.symlink(tmp_path / "real.md", link)
    except (OSError, NotImplementedError):
        if os.name == "nt":
            pytest.skip("symlink creation failed on Windows")
        raise
    # Should pass without errors (symlink is skipped).
    assert check_links(tmp_path) == []


# ---------------------------------------------------------------------------
# Sorted output
# ---------------------------------------------------------------------------


def test_sorted_output(tmp_path: Path) -> None:
    """Failures are sorted by (path, line, kind, target)."""
    _write(tmp_path, "b/file.md",
           "See [a](missing-a.md) and [b](missing-b.md).\n")
    _write(tmp_path, "a/file.md",
           "See [x](missing-x.md).\n")
    failures = check_links(tmp_path)
    keys = [(f.path, f.line, f.kind, f.target) for f in failures]
    assert keys == sorted(keys)


# ---------------------------------------------------------------------------
# Line numbers
# ---------------------------------------------------------------------------


def test_line_numbers(tmp_path: Path) -> None:
    """Failures carry the correct 1-based line number."""
    _write(tmp_path, "a.md",
           "line1\n"
           "line2 [broken](missing.md)\n"
           "line3\n")
    failures = check_links(tmp_path)
    assert len(failures) == 1
    assert failures[0].line == 2


# ---------------------------------------------------------------------------
# Kind
# ---------------------------------------------------------------------------


def test_kind_inline(tmp_path: Path) -> None:
    """An inline link to a missing file has kind 'inline'."""
    _write(tmp_path, "a.md", "[x](missing.md)\n")
    for f in check_links(tmp_path):
        assert f.kind == "inline"


def test_kind_image(tmp_path: Path) -> None:
    """An image link to a missing file has kind 'image'."""
    _write(tmp_path, "a.md", "![x](missing.png)\n")
    for f in check_links(tmp_path):
        assert f.kind == "image"


def test_kind_wikilink(tmp_path: Path) -> None:
    """A missing wikilink has kind 'wikilink'."""
    _write(tmp_path, "a.md", "[[missing]]\n")
    for f in check_links(tmp_path):
        assert f.kind == "wikilink"


def test_kind_mem(tmp_path: Path) -> None:
    """An unknown mem: URI has kind 'mem'."""
    _write_memory(tmp_path, "source.md", "uid-1", body="See [x](mem:unknown).\n")
    for f in check_links(tmp_path):
        assert f.kind == "mem"


# ---------------------------------------------------------------------------
# Unreadable file
# ---------------------------------------------------------------------------


def _chmod_makes_unreadable(path: Path) -> bool:
    """Remove all permissions from *path*; return True when it is now unreadable.

    chmod 000 has no effect on Windows or for root on POSIX, so the caller
    skips the test when the file can still be opened.
    """
    try:
        os.chmod(path, 0o000)
    except OSError:
        return False
    try:
        with open(path, "rb"):
            pass
    except OSError:
        return True
    return False


def test_unreadable_file_reported(tmp_path: Path) -> None:
    """An unreadable live .md file is reported with kind 'file', line 1."""
    target = tmp_path / "unreadable.md"
    target.write_text("content", encoding="utf-8")
    if not _chmod_makes_unreadable(target):
        os.chmod(target, 0o644)
        pytest.skip("file stays readable after chmod 000 (Windows or root)")
    try:
        failures = check_links(tmp_path)
        assert any(f.kind == "file" and f.reason == "unreadable" and f.line == 1 for f in failures)
    finally:
        os.chmod(target, 0o644)


# ---------------------------------------------------------------------------
# End-to-end smoke test
# ---------------------------------------------------------------------------


@needs_git
def test_e2e_smoke(tmp_path: Path, monkeypatch) -> None:
    """Build a real store then check_links reports no failures."""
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
    store = repo
    _write_mem_file(
        store, "feedback_one.md",
        body="First memory body.\n",
        name="One", description="First memory", type="feedback",
        uid="mem-2024-01-01-one", sensitivity="internal",
        status="active",
    )
    _write_mem_file(
        store, "sub/project_two.md",
        body="Second memory body.\n",
        name="Two", description="Second memory", type="project",
        uid="mem-2024-01-02-two", sensitivity="internal",
        status="active",
    )
    (store / "MEMORY.md").write_text(
        "# Memory Index\n\n"
        "- [One](feedback_one.md) - First memory\n"
        "- [Two](sub/project_two.md) - Second memory\n",
        encoding="utf-8",
    )
    archive = store / "archive"
    archive.mkdir()
    _write_mem_file(
        archive, "archived_x.md",
        body="Archived content.\n",
        name="Archived X", description="Archived", type="reference",
        uid="mem-2023-01-01-archived",
    )
    _write_mem_file(
        store, "link_to_archive.md",
        body="See [old](archive/archived_x.md) for reference.\n",
        name="Ref", description="ref", type="reference",
        uid="mem-2024-03-01-ref",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed store")
    from memforge.bundle_build import build
    with build(store) as bt:
        # Verify the build contains memories under sub/.
        sub_mds = [p for p in (bt.folder / "sub").iterdir() if p.suffix == ".md"]
        assert len(sub_mds) >= 1, "build has no memory under sub/"
        failures = check_links(bt.folder)
        assert failures == [], f"check_links reported failures: {failures}"