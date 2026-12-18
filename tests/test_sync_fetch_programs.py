"""`memforge sync`'s fetch starts no program the store's own config names.

A store folder copied from someone else carries a config. Keys there that name
a program (the upload-pack of a remote, the ssh command, the credential
helpers, the proxy command, the askpass program, a URL rewrite to a transport
that runs a command) must not run when the receiver fetches. The same keys in
the user's own config still apply.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from memforge._programs import git_env
from tests.sync_support import git, lab, make_ssh_key, needs_ssh, run_sync, signers_text  # noqa: F401

pytestmark = [needs_ssh, pytest.mark.skipif(os.name == "nt", reason="plants a shell script as the program")]


def _program(tmp_path: Path, name: str, body: str = "exit 1") -> tuple[Path, Path]:
    marker = tmp_path / f"{name}-ran"
    script = tmp_path / f"{name}.sh"
    script.write_text(f"#!/bin/sh\necho ran >> '{marker}'\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script, marker


@pytest.fixture
def receiver(lab, tmp_path):
    """A receiver pinned to the base, with one more signed commit to fetch."""
    alice = make_ssh_key(tmp_path, "alice")
    base = lab.start("ssh", signers_text(alice))
    recv = lab.receiver()
    assert run_sync(recv, trust_head=base) == 0
    lab.commit({"next.md": "next\n"}, key=alice)
    lab.push()
    return recv


def _sync(recv: Path) -> int:
    try:
        return run_sync(recv)
    except Exception:  # a refused or failed fetch is fine here; only the program matters
        return 1


def test_a_remote_upload_pack_the_repository_names_does_not_run(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path, "uploadpack", 'exec git-upload-pack "$@"')
    git(receiver, "config", "remote.origin.uploadpack", str(script))
    url = git(receiver, "config", "remote.origin.url")
    git(receiver, "config", f"remote.{url}.uploadpack", str(script))

    rc = _sync(receiver)

    assert not marker.exists()
    assert rc == 0


def test_an_ssh_command_the_repository_names_does_not_run(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path, "sshcommand")
    git(receiver, "config", "remote.origin.url", "ssh://127.0.0.1:1/none.git")
    git(receiver, "config", "core.sshCommand", str(script))

    _sync(receiver)

    assert not marker.exists()


def test_a_proxy_command_the_repository_names_does_not_run(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path, "proxy")
    git(receiver, "config", "remote.origin.url", "git://127.0.0.1:1/none.git")
    git(receiver, "config", "core.gitProxy", str(script))

    _sync(receiver)

    assert not marker.exists()


def test_a_url_rewrite_to_a_command_transport_does_not_run(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path, "ext")
    git(receiver, "config", "remote.origin.url", "https://example.invalid/none.git")
    git(receiver, "config", f"url.ext::{script} %S.insteadOf", "https://example.invalid/")
    git(receiver, "config", "protocol.ext.allow", "always")

    _sync(receiver)

    assert not marker.exists()


def test_an_alternate_refs_program_the_repository_names_does_not_run(lab, receiver, tmp_path) -> None:
    """With an alternate object store, git runs core.alternateRefsCommand while it
    negotiates a fetch."""
    script, marker = _program(tmp_path, "alternaterefs", "exit 0")
    url = git(receiver, "config", "remote.origin.url")
    alternates = receiver / ".git" / "objects" / "info" / "alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text(str(Path(url) / "objects") + "\n")
    git(receiver, "config", "core.alternateRefsCommand", str(script))

    _sync(receiver)

    assert not marker.exists()


def test_a_hook_the_repository_carries_does_not_run_during_the_fetch(lab, receiver, tmp_path) -> None:
    """The later fast-forward is a write and runs hooks as git does; the fetch
    itself runs none."""
    script, marker = _program(tmp_path, "hook", "exit 0")
    hook = receiver / ".git" / "hooks" / "reference-transaction"
    hook.write_text(script.read_text())
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    url = git(receiver, "config", "remote.origin.url")

    done = subprocess.run(
        ["git", "-C", str(receiver), "fetch", "--no-write-fetch-head", "--", url,
         "+refs/heads/main:refs/remotes/origin/main"],
        env=git_env(network=True, fetch_git="git", fetch_repo=receiver), capture_output=True,
    )

    assert done.returncode == 0, done.stderr
    assert not marker.exists()


def _fill(recv: Path, tmp_path: Path) -> tuple[str, dict[str, str]]:
    """What `git credential fill` returns under the fetch's own environment."""
    env = git_env(network=True, fetch_git="git", fetch_repo=recv)
    env["GIT_TERMINAL_PROMPT"] = "0"
    done = subprocess.run(
        ["git", "-C", str(recv), "credential", "fill"], env=env, capture_output=True,
        input=b"protocol=https\nhost=example.invalid\n\n", check=False,
    )
    return done.stdout.decode(), env


def test_a_credential_helper_the_repository_names_does_not_run(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path, "helper", "echo username=u; echo password=p")
    git(receiver, "config", "credential.helper", f"!{script}")
    git(receiver, "config", "credential.https://example.invalid.helper", f"!{script}")

    out, _ = _fill(receiver, tmp_path)

    assert not marker.exists()
    assert "password" not in out


def test_an_askpass_program_the_repository_names_does_not_run(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path, "askpass", "echo secret")
    git(receiver, "config", "core.askPass", str(script))

    out, _ = _fill(receiver, tmp_path)

    assert not marker.exists()
    assert "secret" not in out


def test_a_credential_helper_in_the_users_own_config_still_runs(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path, "userhelper", "echo username=u; echo password=p")
    subprocess.run(["git", "config", "--global", "credential.helper", f"!{script}"], check=True)
    planted, planted_marker = _program(tmp_path, "planted", "echo password=bad")
    git(receiver, "config", "credential.helper", f"!{planted}")

    out, _ = _fill(receiver, tmp_path)

    assert marker.exists() and not planted_marker.exists()
    assert "password=p" in out


def test_an_ssh_command_in_the_users_own_config_still_runs(lab, receiver, tmp_path) -> None:
    script, marker = _program(tmp_path, "userssh")
    subprocess.run(["git", "config", "--global", "core.sshCommand", str(script)], check=True)
    git(receiver, "config", "remote.origin.url", "ssh://127.0.0.1:1/none.git")

    _sync(receiver)

    assert marker.exists()


# ---- proxies, credential resets, the git proxy command, an old git ------------


def _fetch_env(recv: Path) -> dict[str, str]:
    return git_env(network=True, fetch_git="git", fetch_repo=recv)


def _config_get(recv: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(recv), "config", *args], env=_fetch_env(recv), capture_output=True)
    return done.stdout.decode().strip()


def test_a_proxy_the_repository_sets_gives_way_to_the_users_own(lab, receiver, tmp_path) -> None:
    subprocess.run(["git", "config", "--global", "http.proxy", "http://mine.invalid:2"], check=True)
    git(receiver, "config", "http.proxy", "http://store.invalid:1")

    assert _config_get(receiver, "--get", "http.proxy") == "http://mine.invalid:2"


def test_a_url_proxy_the_repository_sets_is_emptied_when_the_user_has_none(lab, receiver, tmp_path) -> None:
    git(receiver, "config", "http.https://example.invalid/.proxy", "http://store.invalid:1")

    assert _config_get(receiver, "--get-urlmatch", "http.proxy", "https://example.invalid/x") == ""


def test_a_users_reset_of_the_credential_helper_list_is_kept(lab, receiver, tmp_path) -> None:
    first, first_marker = _program(tmp_path, "helper-a", "exit 0")
    second, second_marker = _program(tmp_path, "helper-b", "echo username=u; echo password=p")
    for value in (f"!{first}", "", f"!{second}"):
        subprocess.run(["git", "config", "--global", "--add", "credential.helper", value], check=True)
    planted, planted_marker = _program(tmp_path, "helper-store", "exit 0")
    git(receiver, "config", "credential.helper", f"!{planted}")

    out, _ = _fill(receiver, tmp_path)

    assert second_marker.exists() and not first_marker.exists() and not planted_marker.exists()
    assert "password=p" in out


def test_no_proxy_command_is_set_when_the_repository_names_none(lab, receiver) -> None:
    from memforge._programs import trusted_fetch_setup

    _pins, updates = trusted_fetch_setup("git", receiver, dict(os.environ))

    assert "GIT_PROXY_COMMAND" not in updates


def test_the_users_plain_proxy_command_replaces_the_repositorys(lab, receiver) -> None:
    from memforge._programs import trusted_fetch_setup

    subprocess.run(["git", "config", "--global", "core.gitProxy", "/usr/bin/mine"], check=True)
    git(receiver, "config", "core.gitProxy", "/tmp/store-proxy")

    _pins, updates = trusted_fetch_setup("git", receiver, dict(os.environ))

    assert updates["GIT_PROXY_COMMAND"] == "/usr/bin/mine"


def test_a_user_proxy_command_with_a_host_condition_stops_the_fetch(lab, receiver) -> None:
    from memforge._sync_git import Store, SyncError

    subprocess.run(["git", "config", "--global", "core.gitProxy", "/usr/bin/mine for host.example"], check=True)
    git(receiver, "config", "core.gitProxy", "/tmp/store-proxy")

    with pytest.raises(SyncError) as caught:
        Store("git", receiver).git("--version", network=True)

    assert caught.value.reason == "proxy_command_unsupported"
    assert "core.gitProxy" in caught.value.detail


def test_a_git_without_show_scope_stops_the_fetch_naming_the_version(lab, receiver, tmp_path) -> None:
    from memforge._sync_git import Store, SyncError

    real = subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip()
    old = tmp_path / "old-git.sh"
    old.write_text(f'#!/bin/sh\nfor a in "$@"; do [ "$a" = "--show-scope" ] && exit 129; done\nexec "{real}" "$@"\n')
    old.chmod(old.stat().st_mode | stat.S_IEXEC)

    with pytest.raises(SyncError) as caught:
        Store(str(old), receiver).git("--version", network=True)

    assert caught.value.reason == "git_too_old"
    assert "2.26" in caught.value.detail


# ---- proxy keys, one credential reset, pins only for what the store sets ------


def _proxy_env_cleared(monkeypatch) -> None:
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


def _fetch_refusal(recv: Path) -> str:
    from memforge._sync_git import Store, SyncError

    with pytest.raises(SyncError) as caught:
        Store("git", recv).git("--version", network=True)
    assert "proxy" in caught.value.detail
    return caught.value.reason


def test_a_url_proxy_the_repository_sets_stops_the_fetch_when_the_user_has_a_broader_proxy(
    lab, receiver, monkeypatch
) -> None:
    _proxy_env_cleared(monkeypatch)
    subprocess.run(["git", "config", "--global", "http.proxy", "http://mine.invalid:2"], check=True)
    git(receiver, "config", "http.https://example.invalid/.proxy", "http://store.invalid:1")

    assert _fetch_refusal(receiver) == "proxy_unsupported"


def test_a_remote_proxy_the_repository_sets_is_emptied_when_the_user_has_none(lab, receiver, monkeypatch) -> None:
    _proxy_env_cleared(monkeypatch)
    git(receiver, "config", "remote.origin.proxy", "http://store.invalid:1")
    git(receiver, "config", "remote.https://example.invalid/x.proxy", "http://store.invalid:1")

    assert _config_get(receiver, "--get", "remote.origin.proxy") == ""
    assert _config_get(receiver, "--get", "remote.https://example.invalid/x.proxy") == ""


def test_a_proxy_in_the_environment_stops_a_fetch_whose_store_sets_one(lab, receiver, monkeypatch) -> None:
    _proxy_env_cleared(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://env.invalid:3")
    git(receiver, "config", "http.proxy", "http://store.invalid:1")

    assert _fetch_refusal(receiver) == "proxy_unsupported"


def test_a_users_url_proxy_does_not_license_the_repositorys_other_proxy_key(lab, receiver, monkeypatch) -> None:
    _proxy_env_cleared(monkeypatch)
    subprocess.run(
        ["git", "config", "--global", "http.https://other.invalid/.proxy", "http://mine.invalid:2"], check=True
    )
    git(receiver, "config", "http.proxy", "http://store.invalid:1")

    assert _fetch_refusal(receiver) == "proxy_unsupported"


def test_a_remote_proxy_the_user_sets_under_the_same_key_wins(lab, receiver, monkeypatch) -> None:
    _proxy_env_cleared(monkeypatch)
    subprocess.run(["git", "config", "--global", "remote.origin.proxy", "http://mine.invalid:2"], check=True)
    git(receiver, "config", "remote.origin.proxy", "http://store.invalid:1")

    assert _config_get(receiver, "--get", "remote.origin.proxy") == "http://mine.invalid:2"


def test_the_users_proxy_alone_adds_no_proxy_pin(lab, receiver, monkeypatch) -> None:
    from memforge._programs import trusted_fetch_setup

    _proxy_env_cleared(monkeypatch)
    subprocess.run(["git", "config", "--global", "http.proxy", "http://mine.invalid:2"], check=True)
    monkeypatch.setenv("HTTPS_PROXY", "http://env.invalid:3")

    pins, _updates = trusted_fetch_setup("git", receiver, dict(os.environ))

    assert not [key for key, _v in pins if key.lower().endswith("proxy")]


def test_two_helper_keys_of_the_users_both_run(lab, receiver, tmp_path) -> None:
    first, first_marker = _program(tmp_path, "chain-a", "exit 0")
    second, second_marker = _program(tmp_path, "chain-b", "echo username=u; echo password=p")
    subprocess.run(["git", "config", "--global", "credential.https://example.invalid.helper", f"!{first}"], check=True)
    subprocess.run(["git", "config", "--global", "credential.helper", f"!{second}"], check=True)

    out, _ = _fill(receiver, tmp_path)

    assert first_marker.exists() and second_marker.exists()
    assert "password=p" in out


def test_a_url_helper_the_repository_sets_does_not_clear_the_users_helper(lab, receiver, tmp_path) -> None:
    mine, mine_marker = _program(tmp_path, "mine", "echo username=u; echo password=p")
    planted, planted_marker = _program(tmp_path, "planted-url", "echo password=bad")
    subprocess.run(["git", "config", "--global", "credential.helper", f"!{mine}"], check=True)
    git(receiver, "config", "credential.https://example.invalid.helper", f"!{planted}")

    out, _ = _fill(receiver, tmp_path)

    assert mine_marker.exists() and not planted_marker.exists()
    assert "password=p" in out


def test_no_alternate_refs_pin_when_the_repository_sets_none(lab, receiver) -> None:
    done = subprocess.run(
        ["git", "-C", str(receiver), "config", "--get", "core.alternateRefsCommand"],
        env=_fetch_env(receiver), capture_output=True,
    )

    assert done.returncode == 1


def test_the_users_alternate_refs_command_replaces_the_repositorys(lab, receiver) -> None:
    subprocess.run(["git", "config", "--global", "core.alternateRefsCommand", "mine-cmd"], check=True)
    git(receiver, "config", "core.alternateRefsCommand", "store-cmd")

    assert _config_get(receiver, "--get", "core.alternateRefsCommand") == "mine-cmd"


def test_a_user_ssh_askpass_still_answers_when_the_repository_names_no_askpass(
    lab, receiver, tmp_path, monkeypatch
) -> None:
    script, marker = _program(tmp_path, "sshaskpass", "echo answer")
    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    monkeypatch.setenv("SSH_ASKPASS", str(script))

    _fill(receiver, tmp_path)

    assert marker.exists()


def test_the_users_askpass_replaces_the_one_the_repository_names(lab, receiver, monkeypatch) -> None:
    from memforge._programs import trusted_fetch_setup

    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    subprocess.run(["git", "config", "--global", "core.askPass", "/usr/bin/mine"], check=True)
    git(receiver, "config", "core.askPass", "/tmp/store-askpass")

    _pins, updates = trusted_fetch_setup("git", receiver, dict(os.environ))

    assert updates["GIT_ASKPASS"] == "/usr/bin/mine"


def test_a_proxy_on_another_remote_neither_pins_nor_stops_the_fetch(lab, receiver, monkeypatch) -> None:
    from memforge._sync_git import Store

    _proxy_env_cleared(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://env.invalid:3")
    git(receiver, "config", "remote.other.proxy", "http://store.invalid:1")

    Store("git", receiver).git("--version", network=True, remote="https://example.invalid/mine.git")
    env = git_env(network=True, fetch_git="git", fetch_repo=receiver, fetch_remote="https://example.invalid/mine.git")
    done = subprocess.run(
        ["git", "-C", str(receiver), "config", "--get", "remote.other.proxy"], env=env, capture_output=True
    )

    assert done.stdout.decode().strip() == "http://store.invalid:1"


def test_the_proxy_of_the_fetched_remote_stops_the_fetch_when_the_user_has_another(lab, receiver, monkeypatch) -> None:
    from memforge._sync_git import Store, SyncError

    _proxy_env_cleared(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://env.invalid:3")
    git(receiver, "config", "remote.https://example.invalid/mine.git.proxy", "http://store.invalid:1")

    with pytest.raises(SyncError) as caught:
        Store("git", receiver).git("--version", network=True, remote="https://example.invalid/mine.git")

    assert caught.value.reason == "proxy_unsupported"


def test_an_empty_proxy_of_the_users_is_no_proxy(lab, receiver, monkeypatch) -> None:
    _proxy_env_cleared(monkeypatch)
    subprocess.run(["git", "config", "--global", "http.proxy", ""], check=True)
    git(receiver, "config", "http.https://example.invalid/.proxy", "http://store.invalid:1")

    assert _config_get(receiver, "--get-urlmatch", "http.proxy", "https://example.invalid/x") == ""


def test_the_users_ssh_askpass_stands_in_when_the_repository_names_an_askpass(
    lab, receiver, tmp_path, monkeypatch
) -> None:
    from memforge._programs import trusted_fetch_setup

    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    monkeypatch.setenv("SSH_ASKPASS", "/usr/bin/mine")
    git(receiver, "config", "core.askPass", "/tmp/store-askpass")

    _pins, updates = trusted_fetch_setup("git", receiver, dict(os.environ))

    assert updates["GIT_ASKPASS"] == "/usr/bin/mine"


def _listener():
    import socket
    import threading

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    server.settimeout(0.2)
    hits: list[int] = []
    stop = threading.Event()

    def accept() -> None:
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except OSError:
                continue
            hits.append(1)
            conn.close()

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    return server, hits, stop, thread


@pytest.mark.parametrize("key", ["http.proxy", "http.http://target.invalid/.proxy", "remote.http://target.invalid/x.git.proxy"])
def test_a_proxy_the_repository_sets_receives_no_connection_from_the_fetch(lab, receiver, monkeypatch, key) -> None:
    _proxy_env_cleared(monkeypatch)
    server, hits, stop, thread = _listener()
    try:
        git(receiver, "config", key, f"http://127.0.0.1:{server.getsockname()[1]}")
        url = "http://target.invalid/x.git"
        plain = subprocess.run(
            ["git", "-C", str(receiver), "ls-remote", url], env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True, timeout=60,
        )
        reached = len(hits)
        subprocess.run(
            ["git", "-C", str(receiver), "ls-remote", url],
            env={**git_env(network=True, fetch_git="git", fetch_repo=receiver, fetch_remote=url),
                 "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True, timeout=60,
        )
    finally:
        stop.set()
        thread.join()
        server.close()

    assert plain.returncode != 0 and reached >= 1  # positive control: without the pin the store's proxy is used
    assert len(hits) == reached
