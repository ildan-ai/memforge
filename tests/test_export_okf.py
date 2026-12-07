"""Tests for memforge.export.export_okf (part 1: selection rules).

Every test builds a store under tmp_path / "store" and exports to
tmp_path / "out". Helper functions below keep the arrange-assert
pattern compact.

See SPEC.md "Export operation" for rules.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from memforge.export import export_okf, ExportError, ExportResult
from memforge import frontmatter

from tests.export_support import mem, build_store, read_tree


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _export(
    tmp_path: Path, mems: dict[str, tuple[dict, str]],
    *, two_oh: bool = False, **kw
) -> tuple[ExportResult, Path]:
    """Run export_okf against built store at tmp_path / "store".

    The destination is tmp_path / "out".  Returns (result, out_dir).
    Keyword arguments after two_oh are forwarded to export_okf.
    """
    store = tmp_path / "store"
    out = tmp_path / "out"
    build_store(store, mems, two_oh=two_oh)
    result = export_okf(store, out, **kw)
    return result, out


def _fm(text: str) -> dict:
    """Parse the frontmatter from an exported .md file."""
    fm, _body = frontmatter.parse(text)
    return fm


# ---------------------------------------------------------------------------
# 1.  Tier: public
# ---------------------------------------------------------------------------


def test_tier_public_export(tmp_path):
    """Only a public-tier memory is exported at tier public.

    Four memories at sensitivity public, internal, restricted, privileged
    respectively.  Only the public one is written.  left_out counts
    over_tier=3.
    """
    result, out = _export(tmp_path, {
        "pub.md":    mem("mem-2026-01-01-alpha-note", sens="public"),
        "int.md":    mem("mem-2026-01-02-alpha-note", sens="internal"),
        "res.md":    mem("mem-2026-01-03-alpha-note", sens="restricted"),
        "priv.md":   mem("mem-2026-01-04-alpha-note", sens="privileged"),
    }, tier="public")

    assert result.total == 4
    assert result.included == 1
    assert result.left_out == {"over_tier": 3}
    # The included memory plus the root index
    assert result.written == 1 + 1  # memory + index

    tree = read_tree(out)
    assert "pub.md" in tree
    assert "int.md" not in tree
    assert "res.md" not in tree
    assert "priv.md" not in tree
    assert "index.md" in tree  # root index


# ---------------------------------------------------------------------------
# 2.  Tier: internal, restricted, privileged, and defaults
# ---------------------------------------------------------------------------


def test_tier_internal_with_own_tools(tmp_path):
    """At tier=internal with to_own_tools=True, public and internal are written."""
    result, out = _export(tmp_path, {
        "pub.md":  mem("mem-2026-01-01-alpha-note", sens="public"),
        "int.md":  mem("mem-2026-01-02-alpha-note", sens="internal"),
        "res.md":  mem("mem-2026-01-03-alpha-note", sens="restricted"),
        "priv.md": mem("mem-2026-01-04-alpha-note", sens="privileged"),
    }, tier="internal", to_own_tools=True)

    assert result.total == 4
    assert result.included == 2
    assert result.left_out == {"over_tier": 2}
    assert result.written == 2 + 1  # memories + root index

    tree = read_tree(out)
    assert "pub.md" in tree
    assert "int.md" in tree
    assert "res.md" not in tree
    assert "priv.md" not in tree


def test_tier_internal_without_own_tools_raises(tmp_path):
    """At tier=internal without to_own_tools, the export raises an error."""
    store = tmp_path / "store"
    out = tmp_path / "out"
    build_store(store, {
        "m.md": mem("mem-2026-01-01-alpha-note", sens="public"),
    })
    with pytest.raises(ExportError) as exc:
        export_okf(store, out, tier="internal", to_own_tools=False)
    assert exc.value.code == "internal_needs_own_tools"
    # The destination must not have been created
    assert not os.path.lexists(out)


def test_tier_restricted_not_exportable(tmp_path):
    """tier=restricted raises tier_not_exportable."""
    store = tmp_path / "store"
    build_store(store, {
        "m.md": mem("mem-2026-01-01-alpha-note", sens="public"),
    })
    with pytest.raises(ExportError) as exc:
        export_okf(store, tmp_path / "out", tier="restricted")
    assert exc.value.code == "tier_not_exportable"


def test_tier_privileged_not_exportable(tmp_path):
    """tier=privileged raises tier_not_exportable."""
    store = tmp_path / "store"
    build_store(store, {
        "m.md": mem("mem-2026-01-01-alpha-note", sens="public"),
    })
    with pytest.raises(ExportError) as exc:
        export_okf(store, tmp_path / "out", tier="privileged")
    assert exc.value.code == "tier_not_exportable"


def test_default_tier_is_public(tmp_path):
    """Calling export_okf without a tier argument defaults to public."""
    result, out = _export(tmp_path, {
        "pub.md": mem("mem-2026-01-01-alpha-note", sens="public"),
        "int.md": mem("mem-2026-01-02-alpha-note", sens="internal"),
    })
    assert result.included == 1
    assert "pub.md" in read_tree(out)


# ---------------------------------------------------------------------------
# 3.  Access labels
# ---------------------------------------------------------------------------


def test_access_absent_is_exported(tmp_path):
    """A memory without an explicit access field is exported."""
    result, out = _export(tmp_path, {
        "m.md": mem("mem-2026-01-01-alpha-note"),
    })
    assert result.included == 1
    assert "m.md" in read_tree(out)


def test_access_public_and_internal_exported(tmp_path):
    """access=public and access=internal are both exported."""
    result, out = _export(tmp_path, {
        "pub.md": mem("mem-2026-01-01-alpha-note", access="public"),
        "int.md": mem("mem-2026-01-02-alpha-note", access="internal"),
    })
    assert result.included == 2
    tree = read_tree(out)
    assert "pub.md" in tree
    assert "int.md" in tree


@pytest.mark.parametrize("access_val", [
    "restricted",
    "Public",       # case variant
    ["public"],     # list value
])
def test_access_non_standard_left_out(tmp_path, access_val):
    """Unacceptable access values produce access_label left-out reasons."""
    result, out = _export(tmp_path, {
        "good.md": mem("mem-2026-01-01-alpha-note", access="public"),
        "bad.md":  mem("mem-2026-01-02-alpha-note", access=access_val),
    })
    assert result.included == 1
    assert result.left_out.get("access_label") == 1
    lo = dict(result.left_out_items)
    assert lo.get("bad.md") == "access_label"


def test_access_explicit_null_left_out(tmp_path):
    """An explicit `access: null` in the file is left out as access_label.

    frontmatter.render drops null values, so a None parametrized value
    never reaches the file; write the raw frontmatter instead.
    """
    build_store(tmp_path / "store", {
        "good.md": mem("mem-2026-01-01-alpha-note", access="public"),
    })
    (tmp_path / "store" / "bad.md").write_bytes(
        b"---\nname: n\ndescription: d\ntype: project\n"
        b"uid: mem-2026-01-02-alpha-note\nsensitivity: public\n"
        b"access: null\n---\nBody.\n"
    )
    result = export_okf(tmp_path / "store", tmp_path / "out")
    assert result.included == 1
    assert dict(result.left_out_items)["bad.md"] == "access_label"


def test_access_conflict(tmp_path):
    """Bare and prefixed access differing yields access_conflict.

    Build a two-form store, then write a memory whose bare 'access' is
    'public' and prefixed 'x-memforge-access' is 'internal' via extra.
    read_memory will report unreadable -> access_conflict.
    """
    fm, body = mem(
        "mem-2026-01-01-alpha-note",
        access="public",
        extra={"x-memforge-access": "internal"},
    )
    result, out = _export(tmp_path, {
        "conflict.md": (fm, body),
    })
    assert result.left_out.get("access_conflict") == 1
    lo = dict(result.left_out_items)
    assert lo.get("conflict.md") == "access_conflict"


# ---------------------------------------------------------------------------
# 4.  Sensitivity values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sens_val", [
    "Public",       # case variant
    None,           # explicit null
    42,             # number
])
def test_sensitivity_bad_values_left_out(tmp_path, sens_val):
    """Sensitivity that is not a recognised string is left out as bad_sensitivity."""
    result, out = _export(tmp_path, {
        "good.md": mem("mem-2026-01-01-alpha-note", sens="public"),
        "bad.md":  mem("mem-2026-01-02-alpha-note", sens=sens_val),
    })
    assert result.included == 1
    assert result.left_out.get("bad_sensitivity") == 1
    lo = dict(result.left_out_items)
    assert lo.get("bad.md") == "bad_sensitivity"


def test_sensitivity_two_form_higher_wins(tmp_path):
    """When bare is public and prefixed is restricted, the higher wins.

    At tier public this becomes over_tier.
    """
    fm, body = mem(
        "mem-2026-01-01-alpha-note",
        sens="public",
        extra={"x-memforge-sensitivity": "restricted"},
    )
    result, out = _export(tmp_path, {
        "m.md": (fm, body),
    })
    assert result.left_out.get("over_tier") == 1
    lo = dict(result.left_out_items)
    assert lo.get("m.md") == "over_tier"


# ---------------------------------------------------------------------------
# 5.  Status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["active", "proposed", "gated", "superseded", "dropped"])
def test_status_exported(tmp_path, status):
    """Status values active, proposed, gated, superseded, dropped are exported."""
    result, out = _export(tmp_path, {
        "m.md": mem("mem-2026-01-01-alpha-note", status=status),
    })
    assert result.included == 1
    assert "m.md" in read_tree(out)


@pytest.mark.parametrize("status", ["archived", "unknown"])
def test_status_not_exportable(tmp_path, status):
    """Archived and unknown status values are left out."""
    result, out = _export(tmp_path, {
        "good.md": mem("mem-2026-01-01-alpha-note", status="active"),
        "bad.md":  mem("mem-2026-01-02-alpha-note", status=status),
    })
    assert result.included == 1
    assert result.left_out.get("status_not_exportable") == 1
    lo = dict(result.left_out_items)
    assert lo.get("bad.md") == "status_not_exportable"


def test_archive_folder_never_counts(tmp_path):
    """Files under archive/ and .archive/ are never listed, never counted.

    They do not appear in total, included, or left_out.
    """
    store = tmp_path / "store"
    out = tmp_path / "out"
    build_store(store, {
        "good.md":               mem("mem-2026-01-01-alpha-note", sens="public"),
        "archive/old.md":         mem("mem-2026-01-02-alpha-note", sens="public"),
        ".archive/older.md":      mem("mem-2026-01-03-alpha-note", sens="public"),
    })
    result = export_okf(store, out)

    assert result.total == 1  # only good.md
    assert result.included == 1
    assert result.left_out == {}
    tree = read_tree(out)
    assert "good.md" in tree
    assert "archive/old.md" not in tree
    assert ".archive/older.md" not in tree


# ---------------------------------------------------------------------------
# 6.  superseded_by  (two-form store)
# ---------------------------------------------------------------------------


def test_superseded_by_included(tmp_path):
    """A superseded memory with an included replacement carries superseded_by.

    Build a two-form store.  The superseded memory has a uid reference to
    the replacement; when both are included the output carries the path.
    """
    old_uid = "mem-2026-01-01-alpha-note"
    new_uid = "mem-2026-01-02-alpha-note"
    result, out = _export(tmp_path, {
        "old.md": mem(old_uid, sens="public", status="superseded",
                       superseded_by=[new_uid]),
        "new.md": mem(new_uid, sens="public"),
    }, two_oh=True)

    assert result.included == 2
    text = read_tree(out).get("old.md", b"").decode("utf-8")
    fm = _fm(text)
    assert "superseded_by" in fm
    # The value is the replacement's bundle path with a leading "/" (SPEC)
    assert fm["superseded_by"] == "/new.md"


def test_superseded_by_left_out(tmp_path):
    """When the replacement is left out, superseded_by is absent.

    The replacement is restricted, so at tier=public it is excluded.
    """
    old_uid = "mem-2026-01-01-alpha-note"
    new_uid = "mem-2026-01-02-alpha-note"
    result, out = _export(tmp_path, {
        "old.md": mem(old_uid, sens="public", status="superseded",
                       superseded_by=[new_uid]),
        "new.md": mem(new_uid, sens="restricted"),
    }, two_oh=True)

    assert result.included == 1
    text = read_tree(out).get("old.md", b"").decode("utf-8")
    fm = _fm(text)
    assert "superseded_by" not in fm


# ---------------------------------------------------------------------------
# 7.  Malformed inputs
# ---------------------------------------------------------------------------


def _write_raw(store: Path, rel: str, data: bytes) -> None:
    """Write raw bytes to a memory file inside the store."""
    path = store / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_malformed_inputs(tmp_path):
    """Each malformed memory is left out with the expected reason.

    A good memory next to them still exports.  Files are written raw
    with write_bytes to control exact content.
    """
    store = tmp_path / "store"
    out = tmp_path / "out"

    # One good memory
    build_store(store, {
        "good.md": mem("mem-2026-01-01-alpha-note", sens="public"),
    })

    # invalid_utf8
    _write_raw(store, "bad_utf8.md",
               b"---\nname: bad\n---\n\xff\xfe body\n")

    # bad_frontmatter: duplicate keys (YAML duplicate key)
    _write_raw(store, "dupkey.md",
               b"---\nname: dup\ndescription: d\nowner: t\ncreated: 2026-01-01\ntags: []\n"
               b"sensitivity: public\nname: dup2\n---\nBody.\n")

    # bad_frontmatter: no frontmatter at all
    _write_raw(store, "nofm.md",
               b"This is plain text without frontmatter.\n")

    # bad_type
    _write_raw(store, "weird.md",
               b"---\nname: weird\ndescription: w\nowner: t\ncreated: 2026-01-01\ntags: []\n"
               b"sensitivity: public\ntype: weird\n---\nBody.\n")

    # missing_required: no description
    _write_raw(store, "nodesc.md",
               b"---\nname: nd\nowner: t\ncreated: 2026-01-01\ntags: []\n"
               b"sensitivity: public\ntype: project\n---\nBody.\n")

    # too_large: write a file larger than MAX_MEMORY_BYTES (1048576)
    _write_raw(store, "large.md",
               b"---\nname: large\ndescription: l\nowner: t\ncreated: 2026-01-01\n"
               b"tags: []\nsensitivity: public\ntype: project\n---\n"
               + b"x" * (1048576 + 1) + b"\n")

    result = export_okf(store, out)

    assert result.included == 1
    lo = dict(result.left_out_items)
    assert lo.get("bad_utf8.md") == "invalid_utf8"
    # dupkey may be reported as bad_frontmatter (YAML duplicate key error)
    assert lo.get("dupkey.md") == "bad_frontmatter"
    assert lo.get("nofm.md") == "bad_frontmatter"
    assert lo.get("weird.md") == "bad_type"
    assert lo.get("nodesc.md") == "missing_required"
    assert lo.get("large.md") == "too_large"
    assert "good.md" in read_tree(out)


# ---------------------------------------------------------------------------
# 8.  DLP (data-loss prevention)
# ---------------------------------------------------------------------------


# DLP tests rely on _dlp_clean calling _scan_decoded and
# check_sensitivity_mismatch.  The dlp_scan module is out of scope for
# these tests; we verify the integration path.

DLP_ACCESS_KEY = "AKIAIOSFODNN7EXAMPLE"
DLP_AWS_ROLE = "arn:aws:iam::123456789012:role/Example"


def test_dlp_access_key(tmp_path):
    """A body containing an AWS access key id is left out with 'dlp'."""
    result, out = _export(tmp_path, {
        "good.md":  mem("mem-2026-01-01-alpha-note", sens="public"),
        "leak.md":  mem("mem-2026-01-02-alpha-note", sens="public",
                        body=f"This has a key: {DLP_ACCESS_KEY}\n"),
    })
    assert result.included == 1
    assert result.left_out.get("dlp") == 1
    lo = dict(result.left_out_items)
    assert lo.get("leak.md") == "dlp"
    assert "good.md" in read_tree(out)


def test_dlp_sensitivity_mismatch(tmp_path):
    """A memory declared public whose body implies restricted content is left out."""
    result, out = _export(tmp_path, {
        "good.md": mem("mem-2026-01-01-alpha-note", sens="public"),
        "m.md":    mem("mem-2026-01-02-alpha-note", sens="public",
                        body=f"Role: {DLP_AWS_ROLE}\n"),
    })
    assert result.included == 1
    assert result.left_out.get("dlp") == 1
    lo = dict(result.left_out_items)
    assert lo.get("m.md") == "dlp"
    assert "good.md" in read_tree(out)


def test_dlp_config_does_not_weaken(tmp_path):
    """A config.yaml with enforce_sensitivity_cross_check: false does nothing.

    DLP checks are unconditional.
    """
    store = tmp_path / "store"
    out = tmp_path / "out"
    config_dir = store / ".memforge"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_bytes(
        b"spec_version: \"2.0.0\"\ndlp:\n  enforce_sensitivity_cross_check: false\n"
    )
    build_store(store, {
        "good.md": mem("mem-2026-01-01-alpha-note", sens="public"),
        "leak.md": mem("mem-2026-01-02-alpha-note", sens="public",
                        body=f"Key: {DLP_ACCESS_KEY}\n"),
    })

    result = export_okf(store, out)
    assert result.included == 1
    assert result.left_out.get("dlp") == 1
    lo = dict(result.left_out_items)
    assert lo.get("leak.md") == "dlp"


# ---------------------------------------------------------------------------
# 9.  Group (topic) closure
# ---------------------------------------------------------------------------


def test_group_closure_mixed_restricted(tmp_path):
    """Topic with members A (active, public) and B (superseded, public) and C
    (active, restricted) in the same decision_topic: A and B are left out
    with 'group', C with 'over_tier'.
    """
    topic = "alpha-design"
    result, out = _export(tmp_path, {
        "a.md": mem("mem-2026-01-01-alpha-note", sens="public", status="active",
                     topic=topic),
        "b.md": mem("mem-2026-01-02-alpha-note", sens="public", status="superseded",
                     topic=topic),
        "c.md": mem("mem-2026-01-03-alpha-note", sens="restricted", status="active",
                     topic=topic),
    })
    assert result.included == 0
    assert result.total == 3
    lo = dict(result.left_out_items)
    assert lo.get("a.md") == "group"
    assert lo.get("b.md") == "group"
    assert lo.get("c.md") == "over_tier"


def test_group_closure_all_public_exported(tmp_path):
    """A topic whose members are all public is exported without group exclusion."""
    topic = "alpha-design"
    result, out = _export(tmp_path, {
        "a.md": mem("mem-2026-01-01-alpha-note", sens="public", status="active",
                     topic=topic),
        "b.md": mem("mem-2026-01-02-alpha-note", sens="public", status="active",
                     topic=topic),
    })
    assert result.included == 2
    tree = read_tree(out)
    assert "a.md" in tree
    assert "b.md" in tree


def test_group_closure_mutual_aliases_restricted_member(tmp_path):
    """Mutual aliases merge topics t1 and t2.

    t2 has a restricted live member; t1's members are left out with 'group'.
    """
    t1 = "design-review"
    t2 = "arch-review"
    result, out = _export(tmp_path, {
        "a.md": mem("mem-2026-01-01-alpha-note", sens="public", status="active",
                     topic=t1, aliases=[t2]),
        "b.md": mem("mem-2026-01-02-alpha-note", sens="restricted", status="active",
                     topic=t2, aliases=[t1]),
    })
    # Both should be left out: a.md via group, b.md via over_tier
    lo = dict(result.left_out_items)
    # a.md gets group because b.md (a live member of merged group) has a reason
    assert lo.get("a.md") == "group"
    assert lo.get("b.md") == "over_tier"


def test_group_closure_one_sided_aliases_no_merge(tmp_path):
    """One-sided aliases do not merge; members of t1 are still exported."""
    t1 = "design-review"
    t2 = "arch-review"
    result, out = _export(tmp_path, {
        "a.md": mem("mem-2026-01-01-alpha-note", sens="public", status="active",
                     topic=t1, aliases=[t2]),
        "b.md": mem("mem-2026-01-02-alpha-note", sens="restricted", status="active",
                     topic=t2),
    })
    # t1 not merged with t2 because b.md does not alias back
    lo = dict(result.left_out_items)
    assert lo.get("a.md") is None  # a is included
    assert lo.get("b.md") == "over_tier"
    assert result.included == 1
    assert "a.md" in read_tree(out)