"""omnikit-mem 預設層：單一指令、三步檢索、開場注入、踩坑與收尾摘要、已取代與忘掉、寫入時機、盲審隔離、健檢來回測試。"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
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
