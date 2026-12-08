"""Tests for the memory frontmatter write gate on 2.0-form memories.

Unit tests cover ``validate_required_fields`` against canonical 2.0 text:
prefixed keys must satisfy the required set, the ``title`` projection is never
a source of the name, and a resolution failure refuses instead of raising.
Hook tests drive the Claude Code gate script over its subprocess wire
protocol. All fixtures are produced by the 2.0 tools (``to_2_0`` and
``render_canonical``), never written by hand.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memforge import frontmatter
from memforge.bundle import render_canonical
from memforge.bundle_migrate import to_2_0
from memforge.frontmatter import V04_REQUIRED_FIELDS, validate_required_fields

ONE_X = {
    "name": "Alpha", "uid": "u-a", "description": "Alpha memory.", "type": "feedback",
    "tier": "index", "status": "active", "owner": "team", "created": "2026-01-01",
    "tags": ["t"], "sensitivity": "internal",
}


def _canonical(**overrides):
    fm = dict(ONE_X)
    fm.update(overrides)
    return to_2_0(fm)  # canonical 2.0 mapping (dict)


def _render(fm):
    return render_canonical(fm, "body\n")


def _two_oh(drop=(), **set_):
    fm = _canonical()
    for key in drop:
        fm.pop(key, None)
    fm.update(set_)
    return _render(fm)


def _one_x(**overrides):
    fm = dict(ONE_X)
    fm.update(overrides)
    return frontmatter.render(fm, "body\n")


# ---------------------------------------------------------------------------
# Fixture sanity
# ---------------------------------------------------------------------------


def test_fixture_is_really_2_0_form():
    """The 2.0 fixtures must carry the prefixed name and a title projection,
    and must not look like 1.x text with a bare ``name:`` key."""
    text = _two_oh()
    assert "x-memforge-name:" in text
    assert "title:" in text
    assert "\nname:" not in text


# ---------------------------------------------------------------------------
# validate_required_fields, 2.0 form
# ---------------------------------------------------------------------------


def test_2_0_form_memory_is_accepted():
    assert validate_required_fields(_two_oh()) == (True, None)


def test_2_0_missing_name_in_every_form_is_refused():
    ok, why = validate_required_fields(_two_oh(drop=("x-memforge-name", "title")))
    assert ok is False
    assert "`name`" in why


def test_2_0_title_alone_is_not_a_name():
    ok, why = validate_required_fields(_two_oh(drop=("x-memforge-name",)))
    assert ok is False
    assert "`name`" in why


@pytest.mark.parametrize("value", [None, "", "   "])
def test_2_0_blank_name_is_refused(value):
    ok, why = validate_required_fields(_two_oh(**{"x-memforge-name": value}))
    assert ok is False
    assert "`name`" in why


def test_2_0_missing_description_is_refused():
    ok, why = validate_required_fields(_two_oh(drop=("description",)))
    assert ok is False
    assert "`description`" in why


def test_2_0_missing_type_is_refused():
    ok, why = validate_required_fields(_two_oh(drop=("type",)))
    assert ok is False
    assert "`type`" in why


def test_2_0_unknown_type_value_is_refused():
    ok, why = validate_required_fields(_two_oh(type="note"))
    assert ok is False
    assert "not one of" in why


def test_2_0_nested_metadata_type_is_refused_with_the_hint():
    ok, why = validate_required_fields(_two_oh(drop=("type",), metadata={"type": "feedback"}))
    assert ok is False
    assert "metadata.type: feedback" in why


@pytest.mark.parametrize(
    "extra",
    [
        {"metadata": {"x-memforge-name": "Alpha"}},
        {"x-memforge-names": "Alpha"},
        {"X-MemForge-Name": "Alpha"},
        {"x_memforge_name": "Alpha"},
    ],
)
def test_2_0_prefixed_name_nested_or_misspelled_is_refused(extra):
    ok, why = validate_required_fields(
        _two_oh(drop=("x-memforge-name", "title"), **extra)
    )
    assert ok is False
    assert "`name`" in why


def test_mixed_form_bare_name_is_accepted():
    assert validate_required_fields(_two_oh(drop=("x-memforge-name",), name="Alpha")) == (
        True,
        None,
    )


def test_custom_required_set_is_resolved_in_2_0_form():
    assert validate_required_fields(_two_oh(), ("name",))[0] is True
    ok, why = validate_required_fields(
        _two_oh(drop=("x-memforge-name", "title")), ("name",)
    )
    assert ok is False
    assert "`name`" in why


def test_full_conformance_set_is_satisfied_by_prefixed_keys():
    assert validate_required_fields(_two_oh(), V04_REQUIRED_FIELDS) == (True, None)
    ok, why = validate_required_fields(
        _two_oh(drop=("x-memforge-owner",)), V04_REQUIRED_FIELDS
    )
    assert ok is False
    assert "`owner`" in why


def test_resolution_failure_refuses_instead_of_raising(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("memforge.bundle_view.memory_view", boom)
    ok, why = validate_required_fields(_two_oh())
    assert ok is False


# ---------------------------------------------------------------------------
# validate_required_fields, 1.x form unchanged
# ---------------------------------------------------------------------------


def test_1x_positive():
    assert validate_required_fields(_one_x()) == (True, None)


def test_1x_negative_missing_name():
    fm = dict(ONE_X)
    del fm["name"]
    text = frontmatter.render(fm, "body\n")
    assert validate_required_fields(text) == (
        False,
        "missing required frontmatter field `name`",
    )


def test_1x_title_is_not_a_name():
    fm = dict(ONE_X)
    del fm["name"]
    fm["title"] = "Alpha"
    text = frontmatter.render(fm, "body\n")
    ok, why = validate_required_fields(text)
    assert ok is False
    assert why == "missing required frontmatter field `name`"


def test_1x_missing_type_message_unchanged():
    fm = dict(ONE_X)
    del fm["type"]
    text = frontmatter.render(fm, "body\n")
    ok, why = validate_required_fields(text)
    assert ok is False
    assert why.startswith(
        "missing required frontmatter field `type` (one of user, feedback, "
        "project, reference)."
    )


# ---------------------------------------------------------------------------
# Hook tests (subprocess against the real script)
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE = REPO_ROOT / "adapters" / "claude-code" / "hooks" / "gate-memory-frontmatter.py"

_gate_missing = pytest.mark.skipif(
    not GATE.exists(), reason="CC adapter gate not present in this checkout"
)


def _run(payload, roots):
    env = dict(os.environ)
    env["MEMFORGE_MEMORY_ROOTS"] = str(roots)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.run(
        [sys.executable, str(GATE)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0
    out = proc.stdout.strip()
    return json.loads(out) if out else None


def _decision(result):
    return "allow" if result is None else result["hookSpecificOutput"]["permissionDecision"]


@_gate_missing
def test_hook_allows_a_valid_2_0_write(tmp_path):
    result = _run(
        {"tool_name": "Write",
         "tool_input": {"file_path": str(tmp_path / "m.md"), "content": _two_oh()}},
        tmp_path,
    )
    assert _decision(result) == "allow"


@_gate_missing
def test_hook_refuses_a_2_0_write_missing_name_in_every_form(tmp_path):
    result = _run(
        {"tool_name": "Write",
         "tool_input": {
             "file_path": str(tmp_path / "m.md"),
             "content": _two_oh(drop=("x-memforge-name", "title")),
         }},
        tmp_path,
    )
    assert _decision(result) == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "`name`" in reason


@_gate_missing
def test_hook_refuses_a_2_0_write_with_title_only(tmp_path):
    result = _run(
        {"tool_name": "Write",
         "tool_input": {
             "file_path": str(tmp_path / "m.md"),
             "content": _two_oh(drop=("x-memforge-name",)),
         }},
        tmp_path,
    )
    assert _decision(result) == "deny"


@_gate_missing
def test_hook_refuses_a_2_0_write_missing_type(tmp_path):
    result = _run(
        {"tool_name": "Write",
         "tool_input": {
             "file_path": str(tmp_path / "m.md"),
             "content": _two_oh(drop=("type",)),
         }},
        tmp_path,
    )
    assert _decision(result) == "deny"


@_gate_missing
def test_hook_edit_removing_the_prefixed_name_is_refused(tmp_path):
    target = tmp_path / "m.md"
    text = _two_oh()
    target.write_text(text, encoding="utf-8")
    line = next(
        candidate for candidate in text.splitlines(keepends=True) if candidate.startswith("x-memforge-name:")
    )
    result = _run(
        {"tool_name": "Edit",
         "tool_input": {"file_path": str(target), "old_string": line, "new_string": ""}},
        tmp_path,
    )
    assert _decision(result) == "deny"


@_gate_missing
def test_hook_edit_of_a_2_0_body_is_allowed(tmp_path):
    target = tmp_path / "m.md"
    target.write_text(_two_oh(), encoding="utf-8")
    result = _run(
        {"tool_name": "Edit",
         "tool_input": {"file_path": str(target),
                        "old_string": "body", "new_string": "new body"}},
        tmp_path,
    )
    assert _decision(result) == "allow"


@_gate_missing
def test_hook_still_refuses_the_1x_nested_type_shape(tmp_path):
    result = _run(
        {"tool_name": "Write",
         "tool_input": {
             "file_path": str(tmp_path / "m.md"),
             "content": "---\nname: x\ndescription: y\nmetadata:\n  type: feedback\n---\n\nbody\n",
         }},
        tmp_path,
    )
    assert _decision(result) == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "metadata.type: feedback" in reason


@_gate_missing
def test_hook_allows_a_valid_1x_write(tmp_path):
    result = _run(
        {"tool_name": "Write",
         "tool_input": {"file_path": str(tmp_path / "m.md"), "content": _one_x()}},
        tmp_path,
    )
    assert _decision(result) == "allow"


# ---------------------------------------------------------------------------
# Import isolation and prefix pin
# ---------------------------------------------------------------------------


def test_prefix_constant_matches_the_bundle_prefix():
    from memforge import bundle

    assert frontmatter._TWO_OH_KEY_PREFIX == bundle.PREFIX


def test_1x_check_does_not_need_the_2_0_reader(monkeypatch):
    """A 1.x memory is judged without importing the 2.0 reader, so a broken reader
    cannot turn a valid 1.x write into a refusal."""
    monkeypatch.setitem(sys.modules, "memforge.bundle_view", None)  # an import of it now raises
    assert validate_required_fields(_one_x()) == (True, None)
    ok, why = validate_required_fields(_one_x(name=""))
    assert ok is False
    assert why == "missing required frontmatter field `name`"


def test_2_0_check_fails_closed_when_the_2_0_reader_cannot_load(monkeypatch):
    text = _two_oh()
    monkeypatch.setitem(sys.modules, "memforge.bundle_view", None)
    ok, why = validate_required_fields(text)
    assert ok is False
    assert "could not be resolved" in why