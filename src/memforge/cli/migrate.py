"""`memforge migrate`: migrate a 1.x memory store to the 2.0 format.

With `--dry-run`, print the read-only migration plan and change nothing. Without
it, run the migration. A shared store (a repository with a remote, or a store
with a signer list) migrates only by hand, with `--confirm-clients-upgraded`.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from memforge._terminal import terminal_safe
from memforge.migrate import auto_refusal, migrate, plan_migration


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
        if refusal.detail:
            print(f"  {refusal.code}: {refusal.detail}")
        else:
            print(f"  {refusal.code}")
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
    detail = f": {outcome.detail}" if outcome.detail else ""
    print(f"memforge migrate: not migrated ({outcome.code}){detail}", file=sys.stderr)
    print(
        "run memforge migrate --dry-run for the plan",
        file=sys.stderr,
    )
    return 1