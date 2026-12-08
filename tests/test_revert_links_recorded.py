"""The revert restores only the link text the migration recorded.

The mapping file the migration leaves in ``.memforge`` is not committed and
anyone with write access to the folder can edit it.  The revert must put back
only what the migration changed, so each recorded hunk is checked against the
pre-migration commit, and a ``mem:`` link is restored only when it names an
archived memory.
"""

from __future__ import annotations

import json
import shutil

import pytest

from memforge.bundle_revert import plan_revert, revert
from memforge.migrate import LINKS_PATH, migrate

from tests._migrate_lab import (  # noqa: F401
    _write,
    git_lab,
    memory_text,
    run_git,
    seed_store,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

TITLED = 'Use alpha. See [old](archive/old.md "the title").\n'
MEM_ARCHIVED = "See [the old one](mem:mem-old-003).\n"
MEM_LIVE = "See [beta](mem:mem-beta-002).\n"
PLAIN = "See beta.\n"
FENCED = "```\nSee [fenced](archive/old.md).\n```\n"
PLAIN_FENCED = "See fenced.\n"


def _migrated_store(repo, *lines):
    """A migrated store whose alpha.md body is *lines*; the archive holds old.md."""
    store = seed_store(repo)
    body = "".join(lines).rstrip("\n")
    _write(store, "alpha.md", memory_text("Alpha", "mem-alpha-001", "Alpha rule", body))
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "edit alpha")
    out = migrate(store)
    assert out.ok, (out.code, out.detail)
    return store


def _alpha(store):
    return (store / "alpha.md").read_bytes().decode("utf-8").replace("\r\n", "\n")


def _load(store):
    return json.loads((store / LINKS_PATH).read_text(encoding="utf-8"))


def _save(store, data):
    text = json.dumps(data, indent=1, sort_keys=True) + "\n"
    (store / LINKS_PATH).write_bytes(text.encode("utf-8"))


def test_the_migration_turned_the_archive_link_into_plain_text(git_lab):
    store = _migrated_store(git_lab, TITLED, MEM_LIVE, PLAIN)

    text = _alpha(store)

    assert "Use alpha. See old.\n" in text
    assert MEM_LIVE in text
    assert len(_load(store)["files"]["alpha.md"]) == 1


def test_the_link_the_migration_recorded_comes_back_as_it_was(git_lab):
    store = _migrated_store(git_lab, TITLED, MEM_LIVE, PLAIN)

    out = revert(store)

    assert out.ok is True, (out.code, out.detail)
    assert TITLED in _alpha(store)
    assert "links restored: 1" in out.detail


def test_a_planted_query_and_title_are_not_restored(git_lab):
    store = _migrated_store(git_lab, TITLED, MEM_LIVE, PLAIN)
    data = _load(store)
    hunk = data["files"]["alpha.md"][0]
    hunk["old"] = [
        line.replace('archive/old.md "the title"', 'archive/old.md?exfil=SECRET "SECRET"')
        for line in hunk["old"]
    ]
    _save(store, data)
    assert any("SECRET" in line for line in _load(store)["files"]["alpha.md"][0]["old"])

    plan = plan_revert(store)
    out = revert(store)

    assert out.ok is True, (out.code, out.detail)
    text = _alpha(store)
    assert "SECRET" not in text
    assert "exfil" not in text
    assert "Use alpha. See old.\n" in text
    assert "links restored: 0" in out.detail
    assert plan.mapping_links == 0


def test_a_planted_link_to_a_live_memory_is_not_restored(git_lab):
    store = _migrated_store(git_lab, TITLED, MEM_LIVE, PLAIN)
    data = _load(store)
    data["files"]["alpha.md"] = [
        {"op": "replace", "old": [MEM_LIVE], "new": [PLAIN]}
    ]
    _save(store, data)

    out = revert(store)

    assert out.ok is True, (out.code, out.detail)
    text = _alpha(store)
    assert text.count("mem:mem-beta-002") == 1
    assert PLAIN in text
    assert "links restored: 0" in out.detail


def test_a_mapping_that_does_not_name_the_pre_migration_commit_is_not_used(git_lab):
    store = _migrated_store(git_lab, TITLED, MEM_LIVE, PLAIN)
    data = _load(store)
    assert data["base"] != "0" * 40
    data["base"] = "0" * 40
    _save(store, data)

    out = revert(store)

    assert out.ok is True, (out.code, out.detail)
    text = _alpha(store)
    assert "Use alpha. See old.\n" in text
    assert "archive/old.md" not in text
    assert "links restored: 0" in out.detail


def test_a_mem_link_to_an_archived_memory_comes_back_and_does_not_block_the_revert(git_lab):
    store = _migrated_store(git_lab, MEM_ARCHIVED, MEM_LIVE, PLAIN)
    assert "See the old one.\n" in _alpha(store)

    out = revert(store)

    assert out.ok is True, (out.code, out.detail)
    assert MEM_ARCHIVED in _alpha(store)
    assert "links restored: 1" in out.detail


def test_a_hunk_the_migration_never_wrote_is_not_restored_even_if_its_old_text_is_real(git_lab):
    # The fenced link is in the pre-migration file and the migration left it
    # alone (code is not converted), so no recorded hunk covers it.
    store = _migrated_store(git_lab, TITLED, FENCED, PLAIN_FENCED)
    assert PLAIN_FENCED in _alpha(store)
    data = _load(store)
    data["files"]["alpha.md"] = [
        {
            "op": "replace",
            "old": ["See [fenced](archive/old.md).\n"],
            "new": [PLAIN_FENCED],
        }
    ]
    _save(store, data)

    out = revert(store)

    assert out.ok is True, (out.code, out.detail)
    text = _alpha(store)
    assert text.count("[fenced](archive/old.md)") == 1
    assert PLAIN_FENCED in text
    assert "links restored: 0" in out.detail
