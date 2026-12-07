# memory-frontmatter-backfill: populate v0.3.0 frontmatter on existing
# memory files (Phase 1 migration support).
#
# ADR: 0001 §Phase 0 schema migration
# Spec: 0.3.0
#
# Closes the migration cliff that BLOCKERed memory-index-gen,
# memory-audit-deep, memory-query, memory-cluster-suggest. Existing memory
# files mostly lack uid / tier / pinned / last_reviewed / topic-tags. This
# tool fills them in based on file location + filename heuristics WITHOUT
# overwriting any operator-curated fields.
#
# Inferences (only used when the field is absent):
#   uid             = mem-<created-date>-<filename-slug>
#                     (created date = file mtime YYYY-MM-DD)
#   tier            = `index` for root and rollup-README files;
#                     `detail` for files inside named subfolders.
#   pinned          = false
#   last_reviewed   = mtime YYYY-MM-DD
#   updated         = mtime YYYY-MM-DD
#   created         = (kept if present; else mtime YYYY-MM-DD)
#   tags            = filename / folder heuristic for topic:<value>
#                     (only the topic prefix; operator adds others later)
#   status          = `active`
#   sensitivity     = `internal` (deny-public default)
#   access          = `internal` UNLESS sensitivity is restricted/privileged,
#                     in which case it is left UNSET (never fabricate an open
#                     access label over an operator-set restrictive sensitivity)
#   owner           = `operator`
#
# Modes:
#   --dry-run   Print planned changes; write nothing.
#   --apply     Write changes back to files.
#
# Defaults: per-cwd memory + ~/.claude/global-memory/.

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from memforge._terminal import terminal_safe, visible
from memforge.bundle_migrate import FolderFormatError
from memforge.bundle_write import TwoOhWriteRefused, refuse_if_2_0
from memforge.discovery import (
    LinkReadRefused,
    SymlinkWriteRefused,
    access_error,
    read_text_no_follow,
    walk_md_files,
    write_text_inside,
)
from memforge.frontmatter import (  # noqa: E402
    parse as _mf_parse,
    has_frontmatter as _mf_has_fm,
    render as _mf_render,
    VALID_TYPES,
)


FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


@dataclass
class PlannedChange:
    path: Path
    rel: str
    additions: dict = field(default_factory=dict)


def parse_frontmatter(text: str) -> tuple[dict, str, str]:
    """Returns (fm dict, raw frontmatter block including --- delimiters, body after).

    Raw block is reconstructed from the parsed dict via memforge.frontmatter
    when needed; backfill code that referenced it for line-based mutation is
    being phased out in favor of round-trip render. The shim returns the
    original raw block to preserve byte-level call-site behavior."""
    if not _mf_has_fm(text):
        return {}, "", text
    fm, body = _mf_parse(text)
    end = text.find("\n---", 4)
    raw_end = end + len("\n---")
    if raw_end < len(text) and text[raw_end] == "\n":
        raw_end += 1
    raw_block = text[:raw_end]
    return fm, raw_block, body


def _frontmatter_present_but_unparseable(text: str) -> bool:
    """True iff the file has frontmatter delimiters with substantive content
    but yaml.safe_load returned an empty dict.

    Distinguishes broken YAML (unquoted colon-space, duplicate keys, etc.)
    from genuinely empty frontmatter blocks. Backfill must skip these: the
    line-based field-append in apply_change otherwise produced duplicate
    keys (observed 2026-05-08 on a rollup README whose `description` value
    contained `: `, which yaml.safe_load rejects as a nested mapping)."""
    if not _mf_has_fm(text):
        return False
    fm, _ = _mf_parse(text)
    if fm:
        return False
    end = text.find("\n---", 4)
    if end == -1:
        return False
    block = text[4:end]
    return bool(block.strip())


def filename_slug(path: Path) -> str:
    stem = path.stem.lower()
    stem = re.sub(r"^(feedback|project|user|reference)_", "", stem)
    stem = re.sub(r"[^a-z0-9]+", "-", stem).strip("-")
    return stem[:60]


def infer_topic_from_path(path: Path, folder_root: Path) -> Optional[str]:
    """Infer topic tag from path. Files under a named subfolder inherit
    the subfolder name as topic. Top-level files get a topic derived from
    filename prefix when it matches the inline KNOWN_TOPICS set below.

    NOTE (backfill-01): this does NOT read spec/taxonomy.yaml. KNOWN_TOPICS is a
    hardcoded set that mirrors the starter taxonomy; it is intentionally inline
    so backfill has zero runtime dependency on the (non-wheel-shipped) spec
    data. A project whose controlled vocabulary differs will not have its custom
    topics inferred here. Extend KNOWN_TOPICS in source when you extend your own
    taxonomy.yaml, or add the topic tag manually. (A future seam could load the
    vocabulary or accept a --taxonomy flag.)"""
    try:
        rel = path.relative_to(folder_root)
    except ValueError:
        return None
    parts = rel.parts
    if len(parts) > 1 and parts[0] not in ("archive", ".git"):
        return parts[0]
    stem = re.sub(r"^(feedback|project|user|reference)_", "", path.stem.lower())
    tokens = re.split(r"[_\-]", stem)
    KNOWN_TOPICS = {
        "auth", "api", "build", "ci", "db", "deploy", "docs", "frontend",
        "infra", "monitoring", "perf", "security", "testing", "tooling",
    }
    if tokens:
        first = tokens[0]
        if first in KNOWN_TOPICS:
            return first
    return None


def infer_tier(path: Path, folder_root: Path) -> str:
    rel = path.relative_to(folder_root)
    parts = rel.parts
    if len(parts) == 1:
        return "index"
    if path.name == "README.md":
        return "index"
    return "detail"


def file_mtime_date(path: Path) -> str:
    ts = path.stat().st_mtime
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def plan_change(path: Path, folder_root: Path) -> Optional[PlannedChange]:
    try:
        text = read_text_no_follow(path, root=folder_root)
    except (OSError, UnicodeDecodeError):
        return None
    if _frontmatter_present_but_unparseable(text):
        sys.stderr.write(
            f"warning: skipping {path} "
            "(frontmatter present but YAML parse failed; "
            "check for unquoted colon-space or duplicate keys)\n"
        )
        return None
    fm, raw_block, after = parse_frontmatter(text)
    if not raw_block:
        return None

    additions: dict = {}
    mtime_ymd = file_mtime_date(path)
    slug = filename_slug(path)

    # HOIST a nested `metadata.type` to the required TOP-LEVEL `type`.
    #
    # This backfill deliberately never INVENTS a `type`: it is a semantic
    # classification and guessing one would be worse than leaving it absent.
    # But when a nested `metadata.type` already exists the value is sitting in
    # the file, so promoting it is lossless and requires no judgement. Some
    # agent harnesses write `metadata:` / `  type: <x>`, which parses cleanly
    # and therefore slips past a parse-only write gate, while no tool repairs
    # it, so those files accumulate silently until an audit finds them.
    #
    # Additive by design: the `metadata:` block is left untouched, since it
    # routinely carries other keys and files with both shapes are common.
    if "type" not in fm:
        meta = fm.get("metadata")
        if isinstance(meta, dict):
            nested_type = meta.get("type")
            if isinstance(nested_type, str) and nested_type.strip() in VALID_TYPES:
                additions["type"] = nested_type.strip()

    if "uid" not in fm:
        rel = path.relative_to(folder_root)
        uid_prefix_parts = list(rel.parts[:-1])
        if uid_prefix_parts:
            slug_with_path = "-".join(uid_prefix_parts + [slug])
        else:
            slug_with_path = slug
        slug_with_path = re.sub(r"[^a-z0-9-]+", "-", slug_with_path.lower())[:60]
        created = fm.get("created") or mtime_ymd
        additions["uid"] = f"mem-{created}-{slug_with_path}"

    if "tier" not in fm:
        additions["tier"] = infer_tier(path, folder_root)

    if "pinned" not in fm:
        additions["pinned"] = False

    if "last_reviewed" not in fm:
        additions["last_reviewed"] = mtime_ymd

    if "updated" not in fm:
        additions["updated"] = mtime_ymd

    if "created" not in fm:
        additions["created"] = mtime_ymd

    if "status" not in fm:
        additions["status"] = "active"

    if "sensitivity" not in fm:
        additions["sensitivity"] = "internal"

    if "access" not in fm:
        # Do NOT fabricate an open access label on a file whose operator-set
        # `sensitivity` says otherwise. Backfill previously wrote
        # `access: internal` unconditionally, so a file declaring
        # `sensitivity: restricted` came out asserting BOTH -- two
        # classification fields disagreeing, one of them invented here.
        #
        # Note what this is and is not. `_access_ok` treats an ABSENT access
        # list and an `internal` label identically (both visible), and
        # sensitivity is enforced by a separate ANDed gate, so the old
        # behaviour was not a live exposure. It was a correctness defect that
        # would BECOME an exposure the moment the no-label default changed to
        # fail-closed -- at which point every restricted file silently carrying
        # a fabricated open label would stay visible while looking gated.
        #
        # Omitting the field is strictly better than guessing it: absent means
        # "operator has not classified access", which is true, and it leaves
        # the no-label default in charge rather than baking today's default
        # into the file as though it were an operator decision.
        sens = str(fm.get("sensitivity", additions.get("sensitivity", "internal"))).strip().lower()
        if sens in ("restricted", "privileged"):
            pass  # leave unset; do not widen, do not guess
        else:
            additions["access"] = "internal"

    if "owner" not in fm:
        additions["owner"] = "operator"

    existing_tags = fm.get("tags", [])
    if isinstance(existing_tags, str):
        existing_tags = [existing_tags]
    if not isinstance(existing_tags, list):
        existing_tags = []
    has_topic = any(isinstance(t, str) and t.startswith("topic:") for t in existing_tags)
    if not has_topic:
        topic = infer_topic_from_path(path, folder_root)
        if topic:
            new_tags = list(existing_tags) + [f"topic:{topic}"]
            additions["tags"] = new_tags

    if not additions:
        return None
    rel = path.relative_to(folder_root).as_posix()
    return PlannedChange(path=path, rel=rel, additions=additions)


def discover_files(folder: Path) -> list[Path]:
    out: list[Path] = []
    skip = {"archive", ".git", "__pycache__"}
    for p in sorted(walk_md_files(folder)):
        parts = p.relative_to(folder).parts
        if any(part in skip for part in parts):
            continue
        if p.name == "MEMORY.md":
            continue
        out.append(p)
    return out


def render_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list):
        return "[" + ", ".join(str(x) for x in v) + "]"
    return str(v)


def apply_change(path: Path, additions: dict, root: Optional[Path] = None) -> bool:
    """Merge `additions` into the file's existing frontmatter and re-render
    via memforge.frontmatter.render (PyYAML safe_dump round-trip). Returns
    True when the file was written; a symlinked path is refused, never written
    through.

    The previous implementation appended new field lines to the raw
    frontmatter text. That worked when YAML parsed cleanly, but on broken
    YAML (e.g., unquoted colon-space) every backfill run added the same
    fields again, producing growing blocks of duplicate keys. Round-trip
    rendering avoids that class entirely: the dict-level merge can't have
    duplicate keys, and PyYAML quotes any value that needs it.

    ``root`` is the memory folder the file was found in; the read and the
    write are held inside it. It defaults to the file's own folder.

    Raises TwoOhWriteRefused on a 2.0 folder.
    """
    folder = path.parent if root is None else root
    refuse_if_2_0(folder, "memory-frontmatter-backfill --apply")
    try:
        text = read_text_no_follow(path, root=folder)
    except LinkReadRefused as exc:
        sys.stderr.write(f"warning: {exc}\n")
        return False
    except (OSError, UnicodeDecodeError):
        return False
    if not _mf_has_fm(text):
        return False
    if _frontmatter_present_but_unparseable(text):
        # Defense in depth: should already be filtered in plan_change.
        return False
    fm, body = _mf_parse(text)
    field_order = [
        "name", "description", "type", "sensitivity", "uid", "tier", "tags",
        "owner", "created", "updated", "last_reviewed", "status",
        "supersedes", "superseded_by", "aliases", "pinned",
        "dynamic_supplement", "references_global", "referenced_by_global",
        "access",
    ]
    merged: dict = dict(fm)
    for key in field_order:
        if key in additions and key not in merged:
            merged[key] = additions[key]
    new_text = _mf_render(merged, body, original=text)
    try:
        write_text_inside(folder, path, new_text)
    except SymlinkWriteRefused as exc:
        sys.stderr.write(f"warning: {exc}\n")
        return False
    return True


def cmd_run(folders: list[Path], apply: bool, limit: int) -> int:
    if apply:
        for folder in folders:
            if not os.path.exists(folder):
                continue
            try:
                refuse_if_2_0(folder, "memory-frontmatter-backfill --apply")
            except (TwoOhWriteRefused, FolderFormatError) as exc:
                sys.stderr.write(f"error: {exc}\n")
                return 2
    total_files = 0
    total_changed = 0
    total_would_change = 0
    rc = 0
    for folder in folders:
        err = access_error(folder)
        if err is not None:
            sys.stderr.write(f"error: cannot read {folder}: {err}\n")
            rc = 1
            continue
        if not os.path.exists(folder):
            sys.stderr.write(f"warning: skipping nonexistent {folder}\n")
            continue
        print(f"\n====== {visible(folder)} ======")
        files = discover_files(folder)
        total_files += len(files)
        plans: list[PlannedChange] = []
        for f in files:
            plan = plan_change(f, folder)
            if plan is not None:
                plans.append(plan)
        # Count would-change files from this single pass (every PlannedChange
        # has a non-empty additions dict by construction in plan_change), so the
        # summary line below does not re-invoke plan_change three more times per
        # file and cannot None-deref on a file that changed between calls.
        total_would_change += len(plans)
        if not plans:
            print("  (no changes needed)")
            continue
        print(f"  {len(plans)} file(s) need additions:")
        shown = plans if limit <= 0 else plans[:limit]
        for plan in shown:
            keys = ", ".join(f"{k}={render_value(v)}" for k, v in plan.additions.items())
            print(f"    {visible(plan.rel)}")
            for k, v in plan.additions.items():
                print(f"      + {visible(k)}: {visible(render_value(v))}")
        if limit > 0 and len(plans) > limit:
            print(f"    ... and {len(plans) - limit} more (use --limit 0 to show all)")

        if apply:
            written = sum(apply_change(plan.path, plan.additions, folder) for plan in plans)
            print(f"  WROTE additions to {written} file(s)")
            total_changed += written
        else:
            print(f"  (dry-run; pass --apply to write)")

    print(f"\nTotal files inspected: {total_files}; "
          f"{'changed' if apply else 'would change'}: "
          f"{total_changed if apply else total_would_change}")
    return rc


def default_paths() -> list[Path]:
    # Centralized in memforge.paths (env override -> grandfathered .claude layout
    # if present -> ~/.memforge). Preserve the .exists() filter; one that cannot
    # be looked at is kept, so it is reported.
    from memforge.paths import default_memory_paths
    return [p for p in default_memory_paths() if os.path.exists(p) or access_error(p)]


@terminal_safe
def main() -> int:
    p = argparse.ArgumentParser(
        prog="memory-frontmatter-backfill",
        description="Populate v0.3.0 frontmatter on existing memory files (migration helper).",
    )
    p.add_argument("--path", action="append", default=[], help="Folder (repeatable)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="Default. Print planned changes; write nothing.")
    g.add_argument("--apply", action="store_true", help="Write changes back to files.")
    p.add_argument("--limit", type=int, default=10, help="Limit per-folder lines printed (0 = no limit)")
    args = p.parse_args()

    folders = [Path(x).resolve() for x in args.path] if args.path else default_paths()
    if not folders:
        sys.stderr.write("error: no folders specified and no defaults found\n")
        return 2

    if args.apply:
        print("=== APPLY MODE: changes will be written ===")
    else:
        print("=== DRY-RUN MODE: pass --apply to write ===")

    return cmd_run(folders, apply=args.apply, limit=args.limit)


if __name__ == "__main__":
    sys.exit(main())
