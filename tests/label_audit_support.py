"""Builders for the label-change audit tests: a real git repository whose
memory folder is `memory/`, with memories written through the export test
builders (2.0 form by default)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional

from memforge.cli._concurrency_audit import tier2_findings
from tests.export_support import build_store, mem

LABEL_KINDS = ("sensitivity lowering", "access label change")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    git(path, "config", "commit.gpgsign", "false")
    git(path, "config", "gc.auto", "0")
    git(path, "config", "maintenance.auto", "false")
    return path


def commit(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def store_of(repo: Path) -> Path:
    return repo / "memory"


def write_mem(
    repo: Path, rel: str, uid: Optional[str], *, two_oh: bool = True, sens: Optional[str] = "internal", **kw
) -> None:
    """Write one memory under `memory/`. `sens=None` leaves `sensitivity` out
    and `uid=None` leaves `uid` out; other keywords go to `tests.export_support.mem`."""
    fm, body = mem(uid or "placeholder", sens=sens, **kw)
    if sens is None:
        fm.pop("sensitivity")
    if uid is None:
        fm.pop("uid")
    build_store(store_of(repo), {rel: (fm, body)}, two_oh=two_oh)


def label_findings(repo: Path) -> list[str]:
    """The Tier 2 BLOCKER messages about a label change, newest commit first."""
    return [
        message
        for severity, message in tier2_findings(store_of(repo))
        if severity == "BLOCKER" and any(kind in message for kind in LABEL_KINDS)
    ]


def seeded(tmp_path: Path, *, sens: str = "restricted", **kw) -> Path:
    """A repository whose first commit holds one memory `m.md` (uid `mem-1`)."""
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens=sens, **kw)
    commit(repo, "seed")
    return repo