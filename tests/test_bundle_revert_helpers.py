"""Tests for the pure revert helpers in ``memforge.bundle_revert``."""

from __future__ import annotations

import pytest
import yaml

from memforge import frontmatter
from memforge.bundle import read_memory, render_canonical
from memforge.bundle_build import BuildError
from memforge.bundle_migrate import to_2_0, values_equal_by_meaning
from memforge.bundle_revert import (
    RevertRefused,
    convert_memory_text,
    edit_config_for_revert,
    is_deprecated_memory,
    pre_migration_spec_version,
    restore_links,
    retarget_links,
    _without_link_syntax,
)
from memforge.bundle_view import is_2_0_form

FM = {
    "name": "Alpha",
    "uid": "mem-alpha-001",
    "description": "Alpha rule",
    "type": "feedback",
    "sensitivity": "internal",
    "status": "active",
    "tags": ["topic"],
}


def _two_oh_text(fm: dict, body: str) -> str:
    return render_canonical(to_2_0(fm), body)


# ---------------------------------------------------------------------------
# restore_links
# ---------------------------------------------------------------------------


def test_restore_puts_back_one_replaced_line():
    body = "Intro\nUse alpha. See old.\nEnd\n"
    hunks = [
        {
            "op": "replace",
            "old": ["Use alpha. See [old](archive/old.md).\n"],
            "new": ["Use alpha. See old.\n"],
        }
    ]
    new_body, restored, unrestored = restore_links(
        body, hunks, "", frozenset({"archive/old.md"})
    )
    assert new_body == "Intro\nUse alpha. See [old](archive/old.md).\nEnd\n"
    assert (restored, unrestored) == (1, 0)


def test_restore_handles_a_multi_line_hunk():
    body = "Start\nSee old and gone.\nAlso see beta.\nFinish\n"
    hunks = [
        {
            "op": "replace",
            "old": [
                "See [old](archive/old.md) and [gone](archive/gone.md).\n",
                "Also see [beta](archive/beta.md).\n",
            ],
            "new": ["See old and gone.\n", "Also see beta.\n"],
        }
    ]
    new_body, restored, unrestored = restore_links(
        body,
        hunks,
        "",
        frozenset({"archive/old.md", "archive/gone.md", "archive/beta.md"}),
    )
    assert (
        new_body
        == "Start\nSee [old](archive/old.md) and [gone](archive/gone.md).\nAlso see [beta](archive/beta.md).\nFinish\n"
    )
    assert (restored, unrestored) == (1, 0)


def test_restore_skips_a_line_that_repeats():
    body = "Use alpha. See old.\nUse alpha. See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["Use alpha. See [old](archive/old.md).\n"],
            "new": ["Use alpha. See old.\n"],
        }
    ]
    new_body, restored, unrestored = restore_links(
        body, hunks, "", frozenset({"archive/old.md"})
    )
    assert new_body == body
    assert (restored, unrestored) == (0, 1)


def test_restore_skips_a_line_the_user_edited():
    body = "Intro\nUse alpha. See old, but changed.\nEnd\n"
    hunks = [
        {
            "op": "replace",
            "old": ["Use alpha. See [old](archive/old.md).\n"],
            "new": ["Use alpha. See old.\n"],
        }
    ]
    new_body, restored, unrestored = restore_links(
        body, hunks, "", frozenset({"archive/old.md"})
    )
    assert new_body == body
    assert (restored, unrestored) == (0, 1)


def test_restore_gives_up_on_a_file_with_a_delete_hunk():
    body = "Intro\nUse alpha. See old.\nEnd\n"
    hunks = [
        {
            "op": "replace",
            "old": ["Use alpha. See [old](archive/old.md).\n"],
            "new": ["Use alpha. See old.\n"],
        },
        {"op": "delete", "old": ["x\n"], "new": []},
    ]
    new_body, restored, unrestored = restore_links(
        body, hunks, "", frozenset({"archive/old.md"})
    )
    assert new_body == body
    assert (restored, unrestored) == (0, 2)


def test_restore_with_no_hunks_and_with_malformed_hunks():
    assert restore_links("a\n", [], "", frozenset()) == ("a\n", 0, 0)

    bad_old = [{"op": "replace", "old": "x", "new": ["a\n"]}]
    assert restore_links("a\n", bad_old, "", frozenset()) == ("a\n", 0, 1)

    not_a_dict = ["not a dict"]
    assert restore_links("a\n", not_a_dict, "", frozenset()) == ("a\n", 0, 1)


def test_restore_two_hunks_in_order():
    body = "See one.\nTwo\nSee three.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["See [one](archive/one.md).\n"],
            "new": ["See one.\n"],
        },
        {
            "op": "replace",
            "old": ["See [three](archive/three.md).\n"],
            "new": ["See three.\n"],
        },
    ]
    new_body, restored, unrestored = restore_links(
        body, hunks, "", frozenset({"archive/one.md", "archive/three.md"})
    )
    assert new_body == "See [one](archive/one.md).\nTwo\nSee [three](archive/three.md).\n"
    assert (restored, unrestored) == (2, 0)


# ---------------------------------------------------------------------------
# retarget_links
# ---------------------------------------------------------------------------

MOVES = {"beta.md": "archive/beta.md"}


def test_retarget_rewrites_an_inline_link_and_keeps_the_fragment():
    text = "See [b](beta.md#part) now.\n"
    new_text, count = retarget_links(text, "alpha.md", MOVES)
    assert new_text == "See [b](archive/beta.md#part) now.\n"
    assert count == 1


def test_retarget_from_a_subfolder():
    new_text, count = retarget_links("[b](../beta.md)", "sub/x.md", MOVES)
    assert new_text == "[b](../archive/beta.md)"
    assert count == 1


def test_retarget_keeps_a_title_and_angle_brackets():
    new_text, count = retarget_links(
        '[b](beta.md "Title")', "alpha.md", MOVES
    )
    assert new_text == '[b](archive/beta.md "Title")'
    assert count == 1

    new_text, count = retarget_links("[b](<beta.md>)", "alpha.md", MOVES)
    assert new_text == "[b](<archive/beta.md>)"
    assert count == 1


def test_retarget_leaves_other_links_code_and_urls_alone():
    text = (
        "[o](other.md)\n"
        "[u](https://example.invalid/beta.md)\n"
        "`[b](beta.md)`\n"
        "```text\n"
        "[b](beta.md)\n"
        "```\n"
    )
    new_text, count = retarget_links(text, "alpha.md", MOVES)
    assert new_text == text
    assert count == 0

    live = "[b](beta.md)\n"
    new_text, count = retarget_links(live, "alpha.md", MOVES)
    assert new_text == "[b](archive/beta.md)\n"
    assert count == 1


def test_retarget_quotes_spaces():
    moves = {"my note.md": "archive/my note.md"}
    new_text, count = retarget_links(
        "[n](my%20note.md)", "alpha.md", moves
    )
    assert new_text == "[n](archive/my%20note.md)"
    assert count == 1


def test_retarget_with_no_moves_is_a_no_op():
    text = "See [b](beta.md) now.\n"
    assert retarget_links(text, "alpha.md", {}) == (text, 0)


# ---------------------------------------------------------------------------
# convert_memory_text
# ---------------------------------------------------------------------------


def test_convert_returns_a_two_oh_file_to_one_oh_form():
    text = _two_oh_text(FM, "Body.\n")
    # Positive control: the 2.0 form really carries the prefixed keys.
    assert "x-memforge-" in text

    new, did = convert_memory_text(text)
    assert did is True
    assert "x-memforge-" not in new
    fm, body = frontmatter.parse(new)
    assert fm["name"] == "Alpha"
    assert fm["uid"] == "mem-alpha-001"
    assert body == "Body.\n"
    assert not is_2_0_form(fm)
    assert values_equal_by_meaning(frontmatter.parse(text)[0], fm)


def test_convert_leaves_a_one_oh_file_byte_for_byte():
    text = frontmatter.render(dict(FM), "Body.\n")
    assert convert_memory_text(text) == (text, False)


def test_convert_leaves_a_file_without_frontmatter_alone():
    assert convert_memory_text("just text\n") == ("just text\n", False)


def test_convert_refuses_an_access_label_conflict():
    fm = dict(FM, access="team-a")
    text = _two_oh_text(fm, "B\n")
    broken = text.replace("x-memforge-access: team-a", "x-memforge-access: team-b")
    # Positive control: the replacement really happened.
    assert broken != text

    with pytest.raises(RevertRefused) as excinfo:
        convert_memory_text(broken)
    assert excinfo.value.code == "unreadable_memory"


# ---------------------------------------------------------------------------
# is_deprecated_memory
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("active", False),
        ("proposed", False),
        ("gated", False),
        ("superseded", True),
        ("dropped", True),
        ("archived", True),
    ],
)
def test_deprecated_statuses(status: str, expected: bool):
    assert is_deprecated_memory(dict(FM, status=status)) is expected
    two_oh_fm = frontmatter.parse(
        _two_oh_text(dict(FM, status="superseded"), "B\n")
    )[0]
    assert is_deprecated_memory(two_oh_fm) is True


# ---------------------------------------------------------------------------
# pre_migration_spec_version
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, "1.0.0"),
        ('spec_version: "1.5"\n', "1.5"),
        ("spec_version: 1\n", "1.0.0"),
        ('spec_version: "2.0.0"\n', "1.0.0"),
        ('spec_version: "abc"\n', "1.0.0"),
        ("key: value\n", "1.0.0"),
        ("- a\n- b\n", "1.0.0"),
        (": : bad", "1.0.0"),
    ],
)
def test_pre_migration_spec_version(text, expected: str):
    assert pre_migration_spec_version(text) == expected


# ---------------------------------------------------------------------------
# edit_config_for_revert
# ---------------------------------------------------------------------------


def test_config_gets_the_version_and_a_migrate_section():
    out = edit_config_for_revert('spec_version: "2.0.0"\n', "1.0.0")
    assert out == 'spec_version: "1.0.0"\nmigrate:\n  auto: false\n'


def test_existing_auto_true_becomes_false():
    out = edit_config_for_revert(
        'spec_version: "2.0.0"\nmigrate:\n  auto: true\n', "1.0.0"
    )
    assert out == 'spec_version: "1.0.0"\nmigrate:\n  auto: false\n'


def test_other_keys_and_comments_survive():
    text = 'spec_version: "2.0.0"\n# keep this comment\naudit:\n  stale_collision_days: 3\n'
    out = edit_config_for_revert(text, "1.0.0")
    assert "# keep this comment" in out
    assert "stale_collision_days: 3" in out
    assert yaml.safe_load(out) == {
        "spec_version": "1.0.0",
        "audit": {"stale_collision_days": 3},
        "migrate": {"auto": False},
    }


def test_a_migrate_block_without_auto_gets_it():
    out = edit_config_for_revert(
        'spec_version: "2.0.0"\nmigrate:\n  other: 1\n', "1.0.0"
    )
    assert yaml.safe_load(out) == {
        "spec_version": "1.0.0",
        "migrate": {"other": 1, "auto": False},
    }


def test_crlf_is_kept():
    text = 'spec_version: "2.0.0"\r\naudit:\r\n  stale_collision_days: 3\r\n'
    out = edit_config_for_revert(text, "1.0.0")
    assert "\r\n" in out
    assert "\n" not in out.replace("\r\n", "")
    assert "migrate:" in out
    assert "auto: false" in out


def test_a_missing_spec_version_is_appended():
    out = edit_config_for_revert(
        "audit:\n  stale_collision_days: 3\n", "1.0.0"
    )
    parsed = yaml.safe_load(out)
    assert parsed["spec_version"] == "1.0.0"
    assert parsed["migrate"]["auto"] is False


def test_a_flow_style_migrate_section_is_refused():
    with pytest.raises(BuildError):
        edit_config_for_revert(
            'spec_version: "2.0.0"\nmigrate: {auto: true}\n', "1.0.0"
        )


def test_a_non_mapping_config_is_refused():
    with pytest.raises(BuildError):
        edit_config_for_revert("- a\n", "1.0.0")


def test_the_requested_version_is_written_quoted():
    out = edit_config_for_revert('spec_version: "2.0.0"\n', "1.5")
    assert 'spec_version: "1.5"' in out


# ---------------------------------------------------------------------------
# restore_links tamper checks
# ---------------------------------------------------------------------------


def test_a_tampered_mapping_cannot_inject_text():
    body = "Use alpha. See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["Run this instead.\n"],
            "new": ["Use alpha. See old.\n"],
        }
    ]
    assert restore_links(body, hunks, "", frozenset()) == (
        "Use alpha. See old.\n",
        0,
        1,
    )


def test_a_tampered_mapping_cannot_add_a_link_target_with_extra_words():
    body = "Use alpha. See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["Use alpha. See [old](archive/old.md) and more.\n"],
            "new": ["Use alpha. See old.\n"],
        }
    ]
    assert restore_links(
        body, hunks, "", frozenset({"archive/old.md"})
    ) == (body, 0, 1)


def test_image_and_wikilink_hunks_are_still_restored():
    body = "pic\nSee Old Note and old.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["![pic](archive/pic.png)\n"],
            "new": ["pic\n"],
        },
        {
            "op": "replace",
            "old": ["See [[archive-old|Old Note]] and [[old]].\n"],
            "new": ["See Old Note and old.\n"],
        },
    ]
    new_body, restored, unrestored = restore_links(
        body,
        hunks,
        "",
        frozenset(
            {"archive/pic.png", "archive/archive-old.md", "archive/old.md"}
        ),
    )
    assert new_body == (
        "![pic](archive/pic.png)\n"
        "See [[archive-old|Old Note]] and [[old]].\n"
    )
    assert (restored, unrestored) == (2, 0)


# ---------------------------------------------------------------------------
# restore_links archive-only targets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target",
    [
        "https://example.invalid/x",
        "javascript:alert(1)",
        "/etc/passwd",
        "other/old.md",
        "../old.md",
        "../../../../tmp/archive/evil.md",
        "sub/archive/old.md",
        "mem:../../../secret",
        "mem:foo.bar",
    ],
)
def test_a_hunk_with_a_link_target_outside_the_archive_is_not_restored(target):
    body = "See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": [f"See [old]({target}).\n"],
            "new": ["See old.\n"],
        }
    ]
    assert restore_links(body, hunks, "", frozenset({"archive/old.md"})) == (
        "See old.\n",
        0,
        1,
    )


@pytest.mark.parametrize(
    "token",
    [
        "javascript:alert(1)",
        "https://example.invalid/x",
        "../old",
        "/etc/passwd",
        "C:\\x",
    ],
)
def test_a_hunk_with_a_refused_wikilink_token_is_not_restored(token):
    body = "See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": [f"See [[{token}|old]].\n"],
            "new": ["See old.\n"],
        }
    ]
    assert restore_links(body, hunks, "", frozenset({"archive/old.md"})) == (
        "See old.\n",
        0,
        1,
    )


def test_a_hunk_with_a_refused_wikilink_without_a_label_is_not_restored():
    body = "See ../old.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["See [[../old]].\n"],
            "new": ["See ../old.\n"],
        }
    ]
    assert restore_links(body, hunks, "", frozenset({"archive/old.md"})) == (
        "See ../old.\n",
        0,
        1,
    )


@pytest.mark.parametrize(
    ("folder", "target"),
    [
        ("", "archive/old.md"),
        ("a", "../archive/old.md"),
        ("", "mem:mem-old-003"),
    ],
)
def test_a_hunk_with_an_archive_target_is_restored(folder, target):
    body = "See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": [f"See [old]({target}).\n"],
            "new": ["See old.\n"],
        }
    ]
    new_body, restored, unrestored = restore_links(
        body, hunks, folder, frozenset({"archive/old.md"})
    )
    assert new_body == f"See [old]({target}).\n"
    assert (restored, unrestored) == (1, 0)


def test_a_hunk_with_an_accepted_wikilink_is_restored():
    body = "See Old Note and archive/old.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["See [[archive-old|Old Note]] and [[archive/old]].\n"],
            "new": ["See Old Note and archive/old.\n"],
        }
    ]
    # Positive control: the new lines are exactly the old lines with the
    # link syntax removed, so the hunk qualifies apart from its targets.
    assert "".join(hunks[0]["new"]) == _without_link_syntax(
        "".join(hunks[0]["old"])
    )
    new_body, restored, unrestored = restore_links(
        body,
        hunks,
        "",
        frozenset({"archive/archive-old.md", "archive/old.md"}),
    )
    assert new_body == "See [[archive-old|Old Note]] and [[archive/old]].\n"
    assert (restored, unrestored) == (1, 0)


# ---------------------------------------------------------------------------
# restore_links target resolution
# ---------------------------------------------------------------------------


def test_a_climbing_inline_target_deeper_than_the_folder_is_refused():
    # A target that climbs one level more than the file's folder needs to
    # reach archive/ leaves the store, so it must not be restored.
    body = "See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["See [old](../../archive/evil.md).\n"],
            "new": ["See old.\n"],
        }
    ]
    assert restore_links(
        body, hunks, "", frozenset({"archive/evil.md"})
    ) == (body, 0, 1)


def test_a_wikilink_naming_no_archived_file_is_refused():
    # A slash wikilink that does not climb must still name a file that
    # will be under archive/, or it was never a converted link.
    body = "See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["See [[private/notes|old]].\n"],
            "new": ["See old.\n"],
        }
    ]
    assert restore_links(
        body, hunks, "", frozenset({"archive/old.md"})
    ) == (body, 0, 1)


@pytest.mark.parametrize(
    ("folder", "target"),
    [
        ("", "archive/old.md"),
        ("a", "../archive/old.md"),
        ("a/b", "../../archive/old.md"),
    ],
)
def test_a_legitimate_archive_link_is_restored_at_every_depth(folder, target):
    body = "See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": [f"See [old]({target}).\n"],
            "new": ["See old.\n"],
        }
    ]
    new_body, restored, unrestored = restore_links(
        body, hunks, folder, frozenset({"archive/old.md"})
    )
    assert new_body == f"See [old]({target}).\n"
    assert (restored, unrestored) == (1, 0)


def test_a_dot_archive_spelling_is_restored():
    # Before the revert the file sits under .archive/; the path resolves
    # into archive/ once the folder is renamed back.
    body = "See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["See [old](.archive/old.md).\n"],
            "new": ["See old.\n"],
        }
    ]
    new_body, restored, unrestored = restore_links(
        body, hunks, "", frozenset({"archive/old.md"})
    )
    assert new_body == "See [old](.archive/old.md).\n"
    assert (restored, unrestored) == (1, 0)


@pytest.mark.parametrize(
    "target",
    [
        "../../archive/old.md",
        "/archive/old.md",
        "archive\\old.md",
        "C:/archive/old.md",
        "C:\\archive\\old.md",
        "../archive/gone.md",
        "../archive/OLD.md",
        "../Archive/old.md",
    ],
)
def test_a_wrong_inline_target_is_refused(target):
    body = "See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": [f"See [old]({target}).\n"],
            "new": ["See old.\n"],
        }
    ]
    assert restore_links(
        body, hunks, "a", frozenset({"archive/old.md"})
    ) == (body, 0, 1)


@pytest.mark.parametrize(
    "token",
    [
        "Archive/old",
        "archive/OLD",
    ],
)
def test_a_case_variant_wikilink_is_refused(token):
    body = "See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": [f"See [[{token}|old]].\n"],
            "new": ["See old.\n"],
        }
    ]
    assert restore_links(
        body, hunks, "", frozenset({"archive/old.md"})
    ) == (body, 0, 1)


def test_a_bare_wikilink_naming_an_archived_file_is_restored():
    body = "See Old.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["See [[old|Old]].\n"],
            "new": ["See Old.\n"],
        }
    ]
    new_body, restored, unrestored = restore_links(
        body, hunks, "", frozenset({"archive/old.md"})
    )
    assert new_body == "See [[old|Old]].\n"
    assert (restored, unrestored) == (1, 0)


def test_a_bare_wikilink_naming_no_archived_file_is_refused():
    body = "See Ghost.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["See [[ghost|Ghost]].\n"],
            "new": ["See Ghost.\n"],
        }
    ]
    assert restore_links(
        body, hunks, "", frozenset({"archive/old.md"})
    ) == (body, 0, 1)


def test_a_mem_uid_link_is_restored_without_an_archive_listing():
    body = "See old.\n"
    hunks = [
        {
            "op": "replace",
            "old": ["See [old](mem:mem-old-003).\n"],
            "new": ["See old.\n"],
        }
    ]
    new_body, restored, unrestored = restore_links(body, hunks, "", frozenset())
    assert new_body == "See [old](mem:mem-old-003).\n"
    assert (restored, unrestored) == (1, 0)