# Open Knowledge Format v0.3 (vendored copy)

MemForge 2.0 makes every memory store an OKF v0.3 bundle. `spec/SPEC.md` cites OKF sections by number (for example OKF §3.1, §3.2, §8 and §11.1). This folder keeps the exact text those citations refer to, so readers, and the OKF conformance checks that MemForge 2.0 adds, do not depend on a moving upstream.

- Source: https://github.com/open-knowledge-format/open-knowledge-format
- Commit: `527e81aff55992be21507e97004286789126f88c`
- Files: `SPEC.md` and `LICENSE.md`, copied byte for byte from that commit. They are not modified.
- License: Apache License 2.0, as stated in `LICENSE.md`.

To move to a newer OKF version, add a new folder beside this one and do not edit these files. In the new folder:

- copy the files from one pinned upstream commit and record it;
- check that each file's `git hash-object` equals the upstream blob;
- read that version's license again, and copy its `NOTICE` file too if it has one;
- add its upstream files to `.markdownlintignore`.

Markdown lint skips the two upstream files (see `.markdownlintignore`), because changing them to fit this repository's lint rules would break the byte-for-byte copy.
