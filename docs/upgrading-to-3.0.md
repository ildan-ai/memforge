# Upgrading to MemForge 3.0

MemForge 3.0 changes what the tools write and what the audit judges. It does not change the folder format: a store's `.memforge/config.yaml` keeps `spec_version: "2.0.0"`, because that number names the folder format and is separate from the spec revision and the package version. No store needs a config edit.

## Security change

Before 3.0, a store folder's own `.git/config` could make a git command that MemForge ran during `memory-audit` or `memory-dlp-scan` start a program, and some crafted histories made `memory-audit` report a clean store over a violation. If you run MemForge on a store folder you did not create yourself (copied, unzipped or handed over), upgrade before you run it again. 3.0 pins the git settings that start a program, refuses lazy fetches, and fails the audit (a BLOCKER) when git cannot read part of the history. A shallow clone or a clone that names a promisor remote still gets a warning there, because an object can be missing for a benign reason. MemForge 2.0.3 carries the code execution fix for stores that stay on 2.0; the audit changes are in 3.0 only. Details are in the `CHANGELOG.md` section for 3.0.0.

A store that was clean before can now fail `memory-audit --strict`: an unreadable file, tree or log in its history is no longer passed over. Step 2 below covers an old violation. If the audit names an object git cannot read, the repository is damaged or incomplete: fetch the full history or restore it.

## Upgrade together

**Everyone who writes or checks a shared store must upgrade to 3.0 at the same time.** That means every person, every CI job, every pre-commit hook and every machine that runs `memory-index-gen`, `memory-audit` or `memory-dlp-scan` on the store. A 3.0 tool reads what a 2.0.x tool writes. A 2.0.x tool does not understand everything a 3.0 tool writes, and each rewrites the other's index. Nothing is lost or corrupted, but checks keep failing until all of them match.

A 2.0.x tool (2.0.2 was run) on a store that a 3.0 tool has written does this:

| What the 3.0 tool wrote | What the 2.0.x tool prints |
| --- | --- |
| A `waived_through` line in `.memforge/audit-waivers.yaml` | `memory-dlp-scan --memory-folders --strict` reports a BLOCKER on that file (two findings on the commit id, `aws_secret_access_key_bare` and `Hex High Entropy String`) and exits 1. `memory-audit` ignores the line without a message, so a finding the baseline accepted that is younger than 30 days still fails `--strict`. |
| A `MEMORY.md` with a percent-encoded path, for a file name that has a space, a `%`, a parenthesis or a non-ASCII letter | `memory-audit --strict` exits 1 with `Orphan file (no pointer)` for that file and `Orphan pointer (no file)` for the encoded name, and `memory-index-gen --check` reports drift. Running `memory-index-gen` with the old tool rewrites the old form, and the 3.0 tools then report drift on that. |
| A hook with a URL, a `www.` name or an email address in a code span | `memory-index-gen --check` reports drift. The audit is not affected. |

A store whose file names are plain ASCII letters, digits, `-`, `_` and `.` and whose hooks hold no address has the same `MEMORY.md` under both, so it passes under both.

What a 3.0 tool prints on a store a 2.0.x tool wrote: the audit passes (it reads both forms of a pointer), and `memory-index-gen --check` reports drift until you regenerate once.

## Steps

Installing the package does not run the audit or touch a store. What can fail afterwards is `memory-audit --strict`, and with it a CI job that runs it or the migration of a 1.x store (`audit_blocker`). Do all of these in order: stopping after the baseline can leave a store blocked.

1. Upgrade the package everywhere to the current release: `pip install --upgrade ildan-memforge`. Step 5 needs 3.1.0 or later.
2. Run `memory-audit --strict --path <store>` on a full clone. In CI, fetch the whole history first (for GitHub Actions, `fetch-depth: 0` on the checkout step): in a shallow clone the audit judges only the commits it has and prints a warning that does not fail `--strict`. The audit now judges every commit reachable from HEAD, whatever its date, so a store that passed on 2.x can newly fail because of findings in old history, including an old waiver file edit that the baseline does not accept.
3. Fix the findings about files, listed [below](#findings-about-files). Then run `memory-index-gen --path <store>` once and commit the result, so `--check` passes.
4. Record the baseline for old findings about commits. Take the full id from `git rev-parse HEAD` and put it in `.memforge/audit-waivers.yaml` as `waived_through`.
5. For every `waiver edit` finding, add the full id of the commit it names (`git rev-parse <id>`) under `waived_commits` in the same file. `waived_through` does not accept these. A `sensitivity lowering` or `access label change` you accept goes there too.
6. Commit the waiver file alone, with the subject `memforge: waiver`.
7. Run `memory-audit --strict --path <store>` and `memory-dlp-scan --memory-folders --strict` again.

The file from steps 4 and 5, with each key written once:

```yaml
waived_through: "0123456789abcdef0123456789abcdef01234567"
waived_commits:
  - "89abcdef0123456789abcdef0123456789abcdef"
```

```bash
git add .memforge/audit-waivers.yaml
git commit -s -m "memforge: waiver" -- .memforge/audit-waivers.yaml
```

What these two lines accept, and what they never accept, is in [Upgrading: audit judges every commit](./audit-every-commit.md). Read each finding before you accept it.

## Findings about files

These are not caused by the upgrade: a store that has them already failed `--strict` on 2.0.3. They are about files as they are now, so a waiver does not clear them. Fix the file and commit it.

| The audit prints | Fix |
| --- | --- |
| `invalid status value '...'` | If the value is `stable`, `draft` or `deprecated`, the plain `status` key is right and `x-memforge-status` is missing. Add it: `active` for `stable`, `proposed` or `gated` for `draft`, and `superseded`, `dropped` or `archived` for `deprecated`. For any other value, replace it with one of those six words. To supersede a memory that has a `decision_topic`, use `memforge-resolve`. |
| `label_mirror_mismatch: x-memforge-sensitivity absent, bare sensitivity present` | Add `x-memforge-sensitivity` with the same value as `sensitivity`. |
| `label_mirror_mismatch: bare access present, x-memforge-access absent` | Add `x-memforge-access` with the same value as `access`. |
| `label_mirror_mismatch` naming the other key as absent, or two values that differ | Decide which value is right, then write it under both keys. |
| `Rollup README incomplete: <topic>/README.md has no pointer to ...` | In that `README.md`, add one link line for each file named: `- [title](file.md)`. |
| `<topic>/MEMORY.md: no frontmatter block` | If it is only a generated list of links, remove it. If someone wrote notes in it, move them into a memory file first. |

## What else changed in what is written

- A hook or a heading made from a topic or folder name no longer holds a bare address. Each URL, `www.` name and email address is written in backticks, and a character reference such as `&#58;` is written with a backslash, so GitHub's renderer links none of them.
- A file name with a control character or a line separator keeps its own pointer. Before, it was shown as a space and could read as another file.
- The audit counts a top-level `tier: detail` file that no index lists (above the index ceiling; a 1.x store has no `index.md`, so there it counts the ones above the default ceiling `internal`) without naming it.
- A store config that names a folder format newer than this tool reads (`spec_version: "3.0.0"`, say) is refused with one message by every reader: `needs a newer MemForge`.
