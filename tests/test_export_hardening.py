"""Hardening tests for the export path: redactor scale, link conversion,
uid-map safety, superseded resolution, naive-filter equivalence, and
hardening checks (junction refusal, cleanup reporting, pattern caching).

All inputs are synthetic; no real identifiers, tool names or machine paths
appear anywhere. See SPEC.md "Export operation".
"""

from __future__ import annotations

import os
import random
import time

import pytest

from memforge import frontmatter as fm_mod
from memforge.export import (
    MAX_BRACKETS,
    UID_FORM,
    ExportError,
    Names,
    _leak_spans,
    _name_pattern,
    convert_links,
    export_okf,
    redact,
)

from tests.export_support import build_store, mem, read_tree, tree_text


# ---------------------------------------------------------------------------
# 1.  _leak_spans matches a naive filter over many random inputs
# ---------------------------------------------------------------------------


def _naive_reference(decoded, names):
    """Re-derive keep and leaks exactly as _leak_spans does, then filter
    with the naive containment check ``not any(ks <= s and e <= ke ...)``.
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
        return leaks, len(leaks)
    keep.sort(key=lambda x: x[0])
    out = []
    for s, e in leaks:
        if not any(ks <= s and e <= ke for ks, ke in keep):
            out.append((s, e))
    return out, len(leaks)


TOKENS = [
    "mem-2026-01-01-aa",
    "mem-2026-01-02-bb",
    "mem-2026-01-03-cc",
    "foo-bar",
    "foo-bar-baz",
    "qux-quux",
    "x",
    "y",
]


def test_leak_spans_matches_naive_filter() -> None:
    names = Names(
        included_uids=frozenset({"mem-2026-01-01-aa"}),
        excluded_uids=frozenset({"mem-2026-01-02-bb"}),
        included_names=frozenset({"foo-bar-baz"}),
        excluded_names=frozenset({"foo-bar", "qux-quux"}),
    )
    any_kept = False
    any_dropped = False
    for seed in range(40):
        rng = random.Random(seed)
        n_words = rng.randint(30, 80)
        words = [rng.choice(TOKENS) for _ in range(n_words)]
        decoded = " ".join(words)
        got = _leak_spans(decoded, names)
        reference, raw_count = _naive_reference(decoded, names)
        assert sorted(got) == sorted(reference), f"seed={seed}"
        if got:
            any_kept = True
        if len(reference) < raw_count:
            any_dropped = True
    assert any_kept, "no seed produced a leaked span"
    assert any_dropped, "no seed exercised the keep-zone filter"


# ---------------------------------------------------------------------------
# 2.  Redact scales linearly and completes quickly
# ---------------------------------------------------------------------------


def test_redact_scales() -> None:
    text = "mem-2026-01-01-aa baz-qux foo-bar " * 20000
    names = Names(
        included_uids=frozenset({"mem-2026-01-01-aa"}),
        included_names=frozenset({"foo-bar"}),
        excluded_names=frozenset({"baz-qux"}),
    )
    t0 = time.monotonic()
    out = redact(text, names)
    elapsed = time.monotonic() - t0
    assert elapsed < 8.0, f"redact took {elapsed:.2f}s"
    assert "[withheld]" in out
    assert "baz-qux" not in out


# ---------------------------------------------------------------------------
# 3.  Link conversion with various URL schemes
# ---------------------------------------------------------------------------


def test_link_schemes() -> None:
    body = (
        "[a](file:///etc/hosts) "
        "[b](javascript:void) "
        "[c](data:text/html,x) "
        "[d](ftp://host/x) "
        "[w](C:/dir/file.md) "
        "[e](http://example.com) "
        "[f](HTTPS://example.com) "
        "[g](mailto:a@example.com)"
    )
    result = convert_links(body, "x.md", frozenset(), frozenset(), {})
    expected = (
        "a "
        "b "
        "c "
        "d "
        "w "
        "[e](http://example.com) "
        "[f](HTTPS://example.com) "
        "[g](mailto:a@example.com)"
    )
    assert result == expected


# ---------------------------------------------------------------------------
# 4.  A body exceeding MAX_BRACKETS is left out as "too_complex"
# ---------------------------------------------------------------------------


def test_too_complex_body(tmp_path) -> None:
    within = "[x] " * MAX_BRACKETS
    over = "[x] " * (MAX_BRACKETS + 1)
    mems = {
        "ok.md": mem("mem-2026-01-01-alpha", body=within),
        "complex.md": mem("mem-2026-01-02-beta", body=over),
    }
    store = tmp_path / "store"
    out = tmp_path / "out"
    build_store(store, mems)
    result = export_okf(store, out)
    assert result.left_out.get("too_complex") == 1
    assert dict(result.left_out_items)["complex.md"] == "too_complex"
    tree = read_tree(out)
    assert "ok.md" in tree


# ---------------------------------------------------------------------------
# 5.  _build_uid_map (via classify_all) does not read unbounded files; a
#     1.2 MB notes.md is left out as "too_large" while a memory exports.
# ---------------------------------------------------------------------------


def _raise(*args, **kwargs):
    raise AssertionError("folder_uid_map should not be called during export")


def test_uid_map_does_not_read_unbounded_files(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "memforge.bundle_view.folder_uid_map", _raise, raising=False
    )
    monkeypatch.setattr(
        "memforge.export.folder_uid_map", _raise, raising=False
    )
    store = tmp_path / "store"
    out = tmp_path / "out"
    header = b"---\nname: Large notes\ndescription: Just filler\ntype: reference\n---\n\n"
    store.mkdir()
    (store / "notes.md").write_bytes(header + b"a" * 1_200_000)
    mems = {
        "alpha.md": mem("mem-2026-01-01-alpha"),
    }
    build_store(store, mems)
    result = export_okf(store, out)
    assert result.left_out.get("too_large") == 1
    assert dict(result.left_out_items).get("notes.md") == "too_large"
    tree = read_tree(out)
    assert "alpha.md" in tree


# ---------------------------------------------------------------------------
# 6.  superseded_by resolves through the local uid_map even when the
#     bundle-level folder_uid_map is patched away (2.0-form store).
# ---------------------------------------------------------------------------


def test_superseded_by_still_resolves_with_local_uid_map(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "memforge.bundle_view.folder_uid_map", _raise, raising=False
    )
    monkeypatch.setattr(
        "memforge.export.folder_uid_map", _raise, raising=False
    )
    store = tmp_path / "store"
    out = tmp_path / "out"
    mems = {
        "old.md": mem(
            "mem-2026-01-01-old",
            status="superseded",
            superseded_by=["mem-2026-01-02-new"],
        ),
        "new.md": mem("mem-2026-01-02-new"),
    }
    build_store(store, mems, two_oh=True)
    result = export_okf(store, out)
    tree = read_tree(out)
    old_text = tree.get("old.md", b"").decode("utf-8") if "old.md" in tree else ""
    assert "superseded_by" in old_text
    assert "/new.md" in old_text


# ---------------------------------------------------------------------------
# 7.  A left-out memory still contributes its uid, topic and aliases to
#     the redactor even when it is left out early.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cause", ["too_complex", "too_large", "bad_type"])
def test_left_out_identity_is_withheld(tmp_path, cause):
    store = tmp_path / "store"
    out = tmp_path / "out"

    # Included memory whose body mentions the left-out memory's uid and
    # topic, so we can verify they get redacted.
    mems = {
        "alpha.md": mem(
            "mem-2026-01-01-alpha",
            body="Mentions legacy_uid_77 and secret-topic-name here.\n",
        ),
    }
    build_store(store, mems)

    # Build the left-out memory file.  Frontmatter carries the uid and
    # topic that the redactor must pick up even though the memory stays
    # behind.
    leftout_fm = {
        "name": "legacy",
        "description": "About legacy",
        "uid": "legacy_uid_77",
        "decision_topic": "secret-topic-name",
        "sensitivity": "public",
        "status": "active",
        "tier": "index",
        "type": "weird" if cause == "bad_type" else "project",
    }

    if cause == "too_large":
        rendered = fm_mod.render(leftout_fm, "").encode("utf-8")
        (store / "leftout.md").write_bytes(rendered + b"a" * 1_200_000)
    elif cause == "too_complex":
        rendered = fm_mod.render(leftout_fm, "[x] " * 4001).encode("utf-8")
        (store / "leftout.md").write_bytes(rendered)
    else:
        rendered = fm_mod.render(leftout_fm, "Normal body.\n").encode("utf-8")
        (store / "leftout.md").write_bytes(rendered)

    result = export_okf(store, out)

    assert dict(result.left_out_items).get("leftout.md") == cause
    tree = read_tree(out)
    all_text = tree_text(out)

    assert "alpha.md" in tree, "included memory must be exported"
    assert "legacy_uid_77" not in all_text, "excluded uid leaked"
    assert "secret-topic-name" not in all_text, "excluded topic name leaked"
    assert "[withheld]" in all_text, "redacted text not found"


# ---------------------------------------------------------------------------
# 8.  Junction destination is refused
# ---------------------------------------------------------------------------


def test_junction_destination_refused(tmp_path, monkeypatch) -> None:
    store = tmp_path / "store"
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(
        os.path, "isjunction",
        lambda p: os.fspath(p) == os.fspath(out),
        raising=False,
    )
    mems = {"alpha.md": mem("mem-2026-01-01-alpha")}
    build_store(store, mems)
    with pytest.raises(ExportError) as exc:
        export_okf(store, out)
    assert exc.value.code == "dest_is_link"
    # Nothing written into out
    assert not os.listdir(out)


# ---------------------------------------------------------------------------
# 9.  Cleanup failure is reported
# ---------------------------------------------------------------------------


def test_cleanup_failure_is_reported(tmp_path, monkeypatch) -> None:
    import memforge.export as mf_export
    monkeypatch.setattr(
        mf_export, "verify_export_tree", lambda root: {"output_dlp": 1}
    )
    monkeypatch.setattr(mf_export.os, "remove", lambda p: (_ for _ in ()).throw(OSError("x")))
    store = tmp_path / "store"
    out = tmp_path / "out"
    mems = {"alpha.md": mem("mem-2026-01-01-alpha")}
    build_store(store, mems)
    with pytest.raises(ExportError) as exc:
        export_okf(store, out)
    assert exc.value.code == "cleanup_failed"
    assert exc.value.counts.get("remaining", 0) >= 1
    # The written files still exist (operator can remove them)
    assert os.path.isdir(out)
    assert os.listdir(out)
    # The message names no memory
    msg = str(exc.value)
    assert "alpha" not in msg.casefold()


# ---------------------------------------------------------------------------
# 10.  _name_pattern is cached
# ---------------------------------------------------------------------------


def test_name_pattern_is_cached() -> None:
    a = _name_pattern(frozenset({"aa-bb"}))
    b = _name_pattern(frozenset({"aa-bb"}))
    assert a is b