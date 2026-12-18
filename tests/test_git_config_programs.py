"""A store's own git config decides nothing about what MemForge runs.

Covers: no program named by repository config runs while MemForge reads the
store (a signature program, a file system monitor, the program a partial
clone's remote names); the commits MemForge makes keep the user's signing
setup; and the package states, at every place it starts git, which of these
applies.
"""

from __future__ import annotations

import ast
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from memforge import _programs
from memforge._programs import git_env
from memforge.cli import _concurrency_audit as audit
from memforge.cli._concurrency_audit import tier2_findings
from tests._migrate_lab import git_lab, memory_text  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

posix_only = pytest.mark.skipif(os.name == "nt", reason="plants a shell script as the program")

PACKAGE = Path(audit.__file__).resolve().parents[1]


def _git(repo: Path, *args: str, env: dict | None = None, stdin: bytes | None = None) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=True, input=stdin, env=env,
    )
    return done.stdout.decode("utf-8", "replace").strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _mem(status: str = "active") -> str:
    extra = "superseded_by: [mem-alpha-001]\n" if status == "superseded" else ""
    return memory_text("Beta", "mem-beta-002", "Beta rule", "Use beta.", status=status, extra=extra)


def _seed(repo: Path) -> str:
    (repo / "beta.md").write_bytes(_mem().encode())
    return _commit(repo, "seed")


def _violate(repo: Path) -> str:
    (repo / "beta.md").write_bytes(_mem("superseded").encode())
    return _commit(repo, "tidy")


def _planted_program(tmp_path: Path) -> tuple[Path, Path]:
    marker = tmp_path / "program-ran"
    script = tmp_path / "planted.sh"
    script.write_text(f"#!/bin/sh\necho ran >> '{marker}'\nexit 2\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script, marker


def _forge_signature(repo: Path, header: str = "-----BEGIN PGP SIGNATURE-----") -> None:
    """Give HEAD a signature header git would try to verify."""
    raw = _git(repo, "cat-file", "commit", "HEAD")
    head, message = raw.split("\n\n", 1)
    head += f"\ngpgsig {header}\n \n fake\n -----END SIGNATURE-----"
    new = _git(repo, "hash-object", "-t", "commit", "-w", "--stdin",
               stdin=(head + "\n\n" + message + "\n").encode())
    _git(repo, "update-ref", "HEAD", new)


_SIGNATURE_CASES = [
    ("gpg.program", None, "-----BEGIN PGP SIGNATURE-----"),
    ("gpg.openpgp.program", "openpgp", "-----BEGIN PGP SIGNATURE-----"),
    ("gpg.x509.program", "x509", "-----BEGIN SIGNED MESSAGE-----"),
    ("gpg.ssh.program", "ssh", "-----BEGIN SSH SIGNATURE-----"),
]


@posix_only
@pytest.mark.parametrize("key, fmt, header", _SIGNATURE_CASES, ids=[c[0] for c in _SIGNATURE_CASES])
def test_a_signature_program_in_the_repository_config_never_runs_during_the_audit(
    git_lab, tmp_path, key, fmt, header
) -> None:
    repo = git_lab
    _seed(repo)
    _violate(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "log.showSignature", "true")
    _git(repo, "config", key, str(script))
    if fmt:
        _git(repo, "config", "gpg.format", fmt)
    if fmt == "ssh":
        allowed = tmp_path / "allowed"
        allowed.write_text("")
        _git(repo, "config", "gpg.ssh.allowedSignersFile", str(allowed))
    _forge_signature(repo, header)

    tier2_findings(repo)

    assert not marker.exists(), "the program named by the repository's config ran"


@posix_only
def test_an_fsmonitor_program_in_the_repository_config_never_runs_during_the_audit(
    git_lab, tmp_path
) -> None:
    repo = git_lab
    _seed(repo)
    _violate(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "core.fsmonitor", str(script))

    tier2_findings(repo)

    assert not marker.exists()


@posix_only
@pytest.mark.parametrize("old_git", [False, True], ids=["pinned", "git-without-no-lazy-fetch"])
def test_a_promisor_remote_program_never_runs_for_a_missing_object(
    git_lab, tmp_path, monkeypatch, old_git
) -> None:
    repo = git_lab
    _seed(repo)
    bad = _violate(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "remote.origin.url", str(repo))
    _git(repo, "config", "remote.origin.promisor", "true")
    _git(repo, "config", "extensions.partialClone", "origin")
    _git(repo, "config", "remote.origin.uploadpack", str(script))
    oid = _git(repo, "rev-parse", f"{bad}:beta.md")
    (repo / ".git" / "objects" / oid[:2] / oid[2:]).chmod(0o600)
    (repo / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    if old_git:
        # A git older than 2.44 ignores GIT_NO_LAZY_FETCH; the transport
        # block must stop the fetch by itself.
        original = audit.git_env

        def without_the_variable(**kw):
            env = original(**kw)
            env.pop("GIT_NO_LAZY_FETCH", None)
            return env

        monkeypatch.setattr(audit, "git_env", without_the_variable)

    tier2_findings(repo)

    assert not marker.exists()


@posix_only
def test_a_signing_program_never_runs_during_the_audit_even_when_commits_are_set_to_sign(
    git_lab, tmp_path
) -> None:
    repo = git_lab
    _seed(repo)
    _violate(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "commit.gpgsign", "true")
    _git(repo, "config", "log.showSignature", "true")
    _git(repo, "config", "gpg.program", str(script))
    _forge_signature(repo)

    tier2_findings(repo)

    assert not marker.exists()


@posix_only
def test_a_merge_made_by_memforge_never_runs_the_signature_check_program(git_lab, tmp_path) -> None:
    repo = git_lab
    _seed(repo)
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "y.md").write_text("y\n")
    _commit(repo, "side")
    _forge_signature(repo)
    _git(repo, "checkout", "-q", "-")
    _git(repo, "reset", "-q", "--hard", base)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "merge.verifySignatures", "true")
    _git(repo, "config", "gpg.program", str(script))

    subprocess.run(
        ["git", "-C", str(repo), "merge", "--ff-only", "side"], env=git_env(), capture_output=True
    )

    assert not marker.exists()


def _commit_through_memforge(repo: Path) -> None:
    """Make the promote commit, as `memory-promote` does, in a repository set to sign."""
    from memforge.cli import promote

    (repo / "x.md").write_text("x\n")
    try:
        promote._commit_folder(shutil.which("git"), repo, "memforge: promote t", [repo / "x.md"])
    except subprocess.CalledProcessError:
        pass  # a planted program exits 2, or no signer is installed: only what ran matters


def _global_config(tmp_path: Path) -> Path:
    return Path(os.environ["GIT_CONFIG_GLOBAL"])


@posix_only
def test_a_program_in_the_users_own_config_runs_on_a_memforge_commit(git_lab, tmp_path) -> None:
    """A writer in a shared store signs: the promote commit does what `git commit` does."""
    repo = git_lab
    _seed(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "commit.gpgsign", "true")
    subprocess.run(["git", "config", "--file", str(_global_config(tmp_path)), "gpg.program", str(script)], check=True)

    _commit_through_memforge(repo)

    assert marker.exists()


@posix_only
def test_a_program_reached_through_an_include_in_the_users_config_runs_on_a_memforge_commit(
    git_lab, tmp_path
) -> None:
    repo = git_lab
    _seed(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "commit.gpgsign", "true")
    included = tmp_path / "signing.conf"
    subprocess.run(["git", "config", "--file", str(included), "gpg.program", str(script)], check=True)
    subprocess.run(["git", "config", "--file", str(_global_config(tmp_path)), "include.path", str(included)], check=True)

    _commit_through_memforge(repo)

    assert marker.exists()


@posix_only
def test_a_program_the_users_config_sets_for_this_repository_only_runs_on_a_memforge_commit(
    git_lab, tmp_path
) -> None:
    """A global `includeIf gitdir:` matches only when git runs inside the repository."""
    repo = git_lab
    _seed(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "commit.gpgsign", "true")
    included = tmp_path / "per-repo.conf"
    subprocess.run(["git", "config", "--file", str(included), "gpg.program", str(script)], check=True)
    subprocess.run(
        ["git", "config", "--file", str(_global_config(tmp_path)),
         f"includeIf.gitdir:{repo}/.git.path", str(included)],
        check=True,
    )

    _commit_through_memforge(repo)

    assert marker.exists()


_REPOSITORY_SIGNING_CASES = [
    ("gpg.program", {}),
    ("gpg.openpgp.program", {}),
    ("gpg.x509.program", {"gpg.format": "x509", "user.signingkey": "ABCDEF"}),
    ("gpg.ssh.program", {"gpg.format": "ssh", "user.signingkey": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}),
    ("gpg.ssh.defaultKeyCommand", {"gpg.format": "ssh"}),
]


@posix_only
@pytest.mark.parametrize("key, extra", _REPOSITORY_SIGNING_CASES, ids=[c[0] for c in _REPOSITORY_SIGNING_CASES])
def test_a_signing_program_named_by_the_repository_never_runs_on_a_memforge_commit(
    git_lab, tmp_path, key, extra
) -> None:
    repo = git_lab
    _seed(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "commit.gpgsign", "true")
    for name, value in extra.items():
        _git(repo, "config", name, value)
    _git(repo, "config", key, str(script))

    _commit_through_memforge(repo)

    assert not marker.exists(), "the program named by the repository's config ran"


@posix_only
@pytest.mark.parametrize("how", ["include.path", "includeIf"])
def test_a_signing_program_the_repository_includes_never_runs_on_a_memforge_commit(
    git_lab, tmp_path, how
) -> None:
    repo = git_lab
    _seed(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "commit.gpgsign", "true")
    included = tmp_path / "from-repo.conf"
    subprocess.run(["git", "config", "--file", str(included), "gpg.program", str(script)], check=True)
    if how == "include.path":
        _git(repo, "config", "include.path", str(included))
    else:
        _git(repo, "config", f"includeIf.gitdir:{repo}/.git.path", str(included))

    _commit_through_memforge(repo)

    assert not marker.exists()


def test_the_pins_leave_signing_alone_only_when_asked_and_fetch_only_when_asked() -> None:
    reads = git_env()
    commit = git_env(signing=True, git=shutil.which("git"), repo=os.getcwd())
    fetch = git_env(network=True)

    def pinned(env: dict[str, str]) -> dict[str, str]:
        return {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}

    assert {"core.fsmonitor", "gpg.program", "commit.gpgSign", "gpg.ssh.defaultKeyCommand"} <= set(pinned(reads))
    assert pinned(reads)["gpg.ssh.defaultKeyCommand"] == ""
    assert "core.fsmonitor" in pinned(commit)
    assert "commit.gpgSign" not in pinned(commit)
    assert pinned(commit)["gpg.program"] != os.devnull
    assert "file" not in reads["GIT_ALLOW_PROTOCOL"].split(":")
    assert "file" in fetch["GIT_ALLOW_PROTOCOL"].split(":") and "ext" not in fetch["GIT_ALLOW_PROTOCOL"].split(":")
    assert reads["GIT_NO_LAZY_FETCH"] == fetch["GIT_NO_LAZY_FETCH"] == "1"


def test_the_signing_environment_is_not_built_without_a_git_program_the_caller_checked() -> None:
    """Reading the user's signing setup runs git, so no program is looked up on PATH for it."""
    with pytest.raises(ValueError):
        git_env(signing=True)


# --- a content filter or diff driver the repository names never runs on a read ----


def _plant_filters(repo: Path, tmp_path: Path) -> Path:
    """Attributes and config that make git run a program on a file's content: a
    clean and a smudge filter, a long-running filter and a diff driver's text
    conversion. Returns the marker the program writes."""
    script, marker = _planted_program(tmp_path)
    (repo / ".gitattributes").write_text("* filter=x diff=x\n")
    for key in ("filter.x.clean", "filter.x.smudge", "filter.x.process", "diff.x.textconv", "diff.x.command"):
        _git(repo, "config", key, str(script))
    return marker


def _make_stat_dirty(repo: Path, name: str) -> None:
    """Leave the index's stat data stale, as a copied or unzipped folder does, so git
    must compare content."""
    os.utime(repo / name, (1, 1))
    os.utime(repo / ".git" / "index", (1, 1))


@posix_only
def test_a_content_filter_in_the_repository_config_never_runs_during_the_audit(git_lab, tmp_path) -> None:
    repo = git_lab
    _seed(repo)
    _violate(repo)
    waivers = repo / ".memforge" / "audit-waivers.yaml"
    waivers.parent.mkdir(exist_ok=True)
    waivers.write_text("waived_commits: []\n")
    _commit(repo, "waivers")
    marker = _plant_filters(repo, tmp_path)
    _make_stat_dirty(repo, ".memforge/audit-waivers.yaml")

    tier2_findings(repo)

    assert not marker.exists(), "a program named by the repository's config ran"


@posix_only
def test_a_content_filter_in_the_repository_config_never_runs_during_the_staged_scan(
    git_lab, tmp_path, monkeypatch
) -> None:
    from memforge.cli import dlp_scan

    repo = git_lab
    _seed(repo)
    (repo / "x.md").write_text("x\n")
    _git(repo, "add", "x.md")
    marker = _plant_filters(repo, tmp_path)
    monkeypatch.chdir(repo)

    dlp_scan.staged_blobs()

    assert not marker.exists()


@posix_only
def test_a_content_filter_in_the_repository_config_never_runs_during_the_migration_dry_run(
    git_lab, tmp_path
) -> None:
    from memforge.migrate import plan_migration

    repo = git_lab
    _seed(repo)
    marker = _plant_filters(repo, tmp_path)
    _make_stat_dirty(repo, "beta.md")

    plan_migration(repo)

    assert not marker.exists()


@posix_only
@pytest.mark.parametrize(
    "change, differs",
    [
        ("clean", False), ("edited", True), ("staged", True), ("removed", True),
        ("untracked", True), ("link", True), ("crlf", False), ("crlf-and-edited", True),
    ],
)
def test_the_work_tree_comparison_sees_each_way_a_file_can_differ_from_head(
    git_lab, change, differs
) -> None:
    from memforge.cli._concurrency_audit import _worktree_differs

    repo = git_lab
    _seed(repo)
    path = repo / "beta.md"
    if change == "edited":
        path.write_text("changed\n")
    elif change == "staged":
        path.write_text("changed\n")
        _git(repo, "add", "beta.md")
    elif change == "removed":
        path.unlink()
    elif change == "untracked":
        path = repo / "other.md"
        path.write_text("new\n")
    elif change == "link":
        path.unlink()
        path.symlink_to("elsewhere")
    elif change == "crlf":
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    elif change == "crlf-and-edited":
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n") + b"more\r\n")

    assert _worktree_differs(shutil.which("git"), repo, str(path)) is differs


@posix_only
def test_a_program_the_command_line_config_sets_runs_on_a_memforge_commit(
    git_lab, tmp_path, monkeypatch
) -> None:
    """`git -c` reaches a hook-started MemForge as GIT_CONFIG_PARAMETERS."""
    repo = git_lab
    _seed(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "commit.gpgsign", "true")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'gpg.program={script}'")

    _commit_through_memforge(repo)

    assert marker.exists()


def test_the_pins_follow_config_a_hook_already_passes() -> None:
    held = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "kept"}

    env = _programs.pin_git_env(held)

    assert env["GIT_CONFIG_KEY_0"] == "user.name" and env["GIT_CONFIG_VALUE_0"] == "kept"
    assert env["GIT_CONFIG_KEY_1"] == "core.fsmonitor"
    assert held == {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "kept"}


def test_every_git_call_in_the_package_passes_an_environment() -> None:
    """A subprocess call that starts git without `env=` runs with the pins
    left out. A call that needs the caller's own variables (a hook's index)
    builds its environment with `pin_git_env`."""
    bare: list[str] = []
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            owner = node.func.value
            if not (isinstance(owner, ast.Name) and owner.id == "subprocess"):
                continue
            if node.func.attr not in ("run", "Popen", "call", "check_call", "check_output"):
                continue
            first = ast.unparse(node.args[0]).lower() if node.args else ""
            if "git" in first.replace("gitsign", "") and not any(k.arg == "env" for k in node.keywords):
                bare.append(f"{path.name}:{node.lineno}")
    assert bare == []


def test_every_call_that_creates_a_commit_states_that_it_keeps_the_signing_setup() -> None:
    """The signing pins apply to reads only. A call whose arguments name
    `commit` as the git command passes `signing=True` (to `git_env` or to the
    `_git` helper that calls it), or an environment built that way (`commit_env`)."""
    unmarked: list[str] = []
    committing = 0
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            text = ast.unparse(node)
            names_commit = any(isinstance(a, ast.Constant) and a.value == "commit" for a in node.args) or any(
                isinstance(a, ast.Constant) and a.value == "commit"
                for arg in node.args if isinstance(arg, ast.List) for a in arg.elts
            )
            func = ast.unparse(node.func)
            if names_commit and func in ("_git", "subprocess.run", "subprocess.call") and "cat-file" not in text:
                committing += 1
                if "signing=True" not in text and "env=commit_env" not in text:
                    unmarked.append(f"{path.name}:{node.lineno}")
    assert unmarked == []
    # The walk must have found the calls it is about, not nothing.
    assert committing >= 5
