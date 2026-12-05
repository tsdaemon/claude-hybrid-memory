"""Opt-in sync across machines: a store whose repository has an `origin` remote is pulled at
session start (bin/mem) and pushed after each commit (storegit.push_async). Without a remote,
the setup default, nothing changes."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from test_plugin import sh, shim_without_uv
from test_storegit import git, init

from claude_hybrid_memory import storegit
from claude_hybrid_memory.hooks import session_start


def plain_git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def with_origin(store: Path, bare: Path) -> None:
    """The store's repository with `bare` as its origin, main pushed and tracked."""
    init(store)
    plain_git("init", "-q", "--bare", str(bare))
    git(store, "remote", "add", "origin", str(bare))
    git(store, "push", "-q", "-u", "origin", "HEAD:main")
    git(store, "branch", "-q", "--set-upstream-to=origin/main")


def remote_head(bare: Path) -> str:
    return plain_git("--git-dir", str(bare), "rev-parse", "main").strip()


@pytest.fixture
def store(tmp_path: Path, monkeypatch) -> Path:
    s = tmp_path / "home" / ".claude" / "memory"
    s.mkdir(parents=True)
    (s / "ROUTER.md").write_text("# router\n", encoding="utf-8", newline="\n")
    monkeypatch.delenv("CLAUDE_MEMORY_STORE", raising=False)
    monkeypatch.setattr(storegit, "SYNC_STORE", s)
    return s


def test_a_commit_to_a_store_with_an_origin_is_pushed(store: Path, tmp_path: Path):
    bare = tmp_path / "origin.git"
    with_origin(store, bare)
    (store / "ROUTER.md").write_text("# router\nchanged\n", encoding="utf-8")
    r = storegit.commit(store, "test")
    assert r.status == "committed"
    head = git(store, "rev-parse", "HEAD").strip()
    for _ in range(100):  # the push runs detached
        if remote_head(bare) == head:
            break
        time.sleep(0.05)
    assert remote_head(bare) == head


def test_no_origin_and_copies_never_push(store: Path, tmp_path: Path, monkeypatch):
    init(store)
    assert not storegit.syncs(store)  # setup's default: no remote
    bare = tmp_path / "origin.git"
    plain_git("init", "-q", "--bare", str(bare))
    git(store, "remote", "add", "origin", str(bare))
    assert storegit.syncs(store)
    # a copy (mem install's hook checks, a scratch store) carries the remote but must not push
    monkeypatch.setattr(storegit, "SYNC_STORE", tmp_path / "elsewhere")
    assert not storegit.syncs(store)
    monkeypatch.setattr(storegit, "SYNC_STORE", store)
    monkeypatch.setenv("CLAUDE_MEMORY_STORE", str(store))
    assert not storegit.syncs(store)


def test_session_start_pulls_what_another_machine_pushed(tmp_path: Path):
    home = tmp_path / "home"
    store = home / ".claude" / "memory"
    store.mkdir(parents=True)
    (store / "ROUTER.md").write_text("# router\n", encoding="utf-8", newline="\n")
    bare = tmp_path / "origin.git"
    with_origin(store, bare)
    # another machine: a clone that commits and pushes
    other = tmp_path / "other"
    plain_git("clone", "-q", str(bare), str(other))
    (other / "standing").mkdir()
    (other / "standing" / "from-theseus.md").write_text("x\n", encoding="utf-8")
    for args in (
        ["add", "-A"],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "other"],
        ["push", "-q", "origin", "HEAD:main"],
    ):
        plain_git("-C", str(other), *args)

    f = shim_without_uv(tmp_path)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "XDG_CACHE_HOME": str(tmp_path / "c"),
    }
    p = subprocess.run(
        sh(f, "hook", "session-start"), capture_output=True, text=True, env=env, input=""
    )
    assert p.returncode == 0
    assert (store / "standing" / "from-theseus.md").is_file()
    assert not (storegit.git_dir(store) / "sync.log").exists()


def test_a_failed_sync_is_said_at_session_start(tmp_path: Path):
    store = tmp_path / "memory"
    store.mkdir()
    gd = session_start.store_git_dir(store)
    gd.mkdir()
    (gd / "sync.log").write_text("fatal: could not read from remote\n", encoding="utf-8")
    text = session_start.output(store, tmp_path, write=False)
    assert "Syncing the store with its `origin` failed" in text
    (gd / "sync.log").write_text("", encoding="utf-8")  # an empty log is a clean push
    assert "Syncing" not in session_start.output(store, tmp_path, write=False)
    assert json.dumps(text)  # stays serialisable for the hook


def _other_machine_pushes(tmp_path: Path, bare: Path, rel: str) -> None:
    other = tmp_path / ("other-" + rel.replace("/", "-"))
    plain_git("clone", "-q", str(bare), str(other))
    (other / rel).parent.mkdir(parents=True, exist_ok=True)
    (other / rel).write_text("x\n", encoding="utf-8")
    for args in (
        ["add", "-A"],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", rel],
        ["push", "-q", "origin", "HEAD:main"],
    ):
        plain_git("-C", str(other), *args)


def _prompt_sync(
    tmp_path: Path, home: Path, every: str | None = None
) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "XDG_CACHE_HOME": str(tmp_path / "c")}
    if every is not None:
        env["MEM_SYNC_EVERY"] = every
    f = tmp_path / "plugin" / "bin" / "mem"
    if not f.exists():
        f = shim_without_uv(tmp_path)
    return subprocess.run(
        sh(f, "hook", "prompt-sync"), capture_output=True, text=True, env=env, input="{}"
    )


def test_a_prompt_in_a_long_session_pulls_and_names_what_changed(tmp_path: Path):
    home = tmp_path / "home"
    store = home / ".claude" / "memory"
    store.mkdir(parents=True)
    (store / "ROUTER.md").write_text("# router\n", encoding="utf-8", newline="\n")
    bare = tmp_path / "origin.git"
    with_origin(store, bare)
    _other_machine_pushes(tmp_path, bare, "standing/from-theseus.md")
    _other_machine_pushes(tmp_path, bare, "events/2026-12.jsonl")

    p = _prompt_sync(tmp_path, home)  # no last-pull yet: due
    assert p.returncode == 0
    assert (store / "standing" / "from-theseus.md").is_file()
    ctx = json.loads(p.stdout)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "UserPromptSubmit"
    assert "standing/from-theseus.md" in ctx["additionalContext"]
    assert "events/" not in ctx["additionalContext"]  # the event log is not memory

    # pulled just now: the next prompt within the interval does nothing
    _other_machine_pushes(tmp_path, bare, "standing/later.md")
    p = _prompt_sync(tmp_path, home)
    assert p.returncode == 0 and p.stdout == ""
    assert not (store / "standing" / "later.md").exists()
    # once the interval has passed it pulls again
    p = _prompt_sync(tmp_path, home, every="0")
    assert (store / "standing" / "later.md").is_file()
    assert "standing/later.md" in p.stdout


def test_a_prompt_with_nothing_new_or_no_origin_says_nothing(tmp_path: Path):
    home = tmp_path / "home"
    store = home / ".claude" / "memory"
    store.mkdir(parents=True)
    (store / "ROUTER.md").write_text("# router\n", encoding="utf-8", newline="\n")
    init(store)  # no origin: sync is off
    p = _prompt_sync(tmp_path, home, every="0")
    assert p.returncode == 0 and p.stdout == ""
    assert not (storegit.git_dir(store) / "last-pull").exists()
    bare = tmp_path / "origin.git"
    plain_git("init", "-q", "--bare", str(bare))
    git(store, "remote", "add", "origin", str(bare))
    git(store, "push", "-q", "-u", "origin", "HEAD:main")
    git(store, "branch", "-q", "--set-upstream-to=origin/main")
    p = _prompt_sync(tmp_path, home, every="0")  # origin, but nothing new
    assert p.returncode == 0 and p.stdout == ""
    assert (storegit.git_dir(store) / "last-pull").is_file()
