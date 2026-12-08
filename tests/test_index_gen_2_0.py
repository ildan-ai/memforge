"""Tests for memory-index-gen reading 2.0-form memory folders."""

from __future__ import annotations

from pathlib import Path

from memforge import frontmatter
from memforge.bundle import render_canonical
from memforge.bundle_migrate import to_2_0
from memforge.cli import index_gen
from tests._two_oh import (
    _build_1x,
    _build_2_0,
    _write,
    make_invalid_config,
    make_mixed,
    make_pair,
)


def _print(folder, capsys):
    """Run `process(folder, "print")`; return (rc: int, stdout: str, stderr: str)."""
    capsys.readouterr()
    rc = index_gen.process(folder, "print")
    out = capsys.readouterr()
    return rc, out.out, out.err


GOLDEN_1X = (
    "# Memory Index\n\n\n"
    + index_gen.GENERATED_HEADER
    + "\n## Pinned\n\n- [Alpha](decision_a.md): Alpha decision.\n"
    "\n## (no topic)\n\n- [Beta](decision_b.md): Beta decision.\n"
    "- [Delta](restricted_d.md): Delta restricted.\n"
    "- [Epsilon](access_e.md): Epsilon labelled.\n"
    "- [Topic](topic/README.md): Topic rollup.\n"
)

DELTA_LINE = "- [Delta](restricted_d.md): Delta restricted.\n"
GOLDEN_2_0 = GOLDEN_1X.replace(DELTA_LINE, "")


def test_1x_output_is_unchanged(tmp_path: Path, capsys):
    """Pins: the 1.x rendering contract (golden output byte-for-byte)."""
    pair = make_pair(tmp_path)
    rc, out, err = _print(pair.one, capsys)
    assert rc == 0
    assert err == ""
    assert out == GOLDEN_1X


def test_2_0_output_equals_1x_output(tmp_path: Path, capsys):
    """Pins: a 2.0 folder renders the same index as its 1.x form except for the memory above the default ceiling (names were file stems, pinned was lost, detail and index.md were listed)."""
    pair = make_pair(tmp_path)
    rc_one, out_one, _ = _print(pair.one, capsys)
    rc_two, out_two, _ = _print(pair.two, capsys)
    assert rc_one == 0
    assert rc_two == 0
    assert out_two == out_one.replace(DELTA_LINE, "")
    assert out_two == GOLDEN_2_0


def test_2_0_generated_files_are_not_listed(tmp_path: Path, capsys):
    """Pins: generated index.md and log.md files are skipped in a 2.0 folder but a 1.x memory named index.md stays listed."""
    pair = make_pair(tmp_path)
    rc, out, _ = _print(pair.two, capsys)
    assert rc == 0
    assert "index.md" not in out
    assert "MemForge memory store" not in out
    _write(
        pair.two / "log.md",
        "---\nname: Log\ntype: reference\ndescription: A generated log.\ntier: index\n---\nbody\n",
    )
    rc, out, _ = _print(pair.two, capsys)
    assert rc == 0
    assert "Log" not in out
    idx = tmp_path / "idx"
    _build_1x(
        idx,
        {
            "index.md": (
                {
                    "name": "Real",
                    "uid": "u-i",
                    "description": "A real memory named index.",
                    "type": "reference",
                    "tier": "index",
                    "status": "active",
                    "owner": "team",
                    "created": "2026-01-01",
                    "tags": ["t"],
                    "sensitivity": "internal",
                },
                "body\n",
            )
        },
    )
    rc, out, _ = _print(idx, capsys)
    assert rc == 0
    assert "[Real](index.md)" in out


def test_archive_dot_folder_is_not_listed(tmp_path: Path, capsys):
    """Pins: .archive/ in a 2.0 folder and archive/ in a 1.x folder are never listed."""
    pair = make_pair(tmp_path)
    fm_1x = {
        "name": "Ghost",
        "uid": "u-ghost",
        "description": "Ghost archived.",
        "type": "reference",
        "tier": "index",
        "status": "active",
        "owner": "team",
        "created": "2026-01-01",
        "tags": ["t"],
        "sensitivity": "internal",
    }
    ghost_2_0 = to_2_0(dict(fm_1x))
    _write(pair.two / ".archive" / "README.md", render_canonical(ghost_2_0, "x\n"))
    rc, out, _ = _print(pair.two, capsys)
    assert rc == 0
    assert "Ghost" not in out
    _write(pair.one / "archive" / "README.md", frontmatter.render(dict(fm_1x), "x\n"))
    rc, out, _ = _print(pair.one, capsys)
    assert rc == 0
    assert "Ghost" not in out


def _claim_memories() -> dict[str, tuple[dict, str]]:
    def claim(name: str, uid: str, owner: str, updated: str) -> tuple[dict, str]:
        return (
            {
                "name": name,
                "uid": uid,
                "description": f"{name} claim.",
                "type": "feedback",
                "tier": "index",
                "status": "active",
                "owner": owner,
                "updated": updated,
                "created": "2026-01-01",
                "tags": ["t"],
                "decision_topic": "pick",
                "sensitivity": "internal",
            },
            f"{name} body.\n",
        )

    return {
        "claim_a.md": claim("Claim A", "u-ca", "alice", "2026-02-01"),
        "claim_b.md": claim("Claim B", "u-cb", "bob", "2026-03-01"),
    }


def test_competing_claims_block_equal_in_both_forms(tmp_path: Path, capsys):
    """Pins: the decision-topic competing-claims block survives in a 2.0 folder (the group was silently dropped)."""
    memories = _claim_memories()
    c1 = tmp_path / "c1"
    c2 = tmp_path / "c2"
    _build_1x(c1, memories)
    _build_2_0(c2, memories)
    rc1, out1, _ = _print(c1, capsys)
    rc2, out2, _ = _print(c2, capsys)
    assert rc1 == 0
    assert rc2 == 0
    assert out1 == out2
    assert "# memforge:competing-claims:begin" in out2
    assert "uid: u-ca" in out2
    assert "uid: u-cb" in out2


def test_access_conflict_memory_is_left_out_and_restricted(tmp_path: Path, capsys):
    """Pins: a memory with conflicting access labels is left out of the pointer list with a warning and shows restricted: true in the claims block."""
    memories = _claim_memories()
    fm_b, body_b = memories["claim_b.md"]
    fm_b = dict(fm_b)
    fm_b["access"] = "team-x"
    memories["claim_b.md"] = (fm_b, body_b)
    conf = tmp_path / "conf"
    _build_2_0(conf, memories)
    path_b = conf / "claim_b.md"
    fm, body = frontmatter.parse(path_b.read_text(encoding="utf-8"))
    fm["x-memforge-access"] = "team-y"
    _write(path_b, frontmatter.render(fm, body))
    rc, out, err = _print(conf, capsys)
    assert rc == 0
    assert "[Claim A](claim_a.md)" in out
    assert "[Claim B]" not in out
    lines = out.split("\n")
    idx = next(i for i, line in enumerate(lines) if line.strip() == "- uid: u-cb")
    assert lines[idx + 1].strip() == "restricted: true"
    assert err.count("access labels conflict") == 1


def test_nested_access_conflict_is_warned_and_restricted(tmp_path: Path, capsys):
    """Pins: a conflicting memory in a subfolder, which the pointer list never reads, still warns once and shows restricted: true."""
    memories = _claim_memories()
    memories["sub/claim_c.md"] = (
        {
            "name": "Claim C",
            "uid": "u-cc",
            "description": "Claim C claim.",
            "type": "feedback",
            "tier": "index",
            "status": "active",
            "owner": "carol",
            "updated": "2026-04-01",
            "created": "2026-01-01",
            "tags": ["t"],
            "decision_topic": "pick",
            "sensitivity": "internal",
            "access": "team-x",
        },
        "Claim C body.\n",
    )
    memories["sub/detail_x.md"] = (
        {
            "name": "Detail X",
            "uid": "u-dx",
            "description": "Detail X note.",
            "type": "reference",
            "tier": "detail",
            "status": "active",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
            "sensitivity": "internal",
            "access": "team-x",
        },
        "Detail X body.\n",
    )
    nest = tmp_path / "nest"
    _build_2_0(nest, memories)
    for rel in ("sub/claim_c.md", "sub/detail_x.md"):
        path = nest / rel
        fm, body = frontmatter.parse(path.read_text(encoding="utf-8"))
        fm["x-memforge-access"] = "team-y"
        _write(path, frontmatter.render(fm, body))
    rc, out, err = _print(nest, capsys)
    assert rc == 0
    assert err.count("access labels conflict") == 2
    lines = out.split("\n")
    idx = next(i for i, line in enumerate(lines) if line.strip() == "- uid: u-cc")
    assert lines[idx + 1].strip() == "restricted: true"
    assert "u-dx" not in out
    assert "Claim C" not in out
    assert "[Claim A](claim_a.md)" in out


def test_mixed_form_folder_matches_1x_output(tmp_path: Path, capsys):
    """Pins: a 1.0-form file inside a 2.0 folder reads the same as in a 1.x folder (the memory above the default ceiling is left out of the 2.0 folder)."""
    mixed = make_mixed(tmp_path)
    (tmp_path / "p").mkdir()
    pair = make_pair(tmp_path / "p")
    rc_mixed, out_mixed, _ = _print(mixed, capsys)
    rc_one, out_one, _ = _print(pair.one, capsys)
    assert rc_mixed == 0
    assert rc_one == 0
    assert out_mixed == out_one.replace(DELTA_LINE, "")


def test_broken_config_refuses_and_prints_nothing(tmp_path: Path, capsys):
    """Pins: a folder whose config has a bad spec_version is refused (exit 1, no index text on stdout), not read as 1.x."""
    folder = make_invalid_config(tmp_path)
    rc, out, err = _print(folder, capsys)
    assert rc == 1
    assert out == ""
    assert "fix .memforge/config.yaml" in err
    assert "MEMORY.md not built" in err


def test_parentless_ignores_generated_files_and_dot_archive(tmp_path: Path):
    """Pins: parentless_subfolders does not count .archive/ or generated index.md files in a 2.0 folder."""
    pair = make_pair(tmp_path)
    assert index_gen.parentless_subfolders(pair.two) == []
    _write(pair.two / "solo" / "index.md", "---\nokf_version: \"0.1\"\n---\nbody\n")
    assert index_gen.parentless_subfolders(pair.two) == []
    _write(pair.two / "solo" / "real.md", "---\nname: R\ntype: reference\n---\nbody\n")
    assert index_gen.parentless_subfolders(pair.two) == [("solo", 1)]


def test_write_then_check_is_clean_on_2_0(tmp_path: Path, capsys):
    """Pins: write mode produces the canonical MEMORY.md in a 2.0 folder, check agrees, and index.md is left untouched."""
    pair = make_pair(tmp_path)
    before = (pair.two / "index.md").read_bytes()
    capsys.readouterr()
    rc = index_gen.process(pair.two, "write")
    assert rc == 0
    assert (pair.two / "MEMORY.md").read_text(encoding="utf-8") == GOLDEN_2_0
    capsys.readouterr()
    assert index_gen.process(pair.two, "check") == 0
    assert (pair.two / "index.md").read_bytes() == before
