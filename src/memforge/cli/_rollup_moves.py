"""Move memories into rollup folders: plan in memory, record, apply, revert.

Every change is computed before anything is written. The record goes into the
history folder first, so a run that stops part way can be reverted from it.

A record holds paths, hashes and the replaced spans (a link target, a tier
word, README lines), never a copy of a memory.
"""

from __future__ import annotations

import difflib
import hashlib
import itertools
import json
import os
import posixpath
import re
import secrets
import stat
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from memforge._terminal import visible
from memforge.cli.index_gen import GENERATED_HEADER
from memforge.discovery import (
    create_new_inside,
    folder_is_2_0,
    is_generated_name,
    read_bytes_no_follow,
    walk_md_files,
)

SCHEMA = "memforge-rollup-history/v2"
HISTORY_DIRNAME = ".memforge-rollup-history"
UNSORTED = "### Unsorted"

_SKIP_DIRS = (".git", ".memforge", HISTORY_DIRNAME)
_INLINE_LINK = re.compile(r"""\]\([ \t]*<?([^()<>\s]+)>?(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'))?[ \t]*\)""")
_REFERENCE_LINK = re.compile(r"^ {0,3}\[[^\]\n]+\]:[ \t]*<?([^<>\s]+)>?", re.MULTILINE)
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_FRONTMATTER = re.compile(r"\A\ufeff?---\r?\n.*?^---[ \t]*\r?$", re.MULTILINE | re.DOTALL)
_TIER = re.compile(r"""^([ \t]*)(?:x-memforge-)?tier:[ \t]*["']?(index|detail)\b""")
_SUPERSEDED_PATH = re.compile(r"""^superseded_by:[ \t]*["']?(/[^"'\r\n]+?)["']?[ \t]*\r?$""", re.MULTILINE)
_COUNT = re.compile(r"(?<=Rollup of )\d+")
_FLOW_TIER = re.compile(r"""[{,][ \t]*(?:x-memforge-)?tier:[ \t]*["']?(index|detail)\b""")
_STAMP = re.compile(r"\d{8}T\d+Z")

Span = tuple[int, str, str]  # offset in the old text, old, new


class MoveRefused(Exception):
    """Nothing was changed; the message says why."""


@dataclass
class Plan:
    folder: Path
    operation: str
    slugs: list[str]
    moves: dict[str, str]  # old relative path -> new relative path
    edits: dict[str, dict[str, Any]] = field(default_factory=dict)  # by old path
    readmes: list[dict[str, Any]] = field(default_factory=list)
    texts: dict[str, str] = field(default_factory=dict)  # new content, by old path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(folder: Path, rel: str) -> str:
    """The file's text with its line endings and any BOM as they are."""
    try:
        return read_bytes_no_follow(folder / rel, root=folder).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise MoveRefused(f"cannot read {visible(rel)}: {visible(exc)}") from None


def is_generated_index(text: str) -> bool:
    """Whether ``text`` is a MEMORY.md that memory-index-gen wrote."""
    return f"\n{GENERATED_HEADER}" in f"\n{text}"


def _link_files(folder: Path) -> list[str]:
    """Every markdown file whose links may need rewriting, archives included.
    A generated MEMORY.md is rebuilt instead; a hand-kept one is rewritten."""
    skip_generated = folder_is_2_0(folder)
    out = []
    for path in walk_md_files(folder, skip_dirs=_SKIP_DIRS):
        if skip_generated and is_generated_name(path.name):
            continue
        rel = path.relative_to(folder).as_posix()
        if path.name == "MEMORY.md" and (rel != "MEMORY.md" or is_generated_index(_read(folder, rel).replace("\r\n", "\n"))):
            continue
        out.append(rel)
    return out


def _new_target(folder: Path, target: str, old_dir: str, new_dir: str, moves: Mapping[str, str]) -> Optional[str]:
    """``target``, written in a file going from ``old_dir`` to ``new_dir``, as it
    must read after ``moves``; None when it does not change."""
    path, mark, fragment = target.partition("#")
    if not path or _SCHEME.match(path):
        return None
    base = folder.as_posix()

    def locate(text: str) -> str:
        if text.startswith("/"):  # bundle-root link
            return posixpath.normpath(text.lstrip("/"))
        return posixpath.relpath(posixpath.normpath(posixpath.join(base, old_dir, text)), base)

    found = locate(path)
    encoded = False
    if found not in moves and not os.path.exists(folder / found):
        decoded = locate(urllib.parse.unquote(path))
        if decoded in moves or os.path.exists(folder / decoded):
            encoded, found = decoded != found, decoded
    if found in moves:
        goal = moves[found]
    elif old_dir != new_dir and not path.startswith("/") and (path.endswith(".md") or os.path.exists(folder / found)):
        goal = found
    else:
        return None
    if path.startswith("/"):
        out = "/" + goal
    else:
        out = posixpath.relpath(posixpath.join(base, goal), posixpath.join(base, new_dir))
    if encoded or "%" in path:
        out = urllib.parse.quote(out, safe="/")
    return None if out == path else out + mark + fragment


def link_spans(folder: Path, text: str, old_rel: str, moves: Mapping[str, str]) -> list[Span]:
    """The link rewrites ``text`` (at ``old_rel``) needs for ``moves``."""
    old_dir = posixpath.dirname(old_rel)
    new_dir = posixpath.dirname(moves.get(old_rel, old_rel))
    found: dict[int, Span] = {}
    matches = [m.span(1) for pattern in (_INLINE_LINK, _REFERENCE_LINK) for m in pattern.finditer(text)]
    head = _FRONTMATTER.match(text)
    if head:
        matches += [m.span(1) for m in _SUPERSEDED_PATH.finditer(text, 0, head.end())]
    for start, end in matches:
        old = text[start:end]
        new = _new_target(folder, old, old_dir, new_dir, moves)
        if new is not None:
            found[start] = (start, old, new)
    return [found[k] for k in sorted(found)]


def _tier_spans(text: str, old: str, new: str) -> list[Span]:
    """The frontmatter ``tier`` values reading ``old``: the top-level keys and
    the copy under ``metadata:``, which audit compares with them."""
    head = _FRONTMATTER.match(text)
    if not head:
        return []
    spans: list[Span] = []
    offset, in_metadata = 0, False
    for line in head.group(0).splitlines(keepends=True):
        if line.strip() and not line[0].isspace():
            in_metadata = line.startswith("metadata:")
        found = _TIER.match(line)
        if found and found.group(2) == old and (in_metadata or not found.group(1)):
            spans.append((offset + found.start(2), old, new))
        if in_metadata and "{" in line:  # the mapping written on one line
            spans.extend(
                (offset + m.start(1), old, new) for m in _FLOW_TIER.finditer(line) if m.group(1) == old
            )
        offset += len(line)
    return spans


def apply_spans(text: str, spans: list[Span]) -> str:
    for start, old, new in sorted(spans, reverse=True):
        text = text[:start] + new + text[start + len(old):]
    return text


def _undo_spans(text: str, spans: list[Span]) -> str:
    shift = 0
    moved: list[Span] = []
    for start, old, new in sorted(spans):
        moved.append((start + shift, new, old))
        shift += len(new) - len(old)
    return apply_spans(text, moved)


def _line_spans(old: str, new: str) -> list[Span]:
    a, b = old.splitlines(keepends=True), new.splitlines(keepends=True)
    offsets = [0]
    for line in a:
        offsets.append(offsets[-1] + len(line))
    return [
        (offsets[i1], "".join(a[i1:i2]), "".join(b[j1:j2]))
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
        if tag != "equal"
    ]


def append_pointers(text: str, pointers: list[str]) -> str:
    """``text`` with ``pointers`` at the end of its Unsorted section."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    block = [p + nl for p in pointers]
    heading = next((i for i, line in enumerate(lines) if line.rstrip() == UNSORTED), None)
    if heading is None:
        head = text if text.endswith("\n") else text + nl
        return head + nl + UNSORTED + nl + nl + "".join(block)
    end = next((i for i in range(heading + 1, len(lines)) if lines[i].startswith("#")), len(lines))
    while end > heading + 1 and not lines[end - 1].strip():
        end -= 1
    if not lines[end - 1].endswith("\n"):
        lines[end - 1] += nl
    if end == heading + 1:
        block.insert(0, nl)
    return "".join(lines[:end] + block + lines[end:])


def set_count(text: str, count: int) -> str:
    return _COUNT.sub(str(count), text)


def build_plan(
    folder: Path,
    operation: str,
    moves: Mapping[str, str],
    *,
    new_readmes: Mapping[str, str],
    appended: Mapping[str, tuple[str, list[str]]],
) -> Plan:
    """Compute every change. ``new_readmes`` maps slug -> README text for a
    folder to create; ``appended`` maps slug -> (the existing README's new
    frontmatter and body with the pointers added, the pointer lines)."""
    slugs = sorted({*new_readmes, *appended})
    plan = Plan(folder=folder, operation=operation, slugs=slugs, moves=dict(moves))
    # Where names ignore case, the folder's README.md would be written over it.
    taken = next((old for old in moves if posixpath.basename(old).casefold() == "readme.md"), None)
    if taken is not None:
        raise MoveRefused(f"refusing to move {visible(taken)}: a rollup folder uses that name")
    files = _link_files(folder)
    missing = [old for old in moves if old not in files]
    if missing:
        raise MoveRefused(f"not a memory file of this folder: {visible(missing[0])}")
    for old, new in moves.items():
        if os.path.lexists(folder / new):
            raise MoveRefused(f"already exists: {visible(new)}")
    for rel in files:
        text = _read(folder, rel)
        slug = posixpath.dirname(rel) if posixpath.basename(rel) == "README.md" else None
        updated = appended[slug][0] if slug in appended else text
        spans = link_spans(folder, updated, rel, moves)
        if rel in moves:
            # A note inside a rollup is detail tier: only its README is listed.
            spans += _tier_spans(updated, "index", "detail")
        result = apply_spans(updated, spans)
        if result == text and rel not in moves:
            continue
        if os.lstat(folder / rel).st_nlink != 1:
            raise MoveRefused(f"{visible(rel)} has another hard link")
        if slug in appended:
            spans = _line_spans(text, result)
            plan.readmes.append({"path": rel, "created": False, "added": appended[slug][1]})
        plan.texts[rel] = result
        plan.edits[rel] = {
            "before": _sha(text.encode("utf-8")),
            "after": _sha(result.encode("utf-8")),
            "spans": spans,
        }
    for slug, text in sorted(new_readmes.items()):
        rel = f"{slug}/README.md"
        plan.readmes.append({"path": rel, "created": True, "after": _sha(text.encode("utf-8"))})
        plan.texts[rel] = text
    return plan


def replace_bytes(folder: Path, path: Path, data: bytes) -> None:
    """Write ``path`` whole or not at all, keeping the mode of a file it replaces."""
    try:
        found = os.lstat(path)
    except FileNotFoundError:
        found = None
    # A link's own mode bits can be 0777; only a file's mode is carried over.
    mode = stat.S_IMODE(found.st_mode) if found and stat.S_ISREG(found.st_mode) else None
    temp = path.parent / f".write-{secrets.token_hex(8)}.tmp"
    fd = create_new_inside(folder, temp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        if mode is not None:
            os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        if os.path.lexists(temp):
            os.unlink(temp)


def keep_copy(folder: Path, name: str, data: bytes) -> str:
    """Save ``data`` in the history folder, never over an earlier copy.
    Returns the name it got."""
    for number in itertools.count(1):
        path = folder / HISTORY_DIRNAME / (name if number == 1 else f"{name}.{number}")
        try:
            fd = create_new_inside(folder, path)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return path.name


def _rename(folder: Path, old: str, new: str) -> None:
    source, target = folder / old, folder / new
    if os.path.lexists(target):
        raise MoveRefused(f"already exists: {visible(new)}")
    for parent in (source.parent, target.parent):
        if os.path.islink(parent):
            raise MoveRefused(f"refusing to move through a linked folder: {visible(parent)}")
    os.rename(source, target)


def apply_plan(plan: Plan) -> Path:
    """Record the plan, then make it. Returns the record path. A failure part
    way is reverted; if that fails too, the record stays for ``undo``."""
    folder = plan.folder
    history = folder / HISTORY_DIRNAME
    history.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    name = plan.slugs[0] if len(plan.slugs) == 1 else "sweep"
    record_path = history / f"{stamp}-{name}.json"
    record = {
        "schema": SCHEMA,
        "operation": plan.operation,
        "slug": ",".join(plan.slugs),
        "slugs": plan.slugs,
        "timestamp": stamp,
        "moved": [{"from": old, "to": new} for old, new in plan.moves.items()],
        "edits": plan.edits,
        "readmes": plan.readmes,
        "made_dirs": [s for s in plan.slugs if not os.path.lexists(folder / s)],
    }
    replace_bytes(folder, record_path, (json.dumps(record, indent=1) + "\n").encode("utf-8"))
    made: list[str] = []
    done: list[dict[str, str]] = []
    try:
        for slug in record["made_dirs"]:
            (folder / slug).mkdir()
            made.append(slug)
        for rel, edit in plan.edits.items():
            if _sha(read_bytes_no_follow(folder / rel, root=folder)) != edit["before"]:
                raise MoveRefused(f"{visible(rel)} changed while the run was being planned")
        for old, new in plan.moves.items():
            _rename(folder, old, new)
            done.append({"from": old, "to": new})
        for rel, text in plan.texts.items():
            replace_bytes(folder, folder / plan.moves.get(rel, rel), text.encode("utf-8"))
    except BaseException as exc:
        # Only what this run did is put back: something else may now hold a
        # name the run was about to take.
        try:
            revert(folder, {**record, "moved": done, "made_dirs": made}, rolling_back=True)
        except (MoveRefused, OSError) as failed:
            raise MoveRefused(
                f"{exc}; the folder could not be put back ({failed}); "
                f"fix that, then run undo --slug {plan.slugs[0]}"
            ) from exc
        record_path.unlink()
        raise
    return record_path


def check_record(folder: Path, record: Mapping[str, Any], valid_slug) -> None:
    """Refuse a record that names anything a run could not have written. The
    record is store content, so anyone who can commit can edit it."""

    def bad(what: object) -> MoveRefused:
        return MoveRefused(f"history record references something no run writes ({visible(repr(what))}); "
                           "refusing (possible tampered history)")

    def inside(rel: object) -> bool:
        if not isinstance(rel, str) or not rel.endswith(".md") or rel != posixpath.normpath(rel):
            return False
        parts = rel.split("/")
        if rel.startswith("/") or ".." in parts or any(p in _SKIP_DIRS for p in parts):
            return False
        parent = (folder / rel).parent
        return not os.path.lexists(parent) or parent.resolve() == folder.resolve().joinpath(*parts[:-1])

    try:
        if not _STAMP.fullmatch(record["timestamp"]):
            raise bad(record["timestamp"])
        slugs = record["slugs"]
        if not all(isinstance(s, str) and valid_slug(s) for s in slugs):
            raise bad(slugs)
        for move in record["moved"]:
            old, new = move["from"], move["to"]
            slug, _, leaf = str(new).partition("/")
            if not (inside(old) and inside(new) and slug in slugs and leaf == old):
                raise bad(move)
        for rel, edit in record["edits"].items():
            spans = edit["spans"]
            if not inside(rel) or not all(
                isinstance(s, list) and len(s) == 3 and isinstance(s[0], int) and s[0] >= 0
                and isinstance(s[1], str) and isinstance(s[2], str) for s in spans
            ):
                raise bad(rel)
        moved_into = {str(m["to"]).partition("/")[0] for m in record["moved"]}
        for readme in record["readmes"]:
            # A run makes a rollup folder only to move notes into it.
            if readme["created"] and str(readme["path"]).partition("/")[0] not in moved_into:
                raise bad(readme)
            if readme["path"] not in {f"{s}/README.md" for s in slugs} or not inside(readme["path"]):
                raise bad(readme["path"])
            if not all(isinstance(line, str) for line in readme.get("added", [])):
                raise bad(readme)
        if not set(record["made_dirs"]) <= set(slugs):
            raise bad(record["made_dirs"])
    except (KeyError, TypeError, AttributeError):
        raise MoveRefused("history record is malformed; refusing") from None


def _removals(folder: Path, record: Mapping[str, Any], moved_to: Mapping[str, str]) -> list[str]:
    """The files a revert of ``record`` removes: each README the run created,
    and on 2.0 the generated files that are all a folder it made would hold."""
    created = [r["path"] for r in record["readmes"] if r["created"] and os.path.lexists(folder / r["path"])]
    removed = list(created)
    for slug in record["made_dirs"]:
        target = folder / slug
        if not folder_is_2_0(folder) or not os.path.isdir(target) or os.path.islink(target):
            continue
        staying = [n for n in sorted(os.listdir(target))
                   if f"{slug}/{n}" not in moved_to and f"{slug}/{n}" not in created]
        if all(is_generated_name(n) for n in staying):
            removed += [f"{slug}/{n}" for n in staying]
    return removed


def revert(
    folder: Path,
    record: Mapping[str, Any],
    *,
    rolling_back: bool = False,
    announce: Optional[Callable[[list[str], list[str]], None]] = None,
    dry_run: bool = False,
) -> list[str]:
    """Put back what ``record`` describes, as far as it was applied.

    A file unchanged since the run gets its exact bytes back. A file edited
    since keeps the edit and has only its links turned round. Everything is
    checked before the first change, ``announce`` gets the files to be
    rewritten and removed, and unless this is a rollback each of them is copied
    into the history folder first. Returns notes for the operator.
    """
    moves = {m["from"]: m["to"] for m in record["moved"]}
    back = {new: old for old, new in moves.items()}
    for old, new in moves.items():
        here, there = os.path.lexists(folder / old), os.path.lexists(folder / new)
        if here and there:
            raise MoveRefused(f"{visible(old)} already exists, nothing changed")
        if not here and not there:
            raise MoveRefused(f"{visible(new)} is no longer where the run left it, nothing changed")
        if there and os.path.islink(folder / new):
            raise MoveRefused(f"{visible(new)} is a symlink, nothing changed")
    if not rolling_back:
        ours = set(back) | {r["path"] for r in record["readmes"]}
        for slug in record["made_dirs"]:
            extra = [
                rel for rel in _link_files(folder)
                if rel.startswith(f"{slug}/") and rel not in ours
            ]
            if extra:
                raise MoveRefused(
                    f"{visible(slug)}/ holds notes this run did not move ({visible(extra[0])}); "
                    "undo the later run first, or move them out. Nothing changed"
                )

    notes: list[str] = []
    writes: dict[str, bytes] = {}  # by the path the file has now
    handled: set[str] = set()
    created = {r["path"]: r for r in record["readmes"] if r["created"]}
    added = {r["path"]: r["added"] for r in record["readmes"] if not r["created"]}
    for old, edit in record["edits"].items():
        now = old
        if old in moves and os.path.lexists(folder / moves[old]):
            now = moves[old]
        if not os.path.lexists(folder / now):
            continue
        handled.add(now)
        data = read_bytes_no_follow(folder / now, root=folder)
        if _sha(data) == edit["before"]:
            continue
        if _sha(data) == edit["after"]:
            restored = _undo_spans(data.decode("utf-8"), [tuple(s) for s in edit["spans"]]).encode("utf-8")
            if _sha(restored) != edit["before"]:
                raise MoveRefused(f"history record does not restore {visible(old)}; nothing changed")
            writes[now] = restored
            continue
        text = _read(folder, now)
        for line in added.get(old, []):
            text = re.sub(rf"^{re.escape(line)}\r?\n?", "", text, flags=re.MULTILINE)
        text = apply_spans(text, link_spans(folder, text, now, back))
        if any(s[2] == "detail" for s in edit["spans"]):
            # Or it would drop out of MEMORY.md.
            text = apply_spans(text, _tier_spans(text, "detail", "index"))
        if old in added:
            left = sum(1 for p in (folder / posixpath.dirname(old)).glob("*.md")
                       if p.name != "README.md" and not is_generated_name(p.name)
                       and f"{posixpath.dirname(old)}/{p.name}" not in back)
            text = set_count(text, left)
        writes[now] = text.encode("utf-8")
        notes.append(f"{old} was edited after the run: kept the edit, turned its links back")
    if not rolling_back:
        # A note written since the run may link to a moved file.
        for rel in _link_files(folder):
            if rel in handled or rel in created:
                continue
            text = _read(folder, rel)
            spans = link_spans(folder, text, rel, back)
            if spans:
                writes[rel] = apply_spans(text, spans).encode("utf-8")

    # A failure here puts back what the revert itself changed, so that running
    # it again starts from the same state.
    previous = {now: read_bytes_no_follow(folder / now, root=folder) for now in writes}
    removals = _removals(folder, record, back)
    if announce:
        announce(sorted(writes), removals)
    if dry_run:
        return notes
    if not rolling_back:
        # The record is store content, so it cannot vouch for what may be lost.
        for rel in sorted({*writes, *removals}):
            data = previous.get(rel)
            if data is None:
                data = read_bytes_no_follow(folder / rel, root=folder)
            if rel in created:
                name = f"{record['timestamp']}-{posixpath.dirname(rel)}.README.saved"
            else:
                name = f"{record['timestamp']}-{rel.replace('/', '--')[-40:]}.saved"
            notes.append(f"{rel}: saved a copy as {keep_copy(folder, name, data)}")
    written: list[str] = []
    returned: list[tuple[str, str]] = []
    try:
        for now, data in writes.items():
            replace_bytes(folder, folder / now, data)
            written.append(now)
        for old, new in moves.items():
            if os.path.lexists(folder / new):
                _rename(folder, new, old)
                returned.append((old, new))
    except BaseException as exc:
        stuck: list[str] = []  # every step is tried, whatever an earlier one did
        for old, new in reversed(returned):
            try:
                _rename(folder, old, new)
            except (MoveRefused, OSError):
                stuck.append(old)
        for now in written:
            try:
                replace_bytes(folder, folder / now, previous[now])
            except OSError:
                stuck.append(now)
        if stuck:
            raise MoveRefused(f"{exc}; could not put back {', '.join(stuck)}") from exc
        raise
    # What is left only removes what the run made. A failure here keeps the
    # record, and running the undo again finishes it.
    for rel, readme in created.items():
        path = folder / rel
        if not os.path.lexists(path):
            continue
        if rolling_back and _sha(read_bytes_no_follow(path, root=folder)) != readme.get("after"):
            continue  # not the README this run writes
        path.unlink()
    for slug in record["made_dirs"]:
        target = folder / slug
        if not os.path.isdir(target) or os.path.islink(target):
            continue
        left = os.listdir(target)
        if folder_is_2_0(folder) and left and all(is_generated_name(n) for n in left):
            for name in left:
                (target / name).unlink()
        if not os.listdir(target):
            target.rmdir()
    return notes
