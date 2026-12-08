"""Tests for ``memforge.cli.okf_check`` (the okf-check subcommand).

Tests exercise the four public functions: ``main``, ``check_dir``,
``detect_scope`` and ``register``, against synthetic OKF bundles.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from memforge.cli.okf_check import (
    cmd,
    detect_scope,
    main,
    register,
)
from memforge.export import export_okf

from tests.export_support import build_store, mem


# ---------------------------------------------------------------------------
# Helper: build a synthetic store, export it, return the export folder.
# ---------------------------------------------------------------------------


def _good_export(tmp_path: Path) -> Path:
    """Build a store with two public memories and one restricted memory,
    export (tier=\"public\") to *tmp_path* / \"out\", and return that folder.
    """
    store = tmp_path / "store"
    build_store(
        store,
        {
            "alpha.md": mem(
                "mem-2026-01-01-alpha-note",
                tier="index",
                body="Alpha body.\n",
            ),
            "beta.md": mem(
                "mem-2026-01-02-beta-note",
                tier="index",
                body="Beta body.\n",
            ),
            "gamma.md": mem(
                "mem-2026-01-03-gamma-note",
                sens="restricted",
                tier="index",
                body="Gamma body.\n",
            ),
        },
    )
    out = tmp_path / "out"
    export_okf(store, out, tier="public")
    return out


# ===================================================================
# 1. clean export
# ===================================================================


def test_clean_export(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    out = _good_export(tmp_path)
    rc = main([str(out)])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == "okf-check: ok (scope=export)\n"
    assert captured.err == ""


# ===================================================================
# 2. detect_scope
# ===================================================================


def test_detect_scope_export(tmp_path: Path) -> None:
    out = _good_export(tmp_path)
    assert detect_scope(out) == "export"


def test_detect_scope_store(tmp_path: Path) -> None:
    out = _good_export(tmp_path)
    index = out / "index.md"
    raw = index.read_bytes()
    text = raw.decode("utf-8")
    text = text.replace("x-memforge-scope: export", "x-memforge-scope: local-store")
    index.write_bytes(text.encode("utf-8"))
    assert detect_scope(out) == "store"


def test_detect_scope_no_index(tmp_path: Path) -> None:
    folder = tmp_path / "noindex"
    folder.mkdir()
    assert detect_scope(folder) == "store"


# ===================================================================
# 3. tamper cases (each on a fresh export)
# ===================================================================


def test_tamper_owner_key(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Add ``owner: team`` inside alpha.md frontmatter."""
    out = _good_export(tmp_path)
    alpha = out / "alpha.md"
    raw = alpha.read_bytes()
    text = raw.decode("utf-8")
    # Insert ``owner: team`` after the opening ``---``
    assert text.startswith("---\n")
    text = "---\nowner: team\n" + text[4:]
    alpha.write_bytes(text.encode("utf-8"))
    rc = main([str(out)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "export output_keys=1" in captured.out
    last_line = captured.out.rstrip("\n").splitlines()[-1]
    assert re.fullmatch(
        r"okf-check: failed \(scope=export\) \d+ problems", last_line
    )


def test_tamper_stray_file(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Add a stray ``notes.txt``."""
    out = _good_export(tmp_path)
    (out / "notes.txt").write_bytes(b"stray")
    rc = main([str(out)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "export output_files=1" in captured.out


def test_tamper_dlp(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """Put an AWS access key in beta.md body."""
    out = _good_export(tmp_path)
    beta = out / "beta.md"
    raw = beta.read_bytes()
    text = raw.decode("utf-8")
    text += "\nAKIAIOSFODNN7EXAMPLE\n"
    beta.write_bytes(text.encode("utf-8"))
    rc = main([str(out)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "export output_dlp=1" in captured.out
    assert "AKIAIOSFODNN7EXAMPLE" not in captured.out
    assert "AKIAIOSFODNN7EXAMPLE" not in captured.err


def test_tamper_unknown_uid(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Put a uid token not in the bundle inside a body."""
    out = _good_export(tmp_path)
    beta = out / "beta.md"
    raw = beta.read_bytes()
    text = raw.decode("utf-8")
    text += "\nmem-2026-09-09-not-in-bundle\n"
    beta.write_bytes(text.encode("utf-8"))
    rc = main([str(out)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "export output_uid=1" in captured.out
    assert "mem-2026-09-09-not-in-bundle" not in captured.out


# ===================================================================
# 4. marker removed
# ===================================================================


def test_marker_removed_no_flag(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Rewrite root index.md without x-memforge-scope line and put an
    unknown uid token in alpha.md.  Without ``--export`` the scope is
    ``store`` so no export checks run.
    """
    out = _good_export(tmp_path)
    # Remove x-memforge-scope line from root index.md
    index = out / "index.md"
    raw = index.read_bytes()
    lines = raw.decode("utf-8").splitlines(keepends=True)
    lines = [ln for ln in lines if "x-memforge-scope" not in ln]
    index.write_bytes("".join(lines).encode("utf-8"))
    # Put an unknown uid token into alpha.md
    alpha = out / "alpha.md"
    a_raw = alpha.read_bytes()
    a_text = a_raw.decode("utf-8")
    a_text += "\nmem-2026-09-09-not-in-bundle\n"
    alpha.write_bytes(a_text.encode("utf-8"))
    rc = main([str(out)])
    assert rc == 0
    captured = capsys.readouterr()
    assert "output_uid" not in captured.out


def test_marker_removed_with_export_flag(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Same setup but with ``--export`` flag forces export checks."""
    out = _good_export(tmp_path)
    index = out / "index.md"
    raw = index.read_bytes()
    lines = raw.decode("utf-8").splitlines(keepends=True)
    lines = [ln for ln in lines if "x-memforge-scope" not in ln]
    index.write_bytes("".join(lines).encode("utf-8"))
    alpha = out / "alpha.md"
    a_raw = alpha.read_bytes()
    a_text = a_raw.decode("utf-8")
    a_text += "\nmem-2026-09-09-not-in-bundle\n"
    alpha.write_bytes(a_text.encode("utf-8"))
    rc = main([str(out), "--export"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "export output_uid=1" in captured.out
    assert "export output_scope=1" in captured.out


# ===================================================================
# 5. store scope
# ===================================================================


def test_store_scope_ok(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Clean export with root scope changed to local-store -> exit 0."""
    out = _good_export(tmp_path)
    index = out / "index.md"
    raw = index.read_bytes()
    text = raw.decode("utf-8")
    text = text.replace("x-memforge-scope: export", "x-memforge-scope: local-store")
    index.write_bytes(text.encode("utf-8"))
    rc = main([str(out)])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == "okf-check: ok (scope=store)\n"


def test_store_scope_okf_failure(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Clean export with scope changed to local-store and okf_version removed -> exit 1."""
    out = _good_export(tmp_path)
    index = out / "index.md"
    raw = index.read_bytes()
    text = raw.decode("utf-8")
    text = text.replace("x-memforge-scope: export", "x-memforge-scope: local-store")
    lines = [ln for ln in text.splitlines(keepends=True) if "okf_version" not in ln]
    index.write_bytes("".join(lines).encode("utf-8"))
    rc = main([str(out)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "okf okf_version_missing index.md:1\n" in captured.out
    last_line = captured.out.rstrip("\n").splitlines()[-1]
    assert last_line.startswith("okf-check: failed (scope=store)")


def test_okf_conformance_failure_is_reported(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A conformance failure from check_okf itself is reported in store
    scope.  Create a subfolder with an index.md carrying frontmatter,
    which triggers ``index_frontmatter_in_subfolder``.
    """
    out = _good_export(tmp_path)
    index = out / "index.md"
    raw = index.read_bytes()
    text = raw.decode("utf-8")
    text = text.replace("x-memforge-scope: export", "x-memforge-scope: local-store")
    index.write_bytes(text.encode("utf-8"))
    sub = out / "sub"
    sub.mkdir()
    (sub / "index.md").write_bytes(
        b"---\ntitle: x\n---\n# Sub\n"
    )
    rc = main([str(out)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "okf index_frontmatter_in_subfolder sub/index.md:1\n" in captured.out
    last_line = captured.out.rstrip("\n").splitlines()[-1]
    assert last_line.startswith("okf-check: failed (scope=store)")


# ===================================================================
# 6. root index.md invariants
# ===================================================================


def test_root_index_missing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Folder with one valid memory file but no index.md -> exit 1."""
    bare = tmp_path / "bare"
    bare.mkdir()
    alpha = bare / "alpha.md"
    alpha.write_bytes(
        b"---\nuid: mem-2026-01-01-alpha-note\ntier: index\n---\nAlpha body.\n"
    )
    rc = main([str(bare)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "okf root_index_missing index.md\n" in captured.out


def test_okf_version_mismatch(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Clean export with okf_version changed to 0.2 -> exit 1."""
    out = _good_export(tmp_path)
    index = out / "index.md"
    raw = index.read_bytes()
    text = raw.decode("utf-8")
    text = text.replace("okf_version: \"0.3\"", "okf_version: \"0.2\"")
    index.write_bytes(text.encode("utf-8"))
    rc = main([str(out)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "okf okf_version_mismatch index.md:1\n" in captured.out


# ===================================================================
# 7. hostile root index.md never crashes
# ===================================================================


@pytest.mark.parametrize(
    "blob_id,blob",
    [
        pytest.param("bad_utf8", b"---\nx: \xff\n---\n", id="bad_utf8"),
        pytest.param("bad_yaml", b"---\nx: [unclosed\n---\n# a\n", id="bad_yaml"),
        pytest.param(
            "scalar_frontmatter", b"---\n42\n---\n# a\n", id="scalar_frontmatter"
        ),
        pytest.param(
            "list_frontmatter", b"---\n- a\n---\n", id="list_frontmatter"
        ),
        pytest.param("empty", b"", id="empty"),
    ],
)
@pytest.mark.parametrize(
    "flags",
    [pytest.param([], id="no_flags"), pytest.param(["--export"], id="export_flag")],
)
def test_hostile_root_index_never_crashes(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    blob_id: str,
    blob: bytes,
    flags: list[str],
) -> None:
    (tmp_path / "index.md").write_bytes(blob)
    rc = main([str(tmp_path)] + flags)
    assert rc == 1
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[-1].startswith("okf-check: failed")
    for line in lines:
        assert line.startswith(("okf ", "export ", "okf-check:")), (
            f"unexpected output line: {line!r}"
        )
    assert captured.err == ""


# ===================================================================
# 8. not a folder
# ===================================================================


def test_not_a_folder_missing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rc = main([str(tmp_path / "missing")])
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: not a folder\n"


def test_not_a_folder_is_file(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    f = tmp_path / "afile.txt"
    f.write_bytes(b"content")
    rc = main([str(f)])
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: not a folder\n"


# ===================================================================
# 9. default folder via env variable
# ===================================================================


def test_default_folder_ok(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    out = _good_export(tmp_path)
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(out))
    rc = main([])
    assert rc == 0
    captured = capsys.readouterr()
    assert "okf-check: ok" in captured.out


def test_default_folder_missing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    missing = tmp_path / "nonexistent"
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(missing))
    rc = main([])
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: no memory folder found; pass a folder\n"


# ===================================================================
# 10. output never names memory content
# ===================================================================


def test_output_format_no_content(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """For tamper cases, stdout holds only lines starting with
    ``okf ``, ``export `` or ``okf-check:``.
    """
    out = _good_export(tmp_path)

    # Stray files
    (out / "notes.txt").write_bytes(b"stray")
    (out / "extra.log").write_bytes(b"info")

    rc = main([str(out)])
    assert rc == 1
    captured = capsys.readouterr()
    for line in captured.out.splitlines():
        assert line.startswith(("okf ", "export ", "okf-check:")), (
            f"unexpected output line: {line!r}"
        )


# ===================================================================
# 11. register
# ===================================================================


def test_register() -> None:
    import argparse

    parser = argparse.ArgumentParser(prog="memforge")
    sub = parser.add_subparsers()
    register(sub)
    args = parser.parse_args(["okf-check", "--export", "x"])
    assert args.func is cmd
    assert args.export is True
    assert args.dir == Path("x")