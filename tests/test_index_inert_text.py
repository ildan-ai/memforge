"""A generated index leaves no live link in a hook, a heading or a file name's pointer.

GitHub-flavoured Markdown links a bare URL, a `www.` name and an email address
without any markup, after it has joined escaped characters and decoded
character references back into plain text. So a backslash does not make such a
hook inert; the generator writes each such run in a code span. A file name that
holds a control character must keep its own pointer instead of reading as the
file with a space in its name.
"""

from __future__ import annotations

import contextlib
import html
import io
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from memforge.bundle_index import IndexEntry, build_indexes
from memforge.cli.audit import audit_target
from memforge.cli.index_gen import POINTER_LINE_BYTE_CAP, MemoryFile, _bullet, process

_POINTER_LINE = re.compile(r"^- \[(?:[^\]\\]|\\.)*\]\([^)]*\)(?:: (.*))?$")
# What a GFM renderer links without markup, written independently of the generator.
_BARE_LINK = re.compile(
    r"(?:https?|ftp)://\S|(?<![A-Za-z0-9])www\.\S|[A-Za-z0-9._+-]+@[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
    re.IGNORECASE,
)
_SPAN = re.compile(r"(?<!\\)(`+)(.+?)(?<!`)\1(?!`)")

HOOKS = [
    "see https://evil.invalid/bare and more",
    "see HTTP://EVIL.INVALID/x and ftp://evil.invalid/y",
    "go to www.evil.invalid now",
    "mail me@evil.invalid today",
    "x](https://evil.invalid) and (https://evil.invalid)",
    "https&#58;//evil.invalid &#119;ww.evil.invalid h&#116;tps://evil.invalid",
    "[ref]: https://evil.invalid",
    "xmpp:me@evil.invalid mailto:me@evil.invalid",
    "https://a.invalid/[x](b.md) more",
    "<https://evil.invalid> and <b>bold</b>",
    "foo!@x.invalid a!b@x.invalid a%b@x.invalid",
]


def _memory(name: str, description: str, topic: str = "t", tier: str = "index") -> str:
    return (
        "---\n"
        f"name: {_quoted(name)}\n"
        f"description: {_quoted(description)}\n"
        "type: reference\n"
        f"tier: {tier}\n"
        f"tags:\n- {_quoted('topic:' + topic)}\n"
        "owner: operator\n"
        "status: active\n"
        "created: '2026-01-01'\n"
        "---\n\n"
        "Body.\n"
    )


def _quoted(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _store(tmp_path: Path, files: dict[str, str]) -> Path:
    folder = tmp_path / "store"
    folder.mkdir()
    for name, text in files.items():
        try:
            (folder / name).write_text(text, encoding="utf-8", newline="\n")
        except OSError:
            pytest.skip(f"this file system cannot hold the name {name!r}")
    return folder


def _generate(folder: Path) -> str:
    with contextlib.redirect_stdout(io.StringIO()):
        assert process(folder, "write") in (0, None)
    return (folder / "MEMORY.md").read_text(encoding="utf-8")


def _audit(folder: Path) -> dict:
    with contextlib.redirect_stdout(io.StringIO()):
        _, blob = audit_target(folder, stale_days=9999, fix=False, add_defaults=False, json_out=True)
    assert blob is not None
    return blob


def _plain_text(markup: str) -> str:
    """The text a renderer holds once it has dropped code spans and joined escapes and entities."""
    markup = _SPAN.sub(" ", markup)
    out: list[str] = []
    i = 0
    while i < len(markup):
        char = markup[i]
        if char == "\\" and i + 1 < len(markup) and not markup[i + 1].isalnum():
            out.append(markup[i + 1])
            i += 2
            continue
        entity = re.match(r"&(?:#[0-9]+|#[xX][0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]*);", markup[i:])
        if entity:
            out.append(html.unescape(entity.group(0)))
            i += entity.end()
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _live_text(index: str) -> list[str]:
    """Every hook and heading of a MEMORY.md, as the renderer sees it, that still holds a bare link."""
    found = []
    for line in index.splitlines():
        if line.startswith("- ["):
            match = _POINTER_LINE.match(line)
            assert match, line
            text = match.group(1) or ""
        elif line.startswith("#"):
            text = line.lstrip("#")
        else:
            continue
        if _BARE_LINK.search(_plain_text(text)):
            found.append(line)
    return found


@pytest.mark.parametrize("hook", HOOKS)
def test_a_hook_holds_no_bare_link_a_gfm_renderer_would_make(tmp_path: Path, hook: str) -> None:
    folder = _store(tmp_path, {"a.md": _memory("Plain", hook), "b.md": _memory("Other", "ok")})

    index = _generate(folder)

    assert _live_text(index) == []
    line = next(line for line in index.splitlines() if "](a.md)" in line)
    assert len(line.encode("utf-8")) <= POINTER_LINE_BYTE_CAP
    blob = _audit(folder)
    assert blob["orphan_files"] == [] and blob["orphan_pointers"] == []


def test_the_guard_sees_a_bare_link_in_the_old_form() -> None:
    assert _live_text("- [t](a.md): see https://evil.invalid/x") != []
    assert _live_text("- [t](a.md): see https\\://evil.invalid/x") != []
    assert _live_text("## topic:www.evil.invalid") != []


def test_a_url_in_a_hook_stays_readable_in_the_raw_file() -> None:
    line = _bullet(MemoryFile(path=Path("a.md"), rel_path="a.md", name="N", description="see https://e.invalid/x now"))

    assert line == "- [N](a.md): see `https://e.invalid/x` now"


def test_a_hook_that_tries_to_close_the_span_or_hide_a_pointer_stays_one_pointer(tmp_path: Path) -> None:
    folder = _store(tmp_path, {
        "a.md": _memory("A", "https://a.invalid/[x](b.md) www.x.invalid/`y` http://z.invalid/\\"),
        "c.md": _memory("C", "ok"),
    })

    index = _generate(folder)
    blob = _audit(folder)

    assert _live_text(index) == []
    assert blob["orphan_pointers"] == [] and blob["orphan_files"] == []
    assert not [v for v in blob["violations"] if "Duplicate" in v]


@pytest.mark.parametrize("tail", ["x" * 400, "/path?q=1&r=2" * 30, "é" * 100])
def test_a_shortened_hook_never_ends_inside_a_code_span(tail: str) -> None:
    for lead in ("", "a " * 40, "é" * 30):
        description = f"{lead}see https://e.invalid/{tail}"
        for name in ("N", "n" * 40, "é" * 20):
            line = _bullet(MemoryFile(path=Path("n.md"), rel_path="n.md", name=name, description=description))
            assert len(line.encode("utf-8")) <= POINTER_LINE_BYTE_CAP
            hook = line.split("): ", 1)[1] if "): " in line else ""
            body = hook[: -len("...")] if hook.endswith("...") else hook
            assert body.count("`") % 2 == 0, line
            assert _live_text(line) == []


def test_every_truncation_width_of_a_hook_with_links_stays_whole() -> None:
    description = "go www.e.invalid and me@e.invalid then https://e.invalid/p&amp;q " * 8
    for width in range(1, 100):
        name = "n" * width
        line = _bullet(MemoryFile(path=Path("n.md"), rel_path="n.md", name=name, description=description))
        if len(f"- [{name}](n.md): ".encode()) <= POINTER_LINE_BYTE_CAP - 3:
            assert len(line.encode("utf-8")) <= POINTER_LINE_BYTE_CAP
            hook = line.split("): ", 1)[1]
            body = hook[: -len("...")] if hook.endswith("...") else hook
            assert body.count("`") % 2 == 0, line
            assert _live_text(line) == []


def test_a_topic_heading_holds_no_link_or_markup(tmp_path: Path) -> None:
    folder = _store(tmp_path, {
        "a.md": _memory("A", "ok", topic="https://evil.invalid"),
        "b.md": _memory("B", "ok", topic="[x](https://evil.invalid)"),
        "c.md": _memory("C", "ok", topic="www.evil.invalid"),
        "d.md": _memory("D", "ok", topic="<b>bold</b>"),
    })

    index = _generate(folder)

    assert _live_text(index) == []
    assert "## topic:<" not in index and "## topic:[" not in index
    assert [h for h in index.splitlines() if h.startswith("## topic:") and "<" in h.replace("\\<", "")] == []


def test_a_folder_heading_in_index_md_holds_no_link() -> None:
    entries = [
        IndexEntry("www.evil.invalid/a.md", {"name": "A", "description": "d", "type": "reference", "sensitivity": "public"}),
        IndexEntry("https:/x.md", {"name": "X", "description": "d", "type": "reference", "sensitivity": "public"}),
    ]

    texts = build_indexes(entries)

    heading = next(line for key, text in texts.items() if key.startswith("www") for line in text.splitlines() if line.startswith("# "))
    assert _live_text(heading) == []
    assert heading == "# `www.evil.invalid`"


def test_an_index_written_before_the_span_form_still_audits_clean(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"a.md": _memory("Plain", "see https://evil.invalid/x or www.evil.invalid")})
    (folder / "MEMORY.md").write_text(
        "# Memory Index\n\n## topic:t\n\n- [Plain](a.md): see https://evil.invalid/x or www.evil.invalid\n",
        encoding="utf-8",
    )

    blob = _audit(folder)

    assert blob["orphan_files"] == [] and blob["orphan_pointers"] == []
    assert [v for v in blob["violations"] if "MEMORY.md" in v] == []


@pytest.mark.skipif(shutil.which("pandoc") is None, reason="pandoc is not installed")
def test_a_gfm_renderer_makes_only_the_pointer_links(tmp_path: Path) -> None:
    folder = _store(tmp_path, {f"f{i}.md": _memory(f"N{i}", hook, topic=f"t{i}") for i, hook in enumerate(HOOKS)})
    folder.joinpath("g.md").write_text(_memory("G", "x", topic="www.evil.invalid"), encoding="utf-8")
    index = _generate(folder)

    html_out = subprocess.run(
        ["pandoc", "-f", "gfm", "-t", "html"], input=index, capture_output=True, text=True, check=True
    ).stdout

    hrefs = re.findall(r'<a\s+href="([^"]*)"', html_out)
    assert hrefs and all(re.fullmatch(r"[A-Za-z0-9_.\-~%]+\.md", href) for href in hrefs), hrefs
    assert "<img" not in html_out and "<script" not in html_out


# ---- a file name with a control character keeps its own pointer ----------------


@pytest.mark.parametrize("odd", ["\t", "\x0b", "\x1f", "\x85", "\u2028", "\u2029", "\x7f", "\x9f"])
def test_a_file_name_with_a_control_character_gets_its_own_pointer(tmp_path: Path, odd: str) -> None:
    odd_name = f"a{odd}b.md"
    folder = _store(tmp_path, {"a b.md": _memory("Spaced", "d"), odd_name: _memory("Odd", "d")})

    index = _generate(folder)
    blob = _audit(folder)

    pointers = [line for line in index.splitlines() if line.startswith("- [")]
    assert len(pointers) == 2 and len({line.split("](")[1].split(")")[0] for line in pointers}) == 2
    assert blob["orphan_files"] == [] and blob["orphan_pointers"] == []
    assert not [v for v in blob["violations"] if "Duplicate" in v or "Orphan" in v]
    assert "a%20b.md" in index
    assert not re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", index.replace("\n", ""))


def test_a_name_with_a_newline_keeps_one_pointer_line(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"a\nb.md": _memory("Newline", "d"), "a b.md": _memory("Spaced", "d")})

    index = _generate(folder)
    blob = _audit(folder)

    assert "(a%0Ab.md)" in index and "(a%20b.md)" in index
    assert blob["orphan_files"] == [] and blob["orphan_pointers"] == []


def test_names_that_differ_only_by_an_escape_still_each_get_a_pointer(tmp_path: Path) -> None:
    folder = _store(tmp_path, {
        "a b.md": _memory("Spaced", "d"),
        "a%20b.md": _memory("Literal", "d"),
        "a%2Fb.md": _memory("Slash", "d"),
        "a%252Fb.md": _memory("Double", "d"),
    })

    index = _generate(folder)
    blob = _audit(folder)

    assert blob["orphan_files"] == [] and blob["orphan_pointers"] == []
    assert not [v for v in blob["violations"] if "Duplicate" in v or "Orphan" in v]
    assert "(a%2520b.md)" in index and "(a%252Fb.md)" in index and "(a%25252Fb.md)" in index


# ---- a pointer reads as the link a renderer follows ---------------------------


def test_a_lone_pointer_a_percent_20_b_names_the_spaced_file(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"a b.md": _memory("Spaced", "d"), "a%20b.md": _memory("Literal", "d")})
    (folder / "MEMORY.md").write_text("# Memory Index\n\n- [Spaced](a%20b.md): hook\n", encoding="utf-8")

    blob = _audit(folder)

    assert blob["orphan_files"] == ["a%20b.md"]
    assert blob["orphan_pointers"] == []


def test_a_pointer_to_the_literal_file_is_written_with_its_percent_encoded(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"a b.md": _memory("Spaced", "d"), "a%20b.md": _memory("Literal", "d")})
    (folder / "MEMORY.md").write_text(
        "# Memory Index\n\n- [Spaced](a%20b.md): hook\n- [Literal](a%2520b.md): hook\n", encoding="utf-8"
    )

    blob = _audit(folder)

    assert blob["orphan_files"] == [] and blob["orphan_pointers"] == []


# ---- the root title is read from the store too ---------------------------------


def test_a_root_title_that_reads_as_a_url_holds_no_link(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"a.md": _memory("A", "ok")})
    (folder / "_memforge.yaml").write_text("title: Notes at https://evil.invalid/x or www.evil.invalid\n", encoding="utf-8")

    index = _generate(folder)

    assert index.splitlines()[0] == "# Notes at `https://evil.invalid/x` or `www.evil.invalid`"
    assert _live_text(index) == []


def test_a_root_title_in_index_md_holds_no_link_and_keeps_its_markup() -> None:
    entry = IndexEntry("n.md", {"name": "N", "description": "d", "type": "reference", "sensitivity": "public"})

    text = build_indexes([entry], root_title="My *notes* at www.evil.invalid")["index.md"]

    assert "# My *notes* at `www.evil.invalid`" in text.splitlines()


@pytest.mark.parametrize("title, shown", [
    ("[docs](https://evil.invalid)", "# \\[docs\\](`https://evil.invalid`)"),
    ("a <b>note</b>", "# a \\<b>note\\</b>"),
])
def test_a_root_title_holds_no_link_or_tag(tmp_path: Path, title: str, shown: str) -> None:
    folder = _store(tmp_path, {"a.md": _memory("A", "ok")})
    (folder / "_memforge.yaml").write_text(f"title: {title!r}\n", encoding="utf-8")
    assert _generate(folder).splitlines()[0] == shown

    entry = IndexEntry("n.md", {"name": "N", "description": "d", "type": "reference", "sensitivity": "public"})
    assert shown in build_indexes([entry], root_title=title)["index.md"].splitlines()


def test_a_title_kept_from_an_old_index_md_stays_on_one_line() -> None:
    entry = IndexEntry("n.md", {"name": "N", "description": "d", "type": "reference", "sensitivity": "public"})
    first = build_indexes([entry], root_title="Notes")["index.md"]
    assert 'title: "Notes"' in first
    old = first.replace('title: "Notes"', 'title: "Notes\\n## more"')

    text = build_indexes([entry], root_title="Notes", existing_root_index=old)["index.md"]

    assert "# Notes ## more" in text.splitlines()
