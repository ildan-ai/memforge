"""A migrate-prefixed commit is allowed no more than the config commit and the migration itself allow.

Two scope limits, each with a control that proves the check can fail:
- a migrate commit that changes only `spec_version` is exactly as permitted as a `memforge: config`
  commit that changes it, and the same change with no prefix is still a config edit;
- a migrate commit may rewrite link syntax in a memory body (the migration does), while a change to
  a MemForge value in the same commit is still a blocker.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from memforge.cli._concurrency_audit import tier2_findings
from tests._two_form import make_pair

_CONFIG_1X = 'spec_version: "1.0.0"\n'
_CONFIG_2_0 = 'spec_version: "2.0.0"\n'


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
    mem = repo / "mem"
    mem.mkdir()
    return repo, mem


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _seed(repo: Path, mem: Path, tmp_path: Path) -> Path:
    pair = make_pair(tmp_path)
    for path in sorted(pair.one.rglob("*")):
        if path.is_file():
            _write(mem / path.relative_to(pair.one), path.read_bytes().decode("utf-8"))
    _write(mem / ".memforge" / "config.yaml", _CONFIG_1X)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return mem


def _blockers(findings: list[tuple[str, str]]) -> list[str]:
    return [m for severity, m in findings if severity == "BLOCKER" and "('seed')" not in m]


def _flip(mem: Path) -> None:
    _write(mem / ".memforge" / "config.yaml", _CONFIG_2_0)


def _commit(repo: Path, subject: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", subject)


def test_a_config_only_migrate_commit_is_no_more_permitted_than_a_config_commit(lab, tmp_path) -> None:
    repo, mem = lab
    _seed(repo, mem, tmp_path)
    _flip(mem)
    _commit(repo, "memforge: migrate 2.0")
    assert _blockers(tier2_findings(mem)) == []


def test_the_same_config_change_under_the_config_prefix_is_clean_too(lab, tmp_path) -> None:
    repo, mem = lab
    _seed(repo, mem, tmp_path)
    _flip(mem)
    _commit(repo, "memforge: config flip the store form")
    assert _blockers(tier2_findings(mem)) == []


def test_the_same_config_change_with_no_prefix_is_still_a_config_edit(lab, tmp_path) -> None:
    repo, mem = lab
    _seed(repo, mem, tmp_path)
    _flip(mem)
    _commit(repo, "chore: flip the store form")
    assert any("config edit" in m for m in _blockers(tier2_findings(mem)))


def test_a_migrate_commit_may_rewrite_link_syntax_in_a_body(lab, tmp_path) -> None:
    repo, mem = lab
    _seed(repo, mem, tmp_path)
    inner = mem / "topic" / "inner_h.md"
    text = inner.read_bytes().decode("utf-8")
    assert "[[Gamma]]" in text
    _write(inner, text.replace("[[Gamma]]", "[Gamma](../detail_c.md)"))
    _flip(mem)
    _commit(repo, "memforge: migrate 2.0")
    assert _blockers(tier2_findings(mem)) == []


def test_a_migrate_commit_that_also_changes_a_value_is_still_a_blocker(lab, tmp_path) -> None:
    repo, mem = lab
    _seed(repo, mem, tmp_path)
    target = mem / "restricted_d.md"
    text = target.read_bytes().decode("utf-8")
    assert "sensitivity: restricted" in text
    _write(target, text.replace("sensitivity: restricted", "sensitivity: public"))
    _flip(mem)
    _commit(repo, "memforge: migrate 2.0")
    assert any("migrate value change" in m for m in _blockers(tier2_findings(mem)))


def test_a_migrate_prefix_does_not_exempt_an_authority_change(lab, tmp_path) -> None:
    repo, mem = lab
    _seed(repo, mem, tmp_path)
    target = mem / "decision_a.md"
    text = target.read_bytes().decode("utf-8")
    assert "status: active" in text
    changed = text.replace("status: active", "status: superseded", 1)
    changed = changed.replace("replaces:\n- u-b\n", "superseded_by:\n- u-b\n", 1)
    assert changed != text
    _write(target, changed)
    _flip(mem)
    _commit(repo, "memforge: migrate 2.0")
    blockers = _blockers(tier2_findings(mem))
    assert any("status->superseded transition" in m for m in blockers)
    assert any("superseded_by write" in m for m in blockers)


def test_a_migrate_commit_that_changes_the_type_of_an_access_label_is_a_blocker(lab, tmp_path) -> None:
    repo, mem = lab
    _seed(repo, mem, tmp_path)
    target = mem / "access_e.md"
    text = target.read_bytes().decode("utf-8")
    assert "access: team-x" in text
    _write(target, text.replace("access: team-x", "access: 1"))
    _commit(repo, "chore: use a numeric access label")
    numeric = target.read_bytes().decode("utf-8")
    # Control: the same label unchanged in a migrate commit is clean.
    _flip(mem)
    _commit(repo, "memforge: migrate 2.0")
    assert not any("migrate value change" in m for m in _blockers(tier2_findings(mem)))
    # The label changes type (1 to true): equal in Python, different in meaning.
    _write(target, numeric.replace("access: 1", "access: true"))
    _write(mem / ".memforge" / "config.yaml", _CONFIG_1X)
    _commit(repo, "memforge: migrate 1.x")
    assert any("migrate value change" in m for m in _blockers(tier2_findings(mem)))
