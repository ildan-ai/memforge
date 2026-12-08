"""What a writer does after its write: the automatic migration, then the notice.

SPEC "Migration operation": a 1.x folder migrates automatically after a write
when the preconditions hold, and for 24 hours afterwards interactive commands
report the migration on the standard error stream. Hooks and recall output
must not carry the notice, so a non-interactive caller passes
``interactive=False``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def after_write(root: str | os.PathLike[str], *, interactive: bool = True) -> None:
    """Run the automatic migration for *root*, then print the 24-hour notice.

    Never raises into the writer and never prints to standard output. The
    notice is printed only when this call did not just migrate the folder
    (the migration prints its own line) and only when *interactive*.
    """
    try:
        # Imported here: memforge.migrate imports the writers that call this.
        from memforge.migrate import auto_migrate_after_write, migration_notice
        outcome = auto_migrate_after_write(root, interactive=interactive)
        if interactive and not outcome.ok:
            notice = migration_notice(Path(root))
            if notice is not None:
                print(notice, file=sys.stderr)
    except Exception:
        # A failed notice must never fail the write that came before it.
        return
