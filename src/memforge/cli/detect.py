"""memforge-detect - unattended detection pass for memory hygiene findings.

Orchestrates the read-only audit primitives (audit, lint, dedup,
cluster-suggest) across both default memory folders, then:

1. Runs a cost-bounded local-LLM semantic pass to triage lessons.md entries
   against existing memory rules (catches semantic dupes that keyword matching
   misses).
2. Assembles a single prioritized findings queue at
   ~/.claude/memforge-hygiene-queue.json.

The queue is TRANSACTIONAL: items have stable IDs and open/done state.
A re-run MERGES new findings into an existing open queue and deduplicates
against already-queued items. It never clobbers in-progress work.

Priority order (spec v2, D2 resolution):
  Integrity > Duplicates > Recall-weakness > Convention-drift > Lessons

This script is READ-ONLY: it never edits memory files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Optional

from memforge._terminal import terminal_safe, visible
from memforge._programs import ProgramInFolder, find_program_outside
from memforge.bundle_view import memory_view
from memforge.cli._config import audit_limits, load_store_config
from memforge.cli._llm_dispatch import is_local_dispatcher
from memforge.cli.audit import audit_target
from memforge.discovery import (
    access_error,
    folder_is_2_0,
    is_generated_name,
    read_text_no_follow,
    walk_md_files,
    write_text_inside,
)
from memforge.paths import ARCHIVE_DIRNAMES, default_memory_paths


# ---------- queue file location ----------

DEFAULT_QUEUE = Path.home() / ".claude" / "memforge-hygiene-queue.json"

# ---------- priority ordering ----------

PRIORITY_ORDER = {
    "integrity": 0,
    "duplicates": 1,
    "recall-weakness": 2,
    "convention-drift": 3,
    "lessons": 4,
}


# ---------- stable item ID ----------

def _item_id(category: str, detail: str) -> str:
    """Stable deterministic ID for a finding.

    The same category+detail always produces the same ID so re-runs can
    dedup against already-queued items without false re-queuing.
    """
    raw = f"{category}|{detail}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# ---------- queue read / merge / write ----------

class QueueError(Exception):
    """The queue file exists but cannot be used. It is never overwritten: it
    may hold a person's work in progress."""


def _load_queue(queue_path: Path) -> list:
    """Load the existing queue. Returns [] only when there is no queue file.

    A file that cannot be read, is not JSON or is not a list raises
    QueueError, so the caller stops before it writes over it.
    """
    if not os.path.lexists(queue_path):
        return []
    try:
        # Opened without blocking and checked once opened: a pipe or a device
        # where the queue should be must not hold the run.
        fd = os.open(queue_path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise QueueError(f"cannot use the queue {queue_path}: not a regular file")
            data = json.loads(f.read().decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise QueueError(
            f"cannot use the queue {queue_path}: {visible(getattr(exc, 'strerror', None) or exc)}"
        ) from None
    if not isinstance(data, list):
        raise QueueError(f"cannot use the queue {queue_path}: it is not a JSON list")
    return data


def _usable_item(item: object) -> bool:
    """An item the merge can reason about: a mapping with a text id, a text or
    absent category and a text or absent folder. Any other item is kept as it
    is and never changed or closed."""
    return (
        isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and isinstance(item.get("category", ""), str)
        and isinstance(item.get("folder", ""), str)
    )


def _field(item: object, key: str) -> object:
    """One field of a queue item, None for an item that is not a mapping."""
    return item.get(key) if isinstance(item, dict) else None


def _same_folder(a: str, b: str) -> bool:
    return a == b or os.path.realpath(a) == os.path.realpath(b)


def _merge_into_queue(
    existing: list[dict],
    new_findings: list[dict],
    collected: Iterable[str] = (),
    skipped_folders: Iterable[str] = (),
    scanned_folders: Optional[Iterable[str]] = None,
) -> tuple[list[dict], int, int]:
    """Merge new_findings into existing queue.

    - Items already present (by id) and already done are left as done.
    - Items already present and open are left as open.
    - Items already present and resolved are re-opened: the condition is back.
    - New items not in the queue are added with status 'open'.
    - Open items in a category listed in `collected` that this run did not
      find are marked 'resolved'. Categories the run skipped are left alone,
      because absence there means "not checked", not "fixed".
    - An item whose folder was not looked at (missing or not a folder) is
      left open. Items without a "folder" field (lessons) are never
      protected by this.
    - With `scanned_folders`, an item whose folder is not one of them is left
      as it is: a run that looked at one folder says nothing about another.
    - An item the merge cannot read (see `_usable_item`) is kept as it is.

    Returns (merged_queue, added_count, skipped_count).
    """
    collected_set = set(collected)
    skipped_folders_set = set(skipped_folders)
    scanned = None if scanned_folders is None else list(scanned_folders)
    found_ids = {finding["id"] for finding in new_findings}
    usable = [item for item in existing if _usable_item(item)]
    odd = [item for item in existing if not _usable_item(item)]
    existing_ids = {item["id"]: item for item in usable}
    added = 0
    skipped = 0
    merged = []
    for item in usable:
        status = item.get("status")
        fid = item["id"]
        folder = item.get("folder")
        looked_at = (
            scanned is None
            or folder is None
            or any(_same_folder(folder, s) for s in scanned)
        )
        if (
            status == "open"
            and item.get("category") in collected_set
            and fid not in found_ids
            and folder not in skipped_folders_set
            and looked_at
        ):
            item = {
                **item,
                "status": "resolved",
                "resolved_by": "memforge-detect: condition no longer present",
            }
        elif status == "resolved" and fid in found_ids:
            item = {k: v for k, v in item.items() if k != "resolved_by"}
            item["status"] = "open"
        merged.append(item)
    for finding in new_findings:
        fid = finding["id"]
        if fid in existing_ids:
            skipped += 1
        else:
            merged.append({**finding, "status": "open"})
            added += 1
    # Sort by priority then by id for stable output.
    merged.sort(key=lambda x: (PRIORITY_ORDER.get(x.get("category", ""), 99), x["id"]))
    return merged + odd, added, skipped


def _write_queue(queue_path: Path, queue: list) -> None:
    """Atomically write the queue file.

    Uses a temp file + rename to avoid partial writes corrupting an
    in-progress editor session that may have the queue open. The temp file is
    made new, never opened where something already is: a link planted at its
    name is removed (the link, not its target) and the write goes to a file the
    run created.
    """
    tmp = queue_path.with_suffix(".tmp")
    if os.path.lexists(tmp):
        os.unlink(tmp)
    write_text_inside(
        queue_path.parent, tmp, json.dumps(queue, indent=2, ensure_ascii=False)
    )
    tmp.replace(queue_path)


# ---------- local LLM dispatcher ----------

def _default_dispatcher(targets: list[Path]) -> Optional[str]:
    """Return the first available local dispatcher executable from the
    absolute PATH entries, or None. One inside a scanned folder is refused
    with a warning, and the LLM pass is skipped."""
    for cli, extra_args in (
        ("ollama", "run gemma2:2b"),
        ("llama-cli", ""),
        ("llamafile", ""),
        ("lms", "chat"),
    ):
        try:
            path = find_program_outside(cli, *targets)
        except ProgramInFolder as exc:
            sys.stderr.write(
                f"[memforge-detect] warning: {exc}; semantic triage and dedup LLM pass will be skipped\n"
            )
            return None
        if path:
            return f"{path} {extra_args}".strip()
    return None


def _run_semantic_triage(
    lessons_entries: list[dict],
    rule_catalog: list[str],
    dispatcher: str,
    timeout_s: int = 120,
) -> dict[int, dict]:
    """Use a local LLM to classify lessons entries against the rule catalog.

    Each lessons entry gets classified as one of:
      already-captured  - semantic duplicate of an existing rule
      warrants-memory   - stands on its own; needs a dedicated memory file
      generalizes       - should fold into a SKILL or CLAUDE.md rule
      transient         - keep; does not warrant promotion

    Returns dict mapping lesson index -> triage result dict. Falls back to
    empty dict if the dispatcher fails or returns unparseable output.

    The prompt is passed on stdin, never interpolated into the shell command,
    so crafted lesson content cannot inject shell.
    """
    if not lessons_entries or not rule_catalog:
        return {}

    catalog_block = "\n".join(
        f"  RULE {i+1}: {r}" for i, r in enumerate(rule_catalog[:60])
    )
    entries_block = "\n".join(
        f"  LESSON {e['index']}: {e['text'][:200]}" for e in lessons_entries[:30]
    )
    prompt = (
        "You are auditing a developer lessons log against an existing rule catalog.\n\n"
        "EXISTING RULES:\n"
        f"{catalog_block}\n\n"
        "LESSONS TO CLASSIFY:\n"
        f"{entries_block}\n\n"
        "For each LESSON, output one JSON object per line (no markdown fences, no extra text):\n"
        '{"lesson": <index>, "class": "<already-captured|warrants-memory|generalizes|transient>", '
        '"reason": "<one sentence max>"}\n\n'
        "Prefer 'transient' when uncertain. Output ONLY the JSON lines."
    )
    try:
        proc = subprocess.run(
            dispatcher,
            shell=True,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        sys.stderr.write(
            f"[memforge-detect] semantic triage timed out after {timeout_s}s; "
            "continuing without triage\n"
        )
        return {}

    results: dict[int, dict] = {}
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
            lesson_idx = obj.get("lesson")
            if lesson_idx is not None and "class" in obj:
                results[int(lesson_idx)] = obj
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
    return results


# ---------- lessons.md parsing ----------

def _parse_lessons(lessons_path: Path) -> list[dict]:
    """Parse a lessons.md file into individual entries.

    Splits on level-2+ markdown headers. Returns list of dicts:
      {index: int, text: str}
    """
    if not os.path.isfile(lessons_path):
        return []
    text = lessons_path.read_text(encoding="utf-8", errors="replace")
    entries: list[dict] = []
    header_re = re.compile(r"^#{2,}\s+", re.MULTILINE)
    parts = header_re.split(text)
    # The first element is everything before the first ##+ header (e.g., the
    # file title line). Skip it; only content after a header is a lesson entry.
    if len(parts) > 1:
        parts = parts[1:]
    idx = 1
    for part in parts:
        stripped = part.strip()
        if not stripped or len(stripped) < 10:
            continue
        entries.append({"index": idx, "text": stripped})
        idx += 1
    return entries


def _build_rule_catalog(targets: list[Path]) -> list[str]:
    """Extract one-line rule descriptions from memory folder description fields.

    Used as the rule catalog input for the semantic lessons triage pass.
    Local read only; never sends to a network.
    """
    from memforge.frontmatter import has_frontmatter, parse

    rules: list[str] = []
    seen: set[str] = set()
    for target in targets:
        if not os.path.isdir(target):
            continue
        skip_generated = folder_is_2_0(target)
        for md in sorted(walk_md_files(target)):
            if md.name == "MEMORY.md":
                continue
            try:
                rel = md.relative_to(target)
            except ValueError:
                continue
            if rel.parts and rel.parts[0] in ARCHIVE_DIRNAMES:
                continue
            if skip_generated and is_generated_name(md.name):
                continue
            try:
                text = read_text_no_follow(md, root=target)
            except OSError:
                continue
            if not has_frontmatter(text):
                continue
            fm, _ = parse(text)
            view = memory_view(fm)
            if view.unreadable:
                continue
            fm = view.fm
            desc = str(fm.get("description", "")).strip()
            name = str(fm.get("name", "")).strip()
            if desc and name and desc not in seen:
                seen.add(desc)
                rules.append(f"{name}: {desc}")
    return rules


# ---------- child interpreters ----------

_RECALL_WEAK_MAX_SCORE = 3  # the memory-lint --min-score default: a score at or below it is recall-weak
_DEDUP_TIMEOUT_S = 1900

# Runs one package module the way `python -m` would, after replacing the
# child's import path with the one handed over on the command line.
_CHILD_BOOTSTRAP = (
    "import json, runpy, sys; "
    "sys.path[:] = json.loads(sys.argv.pop(1)); "
    "runpy.run_module(sys.argv.pop(1), run_name='__main__', alter_sys=True)"
)


def _run_module(
    module: str, args: list[str], timeout: int
) -> subprocess.CompletedProcess[str]:
    """Run a package module in a child interpreter that cannot import from the
    working directory.

    `python -m` puts the working directory first on the import path, and this
    tool is run from inside memory folders, so a module planted there would run
    as code. Isolated mode (-I) keeps the working directory, PYTHONPATH and the
    user site folder off the child's path. Isolated mode alone would also lose
    the package in a source checkout or a per-user install, so the child is
    given this process's own absolute import path: it imports exactly what this
    process imports and nothing else.
    """
    import_path = [entry for entry in sys.path if os.path.isabs(entry)]
    cmd = [
        sys.executable, "-I", "-c", _CHILD_BOOTSTRAP,
        json.dumps(import_path), module, *args,
    ]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _child_json(
    module: str, args: list[str], timeout: int, target: Path,
    partial: Optional[list[bool]] = None,
) -> Optional[list]:
    """Run a child tool and return its JSON list, or None when the child failed.

    A child that times out, cannot start, exits non-zero, or prints anything
    but a JSON list has not looked at the folder. The caller treats None as
    "not checked", never as "nothing found". When `partial` is not None, an
    exit status of 2 whose stdout parses as a JSON list appends True to
    `partial` and returns that list after logging the child's last error line.
    """
    name = module.rsplit(".", 1)[-1]
    try:
        proc = _run_module(module, args, timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        sys.stderr.write(
            f"[memforge-detect] {name} failed on {visible(target)}: {visible(exc)}\n"
        )
        return None
    if proc.returncode != 0:
        err_lines = [line for line in (proc.stderr or "").splitlines() if line.strip()]
        err = err_lines[-1] if err_lines else "no error output"
        sys.stderr.write(
            f"[memforge-detect] {name} failed on {visible(target)}: "
            f"exit {proc.returncode}: {visible(err)}\n"
        )
        if proc.returncode == 2 and partial is not None:
            try:
                parsed = json.loads(proc.stdout)
            except json.JSONDecodeError:
                return None
            if isinstance(parsed, list):
                partial.append(True)
                return parsed
        return None
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        sys.stderr.write(
            f"[memforge-detect] {name} failed on {visible(target)}: output was not JSON\n"
        )
        return None
    if not isinstance(parsed, list):
        sys.stderr.write(
            f"[memforge-detect] {name} failed on {visible(target)}: "
            "output was not a JSON list\n"
        )
        return None
    return parsed


def _mark_unchecked(unchecked: Optional[set[str]], *categories: str) -> None:
    if unchecked is not None:
        unchecked.update(categories)


# ---------- collect findings from primitives ----------

def _store_audit_settings(target: Path) -> tuple[dict, Optional[str]]:
    """The audit limits configured by the store being audited, not by the working
    folder, and the problem with its config if it has one. The loader is the
    one memory-audit uses, so the two agree on which configs are unusable."""
    cfg, problem = load_store_config(target)
    audit_cfg = cfg.get("audit", {})
    max_count, max_chars, limits_problem = audit_limits(cfg)
    if limits_problem is not None:
        problem = "; ".join(p for p in (problem, limits_problem) if p)
    return ({
        "export_tier": audit_cfg.get("default_export_tier") or None,
        "enforce_sensitivity_export_gate": bool(
            audit_cfg.get("enforce_sensitivity_export_gate", True)
        ),
        "max_always_count": max_count,
        "max_always_description_chars": max_chars,
    }, problem)


def _collect_audit_findings(targets: list[Path], unchecked: Optional[set[str]] = None) -> list[dict]:
    """Run memory-audit on each target and collect integrity + convention-drift findings."""
    import io
    from contextlib import redirect_stdout

    findings: list[dict] = []
    for target in targets:
        # A folder that cannot be looked at is audited, so the audit's
        # violation for it becomes a finding.
        if not os.path.isdir(target) and access_error(target) is None:
            continue
        buf = io.StringIO()
        try:
            settings, config_problem = _store_audit_settings(target)
            # A folder that cannot be looked at is audited as before: the audit's
            # own violation for it becomes a finding.
            if config_problem is not None and access_error(target) is None:
                # Audited with weaker settings than the store asked for, the
                # folder would read as fine. It was not checked.
                sys.stderr.write(
                    f"[memforge-detect] audit not run on {visible(target)}: "
                    f"{visible(config_problem)}\n"
                )
                _mark_unchecked(unchecked, "integrity", "convention-drift")
                continue
            with redirect_stdout(buf):
                _violation_count, blob = audit_target(
                    target,
                    stale_days=90,
                    fix=False,
                    add_defaults=False,
                    json_out=True,
                    **settings,
                )
        except Exception as exc:
            sys.stderr.write(
                f"[memforge-detect] audit failed on {visible(target)}: {visible(exc)}\n"
            )
            _mark_unchecked(unchecked, "integrity", "convention-drift")
            continue

        if blob is None:
            _mark_unchecked(unchecked, "integrity", "convention-drift")
            continue

        folder_label = target.name

        for v in blob.get("violations", []):
            findings.append({
                "id": _item_id("integrity", f"{folder_label}|{v}"),
                "category": "integrity",
                "folder": str(target),
                "detail": v,
            })

        for h in blob.get("health", []):
            if "[convention-drift]" in h:
                findings.append({
                    "id": _item_id("convention-drift", f"{folder_label}|{h}"),
                    "category": "convention-drift",
                    "folder": str(target),
                    "detail": h,
                })

    return findings


def _holds_no_memory_files(target: Path) -> bool:
    """True only when the store lists cleanly and holds no memory file dedup would read."""
    # A generated index.md or log.md is not a memory, but only in a 2.0 folder:
    # a 1.x folder may hold a memory with that name. The same rule dedup uses.
    skip_generated = folder_is_2_0(target)
    try:
        for md in walk_md_files(
            target, skip_dirs=(*ARCHIVE_DIRNAMES, ".memforge", ".git")
        ):
            if os.path.isdir(md) or not md.name.endswith(".md"):
                return False
            if md.name == "MEMORY.md":
                continue
            if md.name == "README.md" and md.parent != target:
                continue
            if skip_generated and is_generated_name(md.name):
                continue
            return False
    except OSError:
        return False
    return True


def _collect_dedup_findings(
    targets: list[Path], dispatcher: Optional[str], unchecked: Optional[set[str]] = None
) -> list[dict]:
    """Run memory-dedup on each target and collect duplicate findings."""
    if not dispatcher:
        return []
    findings: list[dict] = []
    for target in targets:
        if not os.path.isdir(target):
            continue
        # Dedup prints a sentence, not JSON, for an empty store; an empty
        # store has nothing to compare and is checked.
        if _holds_no_memory_files(target):
            continue
        partial: list[bool] = []
        groups = _child_json(
            "memforge.cli.dedup",
            ["--path", str(target), "--dispatcher", dispatcher, "--json"],
            _DEDUP_TIMEOUT_S,
            target,
            partial=partial,
        )
        if groups is None or not all(isinstance(g, dict) for g in groups):
            _mark_unchecked(unchecked, "duplicates")
            continue
        if partial:
            _mark_unchecked(unchecked, "duplicates")
        folder_label = target.name
        for g in groups:
            ids = g.get("ids", [])
            reason = g.get("reason", "")
            detail = f"ids={ids} reason={reason}"
            findings.append({
                "id": _item_id("duplicates", f"{folder_label}|{detail}"),
                "category": "duplicates",
                "folder": str(target),
                "detail": detail,
                "dup_ids": ids,
                "dup_files": g.get("files", []),
                "reason": reason,
            })
    return findings


def _collect_recall_weakness_findings(
    targets: list[Path], unchecked: Optional[set[str]] = None
) -> list[dict]:
    """Run memory-lint on each target and collect recall-weakness findings.

    Reads lint's JSON report and keeps the memories lint calls recall-weak.
    """
    findings: list[dict] = []
    for target in targets:
        if not os.path.isdir(target):
            continue
        reports = _child_json(
            "memforge.cli.lint",
            [
                "--path", str(target),
                "--json",
                "--min-score", str(_RECALL_WEAK_MAX_SCORE),
            ],
            60,
            target,
        )
        if reports is None:
            _mark_unchecked(unchecked, "recall-weakness")
            continue
        folder_label = target.name
        for report in reports:
            if not isinstance(report, dict):
                _mark_unchecked(unchecked, "recall-weakness")
                continue
            records = report.get("records")
            if not isinstance(records, list):
                _mark_unchecked(unchecked, "recall-weakness")
                continue
            for record in records:
                if not isinstance(record, dict):
                    _mark_unchecked(unchecked, "recall-weakness")
                    continue
                path = record.get("path")
                context = record.get("recall_context")
                score = context.get("score") if isinstance(context, dict) else None
                if not isinstance(path, str):
                    _mark_unchecked(unchecked, "recall-weakness")
                    continue
                # bool is an int subclass, but a bool score is not a score here
                if isinstance(score, bool) or not isinstance(score, (int, float)):
                    _mark_unchecked(unchecked, "recall-weakness")
                    continue
                if score <= _RECALL_WEAK_MAX_SCORE:
                    findings.append({
                        "id": _item_id("recall-weakness", f"{folder_label}|{path}"),
                        "category": "recall-weakness",
                        "folder": str(target),
                        "file": path,
                        "detail": f"{path}: recall_score={score}",
                        "recall_score": score,
                        "issues": record.get("findings", []),
                    })
    return findings


def _collect_cluster_findings(
    targets: list[Path], unchecked: Optional[set[str]] = None
) -> list[dict]:
    """Run memory-cluster-suggest on each target and collect rollup candidates."""
    findings: list[dict] = []
    for target in targets:
        if not os.path.isdir(target):
            continue
        records = _child_json(
            "memforge.cli.cluster_suggest",
            ["--path", str(target), "--json"],
            60,
            target,
        )
        if records is None:
            _mark_unchecked(unchecked, "convention-drift")
            continue
        folder_label = target.name
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("slug"), str) \
                    or not isinstance(record.get("members"), list) \
                    or not all(isinstance(m, str) for m in record.get("members", [])):
                _mark_unchecked(unchecked, "convention-drift")
                continue
            slug = record["slug"]
            members = record["members"]
            detail = f"[rollup-candidate] topic={slug} count={len(members)}"
            findings.append({
                "id": _item_id("convention-drift", f"cluster|{folder_label}|{slug}"),
                "category": "convention-drift",
                "folder": str(target),
                "detail": detail,
                "topic": slug,
                "members": members,
            })
    return findings


def _collect_lessons_findings(
    lessons_path: Path,
    targets: list[Path],
    dispatcher: Optional[str],
) -> list[dict]:
    """Parse lessons.md and triage entries via a local LLM semantic pass.

    When no dispatcher is available, entries are still queued with
    classification 'unclassified' so the editor skill can handle them.
    """
    entries = _parse_lessons(lessons_path)
    if not entries:
        return []

    triage_results: dict[int, dict] = {}
    if dispatcher and is_local_dispatcher(dispatcher):
        rule_catalog = _build_rule_catalog(targets)
        if rule_catalog:
            sys.stderr.write(
                f"[memforge-detect] semantic triage: {len(entries)} lessons vs "
                f"{len(rule_catalog)} rules\n"
            )
            triage_results = _run_semantic_triage(entries, rule_catalog, dispatcher)
        else:
            sys.stderr.write(
                "[memforge-detect] no rule catalog found; skipping semantic triage\n"
            )

    findings: list[dict] = []
    for entry in entries:
        idx = entry["index"]
        triage = triage_results.get(idx, {})
        classification = triage.get("class", "unclassified")
        triage_reason = triage.get("reason", "")
        detail = entry["text"][:300]
        findings.append({
            "id": _item_id("lessons", f"lessons|{idx}|{detail[:80]}"),
            "category": "lessons",
            "lessons_index": idx,
            "detail": detail,
            "classification": classification,
            "triage_reason": triage_reason,
        })
    return findings


# ---------- main ----------

@terminal_safe
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="memforge-detect",
        description=(
            "Unattended detection pass: runs audit, lint, dedup, and cluster-suggest "
            "across memory folders and optionally triages a lessons.md file via a "
            "cost-bounded local LLM. Writes a prioritized transactional findings queue. "
            "READ-ONLY: never edits memory files. Exits 1 when a check could not run "
            "(its category is reported as not checked and its open items stay open)."
        ),
    )
    p.add_argument(
        "--path", action="append", type=Path, default=[],
        help="Memory folder to scan (repeatable; overrides defaults).",
    )
    p.add_argument(
        "--lessons", type=Path, default=None,
        help="Path to lessons.md to triage (auto-detects tasks/lessons.md from cwd "
             "if not specified; skipped when not found).",
    )
    p.add_argument(
        "--no-lessons", action="store_true",
        help="Skip the lessons.md triage step entirely.",
    )
    p.add_argument(
        "--dispatcher", default=None,
        help="Local-LLM dispatcher command for semantic triage and dedup "
             "(reads prompt on stdin, writes response to stdout). "
             "Auto-detects ollama, llama-cli, or llamafile on PATH.",
    )
    p.add_argument(
        "--queue", type=Path, default=DEFAULT_QUEUE,
        help=f"Path to the findings queue file (default: {DEFAULT_QUEUE}).",
    )
    p.add_argument(
        "--dry-run", action="store_true",
        help="Print what would be queued without writing the queue file.",
    )
    p.add_argument(
        "--summary", action="store_true",
        help="Print a single-line summary suitable for end-my-week integration.",
    )
    args = p.parse_args(argv)

    targets: list[Path] = (
        [pp.expanduser().resolve() for pp in args.path]
        if args.path
        else [pp for pp in default_memory_paths() if os.path.exists(pp) or access_error(pp)]
    )
    if not targets:
        print("No memory folders found. Pass --path to specify one.")
        return 0

    # Resolve dispatcher; enforce local-only policy.
    dispatcher: Optional[str] = (
        args.dispatcher
        or os.environ.get("MEMFORGE_DETECT_DISPATCHER")
        or _default_dispatcher(targets)
    )
    if dispatcher and not is_local_dispatcher(dispatcher):
        sys.stderr.write(
            "[memforge-detect] warning: dispatcher is not a recognized local-model "
            "runner. Semantic triage and dedup LLM pass will be skipped "
            "(local-only policy enforced).\n"
        )
        dispatcher = None

    # The queue is read before anything runs: one that cannot be used stops the
    # run with the file untouched.
    queue_path: Path = args.queue.expanduser().resolve()
    try:
        loaded_queue = _load_queue(queue_path)
    except QueueError as exc:
        sys.stderr.write(f"[memforge-detect] {exc}; nothing was changed\n")
        return 1

    print(f"[memforge-detect] scanning {len(targets)} folder(s)", file=sys.stderr)
    if dispatcher:
        print(f"[memforge-detect] LLM dispatcher: {dispatcher}", file=sys.stderr)
    else:
        print(
            "[memforge-detect] no local LLM dispatcher found; "
            "semantic triage and dedup LLM pass skipped",
            file=sys.stderr,
        )

    # Collect findings from all primitives.
    unchecked: set[str] = set()
    new_findings: list[dict] = []
    new_findings.extend(_collect_audit_findings(targets, unchecked))
    new_findings.extend(_collect_dedup_findings(targets, dispatcher, unchecked))
    new_findings.extend(_collect_recall_weakness_findings(targets, unchecked))
    new_findings.extend(_collect_cluster_findings(targets, unchecked))
    # Only categories actually checked this run may auto-resolve stale items.
    collected = {"integrity", "convention-drift", "recall-weakness"}
    if dispatcher:
        collected.add("duplicates")

    if not args.no_lessons:
        lessons_path = args.lessons
        if lessons_path is None:
            for candidate in (
                Path.cwd() / "tasks" / "lessons.md",
                Path.cwd().parent / "tasks" / "lessons.md",
            ):
                if os.path.isfile(candidate):
                    lessons_path = candidate
                    break

        if lessons_path and os.path.isfile(lessons_path):
            print(
                f"[memforge-detect] triaging lessons: {lessons_path}",
                file=sys.stderr,
            )
            new_findings.extend(
                _collect_lessons_findings(lessons_path, targets, dispatcher)
            )
            collected.add("lessons")
        else:
            print(
                "[memforge-detect] lessons.md not found; "
                "pass --lessons PATH to specify (or --no-lessons to suppress this message)",
                file=sys.stderr,
            )

    # A category the run could not check must not auto-resolve its open items.
    collected -= unchecked
    if unchecked:
        sys.stderr.write(
            f"[memforge-detect] not checked this run: {', '.join(sorted(unchecked))}; "
            "open items in these categories were left as they are\n"
        )
    rc = 1 if unchecked else 0

    # Folders that were never looked at protect their own open items from
    # being auto-resolved.
    existing = loaded_queue
    missing: dict[str, bool] = {}
    for t in targets:
        if not os.path.isdir(t) and access_error(t) is None:
            missing[str(t)] = True
    if not args.path:
        for p in default_memory_paths():
            if p not in targets and not os.path.exists(p) and access_error(p) is None:
                missing[str(p)] = False
    report_folders = sorted(
        folder
        for folder, always_report in missing.items()
        if always_report
        or any(
            _field(item, "status") == "open" and _field(item, "folder") == folder
            for item in existing
        )
    )
    if report_folders:
        for folder in report_folders:
            sys.stderr.write(
                f"[memforge-detect] folder not checked (missing or not a folder): "
                f"{visible(folder)}; its open items were left as they are\n"
            )

    # Sort by priority.
    new_findings.sort(
        key=lambda x: (PRIORITY_ORDER.get(x.get("category", ""), 99), x["id"])
    )

    # Merge into existing queue (transactional: never clobber in-progress work).
    done_in_existing = sum(1 for item in existing if _field(item, "status") == "done")

    merged, added, skipped = _merge_into_queue(
        existing, new_findings, collected,
        skipped_folders=missing.keys(),
        scanned_folders=[str(t) for t in targets if str(t) not in missing],
    )
    odd_items = sum(1 for item in existing if not _usable_item(item))
    if odd_items:
        sys.stderr.write(
            f"[memforge-detect] {odd_items} queue item(s) have an id, category or "
            "folder this tool cannot read; they were kept as they are\n"
        )

    open_count = sum(1 for item in merged if _field(item, "status") == "open")
    categories: dict[str, int] = {}
    for item in merged:
        if _field(item, "status") == "open":
            cat = _field(item, "category")
            if not isinstance(cat, str):
                cat = "unknown"
            categories[cat] = categories.get(cat, 0) + 1

    if args.dry_run:
        print(f"[dry-run] would write {len(merged)} items to {queue_path}")
        print(f"  new: {added}  already-queued: {skipped}  done: {done_in_existing}")
        by_cat = ", ".join(f"{k}:{v}" for k, v in sorted(categories.items()))
        print(f"  open by category: {by_cat or '(none)'}")
        return rc

    queue_path.parent.mkdir(parents=True, exist_ok=True)
    _write_queue(queue_path, merged)

    if args.summary:
        by_cat = ", ".join(f"{k}:{v}" for k, v in sorted(categories.items()))
        not_checked = (
            f" Not checked: {', '.join(sorted(unchecked))}." if unchecked else ""
        )
        folders_not_checked = (
            f" Folders not checked: {', '.join(visible(f) for f in report_folders)}."
            if report_folders
            else ""
        )
        print(
            f"memforge hygiene: {open_count} open findings ({by_cat}).{not_checked}"
            f"{folders_not_checked} "
            "Run /memforge-curate to review."
        )
        return rc

    print("\n[memforge-detect] done.")
    print(f"  Queue: {queue_path}")
    print(f"  Open: {open_count}  Done: {done_in_existing}")
    print(f"  Added this run: {added}  Already queued: {skipped}")
    if categories:
        print("  Open by category:")
        for cat in ["integrity", "duplicates", "recall-weakness", "convention-drift", "lessons"]:
            if cat in categories:
                print(f"    {cat}: {categories[cat]}")
    print()
    print("  Run /memforge-curate to review findings one at a time.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
