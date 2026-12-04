"""Tests for writer rules 3 and 5 in memforge.bundle:
- restore_dropped (rule 3)
- competing_claim_topics (rule 5)
"""

from __future__ import annotations

from typing import Any

import pytest

from memforge.bundle import (
    PREFIX,
    PREFIXED_KEYS,
    ProtectedKeyError,
    ReadResult,
    competing_claim_topics,
    restore_dropped,
)


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

_A_UID = "u-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

_COUNT = 0


def _new_uid() -> str:
    global _COUNT
    _COUNT += 1
    return f"u-{_COUNT:08x}"


def _rr(**values: Any) -> ReadResult:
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


def _pair(rr: ReadResult, body: str = "body text") -> tuple[ReadResult, str]:
    """A (ReadResult, body) pair for ``competing_claim_topics``."""
    return (rr, body)


def _pfx(name: str) -> str:
    """Return the prefixed form of a 1.0 key name.
    ``sensitivity`` and ``access`` stay bare per spec; return ``PREFIX + name``
    for them since they are not in PREFIXED_KEYS.
    """
    if name in ("sensitivity", "access"):
        return PREFIX + name
    return PREFIXED_KEYS[name]


# ---------------------------------------------------------------------------
# restore_dropped — new file  (rule 3, committed_fm is None)
# ---------------------------------------------------------------------------


def test_new_file_sets_updated() -> None:
    """A file with no committed version gets x-memforge-updated set."""
    result = restore_dropped(
        {_pfx("name"): "N", _pfx("status"): "active"},
        None,
        write_date="2026-06-01",
        new_uid=_new_uid,
    )
    assert result[_pfx("updated")] == "2026-06-01"


def test_new_file_no_uid_change() -> None:
    """A new file does NOT get a new uid (there is nothing to fork from)."""
    result = restore_dropped(
        {_pfx("name"): "N"},
        None,
        write_date="2026-06-01",
        new_uid=_new_uid,
    )
    assert _pfx("uid") not in result


# ---------------------------------------------------------------------------
# restore_dropped  — restore dropped prefixed keys
# ---------------------------------------------------------------------------


def test_restore_dropped_prefixed_keys() -> None:
    """A prefixed key present in committed but absent from the write is
    restored."""
    committed = {
        _pfx("name"): "Original",
        _pfx("status"): "active",
        _pfx("owner"): "operator",
        _pfx("tier"): "index",
    }
    new_fm = {
        _pfx("name"): "Original",
        _pfx("status"): "active",
    }
    result = restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    assert result[_pfx("owner")] == "operator"
    assert result[_pfx("tier")] == "index"
    assert result[_pfx("updated")] == "2026-06-01"


def test_do_not_restore_updated() -> None:
    """x-memforge-updated is never restored from committed; it is always
    set to write_date."""
    committed = {_pfx("updated"): "2025-01-01", _pfx("name"): "N"}
    new_fm = {_pfx("name"): "N"}
    result = restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    assert result[_pfx("updated")] == "2026-06-01"


# ---------------------------------------------------------------------------
# restore_dropped  — bare key left untouched
# ---------------------------------------------------------------------------


def test_bare_key_in_write_is_untouched() -> None:
    """A bare key in the write stays as given; the reader resolves it later."""
    committed = {_pfx("name"): "N", _pfx("status"): "active"}
    new_fm = {_pfx("name"): "N", _pfx("status"): "active", "sensitivity": "public"}
    result = restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    assert result["sensitivity"] == "public"


# ---------------------------------------------------------------------------
# restore_dropped  — null removal of an ordinary key
# ---------------------------------------------------------------------------


def test_null_removes_ordinary_prefixed_key() -> None:
    """Setting a non-protected prefixed key to None removes it."""
    committed = {_pfx("name"): "N", _pfx("owner"): "operator"}
    new_fm = {_pfx("name"): "N", _pfx("owner"): None}
    result = restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    assert _pfx("owner") not in result


# ---------------------------------------------------------------------------
# restore_dropped  — ProtectedKeyError
# ---------------------------------------------------------------------------


def test_cannot_null_sensitivity() -> None:
    new_fm = {_pfx("name"): "N", PREFIX + "sensitivity": None}
    with pytest.raises(ProtectedKeyError, match="x-memforge-sensitivity"):
        restore_dropped(new_fm, None, write_date="2026-06-01", new_uid=_new_uid)


def test_cannot_null_access() -> None:
    new_fm = {_pfx("name"): "N", PREFIX + "access": None}
    with pytest.raises(ProtectedKeyError, match="x-memforge-access"):
        restore_dropped(new_fm, None, write_date="2026-06-01", new_uid=_new_uid)


def test_cannot_null_nonderivable_name() -> None:
    new_fm = {PREFIX + "name": None}
    with pytest.raises(ProtectedKeyError, match="x-memforge-name"):
        restore_dropped(new_fm, None, write_date="2026-06-01", new_uid=_new_uid)


def test_cannot_null_nonderivable_description() -> None:
    new_fm = {PREFIX + "description": None}
    with pytest.raises(ProtectedKeyError, match="x-memforge-description"):
        restore_dropped(new_fm, None, write_date="2026-06-01", new_uid=_new_uid)


def test_cannot_null_nonderivable_type() -> None:
    new_fm = {PREFIX + "type": None}
    with pytest.raises(ProtectedKeyError, match="x-memforge-type"):
        restore_dropped(new_fm, None, write_date="2026-06-01", new_uid=_new_uid)


def test_cannot_null_lifecycle_uid() -> None:
    new_fm = {_pfx("name"): "N", _pfx("uid"): None}
    with pytest.raises(ProtectedKeyError, match="x-memforge-uid"):
        restore_dropped(new_fm, None, write_date="2026-06-01", new_uid=_new_uid)


def test_cannot_null_lifecycle_status() -> None:
    new_fm = {_pfx("name"): "N", _pfx("status"): None}
    with pytest.raises(ProtectedKeyError, match="x-memforge-status"):
        restore_dropped(new_fm, None, write_date="2026-06-01", new_uid=_new_uid)


def test_cannot_null_lifecycle_superseded_by() -> None:
    new_fm = {_pfx("name"): "N", _pfx("superseded_by"): None}
    with pytest.raises(ProtectedKeyError, match="x-memforge-superseded-by"):
        restore_dropped(new_fm, None, write_date="2026-06-01", new_uid=_new_uid)


def test_cannot_null_lifecycle_decision_topic() -> None:
    new_fm = {_pfx("name"): "N", _pfx("decision_topic"): None}
    with pytest.raises(ProtectedKeyError, match="x-memforge-decision-topic"):
        restore_dropped(new_fm, None, write_date="2026-06-01", new_uid=_new_uid)


def test_cannot_null_bare_sensitivity() -> None:
    """A bare sensitivity set to None raises ProtectedKeyError."""
    new_fm = {_pfx("name"): "N", "sensitivity": None}
    with pytest.raises(ProtectedKeyError, match="sensitivity"):
        restore_dropped(new_fm, None, write_date="2026-06-01", new_uid=_new_uid)


def test_cannot_null_bare_access() -> None:
    """A bare access set to None raises ProtectedKeyError."""
    new_fm = {_pfx("name"): "N", "access": None}
    with pytest.raises(ProtectedKeyError, match="access"):
        restore_dropped(new_fm, None, write_date="2026-06-01", new_uid=_new_uid)


# ---------------------------------------------------------------------------
# restore_dropped  — name change → new memory, new uid, inherited labels
# ---------------------------------------------------------------------------


def test_name_change_gets_new_uid() -> None:
    committed = {
        _pfx("name"): "Old Name",
        _pfx("uid"): _A_UID,
        _pfx("sensitivity"): "restricted",
        PREFIX + "sensitivity": "restricted",
    }
    new_fm = {
        _pfx("name"): "New Name",
        _pfx("status"): "active",
    }
    result = restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    assert result[_pfx("uid")] != _A_UID
    assert result[_pfx("name")] == "New Name"


def test_name_change_inherits_sensitivity_from_committed() -> None:
    committed = {
        _pfx("name"): "Old Name",
        _pfx("sensitivity"): "restricted",
        PREFIX + "sensitivity": "restricted",
        PREFIX + "access": "team:security",
    }
    new_fm = {_pfx("name"): "New Name", _pfx("status"): "active"}
    result = restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    assert result[PREFIX + "sensitivity"] == "restricted"
    assert result[PREFIX + "access"] == "team:security"


def test_name_change_does_not_inherit_other_keys() -> None:
    committed = {
        _pfx("name"): "Old Name",
        _pfx("uid"): _A_UID,
        _pfx("owner"): "operator",
        _pfx("tier"): "index",
        PREFIX + "sensitivity": "restricted",
    }
    new_fm = {_pfx("name"): "New Name", _pfx("status"): "active"}
    result = restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    # Owner and tier are NOT inherited on name change.
    assert _pfx("owner") not in result
    assert _pfx("tier") not in result


def test_name_change_new_bare_sensitivity_overrides_committed() -> None:
    committed = {
        _pfx("name"): "Old Name",
        _pfx("sensitivity"): "restricted",
        PREFIX + "sensitivity": "restricted",
    }
    new_fm = {
        _pfx("name"): "New Name",
        _pfx("status"): "active",
        "sensitivity": "public",
    }
    result = restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    # The write has a bare 'sensitivity', so it is NOT inherited.
    assert PREFIX + "sensitivity" not in result
    assert result["sensitivity"] == "public"


def test_name_change_bare_sensitivity_null_raises() -> None:
    """Name change with bare sensitivity: None raises ProtectedKeyError."""
    committed = {
        _pfx("name"): "Old Name",
        "sensitivity": "restricted",
    }
    new_fm = {
        _pfx("name"): "New Name",
        _pfx("status"): "active",
        "sensitivity": None,
    }
    with pytest.raises(ProtectedKeyError, match="sensitivity"):
        restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)


def test_name_change_bare_access_null_raises() -> None:
    """Name change with bare access: None raises ProtectedKeyError."""
    committed = {
        _pfx("name"): "Old Name",
        "access": "team:admin",
    }
    new_fm = {
        _pfx("name"): "New Name",
        _pfx("status"): "active",
        "access": None,
    }
    with pytest.raises(ProtectedKeyError, match="access"):
        restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)


# ---------------------------------------------------------------------------
# restore_dropped  — inputs not mutated
# ---------------------------------------------------------------------------


def test_new_fm_not_mutated() -> None:
    committed = {_pfx("name"): "N", _pfx("owner"): "operator"}
    new_fm = {_pfx("name"): "N"}
    original = dict(new_fm)
    restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    assert new_fm == original


def test_committed_fm_not_mutated() -> None:
    committed = {_pfx("name"): "N", _pfx("owner"): "operator"}
    new_fm = {_pfx("name"): "N"}
    original = dict(committed)
    restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    assert committed == original


# ---------------------------------------------------------------------------
# competing_claim_topics
# ---------------------------------------------------------------------------


def test_two_live_members_qualifies() -> None:
    results = [
        _pair(_rr(decision_topic="my-topic", status="active"), "claim A"),
        _pair(_rr(decision_topic="my-topic", status="proposed"), "claim B"),
    ]
    assert competing_claim_topics(results) == frozenset({"my-topic"})


def test_one_live_one_superseded_does_not_qualify() -> None:
    results = [
        _pair(_rr(decision_topic="my-topic", status="active"), "body"),
        _pair(_rr(decision_topic="my-topic", status="superseded"), "body"),
    ]
    assert competing_claim_topics(results) == frozenset()


def test_absent_status_counts_as_active() -> None:
    results = [
        _pair(_rr(decision_topic="my-topic", status="active"), "body A"),
        _pair(_rr(decision_topic="my-topic"), "body B"),  # no status -> defaulted to active
    ]
    assert competing_claim_topics(results) == frozenset({"my-topic"})


def test_invalid_slug_skipped() -> None:
    results = [
        _pair(_rr(decision_topic="my-topic", status="active"), "body A"),
        _pair(_rr(decision_topic="my-topic", status="proposed"), "body B"),
        _pair(_rr(decision_topic="INVALID SLUG", status="active"), "body"),
        _pair(_rr(decision_topic="UPPERCASE", status="active"), "body"),
    ]
    topics = competing_claim_topics(results)
    assert "my-topic" in topics
    assert "INVALID SLUG" not in topics
    assert "UPPERCASE" not in topics


def test_unreadable_result_skipped() -> None:
    r1 = _rr(decision_topic="my-topic", status="active")
    r2 = ReadResult(
        values={"decision_topic": "my-topic", "status": "active"},
        sensitivity="internal",
        access=None,
        unknown=(),
        legacy={},
        findings=(),
        unreadable=True,
    )
    # Only one readable live member -> no competing claim.
    assert competing_claim_topics([_pair(r1, "body A"), _pair(r2, "body B")]) == frozenset()


def test_multiple_topics_independent() -> None:
    results = [
        _pair(_rr(decision_topic="topic-a", status="active"), "claim A"),
        _pair(_rr(decision_topic="topic-a", status="proposed"), "claim B"),
        _pair(_rr(decision_topic="topic-b", status="active"), "only one"),
    ]
    assert competing_claim_topics(results) == frozenset({"topic-a"})


# ---------------------------------------------------------------------------
# competing_claim_topics — body comparison (new in v2.0.0)
# ---------------------------------------------------------------------------


def test_same_body_no_competing() -> None:
    """Two live members with identical bodies do NOT qualify."""
    results = [
        _pair(_rr(decision_topic="my-topic", status="active"), "same body\n"),
        _pair(_rr(decision_topic="my-topic", status="proposed"), "same body\n"),
    ]
    assert competing_claim_topics(results) == frozenset()


def test_different_bodies_qualify() -> None:
    """Two live members with different bodies qualify."""
    results = [
        _pair(_rr(decision_topic="my-topic", status="active"), "body one"),
        _pair(_rr(decision_topic="my-topic", status="proposed"), "body two"),
    ]
    assert competing_claim_topics(results) == frozenset({"my-topic"})


def test_whitespace_only_difference_is_competing() -> None:
    """Bodies differing only in trailing whitespace or surrounding blank
    lines ARE competing (exact comparison)."""
    results = [
        _pair(_rr(decision_topic="my-topic", status="active"), "same  \n"),
        _pair(_rr(decision_topic="my-topic", status="proposed"), "\n\nsame\n\n"),
    ]
    assert competing_claim_topics(results) == frozenset({"my-topic"})


def test_leading_whitespace_makes_a_different_body() -> None:
    """Bodies differing in leading whitespace are different bodies and
    therefore are a competing claim."""
    results = [
        _pair(_rr(decision_topic="my-topic", status="active"), "  same\n"),
        _pair(_rr(decision_topic="my-topic", status="proposed"), "same\n"),
    ]
    assert competing_claim_topics(results) == frozenset({"my-topic"})


def test_mutual_alias_merges_groups_one_live_each_competes() -> None:
    """Two topics linked by mutual aliases, each with one live member with
    different bodies, compete as a merged group."""
    # Topic A anchor lists alias B. Topic B anchor lists alias A. Mutual.
    results = [
        _pair(_rr(decision_topic="topic-a", status="active",
                  topic_aliases=["topic-b"]), "body from a"),
        _pair(_rr(decision_topic="topic-b", status="active",
                  topic_aliases=["topic-a"]), "body from b"),
    ]
    topics = competing_claim_topics(results)
    # Both topics should be returned since they are merged.
    assert "topic-a" in topics
    assert "topic-b" in topics


def test_one_sided_alias_does_not_merge() -> None:
    """A one-sided alias (A lists B but B does not list A) does not merge."""
    results = [
        _pair(_rr(decision_topic="topic-a", status="active",
                  topic_aliases=["topic-b"]), "body a"),
        _pair(_rr(decision_topic="topic-b", status="active"), "body b"),
    ]
    # Each group only has one live member -> no competing claim.
    assert competing_claim_topics(results) == frozenset()


def test_mutual_alias_same_body_no_competing() -> None:
    """A mutually aliased pair with identical bodies does not qualify."""
    results = [
        _pair(_rr(decision_topic="topic-a", status="active",
                  topic_aliases=["topic-b"]), "same body"),
        _pair(_rr(decision_topic="topic-b", status="active",
                  topic_aliases=["topic-a"]), "same body"),
    ]
    assert competing_claim_topics(results) == frozenset()


# ---------------------------------------------------------------------------
# restore_dropped — name change with 1.0-form committed file (bare keys)
# ---------------------------------------------------------------------------


def test_name_change_from_1_0_committed_bare_keys() -> None:
    """A 1.0-form committed file (bare 'name', bare 'sensitivity') works."""
    committed = {
        "name": "Old Name",
        "sensitivity": "restricted",
    }
    new_fm = {
        "x-memforge-name": "New Name",
        "x-memforge-status": "active",
    }
    result = restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    assert result["x-memforge-name"] == "New Name"
    # Should inherit sensitivity from committed's bare form.
    assert result.get("x-memforge-sensitivity") == "restricted"
    # New uid.
    assert "x-memforge-uid" in result


def test_name_change_inherits_access_from_1_0_committed() -> None:
    """Inherit access from committed's bare form."""
    committed = {
        "name": "Old Name",
        "access": "team:security",
    }
    new_fm = {
        "x-memforge-name": "New Name",
        "x-memforge-status": "active",
    }
    result = restore_dropped(new_fm, committed, write_date="2026-06-01", new_uid=_new_uid)
    assert result.get("x-memforge-access") == "team:security"