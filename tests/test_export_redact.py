"""Unit tests of the export redactor and its helpers.

All inputs are synthetic strings; no real identifiers appear anywhere.
Each test pins one behaviour with exact expected output. See SPEC.md
"Export operation".
"""

from __future__ import annotations

import pytest

from memforge.export import (
    WITHHELD,
    ExportError,
    Names,
    find_leaks,
    multi_part,
    redact,
)

EXCLUDED = Names(excluded_uids=frozenset({"mem-2026-01-01-alpha-01"}))


def test_excluded_and_included_uid_tokens() -> None:
    names = Names(
        included_uids=frozenset({"mem-2026-01-01-kept-01"}),
        excluded_uids=frozenset({"mem-2026-01-01-alpha-01"}),
    )
    out = redact("see mem-2026-01-01-alpha-01 and mem-2026-01-01-kept-01 now", names)
    assert out == "see [withheld] and mem-2026-01-01-kept-01 now"
    assert "mem-2026-01-01-alpha-01" not in out
    assert "mem-2026-01-01-kept-01" in out


def test_unknown_uid_token_is_withheld() -> None:
    out = redact("x mem-2026-01-01-unknown-99 y", Names())
    assert out == "x [withheld] y"


def test_uid_match_is_case_insensitive() -> None:
    out = redact("value MEM-2026-01-01-Secret-Note end", EXCLUDED)
    assert out == "value [withheld] end"


def test_percent_encoded_uid_forms() -> None:
    names = Names(excluded_uids=frozenset({"mem-2026-01-01-secret-note"}))
    cases = [
        "%6Dem-2026-01-01-secret-note",
        "%6d%65%6d%2d2026%2d01%2d01%2dsecret%2dnote",
        "%256dem-2026-01-01-secret-note",
    ]
    for raw in cases:
        out = redact(f"see {raw} now", names)
        assert out == "see [withheld] now", raw
        assert raw not in out


def test_html_entity_encoded_uid_forms() -> None:
    names = Names(excluded_uids=frozenset({"mem-2026-01-01-secret-note"}))
    cases = [
        "&#109;em-2026-01-01-secret-note",
        "&#x6D;em-2026-01-01-secret-note",
        "mem&#45;2026-01-01-secret-note",
    ]
    for raw in cases:
        out = redact(f"see {raw} now", names)
        assert out == "see [withheld] now", raw
        assert raw not in out


def test_invalid_percent_byte_does_not_shield() -> None:
    names = Names(excluded_uids=frozenset({"mem-2026-01-01-secret-note"}))
    raw = "%6d%65%6d%2d2026%2d01%2d01%2dsecret%2dnote%ff"
    out = redact(f"see {raw} now", names)
    assert out == f"see {WITHHELD}%ff now"


def test_multi_part_name_word_boundaries() -> None:
    names = Names(excluded_names=frozenset({"secret-note"}))
    out = redact("the secret-note file", names)
    assert out == "the [withheld] file"


def test_one_word_name_is_never_configured() -> None:
    raw_names = {"secret"}
    names = Names(
        excluded_names=frozenset(n for n in raw_names if multi_part(n))
    )
    assert names.excluded_names == frozenset()
    assert redact("a secret here", names) == "a secret here"


def test_included_name_keeps_excluded_name_inside_it() -> None:
    names = Names(
        included_names=frozenset({"foo-bar-baz"}),
        excluded_names=frozenset({"foo-bar"}),
    )
    out = redact("use foo-bar-baz and foo-bar here", names)
    assert out == "use foo-bar-baz and [withheld] here"
    assert "foo-bar-baz" in out


def test_included_uid_keep_zone_and_code_redaction() -> None:
    names = Names(
        included_uids=frozenset({"mem-2026-01-01-keep-01"}),
        excluded_names=frozenset({"secret-note"}),
        excluded_uids=frozenset({"mem-2026-01-01-alpha-01"}),
    )
    text = (
        "mem-2026-01-01-keep-01 see secret-note\n"
        "```\nsecret-note\n```\n"
        "and `secret-note` plus mem-2026-01-01-alpha-01"
    )
    out = redact(text, names)
    assert "mem-2026-01-01-keep-01" in out
    assert "secret-note" not in out
    assert "mem-2026-01-01-alpha-01" not in out
    assert out.count(WITHHELD) == 4


def test_non_uid_excluded_uid_substring_and_short_ignore() -> None:
    names = Names(excluded_uids=frozenset({"legacy_uid_77"}))
    out = redact("see legacy_uid_77 and xlegacy_uid_77x", names)
    assert out == "see [withheld] and x[withheld]x"
    short = Names(excluded_uids=frozenset({"ab"}))
    assert redact("cab and abba", short) == "cab and abba"


def test_find_leaks_zero_after_redact() -> None:
    names = Names(
        included_uids=frozenset({"mem-2026-01-01-kept-01"}),
        excluded_uids=frozenset({"mem-2026-01-01-alpha-01", "legacy_uid_77"}),
        excluded_names=frozenset({"secret-note"}),
    )
    raw_inputs = [
        "see mem-2026-01-01-alpha-01 now",
        "see %6Dem-2026-01-01-alpha-01 now",
        "see %6d%65%6d%2d2026%2d01%2d01%2dalpha%2d01 now",
        "see %256dem-2026-01-01-alpha-01 now",
        "see &#109;em-2026-01-01-alpha-01 now",
        "see &#x6D;em-2026-01-01-alpha-01 now",
        "see mem&#45;2026-01-01-alpha-01 now",
        "the secret-note file",
        "see legacy_uid_77 end",
    ]
    for raw in raw_inputs:
        assert find_leaks(raw, names) > 0, raw
        assert find_leaks(redact(raw, names), names) == 0, raw


def test_empty_names_leaves_plain_text_unchanged() -> None:
    names = Names()
    assert redact("plain text stays", names) == "plain text stays"
    assert redact("x mem-2026-01-01-unknown-99 y", names) == "x [withheld] y"


def test_export_error_str_code_counts() -> None:
    err = ExportError("x")
    assert str(err) == "x"
    assert err.code == "x"
    assert err.counts == {}
    counted = ExportError("x", {"b": 2, "a": 1})
    assert str(counted) == "x a=1 b=2"
    assert counted.code == "x"
    assert counted.counts == {"b": 2, "a": 1}


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a-b", True),
        ("a_b c", True),
        ("single", False),
        ("", False),
        ("a--b", True),
    ],
)
def test_multi_part(name: str, expected: bool) -> None:
    assert multi_part(name) is expected