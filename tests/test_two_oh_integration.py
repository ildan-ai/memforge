"""End-to-end acceptance of the readers on a migrated store.

One 1.x store is committed to git, migrated with ``bundle_build.build``, and
every reader is run on both the 1.x original and the 2.0 build: audit,
concurrency audit, index generation, the link check, the DLP scan, recall,
query and the AGENTS.md generator. The 2.0 run must report only what the 1.x
run reports, with the differences the spec itself names: the default
``internal`` ceiling leaves restricted memories out of MEMORY.md and recall,
and a 2.0 audit adds one note counting them. The AGENTS.md generator applies
its own ``internal`` limit to both forms.

The shared fixture carries two intended integrity violations (a rollup README
that omits a sibling, and an orphan detail file). They are the expected
baseline, so "clean" here means exactly those two and nothing else.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

from memforge.bundle import render_canonical
from memforge.bundle_build import build
from memforge.bundle_migrate import to_2_0
from memforge.cli import (
    _concurrency_audit,
    agents_md_gen,
    dlp_scan,
    index_gen,
    link_rewriter,
    query,
)
from memforge.cli import recall as recall_cli
from memforge.cli.audit import audit_target
from tests._two_oh import MEMORIES, _build_1x

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="needs git for the migration build",
)

GIT = shutil.which("git") or "git"

# The one violation every shared-fixture audit reports. detail_c.md is a top-level
# tier: detail file, which needs no pointer.
EXPECTED_INTEGRITY = [
    "Rollup README incomplete: topic/README.md has no pointer to 1 file(s): inner_h.md",
]

# The restricted memory (uid u-d, restricted_d.md) sits above the default ceiling.
RESTRICTED_UID = "u-d"
RESTRICTED_LINE = "- [Delta](restricted_d.md): Delta restricted.\n"
CEILING_NOTE = (
    "MEMORY.md leaves out 1 tier: index file(s): 1 above the index ceiling "
    "'internal', 0 with an access_label_conflict"
)

RECALL_QUERIES = [
    "alpha",
    "beta",
    "gamma",
    "delta",
    "epsilon",
    "eta",
    "topic",
    "zeta",
    "restricted",
    "decision detail",
]

QUERY_FILTERS: list[list[str]] = [
    [],
    ["--status", "active"],
    ["--status", "superseded"],
    ["--pinned"],
    ["--tier", "detail"],
    ["--owner", "team"],
    ["--type", "feedback"],
]

AGENTS_FLAGS: list[list[str]] = [[], ["--inline-above-public"]]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [GIT, "-C", str(repo), *args],
        check=True,
        capture_output=True,
        timeout=60,
    )


def _capture(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[Any, str, str]:
    """Call ``fn``; return (its result, captured stdout, captured stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        result = fn(*args, **kwargs)
    return result, out.getvalue(), err.getvalue()


def _normalize(text: str, folder: Path) -> str:
    """Replace the folder's location so 1.x and 2.0 output compare equal."""
    for variant in {str(folder), os.path.realpath(folder)}:
        text = text.replace(variant, "<root>")
    return text


def _run_readers(
    folder: Path, scratch: Path, mp: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Run every reader on ``folder`` and return their results by reader name."""
    runs: dict[str, Any] = {}

    audited, _, _ = _capture(
        audit_target,
        folder,
        stale_days=9999,
        fix=False,
        add_defaults=False,
        json_out=True,
    )
    runs["audit"] = audited[1]

    blockers, majors, warns = _concurrency_audit.run_concurrency_audit(folder)
    runs["concurrency"] = (list(blockers), list(majors), list(warns))

    rc, out, err = _capture(index_gen.process, folder, "check")
    runs["index_check"] = (rc, _normalize(out, folder), err)
    runs["memory_md"] = (folder / "MEMORY.md").read_text(encoding="utf-8")

    idx = link_rewriter.index_folder(folder)
    rc, out, _ = _capture(link_rewriter.cmd_check, idx)
    runs["links"] = (rc, _normalize(out, folder))

    mp.setenv("MEMFORGE_MEMORY_PATH", str(folder))
    mp.setattr(sys, "argv", ["memory-dlp-scan", "--memory-folders", "--strict-major"])
    rc, out, err = _capture(dlp_scan.main)
    runs["dlp"] = (rc, _normalize(out, folder), err)
    runs["dlp_files"] = sorted(
        Path(path).relative_to(root).as_posix()
        for path, root in dlp_scan.memory_folder_files()
    )

    recalls: dict[tuple[str, str], list[tuple]] = {}
    for q in RECALL_QUERIES:
        for label, flags in (("default", []), ("internal", ["--sensitivity-max", "internal"])):
            rc, out, err = _capture(
                recall_cli.main,
                ["--path", str(folder), "--rebuild", "--format", "json", *flags, q],
            )
            assert rc == 0, (q, label, err)
            hits = json.loads(out) if out.strip() else []
            recalls[(q, label)] = [
                (h["uid"], h["name"], h["path"], h["score"]) for h in hits
            ]
    runs["recall"] = recalls

    queries: dict[tuple[str, ...], str] = {}
    for extra in QUERY_FILTERS:
        mp.setattr(sys, "argv", ["memory-query", "--path", str(folder), *extra])
        rc, out, err = _capture(query.main)
        assert rc == 0, (extra, err)
        queries[tuple(extra)] = out
    runs["query"] = queries

    agents: dict[tuple[str, ...], str] = {}
    for flags in AGENTS_FLAGS:
        cwd = scratch / ("cwd" + str(len(agents)))
        cwd.mkdir()
        mp.setattr(sys, "argv", ["agents-md-gen", "--cwd", str(cwd), "--dry-run", *flags])
        rc, out, err = _capture(agents_md_gen.main)
        assert rc == 0, (flags, err)
        out = re.sub(r"^Generated: .*?\. Max", "Generated: <stamp>. Max", out, flags=re.M)
        agents[tuple(flags)] = _normalize(out, folder)
    runs["agents"] = agents
    return runs


@pytest.fixture(scope="module")
def migrated(tmp_path_factory: pytest.TempPathFactory):
    """Run every reader on a 1.x store and on its 2.0 build.

    Returns ``(one, two, regenerated)``: the result dicts for the 1.x store and
    the 2.0 build, and the output of the index regeneration run on the build
    (``(rc, stdout, stderr)``).
    """
    root = tmp_path_factory.mktemp("rint")
    home = root / "home"
    home.mkdir()
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(home))
        mp.setenv("USERPROFILE", str(home))
        mp.setenv("GIT_CONFIG_NOSYSTEM", "1")
        mp.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
        mp.delenv("MEMFORGE_MEMORY_PATH", raising=False)

        repo = root / "repo"
        store = repo / "mem"
        repo.mkdir()
        _build_1x(store, MEMORIES)
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "commit.gpgsign", "false")
        rc, _, err = _capture(index_gen.process, store, "write")
        assert rc == 0, err
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "seed the store")

        scratch_one = root / "scratch_one"
        scratch_one.mkdir()
        one = _run_readers(store, scratch_one, mp)

        with build(store) as built:
            # The build leaves MEMORY.md as the 1.x run wrote it; the next
            # index run applies the 2.0 ceiling to it.
            regenerated = _capture(index_gen.process, built.folder, "write")
            scratch_two = root / "scratch_two"
            scratch_two.mkdir()
            two = _run_readers(built.folder, scratch_two, mp)
            two["built_files"] = sorted(
                p.relative_to(built.folder).as_posix()
                for p in built.folder.rglob("*")
                if p.is_file()
            )
            snapshot = root / "dlp_probe"
            shutil.copytree(
                built.folder,
                snapshot,
                ignore=shutil.ignore_patterns(".git"),
            )
            two["probe_folder"] = snapshot
    return one, two, regenerated


def test_the_build_is_a_2_0_store(migrated) -> None:
    _, two, regenerated = migrated
    assert regenerated[0] == 0
    assert ".archive/old_f.md" in two["built_files"]
    assert "archive/old_f.md" not in two["built_files"]
    assert "index.md" in two["built_files"]


def _integrity(blob: dict) -> list[str]:
    # The commit-history findings belong to the concurrency audit and are
    # compared on their own below.
    return [v for v in blob["violations"] if not v.startswith("[v0.4")]


def test_audit_reports_only_the_baseline_violations(migrated) -> None:
    one, two, _ = migrated
    assert _integrity(one["audit"]) == EXPECTED_INTEGRITY
    assert _integrity(two["audit"]) == EXPECTED_INTEGRITY


def test_audit_matches_the_1x_run_apart_from_the_ceiling_note(migrated) -> None:
    one, two, _ = migrated
    assert CEILING_NOTE in two["audit"]["health"]
    two_health = [h for h in two["audit"]["health"] if h != CEILING_NOTE]
    assert two_health == one["audit"]["health"]
    for key in ("file_count", "types", "stale", "orphan_files", "orphan_pointers"):
        assert two["audit"][key] == one["audit"][key], key


def test_concurrency_audit_matches_the_1x_run(migrated) -> None:
    # The seed commit writes a supersession without a resolve prefix, so both
    # runs carry the same history findings; the 2.0 build must add none.
    one, two, _ = migrated
    assert one["concurrency"][0], "the fixture history should carry findings"
    assert any("decision_b.md" in message for _, message in one["concurrency"][0])
    assert two["concurrency"] == one["concurrency"]
    one_audit = [v for v in one["audit"]["violations"] if v.startswith("[v0.4")]
    two_audit = [v for v in two["audit"]["violations"] if v.startswith("[v0.4")]
    assert two_audit == one_audit


def test_index_check_is_clean_on_both(migrated) -> None:
    one, two, _ = migrated
    assert one["index_check"][0] == 0
    assert two["index_check"][0] == 0
    assert two["index_check"][2] == ""
    assert one["index_check"][1].startswith("OK ")
    assert two["index_check"][1].startswith("OK ")


def test_2_0_index_equals_1x_index_without_the_restricted_memory(migrated) -> None:
    one, two, _ = migrated
    assert RESTRICTED_LINE in one["memory_md"]
    assert RESTRICTED_LINE not in two["memory_md"]
    assert two["memory_md"] == one["memory_md"].replace(RESTRICTED_LINE, "")


def test_link_check_is_clean_and_equal(migrated) -> None:
    one, two, _ = migrated
    assert one["links"][0] == 0
    assert "Files indexed: 7" in one["links"][1]
    assert two["links"] == one["links"]


def test_dlp_is_clean_on_both(migrated) -> None:
    one, two, _ = migrated
    assert one["dlp"][0] == 0
    assert two["dlp"][0] == 0
    assert "DLP: clean (0 findings)" in one["dlp"][1]
    assert two["dlp"][1] == one["dlp"][1]


def test_dlp_scans_every_live_memory_and_the_archive(migrated) -> None:
    one, two, _ = migrated
    live = [p for p in one["dlp_files"] if not p.startswith("archive/")]
    assert live, "the 1.x scan found no memory files"
    assert any(p.startswith("archive/") for p in one["dlp_files"])
    assert any(p.startswith(".archive/") for p in two["dlp_files"])
    assert set(live) <= set(two["dlp_files"])


def test_dlp_still_flags_a_mislabelled_secret_in_the_build(
    migrated, monkeypatch
) -> None:
    _, two, _ = migrated
    probe_folder: Path = two["probe_folder"]
    # Assembled at run time so no secret-shaped literal sits in this file.
    arn = "arn:aws:iam::" + "123456789012" + ":role/example"
    fm = to_2_0(
        {
            "name": "Probe",
            "uid": "u-probe",
            "description": "Probe.",
            "type": "feedback",
            "tier": "index",
            "status": "active",
            "sensitivity": "public",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
        },
        superseded_by_path=None,
        competing_claim=False,
    )
    (probe_folder / "probe.md").write_text(
        render_canonical(fm, "Role " + arn + "\n"), encoding="utf-8", newline="\n"
    )
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(probe_folder))
    monkeypatch.setattr(sys, "argv", ["memory-dlp-scan", "--memory-folders", "--strict"])
    rc, out, _ = _capture(dlp_scan.main)
    assert rc == 1
    assert "sensitivity_label_mismatch" in out


@pytest.mark.parametrize("q", RECALL_QUERIES)
def test_recall_under_the_same_ceiling_is_equal(migrated, q: str) -> None:
    one, two, _ = migrated
    assert two["recall"][(q, "default")] == one["recall"][(q, "internal")]
    assert two["recall"][(q, "internal")] == one["recall"][(q, "internal")]


def test_recall_default_ceiling_drops_the_restricted_memory_by_design(migrated) -> None:
    one, two, _ = migrated
    one_delta = one["recall"][("delta", "default")]
    assert [h[0] for h in one_delta] == [RESTRICTED_UID]
    assert two["recall"][("delta", "default")] == []
    for q in RECALL_QUERIES:
        kept = [h for h in one["recall"][(q, "default")] if h[0] != RESTRICTED_UID]
        assert two["recall"][(q, "default")] == kept, q


def test_recall_finds_live_memories_and_not_the_archive(migrated) -> None:
    _, two, _ = migrated
    assert [h[0] for h in two["recall"][("gamma", "default")]] == ["u-c"]
    assert two["recall"][("zeta", "default")] == []


@pytest.mark.parametrize("extra", [tuple(f) for f in QUERY_FILTERS])
def test_query_output_is_equal(migrated, extra: tuple[str, ...]) -> None:
    one, two, _ = migrated
    assert "\n- [" in one["query"][extra], extra
    assert two["query"][extra] == one["query"][extra]


def test_query_filters_narrow_the_results(migrated) -> None:
    one, two, _ = migrated
    for run in (one, two):
        pinned = run["query"][("--pinned",)]
        assert "[Alpha](decision_a.md)" in pinned
        assert "[Beta](decision_b.md)" not in pinned
        superseded = run["query"][("--status", "superseded")]
        assert "[Beta](decision_b.md)" in superseded
        assert "[Alpha](decision_a.md)" not in superseded


@pytest.mark.parametrize("flags", [tuple(f) for f in AGENTS_FLAGS])
def test_agents_md_output_is_equal(migrated, flags: tuple[str, ...]) -> None:
    one, two, _ = migrated
    assert two["agents"][flags] == one["agents"][flags]
    assert "Delta" not in two["agents"][flags]
    assert "Beta" in two["agents"][flags]
    assert "Epsilon" in two["agents"][flags]
    assert "## Source" in two["agents"][flags]
