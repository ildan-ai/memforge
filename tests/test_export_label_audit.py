"""The export leaves memories with committed label changes out, or stops.

See SPEC.md "Export operation": a memory whose sensitivity a commit lowered,
or whose access label a commit changed, stays out until that commit is
waived; a history that cannot be judged in full stops the export instead.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from memforge.cli.export import main as export_main
from memforge.export import ExportError, export_okf
from tests.export_support import build_store, mem
from tests.label_audit_support import (
    commit,
    git,
    init_repo,
    seeded,
    store_of,
    write_mem,
)


def _waive(repo: Path, *shas: str, subject: str = "memforge: waiver") -> str:
    (store_of(repo) / ".memforge").mkdir(exist_ok=True)
    lines = "".join(f"  - {sha}\n" for sha in shas)
    (store_of(repo) / ".memforge" / "audit-waivers.yaml").write_text(
        "waived_commits:\n" + lines, encoding="utf-8", newline="\n"
    )
    return commit(repo, subject)


def _repo_with_two(tmp_path: Path, *, first: str = "restricted") -> Path:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens=first)
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "seed")
    return repo


def _lower(repo: Path, sens: str = "public") -> str:
    write_mem(repo, "m.md", "mem-1", sens=sens)
    return commit(repo, "edit")


def test_a_lowered_memory_is_left_out_and_the_rest_is_exported(
    tmp_path: Path,
) -> None:
    repo = _repo_with_two(tmp_path)
    _lower(repo)
    out = tmp_path / "out"

    result = export_okf(store_of(repo), out)

    assert result.left_out == {"label_lowered": 1}
    assert result.included == 1
    assert (out / "n.md").is_file()
    assert not (out / "m.md").exists()


def test_the_internal_tier_leaves_it_out_too(tmp_path: Path) -> None:
    repo = _repo_with_two(tmp_path, first="restricted")
    _lower(repo, sens="internal")
    out = tmp_path / "out"

    result = export_okf(store_of(repo), out, tier="internal", to_own_tools=True)

    assert result.left_out == {"label_lowered": 1}
    assert result.included == 1


def test_a_waiver_lets_the_memory_through(tmp_path: Path) -> None:
    repo = _repo_with_two(tmp_path)
    sha = _lower(repo)

    before = export_okf(store_of(repo), tmp_path / "before")
    assert before.left_out == {"label_lowered": 1}

    _waive(repo, sha)
    result = export_okf(store_of(repo), tmp_path / "after")

    assert result.left_out == {}
    assert result.included == 2


def test_an_access_label_change_leaves_the_memory_out(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="public", access="internal")
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="public", access="public")
    commit(repo, "edit")
    out = tmp_path / "out"

    result = export_okf(store_of(repo), out)

    assert result.left_out == {"label_lowered": 1}
    assert result.included == 1


def test_a_later_move_does_not_hide_the_finding(tmp_path: Path) -> None:
    repo = _repo_with_two(tmp_path)
    _lower(repo)
    git(repo, "mv", "memory/m.md", "memory/moved.md")
    commit(repo, "move")
    out = tmp_path / "out"

    result = export_okf(store_of(repo), out)

    assert result.left_out == {"label_lowered": 1}
    assert not (out / "moved.md").exists()


def test_raising_a_label_does_not_leave_a_memory_out(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="public")
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="internal")
    commit(repo, "edit")
    out = tmp_path / "out"

    result = export_okf(store_of(repo), out, tier="internal", to_own_tools=True)

    assert result.left_out == {}
    assert result.included == 2


def test_the_group_of_a_lowered_memory_is_left_out(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", topic="t1")
    write_mem(repo, "n.md", "mem-2", sens="public", topic="t1")
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="public", topic="t1")
    commit(repo, "edit")
    out = tmp_path / "out"

    result = export_okf(store_of(repo), out)

    assert result.left_out.get("label_lowered") == 1
    assert result.left_out.get("group") == 1
    assert result.included == 0


def test_a_store_outside_git_exports_as_before(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    build_store(plain, {"m.md": mem("mem-1", sens="public")})
    out = tmp_path / "out"

    result = export_okf(plain, out)

    assert result.included == 1
    assert result.left_out == {}


def test_a_shallow_clone_stops_the_export_and_writes_nothing(
    tmp_path: Path,
) -> None:
    repo = _repo_with_two(tmp_path)
    _lower(repo)
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", repo.as_uri(), str(clone)],
        check=True,
        capture_output=True,
    )
    out = tmp_path / "out"

    with pytest.raises(ExportError) as caught:
        export_okf(clone / "memory", out)

    assert caught.value.code == "label_audit_unavailable"
    assert "could not be read in full" in str(caught.value)
    assert not out.exists()


def test_the_command_says_why_it_stopped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_two(tmp_path)
    _lower(repo)
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", repo.as_uri(), str(clone)],
        check=True,
        capture_output=True,
    )

    rc = export_main(
        ["--okf", "--to", str(tmp_path / "out"), "--path", str(clone / "memory")]
    )
    err = capsys.readouterr().err

    assert rc == 2
    assert "error: the commit history of this store could not be read in full" in err


def test_the_command_reports_the_left_out_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_two(tmp_path)
    _lower(repo)

    rc = export_main(
        ["--okf", "--to", str(tmp_path / "out"), "--path", str(store_of(repo))]
    )
    out_text = capsys.readouterr().out

    assert rc == 0
    assert "exported 1 of 2 memories" in out_text
    assert "left out: label_lowered=1" in out_text