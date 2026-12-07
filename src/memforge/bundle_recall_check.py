"""Compare recall results between an original and a migrated 2.0 folder.

SPEC.md section "Migration operation (v2.0.0+, pending release)" step 3
(Verify): "for every live memory, recall returns the same uids under the
default ceiling, when queried by the memory's name, triggers and tags".
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from memforge.discovery import read_text_no_follow
from memforge.frontmatter import parse as _parse_frontmatter
from memforge.recall import (
    _iter_memory_files,
    build_index,
    recall,
)


@dataclass(frozen=True)
class RecallDifference:
    path: str  # folder-relative POSIX path of the memory the query came from
    query: str
    original_uids: tuple[str, ...]
    built_uids: tuple[str, ...]


def _queries_for_memory(fm: dict) -> list[str]:
    """Build the list of query strings for one live memory.

    Uses name, triggers (when a list) and tags (when a list).  Skips
    empty/whitespace-only strings.  Keeps first-seen order.
    """
    from memforge.bundle import read_memory

    r = read_memory(fm)
    if r.unreadable:
        return []
    v = r.values
    if not isinstance(v.get("name"), str) or not isinstance(v.get("type"), str):
        return []

    seen: set[str] = set()
    queries: list[str] = []

    def _add(text: str) -> None:
        t = text.strip()
        if t and t not in seen:
            seen.add(t)
            queries.append(t)

    _add(str(v.get("name", "")))
    triggers = v.get("triggers")
    if isinstance(triggers, list):
        for t in triggers:
            if isinstance(t, str):
                _add(t)
    # Tags are read from raw frontmatter (they stay bare in 2.0 form).
    tags = fm.get("tags")
    if isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, str):
                _add(tag)
    return queries


def recall_differences(original: Path, built: Path) -> list[RecallDifference]:
    """Compare recall output for every live memory between two folder builds.

    Returns a list of RecallDifference records, one per (path, query) whose
    ordered uid list differs between the two payloads.

    The ceiling is the literal ``"internal"``, not a default lookup.
    The lib default is None, which would include restricted memories;
    step 3 says "under the default ceiling", and the default ceiling for
    a 2.0 migration is internal (the spec's "default" when no viewer-tier
    is given).
    """
    # _iter_memory_files is imported from memforge.recall -- this private
    # import is load-bearing: it already prunes archive, .archive, .memforge
    # and .git, and skips symlinks, so the same file set is used here.
    original_payload = build_index(original)
    built_payload = build_index(built)

    # Sort by path for deterministic iteration.
    memory_paths = sorted(_iter_memory_files(original))

    # Collect (path, query) pairs, deduplicated.
    seen_pairs: set[tuple[str, str]] = set()
    query_pairs: list[tuple[str, str]] = []

    for mp in memory_paths:
        rel = mp.relative_to(original).as_posix()
        try:
            text = read_text_no_follow(mp, root=original)
        except OSError:
            continue  # unreadable file is skipped
        fm, _body = _parse_frontmatter(text)
        if not fm:
            continue
        queries = _queries_for_memory(fm)
        for q in queries:
            pair = (rel, q)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                query_pairs.append(pair)

    results: list[RecallDifference] = []

    for rel, q in query_pairs:
        # sensitivity_max="internal" is the literal ceiling: it excludes
        # restricted and privileged memories on both sides symmetrically.
        orig_hits = recall(
            q, [original_payload], top_k=10**9, char_budget=10**12,
            sensitivity_max="internal",
        )
        built_hits = recall(
            q, [built_payload], top_k=10**9, char_budget=10**12,
            sensitivity_max="internal",
        )
        orig_uids = tuple(h.uid for h in orig_hits)
        built_uids = tuple(h.uid for h in built_hits)
        if orig_uids != built_uids:
            results.append(RecallDifference(
                path=rel, query=q,
                original_uids=orig_uids, built_uids=built_uids,
            ))

    return results