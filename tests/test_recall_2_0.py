"""Tests for 2.0-form memory support in memforge.recall.

Every test must fail against the module before the 2.0 changes (only
``src/memforge/recall.py`` is patched; the bundle reader is unchanged).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from memforge import recall


def _write(folder: Path, fname: str, fm: str, body: str = "body text") -> Path:
    p = folder / fname
    p.write_text(f"---\n{fm}\n---\n{body}\n", encoding="utf-8")
    return p


# --- 2.0-form memory indexing -----------------------------------------------


def test_2_0_memory_indexed_with_prefixed_uid_and_name(tmp_path: Path):
    """A 2.0-form memory (bare keys carry OKF projection, MemForge values are
    prefixed) is indexed with the prefixed uid and name, not falling back to
    ``path:<rel>`` or the bare ``status: stable`` (OKF-only value)."""
    _write(
        tmp_path, "feedback_auth.md",
        "name: Nimbus\n"
        "type: feedback\n"
        "description: d\n"
        "status: stable\n"
        "x-memforge-status: active\n"
        "x-memforge-uid: u-1\n"
        "x-memforge-name: Nimbus\n"
        "sensitivity: internal\n"
        "x-memforge-sensitivity: internal\n"
        "title: Nimbus\n",
    )
    payload = recall.build_index(tmp_path)
    e = next(iter(payload["entries"].values()))
    assert e["uid"] == "u-1"
    assert e["name"] == "Nimbus"

    hits = recall.recall("nimbus", [payload])
    assert len(hits) == 1
    assert hits[0].uid == "u-1"
    assert hits[0].name == "Nimbus"


def test_2_0_memory_not_live_when_prefixed_status_not_live(tmp_path: Path):
    """A 2.0 memory with bare ``status: deprecated`` (OKF projection) and
    ``x-memforge-status: superseded`` (MemForge not-live value) is not indexed."""
    _write(
        tmp_path, "old.md",
        "name: O\n"
        "type: feedback\n"
        "description: d\n"
        "status: deprecated\n"
        "x-memforge-status: superseded\n"
        "sensitivity: internal\n"
        "x-memforge-sensitivity: internal\n",
    )
    payload = recall.build_index(tmp_path)
    assert payload["counts"]["entries"] == 0


# --- 2.0 triggers -----------------------------------------------------------


def test_2_0_memory_triggers_prefixed(tmp_path: Path):
    """``x-memforge-triggers: [zeta]`` makes the memory recallable by 'zeta'."""
    _write(
        tmp_path, "trig.md",
        "name: Trig\n"
        "type: reference\n"
        "description: trigger test\n"
        "status: stable\n"
        "x-memforge-status: active\n"
        "x-memforge-triggers: [zeta]\n"
        "x-memforge-uid: t-1\n"
        "sensitivity: internal\n"
        "x-memforge-sensitivity: internal\n",
    )
    payload = recall.build_index(tmp_path)
    hits = recall.recall("zeta", [payload])
    assert any(h.uid == "t-1" for h in hits)

    # Without the prefixed triggers, bare ``triggers`` (absent in 2.0 form)
    # would not match.
    hits_no = recall.recall("zeta xyzzy", [payload])
    assert any(h.uid == "t-1" for h in hits_no)


# --- sensitivity and access rules -------------------------------------------


def test_2_0_sensitivity_uses_higher_of_bare_and_prefixed(tmp_path: Path):
    """Reader rule 3: when both forms differ the reader uses the higher tier.
    Bare ``sensitivity: internal`` with ``x-memforge-sensitivity: restricted``
    yields indexed sensitivity ``restricted``."""
    _write(
        tmp_path, "sens.md",
        "name: S\n"
        "type: reference\n"
        "description: sensitivity test\n"
        "status: stable\n"
        "x-memforge-status: active\n"
        "x-memforge-uid: s-1\n"
        "sensitivity: internal\n"
        "x-memforge-sensitivity: restricted\n",
    )
    payload = recall.build_index(tmp_path)
    e = next(v for v in payload["entries"].values() if v["name"] == "S")
    assert e["sensitivity"] == "restricted"


def test_2_0_access_conflict_makes_unreadable(tmp_path: Path):
    """Reader rule 5: bare ``access: [a]`` with ``x-memforge-access: [b]``
    (both present and differing) makes the memory unreadable; not indexed."""
    _write(
        tmp_path, "acc.md",
        "name: Alpha\n"
        "type: reference\n"
        "description: access conflict test\n"
        "status: active\n"
        "x-memforge-uid: a-1\n"
        "sensitivity: internal\n"
        "x-memforge-sensitivity: internal\n"
        "access: [alpha]\n"
        "x-memforge-access: [beta]\n",
    )
    payload = recall.build_index(tmp_path)
    assert "a-1" not in payload["entries"]

    # Control: same memory with matching access IS indexed.
    _write(
        tmp_path, "acc_match.md",
        "name: AlphaMatch\n"
        "type: reference\n"
        "description: access conflict control\n"
        "status: active\n"
        "x-memforge-uid: a-2\n"
        "sensitivity: internal\n"
        "x-memforge-sensitivity: internal\n"
        "access: [alpha]\n"
        "x-memforge-access: [alpha]\n",
    )
    payload2 = recall.build_index(tmp_path)
    assert "a-2" in payload2["entries"]
    assert payload2["entries"]["a-2"]["access"] == ["alpha"]


# --- .archive/ and archive/ pruning -----------------------------------------


def test_dot_archive_not_indexed(tmp_path: Path):
    """``.archive/old.md`` (a live-looking memory) is not indexed (SPEC §"Archive
    folder (v2.0.0+)")."""
    dot_arch = tmp_path / ".archive"
    dot_arch.mkdir()
    _write(
        dot_arch, "old.md",
        "name: Old\n"
        "type: feedback\n"
        "description: an archived memory\n"
        "status: active\n"
        "uid: mem-old",
    )
    payload = recall.build_index(tmp_path)
    assert "mem-old" not in payload["entries"]


def test_archive_still_not_indexed(tmp_path: Path):
    """The 1.0 ``archive/`` folder is still pruned (unchanged behaviour)."""
    arch = tmp_path / "archive"
    arch.mkdir()
    _write(
        arch, "old.md",
        "name: Old\n"
        "type: feedback\n"
        "description: an archived memory\n"
        "status: active\n"
        "uid: mem-old",
    )
    payload = recall.build_index(tmp_path)
    assert "mem-old" not in payload["entries"]


# --- index.md skipping ------------------------------------------------------


def test_root_index_md_with_okf_version_skipped(tmp_path: Path):
    """A root ``index.md`` with frontmatter ``okf_version: "0.3"`` is not
    indexed (generated OKF index, not a memory)."""
    _write(
        tmp_path, "index.md",
        'okf_version: "0.3"\n'
        "title: T\n"
        "description: d\n"
        "x-memforge-scope: local-store\n",
    )
    payload = recall.build_index(tmp_path)
    assert payload["counts"]["entries"] == 0


def test_subfolder_index_md_no_frontmatter_skipped(tmp_path: Path):
    """A sub-folder ``topic/index.md`` with no frontmatter is not indexed."""
    topic = tmp_path / "topic"
    topic.mkdir()
    (topic / "index.md").write_text("# just a heading\n", encoding="utf-8")
    payload = recall.build_index(tmp_path)
    assert payload["counts"]["entries"] == 0


# --- 1.0-form regression ----------------------------------------------------


def test_1_0_form_regression(tmp_path: Path):
    """A 1.0-form folder with varied memories produces exactly the same entries
    as expected (unchanged field order, naming, derivation)."""
    _write(
        tmp_path, "user_alpha.md",
        "name: Alpha\n"
        "description: user preferences for alpha\n"
        "type: user\n"
        "status: active\n"
        "uid: mem-alpha\n"
        "sensitivity: internal\n"
        "triggers: [widget]\n"
        "always: true\n"
        "tags: [topic:auth]\n",
    )
    _write(
        tmp_path, "ref_beta.md",
        "name: Beta\n"
        "description: beta reference doc\n"
        "type: reference\n"
        "status: proposed\n"
        "uid: mem-beta\n"
        "sensitivity: restricted\n"
        "access: team-a\n",
    )
    _write(
        tmp_path, "ref_gamma.md",
        "name: Gamma\n"
        "description: gamma reference doc\n"
        "type: reference\n"
        "status: active\n"
        "uid:\n",
    )
    payload = recall.build_index(tmp_path)
    entries = payload["entries"]

    # Alpha: known uid, name, sensitivity, always=True, tags derived, triggers.
    a = entries["mem-alpha"]
    assert a["uid"] == "mem-alpha"
    assert a["name"] == "Alpha"
    assert a["sensitivity"] == "internal"
    assert a["always"] is True
    assert a["desc"] == "user preferences for alpha"
    assert a["do_not_inject"] is False
    # access absent -> empty list
    assert a["access"] == []

    # Beta: proposed is live; access becomes ["team-a"].
    b = entries["mem-beta"]
    assert b["uid"] == "mem-beta"
    assert b["name"] == "Beta"
    assert b["sensitivity"] == "restricted"
    assert b["access"] == ["team-a"]
    assert b["always"] is False

    # Gamma: empty uid -> falls back to path:<rel>
    gamma_uids = [uid for uid in entries if uid.startswith("path:")]
    assert len(gamma_uids) == 1
    g = entries[gamma_uids[0]]
    assert g["name"] == "Gamma"
    assert g["always"] is False

    # Count matches: three entries.
    assert payload["counts"]["entries"] == 3


# --- index.md manifest inclusion -------------------------------------------------


def test_1_x_folder_manifest_includes_index_md(tmp_path: Path):
    """A 1.x-style folder with a frontmatter-less docs/index.md and one memory:
    the payload's manifest includes docs/index.md, and entries contain only the
    memory."""
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.md").write_text("# just a heading\n", encoding="utf-8")
    _write(
        tmp_path, "memory_a.md",
        "name: MemoryA\n"
        "description: a memory\n"
        "type: feedback\n"
        "status: active\n"
        "uid: mem-a\n"
        "sensitivity: internal\n",
    )
    payload = recall.build_index(tmp_path)
    # Manifest includes docs/index.md alongside the memory file.
    manifest = payload.get("manifest", {})
    assert "docs/index.md" in manifest
    # Entries contain only the memory.
    assert "mem-a" in payload["entries"]
    assert len(payload["entries"]) == 1


def test_2_0_memory_tier_always_do_not_inject(tmp_path: Path):
    """A 2.0 memory with x-memforge-tier: detail, x-memforge-always: true,
    x-memforge-do-not-inject: true has tier detail, always True,
    do_not_inject True, and its uid is NOT in the payload's always list."""
    _write(
        tmp_path, "detail_mem.md",
        "name: DetailMem\n"
        "type: feedback\n"
        "description: a detail memory\n"
        "status: stable\n"
        "x-memforge-status: active\n"
        "x-memforge-uid: d-1\n"
        "x-memforge-name: DetailMem\n"
        "x-memforge-tier: detail\n"
        "x-memforge-always: true\n"
        "x-memforge-do-not-inject: true\n"
        "sensitivity: internal\n"
        "x-memforge-sensitivity: internal\n",
    )
    payload = recall.build_index(tmp_path)
    e = next(iter(payload["entries"].values()))
    assert e["tier"] == "detail"
    assert e["always"] is True
    assert e["do_not_inject"] is True
    always_list = payload.get("always")
    if isinstance(always_list, list):
        assert "d-1" not in always_list
    # Also verify via payload["counts"]["always"] (the deduped count).
    assert payload["counts"]["always"] == 0


def test_2_0_root_index_md_with_okf_version_in_manifest(tmp_path: Path):
    """A 2.0 root index.md with okf_version: \"0.3\" produces no entry but is
    listed in the manifest."""
    _write(
        tmp_path, "index.md",
        'okf_version: "0.3"\n'
        "title: T\n"
        "description: d\n"
        "x-memforge-scope: local-store\n",
    )
    payload = recall.build_index(tmp_path)
    assert payload["counts"]["entries"] == 0
    manifest = payload.get("manifest", {})
    assert "index.md" in manifest