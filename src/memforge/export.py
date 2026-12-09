"""Build a filtered OKF v0.3 bundle from a memory folder for sharing.

The export operation is the only path by which memory content leaves the
operator's own machine and tools, so every check here fails closed: when a
memory cannot be proven safe to include it is left out, and when the output
cannot be proven clean the export fails and removes what it wrote.

This module holds the constants, the error/result types and the redactor
with its independent literal leak check. Later parts of the operation build
on these primitives. See SPEC.md "Export operation".
"""

from __future__ import annotations

import bisect
import functools
import html
import os
import posixpath
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from memforge import frontmatter
from memforge._programs import repository_top
from memforge.bundle import (
    ReadResult,
    competing_claim_topics,
    load_strict,
    project_okf,
    read_memory,
    render_canonical,
)
# Import PRIVATE helpers from memforge.bundle_links. These imports are
# load-bearing: they must change together with that module. If that module
# is refactored, update the import list here to match.
from memforge.bundle_links import (
    _LINK_RE,
    _IMAGE_RE,
    _WIKILINK_RE,
    _REF_DEF_RE,
    _compute_masks,
    _is_masked,
    _clean_target,
    _resolve_to_abs,
    _is_mem_uri,
    _find_all_ref_spans,
    _norm_label,
)
from memforge.bundle_linkcheck import _wikilink_matches, check_links
from memforge.bundle_okf import check_okf, iter_live_files
from memforge.bundle_view import memory_view, uid_resolver
from memforge.cli._config import TIER_ORDER, tier_rank
from memforge.cli._concurrency_audit import _is_valid_slug, label_audit
from memforge.cli.dlp_scan import (_DeepScanFailed, _detect_secrets_in, _scan_decoded, check_sensitivity_mismatch)
from memforge._programs import ProgramInFolder, find_program_outside
import tempfile
from memforge.discovery import (
    LinkReadRefused,
    create_new_inside,
    read_bytes_no_follow,
    walk_memory_files,
)
from memforge.bundle_index import IndexEntry, build_indexes
from memforge.paths import default_memory_paths

TIERS = ("public", "internal")
WITHHELD = "[withheld]"
COPIED_KEYS = (
    "type",
    "title",
    "description",
    "tags",
    "status",
    "stale_after",
    "superseded_by",
    "x-memforge-uid",
    "x-memforge-tier",
)
MAX_MEMORY_BYTES = 1048576
MAX_BRACKETS = 4000
# files per detect-secrets call, so a large store stays under the argument-length limit and the per-call timeout
DEEP_SCAN_CHUNK = 200

# Name of the file written into every scan chunk that the scanner must flag. It is not a numbered memory name.
DEEP_CANARY_NAME = "canary.md"


def _deep_canary_text() -> str:
    """Text the deep layer must flag. Assembled from parts so this source holds no secret-shaped literal."""
    return (
        "aws_access_key_id = " + "AKIA" + "QA7E2ETESTKEY" + "Z4XW" + "\n"
        + "-----BEGIN RSA " + "PRIVATE KEY-----\n"
    )


# Uid-form tokens are matched case-insensitively, so the pattern is applied
# to casefolded text. See SPEC.md "Export operation", redaction rules.
UID_FORM = re.compile(r"mem-\d{4}-\d{2}-\d{2}-[a-z0-9]+(?:-[a-z0-9]+)*")


# What `str(error)` says for a code that has no counts and needs more than its name.
_MESSAGES = {
    "label_audit_unavailable": (
        "the commit history of this store could not be read in full (a shallow clone, "
        "or git is missing or failing), so a lowered label cannot be ruled out; "
        "fetch the full history or fix git, then export again"
    ),
}


class ExportError(Exception):
    """Raised when the export must fail; carries a code and reason counts."""

    def __init__(self, code, counts=None):
        super().__init__(code)
        self.code = code
        self.counts = dict(counts) if counts else {}

    def __str__(self):
        if not self.counts:
            return _MESSAGES.get(self.code, self.code)
        pairs = " ".join(f"{key}={self.counts[key]}" for key in sorted(self.counts))
        return f"{self.code} {pairs}"


@dataclass(frozen=True)
class ExportResult:
    """Outcome of an export; counts never name individual memories."""

    total: int
    included: int
    left_out: dict[str, int]
    left_out_items: tuple[tuple[str, str], ...]
    written: int


@dataclass(frozen=True)
class Names:
    """Casefolded name sets used by the redactor (built by the caller)."""

    included_uids: frozenset[str] = field(default_factory=frozenset)
    excluded_uids: frozenset[str] = field(default_factory=frozenset)
    included_names: frozenset[str] = field(default_factory=frozenset)
    excluded_names: frozenset[str] = field(default_factory=frozenset)


def multi_part(name: str) -> bool:
    """True when the casefolded name splits into 2+ non-empty parts.

    One-word names are never matched by the redactor. See SPEC.md
    "Export operation".
    """
    parts = [p for p in re.split(r"[\W_]+", name.casefold()) if p]
    return len(parts) >= 2


# --- decoding with an offset map -------------------------------------------
# The redactor matches on casefolded text, but must report spans in the
# original text. Percent-encoding and HTML entities can hide uid-form tokens
# or excluded names from a plain scan, so the text is decoded first while
# tracking, for every decoded character, the original (start, end) span it
# came from. An invalid byte decodes to a replacement character that spans
# the whole byte run, so it can never shield neighbouring text.


def _apply_replacements(text, spans, replacements):
    """Apply sorted, non-overlapping (start, end, replacement) triples.

    Every output character of one replacement maps to the whole original
    span covered by the replaced text; untouched characters keep their span.
    """
    out = []
    out_spans = []
    pos = 0
    for start, end, repl in replacements:
        for i in range(pos, start):
            out.append(text[i])
            out_spans.append(spans[i])
        lo = spans[start][0]
        hi = spans[end - 1][1]
        for ch in repl:
            out.append(ch)
            out_spans.append((lo, hi))
        pos = end
    for i in range(pos, len(text)):
        out.append(text[i])
        out_spans.append(spans[i])
    return "".join(out), out_spans


_PERCENT_TOKEN = re.compile(r"%[0-9a-fA-F]{2}")
_ENTITY = re.compile(r"&(?:#[0-9]{1,8}|#[xX][0-9a-fA-F]{1,8}|[A-Za-z][A-Za-z0-9]{1,31});?")


def _percent_replacements(text, spans):
    """Runs of consecutive %XX tokens become characters or decoded runs."""
    tokens = [(m.start(), m.end()) for m in _PERCENT_TOKEN.finditer(text)]
    if not tokens:
        return None

    def handle_run(run, reps):
        # Within one run, each byte < 0x80 becomes its own character with
        # the span of its token; each maximal subrun of bytes >= 0x80 is
        # decoded together so one invalid byte cannot break out of the run.
        bytes_ = [int(text[s + 1 : e], 16) for s, e in run]
        i = 0
        while i < len(run):
            if bytes_[i] < 0x80:
                s, e = run[i]
                reps.append((s, e, chr(bytes_[i])))
                i += 1
                continue
            j = i
            while j < len(run) and bytes_[j] >= 0x80:
                j += 1
            s, _ = run[i]
            _, e = run[j - 1]
            decoded = bytes(bytes_[i:j]).decode("utf-8", errors="replace")
            reps.append((s, e, decoded))
            i = j

    replacements = []
    run = [tokens[0]]
    for tok in tokens[1:]:
        if tok[0] == run[-1][1]:
            run.append(tok)
        else:
            handle_run(run, replacements)
            run = [tok]
    handle_run(run, replacements)
    return replacements


def _entity_replacements(text, spans):
    """Each HTML entity that unescapes to something different is decoded."""
    replacements = []
    for m in _ENTITY.finditer(text):
        repl = html.unescape(m.group(0))
        if repl != m.group(0):
            replacements.append((m.start(), m.end(), repl))
    return replacements or None


def _casefold_replacements(text, spans):
    """Casefold char by char; a multi-char casefold keeps the char's span."""
    replacements = []
    for i, ch in enumerate(text):
        cf = ch.casefold()
        if cf != ch:
            replacements.append((i, i + 1, cf))
    return replacements or None


def _decode_with_map(text):
    """Return (casefolded text, per-char original (start, end) spans).

    Decodes percent-encoding and HTML entities, then casefolds, composing
    the offset maps. Repeats up to 3 rounds until a round changes nothing,
    so text hidden behind one layer of encoding is still decoded.
    """
    spans = [(i, i + 1) for i in range(len(text))]
    for _ in range(3):
        changed = False
        for finder in (_percent_replacements, _entity_replacements, _casefold_replacements):
            reps = finder(text, spans)
            if reps:
                text, spans = _apply_replacements(text, spans, reps)
                changed = True
        if not changed:
            break
    return text, spans


# --- leak detection --------------------------------------------------------


@functools.lru_cache(maxsize=32)
def _name_pattern(names_set):
    """Boundary-matching pattern for a set of casefolded names, or None.

    Names are matched with word boundaries: not preceded and not followed
    by an alphanumeric character (underscore does not count as a break).
    Longest names first so the alternation is not truncated by a prefix.
    """
    parts = sorted((n for n in names_set if n), key=len, reverse=True)
    if not parts:
        return None
    pattern = "|".join(re.escape(n) for n in parts)
    return re.compile(r"(?<![^\W_])(?:" + pattern + r")(?![^\W_])")


def _leak_spans(decoded, names):
    """Spans in decoded coordinates that must be withheld.

    Keep zones are uid-form tokens of included memories and boundary
    matches of included names. Leaks are uid-form tokens not belonging to
    an included memory, boundary matches of excluded names, and substring
    matches of excluded uids that do not fit the uid form. A leak fully
    inside a keep zone is dropped. See SPEC.md "Export operation".
    """
    keep = []
    leaks = []
    for m in UID_FORM.finditer(decoded):
        token = m.group(0)
        if token in names.included_uids:
            keep.append((m.start(), m.end()))
        else:
            leaks.append((m.start(), m.end()))
    included = _name_pattern(names.included_names)
    if included is not None:
        for m in included.finditer(decoded):
            keep.append((m.start(), m.end()))
    excluded = _name_pattern(names.excluded_names)
    if excluded is not None:
        for m in excluded.finditer(decoded):
            leaks.append((m.start(), m.end()))
    for uid in names.excluded_uids:
        # A uid outside the standard form is never caught by the token
        # rule above, so it is searched for as a plain substring; very
        # short strings would match too widely to be safe.
        if len(uid) < 3 or UID_FORM.fullmatch(uid):
            continue
        start = 0
        while True:
            idx = decoded.find(uid, start)
            if idx < 0:
                break
            leaks.append((idx, idx + len(uid)))
            start = idx + 1
    if not keep:
        return leaks
    keep.sort(key=lambda x: x[0])
    starts = [ks for ks, _ke in keep]
    best = []
    cur = -1
    for _, ke in keep:
        if ke > cur:
            cur = ke
        best.append(cur)
    out = []
    for s, e in leaks:
        i = bisect.bisect_right(starts, s) - 1
        if i < 0 or best[i] < e:
            out.append((s, e))
    return out


def redact(text: str, names: Names) -> str:
    """Replace every leak span in text by WITHHELD; return the new text.

    Leaks are found on decoded casefolded text, mapped back to original
    offsets, overlapping ranges merged, then replaced right to left.
    See SPEC.md "Export operation".
    """
    decoded, spans = _decode_with_map(text)
    leak_spans = _leak_spans(decoded, names)
    if not leak_spans:
        return text
    ranges = []
    for start, end in leak_spans:
        orig_start = min(spans[i][0] for i in range(start, end))
        orig_end = max(spans[i][1] for i in range(start, end))
        ranges.append((orig_start, orig_end))
    ranges.sort()
    merged = []
    for start, end in ranges:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    pieces = []
    pos = 0
    for start, end in merged:
        pieces.append(text[pos:start])
        pieces.append(WITHHELD)
        pos = end
    pieces.append(text[pos:])
    return "".join(pieces)


def find_leaks(text: str, names: Names) -> int:
    """Count leak spans left in text; the independent literal leak check.

    Runs the same detection as the redactor but reports instead of
    rewriting, so it can verify the bytes actually written.
    See SPEC.md "Export operation".
    """
    decoded, _spans = _decode_with_map(text)
    return len(_leak_spans(decoded, names))


# --- candidate classification ----------------------------------------------
# Everything that can leave a memory out of the bundle is decided here, in
# one fixed order, so the caller only sees candidates that are either fully
# accepted or carry a single, explainable reason code.

LIVE_STATUSES = ("active", "proposed", "gated")
DEPRECATED_STATUSES = ("superseded", "dropped")
MEMORY_TYPES = ("user", "feedback", "project", "reference")


@dataclass
class Candidate:
    """One memory file under consideration for export."""

    relpath: str  # POSIX path under the source folder
    reason: str | None = None  # first left-out reason code, None while still included
    text: str = ""  # exact decoded text (not newline-normalized)
    fm: dict | None = None
    body: str = ""
    result: ReadResult | None = None


def split_frontmatter(text: str):
    """Return (fm, body) or None.

    The split works on an LF-normalized copy so CRLF files (a Windows
    checkout, an editor) still parse; the exact original text is never
    handed back. Anything that cannot be proven well-formed is rejected,
    because a memory whose frontmatter cannot be parsed cannot be proven
    safe to include.
    """
    if not text.startswith((frontmatter._OPEN, "---\r\n")):
        return None
    lf = text.replace("\r\n", "\n").replace("\r", "\n")
    close = frontmatter._close_fence_index(lf)
    if close < 0:
        return None
    block = lf[len(frontmatter._OPEN) : close]
    try:
        fm = frontmatter._stringify_dates(load_strict(block))
    except Exception:
        return None
    if not isinstance(fm, dict) or not fm:
        return None
    nl = lf.find("\n", close + 1)
    body = "" if nl < 0 else lf[nl + 1 :]
    return fm, body


def _dlp_clean(text: str, relpath: str) -> bool:
    """True when the decoded text passes the content scan.

    Any scanned note, a blocker or major content finding, or a mismatch
    between the declared and scanned sensitivity leaves the memory out.
    This check is unconditional: no configuration may weaken what leaves
    the machine.
    """
    path = Path(relpath)
    _notes, findings = _scan_decoded(text, path)
    if _notes:
        return False
    if any(f.severity in ("BLOCKER", "MAJOR") for f in findings):
        return False
    return check_sensitivity_mismatch(text, path, findings) is None


def deep_dlp_program(source: Path) -> str:
    """Absolute path of the detect-secrets program the deep DLP layer runs.

    A public export runs the same deep scan as memory-dlp-scan and
    does not go ahead without it. Raises ExportError("deep_dlp_unavailable")
    when the program is not installed (the dlp extra) and
    ExportError("deep_dlp_refused") when it lies inside the store.
    """
    try:
        program = find_program_outside("detect-secrets", source)
    except ProgramInFolder:
        raise ExportError("deep_dlp_refused") from None
    if program is None:
        raise ExportError("deep_dlp_unavailable")
    return program


def deep_dlp_flagged(program: str, items: list[tuple[str, str]]) -> set[str]:
    """Keys of the (key, text) items the detect-secrets layer flags.

    Each text is written as UTF-8 to a numbered file in a private temporary
    folder and scanned in chunks of DEEP_SCAN_CHUNK files by the same
    routine memory-dlp-scan uses. Every chunk
    also holds a canary file the scanner must report: a scan that reports
    nothing for it did not run, and raises ExportError("deep_dlp_failed").
    So does a scan that fails, and a finding that names a file this call did
    not ask for: a layer that did not run is never taken as a pass.

    The canary proves the scanner ran on this folder in this call. detect-secrets
    lists only files with findings, so a clean file leaves no per-file proof; the
    failure the canary guards against (a folder the scanner skips) hides every
    file of the call alike, canary included.
    """
    if not items:
        return set()
    by_name: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="memforge-dlp-") as tmp:
        for n, (key, text) in enumerate(items):
            name = f"{n:06d}.md"
            path = os.path.join(tmp, name)
            with open(path, "wb") as handle:
                handle.write(text.encode("utf-8"))
            by_name[name] = key
        with open(os.path.join(tmp, DEEP_CANARY_NAME), "wb") as handle:
            handle.write(_deep_canary_text().encode("utf-8"))
        folder = Path(tmp)
        names = sorted(by_name.keys())
        flagged: set[str] = set()
        for start in range(0, len(names), DEEP_SCAN_CHUNK):
            chunk = [Path(n) for n in names[start:start + DEEP_SCAN_CHUNK]]
            chunk.append(Path(DEEP_CANARY_NAME))
            asked = set(chunk)
            try:
                findings = _detect_secrets_in(program, folder, chunk)
            except _DeepScanFailed:
                raise ExportError("deep_dlp_failed") from None
            reported: set[Path] = set()
            for finding in findings:
                if finding.file not in asked:
                    raise ExportError("deep_dlp_failed")
                reported.add(finding.file)
            if Path(DEEP_CANARY_NAME) not in reported:
                raise ExportError("deep_dlp_failed")
            for rel in reported:
                if rel.name != DEEP_CANARY_NAME:
                    flagged.add(by_name[rel.name])
        return flagged


def deep_dlp_written(program: str, root) -> int:
    """Number of files under `root` the deep DLP layer flags, read back from disk.

    The bytes on disk are what leaves the machine, so they are read again
    here and not taken from the plan. A file that cannot be read, is not
    UTF-8, or a folder walk that skips an entry raises
    ExportError(\"deep_dlp_failed\"): a layer that did not see a file is never a pass.
    """
    root = Path(root)
    pairs, skipped = _walk_bundle(root)
    if skipped:
        raise ExportError("deep_dlp_failed")
    items: list[tuple[str, str]] = []
    for rel, abspath in pairs:
        try:
            data = read_bytes_no_follow(abspath, root=root)
            items.append((rel, data.decode("utf-8")))
        except (OSError, LinkReadRefused, UnicodeDecodeError):
            raise ExportError("deep_dlp_failed") from None
    return len(deep_dlp_flagged(program, items))


def _raw(fm: dict, key: str):
    """Value of a key in 1.0 or prefixed form, or None when absent."""
    if key in fm:
        return fm[key]
    return fm.get(f"x-memforge-{key}")


def _identify(cand: Candidate, data: bytes, uid_map: dict) -> None:
    """Best-effort: fill identity fields when frontmatter can be parsed.

    Never raises. The caller must have set cand.relpath already.
    """
    text = data[:MAX_MEMORY_BYTES].decode("utf-8", errors="replace")
    split = split_frontmatter(text)
    if split is not None:
        cand.fm = split[0]
        try:
            cand.result = read_memory(
                dict(split[0]), uid_resolver(uid_map, cand.relpath)
            )
        except Exception:
            pass


def load_candidate(source: Path, relpath: str, uid_map: dict, tier: str) -> Candidate:
    """Read one memory file and classify it, stopping at the first defect.

    Checks run in a fixed order so each left-out memory has one clear
    reason. Identity fields (fm, result) are filled whenever the
    frontmatter can be parsed, even for a memory that is left out.
    """
    cand = Candidate(relpath=relpath)
    path = source / relpath
    try:
        data = read_bytes_no_follow(path, limit=MAX_MEMORY_BYTES + 1, root=source)
    except (OSError, LinkReadRefused):
        cand.reason = "unreadable"
        return cand
    if len(data) > MAX_MEMORY_BYTES:
        cand.reason = "too_large"
        _identify(cand, data, uid_map)
        return cand
    try:
        cand.text = data.decode("utf-8")
    except UnicodeDecodeError:
        cand.reason = "invalid_utf8"
        _identify(cand, data, uid_map)
        return cand
    if cand.text.count("[") > MAX_BRACKETS:
        cand.reason = "too_complex"
        _identify(cand, data, uid_map)
        return cand
    split = split_frontmatter(cand.text)
    if split is None:
        cand.reason = "bad_frontmatter"
        return cand
    cand.fm, cand.body = split
    try:
        cand.result = read_memory(dict(cand.fm), uid_resolver(uid_map, relpath))
    except Exception:
        cand.reason = "bad_frontmatter"
        return cand
    fm = cand.fm
    name = _raw(fm, "name")
    description = _raw(fm, "description")
    type_ = _raw(fm, "type")
    if (
        not isinstance(name, str)
        or not name
        or not isinstance(description, str)
        or not description
        or not isinstance(type_, str)
    ):
        cand.reason = "missing_required"
        return cand
    if type_ not in MEMORY_TYPES:
        cand.reason = "bad_type"
        return cand
    if cand.result.unreadable:
        cand.reason = "access_conflict"
        return cand
    for key in ("access", "x-memforge-access"):
        if key in fm and fm[key] not in ("public", "internal"):
            cand.reason = "access_label"
            return cand
    for key in ("sensitivity", "x-memforge-sensitivity"):
        if key in fm and (not isinstance(fm[key], str) or fm[key] not in TIER_ORDER):
            cand.reason = "bad_sensitivity"
            return cand
    if tier_rank(cand.result.sensitivity) > tier_rank(tier):
        cand.reason = "over_tier"
        return cand
    if cand.result.values.get("status", "active") not in LIVE_STATUSES + DEPRECATED_STATUSES:
        cand.reason = "status_not_exportable"
        return cand
    if not _dlp_clean(cand.text, relpath):
        cand.reason = "dlp"
    return cand


def memory_group_keys(c: Candidate) -> tuple[str | None, tuple[str, ...]]:
    """Decision topic and alias slugs of one candidate, if it was read.

    Grouping runs on what the memory declares about itself; anything
    missing or malformed simply means the memory belongs to no group.
    """
    if c.result is None:
        return None, ()
    values = c.result.values
    topic = values.get("decision_topic")
    if not isinstance(topic, str) or not topic:
        topic = None
    aliases = values.get("topic_aliases")
    if isinstance(aliases, list):
        alias_tuple = tuple(a for a in aliases if isinstance(a, str))
    else:
        alias_tuple = ()
    return topic, alias_tuple


def apply_group_closure(cands: list[Candidate]) -> None:
    """Mark whole merged topic groups left out when one live member is.

    Topics may only merge through mutual aliases between their unique
    active anchors, mirroring the bundle's competing-topic rule; this
    keeps a stale alias pair from silently tying unrelated memories
    together. A merged group with an already left-out live member is
    inconsistent, so every member without a reason is left out too.
    """
    members: dict[str, list[Candidate]] = {}
    for c in cands:
        if c.result is None:
            continue
        topic, _aliases = memory_group_keys(c)
        if topic is not None:
            members.setdefault(topic, []).append(c)
    anchors: dict[str, Candidate] = {}
    for topic, group in members.items():
        active = [c for c in group if c.result.values.get("status", "active") == "active"]
        if len(active) == 1:
            anchors[topic] = active[0]

    parent: dict[str, str] = {}

    def find(t: str) -> str:
        while parent.setdefault(t, t) != t:
            parent[t] = parent[parent[t]]
            t = parent[t]
        return t

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for a, anchor_a in anchors.items():
        _t, aliases = memory_group_keys(anchor_a)
        for b in aliases:
            if b == a or b not in anchors or not _is_valid_slug(b):
                continue
            _t2, aliases_b = memory_group_keys(anchors[b])
            if a in aliases_b and _is_valid_slug(a):
                union(a, b)

    groups: dict[str, list[str]] = {}
    for topic in members:
        groups.setdefault(find(topic), []).append(topic)
    for topics in groups.values():
        # The rule covers every merged group, a single-topic one included:
        # one live member with a reason makes the whole group inconsistent.
        group = [c for t in topics for c in members[t]]
        failed = any(
            c.result.values.get("status", "active") in LIVE_STATUSES and c.reason is not None
            for c in group
        )
        if failed:
            for c in group:
                if c.reason is None:
                    c.reason = "group"


def multi_part_names(c: Candidate, include_group: bool) -> frozenset[str]:
    """Casefolded multi-part names of one candidate for the redactor.

    The file stem always counts; the topic and its aliases only count for
    included memories, because a left-out memory's topic must never widen
    what the included text is searched for.
    """
    stem = posixpath.basename(c.relpath)
    if stem.endswith(".md"):
        stem = stem[: -len(".md")]
    raw = [stem]
    if include_group:
        topic, aliases = memory_group_keys(c)
        if topic is not None:
            raw.append(topic)
            raw.extend(aliases)
    return frozenset(n.casefold() for n in raw if multi_part(n.casefold()))


def build_names(cands: list[Candidate]) -> Names:
    """Casefolded uid and name sets the redactor runs with.

    Included names are protected; everything an excluded memory could be
    called is matched and withheld, minus anything also named by an
    included memory, so shared words never punch holes in the output.
    """
    included_uids: set[str] = set()
    excluded_uids: set[str] = set()
    included_names: set[str] = set()
    excluded_names: set[str] = set()
    for c in cands:
        if c.result is None:
            if c.reason is not None:
                excluded_names |= multi_part_names(c, False)
            continue
        # The uid only feeds the uid sets; a candidate whose uid is missing
        # or malformed still contributes its stem and topic names, because
        # the redactor must match every name the memory could be called.
        if c.reason is None:
            included_names |= multi_part_names(c, True)
        else:
            excluded_names |= multi_part_names(c, True)
        uid = c.result.values.get("uid")
        if not isinstance(uid, str) or not uid:
            continue
        uid = uid.casefold()
        if c.reason is None:
            included_uids.add(uid)
        else:
            excluded_uids.add(uid)
    excluded_uids -= included_uids
    excluded_names -= included_names
    return Names(
        included_uids=frozenset(included_uids),
        excluded_uids=frozenset(excluded_uids),
        included_names=frozenset(included_names),
        excluded_names=frozenset(excluded_names),
    )


# --- body link conversion ---------------------------------------------------
# A link to anything that is not exported would dangle in the bundle or,
# worse, name a withheld memory by its path or uid, so every link that does
# not stay valid inside the export is turned into plain text. The masks and
# the single-pass operation collection mirror the bundle link converter; the
# only change of meaning is the decision predicate, which asks "does this
# link still resolve inside the export" instead of "does it resolve into
# the archive".

# Scheme check for the link decision; a scheme other than mem: means the
# target points outside the folder, which the reader follows as written.
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _link_decision(
    raw_target: str,
    relpath: str,
    included_paths: frozenset[str] | set[str],
    uid_to_path: dict[str, str],
) -> str:
    """Classify one raw link target as "leave", "keep" or "convert".

    "leave" keeps the link as written (external targets, fragments);
    "keep" keeps a link that provably resolves inside the export;
    "convert" turns the link into plain text. Everything not provably
    included converts, so the check fails closed.
    """
    target = raw_target.strip()
    # A whitespace-only target has no first token to split out, so it can
    # never resolve inside the export and must convert before the split.
    if not target:
        return "convert"
    if target.startswith("<"):
        close = target.find(">")
        if close == -1:
            return "convert"
        target = target[1:close]
    else:
        target = target.split(None, 1)[0]
    if not target:
        return "convert"

    uid = _is_mem_uri(target)
    if uid is not None:
        return "keep" if uid in uid_to_path else "convert"
    m = _URL_SCHEME_RE.match(target)
    if m is not None:
        scheme = m.group(0)[:-1].casefold()
        return "leave" if scheme in ("http", "https", "mailto") else "convert"
    if target.startswith("#"):
        return "leave"

    target = target.split("#", 1)[0]
    target = target.split("?", 1)[0]
    target = urllib.parse.unquote(target)
    if "\\" in target:
        return "convert"
    if target.startswith("/"):
        candidate = posixpath.normpath(target[1:])
    else:
        candidate = _resolve_to_abs(relpath, target)
    if candidate is None or candidate == "." or candidate.startswith(".."):
        return "convert"
    return "keep" if candidate in included_paths else "convert"


def convert_links(
    body: str,
    relpath: str,
    files: frozenset[str] | set[str],
    included_paths: frozenset[str] | set[str],
    uid_to_path: dict[str, str],
) -> str:
    """Rewrite the links of a memory body that do not stay valid in the export.

    A link to anything that is not exported would dangle or name a withheld
    memory, so every image, inline link, mem: link, wikilink and reference
    whose target is not provably included becomes plain text; converted
    reference definitions are always removed, because the definition line
    itself names the withheld target. The body is passed without its
    frontmatter.
    """
    if not body:
        return body

    masks = _compute_masks(body)

    # Reference definitions whose target must be converted. Definitions
    # that stay (decision "keep" or "leave") are never touched and their
    # uses stay as written.
    conv_defs: dict[str, tuple[int, int, str]] = {}
    for m in _REF_DEF_RE.finditer(body):
        def_start = m.start()
        if _is_masked(def_start, masks):
            continue
        if (
            _link_decision(m.group(2), relpath, included_paths, uid_to_path)
            != "convert"
        ):
            continue
        ref_name = _norm_label(m.group(1))
        def_end = m.end()
        # Include the newline after the definition line.
        if def_end < len(body) and body[def_end] == "\n":
            def_end += 1
        conv_defs[ref_name] = (def_start, def_end, m.group())

    # One left-to-right pass collects all (start, end, replacement)
    # operations; they are applied right to left so earlier positions
    # stay valid.
    ops: list[tuple[int, int, str]] = []

    # Images: ![alt](target) -> alt text.
    for m in _IMAGE_RE.finditer(body):
        start = m.start()
        if _is_masked(start, masks):
            continue
        if _link_decision(m.group(2), relpath, included_paths, uid_to_path) == "convert":
            ops.append((start, m.end(), m.group(1)))

    # Inline links: [label](target) -> label; mem:<uid> links follow the
    # same rule keyed on the uid instead of a path.
    for m in _LINK_RE.finditer(body):
        start = m.start()
        if _is_masked(start, masks):
            continue
        decision = _link_decision(m.group(2), relpath, included_paths, uid_to_path)
        if decision == "convert":
            ops.append((start, m.end(), m.group(1)))

    # Wikilinks: [[token]], [[token|display]], [[token#anchor]]. A kept
    # wikilink is left exactly as written.
    for m in _WIKILINK_RE.finditer(body):
        start = m.start()
        if _is_masked(start, masks):
            continue
        token = m.group(1).strip().split("#", 1)[0].strip()
        matches = _wikilink_matches(token, files)
        if len(matches) == 1 and matches[0] in included_paths:
            continue
        display = m.group(2)
        ops.append((start, m.end(), display if display is not None else token))

    full_refs, collapsed_refs, shortcut_refs = _find_all_ref_spans(body)

    # Reference images: ![alt][r], ![alt][], ![alt] -> alt text.
    for start, end, label, raw_ref in full_refs:
        if _is_masked(start, masks) or body[start] != "!":
            continue
        if _norm_label(raw_ref) in conv_defs:
            ops.append((start, end, label))
    for start, end, label, _raw_ref in collapsed_refs:
        if _is_masked(start, masks) or body[start] != "!":
            continue
        if _norm_label(label) in conv_defs:
            ops.append((start, end, label))
    for start, end, label in shortcut_refs:
        if _is_masked(start, masks) or body[start] != "!":
            continue
        if _norm_label(label) in conv_defs:
            ops.append((start, end, label))

    # Reference links: [label][r], [label][], [r] -> label.
    for start, end, label, raw_ref in full_refs:
        if _is_masked(start, masks) or body[start] == "!":
            continue  # already handled above
        if _norm_label(raw_ref) in conv_defs:
            ops.append((start, end, label))
    for start, end, label, _raw_ref in collapsed_refs:
        if _is_masked(start, masks) or body[start] == "!":
            continue  # already handled above
        if _norm_label(label) in conv_defs:
            ops.append((start, end, label))
    for start, end, label in shortcut_refs:
        if _is_masked(start, masks) or body[start] == "!":
            continue  # already handled above
        if _norm_label(label) in conv_defs:
            ops.append((start, end, label))

    # A converted definition line is always removed: the line itself names
    # the withheld target, so it must not survive even when no use of it
    # was converted or when every use sits inside code.
    for def_start, def_end, _orig in conv_defs.values():
        ops.append((def_start, def_end, ""))

    result = body
    for start, end, replacement in sorted(ops, key=lambda x: -x[0]):
        result = result[:start] + replacement + result[end:]
    return result


# --- export bundle verification ---------------------------------------------


def _walk_bundle(root):
    """Sorted (relpath, abspath) pairs of readable .md files, and skip count.

    Dot-prefixed names, symlinks (files and directories) and files without
    the .md suffix count as skipped output files and are never read; their
    presence alone is a defect of the written bundle.
    """
    pairs: list[tuple[str, Path]] = []
    skipped = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in sorted(dirnames):
            abspath = os.path.join(dirpath, name)
            if name.startswith(".") or os.path.islink(abspath):
                skipped += 1
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".") and not os.path.islink(os.path.join(dirpath, d))
        )
        for name in sorted(filenames):
            abspath = os.path.join(dirpath, name)
            if name.startswith(".") or os.path.islink(abspath) or not name.endswith(".md"):
                skipped += 1
                continue
            rel = os.path.relpath(abspath, root).replace(os.sep, "/")
            pairs.append((rel, Path(os.path.join(dirpath, name))))
    return pairs, skipped


def verify_export_tree(root) -> dict[str, int]:
    """Verify a written export bundle on its own; return {} or {code: count}.

    The bundle is checked without any reference to the folder the export
    came from, so this runs on a bundle alone. Every rule that fails adds
    a count under its code; counts are numbers of files or tokens, never
    names. See SPEC.md "Export operation".
    """
    counts: dict[str, int] = {}

    def bump(code, n=1):
        counts[code] = counts.get(code, 0) + n

    root = Path(root)
    pairs, skipped = _walk_bundle(root)
    if skipped:
        bump("output_files", skipped)

    uids: set[str] = set()
    texts: list[str] = []
    root_ok = False
    for rel, abspath in pairs:
        try:
            data = read_bytes_no_follow(abspath, root=root)
        except OSError:
            bump("output_files")
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            bump("output_utf8")
            continue
        texts.append(text)
        if not _dlp_clean(text, rel):
            bump("output_dlp")
        if os.path.basename(rel).casefold() != "index.md":
            split = split_frontmatter(text)
            if split is not None and all(key in COPIED_KEYS for key in split[0]):
                uid = split[0].get("x-memforge-uid")
                if isinstance(uid, str) and uid:
                    uids.add(uid.casefold())
            else:
                bump("output_keys")
        elif rel == "index.md":
            split = split_frontmatter(text)
            if split is not None:
                fm = split[0]
                if fm.get("x-memforge-scope") == "export" and "okf_version" in fm:
                    root_ok = True
    if not root_ok:
        bump("output_scope")

    # Every uid-form token anywhere in the bundle must name a memory the
    # bundle actually carries; anything else names a withheld memory.
    for text in texts:
        decoded, _spans = _decode_with_map(text)
        for m in UID_FORM.finditer(decoded):
            if m.group(0) not in uids:
                bump("output_uid")

    try:
        bump("output_okf", len(check_okf(root)))
    except Exception:
        bump("output_okf")
    try:
        bump("output_links", len(check_links(root)))
    except Exception:
        bump("output_links")
    # Only defect codes with a count are reported; a clean bundle returns
    # {} so callers need not filter zero entries.
    return {k: v for k, v in counts.items() if v}


# --- orchestration ----------------------------------------------------------
# The export operation ties the pieces above together. See SPEC.md
# "Export operation".

ROOT_INDEX = (
    '---\n'
    'okf_version: "0.3"\n'
    'title: "MemForge export"\n'
    'description: "A filtered export of a MemForge store."\n'
    'x-memforge-scope: export\n'
    '---\n'
)


def _real(path) -> str:
    """Casefolded-normalized real path used for all containment checks."""
    return os.path.normcase(os.path.realpath(path))


def _inside(child: str, parent: str) -> bool:
    """True when child equals parent or lies below it.

    Both arguments must already be normcased real paths. An unmatched
    drive or relative mix raises ValueError in commonpath and counts as
    not inside.
    """
    if child == parent:
        return True
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:
        return False


def check_destination(source: Path, dest: Path, into_git: bool) -> None:
    """Refuse a destination that could damage the store or leak into git.

    Every refusal raises before anything is read or written; the checks
    are structural (symlink, emptiness, containment) so no memory is
    needed to run them. See SPEC.md "Export operation".
    """
    isjunction = getattr(os.path, "isjunction", None)
    if os.path.islink(dest) or (isjunction is not None and isjunction(dest)):
        raise ExportError("dest_is_link")
    if os.path.lexists(dest):
        if not os.path.isdir(dest):
            raise ExportError("dest_not_directory")
        try:
            empty = not os.listdir(dest)
        except OSError:
            raise ExportError("dest_not_directory") from None
        if not empty:
            raise ExportError("dest_not_empty")
        anchor = dest
    else:
        anchor = Path(os.path.dirname(os.path.abspath(dest)))
        if not os.path.isdir(anchor):
            raise ExportError("dest_parent_missing")

    real_dest = _real(dest)
    if _inside(real_dest, _real(source)):
        raise ExportError("dest_inside_store")
    try:
        defaults = default_memory_paths()
    except Exception:
        defaults = []
    for entry in defaults:
        if _inside(real_dest, _real(entry)):
            raise ExportError("dest_inside_store")
    # A folder that holds the store's own data (a .memforge folder plus a
    # MEMORY.md or a config) is a store root even without a matching
    # parent chain; a bare .memforge data folder, as in a home folder,
    # does not make its parent a store.
    for a in _ancestors(real_dest):
        if os.path.isdir(os.path.join(a, ".memforge")) and (
            os.path.isfile(os.path.join(a, "MEMORY.md"))
            or os.path.isfile(os.path.join(a, ".memforge", "config.yaml"))
        ):
            raise ExportError("dest_inside_store")
    if not into_git and repository_top(anchor) is not None:
        raise ExportError("dest_in_git_tree")


def _ancestors(real: str):
    """The path itself and every ancestor folder, normcased real paths."""
    out = []
    cur = real
    while True:
        out.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            return out
        cur = parent


def list_candidates(source: Path) -> list[str]:
    """Sorted POSIX relpaths of walkable memory files outside dot folders.

    Any relpath with a dot-prefixed component is dropped: nothing inside
    a hidden folder is ever exported, and the walk result is filtered
    rather than trusted to have done it.
    """
    rels = []
    for path in walk_memory_files(source):
        rel = os.path.relpath(path, source).replace(os.sep, "/")
        if any(part.startswith(".") for part in rel.split("/")):
            continue
        rels.append(rel)
    return sorted(rels)


def _build_uid_map(source: Path, rels: list[str]) -> dict[str, str]:
    """Map each memory relpath to its uid, reading only files already listed.

    A file that cannot be read, is too large, has bad UTF-8, has no
    frontmatter, or carries no uid is simply left out of the map.
    """
    uids: dict[str, str] = {}
    for rel in rels:
        try:
            data = read_bytes_no_follow(source / rel, limit=MAX_MEMORY_BYTES + 1, root=source)
        except (OSError, LinkReadRefused):
            continue
        if len(data) > MAX_MEMORY_BYTES:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        split = split_frontmatter(text)
        if split is None:
            continue
        fm, _body = split
        uid = memory_view(fm).fm.get("uid")
        if isinstance(uid, str) and uid:
            uids[rel] = uid
    return uids


def classify_all(source: Path, rels: list[str], tier: str) -> list[Candidate]:
    """Load every candidate and apply the unconditional exclusion rules.

    The reserved names and the casefold-equality collision rule override
    any earlier reason, because they depend on the whole file list rather
    than on one file. A memory that survives every rule is then projected
    once; a stale-after that will not project leaves it out. A memory with an
    open Tier 2 label finding is left out as `label_lowered`, and a store whose
    history cannot be judged raises `label_audit_unavailable`. See
    SPEC.md "Export operation".
    """
    uid_map = _build_uid_map(source, rels)
    cands = [load_candidate(source, rel, uid_map, tier) for rel in rels]
    for c in cands:
        if posixpath.basename(c.relpath).casefold() in ("index.md", "log.md"):
            c.reason = "reserved_name"
    by_fold: dict[str, list[Candidate]] = {}
    for c in cands:
        by_fold.setdefault(c.relpath.casefold(), []).append(c)
    for group in by_fold.values():
        if len(group) >= 2:
            for c in group:
                c.reason = "case_collision"
    for c in cands:
        if c.reason is not None or c.result is None:
            continue
        try:
            project_okf(c.result, superseded_by_path=None, competing_claim=False)
        except ValueError:
            c.reason = "bad_stale_after"
    # A memory whose label a commit lowered, or whose access label a commit changed,
    # stays out until that commit is waived; history that cannot be judged stops the export.
    audit = label_audit(source)
    for c in cands:
        if c.reason is not None or c.result is None:
            continue
        uid = c.result.values.get("uid")
        if audit.holds(c.relpath, uid):
            c.reason = "label_lowered"
    if audit.unevaluated:
        raise ExportError("label_audit_unavailable")
    if tier == "public":
        live = [c for c in cands if c.reason is None]
        flagged = deep_dlp_flagged(deep_dlp_program(source), [(c.relpath, c.text) for c in live])
        for c in live:
            if c.relpath in flagged:
                c.reason = "dlp"
    return cands


def front_matter_for(
    c: Candidate,
    names: Names,
    competing: frozenset[str],
    path_by_uid: dict[str, str],
) -> dict:
    """The exported frontmatter of one candidate, in COPIED_KEYS order.

    Only the OKF-projected keys and the identifying tier/uid keys are
    copied; every string that could carry a name is passed through the
    redactor, so the frontmatter cannot leak what the body does not.
    See SPEC.md "Export operation".
    """
    values = c.result.values
    superseded = values.get("superseded_by")
    target = None
    if isinstance(superseded, list) and len(superseded) == 1 and isinstance(superseded[0], str):
        target = path_by_uid.get(superseded[0])
    topic, _aliases = memory_group_keys(c)
    okf = project_okf(
        c.result,
        superseded_by_path=target,
        competing_claim=topic in competing,
    )
    fm: dict = {}
    for key in COPIED_KEYS:
        if key in ("x-memforge-uid", "x-memforge-tier"):
            continue
        if key in okf:
            value = okf[key]
            if key in ("title", "description"):
                value = redact(value, names)
            elif key == "tags":
                value = [redact(t, names) if isinstance(t, str) else t for t in value]
            fm[key] = value
    uid = values.get("uid")
    if isinstance(uid, str) and uid:
        fm["x-memforge-uid"] = uid
    tier = values.get("tier")
    if tier in ("index", "detail"):
        fm["x-memforge-tier"] = tier
    return fm


def _write_file(
    dest: Path, rel: str, text: str, created_files: list, created_dirs: list
) -> None:
    """Create one output file, recording every folder and file it made.

    Parent folders are created one level at a time so cleanup can undo
    exactly what this call added, and the file itself is created with a
    no-follow, fail-if-exists open so a link or a race cannot redirect
    the write. See SPEC.md "Export operation".
    """
    parts = rel.split("/")
    cur = dest
    for part in parts[:-1]:
        cur = cur / part
        if not os.path.isdir(cur):
            os.mkdir(cur)
            created_dirs.append(cur)
    fd = create_new_inside(dest, dest / rel)
    created_files.append(dest / rel)
    with os.fdopen(fd, "wb") as handle:
        handle.write(text.encode("utf-8"))


def _cleanup(
    created_files: list, created_dirs: list, dest: Path, created_dest: bool
) -> int:
    """Remove everything the export created, newest first, counting failures.

    Only files and folders this run created are removed, so a
    pre-existing destination folder survives a failed export untouched.
    Returns the number of removals that failed.
    """
    failed = 0
    for path in reversed(created_files):
        try:
            os.remove(path)
        except OSError:
            failed += 1
    for path in reversed(created_dirs):
        try:
            os.rmdir(path)
        except OSError:
            failed += 1
    if created_dest:
        try:
            os.rmdir(dest)
        except OSError:
            failed += 1
    return failed


def export_okf(source, dest, *, tier="public", to_own_tools=False, into_git=False) -> ExportResult:
    """Write a filtered OKF bundle of a memory folder, or fail cleanly.

    The destination is vetted before any memory is read, every included
    memory is projected and redacted, the bytes actually written are
    verified, and a failed check removes everything the run created.
    A public-tier export also runs the deep DLP layer and refuses when it is not installed.
    See SPEC.md "Export operation".
    """
    source = Path(source)
    dest = Path(dest)
    if tier not in TIERS:
        raise ExportError("tier_not_exportable")
    if tier == "internal" and not to_own_tools:
        raise ExportError("internal_needs_own_tools")
    if not os.path.isdir(source):
        raise ExportError("source_missing")
    program = deep_dlp_program(source) if tier == "public" else None
    check_destination(source, dest, into_git)

    cands = classify_all(source, list_candidates(source), tier)
    apply_group_closure(cands)
    names = build_names(cands)
    included = [c for c in cands if c.reason is None]

    files = frozenset(iter_live_files(source))
    included_paths = frozenset(c.relpath for c in included)
    uid_to_path = {
        c.result.values["uid"]: c.relpath
        for c in included
        if isinstance(c.result.values.get("uid"), str) and c.result.values["uid"]
    }
    path_by_uid = dict(uid_to_path)
    competing = competing_claim_topics((c.result, c.body) for c in included)

    outputs: list[tuple[str, str]] = []
    entries: list[IndexEntry] = []
    for c in sorted(included, key=lambda c: c.relpath):
        fm = front_matter_for(c, names, competing, path_by_uid)
        body = redact(convert_links(c.body, c.relpath, files, included_paths, uid_to_path), names)
        outputs.append((c.relpath, render_canonical(fm, body)))
        entries.append(IndexEntry(relpath=c.relpath, frontmatter=fm))

    indexes = build_indexes(
        entries, root_title="MemForge export", ceiling="internal", existing_root_index=ROOT_INDEX
    )
    written_plan = outputs + sorted(indexes.items())

    created_dest = not os.path.lexists(dest)
    created_files: list = []
    created_dirs: list = []
    if created_dest:
        try:
            os.mkdir(dest)
        except OSError:
            raise ExportError("dest_not_directory") from None
    else:
        if os.listdir(dest):
            raise ExportError("dest_not_empty")
    try:
        for rel, text in written_plan:
            _write_file(dest, rel, text, created_files, created_dirs)
        counts = verify_export_tree(dest)
        if program is not None:
            flagged_out = deep_dlp_written(program, dest)
            if flagged_out:
                counts["output_dlp"] = counts.get("output_dlp", 0) + flagged_out
        leaks = sum(find_leaks(text, names) for _rel, text in written_plan)
        leaks += sum(find_leaks(rel, names) for rel, _text in written_plan)
        if leaks:
            counts["output_leak"] = leaks
        if counts:
            raise ExportError("output_check_failed", counts)
    except BaseException as exc:
        failed = _cleanup(created_files, created_dirs, dest, created_dest)
        if failed:
            raise ExportError("cleanup_failed", {"remaining": failed}) from exc
        raise
    left_out = [c for c in cands if c.reason is not None]
    counts_by_reason: dict[str, int] = {}
    for c in left_out:
        counts_by_reason[c.reason] = counts_by_reason.get(c.reason, 0) + 1
    return ExportResult(
        total=len(cands),
        included=len(included),
        left_out=counts_by_reason,
        left_out_items=tuple(sorted((c.relpath, c.reason) for c in left_out)),
        written=len(written_plan),
    )


