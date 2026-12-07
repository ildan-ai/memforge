"""Writers that do not write 2.0 refuse a 2.0 folder and leave it byte-identical.

Each tool under test exits with code 2 and an exact stderr message naming the
tool, touching nothing in the folder; the same tools on a 1.x folder keep their
existing behavior.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from memforge.bundle_write import TwoOhWriteRefused
from memforge.cli import frontmatter_backfill, rollup
from memforge.cli import promote
from memforge.cli import link_rewriter

from tests._two_oh import make_invalid_config, make_pair

SEED_MEMORY_MD = "# Memory Index\n\n- [Thing](feedback_thing.md): a thing\n"
SEED_MEMORY_FILE = (
    "---\nname: thing\nuid: mem-thing\nstatus: active\n---\n\nBody.\n"
)


def _snapshot(root: Path) -> dict[str, bytes | None]:
    # every file and directory under root, posix relative path -> bytes (None for a directory)
    return {
        p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None)
        for p in sorted(root.rglob("*"))
    }


def _refusal(tool: str) -> str:
    return f"error: this folder is in 2.0 form; {tool} does not write 2.0 yet\n"


def _make_plain_folder(tmp_path: Path) -> Path:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "m.md").write_text(
        "---\nname: m\ndescription: d\ntype: feedback\n---\nbody\n",
        encoding="utf-8",
        newline="\n",
    )
    return plain


def _seed_promote_pair(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "promote_source"
    target = tmp_path / "promote_target"
    source.mkdir()
    target.mkdir()
    (source / "MEMORY.md").write_text(
        SEED_MEMORY_MD, encoding="utf-8", newline="\n"
    )
    (source / "feedback_thing.md").write_text(
        SEED_MEMORY_FILE, encoding="utf-8", newline="\n"
    )
    return source, target


def test_backfill_apply_change_refuses_on_2_0(tmp_path, capsys) -> None:
    pair = make_pair(tmp_path)
    before = _snapshot(pair.two)
    with pytest.raises(TwoOhWriteRefused):
        frontmatter_backfill.apply_change(
            pair.two / "detail_c.md", {"sensitivity": "internal"}, pair.two
        )
    assert _snapshot(pair.two) == before


def test_backfill_cmd_run_apply_refuses_on_2_0(tmp_path, capsys) -> None:
    pair = make_pair(tmp_path)
    before = _snapshot(pair.two)
    assert frontmatter_backfill.cmd_run([pair.two], apply=True, limit=10) == 2
    assert capsys.readouterr().err == _refusal("memory-frontmatter-backfill --apply")
    assert _snapshot(pair.two) == before


def test_backfill_cmd_run_refuses_a_mixed_run_before_writing_any_folder(
    tmp_path, capsys
) -> None:
    plain = _make_plain_folder(tmp_path)
    pair = make_pair(tmp_path)
    plain_before = _snapshot(plain)
    two_before = _snapshot(pair.two)
    rc = frontmatter_backfill.cmd_run([plain, pair.two], apply=True, limit=10)
    assert rc == 2
    assert capsys.readouterr().err == _refusal("memory-frontmatter-backfill --apply")
    assert _snapshot(pair.two) == two_before
    assert _snapshot(plain) == plain_before


def test_backfill_1x_apply_is_unchanged(tmp_path, capsys) -> None:
    plain = _make_plain_folder(tmp_path)
    old = (plain / "m.md").read_bytes()
    assert frontmatter_backfill.cmd_run([plain], apply=True, limit=10) == 0
    new = (plain / "m.md").read_bytes()
    assert new != old


def test_backfill_refuses_on_broken_config(tmp_path, capsys) -> None:
    folder = make_invalid_config(tmp_path)
    before = _snapshot(folder)
    assert frontmatter_backfill.cmd_run([folder], apply=True, limit=10) == 2
    assert _snapshot(folder) == before


@pytest.mark.parametrize("dry_run", [False, True])
def test_rollup_create_refuses_on_2_0(tmp_path, capsys, dry_run) -> None:
    pair = make_pair(tmp_path)
    before = _snapshot(pair.two)
    rc = rollup.cmd_create(
        pair.two,
        "grp",
        [Path("decision_a.md"), Path("detail_c.md")],
        None,
        None,
        dry_run,
    )
    assert rc == 2
    assert capsys.readouterr().err == _refusal("memory-rollup create")
    assert _snapshot(pair.two) == before
    assert not (pair.two / "grp").exists()


def test_rollup_undo_refuses_on_2_0(tmp_path, capsys) -> None:
    pair = make_pair(tmp_path)
    (pair.two / rollup.HISTORY_DIRNAME).mkdir()
    before = _snapshot(pair.two)
    assert rollup.cmd_undo(pair.two, "grp", False) == 2
    assert capsys.readouterr().err == _refusal("memory-rollup undo")
    assert _snapshot(pair.two) == before


def test_rollup_undo_on_2_0_without_history_touches_nothing(tmp_path, capsys) -> None:
    pair = make_pair(tmp_path)
    before = _snapshot(pair.two)
    assert rollup.cmd_undo(pair.two, "grp", False) == 2
    assert _snapshot(pair.two) == before


def test_rollup_1x_dry_run_is_unchanged(tmp_path, capsys) -> None:
    pair = make_pair(tmp_path)
    before = _snapshot(pair.one)
    rc = rollup.cmd_create(
        pair.one,
        "grp",
        [Path("decision_a.md"), Path("detail_c.md")],
        None,
        None,
        True,
    )
    assert rc == 0
    assert _snapshot(pair.one) == before
    assert "2.0 form" not in capsys.readouterr().err


def _write_pointer_index(folder: Path) -> None:
    (folder / "MEMORY.md").write_text(
        "# Memory Index\n\n- [Alpha](decision_a.md): alpha\n",
        encoding="utf-8",
        newline="\n",
    )


def test_promote_refuses_when_source_is_2_0(tmp_path, capsys) -> None:
    pair = make_pair(tmp_path)
    _write_pointer_index(pair.two)
    target = tmp_path / "plain_target"
    target.mkdir()
    _write_pointer_index(target)
    two_before = _snapshot(pair.two)
    target_before = _snapshot(target)
    rc = promote.main(
        [
            "decision_a.md",
            "--source",
            str(pair.two),
            "--target",
            str(target),
            "--yes",
            "--no-commit",
        ]
    )
    assert rc == 2
    assert capsys.readouterr().err == _refusal("memory-promote")
    assert _snapshot(pair.two) == two_before
    assert _snapshot(target) == target_before
    assert (pair.two / "decision_a.md").exists()


def test_promote_refuses_when_target_is_2_0(tmp_path, capsys) -> None:
    pair = make_pair(tmp_path)
    source, _ = _seed_promote_pair(tmp_path)
    _write_pointer_index(pair.two)
    two_before = _snapshot(pair.two)
    source_before = _snapshot(source)
    rc = promote.main(
        [
            "feedback_thing.md",
            "--source",
            str(source),
            "--target",
            str(pair.two),
            "--yes",
            "--no-commit",
        ]
    )
    assert rc == 2
    assert capsys.readouterr().err == _refusal("memory-promote")
    assert _snapshot(pair.two) == two_before
    assert _snapshot(source) == source_before
    assert (source / "feedback_thing.md").exists()


def test_promote_1x_is_unchanged(tmp_path, capsys) -> None:
    source, target = _seed_promote_pair(tmp_path)
    rc = promote.main(
        [
            "feedback_thing.md",
            "--source",
            str(source),
            "--target",
            str(target),
            "--yes",
            "--no-commit",
        ]
    )
    assert rc == 0
    assert not (source / "feedback_thing.md").exists()
    assert (target / "feedback_thing.md").read_bytes() == SEED_MEMORY_FILE.encode("utf-8")


def test_link_rewriter_upgrade_refuses_on_2_0(
    tmp_path, capsys, monkeypatch
) -> None:
    pair = make_pair(tmp_path)
    before = _snapshot(pair.two)
    monkeypatch.setattr(
        sys,
        "argv",
        ["memory-link-rewriter", "--path", str(pair.two), "upgrade"],
    )
    assert link_rewriter.main() == 2
    assert capsys.readouterr().err == _refusal("memory-link-rewriter upgrade")
    assert _snapshot(pair.two) == before


def test_link_rewriter_upgrade_refuses_when_any_root_is_2_0(
    tmp_path, capsys, monkeypatch
) -> None:
    pair = make_pair(tmp_path)
    one_before = _snapshot(pair.one)
    two_before = _snapshot(pair.two)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "memory-link-rewriter",
            "--path",
            str(pair.one),
            "--path",
            str(pair.two),
            "upgrade",
        ],
    )
    assert link_rewriter.main() == 2
    assert capsys.readouterr().err == _refusal("memory-link-rewriter upgrade")
    assert _snapshot(pair.one) == one_before
    assert _snapshot(pair.two) == two_before


def test_link_rewriter_upgrade_dry_run_1x_is_unchanged(
    tmp_path, capsys, monkeypatch
) -> None:
    pair = make_pair(tmp_path)
    before = _snapshot(pair.one)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "memory-link-rewriter",
            "--path",
            str(pair.one),
            "upgrade",
            "--dry-run",
        ],
    )
    assert link_rewriter.main() == 0
    assert _snapshot(pair.one) == before
    assert "2.0 form" not in capsys.readouterr().err


def test_link_rewriter_check_still_reads_2_0(
    tmp_path, capsys, monkeypatch
) -> None:
    pair = make_pair(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["memory-link-rewriter", "--path", str(pair.two), "check"],
    )
    rc = link_rewriter.main()
    assert rc in (0, 1)
    assert "does not write 2.0" not in capsys.readouterr().err