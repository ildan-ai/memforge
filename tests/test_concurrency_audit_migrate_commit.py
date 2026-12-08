"""Tier 2 concurrency-audit tests for store-migration commits and 2.0 forms."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from memforge.cli._concurrency_audit import _Repo, tier2_findings
from tests._two_form import make_pair

_CONFIG_1X = 'spec_version: "1.0.0"\nmigrate:\n  auto: true\n'
_CONFIG_2_0 = 'spec_version: "2.0.0"\nmigrate:\n  auto: false\n'


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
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
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "core.symlinks", "false")
    mem = repo / "mem"
    mem.mkdir()
    return repo, mem


def _load(mem: Path, source: Path) -> None:
    for child in mem.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    shutil.copytree(source, mem, dirs_exist_ok=True)


def _config(mem: Path, text: str) -> None:
    path = mem / ".memforge" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _commit(repo: Path, subject: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", subject)


def _blockers(findings: list[tuple[str, str]]) -> list[str]:
    """BLOCKER messages for the commits under test (the seed commit is the fixture)."""
    return [
        message
        for severity, message in findings
        if severity == "BLOCKER" and "('seed')" not in message
    ]


def _seed_1x(repo: Path, mem: Path, pair) -> None:
    _load(mem, pair.one)
    _config(mem, _CONFIG_1X)
    _commit(repo, "seed")


def _seed_2_0(repo: Path, mem: Path, pair) -> None:
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "seed")


def test_migrate_2_0_commit_is_clean(lab, tmp_path) -> None:
    """A store migration to 2.0 under its own prefix must not be a blocker."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0")
    assert _blockers(tier2_findings(mem)) == []


def test_migrate_1x_commit_is_clean(lab, tmp_path) -> None:
    """A store migration back to 1.x under its own prefix must not be a blocker."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0")
    _load(mem, pair.one)
    _config(mem, 'spec_version: "1.0.0"\nmigrate:\n  auto: false\n')
    _commit(repo, "memforge: migrate 1.x")
    assert _blockers(tier2_findings(mem)) == []


def test_same_change_without_the_prefix_is_a_config_edit(lab, tmp_path) -> None:
    """The same migration committed without the migrate prefix is a config edit."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "chore: switch store form")
    assert any("config edit" in message for message in _blockers(tier2_findings(mem)))


def test_migrate_commit_changing_another_config_key_blocks(lab, tmp_path) -> None:
    """A migrate commit that also changes another config key is a config edit."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0 + "index:\n  sensitivity_max: public\n")
    _commit(repo, "memforge: migrate 2.0")
    assert any("config edit" in message for message in _blockers(tier2_findings(mem)))


def test_migrate_commit_changing_a_value_type_blocks(lab, tmp_path) -> None:
    """A value that changes type (1 to true) is a change, though 1 == True in Python."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _config(mem, _CONFIG_1X + "recall:\n  limit: 1\n")
    _commit(repo, "memforge: config seed a limit")
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0 + "recall:\n  limit: true\n")
    _commit(repo, "memforge: migrate 2.0")
    assert any("config edit" in message for message in _blockers(tier2_findings(mem)))


def test_migrate_prefix_with_unparseable_config_blocks(lab, tmp_path) -> None:
    """A migrate commit whose config does not parse is a config edit (fail closed)."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, "spec_version: [unterminated\n")
    _commit(repo, "memforge: migrate 2.0")
    assert any("config edit" in message for message in _blockers(tier2_findings(mem)))


def test_other_migrate_argument_is_no_exemption(lab, tmp_path) -> None:
    """A migrate prefix naming an unknown store form grants no exemption."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 3.0")
    assert any("config edit" in message for message in _blockers(tier2_findings(mem)))


def test_migrate_commit_deleting_the_config_blocks(lab, tmp_path) -> None:
    """A migrate commit that deletes the config file is a config edit."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    (mem / ".memforge" / "config.yaml").unlink()
    _commit(repo, "memforge: migrate 2.0")
    assert any("config edit" in message for message in _blockers(tier2_findings(mem)))


def test_unreadable_parent_config_is_not_an_absent_config(lab, tmp_path, monkeypatch) -> None:
    """A parent config that git lists but cannot read must not pass as absent."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    _load(mem, pair.two)
    _config(mem, _CONFIG_2_0)
    _commit(repo, "memforge: migrate 2.0")
    parent = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD~1"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    real_run = _Repo.run

    def flaky_run(self, *args):
        if args[:2] == ("cat-file", "blob") and args[2] == f"{parent}:mem/.memforge/config.yaml":
            return subprocess.CompletedProcess(args, 1, b"", b"")
        return real_run(self, *args)

    monkeypatch.setattr(_Repo, "run", flaky_run)
    assert any("config edit" in message for message in _blockers(tier2_findings(mem)))


def test_two_oh_authority_is_compared_by_meaning(lab, tmp_path) -> None:
    """A superseding edit of the live member in 2.0 form must be an authority finding."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_2_0(repo, mem, pair)
    path = mem / "decision_a.md"
    text = path.read_text(encoding="utf-8")
    status_text = text.replace(
        "x-memforge-status: active", "x-memforge-status: superseded"
    )
    assert status_text != text
    replaced = status_text.replace(
        "x-memforge-replaces: [u-b]", "x-memforge-superseded-by: [u-b]"
    )
    assert replaced != status_text
    path.write_text(replaced, encoding="utf-8", newline="\n")
    _commit(repo, "chore: edit a decision")
    assert any(
        "status->superseded transition" in message for message in _blockers(tier2_findings(mem))
    )


def test_two_oh_body_edit_has_no_authority_finding(lab, tmp_path) -> None:
    """A body-only edit of a superseded member in 2.0 form must stay clean."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_2_0(repo, mem, pair)
    path = mem / "decision_b.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(text + "\nMore.\n", encoding="utf-8", newline="\n")
    _commit(repo, "chore: edit body")
    blockers = _blockers(tier2_findings(mem))
    assert not any("decision_topic mutation" in message for message in blockers)
    assert not any("superseded_by write" in message for message in blockers)


@pytest.mark.parametrize("form", ["1x", "2.0"])
def test_live_member_moved_into_dot_archive_is_flagged(lab, tmp_path, form) -> None:
    """A live group member moved into the dot archive is a group member deletion."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    if form == "1x":
        _seed_1x(repo, mem, pair)
    else:
        _seed_2_0(repo, mem, pair)
    os.makedirs(mem / ".archive", exist_ok=True)
    shutil.move(str(mem / "decision_a.md"), str(mem / ".archive" / "decision_a.md"))
    _commit(repo, "chore: archive a decision")
    assert any(
        "group member deletion" in message for message in _blockers(tier2_findings(mem))
    )


def test_superseded_member_moved_into_dot_archive_is_allowed(lab, tmp_path) -> None:
    """A superseded member may move into the dot archive without a blocker."""
    repo, mem = lab
    pair = make_pair(tmp_path)
    _seed_1x(repo, mem, pair)
    os.makedirs(mem / ".archive", exist_ok=True)
    shutil.move(str(mem / "decision_b.md"), str(mem / ".archive" / "decision_b.md"))
    _commit(repo, "chore: archive a loser")
    assert not any(
        "group member deletion" in message for message in _blockers(tier2_findings(mem))
    )