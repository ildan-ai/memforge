"""Label-change findings survive later lineage changes to the same file.

A move, a wipe with the labels restored, or an edit to an unrelated memory
must not hide a committed label change: the finding follows the content.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from memforge.cli._concurrency_audit import _Repo, label_audit
from memforge.export import ExportError, export_okf
from tests.label_audit_support import (
    commit,
    git,
    init_repo,
    label_findings,
    seeded,
    store_of,
    write_mem,
)

_LONG = "".join(
    f"Line {i} of a body that is long enough to count as the same file after a move.\n"
    for i in range(40)
)


def test_a_later_move_with_a_new_uid_does_not_hide_the_finding(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body=_LONG)
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="public", body=_LONG)
    commit(repo, "edit")
    git(repo, "mv", "memory/m.md", "memory/moved.md")
    write_mem(repo, "moved.md", "mem-9", sens="public", body=_LONG)
    commit(repo, "move")
    out = tmp_path / "out"

    result = export_okf(store_of(repo), out)

    assert result.left_out == {"label_lowered": 1}
    assert result.included == 1
    assert not (out / "moved.md").exists() and (out / "n.md").is_file()


def test_a_wipe_then_a_move_with_the_labels_restored_does_not_hide_the_finding(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body=_LONG)
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "seed")
    (store_of(repo) / "m.md").write_text(_LONG, encoding="utf-8", newline="\n")
    commit(repo, "wipe")
    git(repo, "mv", "memory/m.md", "memory/moved.md")
    write_mem(repo, "moved.md", "mem-9", sens="public", body=_LONG)
    commit(repo, "restore")
    out = tmp_path / "out"

    result = export_okf(store_of(repo), out)

    assert result.left_out == {"label_lowered": 1}
    assert result.included == 1
    assert not (out / "moved.md").exists() and (out / "n.md").is_file()


def test_an_unrelated_memory_in_a_flagged_commit_is_still_exported(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted")
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="public")
    write_mem(repo, "n.md", "mem-2", sens="public", body="Edited body.\n")
    commit(repo, "edit")
    out = tmp_path / "out"

    result = export_okf(store_of(repo), out)

    assert result.left_out == {"label_lowered": 1}
    assert result.included == 1
    assert (out / "n.md").is_file()


def test_an_unrelated_memory_moved_later_is_still_exported(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted")
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="public")
    write_mem(repo, "n.md", "mem-2", sens="public", body="Edited body.\n")
    commit(repo, "edit")
    git(repo, "mv", "memory/n.md", "memory/n2.md")
    commit(repo, "move n")
    out = tmp_path / "out"

    result = export_okf(store_of(repo), out)

    assert result.left_out == {"label_lowered": 1}
    assert result.included == 1
    assert (out / "n2.md").is_file()


def test_an_empty_frontmatter_mapping_after_the_commit_reads_as_internal(
    tmp_path: Path,
) -> None:
    repo = seeded(tmp_path, sens="restricted")
    (store_of(repo) / "m.md").write_text(
        "---\n---\nBody.\n", encoding="utf-8", newline="\n"
    )
    commit(repo, "edit")

    findings = label_findings(repo)

    assert len(findings) == 1
    assert "read as restricted before and internal after" in findings[0]


def test_an_empty_frontmatter_mapping_before_has_no_label_to_change(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    store_of(repo).mkdir(parents=True)
    (store_of(repo) / "m.md").write_text(
        "---\n---\nBody.\n", encoding="utf-8", newline="\n"
    )
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="public")
    commit(repo, "edit")

    assert label_findings(repo) == []


def test_a_history_git_cannot_follow_stops_the_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted")
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="public")
    commit(repo, "edit")
    real_run = _Repo.run

    def run(self, *args):
        if "--follow" in args:
            return subprocess.CompletedProcess(args, 128, b"", b"")
        return real_run(self, *args)

    monkeypatch.setattr(_Repo, "run", run)
    out = tmp_path / "out"

    with pytest.raises(ExportError) as caught:
        export_okf(store_of(repo), out)

    assert caught.value.code == "label_audit_unavailable"
    assert not out.exists()


def test_a_repository_git_cannot_read_is_not_a_repository_without_commits(
    tmp_path: Path,
) -> None:
    repo = seeded(tmp_path)
    (repo / ".git" / "refs" / "heads" / "main").write_text(
        "not a commit id\n", encoding="utf-8"
    )

    audit = label_audit(store_of(repo))

    assert audit.unevaluated