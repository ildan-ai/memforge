"""The `linked_worktree` message must not send the user to a main work tree that may not exist.

A work tree added to a bare repository has no main work tree. The refusal stays;
only the advice changes.
"""

from __future__ import annotations

import pytest

from tests.sync_support import (  # noqa: F401  (lab is a fixture)
    git, lab, make_ssh_key, needs_ssh, run_sync, signers_text,
)

pytestmark = needs_ssh


def test_a_work_tree_of_a_bare_repository_is_refused_with_advice_that_fits(lab, tmp_path, capsys):
    alice = make_ssh_key(tmp_path, "alice")
    lab.start("ssh", signers_text(alice))
    bare = tmp_path / "bare.git"
    git(tmp_path, "clone", "-q", "--bare", str(lab.origin), str(bare))
    linked = tmp_path / "wt-of-bare"
    git(bare, "worktree", "add", "-q", str(linked), "main")
    capsys.readouterr()

    assert run_sync(linked, adopt_local=True) == 1

    err = capsys.readouterr().err
    assert "linked_worktree" in err
    assert "clone of the repository" in err
    assert "when it has one" in err
    assert "make a clone" not in err
