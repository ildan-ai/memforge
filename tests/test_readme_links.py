"""The README is the PyPI long description; its links must work from pypi.org.

PyPI has no repository to resolve a relative link against, so every relative
README link 404s there. setup.py pins them to the release tag. The link checks
run on the README itself and need no build, so they hold in an unpacked sdist
too. One more test builds a real wheel and reads its METADATA; it needs the
package source and skips, saying so, where that is absent (a tree whose src/
was removed to test an installed wheel).
"""

import email
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_URL = "https://github.com/ildan-ai/memforge"
PINNED = re.compile(re.escape(REPO_URL) + r"/(blob|tree)/v([^/]+)/([^)\s>#\"']+)")
INLINE = re.compile(r"\]\(\s*<?([^)\s>]+)")
REFERENCE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?([^\s>]+)", re.M)
HTML_ATTR = re.compile(r"""\b(?:href|src)\s*=\s*["']([^"']+)""", re.I)
ABSOLUTE = re.compile(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|#|//)")


def _prose(text):
    """The description with fenced code removed, so examples are not read as links."""
    lines, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced:
            lines.append(line)
    return "\n".join(lines)


def _targets(text):
    prose = _prose(text)
    return INLINE.findall(prose) + REFERENCE.findall(prose) + HTML_ATTR.findall(prose)


def _need(*names):
    for name in names:
        if not os.path.exists(os.path.join(ROOT, name)):
            pytest.skip(f"{name} not present (not a source tree)")


def _read(name):
    _need(name)
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


def _build_hook():
    _need("pyproject.toml")
    path = os.path.join(ROOT, "setup.py")
    assert os.path.exists(path), "setup.py supplies the long description and ships in the sdist"
    spec = importlib.util.spec_from_file_location("memforge_build_hook", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _check_pinned(body, version):
    """Assert every link in `body` is absolute, names `version`, exists here, and has the right kind."""
    assert [t for t in _targets(body) if not ABSOLUTE.match(t)] == []
    pinned = PINNED.findall(body)
    assert pinned, "the description carries no tag-pinned repository links"
    assert {tag for _, tag, _ in pinned} == {version}
    assert [p for _, _, p in pinned if not os.path.exists(os.path.join(ROOT, p))] == []
    assert [
        p for kind, _, p in pinned if kind != ("tree" if os.path.isdir(os.path.join(ROOT, p)) else "blob")
    ] == []
    unpinned = [
        t
        for t in _targets(body)
        if t.startswith((REPO_URL + "/blob/", REPO_URL + "/tree/")) and not PINNED.match(t)
    ]
    assert unpinned == []


def test_pinned_readme_has_no_relative_links():
    hook = _build_hook()
    version = hook.project_version(_read("pyproject.toml"))
    _check_pinned(hook.pinned_readme(_read("README.md"), version, hook.Path(ROOT)), version)


def test_project_urls_cover_docs_changelog_and_source():
    table = re.search(r"^\[project\.urls\]\s*$(.*?)(?=^\[|\Z)", _read("pyproject.toml"), re.M | re.S)
    urls = dict(re.findall(r'^(\w+)\s*=\s*"([^"]+)"', table.group(1), re.M))
    assert {"Homepage", "Issues", "Documentation", "Changelog", "Source"} <= set(urls)
    for url in urls.values():
        assert url.startswith(REPO_URL)


def test_pin_rewrites_each_link_form_and_leaves_the_rest(tmp_path):
    hook = _build_hook()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("x")
    text = (
        "[a](./docs/a.md#top) [d](docs) [web](https://example.com/x) [up](#here) ![i](./docs/a.md)\n"
        "[ref]: ./docs/a.md\n"
        "[angle]: <./docs/a.md>\n"
        "```\n[code](./docs/a.md)\n```\n"
    )
    out = hook.pinned_readme(text, "9.9.9", tmp_path)
    base = hook.REPO_URL + "/{}/v9.9.9/"
    assert f"[a]({base.format('blob')}docs/a.md#top)" in out
    assert f"[d]({base.format('tree')}docs)" in out
    assert "[web](https://example.com/x) [up](#here)" in out
    assert f"[ref]: {base.format('blob')}docs/a.md" in out
    assert f"[angle]: <{base.format('blob')}docs/a.md>" in out
    assert "[code](./docs/a.md)" in out


def test_project_version_reads_only_the_project_table():
    hook = _build_hook()
    text = '[tool.x]\nversion = "0.0.1"\n[project]\nname = "n"\nversion = "2.0.0"\n[project.urls]\nversion = "7"\n'
    assert hook.project_version(text) == "2.0.0"
    with pytest.raises(RuntimeError):
        hook.project_version('[tool.x]\nversion = "0.0.1"\n[project]\nname = "n"\n')


@pytest.fixture(scope="module")
def metadata(tmp_path_factory):
    _need("pyproject.toml", "src")
    work = tmp_path_factory.mktemp("wheel")
    source = work / "src"
    shutil.copytree(
        ROOT,
        source,
        ignore=shutil.ignore_patterns(
            ".git", "build", "dist", "*.egg-info", "__pycache__", ".pytest_cache", ".venv"
        ),
    )
    done = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--quiet", "-w", str(work / "out"), str(source)],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    (wheel,) = (work / "out").glob("*.whl")
    with zipfile.ZipFile(wheel) as z:
        (name,) = [n for n in z.namelist() if n.endswith(".dist-info/METADATA")]
        return email.message_from_bytes(z.read(name))


def test_built_wheel_description_is_pinned_to_its_own_version(metadata):
    _check_pinned(metadata.get_payload(), metadata["Version"])


def test_built_wheel_carries_the_project_urls(metadata):
    urls = dict(v.split(", ", 1) for v in metadata.get_all("Project-URL"))
    assert {"Homepage", "Issues", "Documentation", "Changelog", "Source"} <= set(urls)
