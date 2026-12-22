"""omnikit-mem 預設層：單一指令、三步檢索、開場注入、踩坑與收尾摘要、已取代與忘掉、寫入時機、盲審隔離、健檢來回測試。"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import claude_allow
import codex_hooks
import doctor
import mem
import mem_gate
import mem_hook
import mem_notes
import mem_search
import omnikit_mem
import sync
import t3_watch

# 真實的家目錄與狀態目錄：在任何 fixture 改環境變數之前先記下來，只拿來「讀」，確認測試沒有寫進去
REAL_HOME = Path.home()
REAL_STATE = Path(os.environ.get("OMNIKIT_STATE_DIR") or (REAL_HOME / ".omnikit"))

LINE_RE = re.compile(r"^\d+\. (\S+)｜(\d{4}-\d{2}-\d{2})｜(決策|踩坑|摘要|對話|交接|報告|規格)(@\S+?)?(［已取代[^］]*］)?(〔未驗證，用前先查〕)?｜.+$")


@pytest.fixture(autouse=True)
def _isolate_sys_temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pytest 的 tmp_path 在系統暫存區底下；把測試用的暫存根改指 tmp_path/sys_temp，不放寬正式的 G3 規則。"""
    fake_temp = tmp_path / "sys_temp"
    fake_temp.mkdir(exist_ok=True)
    roots = [mem_gate._norm_raw(fake_temp), mem_gate._norm_real(fake_temp)]
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: roots)


def _real_mem_fingerprint() -> tuple[str, tuple[str, ...]]:
    """真實記憶目錄的指紋：專案登記檔的 SHA-256 與最上層的項目清單（只讀）。"""
    mem_dir = REAL_STATE / "mem"
    reg = mem_dir / "projects.json"
    digest = hashlib.sha256(reg.read_bytes()).hexdigest() if reg.is_file() else ""
    return digest, (tuple(sorted(p.name for p in mem_dir.iterdir())) if mem_dir.is_dir() else ())


def _entries(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*")) if root.is_dir() else []


@pytest.fixture(autouse=True)
def _no_test_touches_the_real_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """護欄：這個檔案裡任何測試都不准寫到真實的家目錄或狀態目錄。

    hook 與指令沒帶 env／state_dir／home 時會退回「環境變數與家目錄」。這裡把那兩個預設值導到 tmp_path 底下的
    誘餌資料夾：漏帶參數的呼叫只會寫進誘餌（不會弄髒真的），而誘餌裡多出任何東西、或真實記憶目錄的指紋變了，
    這個測試就失敗。兩道一起看：誘餌抓「漏帶參數」，指紋抓「繞過環境變數直接寫真實路徑」。
    """
    decoy_home, decoy_state = tmp_path / "decoy-home", tmp_path / "decoy-state"
    decoy_home.mkdir()
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(decoy_home))
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(decoy_state))
    # 產生 hook 指令時會跑 `uv python find`；uv 自己的快取預設在 HOME 底下，不是 OmniKit 寫的，另外放，不算漏帶參數
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    before = _real_mem_fingerprint()
    yield
    leaked = [f"decoy-state/{x}" for x in _entries(decoy_state)] + [f"decoy-home/{x}" for x in _entries(decoy_home)]
    assert not leaked, f"有呼叫沒帶 env／state_dir／home，退回了預設的家目錄或狀態目錄（已導到誘餌）：{leaked[:8]}"
    assert _real_mem_fingerprint() == before, f"測試期間真實的 {REAL_STATE / 'mem'} 被改動了（projects.json 或項目清單不同）"


def _env(tmp_path: Path, project_id: str = "DemoProj", domain: str = "personal", decide: bool = True):
    home, state = tmp_path / "home", tmp_path / "state"
    proj_root = tmp_path / "repos" / project_id
    (home / ".t3" / "scratch").mkdir(parents=True, exist_ok=True)
    (home / ".t3" / "worktrees" / project_id).mkdir(parents=True, exist_ok=True)
    (proj_root / ".git" / "worktrees").mkdir(parents=True)
    (state / "cockpit").mkdir(parents=True, exist_ok=True)
    (state / "status" / project_id).mkdir(parents=True)
    cfg = state / "cockpit" / "config.json"
    rows = json.loads(cfg.read_text(encoding="utf-8"))["projects"] if cfg.is_file() else []
    rows.append({"id": project_id, "path": str(proj_root), "domain": domain})
    cfg.write_text(json.dumps({"projects": rows}, ensure_ascii=False), encoding="utf-8")
    did = ""
    if decide:
        res = mem.decide(state, project_id, title="採用中文 bigram 分詞", why="SQLite FTS5 trigram 搜 2 字中文會 0 命中",
                         revisit_when="語料超過 50000 筆再評估切換", domain=domain, valid_from="2026-12-01")
        assert res["ok"] is True
        did = res["id"]
    return home, state, proj_root, did


def _cli(argv: list[str], *, cwd: Path, state: Path, home: Path, env: dict[str, str] | None = None) -> tuple[int, str]:
    buf = io.StringIO()
    rc = omnikit_mem.main(["--state-dir", str(state), *argv], cwd=cwd, env=env or {}, home=home, out=buf)
    return rc, buf.getvalue().strip()


def _ids(text: str) -> list[str]:
    return [m.group(1) for ln in text.splitlines() if (m := LINE_RE.match(ln))]


def _transcript(path: Path, turns: list[tuple[str, str]]) -> Path:
    rows = []
    for i, (role, text) in enumerate(turns):
        ts = f"2026-12-0{2 + i // 20}T05:{i % 60:02d}:00Z"
        if role == "user":
            rows.append({"type": "user", "timestamp": ts, "turnOrigin": "human", "message": {"role": "user", "content": text}})
        else:
            rows.append({"type": "assistant", "timestamp": ts,
                         "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


def _start(payload: dict, state: Path, home: Path, env: dict[str, str] | None = None) -> str:
    out = mem_hook.handle_start(json.dumps(payload), env=env or {}, state_dir=state, home=home)
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""


def _mem_files(state: Path) -> set[str]:
    base = state / "mem"
    return {p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()} if base.is_dir() else set()


# ---------- 1. 三個斷頭：單一指令、Codex hook、每個專案都建索引 ----------

def test_single_command_works_from_any_folder(tmp_path: Path) -> None:
    home, state, proj_root, did = _env(tmp_path)
    deep = proj_root / "src" / "pkg"
    deep.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    rc_in, out_in = _cli(["search", "bigram 分詞"], cwd=deep, state=state, home=home)
    rc_out, out_out = _cli(["search", "bigram 分詞", "-p", "DemoProj"], cwd=elsewhere, state=state, home=home)
    assert rc_in == 0 and rc_out == 0
    assert _ids(out_in) == [did] and _ids(out_out) == [did]

    # 不在任何專案裡又沒指定專案：講清楚，不亂猜
    rc_none, out_none = _cli(["search", "bigram"], cwd=elsewhere, state=state, home=home)
    assert rc_none == 2 and "無法判斷專案" in out_none and "-p" in out_none

    # 注入與提示裡的指令不再寫死要先 cd 到 OmniKit 才能跑的相對路徑
    line = mem_notes.command_line("DemoProj", env={"PATH": ""})
    assert "engine/scripts/mem.py" not in line
    assert re.search(r'uv run "[^"]*/engine/scripts/omnikit_mem\.py" search "<關鍵詞>" -p DemoProj', line)
    assert Path(re.search(r'uv run "([^"]+)"', line).group(1)).is_file()


def test_shims_put_command_on_path_without_touching_path(tmp_path: Path) -> None:
    home, state, _, _ = _env(tmp_path, decide=False)
    target = tmp_path / "current"
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    other = local_bin / "other-tool"
    other.write_text("keep", encoding="utf-8")

    # ~/.local/bin 不在 PATH 上：只寫狀態目錄的 bin
    diffs = omnikit_mem.install_shims(state, target, home, environ={"PATH": str(tmp_path / "nowhere")})
    assert len(diffs) == 2 and not (local_bin / "omnikit-mem").exists()
    sh = (state / "bin" / "omnikit-mem").read_text(encoding="utf-8")
    cmd = (state / "bin" / "omnikit-mem.cmd").read_bytes().decode("utf-8")
    assert sh.startswith("#!/bin/sh\n") and '"$@"' in sh and "engine/scripts/omnikit_mem.py" in sh
    assert cmd.startswith("@echo off\r\n") and "%*" in cmd and "engine\\scripts\\omnikit_mem.py" in cmd
    assert omnikit_mem.install_shims(state, target, home, environ={"PATH": str(tmp_path / "nowhere")}) == []

    # 兩種啟動檔各用自己的路徑寫法，在哪個作業系統產生都一樣：.cmd 引號裡沒有正斜線，sh 引號裡沒有反斜線；
    # 家目錄底下的腳本改用環境變數表示，不把家目錄路徑寫死進去
    def quoted(text: str) -> str:
        return text.split('"')[1]

    assert "/" not in quoted(cmd) and "\\" not in quoted(sh)
    in_home = omnikit_mem.shim_files(home / "kit" / "engine" / "scripts" / "omnikit_mem.py", home)
    assert quoted(in_home["omnikit-mem.cmd"]) == "%USERPROFILE%\\kit\\engine\\scripts\\omnikit_mem.py"
    assert quoted(in_home["omnikit-mem"]) == "$HOME/kit/engine/scripts/omnikit_mem.py"

    # ~/.local/bin 已在 PATH 上：也放一份，對帳模式只回報不寫
    on_path = {"PATH": os.pathsep.join([str(tmp_path / "nowhere"), str(local_bin)])}
    assert len(omnikit_mem.install_shims(state, target, home, environ=on_path, check_only=True)) == 2
    assert not (local_bin / "omnikit-mem").exists()
    assert len(omnikit_mem.install_shims(state, target, home, environ=on_path)) == 2
    assert (local_bin / "omnikit-mem").is_file() and (local_bin / "omnikit-mem.cmd").is_file()

    # PATH 上找得到時，注入的指令就是 omnikit-mem 本身
    assert mem_notes.base_command({"PATH": str(local_bin)}) == "omnikit-mem"
    assert mem_notes.command_line("DemoProj", env={"PATH": str(local_bin)}).startswith('記憶指令：omnikit-mem search "<關鍵詞>" -p DemoProj')

    # 移除只動自己寫過的檔
    removed = omnikit_mem.remove_shims(state)
    assert len(removed) == 4 and other.read_text(encoding="utf-8") == "keep"
    assert not (local_bin / "omnikit-mem").exists() and not (state / "bin").exists()


def test_install_registers_codex_stop_and_precompact_hooks(tmp_path: Path) -> None:
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.parent.mkdir()
    record = tmp_path / "install-record.json"
    ns = argparse.Namespace(config=cfg, record=record, uninstall=False)
    assert codex_hooks.apply(ns) == 0
    doc = tomllib.loads(cfg.read_text(encoding="utf-8"))
    stop_cmds = [h["command"] for g in doc["hooks"]["Stop"] for h in g["hooks"]]
    pre_cmds = [h["command"] for g in doc["hooks"]["PreCompact"] for h in g["hooks"]]
    assert sum("mem_hook.py" in c for c in stop_cmds) == 1, "Codex 的 Stop 要掛上記憶增量索引"
    assert sum("mem_compact_hook.py" in c for c in pre_cmds) == 1, "Codex 的 PreCompact 要掛上記憶壓縮前保底"
    assert {claude_allow.MEM, claude_allow.MEMC} <= set(json.loads(record.read_text(encoding="utf-8"))["codex_hooks"])
    assert set(doctor.CODEX_SCRIPTS) == set(codex_hooks.SCRIPTS), "健檢要檢查到每一支註冊的 Codex hook"
    assert (SCRIPTS / claude_allow.MEMC).is_file()

    # 解除安裝只拿掉自己加的
    assert codex_hooks.apply(argparse.Namespace(config=cfg, record=record, uninstall=True)) == 0
    assert not cfg.exists() or "mem_hook.py" not in cfg.read_text(encoding="utf-8")

    # Claude Code：開場、收尾、壓縮前、壓縮後都掛；Antigravity 沒有壓縮事件，只掛開場與收尾
    mem_events = {ev for ev, sc, _ in claude_allow.HOOKS if sc == claude_allow.MEM}
    assert mem_events == {"SessionStart", "Stop", "PreCompact", "PostCompact"}
    plug = tmp_path / "agy-plugin"
    plug.mkdir()
    sync.write_agy_thin_plugin(plug, ROOT, {})
    agy = json.loads((plug / "hooks.json").read_text(encoding="utf-8"))["omnikit-mem"]
    assert set(agy) == {"SessionStart", "Stop"}


def test_every_project_gets_an_index_and_unregistered_git_projects_auto_register(tmp_path: Path) -> None:
    home, state, _, _ = _env(tmp_path)
    new_root = tmp_path / "repos" / "NewProj"
    (new_root / ".git").mkdir(parents=True)
    sub = new_root / "app"
    sub.mkdir()
    tfile = _transcript(tmp_path / "t" / "sess-new.jsonl", [
        ("user", "幫我查 websocket 斷線重連為什麼會漏訊息"),
        ("assistant", "根因是重連後沒有補送 lastEventId，伺服器端從最新一筆開始推送。"),
    ])

    # 開場是唯讀的：還沒登記就什麼都不注入、什麼都不寫
    before = _mem_files(state)
    assert _start({"cwd": str(sub), "session_id": "sess-new"}, state, home) == ""
    assert _mem_files(state) == before

    # 第一次收尾：自動登記專案根目錄（不是子資料夾）並建好兩份索引
    out = mem_hook.handle_stop(json.dumps({"hook_event_name": "Stop", "cwd": str(sub), "session_id": "sess-new",
                                           "transcript_path": str(tfile)}), env={}, state_dir=state, home=home)
    assert out == ""
    reg = json.loads((state / "mem" / "projects.json").read_text(encoding="utf-8"))["projects"]
    assert reg == [{"id": "NewProj", "path": str(new_root)}]
    assert (state / "mem" / "newproj" / "episodic.sqlite").is_file() and (state / "mem" / "newproj" / "index.sqlite").is_file()

    # 之後不用 -p 就搜得到，下一場開場也有可用的指令
    rc, text = _cli(["search", "lastEventId 重連"], cwd=new_root, state=state, home=home)
    assert rc == 0 and _ids(text)[0] == "ep:claude:sess-new:0:1", "根因那一則排第一"
    nxt = _start({"cwd": str(new_root), "session_id": "sess-next"}, state, home)
    assert "記憶指令：" in nxt and "-p NewProj" in nxt

    # 同名不同路徑：第二個代號加 4 碼，不會蓋掉第一個
    twin = tmp_path / "other" / "NewProj"
    (twin / ".git").mkdir(parents=True)
    st, proj, _ = omnikit_mem.resolve_project(twin, state_dir=state, env={}, home=home, auto_register=True)
    assert st == "ok" and re.fullmatch(r"NewProj-[0-9a-f]{4}", proj["project_id"])
    assert {p["id"] for p in json.loads((state / "mem" / "projects.json").read_text(encoding="utf-8"))["projects"]} == {
        "NewProj", proj["project_id"]}

    # 不是專案的資料夾、家目錄、盲審 worktree、暫存區：都不登記
    plain = tmp_path / "plain"
    plain.mkdir()
    blind = tmp_path / "repos" / "blind-review-x"
    (blind / ".git").mkdir(parents=True)
    scratch = home / ".t3" / "scratch" / "wt-1"
    (scratch / ".git").mkdir(parents=True)
    count = len(json.loads((state / "mem" / "projects.json").read_text(encoding="utf-8"))["projects"])
    for cwd in (plain, home, scratch):
        st, proj, _ = omnikit_mem.resolve_project(cwd, state_dir=state, env={}, home=home, auto_register=True)
        assert st != "ok" and proj is None, cwd
    st_env, _, _ = omnikit_mem.resolve_project(blind, state_dir=state, env={"OMNIKIT_BLIND": "1"}, home=home, auto_register=True)
    assert st_env == "isolated"
    assert len(json.loads((state / "mem" / "projects.json").read_text(encoding="utf-8"))["projects"]) == count

    # 安裝時替每個已登記的專案補索引：只有狀態資料夾、還沒索引的專案也補上，第二次不重做
    (state / "status" / "Bare").mkdir()
    bare_root = tmp_path / "repos" / "Bare"
    bare_root.mkdir()
    cfg = state / "cockpit" / "config.json"
    rows = json.loads(cfg.read_text(encoding="utf-8"))["projects"]
    cfg.write_text(json.dumps({"projects": [*rows, {"id": "Bare", "path": str(bare_root), "domain": "personal"}]}), encoding="utf-8")
    assert not (state / "mem" / "bare" / "index.sqlite").exists()
    assert "Bare" in omnikit_mem.reindex_all(state, env={})
    assert (state / "mem" / "bare" / "index.sqlite").is_file()
    assert omnikit_mem.reindex_all(state, env={}) == []


# ---------- 2. 三步檢索 ----------

def test_three_step_retrieval_is_progressive(tmp_path: Path) -> None:
    home, state, proj_root, _ = _env(tmp_path)
    filler = "這一段是背景說明，跟檢索關鍵詞沒有關係，只是用來把內文撐長。" * 30
    body = f"部署到 staging 時 nginx 回 502：upstream keepalive 設成 0 導致連線被重設。{filler}尾端標記 ZETA-TAIL-9931 只在全文裡。"
    rc, out = _cli(["pitfall", body, "--json"], cwd=proj_root, state=state, home=home)
    nid = json.loads(out)["id"]
    tfile = _transcript(tmp_path / "t" / "s1.jsonl", [
        ("user", "幫我看 redis 快取為什麼一直 miss"),
        ("assistant", "先檢查 key 的組法。"),
        ("user", "key 裡面有時間戳嗎"),
        ("assistant", "找到了：快取 key 夾了毫秒時間戳 cachebuster，所以每次都 miss。"),
        ("user", "那改掉吧"),
        ("assistant", "已改成只用使用者代號與版本號當 key。"),
    ])
    mem.index_session_incremental(state, "DemoProj", tfile, provider="claude", session_id="s1", domain="personal")

    # 第一步：每筆一行，帶來源 ID、日期、類型；整份有 bytes 上限，預設最多 3 筆
    rc, text = _cli(["search", "nginx 502 keepalive"], cwd=proj_root, state=state, home=home)
    assert rc == 0 and text.splitlines() and all(LINE_RE.match(ln) for ln in text.splitlines())
    assert _ids(text)[0] == nid and len(text.splitlines()) <= mem_search.DEFAULT_LIMIT
    assert len(text.encode("utf-8")) <= mem_search.MAX_TOTAL_BYTES
    assert "ZETA-TAIL-9931" not in text
    rc, one = _cli(["search", "快取 miss key", "--limit", "1"], cwd=proj_root, state=state, home=home)
    assert len(one.splitlines()) == 1

    # 第二步：對話回同一場的前後幾則（含各自的來源 ID），不必整場讀完
    rc, hits = _cli(["search", "cachebuster 毫秒時間戳", "--json"], cwd=proj_root, state=state, home=home)
    ep = json.loads(hits)["results"][0]["id"]
    assert ep.startswith("ep:claude:s1:")
    rc, ctx = _cli(["context", ep, "--before", "1", "--after", "1"], cwd=proj_root, state=state, home=home)
    assert rc == 0 and "▶ 助理：找到了" in ctx
    assert "↑ 使用者（ep:claude:s1:" in ctx and "key 裡面有時間戳嗎" in ctx
    assert "↓ 使用者（ep:claude:s1:" in ctx and "那改掉吧" in ctx
    assert "先檢查 key 的組法" not in ctx and "已改成只用" not in ctx

    # 第三步：全文（真相檔），比第一步長，尾端內容只在這一步出現
    rc, full = _cli(["get", nid], cwd=proj_root, state=state, home=home)
    assert rc == 0 and "ZETA-TAIL-9931" in full and full.splitlines()[0].startswith(f"{nid}｜")
    rc, ctx_note = _cli(["context", nid, "-q", "keepalive"], cwd=proj_root, state=state, home=home)
    assert len(text.encode("utf-8")) < len(ctx_note.encode("utf-8")) <= 2400 < len(full.encode("utf-8"))

    # 只沾到一個常見詞、其餘全不相干：一樣回「查無」，不把沾到邊的那一筆硬塞回來
    rc, weak = _cli(["search", "nginx 的授權費用要找誰報帳核銷，發票抬頭與統一編號怎麼開"], cwd=proj_root, state=state, home=home)
    assert rc == 0 and weak.startswith("查無符合的記憶") and nid not in weak
    # 幾乎沒交集：回「查無」，不硬湊 3 筆
    rc, none = _cli(["search", "火星殖民計畫的預算審查"], cwd=proj_root, state=state, home=home)
    assert rc == 0 and none.startswith("查無符合的記憶") and _ids(none) == []
    rc, none_json = _cli(["search", "火星殖民計畫的預算審查", "--json"], cwd=proj_root, state=state, home=home)
    assert json.loads(none_json)["results"] == [] and json.loads(none_json)["abstained"] is True
    rc, missing = _cli(["get", "P-20990101-01-nope"], cwd=proj_root, state=state, home=home)
    assert rc == 1 and "找不到" in missing


# ---------- 3. 開場注入 ----------

def test_start_injection_has_decisions_summary_and_runnable_command_within_budget(tmp_path: Path) -> None:
    home, state, proj_root, did = _env(tmp_path)
    _cli(["summary", "把重連補送 lastEventId 做完並上線；剩 Safari 的背景分頁還沒測。"], cwd=proj_root, state=state, home=home)
    text = _start({"cwd": str(proj_root), "session_id": "s-now"}, state, home)
    lines = text.splitlines()
    assert lines[0] == "⟦omnikit-mem hv1 DemoProj⟧" and lines[-1] == "⟦/omnikit-mem⟧"
    assert any(ln.startswith(f"- {did}") for ln in lines)
    summary_line = next(ln for ln in lines if ln.startswith("上一場（"))
    assert re.match(r"上一場（\d{4}-\d{2}-\d{2}）〔未驗證，用前先查〕：把重連補送", summary_line)
    cmd_lines = [ln for ln in lines if ln.startswith("記憶指令：")]
    assert len(cmd_lines) == 1 and 'search "<關鍵詞>" -p DemoProj' in cmd_lines[0]
    assert "pitfall" in cmd_lines[0] and "summary" in cmd_lines[0]
    assert len(text.encode("utf-8")) <= 1000

    # 決策很多、摘要很長：仍在 1,000 bytes 內，被裁的是決策，摘要一句與指令一行都留著
    for i in range(9):
        mem.decide(state, "DemoProj", title=f"第 {i} 號決策：統一採用很長很長的命名規則避免混淆",
                   why="理由也寫得很長，確保熱頭需要裁切才放得下這麼多條決策內容",
                   revisit_when="團隊超過十個人時再回頭評估", domain="personal", valid_from=f"2026-12-0{i % 9 + 1}")
    _cli(["summary", "長摘要" + "很長的收尾內容，" * 80], cwd=proj_root, state=state, home=home)
    big = _start({"cwd": str(proj_root), "session_id": "s-now"}, state, home)
    assert 0 < len(big.encode("utf-8")) <= 1000
    assert sum(ln.startswith("上一場（") for ln in big.splitlines()) == 1
    assert sum(ln.startswith("記憶指令：") for ln in big.splitlines()) == 1
    assert 1 <= sum(ln.startswith("- D-") for ln in big.splitlines()) < 10
    assert sum(ln.startswith("- D-") for ln in big.splitlines()) < mem.MAX_HOT_ITEMS, "放不下時從決策尾端整條裁掉"
    one_line = next(ln for ln in big.splitlines() if ln.startswith("上一場（"))
    assert len(one_line.encode("utf-8")) <= mem_notes.SUMMARY_LINE_BYTES and one_line.endswith("…")

    # Antigravity 走 injectSteps，內容一樣守上限
    agy = mem_hook.handle_start(json.dumps({"hookEventName": "SessionStart", "workspacePaths": [str(proj_root)]}),
                                env={}, state_dir=state, home=home)
    assert len(agy.encode("utf-8")) <= mem_hook.MAX_JSON_BYTES
    assert json.loads(agy)["injectSteps"][0]["systemMessage"]["systemMessage"].startswith("⟦omnikit-mem hv1 DemoProj⟧")


def test_start_injection_without_decisions_still_gives_command_and_empty_project_gives_nothing(tmp_path: Path) -> None:
    home, state, proj_root, _ = _env(tmp_path, decide=False)
    assert _start({"cwd": str(proj_root), "session_id": "s0"}, state, home) == ""
    _cli(["pitfall", "pytest 在 Windows 要指定 basetemp，不然會撞系統暫存區權限。"], cwd=proj_root, state=state, home=home)
    text = _start({"cwd": str(proj_root), "session_id": "s0"}, state, home)
    assert text.splitlines()[0] == "⟦omnikit-mem hv1 DemoProj⟧" and "有效決策" not in text
    assert sum(ln.startswith("記憶指令：") for ln in text.splitlines()) == 1


# ---------- 4. 兩種新記憶；決策只有使用者拍板才算 ----------

def test_pitfall_and_summary_are_text_truth_files_and_index_is_rebuildable(tmp_path: Path) -> None:
    home, state, proj_root, _ = _env(tmp_path)
    rc, out = _cli(["pitfall", "gh pr merge 在 auto mode 會被擋：要留給使用者合併。", "--tag", "git", "--json"],
                   cwd=proj_root, state=state, home=home)
    pit = json.loads(out)
    rc, out = _cli(["summary", "完成三步檢索；旅程腳本還沒在真機跑。", "--json"], cwd=proj_root, state=state, home=home)
    summ = json.loads(out)
    pfile, sfile = Path(pit["path"]), Path(summ["path"])
    year = pfile.parent.name
    assert pfile == state / "status" / "DemoProj" / "pitfalls" / year / f"{pit['id']}.md"
    assert sfile == state / "status" / "DemoProj" / "summaries" / year / f"{summ['id']}.md"
    assert re.fullmatch(r"P-\d{8}-01-.+", pit["id"]) and re.fullmatch(r"S-\d{8}-01-.+", summ["id"])
    meta, body = mem.parse_decision_file(pfile)
    assert meta["kind"] == "pitfall" and meta["decided_by"] == "agent" and str(meta["verified"]).lower() == "false"
    assert meta["status"] == "active" and meta["tags"] == ["git"] and "gh pr merge" in body

    # 資料庫只是索引：整個索引檔不見，照樣從文字檔重建後搜得到
    idx = state / "mem" / "demoproj" / "index.sqlite"
    idx.unlink()
    rc, text = _cli(["search", "gh pr merge auto mode"], cwd=proj_root, state=state, home=home)
    assert _ids(text)[0] == pit["id"] and idx.is_file()

    # 手改文字檔，索引跟著變（真相在文字檔）
    pfile.write_text(pfile.read_text(encoding="utf-8").replace("auto mode", "QUOKKA-MODE"), encoding="utf-8")
    rc, text = _cli(["search", "QUOKKA-MODE"], cwd=proj_root, state=state, home=home)
    assert _ids(text) == [pit["id"]]

    # 記憶只記發生過的事：指令口吻、太短、不支援的種類都不收
    rc, out = _cli(["pitfall", "以後一律用 tab 縮排"], cwd=proj_root, state=state, home=home)
    assert rc == 1 and "AGENTS.md" in out
    assert _cli(["pitfall", "嗯"], cwd=proj_root, state=state, home=home)[0] == 1
    assert mem_notes.write_note(state, "DemoProj", "decision", "這不該被寫成決策", env={})["ok"] is False
    assert len(mem_notes.list_notes(state, "DemoProj")) == 2


def test_agent_cannot_write_or_retire_decisions_only_user_words_count(tmp_path: Path) -> None:
    home, state, proj_root, did = _env(tmp_path)
    base = ["decide", "--title", "改用語意搜尋取代關鍵詞", "--why", "換句話說的問法找不到", "--revisit-when", "命中率仍低於一半時"]

    # agent 自己寫：只會是待確認，不進開場、搜不到，也不能讓既有決策失效
    rc, out = _cli([*base, "--supersedes", did, "--json"], cwd=proj_root, state=state, home=home)
    res = json.loads(out)
    assert rc == 0 and res["status"] == "proposed" and "使用者拍板" in res["text"]
    meta, _ = mem.parse_decision_file(Path(res["path"]))
    assert meta["decided_by"] == "agent" and meta["status"] == "proposed"
    old = next(d for d in mem.list_decisions(state, "DemoProj") if d["meta"]["id"] == did)
    assert old["meta"]["status"] == "active" and not old["meta"].get("superseded_by")
    hot = _start({"cwd": str(proj_root), "session_id": "s1"}, state, home)
    assert did in hot and res["id"] not in hot
    assert res["id"] not in _ids(_cli(["search", "語意搜尋 關鍵詞"], cwd=proj_root, state=state, home=home)[1])

    # 附上使用者原話才算拍板：生效、留下原話、舊的才失效
    rc, out = _cli([*base, "--supersedes", did, "--user-said", "好，就改用語意搜尋", "--json"], cwd=proj_root, state=state, home=home)
    ok = json.loads(out)
    meta, _ = mem.parse_decision_file(Path(ok["path"]))
    assert ok["status"] == "active" and meta["decided_by"] == "user" and "好，就改用語意搜尋" in str(meta["source"])
    old = next(d for d in mem.list_decisions(state, "DemoProj") if d["meta"]["id"] == did)
    assert old["meta"]["status"] == "superseded" and old["meta"]["superseded_by"] == ok["id"]
    hot = _start({"cwd": str(proj_root), "session_id": "s1"}, state, home)
    assert any(ln.startswith(f"- {ok['id']}") for ln in hot.splitlines())
    assert not any(ln.startswith(f"- {did}") for ln in hot.splitlines()), "被取代的舊決策不再列為有效決策"

    # 決策不能用 supersede 指令繞過
    rc, out = _cli(["supersede", ok["id"]], cwd=proj_root, state=state, home=home)
    assert rc == 1 and "decide --supersedes" in out


# ---------- 5. 未驗證標籤、已取代、忘掉 ----------

def test_unverified_label_supersede_ordering_and_forget(tmp_path: Path) -> None:
    home, state, proj_root, _ = _env(tmp_path, decide=False)

    def note(text: str, *extra: str) -> str:
        return json.loads(_cli(["pitfall", text, "--json", *extra], cwd=proj_root, state=state, home=home)[1])["id"]

    old = note("部署逾時的根因：部署逾時是因為 healthcheck 逾時設 5 秒太短，部署逾時要調成 30 秒。")
    new = note("部署逾時後來查到真正原因是映像檔太大，拉取就超過 60 秒。")
    said = note("部署視窗只有週二週四晚上。", "--by-user")

    rc, text = _cli(["search", "部署逾時 根因"], cwd=proj_root, state=state, home=home)
    assert rc == 0 and _ids(text)[:2] == [old, new], "還沒標已取代時，字面最相關的舊紀錄排第一"
    by_id = {m.group(1): m for ln in text.splitlines() if (m := LINE_RE.match(ln))}
    assert by_id[old].group(6) == "〔未驗證，用前先查〕" and by_id[new].group(6) == "〔未驗證，用前先查〕"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", by_id[old].group(2))
    _rc, text_user = _cli(["search", "部署視窗 週二"], cwd=proj_root, state=state, home=home)
    user_line = next(ln for ln in text_user.splitlines() if said in ln)
    assert "未驗證" not in user_line, "使用者親口說的不標未驗證"

    # 標成已取代：排到現役後面，並指出取代它的那一條；真相檔同步更新
    assert _cli(["supersede", old, "--by", new], cwd=proj_root, state=state, home=home)[0] == 0
    text = _cli(["search", "部署逾時 根因"], cwd=proj_root, state=state, home=home)[1]
    ids = _ids(text)
    assert ids.index(new) < ids.index(old) and ids[-1] == old
    assert f"［已取代→{new}］" in next(ln for ln in text.splitlines() if ln.split("｜")[0].endswith(old))
    meta, _ = mem.parse_decision_file(mem_notes.find_note(state, "DemoProj", old)["path"])
    assert meta["status"] == "superseded" and meta["superseded_by"] == new and meta["invalid_at"]
    head = _cli(["get", old], cwd=proj_root, state=state, home=home)[1]
    assert f"［已取代→{new}］" in head.splitlines()[0]

    # 反悔：恢復現役後順序還原
    assert _cli(["supersede", old, "--undo"], cwd=proj_root, state=state, home=home)[0] == 0
    assert _ids(_cli(["search", "部署逾時 根因"], cwd=proj_root, state=state, home=home)[1])[:2] == [old, new]

    # 忘掉：文字檔刪掉，搜不到、取不到；其他記憶不受影響
    path_new = mem_notes.find_note(state, "DemoProj", new)["path"]
    assert _cli(["forget", new], cwd=proj_root, state=state, home=home)[0] == 0
    assert not path_new.exists()
    assert new not in _ids(_cli(["search", "部署逾時 映像檔"], cwd=proj_root, state=state, home=home)[1])
    assert _cli(["get", new], cwd=proj_root, state=state, home=home)[0] == 1
    assert old in _ids(_cli(["search", "部署逾時 根因"], cwd=proj_root, state=state, home=home)[1])
    assert _cli(["forget", "P-20990101-01-nope"], cwd=proj_root, state=state, home=home)[0] == 1


def test_supersede_and_forget_also_cover_conversation_records(tmp_path: Path) -> None:
    home, state, proj_root, _ = _env(tmp_path, decide=False)
    tfile = _transcript(tmp_path / "t" / "s1.jsonl", [
        ("user", "匯出報表要用哪個格式"),
        ("assistant", "匯出報表先用 CSV 格式，匯出報表的欄位照舊。"),
        ("user", "後來呢"),
        ("assistant", "匯出報表改成 Parquet 格式了。"),
    ])
    mem.index_session_incremental(state, "DemoProj", tfile, provider="claude", session_id="s1", domain="personal")
    rows = json.loads(_cli(["search", "匯出報表 格式", "--json"], cwd=proj_root, state=state, home=home)[1])["results"]
    csv_id = next(r["id"] for r in rows if "CSV" in r["snippet"])
    pq_id = next(r["id"] for r in rows if "Parquet" in r["snippet"])
    assert [r["id"] for r in rows].index(csv_id) < [r["id"] for r in rows].index(pq_id)

    assert _cli(["supersede", csv_id, "--by", pq_id], cwd=proj_root, state=state, home=home)[0] == 0
    rows = json.loads(_cli(["search", "匯出報表 格式", "--json"], cwd=proj_root, state=state, home=home)[1])["results"]
    order = [r["id"] for r in rows]
    assert order.index(pq_id) < order.index(csv_id)
    assert next(r for r in rows if r["id"] == csv_id)["superseded_by"] == pq_id
    marks = (state / "mem" / "demoproj" / "superseded.jsonl").read_text(encoding="utf-8")
    assert json.loads(marks.splitlines()[0])["doc_id"] == csv_id, "對話原文不改資料庫內容，標記記在文字檔"

    # 忘掉對話紀錄：之後搜不到，重新索引同一份對話也不會回來
    assert _cli(["forget", csv_id], cwd=proj_root, state=state, home=home)[0] == 0
    tfile.write_text(tfile.read_text(encoding="utf-8") + json.dumps(
        {"type": "assistant", "timestamp": "2026-12-03T01:00:00Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "補一句收尾。"}]}}) + "\n", encoding="utf-8")
    mem.index_session_incremental(state, "DemoProj", tfile, provider="claude", session_id="s1", domain="personal")
    rows = json.loads(_cli(["search", "匯出報表 格式 CSV", "--json"], cwd=proj_root, state=state, home=home)[1])["results"]
    assert csv_id not in [r["id"] for r in rows] and all("CSV" not in r["snippet"] for r in rows)
    assert _cli(["supersede", "ep:claude:s1:0:999"], cwd=proj_root, state=state, home=home)[0] == 1


# ---------- 6. 寫入時機：收尾、壓縮、補上一場 ----------

def _long_session(tmp_path: Path, sid: str) -> Path:
    return _transcript(tmp_path / "t" / f"{sid}.jsonl", [
        ("user", "幫我把登入流程的 token 續期修好"),
        ("assistant", "先重現問題：token 過期後沒有自動續期。"),
        ("user", "為什麼"),
        ("assistant", "根因是 refresh 請求被攔截器遞迴攔下，造成續期請求永遠帶著過期的 token。"),
        ("user", "修掉"),
        ("assistant", "已修：攔截器略過 refresh 路徑，並補了回歸測試。剩下 iOS 背景喚醒還沒驗。"),
    ])


def test_missing_wrapup_summary_is_backfilled_once_with_byte_cap(tmp_path: Path) -> None:
    home, state, proj_root, _ = _env(tmp_path, decide=False)
    tfile = _long_session(tmp_path, "sess-a")
    stop = {"hook_event_name": "Stop", "cwd": str(proj_root), "session_id": "sess-a", "transcript_path": str(tfile)}
    assert mem_hook.handle_stop(json.dumps(stop), env={}, state_dir=state, home=home) == ""
    last = mem_notes.read_last_session(state, "DemoProj")
    assert last["key"] == "sess-a" and last["docs"] == 6 and last["compactions"] == 0

    # 同一場重開（resume）不提醒；下一場開場才提醒，而且只提醒上一場
    assert "沒寫收尾摘要" not in _start({"cwd": str(proj_root), "session_id": "sess-a"}, state, home)
    nxt = _start({"cwd": str(proj_root), "session_id": "sess-b"}, state, home)
    hint = next(ln for ln in nxt.splitlines() if "沒寫收尾摘要" in ln)
    assert "backfill --session sess-a -p DemoProj" in hint and len(nxt.encode("utf-8")) <= 1000

    # backfill 只印那一場的節錄（有上限），由現在的 agent 寫一句
    rc, out = _cli(["backfill", "--session", "sess-a", "--max-bytes", "600", "--json"], cwd=proj_root, state=state, home=home)
    res = json.loads(out)
    assert res["messages"] == 6 and "【開頭的要求】幫我把登入流程" in res["text"] and "【助理】已修" in res["text"]
    excerpt = res["text"].split("\n\n看完上面的節錄")[0]
    assert len(excerpt.encode("utf-8")) <= 600
    assert "--session sess-a -p DemoProj" in res["next"]
    # 很長的一場（幾十則長回覆）也不會超過上限：只留開頭的要求與最後幾則
    big = _transcript(tmp_path / "t" / "sess-big.jsonl", [
        (("user", f"第 {i} 個要求：" + "把這個模組的邊界條件都補上測試，" * 12) if i % 2 == 0 else
         ("assistant", f"第 {i} 則回覆：" + "已經逐項檢查並補上對應的測試案例，" * 20)) for i in range(60)])
    mem.index_session_incremental(state, "DemoProj", big, provider="claude", session_id="sess-big", domain="personal")
    for cap in (600, 1500, mem_notes.BACKFILL_MAX_BYTES):
        got = mem_notes.backfill_excerpt(state, "DemoProj", "sess-big", max_bytes=cap, env={})
        assert got["messages"] == 60 and "【開頭的要求】第 0 個要求" in got["text"] and "第 59 則回覆" in got["text"]
        assert cap * 0.6 <= len(got["text"].encode("utf-8")) <= cap, (cap, len(got["text"].encode("utf-8")))
    rc, out = _cli(["summary", "修好 token 續期（攔截器略過 refresh 路徑）；iOS 背景喚醒還沒驗。", "--session", "sess-a"],
                   cwd=proj_root, state=state, home=home)
    assert rc == 0
    after = _start({"cwd": str(proj_root), "session_id": "sess-b"}, state, home)
    assert "沒寫收尾摘要" not in after and "上一場（" in after and "修好 token 續期" in after
    assert _cli(["backfill"], cwd=proj_root, state=state, home=home)[1] == "沒有需要補摘要的對話。"


def test_summary_written_before_stop_is_claimed_and_short_or_skipped_sessions_do_not_nag(tmp_path: Path) -> None:
    home, state, proj_root, _ = _env(tmp_path, decide=False)
    # 收尾時 agent 自己寫了摘要（當下不知道 session id）：Stop 時歸給這一場，下一場不再提醒
    _cli(["summary", "這一場把匯入流程重寫完了。"], cwd=proj_root, state=state, home=home)
    tfile = _long_session(tmp_path, "sess-c")
    mem_hook.handle_stop(json.dumps({"hook_event_name": "Stop", "cwd": str(proj_root), "session_id": "sess-c",
                                     "transcript_path": str(tfile)}), env={}, state_dir=state, home=home)
    assert mem_notes.list_notes(state, "DemoProj", ("summary",))[0]["meta"]["session"] == "sess-c"
    assert "沒寫收尾摘要" not in _start({"cwd": str(proj_root), "session_id": "sess-d"}, state, home)

    # 很短的一場（少於 4 則）不值得補
    short = _transcript(tmp_path / "t" / "sess-e.jsonl", [("user", "現在幾點"), ("assistant", "我沒有時鐘工具可以查。")])
    mem_hook.handle_stop(json.dumps({"hook_event_name": "Stop", "cwd": str(proj_root), "session_id": "sess-e",
                                     "transcript_path": str(short)}), env={}, state_dir=state, home=home)
    assert mem_notes.read_last_session(state, "DemoProj")["key"] == "sess-e"
    assert "沒寫收尾摘要" not in _start({"cwd": str(proj_root), "session_id": "sess-f"}, state, home)

    # 使用者不想補：跳過後不再提醒
    long2 = _long_session(tmp_path, "sess-g")
    mem_hook.handle_stop(json.dumps({"hook_event_name": "Stop", "cwd": str(proj_root), "session_id": "sess-g",
                                     "transcript_path": str(long2)}), env={}, state_dir=state, home=home)
    assert "backfill --session sess-g" in _start({"cwd": str(proj_root), "session_id": "sess-h"}, state, home)
    assert _cli(["backfill", "--skip"], cwd=proj_root, state=state, home=home)[0] == 0
    assert "沒寫收尾摘要" not in _start({"cwd": str(proj_root), "session_id": "sess-h"}, state, home)


def test_compaction_hooks_keep_raw_text_and_store_compact_summary(tmp_path: Path) -> None:
    home, state, proj_root, _ = _env(tmp_path, decide=False)
    tfile = _long_session(tmp_path, "sess-k")
    base = {"cwd": str(proj_root), "session_id": "sess-k", "transcript_path": str(tfile)}

    # 壓縮前：原文先索引完、記一次壓縮；不輸出、不擋壓縮
    # 先經分派入口走一次：帶另一組暫存的狀態目錄與家目錄（不帶就會退回真實環境，護欄會擋），
    # 確認 PreCompact 真的被分派到壓縮前流程、不輸出；其餘三種事件也都把這組參數往下傳
    home2, state2, proj2, _ = _env(tmp_path / "via-dispatch", decide=False)
    where = {"env": {}, "state_dir": state2, "home": home2}
    via = {**base, "cwd": str(proj2)}
    got = mem_hook.dispatch(json.dumps({**via, "hook_event_name": "PreCompact", "trigger": "auto"}), [], **where)
    assert got is not None
    assert got == ""
    assert mem_notes.read_last_session(state2, "DemoProj")["compactions"] == 1
    assert mem_hook.dispatch(json.dumps({**via, "hook_event_name": "Stop"}), [], **where) == ""
    assert mem_notes.read_last_session(state2, "DemoProj")["key"] == "sess-k"
    assert mem_hook.dispatch(json.dumps({**via, "hook_event_name": "PostCompact", "compact_summary": "經分派入口存的壓縮摘要"}),
                             [], **where) == ""
    assert [n["meta"]["source"] for n in mem_notes.list_notes(state2, "DemoProj", ("summary",))] == ["compact"]
    started = mem_hook.dispatch(json.dumps({"hook_event_name": "SessionStart", "cwd": str(proj2), "session_id": "sess-y"}), [], **where)
    assert "⟦omnikit-mem" in started and "-p DemoProj" in started
    assert not mem_notes.list_notes(state, "DemoProj"), "經分派入口寫的東西只在那一組暫存目錄，沒有跑到別的狀態目錄"
    out = mem_hook.handle_stop(json.dumps({**base, "hook_event_name": "PreCompact"}), env={}, state_dir=state, home=home,
                               compacted=True)
    assert out == ""
    assert mem_notes.read_last_session(state, "DemoProj")["compactions"] == 1
    text = _cli(["search", "攔截器 refresh 遞迴"], cwd=proj_root, state=state, home=home)[1]
    assert _ids(text) and _ids(text)[0].startswith("ep:claude:sess-k:")
    assert mem_hook.event_of(json.dumps({"hook_event_name": "PreCompact"}), []) == "PreCompact"
    assert mem_hook.event_of("{}", ["--compact"]) == "PreCompact", "Codex 的別名腳本靠旗標進壓縮前流程"
    assert "--compact" in (SCRIPTS / "mem_compact_hook.py").read_text(encoding="utf-8")

    # 壓縮後（Claude Code 帶 compact_summary）：存成摘要，標未驗證與來源
    post = {**base, "hook_event_name": "PostCompact", "trigger": "auto",
            "compact_summary": "使用者要修 token 續期。已找到根因在攔截器遞迴，修正並補測試；待驗 iOS 背景喚醒。"}
    assert mem_hook.handle_post_compact(json.dumps(post), env={}, state_dir=state, home=home) == ""
    notes = mem_notes.list_notes(state, "DemoProj", ("summary",))
    assert len(notes) == 1 and notes[0]["meta"]["source"] == "compact" and notes[0]["meta"]["session"] == "sess-k"
    assert notes[0]["meta"]["decided_by"] == "agent" and "待驗 iOS 背景喚醒" in notes[0]["body"]
    text = _cli(["search", "待驗 iOS 背景喚醒", "--kind", "summary"], cwd=proj_root, state=state, home=home)[1]
    assert "〔未驗證，用前先查〕" in text and _ids(text) == [notes[0]["meta"]["id"]]

    # 壓縮摘要不是收尾摘要：下一場照樣提醒補那一場
    assert "backfill --session sess-k" in _start({"cwd": str(proj_root), "session_id": "sess-z"}, state, home)

    # 沒帶摘要欄位（Codex 的 PostCompact 文件沒有）就什麼都不寫
    before = len(mem_notes.list_notes(state, "DemoProj"))
    assert mem_hook.handle_post_compact(json.dumps({**base, "hook_event_name": "PostCompact"}), env={}, state_dir=state, home=home) == ""
    assert len(mem_notes.list_notes(state, "DemoProj")) == before

    # Codex 壓縮後的提醒：請 agent 把根因與未完事項記下來；放不下或盲審就不加
    hint = t3_watch._mem_compact_hint({**base, "source": "compact"}, {}, state, home, room=1200)
    assert "剛壓縮過" in hint and 'pitfall "<根因>" -p DemoProj' in hint and hint.strip().endswith("⟦/omnikit-mem⟧")
    assert t3_watch._mem_compact_hint({**base, "source": "compact"}, {}, state, home, room=20) == ""
    assert t3_watch._mem_compact_hint({**base, "source": "compact"}, {"OMNIKIT_BLIND": "1"}, state, home, room=1200) == ""

    # Antigravity 沒有壓縮事件；Stop 一律不輸出（避免觸發續跑）
    agy = mem_hook.handle_stop(json.dumps({"hookEventName": "Stop", "cwd": str(proj_root), "conversationId": "agy-1",
                                           "transcriptPath": str(tfile)}), env={}, state_dir=state, home=home)
    assert agy == ""


# ---------- 7. 盲審與評測不讀不寫；預設只搜當前專案 ----------

def test_blind_and_eval_sessions_neither_read_nor_write(tmp_path: Path) -> None:
    home, state, proj_root, did = _env(tmp_path)
    _cli(["pitfall", "ISOLATION-CANARY-551 這條記憶不該被盲審對話看到。"], cwd=proj_root, state=state, home=home)
    scratch = home / ".t3" / "scratch" / "wt-eval"
    scratch.mkdir(parents=True)
    temp_dir = tmp_path / "sys_temp" / "work"
    temp_dir.mkdir()
    blind_wt = home / ".t3" / "worktrees" / "DemoProj" / "blind-review-stage1"
    blind_wt.mkdir(parents=True)
    notes_before = len(mem_notes.list_notes(state, "DemoProj"))
    files_before = _mem_files(state)

    cases = [(proj_root, {"OMNIKIT_BLIND": "1"}), (proj_root, {"OMNIKIT_EVAL_ISOLATED": "1"}), (proj_root, {"OMNIKIT_MEM": "off"}),
             (scratch, {}), (temp_dir, {}), (blind_wt, {})]
    for cwd, env in cases:
        for argv in (["search", "ISOLATION-CANARY-551", "-p", "DemoProj"], ["get", did, "-p", "DemoProj"],
                     ["context", did, "-p", "DemoProj"], ["hot", "-p", "DemoProj"], ["list", "-p", "DemoProj"]):
            rc, out = _cli(argv, cwd=cwd, state=state, home=home, env=env)
            assert rc == 0 and "已隔離" in out, (cwd, env, argv)
            assert "ISOLATION-CANARY-551" not in out and did not in out, (cwd, env, argv)
        for argv in (["pitfall", "盲審對話想偷寫一條記憶", "-p", "DemoProj"], ["summary", "盲審對話想偷寫摘要", "-p", "DemoProj"],
                     ["forget", did, "-p", "DemoProj"], ["reindex", "-p", "DemoProj"], ["init", "-p", "DemoProj"]):
            rc, out = _cli(argv, cwd=cwd, state=state, home=home, env=env)
            assert rc == 3 and "已隔離" in out, (cwd, env, argv)
        stop = {"hook_event_name": "Stop", "cwd": str(cwd), "session_id": "blind-1",
                "transcript_path": str(_long_session(tmp_path, "blind-1"))}
        assert mem_hook.handle_stop(json.dumps(stop), env=env, state_dir=state, home=home) == ""
        post = {**stop, "hook_event_name": "PostCompact", "compact_summary": "盲審對話的壓縮摘要不該被存下來。"}
        assert mem_hook.handle_post_compact(json.dumps(post), env=env, state_dir=state, home=home) == ""
        assert _start({"cwd": str(cwd), "session_id": "blind-2"}, state, home, env=env) == ""
    assert len(mem_notes.list_notes(state, "DemoProj")) == notes_before
    assert _mem_files(state) == files_before, "盲審與評測對話不得在記憶目錄留下任何檔案"
    assert mem_search.search(state, "DemoProj", "ISOLATION-CANARY-551", env={"OMNIKIT_BLIND": "1"})["results"] == []
    assert mem_notes.write_note(state, "DemoProj", "pitfall", "直接呼叫函式也不行", env={"OMNIKIT_EVAL_ISOLATED": "1"})["ok"] is False


def test_search_defaults_to_current_project_and_never_crosses_domains(tmp_path: Path) -> None:
    home, state, root_a, _ = _env(tmp_path, "ProjA", "personal", decide=False)
    _, _, root_b, _ = _env(tmp_path, "ProjB", "personal", decide=False)
    _, _, root_w, _ = _env(tmp_path, "ProjW", "work/acme", decide=False)

    def note(root: Path, text: str) -> str:
        return json.loads(_cli(["pitfall", text, "--json"], cwd=root, state=state, home=home)[1])["id"]

    a = note(root_a, "SHARED-TOPIC-77 在 ProjA 的做法是先鎖表再搬資料。")
    b = note(root_b, "SHARED-TOPIC-77 在 ProjB 的做法是線上雙寫。")
    w = note(root_w, "SHARED-TOPIC-77 在公司專案的做法屬於內部資訊。")

    assert _ids(_cli(["search", "SHARED-TOPIC-77 做法"], cwd=root_a, state=state, home=home)[1]) == [a]
    cross = _cli(["search", "SHARED-TOPIC-77 做法", "--cross-project"], cwd=root_a, state=state, home=home)[1]
    assert set(_ids(cross)) == {a, b} and w not in cross, "跨專案也只跨同一個領域"
    assert "踩坑@ProjB" in next(ln for ln in cross.splitlines() if b in ln), "別的專案的結果要標出專案"
    assert "@" not in next(ln for ln in cross.splitlines() if ln.split("｜")[0].endswith(a)).split("｜")[2]
    assert _ids(_cli(["search", "SHARED-TOPIC-77 做法", "--cross-project"], cwd=root_w, state=state, home=home)[1]) == [w]
    # 文件層也擋：拿個人領域去搜公司專案的索引，一筆都不回
    assert mem_search.search(state, "ProjW", "SHARED-TOPIC-77 做法", domain="personal", env={})["results"] == []


# ---------- 8. 健檢：真的來回一次 ----------

def test_doctor_roundtrip_writes_finds_from_another_folder_forgets_and_leaves_nothing(tmp_path: Path) -> None:
    home, state, proj_root, _ = _env(tmp_path)
    other = tmp_path / "elsewhere"
    other.mkdir()
    before = {p.relative_to(state).as_posix() for p in state.rglob("*") if p.is_file()}
    seen: list[tuple[str, str]] = []
    inner = omnikit_mem._inprocess_runner(home)

    def spy(argv, cwd, env):
        seen.append((argv[2], str(cwd)))
        return inner(argv, cwd, env)

    res = omnikit_mem.roundtrip(state, runner=spy, env={}, home=home, cwd_a=proj_root, cwd_b=other)
    assert res["ok"] is True and "\n" not in res["line"]
    assert res["line"].startswith("記憶來回測試：通過（寫入→換資料夾搜到→忘掉→搜不到；")
    assert [s[0] for s in seen] == ["pitfall", "search", "forget", "search"]
    assert seen[0][1] == str(proj_root) and seen[1][1] == str(other) and seen[1][1] != seen[0][1]
    after = {p.relative_to(state).as_posix() for p in state.rglob("*") if p.is_file()}
    assert after - before <= {"locks/status.lock"}, f"來回測試留下了測試資料：{sorted(after - before)}"
    assert not (state / "status" / omnikit_mem.SELFCHECK_PROJECT).exists()
    assert not (state / "mem" / omnikit_mem.SELFCHECK_PROJECT).exists()

    # 壞掉時要講出是哪一步，而且照樣清乾淨
    def broken_search(argv, cwd, env):
        return (0, "查無符合的記憶") if argv[2] == "search" else inner(argv, cwd, env)

    bad = omnikit_mem.roundtrip(state, runner=broken_search, env={}, home=home, cwd_a=proj_root, cwd_b=other)
    assert bad["ok"] is False and "換資料夾後搜不到" in bad["line"]
    assert not (state / "status" / omnikit_mem.SELFCHECK_PROJECT).exists()

    def never_forgets(argv, cwd, env):
        return (0, "已忘掉") if argv[2] == "forget" else inner(argv, cwd, env)

    bad2 = omnikit_mem.roundtrip(state, runner=never_forgets, env={}, home=home, cwd_a=proj_root, cwd_b=other)
    assert bad2["ok"] is False and "忘掉後還搜得到" in bad2["line"]
    assert not (state / "status" / omnikit_mem.SELFCHECK_PROJECT).exists()

    # 盲審對話或隔離資料夾：照實說略過，不當成通過
    skipped = omnikit_mem.roundtrip(state, env={"OMNIKIT_BLIND": "1"}, home=home, cwd_a=proj_root, cwd_b=other)
    assert skipped.get("skipped") is True and "略過" in skipped["line"]
    iso = omnikit_mem.roundtrip(state, env={}, home=home, cwd_a=proj_root, cwd_b=home / ".t3" / "scratch" / "x")
    assert iso.get("skipped") is True

    # 指令與健檢列：一行結果
    rc, line = _cli(["doctor"], cwd=proj_root, state=state, home=home)
    assert rc == 0 and line.startswith("記憶來回測試：通過（") and "\n" not in line
    env_obj = sync.Env(repo=ROOT, home=home, state=state, environ={})
    rows = doctor.check_mem_roundtrip(env_obj, {})
    assert len(rows) == 1 and rows[0]["status"] == doctor.OK and "寫入→換資料夾搜到→忘掉→搜不到" in rows[0]["detail"]
    warn = doctor.check_mem_roundtrip(env_obj, {"OMNIKIT_BLIND": "1"})
    assert warn[0]["status"] == doctor.WARN
    fail = doctor.check_mem_roundtrip(env_obj, {}, runner=broken_search)
    assert fail[0]["status"] == doctor.FAIL


def test_roundtrip_still_runs_when_state_dir_sits_in_an_isolated_temp_root(tmp_path: Path) -> None:
    """狀態目錄放在暫存區（試用、CI）時，第二個資料夾改用別的非隔離資料夾，照樣真的來回一次；第一個資料夾在隔離區才略過。"""
    home, _state, proj_root, _ = _env(tmp_path)
    temp_state = tmp_path / "sys_temp" / "trial-state"  # autouse fixture 把 tmp_path/sys_temp 當成系統暫存根
    seen: list[tuple[str, str]] = []
    inner = omnikit_mem._inprocess_runner(home)

    def spy(argv, cwd, env):
        seen.append((argv[2], str(cwd)))
        return inner(argv, cwd, env)

    res = omnikit_mem.roundtrip(temp_state, runner=spy, env={}, home=home, cwd_a=proj_root)
    assert res["ok"] is True and not res.get("skipped"), res["line"]
    assert res["line"].startswith("記憶來回測試：通過（寫入→換資料夾搜到→忘掉→搜不到；")
    assert [s[0] for s in seen] == ["pitfall", "search", "forget", "search"]
    assert seen[1][1] == str(proj_root.parent) and seen[1][1] != seen[0][1]  # 沒有拿隔離區裡的狀態目錄當第二個資料夾
    assert not (temp_state / "status" / omnikit_mem.SELFCHECK_PROJECT).exists()
    assert not (proj_root / "engine").exists()  # 候選資料夾不存在就不用，也不會替別人的專案建資料夾

    # 呼叫端明確指定的第二個資料夾在隔離區：不偷換，照實略過，也不在隔離區建資料夾
    picked = tmp_path / "sys_temp" / "picked"
    iso = omnikit_mem.roundtrip(temp_state, runner=spy, env={}, home=home, cwd_a=proj_root, cwd_b=picked)
    assert iso.get("skipped") is True and str(picked) in iso["line"] and not picked.exists()

    # 第一個資料夾就在隔離區：略過，講的是第一個資料夾
    seen.clear()
    iso_a = omnikit_mem.roundtrip(temp_state, runner=spy, env={}, home=home, cwd_a=tmp_path / "sys_temp" / "repo")
    assert iso_a.get("skipped") is True and "repo" in iso_a["line"] and seen == []

    # 健檢列：狀態目錄在暫存區也是真的測過的 OK，不是略過的 WARN
    rows = doctor.check_mem_roundtrip(sync.Env(repo=ROOT, home=home, state=temp_state, environ={}), {})
    assert rows[0]["status"] == doctor.OK and "寫入→換資料夾搜到→忘掉→搜不到" in rows[0]["detail"]


# ---------- 9. 跨家審查第 2 輪的 8 項阻擋缺陷（每項一條回歸測試） ----------

def _linked_worktree(main_root: Path, wt_dir: Path, *, branch: str = "") -> Path:
    """只用檔案造一個 linked worktree（不開 git 子行程）；branch 不給就是 detached HEAD。"""
    meta = main_root / ".git" / "worktrees" / wt_dir.name
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "commondir").write_text("../..\n", encoding="utf-8")
    (meta / "HEAD").write_text(f"ref: refs/heads/{branch}\n" if branch else "0" * 40 + "\n", encoding="utf-8")
    wt_dir.mkdir(parents=True, exist_ok=True)
    (wt_dir / ".git").write_text(f"gitdir: {meta.as_posix()}\n", encoding="utf-8")
    return wt_dir


def _alias(alias: Path, target: Path) -> Path:
    """替資料夾做一個別名：Windows 用 junction（不需要額外權限），其他系統用 symlink。"""
    alias.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(alias), str(target)], check=True, capture_output=True)
    else:
        os.symlink(target, alias, target_is_directory=True)
    return alias


def _drop_alias(alias: Path) -> None:
    (os.rmdir if os.name == "nt" else os.unlink)(alias)  # 只拿掉別名本身，不動它指到的資料夾


def _snap(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def _stop(cwd: Path, sid: str, tfile: Path, state: Path, home: Path) -> str:
    payload = {"hook_event_name": "Stop", "cwd": str(cwd), "session_id": sid, "transcript_path": str(tfile)}
    return mem_hook.handle_stop(json.dumps(payload), env={}, state_dir=state, home=home)


def test_doctor_roundtrip_never_touches_a_real_project_that_shares_the_selfcheck_name(tmp_path: Path) -> None:
    """第 1 項：使用者自己有個專案就叫 omnikit-selfcheck；健檢只能清自己寫的那一筆，不能動這個專案的任何檔案。"""
    name = omnikit_mem.SELFCHECK_PROJECT
    home, state, proj_root, _ = _env(tmp_path, name)
    other = tmp_path / "elsewhere"
    other.mkdir()

    def note(kind: str, text: str) -> str:
        return json.loads(_cli([kind, text, "--json"], cwd=proj_root, state=state, home=home)[1])["id"]

    pit = note("pitfall", "REAL-OWNER-TRUTH-417 這是使用者自己那個同名專案的踩坑。")
    summ = note("summary", "REAL-OWNER-TRUTH-417 使用者自己的收尾摘要。")
    assert _cli(["forget", note("pitfall", "這一條使用者自己忘掉了。")], cwd=proj_root, state=state, home=home)[0] == 0
    assert _stop(proj_root, "owner-1", _long_session(tmp_path, "owner-1"), state, home) == ""
    truth_dir, mem_dir = state / "status" / name, state / "mem" / name
    truth_before, mem_before = _snap(truth_dir), _snap(mem_dir)
    assert {"forget.jsonl", "last-session.json", "index.sqlite", "episodic.sqlite"} <= set(mem_before)
    assert sum(k.endswith(".md") for k in truth_before) == 3  # 一條決策、一條踩坑、一條摘要

    used: list[str] = []
    rules: list[str] = []
    inner = omnikit_mem._inprocess_runner(home)

    def spy(argv, cwd, env):
        used.append(argv[argv.index("-p") + 1])
        rules.append(str(env.get("OMNIKIT_DOMAIN_RULES") or ""))
        return inner(argv, cwd, env)

    def broken_search(argv, cwd, env):
        return (0, "查無符合的記憶") if argv[2] == "search" else spy(argv, cwd, env)

    def never_forgets(argv, cwd, env):
        return (0, "已忘掉") if argv[2] == "forget" else spy(argv, cwd, env)

    def leftovers() -> list[str]:
        return [p.name for base in (state / "status", state / "mem") for p in base.iterdir() if p.name.startswith(name + "-")]

    outcomes = []
    for runner in (spy, broken_search, never_forgets):
        res = omnikit_mem.roundtrip(state, runner=runner, env={}, home=home, cwd_a=proj_root, cwd_b=other)
        outcomes.append((res["ok"], bool(res.get("skipped"))))
        assert _snap(truth_dir) == truth_before, "健檢動到了同名專案的真相檔"
        assert _snap(mem_dir) == mem_before, "健檢動到了同名專案的索引、忘記清單或對話原文"
        assert leftovers() == [], "健檢自己的測試資料沒清乾淨"
    assert outcomes == [(True, False), (False, False), (False, False)]
    # 測試資料寫在「這一次專用」的代號底下，每次都不一樣，而且不是使用者那個專案
    assert all(re.fullmatch(re.escape(name) + r"-[0-9a-f]{8}", p) for p in used) and len(set(used)) == 3

    # 使用者的記憶都還讀得到
    for doc_id in (pit, summ):
        rc, text = _cli(["get", doc_id], cwd=proj_root, state=state, home=home)
        assert rc == 0 and "REAL-OWNER-TRUTH-417" in text
    assert "token 續期" in _cli(["search", "token 續期 攔截器"], cwd=proj_root, state=state, home=home)[1]

    # 收尾函式只認這次專用的代號：傳進既有專案的代號什麼都不做
    for pid in (name, "DemoProj", name + "-zzzzzzzz", name + "-0123456"):
        omnikit_mem._cleanup_selfcheck(state, pid)
    assert _snap(truth_dir) == truth_before

    # 在工作領域的專案裡跑健檢：測試專案跟著那個領域走，不會被領域邊界擋成略過
    _, _, root_w, _ = _env(tmp_path, "WorkProj", "work/acme", decide=False)
    used.clear()
    rules.clear()
    res_w = omnikit_mem.roundtrip(state, runner=spy, env={}, home=home, cwd_a=root_w, cwd_b=other)
    assert res_w["ok"] is True and not res_w.get("skipped"), res_w["line"]
    assert rules and all(r.startswith(f"{used[0].lower()}=work/acme,") for r in rules)
    assert leftovers() == []
    # 第二個資料夾是別的領域的專案：照實說略過，不偷換、不當成通過
    crossed = omnikit_mem.roundtrip(state, runner=spy, env={}, home=home, cwd_a=proj_root, cwd_b=root_w)
    assert crossed.get("skipped") is True and str(root_w) in crossed["line"] and "領域" in crossed["line"]
    assert leftovers() == []


def test_blind_worktree_reached_through_a_neutral_alias_is_still_isolated(tmp_path: Path) -> None:
    """第 2 項：盲審 worktree 從工作區外、名字中性的 junction／symlink 進去，再帶 -p，搜尋與寫入都要照真實路徑拒絕。"""
    home, state, proj_root, did = _env(tmp_path)
    canary = "ALIAS-CANARY-733"
    _cli(["pitfall", f"{canary} 這條記憶不該被盲審對話看到。"], cwd=proj_root, state=state, home=home)
    wt_base = home / ".t3" / "worktrees" / "DemoProj"
    good = _linked_worktree(proj_root, wt_base / "normal-task")
    blind = _linked_worktree(proj_root, wt_base / "review-detached")
    blind_elsewhere = _linked_worktree(proj_root, tmp_path / "wt-elsewhere" / "blind-stage1")  # 不在 ~/.t3/worktrees 底下
    blind_copy = wt_base / "eval-copy"  # 不是 linked worktree，是放在 worktrees/<專案>/ 底下的一份獨立副本
    (blind_copy / ".git").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    targets = {"neutral": blind, "plain": blind_elsewhere, "copy": blind_copy}
    aliases = [_alias(outside / name, target) for name, target in targets.items()]
    ok_alias = _alias(outside / "fine", good)
    notes_before, files_before = len(mem_notes.list_notes(state, "DemoProj")), _mem_files(state)
    try:
        for alias in aliases:
            assert alias.resolve() == targets[alias.name].resolve()
            allowed, why, _ = mem_gate.should_inject({"cwd": str(alias)}, env={}, state_dir=state, home=home)
            assert allowed is False and why.startswith("G6:blind_worktree_token:"), (alias, why)
            for argv in (["search", canary, "-p", "DemoProj"], ["search", canary], ["get", did, "-p", "DemoProj"],
                         ["context", did, "-p", "DemoProj"], ["hot", "-p", "DemoProj"], ["list", "-p", "DemoProj"]):
                rc, out = _cli(argv, cwd=alias, state=state, home=home)
                assert rc == 0 and "已隔離" in out and canary not in out and did not in out, (alias, argv, out)
            for argv in (["pitfall", "從別名偷寫一條", "-p", "DemoProj"], ["summary", "從別名偷寫摘要", "-p", "DemoProj"],
                         ["forget", did, "-p", "DemoProj"], ["reindex", "-p", "DemoProj"], ["init", "-p", "DemoProj"]):
                rc, out = _cli(argv, cwd=alias, state=state, home=home)
                assert rc == 3 and "已隔離" in out, (alias, argv, out)
            assert _stop(alias, "alias-1", _long_session(tmp_path, "alias-1"), state, home) == ""
            assert _start({"cwd": str(alias), "session_id": "alias-2"}, state, home) == ""
        assert len(mem_notes.list_notes(state, "DemoProj")) == notes_before
        assert _mem_files(state) == files_before, "從別名進盲審 worktree 不得在記憶目錄留下任何檔案"
        assert "從別名偷寫" not in _cli(["search", "從別名偷寫"], cwd=proj_root, state=state, home=home)[1]

        # 對照：一般的路都還通（一般 worktree、指到一般 worktree 的別名、專案外的資料夾、Windows 上大小寫不同的同一條路徑）
        readable = [(good, ["search", canary]), (good, ["search", canary, "-p", "DemoProj"]),
                    (ok_alias, ["search", canary]), (ok_alias, ["search", canary, "-p", "DemoProj"]),
                    (outside, ["search", canary, "-p", "DemoProj"])]
        if os.name == "nt":
            shouted = Path(str(proj_root).upper())
            readable += [(shouted, ["search", canary]), (shouted, ["search", canary, "-p", "DemoProj"])]
        for cwd, argv in readable:
            rc, out = _cli(argv, cwd=cwd, state=state, home=home)
            assert rc == 0 and canary in out, (cwd, argv, out)
    finally:
        for alias in (*aliases, ok_alias):
            _drop_alias(alias)


def test_explicit_project_and_reclassified_memories_respect_the_domain_boundary(tmp_path: Path) -> None:
    """第 3 項：-p 跨不過領域；專案事後改領域，舊領域寫下的內容不會交給新領域（搜尋、前後文、全文、列表、開場注入、補摘要）。"""
    home, state, root_w, _ = _env(tmp_path, "ProjW", "work/acme", decide=False)
    _, _, root_p, _ = _env(tmp_path, "ProjP", "personal", decide=False)
    _, _, root_p2, _ = _env(tmp_path, "ProjP2", "personal", decide=False)
    _, _, root_corp, _ = _env(tmp_path, "ProjCorp", "work", decide=False)
    outside = tmp_path / "outside"
    outside.mkdir()
    cfg = state / "cockpit" / "config.json"

    def cli(argv: list[str], cwd: Path) -> tuple[int, str]:
        return _cli(argv, cwd=cwd, state=state, home=home)

    def set_domain(project_id: str, domain: str) -> None:
        rows = json.loads(cfg.read_text(encoding="utf-8"))["projects"]
        cfg.write_text(json.dumps({"projects": [{**r, "domain": domain} if r["id"] == project_id else r for r in rows]},
                                  ensure_ascii=False), encoding="utf-8")

    wid = json.loads(cli(["summary", "WORK-CANARY-204 公司專案的收尾摘要，屬於內部資訊。", "--session", "w-0", "--json"], root_w)[1])["id"]
    pid_note = json.loads(cli(["pitfall", "PERSONAL-CANARY-318 個人專案的踩坑。", "--json"], root_p)[1])["id"]
    corp_note = json.loads(cli(["pitfall", "CORP-CANARY-560 公司共用層的踩坑。", "--json"], root_corp)[1])["id"]

    # -p 指到別的領域：讀寫都拒絕，內容與 ID 都不外流；兩個方向都一樣
    for cwd, target, canary, doc_id in ((root_w, "ProjP", "PERSONAL-CANARY-318", pid_note), (root_p, "ProjW", "WORK-CANARY-204", wid)):
        for argv in (["search", canary], ["get", doc_id], ["context", doc_id], ["list"], ["hot"]):
            rc, out = cli([*argv, "-p", target], cwd)
            assert rc == 2 and "跨領域" in out and canary not in out and doc_id not in out, (cwd.name, argv, out)
        before = len(mem_notes.list_notes(state, target))
        for argv in (["pitfall", "跨領域偷寫一條"], ["summary", "跨領域偷寫摘要"], ["forget", doc_id]):
            rc, out = cli([*argv, "-p", target], cwd)
            assert rc == 2 and "跨領域" in out, (cwd.name, argv, out)
        assert len(mem_notes.list_notes(state, target)) == before and mem_notes.find_note(state, target, doc_id) is not None
    # 跟 --cross-project 同一條規則：子領域讀得到上層領域的專案，反過來不行
    assert "CORP-CANARY-560" in cli(["search", "CORP-CANARY-560", "-p", "ProjCorp"], root_w)[1]
    rc, out = cli(["search", "WORK-CANARY-204", "-p", "ProjW"], root_corp)
    assert rc == 2 and "WORK-CANARY-204" not in out
    # 對照：同領域的專案、不在任何專案裡的資料夾、專案指到自己，都照常
    assert "PERSONAL-CANARY-318" in cli(["search", "PERSONAL-CANARY-318", "-p", "ProjP"], root_p2)[1]
    assert "PERSONAL-CANARY-318" in cli(["search", "PERSONAL-CANARY-318", "-p", "ProjP"], outside)[1]
    assert "WORK-CANARY-204" in cli(["search", "WORK-CANARY-204", "-p", "ProjW"], outside)[1]
    assert "WORK-CANARY-204" in cli(["search", "WORK-CANARY-204", "-p", "ProjW"], root_w)[1]
    assert corp_note in cli(["list", "-p", "ProjCorp"], root_w)[1]

    # 還在工作領域時：每一條讀取路徑都看得到
    assert "WORK-CANARY-204" in cli(["search", "WORK-CANARY-204"], root_w)[1]
    assert "WORK-CANARY-204" in cli(["context", wid], root_w)[1] and "WORK-CANARY-204" in cli(["get", wid], root_w)[1]
    assert wid in cli(["list"], root_w)[1]
    assert "WORK-CANARY-204" in _start({"cwd": str(root_w), "session_id": "w-1"}, state, home)

    # 專案在名冊被改成個人領域：工作領域寫下的那一條，哪一條路都讀不到（連 ID 都不回印）
    set_domain("ProjW", "personal")
    for argv in (["search", "WORK-CANARY-204"], ["context", wid], ["get", wid], ["list"], ["hot"]):
        rc, out = cli(argv, root_w)
        assert "WORK-CANARY-204" not in out and wid not in out, (argv, out)
    assert cli(["context", wid], root_w)[0] == 1 and cli(["get", wid], root_w)[0] == 1
    assert "WORK-CANARY-204" not in _start({"cwd": str(root_w), "session_id": "w-2"}, state, home)
    assert "WORK-CANARY-204" not in cli(["search", "WORK-CANARY-204", "-p", "ProjW"], root_p)[1]  # 同為個人領域的別的專案也讀不到
    assert mem_search.get(state, "ProjW", wid, env={})["ok"] is False
    assert mem_search.context(state, "ProjW", wid, env={})["ok"] is False
    assert mem_notes.latest_summary(state, "ProjW", "personal") is None
    # 真相檔沒有被改，原本的領域還是讀得到（記憶跟著寫下時的領域走）
    assert mem_search.get(state, "ProjW", wid, domain="work/acme", env={})["ok"] is True
    assert mem_notes.latest_summary(state, "ProjW", "work/acme")["meta"]["id"] == wid
    # 改領域之後新寫的，就是新領域的
    new_id = json.loads(cli(["summary", "AFTER-MOVE-771 改成個人專案之後寫的摘要。", "--session", "w-9", "--json"], root_w)[1])["id"]
    assert "AFTER-MOVE-771" in _start({"cwd": str(root_w), "session_id": "w-3"}, state, home)
    assert new_id in cli(["list"], root_w)[1] and wid not in cli(["list"], root_w)[1]

    # 對話原文與補摘要提醒同一條規則：工作領域收錄的那一場，改領域後不提醒、不印節錄、前後文也讀不到
    set_domain("ProjW", "work/acme")
    assert _stop(root_w, "w-long", _long_session(tmp_path, "w-long"), state, home) == ""
    ep = next(i for i in _ids(cli(["search", "refresh 攔截器 遞迴", "--kind", "episodic"], root_w)[1]))
    assert "backfill --session w-long" in _start({"cwd": str(root_w), "session_id": "w-4"}, state, home)
    assert cli(["backfill", "--session", "w-long"], root_w)[0] == 0 and "攔截器" in cli(["context", ep], root_w)[1]
    set_domain("ProjW", "personal")
    opened = _start({"cwd": str(root_w), "session_id": "w-5"}, state, home)
    assert "backfill" not in opened and "AFTER-MOVE-771" in opened
    rc, out = cli(["backfill", "--session", "w-long"], root_w)
    assert rc == 1 and "攔截器" not in out
    rc, out = cli(["context", ep], root_w)
    assert rc == 1 and "攔截器" not in out
    assert "攔截器" not in cli(["search", "refresh 攔截器 遞迴"], root_w)[1]
    # 同一場在改領域之後又接著寫：新收錄的那幾則是新領域的，看它的前後文與補摘要節錄時，舊領域的那幾則不會跟著出來
    tfile = tmp_path / "t" / "w-long.jsonl"
    with tfile.open("a", encoding="utf-8") as fh:
        for role, text in (("user", "MOVED-TURN-433 改成個人專案後的新問題"), ("assistant", "MOVED-TURN-433 這是改領域之後的回覆。")):
            fh.write(json.dumps({"type": role, "timestamp": "2026-12-03T08:00:00Z",
                                 "message": {"role": role, "content": [{"type": "text", "text": text}]}}, ensure_ascii=False) + "\n")
    assert _stop(root_w, "w-long", tfile, state, home) == ""
    moved = _ids(cli(["search", "MOVED-TURN-433 回覆", "--kind", "episodic"], root_w)[1])[0]
    rc, out = cli(["context", moved, "--before", "9", "--after", "9"], root_w)
    assert rc == 0 and "MOVED-TURN-433" in out and "攔截器" not in out and "token" not in out
    rc, out = cli(["backfill", "--session", "w-long"], root_w)
    assert rc == 0 and "MOVED-TURN-433" in out and "攔截器" not in out and "token" not in out


def test_nested_independent_repo_gets_its_own_project_not_the_outer_one(tmp_path: Path) -> None:
    """第 4 項：外層專案已登記，內層有自己 .git 的專案裡的對話歸內層（自動登記內層），外層搜不到、開場也不注入外層的記憶。"""
    home, state, proj_root, did = _env(tmp_path)
    nested = proj_root / "vendor" / "VendorRepo"
    (nested / ".git").mkdir(parents=True)
    (nested / "src").mkdir()
    plain = proj_root / "docs"
    plain.mkdir()
    own_wt = _linked_worktree(proj_root, proj_root / ".claude" / "worktrees" / "feat-x", branch="feat-x")
    submodule = proj_root / "third_party" / "sub"
    submodule.mkdir(parents=True)
    (submodule / ".git").write_text("gitdir: ../../.git/modules/sub\n", encoding="utf-8")

    def gate(cwd: Path) -> tuple[bool, str, str]:
        ok, why, proj = mem_gate.should_inject({"cwd": str(cwd)}, env={}, state_dir=state, home=home)
        return ok, why, (proj or {}).get("project_id", "")

    for cwd in (nested, nested / "src", submodule):
        assert gate(cwd) == (False, "G5:nested_repo_unregistered", ""), cwd
    for cwd in (proj_root, plain, own_wt):  # 外層自己的資料夾與外層自己的 worktree 不受影響
        assert gate(cwd) == (True, "G4:registered_project", "DemoProj"), cwd

    # 內層還沒登記：開場不注入外層的決策，讀取也不會去讀外層
    assert did in _start({"cwd": str(plain), "session_id": "o-0"}, state, home)
    assert _start({"cwd": str(nested / "src"), "session_id": "v-0"}, state, home) == ""
    rc, out = _cli(["search", "bigram 分詞"], cwd=nested / "src", state=state, home=home)
    assert rc == 2 and "還沒登記" in out and did not in out

    # 內層收尾：原文歸內層，自動登記的是內層的根目錄（不是 src，也不是外層）
    tfile = _transcript(tmp_path / "t" / "vendor-1.jsonl", [
        ("user", "VENDOR-CANARY-842 這個相依套件要怎麼升級"),
        ("assistant", "VENDOR-CANARY-842 先鎖版本，再跑相容性測試。"),
    ])
    assert _stop(nested / "src", "vendor-1", tfile, state, home) == ""
    assert json.loads((state / "mem" / "projects.json").read_text(encoding="utf-8"))["projects"] == [
        {"id": "VendorRepo", "path": str(nested)}]
    assert (state / "mem" / "vendorrepo" / "episodic.sqlite").is_file()
    assert not (state / "mem" / "demoproj" / "episodic.sqlite").exists(), "內層的對話原文被寫進了外層專案"
    assert "VENDOR-CANARY-842" not in _cli(["search", "VENDOR-CANARY-842 升級"], cwd=proj_root, state=state, home=home)[1]
    assert "VENDOR-CANARY-842" in _cli(["search", "VENDOR-CANARY-842 升級"], cwd=nested / "src", state=state, home=home)[1]
    assert gate(nested / "src") == (True, "G4:registered_project", "VendorRepo")

    # 寫入指令同一條規則；外層資料夾裡的對話與記憶照樣歸外層
    inner_note = json.loads(_cli(["pitfall", "INNER-NOTE-655 內層專案的踩坑。", "--json"], cwd=nested, state=state, home=home)[1])
    assert Path(inner_note["path"]).is_relative_to(state / "status" / "VendorRepo")
    assert _stop(plain, "outer-1", _long_session(tmp_path, "outer-1"), state, home) == ""
    assert (state / "mem" / "demoproj" / "episodic.sqlite").is_file()
    assert "攔截器" in _cli(["search", "refresh 攔截器"], cwd=plain, state=state, home=home)[1]
    assert "攔截器" not in _cli(["search", "refresh 攔截器"], cwd=nested, state=state, home=home)[1]


def test_corrupt_project_registry_is_reported_and_never_overwritten(tmp_path: Path) -> None:
    """第 5 項：專案名冊殘缺或形狀不對時，逐位元組保留原檔、回報名冊損壞、傳回非零；修好之後照常，8 個同時登記一筆不少。"""
    home, state, proj_root, _ = _env(tmp_path, decide=False)
    other = tmp_path / "elsewhere"
    other.mkdir()
    reg = state / "mem" / "projects.json"

    def repo(name: str) -> Path:
        (tmp_path / "repos" / name / ".git").mkdir(parents=True)
        return tmp_path / "repos" / name

    first = repo("First")
    assert _cli(["init"], cwd=first, state=state, home=home)[0] == 0
    good = reg.read_bytes()
    damaged = {
        "少了結尾的括號": good.rstrip()[:-1],
        "整份是陣列": b"[]",
        "projects 不是清單": b'{"projects": "x"}',
        "有一列缺 path": b'{"projects": [{"id": "First"}]}',
        "有一列不是物件": b'{"projects": ["First"]}',
        "不是 UTF-8": b"\xff\xfe\x00{",
        "空檔": b"",
    }
    for n, (label, raw) in enumerate(damaged.items()):
        reg.write_bytes(raw)
        fresh = repo(f"Fresh{n}")
        for cwd, argv in ((fresh, ["init"]), (fresh, ["pitfall", "名冊壞掉時想寫一條"]), (fresh, ["search", "任何詞"]),
                          (first, ["search", "任何詞"]), (other, ["search", "任何詞", "-p", "Unlisted"])):
            rc, out = _cli(argv, cwd=cwd, state=state, home=home)
            assert rc == 1 and "專案名冊損壞" in out and str(reg) in out, (label, argv, out)
        with pytest.raises(omnikit_mem.RegistryCorrupt):
            omnikit_mem.register_project(state, fresh, env={})
        assert _stop(fresh, f"s-{n}", _long_session(tmp_path, f"s-{n}"), state, home) == ""
        assert not (state / "mem" / f"fresh{n}").exists() and not (state / "status" / f"Fresh{n}").exists(), label
        health = omnikit_mem.roundtrip(state, env={}, home=home, cwd_a=proj_root, cwd_b=other)
        assert health["ok"] is False and "專案名冊損壞" in health["line"], label
        assert reg.read_bytes() == raw, f"{label}：壞掉的名冊被改寫了"
        assert sorted(p.name for p in reg.parent.iterdir() if p.is_file()) == ["projects.json"], label
        # 登記在別處（戰情台設定）的專案不靠這份名冊，照常可用
        assert _cli(["search", "任何詞"], cwd=proj_root, state=state, home=home)[0] == 0

    # 修好之後照常登記；手寫的其他欄位與每一列的額外欄位都原樣留著
    reg.write_text(json.dumps({"note": "手寫的備註", "projects": [{"id": "First", "path": str(first), "domain": "work/acme"}]}),
                   encoding="utf-8")
    assert _cli(["init"], cwd=repo("Later"), state=state, home=home)[0] == 0
    doc = json.loads(reg.read_text(encoding="utf-8"))
    assert doc["note"] == "手寫的備註" and doc["projects"] == [
        {"id": "First", "path": str(first), "domain": "work/acme"}, {"id": "Later", "path": str(tmp_path / "repos" / "Later")}]

    # 名冊正常時，8 個同時登記全部成功、一筆不少
    roots = [repo(f"Concurrent{i}") for i in range(8)]
    codes: list[int | None] = [None] * 8

    def register(i: int) -> None:
        codes[i] = _cli(["init"], cwd=roots[i], state=state, home=home)[0]

    threads = [threading.Thread(target=register, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert codes == [0] * 8
    ids = [p["id"] for p in json.loads(reg.read_text(encoding="utf-8"))["projects"]]
    assert sorted(ids) == sorted(["First", "Later", *(f"Concurrent{i}" for i in range(8))])


def test_forgotten_note_id_is_never_reissued_and_retrying_forget_is_harmless(tmp_path: Path) -> None:
    """第 6 項：忘掉之後同一天同標題的新筆記拿到不同的 ID；拿舊 ID 重試 forget 不會刪到新的那一條。"""
    home, state, proj_root, _ = _env(tmp_path, decide=False)

    def cli(argv: list[str]) -> tuple[int, str]:
        return _cli(argv, cwd=proj_root, state=state, home=home)

    def write(kind: str, text: str) -> dict:
        return json.loads(cli([kind, text, "--title", "same-title", "--json"])[1])

    old = write("pitfall", "OLD-BODY-128 舊的那一條。")
    assert cli(["forget", old["id"]])[0] == 0 and not Path(old["path"]).exists()
    new = write("pitfall", "NEW-BODY-129 後來新增的同名筆記。")
    assert new["id"] != old["id"]
    assert (old["id"].split("-")[2], new["id"].split("-")[2]) == ("01", "02"), "忘掉的筆記用過的序號不能再發"

    rc, out = cli(["forget", old["id"]])
    assert rc == 0 and "先前已經忘掉" in out and "沒有動任何東西" in out
    assert Path(new["path"]).is_file(), "重試舊 ID 的 forget 刪到了新的筆記"
    rc, text = cli(["get", new["id"]])
    assert rc == 0 and "NEW-BODY-129" in text
    tomb = [json.loads(ln)["doc_id"] for ln in (state / "mem" / "demoproj" / "forget.jsonl").read_text(encoding="utf-8").splitlines()]
    assert tomb == [old["id"]], "重試不重複記墓碑"

    # 重建索引、重跑 init 之後：新的還在，舊的不回來
    assert cli(["reindex"])[0] == 0 and cli(["init"])[0] == 0
    assert "NEW-BODY-129" in cli(["get", new["id"]])[1] and cli(["get", old["id"]])[0] == 1
    assert _ids(cli(["search", "NEW-BODY-129 OLD-BODY-128"])[1]) == [new["id"]]

    # 再忘掉、再寫：序號一路往後；摘要是同一套
    assert cli(["forget", new["id"]])[0] == 0
    third = write("pitfall", "THIRD-BODY-130 第三次寫同一個標題。")
    assert third["id"].split("-")[2] == "03" and len({old["id"], new["id"], third["id"]}) == 3
    s1 = write("summary", "SUMMARY-ONE-131 第一條摘要。")
    assert cli(["forget", s1["id"]])[0] == 0
    s2 = write("summary", "SUMMARY-TWO-132 第二條摘要。")
    assert s2["id"] != s1["id"] and cli(["forget", s1["id"]])[0] == 0 and Path(s2["path"]).is_file()
    # 從來沒存在過的 ID 還是回報找不到
    assert cli(["forget", "P-20990101-01-nope"])[0] == 1


def test_truncated_transcript_keeps_already_indexed_raw_text_until_explicit_forget(tmp_path: Path) -> None:
    """第 7 項：同一場的來源檔變短（被截短或改寫）時，沒下 forget 就不能刪已收錄的原文；新內容照樣收錄。"""
    home, state, proj_root, _ = _env(tmp_path, decide=False)
    tfile = _transcript(tmp_path / "t" / "one.jsonl", [
        ("user", "ARCHIVED-FIRST-615 部署前要先備份資料庫嗎"),
        ("assistant", "ARCHIVED-FIRST-615 要，先做快照再部署。"),
    ])
    db = state / "mem" / "demoproj" / "episodic.sqlite"

    def rows() -> list[tuple[str, str]]:
        conn = sqlite3.connect(db)
        try:
            return [(str(i), str(b)) for i, b in conn.execute("SELECT doc_id, body FROM docs ORDER BY rowid")]
        finally:
            conn.close()

    def fts_count(doc_id: str) -> int:
        conn = sqlite3.connect(db)
        try:
            return sum(int(conn.execute(f"SELECT count(*) FROM {t} WHERE doc_id = ?", (doc_id,)).fetchone()[0])
                       for t in ("fts_zh", "fts_en"))
        finally:
            conn.close()

    assert _stop(proj_root, "one", tfile, state, home) == ""
    first = rows()
    assert len(first) == 2 and all("ARCHIVED-FIRST-615" in body for _, body in first)

    # 來源檔被改寫成更短的內容
    _transcript(tfile, [("assistant", "SHORT-NEW-906 改寫後。")])
    assert _stop(proj_root, "one", tfile, state, home) == ""
    after = rows()
    assert after[:2] == first, "沒下 forget，已收錄的舊原文一則都不能少、也不能被蓋掉"
    assert len(after) == 3 and "SHORT-NEW-906" in after[2][1] and after[2][0] not in {i for i, _ in first}
    found = _cli(["search", "ARCHIVED-FIRST-615 SHORT-NEW-906", "--limit", "5"], cwd=proj_root, state=state, home=home)[1]
    assert "ARCHIVED-FIRST-615" in found and "SHORT-NEW-906" in found

    # 接著往下寫：只收新增的那一段
    with tfile.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "assistant", "timestamp": "2026-12-02T09:00:00Z",
                             "message": {"role": "assistant", "content": [{"type": "text", "text": "APPENDED-447 接著寫的一則。"}]}}) + "\n")
    assert _stop(proj_root, "one", tfile, state, home) == ""
    grown = rows()
    assert grown[:3] == after and len(grown) == 4 and "APPENDED-447" in grown[3][1]

    # 再被截短一次：前面每一代都還在，新的不撞號
    _transcript(tfile, [("assistant", "SECOND-CUT-58。")])
    assert _stop(proj_root, "one", tfile, state, home) == ""
    final = rows()
    assert final[:4] == grown and len(final) == 5 and len({i for i, _ in final}) == 5 and "SECOND-CUT-58" in final[4][1]

    # 明確 forget 才刪：那一則從資料庫實體移除（含全文索引），其他則與供應商的 transcript 檔都不動
    raw_before = tfile.read_bytes()
    gone = first[0][0]
    assert fts_count(gone) == 2
    assert _cli(["forget", gone], cwd=proj_root, state=state, home=home)[0] == 0
    left = rows()
    assert left == final[1:] and fts_count(gone) == 0
    assert tfile.read_bytes() == raw_before
    assert _stop(proj_root, "one", tfile, state, home) == "" and rows() == left, "忘掉的那一則不會因為再收一次而回來"


def test_first_step_stdout_stays_within_960_bytes_counting_fixed_fields_and_line_endings(tmp_path: Path) -> None:
    """第 8 項：第一步實際印出的內容（每行固定欄位、分隔、Windows 的 CRLF、最後的換行都算）不超過 960 bytes。"""
    home, state, proj_root, _ = _env(tmp_path, decide=False)
    _, _, root_b, _ = _env(tmp_path, "ProjB", "personal", decide=False)
    ids = []
    for i in range(12):
        text = "BUDGET-CANARY-58 " + "測試中文候選結果" * 12 + f" seq{i}"
        ids.append(json.loads(_cli(["pitfall", text, "--title", f"note-{i}", "--json"], cwd=proj_root, state=state, home=home)[1])["id"])
    for i in range(4):
        _cli(["pitfall", "BUDGET-CANARY-58 " + "別的專案的候選結果" * 12 + f" other{i}", "--title", f"other-{i}"],
             cwd=root_b, state=state, home=home)
    assert _cli(["supersede", ids[0], "--by", ids[1]], cwd=proj_root, state=state, home=home)[0] == 0

    def printed(extra: list[str]) -> tuple[list[str], int, dict]:
        buf = io.StringIO()
        assert omnikit_mem.main(["--state-dir", str(state), "search", "BUDGET-CANARY-58", *extra], cwd=proj_root, env={},
                                home=home, out=buf) == 0
        raw = buf.getvalue()
        assert raw.endswith("\n") and raw.encode("utf-8").decode("utf-8") == raw
        as_json = json.loads(_cli(["search", "BUDGET-CANARY-58", *extra, "--json"], cwd=proj_root, state=state, home=home)[1])
        return raw[:-1].split("\n"), len(raw.replace("\n", "\r\n").encode("utf-8")), as_json

    cases = [([], 3, 12), (["--limit", "1"], 1, 12), (["--limit", "5"], 5, 12), (["--limit", "12"], 12, 12),
             (["--limit", "50"], 50, 12), (["--limit", "12", "--cross-project"], 12, 16), (["--limit", "50", "--cross-project"], 50, 16)]
    for extra, limit, total in cases:
        lines, size, as_json = printed(extra)
        assert size <= mem_search.MAX_TOTAL_BYTES == 960, (extra, size)
        listed = [ln for ln in lines if LINE_RE.match(ln)]
        assert listed and len(listed) == len(as_json["results"]), (extra, lines)
        assert all(r["snippet"] for r in as_json["results"]), "列出來的每一筆都要有節錄"
        omitted = min(limit, total) - len(listed)
        assert as_json["omitted"] == omitted, (extra, as_json["omitted"])
        if omitted:
            assert len(lines) == len(listed) + 1 and lines[-1].startswith(f"（另有 {omitted} 筆"), (extra, lines[-1])
        else:
            assert len(lines) == len(listed), (extra, lines)
    # 預設 3 筆放得下，不會被砍；要 12 筆時固定欄位就放不下 12 行，少列並講明，不超額
    assert len(printed([])[0]) == 3 and printed([])[2]["omitted"] == 0
    twelve = printed(["--limit", "12"])
    assert 2 <= len(twelve[2]["results"]) < 12 and twelve[2]["omitted"] == 12 - len(twelve[2]["results"])
    # 已取代的那一筆排在最後面；被少列時先拿掉的就是它
    assert ids[0] not in [r["id"] for r in twelve[2]["results"]]

    # 純英數的長內容會把每筆節錄填到剛好滿（沒有中文字的 3-byte 邊界可以躲）：行尾少算 1 byte 就會超過
    _, _, root_c, _ = _env(tmp_path, "ProjC", "personal", decide=False)
    for i in range(3):
        _cli(["pitfall", "ASCIIFILL77 " + "abcdefghi " * 110 + f"tail{i}", "--title", f"fill-{i}"], cwd=root_c, state=state, home=home)
    buf = io.StringIO()
    assert omnikit_mem.main(["--state-dir", str(state), "search", "ASCIIFILL77"], cwd=root_c, env={}, home=home, out=buf) == 0
    filled = len(buf.getvalue().replace("\n", "\r\n").encode("utf-8"))
    assert 957 <= filled <= 960, filled


# ---------- 10. 跨家審查第 3 輪的 5 項阻擋缺陷（每項一條回歸測試）與順手修的 3 項觀察 ----------

def _set_domain(state: Path, project_id: str, domain: str) -> None:
    """改戰情台設定裡某個專案的領域（模擬使用者事後把專案改領域）。"""
    cfg = state / "cockpit" / "config.json"
    rows = json.loads(cfg.read_text(encoding="utf-8"))["projects"]
    cfg.write_text(json.dumps({"projects": [{**r, "domain": domain} if r["id"] == project_id else r for r in rows]},
                              ensure_ascii=False), encoding="utf-8")


def _ep_ids(state: Path, project_id: str) -> list[str]:
    conn = sqlite3.connect(state / "mem" / project_id.lower() / "episodic.sqlite")
    try:
        return [str(r[0]) for r in conn.execute("SELECT doc_id FROM docs ORDER BY rowid")]
    finally:
        conn.close()


def _nest_repos(base: Path) -> list[Path]:
    """在 base 裡放一個 submodule（.git 是檔案、沒有 commondir）與一個巢狀獨立 repo（.git 是資料夾），回傳可以站進去的資料夾。"""
    sub = base / "third_party" / "submod"
    sub.mkdir(parents=True)
    (sub / ".git").write_text("gitdir: ../../.git/modules/submod\n", encoding="utf-8")
    repo = base / "vendor" / "nested"
    (repo / ".git").mkdir(parents=True)
    (repo / "src").mkdir()
    return [sub, repo, repo / "src"]


def test_reindex_all_is_blocked_in_isolated_folders_and_reports_a_corrupt_registry(tmp_path: Path) -> None:
    """R3 第 1 項：reindex --all 不看專案，但一樣要看人站在哪裡（盲審 worktree、別名、暫存區）；名冊讀不懂不能回報「都已是最新」。"""
    name = "SecretClientProj"
    home, state, proj_root, _ = _env(tmp_path, name, decide=False)
    _cli(["pitfall", "CLIENT-SECRET-101 內部專案細節。"], cwd=proj_root, state=state, home=home)
    idx = state / "mem" / name.lower() / "index.sqlite"
    blind = _linked_worktree(proj_root, home / ".t3" / "worktrees" / name / "review-blind-r3")
    blind_ext = _linked_worktree(proj_root, tmp_path / "wt-elsewhere" / "blind-stage1")
    temp_dir = tmp_path / "sys_temp" / "work"
    temp_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    alias = _alias(outside / "neutral", blind)
    idx.unlink()
    files_before = _mem_files(state)
    try:
        cases = [(blind, {}), (alias, {}), (blind_ext, {}), (_nest_repos(blind_ext)[1], {}), (temp_dir, {}),
                 (home / ".t3" / "scratch", {}), (proj_root, {"OMNIKIT_BLIND": "1"}), (proj_root, {"OMNIKIT_EVAL_ISOLATED": "1"}),
                 (proj_root, {"OMNIKIT_MEM": "off"})]
        for cwd, env in cases:
            rc, out = _cli(["reindex", "--all"], cwd=cwd, state=state, home=home, env=env)
            assert rc == 3 and "已隔離" in out, (cwd, env, out)
            assert name.lower() not in out.lower(), f"隔離區裡印出了已登記的專案名：{out}"
            rc, raw = _cli(["reindex", "--all", "--json"], cwd=cwd, state=state, home=home, env=env)
            assert rc == 3 and json.loads(raw)["rebuilt"] == [] and json.loads(raw)["isolated"] is True and name not in raw
            assert not idx.exists() and _mem_files(state) == files_before, f"在隔離區重建了索引：{cwd}"
    finally:
        _drop_alias(alias)

    # 對照：不在隔離區就照常（這個指令不看專案，專案外的資料夾也能跑）
    rc, out = _cli(["reindex", "--all"], cwd=outside, state=state, home=home)
    assert rc == 0 and name in out and idx.is_file()
    assert _cli(["reindex", "--all"], cwd=proj_root, state=state, home=home) == (0, "已重建索引：（都已是最新）")

    # 名冊讀不懂：回報損壞、傳回非零、不重建、原檔一個位元組都不動
    reg = state / "mem" / "projects.json"
    for raw_bytes in (b"{broken", b'{"projects": null}', b"[]"):
        reg.write_bytes(raw_bytes)
        idx.unlink(missing_ok=True)
        rc, out = _cli(["reindex", "--all"], cwd=proj_root, state=state, home=home)
        assert rc == 1 and "專案名冊損壞" in out and "都已是最新" not in out, (raw_bytes, out)
        with pytest.raises(omnikit_mem.RegistryCorrupt):
            omnikit_mem.reindex_all(state, env={})
        assert reg.read_bytes() == raw_bytes and not idx.exists(), raw_bytes
    reg.write_text('{"projects": []}', encoding="utf-8")
    assert _cli(["reindex", "--all"], cwd=proj_root, state=state, home=home)[0] == 0 and idx.is_file()


def test_changes_only_touch_memories_written_in_the_same_domain(tmp_path: Path) -> None:
    """R3 第 2 項：忘掉、標成已取代、略過補摘要、取代決策都只能動同一個領域寫下的；明寫領域的文件不跟著專案改領域；
    帶 -p 的寫、刪、改要領域完全相同（子領域不能動上層共用的記憶）。"""
    home, state, root_w, _ = _env(tmp_path, "ProjW", "work/acme", decide=False)
    _, _, root_corp, _ = _env(tmp_path, "ProjCorp", "work", decide=False)
    _, _, root_corp2, _ = _env(tmp_path, "ProjCorp2", "work", decide=False)
    truth, memdir = state / "status" / "ProjW", state / "mem" / "projw"

    def cli(argv: list[str], cwd: Path = root_w) -> tuple[int, str]:
        return _cli(argv, cwd=cwd, state=state, home=home)

    def new(argv: list[str], cwd: Path = root_w) -> dict:
        return json.loads(cli([*argv, "--json"], cwd)[1])

    def marks() -> dict[str, bytes | None]:
        return {n: (memdir / n).read_bytes() if (memdir / n).is_file() else None
                for n in ("forget.jsonl", "superseded.jsonl", "last-session.json")}

    def note_meta(note_id: str) -> dict:
        return mem_notes.find_note(state, "ProjW", note_id)["meta"]

    pit = new(["pitfall", "WORK-PIT-201 公司專案的踩坑。"])
    summ = new(["summary", "WORK-SUM-202 公司專案的收尾摘要。", "--session", "w-0"])
    decide = ["decide", "--why", "停機視窗不夠長", "--revisit-when", "資料量超過 50000 筆再評估", "--user-said", "好，就這樣"]
    dec = new([*decide, "--title", "採用雙寫搬遷"])
    corp = new(["pitfall", "CORP-PIT-203 全公司共用的規範。"], root_corp)
    assert _stop(root_w, "w-long", _long_session(tmp_path, "w-long"), state, home) == ""
    late = new(["pitfall", "WORK-LATE-204 收尾之後才補的踩坑，還沒歸到哪一場。"])
    ep = _ids(cli(["search", "refresh 攔截器 遞迴", "--kind", "episodic"])[1])[0]
    reports = truth / "reports"
    reports.mkdir()
    (reports / "2026-12-08-acme-audit.md").write_text("---\ndomain: work/acme\n---\n# ACME 財務稽核\nAUDIT-CANARY-311 季末結算誤差。\n",
                                                      encoding="utf-8")
    (reports / "2026-12-08-crlf.md").write_bytes(
        '---\r\ntitle: 另一份\r\nDomain: "Work/Acme"\r\n---\r\n# 另一份\r\nCRLF-CANARY-312 季末盤點差異。\r\n'.encode())
    (reports / "2026-12-08-plain.md").write_text("# 沒寫領域的報告\nPLAIN-CANARY-313 跟著專案走。\n", encoding="utf-8")
    (reports / "2026-12-08-body-only.md").write_text("# 內文提到領域\n\ndomain: work/acme\n\nBODYONLY-CANARY-314 那一行不是 frontmatter。\n",
                                                     encoding="utf-8")
    audit_id = "doc:reports/2026-12-08-acme-audit.md"
    assert cli(["reindex"])[0] == 0
    for canary in ("AUDIT-CANARY-311", "CRLF-CANARY-312", "PLAIN-CANARY-313", "BODYONLY-CANARY-314"):
        assert canary in cli(["search", canary])[1], canary
    assert "AUDIT-CANARY-311" in cli(["get", audit_id])[1]

    # 專案被改成個人領域：工作領域寫下的東西，一樣都動不了；回覆跟「沒有這個 ID」是同一句話
    _set_domain(state, "ProjW", "personal")
    truth_before, marks_before, eps_before = _snap(truth), marks(), _ep_ids(state, "ProjW")
    rc, unknown = cli(["forget", "P-20990101-01-nope"])
    assert rc == 1 and "找不到" in unknown
    for doc_id in (pit["id"], ep, dec["id"], audit_id):
        assert cli(["forget", doc_id]) == (1, unknown.replace("P-20990101-01-nope", doc_id)), doc_id
    for argv in (["supersede", summ["id"], "--reason", "個人領域想竄改"], ["supersede", summ["id"], "--undo"], ["supersede", ep],
                 ["supersede", audit_id], ["backfill", "--session", "w-long", "--skip"],
                 [*decide, "--title", "改用停機搬遷", "--supersedes", dec["id"]]):
        rc, out = cli(argv)
        assert rc == 1 and "找不到" in out, (argv, out)
    assert cli(["backfill", "--skip"]) == (0, "沒有需要補摘要的對話。"), "別的領域收錄的那一場，連場次代號都不印"
    assert _snap(truth) == truth_before, "別的領域寫下的真相檔被刪或被改了"
    assert marks() == marks_before, "忘記清單、已取代標記或上一場的記號被動到了"
    assert _ep_ids(state, "ProjW") == eps_before, "別的領域收錄的對話原文被刪了"
    # 明寫領域的文件留在原領域（大小寫、引號、CRLF 都認得）；沒寫的、只在內文提到的，跟著專案走
    for canary, doc in (("AUDIT-CANARY-311", audit_id), ("CRLF-CANARY-312", "doc:reports/2026-12-08-crlf.md")):
        assert canary not in cli(["search", canary])[1], canary
        rc, out = cli(["get", doc])
        assert rc == 1 and canary not in out, doc
        assert cli(["context", doc])[0] == 1
    for canary in ("PLAIN-CANARY-313", "BODYONLY-CANARY-314"):
        assert canary in cli(["search", canary])[1], canary

    # 改回工作領域：同一批指令照常
    _set_domain(state, "ProjW", "work/acme")
    assert "AUDIT-CANARY-311" in cli(["search", "AUDIT-CANARY-311"])[1] and "AUDIT-CANARY-311" in cli(["get", audit_id])[1]
    assert cli(["supersede", summ["id"], "--reason", "過時"])[0] == 0 and note_meta(summ["id"])["status"] == "superseded"
    assert cli(["supersede", summ["id"], "--undo"])[0] == 0 and note_meta(summ["id"])["status"] == "active"
    assert cli(["supersede", ep])[0] == 0 and (memdir / "superseded.jsonl").is_file()
    assert cli(["backfill", "--session", "w-long", "--skip"])[0] == 0
    assert mem_notes.read_last_session(state, "ProjW")["dismissed"] is True
    newer = new([*decide, "--title", "改用停機搬遷", "--supersedes", dec["id"]])
    assert newer["ok"] is True and len(newer["superseded"]) == 1
    assert cli(["forget", ep])[0] == 0 and _ep_ids(state, "ProjW") == [i for i in eps_before if i != ep]
    assert cli(["forget", pit["id"]])[0] == 0 and not Path(pit["path"]).exists()
    tombs = [json.loads(ln) for ln in (memdir / "forget.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(t["doc_id"], t["domain"]) for t in tombs] == [(ep, "work/acme"), (pit["id"], "work/acme")]

    # 再改成個人領域：拿舊 ID 重試，看不出那個 ID 曾經存在；新領域的對話收尾也不會去改舊領域留下的筆記
    _set_domain(state, "ProjW", "personal")
    for doc_id in (pit["id"], ep):
        assert cli(["forget", doc_id]) == (1, unknown.replace("P-20990101-01-nope", doc_id)), doc_id
    mine = new(["pitfall", "PERS-NOTE-205 改成個人專案之後寫的踩坑。"])
    late_before = Path(late["path"]).read_bytes()
    assert _stop(root_w, "p-1", _long_session(tmp_path, "p-1"), state, home) == ""
    assert Path(late["path"]).read_bytes() == late_before and note_meta(late["id"]).get("session") is None
    assert note_meta(mine["id"])["session"] == "p-1"
    # 直接呼叫函式、沒給領域：用專案現在的領域比，一樣動不了
    assert mem_notes.forget(state, "ProjW", late["id"], env={})["ok"] is False
    assert mem_notes.supersede(state, "ProjW", late["id"], env={})["ok"] is False
    assert mem_notes.dismiss_backfill(state, "ProjW", "w-long", env={}) is False
    assert Path(late["path"]).read_bytes() == late_before
    _set_domain(state, "ProjW", "work/acme")
    rc, out = cli(["forget", pit["id"]])
    assert rc == 0 and "先前已經忘掉" in out

    # 同一個專案細分成子領域：上層領域寫下的讀得到，但動不了
    _set_domain(state, "ProjW", "work/acme/team")
    assert "WORK-LATE-204" in cli(["get", late["id"]])[1]
    assert cli(["forget", late["id"]])[0] == 1 and cli(["supersede", late["id"]])[0] == 1
    assert Path(late["path"]).read_bytes() == late_before

    # 帶 -p：子領域（work/acme）讀得到上層（work）的專案，但寫、刪、改一律拒絕；領域完全相同的專案才可以
    _set_domain(state, "ProjW", "work/acme")
    corp_before = _snap(state / "status" / "ProjCorp")
    assert "CORP-PIT-203" in cli(["search", "CORP-PIT-203", "-p", "ProjCorp"])[1]
    for argv in (["pitfall", "ACME-ONLY-SECRET 寫進全公司共用層"], ["summary", "ACME-ONLY-SECRET 摘要"], ["forget", corp["id"]],
                 ["supersede", corp["id"]], ["backfill", "--skip"], ["reindex"], ["init"], [*decide, "--title", "子領域替上層做決策"]):
        rc, out = cli([*argv, "-p", "ProjCorp"])
        assert rc == 2 and "跨領域" in out and "完全相同" in out, (argv, out)
    assert _snap(state / "status" / "ProjCorp") == corp_before, "子領域寫刪了上層共用領域的記憶"
    assert cli(["pitfall", "上層不能往子領域寫", "-p", "ProjW"], root_corp)[0] == 2
    assert cli(["pitfall", "SAME-DOMAIN-206 同領域的專案可以代寫。", "-p", "ProjCorp"], root_corp2)[0] == 0
    assert cli(["forget", corp["id"], "-p", "ProjCorp"], root_corp2)[0] == 0 and not Path(corp["path"]).exists()

    # 略過補摘要也要領域完全相同：上層領域收錄的那一場，子領域讀得到節錄，但不能替它按掉提醒
    assert _stop(root_corp2, "c-long", _long_session(tmp_path, "c-long"), state, home) == ""
    _set_domain(state, "ProjCorp2", "work/beta")
    rc, out = cli(["backfill", "--session", "c-long"], root_corp2)
    assert rc == 0 and "攔截器" in out
    assert cli(["backfill", "--session", "c-long", "--skip"], root_corp2)[0] == 1
    assert "dismissed" not in mem_notes.read_last_session(state, "ProjCorp2")
    _set_domain(state, "ProjCorp2", "work")
    assert cli(["backfill", "--session", "c-long", "--skip"], root_corp2)[0] == 0

    # 沒寫領域的文件跟著專案走：專案剛改領域、索引還是舊領域建的，第一個指令就是 forget 也要照新的領域判斷
    _set_domain(state, "ProjW", "personal")
    assert cli(["forget", "doc:reports/2026-12-08-body-only.md"])[0] == 0


def test_caller_domain_is_known_for_external_worktrees_and_unregistered_repos(tmp_path: Path) -> None:
    """R3 第 3 項：記憶閘不放行（G5）不代表沒有領域。已登記專案放在白名單外的 worktree、還沒登記的 git 專案，帶 -p 一樣跨不過領域。"""
    home, state, root_w, _ = _env(tmp_path, "WorkApp", "work/acme", decide=False)
    _, _, root_p, _ = _env(tmp_path, "PersApp", "personal", decide=False)
    _cli(["pitfall", "PERSONAL-SECRET-301 個人專案的踩坑。"], cwd=root_p, state=state, home=home)
    _cli(["pitfall", "WORK-SECRET-302 公司專案的踩坑。"], cwd=root_w, state=state, home=home)
    ext = _linked_worktree(root_w, tmp_path / "WorkApp-feature-wt", branch="feat-billing")  # 不在 ~/.t3/worktrees 底下
    (ext / "src").mkdir()
    unreg, side = tmp_path / "repos2" / "AcmeUnreg", tmp_path / "repos2" / "SideProject"
    for repo in (unreg, side):
        (repo / ".git").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    rules = {"OMNIKIT_DOMAIN_RULES": "acmeunreg=work/acme"}

    def dom(cwd: Path, env: dict[str, str] | None = None) -> str:
        return omnikit_mem.caller_domain(cwd, state_dir=state, env=env or {}, home=home)

    def cli(argv: list[str], cwd: Path, env: dict[str, str] | None = None) -> tuple[int, str]:
        return _cli(argv, cwd=cwd, state=state, home=home, env=env)

    assert mem_gate.should_inject({"cwd": str(ext)}, env={}, state_dir=state, home=home)[:2] == (False, "G5:outside_whitelisted_worktrees")
    assert [dom(ext), dom(ext / "src"), dom(unreg, rules), dom(unreg), dom(side), dom(outside), dom(root_w), dom(root_p)] == [
        "work/acme", "work/acme", "work/acme", "personal", "personal", "", "work/acme", "personal"]

    pers_before = _snap(state / "status" / "PersApp")
    for cwd, env in ((ext, {}), (ext / "src", {}), (unreg, rules)):
        for argv in (["search", "PERSONAL-SECRET-301"], ["list"], ["hot"]):
            rc, out = cli([*argv, "-p", "PersApp"], cwd, env)
            assert rc == 2 and "跨領域" in out and "PERSONAL-SECRET-301" not in out, (cwd.name, argv, out)
        for argv in (["pitfall", "WORK-LEAK-303 從公司專案寫進個人專案"], ["summary", "WORK-LEAK-303 摘要"]):
            rc, out = cli([*argv, "-p", "PersApp"], cwd, env)
            assert rc == 2 and "跨領域" in out, (cwd.name, argv, out)
    assert _snap(state / "status" / "PersApp") == pers_before
    # 還沒登記、也沒對到任何領域規則的 git 專案：登記時會是 personal，所以現在就照 personal 擋
    rc, out = cli(["search", "WORK-SECRET-302", "-p", "WorkApp"], side)
    assert rc == 2 and "WORK-SECRET-302" not in out
    assert "PERSONAL-SECRET-301" in cli(["search", "PERSONAL-SECRET-301", "-p", "PersApp"], side)[1]
    # 對照：不在任何專案裡的資料夾不受限；白名單外的 worktree 指到自己的專案照常
    assert "PERSONAL-SECRET-301" in cli(["search", "PERSONAL-SECRET-301", "-p", "PersApp"], outside)[1]
    assert "WORK-SECRET-302" in cli(["search", "WORK-SECRET-302", "-p", "WorkApp"], outside)[1]
    assert "WORK-SECRET-302" in cli(["search", "WORK-SECRET-302", "-p", "WorkApp"], ext)[1]

    # 觀察 1：根目錄其實登記過的 worktree，不帶 -p 的唯讀指令也認得（以前回「還沒登記」，要先寫一筆才行）
    rc, out = cli(["search", "WORK-SECRET-302"], ext / "src")
    assert rc == 0 and "WORK-SECRET-302" in out
    # 別的已登記專案的 worktree 放在這個專案裡面：歸它自己的主 repo，不歸外層，領域也照它自己的
    inner = _linked_worktree(root_p, root_w / "nested-pers-wt")
    assert mem_gate.should_inject({"cwd": str(inner)}, env={}, state_dir=state, home=home)[:2] == (False, "G5:nested_repo_unregistered")
    rc, out = cli(["search", "PERSONAL-SECRET-301"], inner)
    assert rc == 0 and "PERSONAL-SECRET-301" in out
    assert "WORK-SECRET-302" not in cli(["search", "WORK-SECRET-302"], inner)[1]
    assert dom(inner) == "personal" and cli(["search", "WORK-SECRET-302", "-p", "WorkApp"], inner)[0] == 2
    assert not (state / "mem" / "projects.json").exists(), "唯讀指令與被拒絕的寫入都不該登記任何專案"


def test_blind_gate_holds_for_relative_cwd_and_repos_nested_inside_a_blind_worktree(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R3 第 4 項：cwd 給相對路徑（"."、"sub"）、或站在盲審 worktree 裡的 submodule／巢狀 repo，G6 一樣要擋。"""
    home, state, proj_root, did = _env(tmp_path)
    canary = "G6-SECRET-401"
    _cli(["pitfall", f"{canary} 盲審對話不該讀到。"], cwd=proj_root, state=state, home=home)
    blind = _linked_worktree(proj_root, proj_root / ".claude" / "worktrees" / "review-a3")
    fine = _linked_worktree(proj_root, proj_root / ".claude" / "worktrees" / "feat-x", branch="feat-x")
    for wt in (blind, fine):
        (wt / "sub").mkdir()
    blind_ext = _linked_worktree(proj_root, tmp_path / "wt-elsewhere" / "blind-stage1")
    by_branch = _linked_worktree(proj_root, tmp_path / "wt-elsewhere" / "neutral-name", branch="eval/run-1")
    plain_ext = _linked_worktree(proj_root, tmp_path / "wt-elsewhere" / "plain-task", branch="feat-y")
    notes_before, files_before = len(mem_notes.list_notes(state, "DemoProj")), _mem_files(state)

    def gate(cwd: str | Path) -> tuple[bool, str]:
        return mem_gate.should_inject({"cwd": str(cwd)}, env={}, state_dir=state, home=home)[:2]

    def assert_isolated(cwd: str | Path, why: str) -> None:
        assert gate(cwd) == (False, why), cwd
        for argv in (["search", canary, "-p", "DemoProj"], ["search", canary], ["get", did, "-p", "DemoProj"], ["hot", "-p", "DemoProj"]):
            rc, out = _cli(argv, cwd=Path(cwd), state=state, home=home)
            assert rc == 0 and "已隔離" in out and canary not in out and did not in out, (cwd, argv, out)
        for argv in (["pitfall", "盲審區偷寫一條", "-p", "DemoProj"], ["pitfall", "盲審區偷寫一條"], ["forget", did, "-p", "DemoProj"],
                     ["reindex", "--all"]):
            rc, out = _cli(argv, cwd=Path(cwd), state=state, home=home)
            assert rc == 3 and "已隔離" in out, (cwd, argv, out)
        stop = {"hook_event_name": "Stop", "cwd": str(cwd), "session_id": "g6-1", "transcript_path": str(_long_session(tmp_path, "g6-1"))}
        assert mem_hook.handle_stop(json.dumps(stop), env={}, state_dir=state, home=home) == ""
        assert _start({"cwd": str(cwd), "session_id": "g6-2"}, state, home) == ""

    # 相對路徑：人站在盲審 worktree 裡，cwd 給 "."、"sub"
    monkeypatch.chdir(blind)
    for rel in (".", "sub", os.path.join("sub", "..")):
        assert_isolated(rel, "G6:blind_worktree_token:review-a3")
    assert omnikit_mem.resolve_project(".", explicit="DemoProj", state_dir=state, env={}, home=home)[0] == "isolated"
    assert _mem_files(state) == files_before, "盲審區不得在記憶目錄留下任何檔案"
    # 對照：一般 worktree 裡給相對路徑照常讀得到，專案也認得出來
    monkeypatch.chdir(fine)
    for rel in (".", "sub"):
        assert gate(rel) == (True, "G4:registered_project"), rel
        assert canary in _cli(["search", canary], cwd=Path(rel), state=state, home=home)[1], rel
        assert mem_gate._resolve_worktree_info(rel) == (mem_gate._norm_real(proj_root), "feat-x", "feat-x"), rel
    unreg = tmp_path / "repos2" / "RelRepo"
    (unreg / ".git").mkdir(parents=True)
    (unreg / "deep").mkdir()
    monkeypatch.chdir(unreg / "deep")
    assert omnikit_mem.detect_root(Path("."), home).resolve() == unreg.resolve()
    monkeypatch.chdir(tmp_path)
    files_before = _mem_files(state)  # 上面的對照是正常讀取，SQLite 會留下 -wal／-shm；從這裡重新記一次

    # 不在 ~/.t3/worktrees 底下的盲審 worktree（看目錄名或分支名），裡面的 submodule、巢狀 repo、巢狀 repo 的子資料夾都算盲審區
    by_name = "G6:blind_worktree_token:" + blind_ext.name  # 原因帶的就是那個 worktree 的資料夾名
    for base, why in ((blind_ext, by_name), (by_branch, "G6:blind_worktree_branch:eval/run-1")):
        for cwd in (base, *_nest_repos(base)):
            assert_isolated(cwd, why)
    # 盲審 worktree 裡有個別名指到外面的一般資料夾：照原始路徑看，人還是在盲審 worktree 裡
    (proj_root / "docs").mkdir()
    link = _alias(blind_ext / "link-out", proj_root / "docs")
    try:
        assert link.resolve() == (proj_root / "docs").resolve()
        assert_isolated(link, by_name)
    finally:
        _drop_alias(link)
    assert len(mem_notes.list_notes(state, "DemoProj")) == notes_before
    assert _mem_files(state) == files_before, "盲審區不得在記憶目錄留下任何檔案"

    # 對照：一般 worktree 裡的巢狀 repo 不算盲審區；專案裡名字帶盲審字樣的一般資料夾與一般 repo 也不算（G6 只看 linked worktree）
    for cwd in _nest_repos(plain_ext):
        assert not gate(cwd)[1].startswith("G6"), cwd
        assert canary in _cli(["search", canary, "-p", "DemoProj"], cwd=cwd, state=state, home=home)[1], cwd
    (proj_root / "review-notes").mkdir()
    (proj_root / "vendor" / "eval-tools" / ".git").mkdir(parents=True)
    assert gate(proj_root / "review-notes") == (True, "G4:registered_project")
    assert gate(proj_root / "vendor" / "eval-tools") == (False, "G5:nested_repo_unregistered")


def test_registry_rows_must_be_text_id_and_path_or_the_file_is_left_alone(tmp_path: Path) -> None:
    """R3 第 5 項：projects 是 null、id 或 path 不是文字、只有空白，都算名冊損壞：不登記、不覆寫、傳回非零。"""
    home, state, proj_root, _ = _env(tmp_path, decide=False)
    reg = state / "mem" / "projects.json"

    def repo(name: str) -> Path:
        (tmp_path / "repos" / name / ".git").mkdir(parents=True)
        return tmp_path / "repos" / name

    first = repo("First")
    assert _cli(["init"], cwd=first, state=state, home=home)[0] == 0
    shapes = {
        "projects 是 null": b'{"projects": null}',
        "projects 是數字": b'{"projects": 0}',
        "projects 是物件": b'{"projects": {}}',
        "id 與 path 不是文字": b'{"projects": [{"id": 123, "path": ["bad"]}]}',
        "id 與 path 只有空白": b'{"projects": [{"id": "   ", "path": "   "}]}',
        "path 只有空白": b'{"projects": [{"id": "First", "path": " \\t"}]}',
        "path 是數字": b'{"projects": [{"id": "First", "path": 7}]}',
        "id 是空字串": b'{"projects": [{"id": "", "path": "/x"}]}',
        "id 是布林": b'{"projects": [{"id": true, "path": "/x"}]}',
        "第二列才壞": b'{"projects": [{"id": "First", "path": "/x"}, {"id": "Second", "path": null}]}',
    }
    for n, (label, raw) in enumerate(shapes.items()):
        reg.write_bytes(raw)
        fresh = repo(f"Shape{n}")
        for cwd, argv in ((fresh, ["init"]), (fresh, ["pitfall", "名冊壞掉時想寫一條"]), (proj_root, ["reindex", "--all"])):
            rc, out = _cli(argv, cwd=cwd, state=state, home=home)
            assert rc == 1 and "專案名冊損壞" in out, (label, argv, out)
        with pytest.raises(omnikit_mem.RegistryCorrupt):
            omnikit_mem._read_registry(state)
        with pytest.raises(omnikit_mem.RegistryCorrupt):
            omnikit_mem.register_project(state, fresh, env={})
        assert reg.read_bytes() == raw, f"{label}：壞掉的名冊被改寫了"
        assert not (state / "mem" / f"shape{n}").exists() and not (state / "status" / f"Shape{n}").exists(), label

    # 對照：沒有 projects 這個鍵的物件＝還沒登記過任何專案（蓋回去不會丟東西），照常登記並保留其他欄位
    for n, raw in enumerate((b"{}", b'{"note": "hand-written"}')):
        reg.write_bytes(raw)
        root = repo(f"Empty{n}")
        assert _cli(["init"], cwd=root, state=state, home=home)[0] == 0
        doc = json.loads(reg.read_text(encoding="utf-8"))
        assert doc == {**json.loads(raw), "projects": [{"id": f"Empty{n}", "path": str(root)}]}


def test_doctor_command_skips_when_run_from_a_blind_or_temp_folder(tmp_path: Path) -> None:
    """觀察 2：omnikit-mem doctor 要先看人站在哪裡；在盲審 worktree 或暫存區裡不寫測試記憶，照實說略過。"""
    home, state, proj_root, _ = _env(tmp_path)
    blind = _linked_worktree(proj_root, home / ".t3" / "worktrees" / "DemoProj" / "review-x")
    blind_ext = _linked_worktree(proj_root, tmp_path / "wt-elsewhere" / "blind-stage1")
    temp_dir = tmp_path / "sys_temp" / "work"
    temp_dir.mkdir()
    before = {p.relative_to(state).as_posix() for p in state.rglob("*")}
    for cwd in (blind, blind_ext, _nest_repos(blind_ext)[1], temp_dir):
        rc, line = _cli(["doctor"], cwd=cwd, state=state, home=home)
        assert rc == 0 and line.startswith("記憶來回測試：略過（") and "隔離區" in line and "\n" not in line, (cwd, line)
        assert json.loads(_cli(["doctor", "--json"], cwd=cwd, state=state, home=home)[1])["skipped"] is True
        assert {p.relative_to(state).as_posix() for p in state.rglob("*")} == before, f"在隔離區跑健檢還是寫了東西：{cwd}"
    # 對照：專案裡、專案外的一般資料夾、家目錄（不是盲審區）都照常真的來回一次
    for cwd in (proj_root, tmp_path, home):
        rc, line = _cli(["doctor"], cwd=cwd, state=state, home=home)
        assert rc == 0 and line.startswith("記憶來回測試：通過（"), (cwd, line)


def test_episodic_connection_is_closed_even_when_indexing_fails_midway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """觀察 4：收錄對話原文讀到一半丟例外，SQLite 連線也要關掉（不靠 GC；Windows 上沒關的連線會擋住之後的換檔）。"""
    _home, state, _proj_root, _ = _env(tmp_path, decide=False)
    tfile = _long_session(tmp_path, "boom")
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def spy(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    def explode(*_args, **_kwargs):
        raise RuntimeError("transcript 讀到一半壞了")

    monkeypatch.setattr(mem.sqlite3, "connect", spy)
    monkeypatch.setattr(mem.transcript_parser, "iter_content", explode)
    with pytest.raises(RuntimeError):
        mem.index_session_incremental(state, "DemoProj", tfile, session_id="boom", domain="personal", env={})
    assert opened, "沒有攔到連線，這個測試就沒有驗到東西"
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
