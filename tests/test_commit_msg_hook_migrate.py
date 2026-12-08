"""The example commit-msg hooks (bash and PowerShell) accept the two migration
commit subjects ``memforge: migrate 2.0`` and ``memforge: migrate 1.x`` when
``.memforge/config.yaml`` is staged (SPEC.md §"Migration operation", "Commit
prefixes"), and nothing looser."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK_SH = ROOT / "examples" / "git-hooks" / "commit-msg"
HOOK_PS1 = ROOT / "examples" / "git-hooks" / "commit-msg.ps1"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


BASH_SKIP = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None, reason="needs bash on a POSIX platform"
)

_powershell = shutil.which("pwsh") or shutil.which("powershell")
PS_SKIP = pytest.mark.skipif(_powershell is None, reason="needs pwsh or powershell")

RUNNERS = [
    pytest.param("bash", marks=BASH_SKIP, id="bash"),
    pytest.param("powershell", marks=PS_SKIP, id="powershell"),
]


@pytest.fixture
def run_hook(runner: str):
    exe = "bash" if runner == "bash" else _powershell
    hook = HOOK_SH if runner == "bash" else HOOK_PS1
    command_prefix = [exe] if runner == "bash" else [
        exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"
    ]

    def run(repo: Path, message: str) -> subprocess.CompletedProcess:
        msg = repo.parent / "COMMIT_EDITMSG"
        msg.write_bytes((message + "\n").encode("utf-8"))
        return subprocess.run(
            [*command_prefix, str(hook), str(msg)],
            cwd=repo, capture_output=True, text=True, check=False,
        )

    return run


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "store"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "a.md").write_bytes(b"seed\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


@pytest.fixture
def config_staged(repo: Path) -> Path:
    mf = repo / ".memforge"
    mf.mkdir()
    (mf / "config.yaml").write_bytes(b'spec_version: "2.0.0"\n')
    _git(repo, "add", "-A")
    return repo


@pytest.fixture
def alpha_staged(repo: Path) -> Path:
    (repo / "a.md").write_bytes(b"seed\nchanged\n")
    _git(repo, "add", "-A")
    return repo


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("message", ["memforge: migrate 2.0", "memforge: migrate 1.x"])
def test_config_with_a_migration_subject_is_accepted(config_staged, run_hook, message):
    assert run_hook(config_staged, message).returncode == 0


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("message", ["memforge: config", "memforge: config edit audit window"])
def test_config_with_its_own_prefix_is_still_accepted(config_staged, run_hook, message):
    assert run_hook(config_staged, message).returncode == 0


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("message", [
    "memforge: migrate",
    "memforge: migrate 2.1",
    "memforge: migrate 2.0 now",
    "memforge: migrate 2.0x",
    "memforge: migrate 1.y",
    "memforge: Migrate 2.0",
    "memforge:  migrate 2.0",
    "migrate 2.0",
    "add config",
])
def test_config_with_a_near_miss_subject_is_rejected(config_staged, run_hook, message):
    result = run_hook(config_staged, message)
    assert result.returncode == 1
    assert ".memforge/config.yaml" in result.stderr


@pytest.mark.parametrize("runner", RUNNERS)
def test_migration_subject_does_not_unlock_the_waiver_file(repo, run_hook):
    mf = repo / ".memforge"
    mf.mkdir()
    (mf / "audit-waivers.yaml").write_bytes(b"waived_commits: []\n")
    _git(repo, "add", "-A")
    result = run_hook(repo, "memforge: migrate 2.0")
    assert result.returncode == 1
    assert "audit-waivers.yaml" in result.stderr


@pytest.mark.parametrize("runner", RUNNERS)
def test_migration_subject_does_not_unlock_a_snooze_file(repo, run_hook):
    mf = repo / ".memforge" / "snoozes"
    mf.mkdir(parents=True)
    (mf / "topic.yaml").write_bytes(b"until: 2999-01-01\n")
    _git(repo, "add", "-A")
    result = run_hook(repo, "memforge: migrate 1.x")
    assert result.returncode == 1
    assert "Snooze" in result.stderr


@pytest.mark.parametrize("runner", RUNNERS)
def test_migration_subject_with_only_memory_files_is_accepted(alpha_staged, run_hook):
    assert run_hook(alpha_staged, "memforge: migrate 2.0").returncode == 0


@pytest.mark.parametrize("runner", RUNNERS)
def test_a_multi_line_message_is_judged_on_its_subject(config_staged, run_hook):
    assert run_hook(config_staged, "memforge: migrate 2.0\n\nbody line").returncode == 0