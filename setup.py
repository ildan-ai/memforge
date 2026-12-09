"""Build hook: pin the README's relative links to the released tag.

PyPI renders the long description from the package metadata and has no
repository to resolve a relative link against, so `./docs/x.md` would 404. The
README stays relative in git, where GitHub and a local clone resolve it. Only
the long description is rewritten, to point at the files at the tag being built.
The release workflow requires that tag to equal the version in pyproject.toml,
so the links cannot drift from the released version.

Everything else is configured in pyproject.toml.
"""

import posixpath
import re
from pathlib import Path

REPO_URL = "https://github.com/ildan-ai/memforge"
ROOT = Path(__file__).resolve().parent

INLINE_LINK = re.compile(r"(\]\(\s*<?)([^)\s>]+)")
REFERENCE_LINK = re.compile(r"^(\s{0,3}\[[^\]]+\]:\s*<?)([^\s>]+)", re.M)
# A scheme, an anchor or a protocol-relative URL: not a path in this repository.
NOT_A_PATH = re.compile(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|#|//)")


def project_version(pyproject_text):
    """The `version` key of the [project] table, and nothing else named version."""
    table = re.search(r"^\[project\]\s*$(.*?)(?=^\[|\Z)", pyproject_text, re.M | re.S)
    found = re.search(r'^version\s*=\s*"([^"]+)"', table.group(1) if table else "", re.M)
    if not found:
        raise RuntimeError("pyproject.toml has no static [project] version")
    return found.group(1)


def pin(target, version, root=ROOT):
    """Return `target` as an absolute link at tag v<version>, or unchanged if it is not a repository path."""
    if NOT_A_PATH.match(target):
        return target
    path, hash_mark, fragment = target.partition("#")
    clean = posixpath.normpath(path.lstrip("/"))
    if clean.startswith(".."):
        return target
    kind = "tree" if (root / clean).is_dir() else "blob"
    return f"{REPO_URL}/{kind}/v{version}/{clean}{hash_mark}{fragment}"


def pinned_readme(readme_text, version, root=ROOT):
    """The README with its relative links pinned; fenced code is left as written."""
    def repl(m):
        return m.group(1) + pin(m.group(2), version, root)

    out, fenced = [], False
    for line in readme_text.splitlines(keepends=True):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced:
            line = REFERENCE_LINK.sub(repl, INLINE_LINK.sub(repl, line))
        out.append(line)
    return "".join(out)


if __name__ == "__main__":
    # Imported here so the helpers above load where setuptools is not installed.
    from setuptools import setup

    setup(
        long_description=pinned_readme(
            (ROOT / "README.md").read_text(encoding="utf-8"),
            project_version((ROOT / "pyproject.toml").read_text(encoding="utf-8")),
        ),
        long_description_content_type="text/markdown",
    )
