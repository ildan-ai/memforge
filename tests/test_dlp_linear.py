"""The private-key block scan takes time in proportion to the text, and finds what it found."""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from memforge.cli import dlp_scan

BODY = "A" * 120
BEGIN = "-----BEGIN {} PRIVATE KEY-----"
END = "-----END {} PRIVATE KEY-----"


def _block(kind: str, body: str = BODY) -> str:
    return f"{BEGIN.format(kind)}\n{body}\n{END.format(kind)}\n"


def _old_blocks(text: str, name: str) -> list[tuple[int, int]]:
    """What the pattern's own regex matches, the reference for the linear scan."""
    pat = next(p for p in dlp_scan.PATTERNS if p.name == name)
    return [(m.start(), m.end()) for m in pat.regex.finditer(text)]


CASES = [
    _block("RSA"),
    _block("EC") + "text between\n" + _block("RSA"),
    BEGIN.format("RSA") + "\n" + BODY + "\n" + _block("EC"),
    _block("RSA", "short"),
    _block("RSA", "B" * 99),
    _block("RSA", "B" * 100),
    BEGIN.format("RSA") + "\n" + _block("DSA"),
    "no key here\n",
    BEGIN.format("RSA") + BODY + END.format("EC") + END.format("RSA"),
    _block("OPENSSH") + _block("PGP"),
    "-----BEGIN " + "PRIVATE KEY-----" + BODY + "-----END " + "PRIVATE KEY-----",  # split: a secret scan must not read this line as a key
    BEGIN.format("RSA") * 3 + BODY + END.format("RSA") * 2,
]


@pytest.mark.parametrize("name", ["private_key_pem_body", "ssh_private_key_body"])
@pytest.mark.parametrize("text", CASES)
def test_the_linear_scan_matches_what_the_regex_matched(name, text):
    assert dlp_scan._block_matches(name, text) == _old_blocks(text, name)


@pytest.mark.parametrize(
    "unit",
    [BEGIN.format("RSA") + "\n", BEGIN.format("OPENSSH") + "\n", "eyJ", "sk-", "AKIA"],
    ids=["begin-rsa", "begin-openssh", "eyj", "sk", "akia"],
)
def test_text_that_never_closes_is_scanned_in_linear_time(unit, tmp_path):
    size = 280 * 1024
    text = (unit * (size // len(unit) + 1))[:size]
    start = time.perf_counter()
    dlp_scan.scan_text(text, Path("n.md"))
    assert time.perf_counter() - start < 5.0


# Every private-key kind, on one line, on many lines and mixed: the per-line
# pass must be as linear as the whole-text pass, and report the same findings.
KINDS = ["RSA", "DSA", "EC", "PGP", "ENCRYPTED", "OPENSSH", ""]


def _begin(kind: str) -> str:
    return f"-----BEGIN {kind + ' ' if kind else ''}PRIVATE KEY-----"


def _layouts(kind: str, size: int) -> dict[str, str]:
    unit = _begin(kind)
    one = (unit * (size // len(unit) + 1))[:size]
    many = ((unit + "\n") * (size // (len(unit) + 1) + 1))[:size]
    mixed = ((unit * 3 + "\n") * (size // (3 * len(unit) + 1) + 1))[:size]
    return {"one-line": one, "many-lines": many, "mixed": mixed}


def _findings(text: str) -> list[tuple[int, str, str]]:
    return sorted(
        (f.line_no, f.pattern, f.excerpt)
        for f in dlp_scan.scan_text(text, Path("n.md"))
    )


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("layout", ["one-line", "many-lines", "mixed"])
def test_private_key_markers_that_never_close_are_linear_in_every_layout(kind, layout):
    text = _layouts(kind, 280 * 1024)[layout]
    start = time.perf_counter()
    dlp_scan.scan_text(text, Path("n.md"))
    assert time.perf_counter() - start < 5.0


def test_a_run_of_markers_up_to_the_scan_limit_finishes():
    text = _layouts("RSA", dlp_scan.MAX_SCAN_BYTES)["one-line"]
    start = time.perf_counter()
    dlp_scan.scan_text(text, Path("n.md"))
    assert time.perf_counter() - start < 60.0


LINE_CASES = [
    "key: " + _block("RSA").replace("\n", " "),
    _block("EC").replace("\n", " ") + " " + _block("RSA").replace("\n", " "),
    BEGIN.format("RSA") + BODY + END.format("RSA"),
    BEGIN.format("RSA") * 3 + BODY + END.format("RSA") * 2,
    BEGIN.format("RSA") + "short" + END.format("RSA"),
    "-----BEGIN OPENSSH PRIVATE KEY-----" + BODY + "-----END OPENSSH PRIVATE KEY----- tail",
]


@pytest.mark.parametrize("text", LINE_CASES + CASES)
def test_the_findings_equal_those_of_the_old_expressions(text):
    """Old behavior: each body pattern's own regex run on every line and on the whole text."""
    old = []
    for line_no, line in enumerate(text.splitlines(), 1):
        for pat in dlp_scan.PATTERNS:
            if pat.name.endswith("_body"):
                old.extend((line_no, pat.name) for _ in pat.regex.finditer(line))
    for pat in dlp_scan.PATTERNS:
        if pat.name.endswith("_body"):
            for m in pat.regex.finditer(text):
                old.append((text.count("\n", 0, m.start()) + 1, pat.name))
    new = [
        (f.line_no, f.pattern)
        for f in dlp_scan.scan_text(text, Path("n.md"))
        if f.pattern.endswith("_body")
    ]
    assert sorted(set(new)) == sorted(set(old))
