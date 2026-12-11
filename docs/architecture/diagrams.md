# MemForge Architecture Diagrams

Version: 2.0.1. Read with the [architecture overview](overview.md) and the [threat model](threat-model.md).

## What MemForge is

MemForge is a file format and a set of command-line tools for the persistent memory of coding agents. A memory is a markdown file with YAML frontmatter in a memory folder. Agents and people write those files. The tools validate them, generate the `MEMORY.md` index, the recall index and an `AGENTS.md` surface from them, scan them for secrets, audit them, and commit them to git.

MemForge has no server and holds no keys. Everything runs as the user on the user's machine, against folders the user owns. A folder that several people share is a git repository. `memforge sync` takes in new history from its remote only when every first-parent commit is signed by a signer the store's committed list names. The package's own code opens no network connection. The only programs it starts that can reach a network are the `git fetch` that `memforge sync` runs against the user's configured remote, and an LLM dispatcher command the operator supplies to `memory-dedup`, `memory-lint` or `memforge-detect`.

A folder is in one of two formats, named by the major version of `spec_version` in `.memforge/config.yaml`. A 1.x folder keeps the 1.0 behavior and file form until it migrates. A 2.0 folder is an Open Knowledge Format (OKF) v0.3 bundle: MemForge's keys sit under the `x-memforge-` prefix, the OKF keys are computed from them on every write, `sensitivity` and `access` also stay bare, every folder that holds memories has a generated `index.md`, and `archive/` becomes `.archive/`. The 2.0 commands `memforge migrate`, `memforge export`, `memforge okf-check` and `memforge okf-project` open no network connection.

The system has five planes:

- **Memory content**: the memory files, `MEMORY.md` and the `.memforge/` control files as they stand in the work tree. Anyone or anything that can write the folder can change them, so every tool treats them as untrusted input.
- **Tools**: the `memforge` command, the per-tool console scripts and the Claude Code hooks. They run with the user's own permissions.
- **Store repository**: the git history of a shared store, the signer list committed under `.memforge/`, and the local state key `memforge.verifiedHead`.
- **Remote**: the git remote a store syncs from, its host, and the teammates who can push there.
- **Release pipeline**: the project's GitHub repository, its release workflow, and the PyPI project `ildan-memforge` that users install from.

Control IDs in the diagrams (`SC-01` to `SC-44`) refer to the control table in section 6 of the [architecture overview](overview.md#6-security-controls-summary). The table also holds `SC-45` to `SC-55`, which cover the 2.0 operations described under "What 2.0 adds" below and are not drawn in the diagrams. Notes with a red border mark the main risks that remain at a component.

## Diagrams

The diagrams are vector graphics. Open one at full size, or zoom in, for detail.

### 1. Deployment topology

What runs where and who operates it. The user's machine runs the agents, the Claude Code hooks and the `ildan-memforge` console scripts. Those tools work on the memory store folders, in the order `memforge paths` prints them. A shared store syncs with a git remote that teammates push to. The release pipeline publishes the package to PyPI through trusted publishing, and attaches the package, its SBOM and the architecture PDF to the GitHub Release under one build provenance attestation. The PDF is built from the docs with raw content of any format, outside images, attributes and metadata refused, and printed with no network. Every helper program is found on absolute `PATH` entries only, never inside the store; the tools also refuse one elsewhere in the store's git repository, and `memory-audit` skips Tier 2 with a WARN when its `git` is refused. The recall hook starts `memory-recall` from its own Python environment or an absolute `PATH` entry, never from inside a store. `memforge sync` verifies commits in a throwaway, isolated verifier directory.

[![Deployment topology](diagrams/topology.svg)](diagrams/topology.svg)

### 2. Primary path: memforge sync

How a receiver takes in shared history. Sync first checks that the memory folder is the top of its own repository, before it runs any program. It then finds its tools outside the store, runs its store git commands without the repository-local git variables, reads the verified head or a one-time pin, and fetches only the upstream branch. It walks the first-parent history and verifies each commit in the isolated verifier against the signer list of that commit's parent, reading a list only when its entry is a blob within the size cap. Only when every commit passes does it fast-forward and record the new verified head. Each refusal has a named reason and exit code.

[![Primary path: memforge sync](diagrams/sequence.svg)](diagrams/sequence.svg)

### 3. Data flow

Every path data takes. Memory files come from people and agents. The index, recall and `AGENTS.md` are generated from them (the recall index is a local cache that no tool commits, and `memory-recall` rebuilds it when a fingerprint of the memory files no longer matches); `AGENTS.md` also takes the project repository's own `CLAUDE.md`, and nothing from the home folder. The DLP scan and the audit check them. Sync brings history in, and push sends it out. The only data that leaves the machine goes to the user's git remote and, when the operator opts in, to an operator-supplied LLM dispatcher. Red dashed arrows show the paths that are stopped or not verified: writes the frontmatter gate denies, control files and the recall index that the hooks never commit, memories withheld from a cloud model, and a plain `git pull` that bypasses sync.

[![Data flow](diagrams/dataflow.svg)](diagrams/dataflow.svg)

### 4. Trust boundaries and controls

The five planes, the controls enforced at each one, and what crosses between them. Content in the memory folder is untrusted input and is read as data, never as code. Only `memforge sync` brings remote history in as verified. A plain `git pull`, merge or checkout is not verified. Automatic commits never carry a signer-list change, and tools that commit by file name pass the names to git literally. The tools print store text with control characters shown as visible escapes, and report a folder they cannot look at instead of taking it for absent. Every file the GitHub Release attaches is covered by one build provenance attestation, and the PDF build refuses active or outside content.

[![Trust boundaries and controls](diagrams/trust-boundaries.svg)](diagrams/trust-boundaries.svg)

### 5. Keys and signing

Which keys MemForge relies on and who holds them. Each signer's private key stays on that signer's machine; MemForge never reads it. One committed list under `.memforge/` sets the store's mode: `ssh` is supported, while `gpg` and `keyless` are specified and refused until their proofs pass. A commit is verified against the list in its parent, so a list change is itself checked by the signers already listed. Releases use a signed, annotated tag on `main`, checked by the workflow before anything is built or published. The `attest` job signs the release files' provenance with a short-lived Sigstore certificate issued for the run's OIDC identity; no signing key is stored.

[![Keys and signing](diagrams/keys-and-signing.svg)](diagrams/keys-and-signing.svg)

### 6. Automatic commits

What the Claude Code auto-commit hook and `memory-watch` commit, and what they never commit. The hook acts only on a memory folder path with no `.` or `..` segment and a non-empty project folder name. It finds its programs on absolute `PATH` entries outside the memory stores, takes a `readlink` only when it is a regular file, or a link in `/usr/bin` or `/bin` whose target is outside the stores, clears the repository-local git variables, and commits only the written file and the memory files, each named to git literally. Nothing under `.memforge/` is committed: not the recall index (a local cache), signer lists, config, snoozes or waivers. The commit message is a single line with control characters replaced. `memory-watch` commits the same memory files, and nothing under `.memforge/`, with git run without the repository-local git variables.

[![Automatic commits](diagrams/sequence-auto-commit.svg)](diagrams/sequence-auto-commit.svg)

### 7. Write, index, resolve and audit

The life of a memory after it is written. The pre-write gate and `memory-validate` stop malformed frontmatter. On its own internal error the gate allows the write and prints one line on stderr. `memory-index-gen` reads files without following links, within size limits, treats each name and description as untrusted text, and copies the `_memforge.yaml` preamble as literal text in a code fence. `memforge-resolve` records which of several competing claims wins; it refuses a linked snooze folder before it changes anything, and commits only the files it changed. `memory-audit` checks the integrity rules at HEAD and, for the last 30 days, the commit-history rules: resolve scope, config, snooze, alias, waiver and member-deletion commits, committed links on the config and snooze paths, and merges judged against their first parent. It reads the commit log NUL-separated and file names literally. A merge's finding is left to the merged branch only when the merge keeps the branch's result and the branch commits behind it fall inside the window.

[![Write, index, resolve and audit](diagrams/sequence-index-audit.svg)](diagrams/sequence-index-audit.svg)

### 8. Sensitivity and access isolation

How each memory's `sensitivity` and `access` labels decide what reaches each output. That covers `MEMORY.md`, recall output, `AGENTS.md`, an export to an external surface, and a cloud model used by `memory-dedup` or `memory-lint`. Each tool applies its own ceiling or filter, as labelled. On a 1.x folder the Claude Code recall hook runs `memory-recall` with no sensitivity ceiling, so its output can include descriptions of every tier; on a 2.0 folder recall and index generation default to an `internal` ceiling. `memforge export` applies its own tier gate (default `public`).

[![Sensitivity and access isolation](diagrams/isolation.svg)](diagrams/isolation.svg)

The diagrams above are the 1.0 drawings and 2.0 leaves that trust model unchanged; this section describes what 2.0 adds in text.

## What 2.0 adds

The eight diagrams show the commit-trust model, which 2.0 leaves unchanged. These flows are new in 2.0 and are described here in text. Control IDs refer to the [architecture overview](overview.md#6-security-controls-summary).

### Migration (`memforge migrate`)

Moves a 1.x folder to 2.0 in one verified commit. Preflight reads only: audit with no BLOCKER under the 1.x rules, the DLP cross-check, no reserved or case-colliding names, no `access_label_conflict`. The build runs in a separate git worktree at the folder's current commit, so the folder's own work tree is not touched. Verification in that worktree needs a 2.0 audit with no BLOCKER, OKF conformance, every link resolving, an unchanged memory count, the same recall uids under the default ceiling, and both label forms on every memory. The worktree commits `memforge: migrate 2.0`, signed when the store has a signing configuration. On a failed build or verification it is discarded and the folder is unchanged. The swap holds the write lock, confirms the branch still points at the build's starting commit and runs `git merge --ff-only`, which refuses to overwrite uncommitted changes. If the branch moved or the merge refused, the build is discarded and retried after the next write. The record step tags the commit before the migration `memforge-pre-2.0`, writes a counts-only summary and the link mapping to local files that are never committed, and starts a 24-hour notice on stderr for interactive commands (SC-45). The residual is a program outside MemForge that writes a touched path during git's own checkout, because it cannot hold the write lock.

### Automatic trigger

After a successful write by `memory-index-gen`, `memforge-resolve`, `memforge okf-project` (2.0 folders only) or `memory-watch`, the migration runs on its own when `migrate.auto` is `true` or absent, the store has no git remote and no signer list, and preflight passes. It never raises into the writer and prints only to stderr. After three failed attempts it waits for ten minutes without a write. A store with a remote or a signer list migrates only when the operator runs `memforge migrate --confirm-clients-upgraded` (SC-46).

### Revert (`memforge migrate --revert`)

The same build, verify and swap steps in the other direction. Every memory, including those written after the migration, returns to the 1.0 form; deprecated memories move into `archive/`; `.archive/` is renamed back to `archive/`; generated `index.md` files are removed; links are restored from the mapping while it is under 30 days old and only when they point into `archive/` or are `mem:` URIs; `spec_version` returns to the value in the `memforge-pre-2.0` commit; `migrate.auto` is set to `false`; and the commit is `memforge: migrate 1.x` (SC-47).

### Export (`memforge export --okf`) and check (`memforge okf-check`)

Builds a separate OKF bundle for sharing, the only supported way to send memory content beyond the machine. A memory is included only when its sensitivity is within the tier (default `public`; `internal` needs `--to-own-tools`), its access is absent or `public` or `internal`, and it passes the DLP scan and label cross-check on its exact bytes together with every live member of its decision topic. Only an allowlist of keys is copied. Every uid-form token that does not belong to an exported memory, and every multi-part file stem, decision topic and topic alias of anything left out, becomes `[withheld]` (one-word stems and free-text names are not matched), and links to anything left out become their label text. The destination must be a new or empty folder, not inside the source, a default store, a folder that holds a store, or a git work tree unless `--into-git` is given. The bytes written are scanned again and the output is removed on any failure; messages carry counts and reason codes and name no memory (SC-48, SC-49). `memforge okf-check` runs the OKF conformance and root index check on any folder, and the leak check on an export (SC-50). The guarantee rests on labels: a memory more sensitive than its label can be exported.

### Writing and indexing a 2.0 folder

Writers that support 2.0 hold the folder write lock and render canonical form. `memforge okf-project` is the canonical writer: it probe-renders every target before writing, repairs projection drift, restores dropped `x-memforge-` keys, and never writes `index.md`, `log.md`, `MEMORY.md` or anything under `archive/` or `.archive/`. `memory-index-gen` writes every `index.md` and reports a missing, differing or stale one under `--check` (SC-51). Tools that do not write 2.0 yet (`memory-rollup create` and `undo`, `memory-promote`, `memory-frontmatter-backfill --apply`, `memory-link-rewriter upgrade`, `memory-audit --add-defaults`) refuse a 2.0 folder with exit 2 (SC-52). The spec's 1.x recognition release refuses writes to a 2.0 folder; plain 1.0.0 does not recognize one.
