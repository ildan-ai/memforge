"""Names, hooks and paths in a generated index are escaped, and audit reads both forms.

A memory name or description is store text. In `MEMORY.md` it lands inside a
Markdown link, so an unescaped `]`, `<` or backtick could turn it into a live
link, markup or code span, and an unescaped bracket or parenthesis in a file
name broke the pointer audit reads back. `MEMORY.md` and `index.md` share one
escape, hook truncation never splits an escape, the 180-byte line limit holds,
and audit still accepts a `MEMORY.md` written before the escape existed.
"""

from __future__ import annotations

import contextlib
import io
from pathlib import Path

import pytest

from memforge.bundle_index import IndexEntry, build_indexes
from memforge.cli.audit import audit_target
from memforge.cli.index_gen import POINTER_LINE_BYTE_CAP, MemoryFile, _bullet, process

LINK_NAME = "x](https://example.invalid)"


def _memory(name: str, description: str = "A plain hook.", tier: str = "index") -> str:
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "type: reference\n"
        f"tier: {tier}\n"
        "tags:\n"
        "- topic:t\n"
        "owner: operator\n"
        "status: active\n"
        "created: '2026-01-01'\n"
        "---\n\n"
        "Body.\n"
    )


def _quoted(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _generate(folder: Path) -> str:
    with contextlib.redirect_stdout(io.StringIO()):
        assert process(folder, "write") in (0, None)
    return (folder / "MEMORY.md").read_text(encoding="utf-8")


def _audit(folder: Path) -> dict:
    with contextlib.redirect_stdout(io.StringIO()):
        _, blob = audit_target(folder, stale_days=9999, fix=False, add_defaults=False, json_out=True)
    assert blob is not None
    return blob


def _store(tmp_path: Path, files: dict[str, str]) -> Path:
    folder = tmp_path / "store"
    folder.mkdir()
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8", newline="\n")
    return folder


def _pointer_lines(index: str) -> list[str]:
    return [line for line in index.splitlines() if line.startswith("- [")]


def test_awkward_names_and_files_generate_an_index_that_audits_clean(tmp_path: Path) -> None:
    folder = _store(tmp_path, {
        "plain.md": _memory("Plain"),
        "arrays.md": _memory(_quoted("Arrays [draft] notes")),
        "c (1).md": _memory("Copy of c"),
        "link.md": _memory(_quoted(LINK_NAME)),
        "markup.md": _memory(_quoted("a <b>bold</b> `code` and back\\slash")),
    })

    index = _generate(folder)
    blob = _audit(folder)

    assert [v for v in blob["violations"] if "Orphan" in v] == []
    assert blob["orphan_files"] == [] and blob["orphan_pointers"] == []
    assert "- [Copy of c](c%20%281%29.md)" in index
    assert "- [Arrays \\[draft\\] notes](arrays.md)" in index


def test_a_name_cannot_close_the_link_text_or_open_an_outside_link(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"link.md": _memory(_quoted(LINK_NAME))})

    line = _pointer_lines(_generate(folder))[0]

    assert line.startswith("- [x\\](https://example.invalid)](link.md)")
    assert "[x](https://example.invalid)" not in line


def test_markup_in_a_name_and_a_hook_is_escaped(tmp_path: Path) -> None:
    folder = _store(tmp_path, {
        "markup.md": _memory(_quoted("a <b> `c` \\d"), _quoted("see [here](http://example.invalid) <i>now</i> `x`")),
    })

    line = _pointer_lines(_generate(folder))[0]

    assert line == (
        "- [a \\<b> \\`c\\` \\\\d](markup.md): "
        "see \\[here\\](`http://example.invalid`) \\<i>now\\</i> \\`x\\`"
    )


def test_percent_signs_and_spaces_in_a_path_are_encoded(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"100% done.md": _memory("Done")})

    index = _generate(folder)

    assert "- [Done](100%25%20done.md)" in index
    assert _audit(folder)["orphan_files"] == []


@pytest.mark.parametrize(
    "hook",
    ["[" * 400, "\\" * 400, "<`" * 200, "a\\[b" * 100, "é[" * 150],
    ids=["brackets", "backslashes", "angle-backtick", "mixed", "multibyte"],
)
def test_truncation_never_splits_an_escape_and_keeps_the_line_limit(hook: str) -> None:
    for name in ("N", "N [x]", "é" * 30):
        line = _bullet(MemoryFile(path=Path("n.md"), rel_path="n.md", name=name, description=hook))
        assert len(line.encode("utf-8")) <= POINTER_LINE_BYTE_CAP
        assert line.endswith("...")
        body = line[: -len("...")]
        trailing = len(body) - len(body.rstrip("\\"))
        assert trailing % 2 == 0, f"an escape is cut in {line!r}"


def test_every_truncation_width_stays_whole() -> None:
    hook = "x[y\\z<w`" * 60
    for width in range(1, 120):
        name = "n" * width
        line = _bullet(MemoryFile(path=Path("n.md"), rel_path="n.md", name=name, description=hook))
        if len(f"- [{name}](n.md): ".encode()) <= POINTER_LINE_BYTE_CAP - 3:
            assert len(line.encode("utf-8")) <= POINTER_LINE_BYTE_CAP
            body = line[: -len("...")] if line.endswith("...") else line
            assert (len(body) - len(body.rstrip("\\"))) % 2 == 0


def test_index_md_and_memory_md_escape_the_same_characters() -> None:
    name = "a [b] <c> `d` \\e"
    entry = IndexEntry("n.md", {"name": name, "description": "d", "type": "reference", "sensitivity": "public"})
    listing = build_indexes([entry])["index.md"]

    line = _bullet(MemoryFile(path=Path("n.md"), rel_path="n.md", name=name, description=""))

    assert "[a \\[b\\] \\<c> \\`d\\` \\\\e](n.md)" in listing
    assert line == "- [a \\[b\\] \\<c> \\`d\\` \\\\e](n.md)"


def test_audit_reads_a_memory_md_written_before_the_escape(tmp_path: Path) -> None:
    folder = _store(tmp_path, {
        "plain.md": _memory("Plain"),
        "angle.md": _memory(_quoted("a <b> `c`")),
        "back.md": _memory(_quoted("ends with a slash \\")),
        "unicode.md": _memory("Café"),
    })
    (folder / "MEMORY.md").write_text(
        "# Memory Index\n\n"
        "- [Plain](plain.md): hook\n"
        "- [a <b> `c`](angle.md): hook\n"
        "- [ends with a slash \\](back.md): hook\n"
        "- [Café](unicode.md): hook\n",
        encoding="utf-8",
    )

    blob = _audit(folder)

    assert [v for v in blob["violations"] if "Orphan" in v] == []


def test_audit_reads_the_escaped_form_and_still_reports_a_real_orphan(tmp_path: Path) -> None:
    folder = _store(tmp_path, {
        "c (1).md": _memory("Copy"),
        "arrays.md": _memory(_quoted("Arrays [draft]")),
        "lost.md": _memory("Lost"),
    })
    (folder / "MEMORY.md").write_text(
        "# Memory Index\n\n"
        "- [Copy](c%20%281%29.md): hook\n"
        "- [Arrays \\[draft\\]](arrays.md): hook\n",
        encoding="utf-8",
    )

    blob = _audit(folder)

    assert blob["orphan_files"] == ["lost.md"]
    assert blob["orphan_pointers"] == []


def test_audit_reports_a_pointer_to_a_file_that_is_not_there(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"plain.md": _memory("Plain")})
    (folder / "MEMORY.md").write_text(
        "# Memory Index\n\n- [Plain](plain.md): hook\n- [Gone \\[x\\]](gone%20file.md): hook\n",
        encoding="utf-8",
    )

    blob = _audit(folder)

    assert blob["orphan_pointers"] == ["gone file.md"]


def test_top_level_detail_file_needs_no_pointer(tmp_path: Path) -> None:
    folder = _store(tmp_path, {
        "plain.md": _memory("Plain"),
        "deep.md": _memory("Deep", tier="detail"),
    })

    index = _generate(folder)
    blob = _audit(folder)

    assert "deep.md" not in index
    assert blob["orphan_files"] == []
    assert [v for v in blob["violations"] if "deep.md" in v] == []


def test_top_level_index_file_without_a_pointer_is_still_an_orphan(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"plain.md": _memory("Plain"), "other.md": _memory("Other")})
    (folder / "MEMORY.md").write_text("# Memory Index\n\n- [Plain](plain.md): hook\n", encoding="utf-8")

    assert _audit(folder)["orphan_files"] == ["other.md"]


def test_a_raw_pointer_to_a_file_with_a_percent_escape_in_its_name_passes(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"a%20b.md": _memory("One"), "50%41.md": _memory("Two")})
    (folder / "MEMORY.md").write_text(
        "# Memory Index\n\n- [One](a%20b.md): hook\n- [Two](50%41.md): hook\n", encoding="utf-8"
    )

    blob = _audit(folder)

    assert blob["orphan_files"] == [] and blob["orphan_pointers"] == []


def test_files_named_a_b_and_a_percent_20_b_each_need_their_own_pointer(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"a b.md": _memory("Spaced"), "a%20b.md": _memory("Literal")})

    index = _generate(folder)
    clean = _audit(folder)
    (folder / "MEMORY.md").write_text(
        "# Memory Index\n\n- [Spaced](a%20b.md): hook\n", encoding="utf-8"
    )
    one_pointer = _audit(folder)

    assert "(a%20b.md)" in index and "(a%2520b.md)" in index
    assert clean["orphan_files"] == [] and clean["orphan_pointers"] == []
    assert len(one_pointer["orphan_files"]) == 1


def test_an_older_index_with_both_a_b_and_a_percent_20_b_audits_clean(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"a b.md": _memory("Spaced"), "a%20b.md": _memory("Literal")})
    (folder / "MEMORY.md").write_text(
        "# Memory Index\n\n- [Literal](a%20b.md): hook\n- [Spaced](a b.md): hook\n", encoding="utf-8"
    )

    blob = _audit(folder)

    assert blob["orphan_files"] == [] and blob["orphan_pointers"] == []


def test_two_pointers_that_name_one_file_are_a_duplicate(tmp_path: Path) -> None:
    folder = _store(tmp_path, {"a b.md": _memory("Spaced")})
    (folder / "MEMORY.md").write_text(
        "# Memory Index\n\n- [One](a b.md): hook\n- [Two](a%20b.md): hook\n", encoding="utf-8"
    )

    blob = _audit(folder)

    assert "Duplicate pointer in MEMORY.md: a b.md" in blob["violations"]


@pytest.mark.parametrize("line", ["- " + "[" * 40000, "- " + "[a](x.md" * 20000, "- [" + "\\" * 40000,
                                  "- [" + "\\[" * 40000],
                         ids=["brackets", "open-paths", "backslashes", "escaped-brackets"])
def test_a_hostile_line_is_scanned_in_linear_time(line: str) -> None:
    import time

    from memforge.cli.audit import _pointer_paths

    started = time.perf_counter()
    _pointer_paths(line)

    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize("line, paths", [
    ("- [b[](ax.md): hook", ["ax.md"]),
    ("- [a [b](x.md): hook", ["x.md"]),
    ("- [ends with a slash \\](back.md): hook", ["back.md"]),
    ("- [Arrays \\[draft\\] notes](a.md): hook", ["a.md"]),
    ("- [One](a.md): [Two](b.md)", ["a.md", "b.md"]),
])
def test_both_pointer_forms_are_read_as_they_were_written(line: str, paths: list[str]) -> None:
    from memforge.cli.audit import _pointer_paths

    assert _pointer_paths(line) == paths
