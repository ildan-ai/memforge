"""``memforge okf-check``: OKF conformance of a bundle plus, on an export,
the leak check.

See SPEC.md "Export operation".
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from memforge._terminal import visible
from memforge.bundle_okf import OkfFailure, check_okf
from memforge.discovery import read_bytes_no_follow
from memforge.export import split_frontmatter, verify_export_tree
from memforge.paths import default_memory_paths


@dataclass(frozen=True)
class CheckReport:
    """Result of one check_dir run."""

    scope: str  # "export" or "store"
    okf: tuple  # tuple[OkfFailure, ...]
    export: dict  # dict[str, int]


def detect_scope(root: Path) -> str:
    """Read ``root/index.md`` and return ``"export"`` when its
    ``x-memforge-scope`` frontmatter key is ``"export"``, else ``"store"``.

    Any OSError, decode or parse problem falls back to ``"store"``.
    """
    try:
        raw = read_bytes_no_follow(root / "index.md", limit=65536, root=root)
        text = raw.decode("utf-8")
    except Exception:
        return "store"
    try:
        fm = split_frontmatter(text)
    except Exception:
        return "store"
    if fm is None:
        return "store"
    mapping, _body = fm
    if not isinstance(mapping, dict):
        return "store"
    if mapping.get("x-memforge-scope") == "export":
        return "export"
    return "store"


def _root_index_failures(root: Path) -> list:
    """Check the root ``index.md`` files for SPEC invariant 29 compliance.

    Returns
    -------
    list[OkfFailure]
        Zero, one or more failure objects.
    """
    try:
        raw = read_bytes_no_follow(root / "index.md", limit=65536, root=root)
    except Exception:
        return [
            OkfFailure(
                code="root_index_missing",
                path="index.md",
                line=None,
                detail="root index.md is missing or unreadable",
            )
        ]
    try:
        text = raw.decode("utf-8")
    except Exception:
        return [
            OkfFailure(
                code="root_index_missing",
                path="index.md",
                line=None,
                detail="root index.md is missing or unreadable",
            )
        ]
    fm_result = split_frontmatter(text)
    if fm_result is None or "okf_version" not in fm_result[0]:
        return [
            OkfFailure(
                code="okf_version_missing",
                path="index.md",
                line=1,
                detail="root index.md has no okf_version",
            )
        ]
    _fm, _body = fm_result
    if _fm["okf_version"] != "0.3":
        return [
            OkfFailure(
                code="okf_version_mismatch",
                path="index.md",
                line=1,
                detail="okf_version is not 0.3",
            )
        ]
    return []


def check_dir(root: Path, *, force_export: bool = False) -> CheckReport:
    """Run conformance checks on *root*.

    Parameters
    ----------
    root:
        Folder to check.
    force_export:
        When true, treat the folder as an export even when its root index
        does not carry the export marker, which is how a bundle whose marker
        was removed is checked.

    Returns
    -------
    CheckReport
    """
    scope = "export" if force_export else detect_scope(root)
    okf = tuple(
        sorted(
            list(check_okf(root)) + _root_index_failures(root),
            key=lambda f: (f.path, f.line if f.line is not None else 0, f.code),
        )
    )
    if scope == "export":
        export = verify_export_tree(root)
    else:
        export = {}
    return CheckReport(scope=scope, okf=okf, export=export)


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "dir",
        nargs="?",
        type=Path,
        default=None,
        help="Memory folder or export bundle to check",
    )
    parser.add_argument(
        "--export",
        action="store_true",
        help=(
            "Check the folder as an export even when its root index does not "
            "say so, which is how a bundle whose marker was removed is checked."
        ),
    )


def register(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser(
        "okf-check",
        help="OKF conformance of a bundle plus, on an export, the leak check.",
    )
    _add_arguments(p)
    p.set_defaults(func=cmd)


def cmd(args: argparse.Namespace) -> int:
    d = args.dir
    if d is None:
        candidates = [p for p in default_memory_paths() if os.path.isdir(p)]
        if not candidates:
            print("error: no memory folder found; pass a folder", file=sys.stderr)
            return 2
        d = candidates[0]
    if not os.path.isdir(d):
        print("error: not a folder", file=sys.stderr)
        return 2
    report = check_dir(d, force_export=args.export)
    okf_failures = list(report.okf)
    for f in okf_failures:
        line_part = f":{f.line}" if f.line is not None else ""
        print(f"okf {f.code} {visible(f.path)}{line_part}")
    export_codes = sorted(report.export.items())
    for code, n in export_codes:
        print(f"export {code}={n}")
    total = len(okf_failures) + sum(report.export.values())
    if not okf_failures and not report.export:
        print(f"okf-check: ok (scope={report.scope})")
        return 0
    print(f"okf-check: failed (scope={report.scope}) {total} problems")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="memforge okf-check")
    _add_arguments(parser)
    args = parser.parse_args(argv)
    return cmd(args)


if __name__ == "__main__":
    raise SystemExit(main())