"""Tests for audit config loading from audited stores rather than the working folder."""

from __future__ import annotations

from pathlib import Path

import pytest

from memforge.cli import audit


PUBLIC_TIER = "audit:\n  default_export_tier: public\n"
GATE_OFF = "audit:\n  default_export_tier: public\n  enforce_sensitivity_export_gate: false\n"

MEMORY_MD = "# Memory Index\n\n- [Probe](probe.md): a probe memory\n"

PROBE_MD = (
    "---\n"
    "name: Probe\n"
    "description: a probe memory\n"
    "type: reference\n"
    "uid: u-probe-1\n"
    "tier: index\n"
    "status: active\n"
    "sensitivity: restricted\n"
    "owner: team\n"
    "created: 2026-01-01\n"
    "tags: [t]\n"
    "---\n"
    "Body.\n"
)


def _store(root: Path, name: str, config: str | None) -> Path:
    store = root / name
    store.mkdir(parents=True)
    (store / "MEMORY.md").write_text(MEMORY_MD, encoding="utf-8", newline="\n")
    (store / "probe.md").write_text(PROBE_MD, encoding="utf-8", newline="\n")
    if config is not None:
        config_dir = store / ".memforge"
        config_dir.mkdir()
        (config_dir / "config.yaml").write_text(config, encoding="utf-8", newline="\n")
    return store


def _write_config(folder: Path, config: str) -> None:
    config_dir = folder / ".memforge"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text(config, encoding="utf-8", newline="\n")


def test_store_config_applies_when_run_from_elsewhere(tmp_path, monkeypatch, capsys):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    store = _store(tmp_path, "store", PUBLIC_TIER)
    rc = audit.main(["--path", str(store), "--strict"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "exceeds export tier 'public'" in out


def test_working_folder_config_does_not_apply_to_the_store(tmp_path, monkeypatch, capsys):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write_config(elsewhere, PUBLIC_TIER)
    monkeypatch.chdir(elsewhere)
    store = _store(tmp_path, "store", None)
    rc = audit.main(["--path", str(store), "--strict"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "exceeds export tier" not in out


def test_each_store_uses_its_own_config(tmp_path, monkeypatch, capsys):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    a = _store(tmp_path, "a", PUBLIC_TIER)
    b = _store(tmp_path, "b", None)
    rc = audit.main(["--path", str(a), "--path", str(b), "--strict"])
    out = capsys.readouterr().out
    assert rc == 1
    assert out.count("exceeds export tier 'public'") == 1


def test_working_folder_cannot_switch_off_a_store_gate(tmp_path, monkeypatch, capsys):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write_config(elsewhere, GATE_OFF)
    monkeypatch.chdir(elsewhere)
    store = _store(tmp_path, "store", PUBLIC_TIER)
    rc = audit.main(["--path", str(store), "--strict"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "exceeds export tier 'public'" in out


def test_explicit_export_tier_still_wins(tmp_path, monkeypatch, capsys):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    store = _store(tmp_path, "store", "audit:\n  default_export_tier: restricted\n")
    rc = audit.main(["--path", str(store), "--export-tier", "public", "--strict"])
    out = capsys.readouterr().out
    assert rc == 1

@pytest.mark.parametrize("config", [
    "audit: [\n",
    "spec_version: \"99.0.0\"\naudit:\n  enforce_sensitivity_export_gate: false\n",
    "audit:\n  enforce_sensitivity_export_gate: false\npad: " + "v" * 70000 + "\n",
], ids=["unparseable", "newer_than_the_tool", "over_the_size_limit"])
def test_unusable_store_config_fails_strict(tmp_path, monkeypatch, capsys, config):
    monkeypatch.chdir(tmp_path)
    store = _store(tmp_path, "store", config)
    rc = audit.main(["--path", str(store), "--strict"])
    out = capsys.readouterr().out
    assert rc == 1
    assert ".memforge/config.yaml" in out


def test_newer_spec_store_config_is_reported_and_not_applied(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    store = _store(tmp_path, "store", "spec_version: \"99.0.0\"\n" + GATE_OFF)
    rc = audit.main(["--path", str(store), "--strict"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "needs a newer MemForge" in out
    assert "exceeds export tier" not in out


def test_a_missing_store_config_is_not_a_violation(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    store = _store(tmp_path, "store", None)
    assert audit.main(["--path", str(store), "--strict"]) == 0


@pytest.mark.parametrize("config", [
    "audit: [\n",
    "spec_version: \"99.0.0\"\n",
    "audit:\n  enforce_sensitivity_export_gate: false\npad: " + "v" * 70000 + "\n",
], ids=["unparseable", "newer_than_the_tool", "over_the_size_limit"])
def test_unusable_config_above_the_store_fails_strict(tmp_path, monkeypatch, capsys, config):
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path, config)
    store = _store(tmp_path, "store", None)
    rc = audit.main(["--path", str(store), "--strict"])
    out = capsys.readouterr().out
    assert rc == 1
    assert ".memforge/config.yaml" in out
