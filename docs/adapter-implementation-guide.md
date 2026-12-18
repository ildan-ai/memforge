# MemForge adapter implementation guide

**Status:** informative (not normative).
**Spec target:** v0.4.0+ (commit trust: v1.0.0).

This guide is for adapter authors integrating MemForge into a coding agent, IDE, CLI, or web UI. It covers UX patterns, deployment guidance, and a conformance test approach. The normative spec lives in [`spec/SPEC.md`](../spec/SPEC.md); this document explains how to implement it cleanly across user surfaces.

## Audience

You are writing or maintaining one of:

- A Claude Code skill, Cursor rule, Continue.dev slash command, Aider macro, vim/emacs plugin, web UI, or any other surface that wraps the resolve operation.
- A CI integration that runs `memory-audit` on a memory repo.
- A new adapter for a memory-storage backend (different filesystem layout, cloud sync, etc.) that still produces v0.4-conformant data.

If you're an end user just running `memforge-resolve` from the shell, you don't need this document.

## The two contracts an adapter touches

1. **The data contract.** What's on disk: frontmatter shape, `MEMORY.md` fenced blocks, `.memforge/snoozes/<topic>.yaml`, `.memforge/config.yaml`, and the integrity invariants `memory-audit` enforces.
2. **The operation contract.** What a resolve, snooze, alias-edit, or config-edit does on disk and in git history (commit message prefix, scope, atomic commit).

Adapters implement UX on top of these contracts. UX is non-normative; the contracts are normative. As long as your adapter produces conformant data and operations, your users get the spec's authority guarantees regardless of UX idiom.

## Implementation surfaces

### CLI reference (load-bearing)

The package ships these binaries (after `pip install ildan-memforge`):

- `memforge-resolve <topic> [--memory-root <store>]` - runs the resolve operation. Interactive by default; non-interactive via `--winner-uid <uid>`. Writes the atomic `memforge: resolve <topic>` commit. Without `--memory-root` it searches the folders `memforge paths` prints, not the current folder, and when the group is elsewhere it prints `no live members of decision_topic '<topic>' found.` and exits 0. An adapter passes `--memory-root <store>` every time.
- `memory-audit` - runs Tier 1 + Tier 2 audit. Use as a CI gate.
- `memforge-migrate-claim-block [--memory-root <store>]` - rewrites legacy per-group `status:` to canonical `state:` in `MEMORY.md`. One-shot fixer for v4-shape data. Without `--memory-root` it searches the folders `memforge paths` prints, not the current folder.
- `memory-promote`, `memory-rollup`, `memory-cluster-suggest`, `memory-link-rewriter`, etc. - pre-existing v0.3.x tools that work unchanged.

Every other adapter is, ideally, a thin wrapper over these binaries. If your UX is shell-able, just shell out.

### Claude Code skill

The repo's `adapters/claude-code/skills/consolidate-memory/` skill runs `memory-audit` and `memory-dedup` and applies fixes one at a time. No shipped skill wraps `memforge-resolve`. A skill that does would walk the memory folders to find competing-claim groups, ask the operator to pick a winner in chat, then run `memforge-resolve <topic> --memory-root <store> --winner-uid <picked-uid>`. The CLI handles all mutations + commit.

The trigger phrasing in a skill's description tells Claude when to invoke it (for such a skill, `resolve competing claims on <topic>`). Adapt for your terminology.

### Cursor / Continue.dev / Aider

These tools support project-level slash commands or rules. Add a project rule that runs `memforge-resolve <topic> --memory-root <store>` (interactive) or implement a slash command that prompts for the topic + winner inside the tool's chat UI, then invokes `memforge-resolve <topic> --memory-root <store> --winner-uid <picked-uid>`.

### Plain shell, vim, emacs

Direct invocation is fine. Nothing to wrap.

### Web UI

POST-to-shell pattern. The button POSTs `{topic, winner_uid}` to a server-side handler that invokes `memforge-resolve <topic> --memory-root <store> --winner-uid <uid>`. Running the handler in the store's working tree is not enough: without `--memory-root` the command searches the folders `memforge paths` prints, not the working folder, and exits 0 with `no live members` when the group is elsewhere, so the handler would report success and resolve nothing.

## UX patterns for the resolve operation

When you build a UI for `memforge-resolve`, follow these patterns:

### 1. Refuse to silently auto-resolve

**Never pick a winner without explicit operator confirmation.** This is the single most important UX rule. The whole point of the resolve operation is operator-mediated; an adapter that auto-resolves breaks the contract.

Acceptable: suggest a winner ("the most recently updated member, by the same owner, with the strongest body content"). Then ask. Don't just apply.

### 2. Surface every live member side-by-side

Show: `uid`, `owner`, `updated`, the first non-empty body line (truncated), and the file path. Operators decide based on body content; don't hide it.

Sort: most-recently-updated first. Tie-break by `uid` ascending.

### 3. Offer "write a new memory" as an option

Sometimes the right resolution isn't to pick an existing claim but to write a synthesis. Your UX should support this. The new memory must inherit the same `decision_topic` and list every prior member's UID in `replaces:`.

### 4. Confirm before committing

After mutations are applied but before the atomic commit fires, show the operator a one-line summary: `winner=<uid>, superseded=<uids>, snooze deleted: <yes/no>`. Last chance to abort.

### 5. After commit: run audit

Always run `memory-audit --path <root>` after a resolve. Expect zero new BLOCKERs. If any fire, surface them - the resolve ran but the result has a problem the spec catches.

The resolve commit may not touch `MEMORY.md` (post-condition 4), so right after it the index still lists both members and its competing-claims block still says `state: competing`. Run `memory-index-gen` as the next, separate step: it clears the block and keeps a pointer for the superseded member, because every `tier: index` file outside `archive/` needs one whatever its status (integrity invariant 7). `memory-audit --strict` passes both before and after that step. Do not move the superseded file to `archive/` by hand: in 1.0.0 audit then reports the winner's `replaces:` as dangling, an integrity violation, so `memory-audit --strict` fails. The 2.0 audit looks up a `replaces` target under `archive/` or `.archive/` by uid and does not report it dangling; on a 2.0 store, deprecated memories stay in place and `archive/` is `.archive/`.

### 6. Interaction with snooze

If the topic has an active snooze, the competing-claim block is suppressed (operators see only a "snoozed" line, not the full block). Two options for handling this in the UX:

- **Block resolve while snoozed**: refuse the resolve operation; surface the snooze to the operator and prompt for cancellation first. Strict.
- **Allow resolve to override snooze**: the resolve commit deletes the snooze file as part of its atomic transaction. Permissive.

The spec allows both. Pick the one that matches your operator's expectations. Default to strict.

## Deployment guidance

The spec acknowledges that Tier 2 (commit-log) audit invariants can be partially evaded by a writer with force-push privileges who rewrites the commits that hold a violation, or the whole history. Tier 1 (HEAD-pure) invariants survive force-push, but a sophisticated rewrite can produce a HEAD that satisfies all Tier 1 rules while erasing the commit-log evidence of how it got there.

The mitigation is at the git provider, not in MemForge. If your deployment has any of: untrusted writers, multi-tenant memory repos, regulated content, or any setting where adversarial writers are a realistic threat, configure the canonical branch with:

1. **Branch protection** - no force-push on the canonical branch; require pull-request review.
2. **Required signed commits** - author identity is harder to forge.
3. **Required status checks** - `memory-audit` runs on every PR + on the canonical branch tip; PR cannot merge if audit fires BLOCKERs.

### Secure-mode adapter conformance (informative)

Adapters MAY claim secure-mode conformance. A secure-mode adapter MUST:

1. At startup, detect (via the git provider's API where available) whether the canonical branch has the three protections above.
2. Emit a startup MAJOR if any is missing.
3. Refuse to perform any resolve operation if branch protection is absent. Operator override via `--insecure` flag, recorded in commit metadata.

Implementation note: GitHub, GitLab, and Bitbucket each have different branch-protection APIs. A reference implementation for GitHub via the `gh` CLI:

```bash
gh api "repos/$REPO/branches/$BRANCH/protection" \
  --jq '.required_pull_request_reviews and .required_signatures.enabled and .allow_force_pushes.enabled == false'
```

Adapters that do NOT claim secure-mode MUST emit an informative startup notice: "Operating without git-layer protection; Tier 2 audit guarantees reduced. Solo-operator deployments are explicitly not in secure mode."

Solo-operator deployments running without branch protection are explicitly OK to run; the operator accepts the residual force-push threat as part of running solo. Don't refuse to start in solo mode just because branch protection is missing - that's a false-positive.

#### Secure-mode sensitivity enforcement (v0.4.0+)

A secure-mode adapter additionally MUST (these are obligations 4 through 6, in addition to the three listed above):

- Run `memory-audit --export-tier=<level> --strict` as a CI / pre-export gate when the adapter exports memory to any external surface. The level is whatever the adapter's destination accepts. The gate fails BLOCKER on any file whose declared `sensitivity` exceeds `<level>`. Privileged-tier files always block when the gate runs, regardless of `audit.enforce_sensitivity_export_gate` config.
- Run `memory-dlp-scan --strict` (default `dlp.enforce_sensitivity_cross_check: true`) before any export. The cross-check emits a BLOCKER `sensitivity_label_mismatch` finding when body content's implied tier exceeds the declared label. The check cannot be disabled when implied tier is `privileged`.
- Pass the conformance suite at `tests/conformance/sensitivity/`. Five scenarios: `export_tier_public`, `export_tier_internal`, `export_tier_restricted`, `export_tier_privileged`, `label_mismatch_blocked`. Adapter authors run `pytest tests/test_conformance_sensitivity.py` to verify (the fixtures live under `tests/conformance/sensitivity/`; the test module that drives them is `tests/test_conformance_sensitivity.py`). The tests ship in the source distribution and the repository, not in the wheel that `pip install ildan-memforge` installs: run them from a clone or an unpacked sdist, with `pytest` installed.

Operators MAY disable the export-tier gate or the DLP cross-check at non-privileged levels by setting `audit.enforce_sensitivity_export_gate: false` and / or `dlp.enforce_sensitivity_cross_check: false` in `.memforge/config.yaml`. Privileged enforcement is a hard floor that no config knob can override.

## Conformance test approach

Before declaring your adapter v0.4-conformant, run the following test scenarios. All produce known states the spec catches; passing tests verify that your UX surfaces the right data and that mutations land in the right commit shape.

### T1 - Two competing memories, pick existing winner

1. Create two memories with the same `decision_topic`, both `status: active`.
2. Invoke your adapter's resolve flow.
3. Operator picks member 1 as winner.
4. **Assert**: post-state has member 1 active, member 2 superseded with `superseded_by: [member-1-UID]`, member 1's `replaces:` lists member 2's UID, both have `ever_multi_member: true`, single commit with message `memforge: resolve <topic>`, `memory-audit --strict` passes, and passes again after `memory-index-gen`, whose `MEMORY.md` still points at member 2 and has no competing-claims block for the topic.

### T2 - Two competing memories, write new winner

1. Same setup as T1.
2. Operator picks "write new memory" with body content.
3. **Assert**: post-state has the new memory active with `decision_topic == <topic>` and `replaces: [m1-UID, m2-UID]`; m1 and m2 superseded with `superseded_by: [new-UID]`; commit message and audit as above.

### T3 - Single live member (no-op)

1. One memory with `decision_topic: foo`, `status: active`. No competing members.
2. Invoke resolve flow.
3. **Assert**: adapter exits cleanly with "nothing to resolve" message; no mutations applied; no commit.

### T4 - Snooze present (strict mode)

1. Two competing memories + a snooze file at `.memforge/snoozes/<topic>.yaml` with `snoozed_until` in the future.
2. Invoke resolve flow.
3. **Assert**: adapter refuses to proceed (in strict mode); surfaces the snooze; operator prompted to cancel snooze first.

### T5 - Cross-root members (must error)

1. Place one member in `~/.memforge/global-memory/` and one member in `~/.memforge/memory/`, same `decision_topic`.
2. Invoke resolve flow.
3. **Assert**: adapter errors with "members span multiple memory roots"; cross-root resolution out of scope for v0.4.

### T6 - Audit catches asymmetric supersession

1. Manually edit a member of a `decision_topic` group: `status: superseded` with `superseded_by: [does-not-exist]`.
2. Run `memory-audit --path <store>`.
3. **Assert**: BLOCKER fires citing the dangling reference. A memory with no `decision_topic` is not checked by `memory-audit`; `memory-audit-deep` reports its dangling `superseded_by`.

### T7 - Audit catches alias non-mutuality

1. Anchor of topic A lists topic B in `topic_aliases:`. Anchor of topic B does NOT list A.
2. Run `memory-audit --path <store>`.
3. **Assert**: WARN fires; alias is inactive; both groups continue to be treated as separate.

### T8 - Migrate-claim-block on legacy data

1. Hand-craft a `MEMORY.md` with `status: competing` (legacy v4 shape) at the per-group level inside the fenced block.
2. Run `memforge-migrate-claim-block --memory-root <store>`. Without `--memory-root` it searches the folders `memforge paths` prints, not the current folder, and reports `No legacy per-group status: lines found.` for any other store.
3. **Assert**: per-group `status:` rewritten to `state:`; per-member `status:` (under `members:`) untouched; running again is a no-op.

A reference test fixture set is at `tests/conformance/sensitivity/` (covers spec §"Sensitivity enforcement (v0.4.0+)" with five scenarios: `export_tier_public`, `export_tier_internal`, `export_tier_restricted`, `export_tier_privileged`, `label_mismatch_blocked`). From a clone or an unpacked sdist (the wheel holds no tests), run `pytest tests/test_conformance_sensitivity.py` to verify your secure-mode adapter honors the export-tier gate and the DLP label-vs-implied-tier cross-check. Adapters claiming secure-mode MUST pass all five.

## Authority threat model summary (for adapter authors)

If you're integrating MemForge as the substrate for a multi-agent system, you should understand the threat model. Short version:

- Tier 1 invariants are HEAD-pure. They survive any history rewrite. If your adapter trusts `memory-audit`'s pass on HEAD, you can trust the data shape.
- Tier 2 invariants depend on git history. Force-push erases history. Defending against force-push is the git provider's job (branch protection + signed commits). `memforge sync` also refuses a rewrite of history it already verified.
- Solo-operator deployments accept the residual force-push threat. Multi-writer / regulated / adversarial deployments must enable secure-mode.
- The resolve operation is the only path that mutates resolution state. All other writes are advisory until the resolve operation ratifies them.
- `created_by` on snoozes is best-effort provenance. Pure git allows author amend; adapters seeking unforgeable provenance should require signed commits.

## Write-boundary gate (v0.7.0)

The **validate operation** (`memory-validate`, spec §"Write-validation operation") is the agent-neutral pre-write gate. Its job: reject a memory file whose frontmatter does not parse as a YAML mapping (the recurring unquoted-colon break, integrity invariant 27) at the write boundary, instead of letting it sail in and surface later as a `memory-audit` failure. Every adapter wires the SAME one-line check; no adapter reimplements YAML parsing.

Before v0.7.0 this gate could only be a Claude-Code-specific PreToolUse hook, which did nothing for a Cursor / Cline / Aider / Copilot / Codex user. The portable replacement is this operation. Wire it once for your surface.

### Where to gate: three tiers

Pick the strongest tier your surface supports. Most adapters can do at least Tier B.

| Tier | When it fires | Rejects the bad write before… | Available on |
|------|---------------|-------------------------------|--------------|
| **A - pre-write** | before the bytes reach disk | …the file is ever written | surfaces with a true pre-write hook (Claude Code `PreToolUse`) |
| **B - pre-commit** | when the change is staged for commit | …it enters git history | **every** adapter (all version via git: CC auto-commit, `memory-watch`, Aider native) |
| **C - on-save / advisory** | after the write, in the editor | nothing; surfaces inline | editor-on-save integrations |

Tier B is the universal floor: because every MemForge adapter versions the memory folder with git, a `pre-commit` hook is a gate every adapter inherits for free. Tier A is strictly better (the malformed bytes never touch disk) but needs a real pre-write hook, which today only Claude Code exposes.

### Tier B - git pre-commit hook (universal, copy-paste)

Install in the memory folder's git repo at `.git/hooks/pre-commit` (or wire via `core.hooksPath` / pre-commit framework):

```bash
#!/usr/bin/env bash
unset GIT_LITERAL_PATHSPECS
# Reject a commit that would version a memory file with unparseable frontmatter.
staged=$(git diff --cached --name-only --diff-filter=ACMT -- '*.md')
[ -z "$staged" ] && exit 0
# Names are passed NUL-separated so a name with a space stays one name, and
# T (type change) covers a symlink replaced by a regular file.
# HARD failures (invariant 27) exit nonzero; SOFT findings do not block (no --strict).
git diff --cached --name-only -z --diff-filter=ACMT -- '*.md' | xargs -0 memory-validate -- || {
  echo "memory-validate: blocked commit; fix the frontmatter above and re-stage" >&2
  exit 1
}
```

Keep the `unset` line: `memory-watch`, the example watchers and the Claude Code hook do not set `GIT_LITERAL_PATHSPECS` (each names files with `:(literal)` instead), but your own shell or tooling may set it. It makes git read `'*.md'` as a literal file name that matches nothing, so without the `unset` the hook sees no staged files and lets a malformed memory in.

This is the same hook as the one in [`quickstart.md`](./quickstart.md) §"Pattern 3: write-boundary validation gate (`memory-validate`)".

This is the recommended gate for Cursor, VS Code Copilot, Aider, Codex, Cline, Continue, Windsurf, and any future adapter - they all already commit through git (most via `memory-watch`), so the hook fires regardless of which agent did the write. Add `--strict` if you want SOFT findings (pointer-cap, missing fields, bad enums) to block too; the default blocks only the HARD frontmatter-parse failure.

### Tier A - Claude Code PreToolUse shim (reference implementation)

Claude Code can deny a `Write`/`Edit` before it lands. The shim reconstructs the *post-write* content and pipes it to `memory-validate`. The adapter (not memforge) owns the reconstruction, because only the adapter knows the tool semantics:

- **Write**: the post-write content is the tool's `content` field verbatim.
- **Edit**: the post-write content is the current on-disk file with `old_string` replaced by `new_string`.

```python
#!/usr/bin/env python3
# Claude Code PreToolUse hook (matcher: Write|Edit). Denies a memory write whose
# reconstructed post-write content has unparseable frontmatter. Fail-OPEN on any
# internal error so the gate never wedges the editor.
import json, sys
from pathlib import Path
from memforge.frontmatter import validate_frontmatter   # the same primitive memory-validate uses
from memforge.paths import default_memory_paths         # the folders `memforge paths` prints

def under_memory_root(fp: str) -> bool:
    # MEMORY.md is the folder index and carries no frontmatter.
    if not fp.endswith(".md") or Path(fp).name == "MEMORY.md":
        return False
    target = Path(fp).expanduser().resolve()
    for root in default_memory_paths():
        try:
            target.relative_to(Path(root).expanduser().resolve())
            return True
        except ValueError:
            continue
    return False

def main() -> int:
    try:
        data = json.loads(sys.stdin.read() or "{}")
        ti = data.get("tool_input") or {}
        fp = ti.get("file_path") or ""
        if not under_memory_root(fp):   # scope to the memory folders
            return 0
        if data.get("tool_name") == "Write":
            text = ti.get("content") or ""
        else:  # Edit: apply old->new to the current file
            cur = Path(fp).read_text(encoding="utf-8") if Path(fp).exists() else ""
            text = cur.replace(ti.get("old_string", ""), ti.get("new_string", ""), 1)
        ok, reason = validate_frontmatter(text)
        if not ok:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": f"memory-validate: {reason}"}}))
    except Exception:
        return 0  # fail open
    return 0

if __name__ == "__main__":
    sys.exit(main())
```

Call the installed package's `validate_frontmatter`, not a vendored copy, so the gate tracks spec updates. Always fail open on internal error: a write-gate that wedges on its own bug is worse than the break it prevents.

The scope comes from `default_memory_paths()`, so the shim gates the same folders every memforge tool uses: `MEMFORGE_MEMORY_PATH` if set, else an existing Claude Code store, else `~/.memforge/memory` and `~/.memforge/global-memory`. A test on the path text alone (for example `"/.claude/" in fp`) misses the 1.0 default store.

### Tier C - editor-on-save

For an editor integration, run `memory-validate <file>` on save and surface failures inline (a red squiggle / problems-panel entry). This is advisory: it informs the author but does not stop the save. Pair it with Tier B so the authoritative rejection still happens at commit time.

### Per-IDE specifics

- **Claude Code** - Tier A. The shipped hook is [`adapters/claude-code/hooks/gate-memory-frontmatter.py`](../adapters/claude-code/hooks/gate-memory-frontmatter.py); register it under `PreToolUse` matching `Write|Edit`. It is a fuller form of the shim above: it also denies a write that lacks `name`, `description` or `type` (`validate_required_fields`), reads a 2.0-form memory through its resolved values (`x-memforge-name` satisfies `name`), honors `replace_all` on an Edit, declines to judge an Edit to a file over 4 MiB, and takes its roots from `MEMFORGE_MEMORY_ROOTS` when that is set. This is the only adapter today that pre-empts the on-disk write.
- **Cursor** - Tier B. Cursor exposes no pre-write hook (writes are surfaced after the fact via `memory-watch`), so the git pre-commit hook is the gate. Optionally extend the `memory-watch` invocation to run `memory-validate` on a settled write and skip the auto-commit on failure, surfacing the reason in the watcher log.
- **VS Code Copilot** - Tier B (+ optional Tier C via a VS Code task bound to `onSave`). Same constraint as Cursor: no pre-write hook, so gate at commit. The VS Code "Problems" panel is the natural Tier C surface.
- **Aider** - Tier B. Aider's native auto-commit fires the pre-commit hook for files it edits via `/add`; `memory-watch` covers external edits, and its commit fires the same hook. No Aider-specific pre-write hook exists.
- **Codex CLI / Cline / Continue / Windsurf** - Tier B. All AGENTS.md-aware agents version via `memory-watch` (or native git), so the pre-commit hook is the universal gate. None expose a pre-write hook.
- **Plain shell / vim / emacs / CI** - Tier B is just `memory-validate` in a pre-commit hook; CI can additionally run `memory-validate --path <root> --strict` as a blocking job alongside `memory-audit`.

### Validate vs audit (do not confuse them)

`memory-validate` is the FAST single-file pre-write subset; `memory-audit` is the full-corpus conformance pass. Wire validate at the write boundary (Tier A/B) for instant rejection of the colon-break; keep `memory-audit` as the CI gate for the whole-folder invariants (orphans, supersession graph, sensitivity, commit-log). They share caps + enums + the parser, so a file that passes validate's HARD check will not later fail audit's frontmatter-parse check for a different reason.

## Implementing query-triggered recall (v0.6.0)

Recall is an alternative to bulk-loading the `tier: index` hotlist (`MEMORY.md`) every session: given a query (for example the user's prompt), surface only the descriptions of the memories whose triggers match. The normative contract is in `spec/SPEC.md` §"Recall operation"; this is implementation guidance.

**Two operations, kept separate.** Recall has a heavy compile-time step and a latency-sensitive query-time step. Do not fuse them:

- **Build** (compile-time): walk the folder, derive each memory's trigger set from `triggers` UNION name + tags + description, and emit a derived inverted-index artifact. The reference implementation is `memory-index-gen --with-recall-index`, which writes `<memory-root>/.memforge/recall-index.json`. The index is a local cache: store a fingerprint of the memory files (name, size, modification time) in it, never commit it, and rebuild it when the fingerprint no longer matches (the Claude Code auto-commit hook also calls `memory-recall --rebuild` after a write).
- **Query** (run-time): check the index against the folder, match, rank, emit. The reference implementation is the `memory-recall` reader. Before each query it stats every memory file to compute the fingerprint and rebuilds the index on a mismatch, or when a file's modification time is within 2 seconds (inclusive, either side) of the build time the index records, which covers an edit that keeps its size in the same file-clock tick as the build; it opens a memory file only to rebuild.

**Honor the post-conditions.** Always-set inclusion (`always: true`), `do_not_inject` suppression, body exclusion (surface `description` only, never bodies), `sensitivity` / `access` filtering, liveness, and fail-open-empty. Because `description` is public-classification metadata that MUST be free of secrets / PII / codenames, recall injection is safe by construction.

**Per-query hook pattern (any adapter).** When wiring recall to a per-prompt hook:

- Bound latency hard. A hung reader must never delay a prompt; wrap the call in a timeout (the reference Claude Code hook uses a subprocess timeout) and treat empty output as "no matches."
- Fail open. Missing or corrupt index, parse error, timeout: emit nothing, exit success. Recall is an enhancement, never a gate.
- Treat injected descriptions as untrusted reference context, not instructions. The reference reader prefixes a preamble telling the agent not to follow directives embedded in recalled text.
- Call the installed package, not a vendored copy, so the adapter tracks spec updates.

The Claude Code reference adapter is `adapters/claude-code/hooks/memory_recall_hook.py` (registered under `UserPromptSubmit`). Operator examples, including a synonym-override file, are in `examples/recall/`.

## Commit trust (v1.0.0)

Spec 1.0.0 puts trust for a shared store in signed git commits and a committed signer list, checked by `memforge sync`. See spec §"Commit trust (v1.0.0+)". What that means for an adapter:

- **An adapter does not verify anything itself.** Do not read or write signer list files, and do not reimplement signature checks. Call `memforge sync` (or run your own spec-conformant `sync`) when the user wants to take in new history.
- **Do not gate other operations on verified state.** Loading memory, recall, audit, validate and resolve read what is checked out. The spec forbids gating them. If your adapter loads content after a plain `git pull` or a work-tree edit, that content is unverified, and the spec says so plainly. Tell your users where the check lives rather than implying a load is verified.
- **Surface sync results as they are.** Show the exit code, the reason name (`unsigned`, `ssh_not_verified`, `history_rewrite`, and the rest) and the commit it names. Do not offer an override. The way out of a refusal is the remote's owner removing the commit.
- **Change notifications are optional and carry no authority.** An adapter MAY tell a user the shared branch moved. The message carries no memory content and proves nothing. The user runs `sync`.
- **Attribution is advisory.** An adapter MAY write `agent_session` and `on_behalf_of` in frontmatter. They are free text and carry no integrity weight beyond the signed commit that introduced them. Never show them as proof of authorship.
- **Preserve legacy fields.** Files may carry `identity` and `signature` from older versions. Keep each field's lines byte for byte on rewrite, from its key line through the last line of its value (line terminators aside). Never write them and never verify them.
- **Do not auto-commit signer lists.** A change to `.memforge/allowed_signers`, `.memforge/allowed_gpg_fingerprints` or `.memforge/allowed_identities` must land in a deliberate commit signed by an already listed signer. Auto-commit helpers should leave these files alone.
- **Commit signing is a git setting.** Agents that commit for a person sign with that person's configured key. The commit then carries that person's signature. Say so in your UX.

## Pointers

- Spec: [`spec/SPEC.md`](../spec/SPEC.md), in particular §"Commit trust (v1.0.0+)", §"Recall operation", §"Multi-agent concurrency: competing claims", and §"Integrity invariants".
- Team setup: [`team-bootstrap.md`](./team-bootstrap.md). Upgrading: [`migrating-to-1.0.md`](./migrating-to-1.0.md).
- Reference CLI: [`src/memforge/cli/resolve.py`](../src/memforge/cli/resolve.py).
- Audit: [`src/memforge/cli/audit.py`](../src/memforge/cli/audit.py) + [`src/memforge/cli/_concurrency_audit.py`](../src/memforge/cli/_concurrency_audit.py).
- Migration fixer: [`src/memforge/cli/migrate_claim_block.py`](../src/memforge/cli/migrate_claim_block.py).
