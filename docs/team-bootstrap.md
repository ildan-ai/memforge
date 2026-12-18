# Team setup: shared memory with commit trust

How to share one MemForge store between people and agents. Trust comes from signed git commits and a signer list the store commits. MemForge holds no keys. Your organization's identity, signing and git host controls decide who can sign.

Read the [Implementation status](#implementation-status) and the [limits](#what-commit-trust-does-not-protect) before you rely on it.

## Implementation status

This guide describes what the package does. Commit trust is the model introduced in 1.0, and 2.0 leaves it unchanged. A 2.0 store is an OKF bundle (see [Migrating to 2.0](./migrating-to-2.0.md)); a store that has a git remote or a signer list migrates only when you run `memforge migrate --confirm-clients-upgraded`, so upgrade every machine that syncs it first.

**It implements:**

- `memforge sync`: fetch the shared branch, check every first-parent commit against the committed signer list, then fast-forward and record where verification stopped. It has `--check`, `--trust-head <commit>` and `--adopt-local`.
- `memforge init-store`: create the `.memforge/` layout and, with `--mode`, a signer list for that mode.
- The `ssh` mode, which has no receiver-local input except the installed `git` and `ssh-keygen`.

**It refuses until their proofs pass:** the `gpg` and `keyless` modes. A commit whose parent holds a `gpg` or `keyless` list is refused with `mode_unreleased` until the mode is released. Check the release notes before you plan around either.

**It does not do:**

- Check anything outside `memforge sync`. Plain `git pull`, `git merge`, `git checkout`, and edits in your work tree are not checked. No other MemForge command is gated on verified state.
- Sign or verify a memory file. Trust is on the commit, not the file.
- Manage keys, rotation, revocation, recovery or a registry. Those belong to your organization.
- Prove which person or agent wrote a memory after a squash merge or a copy. `agent_session` and `on_behalf_of` are advisory text.

Upgrading from an older version? See [Migrating to 1.0](./migrating-to-1.0.md).

## How it works

The store must be the top level of its git repository. Run `memforge sync` from there, or pass `--memory-root` with that top level. Anywhere else it exits 1 with `root_not_toplevel`. It must also be the main work tree: a linked work tree made with `git worktree add` shares the repository's config, and with it the verified head, so `sync` exits 1 with `linked_worktree`. Sync from a clone instead (a work tree of a bare repository has no main work tree).

1. The store holds one signer list under `.memforge/`: `allowed_signers` (`ssh`), `allowed_gpg_fingerprints` (`gpg`) or `allowed_identities` (`keyless`).
2. Every commit on the shared branch's first-parent chain must be signed by someone the list named in the commit before it. A commit cannot add its own signer. A merge is checked as one commit: its signer vouches for what it merged in, and the commits on the merged side are not checked one by one.
3. `memforge sync` checks that for every new commit. If one fails, sync refuses. There is no override flag.
4. The first time, you tell sync where to start with a pin. The pin is a commit you trust. Older commits are not checked.
5. Sync records where it stopped in your local `.git/config` (`memforge.verifiedHead`), so it does not start over.

## Case 1: two people, a private GitHub repository (`ssh`)

Each person, inside the store's repository (the creator after `git init`, everyone else after `git clone`):

```bash
git config gpg.format ssh
git config user.signingkey ~/.ssh/id_ed25519.pub
git config commit.gpgsign true
```

Put both public keys in `.memforge/allowed_signers`, one line each. The name is only a label. Use one name per person.

```text
alice namespaces="git" ssh-ed25519 AAAA...
bob namespaces="git" ssh-ed25519 AAAA...
```

Do not use `valid-after`, `valid-before` or `cert-authority` on a line. They make the whole list invalid. Do not paste only a `.pub` file's content either: each line needs the name and `namespaces="git"` in front of the key, or every commit by that signer is refused with `ssh_not_verified`.

The creator commits the list in a signed commit and pushes with an upstream, so sync knows which remote branch to check:

```bash
git push -u origin <branch>
memforge sync --adopt-local
```

Without an upstream, sync exits 1 with `no_upstream`.

This pins your local `HEAD`. It is a statement that you vouch for this clone, not a check, and the command says so.

The other person clones, sets the three `git config` lines above, and runs the sync with the full commit id the creator gives them (usually the head of the creator's last sync; `git rev-parse HEAD` prints it):

```bash
git clone <repo-url> memory && cd memory
memforge sync --trust-head <commit>
```

From then on, both people use `memforge sync` to take in new history. Merge locally and push.

Host enforcement depends on your plan. Branch protection on private repositories can need a paid plan. Without it, the only control is each person's `sync`.

## Case 2: a company with single sign-on and required signed commits

- The host requires signed commits on the shared branch.
- A code owners rule covers `.memforge/`, so changes to the signer list need review.
- The list (`allowed_signers` or `allowed_gpg_fingerprints`) is generated from your identity provider's key records.
- In `gpg` mode each receiver's keyring must hold the signers' public keys.
- Each receiver runs `memforge sync --trust-head <commit>` once.

The host enforces signing. `sync` enforces the committed list. Hosts check that a commit is signed with a registered key. They do not check that the key is on the list. An unlisted but registered signer can reach the branch, and `sync` then refuses it for everyone until the remote's owner removes the commit.

If you merge through the host's web page, the host signs the merge with its own key. A list that holds the host key trusts everyone the host lets merge. Which host merge styles work with which mode has not been verified. Until it is, merge locally with a signed merge commit.

## Case 3: keyless signing (`gitsign`)

`.memforge/allowed_identities` lists each certificate identity and issuer, one pair per line:

```text
<certificate-identity> <oidc-issuer-url>
```

Matching is exact. Receivers install `gitsign` with their organization's trust configuration and run `memforge sync --trust-head <commit>`. It needs network access to the trust roots and the log, and an outage refuses every commit.

This mode has not been run against the real tool, and it is refused until its proofs pass.

## Daily use

```bash
memforge sync --check   # fetch and verify, change nothing local
memforge sync           # verify, fast-forward, record
```

`--check` fetches like any run, so the one remote-tracking ref for your upstream branch and its objects may update. It does not move your branch, change your work tree or write `verifiedHead`. It prints whether `HEAD` equals `verifiedHead`.

Each run prints one line per tool, `verifier <name>: path=... version=... sha256=...`, for `git`, `ssh-keygen`, `gpg` and `gitsign`. For each mode whose list judged a commit in this run it prints a mode line; a run with no new commit to judge prints none. For example `mode ssh: verdict has no receiver-local input except the git and ssh-keygen executables`. For `gpg` and `keyless` the text is `verdict depends on this receiver's keyring, configuration and clock`. With `--check` it also prints `HEAD equals verifiedHead: yes` or `no` (with `(verifiedHead is unset)` on a first sync).

## Sync exit codes and reasons

| Exit | Meaning |
| --- | --- |
| 0 | Verified and recorded. With `--check`: verified, nothing recorded. |
| 2 | A commit or the history failed a check. The message starts `memforge sync: refused (<reason>)` and names the first failing commit. |
| 1 | Sync could not run or could not finish. The message starts `memforge sync: <reason>:`. No commit was judged bad, except for `bad_commit`. |

A script that treats exit 2 as "do not trust this remote" and exit 1 as "fix the setup and run again" matches these meanings, with two exceptions. `diverged` exits 1, and a rewritten remote can show up as `diverged` (see Troubleshooting). `bad_commit` exits 1 but names a commit in the range sync was checking, usually one it fetched, whose parent header memforge cannot read (for example a parent id in uppercase hex, which git accepts and stores). Treat a `bad_commit` from the remote as a refusal.

**Exit 2 reasons:** `history_rewrite`, `shallow_range`, `commit_too_large`, `mode_unreleased`, `ambiguous_list`, `list_missing`, `list_invalid`, `list_removed`, `unsigned`, `ssh_not_verified`, and for `gpg` and `keyless` `bad_signature`, `no_key`, `expired`, `revoked`, `signer_not_listed`, `verifier_failed`, `gitsign_missing`, `keyless_not_verified`.

**Exit 1 reasons:** `no_pin`, `pin_refused`, `pin_invalid` (`--trust-head` needs the full commit id), `bad_arguments` (both pin flags), `diverged`, `ff_failed`, `state_write_failed`, `root_not_toplevel` (the memory root is not the repository top level), `linked_worktree` (the memory root is a linked work tree), `fetch_failed`, `no_branch` (detached `HEAD`), `no_upstream`, `state_invalid`, `git_missing`, `not_a_repository`, `object_missing`, `bad_commit`, `isolation_failed`, `git_failed`, `tool_in_store` (a `git`, `ssh-keygen`, `gpg` or `gitsign` on `PATH` resolves to a file inside the store).

The spec defines each one.

When sync refuses a commit, your local branch, work tree and recorded state do not move. Fetched objects and the one remote-tracking ref may have been updated, and are never used. The way out is the remote's owner removing the commit. In `gpg` and `keyless`, a refusal can be local (a missing key, no network). Fix your keyring or network and run it again.

## Adding and removing a signer

Add a signer: a listed signer edits the list and commits it in a signed commit. Receivers pick it up on the next sync.

Remove a signer: a listed signer deletes the line in a signed commit. This stops that key's later commits only. It does not undo what the key already signed. If the key was stolen, also rotate it in your own identity system and review what it signed.

Change mode: a listed signer deletes the old list and adds the new one in one commit. That commit is judged under the old mode and later commits under the new one.

## What commit trust does not protect

- Content that reaches an agent by any path other than `sync`.
- A stolen or misused listed key. There is no revocation and no reach-back.
- Anyone who holds a listed key or can merge. Any listed signer can add another.
- A compromised host, a host admin, and everyone the host lets merge.
- An agent running in a listed person's session. The commit that holds its memory carries that person's signature.
- Prompt injection written by a trusted signer.
- Rollback or deletion by a listed signer.
- A host with branch protection off.

A pin vouches for earlier history without checking it. A pin from a compromised teammate pins a compromised history.

See [known limitations](../spec/known-limitations.md) and the "Commit trust" section of [the spec](../spec/SPEC.md).

## Troubleshooting

- **`no_pin`**: this is a first sync. Pass `--trust-head <commit>` or `--adopt-local`.
- **`pin_refused`**: sync already has a starting point. Drop the pin flag. To start again, make a fresh clone.
- **`diverged`** (exit 1): your local branch and the remote each have commits the other lacks. Sync never merges. Most often you have local commits: merge or rebase with git, sign the result, then sync. If you have none, the remote may have been rewritten. Treat that as an incident and ask the remote's owner.
- **`history_rewrite`** (exit 2): the commit you last verified is not in the history sync is asked to accept. Treat it as an incident. Local files are untouched. A force-pushed remote reports this only when your local branch is behind the new remote head; when your branch still sits on the old head it reports `diverged` instead.
- **`linked_worktree`** (exit 1): the memory root is a linked work tree. Run `sync` in a clone, or in the main work tree when the repository has one. Switching one checkout to another branch can also give `history_rewrite` when that branch does not descend from your last verified commit.
- **`commit_too_large`** (exit 2): a commit on the range is over 1 MiB (1,048,576 bytes). `sync` never read it. Git itself still downloaded it. Treat it like any refused commit: the remote's owner removes it.
- **`shallow_range`**: your clone is shallow and does not hold the range. Deepen it with `git fetch --unshallow`.
- **Two ids for one commit** (`diverged` after your own push, or `history_rewrite` after you rebase): A signature covers a commit's content, not its id. A remote can re-encode the signature of a listed signer's commit and so give the same content a second valid id. `sync` accepts either id. A receiver that holds the other id may see `diverged` or `history_rewrite`. No content has changed if the two commits are equal once their signature headers are removed. To recover:
  1. `git fetch`, then compare: `git diff <your commit> <fetched commit>` prints nothing, and `git cat-file commit` of the two differs only in the `gpgsig` lines. If the content differs, stop: that is a changed commit, not a second id. Treat it as an incident.
  2. Move your local work onto the fetched commit and sign it again: `git rebase -S --onto <fetched commit> <your commit>`. With no work after your commit, this just moves your branch to the fetched commit.
  3. `memforge sync`.
  4. If sync now says `history_rewrite`, your verified head is the old id and sync has no reset. Make a fresh clone and pin it at the fetched commit you compared: `memforge sync --trust-head <fetched commit>`.
- **`ff_failed`**: local work-tree changes block the fast-forward. Commit or discard them and run sync again.
- **`ssh_not_verified`**: a bad signature, a key not on the list, or no `ssh-keygen` all look the same. Read git's message that sync prints unchanged.
- **`list_invalid`**: the list in the commit before the one being judged does not parse, has no entries, is over 1 MiB, holds a control character other than tab, has a non-ASCII character or a double quote outside `namespaces="..."` in an `ssh` entry, or a line uses `valid-after`, `valid-before` or `cert-authority`. The spec's "List grammar" gives the full rules.
- **`list_removed`**: the commit being judged leaves no single valid list behind it. The detail names why: `list_invalid` (the list it writes does not parse, for example a `valid-after` line), `list_missing` (it deletes the list; the detail text reads `no list file in the first parent`, and it means the commit's own tree) or `ambiguous_list` (it adds a second list). The commit is refused even if its signature is good. An unsigned commit is refused `unsigned` before its own list is read.
- **`no_upstream`** (exit 1): the branch has no upstream. Push with `git push -u origin <branch>`, or run `git branch --set-upstream-to origin/<branch>`.
- **`mode_unreleased`**: the store uses a mode this release has not released. Use `ssh`.
