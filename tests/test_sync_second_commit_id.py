"""A signature covers a commit's content, not its id, so a remote can give the
same content a second valid id. `sync` accepts either id. These tests run the
recovery steps in docs/team-bootstrap.md ("Two ids for one commit") on real
repositories."""

from __future__ import annotations

import subprocess

import pytest

from tests.sync_support import (  # noqa: F401  (lab is a fixture)
    git, lab, make_ssh_key, needs_ssh, run_sync, signers_text, verified_head,
)

pytestmark = needs_ssh


@pytest.fixture
def alice(tmp_path):
    return make_ssh_key(tmp_path, "alice")


def _re_encoded(repo, commit: str) -> str:
    """The same commit with one trailing space added inside its signature armor."""
    raw = subprocess.run(["git", "cat-file", "commit", commit], cwd=repo,
                         capture_output=True, check=True).stdout
    marker = b"\n -----END SSH SIGNATURE-----"
    assert marker in raw
    raw = raw.replace(marker, b" " + marker, 1)
    return subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=repo,
                          input=raw, capture_output=True, check=True).stdout.decode().strip()


def _remote_swaps(lab, old: str, new: str) -> None:
    """The remote now serves `new` where it served `old`."""
    git(lab.origin, "fetch", "-q", str(lab.writer), f"{new}")
    git(lab.origin, "update-ref", "refs/heads/main", new, old)


def _without_signature(repo, commit: str) -> list[bytes]:
    raw = subprocess.run(["git", "cat-file", "commit", commit], cwd=repo,
                         capture_output=True, check=True).stdout
    head, _, message = raw.partition(b"\n\n")
    keep, skipping = [], False
    for line in head.split(b"\n"):
        if line.startswith(b"gpgsig"):
            skipping = True
        elif skipping and line.startswith(b" "):
            continue
        else:
            skipping = False
            keep.append(line)
    return [*keep, message]


def _two_ids(lab, alice):
    base = lab.start("ssh", signers_text(alice))
    mine = lab.commit({"a.md": "a\n"}, key=alice)
    lab.push()
    other = _re_encoded(lab.writer, mine)
    assert other != mine
    _remote_swaps(lab, mine, other)
    return base, mine, other


def test_sync_accepts_the_second_id_and_the_signer_then_sees_diverged(lab, alice, capsys):
    base, mine, other = _two_ids(lab, alice)
    receiver = lab.receiver()
    assert run_sync(receiver, trust_head=base) == 0
    assert git(receiver, "rev-parse", "HEAD") == other
    capsys.readouterr()
    assert run_sync(lab.writer, trust_head=base) == 1
    assert "diverged" in capsys.readouterr().err


def test_the_two_commits_are_equal_once_the_signature_is_removed(lab, alice):
    _, mine, other = _two_ids(lab, alice)
    assert _without_signature(lab.writer, mine) == _without_signature(lab.writer, other)
    assert git(lab.writer, "diff", mine, other) == ""


def test_recovery_rebases_local_work_onto_the_fetched_commit(lab, alice, capsys):
    base, mine, other = _two_ids(lab, alice)
    later = lab.commit({"b.md": "b\n"}, key=alice)   # local work after the commit that got a second id
    git(lab.writer, "fetch", "-q", "origin")
    fetched = git(lab.writer, "rev-parse", "origin/main")
    assert fetched == other
    # Step 1: the content is the same.
    assert git(lab.writer, "diff", mine, fetched) == ""
    # Step 2: move the work after your commit onto the fetched one, signed again.
    git(lab.writer, *alice.sign_config(), "rebase", "-q", "-S", "--onto", fetched, mine)
    assert git(lab.writer, "rev-parse", "HEAD~1") == other
    assert git(lab.writer, "rev-parse", "HEAD") != later
    lab.push()
    # Step 3: sync.
    capsys.readouterr()
    assert run_sync(lab.writer, trust_head=base) == 0
    assert verified_head(lab.writer) == git(lab.writer, "rev-parse", "HEAD")


def test_recovery_with_no_work_after_the_commit_moves_to_the_fetched_one(lab, alice):
    base, mine, other = _two_ids(lab, alice)
    git(lab.writer, "fetch", "-q", "origin")
    assert git(lab.writer, "diff", mine, "origin/main") == ""
    git(lab.writer, *alice.sign_config(), "rebase", "-q", "-S", "--onto", "origin/main", mine)
    assert git(lab.writer, "rev-parse", "HEAD") == other
    assert run_sync(lab.writer, trust_head=base) == 0
    assert verified_head(lab.writer) == other


def test_a_verified_head_on_the_old_id_needs_a_fresh_clone_pinned_at_the_fetched_one(lab, alice, capsys):
    base = lab.start("ssh", signers_text(alice))
    mine = lab.commit({"a.md": "a\n"}, key=alice)
    lab.push()
    assert run_sync(lab.writer, trust_head=base) == 0           # the signer's verified head is now `mine`
    assert verified_head(lab.writer) == mine
    other = _re_encoded(lab.writer, mine)
    _remote_swaps(lab, mine, other)
    git(lab.writer, "fetch", "-q", "origin")
    capsys.readouterr()
    assert run_sync(lab.writer) == 1                            # diverged
    git(lab.writer, "rebase", "-q", "--onto", "origin/main", mine)
    assert git(lab.writer, "rev-parse", "HEAD") == other
    capsys.readouterr()
    assert run_sync(lab.writer) == 2                            # the old id is not on the new chain
    assert "history_rewrite" in capsys.readouterr().err
    # Sync has no reset: a fresh clone, pinned at the id you compared.
    assert git(lab.writer, "diff", mine, other) == ""
    fresh = lab.receiver("fresh")
    assert run_sync(fresh, trust_head=other) == 0
    assert verified_head(fresh) == other
