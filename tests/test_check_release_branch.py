"""Tests for .github/scripts/check_release_branch.py, the release-branch gate.

Unit tests cover the tag-to-branch mapping and the branch-rules payload check
in-process; the end-to-end exit-code contract runs as a subprocess against
real throwaway git repos with a fake `gh` on PATH.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / ".github" / "scripts" / "check_release_branch.py"

_CHECKER = None


def _checker():
    """Load the script lazily so collection does not fail when it is missing."""
    global _CHECKER
    if _CHECKER is None:
        if not SCRIPT.exists():
            pytest.fail(f"required script is missing: {SCRIPT}")
        spec = importlib.util.spec_from_file_location("check_release_branch", SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _CHECKER = module
    return _CHECKER


# --- unit: branch_for_tag ---------------------------------------------------

VALID_TAGS = [
    ("v1.0.1", "release/1.0.x"),
    ("v10.20.30", "release/10.20.x"),
    ("v0.0.0", "release/0.0.x"),
]

INVALID_TAGS = [
    "",
    "v1.0",
    "1.0.1",
    "v1.0.1-rc1",
    "v1.0.1\n",
    "v01.0.1",
    "v1.0.1.2",
    "v1.0.x",
    "v1.0.1 ",
    "v١.0.1",
    "vv1.0.1",
    "release/1.0.x",
]


@pytest.mark.parametrize(("tag", "expected"), VALID_TAGS)
def test_branch_for_tag_valid(tag, expected):
    assert _checker().branch_for_tag(tag) == expected


@pytest.mark.parametrize("tag", INVALID_TAGS)
def test_branch_for_tag_invalid_raises(tag):
    with pytest.raises(ValueError):
        _checker().branch_for_tag(tag)


# --- unit: rules_satisfy -----------------------------------------------------

CHECKS_RULE = {"type": "required_status_checks",
               "parameters": {"required_status_checks": [{"context": "Pytest"}]}}

GOOD_RULES = [
    {"type": "non_fast_forward"},
    {"type": "deletion"},
    CHECKS_RULE,
    {"type": "creation"},
]


def _without(rules: list[dict], kind: str) -> list[dict]:
    return [r for r in rules if r["type"] != kind]


@pytest.mark.parametrize("payload", [
    _without(GOOD_RULES, "non_fast_forward"),
    _without(GOOD_RULES, "deletion"),
    _without(GOOD_RULES, "required_status_checks"),
    [],
    {},
    None,
    "rules",
    [{"type": "non_fast_forward"}, {"type": "deletion"}, "required_status_checks"],
    [{"type": "non_fast_forward"}, {"type": "deletion"}],
    [{"type": "non_fast_forward"}, {"type": "deletion"},
     {"type": "required_status_checks"}],
    [{"type": "non_fast_forward"}, {"type": "deletion"},
     {"type": "required_status_checks", "parameters": {"required_status_checks": []}}],
    [{"type": "non_fast_forward"}, {"type": "deletion"},
     {"type": "required_status_checks", "parameters": {}}],
    [{"type": "non_fast_forward"}, {"type": "deletion"},
     {"type": "required_status_checks", "parameters": "x"}],
    [{}],
    [{"type": 5}],
])
def test_rules_satisfy_rejects(payload):
    assert _checker().rules_satisfy(payload) is False


def test_rules_satisfy_accepts_required_plus_extra():
    assert _checker().rules_satisfy(GOOD_RULES) is True


# --- subprocess: the script against real repos and a fake gh -----------------

def _git(repo: Path, *args: str) -> str:
    env = {**os.environ,
           "GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": "dev@example.org",
           "GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": "dev@example.org"}
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args], cwd=repo, env=env,
        check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, message: str, name: str) -> str:
    (repo / name).write_text(message)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _fake_gh(bin_dir: Path) -> None:
    bin_dir.mkdir()
    script = bin_dir / "gh"
    script.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$*" >> "$FAKE_GH_LOG"\n'
        'if [ -n "${FAKE_GH_FAIL:-}" ]; then exit 1; fi\n'
        'cat "$FAKE_GH_JSON"\n'
        "exit 0\n"
    )
    script.chmod(0o755)


GOOD_JSON = [
    {"type": "non_fast_forward"},
    {"type": "deletion"},
    CHECKS_RULE,
    {"type": "creation"},
]


class Sandbox:
    """The fixture-built world a subprocess test runs against."""

    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.work = tmp_path / "work"
        self.log = tmp_path / "gh.log"
        self.json_file = tmp_path / "rules.json"
        self.json_file.write_text(json.dumps(GOOD_JSON))
        self._build_repos()
        self._install_fake_gh()

    def _build_repos(self) -> None:
        origin = self.tmp_path / "origin.git"
        _git(self.tmp_path, "init", "-q", "--bare", origin.name)
        _git(self.tmp_path, "init", "-q", "-b", "main", self.work.name)
        _git(self.work, "remote", "add", "origin", str(origin))
        _commit(self.work, "base", "base.txt")
        _git(self.work, "branch", "release/1.0.x")
        _git(self.work, "switch", "-q", "release/1.0.x")
        self.older = _commit(self.work, "older release commit", "r1.txt")
        self.tip = _commit(self.work, "newest release commit", "r2.txt")
        _git(self.work, "switch", "-q", "main")
        self.main_only = _commit(self.work, "main-only commit", "m1.txt")
        _git(self.work, "push", "-q", "origin", "main", "release/1.0.x")

    def _install_fake_gh(self) -> None:
        bin_dir = self.tmp_path / "bin"
        _fake_gh(bin_dir)
        self.bin_dir = bin_dir

    def run(self, *, tag: object = "v1.0.1", commit: str | None = None,
            repo: object = "owner/repo", fail_gh: bool = False,
            rules_json: object = GOOD_JSON) -> subprocess.CompletedProcess:
        if not isinstance(rules_json, str):
            rules_json = json.dumps(rules_json)
        self.json_file.write_text(rules_json)
        env = {**os.environ,
               "PATH": str(self.bin_dir) + os.pathsep + os.environ.get("PATH", ""),
               "FAKE_GH_LOG": str(self.log),
               "FAKE_GH_JSON": str(self.json_file)}
        env.pop("TAG", None)
        env.pop("COMMIT", None)
        env.pop("REPO", None)
        if tag is not None:
            env["TAG"] = tag
        if repo is not None:
            env["REPO"] = repo
        if commit is not None:
            env["COMMIT"] = commit
        if fail_gh:
            env["FAKE_GH_FAIL"] = "1"
        else:
            env.pop("FAKE_GH_FAIL", None)
        return subprocess.run(
            [sys.executable, str(SCRIPT)], cwd=self.work, env=env,
            capture_output=True, text=True, timeout=60)


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


@pytest.mark.skipif(sys.platform == "win32", reason="the fake gh is a shell script")
def test_tip_commit_with_good_rules_passes(sandbox: Sandbox):
    proc = sandbox.run(commit=sandbox.tip)
    assert proc.returncode == 0
    assert "OK:" in proc.stdout
    assert sandbox.log.read_text().strip() == \
        "api repos/owner/repo/rules/branches/release%2F1.0.x"


@pytest.mark.skipif(sys.platform == "win32", reason="the fake gh is a shell script")
def test_older_ancestor_of_release_tip_passes(sandbox: Sandbox):
    assert sandbox.run(commit=sandbox.older).returncode == 0


@pytest.mark.parametrize("missing", ["non_fast_forward", "deletion", "required_status_checks"])
@pytest.mark.skipif(sys.platform == "win32", reason="the fake gh is a shell script")
def test_each_missing_required_rule_fails(sandbox: Sandbox, missing: str):
    rules = [r for r in GOOD_JSON if r["type"] != missing]
    assert sandbox.run(commit=sandbox.tip, rules_json=rules).returncode == 1


@pytest.mark.skipif(sys.platform == "win32", reason="the fake gh is a shell script")
def test_empty_status_check_list_fails(sandbox: Sandbox):
    rules = [{"type": "non_fast_forward"}, {"type": "deletion"},
             {"type": "required_status_checks",
              "parameters": {"required_status_checks": []}}]
    assert sandbox.run(commit=sandbox.tip, rules_json=rules).returncode == 1


@pytest.mark.skipif(sys.platform == "win32", reason="the fake gh is a shell script")
def test_commit_not_on_release_branch_fails_without_calling_gh(sandbox: Sandbox):
    proc = sandbox.run(commit=sandbox.main_only)
    assert proc.returncode == 1
    assert not sandbox.log.exists() or sandbox.log.read_text() == ""


@pytest.mark.skipif(sys.platform == "win32", reason="the fake gh is a shell script")
def test_gh_failure_fails(sandbox: Sandbox):
    assert sandbox.run(commit=sandbox.tip, fail_gh=True).returncode == 1


@pytest.mark.skipif(sys.platform == "win32", reason="the fake gh is a shell script")
def test_non_json_gh_output_fails(sandbox: Sandbox):
    assert sandbox.run(commit=sandbox.tip, rules_json="not json").returncode == 1


@pytest.mark.skipif(sys.platform == "win32", reason="the fake gh is a shell script")
def test_rules_dict_instead_of_list_fails(sandbox: Sandbox):
    assert sandbox.run(commit=sandbox.tip, rules_json={"type": "deletion"}).returncode == 1


@pytest.mark.skipif(sys.platform == "win32", reason="the fake gh is a shell script")
def test_prerelease_tag_is_rejected(sandbox: Sandbox):
    assert sandbox.run(tag="v1.0.1-rc1", commit=sandbox.tip).returncode == 1


@pytest.mark.skipif(sys.platform == "win32", reason="the fake gh is a shell script")
def test_missing_release_branch_fails(sandbox: Sandbox):
    assert sandbox.run(tag="v2.0.0", commit=sandbox.tip).returncode == 1


@pytest.mark.skipif(sys.platform == "win32", reason="the fake gh is a shell script")
@pytest.mark.parametrize("unset", ["TAG", "COMMIT", "REPO"])
def test_missing_env_var_fails_with_error_line(sandbox: Sandbox, unset: str):
    proc = sandbox.run(tag=None if unset == "TAG" else "v1.0.1",
                       commit=None if unset == "COMMIT" else sandbox.tip,
                       repo=None if unset == "REPO" else "owner/repo")
    assert proc.returncode == 1
    assert "::error::" in proc.stdout


# --- workflows ---------------------------------------------------------------

def test_ci_runs_on_main_and_release_branches():
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text())
    triggers = workflow[True]  # PyYAML reads the bare `on:` key as boolean True
    assert triggers["push"]["branches"] == ["main", "release/**"]
    assert triggers["pull_request"]["branches"] == ["main", "release/**"]


def test_dco_targets_main_and_release_branches():
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "dco.yml").read_text())
    triggers = workflow[True]  # PyYAML reads the bare `on:` key as boolean True
    assert set(triggers) == {"pull_request_target"}
    assert triggers["pull_request_target"]["branches"] == ["main", "release/**"]


def test_release_workflow_tag_check_step():
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release.yml").read_text())
    steps = workflow["jobs"]["test"]["steps"]
    tag_check = next(s for s in steps if s.get("id") == "tag_check")
    run = tag_check["run"]
    assert "check_release_branch.py" in run
    assert "git merge-base --is-ancestor" in run
    assert "${{" not in run  # event data reaches the script only through env
    assert set(tag_check["env"]) == {"TAG", "COMMIT", "REPO", "GH_TOKEN"}