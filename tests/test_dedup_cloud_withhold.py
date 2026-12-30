"""With a cloud dispatcher, nothing of a withheld memory reaches the prompt.

A stand-in dispatcher records every prompt. A memory is withheld when its
sensitivity is above `internal`, it carries a restricting `access` label, or its
header cannot be read.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from memforge.cli import dedup

LABELS = ["sensitivity: restricted", "sensitivity: privileged", "access: [counsel]"]
PLACES = {"top": "", "topic": "zqfolder/"}


def _write(store: Path, rel: str, text: str) -> None:
    path = store / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _plain(store: Path, rel: str, name: str, description: str) -> None:
    _write(store, rel, f"---\nname: {name}\ntype: feedback\ndescription: {description}\n---\nbody\n")


def _withheld(store: Path, where: str, label: str) -> list[str]:
    """Write one labelled memory and return every string that must stay on the machine."""
    rel = f"{PLACES[where]}zqfile_{where}.md"
    _write(store, rel, (
        f"---\nname: zqname {where}\ntype: zqtype-{where}\n"
        f"description: zqdesc {where} rotate signing keys\n"
        f"tags: [zqtag-{where}]\n{label}\n---\nzqbody {where}\n"
    ))
    return ["zqfile", "zqname", "zqtype", "zqdesc", "zqtag", "zqbody", "zqfolder"]


def _run(store: Path, monkeypatch, capsys, extra=()):
    prompts: list[str] = []

    def fake(cmd, **kw):
        prompts.append(kw["input"])
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    monkeypatch.setattr(dedup.subprocess, "run", fake)
    monkeypatch.setattr(dedup.sys, "argv", [
        "memory-dedup", "--path", str(store), "--dispatcher", "cloud-model-cli",
        "--allow-cloud-dispatcher", *extra,
    ])
    rc = dedup.main()
    out = capsys.readouterr()
    return rc, prompts, out


@pytest.mark.parametrize("redaction", [(), ("--no-redact-descriptions",)])
@pytest.mark.parametrize("where", sorted(PLACES))
@pytest.mark.parametrize("label", LABELS)
def test_no_field_of_a_withheld_memory_is_sent(tmp_path, monkeypatch, capsys, label, where, redaction):
    secrets = _withheld(tmp_path, where, label)
    _plain(tmp_path, "open_a.md", "open a", "rotate signing keys")
    _plain(tmp_path, "open_b.md", "open b", "rotate signing keys")

    rc, prompts, _out = _run(tmp_path, monkeypatch, capsys, extra=redaction)

    assert rc == 0
    sent = "\n".join(prompts)
    assert "open_a.md" in sent
    assert [s for s in secrets if s in sent] == []


@pytest.mark.parametrize("where", sorted(PLACES))
def test_a_long_catalog_never_holds_a_withheld_memory(tmp_path, monkeypatch, capsys, where):
    secrets = _withheld(tmp_path, where, "sensitivity: restricted")
    for i in range(6):
        _plain(tmp_path, f"open{i}.md", f"open {i}", "rotate signing keys")

    rc, prompts, _out = _run(
        tmp_path, monkeypatch, capsys,
        extra=("--max-prompt-chars", "300", "--no-redact-descriptions"),
    )

    assert rc == 0
    assert len(prompts) > 1
    sent = "\n".join(prompts)
    assert [s for s in secrets if s in sent] == []


@pytest.mark.parametrize("header", [
    "---\nsensitivity: restricted\nname: zqname\nbroken: [\n---\nbody\n",
    "---\nsensitivity: restricted\nname: zqname\n",
    "\ufeff---\nsensitivity: restricted\nname: zqname\n---\nbody\n",
    "--- \nsensitivity: restricted\nname: zqname\n---\nbody\n",
])
def test_a_memory_whose_header_cannot_be_read_is_not_sent(tmp_path, monkeypatch, capsys, header):
    _write(tmp_path, "zqfile.md", header)
    _plain(tmp_path, "open_a.md", "open a", "rotate signing keys")

    rc, prompts, out = _run(tmp_path, monkeypatch, capsys)

    assert rc == 0
    sent = "\n".join(prompts)
    assert "zqfile" not in sent and "zqname" not in sent
    assert "1 withheld from the cloud model" in out.out


def test_the_output_counts_what_was_withheld(tmp_path, monkeypatch, capsys):
    _withheld(tmp_path, "top", "sensitivity: restricted")
    _withheld(tmp_path, "topic", "access: [counsel]")
    _plain(tmp_path, "open_a.md", "open a", "one")
    _plain(tmp_path, "open_b.md", "open b", "two")

    rc, _prompts, out = _run(tmp_path, monkeypatch, capsys)

    assert rc == 0
    assert "2 withheld from the cloud model and not compared" in out.out
    assert "across 2 entries" in out.out


def test_a_store_of_only_withheld_memories_sends_nothing(tmp_path, monkeypatch, capsys):
    _withheld(tmp_path, "topic", "sensitivity: restricted")

    rc, prompts, out = _run(tmp_path, monkeypatch, capsys, extra=("--json",))

    assert rc == 0
    assert prompts == []
    assert out.out.strip() == "[]"
    assert "1 withheld from the cloud model" in out.err

    rc, prompts, out = _run(tmp_path, monkeypatch, capsys)
    assert prompts == []
    assert "No memory files found" not in out.out
    assert "1 withheld from the cloud model" in out.out


@pytest.mark.parametrize("value", ["-5", "0", "1", "199"])
def test_a_prompt_limit_too_small_to_check_anything_is_refused(tmp_path, monkeypatch, capsys, value):
    _plain(tmp_path, "a.md", "alpha deploy rule", "deploy the service")
    _plain(tmp_path, "b.md", "alpha deploy rule two", "deploy the service")

    with pytest.raises(SystemExit) as stopped:
        _run(tmp_path, monkeypatch, capsys, extra=("--max-prompt-chars", value))

    assert stopped.value.code == 2
    assert "--max-prompt-chars" in capsys.readouterr().err


def test_the_smallest_accepted_prompt_limit_still_sends_both_names(tmp_path, monkeypatch, capsys):
    _plain(tmp_path, "a.md", "alpha deploy rule", "deploy the service")
    _plain(tmp_path, "b.md", "alpha deploy rule two", "deploy the service")

    rc, prompts, _out = _run(tmp_path, monkeypatch, capsys, extra=("--max-prompt-chars", "200"))

    assert rc == 0
    assert "a.md" in "\n".join(prompts) and "b.md" in "\n".join(prompts)


def test_a_file_with_no_header_is_not_sent(tmp_path, monkeypatch, capsys):
    _write(tmp_path, "zqfile.md", "zqbody with no header\n")
    _plain(tmp_path, "open_a.md", "open a", "rotate signing keys")

    rc, prompts, out = _run(tmp_path, monkeypatch, capsys)

    assert rc == 0
    assert "zqfile" not in "\n".join(prompts)
    assert "1 withheld from the cloud model" in out.out


def test_each_withheld_memory_is_named_locally_when_nothing_is_sent(tmp_path, monkeypatch, capsys):
    _withheld(tmp_path, "topic", "sensitivity: restricted")

    rc, prompts, out = _run(tmp_path, monkeypatch, capsys)

    assert rc == 0 and prompts == []
    assert "zqfolder/zqfile_topic.md: withheld from cloud dispatch" in out.err


def test_a_memory_with_conflicting_labels_is_counted(tmp_path, monkeypatch, capsys):
    _write(tmp_path, "zqfile.md", (
        "---\nname: zqname\ntype: feedback\ndescription: zqdesc\n"
        "access: [team-x]\nx-memforge-access: team-y\n---\nbody\n"
    ))
    _write(tmp_path, ".memforge/config.yaml", 'spec_version: "2.0"\n')
    _plain(tmp_path, "open_a.md", "open a", "rotate signing keys")

    rc, prompts, out = _run(tmp_path, monkeypatch, capsys)

    assert rc == 0
    assert "zqfile" not in "\n".join(prompts)
    assert "1 withheld from the cloud model" in out.out
