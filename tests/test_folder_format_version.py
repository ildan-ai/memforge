"""A store config's `spec_version` is the folder format, whatever the package version is.

Package and spec 3.0.0 keep folder format 2.0.0. Both readers of the key (the
settings loader and the format reader) must give one answer for a given value,
and neither may follow the package version.
"""

from __future__ import annotations

import importlib.metadata
from pathlib import Path

import pytest

from memforge.bundle_migrate import FolderFormatError, folder_format
from memforge.cli._config import DEFAULTS, load_store_config

GATE_OFF = "audit:\n  enforce_sensitivity_export_gate: false\n"


@pytest.fixture(params=["2.0.2", "3.0.0", "3.4.1"])
def package_version(request, monkeypatch):
    real = importlib.metadata.version

    def fake(name):
        return request.param if name == "ildan-memforge" else real(name)

    monkeypatch.setattr(importlib.metadata, "version", fake)
    return request.param


def _store(tmp_path: Path, text: str) -> Path:
    store = tmp_path / "store"
    (store / ".memforge").mkdir(parents=True)
    (store / ".memforge" / "config.yaml").write_text(text, encoding="utf-8")
    return store


def test_the_default_is_the_folder_format_not_the_package(package_version):
    from memforge.cli._config import _default_spec_version

    assert _default_spec_version() == "2.0.0" == DEFAULTS["spec_version"]


def test_a_store_naming_format_2_is_usable_at_any_package_version(tmp_path, package_version):
    store = _store(tmp_path, 'spec_version: "2.0.0"\n' + GATE_OFF)

    cfg, problem = load_store_config(store)

    assert problem is None
    assert cfg["audit"]["enforce_sensitivity_export_gate"] is False
    assert folder_format(store) == "2.0"


@pytest.mark.parametrize("named", ["3.0.0", "3", "4.1.0"])
def test_a_store_naming_format_3_gets_one_answer_from_both_readers(tmp_path, package_version, named):
    store = _store(tmp_path, f'spec_version: "{named}"\n' + GATE_OFF)

    cfg, problem = load_store_config(store)
    with pytest.raises(FolderFormatError) as raised:
        folder_format(store)

    assert problem is not None and "needs a newer MemForge" in problem
    assert "needs a newer MemForge" in str(raised.value)
    assert "folder format 2.x" in problem and "folder format 2.x" in str(raised.value)
    assert cfg["audit"]["enforce_sensitivity_export_gate"] is True
