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
    doc, _, md = run_scan(make_home(tmp_path), tmp_path)
    assert [(i["where"], i["instance"], i["problem"]) for i in doc["issues"]] == [("T3 預設模型", "ag_old", "disabled")]
    assert "修正：T3 預設模型指向已停用的實例 ag_old" in md
    assert "ag_old 的 enabled=false" in md


def test_missing_instance_and_scheduled_task_on_disabled_instance_are_reported(tmp_path):
    home = make_home(tmp_path, default_instance="ag_gone")
    tasks = write(tmp_path / "tasks.json", json.dumps([
        {"enabled": True, "model_selection_json": json.dumps({"instanceId": "ag_old", "model": "gemini-4-neon"})},
        {"enabled": False, "modelSelection": {"instanceId": "ag_old"}},
        {"enabled": True, "modelSelection": {"instanceId": "ag_main"}}]))
    doc, _, md = run_scan(home, tmp_path, "--t3-tasks", str(tasks))
    got = [(i["where"], i["instance"], i["problem"]) for i in doc["issues"]]
    assert got == [("T3 預設模型", "ag_gone", "missing"), ("T3 排程任務第 1 個", "ag_old", "disabled")]
    assert doc["scheduled_tasks"]["t3"]["tasks"] == 3 and doc["scheduled_tasks"]["t3"]["enabled"] == 2
    assert "找不到 ag_gone" in md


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
