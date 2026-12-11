"""Tests for the Claude Code PostToolUse restore hook.

Claude Code 2.1.345 rewrites the frontmatter of a `.md` memory BEFORE the
bytes reach disk: every top-level key except `name` and `description` moves
under a `metadata:` mapping (which gains `node_type: memory`,
`originSessionId`, `modified`), a missing `name` becomes `name: ""`, and a
nested value wins over the top-level one. The hook puts the meant text back
after the fact. The rewrite is simulated by :func:`_cc_rewrote`, which
follows the measured shape, including the nested-value-wins rule.

``repaired`` is tested as a pure function (the hook module is loaded by
path); the script is tested end to end over subprocess against a store whose
`MEMFORGE_MEMORY_ROOTS` override points at a tmp_path 2.0 folder.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from memforge import frontmatter
from memforge.bundle import render_canonical
from memforge.bundle_migrate import to_2_0

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "adapters" / "claude-code" / "hooks" / "restore-memory-header.py"

SID = "3cf6c5a4-afe2-49e8-8a37-57cd78ef6057"
MODIFIED = "2026-12-11T06:26:55.888Z"

# ---------------------------------------------------------------------------
# Fixtures: the meant text, and Claude Code's measured rewrite of it
# ---------------------------------------------------------------------------


def _meant_two_oh() -> str:
    """A 2.0 memory as the model wrote it (top-level keys, no metadata)."""
    fm = to_2_0(
        {
            "name": "Alpha",
            "uid": "u-a",
            "description": "Alpha memory.",
            "type": "feedback",
            "tier": "index",
            "status": "active",
            "owner": "team",
            "created": "2026-01-01",
            "tags": ["t"],
            "sensitivity": "internal",
        }
    )
    return render_canonical(fm, "Body.\n")


def _dump(value: Any) -> str:
    """A one-line YAML scalar: json.dumps output parses as the same value."""
    return json.dumps(value)


def _cc_rewrote(meant: str) -> str:
    """The disk text Claude Code 2.1.345 leaves for the given meant text.

    Measured shape: every top-level key except `name` and `description`
    moves under `metadata:` (a pre-existing nested value WINS), `name`
    becomes `""`, and `metadata` gains node_type/originSessionId/modified.
    The body is kept.
    """
    fm, body = frontmatter.parse(meant)
    meta: dict[str, Any] = dict(fm.get("metadata") or {})
    for key, value in fm.items():
        if key not in ("name", "description", "metadata"):
            meta.setdefault(key, value)
    meta.setdefault("node_type", "memory")
    meta.setdefault("originSessionId", SID)
    meta.setdefault("modified", MODIFIED)
    lines = [
        "---",
        'name: ""',
        "description: " + _dump(fm.get("description", "")),
        "metadata:",
    ]
    lines += [f"  {key}: {_dump(value)}" for key, value in meta.items()]
    return "\n".join(lines + ["---", body])


def _store(tmp_path: Path) -> Path:
    """A 2.0 memory folder the hook can be pointed at for the run."""
    store = tmp_path / "store"
    (store / ".memforge").mkdir(parents=True)
    (store / ".memforge" / "config.yaml").write_text(
        'spec_version: "2.0.0"\n', encoding="utf-8"
    )
    return store


# ---------------------------------------------------------------------------
# Running the script end to end
# ---------------------------------------------------------------------------


def _run(store: Path, payload: str | dict, args: list[str] | None = None):
    env = dict(os.environ)
    env["MEMFORGE_MEMORY_ROOTS"] = str(store)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    proc = subprocess.run(
        [sys.executable, str(HOOK)] + list(args or []),
        input=raw,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, "the hook must ALWAYS exit 0"
    return proc


def _write_payload(path: Path, content: str) -> dict:
    return {
        "tool_name": "Write",
        "tool_input": {"file_path": str(path), "content": content},
    }


def _edit_payload(
    path: Path, original: str, old: str, new: str, replace_all: bool = False
) -> dict:
    return {
        "tool_name": "Edit",
        "tool_input": {"file_path": str(path)},
        "tool_response": {
            "originalFile": original,
            "oldString": old,
            "newString": new,
            "replaceAll": replace_all,
        },
    }


def _load_hook():
    spec = importlib.util.spec_from_file_location("restore_memory_header", HOOK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Write: the meant top-level keys are restored
# ---------------------------------------------------------------------------


def test_hook_restores_a_2_0_write(tmp_path):
    """Every top-level key of the meant text is back with its value, the
    `name: ""` placeholder is gone, the metadata block carries exactly the
    three keys Claude Code adds, and the body is intact."""
    store = _store(tmp_path)
    meant = _meant_two_oh()
    fm_meant, body_meant = frontmatter.parse(meant)
    assert "type" in fm_meant  # the bug drops exactly this kind of key
    path = store / "alpha.md"
    path.write_text(_cc_rewrote(meant), encoding="utf-8")

    _run(store, _write_payload(path, meant))

    text = path.read_text(encoding="utf-8")
    fm, body = frontmatter.parse(text)
    for key, value in fm_meant.items():
        assert fm.get(key) == value, key
    assert 'name: ""' not in text
    assert set(fm["metadata"]) == {"node_type", "originSessionId", "modified"}
    assert fm["metadata"]["node_type"] == "memory"
    assert body == body_meant


def test_hook_preserves_comments_quoting_and_order(tmp_path):
    """Outside the added metadata block, the meant text survives byte for
    byte: its comment, its quoting and its key order are all kept."""
    store = _store(tmp_path)
    meant = (
        "---\n"
        "# written by the agent\n"
        'description: "d"\n'
        "type: feedback\n"
        "x-memforge-name: probe\n"
        "title: probe\n"
        "---\n"
        "Body.\n"
    )
    path = store / "probe.md"
    path.write_text(_cc_rewrote(meant), encoding="utf-8")

    _run(store, _write_payload(path, meant))

    block = (
        "metadata:\n"
        '  node_type: "memory"\n'
        f'  originSessionId: "{SID}"\n'
        f'  modified: "{MODIFIED}"\n'
    )
    assert path.read_text(encoding="utf-8") == meant.replace(
        "---\nBody.", block + "---\nBody."
    )


def test_hook_restores_an_edit_and_keeps_the_edited_body(tmp_path):
    """Edit: originalFile + oldString/newString is the meant text; the body
    the edit produced is kept and the collapsed top level is restored."""
    store = _store(tmp_path)
    original = (
        "---\n"
        "type: reference\n"
        "title: note\n"
        'description: "d"\n'
        "x-memforge-name: note\n"
        "---\n"
        "Old body.\n"
    )
    path = store / "note.md"
    path.write_text(
        _cc_rewrote(original.replace("Old body.", "New body.")), encoding="utf-8"
    )

    _run(
        store,
        _edit_payload(path, original, "Old body.", "New body."),
    )

    text = path.read_text(encoding="utf-8")
    fm, body = frontmatter.parse(text)
    assert body == "New body.\n"
    assert fm["type"] == "reference"
    assert fm["x-memforge-name"] == "note"
    assert set(fm["metadata"]) == {"node_type", "originSessionId", "modified"}


def test_hook_edit_replace_all_replaces_everywhere(tmp_path):
    """`replaceAll: true` applies the substitution to every occurrence."""
    store = _store(tmp_path)
    original = (
        "---\n"
        "type: reference\n"
        'description: "d"\n'
        "---\n"
        "Repeated.\nmiddle\nRepeated.\n"
    )
    path = store / "note.md"
    path.write_text(
        _cc_rewrote(original.replace("Repeated.", "Replaced.")), encoding="utf-8"
    )

    _run(
        store,
        _edit_payload(path, original, "Repeated.", "Replaced.", replace_all=True),
    )

    text = path.read_text(encoding="utf-8")
    assert text.count("Replaced.") == 2
    assert "Repeated." not in text
    assert frontmatter.parse(text)[0]["type"] == "reference"


# ---------------------------------------------------------------------------
# repaired, pure
# ---------------------------------------------------------------------------


def test_repaired_nested_metadata_value_does_not_win():
    """The nested `metadata.type` on disk must not overwrite the meant
    top-level `type`: the top-level value is the one restored."""
    hook = _load_hook()
    meant = (
        "---\n"
        "type: feedback\n"
        'description: "d"\n'
        "metadata:\n"
        "  type: project\n"
        "---\n"
        "Body.\n"
    )
    disk = _cc_rewrote(meant)  # nested value wins: metadata.type stays project
    assert frontmatter.parse(disk)[0]["metadata"]["type"] == "project"
    fm, body = frontmatter.parse(hook.repaired(disk, meant))
    assert fm["type"] == "feedback"
    assert fm["metadata"] == {
        "type": "project", "node_type": "memory", "originSessionId": SID, "modified": MODIFIED,
    }
    assert body == "Body.\n"


def test_repaired_hoists_the_type_of_a_native_shape_memory():
    """A memory written in Claude Code's own shape (name, description and a
    nested type) only gains the top-level `type:` line."""
    hook = _load_hook()
    meant = (
        "---\n"
        "name: Native\n"
        'description: "n"\n'
        "metadata:\n"
        "  type: user\n"
        "---\n"
        "Body.\n"
    )
    disk = (
        "---\n"
        "name: Native\n"
        'description: "n"\n'
        "metadata:\n"
        "  type: user\n"
        f'  node_type: "memory"\n'
        f'  originSessionId: "{SID}"\n'
        f'  modified: "{MODIFIED}"\n'
        "---\n"
        "Body.\n"
    )
    expected = disk.replace("name: Native", "type: user\nname: Native", 1)
    result = hook.repaired(disk, meant)
    assert result == expected
    assert frontmatter.parse(result)[0]["type"] == "user"


def test_repaired_is_idempotent():
    """Applying `repaired` to its own output changes nothing: the restored
    file is stable under the next run of the same hook."""
    hook = _load_hook()
    meant = _meant_two_oh()
    disk = _cc_rewrote(meant)
    once = hook.repaired(disk, meant)
    assert hook.repaired(once, meant) == once


# ---------------------------------------------------------------------------
# No-ops: the hook must leave these files exactly as they are
# ---------------------------------------------------------------------------


def test_hook_leaves_a_nested_type_outside_valid_types(tmp_path):
    """`metadata.type` that is not a MemForge type is not hoisted, and with
    the meant top level already matching the disk there is nothing to
    restore: the file stands."""
    store = _store(tmp_path)
    meant = (
        "---\n"
        "name: A\n"
        'description: "d"\n'
        "metadata:\n"
        "  type: note\n"
        "---\n"
        "Body.\n"
    )
    disk = (
        "---\n"
        "name: A\n"
        'description: "d"\n'
        "metadata:\n"
        "  type: note\n"
        f'  node_type: "memory"\n'
        f'  originSessionId: "{SID}"\n'
        f'  modified: "{MODIFIED}"\n'
        "---\n"
        "Body.\n"
    )
    path = store / "a.md"
    path.write_text(disk, encoding="utf-8")

    _run(store, _write_payload(path, meant))

    assert path.read_text(encoding="utf-8") == disk


def test_hook_never_overwrites_a_changed_body(tmp_path):
    """A body that differs from the meant body means something else changed
    the file after the tool wrote it: never overwrite the body."""
    store = _store(tmp_path)
    disk = (
        "---\n"
        'name: ""\n'
        'description: "d"\n'
        "metadata:\n"
        f'  node_type: "memory"\n'
        f'  originSessionId: "{SID}"\n'
        f'  modified: "{MODIFIED}"\n'
        "---\n"
        "Disk body.\n"
    )
    meant = (
        "---\n"
        "type: feedback\n"
        'description: "d"\n'
        "x-memforge-name: probe\n"
        "---\n"
        "Meant body.\n"
    )
    path = store / "probe.md"
    path.write_text(disk, encoding="utf-8")

    _run(store, _write_payload(path, meant))

    assert path.read_text(encoding="utf-8") == disk


def test_hook_leaves_a_file_without_the_memory_node_type(tmp_path):
    """Without `metadata.node_type: memory` the disk text was not rewritten
    by Claude Code, so the hook does not touch it."""
    store = _store(tmp_path)
    disk = (
        "---\n"
        "type: feedback\n"
        "title: probe\n"
        'description: "d"\n'
        "metadata:\n"
        f'  originSessionId: "{SID}"\n'
        "---\n"
        "Body.\n"
    )
    meant = (
        "---\n"
        "type: feedback\n"
        "title: probe\n"
        'description: "d"\n'
        "x-memforge-name: probe\n"
        "---\n"
        "Body.\n"
    )
    path = store / "probe.md"
    path.write_text(disk, encoding="utf-8")

    _run(store, _write_payload(path, meant))

    assert path.read_text(encoding="utf-8") == disk


def test_hook_leaves_a_file_outside_the_roots(tmp_path):
    store = _store(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    disk = _cc_rewrote(_meant_two_oh())
    path = outside / "alpha.md"
    path.write_text(disk, encoding="utf-8")

    proc = _run(store, _write_payload(path, _meant_two_oh()))

    assert path.read_text(encoding="utf-8") == disk
    assert proc.stdout == ""


def test_hook_leaves_memory_md_alone(tmp_path):
    """MEMORY.md is the folder index, not a memory: never repaired."""
    store = _store(tmp_path)
    disk = _cc_rewrote(_meant_two_oh())
    path = store / "MEMORY.md"
    path.write_text(disk, encoding="utf-8")

    _run(store, _write_payload(path, _meant_two_oh()))

    assert path.read_text(encoding="utf-8") == disk


# ---------------------------------------------------------------------------
# Newlines, symlinks, malformed input, chaining
# ---------------------------------------------------------------------------


def test_hook_restores_crlf_meant_text_with_lf(tmp_path):
    """A meant text written with CRLF endings is restored in LF."""
    store = _store(tmp_path)
    meant_lf = (
        "---\n"
        "type: feedback\n"
        'description: "d"\n'
        "x-memforge-name: probe\n"
        "---\n"
        "Body.\n"
    )
    meant = meant_lf.replace("\n", "\r\n")
    path = store / "probe.md"
    path.write_text(_cc_rewrote(meant_lf), encoding="utf-8")

    _run(store, _write_payload(path, meant))

    text = path.read_text(encoding="utf-8")
    assert "\r" not in text
    fm, body = frontmatter.parse(text)
    assert fm["type"] == "feedback"
    assert fm["x-memforge-name"] == "probe"
    assert body == "Body.\n"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges")
def test_hook_refuses_a_symlinked_memory_file(tmp_path):
    """A memory file that is itself a symlink is refused by the no-follow
    read: the target stands unchanged, the hook exits 0 and says one line on
    stderr."""
    store = _store(tmp_path)
    target = store / "real.md"
    target.write_text("Target bytes.\n", encoding="utf-8")
    link = store / "link.md"
    link.symlink_to(target)

    proc = _run(store, _write_payload(link, _meant_two_oh()))

    assert target.read_text(encoding="utf-8") == "Target bytes.\n"
    stderr = proc.stderr.splitlines()
    assert len(stderr) == 1
    assert stderr[0].startswith("restore-memory-header: internal error (")


def test_hook_swallows_malformed_stdin(tmp_path):
    store = _store(tmp_path)
    proc = _run(store, "not json {")
    assert proc.stdout == ""


def test_hook_runs_the_chained_command_after_restoring(tmp_path):
    """The chained command sees the file ALREADY restored and the original
    payload on stdin: Claude Code runs one event's hooks in parallel, so a
    commit hook passed as arguments must run after the repair."""
    store = _store(tmp_path)
    meant = _meant_two_oh()
    path = store / "alpha.md"
    path.write_text(_cc_rewrote(meant), encoding="utf-8")
    copy, echo = tmp_path / "copy.md", tmp_path / "echo.json"
    script = (
        "import shutil, sys\n"
        "shutil.copyfile(sys.argv[1], sys.argv[2])\n"
        "open(sys.argv[3], 'wb').write(sys.stdin.buffer.read())\n"
    )
    payload = _write_payload(path, meant)

    _run(store, payload, [sys.executable, "-c", script, str(path), str(copy), str(echo)])

    copied = frontmatter.parse(copy.read_text(encoding="utf-8"))[0]
    assert copied["type"] == frontmatter.parse(meant)[0]["type"]
    assert copied["x-memforge-name"] == frontmatter.parse(meant)[0]["x-memforge-name"]
    assert 'name: ""' not in copy.read_text(encoding="utf-8")
    assert echo.read_text(encoding="utf-8") == json.dumps(payload)


def test_hook_runs_the_chained_command_even_out_of_scope(tmp_path):
    """The chain runs ALWAYS: here the file is outside the roots, nothing is
    restored, and the payload still reaches the chained command."""
    store = _store(tmp_path)
    path = tmp_path / "elsewhere.md"
    echo = tmp_path / "echo.json"
    payload = _write_payload(path, _meant_two_oh())

    _run(
        store,
        payload,
        [
            sys.executable,
            "-c",
            "import sys; open(sys.argv[1], 'wb').write(sys.stdin.buffer.read())",
            str(echo),
        ],
    )

    assert echo.read_text(encoding="utf-8") == json.dumps(payload)
    assert not path.exists()

def test_hook_survives_a_chained_command_that_cannot_start(tmp_path):
    """A chained command that does not exist is one stderr line, and the
    header is restored all the same."""
    store = _store(tmp_path)
    meant = _meant_two_oh()
    path = store / "alpha.md"
    path.write_text(_cc_rewrote(meant), encoding="utf-8")

    proc = _run(store, _write_payload(path, meant), [str(tmp_path / "absent")])

    assert proc.stderr.startswith("restore-memory-header: chained command did not start")
    assert frontmatter.parse(path.read_text(encoding="utf-8"))[0]["x-memforge-name"] == "Alpha"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges")
def test_hook_does_not_repair_a_namesake_beside_a_link_target(tmp_path):
    """A link is judged where it stands: a real memory of the same name in
    the folder of the link's target is never read or written."""
    store = _store(tmp_path)
    meant = _meant_two_oh()
    (store / "sub").mkdir()
    (store / "sub" / "target.md").write_text("Target bytes.\n", encoding="utf-8")
    namesake = store / "sub" / "alpha.md"
    namesake.write_text(_cc_rewrote(meant), encoding="utf-8")
    link = store / "alpha.md"
    link.symlink_to(store / "sub" / "target.md")

    _run(store, _write_payload(link, meant))

    assert namesake.read_text(encoding="utf-8") == _cc_rewrote(meant)


def test_repaired_does_not_undo_a_later_write_with_the_same_body():
    """A late hook run carries an older header. The file already holds the
    newer one, rewritten or restored, and keeps it."""
    hook = _load_hook()
    older = "---\ntype: user\ndescription: d\ntitle: older\n---\nBody.\n"
    changed = older.replace("older", "newer")
    added = older.replace("title: older", "title: older\nstatus: stable")
    for newer in (changed, added):
        for disk in (_cc_rewrote(newer), hook.repaired(_cc_rewrote(newer), newer)):
            assert hook.repaired(disk, older) == disk


def test_repaired_keeps_the_body_bytes_on_disk():
    """Only the header is replaced: blank lines at the end of the disk body stay."""
    hook = _load_hook()
    meant = "---\ntype: user\ndescription: d\n---\nBody.\n"
    fm, body = frontmatter.parse(hook.repaired(_cc_rewrote(meant) + "\n\n", meant))
    assert fm["type"] == "user"
    assert body == "Body.\n\n\n"


def test_repaired_leaves_a_one_line_metadata_block_valid():
    """A `metadata: {...}` line is not edited; the header is restored around it."""
    hook = _load_hook()
    meant = "---\ntype: user\ndescription: d\nmetadata: {a: b}\n---\nBody.\n"
    fm, _body = frontmatter.parse(hook.repaired(_cc_rewrote(meant), meant))
    assert fm == {"type": "user", "description": "d", "metadata": {"a": "b"}}


def test_repaired_does_not_lower_a_label_raised_after_the_write():
    """A key the meant text also holds under `metadata:` is compared like any
    other once the file holds it at the top level."""
    hook = _load_hook()
    meant = "---\ntype: user\nsensitivity: public\nmetadata:\n  sensitivity: internal\n---\nBody.\n"
    raised = (
        "---\ntype: user\nsensitivity: restricted\nmetadata:\n  sensitivity: internal\n"
        f"  node_type: memory\n  originSessionId: {SID}\n  modified: {MODIFIED}\n---\nBody.\n"
    )
    assert hook.repaired(raised, meant) == raised


@pytest.mark.parametrize(
    "header",
    [
        "type: user\ndescription: d\n...",
        "{type: user, description: d}",
        "  type: user\n  description: d",
        "type: user\ndescription: d\nmetadata:\n  {a: b}",
        "type: user\ndescription: d\nmetadata:\n# note\n    a: b",
        "type: user\ndescription: d\nmetadata:\n\n    a: b",
        "type: user\ndescription: |\n  one\n  two",
    ],
)
def test_repaired_never_writes_a_header_that_reads_differently(header):
    """Where Claude Code's keys cannot be added to the header as it was
    written, the header goes back without them, or the file is left alone."""
    hook = _load_hook()
    meant = f"---\n{header}\n---\nBody.\n"
    disk = _cc_rewrote(meant)
    out = hook.repaired(disk, meant)
    if out != disk:
        fm, body = frontmatter.parse(out)
        assert {k: v for k, v in fm.items() if k != "metadata"} == {
            k: v for k, v in frontmatter.parse(meant)[0].items() if k != "metadata"
        }
        assert body == "Body.\n"


def test_repaired_restores_a_header_that_takes_no_added_keys():
    hook = _load_hook()
    meant = "---\n{type: user, description: d}\n---\nBody.\n"
    fm, _body = frontmatter.parse(hook.repaired(_cc_rewrote(meant), meant))
    assert fm == {"type": "user", "description": "d"}


def test_hook_reports_a_rewritten_file_it_cannot_restore(tmp_path):
    store = _store(tmp_path)
    path = store / "a.md"
    disk = _cc_rewrote(_meant_two_oh()).replace("Body.", "Other.")
    path.write_text(disk, encoding="utf-8")
    proc = _run(store, _write_payload(path, _meant_two_oh()))
    assert path.read_text(encoding="utf-8") == disk
    assert proc.stderr.strip() == (
        "restore-memory-header: the file does not match what was written; header not restored"
    )


def test_hook_says_nothing_about_a_file_that_needs_no_repair(tmp_path):
    store = _store(tmp_path)
    path = store / "a.md"
    path.write_text(_meant_two_oh(), encoding="utf-8")
    assert _run(store, _write_payload(path, _meant_two_oh())).stderr == ""


@pytest.mark.parametrize("damaged", [False, True])
def test_hook_does_not_wait_forever_for_the_write_lock(tmp_path, damaged):
    """Another process holds the store's lock. A file that needs no repair
    does not wait for it; one that does gives up, and the chain runs."""
    fcntl = pytest.importorskip("fcntl")
    store = _store(tmp_path)
    meant = _meant_two_oh()
    path = store / "a.md"
    path.write_text(_cc_rewrote(meant) if damaged else meant, encoding="utf-8")
    ran = tmp_path / "ran"
    chain = [sys.executable, "-c", f"open({str(ran)!r}, 'w').close()"]
    with open(store / ".memforge" / "write.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc = _run(store, _write_payload(path, meant), chain)
    assert ran.exists()
    assert ("TimeoutError" in proc.stderr) is damaged


def test_repaired_does_not_lower_a_label_still_under_metadata():
    """The same, before anything put the newer header back: the nested value
    on disk is not the one that was meant."""
    hook = _load_hook()
    meant = "---\ntype: user\nsensitivity: public\nmetadata:\n  sensitivity: public\n---\nBody.\n"
    newer = "---\ntype: user\nsensitivity: restricted\n---\nBody.\n"
    assert hook.repaired(_cc_rewrote(newer), meant) == _cc_rewrote(newer)


def test_hook_restores_an_edit_that_deletes_a_line(tmp_path):
    """Claude Code removes the line break too when an edit deletes a whole
    line, and the payload does not say so."""
    store = _store(tmp_path)
    original = "---\nx-memforge-name: A\ntype: user\ndescription: d\n---\nline1\nline2\nline3\n"
    path = store / "a.md"
    path.write_text(_cc_rewrote(original.replace("line2\n", "")), encoding="utf-8")
    proc = _run(store, _edit_payload(path, original, "line2", ""))
    fm, body = frontmatter.parse(path.read_text(encoding="utf-8"))
    assert (fm["x-memforge-name"], fm["type"], body) == ("A", "user", "line1\nline3\n")
    assert proc.stderr == ""


@pytest.mark.parametrize("where", ["body", "description"])
def test_hook_restores_an_edit_of_text_with_curly_quotes(tmp_path, where):
    """Where the edited text has curly quotes, Claude Code writes the new text
    with curly quotes and passes it to the hook with straight ones."""
    store = _store(tmp_path)
    text = "it’s “old” text"
    parts = {"body": "Body.", "description": "d", where: text}
    original = f"---\nx-memforge-name: A\ntype: user\ndescription: {parts['description']}\n---\n{parts['body']}\n"
    path = store / "a.md"
    path.write_text(_cc_rewrote(original.replace("old", "new")), encoding="utf-8")
    proc = _run(store, _edit_payload(path, original, text, "it's \"new\" text"))
    fm, body = frontmatter.parse(path.read_text(encoding="utf-8"))
    assert (fm["x-memforge-name"], fm["type"]) == ("A", "user")
    if where == "body":
        assert body == "it’s “new” text\n"
    assert proc.stderr == ""


@pytest.mark.parametrize("key", ["sensitivity", "x-memforge-sensitivity", "access", "x-memforge-access"])
def test_repaired_does_not_lower_a_label_that_could_be_newer(key):
    """The label on disk is either the nested value of this write or a newer
    write of the same value, and nothing tells them apart."""
    hook = _load_hook()
    meant = f"---\ntype: user\ndescription: d\n{key}: public\nmetadata:\n  {key}: internal\n---\nBody.\n"
    disk = _cc_rewrote(meant)
    assert hook.repaired(disk, meant) == disk


def test_repaired_raises_a_label_over_an_older_nested_one():
    hook = _load_hook()
    meant = "---\ntype: user\ndescription: d\nsensitivity: restricted\nmetadata:\n  sensitivity: internal\n---\nBody.\n"
    fm, _body = frontmatter.parse(hook.repaired(_cc_rewrote(meant), meant))
    assert fm["sensitivity"] == "restricted"


@pytest.mark.parametrize(
    ("name", "slug"),
    [
        ("My Long Name", "my-long-name"),
        ("Caps_Under.Dot", "caps-under-dot"),
        ('"quoted: colon"', "quoted-colon"),
        ("ünïcode name", "n-code-name"),
    ],
)
def test_repaired_restores_a_name_claude_code_made_a_slug_of(name, slug):
    """The slugs are the ones measured with Claude Code 2.1.345."""
    hook = _load_hook()
    meant = f"---\nname: {name}\ntype: user\ndescription: d\n---\nBody.\n"
    disk = _cc_rewrote(meant).replace('name: ""', f"name: {slug}")
    fm, _body = frontmatter.parse(hook.repaired(disk, meant))
    assert (fm["name"], fm["type"]) == (frontmatter.parse(meant)[0]["name"], "user")


def test_repaired_keeps_a_different_name_written_later():
    hook = _load_hook()
    meant = "---\nname: Old Name\ntype: user\ndescription: d\n---\nBody.\n"
    disk = _cc_rewrote(meant).replace('name: ""', "name: new-name")
    assert hook.repaired(disk, meant) == disk


def test_repaired_keeps_a_name_added_later_to_a_memory_meant_without_one():
    hook = _load_hook()
    meant = "---\ntype: user\ndescription: d\n---\nBody.\n"
    disk = _cc_rewrote(meant).replace('name: ""', "name: none")
    assert hook.repaired(disk, meant) == disk
