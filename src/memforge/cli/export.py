"""`memforge export`: write a filtered OKF bundle of a memory folder.

The command only exposes the public export entry point: it picks the memory
folder, checks the destination arguments and reports counts. Every safety
decision lives in :mod:`memforge.export`, so the command cannot weaken what
leaves the machine. A public-tier export runs the deep DLP scan and refuses when it is not installed.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from memforge._terminal import visible
from memforge.export import ExportError, export_okf
from memforge.paths import default_memory_paths

DEEP_DLP_UNAVAILABLE = (
    "error: a public export needs the deep DLP scan; install it with: "
    "pip install 'ildan-memforge[dlp]'"
)
DEEP_DLP_REFUSED = "error: the detect-secrets program found by memforge lies inside the memory folder or its repository and is not run; install it outside the store with: pip install 'ildan-memforge[dlp]'"


def _pick_source(explicit: Path | None) -> tuple[Path | None, int]:
    """The memory folder to export, or (None, n) when none exists.

    With an explicit folder it is returned as is. Otherwise the first
    existing default folder wins; when more than one exists, the caller
    reports how many there were so a wrong pick can be corrected.
    """
    if explicit is not None:
        return explicit, 0
    defaults = [p for p in default_memory_paths() if os.path.isdir(p)]
    if not defaults:
        return None, 0
    return defaults[0], len(defaults)


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--okf",
        action="store_true",
        help="Only bundle kind supported by this command.",
    )
    parser.add_argument(
        "--to",
        type=Path,
        required=True,
        help="Destination folder for the exported bundle.",
    )
    parser.add_argument(
        "--tier",
        choices=("public", "internal"),
        default="public",
        help=(
            "Highest sensitivity the bundle may carry (default: public). "
            "A public export also runs the deep DLP scan that memory-dlp-scan runs "
            "(detect-secrets) and refuses without it; install it with: "
            "pip install 'ildan-memforge[dlp]'. The internal tier does not run it."
        ),
    )
    parser.add_argument(
        "--to-own-tools",
        action="store_true",
        help="Declare that an internal-tier destination is the operator's own tools.",
    )
    parser.add_argument(
        "--into-git",
        action="store_true",
        help="Allow a destination inside a git work tree.",
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help=(
            "List what was left out, one line per memory. A convenience for "
            "reading the result, not access control."
        ),
    )
    parser.add_argument(
        "--path",
        type=Path,
        default=None,
        help="Memory folder to export (default: the first existing default folder).",
    )


def register(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser(
        "export",
        help=(
            "Write a filtered OKF v0.3 bundle of a memory folder; fails closed. "
            "A public export runs the deep DLP scan and needs the dlp extra."
        ),
    )
    _add_arguments(p)
    p.set_defaults(func=cmd)


def cmd(args: argparse.Namespace) -> int:
    if not args.okf:
        print("error: only --okf is supported", file=sys.stderr)
        return 2
    source, n_defaults = _pick_source(args.path)
    if source is None:
        print("error: no memory folder found; pass --path", file=sys.stderr)
        return 2
    if n_defaults > 1:
        print(f"note: exporting the first of {n_defaults} default folders; pass --path to choose", file=sys.stderr)
    try:
        result = export_okf(
            source,
            args.to,
            tier=args.tier,
            to_own_tools=args.to_own_tools,
            into_git=args.into_git,
        )
    except ExportError as exc:
        if exc.code == "deep_dlp_unavailable":
            print(DEEP_DLP_UNAVAILABLE, file=sys.stderr)
            return 2
        if exc.code == "deep_dlp_refused":
            print(DEEP_DLP_REFUSED, file=sys.stderr)
            return 2
        print(f"error: {exc}", file=sys.stderr)
        return 1 if exc.code in (
            "output_check_failed", "cleanup_failed", "deep_dlp_failed"
        ) else 2
    except OSError:
        print("error: export failed", file=sys.stderr)
        return 1
    print(f"exported {result.included} of {result.total} memories")
    if result.left_out:
        pairs = " ".join(f"{code}={n}" for code, n in sorted(result.left_out.items()))
        print(f"left out: {pairs}")
    if args.show:
        for relpath, reason in result.left_out_items:
            print(f"left out {reason} {visible(relpath)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="memforge export")
    _add_arguments(parser)
    args = parser.parse_args(argv)
    return cmd(args)


if __name__ == "__main__":
    raise SystemExit(main())