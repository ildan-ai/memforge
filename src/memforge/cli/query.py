# memory-query: first-class dynamic query layer for MemForge (Phase 1 T5).
#
# ADR: 0001 §Phase 1 T5
# Spec: 0.3.0
#
# Pure-read query tool: walks memory folder(s) recursively, filters by
# frontmatter fields, emits results as markdown (rollup-ready bullet list)
# or JSON. Static rollups remain authoritative; dynamic queries are a
# read-only convenience layer.
#
# Defaults: per-cwd memory + ~/.claude/global-memory/. Override --path.

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from memforge._terminal import terminal_safe, visible
from memforge.bundle_view import memory_view
from memforge.discovery import (  # noqa: E402
    access_error,
    folder_is_2_0,
    is_generated_name,
    read_text_no_follow,
    walk_md_files,
)
from memforge.paths import ARCHIVE_DIRNAMES
from memforge.frontmatter import parse as _mf_parse  # noqa: E402


@dataclass
class Hit:
    path: Path
    folder: Path
    rel: str
    fm: dict = field(default_factory=dict)
    body: str = ""


def parse_frontmatter(text: str) -> dict:
    """Compatibility shim. Use memforge.frontmatter.parse() in new code."""
    fm, _ = _mf_parse(text)
    return fm


def discover(folder: Path) -> list[Hit]:
    out: list[Hit] = []
    # All archive directory spellings are skipped, not just one literal.
    skip = {*ARCHIVE_DIRNAMES, ".git", "__pycache__"}
    # Format detection is folder-wide and constant, so resolve it once.
    two_oh = folder_is_2_0(folder)
    for path in sorted(walk_md_files(folder)):
        parts = path.relative_to(folder).parts
        if any(p in skip for p in parts):
            continue
        if path.name == "MEMORY.md":
            continue
        # Generated maintenance files are not memories in the 2.0 form.
        if two_oh and is_generated_name(path.name):
            continue
        try:
            text = read_text_no_follow(path, root=folder)
        except (OSError, UnicodeDecodeError):
            continue
        fm, body = _mf_parse(text)
        if not fm:
            continue
        # Normalize to the 1.0 field names; an access-label conflict makes the
        # memory invisible. For 1.0-form frontmatter this keeps the original
        # mapping object, so 1.x output is unchanged.
        view = memory_view(fm)
        if view.unreadable:
            continue
        out.append(Hit(path=path, folder=folder,
                       rel=path.relative_to(folder).as_posix(), fm=view.fm, body=body))
    return out


def parse_date_loose(s: str) -> Optional[date]:
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def has_tag(fm: dict, ns: str, val: Optional[str]) -> bool:
    tags = fm.get("tags", [])
    if isinstance(tags, str):
        tags = [tags]
    if not isinstance(tags, list):
        return False
    if val is None:
        return any(isinstance(t, str) and t.startswith(f"{ns}:") for t in tags)
    target = f"{ns}:{val}"
    return target in tags


def matches(hit: Hit, args) -> bool:
    fm = hit.fm
    if args.topic and not has_tag(fm, "topic", args.topic):
        return False
    if args.tag:
        tags = fm.get("tags", [])
        if isinstance(tags, str):
            tags = [tags]
        if not isinstance(tags, list) or args.tag not in tags:
            return False
    if args.type and fm.get("type") != args.type:
        return False
    if args.status and fm.get("status", "active") != args.status:
        return False
    if args.pinned and not bool(fm.get("pinned", False)):
        return False
    if args.owner and fm.get("owner") != args.owner:
        return False
    if args.tier and fm.get("tier", "index") != args.tier:
        return False
    if args.sensitivity and fm.get("sensitivity") != args.sensitivity:
        return False
    if args.last_reviewed_before:
        d = parse_date_loose(fm.get("last_reviewed", ""))
        cutoff = parse_date_loose(args.last_reviewed_before)
        if d is None or cutoff is None or not (d < cutoff):
            return False
    if args.last_reviewed_after:
        d = parse_date_loose(fm.get("last_reviewed", ""))
        cutoff = parse_date_loose(args.last_reviewed_after)
        if d is None or cutoff is None or not (d > cutoff):
            return False
    if args.updated_within_days is not None:
        u = parse_date_loose(fm.get("updated", ""))
        if u is None:
            return False
        cutoff = date.today() - timedelta(days=args.updated_within_days)
        if u < cutoff:
            return False
    if args.last_d is not None:
        u = parse_date_loose(fm.get("updated", "")) or parse_date_loose(fm.get("last_reviewed", ""))
        if u is None:
            return False
        cutoff = date.today() - timedelta(days=args.last_d)
        if u < cutoff:
            return False
    if args.text:
        # Match against selected field(s). Default scope is name + description +
        # body, because the distinctive recall terms live in name/description
        # (per the lint scoring model + SPEC §recall); searching only the body
        # silently misses a memory whose term lives only in metadata, e.g.
        # `--text cognito` against a name "Cognito auth rule" (query-text-01).
        # `--in` narrows the scope; the original body-only behavior is
        # `--in body`. Specific metadata fields are matched (not raw YAML) so the
        # old `--text active` vs `status: active` collision worry does not return.
        needle = args.text.lower()
        scope = args.text_in or "name,description,body"
        fields = {s.strip() for s in scope.split(",") if s.strip()}
        haystacks: list[str] = []
        if "name" in fields:
            haystacks.append(str(fm.get("name", "")))
        if "description" in fields:
            haystacks.append(str(fm.get("description", "")))
        if "body" in fields:
            haystacks.append(hit.body)
        if not any(needle in h.lower() for h in haystacks):
            return False
    return True


def emit_markdown(hits: list[Hit], matched_topic: Optional[str] = None) -> str:
    lines: list[str] = []
    if not hits:
        return "(no matches)\n"
    lines.append(f"# memory-query results ({len(hits)} hits)")
    lines.append("")
    for h in hits:
        name = h.fm.get("name", h.path.stem)
        desc = h.fm.get("description", "")
        tags = h.fm.get("tags", [])
        topic_values: list[str] = []
        if isinstance(tags, list):
            for t in tags:
                if isinstance(t, str) and t.startswith("topic:"):
                    topic_values.append(t.split(":", 1)[1])
        # When the query filtered on --topic, label with the MATCHED topic so a
        # multi-topic memory (e.g. topic:aws + topic:security matched via
        # --topic security) is not mislabeled with whichever topic happened to
        # come first. Otherwise join all topic tags rather than showing only the
        # first (query-tag-substring-01).
        if matched_topic and matched_topic in topic_values:
            topic = matched_topic
        else:
            topic = ", ".join(topic_values)
        suffix = f" (*topic:{visible(topic)}*)" if topic else ""
        if desc:
            lines.append(f"- [{visible(name)}]({visible(h.rel)}): {visible(desc)}{suffix}")
        else:
            lines.append(f"- [{visible(name)}]({visible(h.rel)}){suffix}")
    return "\n".join(lines) + "\n"


def emit_json(hits: list[Hit]) -> str:
    out = []
    for h in hits:
        out.append(
            {
                "folder": str(h.folder),
                "path": str(h.path),
                "rel": h.rel,
                "frontmatter": h.fm,
            }
        )
    return json.dumps(out, indent=2, default=str) + "\n"


def _sort_name(hit: Hit) -> str:
    """The name to sort a hit by; a name that is not text (`name: 2024`) sorts
    as text rather than stopping the query."""
    name = hit.fm.get("name")
    return (hit.path.stem if name is None else str(name)).lower()


def emit_count(hits: list[Hit]) -> str:
    return f"{len(hits)}\n"


def default_paths() -> list[Path]:
    """Default memory folders via the centralized, IDE/OS-neutral resolver
    (existence-filtered; one that cannot be looked at is kept, so it is
    reported)."""
    from memforge.paths import default_memory_paths

    return [p for p in default_memory_paths() if os.path.exists(p) or access_error(p)]


@terminal_safe
def main() -> int:
    p = argparse.ArgumentParser(
        prog="memory-query",
        description="Dynamic query layer for memory folders (Phase 1 T5).",
    )
    p.add_argument("--path", action="append", default=[], help="Folder (repeatable)")
    p.add_argument("--topic", help="Filter by topic: tag value")
    p.add_argument("--tag", help="Filter by exact tag (e.g. topic:aws)")
    p.add_argument("--type", help="Filter by frontmatter type (user|feedback|project|reference)")
    p.add_argument("--status", help="Filter by status (default: any)")
    p.add_argument("--pinned", action="store_true", help="Pinned only")
    p.add_argument("--owner", help="Filter by owner")
    p.add_argument("--tier", help="Filter by tier (index|detail)")
    p.add_argument("--sensitivity", help="Filter by sensitivity")
    p.add_argument("--last-reviewed-before", help="last_reviewed before date (YYYY-MM-DD)")
    p.add_argument("--last-reviewed-after", help="last_reviewed after date (YYYY-MM-DD)")
    p.add_argument("--updated-within-days", type=int, help="Updated within N days")
    p.add_argument("--last-d", type=int, dest="last_d", help="Shorthand for updated within N days")
    p.add_argument("--text", help="Case-insensitive substring match. Default scope "
                                   "is name + description + body (the distinctive "
                                   "recall terms live in name/description). Narrow "
                                   "with --in.")
    p.add_argument("--in", dest="text_in",
                   help="Comma-separated --text scope: any of name,description,body "
                        "(default: name,description,body). Use --in body for the "
                        "prior body-only behavior. Specific metadata fields are "
                        "matched, not raw YAML, so --text active does not hit "
                        "status: active.")
    p.add_argument("--format", choices=("markdown", "json", "count"), default="markdown")
    p.add_argument("--limit", type=int, default=0, help="Cap result count (0 = no cap)")
    args = p.parse_args()

    folders = [Path(x).resolve() for x in args.path] if args.path else default_paths()
    if not folders:
        sys.stderr.write("error: no folders specified and no defaults found\n")
        return 2

    all_hits: list[Hit] = []
    rc = 0
    for f in folders:
        err = access_error(f)
        if err is not None:
            sys.stderr.write(f"error: cannot read {f}: {err}\n")
            rc = 1
            continue
        if not os.path.exists(f):
            sys.stderr.write(f"warning: skipping nonexistent {f}\n")
            continue
        for h in discover(f):
            if matches(h, args):
                all_hits.append(h)

    all_hits.sort(key=lambda h: (_sort_name(h), h.rel))
    if args.limit > 0:
        all_hits = all_hits[: args.limit]

    if args.format == "json":
        sys.stdout.write(emit_json(all_hits))
    elif args.format == "count":
        sys.stdout.write(emit_count(all_hits))
    else:
        sys.stdout.write(emit_markdown(all_hits, matched_topic=args.topic))
    return rc


if __name__ == "__main__":
    sys.exit(main())
