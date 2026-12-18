"""Folder-format recognition and pure 1.0 <-> 2.0 per-file conversion.

SPEC.md §"Migration operation (v2.0.0+)": the Recognition
subsection, and Commit prefixes.  ``folder_format`` reads
``.memforge/config.yaml`` the same bounded way ``load_config`` does.
``to_2_0`` and ``to_1_0`` convert one memory's frontmatter between the two
canonical forms.  ``values_equal_by_meaning`` is the "compared by meaning"
check.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any

from memforge.bundle import (
    PREFIXED_KEYS,
    canonical_frontmatter,
    project_okf,
    read_memory,
)
from memforge.constants import FOLDER_FORMAT_MAJOR
from memforge.frontmatter import MAX_FRONTMATTER_BYTES, load_bounded

try:
    import yaml
except ImportError as e:  # pragma: no cover
    raise ImportError(
        "PyYAML is required for memforge.bundle_migrate. "
        "Install with: pip install PyYAML"
    ) from e


class FolderFormatError(ValueError):
    """The folder's ``spec_version`` cannot be recognised or is unsupported."""


#: Regex matching a valid version string: digits, optionally ``.digits`` once or
#: twice, optionally a SemVer pre-release (``-`` then ``[0-9A-Za-z.-]+``) and
#: optionally a SemVer build (``+`` then ``[0-9A-Za-z.-]+``), with nothing else.
_VERSION_RE = re.compile(
    r"(\d+)(?:\.\d+){0,2}?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)


def _parse_spec_version(loaded: Any) -> int | None:
    """Return the major version of ``spec_version``, or ``None`` for 1.x.

    Returns ``None`` when:
    - the key is missing
    - the value is ``None``

    Returns an int when:
    - the value is already an ``int`` (``2`` → major ``2``)
    - the value is a ``str`` whose full content is a valid version string
      (``"2"``, ``"2.0"``, ``"2.0.0"``, ``"2.0.0-rc.1"``, ``"2.0.0+build.5"``
      → major ``2``)

    Raises ``FolderFormatError`` when the value cannot be parsed as a version:
    - value is a ``float`` (``2.5``)
    - value is a ``bool`` (``True`` / ``False``)
    - value is a ``list``, ``dict`` or other type
    - value is a ``str`` that does not match the full version pattern
      (``"abc"``, ``"2garbage"``, ``"2.0.0garbage"``, ``"2.0.0.0"``,
      ``" 2"``, ``"2."``, ``""``)

    A major version above 2 also raises ``FolderFormatError``.
    """
    if loaded is None:
        return None

    if isinstance(loaded, bool):
        raise FolderFormatError(
            f"spec_version must be a version string or integer, got bool ({loaded!r}); "
            "fix .memforge/config.yaml"
        )

    if isinstance(loaded, int):
        major = loaded
    elif isinstance(loaded, str):
        if not loaded:
            raise FolderFormatError(
                f"spec_version {loaded!r} is not a valid version string; "
                "fix .memforge/config.yaml"
            )
        m = _VERSION_RE.fullmatch(loaded)
        if m is None:
            raise FolderFormatError(
                f"spec_version {loaded!r} is not a valid version string; "
                "fix .memforge/config.yaml"
            )
        major = int(m.group(1))
    elif isinstance(loaded, float):
        raise FolderFormatError(
            f"spec_version must be a version string or integer, got float ({loaded!r}); "
            "fix .memforge/config.yaml"
        )
    else:
        raise FolderFormatError(
            f"spec_version has an unexpected type {type(loaded).__name__} ({loaded!r}); "
            "fix .memforge/config.yaml"
        )

    if major > FOLDER_FORMAT_MAJOR:
        raise FolderFormatError(
            f"spec_version {major} needs a newer MemForge: this tool reads folder format "
            f"{FOLDER_FORMAT_MAJOR}.x; upgrade the package"
        )
    if major >= FOLDER_FORMAT_MAJOR:
        return major
    return None


def folder_format(folder: Path) -> str:
    """Detect the format of a MemForge folder.

    Reads ``<folder>/.memforge/config.yaml`` raw, the same bounded way
    ``load_config`` does: reads at most ``MAX_FRONTMATTER_BYTES + 1`` bytes,
    decodes UTF-8, loads with ``load_bounded``.

    Returns ``"1.x"`` or ``"2.0"``.

    Raises
    ------
    FolderFormatError
        When the value cannot be parsed or the major version is above 2.
    """
    config_path = folder / ".memforge" / "config.yaml"

    try:
        # Opened without blocking and checked once opened: a pipe put where the
        # config should be must not hold the tool, and a link to nothing is a
        # config that cannot be read, not a missing one.
        fd = os.open(config_path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise FolderFormatError(f"cannot read {config_path}: not a regular file")
            head = f.read(MAX_FRONTMATTER_BYTES + 1)
    except FileNotFoundError as exc:
        if os.path.islink(config_path):
            raise FolderFormatError(f"cannot read {config_path}: {exc}") from exc
        return "1.x"
    except OSError as exc:
        raise FolderFormatError(
            f"cannot read {config_path}: {exc}"
        ) from exc

    if len(head) > MAX_FRONTMATTER_BYTES:
        raise FolderFormatError(
            f".memforge/config.yaml is over the {MAX_FRONTMATTER_BYTES}-byte limit; "
            "fix .memforge/config.yaml"
        )

    try:
        text = head.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FolderFormatError(
            f".memforge/config.yaml is not valid UTF-8 ({exc}); "
            "fix .memforge/config.yaml"
        ) from exc

    try:
        raw = load_bounded(text)
    except yaml.YAMLError as exc:
        raise FolderFormatError(
            f".memforge/config.yaml cannot be parsed ({exc}); "
            "fix .memforge/config.yaml"
        ) from exc

    if not isinstance(raw, dict):
        raise FolderFormatError(
            f".memforge/config.yaml must contain a mapping, got {type(raw).__name__}; "
            "fix .memforge/config.yaml"
        )

    sv = raw.get("spec_version")
    major = _parse_spec_version(sv)
    if major is None:
        return "1.x"
    return "2.0"


def to_2_0(
    fm: dict,
    *,
    superseded_by_path: str | None = None,
    competing_claim: bool = False,
) -> dict:
    """Convert one memory's frontmatter from 1.0 (or mixed) to canonical 2.0 form.

    Parameters
    ----------
    fm:
        The frontmatter mapping (already parsed).
    superseded_by_path:
        Passed through to :func:`project_okf`.  The replacement's bundle
        path; written only when the status projects to ``deprecated``.
    competing_claim:
        Passed through to :func:`project_okf`.  When ``True`` the projected
        ``status`` becomes ``draft`` for live members.

    Returns
    -------
    dict
        The canonical 2.0 frontmatter.

    Raises
    ------
    ValueError
        When ``fm`` has an ``access_label_conflict`` (``r.unreadable``)
        or a BLOCKER finding.
    """
    r = read_memory(fm)
    if r.unreadable:
        raise ValueError("access label conflict: cannot migrate an unreadable memory")
    for f in r.findings:
        if f.level == "BLOCKER":
            raise ValueError(f"BLOCKER finding {f.code!r} on key {f.key!r}")
    okf = project_okf(r, superseded_by_path=superseded_by_path, competing_claim=competing_claim)
    return canonical_frontmatter(r, okf)


def to_1_0(fm: dict) -> dict:
    """Convert one memory's frontmatter from 2.0 (or mixed) to 1.0 form.

    This is the per-file revert operation.

    Parameters
    ----------
    fm:
        The frontmatter mapping (already parsed).

    Returns
    -------
    dict
        The 1.0-form frontmatter.

    Raises
    ------
    ValueError
        When ``fm`` has an ``access_label_conflict`` (``r.unreadable``)
        or a BLOCKER finding.
    """
    r = read_memory(fm)
    if r.unreadable:
        raise ValueError("access label conflict: cannot migrate an unreadable memory")
    for f in r.findings:
        if f.level == "BLOCKER":
            raise ValueError(f"BLOCKER finding {f.code!r} on key {f.key!r}")

    result: dict[str, Any] = {}

    # Order per spec: name, description, type, then the other MemForge keys
    # in PREFIXED_KEYS order, sensitivity, access, tags, stale_after, legacy,
    # then unknown keys in their original order.

    # -- name -----------------------------------------------------------------
    if "name" in r.values:
        result["name"] = r.values["name"]

    # -- description ----------------------------------------------------------
    if "description" in r.values:
        result["description"] = r.values["description"]

    # -- type -----------------------------------------------------------------
    if "type" in r.values:
        result["type"] = r.values["type"]

    # -- MemForge keys: write each under its bare 1.0 name -------------------
    for bare_name in PREFIXED_KEYS:
        if bare_name in ("name", "description", "type"):
            continue
        if bare_name in r.values:
            result[bare_name] = r.values[bare_name]

    # -- sensitivity (explicit, as computed by the reader) --------------------
    result["sensitivity"] = r.sensitivity

    # -- access when present -------------------------------------------------
    if r.access is not None:
        result["access"] = r.access

    # -- tags -----------------------------------------------------------------
    if "tags" in r.values:
        result["tags"] = r.values["tags"]

    # -- stale_after when present --------------------------------------------
    if "stale_after" in r.values:
        result["stale_after"] = r.values["stale_after"]

    # -- legacy keys ---------------------------------------------------------
    result.update(r.legacy)

    # -- unknown keys in their original order --------------------------------
    for key in r.unknown:
        result[key] = r.values[key]

    return result


def values_equal_by_meaning(a: dict, b: dict) -> bool:
    """True when ``read_memory(a)`` and ``read_memory(b)`` give equal values,
    sensitivity and access.

    This is the "compared by meaning" check for migration commits.
    """
    ra = read_memory(a)
    rb = read_memory(b)
    return ra.values == rb.values and ra.sensitivity == rb.sensitivity and ra.access == rb.access