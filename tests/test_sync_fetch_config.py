"""The fetch of `memforge sync` takes every setting that starts a program, or
asks one for a password, from the user's own config and never from the store's.

A store folder that arrived by copy or unzip carries its own `.git/config`.
Each key below is planted there with a program that leaves a marker; the sync
must leave none. The same key set in the user's config still applies.
"""

from __future__ import annotations

import http.server
import os
import shutil
import stat
import subprocess
import threading
from pathlib import Path

import pytest

from memforge._sync_git import Store
from tests.sync_support import git, lab, run_sync, needs_sh  # noqa: F401

pytestmark = [needs_sh, pytest.mark.skipif(shutil.which("git") is None, reason="needs git")]


def _program(tmp_path: Path, name: str = "planted") -> tuple[Path, Path]:
    marker = tmp_path / f"{name}-ran"
    script = tmp_path / f"{name}.sh"
    script.write_text(f"#!/bin/sh\necho ran >> '{marker}'\nexit 3\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script, marker


def _global_set(key: str, value: str) -> None:
    subprocess.run(["git", "config", "--file", os.environ["GIT_CONFIG_GLOBAL"], "--add", key, value], check=True)


class _Unauthorized(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="x"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def unauthorized_url():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Unauthorized)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/store.git"
    server.shutdown()
    server.server_close()


@pytest.fixture
def receiver(lab, monkeypatch):
    """A receiver clone whose `adopt_local` sync has nothing new to verify."""
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    lab.start()
    return lab.receiver()


def _sync(receiver: Path) -> int:
    return run_sync(receiver, adopt_local=True, check=True)


def _set_url(receiver: Path, url: str) -> None:
    git(receiver, "config", "remote.origin.url", url)


def _new_upstream_commit(lab) -> None:
    lab.commit({"later.md": "later\n"})
    lab.push()


def test_a_sync_with_no_planted_key_fetches(lab, receiver, tmp_path) -> None:
    """The control: the way the tests below run a sync works."""
    _new_upstream_commit(lab)

    _sync(receiver)

    assert git(receiver, "rev-parse", "--verify", "refs/remotes/origin/main") == git(lab.writer, "rev-parse", "HEAD")


def test_an_upload_program_in_the_repository_config_never_runs(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path)
    git(receiver, "config", "remote.origin.uploadpack", str(script))

    _sync(receiver)

    assert not marker.exists()


def test_an_alternate_refs_program_in_the_repository_config_never_runs(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path)
    alternates = receiver / ".git" / "objects" / "info" / "alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text(str(lab.writer / ".git" / "objects") + "\n")
    git(receiver, "config", "core.alternateRefsCommand", str(script))
    _new_upstream_commit(lab)

    _sync(receiver)

    assert not marker.exists()


def test_a_hook_in_the_repository_never_runs_during_the_fetch(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path)
    hook = receiver / ".git" / "hooks" / "reference-transaction"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(f"#!/bin/sh\necho ran >> '{marker}'\n")
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    _new_upstream_commit(lab)

    _sync(receiver)

    assert not marker.exists()


@pytest.mark.parametrize(
    "key, url",
    [("core.sshCommand", "ssh://store.invalid/x"), ("core.gitProxy", "git://127.0.0.1:9/x")],
    ids=["core.sshCommand", "core.gitProxy"],
)
def test_a_connection_program_in_the_repository_config_never_runs(lab, receiver, tmp_path, key, url) -> None:
    script, marker = _program(tmp_path)
    git(receiver, "config", key, str(script))
    _set_url(receiver, url)

    _sync(receiver)

    assert not marker.exists()


def test_a_helper_transport_the_repository_allows_never_runs(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path)
    git(receiver, "config", "protocol.ext.allow", "always")
    _set_url(receiver, f"ext::{script}")

    _sync(receiver)

    assert not marker.exists()


@pytest.mark.parametrize("key", ["credential.helper", "core.askPass"])
def test_a_password_program_in_the_repository_config_never_runs(
    lab, receiver, tmp_path, unauthorized_url, key
) -> None:
    script, marker = _program(tmp_path)
    git(receiver, "config", key, f"!{script}" if key == "credential.helper" else str(script))
    _set_url(receiver, unauthorized_url)

    _sync(receiver)

    assert not marker.exists()


def test_a_url_rule_in_the_repository_config_that_rewrites_the_remote_is_refused(
    lab, receiver, tmp_path, capsys
) -> None:
    _set_url(receiver, "https://store.invalid/x.git")
    git(receiver, "config", f"url.{lab.origin}/.insteadOf", "https://store.invalid/x.git")

    rc = _sync(receiver)

    assert rc != 0
    assert "remote_rewritten" in capsys.readouterr().err


def test_a_program_the_user_names_for_a_connection_still_runs(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path)
    _global_set("core.sshCommand", str(script))
    _set_url(receiver, "ssh://store.invalid/x")

    _sync(receiver)

    assert marker.exists()


def test_a_proxy_program_the_user_names_still_runs(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path)
    _global_set("core.gitProxy", str(script))
    _set_url(receiver, "git://127.0.0.1:9/x")

    _sync(receiver)

    assert marker.exists()


def test_a_credential_helper_the_user_names_still_runs_and_the_repositorys_does_not(
    lab, receiver, tmp_path, unauthorized_url
) -> None:
    mine, mine_marker = _program(tmp_path, "mine")
    theirs, theirs_marker = _program(tmp_path, "theirs")
    _global_set("credential.helper", f"!{mine}")
    git(receiver, "config", "credential.helper", f"!{theirs}")
    _set_url(receiver, unauthorized_url)

    _sync(receiver)

    assert mine_marker.exists()
    assert not theirs_marker.exists()


def test_a_local_clone_made_for_a_revert_plan_does_not_read_the_stores_config(lab, receiver, tmp_path) -> None:
    from memforge.bundle_build import _git

    script, marker = _program(tmp_path)
    alternates = receiver / ".git" / "objects" / "info" / "alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text(str(lab.writer / ".git" / "objects") + "\n")
    for key in ("remote.origin.uploadpack", "core.alternateRefsCommand", "core.sshCommand", "core.fsmonitor",
                "core.hooksPath", "uploadpack.packObjectsHook", "core.askPass", "credential.helper"):
        git(receiver, "config", key, str(script))
    work = tmp_path / "clone-parent"
    work.mkdir()

    _git(shutil.which("git"), work, "clone", "--quiet", "--no-checkout", "--shared", "--template=", "--",
         str(receiver), str(work / "clone"), network=True)

    assert not marker.exists()
    assert (work / "clone" / ".git").exists()


def test_the_planted_program_of_that_clone_test_does_run_where_git_reads_the_config(lab, receiver, tmp_path) -> None:
    """The control for the test above: the same script, set the same way, runs
    when git reads the store's config for a command that uses it."""
    script, marker = _program(tmp_path)
    git(receiver, "config", "core.fsmonitor", str(script))

    git(receiver, "status", "--short", check=False)

    assert marker.exists()


class _Listener:
    """A TCP port that notes every connection, standing in for a proxy."""

    def __init__(self) -> None:
        import socket

        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.sock.settimeout(0.2)
        self.hits = 0
        self._stop = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            self.hits += 1
            conn.close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.sock.getsockname()[1]}"

    def close(self) -> None:
        self._stop = True
        self.thread.join(2)
        self.sock.close()


@pytest.fixture
def proxy():
    listener = _Listener()
    yield listener
    listener.close()


_REMOTE = "http://store.invalid/x.git"


@pytest.mark.parametrize(
    "key",
    ["http.proxy", "http.http://store.invalid/.proxy", "remote.origin.proxy"],
    ids=["http.proxy", "http.url.proxy", "remote.origin.proxy"],
)
def test_a_proxy_in_the_repository_config_is_never_used(lab, receiver, proxy, key) -> None:
    git(receiver, "config", key, proxy.url)
    _set_url(receiver, _REMOTE)

    _sync(receiver)

    assert proxy.hits == 0


def test_a_proxy_the_user_names_still_applies(lab, receiver, proxy) -> None:
    _global_set("http.proxy", proxy.url)
    _set_url(receiver, _REMOTE)

    _sync(receiver)

    assert proxy.hits > 0


def test_a_url_scoped_proxy_the_user_names_wins_over_the_repositorys(lab, receiver, proxy) -> None:
    mine = _Listener()
    try:
        _global_set("http.http://store.invalid/.proxy", mine.url)
        git(receiver, "config", "http.http://store.invalid/.proxy", proxy.url)
        _set_url(receiver, _REMOTE)

        _sync(receiver)

        assert proxy.hits == 0
        assert mine.hits > 0
    finally:
        mine.close()


def test_a_user_empty_credential_helper_resets_the_users_earlier_ones(
    lab, receiver, tmp_path, unauthorized_url
) -> None:
    first, first_marker = _program(tmp_path, "first")
    second, second_marker = _program(tmp_path, "second")
    _global_set("credential.helper", f"!{first}")
    _global_set("credential.helper", "")
    _global_set("credential.helper", f"!{second}")
    _set_url(receiver, unauthorized_url)

    _sync(receiver)

    assert second_marker.exists()
    assert not first_marker.exists()


def test_no_proxy_command_is_set_when_the_repository_names_none(lab, receiver, tmp_path, monkeypatch) -> None:
    from memforge._programs import git_env

    monkeypatch.delenv("GIT_PROXY_COMMAND", raising=False)
    _global_set("core.gitProxy", "never-run for other.example")
    entries = _entries(receiver)

    env = git_env(network=True, fetch_entries=entries, remote="origin")

    assert "GIT_PROXY_COMMAND" not in env


def _entries(receiver: Path):
    from memforge._programs import _config_entries

    return _config_entries(shutil.which("git"), receiver, strict=True)


def test_a_proxy_in_the_repository_with_a_plain_user_proxy_runs_the_users(lab, receiver, tmp_path) -> None:
    mine, mine_marker = _program(tmp_path, "mine")
    theirs, theirs_marker = _program(tmp_path, "theirs")
    _global_set("core.gitProxy", str(mine))
    git(receiver, "config", "core.gitProxy", str(theirs))
    _set_url(receiver, "git://127.0.0.1:9/x")

    _sync(receiver)

    assert mine_marker.exists()
    assert not theirs_marker.exists()


@pytest.mark.parametrize("user_values", [[], ["cmd for host.example"], ["one", "two"]],
                         ids=["none", "for-condition", "two"])
def test_a_proxy_in_the_repository_with_no_single_plain_user_proxy_stops_the_sync(
    lab, receiver, tmp_path, capsys, user_values
) -> None:
    theirs, theirs_marker = _program(tmp_path, "theirs")
    for value in user_values:
        _global_set("core.gitProxy", value)
    git(receiver, "config", "core.gitProxy", str(theirs))
    _set_url(receiver, "git://127.0.0.1:9/x")

    rc = _sync(receiver)

    assert rc != 0
    err = capsys.readouterr().err
    assert "proxy_command_unsupported" in err and "core.gitProxy" in err
    assert not theirs_marker.exists()


def test_a_git_without_show_scope_stops_the_fetch(lab, receiver, tmp_path) -> None:
    from memforge._sync_git import SyncError

    old = tmp_path / "old-git.sh"
    old.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = "--show-scope" ]; then echo "error: unknown option \\`show-scope\'" >&2; exit 129; fi\n'
        "done\n"
        f"exec '{shutil.which('git')}' \"$@\"\n"
    )
    old.chmod(old.stat().st_mode | stat.S_IEXEC)

    with pytest.raises(SyncError) as caught:
        Store(str(old), receiver).fetch("origin", "refs/heads/main")

    assert caught.value.reason == "git_too_old"
    assert "2.26" in str(caught.value)


_PROXY_ENV = ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")


@pytest.fixture(autouse=True)
def _no_environment_proxy(monkeypatch):
    for name in _PROXY_ENV:
        monkeypatch.delenv(name, raising=False)


# (what the user sets, what the repository sets): never the same key, so a pin
# cannot reproduce the user's choice for the repository's key.
_USER_AND_STORE_PROXY = [
    (("global", "http.proxy"), "http.http://store.invalid/.proxy"),
    (("global", "http.proxy"), "remote.origin.proxy"),
    (("global", "http.https://other.example/.proxy"), "http.proxy"),
    (("global", "remote.other.proxy"), "http.proxy"),
    (("env", "http_proxy"), "http.proxy"),
    (("env", "http_proxy"), "http.http://store.invalid/.proxy"),
    (("env", "http_proxy"), "remote.origin.proxy"),
]


@pytest.mark.parametrize("mine_key, store_key", _USER_AND_STORE_PROXY,
                         ids=[f"{m[1]}-vs-{k}" for m, k in _USER_AND_STORE_PROXY])
def test_a_proxy_the_repository_sets_beside_a_different_proxy_of_the_user_stops_the_sync(
    lab, receiver, proxy, monkeypatch, capsys, mine_key, store_key
) -> None:
    mine = _Listener()
    try:
        where, key = mine_key
        if where == "env":
            monkeypatch.setenv(key, mine.url)
        else:
            _global_set(key, mine.url)
        git(receiver, "config", store_key, proxy.url)
        _set_url(receiver, _REMOTE)

        rc = _sync(receiver)

        assert rc != 0
        err = capsys.readouterr().err
        assert "proxy_unsupported" in err and "remove" in err
        assert proxy.hits == 0
        assert mine.hits == 0
    finally:
        mine.close()


def _upstream_is_the_url(receiver: Path) -> None:
    """The upstream names the remote by its URL: the setting that then applies is
    `remote.<url>.proxy`, which git reads for a fetch by URL only."""
    branch = git(receiver, "symbolic-ref", "--short", "HEAD")
    git(receiver, "config", f"branch.{branch}.remote", _REMOTE)


def test_a_proxy_of_the_repository_for_a_remote_named_by_url_is_never_used(lab, receiver, proxy) -> None:
    _upstream_is_the_url(receiver)
    git(receiver, "config", f"remote.{_REMOTE}.proxy", proxy.url)

    _sync(receiver)

    assert proxy.hits == 0


def test_a_proxy_of_the_repository_for_a_remote_named_by_url_beside_the_users_proxy_stops_the_sync(
    lab, receiver, proxy, capsys
) -> None:
    mine = _Listener()
    try:
        _global_set("http.proxy", mine.url)
        _upstream_is_the_url(receiver)
        git(receiver, "config", f"remote.{_REMOTE}.proxy", proxy.url)

        rc = _sync(receiver)

        assert rc != 0
        assert "proxy_unsupported" in capsys.readouterr().err
        assert proxy.hits == 0 and mine.hits == 0
    finally:
        mine.close()


def test_a_remote_proxy_the_user_sets_under_the_same_key_wins_over_the_repositorys(lab, receiver, proxy) -> None:
    mine = _Listener()
    try:
        _global_set("remote.origin.proxy", mine.url)
        git(receiver, "config", "remote.origin.proxy", proxy.url)
        _set_url(receiver, _REMOTE)

        _sync(receiver)

        assert proxy.hits == 0
        assert mine.hits > 0
    finally:
        mine.close()


@pytest.mark.parametrize("name", _PROXY_ENV)
def test_every_environment_proxy_counts_as_a_proxy_the_user_has(monkeypatch, name) -> None:
    from memforge._programs import FetchRefused, _fetch_pins

    monkeypatch.setenv(name, "http://127.0.0.1:9")
    entries = [("local", "http.proxy", "http://127.0.0.1:1")]

    with pytest.raises(FetchRefused) as caught:
        _fetch_pins(entries, "origin")

    assert caught.value.code == "proxy_unsupported"


def test_a_proxy_key_the_user_has_in_no_form_is_pinned_to_none() -> None:
    from memforge._programs import _fetch_pins

    entries = [("local", "http.proxy", "http://127.0.0.1:1"),
               ("local", "http.http://x.example/.proxy", "http://127.0.0.1:2"),
               ("worktree", "remote.origin.proxy", "http://127.0.0.1:3"),
               ("local", "remote.upstream.proxy", "http://127.0.0.1:4")]

    pins, _ = _fetch_pins(entries, "origin")

    # `remote.upstream.proxy` is for a remote this fetch does not use: git never reads it.
    chosen = {k: v for k, v in pins if k.endswith("proxy")}
    assert chosen == {"http.proxy": "", "http.http://x.example/.proxy": "", "remote.origin.proxy": ""}


def test_the_alternate_refs_command_is_not_run_empty_when_nothing_sets_it(lab, receiver, tmp_path, monkeypatch) -> None:
    """git runs an empty shell command when the setting is pinned empty."""
    import re

    alternates = receiver / ".git" / "objects" / "info" / "alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text(str(lab.writer / ".git" / "objects") + "\n")
    _new_upstream_commit(lab)
    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))

    _sync(receiver)

    assert not re.search(r"run_command: (?:unset [^;]*; )?'' ", trace.read_text())


def test_an_alternate_refs_command_of_the_user_runs_and_the_repositorys_does_not(lab, receiver, tmp_path) -> None:
    mine, mine_marker = _program(tmp_path, "mine")
    theirs, theirs_marker = _program(tmp_path, "theirs")
    alternates = receiver / ".git" / "objects" / "info" / "alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text(str(lab.writer / ".git" / "objects") + "\n")
    _global_set("core.alternateRefsCommand", str(mine))
    git(receiver, "config", "core.alternateRefsCommand", str(theirs))
    _new_upstream_commit(lab)

    _sync(receiver)

    assert mine_marker.exists()
    assert not theirs_marker.exists()


def test_the_ssh_askpass_fallback_is_left_alone_when_the_repository_sets_no_askpass(
    lab, receiver, tmp_path, unauthorized_url, monkeypatch
) -> None:
    script, marker = _program(tmp_path)
    monkeypatch.setenv("SSH_ASKPASS", str(script))
    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    _set_url(receiver, unauthorized_url)

    _sync(receiver)

    assert marker.exists()


def test_an_askpass_program_of_the_user_runs_and_the_repositorys_does_not(
    lab, receiver, tmp_path, unauthorized_url, monkeypatch
) -> None:
    mine, mine_marker = _program(tmp_path, "mine")
    theirs, theirs_marker = _program(tmp_path, "theirs")
    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    _global_set("core.askPass", str(mine))
    git(receiver, "config", "core.askPass", str(theirs))
    _set_url(receiver, unauthorized_url)

    _sync(receiver)

    assert mine_marker.exists()
    assert not theirs_marker.exists()


def _helper(tmp_path: Path, name: str, log: Path) -> str:
    """A credential helper that records that it ran and answers nothing, so git
    goes on to the next helper of its list."""
    script = tmp_path / f"{name}.sh"
    script.write_text(f"#!/bin/sh\necho {name} >> '{log}'\nexit 0\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return f"!{script}"


def _helpers_that_run(repo: Path, log: Path, *, pinned: bool) -> list[str]:
    """The helpers git runs, in order, to fill a credential for a test host."""
    from memforge._programs import git_env

    env = git_env(network=True, fetch_entries=_entries(repo), remote="origin") if pinned else dict(os.environ)
    log.unlink(missing_ok=True)
    subprocess.run(["git", "-C", str(repo), "credential", "fill"], input=b"protocol=http\nhost=h.example\n\n",
                   env=env, capture_output=True, timeout=30, check=False)
    return log.read_text().split() if log.exists() else []


@pytest.mark.parametrize("order", [("url", "generic"), ("generic", "url")], ids=["url-first", "generic-first"])
def test_a_chain_of_the_user_runs_in_order_as_without_memforge_and_the_repositorys_helpers_do_not(
    lab, receiver, tmp_path, order
) -> None:
    log = tmp_path / "order"
    for kind in order:
        key = "credential.http://h.example.helper" if kind == "url" else "credential.helper"
        _global_set(key, _helper(tmp_path, kind, log))
    plain = _helpers_that_run(receiver, log, pinned=False)
    assert plain == list(order)

    git(receiver, "config", "credential.http://h.example.helper", _helper(tmp_path, "theirs-url", log))
    git(receiver, "config", "credential.helper", _helper(tmp_path, "theirs-generic", log))

    assert _helpers_that_run(receiver, log, pinned=True) == list(order)


def test_an_empty_proxy_of_the_user_is_no_proxy_to_protect() -> None:
    from memforge._programs import _fetch_pins

    entries = [("global", "http.proxy", ""), ("local", "remote.origin.proxy", "http://127.0.0.1:1")]

    pins, _ = _fetch_pins(entries, "origin")

    assert ("remote.origin.proxy", "") in pins


def test_the_users_ssh_askpass_still_answers_when_the_repository_sets_an_askpass(
    lab, receiver, tmp_path, unauthorized_url, monkeypatch
) -> None:
    mine, mine_marker = _program(tmp_path, "mine")
    theirs, theirs_marker = _program(tmp_path, "theirs")
    monkeypatch.setenv("SSH_ASKPASS", str(mine))
    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    git(receiver, "config", "core.askPass", str(theirs))
    _set_url(receiver, unauthorized_url)

    _sync(receiver)

    assert mine_marker.exists()
    assert not theirs_marker.exists()
