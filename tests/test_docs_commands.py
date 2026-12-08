"""Every `memforge` subcommand, console script and flag the docs show must exist.

The docs are what a user types.  A command that was renamed, never wired in, or
mistyped in a doc fails here, not on the user's machine.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from memforge.cli import _dispatch, _removed

ROOT = Path(__file__).resolve().parents[1]
DOCS = (
    "README.md",
    "docs/quickstart.md",
    "docs/migrating-to-2.0.md",
    "docs/team-bootstrap.md",
)

_FENCE = re.compile(r"```[a-z]*\n(.*?)```", re.S)
_INLINE = re.compile(r"`([^`\n]+)`")
_SUB = re.compile(r"^(?:\$ )?memforge ([a-z][a-z-]*)\b(.*)$")
_SCRIPT = re.compile(r"^(?:\$ )?((?:memory|memforge)-[a-z][a-z-]*|agents-md-gen)(?=\s|$)")
_FLAG = re.compile(r"(?<![\w-])--[a-z][a-z-]*")


def _spans(text: str) -> list[str]:
    """Command-shaped spans: each line of a fenced block and each inline code span."""
    spans: list[str] = []
    for block in _FENCE.findall(text):
        spans.extend(line.strip() for line in block.splitlines())
    prose = _FENCE.sub("", text)
    spans.extend(m.strip() for m in _INLINE.findall(prose))
    return spans


def _commands(text: str) -> tuple[list[tuple[str, list[str]]], list[str]]:
    """The (subcommand, flags) pairs and the console-script names a text shows."""
    subs: list[tuple[str, list[str]]] = []
    scripts: list[str] = []
    for span in _spans(text):
        # What follows a `#` in a shell line is a comment, not part of the command.
        command = span.split("  #")[0]
        found = _SUB.match(command)
        if found:
            subs.append((found.group(1), _FLAG.findall(found.group(2))))
            continue
        script = _SCRIPT.match(command)
        if script:
            scripts.append(script.group(1))
    return subs, scripts


def _console_scripts() -> set[str]:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    section = re.search(r"^\[project\.scripts\]\s*$(.*?)(?=^\[|\Z)", text, re.S | re.M)
    return set(re.findall(r'^([a-z][a-z-]*)\s*=\s*"', section.group(1), re.M))


def _help(sub: str, capsys) -> str:
    capsys.readouterr()
    with pytest.raises(SystemExit):
        _dispatch.main([sub, "--help"])
    return capsys.readouterr().out


def test_the_extractor_finds_a_wrong_command_and_a_wrong_flag():
    sample = (
        "```bash\n"
        "memforge frobnicate --nope   # a comment\n"
        "memory-nonesuch --path .\n"
        "```\n"
        "Run `memforge migrate --dry-run` first.\n"
        "A commit message `memforge: resolve topic` is not a command.\n"
    )
    subs, scripts = _commands(sample)
    assert subs == [("frobnicate", ["--nope"]), ("migrate", ["--dry-run"])]
    assert scripts == ["memory-nonesuch"]


@pytest.mark.parametrize("doc", DOCS)
def test_every_command_a_doc_shows_exists(doc, capsys):
    path = ROOT / doc
    if not path.is_file():
        pytest.skip(f"{doc} is not in this tree")
    subs, scripts = _commands(path.read_text(encoding="utf-8"))
    known = set(_dispatch.build_parser()._subparsers._group_actions[0].choices)
    removed = set(_removed.REMOVED_COMMANDS)
    for name, flags in subs:
        assert name in known | removed, f"{doc}: `memforge {name}` is not a command"
        if name in removed or not flags:
            continue
        shown = _help(name, capsys)
        for flag in flags:
            assert flag in shown, f"{doc}: `memforge {name}` has no {flag}"
    declared = _console_scripts()
    for script in scripts:
        assert script in declared, f"{doc}: `{script}` is not a console script"


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        ("README.md", {"sync", "init-store", "migrate", "export", "okf-check", "okf-project"}),
        ("docs/quickstart.md", {"sync", "init-store", "migrate", "export", "okf-check", "okf-project"}),
        ("docs/migrating-to-2.0.md", {"migrate", "export"}),
    ],
)
def test_the_docs_show_the_commands_they_should(doc, expected):
    path = ROOT / doc
    if not path.is_file():
        pytest.skip(f"{doc} is not in this tree")
    subs, _ = _commands(path.read_text(encoding="utf-8"))
    assert expected <= {name for name, _ in subs}