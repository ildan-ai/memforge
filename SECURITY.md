# Security Policy

## Reporting a vulnerability

Please report security vulnerabilities **privately**. Do not open a public GitHub issue for a vulnerability.

Two channels are accepted:

1. **GitHub private security advisory** (preferred). Open an advisory at
   https://github.com/ildan-ai/memforge/security/advisories/new. GitHub
   notifies maintainers privately and provides a coordination workspace.
2. **Email**: `security@ildan.ai` with the prefix `[memforge-security]` in
   the subject line. For an encrypted channel, ask at that address first.

Include:

- Affected component (tool name, file path, line range when applicable).
- Reproduction steps or proof-of-concept.
- Your assessment of impact (data leak, RBAC bypass, supply-chain, etc).
- Whether you've coordinated disclosure with any other party.

## Response timeline

- **Acknowledgment**: 7 calendar days.
- **Triage + initial assessment**: 14 calendar days.
- **Fix or compensating control**: 90 calendar days for high-severity reports
  (memory data exposure, RBAC bypass, audit-log integrity break, secret-scan
  evasion). Lower-severity reports may take longer; the maintainer commits
  to a target date in the acknowledgment.

These targets reflect a small-team-maintainer reality. They are commitments,
not legal guarantees.

## Disclosure policy

This project follows **coordinated disclosure**. Once a fix lands, the
reporter and maintainer agree on a disclosure date (default: same day as
the patched release). Public credit to the reporter unless you ask
otherwise.

CVEs are requested for confirmed high-severity vulnerabilities via the
GitHub Security Advisory CVE flow.

## Supported versions

| Version | Status |
| --- | --- |
| 3.1.x | Supported (current) |
| 3.0.x | Security fixes for 90 days from the first 3.1.0 release |
| 2.0.x | Security fixes for 90 days from the first 3.0.0 release |
| < 2.0 | Not supported |

Only the current minor line (3.1.x) receives security fixes. When the next
minor line ships, security fixes for the prior line continue for 90 days from
that line's first release; after that window, upgrade to the current minor to
stay supported. Patch releases within the current line always carry the latest
fixes. The 0.x lines carried an in-repo key system that 1.0 removed; they get
no further fixes.

## Scope

In-scope for security reports:

- Commit trust (`memforge sync`, v1.0.0+): any way to get a commit accepted
  that the committed signer list does not authorize, to move the recorded
  verified head without verification, or to run code during a sync. The
  limits the spec states under "Commit trust" (a pin vouches for earlier
  history, a merge is checked as one commit, a listed signer is trusted
  completely) are documented behavior, not vulnerabilities.
- Code execution / arbitrary file write outside the memory folder.
- Path traversal in `memory-link-rewriter`, `memory-rollup`, or any tool
  that resolves user-supplied paths.
- RBAC bypass in `memory-index-gen` (file leaks across access tiers).
- Audit-log integrity defects (`memory-audit-log` chain forge / replay).
- DLP scanner evasion (`memory-dlp-scan`) where a known-bad pattern is missed.
- Sensitivity-enforcement evasion (v0.4.0+): bypassing the export-tier gate
  (`memory-audit --export-tier`), the DLP label / content cross-check
  (`sensitivity_label_mismatch`), or the privileged-tier hard floor through
  unintended config paths, frontmatter parsing, or pattern coverage gaps.
- Frontmatter parser exploits causing tool misclassification (`memforge.frontmatter`).
- Supply-chain risks: dependency vulnerabilities exposed by memforge's pin set.

Out-of-scope:

- Bugs that require operator-supplied malicious memory folders AND the
  operator already has full filesystem access. The threat model assumes
  hostile contributors and hostile content, not a hostile operator.
- Denial-of-service via large memory folders (a real-world operator-side
  ergonomics concern, but not a security bug).
- Third-party adapter behavior (Cursor, Aider, Codex, VS Code Copilot);
  report those to the respective adapter's authors.

## Hall of fame

Security researchers who report valid vulnerabilities are listed below
unless they request anonymity.

(empty for now)
