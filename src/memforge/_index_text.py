"""Text rules shared by the two generated indexes, `MEMORY.md` and `index.md`.

A memory's name, description and path are store text. In a generated index
they sit inside a Markdown link, so each generator escapes the characters that
could end the link text, open markup or start a code span, and percent-encodes
the path. Both generators call these functions so the two files agree.

A hook or heading is also free text next to a renderer that turns a bare URL,
a `www.` name or an email address into a live link (GitHub-flavoured Markdown
does, after it has joined escaped characters back into plain text). A backslash
does not stop that, so `inert_text` puts each such run in a code span, which no
renderer links.
"""

from __future__ import annotations

import re
import urllib.parse

# One pass over the set, so a backslash this function inserts is never escaped
# again. A parenthesis needs no escape: only the closing bracket of the link
# text can end it, and that is escaped.
_ESCAPED = re.compile(r"[\\\[\]<`]")

# What a GFM renderer links without any markup: `http://`, `https://`, `ftp://`
# and `www.` runs, and an email address. The run ends where a character would
# be escaped (or a parenthesis), so a code span never holds a character that needs a backslash.
_AUTOLINK = re.compile(
    r"(?:(?:https?|ftp)://|(?<![A-Za-z0-9])www\.)[^\s<`\[\]()\\]*"
    r"|(?<![A-Za-z0-9._+-])[A-Za-z0-9._+-]+@[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+",
    re.IGNORECASE,
)

# A character reference (`&#58;`, `&colon;`) is decoded to plain text before a
# renderer looks for links, so it could spell a link this module does not see.
_ENTITY = re.compile(r"&(?=#[0-9]+;|#[xX][0-9A-Fa-f]+;|[A-Za-z][A-Za-z0-9]*;)")


def escape_text(text: str) -> str:
    """Backslash-escape `\\`, `[`, `]`, `<` and the backtick."""
    return _ESCAPED.sub(lambda match: "\\" + match.group(0), text)


def inert_text(text: str) -> str:
    """Escape free text (a hook or a heading) so no renderer links any of it.

    The text is escaped as `escape_text` does, a character reference is
    escaped so it stays literal, and each URL, `www.` name or email address is
    written in a code span.
    """
    parts: list[str] = []
    end = 0
    for match in _AUTOLINK.finditer(text):
        parts.append(_plain(text[end:match.start()]))
        parts.append("`" + match.group(0) + "`")
        end = match.end()
    parts.append(_plain(text[end:]))
    return "".join(parts)


def _plain(text: str) -> str:
    return _ENTITY.sub(lambda match: "\\&", escape_text(text))


def encode_path(path: str) -> str:
    """Percent-encode each segment of a relative path and keep the `/` between them."""
    return "/".join(encode_segment(part) for part in path.split("/"))


def encode_segment(segment: str) -> str:
    return urllib.parse.quote(segment, safe="")


def whole_escapes(text: str) -> str:
    """Drop a trailing backslash that starts an escape the text no longer holds.

    Every backslash in escaped text pairs with the character after it, so an odd
    run of backslashes at the end means a cut fell between the two.
    """
    trailing = len(text) - len(text.rstrip("\\"))
    return text[:-1] if trailing % 2 else text


def whole_markup(text: str) -> str:
    """Cut a shortened `inert_text` back to a point where no escape or code span is open.

    A cut between a backslash and the character it protects, or inside a code
    span, would let what follows (the `...` the generator appends) change
    meaning, so the half-written piece is dropped.
    """
    text = whole_escapes(text)
    opened = -1
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == "`":
            opened = -1 if opened >= 0 else i
        i += 1
    return text if opened < 0 else text[:opened]
