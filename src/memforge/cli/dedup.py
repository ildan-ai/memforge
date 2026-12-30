"""memory-dedup: flag near-duplicate entries in a memory folder via LLM.

Reports candidate pairs/groups for the user to review; never modifies files.

Defaults to --local-only mode (sends to a local model only) per the
2026-05-07 code-review-panel BLOCKER on uncontrolled cloud-LLM exfil of
catalog data. Disable with --allow-cloud-dispatcher only when the operator
has confirmed the catalog contains no sensitive content.

Per spec v0.3.0: descriptions are short, public-classification metadata.
Operators MUST NOT place PII, credentials, or other sensitive data in
description fields. memory-dedup warns on descriptions > 50 characters
(default) and refuses to ship descriptions at all in --redact-descriptions
mode.

Scope: every memory in the folder and its topic subfolders. archive/, .archive/, .memforge/ and .git/
are not read, and neither is MEMORY.md, a subfolder README.md or a subfolder file with no frontmatter.
A catalog too long for one prompt is sent in several (see --max-prompt-chars).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from memforge._terminal import terminal_safe, visible
from memforge._programs import ProgramInFolder, find_program_outside  # noqa: E402
from memforge.cli._dedup_batches import plan_batches  # noqa: E402
from memforge.discovery import access_error, folder_is_2_0, is_generated_name, read_text_no_follow, walk_md_files  # noqa: E402
from memforge.frontmatter import parse  # noqa: E402
from memforge.bundle_view import memory_view  # noqa: E402
from memforge.paths import ARCHIVE_DIRNAMES  # noqa: E402


def _default_path() -> Path:
    """Default dedup target: the global-memory folder from the centralized,
    IDE/OS-neutral resolver, falling back to the per-cwd folder, then the
    resolver's first entry. dedup scans one folder, so pick the global one."""
    from memforge.paths import default_memory_paths

    paths = default_memory_paths()
    for p in paths:
        if p.name == "global-memory":
            return p
    return paths[0] if paths else Path.home() / ".memforge" / "global-memory"


DEFAULT_PATH = _default_path()

# Dispatchers we know route to a local-only model. Anything else, in
# --local-only mode, is rejected with a clear error. Operators bring
# their own dispatcher; the patterns below recognize common local-model
# CLIs (ollama, llama.cpp, lm-studio) and a small allowlist of local-
# model aliases. To add your own local-dispatcher pattern, set the
# MEMORY_DEDUP_DISPATCHER environment variable or pass --dispatcher.
#
# Dispatcher local/cloud classification lives in the shared _llm_dispatch
# module (also used by memory-lint) and is executable-allowlist based, not a
# substring heuristic, so a cloud command that merely mentions a local model
# name cannot bypass the local-only gate. Re-exported here for back-compat.
from memforge.cli._llm_dispatch import is_local_dispatcher  # noqa: E402,F401
from memforge.recall import _access_labels, _access_ok, _sensitivity_label, _sensitivity_ok  # noqa: E402

# Cloud-egress sensitivity ceiling (dedup-sensitivity-02). Mirrors lint's
# CLOUD_SENSITIVITY_CEILING and recall's default surfacing posture: a memory above
# `internal`, or one with a restricting `access` label, is left out of a CLOUD
# prompt whole, whatever --no-redact-descriptions says. SPEC §"Expected content
# sensitivity": restricted/privileged content is out-of-bounds for cloud export.
CLOUD_SENSITIVITY_CEILING = "internal"

MAX_PROMPT_CHARS = 12000   # one prompt; a local model's context window is small
MIN_PROMPT_CHARS = 200     # below this an entry is cut until nothing is left to compare
MAX_DISPATCH_SECONDS = 1500
MAX_FAILURES_IN_A_ROW = 3


def cloud_egress_eligible(fm: dict) -> Optional[str]:
    """Return None when this memory may be shipped to a CLOUD dispatcher, or a
    machine-readable skip reason when nothing of it may be. Reuses
    recall._sensitivity_ok / _access_ok so dedup's egress filter is identical to
    recall and lint (no parallel heuristic)."""
    sens = _sensitivity_label(fm.get("sensitivity"))
    if not _sensitivity_ok(sens, CLOUD_SENSITIVITY_CEILING):
        return "sensitivity_above_ceiling"
    if not _access_ok(_access_labels(fm.get("access")), None):
        return "access_restricted"
    return None


def default_dispatcher(folder: Path) -> str:
    """Pick a dispatcher by probing the absolute $PATH entries for known
    local-model CLIs. Raises ProgramInFolder for one inside `folder`, the
    memory folder being scanned."""
    for cli, args in (
        ("ollama", "run gemma2:2b"),
        ("llama.cpp", ""),
        ("lms", "chat"),
    ):
        path = find_program_outside(cli, folder)
        if path:
            return f"{path} {args}".strip()
    # No local dispatcher on PATH. Return a placeholder that fails the
    # local-pattern check so the operator gets the helpful error message
    # instead of a confusing "command not found".
    return "no-local-dispatcher-found"


def collect_catalog(
    folder: Path,
    redact_descriptions: bool,
    warn_threshold: int,
    cloud_dispatch: bool = False,
    texts: Optional[list[str]] = None,
    withheld: Optional[list[str]] = None,
) -> tuple[list[Path], list[str], list[str]]:
    """Walk the store's .md files, extract name/type/description.

    Returns (file_paths, catalog_lines, warnings). A `texts` list, when given,
    receives one comparison string per file for local use only; it is never
    sent. When redact_descriptions
    is True, descriptions are replaced with "[redacted]" before any prompt
    construction. Warnings list flags any description longer than
    warn_threshold characters so the operator sees them on stderr before
    the dispatch.

    Cloud-egress containment (dedup-sensitivity-02): when cloud_dispatch is True,
    a memory whose `sensitivity` exceeds the ceiling, which carries a restricting
    `access` label, or whose header is missing or unreadable, is left out whole: no name,
    type, file name, description or comparison text. Each one is named in the
    warnings list (local output only) and appended to `withheld` when a list is
    given. The label filter mirrors recall._sensitivity_ok / _access_ok exactly.
    """
    files: list[Path] = []
    lines: list[str] = []
    warnings: list[str] = []

    # A generated index.md or log.md is not a memory, but only in a 2.0 folder: a
    # 1.x folder may hold a memory with that name.
    skip_generated = folder_is_2_0(folder)

    candidates = sorted(
        walk_md_files(folder, skip_dirs=(*ARCHIVE_DIRNAMES, ".memforge", ".git")),
        key=lambda p: p.relative_to(folder).as_posix(),
    )
    idx = 0
    for f in candidates:
        rel = f.relative_to(folder).as_posix()
        nested = f.parent != folder
        if f.name == "MEMORY.md":
            continue
        if skip_generated and is_generated_name(f.name):
            continue
        if nested and f.name == "README.md":
            continue
        try:
            text = read_text_no_follow(f, root=folder)
        except (OSError, UnicodeDecodeError):
            continue
        fm, _ = parse(text)
        headed = text.lstrip("\ufeff \t\r\n").startswith("---")
        if nested and not fm and not (cloud_dispatch and headed):
            continue
        if cloud_dispatch and not fm:
            # No header was read, so a label on this file cannot be seen.
            warnings.append(f"  {rel}: withheld from cloud dispatch (no header could be read)")
            if withheld is not None:
                withheld.append(rel)
            continue
        # Resolve 2.0-form frontmatter to 1.0 names; a 1.0-form file is unchanged.
        # An unreadable memory is left out entirely (it never reaches a dispatcher).
        view = memory_view(fm)
        if view.unreadable:
            if cloud_dispatch:
                warnings.append(f"  {rel}: withheld from cloud dispatch (access labels conflict)")
                if withheld is not None:
                    withheld.append(rel)
            continue
        fm = view.fm
        name = str(fm.get("name", ""))
        type_ = str(fm.get("type", ""))
        desc = str(fm.get("description", ""))

        # warn_threshold <= 0 disables the check entirely. Guard explicitly: a bare
        # `len(desc) > 0` would fire on every non-empty description, which is the
        # opposite of disabling it.
        if warn_threshold > 0 and len(desc) > warn_threshold:
            warnings.append(f"  {rel}: description is {len(desc)} chars (>{warn_threshold}); review for sensitive content")

        # Cloud-egress containment runs BEFORE the redaction flag, so it cannot be
        # overridden by --no-redact-descriptions.
        egress_skip = cloud_egress_eligible(fm) if cloud_dispatch else None
        if egress_skip:
            warnings.append(f"  {rel}: withheld from cloud dispatch ({egress_skip})")
            if withheld is not None:
                withheld.append(rel)
            continue
        if redact_descriptions:
            desc_to_ship = "[redacted: pass --no-redact-descriptions to include]"
        else:
            desc_to_ship = desc

        idx += 1
        files.append(f)
        lines.append(f"{idx} | {rel} | [{type_}] {name}: {desc_to_ship}")
        if texts is not None:
            texts.append(f"{name} {desc} {f.stem}")

    return files, lines, warnings


PROMPT_TEMPLATE = """You are auditing a personal knowledge base for near-duplicate entries.

Each entry has: id | filename | [type] name: description

CATALOG ({n} entries):
{catalog}

Task: identify groups of entries that cover the same ground and would be candidates for merging. Be CONSERVATIVE: flag only when two or more entries are genuinely redundant, not merely related. Different aspects of the same project are NOT duplicates. Related feedback rules are NOT duplicates unless they state the same rule.

Output ONLY a JSON array of objects, nothing else. Each object has:
- "ids": array of two or more catalog IDs that appear duplicative
- "reason": one-sentence explanation of the overlap

If no duplicates exist, output the empty array: []

Example output:
[{{"ids":[3,14],"reason":"Both entries describe the same meeting reschedule."}}]
"""


def _ask(dispatcher: str, prompt: str) -> Optional[list]:
    # shell=True executes the OPERATOR-supplied dispatcher string verbatim
    # (dedup-shell-injection-06). The prompt (which may carry hostile memory
    # descriptions) is passed on STDIN, never interpolated into the command, so
    # crafted memory content cannot inject shell. The dispatcher string itself
    # comes from --dispatcher / MEMORY_DEDUP_DISPATCHER / probed PATH, all
    # operator-controlled and trusted as such; treat env/flag values as trusted.
    try:
        proc = subprocess.run(
            dispatcher,
            shell=True,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except subprocess.TimeoutExpired:
        sys.stderr.write("error: dispatcher timed out after 300s\n")
        return None

    response = proc.stdout.strip()
    if not response:
        sys.stderr.write(
            f"error: dispatcher returned no output. Check '{dispatcher}' is callable.\n"
            f"       stderr: {proc.stderr.strip()[:200]}\n"
        )
        return None

    json_text = re.sub(r"^```(?:json)?\s*$", "", response, flags=re.MULTILINE).strip()
    if json_text.endswith("```"):
        json_text = json_text[:-3].rstrip()

    try:
        groups = json.loads(json_text)
        if not isinstance(groups, list):
            raise ValueError("response is not a JSON array")
    except (json.JSONDecodeError, ValueError) as e:
        sys.stderr.write(f"warning: response was not valid JSON ({e}). Raw response:\n----\n{response}\n----\n")
        return None

    return groups


def _id_list(group: dict) -> list:
    """The group's ids, or an empty list when the model sent something else."""
    ids = group.get("ids")
    return ids if isinstance(ids, list) else []


def _filter_batch_groups(answer: list, batch_ids: list[int]) -> list[dict]:
    """Keep well-formed groups whose ids belong to this batch, dropping repeats."""
    allowed = set(batch_ids)
    seen: set[frozenset[int]] = set()
    kept_groups: list[dict] = []
    for g in answer:
        if not isinstance(g, dict):
            continue
        kept: list[int] = []
        for i in _id_list(g):
            try:
                value = int(i)
            except (TypeError, ValueError, OverflowError):
                continue
            if value in allowed:
                kept.append(value)
        if len(kept) < 2:
            continue
        key = frozenset(kept)
        if key in seen:
            continue
        seen.add(key)
        kept_groups.append({"ids": kept, "reason": g.get("reason", "")})
    return kept_groups


@terminal_safe
def main() -> int:
    parser = argparse.ArgumentParser(
        prog="memory-dedup",
        description=__doc__.split("\n\n", 1)[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
SECURITY: This tool ships memory metadata to an LLM. By default it runs
in --local-only mode (only local models accepted) and --redact-descriptions
mode (only filename + name + type sent, not description body). Override
both flags only when the catalog has been confirmed free of sensitive
content. See SPEC.md §sensitivity-and-redaction.
""",
    )
    parser.add_argument("--path", type=Path, default=DEFAULT_PATH,
                        help="Memory folder to scan, topic subfolders included "
                             "(default: the global-memory folder). archive/ is not read.")
    parser.add_argument("--max-prompt-chars", type=int, default=MAX_PROMPT_CHARS,
                        help="Most characters of catalog in one prompt (default: %(default)s).")
    parser.add_argument("--dispatcher", default=None,
                        help="Command that reads prompt on stdin, prints response on stdout")
    parser.add_argument("--allow-cloud-dispatcher", action="store_true",
                        help="OPT-IN: allow cloud-tier LLM dispatchers (default: refuse). "
                             "Restricted, privileged and access-labelled memories are never "
                             "sent to one.")
    parser.add_argument("--no-redact-descriptions", action="store_true",
                        help="OPT-IN: send description bodies to the LLM (default: redact). "
                             "Only enable when descriptions are confirmed PII/credential-free.")
    parser.add_argument("--description-warn-threshold", type=int, default=0,
                        help="Warn when descriptions exceed this many characters. "
                             "Default 0 (disabled). The old default of 50 flagged "
                             "essentially every file in a real corpus, which is noise, "
                             "not signal: `description` is the authoritative recall text "
                             "and is SUPPOSED to be descriptive. The MEMORY.md pointer "
                             "hook is derived from it by deterministic truncation, so a "
                             "long description costs nothing at the index. Set a positive "
                             "value to re-enable the check.")
    parser.add_argument("--json", action="store_true",
                        help="Print the raw JSON verdict from the LLM")
    args = parser.parse_args()
    if args.max_prompt_chars < MIN_PROMPT_CHARS:
        parser.error(f"--max-prompt-chars must be at least {MIN_PROMPT_CHARS}")

    target: Path = args.path.expanduser().resolve()
    err = access_error(target)
    if err is not None:
        sys.stderr.write(f"error: cannot read {target}: {err}\n")
        return 2
    if not os.path.isdir(target):
        sys.stderr.write(f"error: path not a directory: {target}\n")
        return 2

    try:
        dispatcher = (args.dispatcher or os.environ.get("MEMORY_DEDUP_DISPATCHER")
                      or default_dispatcher(target))
    except ProgramInFolder as exc:
        sys.stderr.write(f"error: {exc}; refusing to run it\n")
        return 2

    if not args.allow_cloud_dispatcher and not is_local_dispatcher(dispatcher):
        sys.stderr.write(
            "error: dispatcher does not match a known local-model pattern.\n"
            f"       dispatcher: {dispatcher}\n"
            "       This tool defaults to --local-only mode to prevent uncontrolled\n"
            "       data exfil to cloud LLMs. To proceed:\n"
            "         1. Use a local dispatcher (route --task memory-dedup, ollama, etc), OR\n"
            "         2. Pass --allow-cloud-dispatcher AFTER confirming the catalog\n"
            "            has no sensitive content (no credentials, no PII, no privileged data).\n"
        )
        return 2

    redact = not args.no_redact_descriptions

    # A cloud dispatch is one that left the local-only gate: the operator passed
    # --allow-cloud-dispatcher AND the dispatcher is not a recognized local
    # runner. Only then does the per-memory sensitivity/access egress filter
    # apply (a local model never leaves the box). (dedup-sensitivity-02)
    cloud_dispatch = args.allow_cloud_dispatcher and not is_local_dispatcher(dispatcher)

    texts: list[str] = []
    withheld: list[str] = []
    files, catalog_lines, warnings = collect_catalog(
        target,
        redact_descriptions=redact,
        warn_threshold=args.description_warn_threshold,
        cloud_dispatch=cloud_dispatch,
        texts=texts,
        withheld=withheld,
    )
    note = f"{len(withheld)} withheld from the cloud model and not compared" if withheld else ""
    if note:
        sys.stderr.write(f"  {note}\n")
    if not files:
        for w in warnings:
            sys.stderr.write(w + "\n")
        if not note:
            print(f"No memory files found in {target}")
        elif args.json:
            print("[]")
        else:
            print(f"Nothing was sent: {note}.")
        return 0

    if warnings:
        sys.stderr.write("⚠ warnings (review before dispatch):\n")
        for w in warnings:
            sys.stderr.write(w + "\n")
        sys.stderr.write("\n")

    sys.stderr.write(
        f"Scanning {len(files)} entries in {target}\n"
        f"  via: {dispatcher}\n"
        f"  local-only: {not args.allow_cloud_dispatcher}\n"
        f"  redact-descriptions: {redact}\n\n"
    )

    if len("\n".join(catalog_lines)) >= args.max_prompt_chars:
        # A prompt holds at least a pair, so no one entry may fill more than half.
        half = max(args.max_prompt_chars // 2 - 1, 0)
        catalog_lines = [line[:half] for line in catalog_lines]
    batches = plan_batches(catalog_lines, texts, args.max_prompt_chars)
    whole = len(batches) == 1 and len(batches[0]) == len(files)
    sent = len({i for batch in batches for i in batch})
    if not whole:
        sys.stderr.write(
            f"  prompts: {len(batches)}, holding {sent} of {len(files)} entries (likely pairs only; "
            "notes that share few words are not compared)\n\n"
        )

    started = time.monotonic()
    failed = 0
    failures_in_a_row = 0
    groups: list = []
    for batch in batches:
        if ((time.monotonic() - started) >= MAX_DISPATCH_SECONDS
                or failures_in_a_row >= MAX_FAILURES_IN_A_ROW):
            failed += 1
            continue
        ids = [i + 1 for i in batch]
        catalog = "\n".join(catalog_lines[i] for i in batch)
        prompt = PROMPT_TEMPLATE.format(n=len(batch), catalog=catalog)
        answer = _ask(dispatcher, prompt)
        if answer is None:
            failed += 1
            failures_in_a_row += 1
            continue
        failures_in_a_row = 0
        if whole:
            groups.extend(answer)
        else:
            groups.extend(_filter_batch_groups(answer, ids))

    for g in groups:
        if not isinstance(g, dict):
            continue
        group_files: list[str] = []
        for i in _id_list(g):
            try:
                idx = int(i) - 1
            except (TypeError, ValueError, OverflowError):
                continue
            if 0 <= idx < len(files):
                group_files.append(files[idx].relative_to(target).as_posix())
        g["files"] = group_files

    if failed > 0:
        if failed == len(batches):
            return 2
        sys.stderr.write(
            f"error: {failed} of {len(batches)} prompts were not answered; these results are partial\n"
        )

    if args.json:
        print(json.dumps(groups, indent=2))
        return 2 if failed > 0 else 0

    if note:
        print(f"{note}.")
    if not groups:
        if failed == 0 and whole:
            print(f"No near-duplicates flagged across {len(files)} entries.")
        elif failed == 0 and batches:
            print(f"No near-duplicates flagged in {sent} of {len(files)} entries sent to the model.")
        elif failed == 0:
            print(f"No likely pairs among {len(files)} entries; nothing was sent to the model.")
        return 2 if failed > 0 else 0

    print(f"Candidate duplicate groups ({len(groups)}):\n")
    for g in groups:
        ids = g.get("ids", [])
        reason = g.get("reason", "")
        names: list[str] = []
        for i in ids:
            try:
                idx = int(i) - 1
                if 0 <= idx < len(files):
                    names.append(files[idx].relative_to(target).as_posix())
            except (TypeError, ValueError, OverflowError):
                continue
        if not names:
            continue
        print(f"- {', '.join(str(i) for i in ids)}")
        print(f"    files: {', '.join(visible(n) for n in names)}")
        print(f"    reason: {visible(reason)}")
        print()

    print("Review each group and decide: merge, keep both, or drop one.")
    print("memory-dedup never edits memory files; it only surfaces candidates.")
    return 2 if failed > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
