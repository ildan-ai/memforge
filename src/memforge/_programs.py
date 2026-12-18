"""Find the programs memforge starts without trusting the folder it works on.

The tools run from inside memory stores, where anyone who can commit can place
an executable named `git` or `detect-secrets`. Each program is looked up here
and started by the absolute path this returns, never by a bare name.
"""

from __future__ import annotations

import os
import subprocess
import sys
import sysconfig
from pathlib import Path


class ProgramInFolder(Exception):
    """A program resolves inside a folder the tool works on."""

    def __init__(self, name: str, path: str, folder: Path) -> None:
        super().__init__(f"{name} resolves to {path}, inside {folder}")
        self.name = name
        self.path = path
        self.folder = folder


def program_in(folder: str, name: str) -> str | None:
    """The path of the program `name` in `folder` alone, or None.

    On Windows a name without one of the PATHEXT extensions is tried with each
    of them, so `git` finds `git.exe`. `shutil.which` is not used: before
    Python 3.12 it skips PATHEXT for a name with a folder part, and given a
    search path instead it looks in the current folder first.
    """
    path = os.path.join(folder, name)
    candidates = [path]
    if os.name == "nt":
        extensions = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if e]
        if not any(name.lower().endswith(e.lower()) for e in extensions):
            candidates = [path + e for e in extensions]
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


# Programs that memforge's own extras install into the Python environment it runs
# from. They are looked up in that environment's scripts folder before PATH: a
# pipx install or an environment that is not activated leaves them off PATH, and
# the scripts folder holds the version installed with memforge.
ENVIRONMENT_PROGRAMS = ("detect-secrets",)


def own_scripts_folder() -> str | None:
    """The absolute scripts folder of the Python environment memforge runs
    from, or None when the interpreter reports none or a relative one."""
    folder = sysconfig.get_path("scripts")
    if folder and os.path.isabs(folder):
        return folder
    return None


def find_program(name: str) -> str | None:
    """The absolute path of `name`, or None.

    A name in ENVIRONMENT_PROGRAMS is looked for first in the scripts folder of
    the Python environment memforge runs from, by absolute path. Every name is
    then looked for in the absolute PATH entries only. A `.`, empty or relative
    PATH entry, and the current folder that Windows searches first, would each
    find a program committed to the store the tool runs in.
    """
    if name in ENVIRONMENT_PROGRAMS:
        scripts = own_scripts_folder()
        if scripts is not None:
            found = program_in(scripts, name)
            if found is not None:
                return os.path.abspath(found)
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if os.path.isabs(entry):
            found = program_in(entry, name)
            if found is not None:
                return os.path.abspath(found)
    return None


def repository_top(folder: Path) -> Path | None:
    """The nearest folder at or above the real path of `folder` that holds a
    `.git` entry, else None.

    A filesystem walk, not a git subprocess: the git that would answer is the
    program being checked.
    """
    real = Path(os.path.realpath(folder))
    for candidate in (real, *real.parents):
        if os.path.lexists(candidate / ".git"):
            return candidate
    return None


def _is_inside(parents: "list[Path] | tuple[Path, ...]", folder: Path) -> bool:
    """True when `folder` is one of `parents`, compared by identity."""
    try:
        target = os.stat(folder)
    except OSError:
        return False
    for parent in parents:
        try:
            if os.path.samestat(os.stat(parent), target):
                return True
        except OSError:
            continue
    return False


def refuse_inside(name: str, path: str, *folders: Path) -> None:
    """Raise ProgramInFolder when `path` lies inside one of `folders`, or
    inside the repository that holds one: anyone who can commit there could
    have replaced it, and git acts on that whole repository.

    Three views of the location are checked: the real path of the program,
    the real path of the folder that holds it (the link itself left
    unresolved), and the path as written. So a link that points out of a
    folder, a path that passes through a linked folder, and a linked folder
    inside the store that points elsewhere do not hide where the program sits.

    The repository check passes over a program in the scripts folder of the
    Python environment memforge runs from (a project's own virtual
    environment, inside the project repository): whoever can write there can
    already change memforge's own code. It does not pass over a name in
    ENVIRONMENT_PROGRAMS: detect-secrets is the check that stops a leak, so a
    copy inside the repository is refused. A program inside one of `folders`
    themselves is refused wherever it lies.

    Folders are compared by identity, not by spelling, so a case variant or a
    linked path to the same folder is caught too.
    """
    real_parents = Path(os.path.realpath(path)).parents
    folder_of_path = Path(os.path.realpath(os.path.dirname(os.path.abspath(path))))
    folder_parents = (folder_of_path, *folder_of_path.parents)
    literal_parents = Path(os.path.abspath(path)).parents
    scripts = Path(sys.prefix) / ("Scripts" if os.name == "nt" else "bin")
    own_environment = _is_inside(real_parents, scripts) and name not in ENVIRONMENT_PROGRAMS
    for folder in folders:
        for parents in (real_parents, folder_parents, literal_parents):
            if _is_inside(parents, folder):
                raise ProgramInFolder(name, path, folder)
        top = repository_top(folder)
        if top is not None and not own_environment:
            for parents in (real_parents, folder_parents, literal_parents):
                if _is_inside(parents, top):
                    raise ProgramInFolder(name, path, top)


# The variables `git rev-parse --local-env-vars` lists: each one points git at
# a repository, index, object store or config other than the one in `-C`. A
# tool started from inside a git hook inherits several of them, and git would
# then read or write that other repository while the tool reports on this one.
GIT_LOCAL_ENV_VARS = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT", "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE", "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX",
    "GIT_SHALLOW_FILE", "GIT_COMMON_DIR",
)


# Settings a repository's own config could use to start a program, or to change
# what a git command prints, when MemForge reads it. They are passed through
# GIT_CONFIG_COUNT, which outranks every config file. A signature check names
# a program (`gpg.*program`, run by `log.showSignature` on a history that holds
# a signature header, or by `merge.verifySignatures`); `core.fsmonitor` is run
# by any command that reads the index. The rest keep the output the walks parse
# the same whatever the config says: `log.showRoot` lists a root commit's files,
# `log.follow` and `log.mailmap` change what `git log` selects and prints,
# `i18n.logOutputEncoding` re-encodes a subject, and `color.*` would put escape
# codes into a listing. MemForge's own signature checks (`memforge sync`) run in
# a config-free directory and name their own programs.
_DISABLED_PROGRAM = os.devnull
# The pins that name or start a signing program. A command that creates a
# commit leaves them to the user's own configuration, as `git commit` does: in
# a store whose readers verify signatures every writer signs.
SIGNING_PINS = frozenset({
    "commit.gpgSign", "gpg.program", "gpg.openpgp.program", "gpg.x509.program", "gpg.ssh.program",
    "gpg.ssh.defaultKeyCommand",
})
# The keys of SIGNING_PINS that name a program or a command, with what git runs
# when no config sets them (an empty default key command runs nothing).
# `gpg.openpgp.program` falls back to `gpg.program`. A commit that is signed
# takes these from the user's own config only: never from the repository's.
_SIGNING_PROGRAMS: tuple[tuple[str, str], ...] = (
    ("gpg.program", "gpg"),
    ("gpg.openpgp.program", ""),
    ("gpg.x509.program", "gpgsm"),
    ("gpg.ssh.program", "ssh-keygen"),
    ("gpg.ssh.defaultKeyCommand", ""),
)
GIT_CONFIG_PINS: tuple[tuple[str, str], ...] = (
    ("core.fsmonitor", "false"),
    ("log.showSignature", "false"),
    ("merge.verifySignatures", "false"),
    ("commit.gpgSign", "false"),
    ("gpg.program", _DISABLED_PROGRAM),
    ("gpg.openpgp.program", _DISABLED_PROGRAM),
    ("gpg.x509.program", _DISABLED_PROGRAM),
    ("gpg.ssh.program", _DISABLED_PROGRAM),
    ("gpg.ssh.defaultKeyCommand", _DISABLED_PROGRAM),
    ("log.showRoot", "true"),
    ("log.follow", "false"),
    ("log.mailmap", "false"),
    ("i18n.logOutputEncoding", "UTF-8"),
    ("color.ui", "false"),
    ("color.diff", "false"),
)

# A protocol name no transport has. With it every transport is refused, so a
# fetch that git starts on its own for an object a partial clone lacks (a lazy
# fetch) cannot reach the remote program the repository's config names. Git
# 2.44 and later also honor GIT_NO_LAZY_FETCH; this stops older ones too.
_NO_PROTOCOL = "memforge-no-transport"


# Config scopes whose values a commit MemForge makes may take a signing program
# from. `local` and `worktree` (and a file the repository includes, which git
# files under `local`) are the repository's own, and are never trusted.
_TRUSTED_SCOPES = frozenset({b"system", b"global", b"command"})

# Variables that say which repository or config file git reads. The command
# scope variables (GIT_CONFIG_PARAMETERS, GIT_CONFIG_COUNT and its KEY and VALUE
# pairs) are the user's own and stay, so the lookup sees what the commit would.
_REPOSITORY_ENV_VARS = frozenset(GIT_LOCAL_ENV_VARS) - {"GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"} | {"GIT_CONFIG"}


def _config_entries(
    git: str, repo: os.PathLike[str] | str, env: dict[str, str]
) -> list[tuple[bytes, str, str]] | None:
    """Every config value git sees for `repo`, in git's order (later wins), as
    (scope, lower-cased section and name with the subsection kept, value). None
    when git cannot list it: a git before 2.26 has no `--show-scope`.

    One `git config --list --show-scope` run, with `-C repo`, gives each value
    with the scope it came from and keeps a global `includeIf` (gitdir:,
    onbranch:) that matches the repository. GIT_DIR and the other
    repository-local variables are dropped, as for the commit;
    GIT_CONFIG_GLOBAL, GIT_CONFIG_SYSTEM, GIT_CONFIG_NOSYSTEM and HOME are
    honored as git honors them."""
    quiet = {k: v for k, v in env.items() if k not in _REPOSITORY_ENV_VARS}
    try:
        proc = subprocess.run(
            [git, "-C", os.fspath(repo), "config", "--includes", "--show-scope", "--list", "-z"],
            capture_output=True, check=False, env=quiet, stdin=subprocess.DEVNULL,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    records = proc.stdout.split(b"\0")
    # Records come in pairs: the scope, then `key\nvalue` (a key with no value
    # has no newline).
    entries = []
    for scope, entry in zip(records[0::2], records[1::2]):
        key, sep, value = entry.partition(b"\n")
        if sep:
            entries.append((scope, os.fsdecode(key), os.fsdecode(value)))
    return entries


def _variable(key: str) -> str:
    """The key with its section and variable name lower-cased, as git compares
    them; the subsection between them keeps its case."""
    head, dot, tail = key.partition(".")
    if "." in tail:
        sub, _, name = tail.rpartition(".")
        return f"{head.lower()}.{sub}.{name.lower()}"
    return key.lower()


def trusted_signing_pins(
    git: str, repo: os.PathLike[str] | str, env: dict[str, str]
) -> list[tuple[str, str]]:
    """The signing programs a commit MemForge makes may run, as pins: each
    value is the last one set in the system config, the global config or the
    command scope (`git -c`, GIT_CONFIG_PARAMETERS, GIT_CONFIG_COUNT), else
    git's own default. The repository's config, a file it includes, and the
    worktree config are never trusted, so a store that names a program there
    starts nothing. Whether a commit is signed, and with which key, stays as
    the user set it up. A git without `--show-scope` fails the lookup, and
    every program then falls back to git's default (`_config_entries`)."""
    found: dict[str, str] = {}
    wanted = {key.lower(): key for key, _ in _SIGNING_PROGRAMS}
    for scope, key, value in _config_entries(git, repo, env) or []:
        name = wanted.get(key.lower())
        if name is not None and scope in _TRUSTED_SCOPES:
            found[name] = value
    pins = []
    for key, default in _SIGNING_PROGRAMS:
        if key == "gpg.openpgp.program":
            default = found.get("gpg.program", "gpg")
        pins.append((key, found.get(key, default)))
    return pins


# What a fetch may start. Every protocol that can run a program (`ext`, `fd`)
# is left out; git applies this list over any `protocol.*.allow` setting.
_FETCH_PROTOCOLS = "https:http:ssh:git:file"


def _quoted(path: str) -> str:
    if os.name == "nt":
        return '"' + path.replace('"', '') + '"'
    import shlex

    return shlex.quote(path)


class FetchConfigError(Exception):
    """A fetch cannot be made safely with the config git reports. `reason` is
    a short code for the operator; `detail` says what to change."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def trusted_fetch_setup(
    git: str, repo: os.PathLike[str] | str, env: dict[str, str], remote: str | None = None
) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """The pins and environment variables for a `git fetch` in `repo`, so that
    nothing the repository's own config says starts a program.

    Each setting that names a program takes its value from the system config,
    the global config or the command scope, never from the repository (see
    `trusted_signing_pins`):
      core.sshCommand  (via GIT_SSH_COMMAND, which git reads first; GIT_SSH or
                        `ssh` when the user set neither)
      ssh.variant      (else "auto")
      http.proxy, every `http.<url>.proxy` and the `remote.<name>.proxy` of the
                        remote being fetched, when the repository sets them: the user's last value for that
                        key; else empty when the user uses no proxy at all
                        (none of those keys, no http_proxy, https_proxy or
                        all_proxy); else the fetch stops with `proxy_unsupported`
      core.gitProxy    (only when the repository sets one: then the user's
                        single value without a host condition via
                        GIT_PROXY_COMMAND, none when the user has none, and
                        otherwise the fetch stops with `proxy_command_unsupported`)
      core.askPass     (via GIT_ASKPASS, only when the repository sets one: the
                        user's value, else their SSH_ASKPASS, else empty)
      credential.helper and every `credential.<url>.helper`: one reset of the
                        list, then the user's own entries in their order
      core.alternateRefsCommand (only when the repository sets one: the user's
                        value, else empty; run while a fetch negotiates, if the
                        repository has alternates)
      core.hooksPath   (fixed to a folder with no hooks: a fetch runs the
                        reference-transaction hook and auto maintenance)
    The protocols a fetch may use are limited to `_FETCH_PROTOCOLS`.
    A git without `--show-scope` (before 2.26) fails the lookup; the fetch then
    stops with `git_too_old` instead of running without the user's settings."""
    listed = _config_entries(git, repo, env)
    if listed is None:
        raise FetchConfigError(
            "git_too_old",
            "memforge sync needs git 2.26 or newer to tell your own git config from the "
            "repository's (git config --show-scope); upgrade git",
        )
    entries = listed
    trusted = [(k, v) for scope, k, v in entries if scope in _TRUSTED_SCOPES]

    def last(name: str) -> str | None:
        found = None
        for key, value in trusted:
            if key.lower() == name:
                found = value
        return found

    def sets_in_repository(name: str) -> bool:
        return any(scope not in _TRUSTED_SCOPES and key.lower() == name for scope, key, _v in entries)

    pins: list[tuple[str, str]] = [
        ("core.hooksPath", _DISABLED_PROGRAM),
        ("ssh.variant", last("ssh.variant") or "auto"),
    ]
    # Run while a fetch negotiates, when the repository has alternates. Pinned
    # only when the repository sets it: an empty value would make git run an
    # empty shell command for every store that has alternates.
    if sets_in_repository("core.alternaterefscommand"):
        pins.append(("core.alternateRefsCommand", last("core.alternaterefscommand") or ""))
    updates: dict[str, str] = {"GIT_ALLOW_PROTOCOL": _FETCH_PROTOCOLS}

    if "GIT_SSH_COMMAND" not in env:
        command = last("core.sshcommand")
        if command is None and env.get("GIT_SSH"):
            command = _quoted(env["GIT_SSH"])
        updates["GIT_SSH_COMMAND"] = command if command is not None else (find_program("ssh") or "ssh")
    if sets_in_repository("core.gitproxy") and "GIT_PROXY_COMMAND" not in env:
        # A value can carry a host condition ("cmd for host"), and git picks
        # among several by host, so a value cannot be pinned over the
        # repository's. One plain user value goes in the environment, which git
        # reads first; with none, the repository's is overridden by nothing.
        mine = [v for k, v in trusted if k.lower() == "core.gitproxy"]
        if len(mine) > 1 or (mine and " for " in mine[0]):
            raise FetchConfigError(
                "proxy_command_unsupported",
                "the repository sets core.gitProxy and yours has a host condition or several "
                "values; remove the repository's core.gitProxy or set GIT_PROXY_COMMAND",
            )
        updates["GIT_PROXY_COMMAND"] = mine[0] if mine else ""
    # Only when the repository names one: an empty GIT_ASKPASS would also stop
    # git from falling back to SSH_ASKPASS, which the user may rely on.
    # git asks GIT_ASKPASS, then core.askPass, then SSH_ASKPASS, so the user's
    # own choice is the first of those that they set.
    if "GIT_ASKPASS" not in env and sets_in_repository("core.askpass"):
        updates["GIT_ASKPASS"] = last("core.askpass") or env.get("SSH_ASKPASS") or ""

    # Credential helpers: git keeps one list for `credential.helper` and every
    # `credential.<url>.helper`, in config order, and an empty value on any of
    # them clears it. One reset, which the command scope places after every
    # file, clears what the repository added; then the user's own entries (empty
    # ones too) follow in their original order, so a chain of several keys runs
    # as it does without MemForge.
    pins.append(("credential.helper", ""))
    pins += [(k, v) for k, v in trusted if _is_helper_key(k)]

    # Proxies. A proxy key the repository sets would outrank the user's broader
    # setting or the proxy in the environment, so each one is pinned to what the
    # user has: their own value for that key, else empty when the user uses no
    # proxy at all. A user proxy under another key cannot be reproduced by a
    # pin, so the fetch stops.
    # A `remote.<name>.proxy` only applies to the remote being fetched, which
    # `remote` names; with no remote given, every one counts.
    def relevant(key: str) -> bool:
        if not _is_proxy_key(key):
            return False
        variable = _variable(key)
        if remote is None or not variable.startswith("remote."):
            return True
        return variable[len("remote."):-len(".proxy")] == remote

    proxy_keys: dict[str, None] = {}
    for scope, key, _value in entries:
        if scope not in _TRUSTED_SCOPES and relevant(key):
            proxy_keys.setdefault(key, None)
    if proxy_keys:
        # An empty value of the user's own means no proxy for that key.
        user_uses_proxy = any(v and relevant(k) for k, v in trusted) or any(
            env.get(name) or env.get(name.upper()) for name in ("http_proxy", "https_proxy", "all_proxy")
        )
        for key in proxy_keys:
            mine = [v for k, v in trusted if _variable(k) == _variable(key)]
            if mine:
                pins.append((key, mine[-1]))
            elif user_uses_proxy:
                raise FetchConfigError(
                    "proxy_unsupported",
                    f"the repository sets {key} and you use a proxy under another setting; "
                    f"remove the repository's {key}, or set the same key in your own git config",
                )
            else:
                pins.append((key, ""))
    return pins, updates


def _is_helper_key(key: str) -> bool:
    variable = _variable(key)
    return variable == "credential.helper" or (
        variable.startswith("credential.") and variable.endswith(".helper")
    )


def _is_proxy_key(key: str) -> bool:
    """`http.proxy`, `http.<url>.proxy` and `remote.<name>.proxy`."""
    variable = _variable(key)
    return variable == "http.proxy" or (
        variable.endswith(".proxy") and variable.startswith(("http.", "remote."))
    )


def pin_git_env(
    env: dict[str, str], *, network: bool = False, signing_git: str | None = None,
    signing_repo: os.PathLike[str] | str | None = None, command_env: dict[str, str] | None = None,
    fetch_repo: os.PathLike[str] | str | None = None, fetch_git: str | None = None,
    fetch_remote: str | None = None,
) -> dict[str, str]:
    """`env` with the pins above added after any config the caller's own
    environment already passes, so a hook's variables still reach git while
    the pins win. `network=True` leaves transports allowed, for the one
    command that fetches from the remote on purpose. `signing_git` is the git
    program of a command that creates a commit: `commit.gpgSign` is left as the
    user has it, and each signing program is pinned to what the user's own
    config says (`trusted_signing_pins`)."""
    pins = list(GIT_CONFIG_PINS)
    if signing_git is not None:
        if signing_repo is None:
            raise ValueError("signing_git needs signing_repo")
        pins = [pin for pin in pins if pin[0] not in SIGNING_PINS]
        pins += trusted_signing_pins(signing_git, signing_repo, command_env if command_env is not None else env)
    env = dict(env)
    fetch_env: dict[str, str] = {}
    if network and fetch_git is not None and fetch_repo is not None:
        fetch_pins, fetch_env = trusted_fetch_setup(
            fetch_git, fetch_repo, command_env if command_env is not None else env, fetch_remote
        )
        pins += fetch_pins
    try:
        held = max(0, int(env.get("GIT_CONFIG_COUNT", "0")))
    except ValueError:
        held = 0
    for offset, (key, value) in enumerate(pins):
        env[f"GIT_CONFIG_KEY_{held + offset}"] = key
        env[f"GIT_CONFIG_VALUE_{held + offset}"] = value
    env["GIT_CONFIG_COUNT"] = str(held + len(pins))
    env["GIT_NO_LAZY_FETCH"] = "1"
    if not network:
        env["GIT_ALLOW_PROTOCOL"] = _NO_PROTOCOL
    else:
        env["GIT_ALLOW_PROTOCOL"] = _FETCH_PROTOCOLS
        env.update(fetch_env)
    return env


def git_env(
    *, network: bool = False, signing_git: str | None = None,
    signing_repo: os.PathLike[str] | str | None = None,
    fetch_git: str | None = None, fetch_repo: os.PathLike[str] | str | None = None,
    fetch_remote: str | None = None,
) -> dict[str, str]:
    """The caller's environment without the repository-local git variables,
    for a git command that must act on the repository it names with `-C`.

    The settings in `GIT_CONFIG_PINS` keep a repository's own config from
    starting a program or changing what a command prints (`core.fsmonitor`
    names a program git runs on any command that reads the index, and the
    store's own git config can set it), and no lazy fetch can leave the
    machine. `GIT_OPTIONAL_LOCKS=0` stops `git status` from refreshing and
    rewriting the index, so a read leaves the repository as it found it.
    `signing_git` and `signing_repo` are the git program and the repository of
    the call that creates a commit (see `SIGNING_PINS`). With `network=True`,
    `fetch_git` and `fetch_repo` name the git program and the repository of a
    fetch, and `fetch_remote` the remote it fetches from (the URL or name given
    to `git fetch`, so only that remote's proxy setting counts), whose program-naming settings then come from the user's own config
    only (`trusted_fetch_setup`)."""
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCAL_ENV_VARS}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return pin_git_env(env, network=network, signing_git=signing_git,
                        signing_repo=signing_repo, command_env=dict(os.environ),
                       fetch_git=fetch_git, fetch_repo=fetch_repo, fetch_remote=fetch_remote)


def find_program_outside(name: str, *folders: Path) -> str | None:
    """`find_program`, refused when the program lies inside one of `folders`."""
    path = find_program(name)
    if path is not None:
        refuse_inside(name, path, *folders)
    return path
