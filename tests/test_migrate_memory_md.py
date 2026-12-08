"""The migration commit regenerates MEMORY.md with the 2.0 index ceiling.

A 1.x MEMORY.md lists every memory, including those labeled restricted or
privileged.  The 2.0 generator leaves those out, and the guide promises that
MEMORY.md and index.md leave out the same memories.  The migration therefore
writes MEMORY.md inside the same verified commit, with the existing generator.
"""

from __future__ import annotations

import contextlib
import io
import re
import shutil
import subprocess

import pytest

from memforge import migrate as mig
from memforge._programs import find_program_outside
from memforge.bundle_build import build
from memforge.bundle_migrate import folder_format
from memforge.cli import index_gen
from memforge.migrate import PRE_TAG, migrate

from tests._migrate_lab import (  # noqa: F401
    GIT,
    git_lab,
    memory_text,
    run_git,
    seed_store,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

ONE_X_INDEX = (
    "# Memory Index\n\n\n"
    "- [Alpha](alpha.md): Alpha rule\n"
    "- [Beta](beta.md): Beta rule\n"
    "- [Gamma](gamma.md): Gamma rule\n"
    "- [Delta](delta.md): Delta rule\n"
)

HAND_EDITED_INDEX = (
    "# My own notes\n\n\n"
    "Read these first, in this order.\n\n"
    "- [Delta](delta.md): my wording for delta\n"
    "- [Alpha](alpha.md): my wording for alpha\n"
    "- [Gamma](gamma.md): my wording for gamma\n"
    "- [Beta](beta.md): my wording for beta\n"
)

HAND_EDITED_INDEX_MISSING_A_POINTER = (
    "# My own notes\n\n"
    "- [Alpha](alpha.md): my wording for alpha\n"
    "- [Gamma](gamma.md): my wording for gamma\n"
    "- [Delta](delta.md): my wording for delta\n"
)


def _labeled(name: str, uid: str, label: str) -> str:
    text = memory_text(name, uid, f"{name} rule", f"Use {name}.")
    return text.replace("sensitivity: internal\n", f"sensitivity: {label}\n")


def _put(folder, relpath: str, text: str) -> None:
    target = folder / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))


def _store(repo, index_text: str = ONE_X_INDEX, subfolder: str | None = None):
    """A 1.x store with a restricted and a privileged memory and the given
    MEMORY.md, committed."""
    store = seed_store(repo, subfolder)
    _put(store, "gamma.md", _labeled("Gamma", "mem-gamma-004", "restricted"))
    _put(store, "delta.md", _labeled("Delta", "mem-delta-005", "privileged"))
    _put(store, "MEMORY.md", index_text)
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "add labeled memories and the index")
    return store


def _blob(repo, rev: str, path: str) -> bytes:
    done = subprocess.run(
        [GIT, "-C", str(repo), "show", f"{rev}:{path}"],
        capture_output=True,
        check=True,
        timeout=60,
    )
    return done.stdout


def _generator_output(store) -> str:
    """What the 2.0 generator writes for *store* (a 2.0 folder by now)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert index_gen.process(store, "print") == 0
    return buf.getvalue()


def _lf(data: bytes) -> str:
    """The text of *data* with Windows line ends folded to LF."""
    return data.decode("utf-8").replace("\r\n", "\n")


def _pointer_paths(text: str) -> set[str]:
    return set(re.findall(r"\]\(([^)#]+\.md)\)", text))


def test_the_1x_index_lists_the_labeled_memories_to_start_with(git_lab):
    # Positive control: the fixture really carries the exposure.
    store = _store(git_lab)
    text = (store / "MEMORY.md").read_bytes().decode("utf-8")
    assert "(gamma.md)" in text
    assert "(delta.md)" in text


def test_commit_leaves_out_restricted_and_privileged_pointers(git_lab):
    store = _store(git_lab)

    out = migrate(store)

    assert out.ok is True
    after = _blob(git_lab, out.commit, "MEMORY.md").decode("utf-8")
    assert "(alpha.md)" in after
    assert "(beta.md)" in after
    assert "(gamma.md)" not in after
    assert "(delta.md)" not in after


def test_commit_carries_exactly_what_the_generator_writes(git_lab):
    store = _store(git_lab)

    out = migrate(store)

    assert out.ok is True
    committed = _blob(git_lab, out.commit, "MEMORY.md")
    assert _lf(committed) == _generator_output(store)
    # Running the generator again changes nothing: the store is not left stale.
    assert run_git(git_lab, "status", "--porcelain").strip() == ""
    assert index_gen.process(store, "check") == 0


def test_memory_md_is_part_of_the_migration_commit(git_lab):
    store = _store(git_lab)

    out = migrate(store)

    assert out.ok is True
    changed = run_git(
        git_lab, "diff-tree", "--no-commit-id", "--name-only", "-r", out.commit
    ).split()
    assert "MEMORY.md" in changed
    assert "index.md" in changed
    assert run_git(git_lab, "rev-list", "--count", f"{PRE_TAG}..HEAD").strip() == "1"


def test_memory_md_and_index_md_list_the_same_memories(git_lab):
    store = _store(git_lab)

    out = migrate(store)

    assert out.ok is True
    memory_md = _pointer_paths(_blob(git_lab, out.commit, "MEMORY.md").decode("utf-8"))
    index_md = _pointer_paths(_blob(git_lab, out.commit, "index.md").decode("utf-8"))
    assert memory_md == index_md
    assert memory_md == {"alpha.md", "beta.md"}


def test_a_hand_edited_memory_md_is_replaced_and_kept_in_history(git_lab):
    store = _store(git_lab, HAND_EDITED_INDEX)

    out = migrate(store)

    assert out.ok is True
    committed = _lf(_blob(git_lab, out.commit, "MEMORY.md"))
    assert committed == _generator_output(store)
    assert "my wording" not in committed
    assert "(gamma.md)" not in committed
    assert "(delta.md)" not in committed
    # The operator's text stays recoverable from the commit the tag marks.
    assert _blob(git_lab, PRE_TAG, "MEMORY.md").decode("utf-8") == HAND_EDITED_INDEX


def test_a_hand_edit_that_breaks_the_1x_audit_is_refused_before_any_build(git_lab):
    # SPEC "Migration operation", step 1: preflight needs no BLOCKER under the 1.x
    # rules, and a MEMORY.md with no pointer for a tier:index memory is one.
    store = _store(git_lab, HAND_EDITED_INDEX_MISSING_A_POINTER)
    before = run_git(git_lab, "rev-parse", "HEAD").strip()

    out = migrate(store)

    assert out.ok is False
    assert out.code == "audit_blocker"
    assert out.attempted is False
    assert run_git(git_lab, "rev-parse", "HEAD").strip() == before
    assert (store / "MEMORY.md").read_bytes().decode("utf-8") == (
        HAND_EDITED_INDEX_MISSING_A_POINTER
    )


def test_a_store_in_a_subfolder_gets_its_own_memory_md(git_lab):
    store = _store(git_lab, subfolder="memories")

    out = migrate(store)

    assert out.ok is True
    committed = _lf(_blob(git_lab, out.commit, "memories/MEMORY.md"))
    assert committed == _generator_output(store)
    assert "(gamma.md)" not in committed
    assert "(alpha.md)" in committed


def test_a_raised_ceiling_in_the_config_is_honored(git_lab):
    store = _store(git_lab)
    _put(
        store,
        ".memforge/config.yaml",
        'spec_version: "1.0.0"\nindex:\n  sensitivity_max: restricted\n',
    )
    run_git(git_lab, "add", "-A")
    run_git(git_lab, "commit", "-q", "-m", "memforge: config")

    out = migrate(store)

    assert out.ok is True
    committed = _lf(_blob(git_lab, out.commit, "MEMORY.md"))
    assert "(gamma.md)" in committed
    assert "(delta.md)" not in committed
    assert committed == _generator_output(store)


def test_summary_counts_memory_md_as_an_index_file(git_lab):
    store = _store(git_lab)

    out = migrate(store)

    assert out.ok is True
    text = (store / ".memforge" / "migration-2.0.txt").read_text(
        encoding="utf-8"
    ).replace("\r\n", "\n")
    assert "memory files rewritten: 4\n" in text
    assert "index files written: 2\n" in text


def test_a_failing_generator_stops_the_migration_and_leaves_the_store(
    git_lab, monkeypatch
):
    store = _store(git_lab)
    before = run_git(git_lab, "rev-parse", "HEAD").strip()

    def broken(folder, mode, *args, **kwargs):
        return 1

    monkeypatch.setattr(index_gen, "process", broken)

    out = migrate(store)

    assert out.ok is False
    assert out.code == "memory_md_failed"
    assert out.attempted is True
    assert run_git(git_lab, "rev-parse", "HEAD").strip() == before
    assert folder_format(store) == "1.x"
    assert run_git(git_lab, "status", "--porcelain").strip() == ""
    assert len(run_git(git_lab, "worktree", "list").strip().splitlines()) == 1


def test_the_audit_checks_the_regenerated_memory_md(git_lab, monkeypatch):
    # A generator that reports success but writes an index with no pointers:
    # the audit of the built folder must catch it, so nothing is committed.
    store = _store(git_lab)
    before = run_git(git_lab, "rev-parse", "HEAD").strip()

    def empty_index(folder, mode, *args, **kwargs):
        (folder / "MEMORY.md").write_bytes(b"# Memory Index\n")
        return 0

    monkeypatch.setattr(index_gen, "process", empty_index)

    out = migrate(store)

    assert out.ok is False
    assert out.code == "memory_md_failed"
    assert out.detail == "audit_blocker"
    assert out.attempted is True
    assert run_git(git_lab, "rev-parse", "HEAD").strip() == before
    assert folder_format(store) == "1.x"
    assert run_git(git_lab, "status", "--porcelain").strip() == ""


def test_a_memory_md_git_would_not_commit_fails_the_step(git_lab):
    store = _store(git_lab)
    git = find_program_outside("git", store)
    with build(store) as built:
        # Make MEMORY.md untracked and ignored in the build worktree.
        run_git(built.worktree, "rm", "-q", "--cached", "MEMORY.md")
        _put(built.worktree, ".gitignore", "MEMORY.md\n")

        regenerated, problem = mig._regenerate_memory_md(git, built)

        assert regenerated is None
        assert problem == "memory_md_not_committed"
    # The positive control: the same build without that damage regenerates.
    with build(store) as built:
        regenerated, problem = mig._regenerate_memory_md(git, built)
        assert problem == ""
        assert "MEMORY.md" in regenerated.written


def test_a_generator_that_rewrites_line_ends_still_commits_under_autocrlf(
    git_lab, monkeypatch
):
    # Stock Git for Windows sets core.autocrlf=true, and the build writes index.md
    # with CR LF there: the generator then rewrites it with LF.
    run_git(git_lab, "config", "core.autocrlf", "true")
    store = _store(git_lab)
    real = index_gen.process

    def crlf_first(folder, mode, *args, **kwargs):
        index = folder / "index.md"
        index.write_bytes(index.read_bytes().replace(b"\n", b"\r\n"))
        return real(folder, mode, *args, **kwargs)

    monkeypatch.setattr(index_gen, "process", crlf_first)

    out = migrate(store)

    assert out.ok is True
    committed = _lf(_blob(git_lab, out.commit, "MEMORY.md"))
    assert "(alpha.md)" in committed
    assert "(gamma.md)" not in committed
    assert "(delta.md)" not in committed


def test_a_write_lock_file_that_cannot_be_removed_stops_the_step(git_lab, monkeypatch):
    store = _store(git_lab)
    git = find_program_outside("git", store)
    real = index_gen.process

    def lock_becomes_a_folder(folder, mode, *args, **kwargs):
        rc = real(folder, mode, *args, **kwargs)
        lock = folder / ".memforge" / "write.lock"
        lock.unlink()
        lock.mkdir()
        return rc

    monkeypatch.setattr(index_gen, "process", lock_becomes_a_folder)
    with build(store) as built:
        regenerated, problem = mig._regenerate_memory_md(git, built)

        assert regenerated is None
        assert problem == "write_lock_left"
