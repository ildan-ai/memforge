"""Tests for the v0.7.0 audit-waiver mechanism (R2): the
.memforge/audit-waivers.yaml allowlist that suppresses immutable migration-era
Tier 2 commit-log findings while REPORTING that a waiver was applied."""

from __future__ import annotations

import subprocess
from pathlib import Path

from memforge.cli._concurrency_audit import (
    WaiverSet,
    _is_waived,
    _load_waivers,
    run_concurrency_audit,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )


def _write_waivers(memory: Path, body: str) -> None:
    """Write and commit the waiver file: only the version at HEAD is honored."""
    if subprocess.run(["git", "-C", str(memory), "rev-parse"], capture_output=True).returncode:
        _git(memory, "init", "-q")
        _git(memory, "config", "user.email", "test@example.com")
        _git(memory, "config", "user.name", "Test")
        _git(memory, "config", "commit.gpgsign", "false")
    (memory / ".memforge").mkdir(parents=True, exist_ok=True)
    (memory / ".memforge" / "audit-waivers.yaml").write_text(body, encoding="utf-8")
    _git(memory, "add", ".memforge/audit-waivers.yaml")
    _git(memory, "commit", "-q", "--allow-empty", "-m", "memforge: waiver")


# ---------- _load_waivers ----------


def test_load_missing_is_empty(tmp_path: Path):
    assert _load_waivers(tmp_path) == WaiverSet(frozenset())


def test_load_malformed_is_empty(tmp_path: Path):
    _write_waivers(tmp_path, "this: is: not: valid:\n  - [\n")
    assert _load_waivers(tmp_path) == WaiverSet(frozenset())


def test_load_non_mapping_is_empty(tmp_path: Path):
    _write_waivers(tmp_path, "- just\n- a\n- list\n")
    assert _load_waivers(tmp_path) == WaiverSet(frozenset())


def test_load_parses_commits_and_baseline(tmp_path: Path):
    full = "ABCDEF0123456789abcdef0123456789ABCDEF01"
    _write_waivers(tmp_path,
                   "waived_commits:\n  - de61c940\n  - 958cdcdb\n"
                   f'waived_through: "{full}"\n')
    w = _load_waivers(tmp_path)
    assert w.commits == frozenset({"de61c940", "958cdcdb"})
    assert w.through == full.lower()
    assert w.notes == ()


def test_load_short_token_guarded(tmp_path: Path):
    # entries < 7 chars are ignored so a stray token cannot waive by prefix-match
    _write_waivers(tmp_path, "waived_commits: ['abc', 'de61c940']\n")
    assert _load_waivers(tmp_path).commits == frozenset({"de61c940"})


# --- regressions: panel MAJOR findings (gemini-pro threat-model, 2026-06-28) ---


def test_load_scalar_waived_commits_fail_closed(tmp_path: Path):
    # MAJOR-1: a scalar (non-list) waived_commits must NOT raise TypeError; it
    # fails closed to an empty commit set.
    _write_waivers(tmp_path, "waived_commits: 1234567\n")
    assert _load_waivers(tmp_path).commits == frozenset()


def test_load_string_waived_commits_not_iterated_per_char(tmp_path: Path):
    # A bare string (not a list) must not be iterated character-by-character.
    _write_waivers(tmp_path, "waived_commits: de61c940\n")
    assert _load_waivers(tmp_path).commits == frozenset()


def test_load_baseline_must_be_a_quoted_full_commit_id(tmp_path: Path):
    # A short id would match by prefix, an unquoted all-digit id is a number
    # and loses its leading zeros, and anything else is no commit.
    full = "0123456789abcdef0123456789abcdef01234567"
    for bad in ('"de61c940"', "true", "1" * 40, f'"{full}0"', '""', "[1, 2]"):
        _write_waivers(tmp_path, f"waived_through: {bad}\n")
        loaded = _load_waivers(tmp_path)
        assert loaded.through is None, bad
        assert len(loaded.notes) == 1 and "waives nothing" in loaded.notes[0], bad
    _write_waivers(tmp_path, f'waived_through: "{full}"\n')
    assert _load_waivers(tmp_path).through == full
    sha256 = full + "89abcdef0123456789abcdef"
    _write_waivers(tmp_path, f'waived_through: "{sha256}"\n')
    assert _load_waivers(tmp_path).through == sha256


def test_load_retired_date_cutoff_waives_nothing_and_says_so(tmp_path: Path):
    # The cutoff trusted a commit date, which whoever pushes sets.
    for value in ("true", "1", "not-a-date", "2026-01-01", "'2026-01-01'"):
        _write_waivers(tmp_path, f"superseded_transition_waived_before: {value}\n")
        loaded = _load_waivers(tmp_path)
        assert loaded.commits == frozenset() and loaded.through is None, value
        assert len(loaded.notes) == 1 and "no longer honored" in loaded.notes[0], value
        assert "waived_through" in loaded.notes[0], value


def test_retired_date_cutoff_does_not_waive_a_real_transition(tmp_path: Path):
    memory, _sha = _seed_superseded_transition(tmp_path)
    _write_waivers(memory, "superseded_transition_waived_before: 2999-01-01\n")
    blockers, _, warns = run_concurrency_audit(memory)
    assert any("transition" in m or "superseded_by write" in m for _, m in blockers)
    assert any("superseded_transition_waived_before" in m for _, m in warns)


# ---------- _is_waived ----------


def test_is_waived_explicit_short_prefix():
    w = WaiverSet(frozenset({"de61c940"}))
    assert _is_waived("de61c9401122deadbeef", w)


def test_is_waived_non_match():
    w = WaiverSet(frozenset({"de61c940"}))
    assert not _is_waived("ffffffffdead", w)


def test_is_waived_ignores_the_baseline():
    # The baseline needs the history to say which commits are its ancestors,
    # so the audit applies it itself; the set alone waives nothing by it.
    w = WaiverSet(frozenset(), "a" * 40)
    assert not _is_waived("a" * 40, w)


# ---------- integration against a real git repo ----------


def _seed_superseded_transition(tmp_path: Path) -> tuple[Path, str]:
    """Build a repo whose HEAD has a status->superseded transition in a commit
    LACKING a memforge: prefix. Returns (memory_root, evil_commit_sha)."""
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    memory = tmp_path / "memory"
    memory.mkdir()
    p = memory / "loser.md"
    p.write_text(
        "---\nname: loser\ndescription: loser fixture\ntype: feedback\n"
        "uid: mem-loser\nstatus: active\ndecision_topic: t1\n---\n\nBody.\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    p.write_text(
        p.read_text(encoding="utf-8").replace("status: active", "status: superseded")
        + "superseded_by: [mem-fake]\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "evil: bypass resolve")
    sha = _git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    return memory, sha


def test_waiver_suppresses_blocker_and_reports(tmp_path: Path):
    memory, sha = _seed_superseded_transition(tmp_path)

    # No waiver yet: the Tier 2 BLOCKER fires.
    blockers, _, warns = run_concurrency_audit(memory)
    assert any("transition" in m or "superseded_by write" in m for _, m in blockers)

    # Add a waiver for the evil commit (short SHA).
    _write_waivers(memory, f"waived_commits:\n  - {sha[:8]}\n")
    blockers2, _, warns2 = run_concurrency_audit(memory)

    # BLOCKER gone, and a visible "waived" WARN now reports it.
    assert not any("transition" in m or "superseded_by write" in m for _, m in blockers2)
    assert any("waived" in m for _, m in warns2)
    assert any(sha[:8] in m for _, m in warns2)


def test_waiver_fail_closed_unrelated_sha_does_not_suppress(tmp_path: Path):
    memory, _sha = _seed_superseded_transition(tmp_path)
    _write_waivers(memory, "waived_commits:\n  - 0000000deadbeef\n")
    blockers, _, _ = run_concurrency_audit(memory)
    # Unrelated waiver entry: the real BLOCKER still fires.
    assert any("transition" in m or "superseded_by write" in m for _, m in blockers)
