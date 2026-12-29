"""Internal helper: v0.4+ multi-agent concurrency audit invariants.

Imported by `memforge.cli.audit` to fold competing-claim findings into the
existing audit report. Two layers:

  * Tier 1 (HEAD-pure): asymmetric supersession, exactly-one-active for
    `ever_multi_member: true` groups, status enumeration, cross-topic
    replaces, dangling replaces, alias cycle / non-mutual / cap, replaces
    cardinality cap.

  * Tier 2 (commit-log, optional): status transition, `superseded_by` write,
    decision_topic mutation and group-member deletion outside a resolve
    commit for the member's topic; resolve-commit scope violation; config
    edit outside a config-only `memforge: config` commit; waiver-file edit
    outside a waiver-only `memforge: waiver` commit; snooze edit outside a
    single-file `memforge: snooze <topic>` commit; `topic_aliases` edit on a
    current anchor outside its resolve or single-file `memforge: alias
    <topic>` commit. Authority fields are
    compared as parsed frontmatter on both sides of each commit. Judges every
    commit reachable from HEAD: no commit date decides whether one is judged.

The Tier 1 layer is load-bearing and history-independent. Tier 2 is
defense-in-depth and can be skipped on shallow clones or when git history
is not available.

Per spec (SPEC.md §"Multi-agent concurrency: competing claims"):
  - Live set: {active, proposed, gated}
  - Exit set: {superseded, dropped, archived}
  - Valid status enum: union of the two sets above.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter, OrderedDict, defaultdict
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, NamedTuple, Optional

import yaml

from memforge._git_batch import (
    MAX_BLOB_BYTES, ByteCache, GitBatchReader, GitReaderError, ObjectTooLarge,
    git_bytes, git_text,
)
from memforge._programs import ProgramInFolder, find_program_outside, git_env
from memforge._worktree_state import WorktreeStateError, changed_paths
from memforge.bundle import read_memory
from memforge.bundle_migrate import values_equal_by_meaning
from memforge.bundle_view import memory_view
from memforge.cli._config import TIER_ORDER
from memforge.discovery import (
    folder_is_2_0,
    is_generated_name,
    read_text_no_follow,
    walk_md_files,
)
from memforge.frontmatter import has_frontmatter, parse


VALID_STATUSES = {"active", "proposed", "gated", "superseded", "dropped", "archived"}
LIVE_STATUSES = {"active", "proposed", "gated"}
EXIT_STATUSES = {"superseded", "dropped", "archived"}

REPLACES_CARDINALITY_CAP = 20
ALIAS_CARDINALITY_CAP = 10
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SLUG_RESERVED = {
    "con", "aux", "nul", "prn",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
    ".", "..",
}
SLUG_RESERVED_PATTERN = re.compile(r"^(con|aux|nul|prn|com[0-9]|lpt[0-9])(\..*)?$")
SLUG_MAX_LEN = 64

Finding = tuple[str, str]  # (severity, message); severity ∈ {"BLOCKER", "MAJOR", "WARN"}


def _audit_env() -> dict[str, str]:
    """The environment for every git command of the history walk: the real
    commit objects and their real parents. A replacement ref or a graft file
    can show a history other than the one a clone receives, and both are local
    to whoever holds them, so neither is applied."""
    env = git_env()
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_GRAFT_FILE"] = os.devnull
    return env


# ---------- collection ----------


# Fields the checks below use as dictionary keys or look up in sets.
_TEXT_KEYS = ("status", "uid", "decision_topic")


def _skipped(path: Path, root: Path, generated_skipped: bool) -> bool:
    """Archive folders are pruned only below the audited folder, so an
    ancestor directory never hides a store in any form. Generated index.md
    and log.md are skipped in a 2.0 folder only."""
    if path.name == "MEMORY.md":
        return True
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    if "archive" in parts or ".archive" in parts:
        return True
    return generated_skipped and is_generated_name(path.name)


def collect_state(target: Path) -> tuple[dict[str, list], dict[str, dict[str, Any]]]:
    """Walk all .md files (excluding MEMORY.md and archive folders) and parse frontmatter.

    Returns:
      - groups: dict mapping decision_topic slug -> list of (path, fm, body) tuples
      - by_uid: dict mapping uid -> fm (for cross-reference checks)
    """
    groups: dict[str, list] = defaultdict(list)
    by_uid: dict[str, dict[str, Any]] = {}
    generated_skipped = folder_is_2_0(target)
    for path in sorted(walk_md_files(target)):
        if _skipped(path, target, generated_skipped):
            continue
        try:
            text = read_text_no_follow(path, root=target)
        except OSError:
            continue
        if not has_frontmatter(text):
            continue
        fm, body = parse(text)
        if not fm:
            continue
        fm = dict(memory_view(fm).fm)
        # A file whose identity fields are not text takes no part in the
        # group checks, which use them as keys; tier 1 reports the file.
        if any(fm.get(k) is not None and not isinstance(fm[k], str) for k in _TEXT_KEYS):
            continue
        uid = fm.get("uid")
        if uid:
            by_uid[uid] = fm
        topic = fm.get("decision_topic")
        if topic:
            groups[topic].append((path, fm, body))
    return groups, by_uid


def collect_archived_uids(target: Path) -> dict[str, dict[str, Any]]:
    """Map uid -> frontmatter for memories under an `archive/` or `.archive/` folder of the store.

    Only the uid lookup for `replaces` targets uses this map: an archived memory is never a
    live group member, so it must not be added to `groups`. Archived files are untrusted input:
    they are read with the same no-follow, in-root read and the same parser as the live walk,
    and a file that cannot be read or parsed is skipped (its uid counts as not found).
    A uid claimed by two archived files under different decision topics is left out.
    """
    by_uid: dict[str, dict[str, Any]] = {}
    conflicted: set[str] = set()
    generated_skipped = folder_is_2_0(target)
    for path in sorted(walk_md_files(target)):
        if path.name == "MEMORY.md":
            continue
        try:
            parts = path.relative_to(target).parts
        except ValueError:
            continue
        if "archive" not in parts and ".archive" not in parts:
            continue
        if generated_skipped and is_generated_name(path.name):
            continue
        try:
            text = read_text_no_follow(path, root=target)
        except (OSError, ValueError):
            continue
        if not has_frontmatter(text):
            continue
        try:
            fm, _ = parse(text)
            if not fm:
                continue
            fm = dict(memory_view(fm).fm)
        except (ValueError, yaml.YAMLError):
            continue
        if any(fm.get(k) is not None and not isinstance(fm[k], str) for k in _TEXT_KEYS):
            continue
        uid = fm.get("uid")
        if uid and isinstance(uid, str):
            seen = by_uid.setdefault(uid, fm)
            if seen.get("decision_topic") != fm.get("decision_topic"):
                # Two archived files claim one uid under different topics:
                # neither is trusted to answer the cross-topic check.
                conflicted.add(uid)
    return {uid: fm for uid, fm in by_uid.items() if uid not in conflicted}


# ---------- slug validation ----------


def _is_valid_slug(slug: str) -> bool:
    if not isinstance(slug, str) or not slug:
        return False
    if len(slug.encode("utf-8")) > SLUG_MAX_LEN:
        return False
    if slug in SLUG_RESERVED:
        return False
    if SLUG_RESERVED_PATTERN.match(slug):
        return False
    return SLUG_RE.match(slug) is not None


# ---------- tier 1: HEAD-pure invariants ----------


def tier1_findings(
    target: Path,
    groups: dict[str, list],
    by_uid: dict[str, dict[str, Any]],
    archived_by_uid: Optional[dict[str, dict[str, Any]]] = None,
) -> list[Finding]:
    out: list[Finding] = []

    # Status enumeration BLOCKER + slug validation BLOCKER, applied per file.
    for topic, members in groups.items():
        if not _is_valid_slug(topic):
            for path, _, _ in members:
                out.append((
                    "BLOCKER",
                    f"{path.name}: decision_topic '{topic}' fails slug pipeline "
                    f"(must be lowercase ASCII, hyphen-separated, ≤64 bytes, regex "
                    f"`^[a-z0-9]+(-[a-z0-9]+)*$`, not in reserved-name denylist)",
                ))
        for path, fm, _ in members:
            status = fm.get("status")
            if isinstance(status, str) and status not in VALID_STATUSES:
                out.append((
                    "BLOCKER",
                    f"{path.name}: invalid status value '{status}' "
                    f"(must be one of {sorted(VALID_STATUSES)})",
                ))

    # Status enumeration BLOCKER for memories WITHOUT decision_topic.
    # We need to walk every file (not just grouped ones).
    generated_skipped = folder_is_2_0(target)
    for path in sorted(walk_md_files(target)):
        if _skipped(path, target, generated_skipped):
            continue
        try:
            text = read_text_no_follow(path, root=target)
        except OSError:
            continue
        if not has_frontmatter(text):
            continue
        fm, _ = parse(text)
        if not fm:
            continue
        fm = dict(memory_view(fm).fm)
        # One wrongly typed field must be a finding for that file, never an
        # exception that ends the pass for every other file.
        for key in _TEXT_KEYS:
            if fm.get(key) is not None and not isinstance(fm[key], str):
                out.append(("BLOCKER", f"{path.name}: field '{key}' must be text"))
        if isinstance(fm.get("decision_topic"), str) and fm["decision_topic"]:
            continue  # already checked above
        status = fm.get("status")
        if isinstance(status, str) and status not in VALID_STATUSES:
            out.append((
                "BLOCKER",
                f"{path.name}: invalid status value '{status}' "
                f"(must be one of {sorted(VALID_STATUSES)})",
            ))

    # Per-group invariants.
    for topic, members in groups.items():
        out.extend(_tier1_group_findings(topic, members, by_uid, archived_by_uid))

    # Cross-topic alias mutuality + cycle detection.
    out.extend(_tier1_alias_findings(groups))

    return out


def _tier1_group_findings(
    topic: str,
    members: list,
    by_uid: dict[str, dict[str, Any]],
    archived_by_uid: Optional[dict[str, dict[str, Any]]] = None,
) -> list[Finding]:
    out: list[Finding] = []

    actives = [(path, fm) for path, fm, _ in members if fm.get("status") == "active"]
    superseded = [(path, fm) for path, fm, _ in members if fm.get("status") == "superseded"]
    live = [(path, fm) for path, fm, _ in members if fm.get("status") in LIVE_STATUSES]

    any_ever_multi = any(fm.get("ever_multi_member") is True for _, fm, _ in members)

    # Exactly-one-active BLOCKER for ever_multi_member groups.
    if any_ever_multi:
        if len(actives) != 1:
            out.append((
                "BLOCKER",
                f"decision_topic '{topic}': ever_multi_member is true but "
                f"{len(actives)} active members (expected exactly 1; "
                f"members={[fm.get('uid') for _, fm, _ in members]})",
            ))

    # Asymmetric supersession BLOCKER.
    winners_by_uid = {fm.get("uid"): fm for _, fm in actives}
    for path, fm in superseded:
        sb = fm.get("superseded_by") or []
        if not isinstance(sb, list) or len(sb) != 1:
            out.append((
                "BLOCKER",
                f"{path.name}: status:superseded but superseded_by has length "
                f"{len(sb) if isinstance(sb, list) else 'invalid'} (expected 1)",
            ))
            continue
        winner_uid = sb[0]
        if not isinstance(winner_uid, str):
            out.append((
                "BLOCKER",
                f"{path.name}: superseded_by entry is not a uid string "
                f"(got {type(winner_uid).__name__})",
            ))
            continue
        if winner_uid not in winners_by_uid:
            out.append((
                "BLOCKER",
                f"{path.name}: superseded_by points to '{winner_uid}' which is not "
                f"the sole status:active member of decision_topic '{topic}'",
            ))
            continue
        # Symmetric: winner's replaces MUST list this UID.
        winner_replaces = winners_by_uid[winner_uid].get("replaces") or []
        if not isinstance(winner_replaces, list):
            winner_replaces = []
        my_uid = fm.get("uid")
        if my_uid not in winner_replaces:
            out.append((
                "BLOCKER",
                f"asymmetry: {path.name} (uid={my_uid}) lists superseded_by={winner_uid} "
                f"but winner's replaces does not contain {my_uid}",
            ))

    # Cross-topic replaces BLOCKER + dangling replaces BLOCKER + cardinality MAJOR.
    for path, fm, _ in members:
        replaces = fm.get("replaces") or []
        if not isinstance(replaces, list):
            out.append((
                "BLOCKER",
                f"{path.name}: replaces is not a list",
            ))
            continue
        if len(replaces) > REPLACES_CARDINALITY_CAP:
            out.append((
                "MAJOR",
                f"{path.name}: replaces cardinality {len(replaces)} > {REPLACES_CARDINALITY_CAP} cap",
            ))
        my_topic = fm.get("decision_topic")
        for ref_uid in replaces:
            if not isinstance(ref_uid, str):
                out.append((
                    "BLOCKER",
                    f"{path.name}: replaces entry is not a uid string "
                    f"(got {type(ref_uid).__name__})",
                ))
                continue
            ref_fm = by_uid.get(ref_uid)
            if ref_fm is None and archived_by_uid:
                # SPEC "Status": a superseded memory is archived, so a winner's
                # `replaces` target is expected there. It is not dangling.
                ref_fm = archived_by_uid.get(ref_uid)
            if ref_fm is None:
                out.append((
                    "BLOCKER",
                    f"{path.name}: replaces references '{ref_uid}' which is not "
                    f"on disk in this memory tree (dangling)",
                ))
                continue
            ref_topic = ref_fm.get("decision_topic")
            if ref_topic != my_topic:
                out.append((
                    "BLOCKER",
                    f"{path.name}: replaces references '{ref_uid}' with "
                    f"decision_topic='{ref_topic}' but proposer is in '{my_topic}' "
                    f"(cross-topic replaces forbidden)",
                ))

    # ever_multi_member monotonicity is a Tier 2 / commit-log check; not done here.

    return out


def _tier1_alias_findings(groups: dict[str, list]) -> list[Finding]:
    """Mutuality + cycle + cap on the topic_aliases graph.

    The canonical anchor of a group is the unique status:active member.
    Aliases live on the anchor's frontmatter.
    """
    out: list[Finding] = []

    # Build anchor-by-topic map.
    anchors: dict[str, dict[str, Any]] = {}
    for topic, members in groups.items():
        actives = [fm for _, fm, _ in members if fm.get("status") == "active"]
        if len(actives) == 1:
            anchors[topic] = actives[0]
        # If 0 or 2+ active, anchor is undefined; aliases are inactive but no
        # additional finding here (exactly-one-active BLOCKER already fires).

    # Cap + cycle detection over mutual-alias graph.
    mutual_edges: dict[str, set[str]] = defaultdict(set)
    for topic, anchor_fm in anchors.items():
        aliases = anchor_fm.get("topic_aliases") or []
        if not isinstance(aliases, list):
            out.append((
                "BLOCKER",
                f"decision_topic '{topic}': topic_aliases is not a list on anchor",
            ))
            continue
        if len(aliases) > ALIAS_CARDINALITY_CAP:
            out.append((
                "MAJOR",
                f"decision_topic '{topic}': topic_aliases cardinality {len(aliases)} "
                f"> {ALIAS_CARDINALITY_CAP} cap",
            ))
        for other in aliases:
            if not isinstance(other, str):
                out.append((
                    "BLOCKER",
                    f"decision_topic '{topic}': topic_aliases contains non-string entry",
                ))
                continue
            other_anchor = anchors.get(other)
            if other_anchor is None:
                out.append((
                    "WARN",
                    f"decision_topic '{topic}' lists alias '{other}' but that topic "
                    f"has no canonical anchor (zero or two-plus active members; alias inactive)",
                ))
                continue
            other_aliases = other_anchor.get("topic_aliases") or []
            if not isinstance(other_aliases, list):
                other_aliases = []
            if topic in other_aliases:
                mutual_edges[topic].add(other)
                mutual_edges[other].add(topic)
            else:
                out.append((
                    "WARN",
                    f"decision_topic '{topic}' lists alias '{other}' but '{other}' "
                    f"does not list '{topic}' back (alias inactive; mutuality required)",
                ))

    # Cycle detection over the mutual-only graph (transitive closure).
    visited: set[str] = set()
    for topic in mutual_edges:
        if topic in visited:
            continue
        cycle = _find_cycle(mutual_edges, topic)
        if cycle is not None:
            visited.update(cycle)
            cycle_str = " → ".join(cycle + [cycle[0]])
            out.append((
                "BLOCKER",
                f"alias cycle detected: {cycle_str}",
            ))
        else:
            # Walk the connected component to mark all visited.
            stack = [topic]
            while stack:
                t = stack.pop()
                if t in visited:
                    continue
                visited.add(t)
                stack.extend(mutual_edges[t] - visited)

    return out


def _find_cycle(graph: dict[str, set[str]], start: str) -> Optional[list[str]]:
    """DFS for a cycle in the mutual-alias graph. Mutual edges are bidirectional;
    a 2-cycle (A↔B) is normal mutuality, NOT a cycle for our purposes. Cycles
    of length ≥3 are the BLOCKER condition.
    """
    parent: dict[str, Optional[str]] = {start: None}
    stack: list[str] = [start]
    while stack:
        node = stack.pop()
        for neighbor in graph.get(node, set()):
            if neighbor == parent.get(node):
                continue  # don't go back the way we came (mutual edge is not a cycle)
            if neighbor in parent:
                # Found cycle: walk back from node and from neighbor to common ancestor.
                cycle = [node]
                cur = parent.get(node)
                while cur is not None and cur != neighbor:
                    cycle.append(cur)
                    cur = parent.get(cur)
                cycle.append(neighbor)
                if len(cycle) >= 3:
                    return cycle
            else:
                parent[neighbor] = node
                stack.append(neighbor)
    return None


# ---------- tier 2: commit-log invariants ----------


class WaiverSet(NamedTuple):
    """Parsed `.memforge/audit-waivers.yaml` (R2).

    commits: explicit short/full SHAs whose Tier-2 prefix-violation is waived.
    through: the baseline, a full commit id in lower case, or None. Findings on
        that commit and its ancestors are waived once the audit has checked
        that it is a commit of this history (`_baseline_ancestors`).
    notes: what the file says that the audit cannot honor (a baseline that is
        not a full commit id, a retired key), reported as WARN lines.
    """

    commits: frozenset[str]
    through: Optional[str] = None
    notes: tuple[str, ...] = ()


_WAIVER_FILE = PurePosixPath(".memforge", "audit-waivers.yaml")


def _load_waivers(target: Path) -> WaiverSet:
    """Load the audit-waiver allowlist for a memory root.

    The waiver file is `<target>/.memforge/audit-waivers.yaml` as committed at
    HEAD. The work-tree copy is never read for waivers: an untracked or locally
    edited file would otherwise waive findings no commit records.
    """
    git, _ = _find_git(target)
    if git is None:
        return WaiverSet(frozenset())
    repo_top = _git_toplevel(git, target)
    if repo_top is None:
        return WaiverSet(frozenset())
    store = _store_in_repo(target, repo_top)
    return _parse_waivers(_committed_text(git, repo_top, str(store / _WAIVER_FILE)))


def _find_git(target: Path) -> tuple[Optional[str], str]:
    """(absolute path of git, "") or (None, why it cannot be used).

    Only absolute PATH entries are searched, and a git inside the audited
    store, or elsewhere in the repository that holds it, is refused: anyone
    who can commit there could have placed it.
    """
    try:
        git = find_program_outside("git", target)
    except ProgramInFolder as exc:
        if exc.folder is target:
            return None, f"git resolves to {exc.path}, inside the audited store"
        return None, (f"git resolves to {exc.path}, inside {exc.folder}, the repository "
                      "that holds the audited store")
    if git is None:
        return None, "git was not found on an absolute PATH entry"
    return git, ""


def _committed_text(git: str, repo_top: Path, path: str) -> Optional[str]:
    """Text of the regular file `path` as committed at HEAD, or None when it is
    absent there, is not a regular file (a committed link), or is not UTF-8."""
    listing = subprocess.run(
        [git, "-C", str(repo_top), "ls-tree", "-z", "HEAD", "--", path],
        capture_output=True, check=False, env=_audit_env(),
    )
    records = [r for r in listing.stdout.split(b"\0") if r] if listing.returncode == 0 else []
    # A name listed twice is read by git as one file and written by a checkout
    # as another, so neither is trusted.
    entry = records[0] if len(records) == 1 else b""
    meta, _, _ = entry.partition(b"\t")
    fields = meta.split()
    if len(fields) != 3 or fields[0] not in (b"100644", b"100755"):
        return None
    size = subprocess.run(
        [git, "-C", str(repo_top), "cat-file", "-s", git_text(fields[2])],
        capture_output=True, check=False, env=_audit_env(),
    )
    if size.returncode != 0 or not size.stdout.strip().isdigit() or int(size.stdout) > MAX_BLOB_BYTES:
        return None
    blob = subprocess.run(
        [git, "-C", str(repo_top), "cat-file", "blob", git_text(fields[2])],
        capture_output=True, check=False, env=_audit_env(),
    )
    if blob.returncode != 0:
        return None
    try:
        return blob.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _worktree_differs(git: str, repo_top: Path, path: str) -> bool:
    """True when the work-tree or index state of `path` is not what HEAD holds:
    untracked, ignored, staged, edited or removed, or git cannot tell. `path`
    is a file name: a store folder named `mem*` must not match another one."""
    # Not `git status`: that runs the clean filter the store's own config and
    # attributes name, and so could start a program during an audit.
    try:
        return bool(changed_paths(git, repo_top, path, ignored=True))
    except WorktreeStateError:
        return True


def _parse_waivers(text: Optional[str]) -> WaiverSet:
    """Parse waiver-file text into a WaiverSet.

    The file is a frontmatter-free YAML mapping (so `memory-validate` can check
    it). FAIL-CLOSED: absent (None), malformed, or non-mapping text yields an
    EMPTY waiver set, so genuine violations still fire.
    """
    if text is None:
        return WaiverSet(frozenset())
    try:
        data = yaml.safe_load(text)
    except Exception:
        # Fail-closed on ANY parse failure. safe_load can raise more than
        # YAMLError: an unquoted invalid date (`2026-13-99`) raises ValueError
        # from the timestamp constructor. A waiver loader that crashes is worse
        # than one that ignores a malformed file, so the contract is empty-set
        # on every malformation.
        return WaiverSet(frozenset())
    if not isinstance(data, dict):
        return WaiverSet(frozenset())
    # FAIL-CLOSED on a non-list waived_commits (a scalar like `waived_commits: 1234567`
    # would otherwise raise TypeError on iteration, or a bare string would iterate
    # per-character). Anything that is not a list yields no commit waivers.
    raw = data.get("waived_commits")
    if not isinstance(raw, list):
        raw = []
    # Only honor sha entries >= 7 chars so a stray short token cannot waive
    # broadly by prefix-match.
    commits = frozenset(
        str(c).strip() for c in raw if isinstance(c, (str, int)) and len(str(c).strip()) >= 7
    )
    notes: list[str] = []
    # FAIL-CLOSED on the baseline: only a quoted full commit id (40 hex digits,
    # or 64 in a SHA-256 repository) counts. A short id would match by prefix, an
    # unquoted all-digit id is read by YAML as a number and loses its leading
    # zeros, and anything else is no commit. A baseline that fails here waives
    # nothing and the notes say so.
    through: Optional[str] = None
    if "waived_through" in data:
        value = data["waived_through"]
        if isinstance(value, str) and _FULL_COMMIT_ID.fullmatch(value):
            through = value.lower()
        else:
            notes.append(
                f"waived_through {_shown(value)} in .memforge/audit-waivers.yaml is not a "
                "full commit id (40 hexadecimal characters, or 64 in a SHA-256 repository, "
                "in quotes); it waives nothing"
            )
    # The cutoff by commit date is retired: a committer date is set by whoever
    # pushes, so it cannot say which commits are old. The key waives nothing.
    if "superseded_transition_waived_before" in data:
        notes.append(
            "superseded_transition_waived_before in .memforge/audit-waivers.yaml is no "
            "longer honored: it trusted a commit date, which whoever pushes sets. It "
            "waives nothing. Replace it with `waived_through: \"<full commit id>\"`, "
            "the newest commit whose older findings you accept, in a `memforge: waiver` commit"
        )
    return WaiverSet(commits, through, tuple(notes))


_FULL_COMMIT_ID = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")


def _shown(value: Any) -> str:
    """A waiver-file value for a message: escaped and no longer than 80
    characters, because anyone who can commit chooses it."""
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def _is_waived(sha: str, waivers: WaiverSet) -> bool:
    """True iff the waiver file lists this commit. The baseline is separate:
    it needs the history to say which commits are ancestors of it."""
    for w in waivers.commits:
        if sha.startswith(w):  # w may be short (8) or full (40); sha is full
            return True
    return False


class LabelAudit:
    """What one Tier 2 walk learned about committed label changes, for the
    export gate. `paths` holds the store-relative, casefolded path and `uids`
    the uid of every memory with a label finding that no waiver covers;
    `flagged` holds each such finding as (commit, repository path at that
    commit). `unevaluated` holds one reason for each part of the history the
    walk could not judge; it is empty when all of it was judged."""

    def __init__(self) -> None:
        self.paths: set[str] = set()
        self.uids: set[str] = set()
        self.flagged: set[tuple[str, str]] = set()
        self.unevaluated: list[str] = []
        self.repo: Optional[_Repo] = None
        self.store: Optional[PurePosixPath] = None

    def holds(self, relpath: str, uid: Any) -> bool:
        """True when the memory at store-relative `relpath`, with this `uid`,
        has an open label finding: by its path, by its uid, or because the
        history of the file, followed through the renames git detects
        (similarity of at least 50 percent), runs through a flagged
        (commit, path). A history git cannot follow counts as a hit and is recorded in `unevaluated`."""
        if relpath.casefold() in self.paths or (isinstance(uid, str) and uid in self.uids):
            return True
        if not self.flagged or self.repo is None or self.store is None:
            return False
        proc = self.repo.run(
            "log", "--follow", "-M50%", "--name-status", "-z", "--no-ext-diff",
            "--format=%x01%H",
            "--", str(self.store / relpath),
        )
        if proc.returncode != 0:
            self.unevaluated.append("git could not follow the history of a memory file")
            return True
        for chunk in proc.stdout.split(b"\x01")[1:]:
            fields = [git_text(f) for f in chunk.split(b"\0")]
            names = [f for f in fields[2:] if f]
            if names and (fields[0], names[-1]) in self.flagged:
                return True
        return False


def _not_evaluated(audit: Optional[LabelAudit], reason: str) -> None:
    if audit is not None:
        audit.unevaluated.append(reason)


def _note_label(audit: LabelAudit, repo: _Repo, store: PurePosixPath, sha: str, path: str) -> None:
    """Record the memory a label finding names, by path and by uid, so a later
    move of the file does not hide it."""
    try:
        relative = PurePosixPath(path).relative_to(store).as_posix()
    except ValueError:
        relative = path
    audit.paths.add(relative.casefold())
    fm = _frontmatter_at(repo, sha, path)
    uid = fm.get("uid") if fm else None
    if isinstance(uid, str) and uid:
        audit.uids.add(uid)
    audit.flagged.add((sha, path))
    audit.repo = repo
    audit.store = store


# Findings shown for unreadable files before the rest are counted in one line:
# a partial clone lacks many blobs and one line per file would bury the report.
_UNREAD_SHOWN = 20


def _note_unread(repo: _Repo, sha: str, subject: str) -> None:
    """Attribute the files `repo` could not read since the last call to the
    commit `sha` being judged. Both walks read the same files and each may meet
    a different side of one, so the sides are gathered here and reported once
    the walks are done."""
    for rev, path, kind in repo.take_unread():
        _subject, revs, kinds = repo._unread_found.setdefault((sha, path), (subject, [], set()))
        if rev not in revs:
            revs.append(rev)
        kinds.add(kind)


def _gap_severity(repo: _Repo) -> str:
    """How a file or commit that the history lists and git cannot give is
    reported. In a complete repository that has no benign cause (damage, or an
    object made to differ between readers), so it is a BLOCKER. A shallow
    clone or a partial clone is expected to lack objects, so there it is a
    WARN that says what was not evaluated."""
    return "WARN" if repo.partial else "BLOCKER"


def _unread_message(sha: str, subject: str, path: str, where: str, kinds: set[str]) -> tuple[str, str]:
    """(severity kind, message) for one file that could not be judged."""
    head = f"commit {sha[:8]} ({subject!r}): "
    named = path or "the tree"
    if "malformed" in kinds:
        return "malformed", (
            f"{head}the tree at {where} lists a name twice or out of order"
            f"{' around ' + path if path else ''}, "
            "so git and a checkout can read different files there; its label and "
            "authority changes were NOT evaluated"
        )
    if "too large" in kinds and "unreadable" not in kinds:
        return "too large", (
            f"{head}{named} at {where} is larger than {MAX_BLOB_BYTES} bytes and was not read; "
            "its label and authority changes were NOT evaluated"
        )
    return "unreadable", (
        f"{head}could not read {named} at {where}; "
        "its label and authority changes were NOT evaluated"
    )


def _report_unread(repo: _Repo, label_audit: Optional[LabelAudit], out: list[Finding]) -> None:
    """Say, once per commit and file, that a file git lists could not be read
    while judging the commit, so its label and authority changes were not
    evaluated. The first `_UNREAD_SHOWN` are listed; the rest are counted."""
    rest_severity = "WARN"
    for n, ((sha, path), (subject, revs, kinds)) in enumerate(repo._unread_found.items()):
        severity = "BLOCKER" if "malformed" in kinds else _gap_severity(repo)
        if n >= _UNREAD_SHOWN:
            if severity == "BLOCKER":
                rest_severity = "BLOCKER"
            continue
        where = " and ".join(rev[:8] for rev in revs)
        _kind, reason = _unread_message(sha, subject, path, where, kinds)
        out.append((severity, reason))
        _not_evaluated(label_audit, reason)
    more = len(repo._unread_found) - _UNREAD_SHOWN
    if more > 0:
        reason = (
            f"{more} more file(s) could not be read; their label and "
            "authority changes were NOT evaluated"
        )
        out.append((rest_severity, reason))
        _not_evaluated(label_audit, reason)


def _label_walk(
    repo: _Repo,
    store: PurePosixPath,
    waivers: WaiverSet,
    waiver_path: str,
    label_audit: Optional[LabelAudit],
    out: list[Finding],
    waived: list[str],
) -> None:
    """Judge every commit reachable from HEAD for label changes (SPEC.md
    §"Label changes"), oldest first, by graph and not by date: a committer
    date is set by whoever pushes, so it cannot bound the walk. Findings and
    waivers are reported as `tier2_findings` reports the others."""
    proc = repo.run("log", "-z", "--topo-order", "--reverse", "--pretty=format:%H%x00%P%x00%s")
    fields = [git_text(f) for f in proc.stdout.split(b"\0")] if proc.stdout else []
    if proc.returncode != 0 or len(fields) % 3:
        reason = (
            "Tier 2 label audit FAILED: `git log` over the whole history failed or "
            "printed a line that is not a commit record; label changes were NOT evaluated"
        )
        out.append(("BLOCKER", reason))
        _not_evaluated(label_audit, reason)
        return
    graveyard = _Graveyard()
    for i in range(0, len(fields), 3):
        sha, parent_text, subject = fields[i:i + 3]
        parents = parent_text.split()
        if not parents:
            continue
        paths = _changed_paths(repo, sha, parents)
        findings: Optional[list[tuple[str, str, str, str]]] = None
        if paths is not None:
            if len(parents) > 1:
                findings = _merge_label_findings(repo, store, parents, sha, graveyard)
            else:
                sides, origin = _memory_sides(repo, store, parents[0], sha, paths)
                findings = _label_findings(
                    repo, store, parents[0], sha, paths, sides, origin, graveyard
                )
        _note_unread(repo, sha, subject)
        if paths is None or findings is None:
            reason = (
                f"commit {sha[:8]} ({subject!r}): could not list its changed files; "
                "its label changes were NOT evaluated"
            )
            out.append((_gap_severity(repo), reason))
            _not_evaluated(label_audit, reason)
            graveyard.settle(set())
            continue
        waivable = waiver_path not in paths
        reported: set[str] = set()
        for severity, kind, path, message in findings:
            if waivable and _is_waived(sha, waivers):
                waived.append(sha[:8])
                continue
            reported.add(path)
            if label_audit is not None:
                _note_label(label_audit, repo, store, sha, path)
            out.append((severity, f"commit {sha[:8]} ({subject!r}): {kind} on {path} {message}"))
        _note_unread(repo, sha, subject)
        graveyard.settle(reported)


def tier2_findings(
    target: Path,
    *,
    label_audit: Optional[LabelAudit] = None,
) -> list[Finding]:
    """Walk every commit reachable from HEAD for prefix-violation BLOCKERs.

    Only fires if `target` is inside a git repo. No commit date decides
    whether a commit is judged: a committer date is set by whoever pushes. A
    history git shows only in part (a shallow clone) is reported, never passed
    silently. A `memforge:` prefix is a claimed scope, not an exemption: a
    resolve commit covers only the members of the topic it names and that
    topic's snooze file, so every other change in it is checked as if the
    commit had no prefix, and the commit itself is a scope violation.

    A merge is judged by what it changes on its first parent. A change that a
    merged branch's own commits made, and that this walk audits on those
    commits, is not reported again on the merge; a change the merge itself
    brings in is.

    R2: a finding whose commit is covered by `.memforge/audit-waivers.yaml`, as
    committed at HEAD, is suppressed from the BLOCKER list but REPORTED in a
    visible "N waived" summary (waivers are never silent). On a commit that
    changes the waiver file only the "waiver edit" finding can be waived, by
    listing that commit's full id, and it gets its own WARN; every other
    finding there is never waived. The file's `waived_through`
    baseline waives the findings of one commit and its ancestors the same way
    and is reported as a count.

    When `label_audit` is given, it collects the paths and uids of memories with
    an unwaived label finding and a reason for every part of the history that
    was not judged.

    Implementation note: this is a best-effort defense-in-depth layer. Tier 1
    is load-bearing. A force-push that rewrites history reduces Tier 2
    coverage; the spec acknowledges this as a residual git-layer threat.
    """
    out: list[Finding] = []
    waived: list[str] = []
    git, problem = _find_git(target)
    if git is None:
        out.append((
            "WARN",
            f"Tier 2 commit-log audit SKIPPED: {problem}; commit-log invariants "
            "were NOT evaluated",
        ))
        _not_evaluated(label_audit, out[-1][1])
        return out
    repo_top, why = _toplevel(git, target)
    if repo_top is None:
        if _git_dir_above(target):
            # A repository is there and git cannot use it: its history is
            # unread, which is not the same as having none.
            out.append((
                "BLOCKER",
                f"Tier 2 commit-log audit FAILED: {why}; commit-log invariants "
                "were NOT evaluated",
            ))
            _not_evaluated(label_audit, out[-1][1])
            return out
        # Not a git repo: a partner running --strict on a folder with no
        # history must not read silence as "commit-log invariants passed".
        out.append((
            "WARN",
            "Tier 2 commit-log audit SKIPPED: no git toplevel for "
            f"{target} (not a git repo, git unavailable, or git's answer is "
            "empty, relative or not a folder that holds it); commit-log "
            "invariants were NOT evaluated",
        ))
        _not_evaluated(label_audit, out[-1][1])
        return out

    # Build the list of every commit reachable from HEAD, oldest first, with
    # its parents and its subject: a branch's commits come before the merge
    # that takes them in. Fields and records are NUL-separated: a subject may
    # hold any other character, line breaks included, and must stay one
    # commit's subject.
    try:
        log_proc = subprocess.run(
            [git, "-C", str(repo_top), "log", "-z", "--topo-order", "--reverse",
             "--pretty=format:%H%x00%P%x00%s"],
            capture_output=True, check=False, env=_audit_env(),
        )
    except OSError as exc:
        out.append((
            "BLOCKER",
            "Tier 2 commit-log audit FAILED: `git log` could not start for "
            f"{repo_top} ({type(exc).__name__}); commit-log invariants were "
            "NOT evaluated",
        ))
        _not_evaluated(label_audit, out[-1][1])
        return out
    if log_proc.returncode != 0:
        if _head_unborn(git, repo_top):
            # No commit yet: there is no history to judge.
            out.append((
                "WARN",
                "Tier 2 commit-log audit SKIPPED: the repository holds no commit "
                f"yet ({repo_top}); commit-log invariants were NOT evaluated",
            ))
        else:
            out.append((
                "BLOCKER",
                "Tier 2 commit-log audit FAILED: `git log` failed for "
                f"{repo_top} (exit status {log_proc.returncode}); commit-log invariants "
                "were NOT evaluated",
            ))
        _not_evaluated(label_audit, out[-1][1])
        return out

    fields = [git_text(f) for f in log_proc.stdout.split(b"\0")] if log_proc.stdout else []
    records = [fields[i:i + 3] for i in range(0, len(fields), 3)]
    if len(fields) % 3:
        out.append((
            "BLOCKER",
            "Tier 2 commit-log audit FAILED: `git log` for "
            f"{repo_top} printed a line that is not a commit record; commit-log "
            "invariants were NOT evaluated",
        ))
        _not_evaluated(label_audit, out[-1][1])
        return out

    store = _store_in_repo(target, repo_top)
    repo = _Repo(git, repo_top)
    try:
        repo.commits = [parts[0] for parts in records]
        shallow = _is_shallow(repo)
        repo.partial = shallow is True or _has_promisor(repo)
        boundary = _shallow_boundary(repo) if shallow else frozenset()
        # A shallow clone whose boundary list cannot be read: git shows each
        # boundary commit without parents, so every parentless commit is
        # taken for one.
        repo.boundary = boundary or frozenset()
        repo.parentless_is_boundary = boundary is None
        repo.first_parent = {
            sha: parents.split()[0] for sha, parents, _ in records if parents.split()
        }
        _preload_changed_paths(repo, repo.commits)
        waiver_path = str(store / _WAIVER_FILE)
        waivers = _parse_waivers(_committed_text(git, repo_top, waiver_path))
        if _worktree_differs(git, repo_top, waiver_path):
            out.append((
                "WARN",
                f"work-tree {waiver_path} is not the version committed at HEAD "
                "(untracked, staged, edited or removed); only the committed "
                "waiver file is honored",
            ))
        out.extend(("WARN", note) for note in waivers.notes)
        for severity, reason in _partial_history(repo, shallow):
            out.append((
                severity,
                f"Tier 2 history is partial: {reason}; the commits before it were NOT evaluated",
            ))
            _not_evaluated(label_audit, reason)
        out.extend(("WARN", note) for note in _substituted_history(repo))
        through = _baseline_ancestors(repo, waivers, out)
        subjects = {parts[0]: parts[2] for parts in records}
        out.extend(_baseline_changes(repo, waiver_path, records))
        groups, _ = collect_state(target)
        anchors = _anchor_uids(groups)
        audited: set[str] = set()
        waived_by_baseline: list[str] = []

        repeats: dict[str, str] = {}
        if any(_commit_operation(parts[2])[0] == "migrate" for parts in records):
            repeats, problem = _migrate_direction_repeats(repo, store)
            if problem:
                out.append((
                    "BLOCKER",
                    f"Tier 2 migrate alternation check FAILED: {problem}; "
                    "the alternation window was NOT evaluated",
                ))
                _not_evaluated(label_audit, out[-1][1])

        for sha, parent_text, subject in records:
            parents = parent_text.split()
            if sha in repo.boundary or (repo.parentless_is_boundary and not parents):
                # The oldest commit a shallow clone holds has its parents cut
                # away, so what it adds is not a change against anything.
                continue
            paths = _changed_paths(repo, sha, parents)
            if paths is None:
                out.append((
                    _gap_severity(repo),
                    f"commit {sha[:8]} ({subject!r}): could not list its changed "
                    "files; its commit-log invariants were NOT evaluated",
                ))
                _not_evaluated(label_audit, out[-1][1])
                continue
            audited.add(sha)
            # A waiver cannot vouch for a commit that wrote the waiver file: the
            # file is the thing under review there. The one exception is the
            # "waiver edit" finding itself, for a commit listed by its full id.
            waivable = waiver_path not in paths
            findings = _commit_findings(
                repo, store, sha, parents[0] if parents else None, subject, paths, anchors
            )
            if len(parents) > 1:
                findings = _not_made_by_merged_sides(repo, store, sha, parents, paths, anchors,
                                                     findings, audited)
            if sha in repeats:
                findings.append((
                    "BLOCKER", "migrate direction repeat", str(store), repeats[sha],
                ))
            for severity, kind, path, message in findings:
                if kind == "waiver edit" and sha in waivers.commits:
                    waived.append(sha[:8])
                    out.append((
                        "WARN",
                        f"commit {sha[:8]} ({subject!r}): waiver edit on {path} accepted "
                        "because `waived_commits` lists its full commit id",
                    ))
                    continue
                if waivable and _is_waived(sha, waivers):
                    waived.append(sha[:8])
                    continue
                # The baseline never covers a label change: those were judged over
                # the whole history before the baseline existed, and the export
                # gate stops on them, so each is waived by listing its commit.
                if waivable and sha in through and kind not in _LABEL_KINDS:
                    waived_by_baseline.append(sha)
                    continue
                if label_audit is not None and kind in _LABEL_KINDS:
                    _note_label(label_audit, repo, store, sha, path)
                out.append((severity, f"commit {sha[:8]} ({subject!r}): {kind} on {path} {message}"))
            _note_unread(repo, sha, subject)

        _label_walk(repo, store, waivers, waiver_path, label_audit, out, waived)
        _report_unread(repo, label_audit, out)

        if waived:
            uniq = sorted(set(waived))
            out.append((
                "WARN",
                f"{len(waived)} commit-log invariant finding(s) waived per "
                f".memforge/audit-waivers.yaml (commits: {', '.join(uniq)})",
            ))
        if waived_by_baseline and waivers.through is not None:
            out.append((
                "WARN",
                f"{len(waived_by_baseline)} commit-log invariant finding(s) on "
                f"{len(set(waived_by_baseline))} commit(s) waived through the baseline "
                f"{waivers.through[:12]} ({subjects.get(waivers.through, '')!r}) per "
                ".memforge/audit-waivers.yaml",
            ))

    except GitReaderError as exc:
        # The reader that gives every committed file failed: what it was asked
        # for is unknown, so the history is not judged and the audit fails.
        reason = f"Tier 2 history audit FAILED: {exc}; the commit-log invariants were NOT evaluated"
        out.append(("BLOCKER", reason))
        _not_evaluated(label_audit, reason)
    finally:
        repo.close()
    return out


def _is_shallow(repo: "_Repo") -> Optional[bool]:
    """True or False as git says, None when it cannot say."""
    proc = repo.run("rev-parse", "--is-shallow-repository")
    answer = proc.stdout.strip()
    if proc.returncode != 0 or answer not in (b"true", b"false"):
        return None
    return answer == b"true"


def _has_promisor(repo: "_Repo") -> bool:
    """True when the repository's config names a promisor remote, so objects
    it lacks are expected (a partial clone)."""
    proc = repo.run(
        "config", "--includes", "--get-regexp", r"^(remote\..*\.promisor|extensions\.partialclone)$"
    )
    for line in proc.stdout.splitlines():
        key, _, value = git_text(line).partition(" ")
        if key.lower() == "extensions.partialclone":
            if value.strip():
                return True
        elif value.strip().lower() in ("true", "yes", "on", "1"):
            return True
    return False


def _shallow_boundary(repo: "_Repo") -> Optional[frozenset[str]]:
    """The commits a shallow clone holds without their parents, or None when
    the list cannot be read."""
    proc = repo.run("rev-parse", "--git-path", "shallow")
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    path = Path(git_text(proc.stdout.strip()))
    if not path.is_absolute():
        path = repo.top / path
    try:
        text = path.read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    return frozenset(w for w in text.split() if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", w))


def _partial_history(repo: "_Repo", shallow: Optional[bool]) -> list[tuple[str, str]]:
    """(severity, reason) for each cause why git shows only part of the
    history; empty when it shows all of it. A shallow clone reads its oldest
    visible commit as a root, so everything before it is not judged, and that
    commit itself is not judged against a parent that is not there."""
    if shallow is None:
        return [("BLOCKER", "git could not say whether the history is shallow")]
    if shallow:
        return [("WARN", "the repository is a shallow clone, so older commits are not visible")]
    return []


def _substituted_history(repo: "_Repo") -> list[str]:
    """A note for each local substitute of the history: replacement refs and a
    graft file. The walk ignores both (`_audit_env`) and judges the stored
    commits, so the audit says what it did not apply."""
    notes: list[str] = []
    refs = repo.run("for-each-ref", "--format=%(refname)", "refs/replace/")
    if refs.returncode != 0:
        notes.append("git could not list refs/replace; the audit ignores replacement refs")
    elif refs.stdout.strip():
        names = sorted(git_text(n) for n in refs.stdout.split())
        shown = ", ".join(repr(n) for n in names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
        notes.append(
            f"{len(names)} replacement ref(s) under refs/replace ({shown}) show a history other than "
            "the stored commits; the audit ignored them and judged the stored commits"
        )
    common = repo.run("rev-parse", "--git-common-dir")
    if common.returncode == 0 and common.stdout.strip():
        path = repo.top / git_text(common.stdout.strip()) / "info" / "grafts"
        try:
            has_grafts = os.path.isfile(path) and os.path.getsize(path) > 0
        except OSError:
            has_grafts = False
        if has_grafts:
            notes.append(
                "a graft file (info/grafts) shows a history other than the stored commits; "
                "the audit ignored it and judged the stored commits"
            )
    return notes


def _baseline_ancestors(repo: "_Repo", waivers: WaiverSet, out: list[Finding]) -> frozenset[str]:
    """The commits a `waived_through` baseline waives: the commit it names and
    its ancestors, or none, with a WARN, when the id is not a commit of this
    repository or not an ancestor of HEAD. A baseline that cannot be checked
    waives nothing, so the findings it would hide stay visible."""
    through = waivers.through
    if through is None:
        return frozenset()

    def waives_nothing(why: str) -> frozenset[str]:
        out.append((
            "WARN",
            f"waived_through {through} in .memforge/audit-waivers.yaml {why}; it waives nothing",
        ))
        return frozenset()

    named = repo.run("rev-parse", "--verify", "--quiet", through + "^{commit}")
    if named.returncode != 0 or named.stdout.decode("ascii", "replace").strip() != through:
        return waives_nothing("is not a commit of this repository (a shallow clone may not hold it)")
    ancestry = repo.run("merge-base", "--is-ancestor", through, "HEAD")
    if ancestry.returncode == 1:
        return waives_nothing("is not an ancestor of HEAD")
    if ancestry.returncode != 0:
        return waives_nothing("could not be checked against HEAD")
    listed = repo.run("rev-list", through)
    if listed.returncode != 0:
        return waives_nothing("could not be followed back through its ancestors")
    return frozenset(listed.stdout.decode("ascii", "replace").split())


def _baseline_changes(
    repo: "_Repo", waiver_path: str, records: list[list[str]]
) -> list[Finding]:
    """One WARN for each commit that set, moved or removed the waiver baseline,
    so a baseline moved forward later is visible in every audit, next to the
    waiver commit that did it (SPEC.md §"Audit waivers", rule 6)."""
    touched = repo.run("log", "-z", "-m", "--full-history", "--format=%H", "--", waiver_path)
    if touched.returncode != 0:
        return [(
            "WARN",
            "git could not list the commits that changed .memforge/audit-waivers.yaml; "
            "changes of the waiver baseline were NOT checked",
        )]
    parents = {parts[0]: parts[1].split() for parts in records}
    subjects = {parts[0]: parts[2] for parts in records}
    found: list[Finding] = []
    for sha in dict.fromkeys(git_text(s) for s in touched.stdout.split(b"\0") if s.strip()):
        before = _baseline_at(repo, parents[sha][0] if parents.get(sha) else None, waiver_path)
        after = _baseline_at(repo, sha, waiver_path)
        if before == after:
            continue
        subject = subjects.get(sha, "")
        if before is None:
            what = f"set the waiver baseline to {after[:12]}"
        elif after is None:
            what = f"removed the waiver baseline {before[:12]}"
        else:
            what = f"moved the waiver baseline from {before[:12]} to {after[:12]}"
        found.append(("WARN", f"commit {sha[:8]} ({subject!r}) {what}"))
    return found


def _baseline_at(repo: "_Repo", rev: Optional[str], waiver_path: str) -> Optional[str]:
    """The `waived_through` id the waiver file holds at `rev`, or None."""
    if rev is None:
        return None
    content = repo.read_path(rev, waiver_path)
    if content is None:
        return None
    try:
        return _parse_waivers(content.decode("utf-8")).through
    except UnicodeDecodeError:
        return None


_OPERATIONS = ("resolve", "snooze", "alias", "config-major", "config", "drop", "waiver", "migrate")

# A committed link chain longer than this is not followed further; the file
# system refuses far shorter chains (ELOOP), so the loader reads nothing there.
_MAX_LINK_HOPS = 40

_LINK_MODE = b"120000"


# Most names kept as (object id, type), and most trees kept as a link summary.
# Past either, the table is dropped and refilled as the walk goes on, so memory
# stays bounded.
_NAME_CAP = 200_000
_TREE_SUMMARY_CAP = 200_000
# Most paths kept from the one streamed listing of changed files. Past it the
# rest are asked for one commit at a time.
_CHANGED_PATHS_CAP = 500_000
_DIR_MODE = 0o040000
_FILE_MODE = 0o100000
_GITLINK_TYPE = 0o160000
_TYPE_MASK = 0o170000
# Most parsed trees kept; each holds its entries by name for the path lookups.
_PARSED_TREES_CAP = 512


def _mode_text(mode: int) -> bytes:
    """A mode as `git ls-tree` prints it."""
    return b"%06o" % mode


class _Repo:
    """The git program and the repository top, with the one long-lived object
    reader, the content read through it by object id, and what was worked out
    from committed trees by tree id.

    Close it on every exit path: the reader is a running process."""

    def __init__(self, git: str, top: Path) -> None:
        self.git = git
        self.top = top
        self._reader: Optional[GitBatchReader] = None
        self._content = ByteCache()
        # name -> (object id, type), or None when git has no such object
        self._named: dict[str, Optional[tuple[str, str]]] = {}
        # tree id -> committed links below it as (path, link text), or None
        # when a tree below it cannot be read
        self._summaries: dict[str, Optional[tuple[tuple[str, str], ...]]] = {}
        self.changed: dict[str, list[str]] = {}
        # sha -> first parent, and sha -> {new path: old path} for the renames
        # git finds against that parent; filled from one listing, on first use
        self.first_parent: dict[str, str] = {}
        self.renamed: Optional[dict[str, dict[str, str]]] = None
        self.commits: list[str] = []
        # (revision, path) -> why, for each file a tree lists but git could not
        # give, since the last `take_unread`; a dict keeps the order and drops
        # repeats. Why is "unreadable", "too large" or "malformed" (a tree that
        # names an entry twice or out of order).
        self._unread: dict[tuple[str, str], str] = {}
        # (commit judged, path) -> (its subject, revisions that could not be
        # read, why)
        self._unread_found: dict[tuple[str, str], tuple[str, list[str], set[str]]] = {}
        # A shallow or partial clone is expected to lack objects.
        self.partial = False
        # The commits a shallow clone holds without their parents.
        self.boundary: frozenset[str] = frozenset()
        self.parentless_is_boundary = False
        self._oversized: dict[str, int] = {}
        self._bad_trees: dict[str, str] = {}
        # tree id -> (entries in stored order, entries by name)
        self._parsed: "OrderedDict[str, tuple[list[tuple[int, bytes, str]], dict[bytes, tuple[int, str]]]]" = OrderedDict()
        # tree id -> (path of the entry below it that cannot be listed, why)
        self._problem: dict[str, tuple[str, str]] = {}

    def run(self, *args: str) -> subprocess.CompletedProcess:
        # A path given here is a file name, never a pattern: a committed file
        # named `*.md` must not stand for every other one.
        return subprocess.run(
            [self.git, "--literal-pathspecs", "-C", str(self.top), *args],
            capture_output=True, check=False, env=_audit_env(),
        )

    def close(self) -> None:
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.close()

    def _read(self, name: str, cap: bool = False) -> Optional[tuple[str, str, bytes]]:
        """(object id, type, content) of what `name` names, or None when git
        has no such object. `name` is one line. With `cap`, a blob over
        `MAX_BLOB_BYTES` is not read: `ObjectTooLarge` is raised."""
        if self._reader is None:
            self._reader = GitBatchReader(
                [self.git, "--literal-pathspecs", "-C", str(self.top), "cat-file", "--batch"],
                _audit_env(),
            )
        known = self._named.get(name, False)
        if known is None:
            return None
        if known:
            if cap and known[0] in self._oversized:
                raise ObjectTooLarge(known[0], self._oversized[known[0]])
            cached = self._content.get(known[0])
            if cached is not None:
                return known[0], known[1], cached
        try:
            got = self._reader.request(git_bytes(name), MAX_BLOB_BYTES if cap else None)
        except ObjectTooLarge as exc:
            self._oversized[exc.oid] = exc.size
            self._named[name] = (exc.oid, "blob")
            raise
        if len(self._named) >= _NAME_CAP:
            self._named.clear()
        if got is None:
            self._named[name] = None
            return None
        self._named[name] = (got[0], got[1])
        self._content.put(got[0], got[2])
        return got

    def blob(self, oid: str) -> Optional[bytes]:
        """Content of the blob with object id `oid`, or None when there is
        none: missing, ambiguous, not a blob, or over `MAX_BLOB_BYTES`."""
        name = oid
        try:
            got = self._read(name, cap=True)
        except ObjectTooLarge:
            return None
        return got[2] if got is not None and got[1] == "blob" else None

    def _locate(self, rev: str, path: str) -> tuple[str, Optional[str]]:
        """(state, object id) of the committed `path` at `rev`, found by
        reading each tree on the way in full, so a name a tree lists twice or
        out of order is seen and never resolved by git's own lookup. State is
        "found" (a regular file or a link: the id is its blob), "absent",
        "unreadable" or "malformed"."""
        tree = self.tree_id(rev)
        if tree is None:
            return "unreadable", None
        parts = path.split("/")
        for i, part in enumerate(parts):
            index = self._index(tree)
            if index is None:
                return ("malformed" if tree in self._bad_trees else "unreadable"), None
            hit = index.get(git_bytes(part))
            if hit is None:
                return "absent", None
            mode, oid = hit
            kind = mode & _TYPE_MASK
            if i < len(parts) - 1:
                if kind != _DIR_MODE:
                    return "absent", None
                tree = oid
            else:
                if kind in (_DIR_MODE, _GITLINK_TYPE):
                    return "absent", None
                return "found", oid
        return "absent", None

    def file_at(self, rev: str, path: str) -> Optional[bytes]:
        """Content of the committed file `path` at `rev`, or None when there
        is none. A file the tree lists that cannot be given (its blob or a tree
        on the way is missing, it is over `MAX_BLOB_BYTES`, or a tree lists a
        name twice or out of order) is also None, and is recorded for
        `take_unread`: it is not a file that is not there."""
        state, oid = self._locate(rev, path)
        if state == "found":
            assert oid is not None
            content = self.blob(oid)
            if content is None:
                self._unread[(rev, path)] = "too large" if oid in self._oversized else "unreadable"
            return content
        if state in ("unreadable", "malformed"):
            self._unread[(rev, path)] = state
        return None

    def read_path(self, rev: str, path: str) -> Optional[bytes]:
        """`file_at` for a read whose absence is not a finding."""
        state, oid = self._locate(rev, path)
        return self.blob(oid) if state == "found" and oid is not None else None

    def take_unread(self) -> list[tuple[str, str, str]]:
        """The (revision, path, why) triples `file_at` could not give since the last call."""
        found = [(rev, path, why) for (rev, path), why in self._unread.items()]
        self._unread.clear()
        return found

    def tree_id(self, rev: str) -> Optional[str]:
        """Id of the tree of the commit `rev`, or None when git has none."""
        got = self._read(f"{rev}^{{tree}}")
        return got[0] if got is not None and got[1] == "tree" else None

    def tree_entries(self, tree: str) -> Optional[list[tuple[int, bytes, str]]]:
        """(mode, name, object id) of each entry directly in the tree `tree`,
        in stored order, or None when it cannot be read or is malformed: a name
        listed twice, or names out of git's order, make git's own lookup and a
        checkout disagree about which entry a name means."""
        got = self._parse(tree)
        return None if got is None else got[0]

    def _index(self, tree: str) -> Optional[dict[bytes, tuple[int, str]]]:
        got = self._parse(tree)
        return None if got is None else got[1]

    def _parse(
        self, tree: str
    ) -> Optional[tuple[list[tuple[int, bytes, str]], dict[bytes, tuple[int, str]]]]:
        held = self._parsed.get(tree)
        if held is not None:
            self._parsed.move_to_end(tree)
            return held
        if tree in self._bad_trees:
            return None
        got = self._read(tree)
        if got is None or got[1] != "tree":
            return None
        size = len(tree) // 2
        data = got[2]
        entries: list[tuple[int, bytes, str]] = []
        index: dict[bytes, tuple[int, str]] = {}
        previous: Optional[bytes] = None
        at = 0
        while at < len(data):
            space = data.find(b" ", at)
            nul = data.find(b"\0", space + 1) if space >= 0 else -1
            if space < 0 or nul < 0 or nul + 1 + size > len(data):
                return None
            try:
                mode = int(data[at:space], 8)
            except ValueError:
                return None
            name = data[space + 1:nul]
            oid = data[nul + 1:nul + 1 + size].hex()
            # Git orders a folder's name as if it ended in a slash.
            key = name + (b"/" if mode & _TYPE_MASK == _DIR_MODE else b"")
            if name in index:
                self._bad_trees[tree] = "lists a name twice"
                return None
            if previous is not None and key <= previous:
                self._bad_trees[tree] = "lists names out of order"
                return None
            previous = key
            entries.append((mode, name, oid))
            index[name] = (mode, oid)
            at = nul + 1 + size
        self._parsed[tree] = (entries, index)
        if len(self._parsed) > _PARSED_TREES_CAP:
            self._parsed.popitem(last=False)
        return entries, index

    def _tree_problem(self, tree: str) -> tuple[str, str]:
        return "", ("malformed" if tree in self._bad_trees else "unreadable")

    def links_below(self, root: str) -> Optional[tuple[tuple[str, str], ...]]:
        """Every committed link below the tree `root` as (path, link text) in
        the order `git ls-tree -r` lists them, or None when a tree below it
        cannot be read, as that command fails then, or a link's text cannot
        be read. `problem_below` says which."""
        stack = [root]
        listed: dict[str, list[tuple[int, bytes, str]]] = {}
        while stack:
            tree = stack[-1]
            if tree in self._summaries:
                stack.pop()
                continue
            entries = listed.get(tree)
            if entries is None:
                entries = self.tree_entries(tree)
                if entries is None:
                    self._summaries[tree] = None
                    self._problem[tree] = self._tree_problem(tree)
                    stack.pop()
                    continue
                listed[tree] = entries
            todo = [
                oid for mode, _, oid in entries
                if mode & _TYPE_MASK == _DIR_MODE and oid not in self._summaries
            ]
            if todo:
                stack.extend(todo)
                continue
            found: Optional[list[tuple[str, str]]] = []
            for mode, name, oid in entries:
                if mode & _TYPE_MASK == _DIR_MODE:
                    below = self._summaries[oid]
                    if below is None:
                        found = None
                        sub, why = self._problem.get(oid, ("", "unreadable"))
                        self._problem[tree] = (git_text(name) + ("/" + sub if sub else ""), why)
                        break
                    prefix = git_text(name) + "/"
                    found.extend((prefix + p, text) for p, text in below)
                elif _mode_text(mode) == _LINK_MODE:
                    text = self.blob(oid)
                    if text is None:
                        found = None
                        self._problem[tree] = (
                            git_text(name), "too large" if oid in self._oversized else "unreadable",
                        )
                        break
                    found.append((git_text(name), git_text(text)))
            del listed[tree]
            self._summaries[tree] = None if found is None else tuple(found)
            stack.pop()
        result = self._summaries[root]
        if result is None:
            self._problem.setdefault(root, ("", "unreadable"))
        if len(self._summaries) > _TREE_SUMMARY_CAP:
            self._summaries.clear()
            self._problem.clear()
        return result

    def listed(self, rev: str) -> bool:
        """True when git can list every tree of the commit `rev`. A tree or a
        link it cannot give is recorded for `take_unread`."""
        root = self.tree_id(rev)
        if root is None:
            self._unread[(rev, "")] = "unreadable"
            return False
        if self.links_below(root) is None:
            path, why = self._problem.get(root, ("", "unreadable"))
            self._unread[(rev, path)] = why
            return False
        return True

    def entry(self, rev: str, path: str) -> tuple[bool, Optional[tuple[bytes, str]]]:
        """(listed, entry): `listed` is False when git cannot list the tree of
        `rev`; `entry` is (mode, object id) of the committed file `path`, or
        None when `rev` holds no file there."""
        if not self.listed(rev):
            return False, None
        state, oid = self._locate(rev, path)
        if state != "found":
            return state == "absent", None
        # The mode is read again from the last tree, as `_locate` does not keep it.
        tree = self.tree_id(rev)
        assert tree is not None
        parts = path.split("/")
        for part in parts[:-1]:
            index = self._index(tree)
            assert index is not None
            tree = index[git_bytes(part)][1]
        index = self._index(tree)
        assert index is not None
        return True, (_mode_text(index[git_bytes(parts[-1])][0]), oid or "")


def _anchor_uids(groups: dict[str, list]) -> set[str]:
    """uids of the current canonical anchors: the sole active member of each
    group, chosen as Tier 1 chooses them."""
    anchors = set()
    for members in groups.values():
        actives = [fm.get("uid") for _, fm, _ in members if fm.get("status") == "active"]
        if len(actives) == 1 and isinstance(actives[0], str):
            anchors.add(actives[0])
    return anchors


_MIGRATE_ARGUMENTS = ("2.0", "1.x")


def _commit_operation(subject: str) -> tuple[Optional[str], str]:
    """Return (operation, argument) for a `memforge: <operation> <argument>`
    subject, or (None, "") for any other subject. `config-major` counts as
    `config`: both are config commits (SPEC.md §"Config file").
    `migrate` counts only for the arguments `2.0` and `1.x`; any other
    argument is no prefix."""
    for op in _OPERATIONS:
        prefix = f"memforge: {op}"
        if subject == prefix or subject.startswith(prefix + " "):
            rest = subject[len(prefix):].split()
            if op == "migrate" and (not rest or rest[0] not in _MIGRATE_ARGUMENTS):
                return None, ""
            return ("config" if op == "config-major" else op), (rest[0] if rest else "")
    return None, ""


def _toplevel(git: str, start: Path) -> tuple[Optional[Path], str]:
    """(top, "") or (None, why git cannot give one): git fails, or the answer
    is empty, relative, or not a folder at or above `start`: a relative answer
    is read against the current folder, so the audit would judge some other
    folder's history, or none, as this store's."""
    try:
        result = subprocess.run(
            [git, "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True, check=False, env=_audit_env(),
        )
    except OSError as exc:
        return None, f"git could not start ({type(exc).__name__})"
    if result.returncode != 0:
        said = git_text(result.stderr).strip()
        if "dubious ownership" in said:
            return None, (
                f"git refuses the repository that holds {start} because another user owns it "
                f"(dubious ownership); run the audit as the owner, or after checking the folder "
                f"run `git config --global --add safe.directory <the repository folder>`"
            )
        first = said.splitlines()[0] if said else f"exit status {result.returncode}"
        return None, f"git cannot use the repository that holds {start} ({first})"
    top = git_text(result.stdout).strip()
    if not os.path.isabs(top) or not start.resolve().is_relative_to(Path(top).resolve()):
        return None, f"git answered {top!r} for the top of the repository that holds {start}"
    return Path(top), ""


def _git_toplevel(git: str, start: Path) -> Optional[Path]:
    """The top level git reports for `start`, or None (see `_toplevel`)."""
    return _toplevel(git, start)[0]


def _head_unborn(git: str, top: Path) -> bool:
    """True when HEAD names a branch that holds no commit yet. A branch whose
    commit is missing from the repository is damage, not an empty history."""
    named = subprocess.run(
        [git, "-C", str(top), "symbolic-ref", "--quiet", "HEAD"],
        capture_output=True, check=False, env=_audit_env(),
    )
    ref = named.stdout.strip()
    if named.returncode != 0 or not ref:
        return False
    listed = subprocess.run(
        [git, "-C", str(top), "show-ref", "--verify", "--quiet", git_text(ref)],
        capture_output=True, check=False, env=_audit_env(),
    )
    return listed.returncode == 1


def _store_in_repo(target: Path, repo_top: Path) -> PurePosixPath:
    """`target` relative to the top `_git_toplevel` returned for it."""
    return PurePosixPath(target.resolve().relative_to(repo_top.resolve()).as_posix())


def _changed_paths(repo: _Repo, sha: str, parents: list[str]) -> Optional[list[str]]:
    """Repo-relative paths that `sha` changes, or None if git cannot list them.

    No rename detection, so a moved file shows as its old and its new path.
    A merge lists every path it changes on its first parent, including a path
    whose result equals another parent, which `git show` leaves out.

    The listing `_preload_changed_paths` streamed is used where it holds the
    commit; any other commit is asked for on its own.
    """
    held = repo.changed.get(sha)
    if held is not None:
        return held
    if len(parents) > 1:
        args = ("diff", "--name-only", "--no-renames", "--no-ext-diff", "-z", parents[0], sha)
    else:
        args = ("show", "--name-only", "--no-renames", "-z", "--format=", sha)
    proc = repo.run(*args)
    if proc.returncode != 0:
        return None
    return [git_text(p) for p in proc.stdout.split(b"\0") if p.strip()]


def _stream_listing(
    repo: _Repo, shas: list[str], *diff_options: str
) -> dict[str, list[tuple[str, list[bytes]]]]:
    """For each commit in `shas`, as `git log --raw` lists them in one call
    (the same order as `git log --topo-order --reverse`), what the commit
    changes against its first parent: (status letter, file names) per change.
    A commit is kept only when its listing is whole and its header is the
    commit expected there: a listing that ends early, fails, or runs out of
    step leaves the rest to the single calls, which ask commit by commit.
    At most `_CHANGED_PATHS_CAP` names are kept."""
    held: dict[str, list[tuple[str, list[bytes]]]] = {}
    if not shas:
        return held
    try:
        proc = subprocess.Popen(
            [repo.git, "--literal-pathspecs", "-C", str(repo.top), "log", "-z",
             "--topo-order", "--reverse", "--no-ext-diff", "--diff-merges=first-parent",
             *diff_options, "--raw", "--format=%x01%H"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=_audit_env(),
        )
    except OSError:
        return held
    try:
        assert proc.stdout is not None
        last = _read_listing(proc.stdout, shas, held)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close()
        status = proc.wait()
    if last is not None and status == 0:
        held[last[0]] = last[1]
    return held


def _preload_changed_paths(repo: _Repo, shas: list[str]) -> None:
    """Fill `repo.changed` for the commits `shas` from one `git log` call, so
    a walk over thousands of commits starts one process and not one per
    commit. No rename detection: a moved file is its old and its new path."""
    listing = _stream_listing(repo, shas, "--no-renames")
    for sha, changes in listing.items():
        repo.changed[sha] = [
            git_text(name) for _, names in changes for name in names if name.strip()
        ]


def _preload_renames(repo: _Repo, shas: list[str]) -> None:
    """Fill `repo.renamed`: for each commit in `shas`, new path -> old path of
    each rename git's detection (similarity of at least 50 percent) finds
    against the first parent. Run once, when the first commit needs it."""
    listing = _stream_listing(repo, shas, "-M50%")
    for sha, changes in listing.items():
        repo.renamed[sha] = {
            git_text(names[1]): git_text(names[0])
            for status, names in changes if status == "R" and len(names) == 2
        }


def _read_listing(
    stream: Any, shas: list[str], held: dict[str, list[tuple[str, list[bytes]]]]
) -> Optional[tuple[str, list[tuple[str, list[bytes]]]]]:
    """Read the NUL-separated `git log --raw -z` listing from `stream` into
    `held`, stopping at the first record that is not what is expected. Returns
    the last commit and its changes when the listing ended cleanly: git's exit
    status says whether that last record is whole.

    A record is a header (`\\x01` and the commit id) and then, for each change,
    a `:mode mode id id status` token and the file names it names, one for
    most statuses and two for a rename or a copy. The first token after a
    header begins with a line break. A file name is read by its place, never
    by how it looks, so a name that looks like a header is a name."""
    at = 0                                  # commits whose header was seen
    current: Optional[list[tuple[str, list[bytes]]]] = None
    names_left = 0                          # file names still to read
    kept = 0
    rest = b""
    while True:
        chunk = stream.read(1 << 20)
        tokens = (rest + chunk).split(b"\0")
        rest = tokens.pop()
        if not chunk:
            # A complete listing leaves nothing after the last NUL.
            if rest.strip(b"\n") or current is None or names_left:
                return None
            return shas[at - 1], current
        for token in tokens:
            if names_left:
                assert current is not None
                current[-1][1].append(token)
                names_left -= 1
                kept += 1
            elif token.startswith(b"\x01"):
                if current is not None:
                    held[shas[at - 1]] = current
                if at >= len(shas) or git_text(token[1:]) != shas[at]:
                    return None
                current = []
                at += 1
            elif current is not None and token.lstrip(b"\n")[:1] == b":":
                fields = token.split()
                letter = fields[-1][:1].decode("ascii", "replace") if fields else ""
                current.append((letter, []))
                names_left = 2 if letter in ("R", "C") else 1
            else:
                return None
            if kept > _CHANGED_PATHS_CAP:
                return None


def _raw_frontmatter_at(repo: _Repo, rev: Optional[str], path: str) -> Optional[dict[str, Any]]:
    """Raw parsed frontmatter of `path` at `rev`, or None when it is absent
    there (or `rev` is None: the parent of a root commit).

    A file whose frontmatter does not decode yields {}. The raw form, in
    either naming, is what the migrate value comparison reads:
    `values_equal_by_meaning` takes either form itself.
    """
    if rev is None:
        return None
    content = repo.file_at(rev, path)
    if content is None:
        return None
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    return parse(text)[0]


def _frontmatter_at(repo: _Repo, rev: Optional[str], path: str) -> Optional[dict[str, Any]]:
    """Parsed frontmatter of `path` at `rev`, or None when it is absent there
    (or `rev` is None: the parent of a root commit).

    A file whose frontmatter does not decode or parse yields {}: it carries no
    authority fields, so a member that loses them reads as changed, not clean.
    A 2.0-form file is read as its 1.0-named view, so authority is compared
    by meaning in either form.
    """
    raw = _raw_frontmatter_at(repo, rev, path)
    if raw is None:
        return None
    if not raw:
        return {}
    return dict(memory_view(raw).fm)


def _links(repo: _Repo, rev: str) -> dict[str, tuple[str, str]]:
    """The committed symbolic links at `rev`: casefolded path -> (path, link
    text). Casefolded because macOS and Windows open a path in any case. Empty
    when git cannot list the tree."""
    root = repo.tree_id(rev)
    if root is None:
        repo._unread[(rev, "")] = "unreadable"
        return {}
    below = repo.links_below(root)
    if below is None:
        path, why = repo._problem.get(root, ("", "unreadable"))
        repo._unread[(rev, path)] = why
    return {path.casefold(): (path, text) for path, text in below or ()}


def _opened_path(repo: _Repo, rev: str, path: str) -> tuple[list[str], Optional[str]]:
    """(links, final) for opening repo-relative `path` in the tree of `rev`,
    one name at a time as the file system does: a link is followed where the
    walk meets it, so a `..` after it climbs from where the link led, and an
    absolute target under the repository top is that repository path.

    `links` lists each committed link the open passes through; `final` is the
    path it ends at, or None when the chain cannot be followed inside the
    repository (a target above the top or outside it, or more than
    `_MAX_LINK_HOPS` links), where git holds nothing to judge.
    """
    links = _links(repo, rev)
    pending = list(PurePosixPath(path).parts)
    done: list[str] = []
    passed: list[str] = []
    while pending:
        name = pending.pop(0)
        if name in ("", "."):
            continue
        if name == "..":
            if not done:
                return passed, None
            done.pop()
            continue
        link = links.get("/".join([*done, name]).casefold())
        if link is None:
            done.append(name)
            continue
        passed.append(link[0])
        if len(passed) > _MAX_LINK_HOPS:
            return passed, None
        target = link[1].replace("\\", "/")
        if target.startswith("/") or re.match(r"[A-Za-z]:", target):
            below_top = _below_top(repo.top, target)
            if below_top is None:
                return passed, None
            done = []
            pending = below_top + pending
        else:
            # Read from the link's own folder, which is where the walk is.
            pending = target.split("/") + pending
    return passed, "/".join(done)


def _below_top(top: Path, target: str) -> Optional[list[str]]:
    """The names below the repository `top` that absolute link text `target`
    names, or None when it does not lead through `top`. The top is matched by
    identity, so another spelling of the same folder (a linked parent, as
    `/var` is on macOS) still counts as inside."""
    parts = Path(target).parts
    if not Path(target).is_absolute():
        return None
    for i in range(1, len(parts) + 1):
        try:
            if os.path.samefile(Path(*parts[:i]), top):
                return list(parts[i:])
        except OSError:
            continue
    return None


class _GatedPaths(NamedTuple):
    """Casefolded repo-relative paths the config and snooze gates cover in one
    commit: what the loaders could open before or after it."""

    configs: set[str]
    config_exits: set[str]
    snooze_links: set[str]
    snooze_dirs: set[str]


def _gated_paths(repo: _Repo, store: PurePosixPath, revs: list[str]) -> _GatedPaths:
    """The config file `load_config` can find for this store sits in the store
    or an ancestor folder inside the repo, and it is opened with links
    followed and, on macOS and Windows, in any case. So every spelling of the
    path, every committed link on the way and the file a link chain ends at
    are config paths. A chain that cannot be followed inside the repository
    at the last of `revs` (the commit judged) puts its links in
    `config_exits`: what the loader reads there is out of the audit's sight.
    The snooze folder is read the same way."""
    configs: set[str] = set()
    config_exits: set[str] = set()
    for folder in (store, *store.parents):
        literal = folder / ".memforge" / "config.yaml"
        configs.update({str(literal).casefold(), str(literal.parent).casefold()})
        for rev in revs:
            passed, final = _opened_path(repo, rev, str(literal))
            configs.update(p.casefold() for p in passed)
            if final is not None:
                configs.add(final.casefold())
            elif rev == revs[-1]:
                config_exits.update(p.casefold() for p in passed)
    snoozes = store / ".memforge" / "snoozes"
    snooze_links: set[str] = set()
    snooze_dirs = {str(snoozes).casefold()}
    for rev in revs:
        passed, final = _opened_path(repo, rev, str(snoozes))
        snooze_links.update(p.casefold() for p in passed)
        if final is not None:
            snooze_dirs.add(final.casefold())
    return _GatedPaths(configs, config_exits, snooze_links, snooze_dirs)


def _authority_changes(
    before: Optional[dict[str, Any]], after: Optional[dict[str, Any]]
) -> list[str]:
    """Kinds of authority change from `before` to `after` (None = absent)."""
    if after is None:
        if before is not None and before.get("decision_topic"):
            return ["group member deletion"]
        return []
    old = before or {}
    kinds = []
    if after.get("status") == "superseded" and old.get("status") != "superseded":
        kinds.append("status->superseded transition")
    if after.get("superseded_by") and after.get("superseded_by") != old.get("superseded_by"):
        kinds.append("superseded_by write")
    if old.get("decision_topic") and after.get("decision_topic") != old.get("decision_topic"):
        kinds.append("decision_topic mutation")
    return kinds


def _alias_changed(
    before: Optional[dict[str, Any]], after: Optional[dict[str, Any]], anchors: set[str]
) -> bool:
    """True when `after` is a current anchor and its `topic_aliases` differ from
    `before` (an absent file or key reads as no aliases)."""
    uid = after.get("uid") if after is not None else None
    if not isinstance(uid, str) or uid not in anchors:
        return False
    return ((before or {}).get("topic_aliases") or []) != (after.get("topic_aliases") or [])


def _in_archive(store: PurePosixPath, path: str) -> bool:
    """True for a path under an `archive/` or `.archive/` folder of the store, which the live
    set (`collect_state`) leaves out."""
    parts = PurePosixPath(path).relative_to(store).parts
    return "archive" in parts or ".archive" in parts


_AUTHORITY_MESSAGE = "without `memforge: resolve` prefix for its decision_topic"


def _memory_sides(
    repo: _Repo, store: PurePosixPath, old_rev: Optional[str], new_rev: str, paths: list[str]
) -> tuple[dict[str, list[Optional[dict[str, Any]]]], dict[str, str]]:
    """(sides, origin) for the memory files among `paths`, from `old_rev` to
    `new_rev`: sides maps each path to [before, after] frontmatter (None =
    absent); origin maps a moved memory's new path to its old one.

    A memory moved inside the store keeps its uid. Its new path is compared
    with its old content, and the old path is not a deletion.
    """
    sides: dict[str, list[Optional[dict[str, Any]]]] = {}
    for p in paths:
        pp = PurePosixPath(p)
        # The name test the loaders use: a file named `.md` has no suffix to
        # PurePosixPath and is still a memory file.
        if pp.name.endswith(".md") and pp.is_relative_to(store):
            sides[p] = [_frontmatter_at(repo, old_rev, p), _frontmatter_at(repo, new_rev, p)]
    gone: dict[str, str] = {}
    for p, (before, after) in sides.items():
        if before is not None and after is None and isinstance(before.get("uid"), str):
            gone.setdefault(before["uid"], p)
    origin: dict[str, str] = {}
    for p, side in sides.items():
        before, after = side
        uid = after.get("uid") if after is not None else None
        if (
            before is None and isinstance(uid, str) and uid in gone
            and gone[uid] not in origin.values()
        ):
            side[0] = sides[gone[uid]][0]
            origin[p] = gone[uid]
    return sides, origin


def _memory_kinds(
    store: PurePosixPath,
    path: str,
    side: list[Optional[dict[str, Any]]],
    origin: Optional[str],
    anchors: set[str],
) -> list[tuple[str, str, str]]:
    """(severity, kind, message) for each authority change to one memory."""
    before, after = side
    out = [("BLOCKER", kind, _AUTHORITY_MESSAGE) for kind in _authority_changes(before, after)]
    # A live member moved into archive/ leaves its group as surely as a delete.
    # A superseded, dropped or archived member may move there (spec §"Status").
    if (
        origin is not None
        and _in_archive(store, path)
        and not _in_archive(store, origin)
        and before is not None
        and before.get("decision_topic")
        and not (
            isinstance(before.get("status"), str)
            and before["status"] in EXIT_STATUSES
        )
    ):
        out.append((
            "BLOCKER", "group member deletion",
            f"(live member moved from {origin} into archive/) {_AUTHORITY_MESSAGE}",
        ))
    if _alias_changed(before, after, anchors):
        out.append((
            "MAJOR", "alias edit",
            "outside a `memforge: resolve <topic>` commit or a single-file "
            "`memforge: alias <topic>` commit for its decision_topic",
        ))
    return out


_MIGRATE_CONFIG_LITERAL = (".memforge", "config.yaml")


def _config_by_meaning(text: Optional[str]) -> Optional[dict[str, Any]]:
    """The config mapping without the two keys a migrate commit may change
    (`spec_version` and `migrate.auto`), so two configs that differ only there
    compare equal. Absent or empty text is an empty mapping; text that does not
    parse to a mapping is None, which never compares equal (fail closed)."""
    if text is None:
        return {}
    try:
        data = yaml.safe_load(text)
    except Exception:
        return None
    if data is None:
        return {}
    if not isinstance(data, dict):
        return None
    rest = {k: v for k, v in data.items() if k not in ("spec_version", "migrate")}
    if "migrate" in data:
        migrate = data["migrate"]
        if isinstance(migrate, dict):
            others = {k: v for k, v in migrate.items() if k != "auto"}
            if others:
                rest["migrate"] = others
        else:
            rest["migrate"] = migrate
    return rest


def _same_config(a: Any, b: Any) -> bool:
    """Equality that also requires equal types, so `1` and `true` differ."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same_config(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same_config(x, y) for x, y in zip(a, b))
    return bool(a == b)


def _migrate_config_ok(
    repo: _Repo, store: PurePosixPath, parent: Optional[str], sha: str, path: str
) -> bool:
    """True when `path` is the store's own config file, reached through no
    link before or after the commit, and its content differs between `parent`
    and `sha` only in `spec_version` and `migrate.auto`. The file must
    exist after the commit; it may be absent before it. A file that is
    listed but cannot be read is not absent."""
    literal = str(store.joinpath(*_MIGRATE_CONFIG_LITERAL))
    if path != literal:
        return False
    texts: list[Optional[str]] = []
    for rev in (parent, sha):
        if rev is None:
            texts.append(None)
            continue
        passed, final = _opened_path(repo, rev, literal)
        if passed or final != literal:
            return False
        listed, found = repo.entry(rev, literal)
        if not listed:
            return False
        if found is None:
            if rev == sha:
                return False
            texts.append(None)
            continue
        content = repo.read_path(rev, literal)
        if content is None:
            return False
        try:
            texts.append(content.decode("utf-8"))
        except UnicodeDecodeError:
            return False
    before, after = _config_by_meaning(texts[0]), _config_by_meaning(texts[1])
    return before is not None and after is not None and _same_config(before, after)


def _archive_folded(path: str) -> tuple[str, ...]:
    """Path parts with every archive folder spelling read as `archive`, so a
    move between `archive/` and `.archive/` pairs by the folded path."""
    return tuple(
        "archive" if part in ("archive", ".archive") else part
        for part in PurePosixPath(path).parts
    )


def _is_memory(before: Any) -> bool:
    """True for a 1.0-named memory view: a mapping holding `name` and `type`.
    Generated files and notes do not carry both, so they are not memories."""
    return isinstance(before, dict) and "name" in before and "type" in before


def _migrate_values_equal(raw_before: Any, raw_after: Any) -> bool:
    """True when two RAW frontmatter mappings hold MemForge values equal by
    meaning and at identical types (`1` and `true` differ). Anything that
    cannot be read or parsed counts as not equal, so a migrate commit that
    leaves a memory unreadable is a change, not a silence."""
    if not isinstance(raw_before, dict) or not isinstance(raw_after, dict):
        return False
    try:
        if not values_equal_by_meaning(raw_before, raw_after):
            return False
        return _same_config(read_memory(raw_before).values, read_memory(raw_after).values)
    except Exception:
        return False


def _migrate_findings(
    repo: _Repo,
    store: PurePosixPath,
    parent: Optional[str],
    sha: str,
    paths: list[str],
    sides: dict[str, list[Optional[dict[str, Any]]]],
    origin: dict[str, str],
) -> list[tuple[str, str, str, str]]:
    """(severity, kind, path, message) for the migrate-prefix rules on one
    commit (SPEC.md §"Commit prefixes"): a migrate commit may move memories
    between archive spellings, but may not delete a memory and must keep
    every memory's MemForge values equal, compared by meaning."""
    # Work on copies: the fallback pairing below extends what the uid pairing
    # in `_memory_sides` built, and the caller's `sides` must stay as it was.
    local = {p: list(side) for p, side in sides.items()}
    moved_from = dict(origin)
    added = [
        p for p, (before, after) in local.items()
        if before is None and after is not None and p not in moved_from
    ]
    # A uid-less memory that vanished counts as moved when exactly one added
    # path has the same file name at the same archive-folded path; otherwise
    # it is a deletion. A paired path is compared against the old content.
    taken: set[str] = set()
    for p, (before, after) in local.items():
        if after is not None or not _is_memory(before) or p in moved_from.values():
            continue
        folded = _archive_folded(p)
        matches = [
            q for q in added
            if q not in taken
            and PurePosixPath(q).name == PurePosixPath(p).name
            and _archive_folded(q) == folded
        ]
        if len(matches) == 1:
            q = matches[0]
            taken.add(q)
            moved_from[q] = p
            local[q][0] = local[p][0]
    out: list[tuple[str, str, str, str]] = []
    for p in paths:
        if p not in local:
            continue
        before, after = local[p]
        if not _is_memory(before):
            continue
        if after is None:
            if p not in moved_from.values():
                out.append((
                    "BLOCKER", "migrate memory deletion", p,
                    "(a migrate commit may not delete a memory)",
                ))
            continue
        old = moved_from.get(p, p)
        raw_before = _raw_frontmatter_at(repo, parent, old)
        raw_after = _raw_frontmatter_at(repo, sha, p)
        # An after side of {} is an unparseable result: the memory's values
        # cannot be shown equal, so it is a change.
        if after == {} or not _migrate_values_equal(raw_before, raw_after):
            out.append((
                "BLOCKER", "migrate value change", p,
                "(a migrate commit must keep every memory's values equal by meaning)",
            ))
    return out


_LABEL_KINDS = ("sensitivity lowering", "access label change")

_LABEL_WAIVER_HINT = (
    "clear a deliberate reclassification by listing this commit in "
    "`.memforge/audit-waivers.yaml` through a `memforge: waiver` commit"
)


def _label_state(raw: Any) -> tuple[int, Any, bool]:
    """(sensitivity rank, access label, unreadable) of one raw frontmatter
    mapping, as the reader rules resolve them in either key form.

    A sensitivity outside the tier vocabulary ranks above the top tier, so a
    bad old value that becomes a good one is a lowering and a bad new value
    never is (audit reports it elsewhere). A mapping the reader cannot
    resolve reads as the top rank and unreadable.
    """
    unknown = len(TIER_ORDER)
    if not isinstance(raw, dict):
        return (unknown, None, True)
    try:
        result = read_memory(dict(raw))
    except Exception:
        return (unknown, None, True)
    label = result.sensitivity
    rank = TIER_ORDER.index(label) if isinstance(label, str) and label in TIER_ORDER else unknown
    return (rank, result.access, result.unreadable)


def _label_state_at(repo: _Repo, rev: Optional[str], path: str) -> Optional[tuple[int, Any, bool]]:
    """`_label_state` of `path` at `rev`, or None when the file is absent there."""
    raw = _raw_frontmatter_at(repo, rev, path)
    return None if raw is None else _label_state(raw)


def _label_changes(before: tuple[int, Any, bool], after: tuple[int, Any, bool]) -> list[str]:
    """Label kinds that differ from `before` to `after`. Raising a sensitivity
    is never one. Access labels have no order, so any change is one."""
    kinds = []
    if after[0] < before[0]:
        kinds.append(_LABEL_KINDS[0])
    if after[2] != before[2] or not _same_config(before[1], after[1]):
        kinds.append(_LABEL_KINDS[1])
    return kinds


def _rank_name(rank: int) -> str:
    return TIER_ORDER[rank] if rank < len(TIER_ORDER) else "a value outside the tiers"


def _renamed(repo: _Repo, parent: str, sha: str) -> dict[str, str]:
    """New path -> old path for each rename git's own detection (similarity
    of at least 50 percent) finds between `parent` and `sha`; empty when git
    cannot say. For a commit and its first parent the answer comes from one
    listing of every commit's renames, made when the first one is needed."""
    if repo.renamed is None:
        repo.renamed = {}
        _preload_renames(repo, repo.commits)
    if repo.first_parent.get(sha) == parent and sha in repo.renamed:
        return repo.renamed[sha]
    proc = repo.run(
        "diff-tree", "-r", "-M50%", "--name-status", "-z", "--no-ext-diff", parent, sha
    )
    if proc.returncode != 0:
        return {}
    fields = [git_text(f) for f in proc.stdout.split(b"\0")]
    pairs: dict[str, str] = {}
    i = 0
    while i < len(fields):
        status = fields[i]
        if status[:1] in ("R", "C"):
            if i + 2 >= len(fields):
                break
            if status[0] == "R":
                pairs[fields[i + 2]] = fields[i + 1]
            i += 3
        else:
            i += 2
    return pairs


def _label_pairs(
    repo: _Repo,
    parent: str,
    sha: str,
    sides: dict[str, list[Optional[dict[str, Any]]]],
    origin: dict[str, str],
) -> dict[str, str]:
    """New path -> old path for the memories moved in this commit: by uid
    first (`origin`), then, for a deleted memory file and an added one that
    uid pairing left alone, by git's rename detection."""
    pairs = dict(origin)
    taken = set(pairs.values())
    added = {
        p for p, (before, after) in sides.items()
        if before is None and after is not None and p not in pairs
    }
    gone = {
        p for p, (before, after) in sides.items()
        if before is not None and after is None and p not in taken
    }
    if added and gone:
        for new, old in _renamed(repo, parent, sha).items():
            if new in added and old in gone and old not in taken:
                pairs[new] = old
                taken.add(old)
    return pairs


_GRAVE_MIN_BODY = 40
_GRAVE_MAX_BODY = 20000
_GRAVE_MAX_ENTRIES = 5000
_GRAVE_SIMILARITY = 0.5


def _body_at(repo: _Repo, rev: Optional[str], path: str) -> Optional[str]:
    """Body (text after the frontmatter) of `path` at `rev`, or None when the
    file is absent there or is not UTF-8."""
    if rev is None:
        return None
    content = repo.file_at(rev, path)
    if content is None:
        return None
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return parse(text)[1]


# Blocks of at least this many characters are found from an index of the
# blocks of exactly this many; shorter ones by trying each size.
_SEED = 8
# Regions of `b` shorter than this build their own index.
_INDEX_MIN = 64


def _seed_index(text: str) -> dict[str, list[int]]:
    """Every start in `text` of each `_SEED`-character block, in order."""
    index: dict[str, list[int]] = {}
    for j in range(len(text) - _SEED + 1):
        index.setdefault(text[j:j + _SEED], []).append(j)
    return index


class _OverBudget(Exception):
    """A comparison used more work than `_MATCH_BUDGET` allows."""


# Most pairs of positions one comparison of two memories may visit. Ordinary
# text visits a small fraction of it; a body made of one repeated character
# pairs every position with every other, so its cost grows with the square of
# its length. A comparison that spends the budget is answered "similar": a
# copy is never missed, and the cost of a pathological body is bounded.
_MATCH_BUDGET = 2_000_000


def _longest_match(
    a: str, b: str, alo: int, ahi: int, blo: int, bhi: int,
    index: Optional[dict[str, list[int]]] = None,
    budget: Optional[list[int]] = None,
) -> tuple[int, int, int]:
    """(i, j, size) of the longest block `a[i:i+size] == b[j:j+size]` inside
    `a[alo:ahi]` and `b[blo:bhi]`, the one that starts earliest in `a` and then
    earliest in `b`: the block `difflib.SequenceMatcher(None, a, b,
    autojunk=False).find_longest_match` returns. `difflib` pairs every
    position of `a` with every equal character of `b`; this pairs only the
    positions that begin the same `_SEED` characters, which a long block
    cannot do without. `index` is `_seed_index(b)`, given when many regions of
    one `b` are searched, so that it is not built again for each."""
    most = min(ahi - alo, bhi - blo)
    if most >= _SEED:
        whole = index is not None and bhi - blo >= _INDEX_MIN
        seeds = index if whole else _seed_index(b[blo:bhi])
        shift = 0 if whole else blo
        assert seeds is not None
        last = bhi - _SEED
        # runs[j]: seeds in a row that end at (i - 1, j) on one diagonal
        runs: dict[int, int] = {}
        top = 0
        found = (alo, blo)
        for i in range(alo, ahi - _SEED + 1):
            here = seeds.get(a[i:i + _SEED])
            if here and whole:
                here = here[bisect_left(here, blo):bisect_right(here, last)]
            elif here and shift:
                here = [j + shift for j in here]
            if not here:
                runs = {}
                continue
            if budget is not None:
                budget[0] -= len(here)
                if budget[0] < 0:
                    raise _OverBudget
            longer = {}
            for j in here:
                run = runs.get(j - 1, 0) + 1
                longer[j] = run
                if run > top:
                    top = run
                    found = (i - run + 1, j - run + 1)
            runs = longer
        if top:
            return found[0], found[1], top + _SEED - 1

    def first_block(size: int) -> Optional[tuple[int, int, int]]:
        # The earliest start in `a` of a block of `size` that `b` also holds,
        # with the earliest start of it in `b`.
        in_b = {b[j:j + size]: j for j in reversed(range(blo, bhi - size + 1))}
        for i in range(alo, ahi - size + 1):
            j = in_b.get(a[i:i + size])
            if j is not None:
                return i, j, size
        return None

    # Below `_SEED`: halve between no block and `_SEED` (a common block of one
    # size holds one of every smaller size).
    best = (alo, blo, 0)
    low, high = 0, min(_SEED - 1, most)
    while low < high:
        size = (low + high + 1) // 2
        hit = first_block(size)
        if hit is None:
            high = size - 1
        else:
            best = hit
            low = size
    return best


def _similar(old: str, new: str, index: Optional[dict[str, list[int]]] = None) -> bool:
    """True when `difflib.SequenceMatcher(None, old, new, autojunk=False)
    .ratio()` is at least `_GRAVE_SIMILARITY`. That ratio is twice the length
    of the blocks the matcher finds, over both lengths. The blocks are found
    one longest block at a time, so the answer is given as soon as the blocks
    found reach the ratio, or as soon as they could not reach it even if every
    character left in the regions still to search matched."""
    total = len(old) + len(new)
    if not total:
        return True
    found = 0
    regions = [(0, len(old), 0, len(new))]
    room = min(len(old), len(new))
    budget = [_MATCH_BUDGET]
    try:
        return _similar_regions(old, new, index, total, found, regions, room, budget)
    except _OverBudget:
        return True


def _similar_regions(
    old: str, new: str, index: Optional[dict[str, list[int]]], total: int, found: int,
    regions: list[tuple[int, int, int, int]], room: int, budget: list[int],
) -> bool:
    while regions:
        if 2.0 * (found + room) / total < _GRAVE_SIMILARITY:
            return False
        alo, ahi, blo, bhi = regions.pop()
        room -= min(ahi - alo, bhi - blo)
        i, j, size = _longest_match(old, new, alo, ahi, blo, bhi, index, budget)
        if not size:
            continue
        found += size
        if 2.0 * found / total >= _GRAVE_SIMILARITY:
            return True
        if alo < i and blo < j:
            regions.append((alo, i, blo, j))
            room += min(i - alo, j - blo)
        if i + size < ahi and j + size < bhi:
            regions.append((i + size, ahi, j + size, bhi))
            room += min(ahi - i - size, bhi - j - size)
    return 2.0 * found / total >= _GRAVE_SIMILARITY


class _Graveyard:
    """Memories deleted earlier in a walk: body and label state. A memory
    added later under a new name and uid, with a body at least half as
    similar, is judged against the label of the one it replaces. A label
    change the audit reports also leaves the memory's earlier body and label
    here, so a memory lowered and then deleted is judged by its earlier,
    more restrictive label and not by the one it died with. A change a
    waiver clears leaves nothing: the waiver accepts the new label."""

    def __init__(self) -> None:
        self.entries: list[tuple[str, tuple[int, Any, bool]]] = []
        self.staged: dict[str, list[tuple[Optional[str], tuple[int, Any, bool]]]] = {}
        self._counts: dict[str, Counter] = {}

    def stage(self, path: str, body: Optional[str], state: tuple[int, Any, bool]) -> None:
        """Hold the label `path` had before the commit being judged changed it,
        until `settle` says whether a waiver cleared the change."""
        self.staged.setdefault(path, []).append((body, state))

    def settle(self, reported: set[str]) -> None:
        """Keep what was staged for the paths whose change was reported, drop
        the rest, and empty the stage for the next commit."""
        staged, self.staged = self.staged, {}
        for path, held in staged.items():
            if path in reported:
                for body, state in held:
                    self.add(body, state)

    def _histogram(self, text: str) -> Counter:
        held = self._counts.get(text)
        if held is None:
            if len(self._counts) >= _GRAVE_MAX_ENTRIES:
                self._counts.clear()
            held = self._counts[text] = Counter(text)
        return held

    @staticmethod
    def _clip(body: str) -> str:
        return body.strip()[:_GRAVE_MAX_BODY]

    def add(self, body: Optional[str], state: tuple[int, Any, bool]) -> None:
        clipped = self._clip(body or "")
        if len(clipped) < _GRAVE_MIN_BODY:
            return
        if (clipped, state) in self.entries:
            self.entries.remove((clipped, state))
        self.entries.append((clipped, state))
        if len(self.entries) > _GRAVE_MAX_ENTRIES:
            del self.entries[0]

    def take(
        self, body: Optional[str], after: Optional[tuple[int, Any, bool]] = None
    ) -> list[tuple[int, Any, bool]]:
        """The distinct label states, at the highest sensitivity, of the similar
        deleted or earlier versions of a memory, or empty when none is similar.
        Access labels have no order, so each one at that sensitivity is kept,
        and with `after` only states that change its label matter, while a
        similar state that does not matter at a higher rank hides lower ranks
        that do. The entries stay: every later copy is judged against them too."""
        clipped = self._clip(body or "")
        if len(clipped) < _GRAVE_MIN_BODY:
            return []
        groups: dict[int, list[tuple[str, tuple[int, Any, bool], bool]]] = {}
        for old, state in self.entries:
            if min(len(old), len(clipped)) * 3 < max(len(old), len(clipped)):
                continue
            matters = after is None or bool(_label_changes(state, after))
            groups.setdefault(state[0], []).append((old, state, matters))
        if not any(matters for entries in groups.values() for _, _, matters in entries):
            return []
        index: Optional[dict[str, list[int]]] = None
        mine = Counter(clipped)

        def is_similar(old: str) -> bool:
            nonlocal index
            if old == clipped:
                return True
            # The matcher cannot match more characters than the two texts
            # share, so too few shared characters prove them dissimilar.
            shared = sum((self._histogram(old) & mine).values())
            if 2.0 * shared / (len(old) + len(clipped)) < _GRAVE_SIMILARITY:
                return False
            if index is None:
                index = _seed_index(clipped)
            return _similar(old, clipped, index)

        ranks = sorted(groups, reverse=True)
        for position, rank in enumerate(ranks):
            entries = groups[rank]
            lower_matters = any(
                matters
                for lower in ranks[position + 1:]
                for _, _, matters in groups[lower]
            )
            if not any(matters for _, _, matters in entries) and not lower_matters:
                return []
            found: list[tuple[int, Any, bool]] = []
            for old, state, matters in entries:
                if not matters or state in found:
                    continue
                if is_similar(old):
                    found.append(state)
            if found:
                return found
            if lower_matters:
                for old, state, matters in entries:
                    if not matters and is_similar(old):
                        return []
        return []


def _kinds_against(
    befores: list[tuple[int, Any, bool]], after: tuple[int, Any, bool]
) -> list[tuple[str, tuple[int, Any, bool]]]:
    """Each label change kind `after` makes against any of `befores`, with
    the first earlier state that shows it."""
    seen: dict[str, tuple[int, Any, bool]] = {}
    for before in befores:
        for kind in _label_changes(before, after):
            seen.setdefault(kind, before)
    return list(seen.items())


def _label_message(
    kind: str, before: tuple[int, Any, bool], after: tuple[int, Any, bool]
) -> str:
    if kind == _LABEL_KINDS[0]:
        return (
            f"(read as {_rank_name(before[0])} before and {_rank_name(after[0])} "
            f"after; {_LABEL_WAIVER_HINT})"
        )
    return f"(the access label is not the same before and after; {_LABEL_WAIVER_HINT})"


def _label_findings(
    repo: _Repo,
    store: PurePosixPath,
    parent: Optional[str],
    sha: str,
    paths: list[str],
    sides: dict[str, list[Optional[dict[str, Any]]]],
    origin: dict[str, str],
    graveyard: Optional[_Graveyard] = None,
) -> list[tuple[str, str, str, str]]:
    """(severity, kind, path, message) for each label change one commit makes
    to a memory (SPEC.md §"Label changes"), judged from `parent` to `sha`.

    A memory with no frontmatter before has no label to change, a new file
    has no earlier version unless it is a move or, with a `graveyard`, a
    re-creation of a deleted memory with a similar body, and a deleted one is
    not a change; a file whose frontmatter is gone after reads as `internal`.
    The commit prefix does not matter: only a waiver clears the finding.
    """
    if parent is None:
        return []
    pairs = _label_pairs(repo, parent, sha, sides, origin)
    moved_from = set(pairs.values())
    if graveyard is not None:
        for p in paths:
            if p not in sides or p in moved_from:
                continue
            old_raw = _raw_frontmatter_at(repo, parent, p)
            if old_raw and sides[p][1] is None:
                graveyard.add(_body_at(repo, parent, p), _label_state(old_raw))
    out: list[tuple[str, str, str, str]] = []
    for p in paths:
        if p not in sides:
            continue
        raw_after = _raw_frontmatter_at(repo, sha, p)
        if raw_after is None:
            continue
        old_path = pairs.get(p, p)
        raw_before = _raw_frontmatter_at(repo, parent, old_path)
        after = _label_state(raw_after)
        befores: list[tuple[int, Any, bool]] = []
        if raw_before:
            befores = [_label_state(raw_before)]
            if graveyard is not None and p in pairs and p not in origin:
                # Re-created under a new uid: also judged by what the memory had before.
                befores += graveyard.take(_body_at(repo, sha, p), after)
        elif raw_before is None and graveyard is not None and p not in pairs and raw_after:
            befores = graveyard.take(_body_at(repo, sha, p), after)
        for kind, before in _kinds_against(befores, after):
            out.append(("BLOCKER", kind, p, _label_message(kind, before, after)))
        if raw_before and graveyard is not None and _label_changes(befores[0], after):
            graveyard.stage(p, _body_at(repo, parent, old_path), befores[0])
    return out


def _diff_paths(repo: _Repo, parent: str, sha: str) -> Optional[list[str]]:
    """Repository paths that differ between `parent` and `sha`, or None when
    git cannot list them."""
    proc = repo.run("diff", "--name-only", "--no-renames", "--no-ext-diff", "-z", parent, sha)
    if proc.returncode != 0:
        return None
    return [git_text(p) for p in proc.stdout.split(b"\0") if p.strip()]


def _merge_label_findings(
    repo: _Repo, store: PurePosixPath, parents: list[str], sha: str,
    graveyard: Optional[_Graveyard] = None,
) -> Optional[list[tuple[str, str, str, str]]]:
    """(severity, kind, path, message) for each label change a merge makes
    against ANY parent that holds the memory (SPEC.md §"Label changes"), or
    None when git cannot list a parent's changes.

    A parent whose version of a memory is the version at the merge base did
    not change it, so its stale copy is not a baseline, unless no parent
    changed the memory (then the merge itself made the change). The result
    must not read below the sensitivity of any parent that changed the
    memory, and its access label must equal that of at least one such parent.
    """
    proc = repo.run("merge-base", "--octopus", *parents)
    base = proc.stdout.decode("ascii", "replace").strip() if proc.returncode == 0 else ""
    held: dict[str, list[tuple[int, Any, bool]]] = {}
    stale: dict[str, list[tuple[int, Any, bool]]] = {}
    bases: dict[str, list[Optional[tuple[Any, bool]]]] = {}
    listed: dict[str, int] = {}
    old_of: dict[str, str] = {}
    fresh: dict[str, int] = {}
    after_state: dict[str, tuple[int, Any, bool]] = {}
    sources: dict[str, list[tuple[tuple[int, Any, bool], str, str]]] = {}
    renamed: set[str] = set()
    for parent in parents:
        paths = _diff_paths(repo, parent, sha)
        if paths is None:
            return None
        sides, origin = _memory_sides(repo, store, parent, sha, paths)
        pairs = _label_pairs(repo, parent, sha, sides, origin)
        if graveyard is not None:
            moved_from = set(pairs.values())
            for p in paths:
                if p in sides and p not in moved_from and sides[p][1] is None:
                    old_raw = _raw_frontmatter_at(repo, parent, p)
                    if old_raw:
                        graveyard.add(_body_at(repo, parent, p), _label_state(old_raw))
        for p in paths:
            if p not in sides:
                continue
            listed[p] = listed.get(p, 0) + 1
            raw_after = _raw_frontmatter_at(repo, sha, p)
            if raw_after is None:
                continue
            after_state[p] = _label_state(raw_after)
            old = pairs.get(p, p)
            if p in pairs:
                old_of[p] = old
                if p not in origin:
                    renamed.add(p)
            raw_before = _raw_frontmatter_at(repo, parent, old)
            if raw_before is None and raw_after and p not in pairs:
                fresh[p] = fresh.get(p, 0) + 1
            if not raw_before:
                continue
            before = _label_state(raw_before)
            base_access: Optional[tuple[Any, bool]] = None
            if base:
                raw_base = _raw_frontmatter_at(repo, base, old)
                if raw_base:
                    base_state = _label_state(raw_base)
                    base_access = (base_state[1], base_state[2])
                    if base_state == before:
                        stale.setdefault(p, []).append(before)
                        sources.setdefault(p, []).append((before, parent, old))
                        continue
            held.setdefault(p, []).append(before)
            sources.setdefault(p, []).append((before, parent, old))
            bases.setdefault(p, []).append(base_access)
    out: list[tuple[str, str, str, str]] = []
    for p in [*held, *(q for q in stale if q not in held and listed.get(q, 0) == len(parents))]:
        befores = held.get(p) or stale[p]
        after = after_state[p]
        top = max(befores, key=lambda state: state[0])
        if after[0] < top[0]:
            out.append(("BLOCKER", _LABEL_KINDS[0], p, _label_message(_LABEL_KINDS[0], top, after)))
        inherited = listed.get(p, 0) < len(parents)
        if inherited and base:
            raw_base = _raw_frontmatter_at(repo, base, old_of.get(p, p))
            if raw_base:
                base_fm = _frontmatter_at(repo, base, old_of.get(p, p)) or {}
                now_fm = _frontmatter_at(repo, sha, p) or {}
                base_state = _label_state(raw_base)
                inherited = (
                    base_fm.get("uid") == now_fm.get("uid")
                    and (base_state[1], base_state[2]) != (after[1], after[2])
                )
            elif p in old_of:
                inherited = False
        changers = [
            b for b, ba in zip(held.get(p, []), bases.get(p, []))
            if ba is None or (b[1], b[2]) != ba
        ] or befores
        if not inherited and all(_LABEL_KINDS[1] in _label_changes(b, after) for b in changers):
            out.append((
                "BLOCKER", _LABEL_KINDS[1], p,
                _label_message(_LABEL_KINDS[1], befores[0], after),
            ))
    if graveyard is not None:
        for p in {finding[2] for finding in out}:
            for state, parent, old in sources.get(p, []):
                if _label_changes(state, after_state[p]):
                    graveyard.stage(p, _body_at(repo, parent, old), state)
        for p, count in fresh.items():
            if count != len(parents) or p in held:
                continue
            after = after_state[p]
            befores = graveyard.take(_body_at(repo, sha, p), after)
            for kind, before in _kinds_against(befores, after):
                out.append(("BLOCKER", kind, p, _label_message(kind, before, after)))
        reported = {(finding[1], finding[2]) for finding in out}
        for p in renamed:
            # Re-created under a new uid: also judged by what the memory had before.
            after = after_state[p]
            for kind, before in _kinds_against(graveyard.take(_body_at(repo, sha, p), after), after):
                if (kind, p) not in reported:
                    out.append(("BLOCKER", kind, p, _label_message(kind, before, after)))
    return out


def _git_iso_date(text: str) -> datetime:
    """`datetime.fromisoformat` the way Python 3.11+ does: git prints a `Z`
    for a UTC offset (e.g. `2026-12-04T00:19:32Z`), which 3.10 rejects."""
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def _migrate_direction_repeats(repo: _Repo, store: PurePosixPath) -> tuple[dict[str, str], Optional[str]]:
    """(repeats, problem) over the WHOLE history of the store: `repeats` maps
    a migrate commit's sha to its message when it repeats the direction of
    the previous migrate commit inside the alternation window (thirty days
    since the previous migrate commit, ninety at most since the first of the
    window; the window restarts at each commit that falls outside it),
    per SPEC.md §"Commit prefixes". `problem` is set only when git cannot be
    read, in which case the window was not evaluated."""
    args = [
        "log", "-z", "--reverse", "--topo-order", "--full-history",
        "--grep=^memforge: migrate", "--pretty=format:%H%x00%cI%x00%s",
    ]
    if str(store) != ".":
        args += ["--", str(store)]
    proc = repo.run(*args)
    if proc.returncode != 0:
        return {}, "`git log` over the store failed"
    fields = proc.stdout.decode("utf-8", "replace").split("\0") if proc.stdout else []
    if len(fields) % 3:
        return {}, "`git log` printed a record that is not three fields"
    migrate: list[tuple[datetime, str, str]] = []
    for i in range(0, len(fields), 3):
        sha, commit_date, subject = fields[i:i + 3]
        op, arg = _commit_operation(subject)
        if op != "migrate":
            continue
        try:
            date = _git_iso_date(commit_date)
        except ValueError:
            return {}, f"commit {sha[:8]} printed a date that does not parse"
        migrate.append((date, sha, arg))
    migrate.sort(key=lambda item: item[0])
    repeats: dict[str, str] = {}
    first: Optional[datetime] = None
    prev: Optional[tuple[datetime, str]] = None
    for date, sha, arg in migrate:
        inside = (
            prev is not None
            and date - prev[0] <= timedelta(days=30)
            and first is not None
            and date - first <= timedelta(days=90)
        )
        if inside:
            if arg == prev[1]:
                repeats[sha] = (
                    f"(a second `migrate {arg}` inside the alternation window; "
                    "migrate commits must alternate direction)"
                )
        else:
            first = date
        prev = (date, arg)
    return repeats, None


def _commit_findings(
    repo: _Repo,
    store: PurePosixPath,
    sha: str,
    parent: Optional[str],
    subject: str,
    paths: list[str],
    anchors: set[str],
) -> list[tuple[str, str, str, str]]:
    """(severity, kind, path, message) for each Tier 2 violation in one commit,
    judged from `parent` (None for a root commit) to `sha`.

    `store` is the memory root relative to the repo top; `anchors` holds the
    uids of the current canonical anchors.
    """
    op, arg = _commit_operation(subject)
    sides, origin = _memory_sides(repo, store, parent, sha, paths)
    moved = set(origin.values())
    gated = _gated_paths(repo, store, [r for r in (parent, sha) if r])
    own_snoozes = {f"{d}/{arg}.yaml".casefold() for d in gated.snooze_dirs} if arg else set()
    waiver = str(store / _WAIVER_FILE)
    scope = f"(not a `{arg}` group member or its snooze file)"
    out: list[tuple[str, str, str, str]] = []
    if op == "migrate":
        out.extend(_migrate_findings(repo, store, parent, sha, paths, sides, origin))
    for p in paths:
        key = p.casefold()
        own_snooze = key in own_snoozes
        if p == waiver and (op != "waiver" or len(paths) > 1):
            out.append((
                "BLOCKER", "waiver edit", p,
                "outside a `memforge: waiver` commit that touches only the waiver file",
            ))
        if (
            key in gated.configs
            and (op != "config" or len(paths) > 1)
            and not (op == "migrate" and _migrate_config_ok(repo, store, parent, sha, p))
        ):
            out.append((
                "BLOCKER", "config edit", p,
                "outside a `memforge: config` commit that touches only the config file",
            ))
        if key in gated.config_exits:
            out.append((
                "BLOCKER", "config link", p,
                "that cannot be followed to a file inside the repository",
            ))
        is_snooze = key in gated.snooze_links or any(
            key.startswith(d + "/") for d in gated.snooze_dirs
        )
        # memforge-resolve refuses to delete a snooze through a link, so a
        # committed one there is either an attack or a store resolve cannot use.
        if is_snooze and key in _links(repo, sha):
            out.append((
                "BLOCKER", "snooze folder link", p,
                "(memforge-resolve refuses a link on the way to or under `.memforge/snoozes`)",
            ))
        if is_snooze and not (
            own_snooze and (op == "resolve" or (op == "snooze" and len(paths) == 1))
        ):
            out.append((
                "MAJOR", "snooze edit", p,
                "outside a `memforge: snooze <topic>` commit that touches only that snooze file",
            ))
        if p not in sides:
            if op == "resolve" and not own_snooze:
                out.append(("BLOCKER", "resolve-commit scope violation", p, scope))
            continue
        if p in moved:
            continue
        before, after = sides[p]
        in_topic = bool(arg) and all(
            fm.get("decision_topic") == arg for fm in (before, after) if fm is not None
        )
        if op == "resolve" and in_topic:
            continue
        if op == "resolve":
            out.append(("BLOCKER", "resolve-commit scope violation", p, scope))
        for severity, kind, message in _memory_kinds(store, p, sides[p], origin.get(p), anchors):
            if kind == "alias edit" and op == "alias" and in_topic and len(paths) == 1:
                continue
            out.append((severity, kind, p, message))
    return out


def _not_made_by_merged_sides(
    repo: _Repo,
    store: PurePosixPath,
    sha: str,
    parents: list[str],
    paths: list[str],
    anchors: set[str],
    findings: list[tuple[str, str, str, str]],
    audited: set[str],
) -> list[tuple[str, str, str, str]]:
    """The findings on merge `sha` that no merged branch made itself.

    A merged branch's net change is what its own commits did since the merge
    base. A path the merge takes unchanged from that branch (the first parent
    still holds the base version) is the branch's change. So is an authority
    change the branch made to a memory since the base, but only where the
    merge keeps the branch's authority fields for it: a merge that writes
    another value of the same kind made that value itself. Either way the
    finding is left to the branch's commits only when every one of them that
    touched the path is in `audited` (the commits this walk checked); a branch
    commit whose files git could not list was not checked, so the merge keeps
    the finding. Anything else the merge brings onto its first parent is its
    own: a side picked against a change on the first parent, a branch with
    no merge base, or a new result.
    """
    flagged = {f[2] for f in findings}
    made: dict[str, set[str]] = defaultdict(set)
    first = parents[0]
    for other in parents[1:]:
        proc = repo.run("merge-base", first, other)
        base = proc.stdout.decode("ascii", "replace").strip() if proc.returncode == 0 else ""
        if not base:
            continue
        if not all(repo.listed(rev) for rev in (base, first, other, sha)):
            continue

        def held(rev: str, p: str) -> Optional[tuple[bytes, str]]:
            return repo.entry(rev, p)[1]

        branch_made: dict[str, set[str]] = {}
        for p in flagged:
            if (held(base, p) == held(first, p)
                    and held(sha, p) == held(other, p)):
                branch_made[p] = {"*"}
        sides, origin = _memory_sides(repo, store, base, other, paths)
        moved = set(origin.values())
        for p, side in sides.items():
            if p not in flagged or p in moved or p in branch_made:
                continue
            if _authority_fields(side[1]) != _authority_fields(_frontmatter_at(repo, sha, p)):
                continue
            kinds = {kind for _, kind, _ in _memory_kinds(store, p, side, origin.get(p), anchors)}
            if kinds:
                branch_made[p] = kinds
        for p, kinds in branch_made.items():
            touched = [p] + ([origin[p]] if p in origin else [])
            if _branch_commits_audited(repo, base, other, touched, audited):
                made[p] |= kinds
    return [f for f in findings if not ({"*", f[1]} & made.get(f[2], set()))]


# The frontmatter fields whose change `_memory_kinds` reports.
_AUTHORITY_FIELDS = ("status", "superseded_by", "decision_topic", "topic_aliases")


def _authority_fields(fm: Optional[dict[str, Any]]) -> Optional[tuple[Any, ...]]:
    """The authority field values of one memory, or None when it is absent."""
    return None if fm is None else tuple(fm.get(k) for k in _AUTHORITY_FIELDS)


def _branch_commits_audited(
    repo: _Repo, base: str, tip: str, paths: list[str], audited: set[str]
) -> bool:
    """True when the branch from `base` to `tip` has commits that touched
    `paths` and every one of them is in `audited`; False when it has none or
    git cannot list them."""
    proc = repo.run("rev-list", "--full-history", f"{base}..{tip}", "--", *paths)
    if proc.returncode != 0:
        return False
    commits = set(proc.stdout.decode("ascii", "replace").split())
    return bool(commits) and commits <= audited


# ---------- public entry point ----------


def run_concurrency_audit(
    target: Path,
    *,
    skip_tier2: bool = False,
) -> tuple[list[Finding], list[Finding], list[Finding]]:
    """Run Tier 1 + Tier 2 concurrency audits on `target`.

    Returns three lists keyed by severity: (blockers, majors, warns).
    Caller folds these into its own audit report.
    """
    groups, by_uid = collect_state(target)
    findings: list[Finding] = list(tier1_findings(target, groups, by_uid, collect_archived_uids(target)))
    if not skip_tier2:
        findings.extend(tier2_findings(target))

    blockers = [f for f in findings if f[0] == "BLOCKER"]
    majors = [f for f in findings if f[0] == "MAJOR"]
    warns = [f for f in findings if f[0] == "WARN"]
    return blockers, majors, warns


def _git_dir_above(target: Path) -> bool:
    """True when `target`, or a folder above it, holds a `.git` entry (a folder
    or the file a linked work tree uses)."""
    here = Path(os.path.abspath(target))
    return any(os.path.lexists(folder / ".git") for folder in (here, *here.parents))


def label_audit(target: Path) -> LabelAudit:
    """Run the Tier 2 walk on `target` for the export gate and return what it
    learned about committed label changes (SPEC.md §"Label changes").

    `unevaluated` is non-empty when a git repository holds the store but its
    history could not be judged in full: git unusable or failing, a commit
    whose files cannot be listed, a shallow clone (its oldest visible commit
    reads as a root commit with nothing before it), or a failure of the walk
    itself. A store no git repository holds, and a repository with no commit
    yet, have no history a label could have been lowered in, so nothing is
    left unevaluated for them.
    """
    audit = LabelAudit()
    if not _git_dir_above(target):
        return audit
    try:
        tier2_findings(target, label_audit=audit)
    except Exception as exc:  # noqa: BLE001
        audit.unevaluated.append(f"the commit-log walk failed ({type(exc).__name__})")
        return audit
    git, _problem = _find_git(target)
    repo_top = _git_toplevel(git, target) if git is not None else None
    if git is None or repo_top is None:
        return audit
    commits = subprocess.run(
        [git, "-C", str(repo_top), "rev-list", "--all", "--max-count=1"],
        capture_output=True, check=False, env=_audit_env(),
    )
    if commits.returncode == 0 and not commits.stdout.strip():
        audit.unevaluated.clear()
    return audit
