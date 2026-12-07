"""Tests for the memforge.bundle_write write gate on 2.0 folders.

``render_for_folder`` and ``recompute_group`` must refuse a 2.0 folder unless
the calling thread is inside ``with holding(root):``; a 1.x folder needs no
lock, and the lock is held per thread and per root.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from memforge.bundle_write import holding, recompute_group, render_for_folder
from tests._two_oh import MEMORIES, make_pair


# =========================================================================
# Refusal without the lock
# =========================================================================


def test_render_for_folder_refuses_a_2_0_folder_without_the_lock(
    tmp_path: Path,
) -> None:
    pair = make_pair(tmp_path)
    fm, body = MEMORIES["decision_a.md"]
    with pytest.raises(RuntimeError, match="not held by this thread"):
        render_for_folder(pair.two, dict(fm), body, write_date=None)


def test_recompute_group_refuses_a_2_0_folder_without_the_lock(
    tmp_path: Path,
) -> None:
    pair = make_pair(tmp_path)
    with pytest.raises(RuntimeError, match="not held by this thread"):
        recompute_group(pair.two, "dt", write_date=None)


# =========================================================================
# The lock lets the entry points through
# =========================================================================


def test_both_entry_points_pass_while_the_lock_is_held(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    fm, body = MEMORIES["decision_a.md"]
    with holding(pair.two):
        out = render_for_folder(pair.two, dict(fm), body, write_date=None)
        assert isinstance(out, str)
        group = recompute_group(pair.two, "dt", write_date=None)
        assert isinstance(group, list)


def test_the_lock_check_ends_with_the_holding_block(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    fm, body = MEMORIES["decision_a.md"]
    with holding(pair.two):
        pass
    with pytest.raises(RuntimeError, match="not held by this thread"):
        render_for_folder(pair.two, dict(fm), body, write_date=None)


def test_a_lock_on_another_root_does_not_satisfy_the_check(tmp_path: Path) -> None:
    (tmp_path / "other").mkdir()
    other = make_pair(tmp_path / "other")
    pair = make_pair(tmp_path)
    fm, body = MEMORIES["decision_a.md"]
    with holding(other.two):
        with pytest.raises(RuntimeError, match="not held by this thread"):
            render_for_folder(pair.two, dict(fm), body, write_date=None)


# =========================================================================
# 1.x folders need no lock
# =========================================================================


def test_1x_folder_needs_no_lock(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    fm, body = MEMORIES["decision_a.md"]
    out = render_for_folder(pair.one, dict(fm), body, write_date=None)
    assert isinstance(out, str)
    group = recompute_group(pair.one, "dt", write_date=None)
    assert isinstance(group, list)


# =========================================================================
# The lock is per thread
# =========================================================================


def test_the_lock_is_per_thread(tmp_path: Path) -> None:
    pair = make_pair(tmp_path)
    fm, body = MEMORIES["decision_a.md"]
    errors: list[Exception] = []

    def work() -> None:
        try:
            render_for_folder(pair.two, dict(fm), body, write_date=None)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    with holding(pair.two):
        t = threading.Thread(target=work)
        t.start()
        t.join(timeout=30)
        assert not t.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)
    assert "not held by this thread" in str(errors[0])