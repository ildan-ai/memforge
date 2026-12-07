"""Tests for the default sensitivity ceiling in memory-index-gen and the config helper.

Every test pins one defect:
- test_defaults_declare_both_ceilings: the index and recall ceilings must both default to internal.
- test_helper_returns_none_for_a_1x_folder_even_with_a_key: the helper must ignore the key on a 1.x folder.
- test_helper_defaults_to_internal_on_2_0_and_reads_the_key: the helper must default to internal and read the key on a 2.0 folder.
- test_helper_warns_and_uses_internal_on_a_bad_value: an unknown ceiling must warn on stderr and fall back to internal.
- test_2_0_output_drops_restricted_memory: a 2.0 folder must leave out memories above the ceiling, access labels aside.
- test_raised_index_ceiling_lists_the_memory: raising the ceiling to restricted must list the restricted memory again.
- test_lowered_index_ceiling_hides_internal_memories: a public ceiling must hide internal memories.
- test_1x_folder_ignores_a_configured_ceiling: a configured ceiling must have no effect on a 1.x folder.
- test_bad_index_ceiling_warns_and_applies_internal: a bad index ceiling must warn and behave as internal.
- test_one_form_memory_in_a_2_0_folder_is_judged_by_its_bare_label: a 1.0-form memory must fail closed on an unknown label.
- test_claims_block_shows_a_memory_above_the_ceiling_as_restricted_only: a competing-claims member above the ceiling must appear as uid plus restricted: true only.
"""

from __future__ import annotations

from pathlib import Path

from memforge import frontmatter
from memforge.cli import index_gen
from memforge.cli._config import DEFAULTS, default_sensitivity_ceiling
from tests._two_oh import MEMORIES, _build_1x, _build_2_0, _config, _write, make_pair


def _print(folder, capsys):
    """Run `process(folder, "print")`; return (rc: int, stdout: str, stderr: str)."""
    capsys.readouterr()
    rc = index_gen.process(folder, "print")
    out = capsys.readouterr()
    return rc, out.out, out.err


DELTA_LINE = "- [Delta](restricted_d.md): Delta restricted.\n"


def test_defaults_declare_both_ceilings() -> None:
    """Pins: the index and recall ceilings must both default to internal in DEFAULTS."""
    assert DEFAULTS["index"]["sensitivity_max"] == "internal"
    assert DEFAULTS["recall"]["sensitivity_max"] == "internal"


def test_helper_returns_none_for_a_1x_folder_even_with_a_key(tmp_path: Path) -> None:
    """Pins: the helper must return None for a 1.x folder even when the key is configured."""
    pair = make_pair(tmp_path)
    _config(pair.one, "index:\n  sensitivity_max: public\n")
    assert default_sensitivity_ceiling(pair.one, "index") is None


def test_helper_defaults_to_internal_on_2_0_and_reads_the_key(tmp_path: Path) -> None:
    """Pins: the helper must default to internal on 2.0 and read the configured key."""
    pair = make_pair(tmp_path)
    assert default_sensitivity_ceiling(pair.two, "index") == "internal"
    assert default_sensitivity_ceiling(pair.two, "recall") == "internal"
    _config(
        pair.two,
        'spec_version: "2.0.0"\nindex:\n  sensitivity_max: restricted\nrecall:\n  sensitivity_max: public\n',
    )
    assert default_sensitivity_ceiling(pair.two, "index") == "restricted"
    assert default_sensitivity_ceiling(pair.two, "recall") == "public"


def test_helper_warns_and_uses_internal_on_a_bad_value(tmp_path: Path, capsys) -> None:
    """Pins: an unknown ceiling value must write a stderr warning and fall back to internal."""
    pair = make_pair(tmp_path)
    _config(pair.two, 'spec_version: "2.0.0"\nindex:\n  sensitivity_max: secret\n')
    assert default_sensitivity_ceiling(pair.two, "index") == "internal"
    assert "sensitivity_max must be one of" in capsys.readouterr().err


def test_2_0_output_drops_restricted_memory(tmp_path: Path, capsys) -> None:
    """Pins: the 2.0 index must leave out a memory above the ceiling but keep access-labelled ones."""
    pair = make_pair(tmp_path)
    rc_one, out_one, _ = _print(pair.one, capsys)
    rc_two, out_two, _ = _print(pair.two, capsys)
    assert rc_one == 0
    assert rc_two == 0
    assert DELTA_LINE in out_one
    assert "Delta" not in out_two
    assert out_two == out_one.replace(DELTA_LINE, "")
    assert "[Epsilon](access_e.md)" in out_two


def test_raised_index_ceiling_lists_the_memory(tmp_path: Path, capsys) -> None:
    """Pins: raising the index ceiling to restricted must list the restricted memory again."""
    pair = make_pair(tmp_path)
    _config(pair.two, 'spec_version: "2.0.0"\nindex:\n  sensitivity_max: restricted\n')
    _, out_one, _ = _print(pair.one, capsys)
    _, out_two, _ = _print(pair.two, capsys)
    assert out_two == out_one


def test_lowered_index_ceiling_hides_internal_memories(tmp_path: Path, capsys) -> None:
    """Pins: a public index ceiling must hide internal memories from the 2.0 index."""
    pair = make_pair(tmp_path)
    _config(pair.two, 'spec_version: "2.0.0"\nindex:\n  sensitivity_max: public\n')
    _, out, _ = _print(pair.two, capsys)
    assert "[Alpha]" not in out
    assert "[Epsilon]" not in out


def test_1x_folder_ignores_a_configured_ceiling(tmp_path: Path, capsys) -> None:
    """Pins: a configured ceiling must not change the output of a 1.x folder."""
    pair = make_pair(tmp_path)
    _, out_before, _ = _print(pair.one, capsys)
    _config(pair.one, "index:\n  sensitivity_max: public\n")
    rc, out_after, _ = _print(pair.one, capsys)
    assert rc == 0
    assert DELTA_LINE in out_after
    assert out_after == out_before


def test_bad_index_ceiling_warns_and_applies_internal(tmp_path: Path, capsys) -> None:
    """Pins: a bad index ceiling must warn on stderr and apply internal, dropping the restricted memory."""
    pair = make_pair(tmp_path)
    _config(pair.two, 'spec_version: "2.0.0"\nindex:\n  sensitivity_max: secret\n')
    rc, out, err = _print(pair.two, capsys)
    assert rc == 0
    assert "sensitivity_max must be one of" in err
    assert "Delta" not in out


def test_one_form_memory_in_a_2_0_folder_is_judged_by_its_bare_label(
    tmp_path: Path, capsys
) -> None:
    """Pins: a 1.0-form memory in a 2.0 folder must be judged by its bare label and fail closed on an unknown one."""
    pair = make_pair(tmp_path)
    fm, body = MEMORIES["restricted_d.md"]

    _write(pair.two / "restricted_d.md", frontmatter.render(dict(fm), body))
    _, out, _ = _print(pair.two, capsys)
    assert "Delta" not in out

    bad_fm = dict(fm)
    bad_fm["sensitivity"] = "secret"
    _write(pair.two / "restricted_d.md", frontmatter.render(bad_fm, body))
    _, out, _ = _print(pair.two, capsys)
    assert "Delta" not in out


def test_claims_block_shows_a_memory_above_the_ceiling_as_restricted_only(
    tmp_path: Path, capsys
) -> None:
    """Pins: a competing-claims member above the ceiling must appear as `- uid: <uid>` plus `restricted: true` only."""
    claims = tmp_path / "claims"
    memories: dict[str, tuple[dict, str]] = {
        "claim_a.md": (
            {
                "name": "Claim A",
                "uid": "u-ca",
                "description": "Claim A claim.",
                "type": "feedback",
                "tier": "index",
                "status": "active",
                "owner": "alice",
                "created": "2026-01-01",
                "updated": "2026-02-01",
                "sensitivity": "internal",
                "tags": ["t"],
                "decision_topic": "pick",
            },
            "Claim A body.\n",
        ),
        "claim_b.md": (
            {
                "name": "Claim B",
                "uid": "u-cb",
                "description": "Claim B claim.",
                "type": "feedback",
                "tier": "index",
                "status": "active",
                "owner": "bob",
                "created": "2026-01-01",
                "updated": "2026-03-01",
                "sensitivity": "restricted",
                "tags": ["t"],
                "decision_topic": "pick",
            },
            "Claim B body.\n",
        ),
    }
    _build_2_0(claims, memories)

    _, out, _ = _print(claims, capsys)
    assert "[Claim A](claim_a.md)" in out
    assert "Claim B" not in out
    assert "bob" not in out
    lines = out.splitlines()
    uid_index = next(i for i, line in enumerate(lines) if line.strip() == "- uid: u-cb")
    assert lines[uid_index + 1].strip() == "restricted: true"

    _config(claims, 'spec_version: "2.0.0"\nindex:\n  sensitivity_max: restricted\n')
    _, out, _ = _print(claims, capsys)
    assert "[Claim B](claim_b.md)" in out
    assert "restricted: true" not in out


def test_1x_claims_block_lists_a_restricted_member_in_full(tmp_path: Path, capsys) -> None:
    """Pins: a 1.x folder has no ceiling, so a restricted decision-topic member keeps its owner and first line."""
    claims1x = tmp_path / "claims1x"
    memories: dict[str, tuple[dict, str]] = {
        "claim_a.md": (
            {
                "name": "Claim A",
                "uid": "u-ca",
                "description": "Claim A claim.",
                "type": "feedback",
                "tier": "index",
                "status": "active",
                "owner": "alice",
                "created": "2026-01-01",
                "updated": "2026-02-01",
                "sensitivity": "internal",
                "tags": ["t"],
                "decision_topic": "pick",
            },
            "Claim A body.\n",
        ),
        "claim_b.md": (
            {
                "name": "Claim B",
                "uid": "u-cb",
                "description": "Claim B claim.",
                "type": "feedback",
                "tier": "index",
                "status": "active",
                "owner": "bob",
                "created": "2026-01-01",
                "updated": "2026-03-01",
                "sensitivity": "restricted",
                "tags": ["t"],
                "decision_topic": "pick",
            },
            "Claim B body.\n",
        ),
    }
    _build_1x(claims1x, memories)

    _, out, _ = _print(claims1x, capsys)
    assert "[Claim B](claim_b.md)" in out
    assert "owner: bob" in out
    assert "restricted: true" not in out
