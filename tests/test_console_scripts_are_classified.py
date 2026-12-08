"""Every console script in pyproject.toml must be classified before it ships.

Why this guard exists: a 1.x writer must refuse to touch a newer store
(``memforge.store_version``), and a writer that is added later WITHOUT that
refusal would silently write 1.x files into a 2.x store and corrupt it. So a
new entry in the ``[project.scripts]`` table cannot simply be added and
forgotten: it must be decided whether the command writes to a store, and the
decision is recorded here.

The four classes:

- WRITERS: the command writes to a store and refuses a newer one.
- READ_ONLY: the command reads a store and writes nothing into it.
- OUTSIDE_THE_STORE: the command writes only to files outside the store.
- MIXED: ``memforge``, the dispatcher, whose subcommands are classified one by
  one instead (``init-store`` writes and refuses a newer store, ``paths``
  reads, ``sync`` is transport -- see test_the_sync_command_is_exempt_on_purpose).

The script table is parsed with ``tomllib`` on Python 3.11+; on 3.10 (where
``tomllib`` does not exist) a small regex fallback reads the same table.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PYPROJECT = REPO / "pyproject.toml"

WRITERS = {
    "memory-audit",
    "memory-audit-log",
    "memory-promote",
    "memory-rollup",
    "memory-frontmatter-backfill",
    "memory-index-gen",
    "memory-link-rewriter",
    "memory-preamble-extract",
    "memforge-resolve",
    "memforge-migrate-claim-block",
    "memory-watch",
}
READ_ONLY = {
    "memory-audit-deep",
    "memory-cluster-suggest",
    "memory-dedup",
    "memory-dlp-scan",
    "memory-lint",
    "memory-validate",
    "memory-query",
    "memory-recall",
}
OUTSIDE_THE_STORE = {
    "agents-md-gen",
    "memforge-detect",
}
MIXED = {"memforge"}


def _module_source(module: str) -> str:
    """The source text of ``module`` as the import system finds it (a source tree or an installed wheel)."""
    spec = importlib.util.find_spec(module)
    assert spec is not None and spec.loader is not None, f"{module} is not importable"
    source = spec.loader.get_source(module)  # type: ignore[attr-defined]
    assert source is not None, f"{module} has no source text"
    return source


def _script_table() -> dict[str, str]:
    """The ``[project.scripts]`` table: name -> "module:function" target.

    Uses ``tomllib`` on Python 3.11+; falls back to a small regex on 3.10,
    where ``tomllib`` is missing. The fallback only has to read the simple
    ``name = "module:function"`` lines of this table.
    """
    if sys.version_info >= (3, 11):
        import tomllib

        with PYPROJECT.open("rb") as fh:
            return tomllib.load(fh)["project"]["scripts"]
    text = PYPROJECT.read_text(encoding="utf-8")
    table: dict[str, str] = {}
    in_scripts = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_scripts = stripped == "[project.scripts]"
            continue
        if in_scripts:
            m = re.match(r'^("?)([A-Za-z0-9._-]+)\1\s*=\s*"([^"]+)"$', stripped)
            if m:
                table[m.group(2)] = m.group(3)
    return table


def test_every_console_script_is_classified() -> None:
    scripts = set(_script_table())
    classified = WRITERS | READ_ONLY | OUTSIDE_THE_STORE | MIXED
    unclassified = scripts - classified
    stale = classified - scripts
    assert not unclassified, (
        "Console scripts not classified in "
        "tests/test_console_scripts_are_classified.py; decide whether each one "
        f"writes to a store and add it to the right set: {sorted(unclassified)}"
    )
    assert not stale, (
        f"Classified names that are no longer console scripts: {sorted(stale)}"
    )
    assert scripts == classified
    # No name may sit in two classes.
    overlaps: dict[str, set[str]] = {}
    sets = {
        "WRITERS": WRITERS,
        "READ_ONLY": READ_ONLY,
        "OUTSIDE_THE_STORE": OUTSIDE_THE_STORE,
        "MIXED": MIXED,
    }
    for s_name, s_set in sets.items():
        for o_name, o_set in sets.items():
            if s_name >= o_name:
                continue
            both = s_set & o_set
            for name in both:
                overlaps.setdefault(name, set()).update({s_name, o_name})
    assert not overlaps, f"Names classified in two sets: {overlaps}"


def test_every_writer_calls_the_store_check() -> None:
    scripts = _script_table()
    markers = ("refuse_writes(", "check_writable(", "require_writable(")
    targets = {name: scripts[name] for name in sorted(WRITERS)}
    targets["memforge init-store"] = "memforge.cli.init_store:main"
    targets["memory-recall (recall cache)"] = "memforge.recall:main"
    for label, target in targets.items():
        module, _func = target.split(":")
        src = _module_source(module)
        assert any(marker in src for marker in markers), (
            f"{label} ({module}) writes to a store but never calls refuse_writes(), "
            "check_writable(), or require_writable(), so it would write 1.x "
            "files into a newer store without refusing it."
        )


def test_the_sync_command_is_exempt_on_purpose() -> None:
    for module in ("memforge.cli.sync", "memforge.sync"):
        src = _module_source(module)
        assert "store_version" not in src, (
            f"{module} mentions store_version; sync is exempt on "
            "purpose: a machine that syncs a newer store must keep syncing it "
            "(sync moves signed commits and writes no memory file), so it must "
            "not grow a version check."
        )