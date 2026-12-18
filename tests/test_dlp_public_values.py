"""The DLP store scan passes the public values MemForge writes into a store
and still finds a secret that sits beside one of them.

Every value used as a secret here is made at run time from a digest, so no
fixture in this file reads as a credential to a secret scanner.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from memforge import recall
from memforge._programs import find_program
from memforge.cli import audit_log, dlp_scan

DEEP = find_program("detect-secrets") is not None
LAYERS = [
    pytest.param(False, id="pattern-layer"),
    pytest.param(True, id="deep-layer", marks=pytest.mark.skipif(not DEEP, reason="detect-secrets is not installed")),
]

MEMORY = (
    "---\nname: Seed rule\ndescription: A rule for the probe store\ntype: feedback\n---\n\n"
    "Use spaces.\n\n**Why:** diffs stay readable.\n**How to apply:** always.\n"
)


def _digest(seed: str) -> str:
    """A 64-character hex digest: the form of a public fingerprint, or of a
    hex secret when it is not in a fingerprint's place."""
    return hashlib.sha256(seed.encode()).hexdigest()


def _token(seed: str) -> str:
    """A 43-character base64 token with no keyword beside it: the shape of a
    bare secret access key."""
    return base64.b64encode(hashlib.sha256(seed.encode()).digest()).decode().rstrip("=")


def _blob(*parts: bytes) -> str:
    return base64.b64encode(b"".join(struct.pack(">I", len(p)) + p for p in parts)).decode()


def _key_bytes(seed: str, size: int) -> bytes:
    return (hashlib.sha256(seed.encode()).digest() * (size // 32 + 1))[:size]


def _ed25519() -> str:
    return "ssh-ed25519 " + _blob(b"ssh-ed25519", _key_bytes("ed", 32))


def _modulus(seed: str, size: int = 384) -> bytes:
    """An odd number with its top bit set, written as ssh writes a modulus."""
    body = bytearray(_key_bytes(seed, size))
    body[0] |= 0x80
    body[-1] |= 1
    return b"\x00" + bytes(body)


def _rsa() -> str:
    return "ssh-rsa " + _blob(b"ssh-rsa", b"\x01\x00\x01", _modulus("rsa"))


# (prime, b) of y^2 = x^3 - 3x + b, from `openssl ecparam -param_enc explicit`.
_CURVE_PARAMETERS = {
    "nistp256": (
        2**256 - 2**224 + 2**192 + 2**96 - 1,
        0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B,
    ),
    "nistp384": (
        2**384 - 2**128 - 2**96 + 2**32 - 1,
        0xB3312FA7E23EE7E4988E056BE3F82D19181D9C6EFE8141120314088F5013875AC656398D8A2ED19D2A85C8EDD3EC2AEF,
    ),
    "nistp521": (
        2**521 - 1,
        0x0051953EB9618E1C9A1F929A21A0B68540EEA2DA725B99B315F3B8B489918EF109E156193951EC7E937B1652C0BD3BB1BF073573DF883D2C34F1EF451FD46B503F00,
    ),
}


def _curve_point(curve: str, size: int, seed: str = "") -> bytes:
    """A point on the named curve in the uncompressed form (the three curves
    have a prime of 3 mod 4, so a square root is one power)."""
    prime, b = _CURVE_PARAMETERS[curve]
    x = int.from_bytes(_key_bytes(curve + seed, size), "big") % prime
    while True:
        rhs = (x**3 - 3 * x + b) % prime
        y = pow(rhs, (prime + 1) // 4, prime)
        if y * y % prime == rhs:
            return b"\x04" + x.to_bytes(size, "big") + y.to_bytes(size, "big")
        x += 1


def _ecdsa(curve: str, size: int) -> str:
    point = _curve_point(curve, (size - 1) // 2)
    return f"ecdsa-sha2-{curve} " + _blob(f"ecdsa-sha2-{curve}".encode(), curve.encode(), point)


def _private_block() -> str:
    """A PEM-style private key block, assembled so the source never holds one."""
    kind = "OPENSSH PRIVATE " + "KEY"
    body = base64.b64encode(_key_bytes("block", 330)).decode()
    lines = [body[i:i + 70] for i in range(0, len(body), 70)]
    return "\n".join([f"-----BEGIN {kind}-----", *lines, f"-----END {kind}-----"]) + "\n"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _store(tmp_path: Path) -> Path:
    store = tmp_path / "store"
    _write(store / "seed.md", MEMORY)
    return store


def _scan(tmp_path, monkeypatch, capsys, store, deep, *extra):
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    argv = ["memory-dlp-scan", "--memory-folders", "--strict", *([] if deep else ["--no-detect-secrets"]), *extra]
    monkeypatch.setattr(sys, "argv", argv)
    rc = dlp_scan.main()
    captured = capsys.readouterr()
    return rc, captured.out


def _write_recall_index(store: Path) -> dict:
    payload = recall.build_index(store)
    recall.write_index(store, payload)
    return payload


def _rewrite_index(store: Path, change) -> None:
    """Edit the real index and write it back in the layout MemForge writes."""
    path = store / ".memforge" / "recall-index.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    change(payload)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")


def _line_of(path: Path, needle: str) -> int:
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if needle in line:
            return number
    raise AssertionError(f"{needle!r} is not in {path}")


def _found(out: str, name: str, line: int) -> bool:
    return f"{name}:{line} " in out


# ---------------------------------------------------------------------------
# A clean store passes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("deep", LAYERS)
def test_control_a_secret_in_a_plain_file_is_found(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write(store / "notes.txt", f"key {_token('control')}\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "notes.txt", 1)


@pytest.mark.parametrize("deep", LAYERS)
def test_recall_index_passes(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write_recall_index(store)
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
def test_recall_index_of_a_store_with_a_long_path_passes(tmp_path, monkeypatch, capsys, deep):
    # The index names the folder it was built for; a long path without a
    # dash reads as a bare secret.
    store = tmp_path / "q7Zk2XvB9mTa4RcLw8NpY3eHd6SfJ5uG1oQiE0" / "memoryStoreRoot"
    _write(store / "seed.md", MEMORY)
    _write_recall_index(store)
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
def test_signer_list_passes(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    lines = [
        "# Signers allowed to change this store.",
        f'alice@example.com namespaces="git" {_ed25519()}',
        f'bob@example.com namespaces="git" {_rsa()}',
        f'carol@example.com namespaces="git" {_ecdsa("nistp256", 65)}',
        f'dave@example.com namespaces="git" {_ecdsa("nistp384", 97)} dave@laptop',
        f'erin@example.com namespaces="git" {_ecdsa("nistp521", 133)}',
        "",
    ]
    _write(store / ".memforge" / "allowed_signers", "\n".join(lines))
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
def test_gpg_fingerprint_list_passes(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    fingerprints = [_digest("a")[:40], _digest("b")[:40].upper()]
    _write(store / ".memforge" / "allowed_gpg_fingerprints",
           f"# one primary key per line\n{fingerprints[0]}\n  {fingerprints[1]}  # carol\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_waiver_list_passes(tmp_path, monkeypatch, capsys, deep, quote):
    store = _store(tmp_path)
    ids = [_digest("c1")[:40], _digest("c2")[:40], _digest("c3")]
    items = "".join(f"  - {quote}{i}{quote}\n" for i in ids)
    _write(store / ".memforge" / "audit-waivers.yaml",
           f"reason: migration-era commits\nsuperseded_transition_waived_before: 2026-01-01\nwaived_commits:\n{items}")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
def test_waiver_list_with_items_at_the_margin_passes(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write(store / ".memforge" / "audit-waivers.yaml",
           f"waived_commits:\n- {_digest('m1')[:40]}  # the first migration\n- {_digest('m2')[:40]}\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


# The migration escapes every character outside ASCII in this file, so a memory with one must not make it look foreign.
@pytest.mark.parametrize("deep", LAYERS)
def test_migration_links_with_escaped_characters_pass(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    links = {"version": 1, "base": _digest("base")[:40], "files": {"caf\u00e9.md": [["\u2013 a", "b"]]}}
    _write(store / ".memforge" / "migration-2.0-links.json", json.dumps(links, indent=1, sort_keys=True) + "\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
def test_migration_links_pass(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write(store / ".memforge" / "migration-2.0-links.json",
           json.dumps({"version": 1, "base": _digest("base")[:40], "files": {}}, indent=1, sort_keys=True) + "\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
def test_audit_log_passes(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    for name in ("seed.md", "other.md"):
        audit_log.append_record(
            store, "write", store / name, _digest("before" + name), _digest("after" + name), "ops@example", {}
        )
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
def test_a_store_with_every_file_passes(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write_recall_index(store)
    _write(store / ".memforge" / "allowed_signers", f'alice@example.com namespaces="git" {_ed25519()}\n')
    _write(store / ".memforge" / "allowed_gpg_fingerprints", _digest("g")[:40] + "\n")
    _write(store / ".memforge" / "audit-waivers.yaml", f"waived_commits:\n  - {_digest('w')[:40]}\n")
    _write(store / ".memforge" / "allowed_identities", "alice@example.com https://token.example.com\n")
    _write(store / ".memforge" / "snoozes" / "topic.yaml", "snoozed_until: 2027-01-31\nsnooze_reason: waiting on review\n")
    _write(store / ".memforge" / "config.yaml", 'spec_version: "2.0.0"\n')
    _write(store / ".memforge" / "migrate-state.json", '{"attempts": 0, "last_call": 1797393928.5}\n')
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


# ---------------------------------------------------------------------------
# A secret beside a public value is still found, with its own line number
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("deep", LAYERS)
def test_secret_in_another_key_of_the_index_is_found(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write_recall_index(store)
    _rewrite_index(store, lambda p: p.update({"note": _token("note")}))
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    line = _line_of(store / ".memforge" / "recall-index.json", '"note"')
    assert rc == 1 and _found(out, "recall-index.json", line)
    assert "fingerprint" not in out


@pytest.mark.parametrize("deep", LAYERS)
def test_secret_nested_under_a_fingerprint_key_is_found(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write_recall_index(store)
    _rewrite_index(store, lambda p: p.update({"manifest": {"fingerprint": _digest("nested")}}))
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    path = store / ".memforge" / "recall-index.json"
    assert rc == 1 and _found(out, "recall-index.json", _line_of(path, _digest("nested")))


@pytest.mark.parametrize("deep", LAYERS)
def test_secret_in_the_index_fingerprint_place_with_the_wrong_form_is_found(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write_recall_index(store)
    forms = {"too long": _digest("long") + "ab", "too short": _digest("short")[:63],
             "upper case": _digest("up").upper(), "not hex": _token("nothex")}
    for name, value in forms.items():
        _rewrite_index(store, lambda p: p.update({"fingerprint": value}))
        rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
        path = store / ".memforge" / "recall-index.json"
        assert rc == 1 and _found(out, "recall-index.json", _line_of(path, '"fingerprint"')), name


@pytest.mark.parametrize("deep", LAYERS)
def test_repeated_key_in_the_index_leaves_the_whole_file_scanned(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write_recall_index(store)
    path = store / ".memforge" / "recall-index.json"
    text = path.read_text(encoding="utf-8")
    secret = _digest("repeat")
    path.write_text(text.replace('\n "built_ns"', f'\n "fingerprint": "{secret}",\n "built_ns"'), encoding="utf-8", newline="\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "recall-index.json", _line_of(path, secret))


@pytest.mark.parametrize("deep", LAYERS)
def test_index_not_in_the_layout_memforge_writes_is_scanned_whole(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write_recall_index(store)
    path = store / ".memforge" / "recall-index.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8", newline="\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "recall-index.json", _line_of(path, '"fingerprint"'))


def _as_crlf(path: Path) -> None:
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))


# Windows writes these two files with CRLF line ends; the layout is the same file.
@pytest.mark.parametrize("deep", LAYERS)
def test_json_files_with_windows_line_ends_pass(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write_recall_index(store)
    links = _write(store / ".memforge" / "migration-2.0-links.json",
                   json.dumps({"version": 1, "base": _digest("base")[:40], "files": {}}, indent=1, sort_keys=True) + "\n")
    _as_crlf(store / ".memforge" / "recall-index.json")
    _as_crlf(links)
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
def test_json_file_with_mixed_line_ends_is_scanned_whole(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write_recall_index(store)
    path = store / ".memforge" / "recall-index.json"
    _as_crlf(path)
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n", 1))
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "recall-index.json", _line_of(path, '"fingerprint"'))


@pytest.mark.parametrize("deep", LAYERS)
def test_index_folder_that_is_not_the_store_is_scanned(tmp_path, monkeypatch, capsys, deep):
    store = tmp_path / "q7Zk2XvB9mTa4RcLw8NpY3eHd6SfJ5uG1oQiE0" / "memoryStoreRoot"
    _write(store / "seed.md", MEMORY)
    _write_recall_index(store)
    other = tmp_path / "w3Hn8ByT5kLq2XcV9dRz6MaP4sUj7EgF1oKiN0vC7x" / "elsewhereStoreRoot"
    _rewrite_index(store, lambda p: p.update({"folder": str(other)}))
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "recall-index.json", 4)


@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("where", [
    ("recall-index.json",),
    ("sub", ".memforge", "recall-index.json"),
    (".memforge", "sub", "recall-index.json"),
    ("memory", "recall-index.json"),
])
def test_the_same_file_in_another_place_gets_no_exemption(tmp_path, monkeypatch, capsys, deep, where):
    store = _store(tmp_path)
    _write_recall_index(store)
    other = store.joinpath(*where)
    _write(other, (store / ".memforge" / "recall-index.json").read_text(encoding="utf-8"))
    (store / ".memforge" / "recall-index.json").unlink()
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and "recall-index.json" in out


@pytest.mark.parametrize("deep", LAYERS)
def test_the_same_name_with_other_case_gets_no_exemption(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write(store / ".memforge" / "Allowed_Signers", f'alice@example.com namespaces="git" {_rsa()}\n')
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and "Allowed_Signers" in out


@pytest.mark.parametrize("deep", LAYERS)
def test_named_file_is_scanned_whole(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write_recall_index(store)
    index = store / ".memforge" / "recall-index.json"
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["memory-dlp-scan", "--paths", str(index), "--strict",
                                      *([] if deep else ["--no-detect-secrets"])])
    assert dlp_scan.main() == 1
    assert "recall-index.json" in capsys.readouterr().out


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen is not installed")
@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("kind,bits", [("ed25519", None), ("rsa", "2048"), ("ecdsa", "256"), ("ecdsa", "384"), ("ecdsa", "521")])
def test_a_public_key_ssh_keygen_made_passes(tmp_path, monkeypatch, capsys, deep, kind, bits):
    keys = tmp_path / "keys"
    keys.mkdir()
    command = ["ssh-keygen", "-q", "-t", kind, "-N", "", "-f", str(keys / "k")]
    subprocess.run(command + (["-b", bits] if bits else []), check=True, capture_output=True)
    public = (keys / "k.pub").read_text(encoding="utf-8").split()
    store = _store(tmp_path)
    _write(store / ".memforge" / "allowed_signers", f'alice@example.com namespaces="git" {public[0]} {public[1]}\n')
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


# gpg list ------------------------------------------------------------------


@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("suffix", [" # " + _token("gc"), " " + _token("gt"), "\t#" + _token("gn")], ids=["comment", "trailing-field", "tab-then-hash"])
def test_secret_beside_a_gpg_fingerprint_is_found(tmp_path, monkeypatch, capsys, deep, suffix):
    store = _store(tmp_path)
    _write(store / ".memforge" / "allowed_gpg_fingerprints", f"{_digest('x')[:40]}\n{_digest('y')[:40]}{suffix}\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "allowed_gpg_fingerprints", 2)
    assert not _found(out, "allowed_gpg_fingerprints", 1)


@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("line", [_digest("l41")[:41], _digest("l64")])
def test_a_gpg_line_of_the_wrong_length_is_scanned(tmp_path, monkeypatch, capsys, deep, line):
    store = _store(tmp_path)
    _write(store / ".memforge" / "allowed_gpg_fingerprints", line + "\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "allowed_gpg_fingerprints", 1)


# signer list ---------------------------------------------------------------


@pytest.mark.parametrize("deep", LAYERS)
def test_secret_in_the_comment_of_a_signer_line_is_found(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write(store / ".memforge" / "allowed_signers",
           f'alice@example.com namespaces="git" {_ed25519()}\nbob@example.com namespaces="git" {_ed25519()} {_token("sc")}\n')
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "allowed_signers", 2) and not _found(out, "allowed_signers", 1)


@pytest.mark.parametrize("deep", LAYERS)
def test_a_key_shaped_value_in_the_comment_of_a_signer_line_is_found(tmp_path, monkeypatch, capsys, deep):
    # Only the key field is a public key's place; a second type-and-key pair
    # after it is comment text, even when it decodes as a public key.
    store = _store(tmp_path)
    hidden = "ssh-ed25519 " + _blob(b"ssh-ed25519", _key_bytes("hidden", 32))
    _write(store / ".memforge" / "allowed_signers",
           f'alice@example.com namespaces="git" {_ed25519()}\n'
           f'bob@example.com namespaces="git" {_ed25519()} {hidden}\n')
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "allowed_signers", 2) and not _found(out, "allowed_signers", 1)


@pytest.mark.parametrize("deep", LAYERS)
def test_a_key_shaped_value_after_a_key_of_an_unlisted_type_is_found(tmp_path, monkeypatch, capsys, deep):
    # The key field is the first key type on the line. When this module does
    # not know that type, a later known pair in the comment is not the key.
    store = _store(tmp_path)
    hidden = "ssh-ed25519 " + _blob(b"ssh-ed25519", _key_bytes("hidden2", 32))
    _write(store / ".memforge" / "allowed_signers",
           f'bob@example.com namespaces="git" ssh-future-type AAAAAAAA {hidden}\n')
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "allowed_signers", 1)


@pytest.mark.parametrize("deep", LAYERS)
def test_a_private_key_block_in_the_signer_list_is_found(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write(store / ".memforge" / "allowed_signers", f'alice@example.com namespaces="git" {_ed25519()}\n' + _private_block())
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and "private_key" in out


def _signer_blobs() -> dict[str, str]:
    pub = _key_bytes("ed", 32)
    return {
        "private key after the type": "ssh-ed25519 " + _blob(b"ssh-ed25519", pub, _key_bytes("priv", 64)),
        "type inside differs": "ssh-ed25519 " + _blob(b"ssh-rsa", b"\x01\x00\x01", _modulus("rsa")),
        "rsa exponent that is not in use": "ssh-rsa " + _blob(b"ssh-rsa", b"\x01\x23\x45", _modulus("rsx")),
        "rsa modulus that is even": "ssh-rsa " + _blob(b"ssh-rsa", b"\x01\x00\x01", _modulus("rsy")[:-1] + b"\x02"),
        "rsa modulus of an odd length": "ssh-rsa " + _blob(b"ssh-rsa", b"\x01\x00\x01", _modulus("rsz", 383)),
        "rsa modulus too long": "ssh-rsa " + _blob(b"ssh-rsa", b"\x01\x00\x01", _modulus("rsl", 3000)),
        "dsa key": "ssh-dss " + _blob(b"ssh-dss", *[_key_bytes("d" + str(i), 40) for i in range(4)]),
        "bytes after the key": "ssh-ed25519 " + base64.b64encode(
            base64.b64decode(_blob(b"ssh-ed25519", pub)) + _key_bytes("tail", 40)).decode(),
        "short key": "ssh-ed25519 " + _blob(b"ssh-ed25519", pub[:30]),
        "not base64": "ssh-ed25519 " + _token("nb") + "!!",
        "certificate type": "ssh-ed25519-cert-v01@openssh.com " + _blob(b"ssh-ed25519-cert-v01@openssh.com", pub, _key_bytes("c", 200)),
        "curve differs": "ecdsa-sha2-nistp256 " + _blob(b"ecdsa-sha2-nistp256", b"nistp384", b"\x04" + _key_bytes("p", 64)),
        "point of the wrong size": "ecdsa-sha2-nistp256 " + _blob(b"ecdsa-sha2-nistp256", b"nistp256", b"\x04" + _key_bytes("q", 70)),
        "point off the curve": "ecdsa-sha2-nistp256 " + _blob(
            b"ecdsa-sha2-nistp256", b"nistp256", b"\x04" + _key_bytes("off", 64)),
        "point with one byte changed": "ecdsa-sha2-nistp384 " + _blob(
            b"ecdsa-sha2-nistp384", b"nistp384", _curve_point("nistp384", 48)[:-1] + b"\x01"),
    }


@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("name", sorted(_signer_blobs()))
def test_a_key_that_is_not_a_public_key_of_its_type_is_scanned(tmp_path, monkeypatch, capsys, deep, name):
    store = _store(tmp_path)
    _write(store / ".memforge" / "allowed_signers", f'alice@example.com namespaces="git" {_signer_blobs()[name]}\n')
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "allowed_signers", 1)


# waiver list ---------------------------------------------------------------


@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("tail", ["  # " + _token("wc"), " # " + _digest("wh")], ids=["base64-comment", "hex-comment"])
def test_secret_in_the_comment_of_a_waiver_item_is_found(tmp_path, monkeypatch, capsys, deep, tail):
    store = _store(tmp_path)
    _write(store / ".memforge" / "audit-waivers.yaml",
           f"waived_commits:\n  - {_digest('k1')[:40]}\n  - {_digest('k2')[:40]}{tail}\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "audit-waivers.yaml", 3) and not _found(out, "audit-waivers.yaml", 2)


@pytest.mark.parametrize("deep", LAYERS)
def test_secret_in_another_waiver_key_is_found(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write(store / ".memforge" / "audit-waivers.yaml",
           f"reason: {_token('wr')}\nwaived_commits:\n  - {_digest('k3')[:40]}\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "audit-waivers.yaml", 1) and not _found(out, "audit-waivers.yaml", 3)


@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("text", [
    "other_key:\n  - {h}\n",
    "waived_commits: [{h}]\n",
    "waived_commits:\n  - |\n    {h}\n",
    "waived_commits:\n  - {h}\n    {t}\n",
    "waived_commits:\n  - {h}#{t}\n",
    "reason: x\n  - {h}\n",
])
def test_a_hex_id_outside_the_waiver_list_is_scanned(tmp_path, monkeypatch, capsys, deep, text):
    store = _store(tmp_path)
    _write(store / ".memforge" / "audit-waivers.yaml", text.format(h=_digest("out")[:40], t=_token("wt")))
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and "audit-waivers.yaml" in out


@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("size", [40, 64])
def test_waiver_baseline_passes(tmp_path, monkeypatch, capsys, deep, quote, size):
    store = _store(tmp_path)
    _write(store / ".memforge" / "audit-waivers.yaml",
           f"reason: baseline\nwaived_through: {quote}{_digest('bl')[:size]}{quote}\n"
           f"waived_commits:\n  - {_digest('c1')[:40]}\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
def test_waiver_baseline_in_capitals_passes(tmp_path, monkeypatch, capsys, deep):
    # The audit reads a baseline in either case, so the scan leaves out either.
    store = _store(tmp_path)
    _write(store / ".memforge" / "audit-waivers.yaml", f'waived_through: "{_digest("bu")[:40].upper()}"\n')
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("tail", ["  # " + _token("bc"), " # " + _digest("bh")], ids=["base64-comment", "hex-comment"])
def test_secret_in_the_comment_of_the_waiver_baseline_is_found(tmp_path, monkeypatch, capsys, deep, tail):
    store = _store(tmp_path)
    _write(store / ".memforge" / "audit-waivers.yaml",
           f'reason: baseline\nwaived_through: "{_digest("bt")[:40]}"{tail}\n')
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "audit-waivers.yaml", 2)


@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("text", [
    "waived_through: {h}\n",
    'waived_through: ["{h}"]\n',
    'nested:\n  waived_through: "{h}"\n',
    'waived_through: "{h}"\nwaived_through: "{h}"\n',
    'waived_through: |\n  {h}\n',
    'waived_through: "{h}{t}"\n',
])
def test_a_baseline_outside_its_place_is_scanned(tmp_path, monkeypatch, capsys, deep, text):
    store = _store(tmp_path)
    _write(store / ".memforge" / "audit-waivers.yaml", text.format(h=_digest("ob")[:40], t=_token("ot")))
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and "audit-waivers.yaml" in out


@pytest.mark.parametrize("deep", LAYERS)
def test_a_waiver_file_that_does_not_parse_is_scanned_whole(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write(store / ".memforge" / "audit-waivers.yaml", f"waived_commits:\n  - {_digest('np')[:40]}\n\t- [\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, "audit-waivers.yaml", 2)


# audit log and links -------------------------------------------------------


@pytest.mark.parametrize("deep", LAYERS)
def test_secret_in_an_audit_log_record_is_found(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    audit_log.append_record(store, "write", store / "seed.md", _digest("b"), _digest("a"), "ops@example", {})
    audit_log.append_record(store, "write", store / "seed.md", _digest("a"), _digest("c"), "ops@example",
                            {"note": _token("meta")})
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, ".memforge-audit-log.jsonl", 2) and not _found(out, ".memforge-audit-log.jsonl", 1)


@pytest.mark.parametrize("deep", LAYERS)
def test_secret_after_the_store_path_of_an_audit_record_is_found(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    audit_log.append_record(store, "write", store / _token("fname").replace("/", "x"), _digest("b"), _digest("a"), "ops@example", {})
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, ".memforge-audit-log.jsonl", 1)


@pytest.mark.parametrize("deep", LAYERS)
def test_a_hand_edited_audit_log_is_scanned_whole(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    audit_log.append_record(store, "write", store / "seed.md", _digest("b"), _digest("a"), "ops@example", {})
    log = store / ".memforge-audit-log.jsonl"
    log.write_text(log.read_text(encoding="utf-8").replace('"op":"write"', '"op": "write"'), encoding="utf-8", newline="\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, ".memforge-audit-log.jsonl", 1)


@pytest.mark.parametrize("deep", LAYERS)
def test_a_canonical_line_that_is_not_an_audit_record_is_scanned(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    line = json.dumps({"after_sha256": _digest("x"), "other": 1}, sort_keys=True, separators=(",", ":"))
    _write(store / ".memforge-audit-log.jsonl", line + "\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    assert rc == 1 and _found(out, ".memforge-audit-log.jsonl", 1)


@pytest.mark.parametrize("deep", LAYERS)
def test_secret_in_the_migration_links_is_found(tmp_path, monkeypatch, capsys, deep):
    store = _store(tmp_path)
    _write(store / ".memforge" / "migration-2.0-links.json",
           json.dumps({"version": 1, "base": _digest("b0")[:40], "files": {"x.md": [_token("lk")]}}, indent=1, sort_keys=True) + "\n")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, deep)
    path = store / ".memforge" / "migration-2.0-links.json"
    assert rc == 1 and _found(out, "migration-2.0-links.json", _line_of(path, _token("lk")))
    assert not _found(out, "migration-2.0-links.json", _line_of(path, '"base"'))


# ---------------------------------------------------------------------------
# Spans, and what the deep layer reads
# ---------------------------------------------------------------------------


def test_only_the_value_is_blanked_and_every_line_stays_where_it_was(tmp_path):
    from memforge.cli._dlp_public_values import mask_public_values

    fingerprints = [_digest("s1")[:40], _digest("s2")[:40]]
    text = f"# note\n{fingerprints[0]}\n{fingerprints[1]} # keep this\n"
    shown = mask_public_values((".memforge", "allowed_gpg_fingerprints"), text, tmp_path)
    assert shown == f"# note\n{' ' * 40}\n{' ' * 40} # keep this\n"
    assert len(shown) == len(text) and shown.count("\n") == text.count("\n")


def test_nothing_is_blanked_for_a_name_that_is_not_listed(tmp_path):
    from memforge.cli._dlp_public_values import mask_public_values

    assert mask_public_values(("notes.txt",), _digest("n")[:40] + "\n", tmp_path) is None
    assert mask_public_values((".memforge", "sub", "allowed_gpg_fingerprints"), _digest("n")[:40], tmp_path) is None


def test_text_with_a_nul_is_not_blanked(tmp_path):
    from memforge.cli._dlp_public_values import mask_public_values

    assert mask_public_values((".memforge", "allowed_gpg_fingerprints"), _digest("z")[:40] + "\0\n", tmp_path) is None


_DEEP_STUB = """#!{python}
import json, os, sys
names = sys.argv[sys.argv.index("--") + 1:]
copies = {{n: open(n, encoding="utf-8").read() for n in names}}
with open({record!r}, "a") as handle:
    handle.write(json.dumps({{"cwd": os.getcwd(), "copies": copies, "mode": oct(os.stat(os.getcwd()).st_mode & 0o777)}}) + "\\n")
if os.environ.get("STUB_FAIL"):
    sys.exit(3)
print(json.dumps({{"results": {{}}}}))
"""


@pytest.fixture
def stub(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("stand-in is a POSIX script")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = tmp_path / "calls.jsonl"
    program = bin_dir / "detect-secrets"
    program.write_text(_DEEP_STUB.format(python=sys.executable, record=str(record)), encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return record


def _inside(folder: str, store: Path) -> bool:
    return os.path.realpath(folder).startswith(os.path.realpath(store))


def _calls(record: Path) -> list[dict]:
    return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]


def test_the_deep_layer_reads_the_blanked_copy_in_a_private_folder_that_is_removed(tmp_path, monkeypatch, capsys, stub):
    store = _store(tmp_path)
    fingerprint = _digest("deepfp")[:40]
    _write(store / ".memforge" / "allowed_gpg_fingerprints", f"{fingerprint}\n")
    _write(store / "notes.md", "plain\n")
    rc, _ = _scan(tmp_path, monkeypatch, capsys, store, True)
    assert rc == 0
    blanked = [c for call in _calls(stub) for name, c in call["copies"].items() if name.endswith("allowed_gpg_fingerprints")]
    assert blanked == [" " * 40 + "\n"]
    copies = [call for call in _calls(stub) if not _inside(call["cwd"], store)]
    assert copies and all(call["mode"] == "0o700" for call in copies)
    assert fingerprint not in "".join(c for call in _calls(stub) for c in call["copies"].values())
    assert not any(Path(call["cwd"]).exists() for call in copies)


def test_a_deep_layer_that_fails_on_the_blanked_copy_blocks_and_leaves_no_folder(tmp_path, monkeypatch, capsys, stub):
    store = _store(tmp_path)
    _write(store / ".memforge" / "allowed_gpg_fingerprints", _digest("fail")[:40] + "\n")
    monkeypatch.setenv("STUB_FAIL", "1")
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, True)
    assert rc == 1 and "deep_scan_failed" in out
    copies = [call for call in _calls(stub) if not _inside(call["cwd"], store)]
    assert copies and not any(Path(call["cwd"]).exists() for call in copies)


@pytest.mark.skipif(not DEEP, reason="detect-secrets is not installed")
def test_the_deep_layer_reports_the_secret_line_and_not_the_public_value_lines(tmp_path, monkeypatch, capsys):
    store = _store(tmp_path)
    _write_recall_index(store)
    _rewrite_index(store, lambda p: p.update({"note": _digest("deepnote")}))
    rc, out = _scan(tmp_path, monkeypatch, capsys, store, True)
    path = store / ".memforge" / "recall-index.json"
    deep_lines = {int(n) for n in re.findall(r"recall-index\.json:(\d+)\s+\[detect-secrets:", out)}
    assert rc == 1
    assert deep_lines == {_line_of(path, '"note"')}


# ---------------------------------------------------------------------------
# Staged content
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    return repo


def _staged_scan(repo, monkeypatch, capsys, deep):
    monkeypatch.chdir(repo)
    monkeypatch.setenv("HOME", str(repo.parent))
    monkeypatch.setenv("USERPROFILE", str(repo.parent))
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(repo.parent / "elsewhere"))
    monkeypatch.setattr(sys, "argv", ["memory-dlp-scan", "--staged", "--strict", *([] if deep else ["--no-detect-secrets"])])
    rc = dlp_scan.main()
    return rc, capsys.readouterr().out


@pytest.mark.parametrize("deep", LAYERS)
def test_staged_public_values_in_the_store_files_pass(tmp_path, monkeypatch, capsys, deep):
    repo = _repo(tmp_path)
    _write(repo / "seed.md", MEMORY)
    _write_recall_index(repo)
    _write(repo / ".memforge" / "allowed_signers", f'alice@example.com namespaces="git" {_ed25519()}\n')
    _write(repo / ".memforge" / "allowed_gpg_fingerprints", _digest("sg")[:40] + "\n")
    _write(repo / ".memforge" / "audit-waivers.yaml", f"waived_commits:\n  - {_digest('sw')[:40]}\n")
    audit_log.append_record(repo, "write", repo / "seed.md", _digest("sb"), _digest("sa"), "ops@example", {})
    _git(repo, "add", "-A")
    rc, out = _staged_scan(repo, monkeypatch, capsys, deep)
    assert (rc, out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
def test_a_staged_store_below_the_repository_root_passes(tmp_path, monkeypatch, capsys, deep):
    repo = _repo(tmp_path)
    store = repo / "team-memory"
    _write(store / "seed.md", MEMORY)
    _write_recall_index(store)
    _write(store / ".memforge" / "audit-waivers.yaml", f"waived_commits:\n  - {_digest('sub')[:40]}\n")
    _git(repo, "add", "-A")
    monkeypatch.setenv("MEMFORGE_MEMORY_PATH", str(store))
    monkeypatch.chdir(repo)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["memory-dlp-scan", "--staged", "--strict", *([] if deep else ["--no-detect-secrets"])])
    rc = dlp_scan.main()
    assert (rc, capsys.readouterr().out.splitlines()[0]) == (0, "DLP: clean (0 findings)")


@pytest.mark.parametrize("deep", LAYERS)
@pytest.mark.parametrize("where", [
    ("recall-index.json",),
    ("docs", ".memforge", "recall-index.json"),
    (".memforge", "sub", "recall-index.json"),
])
def test_a_staged_file_of_the_same_name_elsewhere_is_blocked(tmp_path, monkeypatch, capsys, deep, where):
    repo = _repo(tmp_path)
    store = tmp_path / "scratch-store"
    _write(store / "seed.md", MEMORY)
    _write_recall_index(store)
    _write(repo.joinpath(*where), (store / ".memforge" / "recall-index.json").read_text(encoding="utf-8"))
    _git(repo, "add", "-A")
    rc, out = _staged_scan(repo, monkeypatch, capsys, deep)
    assert rc == 1 and "recall-index.json" in out


@pytest.mark.parametrize("deep", LAYERS)
def test_a_staged_secret_beside_a_public_value_is_blocked(tmp_path, monkeypatch, capsys, deep):
    repo = _repo(tmp_path)
    _write(repo / ".memforge" / "audit-waivers.yaml",
           f"waived_commits:\n  - {_digest('st1')[:40]}\n  - {_digest('st2')[:40]} # {_token('stc')}\n")
    _git(repo, "add", "-A")
    rc, out = _staged_scan(repo, monkeypatch, capsys, deep)
    assert rc == 1 and _found(out, "audit-waivers.yaml", 3)
