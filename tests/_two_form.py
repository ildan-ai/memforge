"""Fixture folders for the store-format and commit-log audit tests.

``ONE`` holds a small set of memories in 1.x form. ``TWO`` holds the same
memories in the 2.0 form a 2.0 writer produces: MemForge keys under the
``x-memforge-`` prefix next to the OKF keys, generated ``index.md`` files, and
the archive folder spelled ``.archive``. Both are literal text so a test reads
exactly what a writer would have written.
"""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

ONE: dict[str, str] = {
    'access_e.md': (
        '---\n'
        'name: Epsilon\n'
        'uid: u-e\n'
        'description: Epsilon labelled.\n'
        'type: project\n'
        'tier: index\n'
        'status: active\n'
        'sensitivity: internal\n'
        'access: team-x\n'
        'owner: team\n'
        "created: '2026-01-01'\n"
        'tags:\n'
        '- t\n'
        '---\n'
        'Labelled.\n'
    ),
    'archive/old_f.md': (
        '---\n'
        'name: Zeta\n'
        'uid: u-f\n'
        'description: Zeta archived.\n'
        'type: reference\n'
        'tier: detail\n'
        'status: archived\n'
        'sensitivity: internal\n'
        'owner: team\n'
        "created: '2026-01-01'\n"
        'tags:\n'
        '- t\n'
        '---\n'
        'Old.\n'
    ),
    'decision_a.md': (
        '---\n'
        'name: Alpha\n'
        'uid: u-a\n'
        'description: Alpha decision.\n'
        'type: feedback\n'
        'tier: index\n'
        'status: active\n'
        'pinned: true\n'
        'decision_topic: dt\n'
        'replaces:\n'
        '- u-b\n'
        'sensitivity: internal\n'
        'owner: team\n'
        "created: '2026-01-01'\n"
        'tags:\n'
        '- t\n'
        '---\n'
        'Use alpha.\n'
    ),
    'decision_b.md': (
        '---\n'
        'name: Beta\n'
        'uid: u-b\n'
        'description: Beta decision.\n'
        'type: feedback\n'
        'tier: index\n'
        'status: superseded\n'
        'superseded_by:\n'
        '- u-a\n'
        'decision_topic: dt\n'
        'sensitivity: internal\n'
        'owner: team\n'
        "created: '2026-01-01'\n"
        'tags:\n'
        '- t\n'
        '---\n'
        'Use beta.\n'
    ),
    'detail_c.md': (
        '---\n'
        'name: Gamma\n'
        'uid: u-c\n'
        'description: Gamma detail.\n'
        'type: reference\n'
        'tier: detail\n'
        'status: active\n'
        'sensitivity: internal\n'
        'owner: team\n'
        "created: '2026-01-01'\n"
        'tags:\n'
        '- t\n'
        '---\n'
        'Detail with a [link](decision_a.md) and a mem:u-a pointer.\n'
    ),
    'restricted_d.md': (
        '---\n'
        'name: Delta\n'
        'uid: u-d\n'
        'description: Delta restricted.\n'
        'type: project\n'
        'tier: index\n'
        'status: active\n'
        'sensitivity: restricted\n'
        'owner: team\n'
        "created: '2026-01-01'\n"
        'tags:\n'
        '- t\n'
        '---\n'
        'Restricted.\n'
    ),
    'topic/README.md': (
        '---\n'
        'name: Topic\n'
        'uid: u-g\n'
        'description: Topic rollup.\n'
        'type: reference\n'
        'tier: index\n'
        'status: active\n'
        'sensitivity: internal\n'
        'owner: team\n'
        "created: '2026-01-01'\n"
        'tags:\n'
        '- t\n'
        '---\n'
        'Rollup of the topic.\n'
    ),
    'topic/inner_h.md': (
        '---\n'
        'name: Eta\n'
        'uid: u-h\n'
        'description: Eta in a subfolder.\n'
        'type: reference\n'
        'tier: detail\n'
        'status: active\n'
        'sensitivity: internal\n'
        'owner: team\n'
        "created: '2026-01-01'\n"
        'tags:\n'
        '- t\n'
        '---\n'
        'See [[Gamma]] for more.\n'
    ),
}

TWO: dict[str, str] = {
    '.archive/old_f.md': (
        '---\n'
        'type: reference\n'
        'title: "Zeta"\n'
        'description: "Zeta archived."\n'
        'tags: ["t"]\n'
        'status: deprecated\n'
        'sensitivity: internal\n'
        'x-memforge-name: Zeta\n'
        'x-memforge-uid: u-f\n'
        'x-memforge-tier: detail\n'
        'x-memforge-owner: team\n'
        'x-memforge-created: "2026-01-01"\n'
        'x-memforge-status: archived\n'
        'x-memforge-sensitivity: internal\n'
        '---\n'
        'Old.\n'
    ),
    '.memforge/config.yaml': (
        'spec_version: "2.0.0"\n'
    ),
    'access_e.md': (
        '---\n'
        'type: project\n'
        'title: "Epsilon"\n'
        'description: "Epsilon labelled."\n'
        'tags: ["t"]\n'
        'status: stable\n'
        'sensitivity: internal\n'
        'access: team-x\n'
        'x-memforge-name: Epsilon\n'
        'x-memforge-uid: u-e\n'
        'x-memforge-tier: index\n'
        'x-memforge-owner: team\n'
        'x-memforge-created: "2026-01-01"\n'
        'x-memforge-status: active\n'
        'x-memforge-sensitivity: internal\n'
        'x-memforge-access: team-x\n'
        '---\n'
        'Labelled.\n'
    ),
    'decision_a.md': (
        '---\n'
        'type: feedback\n'
        'title: "Alpha"\n'
        'description: "Alpha decision."\n'
        'tags: ["t"]\n'
        'status: stable\n'
        'sensitivity: internal\n'
        'x-memforge-name: Alpha\n'
        'x-memforge-uid: u-a\n'
        'x-memforge-tier: index\n'
        'x-memforge-owner: team\n'
        'x-memforge-created: "2026-01-01"\n'
        'x-memforge-status: active\n'
        'x-memforge-pinned: true\n'
        'x-memforge-decision-topic: dt\n'
        'x-memforge-replaces: [u-b]\n'
        'x-memforge-sensitivity: internal\n'
        '---\n'
        'Use alpha.\n'
    ),
    'decision_b.md': (
        '---\n'
        'type: feedback\n'
        'title: "Beta"\n'
        'description: "Beta decision."\n'
        'tags: ["t"]\n'
        'status: deprecated\n'
        'superseded_by: /decision_a.md\n'
        'sensitivity: internal\n'
        'x-memforge-name: Beta\n'
        'x-memforge-uid: u-b\n'
        'x-memforge-tier: index\n'
        'x-memforge-owner: team\n'
        'x-memforge-created: "2026-01-01"\n'
        'x-memforge-status: superseded\n'
        'x-memforge-superseded-by: [u-a]\n'
        'x-memforge-decision-topic: dt\n'
        'x-memforge-sensitivity: internal\n'
        '---\n'
        'Use beta.\n'
    ),
    'detail_c.md': (
        '---\n'
        'type: reference\n'
        'title: "Gamma"\n'
        'description: "Gamma detail."\n'
        'tags: ["t"]\n'
        'status: stable\n'
        'sensitivity: internal\n'
        'x-memforge-name: Gamma\n'
        'x-memforge-uid: u-c\n'
        'x-memforge-tier: detail\n'
        'x-memforge-owner: team\n'
        'x-memforge-created: "2026-01-01"\n'
        'x-memforge-status: active\n'
        'x-memforge-sensitivity: internal\n'
        '---\n'
        'Detail with a [link](decision_a.md) and a mem:u-a pointer.\n'
    ),
    'index.md': (
        '---\n'
        'okf_version: "0.3"\n'
        'title: "Memory Index"\n'
        'description: "MemForge memory store."\n'
        'x-memforge-scope: local-store\n'
        '---\n'
        '# Memory Index\n'
        '\n'
        '- [Alpha](decision_a.md)\n'
        '- [Beta](decision_b.md)\n'
        '- [Gamma](detail_c.md)\n'
        '- [topic](topic/)\n'
    ),
    'restricted_d.md': (
        '---\n'
        'type: project\n'
        'title: "Delta"\n'
        'description: "Delta restricted."\n'
        'tags: ["t"]\n'
        'status: stable\n'
        'sensitivity: restricted\n'
        'x-memforge-name: Delta\n'
        'x-memforge-uid: u-d\n'
        'x-memforge-tier: index\n'
        'x-memforge-owner: team\n'
        'x-memforge-created: "2026-01-01"\n'
        'x-memforge-status: active\n'
        'x-memforge-sensitivity: restricted\n'
        '---\n'
        'Restricted.\n'
    ),
    'topic/README.md': (
        '---\n'
        'type: reference\n'
        'title: "Topic"\n'
        'description: "Topic rollup."\n'
        'tags: ["t"]\n'
        'status: stable\n'
        'sensitivity: internal\n'
        'x-memforge-name: Topic\n'
        'x-memforge-uid: u-g\n'
        'x-memforge-tier: index\n'
        'x-memforge-owner: team\n'
        'x-memforge-created: "2026-01-01"\n'
        'x-memforge-status: active\n'
        'x-memforge-sensitivity: internal\n'
        '---\n'
        'Rollup of the topic.\n'
    ),
    'topic/index.md': (
        '# topic\n'
        '\n'
        '- [Eta](inner_h.md)\n'
        '- [Topic](README.md)\n'
    ),
    'topic/inner_h.md': (
        '---\n'
        'type: reference\n'
        'title: "Eta"\n'
        'description: "Eta in a subfolder."\n'
        'tags: ["t"]\n'
        'status: stable\n'
        'sensitivity: internal\n'
        'x-memforge-name: Eta\n'
        'x-memforge-uid: u-h\n'
        'x-memforge-tier: detail\n'
        'x-memforge-owner: team\n'
        'x-memforge-created: "2026-01-01"\n'
        'x-memforge-status: active\n'
        'x-memforge-sensitivity: internal\n'
        '---\n'
        'See [[Gamma]] for more.\n'
    ),
}


class Pair(NamedTuple):
    one: Path
    two: Path


def _write_all(folder: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))


def make_pair(tmp_path: Path) -> Pair:
    one = tmp_path / "one"
    two = tmp_path / "two"
    _write_all(one, ONE)
    _write_all(two, TWO)
    return Pair(one, two)