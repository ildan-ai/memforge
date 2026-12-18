"""`memforge migrate`: migrate a 1.x memory store to the 2.0 format.

With `--dry-run`, print the read-only migration plan and change nothing. Without
it, run the migration. A shared store (a repository with a remote, or a store
with a signer list) migrates only by hand, with `--confirm-clients-upgraded`.
With `--revert`, the command runs the revert operation, which converts the
folder back to the 1.x format.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from memforge._terminal import terminal_safe, visible
from memforge.bundle_revert import plan_revert, revert
from memforge.migrate import (
    AUDIT_BLOCKER_DOC,
    auto_refusal,
    migrate,
    plan_migration,
    uncommitted_changes,
)


# Codes whose detail is a list built from clean lines, one item per line. The
# detail of any other code can quote a name or text from the store, so it is
# one line with every control character, newline included, shown as an escape.
_LIST_CODES = frozenset({"unresolved_link", "verify_failed"})


def _detail_lines(code: str, detail: str) -> tuple[str, list[str]]:
    """The first line of a detail and the list lines after it, all safe to print."""
    if code not in _LIST_CODES:
        return visible(detail), []
    first, _, rest = detail.partition("\n")
    return visible(first), [visible(line) for line in rest.splitlines()]


@terminal_safe
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="memforge migrate",
        description="Migrate a 1.x memory store to the 2.0 format.",
    )
    parser.add_argument(
        "--memory-root",
        default=".",
        help="Memory folder to migrate (default: the current folder).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what the migration would do and change nothing.",
    )
    parser.add_argument(
        "--revert",
        action="store_true",
        help=(
            "Convert a 2.0 folder back to the 1.x format. With --dry-run, "
            "show what it would do."
        ),
    )
    parser.add_argument(
        "--confirm-clients-upgraded",
        action="store_true",
        help=(
            "For a store with a remote or a signer list: confirm that every "
            "client that syncs it runs 2.0 or a 1.x release that recognizes 2.0."
        ),
    )
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    folder = Path(args.memory_root).resolve()
    if not os.path.isdir(folder):
        print(f"memforge migrate: {folder} is not a folder.", file=sys.stderr)
        return 2

    if args.revert and args.confirm_clients_upgraded:
        print(
            "memforge migrate: --confirm-clients-upgraded does not apply "
            "to --revert.",
            file=sys.stderr,
        )
        return 2
    if args.revert:
        return _revert_dry_run(folder) if args.dry_run else _revert_run(folder)

    if args.dry_run:
        return _dry_run(folder, args)
    return _run(folder, args)


def _dry_run(folder: Path, args: argparse.Namespace) -> int:
    plan = plan_migration(folder)
    print(f"memforge migrate plan for {folder}")
    print(f"format: {plan.format}")
    if plan.format == "2.0":
        print("nothing to migrate: this folder is already in MemForge 2.0 form.")
        return 0
    if plan.format == "unknown":
        for refusal in plan.refusals:
            print(
                f"memforge migrate: {refusal.code}: {refusal.detail}",
                file=sys.stderr,
            )
        return 1
    print(f"memories: {plan.live_memories} live, {plan.archived_memories} archived")
    pending = uncommitted_changes(folder)
    if pending:
        print(
            f"note: {pending} uncommitted change(s) in this folder; this plan reads the "
            "last commit, and the real run refuses to overwrite them"
        )
    if plan.archive_present:
        print("archive folder: archive/ would become .archive/")
    else:
        print("archive folder: none")
    if plan.shared:
        print("store: shared (a remote or a signer list)")
    else:
        print("store: single machine")

    reason = auto_refusal(plan)
    if reason is None:
        print("automatic migration: runs after the next write")
    else:
        print(f"automatic migration: does not run ({reason.code})")

    if not plan.refusals:
        print("manual migration: ready")
        if plan.shared:
            print(
                "  pass --confirm-clients-upgraded after every client that "
                "syncs this store runs 2.0 or a recognizing 1.x release"
            )
        return 0
    print("manual migration: blocked")
    for refusal in plan.refusals:
        first, rest = _detail_lines(refusal.code, refusal.detail)
        if first:
            print(f"  {refusal.code}: {first}")
        else:
            print(f"  {refusal.code}")
        for line in rest:
            print(f"    {line}")
        if refusal.code == "audit_blocker":
            print(f"    to accept an old finding, see {AUDIT_BLOCKER_DOC}")
    return 1


def _run(folder: Path, args: argparse.Namespace) -> int:
    outcome = migrate(folder, confirm_shared=args.confirm_clients_upgraded)
    if outcome.ok:
        print(f"migrated to MemForge 2.0 (commit {outcome.commit[:12]})")
        print("undo: memforge migrate --revert")
        if outcome.kept_newer:
            print("kept newer working-tree changes at:")
            for path in outcome.kept_newer:
                print(f"  {path}")
        for warning in outcome.warnings:
            print(f"note: {warning}", file=sys.stderr)
        return 0
    if outcome.code == "already_2_0":
        print("nothing to migrate: this folder is already in MemForge 2.0 form.")
        return 0
    first, rest = _detail_lines(outcome.code, outcome.detail)
    shown = f": {first}" if first else ""
    print(f"memforge migrate: not migrated ({outcome.code}){shown}", file=sys.stderr)
    for line in rest:
        print(f"  {line}", file=sys.stderr)
    if outcome.code == "audit_blocker":
        print(f"to accept an old finding, see {AUDIT_BLOCKER_DOC}", file=sys.stderr)
    print(
        "run memforge migrate --dry-run for the plan",
        file=sys.stderr,
    )
    return 1


def _revert_dry_run(folder: Path) -> int:
    plan = plan_revert(folder)
    print(f"memforge migrate --revert plan for {folder}")
    print(f"format: {plan.format}")
    if plan.format == "unknown":
        for r in plan.refusals:
            print(f"memforge migrate: {r.code}: {r.detail}", file=sys.stderr)
        return 1
    if plan.format == "1.x":
        print("nothing to revert: this folder is not in MemForge 2.0 form.")
        return 0
    print(f"memories to convert to 1.0 form: {plan.memories_to_convert}")
    print(f"deprecated memories to move into archive/: {plan.deprecated_to_move}")
    print(f"files in .archive/ to move back to archive/: {plan.archive_files}")
    print(f"generated index.md files to remove: {plan.index_files}")
    print(f"links that can be restored: {plan.mapping_links}")
    if not plan.refusals:
        print("revert: ready")
        return 0
    print("revert: blocked")
    for r in plan.refusals:
        if r.detail:
            print(f"  {r.code}: {r.detail}")
        else:
            print(f"  {r.code}")
    return 1


def _revert_run(folder: Path) -> int:
    outcome = revert(folder)
    if outcome.ok:
        print(f"reverted to the 1.x format (commit {outcome.commit[:12]})")
        if outcome.detail:
            print(outcome.detail)
        print(
            "migrate.auto is now false: the folder will not migrate again "
            "on its own."
        )
        if outcome.kept_newer:
            print("kept newer working-tree changes at:")
            for p in outcome.kept_newer:
                print(f"  {p}")
        for w in outcome.warnings:
            print(f"note: {w}", file=sys.stderr)
        return 0
    if outcome.code == "not_2_0":
        print("nothing to revert: this folder is not in MemForge 2.0 form.")
        return 0
    detail = f": {outcome.detail}" if outcome.detail else ""
    print(
        f"memforge migrate --revert: not reverted ({outcome.code}){detail}",
        file=sys.stderr,
    )
    print("run memforge migrate --revert --dry-run for the plan", file=sys.stderr)
    return 1