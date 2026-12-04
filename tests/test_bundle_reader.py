"""Reader rules for the OKF bundle profile (SPEC.md §"Reader rules (normative)").

Each rule is covered with a both-forms case and a one-form case where the
rule has them, plus 1.0-form input, the strict loader's duplicate-key
rejection and its unchanged limits.
"""

from __future__ import annotations

import pytest
import yaml

from memforge import frontmatter
from memforge.bundle import Finding, PREFIXED_KEYS, load_strict, read_memory


def test_1_0_form_reads_back_unchanged() -> None:
    fm = {
        "name": "Seed rule",
        "description": "A canonical entry",
        "type": "feedback",
        "uid": "u-1",
        "tier": "detail",
        "tags": ["cost"],
        "owner": "operator",
        "status": "active",
        "created": "2026-01-02",
        "sensitivity": "restricted",
        "access": "team-alpha",
        "identity": "id-9",
        "signature": "sig-9",
    }
    result = read_memory(fm)
    assert result.values["name"] == "Seed rule"
    assert result.values["status"] == "active"
    assert result.values["uid"] == "u-1"
    assert result.values["type"] == "feedback"
    assert result.values["description"] == "A canonical entry"
    assert result.values["tags"] == ["cost"]
    assert result.sensitivity == "restricted"
    assert result.access == "team-alpha"
    assert result.legacy == {"identity": "id-9", "signature": "sig-9"}
    assert result.unknown == ()
    assert result.findings == ()
    assert result.unreadable is False


def test_all_prefixed_2_0_form_has_no_findings() -> None:
    fm = {
        "type": "project",
        "title": "Pinned layout",
        "description": "Where the store lives",
        "tags": ["layout"],
        "status": "stable",
        "sensitivity": "internal",
        "access": "solo",
        "x-memforge-name": "Pinned layout",
        "x-memforge-uid": "u-2",
        "x-memforge-status": "active",
        "x-memforge-sensitivity": "internal",
        "x-memforge-access": "solo",
        "stale_after": "2030-01-01",
    }
    result = read_memory(fm)
    assert result.values["name"] == "Pinned layout"
    assert result.values["status"] == "active"
    assert result.values["uid"] == "u-2"
    assert result.values["stale_after"] == "2030-01-01"
    assert result.sensitivity == "internal"
    assert result.access == "solo"
    assert result.findings == ()
    assert result.unreadable is False


# -- rule 1: the status vocabularies are disjoint ---------------------------

def test_rule1_okf_status_in_bare_is_projection_not_state() -> None:
    result = read_memory({"status": "stable"})
    assert "status" not in result.values
    assert result.findings == ()


def test_rule1_okf_bare_with_prefixed_preferring_prefixed() -> None:
    result = read_memory({"status": "deprecated", "x-memforge-status": "superseded"})
    assert result.values["status"] == "superseded"
    assert result.findings == ()  # a projected value is never a conflict


def test_rule1_memforge_bare_becomes_the_value() -> None:
    result = read_memory({"status": "active"})
    assert result.values["status"] == "active"
    assert result.findings == ()


# -- rule 4: lifecycle conflicts, prefixed wins ------------------------------

def test_rule4_status_conflict_is_warn_and_prefixed_wins() -> None:
    result = read_memory({"status": "active", "x-memforge-status": "dropped"})
    assert result.values["status"] == "dropped"
    assert result.findings == (Finding("WARN", "lifecycle_bare_conflict", "status"),)
    assert result.unreadable is False


def test_rule4_status_equal_forms_no_conflict() -> None:
    result = read_memory({"status": "active", "x-memforge-status": "active"})
    assert result.values["status"] == "active"
    assert result.findings == ()


def test_rule4_uid_conflict_is_warn_and_prefixed_wins() -> None:
    result = read_memory({"uid": "u-1", "x-memforge-uid": "u-2"})
    assert result.values["uid"] == "u-2"
    assert result.findings == (Finding("WARN", "lifecycle_bare_conflict", "uid"),)


def test_rule4_one_form_only_lifecycle_keys_read_through() -> None:
    result = read_memory({"decision_topic": "layout", "ever_multi_member": True})
    assert result.values["decision_topic"] == "layout"
    assert result.values["ever_multi_member"] is True
    assert result.findings == ()


def test_rule4_one_form_only_prefixed_lifecycle_keys_read_through() -> None:
    result = read_memory({"x-memforge-supersedes": ["u-0"], "x-memforge-replaces": ["u-0"]})
    assert result.values["supersedes"] == ["u-0"]
    assert result.values["replaces"] == ["u-0"]


# 1.0-form input for every lifecycle key, in a disagreeing bare/prefixed pair.
_RULE4_VALUES: dict[str, tuple[object, object]] = {
    "uid": ("u-1", "u-2"),
    "status": ("active", "dropped"),
    "superseded_by": (["u-1"], ["u-2"]),
    "supersedes": (["u-1"], ["u-2"]),
    "replaces": (["u-1"], ["u-2"]),
    "decision_topic": ("topic-a", "topic-b"),
    "ever_multi_member": (True, False),
}


@pytest.mark.parametrize("name", list(_RULE4_VALUES))
def test_rule4_every_lifecycle_key_prefixed_wins_on_conflict(name: str) -> None:
    bare, prefixed = _RULE4_VALUES[name]
    result = read_memory({name: bare, PREFIXED_KEYS[name]: prefixed})
    assert result.values[name] == prefixed
    assert result.findings == (Finding("WARN", "lifecycle_bare_conflict", name),)
    assert result.unreadable is False


# -- rule 2: superseded_by forms ---------------------------------------------

def test_rule2_uid_list_is_1_0_form_input() -> None:
    result = read_memory({"superseded_by": ["u-9"]})
    assert result.values["superseded_by"] == ["u-9"]
    assert result.findings == ()


def test_rule2_bare_path_is_projection_not_state() -> None:
    result = read_memory({"superseded_by": "Replaced Memory.md"}, path_to_uid=lambda p: "uid-from-store")
    assert "superseded_by" not in result.values
    assert result.findings == ()


def test_rule2_unresolvable_path_is_still_not_a_value() -> None:
    result = read_memory({"superseded_by": ".archive/Replaced Memory.md"}, path_to_uid=lambda p: None)
    assert "superseded_by" not in result.values
    assert result.findings == ()


def test_rule2_percent_encoded_path_decodes_for_the_rule4_comparison() -> None:
    # Round trip: the projection wrote "/Replaced%20Memory.md"; a resolver
    # keyed on the decoded path recovers the original uid, so the prefixed
    # list agrees and no conflict is reported.
    result = read_memory(
        {"superseded_by": "/Replaced%20Memory.md", "x-memforge-superseded-by": ["u-replaced"]},
        path_to_uid=lambda p: {"/Replaced Memory.md": "u-replaced"}.get(p),
    )
    assert result.values["superseded_by"] == ["u-replaced"]
    assert result.findings == ()


def test_rule2_percent_encoded_path_decodes_before_the_stem_fallback() -> None:
    result = read_memory(
        {"superseded_by": "/Topic/My%20Note.md", "x-memforge-superseded-by": ["My Note"]},
        path_to_uid=lambda p: None,
    )
    # The decoded stem "My Note" matches the prefixed uid: no conflict.
    assert result.findings == ()
    assert result.values["superseded_by"] == ["My Note"]


def test_rule2_bare_path_conflicting_with_prefixed_list_is_warn() -> None:
    result = read_memory(
        {"superseded_by": "Replaced Memory.md", "x-memforge-superseded-by": ["u-other"]},
        path_to_uid=lambda p: "u-replaced",
    )
    assert result.values["superseded_by"] == ["u-other"]
    assert result.findings == (Finding("WARN", "lifecycle_bare_conflict", "superseded_by"),)


def test_rule2_bare_path_agreeing_with_prefixed_list_is_no_conflict() -> None:
    result = read_memory(
        {"superseded_by": "Replaced Memory.md", "x-memforge-superseded-by": ["u-replaced"]},
        path_to_uid=lambda p: "u-replaced",
    )
    assert result.values["superseded_by"] == ["u-replaced"]
    assert result.findings == ()


# -- rule 3: sensitivity maximum ---------------------------------------------

@pytest.mark.parametrize(
    ("bare", "prefixed", "expected"),
    [
        ("restricted", "public", "restricted"),
        ("public", "privileged", "privileged"),
        ("internal", "restricted", "restricted"),
        ("same", "same", "same"),
    ],
)
def test_rule3_both_forms_take_the_higher_tier(bare: str, prefixed: str, expected: str) -> None:
    assert read_memory({"sensitivity": bare, "x-memforge-sensitivity": prefixed}).sensitivity == expected


def test_rule3_one_form_only() -> None:
    assert read_memory({"sensitivity": "privileged"}).sensitivity == "privileged"
    assert read_memory({"x-memforge-sensitivity": "restricted"}).sensitivity == "restricted"


def test_rule3_neither_form_is_internal() -> None:
    assert read_memory({}).sensitivity == "internal"


# -- rule 5: access labels have no order -------------------------------------

def test_rule5_conflicting_access_is_blocker_and_unreadable() -> None:
    result = read_memory({"access": "team-a", "x-memforge-access": "team-b"})
    assert result.access is None
    assert result.unreadable is True
    assert result.findings == (Finding("BLOCKER", "access_label_conflict", "access"),)


def test_rule5_one_form_only() -> None:
    assert read_memory({"access": "team-a"}).access == "team-a"
    assert read_memory({"x-memforge-access": "team-b"}).access == "team-b"
    assert read_memory({}).access is None


def test_rule5_equal_access_is_no_conflict() -> None:
    result = read_memory({"access": "team-a", "x-memforge-access": "team-a"})
    assert result.access == "team-a"
    assert result.unreadable is False


# -- rule 6: bare non-lifecycle keys win -------------------------------------

def test_rule6_bare_wins_over_differing_prefixed() -> None:
    result = read_memory({"name": "Bare name", "x-memforge-name": "Prefixed name"})
    assert result.values["name"] == "Bare name"
    assert result.findings == ()
    assert result.unreadable is False


def test_rule6_one_form_only() -> None:
    assert read_memory({"name": "Bare only"}).values["name"] == "Bare only"
    assert read_memory({"x-memforge-owner": "operator"}).values["owner"] == "operator"


# -- rule 7: out-of-vocabulary values ----------------------------------------

def test_rule7_unknown_bare_status_is_blocker() -> None:
    result = read_memory({"status": "parked"})
    assert result.values["status"] == "parked"
    assert result.findings == (Finding("BLOCKER", "unknown_status", "status"),)
    assert result.unreadable is False  # only rule 5 makes a memory unreadable


def test_rule7_unknown_prefixed_status_is_blocker() -> None:
    result = read_memory({"x-memforge-status": "parked"})
    assert result.values["status"] == "parked"
    assert result.findings == (Finding("BLOCKER", "unknown_status", "x-memforge-status"),)


def test_rule7_unknown_prefixed_status_blocker_even_with_okf_bare_status() -> None:
    # Bare `deprecated` is the OKF projection, not state; it neither hides
    # the prefixed BLOCKER nor becomes the MemForge value.
    result = read_memory({"status": "deprecated", "x-memforge-status": "parked"})
    assert result.values["status"] == "parked"
    assert result.findings == (Finding("BLOCKER", "unknown_status", "x-memforge-status"),)


def test_rule7_unknown_prefixed_status_blocker_even_with_valid_bare_status() -> None:
    result = read_memory({"status": "active", "x-memforge-status": "parked"})
    assert result.values["status"] == "parked"  # the prefixed value wins (rule 4)
    assert Finding("BLOCKER", "unknown_status", "x-memforge-status") in result.findings
    assert Finding("WARN", "lifecycle_bare_conflict", "status") in result.findings


# -- unknown keys --------------------------------------------------------------

def test_unknown_keys_keep_their_original_order_and_values() -> None:
    fm = {"zebra_field": 1, "x-memforge-name": "N", "alpha_field": "two", "title": "N"}
    result = read_memory(fm)
    assert result.unknown == ("zebra_field", "alpha_field")
    assert result.values["zebra_field"] == 1
    assert result.values["alpha_field"] == "two"


def test_okf_title_is_projection_not_a_memforge_value() -> None:
    # `title` is the OKF projection of `x-memforge-name` (rule: a reader
    # MUST NOT treat OKF keys as the source of any MemForge value): it is
    # never unknown, and the MemForge name comes from the prefixed key.
    result = read_memory({"title": "Projected title", "x-memforge-name": "Real name"})
    assert "title" not in result.unknown
    assert "title" not in result.values
    assert result.values["name"] == "Real name"
    assert result.findings == ()


def test_nothing_recognized_leaks_into_unknown() -> None:
    # The 1.0 names, moved under the prefix; give each a value it accepts.
    lifecycle_values = {
        "status": "active",
        "superseded_by": "/Replaced.md",
        "supersedes": ["u-0"],
        "replaces": ["u-0"],
        "aliases": [],
        "triggers": [],
        "topic_aliases": [],
        "pinned": True,
        "always": True,
        "do_not_inject": True,
        "dynamic_supplement": True,
        "references_global": True,
        "referenced_by_global": True,
        "ever_multi_member": True,
    }
    fm = {PREFIXED_KEYS[name]: lifecycle_values.get(name, "v") for name in PREFIXED_KEYS}
    fm["sensitivity"] = "internal"
    assert read_memory(fm).unknown == ()


# -- load_strict: duplicate keys and unchanged limits -------------------------

def test_load_strict_rejects_duplicate_keys() -> None:
    with pytest.raises(yaml.YAMLError):
        load_strict("x-memforge-name: A\nx-memforge-name: B\n")


def test_load_strict_nested_duplicate_keys_rejected() -> None:
    with pytest.raises(yaml.YAMLError):
        load_strict("x-memforge-aliases:\n  - a: 1\n    a: 2\n")


def test_load_strict_accepts_the_same_document_load_bounded_does() -> None:
    block = "x-memforge-name: A\nx-memforge-uid: u-1\n"
    assert load_strict(block) == frontmatter.load_bounded(block)


def test_load_strict_still_enforces_the_size_limit() -> None:
    with pytest.raises(yaml.YAMLError):
        load_strict("x-memforge-name: " + "x" * frontmatter.MAX_FRONTMATTER_BYTES)


def test_load_strict_still_enforces_the_depth_limit() -> None:
    deep = (
        "x-memforge-aliases: "
        + "[" * (frontmatter.MAX_FRONTMATTER_DEPTH + 1)
        + "]" * (frontmatter.MAX_FRONTMATTER_DEPTH + 1)
    )
    with pytest.raises(yaml.YAMLError):
        load_strict(deep)


def test_load_strict_still_enforces_the_node_limit() -> None:
    # Aliases share one object, so a few hundred bytes stand for far more
    # nodes than the limit allows; the count is taken after expansion.
    width = 20
    lines = ["a0: &a0 " + "[" + "0, " * width + "0]"]
    for level in range(1, 15):
        lines.append(f"a{level}: &a{level} " + "[" + f"*a{level - 1}, " * width + f"*a{level - 1}]")
    with pytest.raises(yaml.YAMLError):
        load_strict("\n".join(lines))


def test_read_memory_off_a_parsed_1_0_file() -> None:
    text = (
        "---\n"
        "name: Seed rule\n"
        "description: A canonical entry\n"
        "type: feedback\n"
        "status: proposed\n"
        "sensitivity: restricted\n"
        "---\n\n"
        "Body text.\n"
    )
    fm, body = frontmatter.parse(text)
    result = read_memory(fm)
    # The blank line after the closing --- belongs to the body.
    assert body == "\nBody text.\n"
    assert result.values["status"] == "proposed"
    assert result.sensitivity == "restricted"
    assert result.findings == ()