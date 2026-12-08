---
name: consolidate-memory
description: Review and clean up MemForge folders. Runs memory-audit + memory-dedup on configured folders, presents findings, and applies fixes one at a time with the user's approval. Invoke on "/consolidate-memory", "clean up memory", "review memory", "consolidate memory", "memory health check", or equivalent.
---

# Consolidate Memory

Periodic housekeeping pass over the MemForge folders. Runs the audit + dedup tools, surfaces every actionable finding, and applies approved fixes one at a time. Never batch-edits; the user approves each change.

Distinct from session-handoff workflows, which operate on episodic resume folders, not on the semantic memory folders.

## Scope

Operates on these folders by default (the MemForge tooling defaults):

- `~/.claude/projects/<project>/memory/` (per-cwd memory; Claude Code names `<project>` after the project path with every character other than an ASCII letter or digit replaced by `-`)
- `~/.claude/global-memory/` (global memory)

The user may scope to a single folder with "just global memory" or "just the per-cwd memory" at invocation time, or pass an explicit `--path` to either tool.

## Steps

1. **Detect each folder's form.** Read `spec_version` in `<dir>/.memforge/config.yaml`. Major version 2 is a 2.0 store; a lower value or no config is a 1.x store. The form changes how a memory is retired and which tools may write (see Guardrails). Say the form for each folder when you present the review list. If `spec_version` does not parse, or its major version is higher than 2, stop for that folder and tell the user: the tools refuse it, and nothing should be written until it is fixed.

2. **Run `memory-audit`.** For each target folder, run `memory-audit --path <dir> --strict` via Bash. Capture violations and health warnings.

3. **Run `memory-dedup`.** For each target folder, run `memory-dedup --path <dir>` via Bash. Capture any candidate duplicate groups. (`memory-dedup` defaults to local-only mode; the user must opt in to a cloud dispatcher.)

4. **Build a consolidated review list.** Group the findings by folder, then by category:
   - **Integrity** (must-fix): orphan files, orphan pointers, missing frontmatter, invalid types, empty bodies, `MEMORY.md` cap violations.
   - **Health** (should-fix): feedback / project memories missing `**Why:**` or `**How to apply:**`, stale files (over 90 days mtime).
   - **Dedup** (judgment call): candidate duplicate groups flagged by the LLM.

   Show the user the list grouped this way before proposing any action.

5. **Work through findings one at a time.** For each finding:
   - Propose a specific fix (for example, "delete the orphan pointer `foo.md` from global MEMORY.md line 42" or "merge `feedback_A.md` into `feedback_B.md` and retire `feedback_A.md` (by the store's form, see Guardrails)").
   - Ask the user: apply, modify, or skip.
   - If apply: edit the file(s) directly (the auto-commit hook captures each change). In a 2.0 store edit the `x-memforge-` keys, never the OKF fields computed from them (`title`, `status`, `superseded_by`). The lifecycle keys `x-memforge-superseded-by`, `x-memforge-replaces` and `x-memforge-decision-topic`, and setting `x-memforge-status` to `superseded`, change only through `memforge-resolve`, never by hand.
   - If modify: incorporate the user's adjustment, then apply.
   - If skip: move on.

   **Never batch-apply fixes.** One at a time; wait for the user's call.

6. **Re-run `memory-audit --strict` at the end.** Confirm zero integrity violations. If any remain, flag them and ask how to proceed.

## Guardrails

- **Never delete a memory file.** Retire it, and how depends on the folder's form:
  - **1.x store:** move it to `<folder>/archive/` so the entry is excluded from audit recursion but stays recoverable (the spec has the generator do this move, but no shipped generator archives them today, so move by hand only with the user's approval). Set its status first: a live member of a decision-topic group that is moved straight into `archive/` counts as deleted (audit BLOCKER). A memory replaced by a newer one is retired with `memforge-resolve <decision_topic>`; a memory whose premise no longer applies gets `status: dropped`.
  - **2.0 store:** leave the file where it is; do not move anything into `.archive/` (it only holds files a 1.x generator archived). A memory replaced by a newer one: run `memforge-resolve <decision_topic>` (add `--dry-run` first to preview, `--winner-uid <uid>` to pick the winner). Never hand-set `superseded` or `superseded_by`. A memory whose premise no longer applies and has no replacement: set `x-memforge-status: dropped`, with the commit message prefix `memforge: drop <reason>` where you control the message (advisory). MemForge shows the file as deprecated to OKF tools on the next save.
  - **Tools a 2.0 store refuses:** `memory-promote`, `memory-rollup`, `memory-frontmatter-backfill --apply`, `memory-link-rewriter upgrade` and `memory-audit --add-defaults` change nothing on a 2.0 store. Do not propose them there. Reverting with `memforge migrate --revert` is the user's decision, never yours.
- **Never auto-merge duplicates.** Dedup verdicts are judgment calls; the user decides every merge.
- **Respect the auto-commit hook.** Every `Write` / `Edit` inside a memory folder produces a git commit via the PostToolUse hook. Don't bypass it with `git commit --amend` or `--no-verify`; the commit-per-change is the audit trail.
- **No new frontmatter without intent.** If you're backfilling `**Why:**` / `**How to apply:**` lines, ask the user what the actual reason was; don't invent one from context.

## When NOT to invoke

- Mid-task context reset: use a session-save / handoff workflow instead.
- Fresh audit result with no violations and no dedup candidates: nothing to consolidate; tell the user the folder is clean.

## Related

- `tools/memory-audit`: integrity + health checks driving step 2.
- `tools/memory-dedup`: LLM-backed dedup driving step 3.
- `tools/memory-promote`: use this if a finding is "this is cross-folder, should be global"; promotes per-cwd → global with pointer fixup. 1.x stores only; a 2.0 store refuses it.
- `memforge-resolve`: records a supersession (the winner stays active, the others become superseded). Use it instead of moving or hand-editing.
- `docs/migrating-to-2.0.md`: what changes in a 2.0 store, including the archive folder.
- `spec/SPEC.md`: canonical format reference. Every fix should leave the folder conformant.
