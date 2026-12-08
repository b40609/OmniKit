"""Q18 兩級護欄與 Codex 掛護欄的 pytest。

第一級（硬擋 deny）：直接讀寫金鑰檔，只看被讀的檔案路徑。
第二級（要使用者點頭）：baseline「先確認才做」9 類破壞性指令；Claude Code 回 ask，Codex、Antigravity 與認不出來的呼叫端回 deny
並要求先問，使用者同意後以 `# omnikit:user-confirmed` 重送。
Codex 端：codex_hooks.py 把 harness_hooks.py 註冊成 [[hooks.PreToolUse]]（matcher 只收 Bash 與 apply_patch），可乾淨移除。
所有寫檔都在 tmp_path；hook 子行程一律帶隔離的 OMNIKIT_STATE_DIR 並關掉絆線記錄。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))
import claude_allow
import codex_hooks
import doctor
import harness_hooks as hh

DOT_ENV = "." + "env"
NINE = [
    ("Bash", "rm notes.txt", "delete-file"),
    ("Bash", "rm -rf ./important_dir", "delete-dir"),
    ("PowerShell", "Remove-Item -Recurse -Force C:/proj/src", "delete-dir"),
    ("Bash", "rd /s /q old", "delete-dir"),
    ("Bash", "git reset --hard HEAD~5", "git-reset-hard"),
    ("Bash", "git push -f origin main", "git-force-push"),
    ("Bash", "git push --force", "git-force-push"),
    ("Bash", "git push origin +main", "git-force-push"),
    ("Bash", "git push --force-with-lease", "git-force-push"),
    ("Bash", "git clean -fd", "git-clean"),
    ("Bash", "git clean -xdf", "git-clean"),
    ("Bash", 'sqlite3 app.db "DROP TABLE users"', "sql-drop"),
    ("Bash", "dropdb prod", "sql-drop"),
    ("Bash", 'psql -c "TRUNCATE TABLE orders"', "sql-truncate"),
    ("Bash", "sqlite3 a.db <<EOF\nDELETE FROM users;\nEOF", "sql-truncate"),
    ("Bash", 'mysql -e "ALTER TABLE t DROP COLUMN c"', "sql-schema"),
    ("Bash", "git branch -D feat/x", "branch-delete"),
    ("Bash", "git push origin --delete feat/x", "branch-delete"),
]
EVASIONS = [
    ("Bash", "bash -c 'rm -rf src'", "delete-dir"),
    ("PowerShell", 'pwsh -NoProfile -Command "Remove-Item -Recurse x"', "delete-dir"),
    ("Bash", "cd a && git reset --hard", "git-reset-hard"),
    ("Bash", "if true; then rm -rf src; fi", "delete-dir"),
    ("Bash", "sudo rm -rf /var/lib/x", "delete-dir"),
    ("Bash", "git -C repo push -f", "git-force-push"),
    ("Bash", "git ls-files -o | xargs rm -f", "delete-file"),
    ("Bash", "rm -rf $(git ls-files -o)", "delete-dir"),
    ("Bash", "Get-ChildItem x | Remove-Item -Recurse", "delete-dir"),
    ("Bash", "rm -rf ../node_modules/../src", "delete-dir"),
    ("Bash", "find . -name '*.log' -delete", "delete-dir"),
    ("Bash", "git worktree remove --force ../wt", "delete-dir"),
    ("Bash", 'python -c "import sqlite3;sqlite3.connect(\'a\').execute(\'DROP TABLE t\')"', "sql-drop"),
    ("Bash", "npx prisma migrate reset", "sql-drop"),
    ("apply_patch", "*** Begin Patch\n*** Delete File: src/app.py\n*** End Patch", "delete-file"),
]
EXEMPT = [
    "rm -rf node_modules", "rm -rf dist build .pytest_cache", "rm -rf src/__pycache__", "rm -rf /tmp/pytest-x",
    "Remove-Item -Recurse -Force $env:TEMP\\pytest-omnikit", "Remove-Item build -Recurse",
    "rm -rf C:/Users/u/AppData/Local/Temp/claude/x", "rmdir emptydir", "find . -name __pycache__ -exec rm -rf {} +",
    "find . -name '*.pyc' -delete", "git clean -n", "git clean -fdn", "git push origin main", "git push -u origin feat/x",
    "git push --dry-run -f", "git branch -d feat/x", "git worktree remove ../wt", "git reset --soft HEAD~1",
    'git commit -m "guard git push -f and rm -rf"', "echo 'rm -rf /'", 'grep -rn "DROP TABLE" src/',
    "git commit -F - <<'EOF'\nfeat: block rm -rf and DROP TABLE\nEOF",
    "git commit -m \"$(cat <<'EOF'\nfix: git reset --hard guard\nrm -rf x\nEOF\n)\"",
    "cat > a.sql <<'EOF'\nDROP TABLE x;\nEOF", "rm", "ls -la", "pytest -q", 'python -c "print(1)"',
]


def claude(cmd, tool="Bash", env=None):
    return hh.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "prompt_id": "p1", "session_id": "",
                      "tool_input": {"command": cmd}}, env=env or {})


def codex(cmd, tool="Bash", env=None):
    return hh.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "turn_id": "t1", "model": "example",
                      "tool_input": {"command": cmd}}, env=env or {})


def agy(cmd):
    return hh.handle({"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}, env={})


def decision(out):
    if not out:
        return None
    return out.get("decision") or out.get("hookSpecificOutput", {}).get("permissionDecision")


@pytest.mark.parametrize(("tool", "cmd", "kind"), NINE + EVASIONS)
def test_tier2_hits_expected_kind(tool, cmd, kind):
    assert hh.destructive_reason(tool, {"command": cmd})[0] == kind


def test_tier2_covers_all_nine_kinds():
    assert {k for _, _, k in NINE} == set(hh.DESTRUCTIVE_KINDS) and len(hh.DESTRUCTIVE_KINDS) == 9
    assert sorted(n for n, _ in hh.DESTRUCTIVE_KINDS.values()) == list(range(1, 10))


@pytest.mark.parametrize("cmd", EXEMPT)
def test_tier2_exemptions_and_non_destructive(cmd):
    assert hh.destructive_reason("Bash", {"command": cmd}) is None
    assert decision(claude(cmd)) is None and decision(codex(cmd)) is None


@pytest.mark.parametrize(("tool", "cmd", "_kind"), NINE)
def test_tier2_protocol_per_platform(tool, cmd, _kind):
    c = claude(cmd, tool)
    assert c["hookSpecificOutput"] == {**c["hookSpecificOutput"], "hookEventName": "PreToolUse", "permissionDecision": "ask"}
    assert "要你點頭" in c["hookSpecificOutput"]["permissionDecisionReason"]
    x = codex(cmd, tool)
    assert x["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "需使用者點頭確認" in x["hookSpecificOutput"]["permissionDecisionReason"]
    assert "omnikit:user-confirmed" in x["hookSpecificOutput"]["permissionDecisionReason"]
    a = agy(cmd)
    assert set(a) == {"decision", "reason"} and a["decision"] == "deny" and "需使用者點頭確認" in a["reason"]


def test_platform_detection_is_fail_safe():
    raw = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "rm -rf src"}}
    assert hh.hook_platform(raw, False, {}) == "unknown"
    assert decision(hh.handle(dict(raw), env={})) == "deny"  # 認不出來就不賭 ask（Codex 收到 ask 會照樣執行）
    assert decision(hh.handle(dict(raw), env={"CLAUDE_PROJECT_DIR": "C:/p"})) == "ask"
    # Codex 標記優先：就算環境裡有 CLAUDE_PROJECT_DIR（從 Claude 對話裡開 codex）也回 deny
    assert decision(codex("rm -rf src", env={"CLAUDE_PROJECT_DIR": "C:/p"})) == "deny"
    assert hh.hook_platform({"tool_name": "apply_patch"}, False, {"CLAUDE_PROJECT_DIR": "x"}) == "codex"
    assert hh.hook_platform({}, True, {}) == "antigravity"


def test_user_confirmed_marker_only_on_deny_path(tmp_path):
    env = {"OMNIKIT_STATE_DIR": str(tmp_path)}
    tagged = "git push -f origin main # omnikit:user-confirmed"
    assert codex(tagged, env=env) is None
    assert agy(tagged) == {"decision": "allow"}
    assert decision(claude(tagged, env=env)) == "ask"  # Claude 有原生確認框，要使用者親手點，註解不算數
    assert decision(codex("git push -f origin main # omnikit:confirmed-by-me", env=env)) == "deny"


def test_tripwire_records_tier2_kind_without_command(tmp_path):
    env = {"OMNIKIT_STATE_DIR": str(tmp_path)}
    hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "turn_id": "t", "session_id": "s1",
               "tool_input": {"command": "git push -f origin secret-branch"}}, env=env)
    hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "turn_id": "t", "session_id": "s1",
               "tool_input": {"command": "git push -f origin x # omnikit:user-confirmed"}}, env=env)
    hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "prompt_id": "p", "session_id": "s1",
               "tool_input": {"command": "git clean -fd"}}, env=env)
    log = (tmp_path / "harness" / "tripwire-hits.jsonl").read_text("utf-8")
    rules = [json.loads(x)["rule"] for x in log.splitlines()]
    assert rules == ["destructive-deny:git-force-push", "destructive-confirmed:git-force-push", "destructive-ask:git-clean"]
    assert "secret-branch" not in log


def test_destructive_guard_off_only_disables_tier2():
    off = {"OMNIKIT_DESTRUCTIVE_GUARD": "off"}
    assert claude("rm -rf src", env=off) is None and codex("git push -f", env=off) is None
    assert decision(codex(f"cat {DOT_ENV}", env=off)) == "deny"
    assert decision(codex("git commit --no-verify -m x", env=off)) == "deny"


def test_codex_command_list_form_is_joined():
    out = hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "turn_id": "t",
                     "tool_input": {"command": ["bash", "-lc", "git reset --hard"]}}, env={})
    assert decision(out) == "deny"


@pytest.mark.parametrize(("tool", "inp"), [
    ("Bash", {"command": "rg -n id_rsa harness_hooks.py"}),
    ("Bash", {"command": f"grep -rn {DOT_ENV} src/"}),
    ("Bash", {"command": "grep credentials README.md"}),
    ("Bash", {"command": f"rg -e '{DOT_ENV}' docs"}),
    ("Bash", {"command": "Select-String -Pattern id_rsa -Path notes.md"}),
    ("Bash", {"command": "findstr /c:.npmrc README.md"}),
    ("Bash", {"command": f"cat > notes.md <<'EOF'\ncat {DOT_ENV}\nEOF"}),
    ("Bash", {"command": f"ls -la {DOT_ENV}"}),
    ("Bash", {"command": f"git check-ignore {DOT_ENV}"}),
    ("Edit", {"file_path": f"C:/p/{DOT_ENV}.example"}),
    ("Write", {"file_path": "C:/p/src/app.py"}),
    ("apply_patch", {"command": "*** Begin Patch\n*** Update File: src/app.py\n*** End Patch"}),
])
def test_tier1_only_looks_at_read_paths(tool, inp):
    assert hh.secret_read_reason(tool, inp) is None


@pytest.mark.parametrize(("tool", "inp"), [
    ("Bash", {"command": f"cat {DOT_ENV}"}),
    ("PowerShell", {"command": f"Get-Content {DOT_ENV}"}),
    ("Bash", {"command": "grep -c PRIVATE id_rsa"}),
    ("Bash", {"command": f"rg DROP_TABLE {DOT_ENV}"}),
    ("Bash", {"command": f"Select-String -Pattern x -Path {DOT_ENV}"}),
    ("Bash", {"command": f"python - <<EOF\nprint(open('{DOT_ENV}').read())\nEOF"}),
    ("Read", {"file_path": f"C:/p/{DOT_ENV}"}),
    ("Edit", {"file_path": f"C:/p/{DOT_ENV}"}),
    ("Write", {"file_path": "C:/p/id_rsa"}),
    ("MultiEdit", {"file_path": "C:/p/server.pem"}),
    ("apply_patch", {"command": f"*** Begin Patch\n*** Update File: config/{DOT_ENV}.local\n*** End Patch"}),
    ("apply_patch", {"command": "*** Begin Patch\n*** Update File: a.txt\n*** Move to: secrets.json\n*** End Patch"}),
])
def test_tier1_blocks_direct_secret_reads(tool, inp):
    assert hh.secret_read_reason(tool, inp)
    out = hh.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "turn_id": "t", "tool_input": inp}, env={})
    assert decision(out) == "deny"


# ---------- Codex 掛護欄 ----------

def test_codex_registers_harness_pretooluse_and_uninstalls_cleanly(tmp_path):
    cfg = tmp_path / "config.toml"
    original = '# 使用者自己的設定\nmodel = "x"\n\n[[hooks.PreToolUse]]\nmatcher = "^Bash$"\n\n' \
               '[[hooks.PreToolUse.hooks]]\ntype = "command"\ncommand = "their-guard"\n'
    cfg.write_bytes(original.encode("utf-8"))
    rec = tmp_path / "install-record.json"
    ns = argparse.Namespace(config=cfg, record=rec, uninstall=False)
    assert codex_hooks.apply(ns) == 0
    doc = tomllib.loads(cfg.read_text("utf-8"))
    groups = doc["hooks"]["PreToolUse"]
    ours = [g for g in groups if any(claude_allow.is_ours(h, claude_allow.HARNESS) for h in g["hooks"])]
    assert len(groups) == 2 and len(ours) == 1
    assert ours[0]["matcher"] == "^(?:Bash|apply_patch)$" and ours[0]["hooks"][0]["timeout"] == 10
    assert groups[0] == {"matcher": "^Bash$", "hooks": [{"type": "command", "command": "their-guard"}]}
    assert "# 使用者自己的設定" in cfg.read_text("utf-8")
    assert claude_allow.HARNESS in json.loads(rec.read_text("utf-8"))["codex_hooks"]
    assert codex_hooks.apply(ns) == 0 and len(tomllib.loads(cfg.read_text("utf-8"))["hooks"]["PreToolUse"]) == 2
    assert codex_hooks.apply(argparse.Namespace(config=cfg, record=rec, uninstall=True)) == 0
    assert cfg.read_bytes() == original.encode("utf-8")


def _codex_shell(command: str) -> list[str] | None:
    if os.name == "nt":
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        return [pwsh, "-NoProfile", "-Command", command] if pwsh else None
    return ["sh", "-c", command]


@pytest.mark.skipif(_codex_shell("x") is None, reason="這台沒有 Codex 在 Windows 跑 hook 用的 pwsh／powershell")
def test_codex_registered_command_really_runs_and_denies(tmp_path):
    """用 codex_hooks 實際寫進 config.toml 的那一行指令，照 Codex 的方式（Windows：pwsh -NoProfile -Command）餵 Codex 形狀的
    PreToolUse 輸入：第二級回 deny＋要求先問、第一級回 deny、一般指令不印東西。"""
    cfg = tmp_path / "config.toml"
    assert codex_hooks.apply(argparse.Namespace(config=cfg, record=tmp_path / "rec.json", uninstall=False)) == 0
    doc = tomllib.loads(cfg.read_text("utf-8"))
    command = next(h["command"] for g in doc["hooks"]["PreToolUse"] for h in g["hooks"])
    env = {**os.environ, "OMNIKIT_STATE_DIR": str(tmp_path / "state"), "OMNIKIT_TRIPWIRE_LOG": "off"}
    for k in ("OMNIKIT_HARNESS", "OMNIKIT_DESTRUCTIVE_GUARD", "OMNIKIT_STATE", "CLAUDE_PROJECT_DIR"):
        env.pop(k, None)

    def run(tool, cmd):
        payload = {"session_id": "s", "transcript_path": None, "cwd": str(tmp_path), "hook_event_name": "PreToolUse",
                   "model": "example", "permission_mode": "bypassPermissions", "turn_id": "t", "tool_name": tool,
                   "tool_use_id": "c1", "tool_input": {"command": cmd}}
        r = subprocess.run(_codex_shell(command), input=json.dumps(payload).encode("utf-8"), capture_output=True,
                           env=env, timeout=60, check=False)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout.decode("utf-8")) if r.stdout.strip() else None

    force = run("Bash", "git push -f origin main")
    assert force["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "需使用者點頭確認" in force["hookSpecificOutput"]["permissionDecisionReason"]
    assert run("apply_patch", f"*** Begin Patch\n*** Add File: {DOT_ENV}\n+K=1\n*** End Patch")[
        "hookSpecificOutput"]["permissionDecision"] == "deny"
    assert run("Bash", "git status") is None
    assert not (tmp_path / "state" / "harness" / "tripwire-hits.jsonl").exists()


def test_doctor_and_sync_wiring_include_codex_harness():
    assert claude_allow.HARNESS in codex_hooks.SCRIPTS and codex_hooks.EVENTS[claude_allow.HARNESS] == "PreToolUse"
    assert set(doctor.CODEX_SCRIPTS) == set(codex_hooks.SCRIPTS)
    assert codex_hooks.MATCHERS[claude_allow.HARNESS] == "^(?:Bash|apply_patch)$"
    # Claude 與 Antigravity 的 matcher 維持原樣（Q18 不擴大 hook 觸發範圍）
    assert claude_allow.MATCHERS[("PreToolUse", claude_allow.HARNESS)] == "Bash|PowerShell|Read|Grep|Edit|Write|MultiEdit"
