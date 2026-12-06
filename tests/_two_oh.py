"""Helper module for 2.0 bundle reader tests.

Builds folders of memories in 1.0 form and the same memories in canonical 2.0
form so every reader test can reuse the same shared fixture data.
"""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

from memforge import frontmatter
from memforge.bundle import render_canonical
from memforge.bundle_index import IndexEntry, build_indexes
from memforge.bundle_migrate import to_2_0


MEMORIES: dict[str, tuple[dict, str]] = {
    "decision_a.md": (
        {
            "name": "Alpha",
            "uid": "u-a",
            "description": "Alpha decision.",
            "type": "feedback",
            "tier": "index",
            "status": "active",
            "pinned": True,
            "decision_topic": "dt",
            "replaces": ["u-b"],
            "sensitivity": "internal",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
        },
        "Use alpha.\n",
    ),
    "decision_b.md": (
        {
            "name": "Beta",
            "uid": "u-b",
            "description": "Beta decision.",
            "type": "feedback",
            "tier": "index",
            "status": "superseded",
            "superseded_by": ["u-a"],
            "decision_topic": "dt",
            "sensitivity": "internal",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
        },
        "Use beta.\n",
    ),
    "detail_c.md": (
        {
            "name": "Gamma",
            "uid": "u-c",
            "description": "Gamma detail.",
            "type": "reference",
            "tier": "detail",
            "status": "active",
            "sensitivity": "internal",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
        },
        "Detail with a [link](decision_a.md) and a mem:u-a pointer.\n",
    ),
    "restricted_d.md": (
        {
            "name": "Delta",
            "uid": "u-d",
            "description": "Delta restricted.",
            "type": "project",
            "tier": "index",
            "status": "active",
            "sensitivity": "restricted",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
        },
        "Restricted.\n",
    ),
    "access_e.md": (
        {
            "name": "Epsilon",
            "uid": "u-e",
            "description": "Epsilon labelled.",
            "type": "project",
            "tier": "index",
            "status": "active",
            "sensitivity": "internal",
            "access": "team-x",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
        },
        "Labelled.\n",
    ),
    "archive/old_f.md": (
        {
            "name": "Zeta",
            "uid": "u-f",
            "description": "Zeta archived.",
            "type": "reference",
            "tier": "detail",
            "status": "archived",
            "sensitivity": "internal",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
        },
        "Old.\n",
    ),
    "topic/README.md": (
        {
            "name": "Topic",
            "uid": "u-g",
            "description": "Topic rollup.",
            "type": "reference",
            "tier": "index",
            "status": "active",
            "sensitivity": "internal",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
        },
        "Rollup of the topic.\n",
    ),
    "topic/inner_h.md": (
        {
            "name": "Eta",
            "uid": "u-h",
            "description": "Eta in a subfolder.",
            "type": "reference",
            "tier": "detail",
            "status": "active",
            "sensitivity": "internal",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
        },
        "See [[Gamma]] for more.\n",
    ),
}


class Pair(NamedTuple):
    one: Path
    two: Path


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _config(folder: Path, text: str) -> None:
    _write(folder / ".memforge" / "config.yaml", text)


def _build_1x(folder: Path, memories: dict[str, tuple[dict, str]]) -> None:
    for rel, (fm, body) in memories.items():
        text = frontmatter.render(dict(fm), body)
        _write(folder / rel, text)


def _build_2_0(folder: Path, memories: dict[str, tuple[dict, str]]) -> None:
    _config(folder, 'spec_version: "2.0.0"\n')

    new_fms: list[tuple[str, dict]] = []

    for rel, (fm, body) in memories.items():
        dest_rel = rel.replace("archive/", ".archive/", 1) if rel.startswith("archive/") else rel

        superseded_by_path: str | None = (
            "decision_a.md" if fm.get("superseded_by") else None
        )

        new_fm = to_2_0(dict(fm), superseded_by_path=superseded_by_path, competing_claim=False)
        new_fms.append((dest_rel, new_fm))

        text = render_canonical(new_fm, body)
        _write(folder / dest_rel, text)

    # Build indexes for non-archived entries.
    entries = [
        IndexEntry(dest_rel, new_fm)
        for dest_rel, new_fm in new_fms
        if not dest_rel.startswith(".archive/")
    ]
    for rel, text in build_indexes(entries).items():
        _write(folder / rel, text)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def make_pair(tmp_path: Path) -> Pair:
    one = tmp_path / "one"
    two = tmp_path / "two"
    _build_1x(one, MEMORIES)
    _build_2_0(two, MEMORIES)
    return Pair(one, two)


def make_mixed(tmp_path: Path) -> Path:
    folder = tmp_path / "mixed"
    _build_2_0(folder, MEMORIES)
    fm, body = MEMORIES["detail_c.md"]
    text = frontmatter.render(dict(fm), body)
    _write(folder / "detail_c.md", text)
    return folder


def make_invalid_config(tmp_path: Path) -> Path:
    folder = tmp_path / "badconfig"
    _build_1x(folder, MEMORIES)
    _config(folder, 'spec_version: "not-a-version"\n')
    return folder


def make_alias_pair(tmp_path: Path) -> Path:
    folder = tmp_path / "alias"
    memories: dict[str, tuple[dict, str]] = {
        "topic_a.md": (
            {
                "name": "Topic A",
                "uid": "u-ta",
                "description": "Topic A claim.",
                "type": "feedback",
                "tier": "index",
                "status": "active",
                "owner": "team",
                "created": "2026-01-01",
                "tags": ["t"],
                "decision_topic": "ta",
                "topic_aliases": ["tb"],
                "sensitivity": "internal",
            },
            "Claim A.\n",
        ),
        "topic_b.md": (
            {
                "name": "Topic B",
                "uid": "u-tb",
                "description": "Topic B claim.",
                "type": "feedback",
                "tier": "index",
                "status": "active",
                "owner": "team",
                "created": "2026-01-01",
                "tags": ["t"],
                "decision_topic": "tb",
                "topic_aliases": ["ta"],
                "sensitivity": "internal",
            },
            "Claim B.\n",
        ),
    }
    _build_2_0(folder, memories)
    return folder


def make_two_stores(tmp_path: Path) -> Pair:
    one = tmp_path / "store_1x"
    _build_1x(
        one,
        {
            "src_s.md": (
                {
                    "name": "Source",
                    "uid": "u-s1",
                    "description": "Source store memory.",
                    "type": "reference",
                    "tier": "index",
                    "status": "active",
                    "owner": "team",
                    "created": "2026-01-01",
                    "tags": ["t"],
                    "sensitivity": "internal",
                },
                "Source body.\n",
            ),
        },
    )
    two = tmp_path / "store_2_0"
    _build_2_0(
        two,
        {
            "dst_t.md": (
                {
                    "name": "Target",
                    "uid": "u-t1",
                    "description": "Target store memory.",
                    "type": "reference",
                    "tier": "index",
                    "status": "active",
                    "owner": "team",
                    "created": "2026-01-01",
                    "tags": ["t"],
                    "sensitivity": "internal",
                },
                "Target body.\n",
            ),
        },
    )
    return Pair(one, two)