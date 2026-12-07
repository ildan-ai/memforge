"""Tests for memforge.bundle_okf (OKF §11.1 conformance checker).

See SPEC.md §"Invariants", item 29; OKF §11.1.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from memforge.bundle_okf import OkfFailure, check_okf


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

GIT = shutil.which("git") or "git"

needs_git = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="needs git for end-to-end tests",
)


def _write(folder: Path, relpath: str, content: str) -> None:
    """Write *content* to ``folder / relpath``, creating parent dirs.

    Bytes are written exactly, so a test that embeds CR or CRLF gets those
    bytes on every platform.
    """
    target = folder / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content.encode("utf-8"))


def _okf_codes(folder: Path) -> list[str]:
    """Return sorted failure codes from check_okf."""
    return sorted(f.code for f in check_okf(folder))


def _okf_by_code(folder: Path) -> dict[str, list[OkfFailure]]:
    """Return failures grouped by code."""
    result: dict[str, list[OkfFailure]] = {}
    for f in check_okf(folder):
        result.setdefault(f.code, []).append(f)
    return result


def _git(repo: Path, *args: str) -> str:
    """Run git in *repo* and return stdout."""
    result = subprocess.run(
        [GIT, "-C", str(repo), *args],
        capture_output=True, text=False, check=True, timeout=60,
    )
    return result.stdout.decode("utf-8")


def _write_memory(folder: Path, filename: str, body: str = "Content.\n", **fm: object) -> None:
    """Write a memory file with the given frontmatter keys."""
    import yaml as _yaml
    yaml_block = _yaml.dump(dict(fm), default_flow_style=False).strip()
    target = folder / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"---\n{yaml_block}\n---\n\n{body}",
        encoding="utf-8",
    )


def _write_config(folder: Path, **config: object) -> None:
    """Write .memforge/config.yaml."""
    import yaml as _yaml
    (folder / ".memforge").mkdir(parents=True, exist_ok=True)
    with (folder / ".memforge" / "config.yaml").open("w") as f:
        _yaml.dump(config, f)


def _make_1x_store(repo: Path, subfolder: str | None = None) -> Path:
    """Create a minimal 1.x store under repo, commit it, return the store path."""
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
    (store / "MEMORY.md").write_text(
        "# Memory Index\n\n"
        "- [One](feedback_one.md) - First memory\n"
        "- [Two](project_two.md) - Second memory\n",
        encoding="utf-8",
    )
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


# ---------------------------------------------------------------------------
# Clean bundle passes
# ---------------------------------------------------------------------------


def test_clean_bundle(tmp_path: Path) -> None:
    """A bundle with a single clean .md file passes with no failures."""
    _write(tmp_path, "hello.md", "# Hello\n\nSome content.\n")
    assert check_okf(tmp_path) == []


def test_clean_index_root(tmp_path: Path) -> None:
    """Root index.md with frontmatter is allowed."""
    _write(tmp_path, "index.md",
           "---\n"
           "okf_version: \"0.3\"\n"
           "title: Memory Index\n"
           "---\n"
           "# Memory Index\n"
           "\n"
           "- [Item](item.md)\n")
    _write(tmp_path, "item.md", "# Item\n")
    assert check_okf(tmp_path) == []


# ---------------------------------------------------------------------------
# frontmatter_not_mapping
# ---------------------------------------------------------------------------


def test_frontmatter_not_mapping(tmp_path: Path) -> None:
    """A file with a malformed frontmatter (non-mapping) triggers the failure."""
    _write(tmp_path, "bad.md",
           "---\n"
           "- item\n"
           "- another\n"
           "---\n"
           "body\n")
    failures = check_okf(tmp_path)
    codes = [f.code for f in failures]
    assert "frontmatter_not_mapping" in codes


def test_frontmatter_not_mapping_yaml_error(tmp_path: Path) -> None:
    """A file with a YAML parse error in frontmatter triggers failure."""
    _write(tmp_path, "bad.md",
           "---\n"
           "name: value\n"
           "unquoted: colon: here\n"
           "---\n"
           "body\n")
    failures = check_okf(tmp_path)
    codes = [f.code for f in failures]
    assert "frontmatter_not_mapping" in codes


# ---------------------------------------------------------------------------
# index_frontmatter_in_subfolder
# ---------------------------------------------------------------------------


def test_index_frontmatter_in_subfolder(tmp_path: Path) -> None:
    """A non-root index.md with frontmatter triggers the failure."""
    _write(tmp_path, "sub/index.md",
           "---\n"
           "title: Sub Index\n"
           "---\n"
           "# Sub\n"
           "\n"
           "- [A](a.md)\n")
    _write(tmp_path, "sub/a.md", "# A\n")
    failures = check_okf(tmp_path)
    codes = [f.code for f in failures]
    assert "index_frontmatter_in_subfolder" in codes


def test_index_no_frontmatter_in_subfolder_is_fine(tmp_path: Path) -> None:
    """A subfolder index.md without frontmatter is fine."""
    _write(tmp_path, "sub/index.md",
           "# Sub\n"
           "\n"
           "- [A](a.md)\n")
    _write(tmp_path, "sub/a.md", "# A\n")
    assert check_okf(tmp_path) == []


def test_root_index_with_frontmatter_is_fine(tmp_path: Path) -> None:
    """Root index.md with frontmatter is allowed (not a subfolder)."""
    _write(tmp_path, "index.md",
           "---\n"
           "okf_version: \"0.3\"\n"
           "---\n"
           "# Root\n")
    assert check_okf(tmp_path) == []


# ---------------------------------------------------------------------------
# index_body_malformed
# ---------------------------------------------------------------------------


def test_index_body_malformed(tmp_path: Path) -> None:
    """A non-heading, non-list line in an index.md body triggers failure."""
    _write(tmp_path, "index.md",
           "# Memory Index\n"
           "\n"
           "- [Item](item.md)\n"
           "this is prose\n")
    failures = check_okf(tmp_path)
    codes = [f.code for f in failures]
    assert "index_body_malformed" in codes
    # Check the line number.
    malformed = [f for f in failures if f.code == "index_body_malformed"]
    assert len(malformed) == 1
    assert malformed[0].line == 4  # "this is prose" is line 4


def test_index_body_list_items_accepted(tmp_path: Path) -> None:
    """List items starting with - or * are accepted in index.md."""
    _write(tmp_path, "index.md",
           "# Index\n"
           "\n"
           "- item\n"
           "* another\n"
           "   * indented\n")
    assert check_okf(tmp_path) == []


def test_index_body_blank_lines_accepted(tmp_path: Path) -> None:
    """Blank lines in index.md body are accepted."""
    _write(tmp_path, "index.md",
           "# Index\n"
           "\n"
           "\n"
           "- item\n")
    assert check_okf(tmp_path) == []


def test_index_body_fenced_code_skipped(tmp_path: Path) -> None:
    """Lines inside fenced code blocks in index.md are not checked."""
    _write(tmp_path, "index.md",
           "# Index\n"
           "\n"
           "```\n"
           "this is code, not checked\n"
           "```\n"
           "- item\n")
    assert check_okf(tmp_path) == []


def test_index_body_tilde_line_inside_backtick_fence_skipped(tmp_path: Path) -> None:
    """A tilde line inside a backtick fence does not close the fence."""
    _write(tmp_path, "index.md",
           "# Index\n"
           "\n"
           "```\n"
           "~~~\n"
           "this is code, not checked\n"
           "```\n"
           "- item\n")
    assert check_okf(tmp_path) == []


def test_index_body_shorter_fence_does_not_close_longer(tmp_path: Path) -> None:
    """A three-backtick line does not close a four-backtick fence."""
    _write(tmp_path, "index.md",
           "# Index\n"
           "\n"
           "````\n"
           "```\n"
           "still code\n"
           "````\n"
           "- item\n")
    assert check_okf(tmp_path) == []


def test_index_body_after_closed_fence_checked(tmp_path: Path) -> None:
    """Lines after a closed fence are checked again."""
    _write(tmp_path, "index.md",
           "# Index\n"
           "\n"
           "```\n"
           "code\n"
           "```\n"
           "not a list line\n")
    failures = check_okf(tmp_path)
    malformed = [f for f in failures if f.code == "index_body_malformed"]
    assert len(malformed) == 1
    assert malformed[0].line == 6


def test_index_body_line_numbers_count_frontmatter(tmp_path: Path) -> None:
    """Line numbers for index body violations count frontmatter lines."""
    _write(tmp_path, "index.md",
           "---\n"
           "okf_version: \"0.3\"\n"
           "---\n"
           "# Index\n"
           "prose\n")
    failures = check_okf(tmp_path)
    malformed = [f for f in failures if f.code == "index_body_malformed"]
    assert len(malformed) == 1
    # Frontmatter occupies lines 1-3 (---, okf_version, ---). Body starts
    # at line 4. "prose" is line 5.
    assert malformed[0].line == 5


# ---------------------------------------------------------------------------
# log_frontmatter
# ---------------------------------------------------------------------------


def test_log_frontmatter(tmp_path: Path) -> None:
    """A log.md with frontmatter triggers the failure."""
    _write(tmp_path, "log.md",
           "---\n"
           "title: Log\n"
           "---\n"
           "## 2024-01-01\n"
           "Entry.\n")
    failures = check_okf(tmp_path)
    codes = [f.code for f in failures]
    assert "log_frontmatter" in codes


def test_log_no_frontmatter_is_fine(tmp_path: Path) -> None:
    """A log.md without frontmatter is fine."""
    _write(tmp_path, "log.md",
           "## 2024-01-01\n"
           "Entry.\n")
    assert check_okf(tmp_path) == []


# ---------------------------------------------------------------------------
# log_heading_not_date
# ---------------------------------------------------------------------------


def test_log_heading_not_date(tmp_path: Path) -> None:
    """A level-2 heading in log.md that is not an ISO date triggers failure."""
    _write(tmp_path, "log.md",
           "## not-a-date\n"
           "Entry.\n")
    failures = check_okf(tmp_path)
    codes = [f.code for f in failures]
    assert "log_heading_not_date" in codes


def test_log_date_heading_accepted(tmp_path: Path) -> None:
    """An ISO date level-2 heading in log.md is accepted."""
    _write(tmp_path, "log.md",
           "## 2024-01-01\n"
           "Entry.\n")
    assert check_okf(tmp_path) == []


def test_log_date_heading_accepted_line_number(tmp_path: Path) -> None:
    """An invalid heading reports the exact line number."""
    _write(tmp_path, "log.md",
           "## 2024-01-01\n"
           "## bad-date\n")
    failures = check_okf(tmp_path)
    bad = [f for f in failures if f.code == "log_heading_not_date"]
    assert len(bad) == 1
    assert bad[0].line == 2


def test_log_fenced_code_skipped(tmp_path: Path) -> None:
    """Level-2 headings inside fenced code blocks are not checked."""
    _write(tmp_path, "log.md",
           "## 2024-01-01\n"
           "\n"
           "```\n"
           "## not-checked\n"
           "```\n")
    assert check_okf(tmp_path) == []


def test_log_tilde_line_inside_backtick_fence_skipped(tmp_path: Path) -> None:
    """A tilde line inside a backtick fence does not close the fence."""
    _write(tmp_path, "log.md",
           "## 2024-01-01\n"
           "\n"
           "```\n"
           "~~~\n"
           "## not-checked\n"
           "```\n")
    assert check_okf(tmp_path) == []


# ---------------------------------------------------------------------------
# Dot folders ignored
# ---------------------------------------------------------------------------


def test_archive_folder_ignored(tmp_path: Path) -> None:
    """Files under .archive/ are not checked."""
    _write(tmp_path, ".archive/old.md",
           "---\n"
           "- list\n"
           "---\n"
           "body\n")
    assert check_okf(tmp_path) == []


def test_dot_folder_ignored(tmp_path: Path) -> None:
    """Files under .memforge/ are not checked."""
    _write(tmp_path, ".memforge/config.yaml",
           "spec_version: \"2.0.0\"\n")
    assert check_okf(tmp_path) == []


# ---------------------------------------------------------------------------
# Symlink skipped
# ---------------------------------------------------------------------------


def test_symlink_skipped(tmp_path: Path) -> None:
    """A symlinked .md file is skipped (not followed)."""
    _write(tmp_path, "real.md",
           "---\n"
           "- list\n"
           "---\n")
    target = tmp_path / "real.md"
    link = tmp_path / "link.md"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        if os.name == "nt":
            pytest.skip("symlink creation failed on Windows")
        raise
    # The symlink should not be followed; only real.md is checked.
    failures = check_okf(tmp_path)
    # real.md has a list frontmatter, so it fails.
    assert len(failures) == 1
    assert failures[0].path == "real.md"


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
    """An unreadable live .md file is reported as unreadable, not raised."""
    target = tmp_path / "unreadable.md"
    target.write_text("content", encoding="utf-8")
    # Make it unreadable (remove permissions).
    if not _chmod_makes_unreadable(target):
        os.chmod(target, 0o644)
        pytest.skip("file stays readable after chmod 000 (Windows or root)")
    try:
        failures = check_okf(tmp_path)
        codes = [f.code for f in failures]
        assert "unreadable" in codes
    finally:
        # Restore so cleanup works.
        os.chmod(target, 0o644)


# ---------------------------------------------------------------------------
# Multiple failures
# ---------------------------------------------------------------------------


def test_multiple_failures(tmp_path: Path) -> None:
    """All failures are collected; never stops at the first."""
    _write(tmp_path, "index.md",
           "---\n"
           "- list\n"  # frontmatter_not_mapping
           "---\n"
           "# Index\n"
           "prose\n")  # index_body_malformed
    failures = check_okf(tmp_path)
    codes = set(f.code for f in failures)
    assert "frontmatter_not_mapping" in codes
    assert "index_body_malformed" in codes


# ---------------------------------------------------------------------------
# Deterministic sort order
# ---------------------------------------------------------------------------


def test_sorted_output(tmp_path: Path) -> None:
    """Failures are sorted by (path, line)."""
    _write(tmp_path, "b.md", "# Ok\n")
    _write(tmp_path, "a.md",
           "---\n"
           "- list\n"
           "---\n"
           "# Not index\n")
    _write(tmp_path, "sub/log.md",
           "## bad\n")
    failures = check_okf(tmp_path)
    paths = [(f.path, f.line) for f in failures]
    assert paths == sorted(paths)


# ---------------------------------------------------------------------------
# CRLF line endings
# ---------------------------------------------------------------------------


def test_crlf_body_start_line(tmp_path: Path) -> None:
    """A CRLF-terminated file gets correct body start line numbers."""
    _write(tmp_path, "index.md",
           "---\r\n"
           'okf_version: "0.3"\r\n'
           "---\r\n"
           "# Index\r\n"
           "prose\r\n")
    failures = check_okf(tmp_path)
    malformed = [f for f in failures if f.code == "index_body_malformed"]
    assert len(malformed) == 1
    # Frontmatter lines 1-3 (---, okf_version, ---). Body starts at line 4.
    # "prose" is line 5.
    assert malformed[0].line == 5


def test_cr_only_body_start_line(tmp_path: Path) -> None:
    """A CR-only terminated file gets correct body start line numbers."""
    _write(tmp_path, "index.md",
           "---\n"
           "okf_version: \"0.3\"\r"
           "---\r"
           "# Index\r"
           "prose\r")
    failures = check_okf(tmp_path)
    malformed = [f for f in failures if f.code == "index_body_malformed"]
    assert len(malformed) == 1
    assert malformed[0].line == 5


def test_crlf_log_heading_line(tmp_path: Path) -> None:
    """A CRLF-terminated log.md gets correct line numbers."""
    _write(tmp_path, "log.md",
           "## 2024-01-01\r\n"
           "## bad-date\r\n")
    failures = check_okf(tmp_path)
    bad = [f for f in failures if f.code == "log_heading_not_date"]
    assert len(bad) == 1
    assert bad[0].line == 2


# ---------------------------------------------------------------------------
# End-to-end smoke test
# ---------------------------------------------------------------------------


@needs_git
def test_e2e_smoke(tmp_path: Path, monkeypatch) -> None:
    """Build a real store then check_okf reports no failures."""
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
    _write_memory(
        store, "feedback_one.md",
        body="First memory body.\n",
        name="One", description="First memory", type="feedback",
        uid="mem-2024-01-01-one", sensitivity="internal",
        status="active",
    )
    _write_memory(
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
    _write_memory(
        archive, "archived_x.md",
        body="Archived content.\n",
        name="Archived X", description="Archived", type="reference",
        uid="mem-2023-01-01-archived",
    )
    _write_memory(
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
        failures = check_okf(bt.folder)
        assert failures == [], f"check_okf reported failures: {failures}"