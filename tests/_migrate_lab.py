"""Shared helpers for the migration plan tests.

Builds clean 1.x stores that pass preflight, with isolated git config, so
``plan_migration`` can be exercised against a known-good folder.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

GIT = shutil.which("git") or "git"


def run_git(repo: Path, *args: str) -> str:
    """Run git in *repo* and return stdout decoded UTF-8."""
    result = subprocess.run(
        [GIT, "-C", str(repo), *args],
        capture_output=True,
        check=True,
        timeout=60,
    )
    return result.stdout.decode("utf-8")


@pytest.fixture
def git_lab(tmp_path: Path, monkeypatch) -> Path:
    """A clean git repository with isolated config.  Returns the repo root."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    monkeypatch.setenv("USERPROFILE", str(home))

    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q")
    run_git(repo, "config", "user.email", "test@example.com")
    run_git(repo, "config", "user.name", "Test")
    run_git(repo, "config", "commit.gpgsign", "false")
    # Background packing would move loose objects a test removes by name.
    run_git(repo, "config", "gc.auto", "0")
    run_git(repo, "config", "maintenance.auto", "false")
    return repo


def memory_text(
    name: str,
    uid: str,
    description: str,
    body: str,
    *,
    status: str = "active",
    extra: str = "",
) -> str:
    """The exact text of one 1.x memory file."""
    return (
        "---\n"
        f"name: {name}\n"
        f"uid: {uid}\n"
        f"description: {description}\n"
        "type: feedback\n"
        "sensitivity: internal\n"
        f"status: {status}\n"
        "tags: [topic]\n"
        f"{extra}"
        "---\n"
        "\n"
        f"{body}\n"
        "**Why:** because.\n"
        "**How to apply:** always.\n"
        "\n"
    )


def _write(store: Path, relpath: str, text: str) -> None:
    """Write *text* as UTF-8 bytes so the newlines are LF on Windows too."""
    target = store / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))


def seed_store(repo: Path, subfolder: str | None = None) -> Path:
    """Build a clean 1.x store that passes preflight; return the store folder.

    The ``.memforge/config.yaml`` file is committed in its own separate commit
    with the message ``memforge: config``: if the config were added in the same
    commit as the memories, the history audit would report the config as
    edited after the memories and raise a blocker, which would make every
    plan carry a refusal.
    """
    store = repo / subfolder if subfolder is not None else repo
    store.mkdir(parents=True, exist_ok=True)

    _write(
        store,
        "alpha.md",
        memory_text(
            "Alpha",
            "mem-alpha-001",
            "Alpha rule",
            "Use alpha. See [old](archive/old.md).",
        ),
    )
    _write(
        store,
        "beta.md",
        memory_text("Beta", "mem-beta-002", "Beta rule", "Use beta."),
    )
    _write(
        store,
        "archive/old.md",
        memory_text("Old", "mem-old-003", "Old rule", "Gone."),
    )
    _write(
        store,
        "MEMORY.md",
        "# Memory Index\n\n- [Alpha](alpha.md): Alpha rule\n- [Beta](beta.md): Beta rule\n",
    )
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "seed")

    config_dir = store / ".memforge"
    config_dir.mkdir(parents=True, exist_ok=True)
    _write(store, ".memforge/config.yaml", 'spec_version: "1.0.0"\n')
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "memforge: config")
    return store


def set_config(store: Path, text: str) -> None:
    """Overwrite ``<store>/.memforge/config.yaml`` without committing."""
    path = store / ".memforge" / "config.yaml"
    path.write_bytes(text.encode("utf-8"))