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


# Settings a repository's own config could use to start a program when MemForge
# reads it. They are passed through GIT_CONFIG_COUNT, which outranks every config
# file. A signature check names a program (`gpg.*program`, run by
# `log.showSignature` on a history that holds a signature header, or by
# `merge.verifySignatures`); `core.fsmonitor` is run by any command that reads
# the index. MemForge's own signature checks (`memforge sync`) run in a
# config-free directory and name their own programs.
_DISABLED_PROGRAM = os.devnull
# The pins that name or start a signing program. A command that creates a
# commit keeps the user's own signing setup, as `git commit` does: in a store
# whose readers verify signatures every writer signs. `commit.gpgSign` is left
# alone. The program names are not: they come only from the user's own config
# (see `_user_signing_programs`), because the repository's config could name any
# program there.
SIGNING_PINS = frozenset({
    "commit.gpgSign", "gpg.program", "gpg.openpgp.program", "gpg.x509.program", "gpg.ssh.program",
    "gpg.ssh.defaultKeyCommand",
})
GIT_CONFIG_PINS: tuple[tuple[str, str], ...] = (
    ("core.fsmonitor", "false"),
    ("log.showSignature", "false"),
    ("merge.verifySignatures", "false"),
    ("commit.gpgSign", "false"),
    ("gpg.program", _DISABLED_PROGRAM),
    ("gpg.openpgp.program", _DISABLED_PROGRAM),
    ("gpg.x509.program", _DISABLED_PROGRAM),
    ("gpg.ssh.program", _DISABLED_PROGRAM),
    ("gpg.ssh.defaultKeyCommand", ""),
)
# Where each signing program setting falls back to when the user's config does
# not set it: the key it defaults to, then git's own default program.
_PROGRAM_DEFAULTS: tuple[tuple[str, str | None, str], ...] = (
    ("gpg.program", None, "gpg"),
    ("gpg.openpgp.program", "gpg.program", "gpg"),
    ("gpg.x509.program", None, "gpgsm"),
    ("gpg.ssh.program", None, "ssh-keygen"),
)


# The scopes `git config --show-scope` names that the user, not the repository,
# controls: the system and global files and the command line (`git -c`, and the
# `GIT_CONFIG_*` variables).
_USER_SCOPES = frozenset({"system", "global", "command"})


class FetchRefused(Exception):
    """A fetch cannot run without trusting the repository's own config."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _normal_name(name: str) -> str:
    """git's name for a setting: the section and the variable in lower case, a
    subsection (a remote name, a URL) as written."""
    first, dot, rest = name.partition(".")
    middle, dot2, last = rest.rpartition(".")
    if not dot2:
        return f"{first.lower()}.{rest.lower()}" if dot else name.lower()
    return f"{first.lower()}.{middle}.{last.lower()}"


def _config_entries(
    git: str, repo: str | os.PathLike[str], *, strict: bool = False
) -> list[tuple[str, str, str]]:
    """Every setting git sees in `repo`, in git's order, as (scope, name, value).
    One call lists every scope, with the includes each holds, so
    `GIT_CONFIG_PARAMETERS` (`git -c`) and `GIT_CONFIG_COUNT` variables count and
    an `includeIf` in the user's config that tests the repository (`gitdir:`,
    `onbranch:`) matches, as it does for `git commit`. Names are as git prints
    them (see `_normal_name`). A git too old for `--show-scope` (before 2.26), or
    any failure, gives nothing, so every default applies; with `strict` it
    raises `FetchRefused` instead, for the caller that cannot go on without
    knowing the user's settings."""
    keep = ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
    read_env = {k: v for k, v in os.environ.items() if k not in GIT_LOCAL_ENV_VARS or k in keep}
    try:
        done = subprocess.run(
            [git, "-C", os.fspath(repo), "config", "--includes", "--show-scope", "--list", "-z"],
            capture_output=True, env=read_env, stdin=subprocess.DEVNULL, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if strict:
            raise FetchRefused("git_config_unreadable", f"git config --list did not run: {exc}") from None
        return []
    if done.returncode != 0:
        if strict:
            if done.returncode == 129 or b"show-scope" in done.stderr:
                raise FetchRefused("git_too_old", "memforge sync needs git 2.26 or later (git config --show-scope)")
            raise FetchRefused("git_config_unreadable", done.stderr.decode("utf-8", "replace").strip()[:200])
        return []
    fields = os.fsdecode(done.stdout).split("\0")
    entries = []
    # Each entry is two fields: the scope, then "name\nvalue".
    for scope, entry in zip(fields[0::2], fields[1::2]):
        name, _, value = entry.partition("\n")
        if name:
            entries.append((scope, _normal_name(name), value))
    return entries


def _user_entries(git: str, repo: str | os.PathLike[str]) -> list[tuple[str, str]]:
    """The (name, value) settings the user's own config gives, in order: the
    entries whose scope is system, global or command. Entries of the
    repository's own config, and of what it includes, are ignored."""
    return [(n, v) for scope, n, v in _config_entries(git, repo) if scope in _USER_SCOPES]


def _user_level_config(git: str, repo: str | os.PathLike[str]) -> dict[str, str]:
    """The last value of each setting the user's own config gives."""
    return dict(_user_entries(git, repo))


def _user_signing_programs(git: str, repo: str | os.PathLike[str]) -> list[tuple[str, str]]:
    """The signing program pins for a commit: each program setting at the value
    the user's own config gives it, or git's default when it gives none (for
    the default key command, none)."""
    user = _user_level_config(git, repo)
    pins: list[tuple[str, str]] = []
    for key, fallback_key, default in _PROGRAM_DEFAULTS:
        value = user.get(key.lower())
        if value is None and fallback_key is not None:
            value = user.get(fallback_key.lower())
        pins.append((key, value if value else default))
    pins.append(("gpg.ssh.defaultKeyCommand", user.get("gpg.ssh.defaultkeycommand", "")))
    return pins


# The transports a fetch may use. `ext` and the other helpers are left out, and
# the variable outranks `protocol.*.allow` in the repository's config.
_FETCH_PROTOCOLS = ("https", "http", "ssh", "git", "file")


_REPOSITORY_SCOPES = ("local", "worktree")


_PROXY_ENV = ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")


def _is_proxy_key(name: str) -> bool:
    """A setting that names a proxy for http: `http.proxy`, `http.<url>.proxy`
    or `remote.<name>.proxy`."""
    return name == "http.proxy" or (
        name.endswith(".proxy") and (name.startswith("http.") or name.startswith("remote."))
    )


def _fetch_pins(
    entries: list[tuple[str, str, str]], remote: str
) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """The settings of a fetch that start a program, ask one for a password or
    name a proxy, taken from the user's own config only (the system, global and
    command scopes of `entries`), else the value that means "none": the pins,
    and the variables for what a pin cannot override. A repository's config
    comes first and, for a setting git takes the first value of, wins over a
    pin, so the upload program is named on the command line
    (`memforge._sync_git.Store.fetch`) and `core.gitProxy` goes through the
    variable git reads before it. `credential.helper` is a list: an empty value
    resets it, and the user's own entries follow, empty ones included, in order.
    A setting that has no effect unless the repository sets it (the password and
    alternate refs programs, a proxy) is pinned only when the repository sets it,
    so the user's own fallbacks (`SSH_ASKPASS`, an environment proxy) stay in force.
    Raises `FetchRefused` when the repository sets `core.gitProxy` and the user's
    config does not give exactly one value to use in its place, or sets a proxy
    key that the user's own config does not set and the user has a proxy of their
    own, which an empty or copied value would override."""
    user_entries = [(n, v) for scope, n, v in entries if scope in _USER_SCOPES]
    user = dict(user_entries)
    repository = {n for scope, n, v in entries if scope in _REPOSITORY_SCOPES}
    pins: list[tuple[str, str]] = [
        ("core.sshCommand", user.get("core.sshcommand") or os.environ.get("GIT_SSH") or "ssh"),
        ("ssh.variant", user.get("ssh.variant", "auto")),
        ("core.hooksPath", user.get("core.hookspath") or _DISABLED_PROGRAM),
        ("gc.auto", "0"),
        ("maintenance.auto", "false"),
        ("credential.helper", ""),
    ]
    # An empty value is not "none" for these: an empty askpass stops git from
    # falling back to `SSH_ASKPASS`, so that variable is pinned in its place (git
    # reads `GIT_ASKPASS`, then `core.askPass`, then `SSH_ASKPASS`), and an empty
    # alternate refs command is run.
    if "core.askpass" in repository:
        pins.append(("core.askPass", user.get("core.askpass") or os.environ.get("SSH_ASKPASS", "")))
    if "core.alternaterefscommand" in repository:
        pins.append(("core.alternateRefsCommand", user.get("core.alternaterefscommand", "")))
    pins += [(n, v) for n, v in user_entries
             if n == "credential.helper" or (n.startswith("credential.") and n.endswith(".helper"))]
    # A proxy key the repository sets. A more specific key beats a broader one, so
    # an empty or copied value would override the proxy the user has chosen: it is
    # pinned to the user's own value for the same key, to "none" when the user
    # has no proxy at all, and otherwise the fetch stops. `remote.<name>.proxy` is
    # read for the remote being fetched only.
    mine_anywhere = any(v for n, v in user_entries if _is_proxy_key(n)) or any(os.environ.get(e) for e in _PROXY_ENV)
    named = [n for n in repository if _is_proxy_key(n) and (not n.startswith("remote.") or n == f"remote.{remote}.proxy")]
    for name in sorted(named):
        if name in user:
            pins.append((name, user[name]))
        elif not mine_anywhere:
            pins.append((name, ""))
        else:
            raise FetchRefused(
                "proxy_unsupported",
                f"the repository's own config sets {name} and you have a proxy of your own that it would "
                "override; remove the repository's proxy setting, or set the same key in your own git config",
            )
    variables: dict[str, str] = {}
    repository_proxy = any(scope in _REPOSITORY_SCOPES and n == "core.gitproxy" for scope, n, v in entries)
    if repository_proxy and "GIT_PROXY_COMMAND" not in os.environ:
        mine = [v for n, v in user_entries if n == "core.gitproxy"]
        if len(mine) == 1 and " for " not in mine[0]:
            variables["GIT_PROXY_COMMAND"] = mine[0]
        else:
            raise FetchRefused(
                "proxy_command_unsupported",
                "the repository's own config sets core.gitProxy; set exactly one core.gitProxy "
                "without a `for` condition in your own git config, or remove the repository's",
            )
    return pins, variables


def user_upload_pack(entries: list[tuple[str, str, str]], remote: str) -> str:
    """The program a fetch from `remote` runs on the other side: the user's own
    `remote.<name>.uploadpack`, else git's. Never the repository's."""
    key = f"remote.{remote}.uploadpack"
    found = [v for scope, n, v in entries if scope in _USER_SCOPES and n == key]
    return (found[-1] if found else "") or "git-upload-pack"


def repository_rewrites_url(entries: list[tuple[str, str, str]], remote: str) -> bool:
    """True when the repository's own config holds a `url.<base>.insteadOf` rule
    that would rewrite the URL of `remote`. A rule is a list entry a pin cannot
    remove, so a fetch that the repository could send elsewhere is refused."""
    urls = [v for s, n, v in entries if n == f"remote.{remote}.url"] or [remote]
    rules = [v for s, n, v in entries
             if s in _REPOSITORY_SCOPES and n.startswith("url.") and n.endswith(".insteadof")]
    return any(url.startswith(rule) for rule in rules if rule for url in urls)


# A protocol name no transport has. With it every transport is refused, so a
# fetch that git starts on its own for an object a partial clone lacks (a lazy
# fetch) cannot reach the remote program the repository's config names. Git
# 2.44 and later also honor GIT_NO_LAZY_FETCH; this stops older ones too.
_NO_PROTOCOL = "memforge-no-transport"


def pin_git_env(
    env: dict[str, str], *, network: bool = False, signing: bool = False,
    git: str | None = None, repo: str | os.PathLike[str] | None = None,
    fetch_entries: list[tuple[str, str, str]] | None = None, remote: str = "",
) -> dict[str, str]:
    """`env` with the pins above added after any config the caller's own
    environment already passes, so a hook's variables still reach git while
    the pins win. `network=True` allows the transports a fetch uses, for the
    command that fetches from the remote on purpose; with `fetch_entries` (the
    settings `_config_entries` read) and the `remote` name it also pins the fetch
    settings (`_fetch_pins`). `signing=True` is for a
    command that creates a commit: `commit.gpgSign` is left to the user, and
    each signing program is pinned to what the user's own config says, read
    with `git`: the program the caller has already checked is not inside the
    store, because no program is looked up here."""
    env = dict(env)
    if signing and (git is None or repo is None):
        raise ValueError("signing=True needs the git program the caller checked and the repository it commits in")
    pins = [pin for pin in GIT_CONFIG_PINS if not (signing and pin[0] in SIGNING_PINS)]
    if signing:
        pins += _user_signing_programs(git, repo)
    fetch_variables: dict[str, str] = {}
    if network and fetch_entries is not None:
        fetch_pin_list, fetch_variables = _fetch_pins(fetch_entries, remote)
        pins += fetch_pin_list
    try:
        held = max(0, int(env.get("GIT_CONFIG_COUNT", "0")))
    except ValueError:
        held = 0
    for offset, (key, value) in enumerate(pins):
        env[f"GIT_CONFIG_KEY_{held + offset}"] = key
        env[f"GIT_CONFIG_VALUE_{held + offset}"] = value
    env["GIT_CONFIG_COUNT"] = str(held + len(pins))
    env["GIT_NO_LAZY_FETCH"] = "1"
    env.update(fetch_variables)
    if network:
        allowed = _FETCH_PROTOCOLS
        if env.get("GIT_ALLOW_PROTOCOL"):
            allowed = tuple(p for p in allowed if p in env["GIT_ALLOW_PROTOCOL"].split(":"))
        env["GIT_ALLOW_PROTOCOL"] = ":".join(allowed) or _NO_PROTOCOL
    else:
        env["GIT_ALLOW_PROTOCOL"] = _NO_PROTOCOL
    return env


def git_env(
    *, network: bool = False, signing: bool = False,
    git: str | None = None, repo: str | os.PathLike[str] | None = None,
    fetch_entries: list[tuple[str, str, str]] | None = None, remote: str = "",
) -> dict[str, str]:
    """The caller's environment without the repository-local git variables,
    for a git command that must act on the repository it names with `-C`.

    The settings in `GIT_CONFIG_PINS` keep a repository's own config from
    starting a program (`core.fsmonitor` names a program git runs on any
    command that reads the index, and the store's own git config can set it),
    and no lazy fetch can leave the machine. `GIT_OPTIONAL_LOCKS=0` stops
    `git status` from refreshing and rewriting the index, so a read leaves the
    repository as it found it. `network=True` is for the call that fetches on
    purpose; `signing=True` is for the call that creates a commit (see
    `SIGNING_PINS`) and takes the git program it will run as `git` and the repository it commits in as `repo`."""
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCAL_ENV_VARS}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return pin_git_env(env, network=network, signing=signing, git=git, repo=repo,
                       fetch_entries=fetch_entries, remote=remote)


def find_program_outside(name: str, *folders: Path) -> str | None:
    """`find_program`, refused when the program lies inside one of `folders`."""
    path = find_program(name)
    if path is not None:
        refuse_inside(name, path, *folders)
    return path
