"""Tests for memforge.cli.export and memforge.export.verify_export_tree.

Every test builds a store under tmp_path and calls the CLI or library
function directly.  All fixtures are synthetic.
"""

from __future__ import annotations

import os
import posixpath
import random
from pathlib import Path

import pytest

from memforge.cli.export import main, register, cmd
from memforge.export import export_okf, verify_export_tree

from tests.export_support import mem, build_store, read_tree


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# Two public, one restricted.
STORE_MEMS: dict[str, tuple[dict, str]] = {
    "alpha.md": mem("mem-2026-01-01-alpha-note", sens="public", name="alpha"),
    "beta.md":  mem("mem-2026-01-02-beta-note", sens="public", name="beta"),
    "gamma.md": mem("mem-2026-01-03-gamma-note", sens="restricted", name="gamma"),
}

UIDS = ["mem-2026-01-01-alpha-note", "mem-2026-01-02-beta-note",
        "mem-2026-01-03-gamma-note"]
STEMS = list(STORE_MEMS)
NAMES = ["alpha", "beta", "gamma"]

def _store(
    tmp_path: Path,
    memories: dict[str, tuple[dict, str]],
    *,
    two_oh: bool = False,
) -> Path:
    """Create a store under tmp_path / "store" and return its path."""
    return build_store(tmp_path / "store", memories, two_oh=two_oh)


def _assert_no_names(text: str, *, allow_stems: set[str] | None = None) -> None:
    """Assert that *text* contains none of the fixture identifiers."""
    for uid in UIDS:
        assert uid not in text, f"uid {uid!r} leaked into output"
    for stem in STEMS:
        if allow_stems and stem in allow_stems:
            continue
        assert stem not in text, f"stem {stem!r} leaked into output"
    for name in NAMES:
        assert name not in text, f"name {name!r} leaked into output"


def _export_clean(
    tmp_path: Path,
    memories: dict[str, tuple[dict, str]] | None = None,
) -> Path:
    """Build a store, export it, and return the destination path."""
    if memories is None:
        memories = STORE_MEMS
    store = _store(tmp_path, memories)
    out = tmp_path / "out"
    export_okf(store, out, into_git=True)
    return out


# ---------------------------------------------------------------------------
# 1.  CLI success
# ---------------------------------------------------------------------------


def test_cli_success(tmp_path, capsys):
    """Export two public memories; stdout, stderr and output tree are exact."""
    store = _store(tmp_path, STORE_MEMS)
    out = tmp_path / "out"
    ret = main(["--okf", "--to", str(out), "--path", str(store), "--into-git"])
    assert ret == 0
    captured = capsys.readouterr()
    assert captured.out == "exported 2 of 3 memories\nleft out: over_tier=1\n"
    assert captured.err == ""
    tree = read_tree(out)
    assert "alpha.md" in tree
    assert "beta.md" in tree
    assert "gamma.md" not in tree
    assert "index.md" in tree
    _assert_no_names(captured.out + captured.err)


# ---------------------------------------------------------------------------
# 2.  No --okf
# ---------------------------------------------------------------------------


def test_cli_no_okf(tmp_path, capsys):
    """Without --okf the command refuses and does not create a destination."""
    store = _store(tmp_path, STORE_MEMS)
    out = tmp_path / "out"
    ret = main(["--to", str(out), "--path", str(store)])
    assert ret == 2
    captured = capsys.readouterr()
    assert captured.err == "error: only --okf is supported\n"
    assert captured.out == ""
    assert not os.path.lexists(out)
    _assert_no_names(captured.out + captured.err)


# ---------------------------------------------------------------------------
# 3.  Tier arguments
# ---------------------------------------------------------------------------


def test_cli_tier_restricted_and_privileged(tmp_path):
    """restricted / privileged are argparse choices; they exit with code 2."""
    for bad_tier in ("restricted", "privileged"):
        with pytest.raises(SystemExit) as exc:
            main(["--okf", "--to", str(tmp_path / "x"), "--tier", bad_tier,
                  "--path", str(tmp_path / "store")])
        assert exc.value.code == 2


def test_cli_tier_internal_without_own_tools(tmp_path, capsys):
    """--tier internal without --to-own-tools returns 2."""
    store = _store(tmp_path, {"alpha.md": mem(
        "mem-2026-01-01-alpha-note", sens="internal", name="alpha")})
    out = tmp_path / "out"
    ret = main(["--okf", "--to", str(out), "--path", str(store),
                "--tier", "internal", "--into-git"])
    assert ret == 2
    captured = capsys.readouterr()
    assert captured.err == "error: internal_needs_own_tools\n"
    assert captured.out == ""
    assert not os.path.lexists(out)
    _assert_no_names(captured.out + captured.err)


def test_cli_tier_internal_with_own_tools(tmp_path, capsys):
    """--tier internal --to-own-tools exports an internal memory."""
    store = _store(tmp_path, {
        "alpha.md": mem("mem-2026-01-01-alpha-note", sens="internal",
                        name="alpha"),
    })
    out = tmp_path / "out"
    ret = main(["--okf", "--to", str(out), "--path", str(store),
                "--tier", "internal", "--to-own-tools", "--into-git"])
    assert ret == 0
    captured = capsys.readouterr()
    assert captured.out == "exported 1 of 1 memories\n"
    assert captured.err == ""
    assert "alpha.md" in read_tree(out)
    _assert_no_names(captured.out + captured.err)


# ---------------------------------------------------------------------------
# 4.  --show
# ---------------------------------------------------------------------------


def test_cli_show(tmp_path, capsys):
    """--show lists left-out relpaths; without --show they are absent."""
    store = _store(tmp_path, STORE_MEMS)
    out = tmp_path / "out"

    # Without --show
    ret = main(["--okf", "--to", str(out), "--path", str(store), "--into-git"])
    assert ret == 0
    captured_no_show = capsys.readouterr()
    # --show test uses a fresh export because the first already populated out.
    # We remove out to reuse the name.
    import shutil
    shutil.rmtree(out)
    # With --show
    ret2 = main(["--okf", "--to", str(out), "--path", str(store),
                 "--into-git", "--show"])
    assert ret2 == 0
    captured_show = capsys.readouterr()

    # Without --show: no relpath appears
    assert "gamma.md" not in captured_no_show.out
    assert "gamma.md" not in captured_no_show.err
    # With --show: the left-out line appears after the summary
    lines = captured_show.out.splitlines()
    assert lines[0] == "exported 2 of 3 memories"
    assert lines[1] == "left out: over_tier=1"
    assert lines[2] == "left out over_tier gamma.md"

    # Control character escape: try a name with \x1b.
    ctrl_name = "x\x1by.md"
    ctrl_store = tmp_path / "ctrl_store"
    try:
        (ctrl_store / ctrl_name).parent.mkdir(parents=True, exist_ok=True)
        (ctrl_store / ctrl_name).write_bytes(
            b"---\nname: c\ndescription: c\nowner: t\ncreated: 2026-01-01\n"
            b"tags: []\nsensitivity: restricted\ntype: project\n---\nBody.\n"
        )
        ctrl_out = tmp_path / "ctrl_out"
        ret3 = main(["--okf", "--to", str(ctrl_out), "--path", str(ctrl_store),
                     "--into-git", "--show"])
        assert ret3 == 0
        ctrl_cap = capsys.readouterr()
        # The escaped name appears on the --show line
        assert "\\x1b" in ctrl_cap.out
        # The raw byte does not appear
        assert "\x1b" not in ctrl_cap.out
    except (OSError, NotImplementedError):
        pass  # filesystem does not allow the control character


def test_cli_show_no_relpath_without_flag(tmp_path, capsys):
    """Even for left-out memories, no relpath leaks without --show."""
    store = _store(tmp_path, STORE_MEMS)
    out = tmp_path / "out"
    main(["--okf", "--to", str(out), "--path", str(store), "--into-git"])
    captured = capsys.readouterr()
    _assert_no_names(captured.out + captured.err)


# ---------------------------------------------------------------------------
# 5.  Destination refusal
# ---------------------------------------------------------------------------


def test_cli_dest_not_empty(tmp_path, capsys):
    """A non-empty destination is refused with dest_not_empty."""
    store = _store(tmp_path, {"alpha.md": mem(
        "mem-2026-01-01-alpha-note", sens="public", name="alpha")})
    out = tmp_path / "out"
    out.mkdir()
    (out / "stray.txt").write_bytes(b"x")
    ret = main(["--okf", "--to", str(out), "--path", str(store), "--into-git"])
    assert ret == 2
    captured = capsys.readouterr()
    assert captured.err == "error: dest_not_empty\n"
    assert captured.out == ""
    _assert_no_names(captured.out + captured.err)


def test_cli_dest_inside_store(tmp_path, capsys):
    """A destination inside the store is refused."""
    store = _store(tmp_path, {"alpha.md": mem(
        "mem-2026-01-01-alpha-note", sens="public", name="alpha")})
    out = store / "sub"
    ret = main(["--okf", "--to", str(out), "--path", str(store), "--into-git"])
    assert ret == 2
    captured = capsys.readouterr()
    assert captured.err == "error: dest_inside_store\n"
    assert captured.out == ""
    _assert_no_names(captured.out + captured.err)


# ---------------------------------------------------------------------------
# 6.  output_check_failed
# ---------------------------------------------------------------------------


def test_cleanup_failed_exit_code(tmp_path, capsys, monkeypatch) -> None:
    """cleanup_failed returns exit code 1 and reports remaining count."""
    import memforge.export as mf_export
    monkeypatch.setattr(
        mf_export, "verify_export_tree", lambda root: {"output_dlp": 1}
    )
    monkeypatch.setattr(mf_export.os, "remove", lambda p: (_ for _ in ()).throw(OSError("x")))
    store = tmp_path / "store"
    mems = {"alpha.md": mem("mem-2026-01-01-alpha-note", sens="public", name="alpha")}
    build_store(store, mems)
    out = tmp_path / "out"
    ret = main(["--okf", "--to", str(out), "--path", str(store), "--into-git"])
    assert ret == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("error: cleanup_failed remaining=")
    assert captured.out == ""


def test_cli_output_check_failed(tmp_path, capsys, monkeypatch):
    """When verify_export_tree returns defects, the CLI reports them."""
    import memforge.export
    monkeypatch.setattr(
        memforge.export, "verify_export_tree", lambda root: {"output_dlp": 1}
    )
    store = _store(tmp_path, {"alpha.md": mem(
        "mem-2026-01-01-alpha-note", sens="public", name="alpha")})
    out = tmp_path / "out"
    ret = main(["--okf", "--to", str(out), "--path", str(store), "--into-git"])
    assert ret == 1
    captured = capsys.readouterr()
    assert captured.err == "error: output_check_failed output_dlp=1\n"
    assert captured.out == ""
    _assert_no_names(captured.out + captured.err)


# ---------------------------------------------------------------------------
# 7.  Default folder (MEMFORGE_MEMORY_PATH)
# ---------------------------------------------------------------------------


def test_cli_default_folder_two_stores(tmp_path, capsys, monkeypatch):
    """Two default folders: picks the first and prints a note."""
    s1 = _store(tmp_path, {"alpha.md": mem(
        "mem-2026-01-01-alpha-note", sens="public", name="alpha")})
    s2 = _store(tmp_path, {"beta.md": mem(
        "mem-2026-01-02-beta-note", sens="public", name="beta")})
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH",
                       os.pathsep.join([str(s1), str(s2)]))
    out = tmp_path / "out"
    ret = main(["--okf", "--to", str(out), "--into-git"])
    assert ret == 0
    captured = capsys.readouterr()
    assert captured.err == (
        "note: exporting the first of 2 default folders; "
        "pass --path to choose\n"
    )
    assert "alpha.md" in read_tree(out)
    _assert_no_names(captured.out + captured.err,
                     allow_stems=set())


def test_cli_default_folder_missing(tmp_path, capsys, monkeypatch):
    """Only a missing folder in MEMFORGE_MEMORY_PATH -> no memory found."""
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH",
                       str(tmp_path / "nonexistent"))
    out = tmp_path / "out"
    ret = main(["--okf", "--to", str(out)])
    assert ret == 2
    captured = capsys.readouterr()
    assert captured.err == "error: no memory folder found; pass --path\n"
    assert captured.out == ""
    _assert_no_names(captured.out + captured.err)


# ---------------------------------------------------------------------------
# 8.  Messages never name memories
# ---------------------------------------------------------------------------


def test_cli_messages_no_names(tmp_path, capsys, monkeypatch):
    """All non--show output is free of fixture identifiers (uids, stems, titles)."""
    store = _store(tmp_path, STORE_MEMS)

    # Success
    out1 = tmp_path / "out1"
    main(["--okf", "--to", str(out1), "--path", str(store), "--into-git"])
    c = capsys.readouterr()
    _assert_no_names(c.out + c.err)

    # No --okf
    main(["--to", str(tmp_path / "x"), "--path", str(store)])
    c = capsys.readouterr()
    _assert_no_names(c.out + c.err)

    # Destination errors
    out3 = tmp_path / "out3"
    out3.mkdir()
    (out3 / "stray.txt").write_bytes(b"x")
    main(["--okf", "--to", str(out3), "--path", str(store), "--into-git"])
    c = capsys.readouterr()
    _assert_no_names(c.out + c.err)

    out4 = store / "sub"
    main(["--okf", "--to", str(out4), "--path", str(store), "--into-git"])
    c = capsys.readouterr()
    _assert_no_names(c.out + c.err)

    # Internal without own tools
    int_store = _store(tmp_path, {"m.md": mem(
        "mem-2026-01-04-int-note", sens="internal", name="internal")})
    main(["--okf", "--to", str(tmp_path / "o"), "--path", str(int_store),
          "--tier", "internal", "--into-git"])
    c = capsys.readouterr()
    _assert_no_names(c.out + c.err)

    # Missing default folder
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(tmp_path / "missing"))
    main(["--okf", "--to", str(tmp_path / "o2")])
    c = capsys.readouterr()
    _assert_no_names(c.out + c.err)


# ---------------------------------------------------------------------------
# 9.  register
# ---------------------------------------------------------------------------


def test_register():
    """register attaches the parser and sets args.func to cmd."""
    import argparse
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    register(sub)
    args = parser.parse_args(["export", "--okf", "--to", "x"])
    assert args.func is cmd


# ---------------------------------------------------------------------------
# 10. verify_export_tree: clean export
# ---------------------------------------------------------------------------


def test_verify_clean(tmp_path):
    """A correctly built export passes with {}."""
    out = _export_clean(tmp_path)
    assert verify_export_tree(out) == {}


# ---------------------------------------------------------------------------
# 11. verify_export_tree: tampers
# ---------------------------------------------------------------------------


def _tamper(out: Path, rel: str, content: bytes) -> None:
    """Write raw bytes to a file inside the export bundle."""
    path = out / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def test_verify_output_keys_extra_key(tmp_path):
    """Adding a key like owner: team to a memory -> output_keys."""
    out = _export_clean(tmp_path)
    mem_path = out / "alpha.md"
    text = mem_path.read_bytes().decode("utf-8")
    # Insert a new key after the opening ---
    parts = text.split("---", 2)
    assert len(parts) == 3
    modified = parts[0] + "---\nowner: team\n" + parts[1] + "---" + parts[2]
    mem_path.write_bytes(modified.encode("utf-8"))
    result = verify_export_tree(out)
    assert result.get("output_keys") == 1


def test_verify_output_keys_sensitivity(tmp_path):
    """Adding sensitivity: public to a memory -> output_keys."""
    out = _export_clean(tmp_path)
    mem_path = out / "alpha.md"
    text = mem_path.read_bytes().decode("utf-8")
    parts = text.split("---", 2)
    modified = parts[0] + "---\nsensitivity: public\n" + parts[1] + "---" + parts[2]
    mem_path.write_bytes(modified.encode("utf-8"))
    result = verify_export_tree(out)
    assert result.get("output_keys") == 1


def test_verify_output_files_stray(tmp_path):
    """A stray non-dot file -> output_files."""
    out = _export_clean(tmp_path)
    _tamper(out, "notes.txt", b"stray content")
    result = verify_export_tree(out)
    assert result.get("output_files") == 1


def test_verify_output_files_dot(tmp_path):
    """A dot file -> output_files."""
    out = _export_clean(tmp_path)
    _tamper(out, ".hidden.md", b"---\n---\nbody\n")
    result = verify_export_tree(out)
    assert result.get("output_files") == 1


def test_verify_output_uid(tmp_path):
    """A uid-form token not in the bundle -> output_uid."""
    out = _export_clean(tmp_path)
    mem_path = out / "beta.md"
    mem_path.write_bytes(
        mem_path.read_bytes() + b"\nref: mem-2026-09-09-not-in-bundle\n"
    )
    result = verify_export_tree(out)
    assert result.get("output_uid") == 1


def test_verify_output_scope_missing_index(tmp_path):
    """Removing the root index.md -> includes output_scope."""
    out = _export_clean(tmp_path)
    (out / "index.md").unlink()
    result = verify_export_tree(out)
    assert "output_scope" in result


def test_verify_output_scope_wrong_scope(tmp_path):
    """Changing index scope to local-store -> includes output_scope."""
    out = _export_clean(tmp_path)
    index = out / "index.md"
    text = index.read_bytes().decode("utf-8")
    modified = text.replace("x-memforge-scope: export",
                            "x-memforge-scope: local-store")
    index.write_bytes(modified.encode("utf-8"))
    result = verify_export_tree(out)
    assert "output_scope" in result


def test_verify_output_dlp(tmp_path):
    """An AWS access key in a body -> includes output_dlp."""
    out = _export_clean(tmp_path)
    mem_path = out / "beta.md"
    mem_path.write_bytes(
        mem_path.read_bytes() + b"\nAKIAIOSFODNN7EXAMPLE\n"
    )
    result = verify_export_tree(out)
    assert "output_dlp" in result


def test_verify_output_utf8(tmp_path):
    """Invalid UTF-8 bytes in a body -> includes output_utf8."""
    out = _export_clean(tmp_path)
    _tamper(out, "alpha.md",
            b"---\ntitle: bad\ndescription: d\ntype: project\ntags: []\n"
            b"status: active\nx-memforge-uid: mem-2026-01-01-alpha\n"
            b"x-memforge-tier: public\n---\n\xff\xfe body\n")
    result = verify_export_tree(out)
    assert "output_utf8" in result


def test_verify_output_links(tmp_path):
    """A markdown link to a missing file -> includes output_links."""
    out = _export_clean(tmp_path)
    mem_path = out / "alpha.md"
    mem_path.write_bytes(
        mem_path.read_bytes() + b"\n[x](missing.md)\n"
    )
    result = verify_export_tree(out)
    assert "output_links" in result


# ---------------------------------------------------------------------------
# 12. verify_export_tree: symlink
# ---------------------------------------------------------------------------


def test_verify_symlink(tmp_path):
    """A symlink inside the export -> includes output_files (skip if unavailable)."""
    out = _export_clean(tmp_path)
    link = out / "link.md"
    try:
        os.symlink("alpha.md", link)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlink on this platform/fs")
    result = verify_export_tree(out)
    assert "output_files" in result


# ---------------------------------------------------------------------------
# 13.  Seeded random-fixture property test
# ---------------------------------------------------------------------------

# Fixed synthetic word list; two-word slugs are distinct pairs of these.
WORDS = ["amber", "basalt", "cedar", "delta", "ember", "fable",
         "glade", "harbor", "ivory", "jasper", "kelp", "lumen",
         "maple", "nomad", "onyx", "pine"]
SLUGS = [f"{WORDS[i]}-{WORDS[j]}"
         for i in range(len(WORDS)) for j in range(i + 1, len(WORDS))][:16]
SENSIBILITIES = ["public", "internal", "restricted", "privileged"]
STATUSES = ["active", "proposed", "gated", "superseded", "dropped"]
ACCESSES = [None, "public", "internal", "restricted"]
TOPICS = ["topic-one", "topic-two", "topic-three"]
LIVE = ("active", "proposed", "gated")


def _random_memories(seed: int) -> list[dict]:
    """Build 6-12 synthetic memories from a seeded RNG (no real names)."""
    rng = random.Random(seed)
    count = rng.randint(6, 12)
    mems: list[dict] = []
    for k in range(count):
        slug = SLUGS[k]
        mems.append({
            "slug": slug,
            "uid": f"mem-2026-01-{k + 1:02d}-{slug}",
            "sens": SENSIBILITIES[rng.randrange(len(SENSIBILITIES))],
            "status": STATUSES[rng.randrange(len(STATUSES))],
            "access": ACCESSES[rng.randrange(len(ACCESSES))],
            "topic": TOPICS[k % len(TOPICS)] if rng.random() < 0.5 else None,
            "rel": f"sub/{slug}.md" if rng.random() < 0.3 else f"{slug}.md",
            "body": "",
        })
    # Guarantee the leak detector has something to catch: memory 0 is
    # always exportable, and one later memory is always restricted (so
    # always left out) and is mentioned in memory 0's body.  Without the
    # redactor that uid would reach the output bytes.
    first = mems[0]
    first["sens"] = "public"
    first["status"] = "active"
    first["access"] = None
    first["topic"] = None
    held = mems[count - 1]
    held["sens"] = "restricted"
    held["topic"] = None
    for k, m in enumerate(mems):
        lines = [f"Note {k} of the synthetic plan."]
        other = mems[rng.randrange(count)]
        lines.append(f"Related uid {other['uid']} and stem {other['slug']}.")
        target = posixpath.relpath(other["rel"], posixpath.dirname(m["rel"]))
        lines.append(f"See [note]({target}) for details.")
        if k == 0:
            lines.append(f"The deferred note {held['uid']} stays behind.")
        m["body"] = "\n".join(lines) + "\n"
    return mems


def _export_random(tmp_path: Path, mems: list[dict], *, tier: str, tag: str):
    """Export the random store at *tier* into out-<tag>; return (out, tree, left_out)."""
    store = build_store(tmp_path / "store", {
        m["rel"]: mem(m["uid"], sens=m["sens"], status=m["status"],
                      access=m["access"], topic=m["topic"], body=m["body"])
        for m in mems
    })
    out = tmp_path / f"out-{tier}-{tag}"
    result = export_okf(store, out, tier=tier, to_own_tools=(tier == "internal"),
                        into_git=True)
    return out, read_tree(out), dict(result.left_out_items)


@pytest.mark.parametrize("seed", range(25))
def test_random_stores_never_leak(tmp_path, seed):
    """Seeded random stores leak nothing at either tier, deterministically."""
    mems = _random_memories(seed)

    for tier in ("public", "internal"):
        out, tree, left_out = _export_random(tmp_path, mems, tier=tier, tag="a")

        # Exactly the non-left-out memories were written; index files aside.
        body_files = {rel: text for rel, text in tree.items()
                      if posixpath.basename(rel) != "index.md"}
        included_rels = {m["rel"] for m in mems if m["rel"] not in left_out}
        assert set(body_files) == included_rels

        # Every exported memory is within the tier and access rules.
        top = "public" if tier == "public" else "internal"
        for m in mems:
            if m["rel"] in left_out:
                continue
            assert SENSIBILITIES.index(m["sens"]) <= SENSIBILITIES.index(top)
            assert m["access"] in (None, "public", "internal")

        # No exported memory shares a decision topic with a left-out live
        # member (group closure keeps the whole topic out).
        bad_topics = {m["topic"] for m in mems
                      if m["rel"] in left_out and m["status"] in LIVE
                      and m["topic"]}
        for m in mems:
            if m["rel"] not in left_out:
                assert m["topic"] not in bad_topics

        # Every left-out memory's uid and multi-part stem occur in no
        # output text and no output path.
        for m in mems:
            if m["rel"] not in left_out:
                continue
            cf_uid = m["uid"].casefold()
            cf_stem = m["slug"].casefold()
            for rel, text in body_files.items():
                decoded = text.decode("utf-8")
                assert cf_uid not in decoded.casefold(), (seed, tier, rel)
                assert cf_stem not in decoded.casefold(), (seed, tier, rel)
            for rel in tree:
                assert cf_uid not in rel.casefold(), (seed, tier, rel)
                assert cf_stem not in rel.casefold(), (seed, tier, rel)

        # The bundle verifies on its own.
        assert verify_export_tree(out) == {}

        # A second export to another folder is byte-identical.
        _out2, tree2, _left_out2 = _export_random(
            tmp_path, mems, tier=tier, tag="b",
        )
        assert tree2 == tree