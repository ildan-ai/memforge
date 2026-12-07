"""One gateway every MemForge writer calls to render a memory file.

``render_for_folder`` renders in the form the folder uses: a 1.x folder gets
the 1.0 form (byte-identical to :func:`memforge.frontmatter.render`), a 2.0
folder gets the canonical 2.0 form (SPEC.md writer rules 1-5).  The module
also holds the refusal helper for tools that do not write 2.0 yet and the
global-order write lock for multi-store writers.
"""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from memforge import frontmatter
from memforge.bundle import (
    PREFIX,
    PREFIXED_KEYS,
    ReadResult,
    canonical_frontmatter,
    competing_claim_topics,
    project_okf,
    read_memory,
    render_canonical,
    restore_dropped,
)
from memforge.bundle_store import committed_frontmatter, write_lock
from memforge.bundle_view import is_2_0_form, memory_view
from memforge.discovery import (
    LinkReadRefused,
    folder_form,
    is_generated_name,
    read_text_no_follow,
    walk_md_files,
)
from memforge.paths import ARCHIVE_DIRNAMES

_UNSET: Any = object()

_HELD = threading.local()


class TwoOhWriteRefused(RuntimeError):
    """Raised by a writer that does not write 2.0 form yet."""

    exit_code = 2


def refuse_if_2_0(root: str | os.PathLike[str], tool: str) -> None:
    """Refuse when ``root`` is a 2.0 folder: ``tool`` does not write 2.0 yet.

    Touches no file and takes no lock.  A :class:`FolderFormatError` from
    :func:`memforge.discovery.folder_form` propagates, so a writer also
    refuses on a broken config.
    """
    if folder_form(root) == "2.0":
        raise TwoOhWriteRefused(f"this folder is in 2.0 form; {tool} does not write 2.0 yet")


@contextlib.contextmanager
def holding(*roots: str | os.PathLike[str]) -> Iterator[None]:
    """Take the 2.0 write lock on every 2.0 root among ``roots``.

    1.x folders are a no-op: no lock is taken and no ``.memforge`` entry is
    created.  A writer wraps its whole read-modify-write in ``with holding(...)``
    around both the read and the write.  Never nest: the lock does not nest,
    and a second ``holding`` on an already-held 2.0 root in the same thread
    raises :class:`RuntimeError`.  Never hold the lock across a child process
    that takes the same lock.

    The roots are resolved, deduped and ordered once, by ``normcase`` of the
    resolved path, so promoting across two stores always takes the locks in
    one global order.  Which roots are 2.0 is decided before any lock is
    taken, and a :class:`FolderFormatError` propagates with nothing locked.
    """
    resolved = {Path(os.path.realpath(os.fspath(r))) for r in roots}
    ordered = sorted(resolved, key=lambda p: os.path.normcase(str(p)))
    twos = [p for p in ordered if folder_form(p) == "2.0"]
    keys = [os.path.normcase(str(p)) for p in twos]

    held = getattr(_HELD, "roots", None)
    if held is None:
        held = _HELD.roots = set()
    for p, key in zip(twos, keys):
        if key in held:
            raise RuntimeError(f"write lock for {p} is already held by this thread; the lock does not nest")

    stack = contextlib.ExitStack()
    added: list[str] = []
    try:
        for p, key in zip(twos, keys):
            stack.enter_context(write_lock(p))
            held.add(key)
            added.append(key)
        yield
    finally:
        for key in added:
            held.discard(key)
        stack.close()


def _require_held(root: str | os.PathLike[str]) -> None:
    """Raise unless this thread holds the write lock on the 2.0 folder at ``root``."""
    p = Path(os.path.realpath(os.fspath(root)))
    key = os.path.normcase(str(p))
    if key not in (getattr(_HELD, "roots", None) or set()):
        raise RuntimeError(f"write lock for {root} is not held by this thread; wrap the write in holding(root)")


def writer_fm(fm: Mapping[str, Any]) -> Mapping[str, Any]:
    """The 1.0-named mapping a writer edits, whatever form the file is in.

    A 1.0-form file is returned as the same object.  A 2.0 or mixed form is
    resolved through :func:`memforge.bundle_view.memory_view` and returned
    without the bare ``x-memforge-`` state, so the writer sees only the 1.0
    names.  Unknown ``x-memforge-`` keys stay (they ride in ``view.fm`` under
    their own names).  An access-label conflict raises :class:`ValueError`:
    an unreadable memory cannot be written.
    """
    if not is_2_0_form(fm):
        return fm
    view = memory_view(fm)
    if view.unreadable:
        raise ValueError("access label conflict: cannot write an unreadable memory")
    drop = set(PREFIXED_KEYS.values()) | {PREFIX + "sensitivity", PREFIX + "access"}
    return {key: value for key, value in view.fm.items() if key not in drop}


def render_for_folder(
    root: str | os.PathLike[str],
    fm_1x: Mapping[str, Any],
    body: str,
    *,
    original: str | None = None,
    group: Iterable[tuple[Mapping[str, Any], str]] | None = None,
    committed_fm: Mapping[str, Any] | None = _UNSET,
    path: str | os.PathLike[str] | None = None,
    uid_paths: Mapping[str, str] | None = None,
    write_date: str | None,
    new_uid: Callable[[], str] | None = None,
) -> str:
    """Render ``fm_1x`` plus ``body`` in the form the folder at ``root`` uses.

    A 1.x folder gets the 1.0 form, byte-identical to
    :func:`memforge.frontmatter.render`.  A 2.0 folder gets the canonical 2.0
    form (SPEC.md writer rules 1-5).  No lock is taken, but a 2.0 folder
    requires that this thread already holds it through :func:`holding`;
    otherwise RuntimeError is raised.  No file is read except the committed
    frontmatter when ``committed_fm`` is left unset and ``path`` is given.

    ``write_date`` is required: pass ``None`` explicitly to skip the rule-3
    step of re-reading the committed file.  ``group`` is the complete
    membership of the topic after this write, including this memory.
    """
    form = folder_form(root)
    if form != "2.0":
        return frontmatter.render(dict(fm_1x), body, original=original)
    _require_held(root)
    fm = dict(writer_fm(fm_1x))
    competing = False
    if group is not None:
        topic = fm.get("decision_topic")
        pairs = [(read_memory(dict(writer_fm(g_fm))), g_body) for g_fm, g_body in group]
        competing = isinstance(topic, str) and topic in competing_claim_topics(pairs)
    committed = committed_fm
    if committed is _UNSET:
        committed = committed_frontmatter(Path(root), Path(path)) if path is not None else None
    return _render(
        fm,
        body,
        original=original,
        competing=competing,
        uid_paths=uid_paths,
        committed=committed,
        write_date=write_date,
        new_uid=new_uid,
    )


def _render(
    fm: dict[str, Any],
    body: str,
    *,
    original: str | None,
    competing: bool,
    uid_paths: Mapping[str, str] | None,
    committed: Mapping[str, Any] | None,
    write_date: str | None,
    new_uid: Callable[[], str] | None,
) -> str:
    """Render the canonical 2.0 form of an already 1.0-named ``fm``."""
    result = read_memory(dict(fm))
    _refuse_unwritable(result)
    sup_path = _superseded_by_path(result, uid_paths)
    canon = canonical_frontmatter(result, project_okf(result, superseded_by_path=sup_path, competing_claim=competing))
    if write_date is not None:
        canon = restore_dropped(
            canon,
            dict(committed) if committed is not None else None,
            write_date=write_date,
            new_uid=new_uid or _no_uid_maker,
        )
        result = read_memory(canon)
        _refuse_unwritable(result)
        sup_path = _superseded_by_path(result, uid_paths)
        canon = canonical_frontmatter(result, project_okf(result, superseded_by_path=sup_path, competing_claim=competing))
    return render_canonical(canon, body, original=original)


def _refuse_unwritable(result: ReadResult) -> None:
    """Raise when ``result`` describes a memory that must not be written."""
    if result.unreadable:
        raise ValueError("access label conflict: cannot write an unreadable memory")
    for finding in result.findings:
        if finding.level == "BLOCKER":
            raise ValueError(f"BLOCKER finding {finding.code!r} on key {finding.key!r}")


def _superseded_by_path(result: ReadResult, uid_paths: Mapping[str, str] | None) -> str | None:
    """The bundle-root-relative path of the replacement, or None.

    None unless the memory is ``superseded`` at a non-empty first
    ``superseded_by`` target whose path is known via ``uid_paths``.  A
    replacement under an archive directory is outside the OKF bundle, so the
    projection gets no ``superseded_by``.
    """
    if uid_paths is None:
        return None
    if result.values.get("status") != "superseded":
        return None
    targets = result.values.get("superseded_by")
    if not isinstance(targets, list) or not targets:
        return None
    target = targets[0]
    if not isinstance(target, str) or not target:
        return None
    rel = uid_paths.get(target)
    if rel is None:
        return None
    if any(part in ARCHIVE_DIRNAMES for part in rel.split("/")[:-1]):
        return None
    return rel


def _key(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _group_topics(topic: str, results: list[tuple[ReadResult, str]]) -> set[str]:
    """``topic`` plus every topic merged with it by mutual topic aliases."""
    merged = {topic}
    others = sorted(
        {
            t
            for r, _ in results
            if isinstance(t := r.values.get("decision_topic"), str) and t
        }
        - merged
    )
    changed = True
    while changed:
        changed = False
        for other in others:
            if other in merged:
                continue
            probe = [
                (r, "merged" if r.values.get("decision_topic") in merged else "other")
                for r, _ in results
                if r.values.get("decision_topic") in merged or r.values.get("decision_topic") == other
            ]
            if other in competing_claim_topics(probe):
                merged.add(other)
                changed = True
    return merged


def _load_folder(root: Path, *, skip_generated: bool) -> dict[str, tuple[Path, dict[str, Any], str, str]]:
    """Map ``_key(path)`` to ``(path, fm, body, text)`` for every readable memory file.

    Generated names are skipped only for a 2.0 folder.
    """
    files: dict[str, tuple[Path, dict[str, Any], str, str]] = {}
    for path in walk_md_files(root):
        if path.name == "MEMORY.md" or (skip_generated and is_generated_name(path.name)):
            continue
        try:
            text = read_text_no_follow(path, root=root)
        except LinkReadRefused:
            continue
        fm, body = frontmatter.parse(text)
        if not fm:
            continue
        files[_key(path)] = (path, fm, body, text)
    return files


def _is_archived(path: Path, root: Path) -> bool:
    """True when any directory between ``root`` and ``path`` is an archive dir."""
    return any(part in ARCHIVE_DIRNAMES for part in path.relative_to(root).parts[:-1])


def recompute_group(
    root: str | os.PathLike[str],
    topic: str,
    *,
    pending: Mapping[Path, tuple[Mapping[str, Any], str]] | None = None,
    write_date: str | None,
    new_uid: Callable[[], str] | None = None,
) -> list[tuple[Path, str]]:
    """Return the ``(path, text)`` writes that refresh the competing-claim
    projection (SPEC.md writer rule 5) of every member of ``topic`` and of the
    topics merged with it, after the caller's own ``pending`` writes
    (``path -> (fm_1x, body)``, 1.0-named).  The refreshed members also
    include those of the topic of every pending member, before and after the
    pending writes, together with the topics merged with it there.

    Pending paths are always returned; other members only when their text
    changes.  ``write_date`` applies to pending members only (rule 3 and
    ``x-memforge-updated``); other members are re-rendered without it.  In a
    1.x folder only the pending writes come back, rendered as
    :func:`memforge.frontmatter.render` renders them.  In a 2.0 folder a
    pending path that names a generated file (index.md or log.md, any case)
    raises ValueError; in a 1.x folder a memory named index.md is an ordinary
    memory.  A pending path under an archive folder is rendered as the caller
    asked, with no competing-claim projection.  A 2.0 folder requires that
    this thread holds the root's write lock through :func:`holding`;
    otherwise RuntimeError is raised.
    """

    def results(state: dict[str, tuple[Path, Mapping[str, Any], str, str | None]]):
        found = []
        for key, (p, fm, body, text) in state.items():
            if _is_archived(p, root_path):
                continue
            try:
                fm1x = dict(writer_fm(fm))
            except ValueError:
                continue
            found.append((key, p, fm1x, body, text, read_memory(dict(fm1x))))
        return found

    root_path = Path(root)
    two = folder_form(root_path) == "2.0"
    if two:
        _require_held(root_path)
    files = _load_folder(root_path, skip_generated=two)
    pend = {_key(p): (p, fm, body) for p, (fm, body) in (pending or {}).items()}
    if two:
        for p, _fm, _body in pend.values():
            if is_generated_name(p.name):
                raise ValueError(f"{p.name} is a generated file, not a memory file")
    if not two:
        return sorted(
            [
                (p, frontmatter.render(dict(fm), body, original=(files[k][3] if k in files else None)))
                for k, (p, fm, body) in pend.items()
            ],
            key=lambda item: _key(item[0]),
        )
    before = dict(files)
    after = dict(before)
    for k, (p, fm, body) in pend.items():
        after[k] = (p, fm, body, files[k][3] if k in files else None)
    before_res = results(before)
    before_pairs = [(r, body) for _, _, _, body, _, r in before_res]
    after_res = results(after)
    after_pairs = [(r, body) for _, _, _, body, _, r in after_res]
    topics = {key: r.values.get("decision_topic") for key, _, _, _, _, r in after_res}
    before_topics = {key: r.values.get("decision_topic") for key, _, _, _, _, r in before_res}
    seeds = {topic}
    for k in pend:
        for lookup in (before_topics, topics):
            seed = lookup.get(k)
            if isinstance(seed, str) and seed:
                seeds.add(seed)
    affected: set[str] = set()
    for seed in seeds:
        affected |= _group_topics(seed, before_pairs) | _group_topics(seed, after_pairs)
    competing_after = competing_claim_topics(after_pairs)
    uid_paths: dict[str, str] = {}
    for k in sorted(after):
        p, fm, _, _ = after[k]
        try:
            uid = read_memory(dict(writer_fm(fm))).values.get("uid")
        except ValueError:
            continue
        if isinstance(uid, str) and uid:
            uid_paths.setdefault(uid, p.relative_to(root_path).as_posix())
    writes: list[tuple[Path, str]] = []
    for k in sorted(after):
        p, fm, body, text = after[k]
        is_pending = k in pend
        archived = _is_archived(p, root_path)
        if archived and not is_pending:
            continue
        t = topics.get(k)
        if not is_pending and (not isinstance(t, str) or t not in affected):
            continue
        try:
            fm1x = dict(writer_fm(fm))
        except ValueError:
            if is_pending:
                raise
            continue
        competing = (not archived) and isinstance(t, str) and t in competing_after
        committed = committed_frontmatter(root_path, p) if (is_pending and write_date is not None) else None
        try:
            new_text = _render(
                fm1x,
                body,
                original=text,
                competing=competing,
                uid_paths=uid_paths,
                committed=committed,
                write_date=(write_date if is_pending else None),
                new_uid=new_uid,
            )
        except ValueError:
            if is_pending:
                raise
            continue
        if is_pending or new_text != text:
            writes.append((p, new_text))
    return sorted(writes, key=lambda item: _key(item[0]))


def _no_uid_maker() -> str:
    """A fresh uid is needed only when a write changes the memory name."""
    raise ValueError("new_uid is required when a write changes the memory name")
