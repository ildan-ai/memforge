# memory-audit-deep: recursive memory audit (Phase 1 T4).
#
# Sibling to `memory-audit` (the Python `memforge.cli.audit`, a rewrite of the
# original bash tool, which audits flat-folder structural integrity). This tool
# walks rollup subfolders and validates:
#   - UID uniqueness across the entire tree
#   - tag membership against taxonomy.yaml
#   - supersedes / superseded_by resolution
#   - broken `mem:uid` cross-references
#   - rollup README.md `last_reviewed` staleness (>90 days)
#
# ADR: 0001 §Phase 1 T4
# Spec: 0.6.x (tracks spec/VERSION; recurses rollup subfolders per
#        §"Rollup subfolders").
#
# Defaults: per-cwd memory + ~/.claude/global-memory/. Override via --path.
# Excludes archive/, .archive/ and .git/. Returns exit 1 with --strict on violations.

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
from memforge.bundle_view import memory_view
from memforge.discovery import (
    access_error,
    folder_is_2_0,
    is_generated_name,
    read_text_no_follow,
    walk_md_files,
)
from memforge.paths import ARCHIVE_DIRNAMES
from memforge.frontmatter import parse as _mf_parse  # noqa: E402

try:
    import yaml  # type: ignore
    _HAVE_YAML = True
except ImportError:
    _HAVE_YAML = False


MEM_URI_RE = re.compile(r"mem:([a-zA-Z0-9][a-zA-Z0-9_\-]*)")


@dataclass
class FileRecord:
    path: Path
    rel: str
    fm: dict = field(default_factory=dict)
    is_rollup_readme: bool = False


def parse_frontmatter(text: str) -> dict:
    """Compatibility shim. Use memforge.frontmatter.parse() in new code."""
    fm, _ = _mf_parse(text)
    return fm


def _taxonomy_candidate_paths(memforge_root: Optional[Path]) -> list[Path]:
    """Ordered candidate locations for spec/taxonomy.yaml.

    When the operator passes --memforge-root, ONLY that root is honored (an
    explicit override must not silently fall through to a packaged copy). When
    no root is given, search both the installed-package layout and the source
    tree so tag-membership enforcement works from a wheel AND from a checkout
    (craft-01: the prior single Path(__file__).parent.parent/spec path never
    existed in either layout, silently disabling the check everywhere).
    """
    if memforge_root is not None:
        return [memforge_root / "spec" / "taxonomy.yaml"]
    here = Path(__file__).resolve()
    return [
        # Installed-package data: <site-packages>/memforge/spec/taxonomy.yaml.
        here.parent.parent / "spec" / "taxonomy.yaml",
        # Source checkout: <repo-root>/spec/taxonomy.yaml (src layout, so the
        # repo root is three parents up from src/memforge/cli/audit_deep.py).
        here.parents[3] / "spec" / "taxonomy.yaml",
    ]


def find_taxonomy_path(memforge_root: Optional[Path]) -> Optional[Path]:
    """Return the first existing taxonomy.yaml candidate, or None."""
    for cand in _taxonomy_candidate_paths(memforge_root):
        if os.path.exists(cand):
            return cand
    return None


def load_taxonomy(memforge_root: Optional[Path]) -> dict:
    """Loads taxonomy.yaml from the first existing candidate location. Returns
    empty dict if not found or PyYAML missing. Use find_taxonomy_path() to
    distinguish 'not found' (path is None) from 'found but empty/unparseable'."""
    tax_path = find_taxonomy_path(memforge_root)
    if tax_path is None or not _HAVE_YAML:
        return {}
    try:
        with tax_path.open("r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except yaml.YAMLError:
        return {}


def known_namespace_values(taxonomy: dict) -> dict[str, set[str]]:
    """Returns {namespace: {canonical values + synonyms}} from the loaded
    taxonomy."""
    out: dict[str, set[str]] = {}
    namespaces = taxonomy.get("namespaces", {}) if isinstance(taxonomy, dict) else {}
    for ns, ns_def in namespaces.items():
        values: set[str] = set()
        ns_values = ns_def.get("values", {}) if isinstance(ns_def, dict) else {}
        for canonical, val_def in ns_values.items():
            values.add(canonical)
            if isinstance(val_def, dict):
                for syn in val_def.get("synonyms", []) or []:
                    values.add(syn)
        out[ns] = values
    return out


def discover_files(folder: Path, unreadable: Optional[list[str]] = None) -> list[FileRecord]:
    """Return a record for each memory file under `folder`.

    A file that cannot be read (not valid UTF-8, or refused) is appended to
    `unreadable` as a violation when the caller passes a list, so a check that
    reports clean has read every file.
    """
    out: list[FileRecord] = []
    skip = {*ARCHIVE_DIRNAMES, ".git", "__pycache__"}
    skip_generated = folder_is_2_0(folder)
    for path in sorted(walk_md_files(folder, skip_dirs=skip)):
        parts = path.relative_to(folder).parts
        if any(p in skip for p in parts):
            continue
        if path.name == "MEMORY.md":
            continue
        if skip_generated and is_generated_name(path.name):
            continue
        try:
            text = read_text_no_follow(path, root=folder)
        except (OSError, UnicodeDecodeError) as exc:
            if unreadable is not None:
                unreadable.append(f"{path.relative_to(folder).as_posix()}: cannot read file: {exc}")
            continue
        fm = parse_frontmatter(text)
        if not fm:
            continue
        view = memory_view(fm)
        if view.unreadable:
            if unreadable is not None:
                unreadable.append(
                    f"{path.relative_to(folder).as_posix()}: conflicting access labels; file not audited"
                )
            continue
        fm = view.fm
        rec = FileRecord(
            path=path,
            rel=path.relative_to(folder).as_posix(),
            fm=dict(fm),
            is_rollup_readme=(path.name == "README.md" and path.parent != folder),
        )
        out.append(rec)
    return out


def parse_date(s: str) -> Optional[date]:
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def audit(
    folder: Path,
    taxonomy_values: dict[str, set[str]],
    stale_days: int,
    tag_warnings: Optional[list[str]] = None,
) -> list[str]:
    """Returns a list of violation strings. Empty list = clean.

    A tag value the taxonomy does not list is a violation, unless the caller
    passes `tag_warnings`: those findings are then appended to that list
    instead, for a taxonomy that is a starter vocabulary rather than the
    operator's own.
    """
    violations: list[str] = []
    tag_findings = violations if tag_warnings is None else tag_warnings
    files = discover_files(folder, unreadable=violations)
    if not files:
        return violations

    by_uid: dict[str, list[FileRecord]] = {}
    all_uids: set[str] = set()
    for rec in files:
        uid = rec.fm.get("uid")
        if isinstance(uid, str) and uid:
            by_uid.setdefault(uid, []).append(rec)
            all_uids.add(uid)

    for uid, recs in by_uid.items():
        if len(recs) > 1:
            paths = ", ".join(r.rel for r in recs)
            violations.append(f"UID collision '{uid}' across: {paths}")

    for rec in files:
        tags = rec.fm.get("tags", [])
        if isinstance(tags, str):
            tags = [tags]
        if not isinstance(tags, list):
            continue
        for tag in tags:
            if not isinstance(tag, str) or ":" not in tag:
                continue
            ns, _, val = tag.partition(":")
            if ns in taxonomy_values:
                if val not in taxonomy_values[ns]:
                    tag_findings.append(
                        f"{rec.rel}: tag '{tag}' value not in taxonomy namespace '{ns}'"
                    )

    for rec in files:
        for field_name in ("supersedes", "superseded_by", "aliases"):
            refs = rec.fm.get(field_name, [])
            if isinstance(refs, str):
                refs = [refs]
            if not isinstance(refs, list):
                continue
            for ref in refs:
                if not isinstance(ref, str) or not ref:
                    continue
                if ref not in all_uids:
                    violations.append(
                        f"{rec.rel}: {field_name} references unknown UID '{ref}'"
                    )

    for rec in files:
        try:
            text = read_text_no_follow(rec.path, root=folder)
        except (OSError, UnicodeDecodeError) as exc:
            violations.append(f"{rec.rel}: cannot read file: {exc}")
            continue
        for m in MEM_URI_RE.finditer(text):
            target = m.group(1)
            if target not in all_uids:
                violations.append(f"{rec.rel}: broken mem:uid link 'mem:{target}'")

    today = date.today()
    for rec in files:
        if not rec.is_rollup_readme:
            continue
        last = rec.fm.get("last_reviewed")
        if not last:
            violations.append(f"{rec.rel}: rollup README missing last_reviewed")
            continue
        d = parse_date(last) if isinstance(last, str) else None
        if d is None:
            violations.append(f"{rec.rel}: last_reviewed='{last}' unparseable")
            continue
        delta = (today - d).days
        if delta > stale_days:
            violations.append(
                f"{rec.rel}: rollup last_reviewed {last} is {delta} days old (>{stale_days})"
            )

    return violations


def default_paths() -> list[Path]:
    """Default memory folders via the centralized, IDE/OS-neutral resolver
    (existence-filtered; one that cannot be looked at is kept, so it is
    reported)."""
    from memforge.paths import default_memory_paths

    return [p for p in default_memory_paths() if os.path.exists(p) or access_error(p)]


@terminal_safe
def main() -> int:
    p = argparse.ArgumentParser(
        prog="memory-audit-deep",
        description="v0.3.0-aware recursive memory audit (Phase 1 T4).",
    )
    p.add_argument("--path", action="append", default=[], help="Folder (repeatable)")
    p.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Exit 1 on any violation. A tag value missing from the packaged "
            "starter taxonomy is a warning and never a violation; with "
            "--memforge-root it is a violation"
        ),
    )
    p.add_argument(
        "--stale-days",
        type=int,
        default=90,
        help="Rollup last_reviewed staleness threshold (default 90)",
    )
    p.add_argument(
        "--memforge-root",
        default=None,
        help=(
            "Use <root>/spec/taxonomy.yaml as your own taxonomy and enforce it: "
            "an out-of-vocabulary tag is then a violation"
        ),
    )
    p.add_argument(
        "--allow-missing-taxonomy",
        action="store_true",
        help=(
            "Downgrade a missing/unloadable taxonomy.yaml (or absent PyYAML) "
            "from a --strict hard error to a warning. The other strict checks "
            "(UID uniqueness, broken mem:uid links, rollup staleness) still run "
            "and still gate exit status. Use when your deploy carries no "
            "namespaced tags to enforce."
        ),
    )
    args = p.parse_args()

    folders = [Path(p).resolve() for p in args.path] if args.path else default_paths()
    if not folders:
        sys.stderr.write("error: no folders specified and no defaults found\n")
        return 2

    memforge_root = Path(args.memforge_root).resolve() if args.memforge_root else None
    taxonomy = load_taxonomy(memforge_root)
    tax_values = known_namespace_values(taxonomy)

    # Distinguish "taxonomy could not be loaded" (tag-membership enforcement is
    # OFF) from "taxonomy loaded but defines no values". A partner reading
    # "clean (no violations)" must not mistake a silently-disabled check for an
    # enforced one (craft-01). Surface the skip in the report, and under --strict
    # treat it as a hard error so an installed deploy without the taxonomy data
    # fails loudly rather than green-lighting un-validated tags.
    taxonomy_loaded = find_taxonomy_path(memforge_root) is not None and _HAVE_YAML
    if not taxonomy_loaded:
        reason = (
            "PyYAML missing" if not _HAVE_YAML else "taxonomy.yaml not found"
        )
        skip_msg = (
            f"taxonomy.yaml not loaded ({reason}); tag-membership checks are "
            "SKIPPED (not enforced)"
        )
        sys.stderr.write(f"warning: {skip_msg}\n")

    total = 0
    for folder in folders:
        if not os.path.exists(folder) and access_error(folder) is None:
            sys.stderr.write(f"warning: skipping nonexistent {folder}\n")
            continue
        # The packaged taxonomy is a starter vocabulary: a value it does not
        # list is worth a warning, not a failure. A taxonomy the operator
        # points at with --memforge-root is theirs, and is enforced.
        tag_warnings: Optional[list[str]] = [] if memforge_root is None else None
        violations = audit(folder, tax_values, args.stale_days, tag_warnings)
        print(f"\n====== {visible(folder)} ======")
        if not taxonomy_loaded:
            # Make the disabled-check explicit in the per-folder report so a
            # "clean" result is never read as "tags validated".
            print(f"  NOTE: {skip_msg}")
        if not violations:
            print("  clean (no violations)")
        else:
            print(f"  VIOLATIONS ({len(violations)}):")
            for v in violations:
                print(f"    - {visible(v)}")
            total += len(violations)
        if tag_warnings:
            print(
                f"  TAG WARNINGS ({len(tag_warnings)}; not violations, not counted, "
                "never change the exit code; pass --memforge-root to enforce "
                "your own taxonomy):"
            )
            for w in tag_warnings:
                print(f"    - {visible(w)}")

    print(f"\nTotal violations: {total}")
    if args.strict and not taxonomy_loaded:
        if args.allow_missing_taxonomy:
            # Opt-out: a deploy with no namespaced tags to enforce should not be
            # forced to a hard CI failure just because the packaged taxonomy
            # data / PyYAML is absent. Warn loudly but let the other strict
            # checks decide exit status (closes recall-05).
            sys.stderr.write(
                "warning: --strict with taxonomy.yaml unloadable, but "
                "--allow-missing-taxonomy is set; tag-membership enforcement is "
                "SKIPPED and does not fail the run\n"
            )
        else:
            sys.stderr.write(
                "error: --strict and taxonomy.yaml could not be loaded; refusing to "
                "report success while tag-membership enforcement is disabled "
                "(pass --allow-missing-taxonomy to downgrade this to a warning)\n"
            )
            return 1
    if args.strict and total > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
