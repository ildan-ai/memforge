"""Label-change findings across unusual histories: merges, forged dates,
re-creations, and the limits of waivers and uncommitted work (SPEC.md
"Audit invariants")."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from memforge.cli._concurrency_audit import _Graveyard, _label_state
from memforge.export import export_okf
from tests.label_audit_support import (
    commit,
    git,
    init_repo,
    label_findings,
    seeded,
    store_of,
    write_mem,
)


def _waive(repo: Path, *shas: str, subject: str = "memforge: waiver") -> str:
    (store_of(repo) / ".memforge").mkdir(exist_ok=True)
    lines = "".join(f"  - {sha}\n" for sha in shas)
    (store_of(repo) / ".memforge" / "audit-waivers.yaml").write_text(
        "waived_commits:\n" + lines, encoding="utf-8", newline="\n"
    )
    return commit(repo, subject)


_LONG = "".join(
    f"Line {i} of a body that is long enough to be recognised after a re-creation.\n"
    for i in range(30)
)


def _commit_dated(repo: Path, message: str, date: str) -> str:
    git(repo, "add", "-A")
    env = {**os.environ, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", message],
        check=True,
        capture_output=True,
        env=env,
    )
    return git(repo, "rev-parse", "HEAD")


def test_a_merge_that_relabels_a_memory_from_its_second_parent_is_flagged(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "a.md", "mem-0", sens="public")
    commit(repo, "seed")
    git(repo, "checkout", "-q", "-b", "attacker")
    write_mem(repo, "x.md", "mem-5", sens="public")
    commit(repo, "attacker work")
    git(repo, "checkout", "-q", "main")
    write_mem(repo, "s2.md", "mem-2", sens="restricted", body=_LONG)
    commit(repo, "main adds restricted")
    git(repo, "checkout", "-q", "attacker")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "main")
    write_mem(repo, "s2.md", "mem-2", sens="public", body=_LONG)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "merge main, relabel")

    findings = label_findings(repo)

    assert any(
        "sensitivity lowering on memory/s2.md" in f and "merge main, relabel" in f
        for f in findings
    )
    out = tmp_path / "out"
    result = export_okf(store_of(repo), out)
    assert result.left_out.get("label_lowered") == 1
    assert not (out / "s2.md").exists()


def test_a_merge_that_relabels_a_memory_from_a_side_branch_is_flagged(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "a.md", "mem-0", sens="public")
    commit(repo, "seed")
    git(repo, "checkout", "-q", "-b", "side")
    write_mem(repo, "s3.md", "mem-3", sens="restricted", body=_LONG)
    commit(repo, "side adds restricted")
    git(repo, "checkout", "-q", "main")
    write_mem(repo, "y.md", "mem-6", sens="public")
    commit(repo, "main work")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    write_mem(repo, "s3.md", "mem-3", sens="public", body=_LONG)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "merge side, relabel")

    findings = label_findings(repo)

    assert any("sensitivity lowering on memory/s3.md" in f for f in findings)


def test_a_stale_branch_merged_after_a_waived_reclassification_is_not_flagged_again(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted")
    commit(repo, "seed")
    git(repo, "checkout", "-q", "-b", "side")
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "side work")
    git(repo, "checkout", "-q", "main")
    write_mem(repo, "m.md", "mem-1", sens="public")
    sha = commit(repo, "reclassify")

    before = label_findings(repo)
    assert len(before) == 1
    assert "reclassify" in before[0]

    _waive(repo, sha)
    git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")

    assert label_findings(repo) == []


def test_a_forged_old_committer_date_does_not_hide_a_lowering(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted")
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="public")
    _commit_dated(repo, "edit", "2020-01-01T00:00:00+0000")

    findings = label_findings(repo)

    assert any("sensitivity lowering on memory/m.md" in f for f in findings)
    out = tmp_path / "out"
    result = export_okf(store_of(repo), out)
    assert result.left_out == {"label_lowered": 1}
    assert result.included == 1


def test_a_re_created_memory_with_a_new_uid_and_path_in_one_commit_is_flagged(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body=_LONG)
    commit(repo, "seed")
    git(repo, "rm", "-q", "memory/m.md")
    write_mem(repo, "other.md", "mem-9", sens="public", two_oh=False, name="Other", body=_LONG)
    commit(repo, "replace")

    findings = label_findings(repo)

    assert any("sensitivity lowering on memory/other.md" in f for f in findings)


def test_a_re_created_memory_in_a_later_commit_is_flagged(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body=_LONG)
    commit(repo, "seed")
    git(repo, "rm", "-q", "memory/m.md")
    commit(repo, "drop")
    write_mem(repo, "other.md", "mem-9", sens="public", two_oh=False, name="Other", body=_LONG)
    commit(repo, "add back")

    findings = label_findings(repo)

    assert any("sensitivity lowering on memory/other.md" in f for f in findings)
    out = tmp_path / "out"
    result = export_okf(store_of(repo), out)
    assert result.left_out == {"label_lowered": 1}


def test_a_decoy_copy_does_not_hide_a_later_re_creation(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body=_LONG)
    commit(repo, "seed")
    git(repo, "rm", "-q", "memory/m.md")
    commit(repo, "drop")
    write_mem(repo, "decoy.md", "mem-8", sens="restricted", two_oh=False, name="Decoy", body=_LONG)
    commit(repo, "add a restricted copy")
    assert label_findings(repo) == []
    write_mem(repo, "other.md", "mem-9", sens="public", two_oh=False, name="Other", body=_LONG)
    commit(repo, "add a public copy")

    assert any("sensitivity lowering on memory/other.md" in f for f in label_findings(repo))


def test_an_unrelated_memory_added_when_another_is_deleted_is_not_flagged(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body=_LONG)
    commit(repo, "seed")
    git(repo, "rm", "-q", "memory/m.md")
    other = "".join(
        f"Other text number {i} about something else entirely.\n" for i in range(30)
    )
    write_mem(repo, "other.md", "mem-9", sens="public", two_oh=False, name="Other", body=other)
    commit(repo, "replace")

    assert label_findings(repo) == []


def test_a_re_created_memory_with_a_raised_label_is_not_flagged(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="public", body=_LONG)
    commit(repo, "seed")
    git(repo, "rm", "-q", "memory/m.md")
    write_mem(repo, "other.md", "mem-9", sens="restricted", two_oh=False, name="Other", body=_LONG)
    commit(repo, "replace")

    assert label_findings(repo) == []


def test_a_rewritten_body_is_a_new_memory(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body=_LONG)
    commit(repo, "seed")
    git(repo, "rm", "-q", "memory/m.md")
    write_mem(
        repo,
        "other.md",
        "mem-9",
        sens="public",
        two_oh=False,
        name="Other",
        body="Completely different content. " * 40,
    )
    commit(repo, "replace")

    assert label_findings(repo) == []


def test_a_waiver_in_the_same_commit_as_the_lowering_is_not_honored(
    tmp_path: Path,
) -> None:
    repo = seeded(tmp_path)
    write_mem(repo, "m.md", "mem-1", sens="public")
    (store_of(repo) / ".memforge").mkdir(exist_ok=True)
    (store_of(repo) / ".memforge" / "audit-waivers.yaml").write_text(
        "waived_commits:\n  - " + "0" * 40 + "\n",
        encoding="utf-8",
        newline="\n",
    )
    commit(repo, "memforge: waiver")

    findings = label_findings(repo)

    assert any("sensitivity lowering on memory/m.md" in f for f in findings)


def test_an_uncommitted_lowering_is_exported(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted")
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="public")

    result = export_okf(store_of(repo), tmp_path / "out")

    assert result.included == 2
    assert label_findings(repo) == []


def test_a_short_memory_re_created_in_one_commit_is_flagged(tmp_path: Path) -> None:
    body = "The restricted canary text that must not leave.\nA second line of the same short body.\n"
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body=body)
    commit(repo, "seed")
    git(repo, "rm", "-q", "memory/m.md")
    write_mem(repo, "other.md", "mem-9", sens="public", two_oh=False, name="Other", body=body)
    commit(repo, "replace")

    assert any(
        "sensitivity lowering on memory/other.md" in f for f in label_findings(repo)
    )


def test_a_merge_that_deletes_and_re_creates_a_memory_is_flagged(tmp_path: Path) -> None:
    body = "The restricted canary text that must not leave.\nA second line of the same short body.\n"
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body=body)
    commit(repo, "seed")
    git(repo, "checkout", "-q", "-b", "side")
    write_mem(repo, "x.md", "mem-5", sens="public")
    commit(repo, "side work")
    git(repo, "checkout", "-q", "main")
    write_mem(repo, "y.md", "mem-6", sens="public")
    commit(repo, "main work")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    git(repo, "rm", "-q", "memory/m.md")
    write_mem(repo, "other.md", "mem-9", sens="public", two_oh=False, name="Other", body=body)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "merge side, re-create")

    findings = label_findings(repo)

    assert any(
        "sensitivity lowering on memory/other.md" in f and "merge side, re-create" in f
        for f in findings
    )
    out = tmp_path / "out"
    result = export_okf(store_of(repo), out)
    assert not (out / "other.md").exists()
    assert result.left_out.get("label_lowered") == 1


def test_one_deletion_seen_twice_is_remembered_once() -> None:
    graveyard = _Graveyard()
    state = _label_state({"sensitivity": "restricted"})
    body = "A body that is long enough to be remembered by the graveyard."

    graveyard.add(body, state)
    graveyard.add(body, state)

    assert len(graveyard.entries) == 1


def test_a_repeated_deletion_moves_to_the_most_recent_position() -> None:
    graveyard = _Graveyard()
    state = _label_state({"sensitivity": "restricted"})
    first = "The first body that is long enough to be remembered by the graveyard."
    second = "The second body that is long enough to be remembered by the graveyard."

    graveyard.add(first, state)
    graveyard.add(second, state)
    graveyard.add(first, state)

    assert [body for body, _state in graveyard.entries] == [second, first]


def test_a_merge_that_keeps_one_parents_access_label_is_not_flagged(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="internal", access="team-a")
    commit(repo, "seed")
    git(repo, "checkout", "-q", "-b", "side")
    write_mem(repo, "m.md", "mem-1", sens="internal", access="team-c")
    commit(repo, "side relabels access")
    git(repo, "checkout", "-q", "main")
    write_mem(repo, "m.md", "mem-1", sens="internal", access="team-b")
    commit(repo, "main relabels access")
    git(repo, "merge", "-q", "--no-commit", "--no-ff", "-s", "ours", "side")
    write_mem(repo, "m.md", "mem-1", sens="internal", access="team-b")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "merge keeping main")

    findings = label_findings(repo)

    assert not any("merge keeping main" in f for f in findings)
    assert any("side relabels access" in f for f in findings)


def test_a_merge_that_undoes_another_parents_access_change_is_flagged(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="internal", access="team-a")
    commit(repo, "seed")
    git(repo, "checkout", "-q", "-b", "side")
    write_mem(repo, "m.md", "mem-1", sens="internal", access="team-b")
    commit(repo, "side relabels access")
    git(repo, "checkout", "-q", "main")
    write_mem(repo, "n.md", "mem-2", sens="public")
    commit(repo, "main unrelated work")
    git(repo, "merge", "-q", "--no-commit", "--no-ff", "-s", "ours", "side")
    git(repo, "commit", "-q", "-m", "merge keeping the old access label")

    findings = label_findings(repo)

    assert any(
        "access label change on memory/m.md" in f and "merge keeping the old access label" in f
        for f in findings
    )


def test_a_merge_that_undoes_an_access_change_beside_a_sensitivity_change_is_flagged(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="internal", access="team-a")
    commit(repo, "seed")
    git(repo, "checkout", "-q", "-b", "side")
    write_mem(repo, "m.md", "mem-1", sens="internal", access="team-b")
    commit(repo, "side relabels access")
    git(repo, "checkout", "-q", "main")
    write_mem(repo, "m.md", "mem-1", sens="restricted", access="team-a")
    commit(repo, "main raises sensitivity")
    git(repo, "merge", "-q", "--no-commit", "--no-ff", "-s", "ours", "side")
    git(repo, "commit", "-q", "-m", "merge keeping the old access label")

    findings = label_findings(repo)

    assert any(
        "access label change on memory/m.md" in f and "merge keeping the old access label" in f
        for f in findings
    )


def test_a_merge_that_undoes_an_access_change_beside_a_rename_is_flagged(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "old.md", "mem-1", sens="internal", access="team-a", body=_LONG)
    commit(repo, "seed")
    git(repo, "checkout", "-q", "-b", "side")
    write_mem(repo, "old.md", "mem-1", sens="internal", access="team-b", body=_LONG)
    commit(repo, "side relabels access")
    git(repo, "checkout", "-q", "main")
    git(repo, "mv", "memory/old.md", "memory/new.md")
    commit(repo, "main renames")
    git(repo, "merge", "-q", "--no-commit", "--no-ff", "-s", "ours", "side")
    git(repo, "commit", "-q", "-m", "merge keeping the old access label")

    findings = label_findings(repo)

    assert any(
        "access label change on memory/new.md" in f and "merge keeping the old access label" in f
        for f in findings
    )


def test_a_merge_that_keeps_a_renaming_parents_changed_access_label_is_not_flagged(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "old.md", "mem-1", sens="internal", access="team-a", body=_LONG)
    commit(repo, "seed")
    git(repo, "checkout", "-q", "-b", "side")
    write_mem(repo, "old.md", "mem-1", sens="internal", access="team-b", body=_LONG)
    commit(repo, "side relabels access")
    git(repo, "checkout", "-q", "main")
    git(repo, "mv", "memory/old.md", "memory/new.md")
    write_mem(repo, "new.md", "mem-1", sens="internal", access="team-c", body=_LONG)
    commit(repo, "main renames and relabels access")
    git(repo, "merge", "-q", "--no-commit", "--no-ff", "-s", "ours", "side")
    git(repo, "commit", "-q", "-m", "merge keeping main")

    findings = label_findings(repo)

    assert not any("merge keeping main" in f for f in findings)


def test_a_merge_of_two_different_renames_that_undoes_an_access_change_is_flagged(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "old.md", "mem-1", sens="internal", access="team-a", body=_LONG)
    commit(repo, "seed")
    git(repo, "checkout", "-q", "-b", "side")
    git(repo, "mv", "memory/old.md", "memory/side.md")
    write_mem(repo, "side.md", "mem-1", sens="internal", access="team-b", body=_LONG)
    commit(repo, "side renames and relabels access")
    git(repo, "checkout", "-q", "main")
    git(repo, "mv", "memory/old.md", "memory/new.md")
    commit(repo, "main renames")
    git(repo, "merge", "-q", "--no-commit", "--no-ff", "-s", "ours", "side")
    git(repo, "commit", "-q", "-m", "merge keeping the old access label")

    findings = label_findings(repo)

    assert any(
        "access label change on memory/new.md" in f and "merge keeping the old access label" in f
        for f in findings
    )


def _lowered_in_place(tmp_path: Path, *, sens: str = "public") -> tuple[Path, str]:
    """A restricted memory relabelled in place; the audit reports that commit."""
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body=_LONG)
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens=sens, body=_LONG)
    sha = commit(repo, "relabel")
    assert any("sensitivity lowering on memory/m.md" in f for f in label_findings(repo))
    return repo, sha


def test_a_lowered_memory_deleted_and_re_created_in_one_commit_is_flagged(
    tmp_path: Path,
) -> None:
    repo, _sha = _lowered_in_place(tmp_path)
    git(repo, "rm", "-q", "memory/m.md")
    write_mem(repo, "other.md", "mem-9", sens="public", two_oh=False, name="Other", body=_LONG)
    commit(repo, "replace")

    assert any("sensitivity lowering on memory/other.md" in f for f in label_findings(repo))
    result = export_okf(store_of(repo), tmp_path / "out")
    assert result.left_out == {"label_lowered": 1}


def test_a_lowered_memory_deleted_then_re_created_later_is_flagged(tmp_path: Path) -> None:
    repo, _sha = _lowered_in_place(tmp_path)
    git(repo, "rm", "-q", "memory/m.md")
    commit(repo, "drop")
    write_mem(repo, "other.md", "mem-9", sens="public", two_oh=False, name="Other", body=_LONG)
    commit(repo, "add back")

    assert any("sensitivity lowering on memory/other.md" in f for f in label_findings(repo))
    result = export_okf(store_of(repo), tmp_path / "out")
    assert result.left_out == {"label_lowered": 1}


def test_a_re_created_copy_is_judged_by_the_top_label_of_a_two_step_lowering(
    tmp_path: Path,
) -> None:
    repo, _sha = _lowered_in_place(tmp_path, sens="internal")
    write_mem(repo, "m.md", "mem-1", sens="public", body=_LONG)
    commit(repo, "relabel again")
    git(repo, "rm", "-q", "memory/m.md")
    commit(repo, "drop")
    write_mem(repo, "other.md", "mem-9", sens="internal", two_oh=False, name="Other", body=_LONG)
    commit(repo, "add back")

    assert any("sensitivity lowering on memory/other.md" in f for f in label_findings(repo))


def test_a_waived_lowering_is_the_label_a_re_created_copy_is_judged_by(tmp_path: Path) -> None:
    repo, sha = _lowered_in_place(tmp_path)
    _waive(repo, sha)
    git(repo, "rm", "-q", "memory/m.md")
    commit(repo, "drop")
    write_mem(repo, "other.md", "mem-9", sens="public", two_oh=False, name="Other", body=_LONG)
    commit(repo, "add back")

    assert label_findings(repo) == []


def test_a_re_created_copy_is_judged_by_an_access_label_the_memory_had_before(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="internal", access="team-a", body=_LONG)
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="internal", access="team-b", body=_LONG)
    commit(repo, "move to another team")
    git(repo, "rm", "-q", "memory/m.md")
    commit(repo, "drop")
    write_mem(
        repo, "other.md", "mem-9", sens="internal", access="team-b", two_oh=False,
        name="Other", body=_LONG,
    )
    commit(repo, "add back")

    assert any("access label change on memory/other.md" in f for f in label_findings(repo))


def test_the_graveyard_keeps_every_access_label_at_the_top_sensitivity() -> None:
    graveyard = _Graveyard()
    body = "A body that is long enough to be remembered by the graveyard."
    team_a = _label_state({"sensitivity": "restricted", "access": "team-a"})
    team_b = _label_state({"sensitivity": "restricted", "access": "team-b"})
    lower = _label_state({"sensitivity": "internal", "access": "team-c"})
    for state in (team_a, lower, team_b):
        graveyard.add(body, state)

    assert graveyard.take(body) == [team_a, team_b]
    assert graveyard.take("nothing alike") == []


def test_a_merge_that_deletes_and_re_creates_a_lowered_memory_is_flagged(
    tmp_path: Path,
) -> None:
    body = _LONG
    repo = init_repo(tmp_path / "repo")
    write_mem(repo, "m.md", "mem-1", sens="restricted", body=body)
    commit(repo, "seed")
    write_mem(repo, "m.md", "mem-1", sens="public", body=body)
    commit(repo, "relabel")
    git(repo, "checkout", "-q", "-b", "side")
    write_mem(repo, "x.md", "mem-5", sens="public")
    commit(repo, "side work")
    git(repo, "checkout", "-q", "main")
    write_mem(repo, "y.md", "mem-6", sens="public")
    commit(repo, "main work")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    git(repo, "rm", "-q", "memory/m.md")
    write_mem(repo, "other.md", "mem-9", sens="public", two_oh=False, name="Other", body=body)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "merge side, re-create")

    assert any(
        "sensitivity lowering on memory/other.md" in f and "merge side, re-create" in f
        for f in label_findings(repo)
    )
    out = tmp_path / "out"
    export_okf(store_of(repo), out)
    assert not (out / "other.md").exists()
