"""Tests for memory-dedup over a whole store.

The catalog walks topic folders, keeps likely pairs together in bounded
prompts, and detect treats partial dedup output as checked but incomplete.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from memforge.cli import dedup, detect
from memforge.cli._dedup_batches import plan_batches


PLANTED = ["alpha/keys.md", "beta/keys-again.md"]
LINE_RE = re.compile(r"^(\d+) \| (\S+) \| ", re.MULTILINE)


def write_note(folder: Path, rel: str, description: str, sensitivity: str = "") -> Path:
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"name: {path.stem}",
        f"description: {description}",
        "type: feedback",
    ]
    if sensitivity:
        lines.append(f"sensitivity: {sensitivity}")
    lines.extend(["---", "body", ""])
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _run_main(store: Path, monkeypatch, capsys, fake, extra: list[str] = ()):
    argv = [
        "memory-dedup",
        "--path",
        str(store),
        "--dispatcher",
        "ollama run x",
        "--json",
        *extra,
    ]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(dedup.subprocess, "run", fake)
    rc = dedup.main()
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _store_with_planted_pair(store: Path) -> None:
    for i in range(40):
        write_note(store, f"a{i}.md", f"zzz{i}one zzz{i}two zzz{i}three")
    write_note(store, "alpha/keys.md", "rotate signing keys quarterly")
    write_note(store, "beta/keys-again.md", "rotate signing keys quarterly")
    write_note(store, "gamma/tea.md", "order office tea monthly")
    write_note(store, "delta/tea-again.md", "order office tea monthly")


def _prompt_paths(prompt: str) -> dict[str, int]:
    return {path: int(i) for i, path in LINE_RE.findall(prompt)}


def _planted_group(prompt: str, by_path: dict[str, int]) -> str:
    ids = [by_path[name] for name in PLANTED]
    return json.dumps([{"ids": ids, "reason": "same"}])


def test_catalog_reads_topic_folders_and_skips_archive_index_and_notes_without_frontmatter(
    tmp_path: Path,
):
    store = tmp_path / "store"
    write_note(store, "a.md", "top level")
    write_note(store, "topic/b.md", "topic note")
    write_note(store, "topic/deep/c.md", "deep topic note")
    write_note(store, "archive/d.md", "archived")
    write_note(store, "topic/archive/e.md", "topic archive")
    write_note(store, ".archive/f.md", "dot archive")
    write_note(store, "topic/README.md", "topic readme")
    plain = store / "topic" / "plain.md"
    plain.write_text("plain text without frontmatter\n", encoding="utf-8")
    write_note(store, "MEMORY.md", "index")

    files, _lines, _warnings = dedup.collect_catalog(
        store, redact_descriptions=True, warn_threshold=0
    )
    assert [f.relative_to(store).as_posix() for f in files] == [
        "a.md",
        "topic/b.md",
        "topic/deep/c.md",
    ]


def test_a_withheld_note_in_a_topic_folder_is_left_out_of_a_cloud_catalog(tmp_path: Path):
    store = tmp_path / "store"
    write_note(store, "projectx/secret.md", "sensitive note", sensitivity="restricted")

    withheld: list[str] = []
    files, lines, _warnings = dedup.collect_catalog(
        store,
        redact_descriptions=False,
        warn_threshold=0,
        cloud_dispatch=True,
        withheld=withheld,
    )
    assert files == []
    assert lines == []
    assert withheld == ["projectx/secret.md"]


def test_every_likely_pair_shares_a_prompt_and_no_prompt_is_over_the_limit():
    lines = ["x" * 100 for _ in range(60)]
    texts = [f"unique{i}a unique{i}b unique{i}c" for i in range(60)]
    texts[3] = texts[57] = "rotate signing keys quarterly"

    batches = plan_batches(lines, texts, 1000)
    assert batches
    assert all(sum(len(lines[i]) + 1 for i in batch) <= 1000 for batch in batches)
    assert any(3 in batch and 57 in batch for batch in batches)


def test_a_catalog_that_fits_is_one_prompt():
    assert plan_batches(["ab", "cd"], ["x", "y"], 1000) == [[0, 1]]
    assert plan_batches([], [], 10) == []


def test_a_pair_in_different_folders_is_found_through_several_prompts(
    tmp_path: Path, monkeypatch, capsys
):
    store = tmp_path / "store"
    _store_with_planted_pair(store)
    prompts: list[str] = []

    def fake(cmd, **kw):
        prompt = kw["input"]
        prompts.append(prompt)
        by_path = _prompt_paths(prompt)
        if all(name in by_path for name in PLANTED):
            stdout = _planted_group(prompt, by_path)
        else:
            stdout = "[]"
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    rc, out, _err = _run_main(
        store,
        monkeypatch,
        capsys,
        fake,
        extra=["--max-prompt-chars", "250"],
    )
    assert rc == 0
    assert len(prompts) > 1
    assert all(
        len(prompt) < 250 + len(dedup.PROMPT_TEMPLATE) for prompt in prompts
    )
    groups = json.loads(out)
    assert len(groups) == 1
    assert sorted(groups[0]["files"]) == PLANTED


def test_an_unanswered_prompt_keeps_the_other_results_and_exits_2(
    tmp_path: Path, monkeypatch, capsys
):
    store = tmp_path / "store"
    _store_with_planted_pair(store)
    sent_empty = [False]

    def fake(cmd, **kw):
        prompt = kw["input"]
        by_path = _prompt_paths(prompt)
        if all(name in by_path for name in PLANTED):
            stdout = _planted_group(prompt, by_path)
        elif not sent_empty[0]:
            sent_empty[0] = True
            stdout = ""
        else:
            stdout = "[]"
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    rc, out, _err = _run_main(
        store,
        monkeypatch,
        capsys,
        fake,
        extra=["--max-prompt-chars", "250"],
    )
    assert rc == 2
    groups = json.loads(out)
    assert any(sorted(group.get("files", [])) == PLANTED for group in groups)


def test_detect_checks_a_store_whose_notes_are_all_in_topic_folders(tmp_path: Path):
    store = tmp_path / "store"
    write_note(store, "topic/b.md", "topic note")
    write_note(store, "MEMORY.md", "index")
    assert detect._holds_no_memory_files(store) is False

    only_index = tmp_path / "only-index"
    write_note(only_index, "MEMORY.md", "index")
    write_note(only_index, "topic/README.md", "readme")
    assert detect._holds_no_memory_files(only_index) is True


def test_detect_keeps_partial_duplicate_groups_and_marks_the_category_unchecked(
    tmp_path: Path, monkeypatch
):
    store = tmp_path / "store"
    write_note(store, "topic/a.md", "topic note")
    result = subprocess.CompletedProcess(
        [],
        2,
        stdout='[{"ids": [1, 2], "reason": "r", "files": ["a.md", "b.md"]}]',
        stderr="error: partial",
    )
    monkeypatch.setattr(detect, "_run_module", lambda *args, **kwargs: result)

    unchecked: set = set()
    found = detect._collect_dedup_findings([store], "ollama run x", unchecked)
    assert len(found) == 1
    assert found[0]["dup_files"] == ["a.md", "b.md"]
    assert unchecked == {"duplicates"}


def test_a_very_long_entry_does_not_push_a_prompt_over_the_limit(
    tmp_path: Path, monkeypatch, capsys
):
    store = tmp_path / "store"
    for name in ("one", "two", "three"):
        write_note(store, f"{name}.md", "rotate signing keys quarterly " * 40)
    prompts: list[str] = []

    def fake(cmd, **kw):
        prompts.append(kw["input"])
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    rc, _out, _err = _run_main(
        store,
        monkeypatch,
        capsys,
        fake,
        extra=["--max-prompt-chars", "600", "--no-redact-descriptions"],
    )
    assert rc == 0
    assert prompts
    assert all(len(prompt) < 600 + len(dedup.PROMPT_TEMPLATE) for prompt in prompts)


def test_an_id_that_is_not_a_whole_number_does_not_crash_the_check(
    tmp_path: Path, monkeypatch, capsys
):
    store = tmp_path / "store"
    write_note(store, "a.md", "one")
    write_note(store, "b.md", "two")

    def fake(cmd, **kw):
        stdout = '[{"ids": [1e999, 2], "reason": "r"}]'
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    rc, out, _err = _run_main(store, monkeypatch, capsys, fake)
    assert rc == 0
    assert json.loads(out)[0]["files"] == ["b.md"]


def test_a_long_catalog_with_no_likely_pair_says_nothing_was_sent(
    tmp_path: Path, monkeypatch, capsys
):
    store = tmp_path / "store"
    for i in range(20):
        write_note(store, f"a{i}.md", f"zzz{i}one zzz{i}two zzz{i}three")

    def fake(cmd, **kw):
        raise AssertionError("no prompt expected")

    monkeypatch.setattr(dedup.subprocess, "run", fake)
    monkeypatch.setattr(dedup.sys, "argv", [
        "memory-dedup", "--path", str(store), "--dispatcher", "ollama run x",
        "--max-prompt-chars", "300",
    ])

    assert dedup.main() == 0
    out = capsys.readouterr()
    assert "nothing was sent to the model" in out.out
    assert "No near-duplicates flagged" not in out.out
    assert "0 of 20 entries" in out.err
