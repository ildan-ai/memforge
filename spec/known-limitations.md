# MemForge known limitations

**Status:** Living document. It covers spec v2.0.0 and reference package 2.0.0. Each release updates it.

## Why this document exists

It lists what the release does not do and what it has not yet proven, so a deployer decides with the facts in view. Where a mechanism has not been run against the real tool, this file says so.

This is not an external audit. The project's own review does not replace independent red-teaming or a third-party penetration test, and neither has been performed.

## Commit trust: residual risks

These are the residuals of the trust model in `SPEC.md` §"Commit trust (v1.0.0+)". They are not defects. They are the edges of the design.

- **Unverified content reaches agents by any path other than `memforge sync`.** Plain `git pull`, `git merge` or `git checkout`, edits or new files in the work tree, and never running `sync` all put unverified content in front of an agent. No other MemForge command checks verified state, warns or refuses. The control for that path is the git host's branch protection and required signed commits. `sync` is a detective check for people who run it.
- **A listed key is trusted completely.** There is no revocation, no reach-back and no second approval inside MemForge. Removing a key from the list stops later commits only. Any listed signer can add another signer.
- **The host and the people who can merge are in the trust base.** A compromised host, a host admin, or anyone the host lets merge can put content on the branch. Hosts enforce signed commits and registered keys, not membership in the committed list, so an unlisted but registered signer can reach the branch. `sync` then refuses it for everyone.
- **Agents commit under a person's signature.** An agent that runs in a listed person's session produces commits that carry that person's signature. Per-agent attribution is advisory only (`agent_session`, `on_behalf_of`). Attribution does not survive a squash merge or a copy.
- **A trusted signer can write a prompt injection.** Signing proves who committed, not that the content is safe.
- **`gpg` and `keyless` verdicts can differ between receivers.** They depend on each receiver's keyring, revocation certificates, clock, trust roots and network. Two receivers can disagree on one commit. In `ssh` mode verdicts agree only across receivers whose `git` and `ssh-keygen` executables behave the same; versions and SHA-256 values are printed, not pinned.
- **A refused commit blocks everyone.** Until the remote's owner removes it, every receiver who runs `sync` is refused. There is no override flag. `keyless` also refuses every commit during an outage of its trust roots or log.
- **A pin vouches for history it does not check.** A pin from a compromised teammate pins a compromised history. A local user can clone again and pin past a refused commit, or edit local configuration. MemForge offers no command for it and cannot prevent it.
- **Verification costs one `verify-commit` per commit** in the range being checked.
- **The store must be the top level of its git repository.** `memforge.verifiedHead` is one key per repository, so `sync` refuses a memory root that is not the repository top level (`root_not_toplevel`). A store that lives in a subfolder of a larger repository cannot use `sync` until it moves.
- **A listed signer can block later syncs on purpose,** with a valid list of keys nobody holds or a switch to a mode receivers refuse.

## Commit trust: mechanisms not yet proven with the real tools

- **`keyless` has not been run.** Every statement about the `gitsign` interface is unrun: the exact `verify` arguments, exact-match behavior for identity and issuer, and what `gitsign` returns for each failure. It is exit-code only by design, so the contract is small, but it is unproven. The reference implementation refuses the mode until a run against the real `gitsign` and a test certificate and log instance passes.
- **`gpg` was observed in a scratch setup, not proven in CI.** The status-line rules were observed on one GnuPG and git version with a scratch keyring. The nine-argument `VALIDSIG` form comes from the GnuPG documentation and is tested from a fixture only. The reference implementation refuses the mode until its proofs pass, including a run against the real `gpg`.
- **Host-generated commits are unverified.** What a host signs on a web merge or squash merge has not been checked against any mode. No web-merge workflow is promised. Until a real host commit is verified against a mode, the supported path is a locally signed merge. An `ssh` store cannot accept a GPG-signed host commit.
- **The environment passed to `gitsign` has not been run.** The declared pass-through list (`HOME`, `GITSIGN_*`, `SIGSTORE_*`, the proxy variables and `SSL_CERT_FILE` and `SSL_CERT_DIR`) is a design choice that has not been tried against a real `gitsign` with a real organizational trust configuration. It must be confirmed before `keyless` is released.
- **Environment injection through `GIT_CONFIG_COUNT` was not tested.** The cleared environment used for verification is the mechanism that is relied on.
- **The first-sync pin is a statement, not a check.** `--adopt-local` and `--trust-head` record trust a human established.

A mode that is refused because its proofs have not passed is the release gate working. It is not a defect.

## File-system and output limits

- **Windows: a link swapped in for a file that does not exist yet.** A file cannot be opened relative to a folder handle on Windows, so the check for a link and the open are two steps. On Windows, a link swapped in for a file that does not exist yet, between the check and the open, has its target created empty before the write is refused; nothing is written through it. A link already there is refused before the open. Linux and macOS open the file relative to a folder handle and do not have this gap.
- **Windows: line endings.** In a 1.x folder, files are written with the platform's newline, so a file written on Windows ends its lines with CRLF. In a 2.0 folder, MemForge writes LF on every platform. Every reader accepts LF and CRLF, including a CRLF checkout of a store, and `memory-index-gen --check` reads either.
- **`memforge paths` writes folder names as bytes.** Every other command-line tool that prints text from a store shows control characters from file names, frontmatter and quoted text as visible escapes (for example `\x1b`). `memforge paths` writes the default folder names as file-system bytes by design, so scripts get the real name.

## Labels, export and the label audit (2.0)

Labels are metadata that MemForge's own operations honor (recall, index generation, export and cloud dispatch). They do not stop a local program from reading a file. `memforge export --okf` and the Tier 2 audit add checks around them, with these edges (see `SPEC.md` "Label changes" and its Limits note).

- **A plain public copy is not paired with the original.** A copy of a restricted memory's text, added as a new memory, is a new memory and its label is its author's declaration. The check does not pair it with the original while the original is still in the store. Deleting the original afterwards does not change that: whether the copy is flagged then depends on the order in which the audit walks the history, so do not rely on it.
- **Short and rewritten bodies are not paired.** A body (the text after the frontmatter) shorter than 40 characters is not compared with earlier versions. Neither is a body rewritten below the 50 percent similarity bar (paraphrased, translated or padded), a body past the first 20000 characters, or a memory beyond the 5000 versions the check remembers.
- **A repository writer can waive a lowering,** and a lowering that is not committed is not seen. History git cannot show (a shallow clone, or history that was rewritten or replaced) is not seen either; export stops on a shallow clone.
- **A detect-secrets program committed in a linked repository can still run.** When a tool is given a memory folder reached through a link, and the repository the link was written through holds a detect-secrets program, that program runs if its folder is on `PATH`. The lookup refuses a program inside the repository that holds the folder's real location, not the one the link was written through. A repository folder you do not trust is unsafe on `PATH` anyway, because it runs your other tools too.

## Scanning and detection (2.0.2)

- **`memory-dlp-scan --strict` does not fail on a coverage gap.** A file over 8 MiB is scanned only up to its first 8 MiB (`file_truncated_for_scan`), and a symbolic link, an unusable store config, or a named folder that is missing or not a folder is reported, but all four are MAJOR findings. `--strict` stops on BLOCKER findings only; use `--strict-major` to stop on a gap too. A secret placed after the first 8 MiB of a file is not seen.
- **A secret in the exact form and place of a public value is not reported.** The scan leaves out the public values MemForge writes into a store, one whole value at a time: the `fingerprint` and `synonyms_hash` of the recall index, the store's own path in it, `base` in the migration links, the 40-hex fingerprints of `allowed_gpg_fingerprints`, the public keys of `allowed_signers`, the full commit ids listed under `waived_commits`, and the SHA-256 values and leading store path of an audit log record. Each counts only in its own file, directly in the store's own `.memforge` folder (the audit log at the top of the store), at its own place and of its exact form. Everything else in those files is scanned. A secret that has exactly the form of such a value and sits exactly in its place, such as a 64-hex secret written as the `fingerprint` of the index, looks the same as the value and is not reported. The same holds for the bytes of a public key: 32 bytes written as an ed25519 key, the x coordinate of a point on a NIST curve (32, 48 or 66 bytes; the point is checked to be on the curve), or a run of bytes shaped like an RSA modulus (an odd number with its top bit set, a whole number of 64-bit words, from 1024 to 16384 bits; a real modulus cannot be told from one that only looks like it). A file that is not in the layout MemForge writes, or does not parse, is scanned whole.
- **The deep scan has no size cap.** The optional `detect-secrets` layer reads each file in full, whatever its size.
- **A compressed archive is not opened.** A `.zip`, `.tar.gz` or `.gz` file in a store is read as bytes, not unpacked, so a secret inside it is not found. The scan reports the file as a MAJOR finding, so `--strict` passes and `--strict-major` fails.
- **`.git` and `__pycache__` are not scanned.** A `--memory-folders` run leaves them out and prints that under "DLP: clean". They hold version-control internals and bytecode, not store content; staged and committed content is what `--staged` covers. A text file someone puts in `__pycache__` is not scanned either.
- **A secret in a file or folder name is not scanned.** The scan reads file contents. A name is printed in a finding when its file has one, and that print is escaped for the terminal but not redacted.
- **`--staged` uses the setting of the folder you run it from.** `memory-dlp-scan --staged` reads `dlp.enforce_sensitivity_cross_check` from the config at or above the working folder, not from a store nested below it. `--memory-folders` and `--paths` use the config of the store each file is in.
- **`memforge migrate --dry-run` reads the last commit.** The plan and the build work from the committed tree, so an uncommitted edit can still stop the real run. The dry run prints one line when the folder has uncommitted changes. It runs no program named in the store's git config and does not refresh git's index.
- **`memforge-detect` does not judge a store whose config it cannot use.** When the config found for a store, in it or in a folder above, cannot be read or parsed or names a newer spec major than this tool, the run leaves the integrity and convention-drift categories unchecked for it, keeps their open items open, says so on standard error and exits 1.

## Programs git starts (2.0.3)

- **Commands that write still run hooks and content filters.** MemForge keeps a store's own git config from starting a program while it reads the store: a signature program, a file system monitor, a partial clone's remote program, a content filter or a diff driver. No read command asks git to apply a filter or a text conversion to work-tree content. A command that writes works as git does: `memory-promote`, `memforge-resolve`, `memory-watch`, `memforge migrate` (the automatic migration included), `memforge migrate --revert` and the fast-forward of `memforge sync` stage, commit or check out files, so the repository's hooks and the content filters its config names run. The program that signs a commit does not come from the repository: it is read from the user's own config (the system and global files, with their includes, and the `GIT_CONFIG_*` variables and `git -c` settings the environment passes), or git's default program is used. Run these commands only in a store you trust.

## Removed in 1.0.0

Per-memory signatures, the operator registry, agent attestations, sender sequences, key rotation, revocation and recovery, the messaging adapter contract, and the 13 commands that implemented them are removed. See `docs/migrating-to-1.0.md`. Legacy `identity` and `signature` frontmatter is preserved and ignored.

## Other deferred refinements

- **Embedding or semantic ranking in recall.** Matching is deterministic keyword, light-stem and synonym expansion. Embedding ranking is out of scope; promote it if recall miss-rate data justifies it.
- **Per-file incremental recall index build.** The reference build recompiles the whole index when the fingerprint of the memory files (name, size and modification time) differs from the stored one, or when any memory file's modification time is within 2 seconds (inclusive, either side) of the build time stored in the index, and skips the rebuild otherwise. A file touched in the last 2 seconds before a build is therefore rebuilt on each query until the window passes. Every query stats each memory file to compute that fingerprint; no file content is hashed. Adequate for typical folder sizes.
- **Lint scoring is non-normative.** The spec defines lint by the dimensions it scores and the safety posture it observes, not by a scoring algorithm. Do not treat a numeric score as a conformance signal.
- **The always-set budget is advisory.** It is a warning, never an integrity violation, so `--strict` is unaffected.
- **Wikilink rewriting is limited to the rename alias set** (old stem, name, uid). A uid-only strict mode for short-stem collision safety is deferred to a future major version.

## Reference CLI status

- `memforge resolve <topic>` is shipped as the standalone `memforge-resolve` console script. The spec defines the resolve operation by post-conditions, so the standalone script is conformant. Integration into the `memforge` dispatcher is the intended form and is not done.
- `memforge migrate-claim-block` is shipped as the standalone `memforge-migrate-claim-block` console script, with the same status.

## How this document is published

- `SPEC.md` cross-references this file as a sibling.
- The living version in this repository reflects the latest spec state. Git history keeps per-release snapshots.
