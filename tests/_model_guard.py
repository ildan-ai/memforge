"""Keep the local model programs installed on this machine out of the suite.

``memory-dedup`` and ``memforge detect`` start the first model program they find
on PATH, so on a developer machine a test that names no dispatcher would run a
real model. A test that wants one puts its own stand-in on PATH.
"""

from __future__ import annotations

import os
import tempfile

from memforge.cli._llm_dispatch import _LOCAL_EXECUTABLES


def is_model_program(filename: str) -> bool:
    name = filename.lower()
    if os.name == "nt":
        stem, extension = os.path.splitext(name)
        if extension in (".com", ".exe", ".bat", ".cmd"):
            name = stem
    return name in _LOCAL_EXECUTABLES


def without_model_programs(folder: str, mirrors: str) -> str:
    """``folder`` itself when it holds no model program, else a new folder under
    ``mirrors`` that links to everything in it except those programs, so the
    other tools there stay usable. Where links cannot be made, they are left
    out as well."""
    try:
        names = os.listdir(folder)
    except OSError:
        return folder
    if not any(is_model_program(name) for name in names):
        return folder
    mirror = tempfile.mkdtemp(dir=mirrors)
    for name in names:
        if not is_model_program(name):
            try:
                os.symlink(os.path.join(folder, name), os.path.join(mirror, name))
            except OSError:
                pass
    return mirror
