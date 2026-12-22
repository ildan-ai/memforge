"""MEMORY.md layout and the over-cap warning."""

from __future__ import annotations

import shlex
from pathlib import Path

from memforge import frontmatter
from memforge.cli import index_gen


def _note(folder: Path, name: str, topic: str) -> None:
    fm = {"name": name, "description": f"about {name}", "type": "project", "tags": [f"topic:{topic}"]}
    (folder / f"{name}.md").write_text(frontmatter.render(fm, "x\n"), encoding="utf-8")


def test_over_the_cap_still_writes_and_says_how_to_shrink(tmp_path, capsys):
    for i in range(185):
        _note(tmp_path, f"n{i:03}", "big")

    assert index_gen.process(tmp_path, "write") == 0

    assert len((tmp_path / "MEMORY.md").read_text().splitlines()) > 180
    err = capsys.readouterr().err
    assert "over the 180-line cap" in err and "big (185)" in err
    assert f"memory-rollup --path {shlex.quote(str(tmp_path))} sweep" in err


def test_under_the_cap_says_nothing(tmp_path, capsys):
    _note(tmp_path, "a", "one")
    assert index_gen.process(tmp_path, "write") == 0
    assert capsys.readouterr().err == ""


def test_single_pointer_topics_share_one_section(tmp_path):
    for name, topic in (("a", "alpha"), ("b", "beta"), ("c", "gamma"), ("d", "gamma")):
        _note(tmp_path, name, topic)

    assert index_gen.process(tmp_path, "write") == 0

    text = (tmp_path / "MEMORY.md").read_text()
    assert text.endswith(
        "## topic:gamma\n- [c](c.md): about c\n- [d](d.md): about d\n\n"
        "## Other topics\n- [a](a.md): about a\n- [b](b.md): about b\n"
    )


def test_a_lone_single_pointer_topic_keeps_its_name(tmp_path):
    _note(tmp_path, "a", "alpha")
    assert index_gen.process(tmp_path, "write") == 0
    assert "## topic:alpha\n- [a](a.md)" in (tmp_path / "MEMORY.md").read_text()
