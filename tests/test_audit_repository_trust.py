"""A repository's own files decide nothing about what MemForge runs, and a
history the audit cannot read in full is a finding, not a pass.

Covers: no program named by repository config runs while MemForge reads it;
a memory file named `.md` is judged; a file, a tree or a `git log` that git
cannot give fails a complete repository (and only warns where objects are
expected to be missing); a tree that lists a name twice or out of order; an
unreadable link; a file name that is not UTF-8; the size limit on a blob read
from history; the cost of comparing deleted and added memories; and a shallow
clone of a clean store.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from memforge import _git_batch
from memforge._git_batch import GitBatchReader, ObjectTooLarge, git_bytes, git_text
from memforge._programs import git_env
from memforge.cli import _concurrency_audit as audit
from memforge.cli._concurrency_audit import label_audit, tier2_findings
from tests._migrate_lab import git_lab, memory_text  # noqa: F401

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

posix_only = pytest.mark.skipif(os.name == "nt", reason="plants a shell script as the program")


def _git(repo: Path, *args: str, stdin: bytes | None = None, env: dict | None = None) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=True, input=stdin,
        env=env,
    )
    return done.stdout.decode("utf-8", "replace").strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _mem(status: str = "active", rev: int = 0) -> str:
    extra = "superseded_by: [mem-alpha-001]\n" if status == "superseded" else ""
    return memory_text("Beta", "mem-beta-002", "Beta rule", f"Use beta {rev}.", status=status, extra=extra)


def _seed(repo: Path, name: str = "beta.md") -> str:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_mem().encode())
    return _commit(repo, "seed")


def _violate(repo: Path, name: str = "beta.md") -> str:
    (repo / name).write_bytes(_mem("superseded").encode())
    return _commit(repo, "tidy")


def _messages(findings: list[tuple[str, str]], severity: str) -> list[str]:
    return [m for s, m in findings if s == severity]


def _raw_commit(repo: Path, tree: str, parents: list[str], message: str) -> str:
    args = ["commit-tree", tree]
    for parent in parents:
        args += ["-p", parent]
    env = dict(os.environ, GIT_AUTHOR_DATE="2024-01-01T00:00:00+00:00",
               GIT_COMMITTER_DATE="2024-01-01T00:00:00+00:00")
    return _git(repo, *args, stdin=message.encode(), env=env)


def _raw_tree(repo: Path, entries: list[tuple[str, bytes, str]]) -> str:
    """A tree object with its entries in exactly this order. `entries` holds
    (mode, name, blob id)."""
    data = b"".join(
        f"{mode} ".encode() + name + b"\0" + bytes.fromhex(oid) for mode, name, oid in entries
    )
    return _git(repo, "hash-object", "-t", "tree", "-w", "--literally", "--stdin", stdin=data)


def _blob(repo: Path, data: bytes) -> str:
    return _git(repo, "hash-object", "-w", "--stdin", stdin=data)


def _point_head_at(repo: Path, commit: str) -> None:
    _git(repo, "update-ref", "HEAD", commit)


# --- a program named by the repository's config never runs -----------------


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
    _point_head_at(repo, new)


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

    found = tier2_findings(repo)

    assert not marker.exists(), "the program named by the repository's config ran"
    assert any("superseded" in m for m in _messages(found, "BLOCKER")), found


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
def test_a_promisor_remote_program_never_runs_for_a_missing_object(git_lab, tmp_path, old_git) -> None:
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
            env.pop("GIT_NO_LAZY_FETCH")
            return env

        audit.git_env = without_the_variable
    try:
        tier2_findings(repo)
    finally:
        if old_git:
            audit.git_env = original

    assert not marker.exists()


def _commit_as_memforge(repo: Path) -> bool:
    """Stage a file and commit it through the helper every committing command
    uses. True when git made the commit."""
    from memforge.bundle_build import BuildError, _git as build_git

    (repo / "x.md").write_text("x\n")
    build_git("git", repo, "add", "-A")
    try:
        build_git("git", repo, "commit", "-q", "-m", "memforge: resolve t", signing=True)
    except BuildError:
        return False
    return True


@posix_only
def test_a_signing_program_named_by_the_repository_never_runs_when_memforge_commits(
    git_lab, tmp_path
) -> None:
    repo = git_lab
    _seed(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "commit.gpgsign", "true")
    _git(repo, "config", "gpg.program", str(script))
    _git(repo, "config", "gpg.openpgp.program", str(script))

    _commit_as_memforge(repo)

    assert not marker.exists()


@posix_only
def test_a_key_command_named_by_the_repository_never_runs_when_memforge_commits(
    git_lab, tmp_path
) -> None:
    repo = git_lab
    _seed(repo)
    script, marker = _planted_program(tmp_path)
    _git(repo, "config", "commit.gpgsign", "true")
    _git(repo, "config", "gpg.format", "ssh")
    _git(repo, "config", "gpg.ssh.defaultKeyCommand", str(script))
    _git(repo, "config", "gpg.ssh.program", str(script))

    _commit_as_memforge(repo)

    assert not marker.exists()


@posix_only
def test_a_signing_program_named_by_a_file_the_repository_includes_never_runs(git_lab, tmp_path) -> None:
    repo = git_lab
    _seed(repo)
    script, marker = _planted_program(tmp_path)
    included = tmp_path / "included.gitconfig"
    included.write_text(f"[gpg]\n\tprogram = {script}\n")
    _git(repo, "config", "commit.gpgsign", "true")
    _git(repo, "config", "include.path", str(included))
    _git(repo, "config", f"includeIf.gitdir:{repo.as_posix()}/.path", str(included))

    _commit_as_memforge(repo)

    assert not marker.exists()


def _fake_signer(tmp_path: Path) -> tuple[Path, Path]:
    marker = tmp_path / "global-signer-ran"
    signer = tmp_path / "fake-gpg.sh"
    signer.write_text(
        "#!/bin/sh\n"
        f"echo ran >> '{marker}'\n"
        "cat > /dev/null\n"
        "echo '[GNUPG:] SIG_CREATED D 1 8 00 0 0 ABCDEF' >&2\n"
        "printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nfake\\n-----END PGP SIGNATURE-----\\n'\n"
    )
    signer.chmod(signer.stat().st_mode | stat.S_IEXEC)
    return signer, marker


@posix_only
def test_a_signing_program_set_outside_the_repository_runs_and_signs(git_lab, tmp_path) -> None:
    repo = git_lab
    _seed(repo)
    signer, marker = _fake_signer(tmp_path)
    # git_lab points the global config at a scratch file.
    subprocess.run(["git", "config", "--global", "gpg.program", str(signer)], check=True)
    _git(repo, "config", "commit.gpgsign", "true")
    _git(repo, "config", "user.signingkey", "ABCDEF")

    made = _commit_as_memforge(repo)

    assert made and marker.exists()
    assert "gpgsig" in _git(repo, "cat-file", "commit", "HEAD")


@posix_only
def test_a_signing_program_given_to_git_as_command_config_runs_and_signs(
    git_lab, tmp_path, monkeypatch
) -> None:
    """`git -c` reaches git as GIT_CONFIG_PARAMETERS. It is the user's own, so it
    still chooses the program, and the repository's own value does not."""
    repo = git_lab
    _seed(repo)
    signer, marker = _fake_signer(tmp_path)
    planted, planted_marker = _planted_program(tmp_path)
    _git(repo, "config", "gpg.program", str(planted))
    _git(repo, "config", "commit.gpgsign", "true")
    _git(repo, "config", "user.signingkey", "ABCDEF")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'gpg.program={signer}'")

    made = _commit_as_memforge(repo)

    assert made and marker.exists() and not planted_marker.exists()
    assert "gpgsig" in _git(repo, "cat-file", "commit", "HEAD")


@posix_only
def test_a_global_includeif_for_this_repository_chooses_the_signing_program(
    git_lab, tmp_path, monkeypatch
) -> None:
    """A user who keeps work repositories under one folder and names their
    signer in a global `includeIf gitdir:` still signs there, wherever the
    process runs from."""
    repo = git_lab
    _seed(repo)
    signer, marker = _fake_signer(tmp_path)
    work = tmp_path / "work.gitconfig"
    work.write_text(f"[gpg]\n\tprogram = {signer}\n")
    subprocess.run(
        ["git", "config", "--global", f"includeIf.gitdir:{tmp_path.as_posix()}/.path", str(work)],
        check=True,
    )
    _git(repo, "config", "commit.gpgsign", "true")
    _git(repo, "config", "user.signingkey", "ABCDEF")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    made = _commit_as_memforge(repo)

    assert made and marker.exists()
    assert "gpgsig" in _git(repo, "cat-file", "commit", "HEAD")


@posix_only
def test_a_git_dir_in_the_environment_does_not_choose_the_signing_program(
    git_lab, tmp_path, monkeypatch
) -> None:
    """GIT_DIR from the caller is dropped, as it is for the commit itself: the
    repository is the one the command names."""
    repo = git_lab
    _seed(repo)
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    subprocess.run(["git", "init", "-q", str(decoy)], check=True)
    script, marker = _planted_program(tmp_path)
    _git(decoy, "config", "gpg.program", str(script))
    _git(decoy, "config", "gpg.ssh.defaultKeyCommand", str(script))
    _git(repo, "config", "commit.gpgsign", "true")
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    monkeypatch.setenv("GIT_CONFIG", str(decoy / ".git" / "config"))

    _commit_as_memforge(repo)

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


def test_every_git_call_in_the_package_passes_an_environment() -> None:
    """A subprocess call that starts git without `env=` runs with the pins
    left out. A call that needs the caller's own variables (a hook's index)
    builds its environment with `pin_git_env`."""
    import ast

    root = Path(audit.__file__).resolve().parents[1]
    bare: list[str] = []
    for path in sorted(root.rglob("*.py")):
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
    """The five signing pins apply to reads only. A call whose arguments name
    `commit` as the git command passes `signing=True` (to `git_env` or to the
    `_git` helper that calls it), or an environment built that way (`commit_env`)."""
    import ast

    root = Path(audit.__file__).resolve().parents[1]
    unmarked: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            text = ast.unparse(node)
            names_commit = any(
                isinstance(a, ast.Constant) and a.value == "commit" for a in ast.walk(ast.Tuple(elts=list(node.args), ctx=ast.Load()))
            ) or any(isinstance(a, ast.Constant) and a.value == "commit"
                     for arg in node.args if isinstance(arg, ast.List) for a in arg.elts)
            func = ast.unparse(node.func)
            if names_commit and func in ("_git", "subprocess.run", "subprocess.call") and "cat-file" not in text:
                if not any(t in text for t in ("signing=True", "signing_git", "env=commit_env")):
                    unmarked.append(f"{path.name}:{node.lineno}")
    assert unmarked == []


# --- F3: a memory file named `.md` -------------------------------------------


@pytest.mark.parametrize("name", ["sub/.md", "sub/x.md"])
def test_a_memory_named_dot_md_is_judged_like_any_other(git_lab, name) -> None:
    repo = git_lab
    _seed(repo, name)
    _violate(repo, name)

    found = _messages(tier2_findings(repo), "BLOCKER")

    assert any(name in m and "superseded" in m for m in found), found


# --- an unreadable object: BLOCKER, or WARN where objects are expected to be missing ---


def _lose(repo: Path, rev: str, path: str) -> None:
    _git(repo, "config", "gc.auto", "0")
    _git(repo, "config", "maintenance.auto", "false")
    oid = _git(repo, "rev-parse", f"{rev}:{path}")
    loose = repo / ".git" / "objects" / oid[:2] / oid[2:]
    if not loose.exists():
        pytest.fail(f"{oid} is packed, not loose; the repository was repacked in the background")
    loose.chmod(0o600)
    loose.unlink()


def _unread(findings: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [f for f in findings if "could not read" in f[1]]


def test_a_missing_blob_in_a_complete_repository_fails_the_audit(git_lab) -> None:
    repo = git_lab
    _seed(repo)
    bad = _violate(repo)
    _lose(repo, bad, "beta.md")

    found = _unread(tier2_findings(repo))

    assert found and all(severity == "BLOCKER" for severity, _ in found), found
    assert "beta.md" in found[0][1]


def test_a_missing_blob_in_a_partial_clone_stays_a_warning(git_lab) -> None:
    repo = git_lab
    _seed(repo)
    bad = _violate(repo)
    _git(repo, "config", "remote.origin.url", str(repo))
    _git(repo, "config", "remote.origin.promisor", "true")
    _lose(repo, bad, "beta.md")

    found = _unread(tier2_findings(repo))

    assert found and all(severity == "WARN" for severity, _ in found), found


def test_a_missing_blob_in_a_shallow_clone_stays_a_warning(git_lab) -> None:
    repo = git_lab
    _seed(repo)
    (repo / "beta.md").write_bytes(_mem(rev=1).encode())
    edit = _commit(repo, "edit")
    bad = _violate(repo)
    # The same state a depth-2 clone leaves: `edit` is the oldest commit held.
    (repo / ".git" / "shallow").write_text(edit + "\n")
    _lose(repo, bad, "beta.md")

    found = _unread(tier2_findings(repo))

    assert found and all(severity == "WARN" for severity, _ in found), found


def test_a_git_log_that_fails_part_way_fails_the_audit(git_lab) -> None:
    repo = git_lab
    first = _seed(repo)
    blob = _git(repo, "rev-parse", f"{first}:beta.md")
    raw = _git(repo, "cat-file", "commit", "HEAD")
    head, message = raw.split("\n\n", 1)
    tree_line, rest = head.split("\n", 1)
    bad = _git(repo, "hash-object", "-t", "commit", "-w", "--literally", "--stdin",
               stdin=(f"{tree_line}\nparent {blob}\n{rest}\n\n{message}\n").encode())
    _point_head_at(repo, bad)

    found = tier2_findings(repo)

    assert any("git log" in m for m in _messages(found, "BLOCKER")), found


@pytest.mark.parametrize("damage", ["config", "head"])
def test_a_git_folder_git_cannot_use_fails_the_audit(git_lab, damage) -> None:
    repo = git_lab
    _seed(repo)
    _violate(repo)
    if damage == "config":
        (repo / ".git" / "config").write_text("[core\n")
    else:
        (repo / ".git" / "HEAD").write_text("not a ref\n")

    found = tier2_findings(repo)

    assert any("cannot use the repository" in m for m in _messages(found, "BLOCKER")), found


def test_a_folder_with_no_repository_still_only_warns(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    store = tmp_path / "plain"
    store.mkdir()

    found = tier2_findings(store)

    assert _messages(found, "BLOCKER") == []
    assert any("no git toplevel" in m for m in _messages(found, "WARN"))


def test_dubious_ownership_says_what_to_do(monkeypatch, tmp_path) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(audit, "_find_git", lambda target: ("/usr/bin/git", ""))

    class Done:
        returncode = 128
        stdout = b""
        stderr = b"fatal: detected dubious ownership in repository at '/x'\n"

    monkeypatch.setattr(audit.subprocess, "run", lambda *a, **k: Done())

    found = tier2_findings(tmp_path)

    blockers = _messages(found, "BLOCKER")
    assert blockers and "safe.directory" in blockers[0] and "owner" in blockers[0], found


def test_the_export_gate_refuses_on_a_missing_blob(git_lab) -> None:
    repo = git_lab
    _seed(repo)
    bad = _violate(repo)
    _lose(repo, bad, "beta.md")

    assert label_audit(repo).unevaluated


# --- F6, F7: a tree that lists a name twice or out of order --------------------


def _tree_commit(repo: Path, entries: list[tuple[str, bytes, str]], parent: str) -> str:
    tree = _raw_tree(repo, entries)
    commit = _raw_commit(repo, tree, [parent], "tidy")
    _point_head_at(repo, commit)
    return commit


def test_a_tree_that_lists_a_name_twice_is_a_blocker_naming_commit_and_path(git_lab) -> None:
    repo = git_lab
    first = _seed(repo)
    active = _git(repo, "rev-parse", f"{first}:beta.md")
    superseded = _blob(repo, _mem("superseded").encode())
    commit = _tree_commit(
        repo, [("100644", b"beta.md", active), ("100644", b"beta.md", superseded)], first
    )

    found = _messages(tier2_findings(repo), "BLOCKER")

    assert any(commit[:8] in m and "beta.md" in m and "twice or out of order" in m for m in found), found


def test_a_tree_that_lists_names_out_of_order_is_a_blocker(git_lab) -> None:
    repo = git_lab
    first = _seed(repo)
    beta = _git(repo, "rev-parse", f"{first}:beta.md")
    other = _blob(repo, b"x\n")
    commit = _tree_commit(repo, [("100644", b"zz.txt", other), ("100644", b"beta.md", beta)], first)

    found = _messages(tier2_findings(repo), "BLOCKER")

    assert any(commit[:8] in m and "twice or out of order" in m for m in found), found


def test_a_malformed_tree_is_a_blocker_even_in_a_shallow_clone(git_lab, tmp_path) -> None:
    repo = git_lab
    first = _seed(repo)
    beta = _git(repo, "rev-parse", f"{first}:beta.md")
    other = _blob(repo, b"x\n")
    _tree_commit(repo, [("100644", b"zz.txt", other), ("100644", b"beta.md", beta)], first)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--no-local", "--depth", "2", repo.as_uri(), str(clone)], check=True)

    found = _messages(tier2_findings(clone), "BLOCKER")

    assert any("twice or out of order" in m for m in found), found


def test_a_wellformed_tree_with_folders_is_not_reported(git_lab) -> None:
    repo = git_lab
    _seed(repo, "a/b.md")
    (repo / "a.md").write_bytes(_mem().encode())
    (repo / "a-b").mkdir()
    (repo / "a-b" / "c.md").write_bytes(_mem().encode())
    _commit(repo, "more")

    assert not any("twice or out of order" in m for m in _messages(tier2_findings(repo), "BLOCKER"))


# --- an unreadable link --------------------------------------------------------


def test_an_unreadable_link_blob_is_reported_like_an_unreadable_file(git_lab) -> None:
    repo = git_lab
    _seed(repo)
    link = _blob(repo, b"beta.md")
    tree = _raw_tree(repo, [
        ("100644", b"beta.md", _git(repo, "rev-parse", "HEAD:beta.md")),
        ("120000", b"link.md", link),
    ])
    commit = _raw_commit(repo, tree, [_git(repo, "rev-parse", "HEAD")], "add a link")
    _point_head_at(repo, commit)
    loose = repo / ".git" / "objects" / link[:2] / link[2:]
    loose.chmod(0o600)
    loose.unlink()
    (repo / "beta.md").write_bytes(_mem("superseded").encode())
    _git(repo, "add", "beta.md")
    # The next commit judges a change while the link below it cannot be read.
    _git(repo, "commit", "-q", "-m", "tidy")

    found = tier2_findings(repo)

    assert any("link.md" in m and "could not read" in m for m in _messages(found, "BLOCKER")), found


# --- F4 and the Windows file system codec -----------------------------------------


def test_git_path_bytes_round_trip_whatever_the_file_system_codec() -> None:
    raw = b"be\xfftta.md"

    text = git_text(raw)

    assert git_bytes(text) == raw
    assert git_text("plain.md".encode()) == "plain.md"
    # What Windows' own decoder does with the same bytes: it raises.
    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8", "surrogatepass")


def test_a_violation_on_a_non_utf8_name_is_reported_where_the_codec_is_strict(
    git_lab, monkeypatch
) -> None:
    repo = git_lab
    name = b"be\xfftta.md"
    blob = _blob(repo, _mem().encode())
    tree = _raw_tree(repo, [("100644", name, blob)])
    first = _raw_commit(repo, tree, [], "seed")
    bad_blob = _blob(repo, _mem("superseded").encode())
    second = _raw_commit(repo, _raw_tree(repo, [("100644", name, bad_blob)]), [first], "tidy")
    _point_head_at(repo, second)
    # Windows decodes file names with surrogatepass, which cannot decode a lone 0xff.
    monkeypatch.setattr(os, "fsdecode", lambda b: b.decode("utf-8", "surrogatepass") if isinstance(b, bytes) else b)

    found = _messages(tier2_findings(repo), "BLOCKER")

    assert any("superseded" in m for m in found), found


def test_a_non_utf8_name_prints_escaped_in_text_and_json(git_lab, capsys) -> None:
    from memforge.cli.audit import main

    repo = git_lab
    name = b"be\xfftta.md"
    blob = _blob(repo, _mem().encode())
    first = _raw_commit(repo, _raw_tree(repo, [("100644", name, blob)]), [], "seed")
    bad_blob = _blob(repo, _mem("superseded").encode())
    second = _raw_commit(repo, _raw_tree(repo, [("100644", name, bad_blob)]), [first], "tidy")
    _point_head_at(repo, second)

    for extra in ([], ["--json"]):
        rc = main(["--strict", "--path", str(repo), *extra])
        out = capsys.readouterr().out
        assert rc == 1
        assert "be\\xfftta.md" in out, out


# --- the size limit -------------------------------------------------------------


def test_the_reader_does_not_read_a_blob_over_the_limit_and_goes_on(git_lab) -> None:
    repo = git_lab
    big = _blob(repo, b"x" * 5000)
    small = _blob(repo, b"y" * 10)
    reader = GitBatchReader(["git", "-C", str(repo), "cat-file", "--batch"], git_env())
    try:
        with pytest.raises(ObjectTooLarge) as caught:
            reader.request(big.encode(), max_blob=1000)
        assert caught.value.size == 5000
        got = reader.request(small.encode(), max_blob=1000)
        assert got is not None and got[2] == b"y" * 10
    finally:
        reader.close()


def test_a_memory_over_the_size_limit_in_history_is_the_unreadable_case(git_lab, monkeypatch) -> None:
    repo = git_lab
    _seed(repo)
    (repo / "beta.md").write_bytes(_mem("superseded").encode() + b"pad " * 600)
    _commit(repo, "tidy")
    monkeypatch.setattr(audit, "MAX_BLOB_BYTES", 2000)

    found = _messages(tier2_findings(repo), "BLOCKER")

    assert any("beta.md" in m and "larger than 2000 bytes" in m for m in found), found


def test_the_default_limit_is_sixteen_mebibytes() -> None:
    assert _git_batch.MAX_BLOB_BYTES == 16 * 1024 * 1024


# --- the comparison of deleted and added memories ---------------------------------


def test_two_long_bodies_of_one_repeated_character_are_compared_in_bounded_time() -> None:
    old = "a" * 12000
    new = "a" * 11990 + "b" * 10
    started = time.monotonic()

    assert audit._similar(old, new, audit._seed_index(new)) is True

    assert time.monotonic() - started < 2.0


def test_an_identical_copy_is_found_without_the_search(monkeypatch) -> None:
    grave = audit._Graveyard()
    state = (2, None, False)
    body = "word " * 40
    grave.add(body, state)
    monkeypatch.setattr(audit, "_similar", lambda *a, **k: pytest.fail("searched"))

    assert grave.take(body) == [state]


def test_texts_that_share_too_few_characters_are_ruled_out_without_the_search(monkeypatch) -> None:
    grave = audit._Graveyard()
    grave.add("a" * 100, (2, None, False))
    monkeypatch.setattr(audit, "_similar", lambda *a, **k: pytest.fail("searched"))

    assert grave.take("b" * 100) == []


def test_a_copy_with_a_few_edits_is_still_found() -> None:
    grave = audit._Graveyard()
    state = (2, None, False)
    body = "The rule is to prefer small reversible steps. " * 20
    grave.add(body, state)

    assert grave.take(body.replace("small", "tiny", 3)) == [state]


# --- the knobs that change what git prints ---------------------------------------


@pytest.mark.parametrize(
    "key, value",
    [
        ("log.follow", "true"),
        ("log.mailmap", "true"),
        ("i18n.logOutputEncoding", "UTF-16"),
        ("log.showRoot", "false"),
        ("color.ui", "always"),
        ("color.diff", "always"),
        ("diff.renames", "copies"),
        ("diff.renameLimit", "1"),
    ],
)
def test_config_that_changes_what_git_prints_does_not_hide_a_violation(git_lab, key, value) -> None:
    repo = git_lab
    _seed(repo)
    _violate(repo)
    _git(repo, "config", key, value)

    found = _messages(tier2_findings(repo), "BLOCKER")

    assert any("superseded" in m for m in found), found


# --- a shallow clone of a clean store ------------------------------------------


def test_a_shallow_clone_of_a_clean_store_gives_no_blocker_at_the_boundary(git_lab, tmp_path) -> None:
    repo = git_lab
    _seed(repo)
    (repo / ".memforge").mkdir()
    (repo / ".memforge" / "config.yaml").write_text("spec_version: 2\n")
    _commit(repo, "memforge: config")
    (repo / "gamma.md").write_bytes(
        memory_text("Gamma", "mem-gamma-003", "Gamma rule", "Use gamma.").encode()
    )
    _commit(repo, "add gamma")
    assert _messages(tier2_findings(repo), "BLOCKER") == []
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--depth", "1", repo.as_uri(), str(clone)], check=True)

    found = tier2_findings(clone)

    assert _messages(found, "BLOCKER") == []
    assert any("shallow clone" in m for m in _messages(found, "WARN"))


def test_a_shallow_clone_still_judges_the_commits_it_holds_above_the_boundary(git_lab, tmp_path) -> None:
    repo = git_lab
    _seed(repo)
    (repo / "x.md").write_bytes(b"x\n")
    _commit(repo, "x")
    _violate(repo)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--depth", "2", repo.as_uri(), str(clone)], check=True)

    assert any("superseded" in m for m in _messages(tier2_findings(clone), "BLOCKER"))


def test_a_head_whose_commit_is_missing_is_a_blocker_not_an_empty_history(git_lab) -> None:
    repo = git_lab
    head = _seed(repo)
    _git(repo, "config", "gc.auto", "0")
    loose = repo / ".git" / "objects" / head[:2] / head[2:]
    loose.chmod(0o600)
    loose.unlink()

    found = tier2_findings(repo)

    assert any("git log" in m for m in _messages(found, "BLOCKER")), found


def test_a_repository_with_no_commit_yet_has_nothing_to_judge(git_lab) -> None:
    found = tier2_findings(git_lab)

    assert _messages(found, "BLOCKER") == []


def test_a_shallow_clone_whose_boundary_list_is_unreadable_still_skips_the_boundary(
    git_lab, tmp_path, monkeypatch
) -> None:
    repo = git_lab
    _seed(repo)
    (repo / ".memforge").mkdir()
    (repo / ".memforge" / "config.yaml").write_text("spec_version: 2\n")
    _commit(repo, "memforge: config")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--depth", "1", repo.as_uri(), str(clone)], check=True)
    monkeypatch.setattr(audit, "_shallow_boundary", lambda repo_: None)

    assert _messages(tier2_findings(clone), "BLOCKER") == []
