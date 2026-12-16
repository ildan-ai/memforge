"""Tests for how memforge-detect runs and consumes its child interpreters.

Lint, dedup and cluster-suggest run as child interpreters. These tests pin
down the real child output shapes, and the queue rule that a child which
fails, times out or emits unparseable output means "not checked": an open
item in that category must stay open instead of being resolved away.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from memforge.cli import cluster_suggest
from memforge.cli import detect


# ---------- helpers ----------

def _memory(
    folder: Path,
    name: str,
    description: str = "A distinctive rule about widgets",
    tags=None,
) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    fm_lines = [
        "---",
        f"name: {Path(name).stem}",
        f"description: {description}",
        "type: feedback",
        "sensitivity: internal",
    ]
    if tags is not None:
        fm_lines.append("tags:")
        for tag in tags:
            fm_lines.append(f"  - {tag}")
    fm_lines.extend(["---", ""])
    (folder / name).write_text(
        "\n".join(fm_lines)
        + "Body.\n**Why:** test.\n**How to apply:** always.\n",
        encoding="utf-8",
    )


def _index(folder: Path) -> None:
    lines = []
    for md in sorted(folder.glob("*.md")):
        if md.name == "MEMORY.md":
            continue
        name = ""
        desc = ""
        for line in md.read_text(encoding="utf-8").splitlines():
            if line.startswith("name: "):
                name = line[len("name: "):].strip()
            elif line.startswith("description: "):
                desc = line[len("description: "):].strip()
        lines.append(f"- [{name}]({md.name}) : {desc}")
    (folder / "MEMORY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _seed_queue(path: Path, items: list[dict]) -> None:
    path.write_text(json.dumps(items), encoding="utf-8")


def _run(argv_extra: list[str], tmp_path: Path) -> list[dict]:
    store = tmp_path / "store"
    queue = tmp_path / "queue.json"
    detect.main([
        "--path", str(store),
        "--no-lessons",
        "--queue", str(queue),
    ] + list(argv_extra))
    return json.loads(queue.read_text(encoding="utf-8"))


def _item(queue: list[dict], item_id: str) -> dict:
    matches = [m for m in queue if m.get("id") == item_id]
    assert len(matches) == 1, f"expected exactly one item {item_id}, got {matches}"
    return matches[0]


def _stub_lint_failure(monkeypatch, returncode: int, stdout: str) -> None:
    real = detect._run_module

    def fake(module, args, timeout):
        if module == "memforge.cli.lint":
            return subprocess.CompletedProcess(
                args=[], returncode=returncode, stdout=stdout, stderr="boom"
            )
        return real(module, args, timeout)

    monkeypatch.setattr(detect, "_run_module", fake)


# ---------- real child output shapes ----------

def test_recall_weakness_findings_come_from_real_lint(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_a.md", description="Notes")
    _index(store)

    findings = detect._collect_recall_weakness_findings([store])

    assert len(findings) == 1, findings
    assert findings[0]["category"] == "recall-weakness"
    assert findings[0]["file"] == "feedback_a.md"
    assert findings[0]["recall_score"] == 1


def test_cluster_suggest_json_option_prints_list(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture
) -> None:
    store = tmp_path / "store"
    names = [f"project_alpha_{word}.md" for word in ("one", "two", "three", "four", "five")]
    for name in names:
        _memory(store, name, tags=["topic:alpha"])
    _index(store)

    monkeypatch.setattr(
        sys,
        "argv",
        ["memory-cluster-suggest", "--path", str(store), "--json"],
    )
    cluster_suggest.main()

    data = json.loads(capsys.readouterr().out)
    assert isinstance(data, list)
    assert len(data) == 1, data
    assert sorted(data[0]["members"]) == sorted(names)
    assert data[0]["folder"] == str(store.resolve())


def test_cluster_findings_come_from_real_child(tmp_path: Path) -> None:
    store = tmp_path / "store"
    names = [f"project_alpha_{word}.md" for word in ("one", "two", "three", "four", "five")]
    for name in names:
        _memory(store, name, tags=["topic:alpha"])
    _index(store)

    findings = detect._collect_cluster_findings([store])

    assert len(findings) == 1, findings
    assert findings[0]["category"] == "convention-drift"
    assert sorted(findings[0]["members"]) == sorted(names)


# ---------- a failed or silent child means "not checked" ----------

def test_failed_lint_child_keeps_open_recall_weakness_item(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    queue = tmp_path / "queue.json"
    _seed_queue(queue, [
        {"id": "keep1", "category": "recall-weakness", "status": "open", "detail": "x"},
    ])
    _stub_lint_failure(monkeypatch, returncode=1, stdout="")

    items = _run([], tmp_path)

    assert _item(items, "keep1")["status"] == "open"
    assert "lint" in capsys.readouterr().err


def test_failed_cluster_child_keeps_open_convention_drift_item(
    tmp_path: Path, monkeypatch
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    queue = tmp_path / "queue.json"
    _seed_queue(queue, [
        {"id": "keep2", "category": "convention-drift", "status": "open", "detail": "x"},
    ])
    real = detect._run_module

    def fake(module, args, timeout):
        if module == "memforge.cli.cluster_suggest":
            return subprocess.CompletedProcess(
                args=[], returncode=2, stdout="", stderr="boom"
            )
        return real(module, args, timeout)

    monkeypatch.setattr(detect, "_run_module", fake)

    items = _run([], tmp_path)

    assert _item(items, "keep2")["status"] == "open"


def test_unparseable_lint_output_keeps_open_item(
    tmp_path: Path, monkeypatch
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    queue = tmp_path / "queue.json"
    _seed_queue(queue, [
        {"id": "keep3", "category": "recall-weakness", "status": "open", "detail": "x"},
    ])
    _stub_lint_failure(monkeypatch, returncode=0, stdout="not json at all")

    items = _run([], tmp_path)

    assert _item(items, "keep3")["status"] == "open"


def test_real_failing_dedup_child_keeps_open_item(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MEMFORGE_LOCAL_DISPATCHERS", "true")
    store = tmp_path / "store"
    _memory(store, "feedback_one.md", description="A rule about database retries")
    _memory(store, "feedback_two.md", description="A rule about keyboard shortcuts")
    _memory(store, "feedback_three.md", description="A rule about release checklists")
    _index(store)
    queue = tmp_path / "queue.json"
    _seed_queue(queue, [
        {"id": "keep4", "category": "duplicates", "status": "open", "detail": "x"},
    ])

    # No stubbing: the real dedup child runs with a dispatcher that prints
    # nothing, which the child reports as a failure.
    items = _run(["--dispatcher", "true"], tmp_path)

    assert _item(items, "keep4")["status"] == "open"
    assert not any(
        m["id"] == "keep4" and m["status"] == "resolved" for m in items
    )


def test_timeout_keeps_open_item(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    queue = tmp_path / "queue.json"
    _seed_queue(queue, [
        {"id": "keep5", "category": "recall-weakness", "status": "open", "detail": "x"},
    ])
    real = detect._run_module

    def fake(module, args, timeout):
        if module == "memforge.cli.lint":
            raise subprocess.TimeoutExpired(cmd="x", timeout=1)
        return real(module, args, timeout)

    monkeypatch.setattr(detect, "_run_module", fake)

    items = _run([], tmp_path)

    assert _item(items, "keep5")["status"] == "open"


# ---------- config discovery ----------

def test_audit_uses_the_store_own_config(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "store"
    config_dir = store / ("." + "memforge")
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text(
        "audit:\n  default_export_tier: public\n", encoding="utf-8"
    )
    _memory(store, "feedback_secret.md")
    _index(store)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    items = _run([], tmp_path)

    assert any(
        m.get("category") == "integrity" and "exceeds export tier" in m.get("detail", "")
        for m in items
    ), items


def test_working_folder_config_does_not_apply_to_other_store(
    tmp_path: Path, monkeypatch
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_secret.md")
    _index(store)
    elsewhere = tmp_path / "elsewhere"
    config_dir = elsewhere / ("." + "memforge")
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text(
        "audit:\n  default_export_tier: public\n", encoding="utf-8"
    )
    monkeypatch.chdir(elsewhere)

    items = _run([], tmp_path)

    assert not any(
        "exceeds export tier" in m.get("detail", "") for m in items
    ), items


# ---------- run exit status and summaries ----------

def test_failed_child_makes_detect_exit_nonzero_and_say_so(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    _stub_lint_failure(monkeypatch, returncode=1, stdout="")

    rc = detect.main([
        "--path", str(store),
        "--no-lessons",
        "--queue", str(tmp_path / "queue.json"),
    ])

    assert rc == 1
    assert "not checked this run: recall-weakness" in capsys.readouterr().err


def test_summary_names_the_categories_not_checked(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    _stub_lint_failure(monkeypatch, returncode=1, stdout="")

    rc = detect.main([
        "--path", str(store),
        "--no-lessons",
        "--queue", str(tmp_path / "queue.json"),
        "--summary",
    ])

    assert rc == 1
    assert "Not checked: recall-weakness." in capsys.readouterr().out


def test_failed_audit_keeps_open_integrity_item(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    _seed_queue(tmp_path / "queue.json", [
        {"id": "keep6", "category": "integrity", "status": "open", "detail": "x"},
    ])

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(detect, "audit_target", boom)

    items = _run([], tmp_path)

    assert _item(items, "keep6")["status"] == "open"


# ---------- an unreadable folder means "not checked" ----------

# A child which could not read the folder looked at nothing, so an empty result must not close open items.
@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="mode 000 does not stop Windows or the superuser from reading a folder")
def test_unreadable_folder_leaves_cluster_category_unchecked(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_a.md", description="Notes")
    _index(store)
    os.chmod(store, 0)
    try:
        unchecked: set[str] = set()
        findings = detect._collect_cluster_findings([store], unchecked)
    finally:
        os.chmod(store, 0o755)

    assert findings == []
    assert unchecked == {"convention-drift"}


# A child which could not read the folder looked at nothing, so an empty result must not close open items.
@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="mode 000 does not stop Windows or the superuser from reading a folder")
def test_unreadable_folder_leaves_recall_weakness_unchecked(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_a.md", description="Notes")
    _index(store)
    os.chmod(store, 0)
    try:
        unchecked: set[str] = set()
        findings = detect._collect_recall_weakness_findings([store], unchecked)
    finally:
        os.chmod(store, 0o755)

    assert findings == []
    assert unchecked == {"recall-weakness"}


# ---------- a missing folder means "not checked" for its own items ----------

def test_missing_path_keeps_its_own_open_items_and_names_it(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    healthy_folder = str(store.resolve())
    missing = tmp_path / "gone"
    queue = tmp_path / "queue.json"
    _seed_queue(queue, [
        {"id": "gone1", "category": "recall-weakness", "status": "open",
         "detail": "x", "folder": str(missing.resolve())},
        {"id": "live1", "category": "recall-weakness", "status": "open",
         "detail": "x", "folder": healthy_folder},
    ])

    rc = detect.main([
        "--path", str(store),
        "--path", str(missing),
        "--no-lessons",
        "--queue", str(queue),
    ])

    assert rc == 0
    items = json.loads(queue.read_text(encoding="utf-8"))
    assert _item(items, "gone1")["status"] == "open"
    assert _item(items, "live1")["status"] == "resolved"
    err = capsys.readouterr().err
    assert str(missing.resolve()) in err
    assert "not checked" in err


def test_missing_path_is_named_in_the_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    missing = tmp_path / "gone"
    queue = tmp_path / "queue.json"

    rc = detect.main([
        "--path", str(store),
        "--path", str(missing),
        "--no-lessons",
        "--queue", str(queue),
        "--summary",
    ])

    assert rc == 0
    out = capsys.readouterr().out
    assert "Folders not checked:" in out
    assert str(missing.resolve()) in out


def test_missing_default_folder_is_silent_without_open_items(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    missing = tmp_path / "gone"
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store) + os.pathsep + str(missing))
    monkeypatch.setenv("MEMFORGE_DETECT_DISPATCHER", "not-a-local-runner")
    queue = tmp_path / "queue.json"

    detect.main(["--no-lessons", "--queue", str(queue)])

    assert str(missing) not in capsys.readouterr().err


def test_missing_default_folder_with_open_items_is_named_and_kept(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    missing = tmp_path / "gone"
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store) + os.pathsep + str(missing))
    monkeypatch.setenv("MEMFORGE_DETECT_DISPATCHER", "not-a-local-runner")
    queue = tmp_path / "queue.json"
    _seed_queue(queue, [
        {"id": "gone2", "category": "integrity", "status": "open",
         "detail": "x", "folder": str(missing)},
    ])

    detect.main(["--no-lessons", "--queue", str(queue)])

    items = json.loads(queue.read_text(encoding="utf-8"))
    assert _item(items, "gone2")["status"] == "open"
    assert str(missing) in capsys.readouterr().err


def test_store_with_no_memory_files_is_checked_not_failed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MEMFORGE_LOCAL_DISPATCHERS", "true")
    store2 = tmp_path / "empty"
    store2.mkdir()
    (store2 / "MEMORY.md").write_text("", encoding="utf-8")
    queue = tmp_path / "queue.json"
    _seed_queue(queue, [
        {"id": "dup1", "category": "duplicates", "status": "open",
         "detail": "x", "folder": str(store2.resolve())},
    ])

    rc = detect.main([
        "--path", str(store2),
        "--dispatcher", "true",
        "--no-lessons",
        "--queue", str(queue),
    ])

    assert rc == 0
    items = json.loads(queue.read_text(encoding="utf-8"))
    assert _item(items, "dup1")["status"] == "resolved"

# ---------- an unusable config means "not checked" for the audit categories ----------

def _config(folder: Path, text: str) -> None:
    config_dir = folder / ("." + "memforge")
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "where, text",
    [
        ("store", "audit: [unclosed\n"),
        ("parent", "audit: [unclosed\n"),
        ("parent", "spec_version: 3.0.0\naudit:\n  enforce_sensitivity_export_gate: false\n"),
    ],
    ids=["broken-in-store", "broken-above-store", "newer-above-store"],
)
def test_unusable_config_leaves_audit_categories_not_checked(
    tmp_path: Path, monkeypatch, capsys: pytest.CaptureFixture, where: str, text: str
) -> None:
    store = tmp_path / "parent" / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    _config(store if where == "store" else tmp_path / "parent", text)
    monkeypatch.chdir(tmp_path)
    _seed_queue(tmp_path / "queue.json", [
        {"id": "keep-i", "category": "integrity", "status": "open", "detail": "x",
         "folder": str(store)},
        {"id": "keep-d", "category": "convention-drift", "status": "open", "detail": "x",
         "folder": str(store)},
    ])

    rc = detect.main([
        "--path", str(store), "--no-lessons", "--queue", str(tmp_path / "queue.json"),
    ])

    items = json.loads((tmp_path / "queue.json").read_text(encoding="utf-8"))
    assert rc == 1
    assert _item(items, "keep-i")["status"] == "open"
    assert _item(items, "keep-d")["status"] == "open"
    err = capsys.readouterr().err
    assert "not checked this run: convention-drift, integrity" in err
    assert "config.yaml" in err


def test_a_2_0_store_with_memories_only_in_subfolders_is_checked(
    tmp_path: Path, monkeypatch
) -> None:
    # index.md and log.md are generated, not memories. A store whose memories sit
    # in subfolders has none at the top, so the dedup child has nothing to print
    # as JSON and detect must not count that as a failure.
    monkeypatch.setenv("MEMFORGE_LOCAL_DISPATCHERS", "true")
    store = tmp_path / "store"
    _config(store, 'spec_version: "2.0.0"\n')
    (store / "index.md").write_text("index\n", encoding="utf-8")
    (store / "log.md").write_text("log\n", encoding="utf-8")
    (store / "MEMORY.md").write_text("", encoding="utf-8")
    _memory(store / "topic", "feedback_strong.md")

    rc = detect.main([
        "--path", str(store),
        "--dispatcher", "true",
        "--no-lessons",
        "--queue", str(tmp_path / "queue.json"),
    ])

    assert rc == 0


# ---------- the queue file ----------

@pytest.mark.parametrize(
    "body",
    ["{not json", '{"a": 1}', ""],
    ids=["corrupt", "not-a-list", "empty"],
)
def test_an_unusable_queue_is_never_overwritten(
    tmp_path: Path, capsys: pytest.CaptureFixture, body: str
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    queue = tmp_path / "queue.json"
    queue.write_text(body, encoding="utf-8")

    rc = detect.main(["--path", str(store), "--no-lessons", "--queue", str(queue)])

    assert rc == 1
    assert queue.read_text(encoding="utf-8") == body
    assert "cannot use the queue" in capsys.readouterr().err


def test_a_queue_that_is_a_folder_is_never_replaced(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    queue = tmp_path / "queue.json"
    queue.mkdir()

    rc = detect.main(["--path", str(store), "--no-lessons", "--queue", str(queue)])

    assert rc == 1
    assert queue.is_dir()


def test_items_of_a_folder_not_scanned_this_run_stay_open(tmp_path: Path) -> None:
    store = tmp_path / "store"
    other = tmp_path / "other"
    _memory(store, "feedback_strong.md")
    _index(store)
    _memory(other, "feedback_strong.md")
    _index(other)
    _seed_queue(tmp_path / "queue.json", [
        {"id": "other-i", "category": "integrity", "status": "open", "detail": "x",
         "folder": str(other.resolve())},
        {"id": "store-i", "category": "integrity", "status": "open", "detail": "x",
         "folder": str(store.resolve())},
    ])

    items = _run([], tmp_path)

    assert _item(items, "other-i")["status"] == "open"
    assert _item(items, "store-i")["status"] == "resolved"


def test_a_bad_item_in_a_good_queue_is_kept_and_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    store = tmp_path / "store"
    _memory(store, "feedback_strong.md")
    _index(store)
    odd = [
        {"id": "x1", "category": "integrity", "folder": ["a"], "status": "open"},
        {"category": "integrity", "folder": "/x", "status": "open"},
        "a string",
        {"id": ["a"], "category": "integrity", "status": "open"},
        {"id": "x2", "category": ["integrity"], "status": "open"},
        {"id": "good", "category": "integrity", "status": "open", "detail": "x",
         "folder": str(store.resolve())},
    ]
    _seed_queue(tmp_path / "queue.json", odd)

    items = _run([], tmp_path)

    for kept in odd[:5]:
        assert kept in items
    good = [m for m in items if isinstance(m, dict) and m.get("id") == "good"]
    assert [m["status"] for m in good] == ["resolved"]
    assert "5 queue item(s)" in capsys.readouterr().err
