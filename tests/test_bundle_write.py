"""Tests for memforge.bundle_write: the writer gateway, refusals, and locks.

``render_for_folder`` must render the form the folder uses, ``writer_fm`` must
give writers a 1.0-named view, and ``holding`` must take the 2.0 write lock in
one global order without nesting.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from pathlib import Path

import pytest

from memforge import bundle_write as bw
from memforge import frontmatter
from memforge.bundle import render_canonical
from memforge.bundle_migrate import FolderFormatError, to_2_0
from memforge.bundle_write import (
    TwoOhWriteRefused,
    holding,
    refuse_if_2_0,
    render_for_folder,
    writer_fm,
)
from memforge.frontmatter import parse
from tests._two_oh import MEMORIES, make_invalid_config, make_pair

UID_PATHS = {"u-a": "decision_a.md", "u-b": "decision_b.md"}


@pytest.fixture(autouse=True)
def _gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests exercise rendering; the lock gate has its own test file."""
    monkeypatch.setattr(bw, "_require_held", lambda root: None)


# ---------------------------------------------------------------------------
# Local helpers
# ---------------------------------------------------------------------------


def _read(folder: Path, rel: str) -> str:
    return (folder / rel).read_text(encoding="utf-8")


def _dest(rel: str) -> str:
    if rel.startswith("archive/"):
        return ".archive/" + rel[len("archive/") :]
    return rel


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file()
    }


def _fm(rel: str) -> dict:
    return dict(MEMORIES[rel][0])


# =========================================================================
# render_for_folder: which form each folder gets
# =========================================================================


def test_1x_render_is_frontmatter_render(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    for rel in MEMORIES:
        text = _read(pair.one, rel)
        fm, body = parse(text)
        out = render_for_folder(pair.one, fm, body, original=text, write_date="2026-03-04")
        assert out == frontmatter.render(fm, body, original=text)


def test_1x_holding_takes_no_lock_and_creates_nothing(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    with holding(pair.one):
        pass
    assert not (pair.one / ".memforge").exists()


def test_2_0_render_equals_migration_output(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    for rel in MEMORIES:
        fm = _fm(rel)
        body = MEMORIES[rel][1]
        sup = "decision_a.md" if fm.get("superseded_by") else None
        expected = render_canonical(to_2_0(dict(fm), superseded_by_path=sup), body)
        out = render_for_folder(pair.two, dict(fm), body, uid_paths=UID_PATHS, write_date=None)
        assert out == expected
        assert out == _read(pair.two, _dest(rel))


def test_2_0_render_of_canonical_file_is_idempotent(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    for rel in MEMORIES:
        text = _read(pair.two, _dest(rel))
        fm, body = parse(text)
        out = render_for_folder(
            pair.two, writer_fm(fm), body, original=text, uid_paths=UID_PATHS, write_date=None
        )
        assert out == text


# =========================================================================
# writer_fm
# =========================================================================


def test_writer_fm_returns_a_1_0_form_mapping_unchanged() -> None:
    fm = {"name": "A", "uid": "u", "status": "active"}
    assert writer_fm(fm) is fm


def test_writer_fm_names_a_2_0_file_in_1_0_terms(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    fm, _body = parse(_read(pair.two, "decision_b.md"))
    wfm = writer_fm(fm)
    assert wfm["name"] == "Beta"
    assert wfm["status"] == "superseded"
    assert wfm["superseded_by"] == ["u-a"]
    assert wfm["uid"] == "u-b"
    assert wfm["sensitivity"] == "internal"
    assert not any(key.startswith("x-memforge-") for key in wfm)


# =========================================================================
# render_for_folder: the 2.0 writer rules
# =========================================================================


def test_lifecycle_change_through_the_gateway_wins(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    text = _read(pair.two, "decision_a.md")
    fm, body = parse(text)
    wfm = dict(writer_fm(fm))
    wfm["status"] = "superseded"
    wfm["superseded_by"] = ["u-b"]
    out = render_for_folder(pair.two, wfm, body, original=text, uid_paths=UID_PATHS, write_date=None)
    out_fm, _ = parse(out)
    assert out_fm["x-memforge-status"] == "superseded"
    assert out_fm["status"] == "deprecated"
    assert out_fm["x-memforge-superseded-by"] == ["u-b"]
    assert out_fm["superseded_by"] == "/decision_b.md"


def test_replacement_in_an_archive_folder_is_left_out_of_the_projection(
    tmp_path: Path,
) -> None:
    pair = make_pair(tmp_path)
    out = render_for_folder(
        pair.two,
        _fm("decision_b.md"),
        MEMORIES["decision_b.md"][1],
        uid_paths={"u-a": ".archive/decision_a.md"},
        write_date=None,
    )
    out_fm, _ = parse(out)
    assert "superseded_by" not in out_fm
    assert out_fm["x-memforge-superseded-by"] == ["u-a"]
    assert out_fm["status"] == "deprecated"


def test_replacement_in_a_nested_archive_folder_is_left_out_of_the_projection(
    tmp_path: Path,
) -> None:
    pair = make_pair(tmp_path)
    out = render_for_folder(
        pair.two,
        _fm("decision_b.md"),
        MEMORIES["decision_b.md"][1],
        uid_paths={"u-a": "sub/.archive/decision_a.md"},
        write_date=None,
    )
    out_fm, _ = parse(out)
    assert "superseded_by" not in out_fm
    assert out_fm["x-memforge-superseded-by"] == ["u-a"]
    assert out_fm["status"] == "deprecated"


def test_competing_group_projects_draft(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    a = _fm("decision_a.md")
    a.pop("replaces")
    b = _fm("decision_b.md")
    b["status"] = "active"
    b.pop("superseded_by")

    out_i = render_for_folder(
        pair.two, a, "A.\n", group=[(a, "A.\n"), (b, "B.\n")], write_date=None
    )
    out_fm_i, _ = parse(out_i)
    assert out_fm_i["status"] == "draft"
    assert out_fm_i["x-memforge-status"] == "active"

    out_ii = render_for_folder(
        pair.two, a, "A.\n", group=[(a, "A.\n"), (b, "A.\n")], write_date=None
    )
    out_fm_ii, _ = parse(out_ii)
    assert out_fm_ii["status"] == "stable"

    out_iii = render_for_folder(pair.two, a, "A.\n", group=None, write_date=None)
    out_fm_iii, _ = parse(out_iii)
    assert out_fm_iii["status"] == "stable"


def test_dropped_prefixed_key_is_restored_and_updated_is_set(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    text = _read(pair.two, "decision_a.md")
    fm, body = parse(text)
    wfm = dict(writer_fm(fm))
    committed = {"x-memforge-name": "Alpha", "x-memforge-triggers": ["alpha"]}
    out = render_for_folder(
        pair.two,
        wfm,
        body,
        original=text,
        committed_fm=committed,
        uid_paths=UID_PATHS,
        write_date="2026-03-04",
    )
    out_fm, _ = parse(out)
    assert out_fm["x-memforge-triggers"] == ["alpha"]
    assert out_fm["x-memforge-updated"] == "2026-03-04"
    assert out_fm["x-memforge-uid"] == "u-a"


def test_name_change_is_a_new_memory_with_a_new_uid(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    text = _read(pair.two, "decision_a.md")
    fm, body = parse(text)
    wfm = dict(writer_fm(fm))
    committed = {"x-memforge-name": "Old name", "x-memforge-uid": "u-old"}
    out = render_for_folder(
        pair.two,
        wfm,
        body,
        original=text,
        committed_fm=committed,
        uid_paths=UID_PATHS,
        write_date="2026-03-04",
        new_uid=lambda: "u-new",
    )
    out_fm, _ = parse(out)
    assert out_fm["x-memforge-uid"] == "u-new"
    assert out_fm["x-memforge-updated"] == "2026-03-04"

    with pytest.raises(ValueError, match="new_uid is required"):
        render_for_folder(
            pair.two,
            wfm,
            body,
            original=text,
            committed_fm=committed,
            uid_paths=UID_PATHS,
            write_date="2026-03-04",
        )


def test_committed_frontmatter_is_looked_up_by_path_outside_git(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    text = _read(pair.two, "decision_a.md")
    fm, body = parse(text)
    out = render_for_folder(
        pair.two,
        dict(writer_fm(fm)),
        body,
        original=text,
        path=pair.two / "decision_a.md",
        write_date="2026-03-04",
    )
    out_fm, _ = parse(out)
    assert out_fm["x-memforge-updated"] == "2026-03-04"


# =========================================================================
# Refusals
# =========================================================================


def test_access_label_conflict_refuses(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    wfm = _fm("decision_a.md")
    wfm["access"] = "team-a"
    wfm["x-memforge-access"] = "team-b"
    with pytest.raises(ValueError, match="access label conflict"):
        render_for_folder(pair.two, wfm, "A.\n", write_date=None)


def test_unknown_status_refuses(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    wfm = _fm("decision_a.md")
    wfm["status"] = "bogus"
    with pytest.raises(ValueError, match="unknown_status"):
        render_for_folder(pair.two, wfm, "A.\n", write_date=None)


def test_refuse_if_2_0_refuses_and_touches_nothing(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    before = _snapshot(pair.two)
    with pytest.raises(TwoOhWriteRefused) as info:
        refuse_if_2_0(pair.two, "memory-promote")
    assert str(info.value) == "this folder is in 2.0 form; memory-promote does not write 2.0 yet"
    assert info.value.exit_code == 2
    assert isinstance(info.value, RuntimeError)
    assert _snapshot(pair.two) == before
    assert not (pair.two / ".memforge" / "write.lock").exists()


def test_refuse_if_2_0_lets_a_1_x_folder_through(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    before = _snapshot(pair.one)
    assert refuse_if_2_0(pair.one, "memory-promote") is None
    assert _snapshot(pair.one) == before


def test_broken_config_makes_every_writer_entry_point_refuse(tmp_path: Path) -> None:
    bad = make_invalid_config(tmp_path)
    with pytest.raises(FolderFormatError):
        refuse_if_2_0(bad, "t")
    with pytest.raises(FolderFormatError):
        with holding(bad):
            pass
    with pytest.raises(FolderFormatError):
        render_for_folder(bad, {"name": "A"}, "x\n", write_date=None)
    assert not (bad / ".memforge" / "write.lock").exists()


# =========================================================================
# holding: the write lock
# =========================================================================


def test_holding_takes_the_lock_on_a_2_0_folder(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    with holding(pair.two):
        assert (pair.two / ".memforge" / "write.lock").is_file()


def test_holding_does_not_nest(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    with holding(pair.two):
        with pytest.raises(RuntimeError, match="does not nest"):
            with holding(pair.two):
                pass
    with holding(pair.two):
        pass
    assert not bw._HELD.roots


def test_holding_releases_when_the_body_raises(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    with pytest.raises(KeyError):
        with holding(pair.two):
            raise KeyError("x")
    with holding(pair.two):
        pass
    assert not bw._HELD.roots


def test_holding_takes_stores_in_one_global_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = make_pair(tmp_path / "p1").two
    b = make_pair(tmp_path / "p2").two
    calls: list[Path] = []

    @contextlib.contextmanager
    def fake_lock(folder):
        calls.append(Path(folder))
        yield

    monkeypatch.setattr(bw, "write_lock", fake_lock)
    with holding(b, a, a, make_pair(tmp_path / "p3").one):
        pass
    expected = sorted(
        {Path(os.path.realpath(a)), Path(os.path.realpath(b))},
        key=lambda p: os.path.normcase(str(p)),
    )
    assert calls == expected


@pytest.mark.xfail(reason="write_lock first-use race, fixed separately", strict=False)
@pytest.mark.skipif(os.name == "nt", reason="POSIX flock only")
def test_two_threads_writing_one_folder_both_finish(tmp_path: Path) -> None:
    for n in range(25):
        folder = make_pair(tmp_path / f"r{n}").two
        assert not (folder / ".memforge" / "write.lock").exists()
        events: list[tuple[str, int]] = []
        errors: list[Exception] = []

        def work(i: int) -> None:
            try:
                with holding(folder):
                    events.append(("in", i))
                    time.sleep(0.01)
                    events.append(("out", i))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            assert not t.is_alive()
        assert errors == []
        assert len(events) == 4
        assert events[0][0] == "in"
        assert events[1] == ("out", events[0][1])
        assert events[2][0] == "in"
        assert events[3] == ("out", events[2][1])


def _hold(folder: Path, ready, release) -> None:
    from memforge.bundle_write import holding

    with holding(folder):
        ready.set()
        release.wait()


@pytest.mark.skipif(os.name == "nt", reason="POSIX flock only")
def test_a_second_process_waits_while_the_lock_is_held(tmp_path: Path) -> None:
    import fcntl
    import multiprocessing as mp

    pair = make_pair(tmp_path)
    ready = mp.Event()
    release = mp.Event()
    p = mp.Process(target=_hold, args=(pair.two, ready, release))
    p.start()

    lock_path = pair.two / ".memforge" / "write.lock"
    try:
        assert ready.wait(timeout=30), "child never acquired the lock"
        with open(lock_path, "a+") as fh:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        release.set()
        p.join(timeout=30)
        with open(lock_path, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        release.set()
        p.join(timeout=30)