"""An `audit_blocker` refusal names the document that explains how to accept an old finding."""

from __future__ import annotations

from pathlib import Path

from memforge.migrate import AUDIT_BLOCKER_DOC, Refusal, refusal_notice


def test_the_audit_blocker_notice_names_the_document() -> None:
    notice = refusal_notice(Refusal("audit_blocker"))

    assert "audit_blocker" in notice and AUDIT_BLOCKER_DOC in notice


def test_other_refusals_stay_as_they_were() -> None:
    assert refusal_notice(Refusal("shared_store")) == (
        "memforge: store stays on the 1.x format (shared_store); run `memforge migrate --dry-run` for the plan"
    )


def test_the_named_document_exists_and_explains_the_baseline() -> None:
    doc = Path(__file__).resolve().parent.parent / AUDIT_BLOCKER_DOC
    if not doc.is_file():
        import pytest

        pytest.skip("docs are not part of this tree")
    assert "waived_through" in doc.read_text(encoding="utf-8")
