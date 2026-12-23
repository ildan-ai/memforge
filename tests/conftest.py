"""Shared pytest fixtures for the MemForge suite."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

from tests._model_guard import without_model_programs

MIRRORS = pytest.StashKey[str]()


def pytest_configure(config):
    """Take installed model programs off PATH before any test module is read, so
    the tests and the processes they start see none."""
    mirrors = tempfile.mkdtemp(prefix="memforge-test-path-")
    config.stash[MIRRORS] = mirrors
    config.add_cleanup(lambda: shutil.rmtree(mirrors, ignore_errors=True))
    os.environ["PATH"] = os.pathsep.join(
        without_model_programs(entry, mirrors) if os.path.isabs(entry) else entry
        for entry in os.environ.get("PATH", os.defpath).split(os.pathsep)
    )


@pytest.fixture
def tmp_memory_folder(tmp_path: Path) -> Path:
    """A clean memory folder with one well-formed entry already present.

    Tests that need an empty folder can use `tmp_path` directly; this fixture
    seeds a single canonical memory file so audit / index / discovery tests
    have something to chew on without each test re-writing boilerplate.
    """
    seed = tmp_path / "feedback_seed_rule.md"
    seed.write_text(
        "---\n"
        "name: Seed rule\n"
        "description: Canonical fixture entry; do not depend on its body content\n"
        "type: feedback\n"
        "---\n\n"
        "Use the cheapest defensible tier first.\n"
        "\n"
        "**Why:** cost discipline.\n"
        "**How to apply:** every dispatch.\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def audit_log_module():
    """The audit-log CLI module (memforge.cli.audit_log)."""
    from memforge.cli import audit_log
    return audit_log


@pytest.fixture
def memory_dedup_module():
    """The dedup CLI module (memforge.cli.dedup)."""
    from memforge.cli import dedup
    return dedup


@pytest.fixture(autouse=True)
def _no_environment_scripts_folder(request, tmp_path_factory, monkeypatch):
    """Point sysconfig's scripts folder at an empty folder so a detect-secrets
    installed in the test interpreter's environment never wins over the stand-in
    a test puts on PATH, and keep the real scripts folder at the end of PATH so
    the suite does not depend on how the caller set PATH. Tests of the
    environment lookup patch these themselves."""
    import sysconfig

    empty = tmp_path_factory.mktemp("no-scripts")
    original = sysconfig.get_path
    real_scripts = original("scripts")
    if real_scripts and os.path.isabs(real_scripts):
        scripts = without_model_programs(real_scripts, request.config.stash[MIRRORS])
        monkeypatch.setenv("PATH", os.environ.get("PATH", os.defpath) + os.pathsep + scripts)

    def get_path(name, *args, **kwargs):
        if name == "scripts":
            return str(empty)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(sysconfig, "get_path", get_path)
