"""The suite cannot reach a model program installed on the machine."""

from __future__ import annotations

import os

from memforge._programs import find_program
from memforge.cli._llm_dispatch import _LOCAL_EXECUTABLES

from tests._model_guard import without_model_programs


def test_no_model_program_is_on_the_suite_path():
    found = {name: find_program(name) for name in sorted(_LOCAL_EXECUTABLES)}

    assert {name: path for name, path in found.items() if path} == {}


def test_a_folder_with_a_model_program_keeps_only_its_other_tools(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("ollama", "other"):
        (tools / name).write_text("", encoding="utf-8")

    kept = without_model_programs(str(tools), str(tmp_path))

    # Without the right to make links, Windows gets an empty folder.
    assert os.listdir(kept) == ["other"] or (os.name == "nt" and os.listdir(kept) == [])
    assert without_model_programs(kept, str(tmp_path)) == kept
