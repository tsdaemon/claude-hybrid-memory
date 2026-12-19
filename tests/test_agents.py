"""`bin/mem-agent`: Codex's and Antigravity's hook payloads, through the real hooks."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json

import pytest
from conftest import REPO

_loader = importlib.machinery.SourceFileLoader("mem_agent", str(REPO / "bin" / "mem-agent"))
_spec = importlib.util.spec_from_loader("mem_agent", _loader)
assert _spec
agent = importlib.util.module_from_spec(_spec)
_loader.exec_module(agent)

EDIT_A = ("Edit", {"file_path": "/s/a.md"})


def test_codex_patch_becomes_one_edit_per_file():
    patch = (
        "*** Begin Patch\n*** Update File: /s/a.md\n@@\n*** Add File: /s/b.md\n+x\n*** End Patch"
    )
    calls = agent.tool_calls(
        "codex", {"tool_name": "apply_patch", "tool_input": {"command": patch}}
    )
    assert [c["tool_input"]["file_path"] for c in calls] == ["/s/a.md", "/s/b.md"]
    assert {c["tool_name"] for c in calls} == {"Edit"}


@pytest.mark.parametrize(
    ("name", "args", "want"),
    [
        ("run_command", {"CommandLine": "cat x"}, ("Bash", {"command": "cat x"})),
        ("view_file", {"AbsolutePath": "/s/a.md"}, ("Read", {"file_path": "/s/a.md"})),
        ("write_file", {"TargetFile": "/s/a.md", "Content": "b\nc.md"}, EDIT_A),
    ],
)  # fmt: skip
def test_antigravity_tools_are_mapped(name, args, want):
    [call] = agent.tool_calls("antigravity", {"toolCall": {"name": name, "args": args}})
    assert (call["tool_name"], call["tool_input"]) == want


def test_other_tools_are_ignored():
    assert agent.tool_calls("codex", {"tool_name": "mcp__x__y", "tool_input": {}}) == []
    assert agent.tool_calls("antigravity", {"toolCall": {"name": "search_web", "args": {}}}) == []


def test_answers_have_each_agents_shape():
    codex = json.loads(agent.answer("codex", "session-start", "hi"))["hookSpecificOutput"]
    assert codex == {"hookEventName": "SessionStart", "additionalContext": "hi"}
    [step] = json.loads(agent.answer("antigravity", "prompt", "hi"))["injectSteps"]
    assert step == {"systemMessage": {"systemMessage": "hi"}}
    assert agent.answer("codex", "stop", "") == ""
    assert agent.answer("antigravity", "post-tool", "hi") == "{}"


def test_only_the_first_model_call_of_a_turn_syncs(monkeypatch):
    seen = []
    monkeypatch.setattr(agent, "mem", lambda args, payload, cwd: seen.append(args) or "")
    agent.run("antigravity", "prompt", {"conversationId": "c", "cwd": "/", "invocationNum": 1})
    agent.run("antigravity", "prompt", {"conversationId": "c", "cwd": "/", "invocationNum": 2})
    assert seen == [["prompt-sync"]]
