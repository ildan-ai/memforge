"""Tests for folder-format recognition and 1.0 <-> 2.0 per-file conversion.

See SPEC.md §"Migration operation (v2.0.0+, pending release)".
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from memforge.bundle import PREFIX, PREFIXED_KEYS
from memforge.bundle_migrate import (
    FolderFormatError,
    folder_format,
    to_1_0,
    to_2_0,
    values_equal_by_meaning,
)
from memforge.constants import VALID_STATUSES
from memforge.frontmatter import MAX_FRONTMATTER_BYTES

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _config_dir(tmp_path: Path, **config: Any) -> Path:
    """Create a folder with a .memforge/config.yaml and return the folder."""
    folder = tmp_path / "mfolder"
    (folder / ".memforge").mkdir(parents=True)
    with (folder / ".memforge" / "config.yaml").open("w") as f:
        yaml.dump(config, f)
    return folder


def _no_config_dir(tmp_path: Path) -> Path:
    """Create a folder with no .memforge/config.yaml."""
    folder = tmp_path / "mfnoconfig"
    (folder / ".memforge").mkdir(parents=True)
    return folder


def _to_2_0(**fm_kwargs: Any) -> dict:
    """Shorthand to call to_2_0 with a frontmatter dict.

    Use only when the dict keys are valid Python identifiers.
    """
    return to_2_0(dict(fm_kwargs))


# ---------------------------------------------------------------------------
# folder_format
# ---------------------------------------------------------------------------


class TestFolderFormat:
    def test_no_file_returns_1_x(self, tmp_path: Path) -> None:
        folder = _no_config_dir(tmp_path)
        assert folder_format(folder) == "1.x"

    def test_no_key_returns_1_x(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, audit={"enabled": True})
        assert folder_format(folder) == "1.x"

    def test_null_returns_1_x(self, tmp_path: Path) -> None:
        """A null spec_version is equivalent to absent, meaning 1.x.
        The 1.0 config loader treats a null spec_version as absent,
        matching the spec: a missing key is 1.x.
        """
        folder = _config_dir(tmp_path, spec_version=None)
        assert folder_format(folder) == "1.x"

    def test_int_1_returns_1_x(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version=1)
        assert folder_format(folder) == "1.x"

    def test_str_1_0_0_returns_1_x(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version="1.0.0")
        assert folder_format(folder) == "1.x"

    def test_int_2_returns_2_0(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version=2)
        assert folder_format(folder) == "2.0"

    def test_str_2_returns_2_0(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version="2")
        assert folder_format(folder) == "2.0"

    def test_str_2_0_0_returns_2_0(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version="2.0.0")
        assert folder_format(folder) == "2.0"

    def test_int_3_raises_upgrade(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version=3)
        with pytest.raises(FolderFormatError, match="needs a newer MemForge"):
            folder_format(folder)

    def test_int_4_raises_upgrade(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version=4)
        with pytest.raises(FolderFormatError, match="needs a newer MemForge"):
            folder_format(folder)

    def test_str_abc_raises_fix(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version="abc")
        with pytest.raises(FolderFormatError, match="fix .memforge/config.yaml"):
            folder_format(folder)

    def test_list_raises_fix(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version=[2])
        with pytest.raises(FolderFormatError, match="fix .memforge/config.yaml"):
            folder_format(folder)

    def test_float_2_5_raises_fix(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version=2.5)
        with pytest.raises(FolderFormatError, match="fix .memforge/config.yaml"):
            folder_format(folder)

    def test_true_raises_fix(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version=True)
        with pytest.raises(FolderFormatError, match="fix .memforge/config.yaml"):
            folder_format(folder)

    def test_false_raises_fix(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version=False)
        with pytest.raises(FolderFormatError, match="fix .memforge/config.yaml"):
            folder_format(folder)

    def test_broken_yaml_raises_fix(self, tmp_path: Path) -> None:
        folder = tmp_path / "broken_yaml"
        (folder / ".memforge").mkdir(parents=True)
        (folder / ".memforge" / "config.yaml").write_text("{unclosed: [")
        with pytest.raises(FolderFormatError, match="fix .memforge/config.yaml"):
            folder_format(folder)

    def test_over_size_cap_raises(self, tmp_path: Path) -> None:
        folder = tmp_path / "bigconfig"
        (folder / ".memforge").mkdir(parents=True)
        big = "spec_version: " + "x" * (MAX_FRONTMATTER_BYTES + 10)
        (folder / ".memforge" / "config.yaml").write_text(big)
        with pytest.raises(FolderFormatError, match="over the .*-byte limit"):
            folder_format(folder)

    @pytest.mark.parametrize(
        "value",
        ["2garbage", "2.0.0garbage", "2.0.0.0", " 2", "2.", "", "2.0\n", "2\n", "2.0.0\n"],
    )
    def test_malformed_version_string_raises_fix(
        self, tmp_path: Path, value: str
    ) -> None:
        folder = tmp_path / "mfbadver"
        (folder / ".memforge").mkdir(parents=True)
        (folder / ".memforge" / "config.yaml").write_text(
            f"spec_version: {json.dumps(value)}\n"
        )
        with pytest.raises(FolderFormatError, match="fix .memforge/config.yaml"):
            folder_format(folder)

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("2.0.0-rc.1", "2.0"),
            ("2.0.0+build.5", "2.0"),
            ("2.0", "2.0"),
        ],
    )
    def test_2_x_version_string_returns_2_0(
        self, tmp_path: Path, value: str, expected: str
    ) -> None:
        folder = tmp_path / "mfver2"
        (folder / ".memforge").mkdir(parents=True)
        (folder / ".memforge" / "config.yaml").write_text(
            f"spec_version: {value!r}\n"
        )
        assert folder_format(folder) == expected

    @pytest.mark.parametrize(
        "value",
        ["1.9", "0.7.0"],
    )
    def test_1_x_version_string_returns_1_x(
        self, tmp_path: Path, value: str
    ) -> None:
        folder = tmp_path / "mfver1"
        (folder / ".memforge").mkdir(parents=True)
        (folder / ".memforge" / "config.yaml").write_text(
            f"spec_version: {value!r}\n"
        )
        assert folder_format(folder) == "1.x"

    def test_not_a_mapping_raises_fix(self, tmp_path: Path) -> None:
        folder = _config_dir(tmp_path, spec_version=2)
        # Overwrite with a scalar
        (folder / ".memforge" / "config.yaml").write_text("just a string\n")
        with pytest.raises(FolderFormatError, match="fix .memforge/config.yaml"):
            folder_format(folder)


# ---------------------------------------------------------------------------
# to_2_0
# ---------------------------------------------------------------------------


class TestTo20:
    def test_1_0_file_every_key_prefixed(self, tmp_path: Path) -> None:
        """A minimal 1.0 frontmatter gets every MemForge key prefixed."""
        fm = {
            "name": "Test",
            "type": "project",
            "description": "A test memory",
            "uid": "mem-2024-01-01-test",
            "tier": "index",
            "owner": "operator",
            "status": "active",
            "created": "2024-01-01",
            "tags": ["topic:test"],
        }
        result = _to_2_0(**fm)
        # Every PREFIXED_KEYS entry that was present is now prefixed
        for bare, prefixed in PREFIXED_KEYS.items():
            if bare in fm:
                assert result[prefixed] == fm[bare], f"{prefixed} mismatch"
        # Bare keys that are OKF projections or spec-required bare keys
        # are legitimately present (SPEC.md §"Key families").
        assert result.get("type") == "project"
        assert result.get("description") == "A test memory"
        assert result.get("tags") == ["topic:test"]
        assert result.get("title") == "Test"
        assert result.get("status") == "stable"
        # sensitivity defaults to internal in both forms
        assert result.get("sensitivity") == "internal"
        assert result.get(PREFIX + "sensitivity") == "internal"
        # Bare keys that are NOT OKF projections or spec-required bare keys
        # must not leak into the result (they belong under the prefix).
        for bare, prefixed in PREFIXED_KEYS.items():
            if bare in fm and bare not in (
                "type", "description", "tags", "status", "stale_after",
                "superseded_by",
            ):
                assert bare not in result, f"bare {bare} should not be in result"
        # sensitivity and access are also spec-required bare keys
        assert "access" not in result  # not in input, no value to project

    def test_both_label_forms_explicit_internal(self, tmp_path: Path) -> None:
        """An absent sensitivity becomes 'internal' in both forms."""
        fm = {"name": "N", "type": "user", "status": "active"}
        result = _to_2_0(**fm)
        assert result["sensitivity"] == "internal"
        assert result[PREFIX + "sensitivity"] == "internal"

    def test_label_form_present(self, tmp_path: Path) -> None:
        """A present sensitivity is mirrored in both forms."""
        fm = {"name": "N", "type": "user", "status": "active", "sensitivity": "restricted"}
        result = _to_2_0(**fm)
        assert result["sensitivity"] == "restricted"
        assert result[PREFIX + "sensitivity"] == "restricted"

    def test_title_and_okf_status(self, tmp_path: Path) -> None:
        """The projected 'title' and OKF 'status' are written."""
        fm = {"name": "My Mem", "type": "reference", "status": "proposed"}
        result = _to_2_0(**fm)
        assert result["title"] == "My Mem"
        assert result["type"] == "reference"
        # proposed -> draft
        assert result["status"] == "draft"

    def test_superseded_by_path_when_status_deprecated(self, tmp_path: Path) -> None:
        """A superseded_by path is written only when status projects deprecated
        and a path is given."""
        fm = {
            "name": "Old",
            "type": "project",
            "status": "superseded",
            "superseded_by": ["mem-2024-01-01-new"],
        }
        result = to_2_0(fm, superseded_by_path="new-name.md")
        assert result.get("superseded_by") is not None
        assert "/" in result["superseded_by"]

    def test_no_superseded_by_when_not_deprecated(self, tmp_path: Path) -> None:
        """No superseded_by in OKF projection when status is not deprecated."""
        fm = {"name": "N", "type": "project", "status": "active"}
        result = to_2_0(fm, superseded_by_path="some-path.md")
        assert "superseded_by" not in result

    def test_access_conflict_raises(self, tmp_path: Path) -> None:
        """A difference between bare and prefixed access raises ValueError."""
        fm = {
            "name": "N",
            "type": "project",
            "access": "public",
            PREFIX + "access": "internal",
        }
        with pytest.raises(ValueError, match="access label conflict"):
            to_2_0(fm)

    def test_blocker_finding_raises(self, tmp_path: Path) -> None:
        """A BLOCKER finding raises ValueError."""
        fm = {"name": "N", "type": "project", "status": "bogus-status"}
        with pytest.raises(ValueError, match="BLOCKER"):
            to_2_0(fm)


# ---------------------------------------------------------------------------
# Round trip: to_2_0 then to_1_0 preserves by-meaning equality
# ---------------------------------------------------------------------------


_FIXTURES: list[tuple[str, dict, dict]] = []
"""List of (label, fm_1_0, extra_to_2_0_kwargs)."""


def _register(label: str, fm: dict, **to_2_0_kwargs: Any) -> None:
    _FIXTURES.append((label, fm, to_2_0_kwargs))


# 1. minimal
_register(
    "minimal",
    {"name": "Minimal", "type": "user", "status": "active"},
)

# 2. lifecycle keys and decision_topic
_register(
    "lifecycle",
    {
        "name": "Decision",
        "type": "feedback",
        "status": "active",
        "decision_topic": "my-topic",
        "created": "2024-06-01",
        "uid": "mem-2024-06-01-decision",
        "owner": "operator",
        "tier": "index",
        "supersedes": ["mem-2023-01-01-old"],
        "tags": ["topic:test"],
    },
)

# 3. superseded with superseded_by
_register(
    "superseded",
    {
        "name": "Oldie",
        "type": "reference",
        "status": "superseded",
        "superseded_by": ["mem-2024-01-01-replacement"],
        "tags": [],
    },
    superseded_by_path="replacement.md",
)

# 4. restricted with access
_register(
    "restricted",
    {
        "name": "Secret",
        "type": "project",
        "status": "active",
        "sensitivity": "restricted",
        "access": "team:security",
        "tags": [],
    },
)

# 5. legacy identity/signature
_register(
    "legacy",
    {
        "name": "Legacy",
        "type": "project",
        "status": "active",
        "identity": "some-identity",
        "signature": {"key": "value"},
        "tags": [],
    },
)

# 6. unknown keys
_register(
    "unknown",
    {
        "name": "Unknowns",
        "type": "reference",
        "status": "active",
        "x-custom-key": "custom-value",
        "another": 42,
        "tags": [],
    },
)

# 7. tags
_register(
    "tags",
    {
        "name": "Tagged",
        "type": "user",
        "status": "active",
        "tags": ["topic:auth", "area:ops"],
    },
)

# 8. YAML 1.1 booleans already parsed
_register(
    "yaml11_bools",
    {
        "name": "Booleans",
        "type": "user",
        "status": "active",
        "pinned": True,
        "always": False,
        "tags": [],
    },
)

# 9. another fixture with unknown keys 
_register(
    "with_unknown",
    {
        "name": "WithUnknown",
        "type": "project",
        "status": "active",
        "x-vendor-meta": "extra",
        "tags": [],
    },
)

# 10. another fixture with legacy keys
_register(
    "with_legacy",
    {
        "name": "WithLegacy",
        "type": "reference",
        "status": "active",
        "identity": "other-identity",
        "tags": [],
    },
)


# Fixtures carrying unknown keys (x-* but not x-memforge-*)
_FIXTURES_WITH_UNKNOWN = [
    f for f in _FIXTURES
    if any(
        k.startswith("x-") and not k.startswith("x-memforge-")
        for k in f[1]
    )
]

# Fixtures carrying legacy keys (identity / signature)
_FIXTURES_WITH_LEGACY = [
    f for f in _FIXTURES
    if any(k in f[1] for k in ("identity", "signature"))
]


@pytest.mark.parametrize("label,fm,kwargs", _FIXTURES, ids=[f[0] for f in _FIXTURES])
class TestRoundTripByMeaning:
    def test_round_trip(
        self, label: str, fm: dict, kwargs: dict[str, Any], tmp_path: Path
    ) -> None:
        """to_1_0(to_2_0(fm, **kwargs)) equals fm by meaning."""
        c2 = to_2_0(fm, **kwargs)
        back = to_1_0(c2)
        assert values_equal_by_meaning(fm, back), (
            f"round-trip changed meaning for {label}"
        )

    def test_no_x_memforge_keys_in_1_0(
        self, label: str, fm: dict, kwargs: dict[str, Any], tmp_path: Path
    ) -> None:
        """to_1_0 output has no x-memforge- key and no title."""
        c2 = to_2_0(fm, **kwargs)
        back = to_1_0(c2)
        for key in back:
            assert not key.startswith("x-memforge-"), f"unexpected {key} in 1.0 form"
        assert "title" not in back

    def test_status_valid_and_superseded_by_is_list(
        self, label: str, fm: dict, kwargs: dict[str, Any], tmp_path: Path
    ) -> None:
        """to_1_0 output has valid status and list superseded_by."""
        c2 = to_2_0(fm, **kwargs)
        back = to_1_0(c2)
        if "status" in back:
            assert back["status"] in VALID_STATUSES, (
                f"status {back['status']!r} not in {sorted(VALID_STATUSES)}"
            )
        if "superseded_by" in back:
            assert isinstance(back["superseded_by"], list), (
                f"superseded_by should be a list, got {type(back['superseded_by']).__name__}"
            )


@pytest.mark.parametrize("label,fm,kwargs", _FIXTURES_WITH_UNKNOWN, ids=[f[0] for f in _FIXTURES_WITH_UNKNOWN])
class TestRoundTripUnknownKeys:
    def test_unknown_keys_survive(
        self, label: str, fm: dict, kwargs: dict[str, Any], tmp_path: Path
    ) -> None:
        """Unknown keys survive the round trip."""
        unknown = {k: v for k, v in fm.items() if k.startswith("x-") and not k.startswith("x-memforge-")}
        c2 = to_2_0(fm, **kwargs)
        back = to_1_0(c2)
        for k, v in unknown.items():
            assert back.get(k) == v, f"unknown key {k} changed"


@pytest.mark.parametrize("label,fm,kwargs", _FIXTURES_WITH_LEGACY, ids=[f[0] for f in _FIXTURES_WITH_LEGACY])
class TestRoundTripLegacyKeys:
    def test_legacy_keys_survive(
        self, label: str, fm: dict, kwargs: dict[str, Any], tmp_path: Path
    ) -> None:
        """Legacy identity/signature keys survive the round trip."""
        c2 = to_2_0(fm, **kwargs)
        back = to_1_0(c2)
        for key in ("identity", "signature"):
            if key in fm:
                assert back.get(key) == fm[key], f"legacy key {key} changed"


# ---------------------------------------------------------------------------
# Idempotence
# ---------------------------------------------------------------------------


class TestIdempotence:
    def test_to_2_0_idempotent(self, tmp_path: Path) -> None:
        """to_2_0(to_2_0(fm)) equals to_2_0(fm)."""
        fm = {
            "name": "Test",
            "type": "project",
            "status": "active",
            "tags": ["topic:test"],
        }
        first = to_2_0(fm)
        second = to_2_0(first)
        assert first == second

    def test_to_2_0_idempotent_with_path(self, tmp_path: Path) -> None:
        """to_2_0(to_2_0(fm, path=...), path=...) equals to_2_0(fm, path=...)."""
        fm = {
            "name": "Old",
            "type": "reference",
            "status": "superseded",
            "superseded_by": ["mem-2024-01-01-new"],
            "tags": [],
        }
        first = to_2_0(fm, superseded_by_path="replacement.md")
        second = to_2_0(first, superseded_by_path="replacement.md")
        assert first == second

    def test_to_2_0_idempotent_competing_claim(self, tmp_path: Path) -> None:
        """to_2_0(to_2_0(fm, competing_claim=True), competing_claim=True) equals to_2_0(fm, competing_claim=True)."""
        fm = {
            "name": "Claim",
            "type": "project",
            "status": "active",
            "tags": [],
        }
        first = to_2_0(fm, competing_claim=True)
        second = to_2_0(first, competing_claim=True)
        assert first == second


# ---------------------------------------------------------------------------
# to_1_0 specifics
# ---------------------------------------------------------------------------


class TestTo10:
    def test_no_x_memforge_keys(self, tmp_path: Path) -> None:
        """to_1_0 output has no x-memforge- keys."""
        fm_2_0 = {
            PREFIX + "name": "Test",
            PREFIX + "status": "active",
            PREFIX + "uid": "mem-2024-01-01-test",
            "sensitivity": "internal",
            PREFIX + "sensitivity": "internal",
            "type": "user",
        }
        result = to_1_0(fm_2_0)
        for key in result:
            assert not key.startswith("x-memforge-"), f"unexpected {key}"

    def test_unknown_keys_preserved(self, tmp_path: Path) -> None:
        """Unknown keys (non-x-memforge) are preserved by to_1_0."""
        fm = {
            PREFIX + "name": "Test",
            PREFIX + "status": "active",
            "type": "user",
            "my-custom": "value",
            "sensitivity": "internal",
        }
        result = to_1_0(fm)
        assert result.get("my-custom") == "value"

    def test_legacy_keys_preserved(self, tmp_path: Path) -> None:
        """Legacy identity/signature are preserved by to_1_0."""
        fm = {
            PREFIX + "name": "Test",
            PREFIX + "status": "active",
            "type": "user",
            "identity": "id-123",
            "signature": {"sig": "abc"},
            "sensitivity": "internal",
        }
        result = to_1_0(fm)
        assert result.get("identity") == "id-123"
        assert result.get("signature") == {"sig": "abc"}

    def test_access_label_conflict_raises(self, tmp_path: Path) -> None:
        """A difference between bare and prefixed access raises ValueError."""
        fm = {
            "type": "user",
            "sensitivity": "internal",
            "access": "internal",
            PREFIX + "access": "restricted",
        }
        with pytest.raises(ValueError, match="access label conflict"):
            to_1_0(fm)

    def test_unknown_prefixed_status_raises(self, tmp_path: Path) -> None:
        """An unknown x-memforge-status raises ValueError."""
        fm = {
            "type": "user",
            "sensitivity": "internal",
            PREFIX + "status": "bogus-status",
        }
        with pytest.raises(ValueError, match="BLOCKER"):
            to_1_0(fm)

    def test_okf_bare_status_and_superseded_by_path(self, tmp_path: Path) -> None:
        """A canonical 2.0 frontmatter with bare OKF status and superseded_by
        path is resolved to MemForge values from the prefixed keys."""
        fm = {
            "type": "user",
            "sensitivity": "internal",
            "status": "deprecated",
            PREFIX + "status": "superseded",
            "superseded_by": "path/to/replacement.md",
            PREFIX + "superseded-by": ["mem-2024-01-01-replacement"],
        }
        result = to_1_0(fm)
        assert result.get("status") == "superseded"
        assert result.get("superseded_by") == ["mem-2024-01-01-replacement"]


# ---------------------------------------------------------------------------
# values_equal_by_meaning
# ---------------------------------------------------------------------------


class TestValuesEqualByMeaning:
    def test_identical_1_0(self, tmp_path: Path) -> None:
        a = {"name": "A", "type": "user", "status": "active"}
        b = {"name": "A", "type": "user", "status": "active"}
        assert values_equal_by_meaning(a, b)

    def test_different_1_0(self, tmp_path: Path) -> None:
        a = {"name": "A", "type": "user", "status": "active"}
        b = {"name": "B", "type": "user", "status": "active"}
        assert not values_equal_by_meaning(a, b)

    def test_1_0_and_2_0_same_meaning(self, tmp_path: Path) -> None:
        a = {"name": "A", "type": "user", "status": "active"}
        b = _to_2_0(**a)
        assert values_equal_by_meaning(a, b)

    def test_sensitivity_difference(self, tmp_path: Path) -> None:
        a = {"name": "A", "type": "user", "status": "active", "sensitivity": "public"}
        b = {"name": "A", "type": "user", "status": "active", "sensitivity": "internal"}
        assert not values_equal_by_meaning(a, b)

    def test_access_difference(self, tmp_path: Path) -> None:
        a = {"name": "A", "type": "user", "status": "active", "access": "counsel"}
        b = {"name": "A", "type": "user", "status": "active", "access": None}
        assert not values_equal_by_meaning(a, b)