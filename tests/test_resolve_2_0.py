"""Tests for memforge.cli.resolve on 2.0 folders."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from memforge import bundle_write
from memforge.bundle import read_memory
from memforge.bundle_view import memory_view
from memforge.cli import resolve
from memforge.frontmatter import parse, render
from tests._two_oh import _build_1x, _build_2_0


def _member(uid: str, name: str, **extra) -> dict:
    return {
        "name": name,
        "uid": uid,
        "description": name + " claim.",
        "type": "feedback",
        "tier": "index",
        "status": "active",
        "decision_topic": "the-topic",
        "owner": "team",
        "created": "2026-01-01",
        "tags": ["t"],
        "sensitivity": "internal",
        **extra,
    }


def _members() -> dict[str, tuple[dict, str]]:
    return {
        "feedback_a.md": (_member("mem-a", "Alpha"), "Use alpha.\n"),
        "feedback_b.md": (_member("mem-b", "Beta"), "Use beta.\n"),
    }


def _run(folder: Path, *extra: str) -> int:
    return resolve.main(["the-topic", "--memory-root", str(folder), *extra])


def _read(folder: Path, name: str) -> dict:
    return parse((folder / name).read_text(encoding="utf-8"))[0]


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )


def test_a_2_0_group_resolves_to_canonical_form(tmp_path: Path):
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    assert _run(folder, "--winner-uid", "mem-a") == 0

    winner = _read(folder, "feedback_a.md")
    assert winner["x-memforge-status"] == "active"
    assert winner["status"] == "stable"
    assert winner["x-memforge-replaces"] == ["mem-b"]
    assert winner["x-memforge-ever-multi-member"] is True
    assert "replaces" not in winner
    assert "ever_multi_member" not in winner

    loser = _read(folder, "feedback_b.md")
    assert loser["x-memforge-status"] == "superseded"
    assert loser["status"] == "deprecated"
    assert loser["x-memforge-superseded-by"] == ["mem-a"]
    assert loser["superseded_by"] == "/feedback_a.md"
    assert "ever_multi_member" not in loser

    for fm in (winner, loser):
        codes = [
            f.code for f in read_memory(fm, path_to_uid={"/feedback_a.md": "mem-a"}.get).findings
        ]
        assert not [c for c in codes if "bare" in c or "conflict" in c]


def test_a_2_0_resolve_matches_the_1x_resolve(tmp_path: Path, capsys):
    one = tmp_path / "one"
    two = tmp_path / "two"
    _build_1x(one, _members())
    _build_2_0(two, _members())

    assert _run(one, "--winner-uid", "mem-a") == 0
    out_one = capsys.readouterr().out
    assert _run(two, "--winner-uid", "mem-a") == 0
    out_two = capsys.readouterr().out
    assert out_two == out_one

    keys = ("uid", "status", "replaces", "superseded_by", "ever_multi_member")
    for name in ("feedback_a.md", "feedback_b.md"):
        one_view = {k: memory_view(_read(one, name)).fm.get(k) for k in keys}
        two_view = {k: memory_view(_read(two, name)).fm.get(k) for k in keys}
        assert two_view == one_view


def test_a_2_0_resolve_writes_under_the_held_lock(tmp_path: Path, monkeypatch):
    folder = tmp_path / "two"
    _build_2_0(folder, _members())

    real = resolve.write_text_inside
    seen: list[str] = []

    def spy(root, path, text):
        bundle_write._require_held(root)
        seen.append(Path(path).name)
        return real(root, path, text)

    monkeypatch.setattr(resolve, "write_text_inside", spy)
    assert _run(folder, "--winner-uid", "mem-a") == 0
    assert sorted(seen) == ["feedback_a.md", "feedback_b.md"]


def test_a_1x_resolve_takes_no_lock(tmp_path: Path):
    folder = tmp_path / "one"
    _build_1x(folder, _members())
    assert _run(folder, "--winner-uid", "mem-a") == 0
    assert not (folder / ".memforge").exists()


def test_a_dry_run_on_2_0_changes_nothing(tmp_path: Path, capsys):
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    before = _snapshot(folder)
    assert _run(folder, "--winner-uid", "mem-a", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "dry-run: would write" in out
    assert _snapshot(folder) == before
    assert not (folder / ".memforge" / "write.lock").exists()


def test_a_broken_config_refuses_and_changes_nothing(tmp_path: Path):
    folder = tmp_path / "badconfig"
    _build_1x(folder, _members())
    (folder / ".memforge").mkdir(parents=True, exist_ok=True)
    (folder / ".memforge" / "config.yaml").write_text(
        'spec_version: "not-a-version"\n', encoding="utf-8", newline="\n"
    )
    before = _snapshot(folder)
    assert _run(folder, "--winner-uid", "mem-a") == 2
    assert _snapshot(folder) == before


def test_an_unreadable_member_of_the_topic_refuses_and_changes_nothing(tmp_path: Path):
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    (folder / "feedback_c.md").write_text(
        render(_member("mem-c", "Gamma", access="team-a", **{"x-memforge-access": "team-b"}), "Use gamma.\n"),
        encoding="utf-8",
        newline="\n",
    )
    before = _snapshot(folder)
    with pytest.raises(SystemExit) as exc:
        _run(folder, "--winner-uid", "mem-a")
    assert exc.value.code == 2
    assert _snapshot(folder) == before


def test_an_archived_member_is_not_part_of_the_group(tmp_path: Path, capsys):
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    archive_dir = folder / ".archive"
    archive_dir.mkdir(parents=True)
    old_text = render(_member("mem-o", "Old"), "Old.\n")
    (archive_dir / "old.md").write_text(old_text, encoding="utf-8", newline="\n")
    old = (archive_dir / "old.md").read_bytes()

    assert _run(folder, "--winner-uid", "mem-a") == 0
    out = capsys.readouterr().out
    assert "mem-o" not in out
    assert (folder / ".archive" / "old.md").read_bytes() == old


def test_a_generated_index_is_not_a_member(tmp_path: Path, capsys):
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    (folder / "index.md").write_text(
        render(_member("mem-i", "Idx"), "Index.\n"),
        encoding="utf-8",
        newline="\n",
    )
    before_index = (folder / "index.md").read_bytes()
    assert _run(folder, "--winner-uid", "mem-a") == 0
    out = capsys.readouterr().out
    assert "mem-i" not in out
    assert (folder / "index.md").read_bytes() == before_index

    winner = _read(folder, "feedback_a.md")
    assert winner["x-memforge-status"] == "active"


def test_resolving_a_topic_refreshes_a_member_of_an_alias_merged_topic(tmp_path: Path):
    folder = tmp_path / "two"
    members = {
        "feedback_a.md": (_member("mem-a", "Alpha", topic_aliases=["other-topic"]), "Use alpha.\n"),
        "feedback_b.md": (_member("mem-b", "Beta"), "Use beta.\n"),
        "feedback_c.md": (_member("mem-c", "Gamma", decision_topic="other-topic", topic_aliases=["the-topic"]), "Use gamma.\n"),
    }
    _build_2_0(folder, members)

    assert _run(folder, "--winner-uid", "mem-a") == 0
    assert _read(folder, "feedback_c.md")["status"] == "draft"
    assert _read(folder, "feedback_a.md")["status"] == "draft"


@pytest.mark.xfail(reason="pending: the Tier 2 commit audit reads bare keys until its 2.0 change merges", strict=False)
def test_the_resolve_commit_passes_tier_2(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "commit.gpgsign", "false")
    memory = repo / "memory"
    _build_2_0(memory, _members())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")

    assert _run(memory, "--winner-uid", "mem-a") == 0

    from memforge.cli._concurrency_audit import tier2_findings
    findings = tier2_findings(memory, audit_window_days=3650)
    # The seed commit's own config finding is not what this test is about.
    resolve_findings = [f for f in findings if "memforge: resolve" in f[1]]
    assert resolve_findings == []