"""Top-level `memforge` CLI dispatcher.

Wires the `memforge` subcommands under one argparse entry point. Each
subcommand module exposes `register(subparsers)`.
"""

from __future__ import annotations

import argparse
import os
import sys
import traceback

from memforge._terminal import terminal_safe
from memforge.cli import (
    _removed,
    export,
    init_store,
    migrate,
    okf_check,
    okf_project,
    paths,
    sync,
)


# Subcommands whose module parses its own arguments. `main` hands them the raw
# argument list before argparse runs, so `memforge migrate --help` prints that
# module's own usage and a leading option is never taken for an unknown one.
_DELEGATED = {
    "migrate": migrate.main,
    "okf-project": okf_project.main,
}


def _delegate(subparsers: argparse._SubParsersAction, name: str, help_text: str) -> None:
    """List a delegated subcommand in `--help`. `main` answers it first."""
    p = subparsers.add_parser(name, help=help_text, add_help=False)
    p.set_defaults(func=lambda _args, _name=name: _DELEGATED[_name]([]))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="memforge",
        # Do not hardcode a point version in the --help text; the package
        # version is available via `memforge --version`.
        description="MemForge reference CLI: memory-root setup, commit trust, the 2.0 migration and OKF export.",
    )
    p.add_argument(
        "--version",
        action="version",
        version=_version_string(),
    )
    sub = p.add_subparsers(dest="cmd", metavar="<command>")

    init_store.register(sub)
    sync.register(sub)
    paths.register(sub)
    export.register(sub)
    okf_check.register(sub)
    _delegate(
        sub,
        "migrate",
        "Migrate a 1.x memory store to the 2.0 format, or undo it with --revert.",
    )
    _delegate(
        sub,
        "okf-project",
        "Rewrite memories into the canonical 2.0 form, repairing projection drift.",
    )
    _removed.register(sub)

    return p


@terminal_safe
def main(argv=None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    # A removed command answers before parsing, so any trailing flags or
    # arguments still get the notice rather than a usage error.
    if args_list and args_list[0] in _removed.REMOVED_COMMANDS:
        return _removed.run(args_list[0])
    delegated = _DELEGATED.get(args_list[0]) if args_list else None
    func = None
    args = None
    if delegated is None:
        parser = build_parser()
        args = parser.parse_args(args_list)
        if not getattr(args, "cmd", None):
            parser.print_help(sys.stderr)
            return 1
        func = getattr(args, "func", None)
        if func is None:
            parser.print_help(sys.stderr)
            return 1
    try:
        if delegated is not None:
            return int(delegated(args_list[1:]) or 0)
        return int(func(args) or 0)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - top-level partner-facing guard
        # A clean `memforge: <error>` and exit 1 for any exception a handler
        # did not catch, instead of a raw traceback. The full traceback is
        # available behind MEMFORGE_DEBUG.
        if os.environ.get("MEMFORGE_DEBUG"):
            traceback.print_exc()
        print(f"memforge: {exc}", file=sys.stderr)
        return 1


def _version_string() -> str:
    try:
        from importlib.metadata import version
        return f"memforge {version('ildan-memforge')}"
    except Exception:
        return "memforge (version unavailable)"


if __name__ == "__main__":
    sys.exit(main())
