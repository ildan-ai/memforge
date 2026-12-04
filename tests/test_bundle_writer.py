"""Writer rules for the OKF bundle profile (SPEC.md §"Writer rules (normative)").

Covers the projection table, canonical key order, YAML 1.2 quoting, the
round trip, unchanged-value line preservation and legacy byte-for-byte
preservation.
"""

from __future__ import annotations

import pytest
import yaml

from memforge import frontmatter
from memforge.bundle import (
    PREFIX,
    ReadResult,
    canonical_frontmatter,
    project_okf,
    read_memory,
    render_canonical,
)


def make_result(**values: object) -> ReadResult:
    """A ReadResult with the given MemForge values and no findings."""
    sensitivity = values.pop("sensitivity", "internal")
    access = values.pop("access", None)
    return ReadResult(
        values=dict(values),
        sensitivity=sensitivity,
        access=access,
        unknown=(),
        legacy={},
        findings=(),
        unreadable=False,
    )


# -- the status projection table ---------------------------------------------

@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("active", "stable"),
        ("proposed", "draft"),
        ("gated", "draft"),
        ("superseded", "deprecated"),
        ("dropped", "deprecated"),
        ("archived", "deprecated"),
    ],
)
def test_status_projection_table(status: str, expected: str) -> None:
    assert project_okf(make_result(status=status), superseded_by_path=None, competing_claim=False)[
        "status"
    ] == expected


@pytest.mark.parametrize("status", ["active", "proposed", "gated"])
def test_competing_claim_forces_draft_for_a_live_member(status: str) -> None:
    okf = project_okf(make_result(status=status), superseded_by_path=None, competing_claim=True)
    assert okf["status"] == "draft"


@pytest.mark.parametrize("status", ["superseded", "dropped", "archived"])
def test_competing_claim_does_not_touch_a_dead_member(status: str) -> None:
    okf = project_okf(make_result(status=status), superseded_by_path=None, competing_claim=True)
    assert okf["status"] == "deprecated"


def test_absent_status_projects_stable() -> None:
    okf = project_okf(make_result(name="N", type="feedback"), superseded_by_path=None, competing_claim=False)
    assert okf["status"] == "stable"


# -- superseded_by: percent-encoding and omission -----------------------------

def test_superseded_by_is_leading_slash_and_percent_encoded() -> None:
    okf = project_okf(
        make_result(status="superseded"),
        superseded_by_path="Geek Culture.md",
        competing_claim=False,
    )
    assert okf["superseded_by"] == "/Geek%20Culture.md"


def test_superseded_by_keeps_slashes_safe() -> None:
    okf = project_okf(
        make_result(status="archived"),
        superseded_by_path="topic/Deep Think.md",
        competing_claim=False,
    )
    assert okf["superseded_by"] == "/topic/Deep%20Think.md"


def test_superseded_by_omitted_when_not_deprecated() -> None:
    okf = project_okf(
        make_result(status="active"),
        superseded_by_path="Replacement.md",
        competing_claim=False,
    )
    assert "superseded_by" not in okf


def test_superseded_by_omitted_when_replacement_outside_the_bundle() -> None:
    okf = project_okf(
        make_result(status="dropped"),
        superseded_by_path=None,
        competing_claim=False,
    )
    assert "superseded_by" not in okf


def test_generated_and_verified_are_never_written() -> None:
    okf = project_okf(
        make_result(status="active", name="N", type="user"),
        superseded_by_path=None,
        competing_claim=False,
    )
    assert "generated" not in okf
    assert "verified" not in okf


# -- stale_after --------------------------------------------------------------

def test_stale_after_date_is_copied() -> None:
    okf = project_okf(
        make_result(status="active", stale_after="2030-01-31"),
        superseded_by_path=None,
        competing_claim=False,
    )
    assert okf["stale_after"] == "2030-01-31"


def test_stale_after_datetime_with_offset_is_copied() -> None:
    okf = project_okf(
        make_result(status="active", stale_after="2030-01-31T23:59:59+02:00"),
        superseded_by_path=None,
        competing_claim=False,
    )
    assert okf["stale_after"] == "2030-01-31T23:59:59+02:00"


def test_stale_after_datetime_without_offset_is_rejected() -> None:
    with pytest.raises(ValueError):
        project_okf(
            make_result(status="active", stale_after="2030-01-31T23:59:59"),
            superseded_by_path=None,
            competing_claim=False,
        )


def test_stale_after_zulu_offset_is_accepted() -> None:
    okf = project_okf(
        make_result(status="active", stale_after="2030-01-31T23:59:59Z"),
        superseded_by_path=None,
        competing_claim=False,
    )
    assert okf["stale_after"] == "2030-01-31T23:59:59Z"


@pytest.mark.parametrize(
    "bad",
    [
        "2030-01-31 23:59:59+02:00",  # a space is not an RFC 3339 separator
        "2030-01-31T23:59+02:00",  # seconds are required
        "2030-01-31T23:59",  # seconds are required, offset too
    ],
)
def test_stale_after_space_separator_or_missing_seconds_rejected(bad: str) -> None:
    with pytest.raises(ValueError):
        project_okf(
            make_result(status="active", stale_after=bad),
            superseded_by_path=None,
            competing_claim=False,
        )


@pytest.mark.parametrize("bad", ["not-a-date", "2030-13-45", "2030-01-31 25:00:00+00:00"])
def test_stale_after_invalid_values_are_rejected(bad: str) -> None:
    with pytest.raises(ValueError):
        project_okf(
            make_result(status="active", stale_after=bad),
            superseded_by_path=None,
            competing_claim=False,
        )


# -- OKF key order ------------------------------------------------------------

def test_okf_keys_come_out_in_spec_order() -> None:
    okf = project_okf(
        make_result(
            type="feedback",
            name="N",
            description="D",
            tags=["t"],
            status="superseded",
            stale_after="2030-01-01",
        ),
        superseded_by_path="R.md",
        competing_claim=False,
    )
    assert list(okf) == ["type", "title", "description", "tags", "status", "superseded_by", "stale_after"]


# -- canonical key order --------------------------------------------------------

def test_canonical_key_order() -> None:
    result = ReadResult(
        values={
            "name": "N",
            "uid": "u-1",
            "zebra": 1,
            "type": "feedback",
            "description": "D",
            "tags": ["t"],
            "status": "active",
        },
        sensitivity="restricted",
        access="team",
        unknown=("zebra",),
        legacy={"identity": "i"},
        findings=(),
        unreadable=False,
    )
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    canonical = canonical_frontmatter(result, okf)
    assert list(canonical) == [
        "type",
        "title",
        "description",
        "tags",
        "status",
        "sensitivity",
        "access",
        "identity",
        "x-memforge-name",
        "x-memforge-uid",
        "x-memforge-status",
        "x-memforge-sensitivity",
        "x-memforge-access",
        "zebra",
    ]


def test_absent_sensitivity_written_as_internal_in_both_forms() -> None:
    result = make_result(name="N")
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    canonical = canonical_frontmatter(result, okf)
    assert canonical["sensitivity"] == "internal"
    assert canonical[PREFIX + "sensitivity"] == "internal"


def test_absent_access_written_in_neither_form() -> None:
    result = make_result(name="N")
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    canonical = canonical_frontmatter(result, okf)
    assert "access" not in canonical
    assert PREFIX + "access" not in canonical


def test_prefixed_keys_carry_the_bare_winning_values() -> None:
    # Rule 6: the bare value wins on read and moves under the prefix on write.
    result = read_memory({"name": "Bare wins", "x-memforge-name": "Prefixed loses"})
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    canonical = canonical_frontmatter(result, okf)
    assert canonical["x-memforge-name"] == "Bare wins"


# -- YAML 1.2 quoting ----------------------------------------------------------

@pytest.mark.parametrize(
    "risky",
    ["yes", "no", "on", "off", "y", "n", "true", "false", "null", "~",
     "Yes", "TRUE", "Off", "0o12", "1:30", "12:30:45", "2024-01-02",
     "42", "-3", "1e3", ".5", ".inf", ".nan", "0x1A", "012", "1_000",
     "", " leading", "trailing ", "a: b", "#hash", "- dash", "1:2:3"],
)
def test_risky_strings_are_quoted(risky: str) -> None:
    line = render_canonical({"x-memforge-owner": risky}, "")
    assert line == f'---\nx-memforge-owner: "{_escaped(risky)}"\n---\n'


def _escaped(s: str) -> str:
    """The double-quoted form PyYAML emits for `s`."""
    return yaml.dump(s, default_style='"', width=10_000, allow_unicode=True).splitlines()[0][1:-1]


def test_plain_strings_are_not_quoted() -> None:
    line = render_canonical({"x-memforge-owner": "operator"}, "")
    assert line == "---\nx-memforge-owner: operator\n---\n"


def test_title_description_and_tags_are_double_quoted() -> None:
    out = render_canonical(
        {"title": "Seed rule", "description": "An entry", "tags": ["cost", "core"]},
        "",
    )
    assert out == (
        "---\n"
        'title: "Seed rule"\n'
        'description: "An entry"\n'
        'tags: ["cost", "core"]\n'
        "---\n"
    )


def test_booleans_are_written_true_false() -> None:
    out = render_canonical({"x-memforge-pinned": True, "x-memforge-ever-multi-member": False}, "")
    assert out == "---\nx-memforge-pinned: true\nx-memforge-ever-multi-member: false\n---\n"


def test_null_is_written_null() -> None:
    assert render_canonical({"x-memforge-agent-session": None}, "") == (
        "---\nx-memforge-agent-session: null\n---\n"
    )


# -- round trip and preservation ----------------------------------------------

FULL_1_0_FILE = (
    "---\n"
    "name: Geek Culture\n"
    "description: Notes on the user's geek-culture interests\n"
    "type: user\n"
    "uid: geek-culture\n"
    "tier: detail\n"
    "tags: [culture]\n"
    "owner: operator\n"
    "status: active\n"
    "created: 2026-01-02\n"
    "updated: 2026-02-03\n"
    "sensitivity: internal\n"
    "identity: id-9   # legacy line, keep bytes\n"
    "signature: sig-9\n"
    "custom_note: see also the rollup\n"
    "---\n\n"
    "Body stays out of band.\n"
)


def canonicalize(text: str, *, superseded_by_path: str | None = None) -> str:
    fm, body = frontmatter.parse(text)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=superseded_by_path, competing_claim=False)
    return render_canonical(canonical_frontmatter(result, okf), body, original=text)


def test_round_trip_is_identical() -> None:
    out = canonicalize(FULL_1_0_FILE)
    fm2, body2 = frontmatter.parse(out)
    assert render_canonical(fm2, body2, original=out) == out
    assert frontmatter.parse(render_canonical(fm2, body2))[0] == fm2


def test_canonical_form_after_a_write() -> None:
    out = canonicalize(FULL_1_0_FILE)
    assert out.startswith("---\n")
    lines = out.splitlines()
    keys = [line.split(":")[0] for line in lines[1:lines.index("---", 1)]]
    assert keys == [
        "type",
        "title",
        "description",
        "tags",
        "status",
        "sensitivity",
        "identity",
        "signature",
        "x-memforge-name",
        "x-memforge-uid",
        "x-memforge-tier",
        "x-memforge-owner",
        "x-memforge-created",
        "x-memforge-updated",
        "x-memforge-status",
        "x-memforge-sensitivity",
        "custom_note",
    ]
    assert 'title: "Geek Culture"' in out
    assert "status: stable" in out
    assert "x-memforge-status: active" in out
    assert out.count("\nsensitivity: internal\n") == 1
    assert "x-memforge-sensitivity: internal" in out


def test_unchanged_values_keep_their_original_lines() -> None:
    out = canonicalize(FULL_1_0_FILE)
    # `identity` is unchanged, so its annotated line survives byte for byte.
    assert "identity: id-9   # legacy line, keep bytes" in out
    # `owner` moves under the prefix, so it is re-serialized there.
    assert "x-memforge-owner: operator" in out
    assert "owner: operator\n" in FULL_1_0_FILE


def test_unchanged_value_line_preserved_byte_for_byte() -> None:
    original = (
        "---\n"
        "name: Keep me\n"
        "x-memforge-status: active   # annotated\n"
        "x-memforge-owner: operator\n"
        "---\n\nbody\n"
    )
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    canonical = canonical_frontmatter(result, okf)
    out = render_canonical(canonical, body, original=original)
    assert "x-memforge-status: active   # annotated\n" in out  # unchanged -> original line
    assert "x-memforge-owner: operator\n" in out  # prefix-only, so re-serialized
    assert "\nstatus: stable\n" in out  # the OKF projection is written fresh


def test_unchanged_1_1_boolean_is_re_serialized_as_1_2() -> None:
    # Writer rule 1 + rule 2: `x-memforge-pinned: yes` is unchanged as a
    # parsed value, but plain `yes` reads back as a string under YAML 1.2
    # while the value is the boolean true, so the line is re-serialized.
    original = "---\nx-memforge-pinned: yes\nx-memforge-owner: operator\n---\n\nbody\n"
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    assert "x-memforge-pinned: true\n" in out
    assert "yes" not in out
    # A plain string stable under both YAML versions keeps its source line.
    assert "x-memforge-owner: operator\n" in out


def test_legacy_fields_kept_byte_for_byte() -> None:
    original = (
        "---\n"
        "identity: |\n"
        "  multi\n"
        "  line block\n"
        "signature: 'odd  spacing'\n"
        "x-memforge-name: N\n"
        "---\n\nbody\n"
    )
    out = canonicalize(original)
    assert "identity: |\n" in out
    assert "  multi\n" in out
    assert "  line block\n" in out
    assert "signature: 'odd  spacing'\n" in out


def test_changed_values_are_re_serialized() -> None:
    original = "---\nname: Old name\n---\n\nbody\n"
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    result.values["name"] = "New name"
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    assert 'title: "New name"' in out
    assert "x-memforge-name: New name" in out
    assert "Old name" not in out


def test_single_quoted_value_keeps_original_lines() -> None:
    original = (
        "---\n"
        "x-memforge-owner: 'op erator'   # keep\n"
        "x-memforge-triggers: >\n"
        "  folded text\n"
        "  here\n"
        "---\n\nbody\n"
    )
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    # Single-quoted value with comment is kept byte for byte.
    assert "x-memforge-owner: 'op erator'   # keep\n" in out, repr(out)
    # Folded block scalar is kept byte for byte.
    assert "x-memforge-triggers: >\n" in out, repr(out)
    assert "  folded text\n" in out, repr(out)
    assert "  here\n" in out, repr(out)


def test_literal_block_kept_byte_for_byte() -> None:
    original = "---\nidentity: |\n  line one\n  line two\n\n---\n\nbody\n"
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    assert "identity: |\n" in out, repr(out)
    assert "  line one\n" in out, repr(out)
    assert "  line two\n" in out, repr(out)


def test_folded_block_on_memforge_key_kept_byte_for_byte() -> None:
    original = (
        "---\n"
        "type: user\n"
        "x-memforge-name: Geek Culture\n"
        "sensitivity: internal\n"
        "x-memforge-sensitivity: internal\n"
        "x-memforge-status: active\n"
        "x-memforge-triggers: >\n"
        "  folded text\n"
        "  here\n"
        "---\n\nbody\n"
    )
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    assert "x-memforge-triggers: >\n" in out, repr(out)
    assert "  folded text\n" in out, repr(out)
    assert "  here\n" in out, repr(out)


def test_literal_block_on_memforge_key_kept_byte_for_byte() -> None:
    original = (
        "---\n"
        "type: user\n"
        "x-memforge-name: Geek Culture\n"
        "sensitivity: internal\n"
        "x-memforge-sensitivity: internal\n"
        "x-memforge-status: active\n"
        "x-memforge-triggers: |\n"
        "  literal line one\n"
        "  literal line two\n"
        "---\n\nbody\n"
    )
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    assert "x-memforge-triggers: |\n" in out, repr(out)
    assert "  literal line one\n" in out, repr(out)
    assert "  literal line two\n" in out, repr(out)


def test_double_quoted_value_kept_byte_for_byte() -> None:
    original = "---\nx-memforge-owner: \"op erator\"\n---\n\nbody\n"
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    assert 'x-memforge-owner: "op erator"\n' in out, repr(out)


def test_list_of_quoted_strings_kept_byte_for_byte() -> None:
    original = '---\ntags: ["tag one", "tag two"]\n---\n\nbody\n'
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    # tags is always double-quoted by the writer, and the original has
    # every item double-quoted too, so the original line is kept.
    expected = 'tags: ["tag one", "tag two"]\n'
    assert expected in out, repr(out)


def test_unchanged_folded_description_is_re_serialized() -> None:
    """An unchanged folded block description is re-serialized as double-quoted."""
    original = "---\ndescription: >\n  a folded\n  description\n---\n\nbody\n"
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    # The original folded block lines are gone; a double-quoted line replaces them.
    assert 'description: "' in out, repr(out)
    assert "description: >" not in out, "folded block should not be kept for description"
    # The value is a single-line double-quoted string.
    desc_line = [l for l in out.splitlines() if l.startswith("description:")][0]
    assert desc_line.startswith('description: "')


def test_unchanged_literal_title_is_re_serialized() -> None:
    """An unchanged literal block title is re-serialized as double-quoted."""
    original = "---\ntitle: |\n  two\n  lines\nx-memforge-name: |\n  two\n  lines\n---\n\nbody\n"
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    assert 'title: "' in out, repr(out)
    assert "title: |" not in out
    title_line = [l for l in out.splitlines() if l.startswith("title:")][0]
    assert title_line.startswith('title: "')
    assert "x-memforge-name: |\n" in out, repr(out)


def test_unchanged_single_quoted_description_is_re_serialized() -> None:
    """An unchanged single-quoted description is re-serialized as double-quoted."""
    original = "---\ndescription: 'x'\n---\n\nbody\n"
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    assert 'description: "x"\n' in out, repr(out)
    assert "description: 'x'" not in out


def test_unchanged_tags_with_single_quoted_item_is_re_serialized() -> None:
    """Tags with a single-quoted item are re-serialized as double-quoted."""
    original = "---\ntags: ['single', \"double\"]\n---\n\nbody\n"
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    # The single-quoted item means not every item is double-quoted -> re-serialized.
    assert 'tags: ["single", "double"]\n' in out, repr(out)
    # The original line is replaced.
    assert "tags: ['single'," not in out


def test_unchanged_tags_with_plain_item_is_re_serialized() -> None:
    """Tags with a plain (unquoted) item are re-serialized as double-quoted."""
    original = '---\ntags: [plain, "quoted"]\n---\n\nbody\n'
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    # The plain item means not every item is double-quoted -> re-serialized.
    assert 'tags: ["plain", "quoted"]\n' in out, repr(out)
    assert "tags: [plain," not in out


def test_unchanged_double_quoted_description_keeps_original_line() -> None:
    """An unchanged double-quoted description keeps its original line."""
    original = '---\ndescription: "x"\n---\n\nbody\n'
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    assert 'description: "x"\n' in out, repr(out)


def test_plain_yes_still_rewritten_as_true() -> None:
    original = "---\nx-memforge-pinned: yes\n---\n\nbody\n"
    fm, body = frontmatter.parse(original)
    result = read_memory(fm)
    okf = project_okf(result, superseded_by_path=None, competing_claim=False)
    out = render_canonical(canonical_frontmatter(result, okf), body, original=original)
    assert "x-memforge-pinned: true\n" in out, repr(out)
    assert "yes" not in out