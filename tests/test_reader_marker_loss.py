"""Pins that the reader keeps its ceiling when the 2.0 marker is lost."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from memforge.cli import index_gen, recall as cli
from memforge.cli._config import default_sensitivity_ceiling
from memforge.bundle_view import folder_holds_2_0_form
from tests._two_oh import _build_1x, _build_2_0, _config, _write

LOST = ("deleted", "rolled-back", "no-key")
LEAKS = (
    "Hiddenmem",
    "Privmem",
    "Hiddenmem login flow notes.",
    "Privmem login flow notes.",
)


def _memories() -> dict[str, tuple[dict, str]]:
    entries: dict[str, tuple[dict, str]] = {}
    for name, uid, sensitivity, rel in (
        ("Openmem", "u-open", "internal", "open_a.md"),
        ("Hiddenmem", "u-hid", "restricted", "secret_b.md"),
        ("Privmem", "u-priv", "privileged", "priv_c.md"),
    ):
        fm = {
            "name": name,
            "uid": uid,
            "description": f"{name} login flow notes.",
            "type": "reference",
            "tier": "index",
            "status": "active",
            "sensitivity": sensitivity,
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
        }
        entries[rel] = (fm, f"{name} body.\n")
    return entries


def _lose(folder: Path, how: str) -> None:
    if how == "deleted":
        os.remove(folder / ".memforge" / "config.yaml")
    elif how == "rolled-back":
        _config(
            folder,
            'spec_version: "1.0.0"\nrecall:\n  sensitivity_max: restricted\nindex:\n  sensitivity_max: restricted\n',
        )
    else:
        _config(folder, "audit:\n  audit_window_days: 30\n")


def _recall(capsys, folder: Path, *extra: str) -> tuple[int, str, str]:
    capsys.readouterr()
    rc = cli.main(["--path", str(folder), "--rebuild", "--format", "json", *extra, "login"])
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def _uids(out: str) -> list[str]:
    if not out.strip():
        return []
    return sorted(h["uid"] for h in json.loads(out))


def _print(capsys, folder: Path) -> tuple[int, str, str]:
    capsys.readouterr()
    rc = index_gen.process(folder, "print")
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


@pytest.mark.parametrize("how", LOST)
def test_recall_keeps_the_ceiling_when_the_marker_is_lost(tmp_path, capsys, how):
    """Pins: recall drops the 2.0 ceiling when .memforge/config.yaml is deleted, rolled back, or loses its ceiling key."""
    folder = tmp_path / "two"
    _build_2_0(folder, _memories())
    assert _uids(_recall(capsys, folder)[1]) == ["u-open"]
    _lose(folder, how)
    rc, out, err = _recall(capsys, folder)
    assert rc == 0
    assert _uids(out) == ["u-open"]
    assert "holds 2.0-form files" in err
    assert not any(leak in out for leak in LEAKS)


@pytest.mark.parametrize("how", LOST)
def test_index_gen_keeps_the_ceiling_when_the_marker_is_lost(tmp_path, capsys, how):
    """Pins: index-gen print leaks restricted entries when .memforge/config.yaml is deleted, rolled back, or loses its ceiling key."""
    folder = tmp_path / "two"
    _build_2_0(folder, _memories())
    _lose(folder, how)
    rc, out, err = _print(capsys, folder)
    assert rc == 0
    assert "Openmem" in out
    assert not any(leak in out for leak in LEAKS)
    assert "holds 2.0-form files" in err


@pytest.mark.parametrize("how", LOST)
def test_index_gen_write_keeps_restricted_out_of_memory_md(tmp_path, how):
    """Pins: index-gen write leaks restricted entries into MEMORY.md when .memforge/config.yaml is deleted, rolled back, or loses its ceiling key."""
    folder = tmp_path / "two"
    _build_2_0(folder, _memories())
    _lose(folder, how)
    assert index_gen.process(folder, "write") == 0
    text = (folder / "MEMORY.md").read_text(encoding="utf-8")
    assert "Openmem" in text
    assert not any(leak in text for leak in LEAKS)


def test_lost_marker_ignores_a_raised_configured_ceiling(tmp_path):
    """Pins: a 1.0-form config raises the ceiling to restricted because the 2.0 marker is gone."""
    folder = tmp_path / "two"
    _build_2_0(folder, _memories())
    _lose(folder, "rolled-back")
    assert default_sensitivity_ceiling(folder, "recall") == "internal"
    assert default_sensitivity_ceiling(folder, "index") == "internal"


def test_a_parent_config_is_not_searched(tmp_path, capsys):
    """Pins: the reader climbs to a parent .memforge/config.yaml and applies its restricted ceiling to a child store."""
    outer = tmp_path / "outer"
    _config(outer, 'spec_version: "2.0.0"\nrecall:\n  sensitivity_max: restricted\nindex:\n  sensitivity_max: restricted\n')
    store = outer / "two"
    _build_2_0(store, _memories())
    os.remove(store / ".memforge" / "config.yaml")
    assert default_sensitivity_ceiling(store, "recall") == "internal"
    assert _uids(_recall(capsys, store)[1]) == ["u-open"]


def test_explicit_flag_still_overrides_a_lost_marker(tmp_path, capsys):
    """Pins: recall loses its explicit --sensitivity-max override when .memforge/config.yaml is deleted."""
    folder = tmp_path / "two"
    _build_2_0(folder, _memories())
    _lose(folder, "deleted")
    rc, out, _ = _recall(capsys, folder, "--sensitivity-max", "restricted")
    assert rc == 0
    assert _uids(out) == ["u-hid", "u-open"]


@pytest.mark.parametrize("form", ("2.0", "1.x"))
def test_unparseable_config_refuses(tmp_path, capsys, form):
    """Pins: an unparseable .memforge/config.yaml silently injects memories instead of skipping the folder."""
    folder = tmp_path / "s"
    if form == "2.0":
        _build_2_0(folder, _memories())
    else:
        _build_1x(folder, _memories())
    _config(folder, "spec_version: [unterminated\n")
    rc, out, err = _recall(capsys, folder)
    assert rc == 0
    assert out.strip() == ""
    assert "folder skipped" in err
    rc, out, err = _print(capsys, folder)
    assert rc == 1
    assert out == ""
    assert "fix .memforge/config.yaml" in err
    assert index_gen.process(folder, "write") == 1
    assert not os.path.exists(folder / "MEMORY.md")


def test_unparseable_config_still_honors_the_explicit_flag(tmp_path, capsys):
    """Pins: recall drops the explicit --sensitivity-max override when .memforge/config.yaml is unparseable."""
    folder = tmp_path / "s"
    _build_2_0(folder, _memories())
    _config(folder, "spec_version: [unterminated\n")
    rc, out, _ = _recall(capsys, folder, "--sensitivity-max", "restricted")
    assert rc == 0
    assert _uids(out) == ["u-hid", "u-open"]


def test_looped_config_refuses(tmp_path, capsys):
    """Pins: a symlink loop at .memforge silently injects memories instead of skipping the folder."""
    folder = tmp_path / "s"
    _build_2_0(folder, _memories())
    shutil.rmtree(folder / ".memforge")
    try:
        os.symlink(folder / "loop_b", folder / ".memforge")
        os.symlink(folder / ".memforge", folder / "loop_b")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available")
    rc, out, err = _recall(capsys, folder)
    assert rc == 0
    assert out.strip() == ""
    assert "folder skipped" in err
    rc, out, _ = _print(capsys, folder)
    assert rc == 1
    assert out == ""


@pytest.mark.parametrize("config", (None, 'spec_version: "1.0.0"\n'))
def test_genuine_1x_store_is_unchanged(tmp_path, capsys, config):
    """Pins: a genuine 1.x store is wrongly capped or has spurious warnings from the 2.0 marker check."""
    folder = tmp_path / "s"
    _build_1x(folder, _memories())
    if config is not None:
        _config(folder, config)
    assert default_sensitivity_ceiling(folder, "recall") is None
    rc, out, err = _recall(capsys, folder)
    assert rc == 0
    assert _uids(out) == ["u-hid", "u-open", "u-priv"]
    assert err == ""
    rc, out, err = _print(capsys, folder)
    assert rc == 0
    assert "Hiddenmem" in out
    assert "Privmem" in out
    assert err == ""


def test_a_1x_store_with_one_2_0_file_keeps_the_ceiling(tmp_path, capsys):
    """Pins: one 2.0-form file is not enough evidence, so the 1.x store is treated as 1.x and restricted entries leak."""
    folder = tmp_path / "s"
    _build_1x(folder, _memories())
    seed = tmp_path / "seed"
    _build_2_0(seed, {"open_a.md": _memories()["open_a.md"]})
    _write(folder / "open_two.md", (seed / "open_a.md").read_text(encoding="utf-8"))
    assert default_sensitivity_ceiling(folder, "recall") == "internal"
    _, out, _ = _print(capsys, folder)
    assert not any(leak in out for leak in LEAKS)


def _fm_file(folder: Path, name: str, front: str, body: str = "body\n") -> None:
    """Write one memory file whose frontmatter text is exactly ``front`` (bytes, LF)."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(("---\n" + front + "---\n" + body).encode("utf-8"))


EVIDENCE = {
    "plain": "x-memforge-name: A\ntype: reference\n",
    "indented": "  x-memforge-name: A\n  type: reference\n",
    "quoted": '"x-memforge-name": A\ntype: reference\n',
    "flow": "{x-memforge-name: A, type: reference}\n",
    "escaped": '"' + chr(92) + 'x78-memforge-name": A\ntype: reference\n',
}


@pytest.mark.parametrize("kind", sorted(EVIDENCE))
def test_a_prefixed_key_is_evidence_in_every_yaml_spelling(tmp_path, kind):
    """Pins: an indented, quoted or flow-style x-memforge- key is missed, so a lost marker drops the ceiling."""
    _fm_file(tmp_path / "s", "a.md", EVIDENCE[kind])
    assert folder_holds_2_0_form(tmp_path / "s") is True


def test_prefix_text_that_is_not_a_key_is_not_evidence(tmp_path):
    """Pins: x-memforge- in a value or in the body counts as evidence and caps a genuine 1.x store."""
    folder = tmp_path / "s"
    _fm_file(folder, "a.md", 'name: A\ndescription: "see x-memforge-name in the guide"\ntype: reference\n')
    _fm_file(folder, "b.md", "name: B\ntype: reference\n", body="x-memforge-name: not a key\n")
    assert folder_holds_2_0_form(folder) is False


def test_a_backslash_in_a_value_is_not_evidence(tmp_path):
    """Pins: a file whose frontmatter holds a backslash but no x-memforge- key is counted as 2.0 form."""
    folder = tmp_path / "s"
    _fm_file(folder, "a.md", 'name: A\ndescription: "C:\\\\dir"\ntype: reference\n')
    assert folder_holds_2_0_form(folder) is False


def test_a_malformed_file_with_only_a_backslash_is_not_evidence(tmp_path):
    """Pins: a file whose frontmatter does not parse and only holds a backslash is counted as 2.0 form."""
    folder = tmp_path / "s"
    _fm_file(folder, "a.md", "name: [unterminated\ndescription: " + chr(34) + "C:" + chr(92) + chr(92) + "dir" + chr(34) + "\n")
    assert folder_holds_2_0_form(folder) is False


def test_malformed_frontmatter_that_names_the_prefix_is_evidence(tmp_path):
    """Pins: a file whose frontmatter does not parse but names an x-memforge- key is passed over as no evidence."""
    _fm_file(tmp_path / "s", "a.md", "x-memforge-name: [unterminated\ntype: reference\n")
    assert folder_holds_2_0_form(tmp_path / "s") is True


def test_crlf_frontmatter_is_read(tmp_path):
    """Pins: a CRLF file carrying an x-memforge- key is missed."""
    folder = tmp_path / "s"
    folder.mkdir()
    (folder / "a.md").write_bytes(b"---\r\nx-memforge-name: A\r\ntype: reference\r\n---\r\nbody\r\n")
    assert folder_holds_2_0_form(folder) is True


def test_archive_and_non_memory_files_are_not_evidence(tmp_path):
    """Pins: a 2.0-form file under .archive/ or named MEMORY.md counts as evidence for the live folder."""
    folder = tmp_path / "s"
    _fm_file(folder / ".archive", "old.md", EVIDENCE["plain"])
    _fm_file(folder, "MEMORY.md", EVIDENCE["plain"])
    _fm_file(folder, "a.md", "name: A\ntype: reference\n")
    assert folder_holds_2_0_form(folder) is False


def test_a_file_that_cannot_be_read_is_no_evidence(tmp_path):
    """Pins: one unreadable memory file puts a ceiling on a genuine 1.x store, changing its output."""
    folder = tmp_path / "s"
    _build_1x(folder, _memories())
    _fm_file(folder, "z_locked.md", EVIDENCE["plain"])
    locked = folder / "z_locked.md"
    locked.chmod(0)
    try:
        try:
            open(locked, "rb").close()
            pytest.skip("this account can read a mode-0 file")
        except OSError:
            pass
        assert folder_holds_2_0_form(folder) is False
        assert default_sensitivity_ceiling(folder, "recall") is None
    finally:
        locked.chmod(0o644)


def test_indented_2_0_files_keep_the_ceiling_when_the_marker_is_lost(tmp_path, capsys):
    """Pins: a store whose files use an indented root mapping leaks restricted entries once the marker is lost."""
    folder = tmp_path / "two"
    _build_2_0(folder, _memories())
    for path in sorted(folder.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---\n"):
            continue
        head, sep, rest = text[4:].partition("\n---\n")
        if not sep:
            continue
        indented = "".join("  " + line + "\n" for line in head.split("\n") if line)
        path.write_bytes(("---\n" + indented + "---\n" + rest).encode("utf-8"))
    _lose(folder, "deleted")
    rc, out, _ = _recall(capsys, folder)
    assert rc == 0
    assert _uids(out) == ["u-open"]