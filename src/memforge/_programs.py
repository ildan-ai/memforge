"""Find the programs memforge starts without trusting the folder it works on.

The tools run from inside memory stores, where anyone who can commit can place
an executable named `git` or `detect-secrets`. Each program is looked up here
and started by the absolute path this returns, never by a bare name.
"""

from __future__ import annotations

import os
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


def git_env() -> dict[str, str]:
    """The caller's environment without the repository-local git variables,
    for a git command that must act on the repository it names with `-C`.

    Two more settings keep a read from acting on the repository. `core.fsmonitor`
    names a program git runs on any command that reads the index, and the store's
    own git config can set it, so it is switched off for every command this
    package starts. `GIT_OPTIONAL_LOCKS=0` stops `git status` from refreshing and
    rewriting the index, so a read leaves the repository as it found it."""
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCAL_ENV_VARS}
    env.update({
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": "false",
    })
    return env


def find_program_outside(name: str, *folders: Path) -> str | None:
    """`find_program`, refused when the program lies inside one of `folders`."""
    path = find_program(name)
    if path is not None:
        refuse_inside(name, path, *folders)
    return path
