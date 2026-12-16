"""Tests for the DLP sensitivity cross-check on 2.0-form memories."""

from __future__ import annotations

import sys
from pathlib import Path

from memforge.bundle import render_canonical
from memforge.bundle_migrate import to_2_0
from memforge.cli import dlp_scan
from memforge.cli._config import parse_frontmatter_sensitivity
from tests._two_oh import make_pair


# Secret-shaped strings are assembled at runtime so no literal appears here.
ARN = "arn:aws:iam::" + "123456789012" + ":role/example"


def _two_oh_text(sensitivity: str, body: str) -> str:
    """Build a canonical 2.0 file for a probe memory with the given label."""
    fm = {
        "name": "Probe",
        "uid": "u-p",
        "description": "Probe.",
        "type": "feedback",
        "tier": "index",
        "status": "active",
        "sensitivity": sensitivity,
        "owner": "team",
        "created": "2026-01-01",
        "tags": ["t"],
    }
    new_fm = to_2_0(dict(fm), superseded_by_path=None, competing_claim=False)
    return render_canonical(new_fm, body)


# ---------------------------------------------------------------------------
# Cross-check on 2.0-form memories
# ---------------------------------------------------------------------------


def test_two_oh_public_label_with_secret_is_a_blocker():
    text = _two_oh_text("public", "Role " + ARN + "\n")
    notes, content = dlp_scan._scan_decoded(text, Path("x.md"))
    assert isinstance(notes, list) and isinstance(content, list)
    result = dlp_scan.check_sensitivity_mismatch(text, Path("x.md"), content)
    assert result is not None
    assert result.pattern == "sensitivity_label_mismatch"
    assert result.severity == "BLOCKER"


def test_two_oh_matching_label_is_clean():
    text = _two_oh_text("restricted", "Role " + ARN + "\n")
    notes, content = dlp_scan._scan_decoded(text, Path("x.md"))
    result = dlp_scan.check_sensitivity_mismatch(text, Path("x.md"), content)
    assert result is None


# ---------------------------------------------------------------------------
# Bare vs prefixed label resolution
# ---------------------------------------------------------------------------


def test_two_oh_both_forms_differ_uses_the_higher():
    text = _two_oh_text("restricted", "b\n")
    lowered = text.replace("\nsensitivity: restricted\n", "\nsensitivity: public\n")
    assert lowered != text
    assert "\nx-memforge-sensitivity: restricted\n" in lowered
    assert parse_frontmatter_sensitivity(lowered) == (True, "restricted")

    raised = text.replace(
        "\nx-memforge-sensitivity: restricted\n", "\nx-memforge-sensitivity: public\n"
    )
    assert raised != text
    assert "\nsensitivity: restricted\n" in raised
    assert parse_frontmatter_sensitivity(raised) == (True, "restricted")


def test_two_oh_unknown_label_defaults_to_internal():
    text = _two_oh_text("restricted", "b\n")
    bogus = text.replace("\nsensitivity: restricted\n", "\nsensitivity: bogus\n")
    assert bogus != text
    bogus = bogus.replace(
        "\nx-memforge-sensitivity: restricted\n", "\nx-memforge-sensitivity: bogus\n"
    )
    assert bogus != text
    assert parse_frontmatter_sensitivity(bogus) == (True, "internal")


# ---------------------------------------------------------------------------
# Generated index files
# ---------------------------------------------------------------------------


def test_generated_index_is_not_a_memory_file(tmp_path):
    pair = make_pair(tmp_path)
    text = (pair.two / "index.md").read_text(encoding="utf-8")
    assert parse_frontmatter_sensitivity(text) == (False, "internal")
    findings = [dlp_scan.Finding(Path("index.md"), 1, "aws_arn", "MAJOR", "x")]
    assert dlp_scan.check_sensitivity_mismatch(text, Path("index.md"), findings) is None


# ---------------------------------------------------------------------------
# 1.x and 2.0 agreement
# ---------------------------------------------------------------------------


def test_one_x_and_two_oh_agree_on_every_memory(tmp_path):
    pair = make_pair(tmp_path)
    compared = 0
    for path in sorted(pair.one.rglob("*.md")):
        rel = path.relative_to(pair.one).as_posix()
        if "archive" in Path(rel).parts:
            continue
        mirror_rel = (
            rel.replace("archive/", ".archive/", 1) if rel.startswith("archive/") else rel
        )
        mirror = pair.two / Path(mirror_rel)
        assert mirror.exists(), mirror_rel
        text_one = path.read_text(encoding="utf-8")
        text_two = mirror.read_text(encoding="utf-8")
        assert parse_frontmatter_sensitivity(text_one) == parse_frontmatter_sensitivity(text_two)
        is_mf, _sens = parse_frontmatter_sensitivity(text_one)
        assert is_mf is True
        compared += 1
    assert compared >= 5


# ---------------------------------------------------------------------------
# Golden 1.x parse tuples
# ---------------------------------------------------------------------------


def test_one_x_golden_is_unchanged():
    assert parse_frontmatter_sensitivity(
        "---\nname: x\ntype: user\nsensitivity: restricted\n---\nb\n"
    ) == (True, "restricted")
    assert parse_frontmatter_sensitivity("---\nname: x\n---\nb\n") == (False, "internal")
    assert parse_frontmatter_sensitivity("---\nname: x\ntype: user\n---\nb\n") == (True, "internal")
    assert parse_frontmatter_sensitivity("no frontmatter") == (False, "internal")


# ---------------------------------------------------------------------------
# memory_folder_files archive listing
# ---------------------------------------------------------------------------


def test_memory_folder_files_lists_archive_files(tmp_path, monkeypatch):
    store = tmp_path / "store"
    for rel in ("a.md", "archive/b.md", ".archive/c.md", "sub/d.md"):
        target = store / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n", encoding="utf-8", newline="\n")

    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))
    names = sorted(
        p.relative_to(store).as_posix() for p, _root in dlp_scan.memory_folder_files()
    )
    assert names == [".archive/c.md", "a.md", "archive/b.md", "sub/d.md"]


# ---------------------------------------------------------------------------
# CLI end to end
# ---------------------------------------------------------------------------


def test_cli_blocks_a_mislabelled_two_oh_store(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    store.mkdir(parents=True, exist_ok=True)
    (store / "m.md").write_text(
        _two_oh_text("public", "Role " + ARN + "\n"), encoding="utf-8", newline="\n"
    )
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["memory-dlp-scan", "--memory-folders", "--strict", "--no-detect-secrets"])
    rc = dlp_scan.main()
    out = capsys.readouterr().out
    assert rc == 1
    assert "sensitivity_label_mismatch" in out


def test_cli_scans_dot_archive_but_does_not_judge_its_label(tmp_path, monkeypatch, capsys):
    store = tmp_path / "store"
    store.mkdir(parents=True, exist_ok=True)
    (store / "ok.md").write_text(
        _two_oh_text("internal", "Plain note.\n"), encoding="utf-8", newline="\n"
    )
    archive = store / ".archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "old.md").write_text(
        _two_oh_text("public", "Role " + ARN + "\n"), encoding="utf-8", newline="\n"
    )
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["memory-dlp-scan", "--memory-folders", "--strict", "--no-detect-secrets"])
    rc = dlp_scan.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "sensitivity_label_mismatch" not in out
    assert "aws_arn" in out and "old.md" in out
