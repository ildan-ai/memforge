# Migrating to MemForge 2.0

MemForge 2.0 makes every memory store an Open Knowledge Format (OKF) v0.3 bundle. OKF is a vendor-neutral format for knowledge as Markdown files with YAML frontmatter. Any OKF tool can now read your store: readers, MCP servers, graph viewers and agent-memory tools.

**For most users there is nothing to do.** Upgrade the package. The next time `memory-index-gen`, `memforge-resolve` or `memory-watch` writes to your store, it migrates the store in one verified commit. One command undoes it.

## What changes in your files

- **MemForge's own fields move under the `x-memforge-` prefix.** OKF reserves that prefix for producers. For example, `uid` becomes `x-memforge-uid` and `decision_topic` becomes `x-memforge-decision-topic`. Values don't change.
- **MemForge writes OKF's fields for you, from its own.** For example, `status: stable` sits next to `x-memforge-status: active`. Edit the `x-memforge-` value, not the OKF one. MemForge rewrites an edited OKF value on the next save.
- **`sensitivity` and `access` stay as they are and also get a prefixed copy.** Tools that only know 1.0 still read your labels correctly.
- **Each folder gets an `index.md`.** `MEMORY.md` stays.
- **`[[wikilinks]]` stay as they are.** MemForge still reads `[[slug]]` links, and the links it writes itself are relative Markdown links. The one exception is a link into `.archive/`: it becomes plain text, because `.archive/` is outside the bundle. A link must still resolve inside its own store. A `[[slug]]` that names a memory in another store, or a memory that does not exist yet, is harmless in 1.0 but stops the migration, because the verify step checks every link. `memforge migrate --dry-run` lists each such link with its file, line and target, and prints `manual migration: blocked`. To fix one, make it inline code, for example `` `[[slug]]` ``, commit, and run the migration again: code spans are not checked and the text stays as you wrote it. A link that points into `archive/` needs no change, because the build rewrites it.
- **`archive/` becomes `.archive/`.** Superseded and dropped memories now stay where they are, marked deprecated for OKF tools, instead of moving into the archive.

## What doesn't change

Recall, resolve, audit, the DLP scan, the export gate and signed-commit trust all work the same way.

## Two new defaults

- **Recall leaves out memories labeled `restricted` or `privileged`.** Recall's default ceiling is now `internal`. To include more, pass `--sensitivity-max` or set `recall.sensitivity_max`.
- **`MEMORY.md` and `index.md` leave out the same memories.** Set `index.sensitivity_max` to change this.

## A word about labels

MemForge's `sensitivity` and `access` labels are metadata, not locks. They control what MemForge itself does: recall, indexes, export and cloud dispatch. They don't stop a program on your machine from reading a file, and that was already true in 1.0.

OKF tools don't know MemForge's labels. Your store is local data. **Don't point a tool that uploads, syncs or publishes bundles at your store.** To share, use export:

```bash
memforge export --okf --path . --to ../my-share   # run in the store; public memories only
```

Export copies only memories within the tier and only a short list of fields. It withholds the ids of everything it leaves out, and checks what it wrote before it finishes. A public export also runs the deep DLP scan, the one `memory-dlp-scan` runs with its detect-secrets layer, on every memory and on what it wrote, and leaves out a memory it flags. It needs the `dlp` extra: without it the export stops, writes nothing and tells you to run `pip install 'ildan-memforge[dlp]'`. An internal export to your own tools (`--tier internal --to-own-tools`) does not run it. Every export also leaves out a memory whose `sensitivity` was lowered, or whose `access` label was changed, by any commit in the store's git history, however old (history that git cannot show, such as a rewritten history, is not seen), and reports it as `label_lowered`. To clear a deliberate reclassification, list its commit in `.memforge/audit-waivers.yaml` through a `memforge: waiver` commit. When a git repository holds the store but its history cannot be read in full, for example a shallow clone, the export stops and tells you to fetch the full history. The label check compares a memory with its own earlier versions and with memories deleted from the store. It cannot see a plain public copy of a restricted memory's text that someone adds as a new memory while the original is still in the store (deleting the original afterwards does not make it reliably flagged), and it does not pair a copy whose text was rewritten past recognition or a memory whose text is shorter than 40 characters. Such a memory carries the label its author gave it, so read what you add before you share.

## When the migration runs

The migration runs on its own after `memory-index-gen`, `memforge-resolve` or `memory-watch` writes to the store, when all of these hold:

- the store is a git repository with at least one commit;
- the store has no git remote and no signer list, so it's used on one machine only;
- `migrate.auto` isn't set to `false`;
- your store passes audit, which judges every commit in its history (an old finding stops the migration until you accept it: see [Upgrading: audit judges every commit](./audit-every-commit.md)), and the DLP check, has no file named `index.md` or `log.md` (OKF reserves both), and has no two files whose names differ only by letter case;
- every link in a live file resolves inside the store (`memforge migrate --dry-run` lists the ones that do not).

Otherwise the store stays on the 1.0 format and keeps working. `memory-index-gen` and `memforge-resolve` print the reason on the error stream, one line naming a short code. `memory-watch` does not print the reason, so for a store it writes to that stays on 1.0, run this to see the whole plan:

```bash
memforge migrate --dry-run
```

For 24 hours after a migration, `memory-index-gen`, `memforge-resolve` and `memforge okf-project` print `memforge: store migrated to MemForge 2.0 (undo: memforge migrate --revert)` on the error stream. Hooks and recall never print it, so their output stays clean for the programs that read it.

**Shared stores**, meaning those with a remote or a signer list, never migrate on their own:

1. Upgrade every machine that syncs the store to 2.0, or to the 1.0.x release that recognizes 2.0 stores.
2. On one machine, run `memforge migrate --confirm-clients-upgraded`. The flag states that every machine that syncs the store runs 2.0 or the 1.0.x release that recognizes 2.0 stores. Without it the command refuses. The commit is signed when the store has a signing configuration, like any other.
3. The other machines take it in with `memforge sync`.

## How it stays safe

- The migration is built and verified in a separate git worktree before your store is touched. If any check fails, your store is unchanged.
- It's applied with a fast-forward that refuses to overwrite files you're in the middle of changing. If anything changed while it was building, it waits and tries again later.
- The commit before it is tagged `memforge-pre-2.0`.
- **One limit:** a program other than MemForge that writes to a memory file during the few seconds git takes to apply the migration could have that write overwritten. MemForge's own writers can't hit this, because they wait their turn. To rule it out entirely, run `memforge migrate` yourself while no agent session is open.

## Undo

```bash
memforge migrate --revert
```

This converts every memory back to the 1.0 format, including memories you wrote after migrating. It moves deprecated memories back into `archive/` and restores links. It sets `migrate.auto: false`, so the store doesn't migrate again on the next write.

Use 2.0 or the 1.0.x release to audit a store after a revert. Plain 1.0.0 doesn't recognize the migration commits.

## Check and repair

`memforge okf-check [folder]` checks that a store, or an export, is a conformant OKF bundle. On an export it also runs the leak check. `memforge okf-project [path...]` rewrites memories into the canonical 2.0 form and repairs drift between the `x-memforge-` fields and the OKF fields computed from them. It writes 2.0 stores only.

## Tools that don't write a 2.0 store yet

`memory-promote`, `memory-rollup`, `memory-frontmatter-backfill --apply`, `memory-link-rewriter upgrade` and `memory-audit --add-defaults` refuse a 2.0 store with a message and change nothing. Run them before the store migrates, or run `memforge migrate --revert` first.

## Plain 1.0.0 on a 2.0 store

It reads your labels correctly, thanks to the bare `sensitivity` and `access`. It doesn't understand the rest of the 2.0 format, and its audit isn't supported on a 2.0 store. Upgrade to the current release, or to the 1.0.x recognition release, which is defined in the spec. It recognizes 2.0 stores and refuses to write to them.

Read the "OKF bundle profile", "Migration operation" and "Export operation" sections of [the spec](../spec/SPEC.md) for the exact rules. The commands above are the reference CLI's; the spec defines the operations they run.
