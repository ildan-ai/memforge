"""A pipe where `.memforge/config.yaml` should be must not hold migrate, dry run or real."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from tests._migrate_lab import git_lab, seed_store  # noqa: F401

pytestmark = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")

CODE = (
    "import sys, json\n"
    "sys.path[:0] = json.loads(sys.argv[2])\n"
    "from memforge.cli.migrate import main\n"
    "sys.exit(main(['--memory-root', sys.argv[1]] + json.loads(sys.argv[3])))\n"
)


@pytest.mark.parametrize("flags", [["--dry-run"], []], ids=["dry-run", "real"])
def test_a_pipe_as_config_does_not_hang_migrate(git_lab, flags):
    store = seed_store(git_lab)
    (store / ".memforge").mkdir(exist_ok=True)
    (store / ".memforge" / "config.yaml").unlink(missing_ok=True)
    os.mkfifo(store / ".memforge" / "config.yaml")

    done = subprocess.run(
        [sys.executable, "-I", "-c", CODE, str(store), json.dumps(sys.path), json.dumps(flags)],
        capture_output=True, text=True, timeout=120,
    )

    assert done.returncode != 0
    assert "Traceback" not in done.stderr
