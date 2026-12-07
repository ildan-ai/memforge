"""Tests for the default sensitivity ceiling in the memory-recall CLI."""

from __future__ import annotations

import json
from pathlib import Path

from memforge.cli import recall as cli
from tests._two_oh import _build_1x, _build_2_0, _config


def _memories(prefix: str = "") -> dict[str, tuple[dict, str]]:
    def one(name: str, uid: str, sensitivity: str) -> tuple[dict, str]:
        return (
            {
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
            },
            f"{name} body.\n",
        )

    return {
        "open_a.md": one("Openmem", f"{prefix}u-open", "internal"),
        "secret_b.md": one("Hiddenmem", f"{prefix}u-hid", "restricted"),
    }


def _uids(capsys, folder: Path, *extra: str) -> list[str]:
    """Run the CLI for the query "login" with --format json; return the sorted hit uids (list[str])."""
    capsys.readouterr()
    rc = cli.main(["--path", str(folder), "--rebuild", "--format", "json", *extra, "login"])
    assert rc == 0
    text = capsys.readouterr().out
    return sorted(h["uid"] for h in json.loads(text)) if text.strip() else []


def test_2_0_default_ceiling_hides_the_restricted_memory(tmp_path, capsys):
    """Pins: a 2.0 folder must apply its default ceiling (internal) at recall time so a restricted memory is not injected without an explicit flag."""
    folder = tmp_path / "two"
    _build_2_0(folder, _memories())
    assert _uids(capsys, folder) == ["u-open"]


def test_1x_folder_has_no_default_ceiling(tmp_path, capsys):
    """Pins: a 1.x folder has no default ceiling, so its restricted memory is still returned when no --sensitivity-max flag is given."""
    folder = tmp_path / "one"
    _build_1x(folder, _memories())
    assert _uids(capsys, folder) == ["u-hid", "u-open"]


def test_explicit_flag_overrides_the_default_on_2_0(tmp_path, capsys):
    """Pins: an explicit --sensitivity-max flag must override the 2.0 default ceiling in both directions (widening to restricted, tightening to public)."""
    folder = tmp_path / "two"
    _build_2_0(folder, _memories())
    assert _uids(capsys, folder, "--sensitivity-max", "restricted") == ["u-hid", "u-open"]
    assert _uids(capsys, folder, "--sensitivity-max", "public") == []


def test_configured_recall_ceiling_is_honored(tmp_path, capsys):
    """Pins: recall.sensitivity_max in the 2.0 config must be honored, widening or tightening the default ceiling."""
    folder = tmp_path / "two"
    _build_2_0(folder, _memories())
    _config(folder, 'spec_version: "2.0.0"\nrecall:\n  sensitivity_max: restricted\n')
    assert _uids(capsys, folder) == ["u-hid", "u-open"]
    _config(folder, 'spec_version: "2.0.0"\nrecall:\n  sensitivity_max: public\n')
    assert _uids(capsys, folder) == []


def test_bad_configured_ceiling_falls_back_to_internal(tmp_path, capsys):
    """Pins: an invalid recall.sensitivity_max value must fall back to the internal default and warn on stderr, not fail open without a ceiling."""
    folder = tmp_path / "two"
    _build_2_0(folder, _memories())
    _config(folder, 'spec_version: "2.0.0"\nrecall:\n  sensitivity_max: secret\n')
    capsys.readouterr()
    rc = cli.main(["--path", str(folder), "--rebuild", "--format", "json", "login"])
    assert rc == 0
    text = capsys.readouterr()
    hits = json.loads(text.out)
    assert sorted(h["uid"] for h in hits) == ["u-open"]
    assert "sensitivity_max must be one of" in text.err


def test_ceiling_follows_the_folder_not_the_cached_payload_name(tmp_path):
    """Pins: _under_default_ceiling must use the folder at the payload's position, never the folder name cached inside the payload."""
    one = tmp_path / "one"
    _build_1x(one, _memories())
    two = tmp_path / "two"
    _build_2_0(two, _memories())

    payload_for_two = {
        "folder": str(one),
        "entries": {
            "u-open": {"sensitivity": "internal"},
            "u-hid": {"sensitivity": "restricted"},
        },
    }
    kept = cli._under_default_ceiling([payload_for_two], [two])
    assert len(kept) == 1
    assert sorted(kept[0]["entries"]) == ["u-open"]

    untouched = cli._under_default_ceiling([payload_for_two], [one])
    assert len(untouched) == 1
    assert sorted(untouched[0]["entries"]) == ["u-hid", "u-open"]
    assert untouched[0] is payload_for_two


def test_mixed_folders_filter_each_by_its_own_form(tmp_path, capsys):
    """Pins: with several --path folders in one call, each folder's hits are filtered by that folder's own ceiling (1.x none, 2.0 default internal)."""
    one = tmp_path / "one"
    _build_1x(one, _memories())
    two = tmp_path / "two"
    _build_2_0(two, _memories("b-"))

    capsys.readouterr()
    rc = cli.main(
        [
            "--path", str(one),
            "--path", str(two),
            "--rebuild",
            "--format", "json",
            "login",
        ]
    )
    assert rc == 0
    hits = json.loads(capsys.readouterr().out)

    by_folder: dict[str, set[str]] = {}
    for h in hits:
        by_folder.setdefault(str(Path(h["folder"]).resolve()), set()).add(h["uid"])

    assert "u-hid" in by_folder[str(one.resolve())]
    assert "b-u-open" in by_folder[str(two.resolve())]
    assert "b-u-hid" not in by_folder[str(two.resolve())]
