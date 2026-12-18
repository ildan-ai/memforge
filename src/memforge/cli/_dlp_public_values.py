# Public values MemForge writes into a store, found so the DLP scan can leave
# exactly them out.
#
# A store holds values that look like secrets and are not: the recall index's
# SHA-256 fingerprint, the commit ids in the waiver list, the public keys in
# the signer list. Scanning them makes a clean store fail `--strict`.
#
# The rule, which every reader below follows:
#   - Only a named file, at a fixed place in the store, is read at all.
#   - Only the whole value, in its fixed place and of its fixed form, is
#     reported. The rest of the line, the rest of the file, and any value that
#     is nearly the right form, are scanned as usual.
#   - Any doubt (a parse failure, a duplicate key, a file that is not in the
#     form MemForge writes) reports nothing, so the file is scanned in full.
#
# The caller replaces each reported span with spaces before either scan layer
# reads the text. Spaces keep every line and column where they were and
# cannot join with the text beside them into a longer token.
#
# Residual, by construction: a secret that has exactly the form of a public
# value and sits exactly in its place cannot be told from it, and is not
# reported. See spec/known-limitations.md.

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import struct
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

from memforge.cli.audit_log import (
    LOG_FILENAME as AUDIT_LOG_FILENAME,
    SCHEMA as AUDIT_SCHEMA,
    canonical_json,
)
from memforge.frontmatter import load_bounded

Span = tuple[int, int]

_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX16 = re.compile(r"[0-9a-f]{16}")
_COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def mask_public_values(rel: Sequence[str], text: str, store: Path) -> Optional[str]:
    """``text`` with each public value replaced by spaces, or None when the
    file is not one of the named files or holds no such value.

    ``rel`` is the file's path under ``store``, one name per item.
    """
    reader = _READERS.get(tuple(rel))
    if reader is None or "\0" in text:
        return None
    spans = sorted(reader(text, store))
    if not spans:
        return None
    parts: list[str] = []
    done = 0
    for start, end in spans:
        parts += [text[done:start], " " * (end - start)]
        done = end
    parts.append(text[done:])
    return "".join(parts)


def _lines(text: str) -> Iterator[tuple[int, str]]:
    """(offset, line) for each line, split on newline only. A carriage return
    that ends a line is not part of it."""
    pos = 0
    for raw in text.split("\n"):
        yield pos, raw[:-1] if raw.endswith("\r") else raw
        pos += len(raw) + 1


# ---- JSON files MemForge writes ------------------------------------------


def _canonical_object(text: str, **dump: object) -> Optional[dict]:
    """The JSON object ``text`` holds when ``text`` is exactly what
    ``json.dumps(obj, indent=1, **dump)`` writes (one final newline allowed;
    every line end may be CRLF, as Windows writes them), else None. A file in
    any other layout, with a repeated key, or that does not parse is not one
    of ours."""
    if "\r" in text:
        if text.count("\r\n") != text.count("\n") or text.count("\r\n") != text.count("\r"):
            return None
        text = text.replace("\r\n", "\n")
    body = text[:-1] if text.endswith("\n") else text
    try:
        obj = json.loads(body)
        again = json.dumps(obj, indent=1, **dump)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) and again == body else None


def _member_lines(text: str, key: str, value: re.Pattern) -> list[Span]:
    """The span of the value of top-level string member ``key`` of an object
    written with ``indent=1``, when it has the form ``value``. In that layout
    a line of exactly one space and a quote is a top-level member, never a
    nested one and never part of a string."""
    line = re.compile(
        r'^ ' + re.escape(json.dumps(key)) + r': "(' + value.pattern + r')",?\r?$', re.MULTILINE
    )
    return [m.span(1) for m in line.finditer(text)]


def _top_level_values(text: str, obj: dict, forms: dict[str, re.Pattern]) -> list[Span]:
    spans: list[Span] = []
    for key, form in forms.items():
        value = obj.get(key)
        if not isinstance(value, str) or not form.fullmatch(value):
            continue
        found = _member_lines(text, key, form)
        if len(found) == 1:
            spans += found
    return spans


def _recall_index(text: str, store: Path) -> list[Span]:
    # `fingerprint` is a SHA-256 of the memory files' names, sizes and times;
    # `synonyms_hash` is the first 16 hex digits of a SHA-256. `folder` is the
    # path the index was built for.
    obj = _canonical_object(text, ensure_ascii=False)
    if obj is None:
        return []
    spans = _top_level_values(text, obj, {"fingerprint": _HEX64, "synonyms_hash": _HEX16})
    folder = obj.get("folder")
    if isinstance(folder, str) and folder in _root_forms(store):
        shown = json.dumps(folder, ensure_ascii=False)
        for offset, line in _lines(text):
            if line in (f" \"folder\": {shown},", f" \"folder\": {shown}"):
                start = offset + len(' "folder": "')
                spans.append((start, start + len(shown) - 2))
    return spans


def _migration_links(text: str, store: Path) -> list[Span]:
    # `base` is the commit the migration started from.
    obj = _canonical_object(text, sort_keys=True)
    if obj is None:
        return []
    return _top_level_values(text, obj, {"base": _COMMIT_ID})


_CHAIN_KEYS = ("after_sha256", "before_sha256", "chain_sha256", "prev_chain_sha256")
# The fields of a record `memory-audit-log append` writes; a line with any
# other set of fields is not one of its records.
_RECORD_KEYS = frozenset({
    "schema", "seq", "ts", "operator", "op", "file", "meta", *_CHAIN_KEYS,
})


def _audit_log(text: str, store: Path) -> list[Span]:
    """Each line of the audit log is one record in canonical form; a line in
    any other form is left to the scan. Reported: the four SHA-256 values of a
    record, and the leading store path of its `file`."""
    spans: list[Span] = []
    for offset, line in _lines(text):
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (
            not isinstance(record, dict)
            or set(record) != _RECORD_KEYS
            or record["schema"] != AUDIT_SCHEMA
            or canonical_json(record) != line
        ):
            continue
        spans += _record_spans(record, offset, store)
    return spans


def _record_spans(record: dict, offset: int, store: Path) -> list[Span]:
    spans: list[Span] = []
    pos = 1  # after the opening brace; members follow in sorted key order
    for key in sorted(record):
        value = record[key]
        head = json.dumps(key, ensure_ascii=False) + ":"
        shown = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        inner = offset + pos + len(head) + 1  # first character inside the quotes
        if isinstance(value, str):
            if key in _CHAIN_KEYS and _HEX64.fullmatch(value):
                spans.append((inner, inner + len(value)))
            elif key == "file":
                own = _own_prefix(value, store)
                if own:
                    spans.append((inner, inner + len(own)))
        pos += len(head) + len(shown) + 1
    return spans


def _root_forms(store: Path) -> list[str]:
    """The ways the store's own path can be written: as given, absolute, and
    with links resolved."""
    forms: list[str] = []
    for form in (str(store), os.path.abspath(store), os.path.realpath(store)):
        if form not in forms:
            forms.append(form)
    return forms


def _own_prefix(value: str, store: Path) -> str:
    """The leading part of the JSON text of ``value`` that is the store's own
    path followed by a separator, or "" when it does not start that way. The
    part returned is escaped as it stands in the file."""
    for root in _root_forms(store):
        if value.startswith(root) and value[len(root):len(root) + 1] in ("/", os.sep):
            return json.dumps(root, ensure_ascii=False)[1:-1]
    return ""


# ---- signer and fingerprint lists ----------------------------------------

_GPG_LINE = re.compile(r"[ \t]*([0-9A-Fa-f]{40})[ \t]*(?:#.*)?")


def _gpg_fingerprints(text: str, store: Path) -> list[Span]:
    # One 40-hex primary key fingerprint per line, as `memforge sync` reads it.
    spans: list[Span] = []
    for offset, line in _lines(text):
        m = _GPG_LINE.fullmatch(line)
        if m:
            spans.append((offset + m.start(1), offset + m.end(1)))
    return spans


_CURVE_POINT_BYTES = {"nistp256": 65, "nistp384": 97, "nistp521": 133}
# NIST curves y^2 = x^3 - 3x + b over the prime field p: (p, b).
_CURVES = {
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


def _on_curve(curve: str, point: bytes) -> bool:
    """True when ``point`` (0x04, x, y) is a point of the named curve. Without
    this, 64 to 132 bytes of anything pass as a public key."""
    prime, b = _CURVES[curve]
    half = (len(point) - 1) // 2
    x = int.from_bytes(point[1:1 + half], "big")
    y = int.from_bytes(point[1 + half:], "big")
    return x < prime and y < prime and (y * y - (x * x * x - 3 * x + b)) % prime == 0


_MAX_KEY_TEXT = 4096


def _wire_strings(blob: bytes) -> Optional[list[bytes]]:
    """The length-prefixed strings that make up ``blob``, or None when it is
    not exactly a run of them."""
    parts: list[bytes] = []
    i = 0
    while i < len(blob):
        if i + 4 > len(blob):
            return None
        (size,) = struct.unpack(">I", blob[i:i + 4])
        i += 4
        if i + size > len(blob):
            return None
        parts.append(blob[i:i + size])
        i += size
    return parts


_RSA_EXPONENTS = (b"\x03", b"\x11", b"\x01\x00\x01")


def _is_rsa_public(exponent: bytes, modulus: bytes) -> bool:
    """An RSA public key as ssh writes it: one of the exponents in use, and a
    modulus that is odd, has its top bit set and is a whole number of 64-bit
    words from 1024 to 16384 bits. The check keeps an arbitrary run of bytes
    from passing as a modulus; it cannot tell a real modulus from one that
    only looks like it."""
    body = modulus[1:] if modulus[:1] == b"\x00" else b""
    return (
        exponent in _RSA_EXPONENTS
        and 128 <= len(body) <= 2048
        and len(body) % 8 == 0
        and body[0] >= 0x80
        and body[-1] % 2 == 1
    )


def _public_key_shape(key_type: str, parts: list[bytes]) -> bool:
    n = len(parts)
    if key_type == "ssh-ed25519":
        return n == 2 and len(parts[1]) == 32
    if key_type == "sk-ssh-ed25519@openssh.com":
        return n == 3 and len(parts[1]) == 32 and bool(parts[2])
    if key_type == "ssh-rsa":
        return n == 3 and _is_rsa_public(parts[1], parts[2])
    for prefix, suffix in (("ecdsa-sha2-", ""), ("sk-ecdsa-sha2-", "@openssh.com")):
        if key_type.startswith(prefix) and key_type.endswith(suffix):
            curve = key_type[len(prefix):len(key_type) - len(suffix)]
            size = _CURVE_POINT_BYTES.get(curve)
            if size is None or (prefix == "sk-ecdsa-sha2-" and curve != "nistp256"):
                return False
            extra = 1 if suffix else 0
            return (
                n == 3 + extra
                and parts[1] == curve.encode()
                and len(parts[2]) == size
                and parts[2][:1] == b"\x04"
                and _on_curve(curve, parts[2])
                and (not extra or bool(parts[3]))
            )
    return False


_KEY_TYPES = frozenset({
    "ssh-ed25519", "sk-ssh-ed25519@openssh.com", "ssh-rsa",
    "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "sk-ecdsa-sha2-nistp256@openssh.com",
})

# Any word that names a key type, as `memforge sync` reads a signer line: the
# first one is the key field, whether or not this module knows the type.
_ANY_KEY_TYPE = re.compile(r"(?:ssh-|ecdsa-sha2-|sk-)\S*")


def _is_public_key(key_type: str, token: str) -> bool:
    """True when ``token`` is the base64 of a public key of type ``key_type``
    and nothing else: the type named inside it is the one beside it, and the
    fields are exactly the ones a public key of that type has."""
    if len(token) > _MAX_KEY_TEXT:
        return False
    try:
        raw = base64.b64decode(token, validate=True)
    except (binascii.Error, ValueError):
        return False
    if base64.b64encode(raw).decode("ascii") != token:
        return False
    parts = _wire_strings(raw)
    return bool(parts) and parts[0] == key_type.encode() and _public_key_shape(key_type, parts)


def _ssh_signers(text: str, store: Path) -> list[Span]:
    # `<label> [options] <key type> <base64 key> [comment]`, one per line. The
    # key is the pair at the first key type after the label; a pair further
    # along is in the comment, where it is not the key.
    spans: list[Span] = []
    for offset, line in _lines(text):
        if line.lstrip(" \t").startswith("#"):
            continue
        tokens = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"[^ \t]+", line)]
        for i in range(1, len(tokens) - 1):
            if _ANY_KEY_TYPE.fullmatch(tokens[i][0]):
                word, (token, start, end) = tokens[i][0], tokens[i + 1][:3]
                if word in _KEY_TYPES and _is_public_key(word, token):
                    spans.append((offset + start, offset + end))
                break
    return spans


# ---- the waiver list -----------------------------------------------------

_WAIVER_ITEM = re.compile(r"[ \t]*-[ \t]+([\"']?)([0-9a-f]{40}|[0-9a-f]{64})\1[ \t]*(?:#.*)?")
_WAIVER_BASELINE = re.compile(r"waived_through:[ \t]+([\"'])([0-9a-fA-F]{40}|[0-9a-fA-F]{64})\1[ \t]*(?:#.*)?")
_TOP_KEY = re.compile(r"([^:#\s][^:]*):(?:\s|$)")


def _waivers(text: str, store: Path) -> list[Span]:
    # A list item directly under the top-level `waived_commits` key, and the
    # quoted value of the top-level `waived_through` key, whose whole value is a
    # full commit id and is the parsed value (or an element of the parsed list).
    try:
        data = load_bounded(text)
    except Exception:  # any load failure means the file is not read as ours
        return []
    if not isinstance(data, dict):
        return []
    listed = data.get("waived_commits")
    members = {item for item in listed if isinstance(item, str)} if isinstance(listed, list) else set()
    baseline = data.get("waived_through")
    spans: list[Span] = []
    baseline_spans: list[Span] = []
    baseline_lines = 0
    key: Optional[str] = None
    for offset, line in _lines(text):
        if line and line[0] not in " \t#":
            if line.startswith("- ") or line == "-":
                pass  # a list item at the margin belongs to the key above
            elif line.startswith(("---", "...")):
                key = None
            else:
                m = _TOP_KEY.match(line)
                key = m.group(1) if m else None
                if key == "waived_through":
                    baseline_lines += 1
                    m = _WAIVER_BASELINE.fullmatch(line)
                    if m and m.group(2) == baseline:
                        baseline_spans.append((offset + m.start(2), offset + m.end(2)))
        if key != "waived_commits":
            continue
        m = _WAIVER_ITEM.fullmatch(line)
        if m and m.group(2) in members:
            spans.append((offset + m.start(2), offset + m.end(2)))
    if baseline_lines == 1:  # a key given twice is left to the scan
        spans.extend(baseline_spans)
    return spans


_READERS: dict[tuple[str, ...], Callable[[str, Path], list[Span]]] = {
    (".memforge", "recall-index.json"): _recall_index,
    (".memforge", "migration-2.0-links.json"): _migration_links,
    (".memforge", "allowed_gpg_fingerprints"): _gpg_fingerprints,
    (".memforge", "allowed_signers"): _ssh_signers,
    (".memforge", "audit-waivers.yaml"): _waivers,
    (AUDIT_LOG_FILENAME,): _audit_log,
}
