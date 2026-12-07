"""Tests for export_okf: output content, destination, failure handling.

Part 2 of 2. Every test builds a store under tmp_path / "store" with
build_store and exports to tmp_path / "out".  See SPEC.md "Export operation".
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from memforge import frontmatter
from memforge.export import export_okf, ExportError, ExportResult, COPIED_KEYS

from tests.export_support import mem, build_store, read_tree, tree_text


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _export(tmp_path, mems, **kw):
    """Build store, export, return (ExportResult, out_dir)."""
    store = tmp_path / "store"
    out = tmp_path / "out"
    build_store(store, mems)
    result = export_okf(store, out, **kw)
    return result, out


def _fm(text):
    """Parse frontmatter from text."""
    return frontmatter.parse(text)[0]


# ---------------------------------------------------------------------------
# 10. copied keys
# ---------------------------------------------------------------------------


def test_10_copied_keys(tmp_path):
    """Exported frontmatter keys are a subset of COPIED_KEYS and sensitive
    fields are absent."""
    fm_dict, body = mem(
        "mem-2026-01-01-alpha-note",
        name="Alpha Note",
        sens="internal",
        access="internal",
        status="active",
        tier="index",
        type_="project",
        aliases=["alpha-fallback"],
        extra={"owner": "team"},
    )
    _result, out = _export(tmp_path, {"alpha.md": (fm_dict, body)}, tier="internal", to_own_tools=True)

    data = (out / "alpha.md").read_bytes().decode("utf-8")
    parsed = _fm(data)
    output_keys = set(parsed.keys())

    # All output keys are in COPIED_KEYS
    assert output_keys.issubset(set(COPIED_KEYS)), (
        f"Keys {output_keys - set(COPIED_KEYS)} not in COPIED_KEYS"
    )

    # Expected present keys
    assert parsed.get("type") == "project"
    assert parsed.get("title") == "Alpha Note"
    assert parsed.get("description") == "About Alpha Note"
    assert parsed.get("tags") == ["t"]
    assert parsed.get("status") == "stable"
    assert parsed.get("x-memforge-uid") == "mem-2026-01-01-alpha-note"
    assert parsed.get("x-memforge-tier") == "index"
    assert parsed.get("owner") is None

    # These keys must NOT appear in output
    tree = tree_text(out)
    for forbidden in ("sensitivity", "access", "owner", "x-memforge-name", "x-memforge-owner"):
        assert forbidden not in tree, f"Forbidden key {forbidden!r} found in output tree"


# ---------------------------------------------------------------------------
# 11. file set
# ---------------------------------------------------------------------------


def test_11_file_set(tmp_path):
    """Only included memories and generated index files appear in the output."""
    fm1, body1 = mem("mem-2026-01-01-alpha-note", name="Alpha Note")
    fm2, body2 = mem("mem-2026-01-01-beta-note", name="Beta Note")
    store = tmp_path / "store"
    build_store(store, {"alpha.md": (fm1, body1), "beta.md": (fm2, body2)})

    # Extra files in the store that should NOT appear in the output
    (store / "MEMORY.md").write_bytes(b"# Store root marker\n")
    (store / "notes.md").write_bytes(b"no frontmatter here\n")
    (store / ".memforge").mkdir(exist_ok=True)
    (store / ".memforge" / "x.md").write_bytes(b"# hidden config\n")
    (store / "assets").mkdir(exist_ok=True)
    (store / "assets" / "logo.png").write_bytes(b"PNG")
    (store / ".secret").mkdir(exist_ok=True)
    (store / ".secret" / "h.md").write_bytes(b"# secret\n")
    (store / "index.md").write_bytes(
        b"---\nuid: mem-2026-01-01-index-note\ntype: project\nname: Index Title\n"
        b"description: Index desc\ntier: index\n---\nBody.\n"
    )
    (store / "Log.md").write_bytes(
        b"---\nuid: mem-2026-01-01-log-note\ntype: project\nname: Log Title\n"
        b"description: Log desc\ntier: index\n---\nBody.\n"
    )

    out = tmp_path / "out"
    export_okf(store, out)

    tree = read_tree(out)
    out_paths = set(tree.keys())

    # Included memories appear
    assert "alpha.md" in out_paths
    assert "beta.md" in out_paths

    # None of the extra files appear
    for unwanted in ("MEMORY.md", "notes.md", ".memforge/x.md", ".memforge/config.yaml",
                     "assets/logo.png", ".secret/h.md", "Log.md"):
        assert unwanted not in out_paths, f"Unexpected output file: {unwanted}"

    assert out_paths == {"alpha.md", "beta.md", "index.md"}
    assert not any(p.casefold() == "log.md" for p in out_paths)
    index_text = tree["index.md"].decode("utf-8")
    assert "x-memforge-scope: export" in index_text
    assert "Index Title" not in index_text
    assert "Index desc" not in index_text


# ---------------------------------------------------------------------------
# 12. redaction
# ---------------------------------------------------------------------------


def test_12_redaction(tmp_path):
    """A body that names a left-out memory's uid and stem has those withheld
    while the body's own uid stays."""
    left_out_uid = "mem-2026-01-01-restricted-plan"
    left_out_stem = "restricted-plan"
    own_uid = "mem-2026-01-01-alpha-note"
    own_stem = "alpha-note"

    fm_incl, body_incl = mem(own_uid, name="Alpha Note", body=(
        f"Title: {own_uid}\n"
        f"The left-out uid is {left_out_uid}.\n"
        f"Its stem is {left_out_stem}.\n"
        f"Also percent-encoded: %72%65%73%74%72%69%63%74%65%64-%70%6c%61%6e\n"
        f"OneWordFree is untouched.\n"
        f"```\n"
        f"code block with {left_out_uid} mention\n"
        f"```\n"
        f"Body.\n"
    ))
    fm_excl, body_excl = mem(left_out_uid, name="Restricted Plan", sens="restricted")

    store = tmp_path / "store"
    build_store(store, {"alpha.md": (fm_incl, body_incl), "restricted-plan.md": (fm_excl, body_excl)})
    out = tmp_path / "out"
    export_okf(store, out)

    out_text = (out / "alpha.md").read_bytes().decode("utf-8")

    # Own uid stays
    assert own_uid in out_text

    # Left-out uid and stem are withheld
    assert left_out_uid not in out_text
    assert left_out_stem not in out_text

    # Percent-encoded left-out uid is gone
    assert "%72%65%73%74%72%69%63%74%65%64-%70%6c%61%6e" not in out_text

    # One-word free text is untouched
    assert "OneWordFree" in out_text

    # tree_text contains none of the excluded tokens
    tree = tree_text(out)
    assert left_out_uid not in tree
    assert left_out_stem not in tree


# ---------------------------------------------------------------------------
# 13. links
# ---------------------------------------------------------------------------


def test_13_links(tmp_path):
    """Links to included targets stay; links to excluded targets are
    converted to plain text; external links and code blocks are untouched;
    reference definitions targeting excluded files are removed."""
    included_uid = "mem-2026-01-01-pub-two"
    excluded_uid = "mem-2026-01-01-secret-note"

    fm_pub, body_pub = mem(included_uid, name="Public Two", body="Body.\n")
    fm_secret, body_secret = mem(excluded_uid, name="Secret Note", body="Body.\n", sens="restricted")
    fm_alpha, body_alpha = mem(
        "mem-2026-01-01-alpha-note",
        name="Alpha Note",
        body=(
            "[kept](pub-two.md)\n"
            "[gone](secret-note.md)\n"
            "[ext](https://example.com/x)\n"
            "![excluded-image](secret-note.md)\n"
            "[[pub-two|Two]]\n"
            "[[secret-note|Hidden]]\n"
            f"[m1](mem:{included_uid})\n"
            f"[m2](mem:{excluded_uid})\n"
            "[ref-label]\n\n"
            "[ref-label]: secret-note.md\n"
            "```\n"
            "[code-link](secret-note.md)\n"
            "```\n"
        ),
    )

    store = tmp_path / "store"
    build_store(store, {
        "alpha.md": (fm_alpha, body_alpha),
        "pub-two.md": (fm_pub, body_pub),
        "secret-note.md": (fm_secret, body_secret),
    })
    out = tmp_path / "out"
    export_okf(store, out)
    text = (out / "alpha.md").read_bytes().decode("utf-8")
    # The output body (after frontmatter)
    sep = "---\n"
    body_exported = text
    idx = text.find(sep)
    if idx >= 0:
        idx2 = text.find(sep, idx + len(sep))
        if idx2 >= 0:
            body_exported = text[idx2 + len(sep):]

    EXPECTED = (
        "[kept](pub-two.md)\n"
        "gone\n"
        "[ext](https://example.com/x)\n"
        "excluded-image\n"
        "[[pub-two|Two]]\n"
        "Hidden\n"
        "[m1](mem:mem-2026-01-01-pub-two)\n"
        "m2\n"
        "ref-label\n"
        "\n"
        "```\n"
        "[code-link]([withheld].md)\n"
        "```\n"
    )
    assert body_exported == EXPECTED


# ---------------------------------------------------------------------------
# 14. determinism and bytes
# ---------------------------------------------------------------------------


def test_14_determinism(tmp_path):
    """Two exports of the same store give identical output trees; no CR
    in any output file; a memory with CRLF line endings still exports
    cleanly."""
    fm1, body1 = mem("mem-2026-01-01-alpha-note", name="Alpha Note",
                     body="Line 1\nLine 2\nBody.\n")
    fm2, body2 = mem("mem-2026-01-01-beta-note", name="Beta Note",
                     body="CRLF\r\nline\r\n")
    mems = {"alpha.md": (fm1, body1), "beta.md": (fm2, body2)}

    store = tmp_path / "store"
    out_a = tmp_path / "out_a"
    out_b = tmp_path / "out_b"
    build_store(store, mems)
    # Write beta.md with CRLF line endings
    path_beta = store / "beta.md"
    path_beta.write_bytes(
        b"---\nuid: mem-2026-01-01-beta-note\ntype: project\nname: Beta Note\n"
        b"description: About Beta Note\ntier: index\n---\r\nCRLF\r\nline\r\n"
    )
    export_okf(store, out_a)
    export_okf(store, out_b)

    tree_a = read_tree(out_a)
    tree_b = read_tree(out_b)

    assert tree_a == tree_b, "Two exports differ"

    # No CR in any output file
    for rel, data in tree_a.items():
        assert b"\r" not in data, f"CR found in {rel}"


# ---------------------------------------------------------------------------
# 15. destination
# ---------------------------------------------------------------------------


def _make_valid_store(tmp_path):
    store = tmp_path / "store"
    fm, body = mem("mem-2026-01-01-alpha-note", name="Alpha Note")
    build_store(store, {"alpha.md": (fm, body)})
    return store


def test_15_dest_not_empty(tmp_path):
    """Non-empty existing dest -> code dest_not_empty."""
    store = _make_valid_store(tmp_path)
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "some_file.txt").write_bytes(b"stuff")
    with pytest.raises(ExportError) as exc:
        export_okf(store, out)
    assert exc.value.code == "dest_not_empty"


def test_15_dest_not_directory(tmp_path):
    """A dest that is an existing file -> dest_not_directory."""
    store = _make_valid_store(tmp_path)
    out = tmp_path / "out"
    out.write_bytes(b"i am a file")
    with pytest.raises(ExportError) as exc:
        export_okf(store, out)
    assert exc.value.code == "dest_not_directory"


def test_15_dest_parent_missing(tmp_path):
    """Missing parent -> dest_parent_missing."""
    store = _make_valid_store(tmp_path)
    out = tmp_path / "missing_parent" / "out"
    with pytest.raises(ExportError) as exc:
        export_okf(store, out)
    assert exc.value.code == "dest_parent_missing"


def test_15_dest_inside_store(tmp_path):
    """Dest inside the source folder -> dest_inside_store."""
    store = _make_valid_store(tmp_path)
    out = store / "sub"
    with pytest.raises(ExportError) as exc:
        export_okf(store, out)
    assert exc.value.code == "dest_inside_store"
    assert not out.exists()


def test_15_dest_inside_store_memory_md(tmp_path):
    """Dest inside a folder that holds MEMORY.md and .memforge -> dest_inside_store."""
    store = _make_valid_store(tmp_path)
    # Create a sibling folder that has MEMORY.md and .memforge
    sibling = tmp_path / "other_store"
    sibling.mkdir(parents=True, exist_ok=True)
    (sibling / "MEMORY.md").write_bytes(b"# marker\n")
    (sibling / ".memforge").mkdir(parents=True, exist_ok=True)
    (sibling / ".memforge" / "config.yaml").write_bytes(b"spec_version: '2.0.0'\n")
    out = sibling / "export"
    # This should be refused because out is inside a store root (sibling)
    with pytest.raises(ExportError) as exc:
        export_okf(store, out)
    assert exc.value.code == "dest_inside_store"


def test_15_dest_under_bare_memforge_allowed(tmp_path):
    """Dest under a folder that merely contains .memforge/ but no MEMORY.md
    and no config is allowed."""
    store = _make_valid_store(tmp_path)
    base = tmp_path / "bare_memforge_parent"
    base.mkdir(parents=True, exist_ok=True)
    (base / ".memforge").mkdir(parents=True, exist_ok=True)
    out = base / "export"
    # Should succeed
    result = export_okf(store, out)
    assert result.included == 1


def test_15_dest_in_git_tree(tmp_path):
    """Dest under a temp folder containing a .git directory -> dest_in_git_tree."""
    store = _make_valid_store(tmp_path)
    git_repo = tmp_path / "git_repo"
    git_repo.mkdir(parents=True, exist_ok=True)
    (git_repo / ".git").mkdir(parents=True, exist_ok=True)
    out = git_repo / "export"
    with pytest.raises(ExportError) as exc:
        export_okf(store, out)
    assert exc.value.code == "dest_in_git_tree"


def test_15_dest_in_git_tree_allowed(tmp_path):
    """into_git=True allows dest inside a git tree."""
    store = _make_valid_store(tmp_path)
    git_repo = tmp_path / "git_repo"
    git_repo.mkdir(parents=True, exist_ok=True)
    (git_repo / ".git").mkdir(parents=True, exist_ok=True)
    out = git_repo / "export"
    result = export_okf(store, out, into_git=True)
    assert result.included == 1


def test_15_dest_is_link(tmp_path):
    """A symlinked dest is refused with dest_is_link (skip if unsupported)."""
    store = _make_valid_store(tmp_path)
    target = tmp_path / "target"
    target.mkdir(parents=True, exist_ok=True)
    link = tmp_path / "link_out"
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("symlink not supported on this platform")
    with pytest.raises(ExportError) as exc:
        export_okf(store, link)
    assert exc.value.code == "dest_is_link"


def test_15_dest_empty_works(tmp_path):
    """An existing empty dest works and is the export location."""
    store = _make_valid_store(tmp_path)
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)
    result = export_okf(store, out)
    assert result.included == 1
    assert (out / "alpha.md").exists()


# ---------------------------------------------------------------------------
# 16. failure cleanup
# ---------------------------------------------------------------------------


def test_16_failure_cleanup_pre_existing(tmp_path):
    """Monkeypatch verify_export_tree to fail; export raises
    output_check_failed; pre-existing empty dest is emptied."""
    import memforge.export as mex

    fm, body = mem("mem-2026-01-01-alpha-note", name="Alpha Note")
    store = tmp_path / "store"
    build_store(store, {"alpha.md": (fm, body)})
    out = tmp_path / "out"
    out.mkdir(parents=True, exist_ok=True)

    original = mex.verify_export_tree

    def fail_verify(root):
        return {"output_dlp": 1}

    mex.verify_export_tree = fail_verify
    try:
        with pytest.raises(ExportError) as exc:
            export_okf(store, out)
        assert exc.value.code == "output_check_failed"
        assert exc.value.counts.get("output_dlp") == 1
        # Pre-existing empty dest still exists but is empty
        assert out.is_dir()
        assert list(out.iterdir()) == []
    finally:
        mex.verify_export_tree = original


def test_16_failure_cleanup_new_dest(tmp_path):
    """Monkeypatch verify_export_tree to fail; a newly created dest is
    removed."""
    import memforge.export as mex

    fm, body = mem("mem-2026-01-01-alpha-note", name="Alpha Note")
    store = tmp_path / "store"
    build_store(store, {"alpha.md": (fm, body)})
    out = tmp_path / "out"  # does not exist yet

    original = mex.verify_export_tree

    def fail_verify(root):
        return {"output_dlp": 1}

    mex.verify_export_tree = fail_verify
    try:
        with pytest.raises(ExportError) as exc:
            export_okf(store, out)
        assert exc.value.code == "output_check_failed"
        # Dest was created by export but should be gone after cleanup
        assert not out.exists()
    finally:
        mex.verify_export_tree = original


# ---------------------------------------------------------------------------
# 17. independent leak check
# ---------------------------------------------------------------------------


def test_17_leak_check(tmp_path):
    """When redact is the identity function, a body that names a left-out
    uid triggers output_check_failed with a leak count, and the dest is
    removed."""
    import memforge.export as mex

    left_out_uid = "mem-2026-01-01-secret-note"
    fm_incl, body_incl = mem(
        "mem-2026-01-01-alpha-note", name="Alpha Note",
        body=f"This mentions {left_out_uid}.\nBody.\n"
    )
    fm_excl, body_excl = mem(left_out_uid, name="Secret Note", sens="restricted")

    store = tmp_path / "store"
    build_store(store, {"alpha.md": (fm_incl, body_incl), "secret.md": (fm_excl, body_excl)})
    out = tmp_path / "out"

    # Normal export with real redact leaves the left-out memory's uid out
    export_okf(store, tmp_path / "normal_out")
    normal_text = (tmp_path / "normal_out" / "alpha.md").read_bytes().decode("utf-8")
    assert left_out_uid not in normal_text

    original_redact = mex.redact

    def identity_redact(text, names):
        return text

    mex.redact = identity_redact
    try:
        with pytest.raises(ExportError) as exc:
            export_okf(store, out)
        assert exc.value.code == "output_check_failed"
        counts = exc.value.counts
        assert "output_leak" in counts or "output_uid" in counts
        # Newly created dest is removed
        assert not out.exists()
    finally:
        mex.redact = original_redact


# ---------------------------------------------------------------------------
# 18. messages
# ---------------------------------------------------------------------------


def test_18_messages(tmp_path):
    """str(exc) of every ExportError contains no fixture identifiers;
    result.left_out keys are only reason codes; left_out_items holds
    (relpath, reason) pairs sorted."""
    store = tmp_path / "store"
    out = tmp_path / "out"
    fm, body = mem("mem-2026-01-01-alpha-note", name="Alpha Note", sens="public")
    fm2, body2 = mem("mem-2026-01-01-secret-note", name="Secret Note", sens="internal")
    build_store(store, {"alpha.md": (fm, body), "secret.md": (fm2, body2)})

    result = export_okf(store, out, tier="public")

    # left_out keys are only reason codes (e.g. "over_tier")
    assert all(isinstance(k, str) and k == "over_tier" for k in result.left_out)
    assert result.left_out.get("over_tier", 0) >= 1
    # left_out_items holds (relpath, reason) sorted
    items = result.left_out_items
    assert all(isinstance(r, str) for _, r in items)
    assert items == tuple(sorted(items))

    # str(exc) of ExportError contains no uids, stems or titles
    forbidden_identifiers = [
        "mem-2026-01-01-alpha-note", "mem-2026-01-01-secret-note",
        "Alpha Note", "Secret Note", "alpha", "secret"
    ]
    out2 = tmp_path / "out2"
    # Trigger dest_not_empty
    out2.mkdir(parents=True, exist_ok=True)
    (out2 / "x.txt").write_bytes(b"x")
    with pytest.raises(ExportError) as exc:
        export_okf(store, out2)
    msg = str(exc.value)
    for ident in forbidden_identifiers:
        assert ident not in msg, f"Identifier {ident!r} leaked into str(exc)"


def test_18_str_exc_for_checks(tmp_path):
    """ExportError from output_check_failed has no fixture identifiers in
    its str()."""
    import memforge.export as mex

    store = tmp_path / "store"
    out = tmp_path / "out"
    fm, body = mem("mem-2026-01-01-alpha-note", name="Alpha Note")
    fm2, body2 = mem("mem-2026-01-01-secret-note", name="Secret Note")
    build_store(store, {"alpha.md": (fm, body), "secret.md": (fm2, body2)})

    original = mex.verify_export_tree

    def fail_verify(root):
        return {"output_dlp": 1}

    mex.verify_export_tree = fail_verify
    try:
        with pytest.raises(ExportError) as exc:
            export_okf(store, out)
        msg = str(exc.value)
        for ident in ("mem-2026-01-01-alpha-note", "mem-2026-01-01-secret-note",
                       "Alpha Note", "Secret Note"):
            assert ident not in msg, f"Identifier {ident!r} leaked into str(exc)"
    finally:
        mex.verify_export_tree = original


# ---------------------------------------------------------------------------
# 19. 1.x and 2.0 sources
# ---------------------------------------------------------------------------


def test_19_one_point_x_and_two_oh(tmp_path):
    """The same memories exported as 1.0-form and as 2.0-form give outputs
    with identical frontmatter keys."""
    fm, body = mem(
        "mem-2026-01-01-alpha-note", name="Alpha Note",
        sens="public", status="active", tier="index", type_="project",
    )
    mems = {"alpha.md": (fm, body)}

    # Export as 1.0
    store_1 = tmp_path / "store_1"
    out_1 = tmp_path / "out_1"
    build_store(store_1, mems, two_oh=False)
    export_okf(store_1, out_1)

    # Export as 2.0
    store_2 = tmp_path / "store_2"
    out_2 = tmp_path / "out_2"
    build_store(store_2, mems, two_oh=True)
    export_okf(store_2, out_2)

    data_1 = (out_1 / "alpha.md").read_bytes().decode("utf-8")
    data_2 = (out_2 / "alpha.md").read_bytes().decode("utf-8")
    fm_1 = _fm(data_1)
    fm_2 = _fm(data_2)

    assert set(fm_1.keys()) == set(fm_2.keys()), (
        f"Key set differs: 1.0={set(fm_1.keys())} vs 2.0={set(fm_2.keys())}"
    )
    for key in fm_1:
        assert fm_1[key] == fm_2[key], (
            f"Value differs for key {key}: {fm_1[key]} != {fm_2[key]}"
        )


# ---------------------------------------------------------------------------
# 20. case collision
# ---------------------------------------------------------------------------


def test_20_case_collision(tmp_path):
    """Two files differing only by case are both left out with
    case_collision (skip when the filesystem cannot hold both)."""
    store = tmp_path / "store"
    store.mkdir(parents=True, exist_ok=True)

    # Try to create both files
    (store / "Case-One.md").write_bytes(
        b"---\nuid: mem-2026-01-01-Case-alpha\ntype: project\nname: Case Alpha\n"
        b"description: Case One\ntier: index\n---\nBody.\n"
    )
    second = store / "case-one.md"
    second.write_bytes(
        b"---\nuid: mem-2026-01-01-case-alpha\ntype: project\nname: Other Case Alpha\n"
        b"description: Other Case Alpha\ntier: index\n---\nBody.\n"
    )
    # Skip if the filesystem collapsed the two files into one
    names = [n for n in os.listdir(store) if n.casefold() == "case-one.md"]
    if len(names) != 2:
        pytest.skip("case-insensitive filesystem")

    out = tmp_path / "out"
    result = export_okf(store, out)
    # Both memories are left out with case_collision
    assert result.included == 0
    assert "case_collision" in result.left_out
    assert result.left_out["case_collision"] == 2
    # No output memory files
    tree = read_tree(out)
    for p in tree:
        assert p == "index.md" or p.startswith("index")