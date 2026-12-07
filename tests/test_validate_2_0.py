"""Tests for memory-validate on 2.0 folders."""

from __future__ import annotations

from pathlib import Path

from memforge.cli import validate
from memforge.frontmatter import parse, render
from tests._two_oh import _build_1x, _build_2_0


# ---------------------------------------------------------------------------
# Module helpers
# ---------------------------------------------------------------------------


def _member(uid: str, name: str, **extra) -> dict:
    return {
        "name": name,
        "uid": uid,
        "description": name + " claim.",
        "type": "feedback",
        "tier": "index",
        "status": "active",
        "owner": "team",
        "created": "2026-01-01",
        "tags": ["t"],
        "sensitivity": "internal",
        **extra,
    }


def _members() -> dict[str, tuple[dict, str]]:
    return {
        "a.md": (_member("mem-a", "Alpha"), "Use alpha.\n"),
        "b.md": (_member("mem-b", "Beta"), "Use beta.\n"),
    }


def _codes(path: Path, root: Path | None = None) -> list[str]:
    return [f.code for f in validate.validate_file(path, root)]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_a_canonical_2_0_folder_validates_clean(tmp_path: Path) -> None:
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    _write(folder / ".archive" / "old.md", render({"name": "Old", "uid": "mem-o"}, "Old.\n"))
    assert validate.main(["--path", str(folder), "--strict"]) == 0


def test_a_1_0_form_file_in_a_2_0_folder_is_not_canonical(tmp_path: Path) -> None:
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    _write(folder / "c.md", render(_member("mem-c", "Gamma"), "Use gamma.\n"))
    codes = _codes(folder / "c.md", folder)
    assert codes == ["non_canonical_form"]
    assert validate.main(["--path", str(folder), "--strict"]) == 1
    # A soft finding fails only under --strict.
    assert validate.main(["--path", str(folder)]) == 0


def test_a_bare_lifecycle_key_beside_the_prefixed_one_is_not_canonical(tmp_path: Path) -> None:
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    fm, body = parse((folder / "a.md").read_text(encoding="utf-8"))
    fm["uid"] = "mem-other"
    _write(folder / "a.md", render(fm, body))
    assert "non_canonical_form" in _codes(folder / "a.md", folder)


def test_the_same_1_0_form_file_in_a_1x_folder_is_clean(tmp_path: Path) -> None:
    folder = tmp_path / "one"
    _build_1x(folder, _members())
    assert _codes(folder / "a.md", folder) == []
    assert validate.main(["--path", str(folder), "--strict"]) == 0


def test_a_generated_index_in_a_2_0_folder_is_not_checked_as_a_memory(tmp_path: Path) -> None:
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    assert (folder / "index.md").exists()
    assert _codes(folder / "index.md", folder) == []


def test_a_memory_named_index_in_a_1x_folder_is_checked(tmp_path: Path) -> None:
    folder = tmp_path / "one"
    _write(folder / "index.md", render({"name": "Idx", "uid": "mem-i"}, "Idx.\n"))
    assert "missing_field" in _codes(folder / "index.md", folder)


def test_an_archive_folder_of_either_name_is_not_walked(tmp_path: Path) -> None:
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    _write(folder / ".archive" / "old.md", render({"name": "Old"}, "Old.\n"))
    _write(folder / "archive" / "older.md", render({"name": "Older"}, "Older.\n"))
    names = sorted(p.name for p, _root in validate._iter_target_files([folder], []))
    assert "old.md" not in names and "older.md" not in names
    assert "a.md" in names


def test_a_file_named_on_the_command_line_finds_its_2_0_folder(tmp_path: Path) -> None:
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    _write(folder / "c.md", render(_member("mem-c", "Gamma"), "Use gamma.\n"))
    # No root given: the folder is found from the file's own location.
    assert _codes(folder / "c.md") == ["non_canonical_form"]
    assert _codes(folder / "a.md") == []


def test_a_broken_config_is_an_error_not_a_pass(tmp_path: Path) -> None:
    folder = tmp_path / "bad"
    _build_1x(folder, _members())
    _write(folder / ".memforge" / "config.yaml", 'spec_version: "not-a-version"\n')
    findings = validate.validate_file(folder / "a.md", folder)
    assert [f.code for f in findings] == ["folder_format"]
    assert findings[0].level == "error"
    assert validate.main(["--path", str(folder)]) == 1


def test_conflicting_access_labels_are_an_error(tmp_path: Path) -> None:
    folder = tmp_path / "two"
    _build_2_0(folder, _members())
    _write(
        folder / "c.md",
        render(_member("mem-c", "Gamma", access="team-a", **{"x-memforge-access": "team-b"}), "Use gamma.\n"),
    )
    findings = validate.validate_file(folder / "c.md", folder)
    assert [f.code for f in findings] == ["access_label_conflict"]
    assert findings[0].level == "error"


def test_a_store_below_a_folder_named_archive_is_still_checked(tmp_path: Path) -> None:
    """Only a folder below the store root exempts a file; an ancestor named like an archive folder does not."""
    folder = tmp_path / ".archive" / "two"
    _build_2_0(folder, _members())
    _write(folder / "c.md", render(_member("mem-c", "Gamma"), "Use gamma.\n"))
    assert _codes(folder / "c.md") == ["non_canonical_form"]
    assert _codes(folder / "c.md", folder) == ["non_canonical_form"]
    assert _codes(folder / "a.md", folder) == []