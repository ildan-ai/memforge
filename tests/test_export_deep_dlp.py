"""Tests for the deep DLP (detect-secrets) layer in export_okf.

Every test builds its own store under tmp_path and exports to
tmp_path / "out".  The deep DLP runs only for public-tier exports;
internal-tier exports never need detect-secrets.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest

from memforge._programs import find_program
from memforge.cli.dlp_scan import _DeepScanFailed, Finding
from memforge.cli.export import main
from memforge.export import export_okf, ExportError
import memforge.export as mf_export

from tests.export_support import mem, build_store, read_tree, tree_text


# ---------------------------------------------------------------------------
# Secrets (synthetic, assembled from parts; flagged by detect-secrets but NOT
# by the built-in patterns in _dlp_clean).
# ---------------------------------------------------------------------------

AWS_KEY = "aws_access_key_id = " + "AKIA" + "QA7E2ETESTKEY" + "Z4XW"
BASIC_AUTH = "https://admin:" + "SuperS3cretPass99" + "@db.example.com/x"
AZURE_KEY = (
    "AccountKey="
    + base64.b64encode(bytes(range(7, 71))).decode("ascii")
)

SECRETS = [
    pytest.param(AWS_KEY, "QA7E2ETESTKEY", id="aws"),
    pytest.param(BASIC_AUTH, "SuperS3cretPass99", id="basic_auth"),
    pytest.param(
        AZURE_KEY,
        base64.b64encode(bytes(range(7, 71))).decode("ascii")[:24],
        id="azure",
    ),
]


# ---------------------------------------------------------------------------
# Module-level skip for tests that expect a real scan.
# ---------------------------------------------------------------------------

DEEP = find_program("detect-secrets") is not None
needs_deep = pytest.mark.skipif(not DEEP, reason="detect-secrets is not installed")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _no_program(monkeypatch, tmp_path):
    """Make detect-secrets unfindable."""
    emptybin = tmp_path / "emptybin"
    emptybin.mkdir()
    monkeypatch.setenv("PATH", str(emptybin))


def _store(tmp_path, mems):
    """Build a store under tmp_path / "store" and return its path."""
    return build_store(tmp_path / "store", mems, two_oh=False)


# ---------------------------------------------------------------------------
# 1.  Public export leaves out each deep secret
# ---------------------------------------------------------------------------


@needs_deep
@pytest.mark.parametrize("secret,distinctive", SECRETS)
def test_public_export_leaves_out_each_deep_secret(
    tmp_path, secret, distinctive
):
    """A memory holding a detect-secrets-only flag is left out with 'dlp'."""
    store = _store(tmp_path, {
        "clean.md": mem("mem-2026-01-01-clean-note", "clean"),
        "leak.md": mem(
            "mem-2026-01-02-leak-note", "leak", body=f"Note: {secret}\n"
        ),
    })
    out = tmp_path / "out"
    result = export_okf(store, out)

    assert result.included == 1
    assert result.left_out == {"dlp": 1}
    assert dict(result.left_out_items) == {"leak.md": "dlp"}

    tree = read_tree(out)
    assert "clean.md" in tree
    assert "leak.md" not in tree
    assert distinctive not in tree_text(out)


# ---------------------------------------------------------------------------
# 2.  Group closure follows a deep finding
# ---------------------------------------------------------------------------


@needs_deep
def test_group_closure_follows_a_deep_finding(tmp_path):
    """A topic where one member has a deep secret leaves the whole topic out."""
    store = _store(tmp_path, {
        "a.md": mem(
            "mem-2026-01-01-topic-a", "a",
            topic="shared-topic", body="Clean.\n",
        ),
        "b.md": mem(
            "mem-2026-01-02-topic-b", "b",
            topic="shared-topic", body=f"Note: {AWS_KEY}\n",
        ),
    })
    out = tmp_path / "out"
    result = export_okf(store, out)

    assert result.included == 0
    assert sum(result.left_out.values()) == 2
    assert result.left_out.get("dlp") == 1

    # a.md is group-closed and must not be in the output
    if out.is_dir():
        written = read_tree(out)
        assert not any(k.endswith("a.md") for k in written)


# ---------------------------------------------------------------------------
# 3.  Chunking still catches a late secret
# ---------------------------------------------------------------------------


@needs_deep
def test_chunking_still_catches_a_late_secret(tmp_path, monkeypatch):
    """With a small chunk size, the secret in the last memory is still found."""
    monkeypatch.setattr(mf_export, "DEEP_SCAN_CHUNK", 2)

    store = _store(tmp_path, {
        "m0.md": mem("mem-2026-01-01-chunk-a", "chunk-a"),
        "m1.md": mem("mem-2026-01-02-chunk-b", "chunk-b"),
        "m2.md": mem("mem-2026-01-03-chunk-c", "chunk-c"),
        "m3.md": mem("mem-2026-01-04-chunk-d", "chunk-d"),
        "m4.md": mem(
            "mem-2026-01-05-chunk-e", "chunk-e",
            body=f"Note: {AWS_KEY}\n",
        ),
    })
    out = tmp_path / "out"
    result = export_okf(store, out)

    assert result.included == 4
    assert dict(result.left_out_items) == {"m4.md": "dlp"}


# ---------------------------------------------------------------------------
# 4.  Public export refuses without the program
# ---------------------------------------------------------------------------


def test_public_export_refuses_without_the_program(tmp_path, monkeypatch):
    """When detect-secrets is not found, export_okf raises deep_dlp_unavailable."""
    _no_program(monkeypatch, tmp_path)
    store = _store(tmp_path, {
        "clean.md": mem("mem-2026-01-01-clean-note", "clean"),
    })
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_unavailable"
    assert not os.path.lexists(out)


# ---------------------------------------------------------------------------
# 5.  Refusal leaves a pre-existing empty destination empty
# ---------------------------------------------------------------------------


def test_refusal_leaves_a_preexisting_empty_destination_empty(
    tmp_path, monkeypatch
):
    """A pre-created empty destination stays empty after the refusal."""
    _no_program(monkeypatch, tmp_path)
    store = _store(tmp_path, {
        "clean.md": mem("mem-2026-01-01-clean-note", "clean"),
    })
    out = tmp_path / "out"
    out.mkdir()

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_unavailable"
    assert os.listdir(out) == []


# ---------------------------------------------------------------------------
# 6.  CLI refusal is one line
# ---------------------------------------------------------------------------


def test_cli_refusal_is_one_line(tmp_path, capsys, monkeypatch):
    """When detect-secrets is missing the CLI returns 2 and prints one line."""
    _no_program(monkeypatch, tmp_path)
    store = _store(tmp_path, {
        "clean.md": mem("mem-2026-01-01-clean-note", "clean"),
    })
    out = tmp_path / "out"
    expected = (
        "error: a public export needs the deep DLP scan; "
        "install it with: pip install 'ildan-memforge[dlp]'\n"
    )

    ret = main(["--okf", "--to", str(out), "--path", str(store)])

    assert ret == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == expected
    assert not os.path.lexists(out)


# ---------------------------------------------------------------------------
# 7a.  A detect-secrets program inside the store is refused
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="needs an executable file without an extension")
def test_a_detect_secrets_program_inside_the_store_is_refused(
    tmp_path, monkeypatch, capsys
):
    """A detect-secrets executable inside the store folder is refused."""
    store = _store(tmp_path, {"clean.md": mem("mem-2026-01-01-clean-note", "clean")})
    (store / "detect-secrets").write_text("#!/bin/sh\nexit 0\n")
    os.chmod(store / "detect-secrets", 0o755)
    monkeypatch.setenv("PATH", str(store))
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)
    assert ei.value.code == "deep_dlp_refused"

    ret = main(["--okf", "--to", str(out), "--path", str(store)])
    assert ret == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(
        "error: the detect-secrets program found by memforge lies inside the memory folder"
    )
    assert "pip install 'ildan-memforge[dlp]'" in captured.err
    assert captured.err.count("\n") == 1
    assert not os.path.lexists(out)


# ---------------------------------------------------------------------------
# 7b.  Internal tier is unchanged without the program
# ---------------------------------------------------------------------------


def test_internal_tier_is_unchanged_without_the_program(
    tmp_path, monkeypatch
):
    """Internal-tier export works without detect-secrets."""
    _no_program(monkeypatch, tmp_path)
    store = _store(tmp_path, {
        "i.md": mem(
            "mem-2026-01-01-int-note", "int",
            sens="internal", body=f"Note: {BASIC_AUTH}\n",
        ),
    })
    out = tmp_path / "out"
    result = export_okf(store, out, tier="internal", to_own_tools=True)

    assert result.included == 1
    assert result.left_out == {}
    tree = read_tree(out)
    assert "i.md" in tree


# ---------------------------------------------------------------------------
# 8.  Internal tier does not run the deep layer
# ---------------------------------------------------------------------------


def test_internal_tier_does_not_run_the_deep_layer(tmp_path, monkeypatch):
    """Even with detect-secrets available, internal export never calls it."""
    monkeypatch.setattr(
        mf_export, "_detect_secrets_in",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("deep layer ran")),
    )
    store = _store(tmp_path, {
        "i.md": mem(
            "mem-2026-01-01-int-note", "int",
            sens="internal", body=f"Note: {BASIC_AUTH}\n",
        ),
    })
    out = tmp_path / "out"
    result = export_okf(store, out, tier="internal", to_own_tools=True)

    assert result.included == 1


# ---------------------------------------------------------------------------
# 9.  A failed deep scan refuses and writes nothing
# ---------------------------------------------------------------------------


@needs_deep
def test_a_failed_deep_scan_refuses_and_writes_nothing(
    tmp_path, monkeypatch
):
    """When _detect_secrets_in raises, the export fails before writing."""
    monkeypatch.setattr(
        mf_export, "_detect_secrets_in",
        lambda *a, **kw: (_ for _ in ()).throw(_DeepScanFailed("boom")),
    )
    store = _store(tmp_path, {
        "clean.md": mem("mem-2026-01-01-clean-note", "clean"),
    })
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_failed"
    assert not os.path.lexists(out)


# ---------------------------------------------------------------------------
# 10.  A failed output scan removes what was written
# ---------------------------------------------------------------------------


@needs_deep
def test_a_failed_output_scan_removes_what_was_written(
    tmp_path, monkeypatch
):
    """When the output-scan also raises, the export is rolled back."""
    real = mf_export._detect_secrets_in
    call_count = 0

    def wrapper(program, folder, files):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return real(program, folder, files)
        raise _DeepScanFailed("boom")

    monkeypatch.setattr(mf_export, "_detect_secrets_in", wrapper)

    store = _store(tmp_path, {
        "clean.md": mem("mem-2026-01-01-clean-note", "clean"),
    })
    out = tmp_path / "out"
    out.mkdir()

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_failed"
    assert os.listdir(out) == []
    assert call_count >= 2


# ---------------------------------------------------------------------------
# 11.  A flagged output file fails the export
# ---------------------------------------------------------------------------


@needs_deep
def test_a_flagged_output_file_fails_the_export(tmp_path, monkeypatch):
    """When the output scan finds a leak, the export is rolled back."""
    real = mf_export._detect_secrets_in
    calls = 0

    def wrapper(program, folder, files):
        nonlocal calls
        calls += 1
        if calls == 1:
            return real(program, folder, files)
        return [
            Finding(files[0], 1, "detect-secrets:Test", "BLOCKER", "x"),
            Finding(files[-1], 1, "detect-secrets:Test", "BLOCKER", "x"),
        ]

    monkeypatch.setattr(mf_export, "_detect_secrets_in", wrapper)

    store = _store(tmp_path, {
        "clean.md": mem("mem-2026-01-01-clean-note", "clean"),
    })
    out = tmp_path / "out"
    out.mkdir()

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "output_check_failed"
    assert ei.value.counts.get("output_dlp", 0) >= 1
    assert os.listdir(out) == []
    assert calls >= 2


# ---------------------------------------------------------------------------
# 12.  Deep scan failure is exit code 1 on the CLI
# ---------------------------------------------------------------------------


@needs_deep
def test_deep_scan_failure_is_exit_one_on_the_cli(
    tmp_path, capsys, monkeypatch
):
    """A _DeepScanFailed from the export layer returns 1 on the CLI."""
    monkeypatch.setattr(
        mf_export, "_detect_secrets_in",
        lambda *a, **kw: (_ for _ in ()).throw(_DeepScanFailed("boom")),
    )
    store = _store(tmp_path, {
        "clean.md": mem("mem-2026-01-01-clean-note", "clean"),
    })
    out = tmp_path / "out"

    ret = main(["--okf", "--to", str(out), "--path", str(store)])

    assert ret == 1
    captured = capsys.readouterr()
    assert captured.err == "error: deep_dlp_failed\n"
    assert captured.out == ""


# ---------------------------------------------------------------------------
# 13.  The output scan reads back what is on disk
# ---------------------------------------------------------------------------


@needs_deep
def test_the_output_scan_reads_back_what_is_on_disk(
    tmp_path, monkeypatch
):
    """The deep scan of the written output must read the files back from the
    destination, so a difference between the planned text and the bytes on
    disk is caught."""
    real_write = mf_export._write_file

    def tampering_write(dest, rel, text, created_files, created_dirs):
        if rel == "clean.md":
            text = text + "\nNote: " + AWS_KEY + "\n"
        return real_write(dest, rel, text, created_files, created_dirs)

    monkeypatch.setattr(mf_export, "_write_file", tampering_write)
    store = _store(tmp_path, {"clean.md": mem("mem-2026-01-01-clean-note", "clean")})
    out = tmp_path / "out"
    out.mkdir()

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "output_check_failed"
    assert ei.value.counts.get("output_dlp", 0) >= 1
    assert os.listdir(out) == []


@needs_deep
def test_a_silent_empty_report_refuses_and_writes_nothing(tmp_path, monkeypatch):
    """A scanner that exits cleanly and reports nothing at all, canary included,
    did not scan. The export refuses and leaves nothing behind."""
    monkeypatch.setattr(mf_export, "_detect_secrets_in", lambda *a, **kw: [])
    store = _store(tmp_path, {
        "clean.md": mem("mem-2026-01-01-clean-note", "clean"),
        "leak.md": mem("mem-2026-01-02-leak-note", "leak", body=f"Note: {AWS_KEY}\n"),
    })
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_failed"
    assert not os.path.lexists(out)


@needs_deep
def test_a_report_that_misses_the_canary_in_a_later_chunk_refuses(tmp_path, monkeypatch):
    """Every chunk must report its canary: the first chunk is scanned for real,
    the second comes back empty."""
    monkeypatch.setattr(mf_export, "DEEP_SCAN_CHUNK", 2)
    real = mf_export._detect_secrets_in
    calls = 0

    def wrapper(program, folder, files):
        nonlocal calls
        calls += 1
        if calls == 1:
            return real(program, folder, files)
        return []

    monkeypatch.setattr(mf_export, "_detect_secrets_in", wrapper)
    store = _store(tmp_path, {
        "m0.md": mem("mem-2026-01-01-chunk-a", "chunk-a"),
        "m1.md": mem("mem-2026-01-02-chunk-b", "chunk-b"),
        "m2.md": mem("mem-2026-01-03-chunk-c", "chunk-c"),
    })
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_failed"
    assert calls == 2
    assert not os.path.lexists(out)


@needs_deep
def test_a_finding_for_a_file_that_was_not_asked_for_refuses(tmp_path, monkeypatch):
    """A reported name that is not exactly one of the scanned files, even with
    the same base name, maps to no memory: refuse rather than guess."""

    def wrapper(program, folder, files):
        return [
            Finding(Path("elsewhere") / files[0], 1, "detect-secrets:Test", "BLOCKER", "x"),
            Finding(files[-1], 1, "detect-secrets:Test", "BLOCKER", "x"),
        ]

    monkeypatch.setattr(mf_export, "_detect_secrets_in", wrapper)
    store = _store(tmp_path, {
        "clean.md": mem("mem-2026-01-01-clean-note", "clean"),
    })
    out = tmp_path / "out"

    with pytest.raises(ExportError) as ei:
        export_okf(store, out)

    assert ei.value.code == "deep_dlp_failed"
    assert not os.path.lexists(out)


@needs_deep
def test_the_canary_is_asked_for_last_and_never_exported(tmp_path, monkeypatch):
    """The canary rides every chunk as its last file, is reported by the real
    scanner, and is not part of the export."""
    seen = []
    real = mf_export._detect_secrets_in

    def wrapper(program, folder, files):
        seen.append([f.name for f in files])
        return real(program, folder, files)

    monkeypatch.setattr(mf_export, "_detect_secrets_in", wrapper)
    store = _store(tmp_path, {
        "clean.md": mem("mem-2026-01-01-clean-note", "clean"),
    })
    out = tmp_path / "out"
    result = export_okf(store, out)

    assert result.included == 1
    assert seen and all(names[-1] == mf_export.DEEP_CANARY_NAME for names in seen)
    assert mf_export.DEEP_CANARY_NAME not in tree_text(out)
    assert mf_export.DEEP_CANARY_NAME not in read_tree(out)