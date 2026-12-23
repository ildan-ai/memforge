# Upgrading: `memory-audit` judges every commit

`memory-audit` used to judge the commits of the last 30 days. It now judges every commit reachable from HEAD, whatever its date. A commit date is set by whoever pushes, so one backdated commit could hide every commit below it. Now no date decides whether a commit is judged.

**What this means for you.** A violation that is years old, and that the old window never saw, now shows up. A store with one cannot pass `memory-audit --strict`, and a 1.x store with one cannot migrate to 2.0, until you record that you accept it. You do that with one line.

## What you see the first time

Run `memory-audit` on the store. Each old finding is listed under the integrity violations, with the commit that made it:

```
INTEGRITY VIOLATIONS (1):
  - [v0.4] commit 291974ac ('tidy'): status->superseded transition on m0.md without `memforge: resolve` prefix for its decision_topic
```

`memory-audit --strict` exits 1. `memory-index-gen` and `memforge-resolve` stop migrating a 1.x store and print `audit_blocker`. A clean store sees nothing new.

Read each finding. It names a commit that changed a memory's authority (a `superseded` status, a `decision_topic`, a `superseded_by`) without the `memforge:` prefix the rules ask for. If it was a real mistake, the history cannot be edited without a force-push, so the fix is to accept it.

## The line to add

To accept every finding in the history you have today, put this in the store folder and commit it alone, with the subject `memforge: waiver`:

```bash
mkdir -p .memforge
[ -e .memforge/audit-waivers.yaml ] || printf 'waived_through: "%s"\n' "$(git rev-parse HEAD)" > .memforge/audit-waivers.yaml
git add .memforge/audit-waivers.yaml
git commit -s -m "memforge: waiver" -- .memforge/audit-waivers.yaml
```

The line it adds looks like this (a full 40-character id, in quotes; 64 characters in a SHA-256 repository):

```yaml
waived_through: "0123456789abcdef0123456789abcdef01234567"
```

The command creates the file only when it is missing. If the file already exists, the command leaves it alone: add the line by hand, with the quotes, using the output of `git rev-parse HEAD`, and then run the last two commands. The commit must touch only that file, and its subject must be `memforge: waiver`. Any other commit that changes the waiver file is a BLOCKER, until you accept it by its full id (see [A waiver file change under another subject](#a-waiver-file-change-under-another-subject)).

The next audit reports what the line did, as warnings that do not fail `--strict`:

- a count: `N commit-log invariant finding(s) on M commit(s) waived through the baseline 0123456789ab ('<subject>')`;
- the commit that set it: `commit 9f8e7d6c ('memforge: waiver') set the waiver baseline to 0123456789ab`.

Every later audit repeats both, and a later commit that moves the baseline forward is named the same way. That is how a reviewer sees the baseline move.

## What the line does and does not do

- It waives the findings of that commit and of every commit before it. Findings on later commits are judged as usual, so a new violation still fails the audit.
- It waives nothing when the id is short, is all digits without quotes (YAML reads that as a number and drops leading zeros), names no commit in this repository, or is not HEAD or an ancestor of HEAD. The audit prints a warning that says which, and the old findings stay. Keep the quotes anyway: an id that is not all digits is honored without them, but `memory-dlp-scan` exempts only the quoted form and reports the bare id as a secret.
- It does not waive a label change (`sensitivity lowering`, `access label change`). Those were already judged over the whole history, and export stops on them. To accept one, list its commit under `waived_commits`, as before.
- It never waives a finding on a commit that changes the waiver file. To accept a `waiver edit` finding there, see the next section.
- To accept only some findings, do not use the baseline. List those commits under `waived_commits` instead.
- It is not a security control. Anyone who can write the repository can write it, so require review of `.memforge/audit-waivers.yaml` (a code-owner rule on that path) where you have untrusted writers.

## A waiver file change under another subject

A commit that changed the waiver file under any other subject, or changed it together with other files, is reported as `waiver edit`. History cannot be edited without a force-push, so you can accept it instead. Get the full id of the commit the audit names, list it under `waived_commits`, and commit the waiver file alone with the subject `memforge: waiver`:

```bash
git rev-parse <id from the finding>
```

```yaml
waived_commits:
  - "0123456789abcdef0123456789abcdef01234567"
```

- Only the full id in lower case counts (40 characters, or 64 in a SHA-256 repository). A short id and `waived_through` do not accept a `waiver edit`.
- Only the `waiver edit` finding is accepted. Every other finding on that commit is still reported.
- Every audit repeats a warning for each accepted commit, with its short id, subject and path. The warning does not fail `--strict`.
- This needs MemForge 3.1.0. A 3.0.0 `memory-audit` does not honor the listing and still reports a BLOCKER, so upgrade everyone who checks the store first.
- This loosens the rule: someone who can write to a store can clear their own waiver edit with a second, visible `memforge: waiver` commit. Review changes to the waiver file where you have untrusted writers.

## If your waiver file has `superseded_transition_waived_before`

That key waived findings by commit date, and a commit date is set by whoever pushes. It is retired and waives nothing. The audit says so in a warning. Replace it with `waived_through` as above, in a `memforge: waiver` commit. The findings it used to waive come back as BLOCKERs until you do.

## The setting `audit.audit_window_days`

It no longer limits which commits are judged. It stays in the config only to set the length of the cutover when `decision_bearing_tags` shrinks. The Python functions `run_concurrency_audit`, `tier2_findings` and `label_audit` no longer take an `audit_window_days` argument.

## A file git lists but cannot read

If a commit's tree lists a file and the object that holds its content is missing from the repository, the audit reports a BLOCKER that names the commit, the file and the revision it could not read it at, and says the commit's label and authority changes were not evaluated. The same goes for a blob over 16 MiB, a link whose text cannot be read, and a tree that lists a name twice or out of order. Other findings on that file are still reported and may describe the unreadable side as absent. In a shallow clone, or a clone whose config names a promisor remote, missing objects are expected, so there the report is a warning, which does not fail `--strict`. `memforge export` refuses to run for the same reason. A `.git` folder that git cannot use (a malformed config, a bad HEAD, a checkout owned by another user) is a BLOCKER too, and for ownership the text says to run the audit as the owner or to mark the folder with `git config --global --add safe.directory`. After about twenty such files the report counts the rest in one line. To clear it, make the object available again (fetch the full history, or restore the object) and run the audit again.

## CI that checks out a shallow clone

A shallow clone shows only its newest commits, so the older ones are not judged, and neither is the oldest one it holds, which has no parent to be compared with. A clean store gives no false finding there. The audit prints a warning that names the shallow clone and says the commits before it were not evaluated. A warning does not fail `--strict`. To judge the whole history in CI, fetch it all (`fetch-depth: 0` in GitHub Actions).

Replacement refs (`refs/replace`) and a graft file show a different history on the machine that holds them. The audit ignores both, judges the stored commits, and prints a warning for each one it finds.

## Migrating a 1.x store

The migration runs the same audit, so an old finding stops it with `audit_blocker`. Add the baseline above, then run `memforge migrate` again, or let the next write migrate the store. The waiver commit is an ordinary commit and goes through the migration with the rest.

## Speed

The label walk already read every commit. The other walk now does too, so there is more to judge than before. The audit does it without a git process per commit: one long-lived `git cat-file --batch` process reads every file version and tree, and two streamed `git log` calls give each commit's changed files and renames. A merge, a name with a line break in it, and a commit past the limits on what is kept in memory still use calls of their own, so a history with many merges starts more processes than a linear one of the same length. A reader that dies, stops answering for five minutes, or answers out of step fails the audit with a BLOCKER that says the history was not evaluated.

On two real stores of about 2,800 commits (1,600 files) and about 3,400 commits (1,100 files), the audit took about 28 minutes and more than 50 minutes when every file version was read by its own git process. It now takes one to two minutes on a laptop under load. Most of what is left is the comparison of a new memory body with the bodies of deleted ones, which decides whether a recreated memory keeps the label of the one it replaces. The findings are the same.
