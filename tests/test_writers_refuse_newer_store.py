"""A 1.x writer must refuse a newer store, and must write a 1.x store.

Every 1.x command that writes to a store asks, before it touches anything,
what the store's ``.memforge/config.yaml`` ``spec_version`` says. If the store
is a 2.x store the write is refused with exit code 2: a 1.x writer would write
1.x keys into a store whose labels live under other names, silently corrupting
the newer format. Each refusal names the tool, says "writes 1.x stores only",
ends with "Nothing was written.", and leaves the store byte-identical.

Each case runs the real entry point twice: once against a 2.0 store (the
refusal, with a byte-for-byte snapshot proving nothing changed) and once
against a 1.x store (the positive control, asserting a visible effect of the
real work, so a command that silently does nothing cannot pass).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from memforge.cli import _dispatch, audit, audit_log, frontmatter_backfill
from memforge.cli import index_gen, preamble_extract

ONE_X = 'spec_version: "1.0.0"\n'
NEWER = 'spec_version: "2.0.0"\n'


# ---------- helpers ----------


def _config(folder: Path, text: str) -> None:
    """Write `.memforge/config.yaml` inside `folder` with the given text."""
    cfg = folder / ".memforge"
    cfg.mkdir(exist_ok=True)
    (cfg / "config.yaml").write_bytes(text.encode("utf-8"))


def _snapshot(folder: Path) -> dict[str, bytes]:
    """Map every file's posix relative path to its bytes, recursively.

    Dot folders are included; `.git` is skipped (tests never create one, but
    a stray one must not make two snapshots of the same store differ).
    """
    out: dict[str, bytes] = {}
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in files:
            path = Path(root) / name
            out[path.relative_to(folder).as_posix()] = path.read_bytes()
    return out


def _seed(folder: Path) -> None:
    """A small valid 1.x store: one memory listed in MEMORY.md plus its file."""
    (folder / "MEMORY.md").write_bytes(
        b"# Memory Index\n\n- [Thing](m.md): a thing\n"
    )
    (folder / "m.md").write_bytes(
        (
            "---\n"
            "name: Thing\n"
            "description: A seeded thing\n"
            "type: feedback\n"
            "uid: mem-thing\n"
            "status: active\n"
            "sensitivity: internal\n"
            "---\n\n"
            "Body of the thing.\n"
            "**Why:** test.\n"
            "**How to apply:** test.\n"
        ).encode("utf-8")
    )


def _seeded_m_md_bytes() -> bytes:
    """The exact m.md bytes `_seed` writes, for byte-change assertions."""
    return (
        "---\n"
        "name: Thing\n"
        "description: A seeded thing\n"
        "type: feedback\n"
        "uid: mem-thing\n"
        "status: active\n"
        "sensitivity: internal\n"
        "---\n\n"
        "Body of the thing.\n"
        "**Why:** test.\n"
        "**How to apply:** test.\n"
    ).encode("utf-8")


def _store(tmp_path: Path, spec_text: str) -> Path:
    folder = tmp_path / "store"
    folder.mkdir(parents=True)
    _seed(folder)
    _config(folder, spec_text)
    return folder


# ---------- case builders ----------
#
# Each case builds the store(s) for the given config text, runs the real
# entry point, and returns (rc, folders, effect, before) where `folders` are
# the folders to snapshot and `effect(folders) -> bool` is true when the real
# work happened. `before` is the pre-run snapshot for the untouched check.


def case_init_store(tmp_path: Path, monkeypatch, spec_text: str):
    folder = _store(tmp_path, spec_text)
    before = _snapshot(folder)
    rc = _dispatch.main(["init-store", "--memory-root", str(folder), "--mode", "ssh"])

    def effect(folders):
        return all((f / ".memforge" / "allowed_signers").exists() for f in folders)

    return rc, [folder], effect, before


def case_audit_fix(tmp_path: Path, monkeypatch, spec_text: str):
    folder = _store(tmp_path, spec_text)
    (folder / "MEMORY.md").write_bytes(
        b"# Memory Index\n\n"
        b"- [Thing](m.md): a thing\n"
        b"- [Ghost](ghost.md): pointer at a file that does not exist\n"
    )
    before = _snapshot(folder)
    # audit.py prompts with the builtin `input` (it never reads sys.stdin).
    monkeypatch.setattr("builtins.input", lambda *a, **k: "y")
    rc = audit.main(["--path", str(folder), "--fix"])

    def effect(folders):
        return all(
            b"ghost.md" not in (f / "MEMORY.md").read_bytes() for f in folders
        )

    return rc, [folder], effect, before


def case_audit_log_append(tmp_path: Path, monkeypatch, spec_text: str):
    folder = _store(tmp_path, spec_text)
    before = _snapshot(folder)
    monkeypatch.setattr(
        sys, "argv",
        ["memory-audit-log", "append", "--path", str(folder), "--op", "write"],
    )
    rc = audit_log.main()

    def effect(folders):
        return all((f / ".memforge-audit-log.jsonl").exists() for f in folders)

    return rc, [folder], effect, before


def case_index_gen_write(tmp_path: Path, monkeypatch, spec_text: str):
    folder = _store(tmp_path, spec_text)
    (folder / "MEMORY.md").write_bytes(b"# stale\n")
    before = _snapshot(folder)
    monkeypatch.setattr(
        sys, "argv",
        ["memory-index-gen", "--write", "--path", str(folder)],
    )
    rc = index_gen.main()

    def effect(folders):
        return all((f / "MEMORY.md").read_bytes() != b"# stale\n" for f in folders)

    return rc, [folder], effect, before


def case_frontmatter_backfill_apply(tmp_path: Path, monkeypatch, spec_text: str):
    folder = _store(tmp_path, spec_text)
    # m.md has name/description/type/uid/status/sensitivity but lacks tier,
    # pinned, created, updated, last_reviewed, access and owner, which
    # frontmatter_backfill backfills -- so --apply must change its bytes.
    before = _snapshot(folder)
    monkeypatch.setattr(
        sys, "argv",
        ["memory-frontmatter-backfill", "--apply", "--path", str(folder)],
    )
    rc = frontmatter_backfill.main()

    def effect(folders):
        return all(
            (f / "m.md").read_bytes() != before["m.md"] for f in folders
        )

    return rc, [folder], effect, before


def case_preamble_extract_apply(tmp_path: Path, monkeypatch, spec_text: str):
    folder = _store(tmp_path, spec_text)
    (folder / "MEMORY.md").write_bytes(
        b"# Memory Index\n\n"
        b"This preamble line is store prose the tool extracts.\n\n"
        b"- [Thing](m.md): a thing\n"
    )
    before = _snapshot(folder)
    monkeypatch.setattr(
        sys, "argv",
        ["memory-preamble-extract", "--apply", "--path", str(folder)],
    )
    rc = preamble_extract.main()

    def effect(folders):
        return all((f / "_memforge.yaml").exists() for f in folders)

    return rc, [folder], effect, before


CASES = [
    ("init-store ssh", "memforge init-store", case_init_store),
    ("audit --fix", "memory-audit --fix", case_audit_fix),
    ("audit-log append", "memory-audit-log append", case_audit_log_append),
    ("index-gen --write", "memory-index-gen --write", case_index_gen_write),
    (
        "frontmatter-backfill --apply",
        "memory-frontmatter-backfill --apply",
        case_frontmatter_backfill_apply,
    ),
    (
        "preamble-extract --apply",
        "memory-preamble-extract --apply",
        case_preamble_extract_apply,
    ),
]


# ---------- the two parametrized tests ----------


def _refusal_lines(err: str) -> list[str]:
    return [line for line in err.splitlines() if "writes 1.x stores only" in line]


@pytest.mark.parametrize("case", CASES, ids=[case[0] for case in CASES])
def test_a_newer_store_is_refused_and_untouched(tmp_path, monkeypatch, capsys, case):
    case_id, tool, builder = case
    rc, folders, effect, before = builder(tmp_path, monkeypatch, NEWER)
    assert rc == 2, f"{case_id}: expected exit 2, got {rc}"
    captured = capsys.readouterr()
    lines = _refusal_lines(captured.err)
    assert len(lines) == 1, (
        f"{case_id}: expected exactly one refusal line, got {lines!r} "
        f"(full stderr: {captured.err!r})"
    )
    assert tool in lines[0], f"{case_id}: refusal does not name {tool!r}"
    assert "Nothing was written." in lines[0], (
        f"{case_id}: refusal does not say nothing was written"
    )
    for f in folders:
        assert _snapshot(f) == before, (
            f"{case_id}: the store changed under a refused write"
        )
    assert not effect(folders), (
        f"{case_id}: the refused write's effect happened anyway"
    )


@pytest.mark.parametrize("case", CASES, ids=[case[0] for case in CASES])
def test_the_same_command_works_on_a_1x_store(tmp_path, monkeypatch, capsys, case):
    case_id, tool, builder = case
    rc, folders, effect, before = builder(tmp_path, monkeypatch, ONE_X)
    assert rc == 0, (
        f"{case_id}: expected the 1.x positive control to succeed, got {rc}"
    )
    assert effect(folders), (
        f"{case_id}: the command did no visible work on a 1.x store"
    )


# ---------- the three focused tests ----------


def test_a_dry_run_is_never_refused(tmp_path, monkeypatch, capsys):
    """A non-writing run is not a write: it is not refused, and it changes
    nothing. Positive controls in the same test show the writing modes of the
    same tools really do work on a 1.x store."""
    store = _store(tmp_path, NEWER)
    before = _snapshot(store)

    monkeypatch.setattr(
        sys, "argv",
        ["memory-frontmatter-backfill", "--dry-run", "--path", str(store)],
    )
    rc_dry = frontmatter_backfill.main()
    captured = capsys.readouterr()
    assert rc_dry == 0
    assert "writes 1.x stores only" not in captured.out + captured.err
    assert _snapshot(store) == before

    monkeypatch.setattr(
        sys, "argv",
        ["memory-index-gen", "--check", "--path", str(store)],
    )
    index_gen.main()
    captured = capsys.readouterr()
    assert "writes 1.x stores only" not in captured.out + captured.err
    assert _snapshot(store) == before

    # Positive control: the writing modes do real work on a 1.x store.
    one_x = _store(tmp_path / "one_x", ONE_X)
    monkeypatch.setattr(
        sys, "argv",
        ["memory-frontmatter-backfill", "--apply", "--path", str(one_x)],
    )
    assert frontmatter_backfill.main() == 0
    capsys.readouterr()
    assert (one_x / "m.md").read_bytes() != _seeded_m_md_bytes()

    one_x_index = tmp_path / "one_x_index"
    one_x_index.mkdir()
    _seed(one_x_index)
    _config(one_x_index, ONE_X)
    (one_x_index / "MEMORY.md").write_bytes(b"# stale\n")
    monkeypatch.setattr(
        sys, "argv",
        ["memory-index-gen", "--write", "--path", str(one_x_index)],
    )
    assert index_gen.main() == 0
    capsys.readouterr()
    assert (one_x_index / "MEMORY.md").read_bytes() != b"# stale\n"


def test_a_value_that_is_not_a_version_refuses_the_write(tmp_path, monkeypatch, capsys):
    """A spec_version that is not a version, and a config that cannot be
    parsed at all, both refuse: the format cannot be told, so nothing may be
    written. Positive control: the same call on a 1.x store writes the log."""
    for label, config_text in (
        ("banana", "spec_version: banana\n"),
        ("unparseable", "spec_version: [x\n"),
    ):
        folder = _store(tmp_path / label, config_text)
        before = _snapshot(folder)
        monkeypatch.setattr(
            sys, "argv",
            ["memory-audit-log", "append", "--path", str(folder), "--op", "write"],
        )
        rc = audit_log.main()
        captured = capsys.readouterr()
        assert rc == 2, f"{label}: expected exit 2, got {rc}"
        assert "Nothing was written." in captured.err, (
            f"{label}: refusal does not say nothing was written: {captured.err!r}"
        )
        assert _snapshot(folder) == before, f"{label}: the store changed"
        assert not (folder / ".memforge-audit-log.jsonl").exists()

    # Positive control: spec_version "1.0.0" parses, so the write happens.
    folder = _store(tmp_path / "good", ONE_X)
    monkeypatch.setattr(
        sys, "argv",
        ["memory-audit-log", "append", "--path", str(folder), "--op", "write"],
    )
    rc = audit_log.main()
    capsys.readouterr()
    assert rc == 0
    assert (folder / ".memforge-audit-log.jsonl").exists()


def test_a_2_x_store_below_a_1x_folder_name_cannot_be_reached_by_a_subfolder_path(
    tmp_path, monkeypatch, capsys
):
    """`--path F/sub` walks up to F's config: a 2.0 store is refused even when
    addressed through a subfolder. Positive control: the same command on a
    1.x store's subfolder writes the log there."""
    newer = _store(tmp_path / "newer", NEWER)
    (newer / "sub").mkdir()
    before = _snapshot(newer)
    monkeypatch.setattr(
        sys, "argv",
        ["memory-audit-log", "append", "--path", str(newer / "sub"), "--op", "write"],
    )
    rc = audit_log.main()
    captured = capsys.readouterr()
    assert rc == 2, f"expected exit 2, got {rc}"
    assert "writes 1.x stores only" in captured.err
    assert "Nothing was written." in captured.err
    assert _snapshot(newer) == before, "the 2.0 store changed"
    assert not (newer / "sub" / ".memforge-audit-log.jsonl").exists()

    # Positive control: a 1.x store's subfolder is written normally.
    one_x = _store(tmp_path / "one_x", ONE_X)
    (one_x / "sub").mkdir()
    monkeypatch.setattr(
        sys, "argv",
        ["memory-audit-log", "append", "--path", str(one_x / "sub"), "--op", "write"],
    )
    rc = audit_log.main()
    capsys.readouterr()
    assert rc == 0
    assert (one_x / "sub" / ".memforge-audit-log.jsonl").exists()