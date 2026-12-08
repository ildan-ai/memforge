"""The store notice on `memory-audit`.

`memory-audit` is a READER: it still audits a 2.x store by the 1.x rules it
knows (telling the operator once that it is doing so), but `--fix` and
`--add-defaults` are writers, and a 1.x writer must refuse a newer store
rather than write 1.x files into it.

Regression coverage for the notice path in `memforge.cli.audit.main`:
one stderr line per 2.x store (`store_is_2_x`), the audit itself unchanged,
and the `--fix` refusal before anything is touched.
"""

from __future__ import annotations

from pathlib import Path

from memforge.cli.audit import main

NOTICE_2X = "is a MemForge 2.x store"
UPGRADE_HINT = "Upgrade MemForge"
WRITES_1X = "writes 1.x stores only"
TOTAL_LINE = "Total integrity violations"

_CONFIG = b'spec_version: "2.0.0"\n'
_CONFIG_1X = b'spec_version: "1.0.0"\n'


def _seed(folder: Path, spec_version: bytes) -> None:
    """A small valid 1.x store, shaped like the one tests/test_audit.py seeds,
    plus the store config naming its spec version."""
    (folder / ".memforge").mkdir(parents=True)
    (folder / ".memforge" / "config.yaml").write_bytes(spec_version)
    (folder / "MEMORY.md").write_bytes(
        b"# Memory\n\n"
        b"- [Feedback seed](feedback_seed.md): rule\n"
    )
    (folder / "feedback_seed.md").write_bytes(
        b"---\n"
        b"name: Feedback seed\n"
        b"description: A seeded feedback memory\n"
        b"type: feedback\n"
        b"sensitivity: internal\n"
        b"---\n\n"
        b"Body.\n"
        b"**Why:** test.\n"
        b"**How to apply:** test.\n"
    )


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file()
    }


def test_audit_on_a_2_x_store_prints_one_upgrade_notice_and_still_audits(
    tmp_path: Path, capsys
) -> None:
    F = tmp_path / "store"
    _seed(F, _CONFIG)

    rc = main(["--path", str(F)])

    assert isinstance(rc, int)
    captured = capsys.readouterr()
    err = captured.err
    assert NOTICE_2X in err
    assert UPGRADE_HINT in err
    # Exactly once: one line for the one store, not one per file or per check.
    assert err.count(NOTICE_2X) == 1
    out = captured.out
    assert TOTAL_LINE in out  # the audit really ran


def test_audit_on_a_1x_store_prints_no_notice(tmp_path: Path, capsys) -> None:
    F = tmp_path / "store"
    _seed(F, _CONFIG_1X)

    main(["--path", str(F)])

    captured = capsys.readouterr()
    assert NOTICE_2X not in captured.err
    assert TOTAL_LINE in captured.out


def test_audit_with_fix_refuses_a_2_x_store(tmp_path: Path, capsys) -> None:
    F = tmp_path / "store"
    _seed(F, _CONFIG)
    before = _snapshot(F)

    rc = main(["--path", str(F), "--fix"])

    assert rc == 2
    err = capsys.readouterr().err
    assert WRITES_1X in err
    # Nothing was written: every file is byte-identical.
    assert _snapshot(F) == before