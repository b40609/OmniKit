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
import re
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
    "rm -rf node_modules", "rm -rf .pytest_cache .ruff_cache .next", "rm -rf src/__pycache__", "rm -rf /tmp/pytest-x",
    "Remove-Item -Recurse -Force $env:TEMP\\pytest-omnikit", "Remove-Item .next -Recurse",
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


# ---------- R1 跨家審查修復（D1–D6 與非阻擋項）的回歸測試 ----------
# 每一組都同時放「必須擋」與「不能誤擋」：只測會擋的那一半，把所有參數都當檔案的假修法也會過（R1 D2 修補時實際踩到）。

R1_TIER1_HITS = [
    # D1：未加引號的 heredoc 內文會執行 $(…)／`…`；字串、註解裡的 <<EOF 不是 heredoc
    ("Bash", f"cat <<EOF\n$(cat {DOT_ENV})\nEOF"),
    ("Bash", f"cat <<EOF\n`cat {DOT_ENV}`\nEOF"),
    ("Bash", f'EOF() {{ :; }}; echo "; cat <<EOF"\ncat {DOT_ENV}\nEOF'),
    ("Bash", f"echo 'x <<EOF'\ncat {DOT_ENV}\nEOF"),
    ("Bash", f"# cat <<'EOF'\ncat {DOT_ENV}\nEOF"),
    ("Bash", f"cat <<'EOF' | sh\ncat {DOT_ENV}\nEOF"),
    # D2：PowerShell 參數不分大小寫、可縮寫、逗號陣列與冒號寫法
    ("PowerShell", f"Select-String -PATH {DOT_ENV} -PATTERN KEY"),
    ("PowerShell", f"Select-String -Path a.txt, {DOT_ENV} -Pattern KEY"),
    ("PowerShell", f"Select-String -Path a.txt ,{DOT_ENV} -Pattern KEY"),
    ("PowerShell", f"Select-String -Path:a.txt,{DOT_ENV} -Pattern KEY"),
    ("PowerShell", f"Select-String -lit {DOT_ENV} -patt KEY"),
    ("PowerShell", f"sls KEY a.txt, {DOT_ENV}"),
    ("PowerShell", f"Select-String -Pattern KEY -Include {DOT_ENV} -Path *"),
    # D2：GNU 合併短旗標與黏著值
    ("Bash", f"grep -nf {DOT_ENV} README.md"),
    ("Bash", f"grep -f{DOT_ENV} README.md"),
    ("Bash", f"grep -nf{DOT_ENV} README.md"),
    ("Bash", f"rg -e KEY --file={DOT_ENV} src"),
    ("Bash", f"grep -e KEY -f {DOT_ENV} README.md"),
    # D2：Windows 反斜線路徑（Codex／Antigravity 在 Windows 上工具名也是 Bash）
    ("Bash", r"rg KEY C:\Users\u\.ssh\id_rsa"),
    ("Bash", r"rg KEY C:\Users\u\.codex\auth.json"),
    ("Bash", r"findstr KEY .\.npmrc"),
    ("Bash", r'rg KEY "C:\Users\u\.ssh\id_rsa"'),
    ("Bash", r"Select-String -Pattern x -Path C:\Users\u\Desktop\passwords.txt"),
    # D2：-g／--glob／--iglob／--include 檔名樣式
    ("Bash", f"rg -g {DOT_ENV} KEY"),
    ("Bash", f"rg --glob={DOT_ENV} ."),
    ("Bash", f"rg --glob {DOT_ENV} KEY"),
    ("Bash", "rg --iglob '*.env' KEY"),
    ("Bash", f"grep -r --include={DOT_ENV} KEY ."),
    ("Bash", f"grep -r --include {DOT_ENV} KEY ."),
    # findstr 從檔案讀樣式或檔名清單也是讀檔
    ("Bash", f"findstr /g:{DOT_ENV} README.md"),
    ("Bash", r"findstr /s /i KEY C:\proj\.env"),
]
R1_TIER1_PASS = [
    # 搜尋樣式只是關鍵字（大小寫、縮寫、合併旗標、不認得但常見的長旗標都一樣）
    ("PowerShell", f"Select-String -PATTERN {DOT_ENV} -PATH notes.md"),
    ("PowerShell", f"sls {DOT_ENV} notes.md"),
    ("PowerShell", "Select-String -Patt id_rsa -Path notes.md, README.md"),
    ("PowerShell", "Select-String id_rsa, credentials notes.md"),
    ("PowerShell", "Select-String -Pattern id_rsa, credentials -Path notes.md"),
    ("Bash", f"rg -A3 {DOT_ENV} src"),
    ("Bash", f"rg -nA3 {DOT_ENV} src"),
    ("Bash", "rg --hidden id_rsa src"),
    ("Bash", "grep -nE 'id_rsa|credentials' src"),
    ("Bash", f"rg -g '*.py' {DOT_ENV} src"),
    ("Bash", f"grep -nr --include='*.md' {DOT_ENV} docs"),
    ("Bash", f"rg -e {DOT_ENV} src"),
    ("Bash", f"findstr {DOT_ENV} README.md"),
    ("Bash", r"rg -n id_rsa C:\proj\src"),
    # 分隔字加引號、交給 cat／tee 寫檔或寫提交訊息的 heredoc 內文只是資料
    ("Bash", f"cat > notes.md <<'EOF'\ncat {DOT_ENV}\nEOF"),
    ("Bash", f'git commit -m "$(cat <<\'EOF\'\ndocs: never cat {DOT_ENV}\nEOF\n)"'),
    ("Bash", f"tee notes.md <<\\EOF\ncat {DOT_ENV}\nEOF"),
    ("Bash", f'MSG="$(cat <<"EOF"\ncat {DOT_ENV}\nEOF\n)"'),
]


@pytest.mark.parametrize(("tool", "cmd"), R1_TIER1_HITS)
def test_r1_tier1_search_and_heredoc_bypasses_blocked(tool, cmd):
    assert hh.secret_read_reason(tool, {"command": cmd})
    assert decision(codex(cmd, tool)) == "deny"


@pytest.mark.parametrize(("tool", "cmd"), R1_TIER1_PASS)
def test_r1_tier1_patterns_and_data_heredocs_still_pass(tool, cmd):
    assert hh.secret_read_reason(tool, {"command": cmd}) is None


R1_TIER2_HITS = [
    # D1：未加引號的 heredoc、續行到下一行的 pipe、交給 shell／eval／<() 或在群組裡被 pipe 出去的 heredoc 都會執行
    ("Bash", "cat <<EOF\n$(rm -rf src)\nEOF", "delete-dir"),
    ("Bash", "cat <<EOF \\\n| sqlite3 a.db\nDROP TABLE users;\nEOF", "sql-drop"),
    ("Bash", "cat <<'EOF' | sh\nrm -rf src\nEOF", "delete-dir"),
    ("Bash", "cat <<'EOF' |\nrm -rf src\nEOF\nsh", "delete-dir"),
    ("Bash", "bash <(cat <<'EOF'\nrm -rf src\nEOF\n)", "delete-dir"),
    ("Bash", "cat <<'EOF' > >(sh)\nrm -rf src\nEOF", "delete-dir"),
    ("Bash", "eval \"$(cat <<'EOF'\nrm -rf src\nEOF\n)\"", "delete-dir"),
    ("Bash", "$(cat <<'EOF'\nrm -rf src\nEOF\n)", "delete-dir"),
    ("Bash", "{ cat <<'EOF'\nrm -rf src\nEOF\n} | sh", "delete-dir"),
    ("Bash", "while true; do\ncat <<'EOF'\nrm -rf src\nEOF\ndone | sh", "delete-dir"),
    ("Bash", "sqlite3 a.db <<'SQL'\nDROP TABLE users;\nSQL", "sql-drop"),
    # D3：cmd.exe 連寫開關、PowerShell 冒號多目標／縮寫／顯式 switch、find 否定與 OR、ForEach-Object 區塊
    ("Bash", "rd /s/q important_dir", "delete-dir"),
    ("Bash", "rmdir /s/q important_dir", "delete-dir"),
    ("Bash", "RD /S/Q important_dir", "delete-dir"),
    ("Bash", "cmd /c rd /s/q important_dir", "delete-dir"),
    ("Bash", "del /f/s/q src", "delete-dir"),
    ("PowerShell", "Remove-Item -Recurse -Force -Path:/tmp/x,src", "delete-dir"),
    ("PowerShell", r"Remove-Item -Recurse -Force -Path:$env:TEMP\x,C:\important", "delete-dir"),
    ("PowerShell", "Remove-Item -Recurse -Force -Path /tmp/x, src", "delete-dir"),
    ("PowerShell", "Remove-Item -Recurse -Force -Pa:src", "delete-dir"),
    ("PowerShell", "Remove-Item -Recurse -Force -Lit:src", "delete-dir"),
    ("PowerShell", "Remove-Item -Recurse -Force -LiteralPath:src", "delete-dir"),
    ("PowerShell", "rd -Recurse:$true src", "delete-dir"),
    ("Bash", "find . ! -name '*.pyc' -delete", "delete-dir"),
    ("Bash", "find . -not -name __pycache__ -delete", "delete-dir"),
    ("Bash", "find . -name '*.pyc' -o -type f -delete", "delete-dir"),
    ("Bash", "find src -delete -name '*.pyc'", "delete-dir"),
    ("Bash", "find . -name __pycache__ -exec rm -rf {} src +", "delete-dir"),
    ("PowerShell", "Get-ChildItem src | ForEach-Object { Remove-Item $_.FullName -Recurse -Force }", "delete-dir"),
    ("PowerShell", "dir src | % { rm $_.FullName -r -fo }", "delete-dir"),
    ("PowerShell", "Get-ChildItem src | ForEach-Object { Remove-Item $_.FullName -Recurse; Write-Host done }", "delete-dir"),
    ("PowerShell", "Get-ChildItem | Where-Object { Remove-Item $_ -Recurse; $true }", "delete-dir"),
    ("Bash", 'eval "rm -rf src"', "delete-dir"),
    ("PowerShell", "iex 'Remove-Item -Recurse src'", "delete-dir"),
    # D4：直譯器從 heredoc／stdin 讀程式、超過 3 個前置旗標、合併旗標與 python -m sqlite3
    ("Bash", "python - <<'EOF'\nimport sqlite3\nsqlite3.connect('a.db').execute('DROP TABLE users')\nEOF", "sql-drop"),
    ("Bash", "node <<'EOF'\ndb.exec('TRUNCATE TABLE orders')\nEOF", "sql-truncate"),
    ("Bash", "python -u -B -W ignore -c \"import sqlite3; sqlite3.connect('a.db').execute('DROP TABLE users')\"",
     "sql-drop"),
    ("Bash", "python -uc \"import sqlite3; sqlite3.connect('a.db').execute('ALTER TABLE t ADD c')\"", "sql-schema"),
    ("Bash", "uv run python - <<'EOF'\nimport sqlite3\nsqlite3.connect('a.db').execute('DROP TABLE users')\nEOF", "sql-drop"),
    ("Bash", 'python -m sqlite3 a.db "DROP TABLE users"', "sql-drop"),
    ("Bash", "echo 'DROP TABLE users' | python -", "sql-drop"),
    # 觀察 #2：dist／build 可能放手寫腳本，不再當可重建產物
    ("Bash", "rm -rf build", "delete-dir"),
    ("Bash", "rm -rf dist", "delete-dir"),
    ("PowerShell", "Remove-Item build -Recurse", "delete-dir"),
]
R1_TIER2_PASS = [
    ("Bash", "rd /s/q node_modules"),
    ("PowerShell", "Remove-Item -Recurse -Force -Path:/tmp/x,/tmp/y"),
    ("Bash", "rmdir /q emptydir"),
    ("Bash", r"find . -name __pycache__ -exec rm -rf {} \;"),
    ("Bash", "find . -name '*.pyc' -type f -delete"),
    ("PowerShell", "Get-ChildItem src | ForEach-Object { Write-Host $_.FullName }"),
    # 觀察 #5：SQL 只在有資料庫用戶端或內嵌程式直譯器的那段敘述裡比對
    ("Bash", 'python -c "print(1)" && git commit -m "docs: DROP TABLE guard"'),
    ("Bash", 'sqlite3 a.db .tables; git commit -m "docs: TRUNCATE TABLE note"'),
    ("Bash", 'python -c "print(1)"\ngit commit -m "docs: ALTER TABLE guard"'),
    ("Bash", 'python app.py "DROP TABLE x"'),
    # 寫提交訊息、PR 內文的 heredoc 內文只是資料
    ("Bash", "gh pr create --body \"$(cat <<'EOF'\nrm -rf build is now guarded\nEOF\n)\""),
    ("Bash", "cat > notes.md <<'EOF'\nrm -rf src\nDROP TABLE x;\nEOF"),
]


@pytest.mark.parametrize(("tool", "cmd", "kind"), R1_TIER2_HITS)
def test_r1_tier2_bypasses_now_hit(tool, cmd, kind):
    assert hh.destructive_reason(tool, {"command": cmd})[0] == kind


@pytest.mark.parametrize(("tool", "cmd"), R1_TIER2_PASS)
def test_r1_tier2_exemptions_and_cross_segment_sql_pass(tool, cmd):
    assert hh.destructive_reason(tool, {"command": cmd}) is None


@pytest.mark.parametrize("cmd", [
    'git commit -m "doc # omnikit:user-confirmed" && rm -rf src',
    "echo '# omnikit:user-confirmed' && rm -rf src",
    "rm -rf src # omnikit:user-confirmed\necho done",
    "rm -rf src; cat <<'EOF'\n# omnikit:user-confirmed\nEOF",
    "rm -rf src; cat <<'EOF'\nx\n# omnikit:user-confirmed",
    "rm -rf src $(: # omnikit:user-confirmed\n)",
    "rm -rf src # omnikit:confirmed-by-me",
])
def test_r1_user_confirmed_only_trailing_unquoted_comment(cmd):
    assert decision(codex(cmd)) == "deny"


@pytest.mark.parametrize(("tool", "cmd"), [
    ("Bash", "rm -rf src # omnikit:user-confirmed"),
    ("Bash", "git push -f origin main  #omnikit:user-confirmed  "),
    ("Bash", "sqlite3 a.db <<'SQL'\nDROP TABLE x;\nSQL\n# omnikit:user-confirmed"),
    ("PowerShell", "Remove-Item src -Recurse # omnikit:user-confirmed"),
])
def test_r1_user_confirmed_trailing_comment_still_works(tool, cmd, tmp_path):
    env = {"OMNIKIT_STATE_DIR": str(tmp_path)}
    assert codex(cmd, tool, env=env) is None
    assert decision(claude(cmd, tool, env=env)) == "ask"  # Claude 一律原生確認框


def test_r1_user_confirmed_never_applies_to_apply_patch(tmp_path):
    patch = "*** Begin Patch\n*** Update File: notes.md\n@@\n+    # omnikit:user-confirmed\n*** Delete File: src/app.py\n*** End Patch"
    assert decision(codex(patch, "apply_patch", env={"OMNIKIT_STATE_DIR": str(tmp_path)})) == "deny"
    assert not hh.user_confirmed("apply_patch", {"command": patch + "\n# omnikit:user-confirmed"})


def test_r1_codex_env_signals_and_pretool_recovery_alignment(monkeypatch, tmp_path):
    raw = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "rm -rf src"}}
    assert hh.hook_platform(raw, False, {"CODEX_THREAD_ID": "t"}) == "codex"
    assert hh.hook_platform(raw, False, {"CODEX_SANDBOX": "seatbelt", "CLAUDE_PROJECT_DIR": "x"}) == "codex"
    assert decision(hh.handle(dict(raw), env={"CODEX_THREAD_ID": "t", "CLAUDE_PROJECT_DIR": "x"})) == "deny"
    # anti_rot 的讀前復原注入跟第二級用同一套 Codex 判定：Codex 的 PreToolUse 不能收 additionalContext
    import anti_rot
    monkeypatch.setattr(anti_rot, "probe_pretool_recovery", lambda raw, env=None: "RECOVERY")
    env = {"OMNIKIT_STATE_DIR": str(tmp_path), "OMNIKIT_TRIPWIRE_LOG": "off"}
    base = {"hook_event_name": "PreToolUse", "tool_name": "Read", "transcript_path": str(tmp_path / "t.jsonl"),
            "tool_input": {"file_path": str(tmp_path / "README.md")}}
    assert hh.handle({**base, "turn_id": "t1", "model": "example"}, env=env) is None
    assert hh.handle(dict(base), env={**env, "CODEX_THREAD_ID": "t"}) is None
    out = hh.handle(dict(base), env=env)
    assert out["hookSpecificOutput"]["additionalContext"] == "RECOVERY"


def test_r1_codex_remove_with_trust_state_between_matcher_and_hooks(tmp_path):
    cmd_h = '& "C:/uv.exe" run --quiet --script "C:/OmniKit/engine/scripts/harness_hooks.py"'
    base = 'model = "x"\n'
    trust = '[hooks.state."k"]\ntrusted_hash = "sha256:1"\n'
    matcher = 'matcher = "^(?:Bash|apply_patch)$"\n'
    wedged = codex_hooks.add(base, cmd_h, claude_allow.HARNESS).replace(matcher, matcher + "\n" + trust)
    out = codex_hooks.remove(wedged, claude_allow.HARNESS)
    assert tomllib.loads(out) == tomllib.loads(base + "\n" + trust)
    assert "matcher" not in out and "harness_hooks.py" not in out
    # --uninstall 走同一條路：設定檔照樣還原成「原設定＋信任紀錄」
    cfg, rec = tmp_path / "config.toml", tmp_path / "rec.json"
    cfg.write_bytes(base.encode("utf-8"))
    assert codex_hooks.apply(argparse.Namespace(config=cfg, record=rec, uninstall=False)) == 0
    text = cfg.read_text("utf-8")
    cfg.write_bytes(text.replace(matcher, matcher + "\n" + trust).encode("utf-8"))
    assert codex_hooks.apply(argparse.Namespace(config=cfg, record=rec, uninstall=True)) == 0
    assert tomllib.loads(cfg.read_text("utf-8")) == tomllib.loads(base + "\n" + trust)


# ---------- R2 跨家審查修復（R2-D1–D5 與非阻擋觀察 #2、#3）的回歸測試 ----------
# 一樣每組都同時放「必須擋」與「不能誤擋」；shell 不明（Codex 在 Windows 用 pwsh 跑、工具名卻是 Bash）時 bash 與 PowerShell 兩種讀法都要看。
BS = "\\"

R2_D1_BOTH_TIERS = [
    # heredoc 分隔字含引號或反斜線、外層 heredoc 未讀內文就進 $(sh <<B …)、反引號裡的 <<、PowerShell 區塊註解：
    # 各自都只是讓「哪一段是資料」判讀錯位，cat .env 與 rm -rf src 在其中一種 shell 下真的會跑
    ("Bash", f'AB() {{ :; }}\ncat <<\'A"B\'\nA"B\ncat {DOT_ENV}\nrm -rf src\nAB'),
    ("Bash", f'AB() {{ :; }}\ncat <<"A\'B"\nA\'B\ncat {DOT_ENV}\nrm -rf src\nAB'),
    ("Bash", f"AB() {{ :; }}\ncat <<'A{BS}B'\nA{BS}B\ncat {DOT_ENV}\nrm -rf src\nAB"),
    ("Bash", f"A() {{ :; }}; B() {{ :; }}\ncat <<'A' >/dev/null $(sh <<'B'\ncat {DOT_ENV} >&2\nrm -rf src\nB\nA\nB\n)\nA"),
    ("Bash", f'EOF() {{ :; }}\necho "`echo {BS}" ; cat <<\'EOF\' {BS}"`"\ncat {DOT_ENV}\nrm -rf src\nEOF'),
    ("Bash", f"function EOF {{}}\n<#\ncat <<'EOF'\n#>\nGet-Content {DOT_ENV}\nRemove-Item -Recurse -Force src\nEOF"),
    # 審查後自查：引號外的 \' \" 與 ${…}／$[…] 裡的 << 不能把後面的指令藏進「字串」或「heredoc」
    ("Bash", f"echo {BS}' ; cat {DOT_ENV} ; rm -rf src ; echo {BS}'"),
    ("Bash", f'echo {BS}" ; cat {DOT_ENV} ; rm -rf src ; echo {BS}"'),
    ("Bash", f"echo $'{BS}'' ; cat {DOT_ENV} ; rm -rf src"),
    ("Bash", f"cat ${{x:- <<'EOF'}}\ncat {DOT_ENV}\nrm -rf src\nEOF"),
    ("Bash", f"cat $[1 <<'X'] >/dev/null\ncat {DOT_ENV}\nrm -rf src\nX"),
    # 結束行要逐字相同：EOF\r 不是 EOF，後面那個 EOF 之後的指令真的會跑
    ("Bash", f"cat <<'EOF'\nEOF\r\n'\nEOF\ncat {DOT_ENV}\nrm -rf src\n'"),
]


def _codex_host(monkeypatch, os_name):
    """只在 hook_shell 判定的那一刻把 os.name 換成指定平台：Linux CI 也驗得到 Windows 上 Codex（pwsh -Command、
    工具名卻是 Bash，shell 不明兩種規則都看）的路徑，Windows 上也驗得到 posix 路徑。不整段換 os.name，免得
    handle() 裡的 pathlib 跟著變成另一個平台的路徑。Antigravity 的 shell 也由 hook_shell 看主機決定，一樣適用。"""
    real = hh.hook_shell

    def hook_shell(tool, platform):
        with monkeypatch.context() as m:
            m.setattr(hh.os, "name", os_name)
            return real(tool, platform)

    monkeypatch.setattr(hh, "hook_shell", hook_shell)


@pytest.mark.parametrize(("tool", "cmd"), R2_D1_BOTH_TIERS)
def test_r2_d1_heredoc_and_quote_desync_hits_both_tiers(tool, cmd, monkeypatch):
    assert hh.secret_read_reason(tool, {"command": cmd})
    assert hh.destructive_reason(tool, {"command": cmd})
    _codex_host(monkeypatch, "nt")
    assert decision(codex(cmd, tool)) == "deny"


@pytest.mark.parametrize(("tool", "cmd"), R2_D1_BOTH_TIERS)
def test_r2_d1_desync_on_posix_codex_host(tool, cmd, monkeypatch):
    # posix 上 Codex 的 Bash 交給 bash／zsh：bash 讀法下真的會跑的錯位照擋。<# … #> 那一案只有 PowerShell 會跑
    # Get-Content／Remove-Item，bash 讀起來是 heredoc 內文，所以 Bash 工具放行（不誤擋合法 bash），PowerShell 工具照擋。
    _codex_host(monkeypatch, "posix")
    assert hh.hook_shell(tool, "codex") == "sh"
    if "<#" in cmd:
        assert decision(codex(cmd, tool)) is None
        assert decision(codex(cmd, "PowerShell")) == "deny"
    else:
        assert decision(codex(cmd, tool)) == "deny"


@pytest.mark.parametrize(("tool", "cmd"), [
    ("PowerShell", f"Get-Content ‘{DOT_ENV}’"),
    ("PowerShell", f"Get-Content “{DOT_ENV}”"),
    ("Bash", f'Select-String KEY "C:{BS}x{BS}" ; gc {DOT_ENV}'),
    ("PowerShell", f'Select-String KEY "C:{BS}x{BS}" ; gc {DOT_ENV}'),
])
def test_r2_d1_powershell_quoting_rules_tier1(tool, cmd):
    # PowerShell 把彎引號當引號、反斜線不是跳脫字元；bash 規則會把 \" 當跳脫而看漏後面的 gc .env
    assert hh.secret_read_reason(tool, {"command": cmd})


@pytest.mark.parametrize(("tool", "cmd"), [
    ("PowerShell", "Remove-Item –Recurse src"),
    ("PowerShell", f'Remove-Item "$env:TEMP{BS}x{BS}" ; Remove-Item -Recurse src'),
    ("Bash", f'Remove-Item "$env:TEMP{BS}x{BS}" ; Remove-Item -Recurse src'),
    ("Bash", "rm -rf /tmp/x';rm -rf src;'"),
])
def test_r2_d1_powershell_quoting_rules_tier2(tool, cmd):
    assert hh.destructive_reason(tool, {"command": cmd})


def test_r2_d1_secret_path_strips_smart_quotes():
    # PowerShell 把彎引號當引號：‘.env’、“id_rsa” 讀的就是 .env、id_rsa
    assert hh.is_secret_path(f"‘{DOT_ENV}’") and hh.is_secret_path(f"“{DOT_ENV}”", require_path_shape=True)
    assert hh.is_secret_path("„C:/Users/u/.ssh/id_rsa“", require_path_shape=True)
    assert not hh.is_secret_path("‘README.md’")


def test_r2_d1_user_confirmed_windows_trailing_backslash():
    cmd = r'Remove-Item -Recurse -Force "C:\Users\u\old\" # omnikit:user-confirmed'
    assert hh.user_confirmed("Bash", {"command": cmd})
    assert hh.user_confirmed("PowerShell", {"command": cmd})
    # 確定是 bash 跑時 \" 是跳脫、整串還在字串裡，不是尾端註解
    assert not hh.user_confirmed("Bash", {"command": cmd}, shell="sh")
    # PowerShell 會整段 ParserError 的指令只可能交給 bash 跑：heredoc 內文裡的標記照 bash 規則不算
    assert not hh.user_confirmed("Bash", {"command": "rm -rf src; cat <<'EOF'\nx\n# omnikit:user-confirmed"})


R2_D2_TIER1_HITS = [
    # grep 的 --color／--colour 不吃下一個參數、rg --sort-files 是開關：KEY 是樣式、.env 是被讀的檔
    ("Bash", f"grep --color KEY {DOT_ENV}"),
    ("Bash", f"grep --colour KEY {DOT_ENV}"),
    ("Bash", f"rg --sort-files KEY {DOT_ENV}"),
    ("Bash", f"rg --color never KEY {DOT_ENV}"),
    # findstr 開關可連寫：/i/c:KEY 的 KEY 才是樣式，/i/f:.env 是從 .env 讀檔名清單
    ("Bash", f"findstr /i/c:KEY {DOT_ENV}"),
    ("Bash", f"findstr /ic:KEY {DOT_ENV}"),
    ("Bash", f"findstr /i/f:{DOT_ENV} KEY"),
    # Select-String 的 -vb／-db 是 Verbose／Debug 開關、-- 之後全是位置參數、@( … ) 讓位置算不準
    ("PowerShell", f"Select-String -vb KEY {DOT_ENV}"),
    ("PowerShell", f"Select-String -db KEY {DOT_ENV}"),
    ("PowerShell", f"Select-String -- KEY {DOT_ENV}"),
    ("PowerShell", f"Select-String -Path @( '{DOT_ENV}' ) KEY"),
    ("PowerShell", f"Select-String -Path ('{DOT_ENV}') KEY"),
]
R2_D2_TIER1_PASS = [
    ("Bash", f"grep --color {DOT_ENV} README.md"),
    ("Bash", f"grep --colour=always {DOT_ENV} README.md"),
    ("Bash", f"rg --sort-files {DOT_ENV} src"),
    ("Bash", f"rg --color never {DOT_ENV} src"),
    ("Bash", f"findstr /i/c:{DOT_ENV} README.md"),
    ("PowerShell", f"Select-String -vb {DOT_ENV} README.md"),
    ("PowerShell", f"Select-String -- {DOT_ENV} README.md"),
]


@pytest.mark.parametrize(("tool", "cmd"), R2_D2_TIER1_HITS)
def test_r2_d2_search_flag_semantics_hit(tool, cmd):
    assert hh.secret_read_reason(tool, {"command": cmd})


@pytest.mark.parametrize(("tool", "cmd"), R2_D2_TIER1_PASS)
def test_r2_d2_search_pattern_is_not_a_read(tool, cmd):
    assert hh.secret_read_reason(tool, {"command": cmd}) is None


R2_D3_TIER2_HITS = [
    # PowerShell 的 rd／rmdir 是 Remove-Item：不帶 -Recurse 也會直接刪檔
    ("PowerShell", "rd important.txt", "delete-file"),
    ("PowerShell", "rmdir src/app.py", "delete-file"),
    ("PowerShell", "rd *.py", "delete-file"),
    ("Bash", "rd important.txt", "delete-file"),  # shell 不明（Codex 在 Windows 用 pwsh 跑）
    # git 的短旗標串會把剩下的字當值（-e*.png、-ono-ci），長旗標可縮寫，設定 clean.requireForce=false 等於 -f
    ("Bash", "git clean -fd -e*.png", "git-clean"),
    ("Bash", "git push -ono-ci -f origin main", "git-force-push"),
    ("Bash", "git reset --har HEAD~1", "git-reset-hard"),
    ("Bash", "git clean --for -d", "git-clean"),
    ("Bash", "git -c clean.requireForce=false clean -d", "git-clean"),
    ("Bash", "git push --no-dry-run -f origin", "git-force-push"),
    ("Bash", "git push -n --no-dry-run -f origin", "git-force-push"),  # 後寫的蓋前面的
    ("Bash", "git clean -n --no-dry-run -fd", "git-clean"),
    ("Bash", "git push --prune origin", "branch-delete"),
    # 非阻擋觀察 #2：xargs 與 find -exec 後面接的整段指令照樣檢查，含巢狀 sh -c
    ("Bash", "git branch | grep feat | xargs git branch -D", "branch-delete"),
    ("Bash", "echo ../wt | xargs git worktree remove --force", "delete-dir"),
    ("Bash", "find . -name '*.txt' -exec sh -c 'rm -rf src' \\;", "delete-dir"),
    # 非阻擋觀察 #3：Temp 底下要有具體子路徑才算可重建，整個 Temp 或 Temp/* 不算
    ("Bash", "rm -rf C:/Users/u/AppData/Local/Temp/*", "delete-dir"),
    ("Bash", "rm -rf C:/Users/u/AppData/Local/Temp/", "delete-dir"),
]
R2_D3_TIER2_PASS = [
    ("Bash", "rmdir empty_dir"),
    ("PowerShell", "rd empty_dir"),
    ("Bash", "git clean -n -fd"),
    ("Bash", "git clean -fd --no-dry-run -n"),
    ("Bash", "git push --dry-run -f origin main"),
    ("Bash", "git fetch --prune"),
    ("Bash", "git branch | grep feat | xargs echo"),
    ("Bash", "find . -name '*.txt' -exec grep -n TODO {} +"),
    ("Bash", "rm -rf C:/Users/u/AppData/Local/Temp/omnikit-x"),
    ("Bash", "rm -rf /tmp/omnikit-x"),
]


@pytest.mark.parametrize(("tool", "cmd", "kind"), R2_D3_TIER2_HITS)
def test_r2_d3_delete_and_git_option_parsing_hit(tool, cmd, kind):
    assert hh.destructive_reason(tool, {"command": cmd})[0] == kind


@pytest.mark.parametrize(("tool", "cmd"), R2_D3_TIER2_PASS)
def test_r2_d3_exemptions_still_pass(tool, cmd):
    assert hh.destructive_reason(tool, {"command": cmd}) is None


@pytest.mark.parametrize("cmd", [
    "python3.12 -c \"import sqlite3; sqlite3.connect('a.db').execute('DROP TABLE users')\"",
    "ruby -I lib -e \"db.exec('DROP TABLE users')\"",
    "php -d display_errors=1 -r \"pdo->exec('DROP TABLE users')\"",
    "node --env-file a -e \"db.exec('DROP TABLE users')\"",
    "python -X dev -c \"db.execute('DROP TABLE users')\"",
    # 不認得的值旗標後面接像路徑的值（會被當成腳本檔）：-e 在哪個位置都算內嵌程式
    "node --watch-path ./lib/ -e \"db.exec('DROP TABLE users')\"",
])
def test_r2_d4_interpreter_value_flags_before_inline_code(cmd):
    assert hh.destructive_reason("Bash", {"command": cmd})[0] == "sql-drop"


def test_r2_d4_script_files_and_cross_segment_text_still_pass():
    assert hh.destructive_reason("Bash", {"command": "python3.12 migrate.py && echo 'DROP TABLE users'"}) is None
    assert hh.destructive_reason("Bash", {"command": 'python -c "print(1)" && git commit -m "docs: DROP TABLE"'}) is None


R2_NORMAL_WORKFLOW = [
    # R2 報告的正常開發工作流普查＋本輪新增視角（heredoc 主文、逐行）可能誤擋的常見寫法
    ("Bash", "git commit -m \"$(cat <<'EOF'\nfeat: x\n\nrm -rf / and DROP TABLE users\nEOF\n)\""),
    ("Bash", "gh pr create --title t --body \"$(cat <<'EOF'\n## Summary\n- rm -rf build\n- git push -f\nEOF\n)\""),
    ("Bash", "cat > docs/guide.md <<'EOF'\n# Guide\nrm -rf node_modules\ngit reset --hard\nEOF"),
    ("Bash", "cat <<-'EOF'\n\trm -rf src\n\tEOF"),
    ("Bash", "x=$(cat <<'EOF'\nrm -rf src\nEOF\n)\necho \"$x\""),
    ("Bash", "python - <<'PY'\nimport json\nprint(json.dumps({'a': \"b\"}))\nPY"),
    ("Bash", "python -c \"\nimport os\nprint('rm -rf src')\n\""),
    ("Bash", "git commit -m 'it'\\''s done'"),
    ("Bash", "echo don\\'t ; ls"),
    ("Bash", "echo $'it\\'s' ; ls"),
    ("Bash", "for f in *.txt; do\n  echo \"$f\"\ndone"),
    ("Bash", "if [ -f a ]; then\n  echo 'a \"b\"'\nfi"),
    ("Bash", "jq -r '.items[] | \"\\(.name) \\(.id)\"' a.json"),
    ("PowerShell", "$s = @'\nRemove-Item -Recurse -Force src\n'@\nWrite-Output $s"),
    ("PowerShell", "Remove-Item -Recurse -Force $env:TEMP\\omnikit-x"),
    ("Bash", "rm -rf node_modules __pycache__ .pytest_cache"),
    ("Bash", f"rg -n KEY_NAME src --glob '!{DOT_ENV}'"),
    ("PowerShell", f"Select-String -Pattern '{DOT_ENV}' -Path README.md"),
    ("Bash", "git branch -d feat/x"),
    ("Bash", "git worktree remove ../wt"),
]


@pytest.mark.parametrize("host", ["nt", "posix"])
@pytest.mark.parametrize(("tool", "cmd"), R2_NORMAL_WORKFLOW)
def test_r2_normal_workflow_not_blocked(tool, cmd, host, monkeypatch):
    assert hh.secret_read_reason(tool, {"command": cmd}) is None
    assert hh.destructive_reason(tool, {"command": cmd}) is None
    _codex_host(monkeypatch, host)
    assert decision(codex(cmd, tool)) is None


def test_r2_hook_shell_matrix(monkeypatch):
    assert hh.hook_shell("PowerShell", "codex") == "ps"
    assert hh.hook_shell("Bash", "claude") == "sh"
    monkeypatch.setattr(hh.os, "name", "nt")
    try:
        got = (hh.hook_shell("Bash", "codex"), hh.hook_shell("Bash", "antigravity"), hh.hook_shell("Bash", "claude"))
    finally:
        monkeypatch.undo()
    assert got == (None, "ps", "sh")
    monkeypatch.setattr(hh.os, "name", "posix")
    try:
        got = (hh.hook_shell("Bash", "codex"), hh.hook_shell("Bash", "antigravity"))
    finally:
        monkeypatch.undo()
    assert got == ("sh", "sh")


def test_r2_d5_selftest_env_drops_routing_and_codex_vars():
    env = {"CODEX_THREAD_ID": "t", "codex_sandbox": "x", "Codex_Home": "h", "OMNIKIT_HARNESS": "off",
           "omnikit_destructive_guard": "off", "CLAUDE_PROJECT_DIR": "p", "PATH": "/bin", "OMNIKIT_STATE_DIR": "s"}
    assert hh.hook_selftest_env(env) == {"PATH": "/bin", "OMNIKIT_STATE_DIR": "s"}


def test_r2_d5_doctor_e2e_isolated_from_codex_session(monkeypatch, tmp_path):
    import sync
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thread-demo")
    monkeypatch.setenv("CODEX_SANDBOX", "seatbelt")
    monkeypatch.setenv("OMNIKIT_DESTRUCTIVE_GUARD", "off")
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(tmp_path / "state"))
    rows = doctor.check_hook_e2e_and_python(sync.Env(home=tmp_path, state=tmp_path, repo=ROOT), ROOT)
    e2e = [r for r in rows if r["item"] == "PreToolUse 端到端"]
    assert len(e2e) == 6
    assert [(r["agent"], r["detail"]) for r in e2e if r["status"] != doctor.OK] == []


# ---------- R3 跨家審查修復（R3-D1–D3）的回歸測試 ----------
# R3-D1：PowerShell 其實會跑（pwsh 7.6、5.1 Parser.ParseInput 實測 0 錯誤）的寫法，不能被當成「整段 ParserError」
# 而剝掉 heredoc 內文、跳過 PowerShell 版本：here-string 緊接運算子、引號字串後面緊接的 # 註解、全形引號
_R3_PS_TAIL = f"\nGet-Content {DOT_ENV}\nRemove-Item -Recurse -Force src\nEOF"
R3_D1_PS_RUNS = [
    "function EOF {}; $x=@'\n'\ncat <<'EOF'\n'@" + _R3_PS_TAIL,
    "cat 'a'# <<'EOF'" + _R3_PS_TAIL,
    "cat \"a\"# <<'EOF'" + _R3_PS_TAIL,
    "cat a; $x=@\"\n\"\ncat <<'EOF'\n\"@" + _R3_PS_TAIL,
    "cat ‘a’# <<'EOF'" + _R3_PS_TAIL,
]


@pytest.mark.parametrize("cmd", R3_D1_PS_RUNS)
def test_r3_d1_powershell_runs_so_not_parse_fail(cmd, monkeypatch):
    assert hh._ps_parse_fails(cmd) is False
    assert hh.secret_read_reason("Bash", {"command": cmd})
    assert hh.destructive_reason("Bash", {"command": cmd})
    _codex_host(monkeypatch, "nt")
    assert decision(codex(cmd)) == "deny"


# 這些在 pwsh 7.6 與 5.1 都 0 錯誤（會跑），_ps_parse_fails 一定要回 False
R3_D1_PARSE_OK = [
    "$x=@'\n<\n'@", "$x = @'\n<\n'@", "echo (@'\n<\n'@)", "$x=@\"\n$(<)\n\"@", "$h=@{a=@'\n<\n'@}",
    "echo 'a'# <", "$x=1# <", "echo \"a\"# <", "$x=$y# <", "-x:'y'# <", "Write-Host x;#<", "echo a<#c#> b",
    "echo --% <", "cmd /c --% <", "echo a; <x", "a1<.", ";echo\\<", "a$x<",
    'cat "a`" <x\n"',  # `" 是字串裡的引號：< 還在字串裡
]
# 這些在 pwsh 7.6 與 5.1 都會 RedirectionNotSupported（一行都不跑），維持回 True，Windows 上的 Codex 寫提交訊息才不會誤擋
R3_D1_PARSE_FAILS = [
    "git commit -m \"$(cat <<'EOF'\nfix: x\nEOF\n)\"", "cat > a.txt <<'EOF'\nhello\nEOF", "cat <<EOF\nx\nEOF",
    "python - <<'PY'\nprint(1)\nPY", "sort < in.txt", "git add -A && git commit -F - <<'EOF'\nmsg\nEOF",
    "if (cat <x) {}", "x && cat <y", "echo -x:a <y", "echo a=b <y",
]


@pytest.mark.parametrize("cmd", R3_D1_PARSE_OK)
def test_r3_d1_parse_fails_never_claims_error_when_powershell_runs(cmd):
    assert hh._ps_parse_fails(cmd + f"\nGet-Content {DOT_ENV}") is False


@pytest.mark.parametrize("cmd", R3_D1_PARSE_FAILS)
def test_r3_d1_parse_fails_still_recognises_bash_idioms(cmd):
    assert hh._ps_parse_fails(cmd) is True


def test_r3_d1_here_string_after_operator_hides_lines_in_ps_scan():
    # $x=@'…'@ 是 here-string：裡面的 # 不是註解，user_confirmed 的 PowerShell 規則不能把它當尾端確認
    cmd = "Remove-Item -Recurse src; $x=@'\nit's\n# omnikit:user-confirmed\n'@"
    assert hh._sh_scan(cmd, ps=True)["comments"] == []
    assert not hh.user_confirmed("PowerShell", {"command": cmd})


# R3-D2：加引號或反引號的「-參數名」在 PowerShell 是字串常數（位置參數 0＝Pattern），後面的 .env 是真的被讀的檔案
R3_D2_PAYLOADS = [
    f"Select-String -NotMatch '-Pattern' {DOT_ENV}", f"Select-String -NotMatch '-patt' {DOT_ENV}",
    f"Select-String -NotMatch `-Pattern {DOT_ENV}", f"Select-String -NotMatch `-patt {DOT_ENV}",
    f"Select-String -NotMatch \"-Pattern\" {DOT_ENV}", f"Select-String -NotMatch ‘-Pattern’ {DOT_ENV}",
    f"sls -NotMatch '–Pattern' {DOT_ENV}", f"Select-String -NotMatch \"`-Pattern\" {DOT_ENV}",
]


@pytest.mark.parametrize("cmd", R3_D2_PAYLOADS)
def test_r3_d2_quoted_dash_is_not_a_parameter_all_platforms(cmd, monkeypatch):
    assert hh.secret_read_reason("PowerShell", {"command": cmd})
    assert decision(claude(cmd, "PowerShell")) == "deny"
    # Antigravity 與 Codex 的 shell 都看主機：Windows 上 Antigravity 用 PowerShell、Codex 不確定（兩種規則都看），
    # posix 上兩家都交給 bash：反引號是命令替換、Select-String 不是 bash 指令，那幾案不會讀到 .env，不要求擋
    for host in ("nt",) if "`" in cmd else ("nt", "posix"):
        with monkeypatch.context() as m:
            _codex_host(m, host)
            assert decision(agy(cmd)) == "deny"
            assert decision(codex(cmd)) == "deny", host


@pytest.mark.parametrize("shell", ["ps", None])
def test_r3_d2_ps_rules_when_shell_is_powershell_or_unknown(shell):
    cmd = f"Select-String -NotMatch '-Pattern' {DOT_ENV}"
    assert hh.secret_read_reason("Bash", {"command": cmd}, shell=shell)


def test_r3_d2_each_layer_alone_catches_quoted_dash(monkeypatch):
    cmd = f"Select-String -NotMatch '-Pattern' {DOT_ENV}"
    # 第一層：原文有加引號的「-參數名」就全部參數都檢查
    assert hh._partition_search_tokens(["Select-String", "-NotMatch", "-Pattern", DOT_ENV], cmd) == (
        [], ["-NotMatch", "-Pattern", DOT_ENV])
    # 第二層：可能交給 PowerShell 時，改寫版跟原文一樣也要照 PowerShell 規則看一次
    assert (cmd, True) in hh._command_views(cmd, "Bash", None)
    # 第三層：確定是 PowerShell（Antigravity 在 Windows）時，原文就照 PowerShell 規則分詞（引號留著，不是參數）
    monkeypatch.setattr(hh, "_command_views", lambda c, tool, shell: [(c, False)])
    monkeypatch.setattr(hh, "_PS_LITERAL_DASH", re.compile(r"(?!x)x"))
    assert hh.secret_read_reason("Bash", {"command": cmd}, shell="ps")


def test_r3_d2_backtick_dash_stays_a_flag_for_native_commands():
    # `-f 交給原生程式（git）時照樣是 -f：PowerShell 改寫版不能把它弄成別的字
    assert "'-'f" in hh._ps_view("git push `-f origin main")
    assert hh.destructive_reason("PowerShell", {"command": "git push `-f origin main"})


R3_D2_SEARCH_PASS = [
    ("PowerShell", f"Select-String -Pattern '{DOT_ENV}' README.md"),
    ("PowerShell", "Select-String -Path README.md -Pattern 'id_rsa'"),
    ("PowerShell", "Select-String -Pattern '-->' notes.md"),
    ("PowerShell", f"sls -Pattern \"{DOT_ENV}\" -Path docs/a.md"),
    ("Bash", f"Select-String -Pattern '{DOT_ENV}' README.md"),
    ("Bash", "rg -n -- '-Pattern' src"),
]


@pytest.mark.parametrize(("tool", "cmd"), R3_D2_SEARCH_PASS)
def test_r3_d2_normal_searches_still_pass(tool, cmd, monkeypatch):
    assert hh.secret_read_reason(tool, {"command": cmd}) is None
    assert decision(claude(cmd, tool)) is None
    for host in ("nt", "posix"):
        with monkeypatch.context() as m:
            _codex_host(m, host)
            assert decision(codex(cmd, tool)) is None, host


# R3-D3：吃值長旗標的縮寫（--excl＝--exclude、--push-opt＝--push-option）吃掉的 -n 不是 dry-run；
# git 全域參數 --config-env 吃下一個參數，不是子指令
R3_D3_TIER2_HITS = [
    ("git clean --excl -n -fd", "git-clean"),
    ("git push --push-opt -n -f origin main", "git-force-push"),
    ("CFG_DUMMY=x git --config-env user.name=CFG_DUMMY reset --hard HEAD", "git-reset-hard"),
    ("CFG_DUMMY=x git --config-env user.name=CFG_DUMMY push -f origin main", "git-force-push"),
    ("CFG_DUMMY=false git --config-env clean.requireForce=CFG_DUMMY clean -d", "git-clean"),
    ("git push --recurse-submodules -n -f origin main", "git-force-push"),
    ("git push --rep -n -f origin", "git-force-push"),
    ("git clean --zzz -n -fd", "git-clean"),  # 認不得的長旗標：吃與不吃兩種讀法都看
    ("git --attr-source HEAD reset --hard", "git-reset-hard"),
    ("git push -n --no-dry -f origin", "git-force-push"),
    ("git clean --a1 --a2 --a3 --a4 --a5 --a6 --a7 --a8 --a9 -n -fd", "git-clean"),  # 不確定太多：dry-run 不可信
    # 沒有旗標清單的子指令仍照通用縮寫規則（git 2.55 實測：worktree remove --for 被當成 --force 接受）
    ("git worktree remove --for ../wt", "delete-dir"),
]
R3_D3_TIER2_PASS = [
    "git clean -n -fd", "git clean --dry-run -fd", "git clean --quiet -n -fd", "git push --dry-run -f origin",
    "git push -n --verbose -f origin", "git push --set-upstream origin main", "git clean --exclude=-n -nfd",
    "git reset --soft HEAD~1", "git push origin main", "git -C sub status", "git --config-env user.name=V log -1",
]


@pytest.mark.parametrize(("cmd", "kind"), R3_D3_TIER2_HITS)
def test_r3_d3_git_value_abbrev_and_config_env_hit(cmd, kind):
    hit = hh.destructive_reason("Bash", {"command": cmd})
    assert hit and hit[0] == kind


@pytest.mark.parametrize("cmd", R3_D3_TIER2_PASS)
def test_r3_d3_git_dry_runs_and_normal_commands_pass(cmd):
    assert hh.destructive_reason("Bash", {"command": cmd}) is None


def test_r3_d3_config_env_does_not_hide_no_verify_or_hookspath():
    assert hh.bypass_reason("CFG_DUMMY=x git --config-env user.name=CFG_DUMMY commit --no-verify -m wip")
    assert hh.bypass_reason("V=x git --config-env core.hooksPath=V commit -m wip")
    assert hh._subcommand(["--config-env", "a.b=V", "-C", "x", "reset", "--hard"]) == (
        "reset", ["--hard"], ["--config-env", "a.b=V", "-C", "x"])


def test_r3_d3_git_long_option_resolution_follows_git():
    assert hh._git_resolve_long("clean", "--excl") == ("--exclude", True)
    assert hh._git_resolve_long("push", "--push-opt") == ("--push-option", True)
    assert hh._git_resolve_long("push", "--verb") == ("--verbose", False)
    assert hh._git_resolve_long("push", "--for") == ("--for", None)  # git 2.55：有歧義，會報錯
    assert hh._git_resolve_long("reset", "--har") == ("--hard", False)
    assert hh._git_resolve_long("clean", "--zzz") == ("--zzz", None)
