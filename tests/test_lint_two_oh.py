"""Tests for memforge.cli.lint over 2.0-form memory folders.

Pins parity of lint output between 1.0 and 2.0 folders, exclusion of the
generated index, unreadable-memory handling, and cloud egress gating.
"""

from __future__ import annotations

from pathlib import Path

from memforge.cli import lint
from memforge.frontmatter import parse
from tests._two_oh import make_mixed, make_pair


def _report(folder: Path) -> dict:
    report = lint.lint_folder(
        folder,
        injected_texts=[],
        allow_cloud=False,
        allow_cloud_body=False,
        dispatcher=None,
        min_score=5,
    )
    out: dict = {}
    for rec in report["records"]:
        out[rec["path"]] = (
            rec["uid"],
            rec["recall_context"]["score"],
            rec["recall_context"]["finding"],
            sorted(f["code"] for f in rec["findings"]),
        )
    return out


def test_1x_golden(tmp_path):
    pair = make_pair(tmp_path)
    report = lint.lint_folder(
        pair.one,
        injected_texts=[],
        allow_cloud=False,
        allow_cloud_body=False,
        dispatcher=None,
        min_score=5,
    )
    assert _report(pair.one) == {
        "access_e.md": ("u-e", 5, "recall_strong", []),
        "decision_a.md": ("u-a", 5, "recall_strong", []),
        "detail_c.md": ("u-c", 5, "recall_strong", []),
        "restricted_d.md": ("u-d", 5, "recall_strong", []),
        "topic/README.md": ("u-g", 5, "recall_strong", []),
        "topic/inner_h.md": ("u-h", 5, "recall_strong", []),
    }
    assert report["entries"] == 6


def test_2_0_report_equals_1x(tmp_path):
    pair = make_pair(tmp_path)
    assert _report(pair.two) == _report(pair.one)
    one = lint.lint_folder(
        pair.one,
        injected_texts=[],
        allow_cloud=False,
        allow_cloud_body=False,
        dispatcher=None,
        min_score=5,
    )
    two = lint.lint_folder(
        pair.two,
        injected_texts=[],
        allow_cloud=False,
        allow_cloud_body=False,
        dispatcher=None,
        min_score=5,
    )
    assert two["entries"] == one["entries"]


def test_2_0_generated_index_not_linted(tmp_path):
    pair = make_pair(tmp_path)
    assert "index.md" not in _report(pair.two)


def test_mixed_folder_lints_same_set(tmp_path):
    pair = make_pair(tmp_path / "p")
    assert _report(make_mixed(tmp_path)) == _report(pair.one)


def test_unreadable_memory_left_out(tmp_path):
    pair = make_pair(tmp_path)
    path = pair.two / "access_e.md"
    text = path.read_text(encoding="utf-8")
    assert "x-memforge-access: team-x" in text
    new_text = text.replace("x-memforge-access: team-x", "x-memforge-access: team-y")
    assert new_text != text
    path.write_text(new_text, encoding="utf-8", newline="\n")
    report = _report(pair.two)
    assert "access_e.md" not in report
    assert {
        "decision_a.md",
        "detail_c.md",
        "restricted_d.md",
        "topic/README.md",
        "topic/inner_h.md",
    } <= set(report)


def test_cloud_egress_ceiling_from_bare_mirrors(tmp_path):
    pair = make_pair(tmp_path)
    fm_d, _ = parse((pair.two / "restricted_d.md").read_text(encoding="utf-8"))
    fm_e, _ = parse((pair.two / "access_e.md").read_text(encoding="utf-8"))
    fm_a, _ = parse((pair.two / "decision_a.md").read_text(encoding="utf-8"))
    assert lint.cloud_egress_eligible(fm_d) == "sensitivity_above_ceiling"
    assert lint.cloud_egress_eligible(fm_e) == "access_restricted"
    assert lint.cloud_egress_eligible(fm_a) is None


def _cloud_dispatch_records(folder: Path) -> dict:
    report = lint.lint_folder(
        folder,
        injected_texts=[],
        allow_cloud=True,
        allow_cloud_body=False,
        dispatcher="cloud-dispatcher-example",
        min_score=5,
    )
    return {rec["path"]: rec.get("llm") for rec in report["records"]}


def test_cloud_dispatch_skips_restricted_in_2_0(tmp_path, monkeypatch):
    pair = make_pair(tmp_path)
    payloads: list[str] = []

    def fake_dispatch(dispatcher: str, payload: str) -> dict:
        payloads.append(payload)
        return {"suggestion": "x"}

    monkeypatch.setattr(lint, "_dispatch_llm", fake_dispatch)
    records_two = _cloud_dispatch_records(pair.two)
    assert records_two["restricted_d.md"] == {"skipped": "sensitivity_above_ceiling"}
    assert records_two["access_e.md"] == {"skipped": "access_restricted"}
    assert not any("Delta" in p or "Epsilon" in p for p in payloads)
    records_one = _cloud_dispatch_records(pair.one)
    assert records_one == records_two


def test_unreadable_memory_never_dispatched(tmp_path, monkeypatch):
    pair = make_pair(tmp_path)
    path = pair.two / "access_e.md"
    text = path.read_text(encoding="utf-8")
    assert "x-memforge-access: team-x" in text
    new_text = text.replace("x-memforge-access: team-x", "x-memforge-access: team-y")
    assert new_text != text
    path.write_text(new_text, encoding="utf-8", newline="\n")
    payloads: list[str] = []

    def fake_dispatch(dispatcher: str, payload: str) -> dict:
        payloads.append(payload)
        return {"suggestion": "x"}

    monkeypatch.setattr(lint, "_dispatch_llm", fake_dispatch)
    records = _cloud_dispatch_records(pair.two)
    assert not any("Epsilon" in p for p in payloads)
    assert "access_e.md" not in records