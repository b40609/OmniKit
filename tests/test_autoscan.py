"""安裝後自動盤點（engine/scripts/autoscan.py，實驗中，Q25–Q27）的 pytest。

全部在 tmp_path 造假的家目錄，不碰真實的 agent 設定。重點：
- 洩漏自查：合成對話紀錄與設定裡放假金鑰、假信箱、特徵字串，輸出（統計 JSON 與建議報告）裡一個都不能有。
- 憑證檔與零寫入：在子行程掛 audit hook，掃描全程不得開啟憑證檔、不得對輸出檔以外寫入、不得連 sqlite。
- 新電腦（空家目錄）：不報錯、精簡開箱預設、問題 0 題。
- 預設模型／排程任務指向停用或不存在的實例：用測試資料重現並證明會報。
- 建議規則的門檻（前端 3 場、兩家帳號、常駐 5,000 B）與快速比對的三類變動。
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import autoscan
import autoscan_history as hist
import autoscan_report

CANARY = "ZQX-CANARY-7f3a9b"
EMAIL = "leak.canary@example.org"
KEY = "sk-" + "ant-api03-" + "CANARYKEY" * 3  # 執行時才組起來，免得 gitleaks 誤報
FAKE_USER = "canaryuser"
LEAKS = (CANARY, EMAIL, KEY, FAKE_USER, "CANARYKEY")
ENV = {"PATH": ""}


def jl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def age(path: Path, days: float):
    t = time.time() - days * 86400
    os.utime(path, (t, t))


def win_path(*parts):
    return "C:\\Users\\" + FAKE_USER + "\\" + "\\".join(parts)


def claude_rows(cwd, prompt, edits=(), skill=None, mode="bypassPermissions", entry="cli", compact=False):
    content = [{"type": "text", "text": f"回覆 {CANARY}"}]
    for i, fp in enumerate(edits):
        content.append({"type": "tool_use", "id": f"w{i}", "name": "Write",
                        "input": {"file_path": fp, "content": f"{KEY} {CANARY} {EMAIL}"}})
    content.append({"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": f"echo {CANARY} {EMAIL} {KEY}"}})
    if skill:
        content.append({"type": "tool_use", "id": "s", "name": "Skill", "input": {"skill": skill}})
    rows = [{"type": "user", "cwd": cwd, "entrypoint": entry, "permissionMode": mode, "isSidechain": False,
             "message": {"role": "user", "content": prompt}},
            {"type": "assistant", "cwd": cwd, "requestedModel": "claude-opus-5-5",
             "message": {"role": "assistant", "content": content}},
            {"type": "user", "cwd": cwd, "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "b", "content": f"{CANARY} {KEY} {EMAIL}"}]}}]
    if compact:
        rows += [{"type": "system", "subtype": "compact_boundary"},
                 {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": "摘要"}}]
    return rows


def codex_rows(cwd, prompt, edit=None, originator="codex_cli_rs", thread_source="user"):
    rows = [{"type": "session_meta", "payload": {"cwd": cwd, "originator": originator, "source": "cli",
                                                 "thread_source": thread_source}},
            {"type": "turn_context", "payload": {"cwd": cwd, "model": "gpt-6.2-sol", "approval_policy": "on-request",
                                                 "sandbox_policy": {"type": "workspace-write"}}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": prompt}},
            {"type": "event_msg", "payload": {"type": "item_completed", "item": {
                "type": "CommandExecution", "command": f"cat {CANARY} {EMAIL}", "aggregated_output": KEY}}},
            {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec",
                                                  "input": f"tools.exec_command({{cmd:'{CANARY} {KEY}'}})"}}]
    if edit:
        rows.append({"type": "event_msg", "payload": {"type": "item_completed", "item": {
            "type": "FileChange", "changes": {edit: {"type": "update", "unified_diff": KEY}}}}})
    return rows


def agy_rows(prompt, project="agyproj"):
    return [{"type": "USER_INPUT", "source": "USER_EXPLICIT",
             "content": f"<USER_REQUEST>{prompt}</USER_REQUEST>\nworking directory: {win_path('Desktop', project)}"},
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "model": "gemini-4-neon", "tool_calls": [
                {"name": "write_file", "args": {"Path": win_path("Desktop", project, "x.vue"), "Content": CANARY}},
                {"name": "run_command", "args": {"CommandLine": f"echo {KEY} {EMAIL}"}}]}]


def make_home(tmp: Path, *, frontend_sessions=3, default_instance="ag_old", t3=True, codex=True) -> Path:
    """一台「用過一陣子」的假電腦：三家都有紀錄、T3 有停用實例、憑證檔裡全是金絲雀。"""
    home = tmp / "home"
    cl = home / ".claude"
    web = win_path("Desktop", "webapp")
    for i in range(frontend_sessions):
        jl(cl / "projects" / "C--webapp" / f"fe{i}.jsonl",
           claude_rows(web, f"幫我把這個頁面的按鈕改好看一點，{CANARY} {EMAIL} {KEY}",
                       edits=[win_path("Desktop", "webapp", "src", f"{CANARY}.tsx")], skill=KEY, compact=(i == 0)))
    jl(cl / "projects" / "C--leak" / "py.jsonl",
       claude_rows(win_path("Desktop", EMAIL), f"請修這個 bug {CANARY}", edits=[win_path("x", "y.py")],
                   skill=win_path("skills", "mine")))  # skill 名是含使用者名稱的完整路徑
    # 程式化啟動（Agent SDK）與子代理：不算場數
    jl(cl / "projects" / "C--webapp" / "sdk.jsonl", claude_rows(web, "observer", entry="sdk-ts"))
    jl(cl / "projects" / "C--webapp" / "fe0" / "subagents" / "agent-1.jsonl", claude_rows(web, "sub"))
    old = jl(cl / "projects" / "C--webapp" / "old.jsonl", claude_rows(web, "舊的對話", edits=[web + "\\a.css"]))
    age(old, 45)
    write(cl / "settings.json", json.dumps({"model": "claude-opus-5-5", "apiKeyHelper": KEY}))
    write(cl / "CLAUDE.md", "@rules/big.md\n@~/.env\n")
    write(cl / "rules" / "big.md", ("x" * 5990) + CANARY)
    write(cl / ".credentials.json", json.dumps({"token": KEY, "email": EMAIL, "c": CANARY}))
    write(cl / "cache" / "model-catalog" / "token-cc.json", json.dumps({"secret": KEY}))
    write(home / ".claude.json", json.dumps({"oauthAccount": {"emailAddress": EMAIL}, "primaryApiKey": KEY}))
    write(home / ".env", f"OPENAI_API_KEY={KEY}\n# {CANARY} {EMAIL}\n")
    if codex:
        cx = home / ".codex"
        jl(cx / "sessions" / "2026" / "12" / "01" / "rollout-a.jsonl",
           codex_rows(win_path("Desktop", "api"), f"Please refactor the parser {CANARY}",
                      edit=win_path("Desktop", "api", f"{CANARY}.py")))
        jl(cx / "sessions" / "2026" / "12" / "01" / "rollout-sub.jsonl",
           codex_rows(win_path("Desktop", "api"), "sub", thread_source="subagent"))
        write(cx / "config.toml", 'model = "gpt-6.2-sol"\napproval_policy = "on-request"\n')
        write(cx / "auth.json", json.dumps({"OPENAI_API_KEY": KEY, "email": EMAIL}))
        write(cx / "models_cache.json", json.dumps({"fetched_at": "2026-12-08", "models": [{"slug": "gpt-6.2-sol"}]}))
    gem = home / ".gemini"
    jl(gem / "antigravity-cli" / "brain" / "c1" / ".system_generated" / "logs" / "transcript.jsonl",
       agy_rows(f"把這個 vue 元件修一下 {CANARY}"))
    write(gem / "oauth_creds.json", json.dumps({"refresh_token": KEY}))
    write(gem / "google_accounts.json", json.dumps({"active": EMAIL}))
    write(gem / "GEMINI.md", "# rules\n")
    if t3:
        ud = home / ".t3" / "userdata"
        write(ud / "settings.json", json.dumps({
            "providerInstances": {
                "cl_a": {"driver": "claudeAgent", "displayName": EMAIL, "enabled": True,
                         "config": {"env": {"ANTHROPIC_API_KEY": KEY}, "homePath": f"~/.claude-{FAKE_USER}"}},
                "ag_main": {"driver": "antigravity", "displayName": "Main", "enabled": True},
                "ag_old": {"driver": "antigravity", "displayName": CANARY, "enabled": False}},
            "defaultModelSelection": {"instanceId": default_instance, "model": "gemini-4-neon"}}))
        write(ud / "secrets" / "session.bin", KEY)
        write(ud / "statev2.sqlite", f"not a db {KEY}")
        caches = home / ".t3" / "caches"
        write(caches / "ag_main.json", json.dumps({"instanceId": "ag_main", "driver": "antigravity", "enabled": True,
                                                   "auth": {"label": EMAIL, "token": KEY},
                                                   "models": [{"slug": "gemini-4-neon"}, {"slug": "gemini-9-nova"}]}))
        write(caches / "cl_a.json", json.dumps({"instanceId": "cl_a", "driver": "claudeAgent", "enabled": True,
                                                "models": [{"slug": "claude-opus-5-5"}]}))
    return home


def run_scan(home: Path, tmp: Path, *extra):
    out, rep = tmp / "out" / "scan.json", tmp / "out" / "report.md"
    rc = autoscan.main(["scan", "--out", str(out), "--report", str(rep), "--no-exec", *extra], home=home,
                       environ=dict(ENV))
    assert rc == 0
    return json.loads(out.read_text(encoding="utf-8")), out.read_text(encoding="utf-8"), rep.read_text(encoding="utf-8")


# ---------- 洩漏自查 ----------

def test_no_leak_of_secrets_emails_canaries_or_usernames(tmp_path):
    home = make_home(tmp_path)
    t3_tasks = write(tmp_path / "tasks.json", json.dumps({"tasks": [
        {"title": f"{CANARY} {EMAIL}", "prompt": KEY, "enabled": True,
         "modelSelection": {"instanceId": "ag_old", "model": "gemini-4-neon"}}]}))
    doc, raw, md = run_scan(home, tmp_path, "--t3-tasks", str(t3_tasks))
    # 先確認真的掃到東西（不是空輸出才沒洩漏）
    w60 = doc["history"]["windows"]["60d"]
    assert w60["sessions"] >= 5 and w60["frontend_sessions"] >= 3
    for s in LEAKS:
        assert s not in raw, f"統計 JSON 洩漏：{s[:6]}…"
        assert s not in md, f"建議報告洩漏：{s[:6]}…"
    # 含信箱的專案資料夾名與含金鑰的 skill 名（字典的鍵）都被遮蔽，而不是整筆消失
    assert "<已遮蔽>" in json.dumps(w60["projects"], ensure_ascii=False)
    assert any("<已遮蔽>" in k for k in w60["skills"])
    assert any("\\Users\\<已遮蔽>\\skills" in k for k in w60["skills"]), list(w60["skills"])


def test_current_login_name_is_redacted_even_outside_paths(tmp_path):
    # 家目錄資料夾名＝登入名；專案資料夾剛好用登入名（D:\<登入名>），不在 Users 底下，只能靠字面值遮蔽
    owner = "zqxowner"
    home = tmp_path / owner
    jl(home / ".claude" / "projects" / "D--o" / "a.jsonl", claude_rows("D:\\" + owner, "hi"))
    doc, raw, md = run_scan(home, tmp_path)
    assert doc["history"]["windows"]["60d"]["sessions"] == 1
    assert owner not in raw.lower() and owner not in md.lower()
    assert "<已遮蔽>" in doc["history"]["windows"]["60d"]["projects"]


# ---------- 憑證檔守門與零寫入（子行程 audit hook） ----------

AUDIT = r"""
import json, os, sys
from pathlib import Path
sys.dont_write_bytecode = True
scripts, home, out, rep, events_file = sys.argv[1:6]
EV, rec = [], [True]
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
WATCH = {"os.remove", "os.unlink", "os.rename", "os.replace", "os.rmdir", "os.mkdir", "os.truncate", "os.chmod",
         "os.utime", "os.symlink", "os.link", "shutil.rmtree", "shutil.move", "shutil.copyfile", "sqlite3.connect",
         "subprocess.Popen", "os.system", "os.startfile", "os.posix_spawn", "socket.connect", "urllib.Request"}
def hook(event, args):
    if not rec[0]:
        return
    if event == "open":
        path, mode, flags = (list(args) + [None, None, None])[:3]
        if isinstance(path, int):
            return
        w = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and flags & WRITE_FLAGS)
        EV.append(["open", os.fspath(path), bool(w)])
    elif event in WATCH:
        EV.append([event, str(args[0]) if args else ""])
sys.addaudithook(hook)
sys.path.insert(0, scripts)
import autoscan
rc = autoscan.main(["scan", "--out", out, "--report", rep, "--no-exec"], home=Path(home), environ={"PATH": ""})
rc2 = autoscan.main(["check", "--against", out], home=Path(home), environ={"PATH": ""})
rec[0] = False
Path(events_file).write_text(json.dumps({"rc": [rc, rc2], "events": EV}), encoding="utf-8")
"""


def test_scan_never_opens_credentials_and_writes_only_outputs(tmp_path):
    home = make_home(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out, rep, ev = out_dir / "scan.json", out_dir / "report.md", tmp_path / "events.json"
    script = write(tmp_path / "audit_run.py", AUDIT)
    r = subprocess.run([sys.executable, "-B", str(script), str(SCRIPTS), str(home), str(out), str(rep), str(ev)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180, check=False)
    assert r.returncode == 0, r.stderr[-2000:]
    data = json.loads(ev.read_text(encoding="utf-8"))
    assert data["rc"] == [0, 0]
    opened = [e for e in data["events"] if e[0] == "open"]
    def norm(p):
        return os.path.normcase(os.path.abspath(p))

    allowed_writes = {norm(out), norm(rep)}
    writes = [e[1] for e in opened if e[2]]
    assert writes and all(norm(p) in allowed_writes for p in writes), writes
    home_n = norm(home)
    in_home = [e[1] for e in opened if norm(e[1]).startswith(home_n)]
    assert len(in_home) >= 10  # 真的讀了假家目錄裡的設定與紀錄
    sensitive = [p for p in in_home if hist.is_sensitive(p)]
    assert sensitive == [], sensitive
    for name in (".claude.json", ".env", "auth.json", ".credentials.json", "oauth_creds.json", "google_accounts.json",
                 "statev2.sqlite", "session.bin", "token-cc.json"):
        assert not any(norm(e[1]).startswith(home_n) and os.path.basename(e[1]) == name for e in opened), name
    others = [e for e in data["events"] if e[0] != "open"]
    bad = [e for e in others if not (e[0] == "os.mkdir" and norm(e[1]) == norm(out_dir))]
    assert bad == [], bad  # 沒有刪改檔、沒有 sqlite、沒有子行程、沒有連網


def test_guarded_open_refuses_writes_and_sensitive_paths(tmp_path):
    p = write(tmp_path / "ok.json", "{}")
    with pytest.raises(PermissionError):
        hist.guarded_open(p, "w")
    with pytest.raises(hist.SensitivePathError):
        hist.guarded_open(write(tmp_path / "auth.json", "{}"), "rb")
    with pytest.raises(hist.SensitivePathError):
        hist.guarded_open(write(tmp_path / "secrets" / "a.txt", "x"), "rb")
    with hist.guarded_open(p, "rb") as f:
        assert f.read() == b"{}"


# ---------- 新電腦 ----------

def test_fresh_empty_home_gives_lean_defaults_and_zero_questions(tmp_path):
    home = tmp_path / "empty"
    home.mkdir()
    doc, _, md = run_scan(home, tmp_path)
    assert doc["history"]["enabled"] is True
    assert doc["history"]["windows"]["60d"]["sessions"] == 0
    assert doc["issues"] == [] and doc["accounts"]["families"] == []
    b = autoscan_report.build(doc)
    assert b["fresh"] is True and b["questions"] == []
    ids = [r["id"] for r in b["recommendations"]]
    assert ids[:2] == ["core", "mobile-web"] and "dispatch" in ids
    assert "精簡開箱" in md and "問題：0 題。" in md and "近 60 天對話 0 場" in md
    assert not (home / ".omnikit").exists()  # 預設輸出位置以外不寫


def test_no_history_flag_skips_transcripts_and_still_zero_questions(tmp_path):
    home = make_home(tmp_path)
    doc, _, md = run_scan(home, tmp_path, "--no-history")
    assert doc["history"] == {"enabled": False}
    b = autoscan_report.build(doc)
    assert b["fresh"] is True and b["questions"] == []
    assert "已關閉歷史掃描" in md


# ---------- 停用／不存在的實例 ----------

def test_default_model_pointing_to_disabled_instance_is_reported(tmp_path):
    doc, raw, md = run_scan(make_home(tmp_path), tmp_path)
    old = autoscan.instance_code("ag_old")  # R1：實例只用代號指認，原名不進統計與報告
    assert [(i["where"], i["instance"], i["problem"]) for i in doc["issues"]] == [("T3 預設模型", old, "disabled")]
    assert f"修正：T3 預設模型指向已停用的 Antigravity 實例 {old}" in md
    assert f"Antigravity 實例 {old} 的 enabled=false" in md
    assert "ag_old" not in raw and "ag_old" not in md


def test_missing_instance_and_scheduled_task_on_disabled_instance_are_reported(tmp_path):
    home = make_home(tmp_path, default_instance="ag_gone")
    tasks = write(tmp_path / "tasks.json", json.dumps([
        {"enabled": True, "model_selection_json": json.dumps({"instanceId": "ag_old", "model": "gemini-4-neon"})},
        {"enabled": False, "modelSelection": {"instanceId": "ag_old"}},
        {"enabled": True, "modelSelection": {"instanceId": "ag_main"}}]))
    doc, raw, md = run_scan(home, tmp_path, "--t3-tasks", str(tasks))
    got = [(i["where"], i["instance"], i["problem"]) for i in doc["issues"]]
    gone, old = autoscan.instance_code("ag_gone"), autoscan.instance_code("ag_old")
    assert got == [("T3 預設模型", gone, "missing"), ("T3 排程任務第 1 個", old, "disabled")]
    assert doc["scheduled_tasks"]["t3"]["tasks"] == 3 and doc["scheduled_tasks"]["t3"]["enabled"] == 2
    assert f"找不到 {gone}" in md
    assert all(a not in raw and a not in md for a in ("ag_gone", "ag_old"))


def test_scheduled_tasks_unknown_without_export(tmp_path):
    doc, _, _ = run_scan(make_home(tmp_path), tmp_path)
    assert doc["scheduled_tasks"]["t3"]["status"] == "未知"


# ---------- 對話紀錄統計 ----------

def test_history_counts_windows_providers_and_exclusions(tmp_path):
    doc, _, _ = run_scan(make_home(tmp_path), tmp_path)
    w60, w30 = doc["history"]["windows"]["60d"], doc["history"]["windows"]["30d"]
    # Claude：3 場前端＋1 場 .py＋1 場 45 天前；SDK 與子代理不算；Codex 子代理不算
    assert w60["by_provider"] == {"claude-code": 5, "codex": 1, "antigravity": 1}
    assert w30["by_provider"] == {"claude-code": 4, "codex": 1, "antigravity": 1}
    assert w30["automated_sessions_excluded"] == {"claude-code": 1}
    assert w30["frontend_sessions"] == 4  # 3 場 .tsx＋Antigravity 的 .vue
    assert w60["frontend_sessions"] == 5  # 再加 45 天前那場 .css
    assert w30["edited_file_types"]["edits"][".tsx"] == 3 and w30["edited_file_types"]["edits"][".py"] == 2
    assert w30["projects"]["webapp"] == 3 and w30["projects"]["api"] == 1 and w30["projects"]["agyproj"] == 1
    assert w30["compactions"] == {"total": 1, "sessions": 1, "max_in_one_session": 1}
    assert w30["permission_modes"]["claude-code:bypassPermissions"] == 4
    assert w30["permission_modes"]["codex:on-request/workspace-write"] == 1
    assert w30["tools"]["Write"] == 4 and w30["tools"]["shell"] == 1 and "exec" not in w30["tools"]
    assert w30["languages"]["sessions"]["zh-Hant"] == 5 and w30["languages"]["sessions"]["en"] == 1


def test_language_detection_traditional_simplified_english():
    assert hist.dominant_lang(hist.lang_weights("這個設定請幫我確認一下")) == "zh-Hant"
    assert hist.dominant_lang(hist.lang_weights("这个设定请帮我确认一下")) == "zh-Hans"
    assert hist.dominant_lang(hist.lang_weights("please refactor the parser module")) == "en"
    assert hist.dominant_lang(hist.lang_weights("幫我把 README 的 install 指令改掉")) == "zh-Hant"


def test_project_name_maps_worktrees_and_keeps_only_last_segment():
    assert hist.project_of(win_path("Desktop", "OmniKit")) == "OmniKit"
    assert hist.project_of(win_path(".t3", "worktrees", "OmniKit", "feat-x-123", "engine")) == "OmniKit"
    assert hist.project_of(win_path(".codex", "worktrees", "ab12", "CatOS")) == "CatOS"
    assert hist.project_of("C:\\Users\\" + FAKE_USER) == "（家目錄）"
    assert hist.ext_of(win_path("a", "b.Test.TSX")) == ".tsx" and hist.ext_of("Makefile") == "（無副檔名）"


# ---------- 常駐規則 ----------

def test_resident_rules_expand_imports_and_skip_sensitive(tmp_path):
    doc, _, md = run_scan(make_home(tmp_path), tmp_path)
    cl = doc["rules"]["agents"]["claude-code"]["config_dirs"][0]
    assert [f["name"] for f in cl["files"]] == ["CLAUDE.md", "big.md"]
    claude = tmp_path / "home" / ".claude"
    assert cl["total_bytes"] == (claude / "CLAUDE.md").stat().st_size + (claude / "rules" / "big.md").stat().st_size
    assert doc["rules"]["max_total_bytes"] == cl["total_bytes"] and doc["rules"]["max_agent"] == "claude-code"
    assert f"開場常駐 {cl['total_bytes']:,} B" in md and "超過 5,000 B 目標" in md



def test_antigravity_resident_rules_follow_official_locations(tmp_path):
    # antigravity.google/docs/rules：~/.gemini 的 AGENTS.md、GEMINI.md、config/AGENTS.md、config/GEMINI.md 一律生效，
    # config/rules/*.md 只有 trigger: always_on 才常駐，全部累加
    home = tmp_path / "h"
    gem = home / ".gemini"
    write(gem / "AGENTS.md", "a" * 100)
    write(gem / "GEMINI.md", "g" * 10)
    write(gem / "config" / "AGENTS.md", "c" * 1000)
    write(gem / "config" / "rules" / "on.md", "---\r\ntrigger: always_on\r\n---\r\n" + "o" * 7000)
    write(gem / "config" / "rules" / "lazy.md", "---\ntrigger: model_decision\n---\n" + "z" * 9000)
    write(gem / "config" / "rules" / "bare.md", "x" * 9000)
    doc, _, md = run_scan(home, tmp_path)
    ag = doc["rules"]["agents"]["antigravity"]
    names = [f["name"] for f in ag["config_dirs"][0]["files"]]
    assert names == ["AGENTS.md", "GEMINI.md", "config/AGENTS.md", "config/rules/on.md"]
    on = gem / "config" / "rules" / "on.md"
    assert ag["total_bytes"] == 100 + 10 + 1000 + on.stat().st_size
    assert doc["rules"]["max_agent"] == "antigravity" and "超過 5,000 B 目標" in md


# ---------- 建議規則的門檻 ----------

def _rec(b, key):
    return [r for r in b["recommendations"] if r["id"] == key]


def test_mobile_web_threshold_three_sessions_and_question_below(tmp_path):
    b3 = autoscan_report.build(run_scan(make_home(tmp_path / "a"), tmp_path / "a")[0])
    r = _rec(b3, "mobile-web")[0]
    assert r["text"].startswith("開啟手機網頁 skill") and "近 30 天有 4 場改過前端檔案" in r["basis"]
    b1 = autoscan_report.build(run_scan(make_home(tmp_path / "b", frontend_sessions=1), tmp_path / "b")[0])
    assert _rec(b1, "mobile-web") == []
    q = next(q for q in b1["questions"] if q["id"] == "mobile-web")
    assert 2 <= len(q["options"]) <= 4 and "（建議）" in q["options"][0]["label"] and q["options"][0]["why"]


def test_mobile_web_exact_threshold_boundary():
    def scan_with(fe):
        return {"options": {"days": 60, "recent_days": 30}, "history": {"enabled": True, "windows": {
            "60d": {"sessions": 10}, "30d": {"sessions": 10, "frontend_sessions": fe,
                                             "edited_file_types": {"sessions": {".css": fe}}}}}}
    assert _rec(autoscan_report.build(scan_with(autoscan_report.MOBILE_WEB_MIN_SESSIONS)), "mobile-web")[0]["text"].startswith("開啟")
    assert [q["id"] for q in autoscan_report.build(scan_with(autoscan_report.MOBILE_WEB_MIN_SESSIONS - 1))["questions"]] == ["mobile-web"]


def test_dispatch_needs_two_families(tmp_path):
    two = {"accounts": {"families": ["antigravity", "claude-code"]}, "t3": {"by_driver": {"antigravity": {"enabled": 2}}}}
    one = {"accounts": {"families": ["claude-code"]}}
    assert _rec(autoscan_report.build(two), "dispatch")[0]["text"].startswith("開啟派工")
    assert "門檻 2 家" in _rec(autoscan_report.build(two), "dispatch")[0]["basis"]
    assert "先不開" in _rec(autoscan_report.build(one), "dispatch")[0]["text"]
    doc, _, md = run_scan(make_home(tmp_path), tmp_path)
    assert doc["accounts"]["families"] == ["antigravity", "claude-code", "codex"]
    assert "開啟派工 skill" in md and "這台有 3 家帳號" in md


def test_resident_threshold_boundary():
    def scan_with(b):
        return {"rules": {"max_total_bytes": b, "max_agent": "codex",
                          "agents": {"codex": {"config_dirs": [{"files": [{"name": "AGENTS.md", "bytes": b}], "total_bytes": b}]}}}}
    assert "瘦身" in _rec(autoscan_report.build(scan_with(5001)), "resident-rules")[0]["text"]
    assert "維持" in _rec(autoscan_report.build(scan_with(5000)), "resident-rules")[0]["text"]


def test_language_and_autonomy_questions_when_mixed():
    scan = {"options": {"days": 60, "recent_days": 30}, "history": {"enabled": True, "windows": {
        "60d": {"sessions": 10}, "30d": {"sessions": 10,
                                         "languages": {"sessions": {"zh-Hant": 6, "en": 4, "unknown": 9}},
                                         "permission_modes": {"claude-code:default": 5, "claude-code:bypassPermissions": 5}}}}}
    b = autoscan_report.build(scan)
    qs = {q["id"]: q for q in b["questions"]}
    assert set(qs) == {"language", "autonomy"}
    assert qs["language"]["options"][0]["label"].startswith("繁體中文") and "（建議）" in qs["language"]["options"][0]["label"]
    assert all(2 <= len(q["options"]) <= 4 for q in qs.values())
    scan["history"]["windows"]["30d"]["languages"]["sessions"] = {"zh-Hant": 8, "en": 2}
    scan["history"]["windows"]["30d"]["permission_modes"] = {"claude-code:dontAsk": 7, "claude-code:plan": 3}
    b2 = autoscan_report.build(scan)
    assert b2["questions"] == []
    assert "8 場以繁體中文為主（80%）" in _rec(b2, "language")[0]["basis"]
    assert "大多放手" in _rec(b2, "autonomy")[0]["text"]


def test_every_recommendation_basis_has_a_number(tmp_path):
    doc, _, _ = run_scan(make_home(tmp_path), tmp_path)
    for r in autoscan_report.build(doc)["recommendations"]:
        assert any(ch.isdigit() for ch in r["basis"]), r


# ---------- 快速比對 ----------

def _check(home, against):
    return autoscan.quick_check(home, dict(ENV), against)[0]


def test_quick_check_silent_when_same_and_reports_each_category(tmp_path):
    home = make_home(tmp_path)
    out = tmp_path / "out" / "scan.json"
    run_scan(home, tmp_path)
    assert _check(home, out) is None
    settings = home / ".t3" / "userdata" / "settings.json"
    doc = json.loads(settings.read_text(encoding="utf-8"))
    doc["defaultModelSelection"] = {"instanceId": "ag_main", "model": "gemini-4-neon"}
    settings.write_text(json.dumps(doc), encoding="utf-8")
    line = _check(home, out)
    assert line and "預設模型" in line and "帳號" not in line and "\n" not in line and "autoscan.py scan" in line
    doc["providerInstances"]["ag_old"]["enabled"] = True
    settings.write_text(json.dumps(doc), encoding="utf-8")
    assert "帳號實例或啟用狀態" in _check(home, out)


def test_quick_check_flags_new_model_unknown_to_routing(tmp_path):
    home = make_home(tmp_path)
    out = tmp_path / "out" / "scan.json"
    doc, _, md = run_scan(home, tmp_path)
    assert "gemini-9-nova" in doc["models"]["unknown_to_routing"] and "gemini-4-neon" not in doc["models"]["unknown_to_routing"]
    assert "尚無評分" in md
    cache = home / ".t3" / "caches" / "ag_main.json"
    c = json.loads(cache.read_text(encoding="utf-8"))
    c["models"].append({"slug": "gemini-10-flux"})
    cache.write_text(json.dumps(c), encoding="utf-8")
    line = _check(home, out)
    assert line and "路由表不認得的模型名字（gemini-10-flux）" in line
    c["models"] = [m for m in c["models"] if m["slug"] != "gemini-10-flux" and m["slug"] != "gemini-9-nova"]
    cache.write_text(json.dumps(c), encoding="utf-8")
    # 只是路由表認得的模型增減（拿掉 gemini-10-flux 與 gemini-9-nova）：照 Q27 不提示，但看得出是模型清單變了
    assert autoscan.quick_check(home, dict(ENV), out) == (None, "只有路由表認得的模型增減，照 Q27 不提示")


def test_quick_check_is_quiet_without_baseline_and_fast(tmp_path):
    home = make_home(tmp_path)
    assert _check(home, tmp_path / "missing.json") is None
    run_scan(home, tmp_path)
    t0 = time.perf_counter()
    for _ in range(5):
        autoscan.quick_check(home, dict(ENV), tmp_path / "out" / "scan.json")
    assert (time.perf_counter() - t0) / 5 < 1.0


def test_scan_prints_one_line_local_only_notice_before_scanning(tmp_path, capsys, monkeypatch):
    home = make_home(tmp_path)
    seen = []
    real_scan = autoscan.scan

    def spy(*a, **k):
        seen.append(capsys.readouterr().err)  # 掃描開始那一刻 stderr 已經印了什麼
        return real_scan(*a, **k)

    monkeypatch.setattr(autoscan, "scan", spy)
    run_scan(home, tmp_path)
    notice = seen[0].strip()
    assert notice.count("\n") == 0
    assert all(w in notice for w in ("只在本機", "不上傳", "不開金鑰", "--no-history"))


def test_check_cli_prints_nothing_when_same(tmp_path, capsys):
    home = make_home(tmp_path)
    run_scan(home, tmp_path)
    capsys.readouterr()
    assert autoscan.main(["check", "--against", str(tmp_path / "out" / "scan.json")], home=home, environ=dict(ENV)) == 0
    assert capsys.readouterr().out == ""


# ---------- R1 跨家審查回歸（2026-12-08，七項各一組） ----------

GUARD_AUDIT = r"""
import json, sys
from pathlib import Path
sys.dont_write_bytecode = True
scripts, home, out, result = sys.argv[1:5]
watched = [Path(p) for p in sys.argv[5:]]
sys.path.insert(0, scripts)
import autoscan
admitted, opened = set(), set()
real_guard = autoscan.hist.guarded_open
def counted(path, mode="rb"):
    admitted.add(Path(path))
    return real_guard(path, mode)
autoscan.hist.guarded_open = counted
def hook(event, args):
    if event == "open" and isinstance(args[0], str):
        opened.add(Path(args[0]))
sys.addaudithook(hook)
rc = autoscan.main(["scan", "--no-exec", "--no-history", "--out", out], home=Path(home), environ={"PATH": ""})
rc2 = autoscan.main(["check", "--against", out], home=Path(home), environ={"PATH": ""})
Path(result).write_text(json.dumps({"rc": [rc, rc2], "opened": [str(p) for p in watched if p in opened],
                                    "unmediated": [str(p) for p in watched if p in opened and p not in admitted]}),
                        encoding="utf-8")
"""


def test_r1_config_t3_settings_and_denylist_reads_all_go_through_guard(tmp_path):
    # R1 第 1 項：homes.discover 讀 OmniKit／T3 設定、privacy_rules 讀私有清單，以前直接 read_text 繞過守門
    home = tmp_path / "home"
    cfg = write(home / ".omnikit" / "config.json", "{}")
    deny = write(home / ".omnikit" / "private-denylist.txt", "zqx-demo\n")
    t3 = write(home / ".t3" / "userdata" / "settings.json", "{}")
    out, res = tmp_path / "out" / "scan.json", tmp_path / "guard.json"
    script = write(tmp_path / "guard_run.py", GUARD_AUDIT)
    r = subprocess.run([sys.executable, "-B", str(script), str(SCRIPTS), str(home), str(out), str(res),
                        str(cfg), str(t3), str(deny)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False)
    assert r.returncode == 0, r.stderr[-2000:]
    data = json.loads(res.read_text(encoding="utf-8"))
    assert data["rc"] == [0, 0]
    assert sorted(data["opened"]) == sorted(map(str, (cfg, t3, deny)))  # 三個都真的讀了
    assert data["unmediated"] == []                                     # 而且每一次都經過 guarded_open
    assert json.loads(out.read_text(encoding="utf-8"))["redaction"]["private"] == 1  # 私有清單有生效


def _link_dir(link: Path, target: Path):
    """建資料夾連結：Windows 用 junction（不需系統管理員權限），其他系統用 symlink。"""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def test_r1_guarded_open_checks_where_links_really_point(tmp_path):
    # R1 第 1 項：名字看起來無害、實際指向憑證資料夾的連結，以前只比對看得到的路徑就放行
    write(tmp_path / "secrets" / "a.json", "{}")
    _link_dir(tmp_path / "plain", tmp_path / "secrets")
    disguised = tmp_path / "plain" / "a.json"
    assert disguised.is_file() and not hist.is_sensitive(disguised)  # 只看名字會放行
    with pytest.raises(hist.SensitivePathError):
        hist.guarded_open(disguised, "rb")
    assert autoscan.read_text(disguised) is None
    with pytest.raises(hist.SensitivePathError):
        hist.guarded_read_text(disguised)
    write(tmp_path / "data" / "ok.json", "{}")  # 指向一般資料夾的連結照常可讀
    _link_dir(tmp_path / "alias", tmp_path / "data")
    with hist.guarded_open(tmp_path / "alias" / "ok.json", "rb") as f:
        assert f.read() == b"{}"


def test_r1_instance_aliases_never_appear_and_codes_are_stable(tmp_path):
    # R1 第 2 項：使用者自取的實例別名（可能含人名、代號）原樣進了統計與報告
    alias = "cl_example-team-alias"
    home = tmp_path / "home"
    write(home / ".t3" / "userdata" / "settings.json", json.dumps({
        "providerInstances": {alias: {"driver": "claudeAgent", "enabled": False},
                              "cl_b": {"driver": "claudeAgent", "enabled": True}},
        "defaultModelSelection": {"instanceId": alias, "model": "claude-opus"},
        "projectSettingsOverrides": {"p": {"textGenerationModelSelection": {"instanceId": alias}}}}))
    write(home / ".t3" / "caches" / "cl_b.json", json.dumps({"models": [{"slug": "claude-opus-5-5"}]}))
    tasks = write(tmp_path / "tasks.json", json.dumps([{"enabled": True, "modelSelection": {"instanceId": alias}}]))
    doc, raw, md = run_scan(home, tmp_path, "--t3-tasks", str(tasks))
    code, code_b = autoscan.instance_code(alias), autoscan.instance_code("cl_b")
    assert autoscan.INSTANCE_CODE_RE.fullmatch(code) and code != code_b
    for s in (alias, "cl_b"):
        assert s not in raw and s not in md
    assert [i["instance"] for i in doc["issues"]] == [code, code, code]  # 預設模型、專案覆寫、排程任務
    assert sorted(x["id"] for x in doc["t3"]["instances"]) == sorted([code, code_b])
    assert f"t3:{code_b}" in doc["models"]["sources"]
    assert f"Claude 實例 {code}" in md
    doc2, _, _ = run_scan(home, tmp_path / "again", "--t3-tasks", str(tasks))  # 同一個實例每次掃描代號相同
    assert [i["instance"] for i in doc2["issues"]] == [i["instance"] for i in doc["issues"]]
    assert autoscan.instance_code("claudeAgent") == "claudeAgent"  # T3 內建預設實例是公開固定名稱，照原名


@pytest.mark.parametrize("name", ["history", "codex"])
def test_r1_home_named_like_a_field_keeps_json_structure(tmp_path, name):
    # R1 第 3 項：家目錄名（＝要遮的登入名）剛好跟欄名同字時，去敏把固定欄名改壞，CLI 寫出壞 JSON 後 KeyError
    home = tmp_path / name
    jl(home / ".claude" / "projects" / "D--x" / "a.jsonl", claude_rows("D:\\" + name, "hi"))
    write(home / ".codex" / "config.toml", 'model = "gpt-6.2-sol"\n')
    out, rep = tmp_path / "out" / "scan.json", tmp_path / "out" / "report.md"
    assert autoscan.main(["scan", "--out", str(out), "--report", str(rep), "--no-exec"], home=home, environ=dict(ENV)) == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert {"history", "accounts", "fingerprint", "rules", "system", "options"} <= set(doc)
    w = doc["history"]["windows"]["60d"]
    assert w["sessions"] == 1 and list(w["projects"]) == ["<已遮蔽>"]  # 資料裡同名的專案照樣遮
    assert doc["accounts"]["families"] == ["claude-code", "codex"]   # 機器比對值不被遮
    assert list(w["permission_modes"]) == ["claude-code:bypassPermissions"]
    assert name not in json.dumps(w, ensure_ascii=False)
    assert "## 建議" in rep.read_text(encoding="utf-8")
    assert autoscan.quick_check(home, dict(ENV), out)[0] is None


def test_r1_provider_and_driver_keys_survive_when_login_name_is_a_provider(tmp_path):
    # R1 第 3 項（突變 R3c 補洞）：登入名剛好是 codex 時，by_provider／by_driver 的列舉鍵不能被遮，
    # 專案名等資料裡同樣的字串照常遮
    home = tmp_path / "codex"
    jl(home / ".claude" / "projects" / "D--x" / "a.jsonl", claude_rows("D:\\codex", "hi"))
    jl(home / ".codex" / "sessions" / "2026" / "12" / "01" / "rollout-a.jsonl",
       codex_rows("D:\\codex", "Please refactor the parser"))
    write(home / ".t3" / "userdata" / "settings.json", json.dumps({"providerInstances": {"cx_a": {"driver": "codex"}}}))
    doc, _, md = run_scan(home, tmp_path)
    w = doc["history"]["windows"]["60d"]
    assert w["by_provider"] == {"claude-code": 1, "codex": 1}
    assert w["permission_modes"] == {"claude-code:bypassPermissions": 1, "codex:on-request/workspace-write": 1}
    assert doc["t3"]["by_driver"] == {"codex": {"enabled": 1, "disabled": 0}}
    assert list(w["projects"]) == ["<已遮蔽>"]
    assert "OpenAI（Codex） 1" in md


def test_r1_one_malformed_transcript_does_not_abort_scan(tmp_path):
    # R1 第 4 項：文字區塊 text 是 null 時 TypeError 中止整次掃描，其他正常對話的統計一起沒了
    home = tmp_path / "home"
    proj = home / ".claude" / "projects" / "example"
    jl(proj / "good.jsonl", [{"type": "user", "message": {"content": "Please show the example."}}])
    jl(proj / "partial.jsonl", [{"type": "user", "message": {"content": [{"type": "text", "text": None}]}}])
    jl(proj / "mixed.jsonl", [{"type": "user", "message": {"content": [{"type": "text", "text": None},
                                                                       {"type": "text", "text": "real words here"}]}}])
    jl(proj / "odd.jsonl", [{"type": "user", "message": {"content": "hello there"}},
                            {"type": "assistant", "message": {"content": 5}}])
    doc, _, md = run_scan(home, tmp_path)
    read = doc["history"]["read"]
    assert read["files"] == 4 and read["format_errors"] == 1 and read["unreadable"] == 0
    # good 與 mixed（null 區塊略過、其餘文字照算）各一場；partial 沒有有效文字；odd 格式不對整場略過並計數
    assert doc["history"]["windows"]["60d"]["sessions"] == 2
    assert "1 個格式不對略過" in md


@pytest.mark.parametrize("damage", ["unknown_models_int", "accounts_list", "old_version", "fingerprint_list",
                                    "truncated"])
def test_r1_quick_check_quiet_when_baseline_is_damaged_or_old(tmp_path, capsys, damage):
    # R1 第 5 項：語法正確但欄位型別錯的基準（unknown_models 是整數）讓 check 丟 TypeError
    home = make_home(tmp_path)
    doc, _, _ = run_scan(home, tmp_path)
    base = tmp_path / "out" / "scan.json"
    settings = home / ".t3" / "userdata" / "settings.json"
    s = json.loads(settings.read_text(encoding="utf-8"))
    s["defaultModelSelection"]["model"] = "gemini-4-other"
    settings.write_text(json.dumps(s), encoding="utf-8")
    assert _check(home, base)  # 對照：完好的基準會抓到這個變動
    fp = doc["fingerprint"]
    if damage == "unknown_models_int":
        fp["unknown_models"] = 1
    elif damage == "accounts_list":
        fp["accounts"] = ["x"]
    elif damage == "old_version":
        fp["version"] = 1
    elif damage == "fingerprint_list":
        doc["fingerprint"] = [1]
    base.write_text("{" if damage == "truncated" else json.dumps(doc), encoding="utf-8")
    capsys.readouterr()
    assert autoscan.main(["check", "--against", str(base)], home=home, environ=dict(ENV)) == 0
    got = capsys.readouterr()
    assert got.out == "" and got.err == ""
    line, why = autoscan.quick_check(home, dict(ENV), base)
    assert line is None and "還沒" in why


def test_r1_quick_check_and_scan_share_cli_account_sources(tmp_path):
    # R1 第 6 項：scan 把 ~/.gemini/antigravity-cli 算成一家帳號，check 的帳號指紋卻沒算，變動漏報
    home = tmp_path / "home"
    write(home / ".codex" / "config.toml", 'model = "gpt-6.2-sol"\n')
    (home / ".gemini").mkdir()  # 只有 ~/.gemini、沒有 CLI 資料夾：兩邊都不算一家
    doc1, _, _ = run_scan(home, tmp_path / "a", "--no-history")
    base = tmp_path / "a" / "out" / "scan.json"
    assert doc1["accounts"]["families"] == ["codex"] and _check(home, base) is None
    (home / ".gemini" / "antigravity-cli").mkdir()
    line = _check(home, base)
    assert line and "帳號實例或啟用狀態" in line and "\n" not in line
    doc2, _, _ = run_scan(home, tmp_path / "b", "--no-history")
    assert doc2["accounts"]["families"] == ["antigravity", "codex"]
    assert doc1["fingerprint"]["accounts"] != doc2["fingerprint"]["accounts"]
    assert _check(home, tmp_path / "b" / "out" / "scan.json") is None


def test_r1_mixed_permission_modes_count_once_and_do_not_widen(tmp_path):
    # R1 第 7 項：同一場換過三種權限模式被拆成三場，報告據此建議「大多放手」
    home = tmp_path / "home"
    jl(home / ".claude" / "projects" / "example" / "session.jsonl",
       [{"type": "user", "permissionMode": m, "message": {"content": "Please show the example."}}
        for m in ("bypassPermissions", "dontAsk", "default")])
    doc, _, md = run_scan(home, tmp_path)
    w = doc["history"]["windows"]["30d"]
    assert w["sessions"] == 1 and w["permission_modes"] == {"claude-code:（混合）": 1}
    r = _rec(autoscan_report.build(doc), "autonomy")[0]
    assert r["text"].startswith("agent 自主程度設成專案內直接做") and "大多放手" not in md
    assert "另有 1 場中途換過權限模式，不計入" in r["basis"]
    doc_many, _, _ = run_scan(make_home(tmp_path / "m"), tmp_path / "m")  # 一般情況：每場剛好算一次
    w_many = doc_many["history"]["windows"]["30d"]
    assert sum(w_many["permission_modes"].values()) == w_many["sessions"]


# ---------- R2 跨家審查回歸（2026-12-08，四項） ----------
# 登入名去敏是不分大小寫的子字串替換。下面這些登入名各自是某個程式固定列舉的子字串：
# codex／ant／claude（內建實例名）、han／unknown（語言碼）、ted／read／dan／don（權限模式）、ash（shell）、
# tsx（副檔名）、kit（OmniKit skill）、sol／neon（路由表模型名）。資料本身完全不含這些字。
R2_LOGINS = ["codex", "ant", "claude", "han", "unknown", "ted", "read", "dan", "don", "ash", "tsx", "kit", "sol", "neon"]
R2_BASE_LOGIN = "zqxbase"


def _fake_bin(root: Path) -> str:
    """PATH 上放幾個空的假執行檔，讓 system.shells 有東西（--no-exec 不會真的執行）。"""
    b = root / "bin"
    b.mkdir(parents=True, exist_ok=True)
    for n in ("bash", "pwsh", "cmd", "git", "uv"):
        for name in (n + ".exe", n):
            f = b / name
            f.write_bytes(b"")
            f.chmod(0o755)
    return str(b)


def _r2_claude(cwd, text, mode, edits=(), skill=None):
    content = [{"type": "tool_use", "name": "Read", "input": {"file_path": "q.txt"}},
               {"type": "tool_use", "name": "Bash", "input": {"command": "x"}}]
    content += [{"type": "tool_use", "name": "Edit", "input": {"file_path": f"D:\\zq1\\src\\q{i}{e}"}}
                for i, e in enumerate(edits)]
    if skill:
        content.append({"type": "tool_use", "name": "Skill", "input": {"skill": skill}})
    return [{"type": "user", "cwd": cwd, "permissionMode": mode, "message": {"content": text}},
            {"type": "assistant", "cwd": cwd, "requestedModel": "claude-opus-5-5", "message": {"content": content}}]


def _r2_codex(cwd, approval, sandbox):
    tc = {"model": "gpt-6.2-sol", "approval_policy": approval}
    if sandbox:
        tc["sandbox_policy"] = {"type": sandbox}
    return [{"type": "session_meta", "payload": {"cwd": cwd, "originator": "codex_cli_rs"}},
            {"type": "turn_context", "payload": tc},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Please run the tests"}}]


def _r2_home(home: Path) -> Path:
    """固定列舉都會出現的假電腦；只有一個專案資料夾名含登入名（D:\\<登入名>-proj），證明去敏照常生效。"""
    cl = home / ".claude" / "projects" / "a"
    jl(cl / "s1.jsonl", _r2_claude("D:\\zq1", "這個設定請幫我確認一下", "default", (".tsx", ".css"), "omnikit-setup"))
    jl(cl / "s2.jsonl", _r2_claude("D:\\zq1", "这个设置请帮我确认一下", "acceptEdits", (".vue", ".html"), "omnikit-mobile-web"))
    jl(cl / "s3.jsonl", _r2_claude("D:\\zq2", "Please fix the build", "bypassPermissions", (".jsx", ".py"), "omnikit-verify"))
    jl(cl / "s4.jsonl", _r2_claude("D:\\zq2", "このファイルを確認してください", "plan", (".md",), "omnikit-handoff"))
    jl(cl / "s5.jsonl", _r2_claude("D:\\" + home.name + "-proj", "확인해 주세요", "dontAsk", (".toml",), "omnikit-mem"))
    jl(cl / "s6.jsonl", [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "x"}}]}}])  # 沒有使用者文字 → 語言 unknown、模式（未知）
    jl(cl / "s7.jsonl", _r2_claude("D:\\zq3", "mix", "default") + _r2_claude("D:\\zq3", "mix", "plan")[:1])
    write(home / ".claude" / "settings.json", json.dumps({"model": "claude-opus-5-5"}))
    write(home / ".claude" / "CLAUDE.md", "rules\n")
    cx = home / ".codex"
    for i, (a, s) in enumerate([("untrusted", "workspace-write"), ("on-request", "read-only"),
                                ("never", "danger-full-access"), ("on-request", "workspace-write"), ("future-x", None)]):
        jl(cx / "sessions" / "2026" / "12" / "01" / f"r{i}.jsonl", _r2_codex("D:\\zq4", a, s))
    write(cx / "config.toml", 'model = "gpt-6.2-sol"\napproval_policy = "on-request"\nsandbox_mode = "workspace-write"\n')
    write(cx / "AGENTS.md", "rules\n")
    write(cx / "models_cache.json", json.dumps({"models": [{"slug": "gpt-6.2-sol"}]}))
    jl(home / ".gemini" / "antigravity-cli" / "brain" / "c1" / ".system_generated" / "logs" / "transcript.jsonl",
       [{"type": "USER_INPUT", "content": "<USER_REQUEST>請修這個元件</USER_REQUEST>\nworking directory: D:\\zq5"},
        {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon", "tool_calls": [
            {"name": "write_file", "args": {"Path": "D:\\zq5\\a.vue"}}, {"name": "run_command", "args": {}}]}])
    write(home / ".gemini" / "GEMINI.md", "# r\n")
    write(home / ".t3" / "userdata" / "settings.json", json.dumps({
        "providerInstances": {"codex": {"driver": "codex", "enabled": False},
                              "antigravity": {"driver": "antigravity", "enabled": True},
                              "claudeAgent": {"driver": "claudeAgent", "enabled": True},
                              "zq_inst": {"driver": "antigravity", "enabled": True}},
        "defaultModelSelection": {"instanceId": "codex", "model": "gpt-6.2-sol"},
        "textGenerationModelSelection": {"instanceId": "claudeAgent", "model": "claude-sonnet-5-5"}}))
    caches = home / ".t3" / "caches"
    write(caches / "antigravity.json", json.dumps({"models": [{"slug": "gemini-4-neon"}, {"slug": "gemini-4-carbon"}]}))
    write(caches / "claudeAgent.json", json.dumps({"models": [{"slug": "claude-opus-5-5"}]}))
    write(caches / "zq_inst.json", json.dumps({"models": [{"slug": "gemini-4-hydrogen"}]}))
    return home


def _r2_scan(tmp: Path, login: str):
    home = _r2_home(tmp / login / login)
    env = {"PATH": _fake_bin(tmp / login), "USERNAME": login, "USER": login}
    out, rep = tmp / login / "scan.json", tmp / login / "report.md"
    assert autoscan.main(["scan", "--out", str(out), "--report", str(rep), "--no-exec"], home=home, environ=env) == 0
    return json.loads(out.read_text(encoding="utf-8")), rep.read_text(encoding="utf-8"), home, env


def _r2_comparable(doc, md):
    """拿掉每次都會變的（時間、耗時、紀錄檔位元組數：專案路徑含登入名，長度跟著變）與本來就該照外部字串去敏的
    （帳號指紋含設定目錄實際路徑、硬體名、OS 版本字串）。"""
    doc = json.loads(json.dumps(doc))
    for k in ("generated_at", "elapsed_seconds", "redaction"):
        doc.pop(k)
    for k in ("seconds", "bytes"):
        doc["history"]["read"].pop(k)
    for k in ("at", "accounts", "combined"):
        doc["fingerprint"].pop(k)
    for k in ("cpu", "gpus", "disk"):
        doc["system"].pop(k)
    doc["system"]["os"] = {k: doc["system"]["os"][k] for k in ("system", "arch")}
    lines = [ln for ln in md.splitlines()
             if not ln.startswith(("- 產生時間", "- 電腦：", "- 這次讀了"))
             and not re.search(r"先清出磁碟空間（對話紀錄與 worktree 會越來越大）.*家目錄所在磁碟剩 \d+(?:\.\d+)? GB，低於 \d+ GB", ln)]
    return doc, lines


@pytest.fixture(scope="module")
def r2_baseline(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("r2base")
    doc, md, _, _ = _r2_scan(tmp, R2_BASE_LOGIN)
    return doc, md


def test_r2_baseline_home_exercises_every_fixed_vocabulary(r2_baseline):
    # 對照組本身要真的用到每一類固定列舉，下一個測試的「跟對照組一樣」才有意義
    doc, md = r2_baseline
    w = doc["history"]["windows"]["30d"]
    assert {i["id"] for i in doc["t3"]["instances"]} >= {"codex", "antigravity", "claudeAgent"}
    assert doc["issues"][0]["instance"] == "codex" and "t3:antigravity" in doc["models"]["sources"]
    assert set(w["languages"]["sessions"]) >= {"zh-Hant", "zh-Hans", "ja", "ko", "en", "unknown"}
    assert set(w["permission_modes"]) >= {"claude-code:dontAsk", "claude-code:（未知）", "claude-code:（混合）",
                                          "codex:untrusted/workspace-write", "codex:on-request/read-only",
                                          "codex:never/danger-full-access", "codex:future-x/?"}
    assert {"bash", "pwsh", "cmd"} <= set(doc["system"]["shells"])
    assert ".tsx" in w["edited_file_types"]["sessions"] and "omnikit-setup" in w["skills"]
    assert "gpt-6.2-sol" in doc["models"]["available"] and "<已遮蔽>-proj" in w["projects"]
    assert "Codex 實例 codex" in md and "omnikit-setup 1 次" in md and ".tsx 1 場" in md


@pytest.mark.parametrize("login", R2_LOGINS)
def test_r2_fixed_vocabulary_is_identical_whatever_the_login_name(tmp_path, r2_baseline, login):
    # R2 第 1 項：同一份資料只換登入名，統計與報告要跟對照組一模一樣；含登入名的專案名照樣遮
    doc, md, _, _ = _r2_scan(tmp_path, login)
    base_doc, base_lines = _r2_comparable(*r2_baseline)
    got_doc, got_lines = _r2_comparable(doc, md)
    assert got_doc == base_doc
    assert got_lines == base_lines
    assert "<已遮蔽>-proj" in doc["history"]["windows"]["30d"]["projects"]


@pytest.mark.parametrize("login,kind,mode,expect", [
    ("ted", "codex", ("untrusted", "workspace-write"), "每步先問（cautious）"),
    ("read", "codex", ("on-request", "read-only"), "每步先問（cautious）"),
    ("dan", "codex", ("never", "danger-full-access"), "大多放手（hands-off）"),
    ("don", "claude", "dontAsk", "大多放手（hands-off）"),
])
def test_r2_permission_mode_names_survive_login_names_and_keep_direction(tmp_path, login, kind, mode, expect):
    # R2 第 1 項（審查重現原案）：登入名改寫權限模式後，100% 每步先問被放寬成專案內直接做
    home = tmp_path / login
    if kind == "codex":
        jl(home / ".codex" / "sessions" / "2026" / "12" / "01" / "r.jsonl", _r2_codex("D:\\zq", *mode))
        label = f"codex:{mode[0]}/{mode[1]}"
    else:
        jl(home / ".claude" / "projects" / "p" / "s.jsonl",
           [{"type": "user", "cwd": "D:\\zq", "permissionMode": mode, "message": {"content": "Please run tests."}}])
        label = f"claude-code:{mode}"
    doc, _, _ = run_scan(home, tmp_path)
    assert doc["history"]["windows"]["30d"]["permission_modes"] == {label: 1}
    r = _rec(autoscan_report.build(doc), "autonomy")[0]
    assert r["text"] == f"agent 自主程度設成{expect}" and f"100%：{label} 1" in r["basis"]


@pytest.mark.parametrize("login", ["han", "unknown"])
def test_r2_language_codes_survive_login_names(tmp_path, login):
    # R2 第 1 項：zh-Hant 被 han 改成 zh-<已遮蔽>t、unknown 被遮後繞過過濾，報告建議「回覆語言設成 <已遮蔽>」
    home = tmp_path / login
    jl(home / ".claude" / "projects" / "p" / "a.jsonl",
       [{"type": "user", "cwd": "D:\\zq", "message": {"content": "這個設定請幫我確認一下"}}])
    jl(home / ".claude" / "projects" / "p" / "b.jsonl", [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]}}])
    doc, _, md = run_scan(home, tmp_path)
    assert doc["history"]["windows"]["30d"]["languages"]["sessions"] == {"zh-Hant": 1, "unknown": 1}
    r = _rec(autoscan_report.build(doc), "language")[0]
    assert r["text"] == "回覆語言設成 zh-TW（繁體中文），回覆精簡" and "<已遮蔽>" not in md


@pytest.mark.parametrize("damage", ["catalog_models_int", "catalog_models_junk", "catalog_config_list",
                                    "tasks_instance_list", "tasks_instance_dict", "tasks_model_list",
                                    "tasks_selection_json_deep", "t3_settings_deep", "t3_driver_list",
                                    "omnikit_config_deep", "claude_settings_deep", "codex_toml_deep"])
def test_r2_malformed_external_json_never_crashes_scan_or_check(tmp_path, capsys, damage):
    # R2 第 2 項：外部 JSON／TOML 欄位型別不對或巢狀極深時 TypeError／RecursionError 讓 scan 與開場 check 中止
    home = tmp_path / "home"
    write(home / ".claude" / "settings.json", json.dumps({"model": "claude-opus-5-5"}))
    write(home / ".codex" / "config.toml", 'model = "gpt-6.2-sol"\n')
    write(home / ".t3" / "userdata" / "settings.json", json.dumps({
        "providerInstances": {"ag_old": {"driver": "antigravity", "enabled": False}}}))
    base = tmp_path / "base.json"
    assert autoscan.main(["scan", "--no-exec", "--no-history", "--out", str(base)], home=home, environ=dict(ENV)) == 0
    deep = "[" * 100_000
    catalog = home / ".claude" / "cache" / "model-catalog" / "a-cc.json"
    tasks = None
    if damage.startswith("catalog_"):
        cfg = {"catalog_models_int": {"models": 123}, "catalog_models_junk": {"models": ["x", 5, {"id": 7}]},
               "catalog_config_list": [1]}[damage]
        write(catalog, json.dumps({"catalog": {"config": cfg, "state": {"model": "claude-opus-5-5"}}}))
    elif damage.startswith("tasks_"):
        sel = {"tasks_instance_list": {"modelSelection": {"instanceId": ["bad"], "model": "x"}},
               "tasks_instance_dict": {"modelSelection": {"instanceId": {"a": 1}, "model": "x"}},
               "tasks_model_list": {"modelSelection": {"instanceId": "ag_old", "model": [1]}},
               "tasks_selection_json_deep": {"model_selection_json": deep}}[damage]
        tasks = write(tmp_path / "tasks.json", json.dumps([{"enabled": True, **sel}]))
    else:
        target, text = {"t3_settings_deep": (home / ".t3" / "userdata" / "settings.json", deep),
                        "t3_driver_list": (home / ".t3" / "userdata" / "settings.json",
                                           json.dumps({"providerInstances": {"x": {"driver": ["a"]}}})),
                        "omnikit_config_deep": (home / ".omnikit" / "config.json", deep),
                        "claude_settings_deep": (home / ".claude" / "settings.json", deep),
                        "codex_toml_deep": (home / ".codex" / "config.toml", "a = " + deep)}[damage]
        write(target, text)
    out = tmp_path / "scan.json"
    args = ["scan", "--no-exec", "--no-history", "--out", str(out)] + (["--t3-tasks", str(tasks)] if tasks else [])
    assert autoscan.main(args, home=home, environ=dict(ENV)) == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    if damage == "tasks_model_list":  # 實例照報（停用），型別不對的模型名當作沒寫
        assert [(i["instance"], i["model"]) for i in doc["issues"]] == [(autoscan.instance_code("ag_old"), None)]
    if damage in ("tasks_instance_list", "tasks_instance_dict"):
        assert doc["issues"] == [] and doc["scheduled_tasks"]["t3"]["with_instance"] == 0
    capsys.readouterr()
    assert autoscan.main(["check", "--against", str(base)], home=home, environ=dict(ENV)) == 0
    assert capsys.readouterr().out.count("\n") <= 1  # 安靜或一行，不丟 traceback


def test_r2_report_command_on_malformed_scan_json_fails_cleanly(tmp_path, capsys):
    # R2 第 2 項巡檢：report --scan 讀的統計檔也是外部輸入，欄位型別不對時回 2 並說明，不丟 traceback
    bad = write(tmp_path / "scan.json", json.dumps({"schema": autoscan.SCHEMA, "issues": [1]}))
    assert autoscan.main(["report", "--scan", str(bad)], home=tmp_path, environ=dict(ENV)) == 2
    assert "格式不對" in capsys.readouterr().err


def test_r2_redacted_keys_that_collide_are_summed_not_overwritten(tmp_path):
    # R2 第 3 項（審查重現原案）：兩個不同的專案名／driver 去敏後都變成 <已遮蔽>，後一筆蓋掉前一筆
    home = tmp_path / "home"
    for i in range(5):
        jl(home / ".claude" / "projects" / "p1" / f"a{i}.jsonl",
           [{"type": "user", "cwd": "D:\\alice@example.org", "permissionMode": "default", "message": {"content": "hi"}}])
    jl(home / ".claude" / "projects" / "p2" / "b0.jsonl",
       [{"type": "user", "cwd": "D:\\bob@example.org", "permissionMode": "default", "message": {"content": "hi"}}])
    write(home / ".t3" / "userdata" / "settings.json", json.dumps({"providerInstances": {
        "c1": {"driver": "a@example.org"}, "c2": {"driver": "a@example.org"},
        "c3": {"driver": "b@example.org", "enabled": False}}}))
    doc, raw, _ = run_scan(home, tmp_path)
    w = doc["history"]["windows"]["30d"]
    assert w["sessions"] == 6 and w["projects"] == {"<已遮蔽>": 6}
    assert sum(w["projects"].values()) + w["projects_other_sessions"] == w["sessions"]
    assert doc["t3"]["by_driver"] == {"<已遮蔽>": {"enabled": 2, "disabled": 1}}
    assert doc["accounts"]["instances_total"] == 3 and "example.org" not in raw


def test_r2_sanitize_merges_collisions_in_counts_shares_and_nested_rows():
    # R2 第 3 項：直接驗 sanitize：計數相加、比例相加、巢狀列逐欄相加；加總後照多到少重排
    def redact(s):
        return "<已遮蔽>" if s.startswith("zq") else s

    w = {"projects": {"zq1": 2, "keep": 4, "zq2": 3}, "languages": {"share": {"zq-a": 0.25, "zq-b": 0.5, "en": 0.25}},
         "permission_modes": {"codex:zq1/workspace-write": 1, "codex:zq2/workspace-write": 2}}
    doc = {"history": {"windows": {"30d": w}},
           "t3": {"by_driver": {"zq-a": {"enabled": 1, "disabled": 0}, "zq-b": {"enabled": 0, "disabled": 2}}}}
    got = autoscan.sanitize(doc, redact)
    gw = got["history"]["windows"]["30d"]
    assert list(gw["projects"].items()) == [("<已遮蔽>", 5), ("keep", 4)]
    assert gw["languages"]["share"] == {"<已遮蔽>": 0.75, "en": 0.25}
    assert gw["permission_modes"] == {"codex:<已遮蔽>/workspace-write": 3}
    assert got["t3"]["by_driver"] == {"<已遮蔽>": {"enabled": 1, "disabled": 2}}
    # 加總後變成最多的那一個要排到最前面（報告的「用最多的工具」照順序取前幾名）
    tools = autoscan.sanitize({"history": {"windows": {"30d": {"tools": {"Read": 4, "zq1": 2, "zq2": 3}}}}}, redact)
    assert list(tools["history"]["windows"]["30d"]["tools"].items()) == [("<已遮蔽>", 5), ("Read", 4)]


@pytest.mark.parametrize("label,bucket", [
    ("codex:future-strict-mode/?", None), ("codex:on-request/?", None), ("codex:?/workspace-write", None),
    ("codex:granular/danger-full-access", None), ("codex:custom/workspace-write", None),
    ("codex:on-request/future-sandbox", None), ("claude-code:somethingNew", None), ("antigravity:auto", None),
    ("codex:on-request/workspace-write", "balanced"), ("codex:on-failure/workspace-write", "balanced"),
    ("codex:never/workspace-write", "balanced"), ("codex:untrusted/workspace-write", "cautious"),
    ("codex:on-request/read-only", "cautious"), ("codex:never/danger-full-access", "hands-off"),
    ("claude-code:dontAsk", "hands-off"), ("claude-code:acceptEdits", "balanced"), ("claude-code:plan", "cautious"),
])
def test_r2_codex_modes_are_classified_only_from_a_whitelist(label, bucket):
    # R2 第 4 項：Codex 不認得或缺欄的模式以前一律算成 balanced
    assert autoscan_report.mode_bucket(label) == bucket


def test_r2_unknown_codex_mode_is_not_counted_as_a_known_mode(tmp_path):
    # R2 第 4 項（審查重現原案）：只有 approval_policy=future-strict-mode 的一場，被當成「已知權限模式 1 場、100% balanced」
    home = tmp_path / "home"
    jl(home / ".codex" / "sessions" / "2026" / "12" / "01" / "u.jsonl", _r2_codex("D:\\zq", "future-strict-mode", None))
    doc, _, _ = run_scan(home, tmp_path)
    assert doc["history"]["windows"]["30d"]["permission_modes"] == {"codex:future-strict-mode/?": 1}
    r = _rec(autoscan_report.build(doc), "autonomy")[0]
    assert "已知權限模式的對話 0 場，照預設" in r["basis"]


def test_r2_scan_output_does_not_depend_on_directory_listing_order(tmp_path, r2_baseline, monkeypatch):
    # CI 的 Linux runner 抓到的：Linux 列目錄不照字母排，同分的副檔名先後跟著變，報告的前端前 4 名會換掉 .tsx
    orig = Path.glob
    monkeypatch.setattr(Path, "glob", lambda self, pattern, *a, **k: iter(sorted(orig(self, pattern, *a, **k),
                                                                                    reverse=True)))
    doc, md, _, _ = _r2_scan(tmp_path, R2_BASE_LOGIN)
    assert _r2_comparable(doc, md) == _r2_comparable(*r2_baseline)
    assert ".tsx 1 場" in md and ".css 1 場" in md


# ---------- R3 跨家審查回歸（2026-12-08，兩項加三項順手） ----------
R3_PUB = frozenset({"claude-opus-5-5", "claude-sonnet-5-5", "gemini-4-neon", "gpt-6.2-sol"})


@pytest.mark.parametrize("value,kept", [
    ("claude-opus-5-5", True), ("claude-opus-5-5[1m]", True), ("claude-opus-5-5[200k]", True),
    ("Gemini-4-Neon-xhigh", True), ("gpt-6.2-sol", True),
    ("claude-opus-5-5[sk-ant-api03-zq]", False), ("claude-opus-5-5[zq@corp.example]", False),
    ("gpt-6.2-sol[C:\\Users\\zq\\secret]", False), ("gemini-4-neon[ZQ-PRIVATE]", False),
    ("claude-opus-5-5[1m][zq]", False), ("claude-opus-5-5 zq", False), (" claude-opus-5-5", False),
    ("custom-model[1m]", False),
])
def test_r3_public_model_whitelist_takes_only_the_bare_name_plus_context_suffix(value, kept):
    # R3 第 1 項：norm_model 會丟掉結尾任何 [...]，以前括號裡的金鑰、信箱、路徑跟著路由表模型名一起免去敏
    assert autoscan._is_public_model(value, R3_PUB) is kept


def test_r3_model_fields_redact_whatever_is_inside_brackets():
    # R3 第 1 項：4 個模型欄位（T3 選擇、問題、CLI 預設模型、各場用的模型）括號裡的字照常去敏，純模型名照樣保留
    def redact(s):
        return s.replace("zq-secret", "<已遮蔽>").replace("opus", "<已遮蔽>")

    bad = "claude-opus-5-5[zq-secret]"
    doc = {"t3": {"selections": [{"model": bad}]}, "issues": [{"model": bad}],
           "agents": {"claude-code": {"config_dirs": [{"default_model": bad}]}},
           "history": {"windows": {"30d": {"models_used_sessions": {bad: 2, "claude-opus-5-5[1m]": 1}}}}}
    got = autoscan.sanitize(doc, redact, public_models=R3_PUB)
    raw = json.dumps(got, ensure_ascii=False)
    assert "zq-secret" not in raw and raw.count("claude-<已遮蔽>-5-5[<已遮蔽>]") == 4
    assert got["history"]["windows"]["30d"]["models_used_sessions"] == {"claude-<已遮蔽>-5-5[<已遮蔽>]": 2,
                                                                         "claude-opus-5-5[1m]": 1}


def test_r3_bracketed_secrets_in_model_names_never_reach_scan_or_report(tmp_path):
    # R3 第 1 項（審查重現原案）：路由表模型名後面接 [金鑰／信箱／路徑／私有清單字]，統計與報告第 1 行原樣外洩
    key = "sk-" + "ant-api03-" + "R3CANARYKEY1234567890"
    home = tmp_path / "zqxhiddenuser"
    write(home / ".omnikit" / "private-denylist.txt", "ZQX-PRIVATE-DENY-9911\n")
    write(home / ".t3" / "userdata" / "settings.json", json.dumps({
        "providerInstances": {"ag_off": {"driver": "antigravity", "enabled": False}},
        "defaultModelSelection": {"instanceId": "ag_off", "model": f"claude-opus-5-5[{key}]"}}))
    write(home / ".claude" / "settings.json", json.dumps({"model": "claude-opus-5-5[alice.zqleak@corp.example]"}))
    write(home / ".codex" / "config.toml", 'model = "gpt-6.2-sol[C:\\\\Users\\\\zqxhiddenuser\\\\hidden]"\n')
    jl(home / ".claude" / "projects" / "p" / "s1.jsonl", [
        {"type": "user", "cwd": "D:\\proj", "message": {"content": "hello"}},
        {"type": "assistant", "requestedModel": "gemini-4-neon[ZQX-PRIVATE-DENY-9911]", "message": {"content": []}}])
    tasks = write(tmp_path / "tasks.json", json.dumps([{"enabled": True, "modelSelection": {
        "instanceId": "ag_off", "model": "claude-sonnet-5-5[bob.taskleak@corp.example]"}}]))
    doc, raw, md = run_scan(home, tmp_path, "--t3-tasks", str(tasks))
    for canary in (key, "alice.zqleak", "bob.taskleak", "zqxhiddenuser", "ZQX-PRIVATE-DENY-9911"):
        assert canary not in raw and canary not in md
    assert doc["history"]["windows"]["30d"]["models_used_sessions"] == {"gemini-4-neon[<已遮蔽>]": 1}
    assert len(doc["issues"]) == 2 and "Antigravity 實例 inst-" in md


def _r3_seed_home(home: Path):
    """R3 重現的資料：同一場改 6 種副檔名、用 6 個模型（全部同分），另兩場各改一個 .tsx。"""
    rows = [{"type": "user", "cwd": "D:\\proj", "message": {"content": "請改前端"}}]
    for i, ext in enumerate((".tsx", ".css", ".html", ".jsx", ".vue", ".scss")):
        rows.append({"type": "assistant", "requestedModel": f"model-tier-{i}", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {"file_path": f"D:\\proj\\f{i}{ext}"}}]}})
    jl(home / ".claude" / "projects" / "p" / "s1.jsonl", rows)
    for i, name in enumerate(("a.tsx", "b.tsx"), 2):
        jl(home / ".claude" / "projects" / "p" / f"s{i}.jsonl", [
            {"type": "user", "cwd": "D:\\proj", "message": {"content": "改樣式"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Edit", "input": {"file_path": f"D:\\proj\\{name}"}}]}}])


def test_r3_scan_output_is_identical_across_hash_seeds(tmp_path):
    # R3 第 2 項（審查重現原案）：每場的副檔名、模型以前先轉成 set 再加總；set 的順序跟著每個行程的雜湊種子變，
    # 同一份資料每次掃描的鍵順序與報告的前端前 4 名都可能不同。雜湊種子只能在行程啟動時設，所以用子行程跑
    home = tmp_path / "zqxseed"
    _r3_seed_home(home)
    base = {k: os.environ[k] for k in ("SYSTEMROOT", "COMSPEC") if k in os.environ}
    seen = set()
    for seed in ("1", "2", "3", "42"):
        out, rep = tmp_path / f"scan_{seed}.json", tmp_path / f"rep_{seed}.md"
        env = {**base, "PATH": _fake_bin(tmp_path), "PYTHONHASHSEED": seed, "PYTHONUTF8": "1",
               "PYTHONDONTWRITEBYTECODE": "1", "OMNIKIT_AUTOSCAN_HOME": str(home), "USERPROFILE": str(home),
               "HOME": str(home), "USERNAME": home.name, "USER": home.name}
        r = subprocess.run([sys.executable, "-B", str(SCRIPTS / "autoscan.py"), "scan", "--no-exec",
                            "--out", str(out), "--report", str(rep)],
                           env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=120, check=False)
        assert r.returncode == 0, r.stderr[-2000:]
        w = json.loads(out.read_text(encoding="utf-8"))["history"]["windows"]["30d"]
        fe = tuple(ln for ln in rep.read_text(encoding="utf-8").splitlines() if "手機網頁 skill" in ln)
        seen.add((tuple(w["edited_file_types"]["sessions"]), tuple(w["models_used_sessions"]), fe))
    assert len(seen) == 1
    (exts, models, fe), = seen
    assert exts == (".tsx", ".css", ".html", ".jsx", ".scss", ".vue")  # 同分照字母
    assert models == tuple(f"model-tier-{i}" for i in range(6))
    assert "（.tsx 3 場，.css 1 場，.html 1 場，.jsx 1 場）" in fe[0]


def test_r3_claude_catalog_pick_does_not_depend_on_listing_order(tmp_path, monkeypatch):
    # R3 第 2 項同類：兩個模型目錄快取修改時間相同時，選哪個檔以前跟著列檔順序
    cat = tmp_path / "cfg" / "cache" / "model-catalog"
    for name, mid in (("a-cc.json", "claude-opus-5-5"), ("b-cc.json", "claude-sonnet-5-5")):
        p = write(cat / name, json.dumps({"catalog": {"config": {"models": [{"id": mid}]}, "state": {"model": mid}}}))
        os.utime(p, (1_700_000_000, 1_700_000_000))
    first = autoscan.claude_catalog(tmp_path / "cfg")
    orig = Path.glob
    monkeypatch.setattr(Path, "glob", lambda self, pattern, *a, **k: iter(sorted(orig(self, pattern, *a, **k),
                                                                                    reverse=True)))
    assert autoscan.claude_catalog(tmp_path / "cfg") == first == (["claude-opus-5-5"], "claude-opus-5-5")


def test_r3_report_command_on_overflowing_number_fails_cleanly(tmp_path, capsys):
    # R3 順手：手改的統計檔有 1e309（json 讀成 inf），報告的 int() 以前丟 OverflowError
    home = tmp_path / "home"
    jl(home / ".claude" / "projects" / "p" / "s.jsonl", [{"type": "user", "cwd": "D:\\zq", "message": {"content": "hi"}}])
    doc, _, _ = run_scan(home, tmp_path)
    doc["history"]["windows"]["30d"]["sessions"] = "__BIG__"
    bad = write(tmp_path / "big.json", json.dumps(doc, ensure_ascii=False).replace('"__BIG__"', "1e309"))
    assert autoscan.main(["report", "--scan", str(bad)], home=tmp_path, environ=dict(ENV)) == 2
    assert "格式不對" in capsys.readouterr().err


@pytest.mark.parametrize("value,kept", [
    ("zh-TW", True), ("en-US", True), ("zh-Hant-TW", True), ("es-419", True),
    ("sk-ant-api03", False), ("api-key12345-prod", False), ("bob", False), ("zh_TW", False), ("zh-TW-zq", False),
])
def test_r3_system_locale_keeps_only_language_region_codes(value, kept):
    # R3 順手：LOCALE_RE 以前也放行 sk-ant-api03 這類字（端到端只來自 OS API，直接呼叫 sanitize 才碰得到）
    got = autoscan.sanitize({"system": {"locale": value}}, lambda s: "<已遮蔽>")["system"]["locale"]
    assert got == (value if kept else "<已遮蔽>")


def test_r3_antigravity_permission_preset_enum_survives_login_names():
    # R3 順手：登入名剛好是列舉值的子字串（例如 turbo）時，以前會把 Antigravity 的權限預設值遮壞
    def redact(s):
        return s.replace("TURBO", "<已遮蔽>").replace("zq", "<已遮蔽>")

    def preset(v):
        doc = {"agents": {"antigravity": {"permission_preset": v}}}
        return autoscan.sanitize(doc, redact)["agents"]["antigravity"]["permission_preset"]

    assert preset("AGENT_PERMISSION_PRESET_TURBO") == "AGENT_PERMISSION_PRESET_TURBO"
    assert preset("zq-custom") == "<已遮蔽>-custom"
