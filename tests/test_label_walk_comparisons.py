"""Label-walk comparisons: which deleted bodies are compared, and taking from
the graveyard with or without the new label gives the same findings."""

from __future__ import annotations

import random
from pathlib import Path

from memforge.cli import _concurrency_audit as audit
from tests.label_audit_support import (
    commit,
    git,
    init_repo,
    label_findings,
    write_mem,
)


_SHARED = "".join(
    f"Shared line {i} of a long common body that is similar across memories.\n"
    for i in range(29)
)


def _similar_body(tail: str) -> str:
    return _SHARED + tail


def _delete_all(repo: Path, names: list[str]) -> None:
    git(repo, "rm", "-q", *(f"memory/{name}" for name in names))
    commit(repo, "delete all")


def test_no_body_is_compared_when_no_deleted_label_could_make_a_finding(
    tmp_path: Path, monkeypatch
) -> None:
    repo = init_repo(tmp_path / "repo")
    deleted = []
    for i in range(5):
        name = f"old-{i}.md"
        deleted.append(name)
        write_mem(
            repo, name, f"mem-old-{i}", sens="internal",
            body=_similar_body(f"Old ending {i}.\n"),
        )
    commit(repo, "seed old memories")
    _delete_all(repo, deleted)
    for i in range(3):
        write_mem(
            repo, f"new-{i}.md", f"mem-new-{i}", sens="internal",
            body=_similar_body(f"New ending {i}.\n"),
        )
    commit(repo, "add new memories")

    calls = 0
    original = audit._similar

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(audit, "_similar", counting)

    findings = label_findings(repo)

    assert findings == []
    assert calls == 0


def test_a_similar_deleted_restricted_memory_is_still_found_among_many_others(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    deleted = []
    for i in range(5):
        name = f"old-{i}.md"
        deleted.append(name)
        sens = "restricted" if i == 2 else "internal"
        write_mem(
            repo, name, f"mem-old-{i}", sens=sens,
            body=_similar_body(f"Old ending {i}.\n"),
        )
    commit(repo, "seed old memories")
    _delete_all(repo, deleted)
    for i in range(3):
        if i == 1:
            body = _similar_body("Old ending 2.\n") + "One extra line.\n"
        else:
            body = _similar_body(f"New ending {i}.\n")
        write_mem(repo, f"new-{i}.md", f"mem-new-{i}", sens="internal", body=body)
    commit(repo, "add new memories")

    findings = label_findings(repo)

    assert any("sensitivity lowering" in f for f in findings)


def test_take_with_the_new_label_gives_the_same_findings_as_take_without_it() -> None:
    rng = random.Random(7)
    bases = (
        "abc def " * 30,
        "0123456789 " * 25,
    )
    sensitivities = ["public", "internal", "restricted", "privileged"]
    accesses = ["team-a", "team-b"]

    def random_state():
        d = {"sensitivity": rng.choice(sensitivities)}
        if rng.random() < 0.5:
            d["access"] = rng.choice(accesses)
        return audit._label_state(d)

    def random_body() -> str:
        return rng.choice(bases) + f" suffix-{rng.randrange(1000)}\n"

    for _ in range(400):
        graveyard = audit._Graveyard()
        for _ in range(rng.randint(1, 8)):
            state = random_state()
            body = random_body()
            graveyard.add(body, state)
        after = random_state()
        new_body = random_body()

        def kinds(befores):
            return [
                (kind, before[0])
                for kind, before in audit._kinds_against(befores, after)
            ]

        assert kinds(graveyard.take(new_body, after)) == kinds(graveyard.take(new_body))
