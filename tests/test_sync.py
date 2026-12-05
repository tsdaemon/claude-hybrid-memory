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
    start = json.dumps({"session_id": "s1", "source": "startup"})
    p = subprocess.run(
        sh(f, "hook", "session-start"), capture_output=True, text=True, env=env, input=start
    )
    assert p.returncode == 0
    # the pull runs in the background: the hook does not wait for it
    _until(lambda: (store / "standing" / "from-theseus.md").is_file())
    assert not (storegit.git_dir(store) / "sync.log").exists()
    # the session's first prompt names what the pull brought
    p = subprocess.run(
        sh(f, "hook", "prompt-sync"),
        capture_output=True,
        text=True,
        env=env,
        input=json.dumps({"session_id": "s1"}),
    )
    assert "standing/from-theseus.md" in p.stdout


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


def _hook(
    tmp_path: Path, home: Path, name: str, payload: str, **env_extra: str
) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "XDG_CACHE_HOME": str(tmp_path / "c")}
    env.update(env_extra)
    f = tmp_path / "plugin" / "bin" / "mem"
    if not f.exists():
        f = shim_without_uv(tmp_path)
    return subprocess.run(
        sh(f, "hook", name), capture_output=True, text=True, env=env, input=payload
    )


def _prompt(tmp_path: Path, home: Path, sid: str, **env: str) -> str:
    p = _hook(tmp_path, home, "prompt-sync", json.dumps({"session_id": sid}), **env)
    assert p.returncode == 0, p.stderr
    return p.stdout


def _until(cond, seconds: float = 10.0) -> None:
    for _ in range(int(seconds / 0.05)):
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


def _home_with_store(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    store = home / ".claude" / "memory"
    store.mkdir(parents=True)
    (store / "ROUTER.md").write_text("# router\n", encoding="utf-8", newline="\n")
    return home, store


def test_a_prompt_pulls_in_the_background_and_the_next_names_what_changed(tmp_path: Path):
    home, store = _home_with_store(tmp_path)
    bare = tmp_path / "origin.git"
    with_origin(store, bare)
    _other_machine_pushes(tmp_path, bare, "standing/from-theseus.md")
    _other_machine_pushes(tmp_path, bare, "events/2026-12.jsonl")

    # first prompt: due (never pulled), so the pull starts in the background; it only records
    assert _prompt(tmp_path, home, "s1") == ""
    _until(lambda: (store / "standing" / "from-theseus.md").is_file())
    # next prompt (pull not due again) names what the pull brought, without the event log
    ctx = json.loads(_prompt(tmp_path, home, "s1"))["hookSpecificOutput"]
    assert ctx["hookEventName"] == "UserPromptSubmit"
    assert "standing/from-theseus.md" in ctx["additionalContext"]
    assert "events/" not in ctx["additionalContext"]
    assert _prompt(tmp_path, home, "s1") == ""  # said once

    # not due: nothing more is pulled
    _other_machine_pushes(tmp_path, bare, "standing/later.md")
    _prompt(tmp_path, home, "s1")
    time.sleep(0.5)
    assert not (store / "standing" / "later.md").exists()

    # another session here commits: the first session hears of it on its next prompt
    assert _prompt(tmp_path, home, "s2") == ""  # a new session only records
    (store / "standing" / "local.md").write_text("y\n", encoding="utf-8")
    git(store, "add", "-A")
    git(store, "commit", "-q", "-m", "local")
    assert "standing/local.md" in _prompt(tmp_path, home, "s1")
    assert "standing/local.md" in _prompt(tmp_path, home, "s2")


def test_a_prompt_without_an_origin_never_pulls(tmp_path: Path):
    home, store = _home_with_store(tmp_path)
    init(store)
    assert _prompt(tmp_path, home, "s1", MEM_SYNC_EVERY="0") == ""
    assert not (storegit.git_dir(store) / "last-pull").exists()


def _fake_venv(tmp_path: Path) -> Path:
    """A venv whose `mem` records its argv and stdin, so a test sees what reached Python."""
    shim = shim_without_uv(tmp_path)
    venv = tmp_path / "c" / "claude-hybrid-memory" / "venv"
    (venv / "bin").mkdir(parents=True)
    log = tmp_path / "reached.txt"
    m = venv / "bin" / "mem"
    m.write_text(f'#!/bin/sh\n{{ echo "$*"; cat; }} >> "{log.as_posix()}"\n', newline="\n")
    m.chmod(0o755)
    # the root the shim computes for itself (`pwd -P` of the plugin dir), as the stamp holds it
    p = subprocess.run(
        ["sh", "-c", 'cd "$1" && pwd -P', "sh", shim.parent.parent.as_posix()],
        capture_output=True,
        text=True,
    )
    (venv / ".plugin-root").write_text(p.stdout.strip() + "\n", newline="\n")
    return log


def test_post_tool_reaches_python_only_when_the_payload_names_memory(tmp_path: Path):
    home, _ = _home_with_store(tmp_path)
    log = _fake_venv(tmp_path)
    other = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "/repo/src/a.py"}})
    assert _hook(tmp_path, home, "post-tool", other).returncode == 0
    assert not log.exists()
    mem = json.dumps(
        {"tool_name": "Read", "tool_input": {"file_path": "/h/.claude/memory/ROUTER.md"}}
    )
    assert _hook(tmp_path, home, "post-tool", mem).returncode == 0
    assert log.read_text() == "hook post-tool\n" + mem + "\n"
    # a store set by env may be named anything: everything goes through
    _hook(tmp_path, home, "post-tool", other, CLAUDE_MEMORY_STORE=str(tmp_path / "s"))
    assert other in log.read_text()


def test_sessions_starting_together_do_not_race_on_the_pull(tmp_path: Path):
    home, store = _home_with_store(tmp_path)
    bare = tmp_path / "origin.git"
    with_origin(store, bare)
    _other_machine_pushes(tmp_path, bare, "standing/from-theseus.md")
    f = shim_without_uv(tmp_path)
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "XDG_CACHE_HOME": str(tmp_path / "c")}
    procs = [
        subprocess.Popen(
            sh(f, "hook", "session-start"),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            text=True,
        )
        for _ in range(3)
    ]
    for i, p in enumerate(procs):
        p.communicate(json.dumps({"session_id": f"s{i}"}))
    gd = storegit.git_dir(store)
    _until(lambda: (store / "standing" / "from-theseus.md").is_file())
    _until(lambda: not (gd / "sync.lock").exists())
    assert not (gd / "sync.log").exists() or not (gd / "sync.log").read_text()  # empty = clean push


def _commit_at(repo: Path, when: int, msg: str) -> None:
    """Commit all of `repo` with author and committer time `when` (a store or a clone)."""
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": f"{when} +0000",
        "GIT_COMMITTER_DATE": f"{when} +0000",
    }
    gd = storegit.git_dir(repo)
    base = ["git", "--git-dir", str(gd), "--work-tree", str(repo)] if gd.is_dir() else ["git"]
    for args in (
        ["add", "-A"],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", msg],
    ):
        subprocess.run([*base, *args], cwd=repo, env=env, check=True, capture_output=True)


def _start_and_settle(tmp_path: Path, home: Path, store: Path, sid: str) -> None:
    gd = storegit.git_dir(store)
    p = _hook(tmp_path, home, "session-start", json.dumps({"session_id": sid}))
    assert p.returncode == 0
    _until(lambda: (gd / "last-pull").exists() and not (gd / "sync.lock").exists())
    time.sleep(0.3)
    _until(lambda: not (gd / "sync.lock").exists())


@pytest.mark.parametrize("local_newer", [True, False])
def test_a_conflict_is_resolved_by_the_newer_side_and_reported(tmp_path: Path, local_newer: bool):
    home, store = _home_with_store(tmp_path)
    (store / "standing").mkdir()
    (store / "standing" / "x.md").write_text("base\n", encoding="utf-8")
    bare = tmp_path / "origin.git"
    with_origin(store, bare)  # commits x.md and pushes
    t = 1_800_000_000
    other = tmp_path / "other"
    plain_git("clone", "-q", str(bare), str(other))
    if local_newer:  # the other machine deletes it first; this one edits it later
        (other / "standing" / "x.md").unlink()
    else:  # this one edits first; the other machine edits it later
        (other / "standing" / "x.md").write_text("remote\n", encoding="utf-8")
    _commit_at(other, t + (0 if local_newer else 100), "other")
    plain_git("-C", str(other), "push", "-q", "origin", "HEAD:main")
    (store / "standing" / "x.md").write_text("local\n", encoding="utf-8")
    _commit_at(store, t + (100 if local_newer else 0), "local")

    gd = storegit.git_dir(store)
    (gd / "last-pull").write_text(
        f"{int(time.time())}\n", newline="\n"
    )  # this prompt must not pull yet
    assert _prompt(tmp_path, home, "s1") == ""  # the session has seen this HEAD
    time.sleep(1.1)  # conflicts are reported if logged after the session's last prompt
    _start_and_settle(tmp_path, home, store, "s0")
    gd = storegit.git_dir(store)
    assert not (gd / "sync.log").exists() or not (gd / "sync.log").read_text()  # empty = clean push
    assert not (gd / "rebase-merge").exists()
    x = store / "standing" / "x.md"
    assert x.read_text(encoding="utf-8") == ("local\n" if local_newer else "remote\n")
    [line] = (gd / "conflicts.log").read_text(encoding="utf-8").splitlines()
    assert line.split()[1:3] == ["standing/x.md", "local" if local_newer else "remote"]
    _until(lambda: remote_head(bare) == git(store, "rev-parse", "HEAD").strip())  # pushed
    ctx = json.loads(_prompt(tmp_path, home, "s1"))["hookSpecificOutput"]["additionalContext"]
    assert "standing/x.md (kept the " in ctx and "mem restore standing/x.md --from" in ctx
    assert "kept the newer version" in ctx
    assert "kept the" not in _prompt(tmp_path, home, "s1")  # said once


def test_a_commit_after_another_machine_pushed_still_reaches_origin(tmp_path: Path):
    home, store = _home_with_store(tmp_path)
    bare = tmp_path / "origin.git"
    with_origin(store, bare)
    _other_machine_pushes(tmp_path, bare, "standing/from-theseus.md")
    # a venv whose `mem` commits a new memory, as `mem commit` would, without pulling first
    shim = shim_without_uv(tmp_path)
    venv = tmp_path / "c" / "claude-hybrid-memory" / "venv"
    (venv / "bin").mkdir(parents=True)
    m = venv / "bin" / "mem"
    g = f'git --git-dir "{storegit.git_dir(store).as_posix()}" --work-tree "{store.as_posix()}"'
    m.write_text(
        "#!/bin/sh\n"
        f'echo y > "{(store / "standing-local.md").as_posix()}"\n'
        f"{g} add -A && {g} -c user.email=t@t -c user.name=t commit -q -m local\n",
        newline="\n",
    )
    m.chmod(0o755)
    p = subprocess.run(
        ["sh", "-c", 'cd "$1" && pwd -P', "sh", shim.parent.parent.as_posix()],
        capture_output=True,
        text=True,
    )
    (venv / ".plugin-root").write_text(p.stdout.strip() + "\n", newline="\n")
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "XDG_CACHE_HOME": str(tmp_path / "c")}
    r = subprocess.run(sh(shim, "commit"), capture_output=True, text=True, env=env, input="")
    assert r.returncode == 0, r.stderr
    assert "Not pushed yet" in r.stdout  # so a session does not report it as pushed
    # the shim synced in the background: pulled the other machine's commit, then pushed
    _until(lambda: remote_head(bare) == git(store, "rev-parse", "HEAD").strip())
    assert (store / "standing" / "from-theseus.md").is_file()
    files = plain_git("--git-dir", str(bare), "ls-tree", "-r", "--name-only", "main")
    assert "standing-local.md" in files and "standing/from-theseus.md" in files


def test_push_async_stands_down_when_the_shim_syncs(store: Path, tmp_path: Path, monkeypatch):
    bare = tmp_path / "origin.git"
    with_origin(store, bare)
    before = remote_head(bare)
    monkeypatch.setenv("MEM_SHIM_SYNCS", "1")
    (store / "ROUTER.md").write_text("# router\nchanged\n", encoding="utf-8")
    assert storegit.commit(store, "test").status == "committed"
    time.sleep(0.5)
    assert remote_head(bare) == before


def test_a_failed_background_sync_is_told_on_the_next_prompt(tmp_path: Path):
    home, store = _home_with_store(tmp_path)
    bare = tmp_path / "origin.git"
    with_origin(store, bare)
    gd = storegit.git_dir(store)
    (gd / "last-pull").write_text(
        f"{int(time.time())}\n", newline="\n"
    )  # no pull from these prompts
    assert _prompt(tmp_path, home, "s1") == ""
    time.sleep(1.1)  # mtimes in whole seconds on some filesystems
    (gd / "sync.log").write_text(
        " ! [rejected]        HEAD -> main (fetch first)\nhint: Updates were rejected\n",
        encoding="utf-8",
    )
    ctx = json.loads(_prompt(tmp_path, home, "s1"))["hookSpecificOutput"]["additionalContext"]
    assert "FAILED" in ctx and "fetch first" in ctx and "hint:" not in ctx
    assert _prompt(tmp_path, home, "s1") == ""  # said once
