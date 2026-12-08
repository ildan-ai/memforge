"""Shared builders for export-operation tests.

All fixtures here are synthetic: they use invented uids, generic labels
and no real-world identifiers of any kind. See SPEC.md "Export operation".
"""

from __future__ import annotations

from pathlib import Path

from memforge import frontmatter
from memforge.bundle import render_canonical
from memforge.bundle_migrate import to_2_0

CONFIG_2_0 = b'spec_version: "2.0.0"\n'


def mem(
    uid,
    name=None,
    *,
    sens="public",
    status="active",
    access=None,
    topic=None,
    aliases=None,
    tier="index",
    body="Body.\n",
    type_="project",
    replaces=None,
    superseded_by=None,
    extra=None,
) -> tuple[dict, str]:
    """Return (frontmatter dict in 1.0 form, body) for a synthetic memory."""
    if name is None:
        name = uid
    fm: dict = {
        "uid": uid,
        "type": type_,
        "tier": tier,
        "name": name,
        "description": f"About {name}",
        "owner": "team",
        "created": "2026-01-01",
        "tags": ["t"],
        "sensitivity": sens,
        "status": status,
    }
    if access is not None:
        fm["access"] = access
    if topic is not None:
        fm["decision_topic"] = topic
    if aliases is not None:
        fm["topic_aliases"] = aliases
    if replaces is not None:
        fm["replaces"] = replaces
    if superseded_by is not None:
        fm["superseded_by"] = superseded_by
    if extra:
        fm.update(extra)
    return fm, body


def build_store(root: Path, memories: dict[str, tuple[dict, str]], *, two_oh: bool = False) -> Path:
    """Write each (fm, body) under root; 2.0 form when two_oh is set."""
    root.mkdir(parents=True, exist_ok=True)
    for rel, (fm, body) in memories.items():
        if two_oh:
            text = render_canonical(
                to_2_0(dict(fm), superseded_by_path=None, competing_claim=False), body
            )
        else:
            text = frontmatter.render(dict(fm), body)
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    if two_oh:
        config = root / ".memforge" / "config.yaml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_bytes(CONFIG_2_0)
    return root


def read_tree(root: Path) -> dict[str, bytes]:
    """Every regular file under root as {posix relpath: bytes}, sorted keys."""
    out: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            rel = path.relative_to(root).as_posix()
            out[rel] = path.read_bytes()
    return out


def tree_text(root: Path) -> str:
    """All file contents decoded and joined, plus every relpath, for substrings."""
    files = read_tree(root)
    chunks = [data.decode("utf-8") for _rel, data in files.items()]
    chunks.extend(files)
    return "\n".join(chunks)