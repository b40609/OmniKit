"""PC-HIST-029：只餵 Hook 與 T3 的合成事件，不呼叫宿主或派出任務。"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine" / "scripts"))
import harness_hooks as hooks
import homes
import thread_triage as triage


@pytest.fixture
def env(tmp_path):
    return homes.isolated_environ(tmp_path, base={})


def check(env, tool, **inputs):
    out = hooks.handle({"hook_event_name": "PreToolUse", "tool_name": tool,
                        "tool_input": inputs, "session_id": "example"}, env=env)
    if out is None:
        return False
    decision = out["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "Gemini" in decision["permissionDecisionReason"]
    return True


@pytest.mark.parametrize("level", [None, "", "low", "medium", "minimal", True, {}, "high", "xhigh"])
def test_target(env, level):
    target = {"model": "gemini-4-neon", "options": {"reasoningEffort": "high"}}
    if level is not None:
        target["options"]["thought_level"] = level
    blocked = level not in ("high", "xhigh")
    assert check(env, "mcp__t3_code_direct__delegate_task", target=target, task="thought_level=high") == blocked
    assert check(env, "mcp__t3_code__t3_thread_launch", modelSelection=target) == blocked
    assert check(env, "create_threads", threads=[{"target": {"model": "example"}}, {"target": target}]) == blocked


def test_suffix_and_legacy_list(env):
    high = [{"id": "thought_level", "value": "high"}]
    assert check(env, "delegate_task", target={"model": "gemini-4-neon-medium", "options": high})
    assert check(env, "delegate_task", target={"model": "gemini-4-neon", "options": high + [
        {"id": "thought_level", "value": "medium"}]})
    assert not check(env, "delegate_task", target={"model": "gemini-4-neon", "options": high})
    assert not check(env, "delegate_task", target={"model": "gemini-4-neon-xhigh"})
    assert not check(env, "delegate_task", task="Gemini", target={"model": "example"})
    assert not check(env, "delegate_task", task="Gemini")
    assert not check(env, "unrelated", target={"model": "gemini-4-neon"})


@pytest.mark.parametrize("cmd", [
    "t3 thread start --model gemini-4-neon . test",
    "t3 --log-level error thread start --model gemini-4-neon . test",
    "t3 thread start --model=gemini-4-neon . test # --option thought_level=high",
    "t3 thread start --model gemini-4-neon . '--option thought_level=high'",
    "t3 thread start --model gemini-4-neon -- . --option=thought_level=high",
    "t3 thread start --model gemini-4-neon --option thought_level=medium . test",
    "t3 thread start --model gemini-4-neon-high --option thought_level=low . test",
    "t3 thread start --model gemini-4-neon . test; echo --option thought_level=high",
    "env X=1 t3 thread start --model=gemini-4-neon-medium . test",
    'pwsh -Command "t3 thread start --model gemini-4-neon . test"',
    r'& "C:\Program Files\t3.cmd" thread start --model gemini-4-neon . test',
])
def test_shell_denied(env, cmd):
    assert check(env, "Bash", command=cmd)
    assert check(env, "exec_command", cmd=cmd)


@pytest.mark.parametrize("cmd", [
    "t3 thread start --model gemini-4-neon --option thought_level=high . test",
    "t3 thread start --model=gemini-4-neon --option=thought_level=xhigh . test",
    "t3 thread start --model gemini-4-neon-xhigh . test",
    "t3 thread start --model example . 'gemini-4-neon'",
    "echo 't3 thread start --model gemini-4-neon . test'",
    "t3 thread list --json",
])
def test_shell_allowed(env, cmd):
    assert not check(env, "PowerShell", command=cmd)


def test_antigravity_and_argv(env):
    cmd = ["t3", "thread", "start", "--model", "gemini-4-neon", ".", "test"]
    assert check(env, "Bash", command=cmd)
    for name, args in [("delegate_task", {"target": {"model": "gemini-4-neon"}}),
                       ("run_command", {"CommandLine": " ".join(cmd)})]:
        event = {"hookEventName": "PreToolUse", "toolCall": {"name": name, "args": args}}
        assert hooks.handle(event, env=env)["decision"] == "deny"
        assert hooks.handle({**event, "hookEventName": "PostToolUse"}, env=env) == {}


def test_actual_run_audit():
    doc = {"thread": {"threadId": "example", "parentThreadId": "parent"}, "recentRuns": [
        {"model": "gemini-4-neon-high", "executedModel": "gemini-4-neon-medium"},
        {"executedModel": "gemini-4-neon-low"},
        {"executedModel": "gemini-4-neon"},
        {"executedModel": "gemini-4-neon-xhigh"},
    ]}
    assert not triage.parse_t3_threads(doc)
    rows = triage.parse_t3_threads(doc, include_subagents=True)
    assert rows[0]["tier"] == "high"
    assert rows[0]["gemini_execution_findings"] == ["gemini_effort_below_high", "gemini_effort_unverified"]
    report = triage.build_triage_report(rows)
    assert report["summary"]["gemini_effort_below_high"] == 1
    assert report["summary"]["gemini_effort_unverified"] == 1
    assert "gemini_effort_below_high" in triage.format_human_report(report)
    assert "gemini-4-neon" not in str(report)


def test_missing_execution_and_unrelated_models():
    rows = triage.parse_t3_threads({"threads": [
        {"threadId": "a", "recentRuns": [{"status": "completed", "model": "gemini-4-neon-high"}]},
        {"threadId": "b", "recentRuns": [{"status": "running", "model": "gemini-4-neon"}]},
        {"threadId": "c", "executedModel": "gemini-4-neon-high"},
        {"threadId": "d", "executedModel": "example-medium"},
    ]})
    assert [r["gemini_execution_findings"] for r in rows] == [["gemini_effort_unverified"], [], [], []]
    assert triage.parse_t3_threads({"threadId": "e", "executed_model": "gemini-4-neon-low"})[0]["tier"] == "high"


def test_audit_preserves_existing_risk():
    row = {"threadId": "example", "items": [], "compactionCount": 2, "settled": True,
           "recentRuns": [{"status": "failed", "executedModel": "gemini-4-neon-medium"}]}
    result = triage.parse_t3_threads(row)[0]
    assert result["tier"] == "extreme"
    assert result["settled_on_failure"] and result["abnormal_exit"]
    assert "gemini_effort_below_high" in result["reasons"]


def test_single_separator_and_deferred(env):
    target = {"model": "gemini-4-neon"}
    event = {"hookEventName": "PreToolUse", "toolCall": {
        "name": "mcp_t3-code_delegate_task", "args": {"target": target}}}
    assert hooks.handle(event, env=env)["decision"] == "deny"
    event["toolCall"] = {"name": "mcp_t3-code_tool_call", "args": {
        "name": "t3_thread_launch", "arguments": {"modelSelection": target}}}
    assert hooks.handle(event, env=env)["decision"] == "deny"
    assert check(env, "mcp__t3_code__tool_call", name="t3_thread_configure", arguments={"modelSelection": target})
    assert not check(env, "mcp_other_delegate_task", target=target)


@pytest.mark.parametrize("cmd", [
    "t3 --base-dir C:/tmp/t3 thread start --model gemini-4-neon . test",
    "t3 thread --log-level error start --model gemini-4-neon . test",
    "t3 thread configure example --model gemini-4-neon",
    "if ($false) { Write-Output skip } else { t3 thread start --model gemini-4-neon . test }",
])
def test_cli_branches(env, cmd):
    assert check(env, "PowerShell", command=cmd)


def test_configure(env):
    assert check(env, "mcp__t3_code__t3_thread_configure", modelSelection={"model": "gemini-4-neon"})
    assert not check(env, "t3_thread_configure", modelSelection={"model": "gemini-4-neon-high"})


def test_batch_ended_runs():
    batch = [{"thread": {"threadId": status}, "recentRuns": [{"model": "gemini-4-neon", "status": status}]}
             for status in ("interrupted", "failed", "running")]
    for doc in (batch, {"data": batch}):
        rows = triage.parse_t3_threads(doc)
        assert [r["gemini_execution_findings"] for r in rows] == [["gemini_effort_unverified"]] * 2 + [[]]


@pytest.mark.parametrize("tool,cmd", [
    ("PowerShell", "if ($false) { echo skip } else { t3 thread start --model gemini-4-neon . test | Out-Null }"),
    ("PowerShell", "try { t3 thread show example | Out-Null } catch { t3 thread start --model gemini-4-neon . test }"),
    ("PowerShell", "1..2 | ForEach-Object { t3 thread start --model gemini-4-neon . $_ }"),
    ("PowerShell", "1..2 | % { t3 thread start --model gemini-4-neon . $_; echo done }"),
    ("Bash", "t3 thread start \\\n --model gemini-4-neon . test"),
    ("PowerShell", "t3 thread start \x60\r\n --model gemini-4-neon . test"),
    ("PowerShell", r't3 thread start "C:\repo\" "test" --model gemini-4-neon'),
    ("PowerShell", "t3 --port 3773 thread start --model gemini-4-neon . test"),
    ("Bash", "t3 --host=localhost --lan thread --no-browser configure example --model gemini-4-neon"),
])
def test_compound_cli(env, tool, cmd):
    assert check(env, tool, command=cmd)
    assert check(env, "exec_command", cmd=cmd)
    valid = cmd.replace("gemini-4-neon", "gemini-4-neon --option thought_level=high")
    assert not check(env, tool, command=valid)
    assert not check(env, "exec_command", cmd=valid)


def test_cli_examples_are_data(env):
    assert not check(env, "PowerShell", command="echo '{ t3 thread start --model gemini-4-neon . test }'")
    assert not check(env, "Bash", command="cat <<'EOF'\nt3 thread start --model gemini-4-neon . test\nEOF")


def test_cli_continued_effort(env):
    for tool, marker in (("PowerShell", "\x60"), ("Bash", "\\")):
        cmd = f"t3 thread start --model gemini-4-neon {marker}\n --option thought_level=high . test"
        assert not check(env, tool, command=cmd)
        assert not check(env, "exec_command", cmd=cmd)
        assert check(env, tool, command=cmd.replace("high", "low"))


def test_audit_single_thread_with_messages_and_missing_execution():
    row = {"threadId": "a", "items": [{"id": "message"}], "status": "completed", "model": "gemini-4-neon"}
    rows = triage.parse_t3_threads(row)
    assert [r["gemini_execution_findings"] for r in rows] == [["gemini_effort_unverified"]]


def test_audit_snake_case_read():
    run = {"executed_model": "gemini-4-neon-low"}
    for doc in ({"thread": {"threadId": "b"}, "recent_runs": [run]},
                {"threadId": "b", "items": [], "recent_runs": [run]}):
        assert triage.parse_t3_threads(doc)[0]["gemini_execution_findings"] == ["gemini_effort_below_high"]


def test_audit_paginated_list():
    pages = [{"id": "page", "threads": [{"threadId": "c", "executedModel": "gemini-4-neon-low"}]},
             {"threads": [{"id": "d", "executedModel": "gemini-4-neon-high"}]}]
    rows = triage.parse_t3_threads(pages)
    assert [r["gemini_execution_findings"] for r in rows] == [["gemini_effort_below_high"], []]


@pytest.mark.parametrize("cmd,shell", [
    ("# note \x60\nt3 thread start --model gemini-4-neon . test", "ps"),
    ("# C:\\repo\\\nt3 thread start --model gemini-4-neon . test", None),
    ("t3 thread start . test --model gemini-4-neon --title C:\\repo\\\nWrite-Output --option thought_level=high", None),
    ("t3 thread start --title foo" + "\\" * 3 + "\n --model gemini-4-neon . test", "sh"),
    ('$tid = "$(Get-Content brief.md -Raw | t3 thread start . - --model gemini-4-neon)"', "ps"),
    ('tid="$(cd repo && t3 thread start . test --model gemini-4-neon)"', "sh"),
    ('$tid = "$(Set-Location .; t3 thread start . test --model gemini-4-neon)"', "ps"),
])
def test_real_shell_boundaries(cmd, shell):
    assert hooks._gemini_command_blocked(cmd, shell=shell)
    assert not hooks._gemini_command_blocked(cmd.replace("gemini-4-neon", "gemini-4-neon-high"), shell=shell)


def test_literal_substitution_is_data():
    assert not hooks._gemini_command_blocked("echo '$(cat msg | t3 thread start --model gemini-4-neon)'")
