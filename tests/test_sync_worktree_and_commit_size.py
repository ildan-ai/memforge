"""`memforge sync` refuses a linked work tree and an oversized commit object.

The verified head is one key in a repository's shared config, so a linked work
tree would read and write the main checkout's pin. And a commit object on the
verified range is read whole before any signature is checked, so its size is
decided from the object header first. Every rule here must fail on code
without the rule.
"""

from __future__ import annotations

import subprocess

import pytest

from memforge import sync as sync_mod
from tests.sync_support import (  # noqa: F401  (lab is a fixture)
    git, lab, make_ssh_key, needs_ssh, run_sync, signers_text, verified_head,
)

pytestmark = needs_ssh

COMMIT_LIMIT = 1024 * 1024


@pytest.fixture
def alice(tmp_path):
    return make_ssh_key(tmp_path, "alice")


# ---- linked work trees ----------------------------------------------------------

def _linked(recv, tmp_path, name="linked"):
    path = tmp_path / name
    git(recv, "worktree", "add", "-q", "-b", name, str(path), "origin/main")
    return path


def test_a_linked_work_tree_is_refused_and_leaves_the_main_pin_alone(lab, alice, tmp_path, capsys):
    base = lab.start("ssh", signers_text(alice))
    recv = lab.receiver()
    linked = _linked(recv, tmp_path)
    capsys.readouterr()
    assert run_sync(linked, adopt_local=True) == 1
    err = capsys.readouterr().err
    assert "linked_worktree" in err
    assert verified_head(recv) == ""
    assert verified_head(linked) == ""
    assert run_sync(recv, trust_head=base) == 0


def test_a_linked_work_tree_of_a_pinned_store_is_refused_on_a_plain_sync(lab, alice, tmp_path, capsys):
    base = lab.start("ssh", signers_text(alice))
    recv = lab.receiver()
    assert run_sync(recv, trust_head=base) == 0
    linked = _linked(recv, tmp_path)
    lab.commit({"a.md": "a\n"}, key=alice)
    lab.push()
    capsys.readouterr()
    assert run_sync(linked) == 1
    assert "linked_worktree" in capsys.readouterr().err
    assert verified_head(recv) == base
    assert git(linked, "rev-parse", "HEAD") == base


def test_a_linked_work_tree_is_refused_before_state_is_read_or_the_remote_is_asked(lab, alice, tmp_path, capsys):
    base = lab.start("ssh", signers_text(alice))
    recv = lab.receiver()
    linked = _linked(recv, tmp_path)
    git(recv, "remote", "set-url", "origin", str(tmp_path / "nowhere.git"))
    capsys.readouterr()
    # Without the rule this ends in no_pin, or in fetch_failed once a pin is given.
    assert run_sync(linked) == 1
    assert "linked_worktree" in capsys.readouterr().err
    assert run_sync(linked, trust_head=base, check=True) == 1
    assert "linked_worktree" in capsys.readouterr().err


def test_a_work_tree_whose_git_is_a_file_but_is_not_linked_syncs(lab, alice, tmp_path):
    base = lab.start("ssh", signers_text(alice))
    path = tmp_path / "separate"
    git(tmp_path, "clone", "-q", "--separate-git-dir", str(tmp_path / "separate-git"), str(lab.origin), str(path))
    assert (path / ".git").is_file()
    lab.commit({"a.md": "a\n"}, key=alice)
    lab.push()
    assert run_sync(path, trust_head=base) == 0
    assert verified_head(path) == git(path, "rev-parse", "HEAD")


def test_a_submodule_is_not_a_linked_work_tree(lab, alice, tmp_path):
    base = lab.start("ssh", signers_text(alice))
    outer = tmp_path / "outer"
    git(tmp_path, "init", "-q", "-b", "main", str(outer))
    git(outer, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lab.origin), "mem")
    sub = outer / "mem"
    assert (sub / ".git").is_file()
    git(sub, "checkout", "-q", "-B", "main", "--track", "origin/main")
    lab.commit({"a.md": "a\n"}, key=alice)
    lab.push()
    assert run_sync(sub, trust_head=base) == 0
    assert verified_head(sub) == git(sub, "rev-parse", "HEAD")


# ---- commit size ----------------------------------------------------------------

def _commit_of_size(repo, parent: str, size: int) -> str:
    """An unsigned commit object of exactly `size` bytes, written and pushed."""
    tree = git(repo, "rev-parse", f"{parent}^{{tree}}")
    head = (f"tree {tree}\nparent {parent}\nauthor A <a@example.com> 0 +0000\n"
            f"committer A <a@example.com> 0 +0000\n\n").encode()
    body = b"x" * (size - len(head))
    sha = subprocess.run(
        ["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=repo,
        input=head + body, capture_output=True, check=True,
    ).stdout.decode().strip()
    assert int(git(repo, "cat-file", "-s", sha)) == size
    git(repo, "push", "-q", "origin", f"{sha}:refs/heads/main")
    return sha


def test_a_commit_over_the_limit_is_refused_by_size_before_it_is_read(lab, alice, tmp_path, capsys, monkeypatch):
    base = lab.start("ssh", signers_text(alice))
    recv = lab.receiver()
    assert run_sync(recv, trust_head=base) == 0
    big = _commit_of_size(lab.writer, base, COMMIT_LIMIT + 1)
    read: list[str] = []
    real = sync_mod.Isolation.git

    def recording(self, *args, **kwargs):
        read.append(" ".join(args) + (" " + kwargs["stdin"].decode().strip() if kwargs.get("stdin") else ""))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(sync_mod.Isolation, "git", recording)
    capsys.readouterr()
    assert run_sync(recv) == 2
    err = capsys.readouterr().err
    assert "(commit_too_large)" in err
    assert big in err
    assert f"cat-file commit {big}" not in read
    assert f"cat-file --batch-check=%(objecttype) %(objectsize) {big}" in read
    assert verified_head(recv) == base


def test_a_commit_of_exactly_the_limit_is_judged_on_its_signature(lab, alice, capsys):
    base = lab.start("ssh", signers_text(alice))
    recv = lab.receiver()
    assert run_sync(recv, trust_head=base) == 0
    _commit_of_size(lab.writer, base, COMMIT_LIMIT)
    capsys.readouterr()
    assert run_sync(recv) == 2
    assert "(unsigned)" in capsys.readouterr().err


def test_a_commit_over_the_limit_is_refused_when_it_is_not_the_tip(lab, alice, capsys):
    base = lab.start("ssh", signers_text(alice))
    recv = lab.receiver()
    assert run_sync(recv, trust_head=base) == 0
    _commit_of_size(lab.writer, base, COMMIT_LIMIT + 1)
    git(lab.writer, "fetch", "-q", "origin")
    git(lab.writer, "checkout", "-q", "-B", "main", "origin/main")
    lab.commit({"a.md": "a\n"}, key=alice)
    lab.push()
    capsys.readouterr()
    assert run_sync(recv) == 2
    assert "(commit_too_large)" in capsys.readouterr().err
    assert verified_head(recv) == base


def test_reading_a_commit_keeps_missing_not_a_commit_and_too_large_apart(lab, alice):
    import shutil
    from memforge._sync_git import Refused, SyncError

    base = lab.start("ssh", signers_text(alice))
    recv = lab.receiver()
    tree = git(recv, "rev-parse", f"{base}^{{tree}}")
    big = _commit_of_size(lab.writer, base, COMMIT_LIMIT + 1)
    git(recv, "fetch", "-q", "origin")
    with sync_mod.Isolation(shutil.which("git"), str(recv / ".git" / "objects"), None) as iso:
        assert sync_mod._read_commit(iso, base, False).startswith(b"tree ")
        with pytest.raises(SyncError) as not_commit:
            sync_mod._read_commit(iso, tree, False)
        with pytest.raises(SyncError) as missing:
            sync_mod._read_commit(iso, "0" * 40, False)
        with pytest.raises(Refused) as shallow:
            sync_mod._read_commit(iso, "0" * 40, True)
        with pytest.raises(Refused) as too_large:
            sync_mod._read_commit(iso, big, False)
    assert not_commit.value.reason == "bad_commit"
    assert missing.value.reason == "object_missing"
    assert shallow.value.reason == "shallow_range"
    assert too_large.value.reason == "commit_too_large"
