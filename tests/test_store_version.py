"""Guards a 1.x writer's decision to write a store.

Before a 1.x writer touches a store it must know what format that store is:
the store's ``.memforge/config.yaml`` is untrusted content, and writing 1.x
files into a newer (2.x) store would corrupt it. These tests pin the refusal
contract of :mod:`memforge.store_version`: what counts as a version, which
stores a 1.x writer may write, the exact refusal messages (control characters
and huge values cannot forge terminal output), the bounded read of the config
(no pipes, a byte cap, UTF-8 only), the upward config search, symlinks, and
the batch check that refuses before anything is written.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
from pathlib import Path

import pytest

import memforge
from memforge.store_version import (
    StoreRefused,
    check_writable,
    is_generated_name,
    refuse_writes,
    spec_major,
    store_config_value,
    store_is_2_x,
)

TOOL = "tool-x"


def _store(tmp_path: Path, config: str | bytes | None) -> Path:
    """Make ``tmp_path / "store"`` with ``.memforge/config.yaml`` holding the
    config (skipped when None) and return the store folder."""
    store = tmp_path / "store"
    store.mkdir(parents=True)
    if config is not None:
        data = config if isinstance(config, bytes) else config.encode("utf-8")
        folder = store / ".memforge"
        folder.mkdir()
        (folder / "config.yaml").write_bytes(data)
    return store


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("1.0.0", 1),
        ("0.4.0", 0),
        ("2.0.0", 2),
        ("2", 2),
        ("2.0", 2),
        ("2.0.0-rc.1", 2),
        ("2.0.0+build.5", 2),
        ("3.1.4", 3),
        ("10.0.0", 10),
        ("007.1", 7),
        (2, 2),
        (1, 1),
        (0, 0),
        (1.0, 1),
        (0.4, 0),
        (2.0, 2),
        (2.5, 2),
    ],
)
def test_spec_major_reads_the_major(value, expected):
    assert spec_major(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        -1,
        float("nan"),
        float("inf"),
        -0.5,
        "",
        " 2",
        "2 ",
        "2.",
        "abc",
        "2garbage",
        "2.0.0.0",
        "v2",
        "٢.٠",
        [],
        {},
        [2],
    ],
)
def test_spec_major_refuses_what_is_not_a_version(value):
    with pytest.raises(ValueError):
        spec_major(value)


@pytest.mark.parametrize(
    "config",
    [
        None,
        "",
        "# only a comment\n",
        'spec_version: "1.0.0"\n',
        'spec_version: "0.4.0"\n',
        "audit:\n  stale_collision_days: 7\n",
        "spec_version: null\n",
        "spec_version: 1.0\n",
    ],
)
def test_a_1x_store_may_be_written(tmp_path, capsys, config):
    folder = _store(tmp_path, config)
    assert check_writable(folder, TOOL) is None
    assert refuse_writes([folder], TOOL) is None
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "config",
    [
        'spec_version: "2.0.0"\n',
        "spec_version: 2\n",
        "spec_version: 2.0\n",
        'spec_version: "3.0.0"\n',
        'spec_version: "2"\n',
    ],
)
def test_a_newer_store_is_refused_with_an_upgrade_notice(tmp_path, capsys, config):
    folder = _store(tmp_path, config)
    with pytest.raises(StoreRefused) as excinfo:
        check_writable(folder, TOOL)
    exc = excinfo.value
    message = str(exc)
    assert TOOL in message
    assert "spec_version" in message
    assert "writes 1.x stores only" in message
    assert "pip install --upgrade ildan-memforge" in message
    assert "Nothing was written." in message
    assert memforge.__version__ in message
    match = re.search(r"(\d+)\.x store", message)
    assert match is not None
    assert int(match.group(1)) >= 2
    assert "\n" not in message
    assert exc.exit_code == 2
    assert isinstance(exc, OSError)
    assert refuse_writes([folder], TOOL) == 2
    captured = capsys.readouterr()
    assert captured.err == message + "\n"
    assert captured.out == ""


@pytest.mark.parametrize(
    "config",
    [
        "spec_version: banana\n",
        "spec_version: [1]\n",
        "spec_version: true\n",
        "spec_version: {a: 1}\n",
        'spec_version: ""\n',
        "spec_version: -1\n",
        "spec_version: .nan\n",
        'spec_version: "2.0.0.0"\n',
    ],
)
def test_a_value_that_is_not_a_version_is_refused(tmp_path, config):
    folder = _store(tmp_path, config)
    with pytest.raises(StoreRefused) as excinfo:
        check_writable(folder, TOOL)
    message = str(excinfo.value)
    assert "is not a version" in message
    assert "Nothing was written." in message


def test_a_huge_digit_string_is_refused_either_way(tmp_path):
    config = 'spec_version: "' + "9" * 5000 + '"\n'
    folder = _store(tmp_path, config)
    with pytest.raises(StoreRefused):
        check_writable(folder, TOOL)


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"spec_version: [unterminated\n", "it cannot be parsed"),
        (b"- a\n- b\n", "it is not a mapping"),
        (b"\xff\xfe\x00bad", "it is not valid UTF-8"),
        (b"# " + b"x" * 70000 + b"\n", "over the 65536-byte limit"),
    ],
)
def test_a_config_that_cannot_be_read_refuses_the_write(tmp_path, data, reason):
    folder = _store(tmp_path, data)
    with pytest.raises(StoreRefused) as excinfo:
        check_writable(folder, TOOL)
    message = str(excinfo.value)
    assert "cannot read the store's config" in message
    assert reason in message
    assert "Nothing was written." in message


def test_a_config_that_is_a_folder_refuses_the_write(tmp_path):
    store = _store(tmp_path, None)
    (store / ".memforge" / "config.yaml").mkdir(parents=True)
    with pytest.raises(StoreRefused):
        check_writable(store, TOOL)


def test_a_dangling_config_link_refuses_the_write(tmp_path):
    store = _store(tmp_path, None)
    (store / ".memforge").mkdir()
    try:
        os.symlink(tmp_path / "nowhere.yaml", store / ".memforge" / "config.yaml")
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    with pytest.raises(StoreRefused) as excinfo:
        check_writable(store, TOOL)
    assert "cannot read the store's config" in str(excinfo.value)


def test_a_link_loop_on_the_way_is_a_refusal_not_a_crash(tmp_path):
    loop_a = tmp_path / "loop_a"
    loop_b = tmp_path / "loop_b"
    try:
        os.symlink(loop_b, loop_a)
        os.symlink(loop_a, loop_b)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    with pytest.raises(StoreRefused) as excinfo:
        check_writable(loop_a, TOOL)
    assert "Nothing was written." in str(excinfo.value)


def test_a_link_loop_that_the_resolver_and_lstat_do_not_report_is_still_a_refusal(tmp_path, monkeypatch):
    loop_a = tmp_path / "loop_a"
    loop_b = tmp_path / "loop_b"
    try:
        os.symlink(loop_b, loop_a)
        os.symlink(loop_a, loop_b)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    real_lstat = os.lstat

    def lstat_not_found_inside_the_loop(path, *args, **kwargs):
        if os.fspath(path).startswith(os.fspath(loop_a) + os.sep):
            raise FileNotFoundError(path)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: self)
    monkeypatch.setattr(os, "lstat", lstat_not_found_inside_the_loop)
    for folder in (loop_a, loop_a / "sub"):
        with pytest.raises(StoreRefused) as excinfo:
            check_writable(folder, TOOL)
        assert "Nothing was written." in str(excinfo.value)


@pytest.mark.skipif(os.name != "nt", reason="junctions exist on Windows only")
def test_a_junction_loop_on_the_way_is_a_refusal(tmp_path):
    loop_a = tmp_path / "loop_a"
    loop_b = tmp_path / "loop_b"
    loop_b.mkdir()
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(loop_a), str(loop_b)], capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("junctions are not available")
    os.rmdir(loop_b)
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(loop_b), str(loop_a)], capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("junctions are not available")
    for folder in (loop_a, loop_a / "sub"):
        with pytest.raises(StoreRefused) as excinfo:
            check_writable(folder, TOOL)
        assert "Nothing was written." in str(excinfo.value)


def test_a_dangling_memforge_link_is_a_refusal(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    try:
        os.symlink(tmp_path / "nowhere", store / ".memforge")
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    with pytest.raises(StoreRefused) as excinfo:
        check_writable(store, TOOL)
    assert "Nothing was written." in str(excinfo.value)


def test_a_memforge_link_loop_is_a_refusal(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    other = tmp_path / "other"
    try:
        os.symlink(other, store / ".memforge")
        os.symlink(store / ".memforge", other)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    with pytest.raises(StoreRefused) as excinfo:
        check_writable(store, TOOL)
    assert "Nothing was written." in str(excinfo.value)


def test_a_memforge_link_to_a_folder_without_a_config_is_still_a_1x_store(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    try:
        os.symlink(real, store / ".memforge", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    check_writable(store, TOOL)


@pytest.mark.skipif(os.name != "nt", reason="junctions exist on Windows only")
def test_a_memforge_junction_that_leads_nowhere_is_a_refusal(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    gone = tmp_path / "gone"
    gone.mkdir()
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(store / ".memforge"), str(gone)], capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("junctions are not available")
    os.rmdir(gone)
    with pytest.raises(StoreRefused) as excinfo:
        check_writable(store, TOOL)
    assert "Nothing was written." in str(excinfo.value)


@pytest.mark.skipif(os.name != "nt", reason="junctions exist on Windows only")
def test_a_store_reached_through_a_working_junction_is_judged_by_its_config(tmp_path):
    real = tmp_path / "real"
    (real / ".memforge").mkdir(parents=True)
    config = real / ".memforge" / "config.yaml"
    config.write_text('spec_version: "1.0.0"\n', encoding="utf-8")
    via = tmp_path / "via"
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(via), str(real)], capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("junctions are not available")
    check_writable(via, TOOL)
    config.write_text('spec_version: "2.0.0"\n', encoding="utf-8")
    with pytest.raises(StoreRefused):
        check_writable(via, TOOL)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="os.mkfifo is not available")
def test_a_config_that_is_a_named_pipe_is_refused_without_blocking(tmp_path):
    store = _store(tmp_path, None)
    (store / ".memforge").mkdir()
    os.mkfifo(store / ".memforge" / "config.yaml")
    raised: list[BaseException] = []

    def target() -> None:
        try:
            check_writable(store, TOOL)
        except BaseException as exc:  # noqa: BLE001 - stored for assertion
            raised.append(exc)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert len(raised) == 1
    exc = raised[0]
    assert isinstance(exc, StoreRefused)
    assert "not a regular file" in str(exc)


def test_a_regular_config_is_read_by_the_same_path(tmp_path):
    folder = _store(tmp_path, 'spec_version: "2.0.0"\n')
    path, raw = store_config_value(folder)
    assert path == folder / ".memforge" / "config.yaml"
    assert raw == "2.0.0"


@pytest.mark.parametrize(
    ("config", "expected_refused"),
    [
        ('spec_version: "2.0.0"\n', True),
        ('spec_version: "1.0.0"\n', False),
    ],
)
def test_the_config_is_found_from_a_folder_below_the_store(tmp_path, config, expected_refused):
    store = _store(tmp_path, config)
    sub = store / "topic" / "sub"
    sub.mkdir(parents=True)
    if expected_refused:
        with pytest.raises(StoreRefused):
            check_writable(sub, TOOL)
    else:
        assert check_writable(sub, TOOL) is None


def test_the_config_is_found_from_a_folder_that_does_not_exist_yet(tmp_path):
    store = _store(tmp_path, 'spec_version: "2.0.0"\n')
    fresh = store / "new"
    assert not fresh.exists()
    with pytest.raises(StoreRefused):
        check_writable(fresh, TOOL)


@pytest.mark.parametrize(
    ("target_text", "expected_refused"),
    [
        ('spec_version: "2.0.0"\n', True),
        ('spec_version: "1.0.0"\n', False),
    ],
)
def test_a_linked_config_is_followed(tmp_path, target_text, expected_refused):
    store = _store(tmp_path, None)
    real = tmp_path / "elsewhere.yaml"
    real.write_bytes(target_text.encode("utf-8"))
    (store / ".memforge").mkdir()
    link = store / ".memforge" / "config.yaml"
    try:
        os.symlink(real, link)
    except (OSError, NotImplementedError):
        pytest.skip("os.symlink is not available on this platform")
    if expected_refused:
        with pytest.raises(StoreRefused):
            check_writable(store, TOOL)
    else:
        assert check_writable(store, TOOL) is None


def test_a_hostile_value_cannot_forge_terminal_output(tmp_path):
    config = b'spec_version: "\\x1b]0;owned\\x07 banana"\n'
    folder = _store(tmp_path, config)
    with pytest.raises(StoreRefused) as excinfo:
        check_writable(folder, TOOL)
    message = str(excinfo.value)
    assert "\x1b" not in message
    assert "\x07" not in message
    assert "\\x1b" in message


def test_a_huge_value_is_cut_from_the_message(tmp_path):
    config = 'spec_version: "' + "x" * 5000 + '"\n'
    folder = _store(tmp_path, config)
    with pytest.raises(StoreRefused) as excinfo:
        check_writable(folder, TOOL)
    assert len(str(excinfo.value)) < 1000


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ('spec_version: "2.0.0"\n', True),
        ('spec_version: "1.0.0"\n', False),
        (None, False),
        ("spec_version: [unterminated\n", False),
        ("spec_version: banana\n", False),
        (b"\xff\xfe", False),
    ],
)
def test_store_is_2_x_never_raises(tmp_path, config, expected):
    folder = _store(tmp_path, config)
    assert store_is_2_x(folder) is expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("index.md", True),
        ("INDEX.md", True),
        ("Log.md", True),
        ("log.md", True),
        ("my-index.md", False),
        ("README.md", False),
        ("index.md.bak", False),
    ],
)
def test_is_generated_name(name, expected):
    assert is_generated_name(name) is expected


def test_refuse_writes_checks_every_folder_before_the_caller_writes(tmp_path, capsys):
    first = _store(tmp_path / "one", 'spec_version: "1.0.0"\n')
    second = _store(tmp_path / "two", 'spec_version: "2.0.0"\n')

    def snapshot(folder: Path) -> list[tuple[str, bytes]]:
        return sorted(
            (str(p.relative_to(folder)), p.read_bytes())
            for p in folder.rglob("*")
            if p.is_file()
        )

    before = snapshot(first)
    code = refuse_writes([first, second], TOOL)
    assert code == 2
    captured = capsys.readouterr()
    second_config = str(second / ".memforge" / "config.yaml")
    assert second_config in captured.err
    assert snapshot(first) == before


def test_refuse_writes_accepts_a_folder_with_no_config_above_it(tmp_path):
    empty = tmp_path / "nowhere"
    assert not empty.exists()
    assert refuse_writes([empty], TOOL) is None


def test_refuse_writes_checks_a_duplicate_folder_once(tmp_path):
    folder = _store(tmp_path, 'spec_version: "1.0.0"\n')
    assert refuse_writes([folder, folder], TOOL) is None