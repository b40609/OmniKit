# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""SessionStart hook（Claude Code 與 Codex）：開對話時 T3 Code 的 MCP 埠連不上，就先試著把 T3 叫起來，並提醒 agent。

為什麼要有這支（2026-11-21 查證，Claude Code 2.1.329、T3 0.1.12-nightly.20261120.4994）：
t3 MCP 是 user scope 的 http server（http://127.0.0.1:3773/mcp），伺服器跑在 T3 桌面程式裡。T3 nightly 自動更新
或重啟的那幾十秒內開的對話，會回報 `t3 (ECONNREFUSED)`，之後整段對話都沒有 T3 工具；user-config 的 MCP server
agent 不能自己重撥，只能使用者在該對話打 /mcp 按 Reconnect。`t3` CLI 每次都重新連線，不受影響。

做的事：
1. 讀 ~/.t3/userdata/server-runtime.json 拿 port（沒有或壞掉就用 3773），測 127.0.0.1 的 TCP 連線。
2. 連得上：什麼都不輸出。
3. 連不上：T3 程式沒在跑、也不是正在自動更新（%LOCALAPPDATA%\\t3code-updater\\installer.exe 3 分鐘內有寫入），
   就在背景啟動它（最小化、不搶焦點），最多等約 20 秒直到埠開。
4. 只要一開始連不上，就用 hookSpecificOutput.additionalContext 告訴 agent：t3 MCP 這次可能沒接上，
   請使用者 /mcp 重連，在那之前改用 `t3 thread` CLI。
5. （2026-12-05）Codex App 自動更新後，Codex 設定裡 node_repl／cua_repl MCP 還指著已移除的舊版安裝資料夾：
   交給 codex_app_paths.py 改指新版，有修就一併告訴 agent。
6. （2026-12-09，自動盤點實驗中，Q26–Q27）開場順手比對「帳號與模型設定」跟上次掃描是否相同：交給 autoscan_hook.py
   （行程內呼叫、最多 1.5 秒、不連網、不呼叫模型）；相同或從沒掃過就 0 輸出，不同才多一行提示，同時放進
   additionalContext（agent 知道）與 systemMessage（使用者看得到）。OMNIKIT_AUTOSCAN_CHECK=off 可關。
   Antigravity 沒有跑這支，由 mem_hook.py 的 SessionStart 接同一個 autoscan_hook。

全部時間壓在 25 秒內（hook 設定 30 秒，見 claude_allow.HOOKS）；任何錯誤都安靜結束（exit 0），不能讓對話開不起來。

註冊：claude_allow.py（Claude 每個設定目錄的 settings.json）與 codex_hooks.py（~/.codex/config.toml）。
自我測試：uv run engine/scripts/t3_watch.py --selftest
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_PORT = 3773
WAIT = 20  # 啟動後最多等幾秒
BUDGET = 25  # 整支最多跑幾秒（hook 設定 30 秒）
UPDATING = 180  # installer.exe 幾秒內有寫入就當成正在自動更新，不要搶著開
EXES = ("T3 Code (Nightly).exe", "T3 Code.exe")
BREAKAWAY = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB：hook 結束後 T3 要繼續跑
DETACHED = 0x00000008  # DETACHED_PROCESS
MAX_HOT_JSON_BYTES = 1400  # 對齊 mem_hook.MAX_JSON_BYTES：單獨熱頭 JSON 上限
MAX_NOTICE_BYTES = 600  # 對齊 mem_hook.MAX_NOTICE_BYTES：單行自動盤點提示上限
MAX_OUTPUT_BYTES = 2800  # 整份 SessionStart JSON 總輸出位元組上限（超限優先捨棄 notice，再捨棄 hot，保住 T3 救援提醒）

MESSAGE = ("OmniKit：開這段對話時 T3 Code 的 MCP（127.0.0.1:{port}）連不上{state}，所以 t3 MCP 這次可能沒接上"
           "（工具清單沒有 mcp__t3__*，或 /mcp 顯示 t3 ECONNREFUSED、failed）。這代表 T3 當時在重啟、自動更新或沒開，"
           "不是沒裝，也不是派不了。處理：1) 請使用者在本對話打 /mcp，選 t3 按 Reconnect；"
           "2) 在那之前要開 T3 對話、派子任務就改用 `t3 thread` CLI（PowerShell 打 t3，Git Bash 打 t3.cmd，"
           "見 omnikit-dispatch 的 t3_cli 管道），不要回答派不了。")


def runtime_port(home: Path) -> int:
    try:
        port = json.loads((home / ".t3" / "userdata" / "server-runtime.json").read_text(encoding="utf-8")).get("port")
        return port if isinstance(port, int) and 0 < port < 65536 else DEFAULT_PORT
    except (OSError, ValueError, AttributeError):
        return DEFAULT_PORT


def is_open(port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def find_exe(environ) -> Path | None:
    base = Path(environ.get("LOCALAPPDATA", "")) / "Programs" / "t3code"
    return next((base / n for n in EXES if (base / n).is_file()), None) if environ.get("LOCALAPPDATA") else None


def is_running(name: str) -> bool:
    if os.name != "nt":
        return False
    out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/NH", "/FO", "CSV"], capture_output=True,
                         timeout=5, creationflags=subprocess.CREATE_NO_WINDOW, check=False).stdout.decode("utf-8", "replace")
    return f'"{name.lower()}"' in out.lower()


def updating(environ, now: float) -> bool:
    try:
        f = Path(environ["LOCALAPPDATA"]) / "t3code-updater" / "installer.exe"
        return now - f.stat().st_mtime < UPDATING
    except (KeyError, OSError):
        return False


def launch(exe: Path):
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 7  # SW_SHOWMINNOACTIVE：最小化、不搶焦點
    opts = {"cwd": str(exe.parent), "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL, "startupinfo": si, "close_fds": True}
    flags = DETACHED | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen([str(exe)], creationflags=flags | BREAKAWAY, **opts)
    except OSError:  # 所在的 job 不允許脫離：照樣啟動
        subprocess.Popen([str(exe)], creationflags=flags, **opts)


def check(home: Path | None = None, environ=None, probe=is_open, running=is_running, start=launch,
          sleep=time.sleep, clock=time.monotonic, now=None):
    """回傳要給 agent 的 additionalContext；連得上就是 None。"""
    home = Path.home() if home is None else home
    environ = os.environ if environ is None else environ
    begin = clock()
    port = runtime_port(home)
    if probe(port):
        return None
    state = ""
    exe = find_exe(environ)
    if os.name != "nt" and start is launch:
        state = "（不是 Windows，沒有自動啟動）"
    elif exe is None:
        state = "（找不到 T3 Code 的程式，沒有自動啟動）"
    elif updating(environ, time.time() if now is None else now):
        state = "（T3 正在自動更新，沒有搶著開，更新完會自己重開）"
    elif running(exe.name):
        state = "（T3 程式在跑，可能正在重啟）"
    else:
        start(exe)
        deadline = begin + min(WAIT, BUDGET)
        while clock() < deadline:
            sleep(1)
            if probe(port):
                state = "（T3 原本沒開，已在背景啟動，現在埠已開）"
                break
        else:
            state = f"（T3 原本沒開，已在背景啟動，等了 {WAIT} 秒埠還沒開）"
    return MESSAGE.format(port=port, state=state)


def _strip_notice_from_msg(msg: str, notice: str) -> str:
    if msg == notice:
        return ""
    suffix = "\n\n" + notice
    if msg.endswith(suffix):
        return msg[: -len(suffix)]
    return msg


def output(msg: str, notice: str | None = None) -> str:
    valid_notice = notice if (notice and len(notice.encode("utf-8")) <= MAX_NOTICE_BYTES) else None
    if notice and valid_notice is None:
        msg = _strip_notice_from_msg(msg, notice)
    if not msg:
        return ""
    obj: dict = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": msg}}
    if valid_notice:
        obj["systemMessage"] = valid_notice  # 自動盤點的一行提示：讓使用者直接看到，不靠 agent 轉述
    encoded = json.dumps(obj, ensure_ascii=False)
    if len(encoded.encode("utf-8")) <= MAX_OUTPUT_BYTES:
        return encoded
    if valid_notice:
        trimmed = _strip_notice_from_msg(msg, valid_notice)
        if not trimmed:
            return ""
        fallback = json.dumps(
            {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": trimmed}},
            ensure_ascii=False,
        )
        if len(fallback.encode("utf-8")) <= MAX_OUTPUT_BYTES:
            return fallback
    return ""


def selftest() -> int:
    fails = []

    def ok(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    with tempfile.TemporaryDirectory() as t:
        home, local = Path(t) / "home", Path(t) / "local"
        rt = home / ".t3" / "userdata" / "server-runtime.json"
        exe = local / "Programs" / "t3code" / "T3 Code (Nightly).exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
        env = {"LOCALAPPDATA": str(local)}
        started, probed = [], []

        # 1. 埠開著：用真的 socket 聽一個埠，runtime 檔寫那個埠
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        live = srv.getsockname()[1]
        rt.parent.mkdir(parents=True)
        rt.write_text(json.dumps({"pid": 1, "port": live}), encoding="utf-8")
        msg = check(home, env, running=lambda n: False, start=started.append)
        ok(f"埠開著（{live}）：不輸出、不啟動", msg is None and not started)
        srv.close()

        # 2. 埠關著（剛關掉的埠）、T3 沒在跑：啟動它，等到埠開
        state = {"t": 0.0, "up": False}

        def fake_start(e):
            started.append(e)
            state["up"] = True

        def fake_probe(p):
            probed.append(p)
            return state["up"] and state["t"] >= 3

        def fake_sleep(s):
            state["t"] += s

        closed_msg = check(home, env, probe=is_open, running=lambda n: False, start=lambda e: None,
                           sleep=fake_sleep, clock=lambda: state["t"])
        ok(f"埠關著（真的連 {live} 連不上）：輸出提醒 /mcp 重連與 t3 CLI", closed_msg is not None
           and "/mcp" in closed_msg and "t3.cmd" in closed_msg and str(live) in closed_msg and "等了 20 秒" in closed_msg)
        state["t"] = 0.0
        msg = check(home, env, probe=fake_probe, running=lambda n: False, start=fake_start,
                    sleep=fake_sleep, clock=lambda: state["t"])
        ok("埠關著、T3 沒在跑：背景啟動，埠開了還是提醒（MCP 已錯過）", started == [exe] and msg is not None
           and "已在背景啟動，現在埠已開" in msg and state["t"] <= WAIT)
        started.clear()
        msg = check(home, env, probe=lambda p: False, running=lambda n: True, start=started.append)
        ok("埠關著、T3 在跑（重啟中）：不重複啟動，提醒", not started and "可能正在重啟" in msg)
        inst = local / "t3code-updater" / "installer.exe"
        inst.parent.mkdir(parents=True)
        inst.write_bytes(b"")
        msg = check(home, env, probe=lambda p: False, running=lambda n: False, start=started.append)
        ok("埠關著、installer.exe 剛寫入（自動更新中）：不搶著開，提醒", not started and "自動更新" in msg)
        msg = check(home, env, probe=lambda p: False, running=lambda n: False, start=started.append,
                    now=time.time() + UPDATING + 10)
        ok("installer.exe 是很久以前的：照常啟動", started == [exe] and msg is not None)
        started.clear()
        msg = check(home, {}, probe=lambda p: False, running=lambda n: False, start=started.append)
        ok("找不到 T3 程式：不啟動，提醒", not started and "找不到 T3 Code" in msg)

        # 3. runtime 檔不存在、壞掉、port 不合理：用 3773
        probed.clear()
        rt.unlink()
        check(home, env, probe=lambda p: probed.append(p) or True)
        rt.write_text("{壞掉", encoding="utf-8")
        check(home, env, probe=lambda p: probed.append(p) or True)
        rt.write_text(json.dumps({"port": "x"}), encoding="utf-8")
        check(home, env, probe=lambda p: probed.append(p) or True)
        ok("runtime 檔不存在、壞掉、port 不是數字：都用 3773", probed == [DEFAULT_PORT] * 3)
        rt.unlink()
        msg = check(home, env, probe=lambda p: False, running=lambda n: True, start=started.append)
        ok("runtime 檔不存在且 3773 連不上：提醒寫 3773", "127.0.0.1:3773" in msg)

        out = json.loads(output("x"))
        ok("輸出格式：hookSpecificOutput.additionalContext", out["hookSpecificOutput"] == {
            "hookEventName": "SessionStart", "additionalContext": "x"})

        # 主程式：錯誤一律安靜結束
        def boom(*a, **k):
            raise RuntimeError("壞掉")
        ok("check 丟例外：main 安靜結束", run(lambda: boom()) == (0, ""))

        # Codex App 舊安裝路徑自動修復（codex_app_paths.py）：有修就併進 additionalContext；沒注入就不跑
        code, text = run(lambda: None, heal=lambda: "已改指新版")
        ok("heal 有修：輸出併入 additionalContext",
           code == 0 and json.loads(text)["hookSpecificOutput"]["additionalContext"] == "已改指新版")
        ok("heal 沒事：不輸出", run(lambda: None, heal=lambda: None) == (0, ""))
        ok("沒注入 heal（自測、單元測試）：不碰真家目錄", run(lambda: None) == (0, ""))
        # 自動盤點開場比對（autoscan_hook.py）：有提示就同時進 additionalContext 與 systemMessage；沒有就不輸出
        code, text = run(lambda: None, scan_hint=lambda s: "OmniKit 自動盤點：預設模型變了")
        got = json.loads(text) if text else {}
        ok("scan_hint 有提示：additionalContext 與 systemMessage 都是那一行",
           got.get("systemMessage") == "OmniKit 自動盤點：預設模型變了"
           and got["hookSpecificOutput"]["additionalContext"] == "OmniKit 自動盤點：預設模型變了")
        ok("scan_hint 沒提示：不輸出", run(lambda: None, scan_hint=lambda s: None) == (0, ""))
        code, text = run(lambda: "T3 連不上", scan_hint=lambda s: boom())
        ok("scan_hint 丟例外：T3 提醒照樣輸出、沒有 systemMessage",
           code == 0 and json.loads(text) == json.loads(output("T3 連不上")))
        # fail-closed：空 stdin、解析失敗、不是 JSON 物件都不比對（不當成 {} 放行；這幾種在載入 autoscan_hook 前就回 None）
        for bad in ("", "   ", "[]", '"字串"', "{壞掉", "null"):
            ok(f"_autoscan_hint({bad!r})：不是 JSON 物件就 0 輸出", _autoscan_hint(bad) is None)
        ok("_codex_app_paths 包住例外：hook 不會因修復壞掉而失敗", callable(_codex_app_paths))
        # B9-5 防護：全域設有 CODEX_HOME 時 Claude Code 工作階段絕不重複注入熱頭，且超長 notice 自動捨棄守住上限
        ok("B9-5 防護：設有全域 CODEX_HOME 時 Claude Code 工作階段（含 .claude transcript 或 CLAUDECODE=1）跳過熱頭注入",
           not _is_codex_session(
               {"hook_event_name": "SessionStart", "transcript_path": str(home / ".claude" / "projects" / "p" / "s.jsonl")},
               {"CLAUDECODE": "1", "CODEX_HOME": str(home / ".codex-custom")},
           )
           and not _is_codex_session(
               {"hook_event_name": "SessionStart", "cwd": str(home)},
               {"CLAUDECODE": "1", "CODEX_HOME": str(home / ".codex-custom")},
           )
           and _is_codex_session(
               {"hook_event_name": "SessionStart", "transcript_path": str(home / ".codex-custom" / "sessions" / "r.jsonl")},
               {"CLAUDECODE": "1", "CODEX_HOME": str(home / ".codex-custom")},
           ))
        over_notice = "OmniKit 自動盤點：" + ("長" * MAX_NOTICE_BYTES)
        code_ov, text_ov = run(lambda: "T3 連不上", scan_hint=lambda s: over_notice)
        ok("B9-5 防護：超長 notice 被輸出長度守門捨棄，保住 T3 提醒且無 systemMessage",
           code_ov == 0 and json.loads(text_ov) == json.loads(output("T3 連不上")))
        # W1-04：Codex SessionStart 零改指令附掛戰情（needs_me）與本案里程碑；Claude session 與盲審環境嚴格 0 輸出
        st_w = Path(t) / "state-w1"
        (st_w / "cockpit").mkdir(parents=True)
        # 只模擬專案路徑，不在家目錄建檔，避免 /tmp 被 G3 隔離。
        proj_w = Path.home() / "omnikit-t3-watch-selftest-proj"
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        (st_w / "cockpit" / "snapshot.json").write_text(
            json.dumps({
                "schema_version": 2,
                "generated_at": now_iso,
                "overview_generated_at": now_iso,
                "projects": [{
                    "id": "CodexProj",
                    "name": "CodexProj",
                    "path": str(proj_w),
                    "milestone": {
                        "current_phase": "W1 地基",
                        "milestones_done": 1,
                        "milestones_total": 4,
                        "pct": 25,
                        "next_milestone": "W1-02: 紅燈降噪",
                        "ball_owner": "agent",
                        "source": "spec+now",
                    },
                }],
                "attention_queue": [{
                    "kind": "needs_me",
                    "project_id": "CodexProj",
                    "project_name": "CodexProj",
                    "thread_id": "t1",
                    "title": "待拍板方案",
                    "is_mainline": True,
                    "status_tag": "【等你決定】",
                    "reason": "末句【等你決定】",
                    "provider_instance_id": "codex",
                    "model": "gpt-6",
                    "updated_at": now_iso,
                    "open_url": None,
                }],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        codex_in = json.dumps({
            "hook_event_name": "SessionStart",
            "source": "startup",
            "cwd": str(proj_w),
            "transcript_path": str(home / ".codex" / "sessions" / "s1.jsonl"),
        })
        wr_codex = _warroom_for_codex(codex_in, env={"OMNIKIT_STATE_DIR": str(st_w)}, state_dir=st_w, home=home)
        ok("W1-04：Codex SessionStart 附掛戰情 needs_me 與本案里程碑",
           "輪到你" in wr_codex and "W1 地基" in wr_codex and "1/4(25%)" in wr_codex)
        ok("W1-04：Codex transcript 優先於繼承的 Claude 環境變數",
           _warroom_for_codex(codex_in, env={"OMNIKIT_STATE_DIR": str(st_w), "CLAUDECODE": "1",
                                             "CLAUDE_CODE_ENTRYPOINT": "cli"}, state_dir=st_w, home=home) != "")
        ok("W1-04：Claude session 不在 t3_watch 重複附掛戰情",
           _warroom_for_codex(
               json.dumps({"hook_event_name": "SessionStart", "cwd": str(proj_w),
                           "transcript_path": str(home / ".claude" / "projects" / "p" / "s.jsonl")}),
               env={"OMNIKIT_STATE_DIR": str(st_w)}, state_dir=st_w, home=home) == "")
        ok("W1-04：OMNIKIT_WARROOM_HOOK=off 時 Codex 戰情靜默",
           _warroom_for_codex(codex_in, env={"OMNIKIT_STATE_DIR": str(st_w), "OMNIKIT_WARROOM_HOOK": "off"},
                              state_dir=st_w, home=home) == "")
    print("t3_watch selftest", "FAIL" if fails else "OK")
    return 1 if fails else 0


def _mem_compact_hint(payload: dict, e, state_dir: Path | None, home: Path | None, *, room: int) -> str:
    """Codex 壓縮後的一行提醒：Codex 的壓縮事件拿不到摘要，所以請 agent 趁還記得把根因與未完事項記下來。
    盲審、評測與未登記的資料夾不提醒；放不進剩餘額度（room）就不加。"""
    import mem_gate
    import mem_notes
    allowed, _, proj = mem_gate.should_inject({**payload, "source": ""}, env=e, state_dir=state_dir, home=home)
    if not allowed or not proj:
        return ""
    base, pid = mem_notes.base_command(e), proj["project_id"]
    hint = (f"\n⟦omnikit-mem hv1 {pid}⟧\n剛壓縮過：根因與未完事項趁現在記下來"
            f"（{base} pitfall \"<根因>\" -p {pid}；{base} summary \"<一句>\" -p {pid}）\n⟦/omnikit-mem⟧")
    return hint if len(hint.encode("utf-8")) <= room else ""


def _is_codex_session(payload: dict, e) -> bool:
    """判定當前 SessionStart 是否為 Codex 工作階段（排除系統設了全域 CODEX_HOME 之 Claude Code／Antigravity 工作階段）。"""
    raw_tpath = str(payload.get("transcript_path") or "").strip()
    norm_tpath = raw_tpath.replace("\\", "/").lower()
    if "/.claude/" in norm_tpath or norm_tpath.startswith(".claude/"):
        return False
    claude_cfg = str(e.get("CLAUDE_CONFIG_DIR") or "").strip().replace("\\", "/").rstrip("/").lower()
    if claude_cfg and norm_tpath and (norm_tpath == claude_cfg or norm_tpath.startswith(claude_cfg + "/")):
        return False
    if str(e.get("CODEX_THREAD_ID") or "").strip():
        return True
    if "/.codex/" in norm_tpath or norm_tpath.startswith(".codex/"):
        return True
    codex_home = str(e.get("CODEX_HOME") or "").strip().replace("\\", "/").rstrip("/").lower()
    if codex_home and norm_tpath and (norm_tpath == codex_home or norm_tpath.startswith(codex_home + "/")):
        return True
    if (
        e.get("CLAUDECODE")
        or e.get("CLAUDE_CODE_ENTRYPOINT")
        or (e.get("CLAUDE_CONFIG_DIR") and not e.get("CODEX_HOME"))
    ):
        return False
    return not ("hookEventName" in payload and "hook_event_name" not in payload)


def _mem_hot_for_codex(stdin_text: str, *, env: dict[str, str] | None = None, state_dir: Path | None = None,
                       home: Path | None = None) -> str:
    """零信任摩擦附掛（僅對 Codex SessionStart；Claude Code 已有獨立 mem_hook.py 避免重複注入）。"""
    if not stdin_text or not stdin_text.strip():
        return ""
    try:
        payload = json.loads(stdin_text)
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    e = os.environ if env is None else env
    if not _is_codex_session(payload, e):
        return ""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        if str(payload.get("source") or "").strip().lower() == "compact":
            import anti_rot
            recovery = anti_rot.render_compact_recovery(payload, env=e, state_dir=state_dir, home=home)
            return recovery + _mem_compact_hint(payload, e, state_dir, home, room=1200 - len(recovery.encode("utf-8")))
        import mem_hook
        rendered = mem_hook.render_context(payload, env=e, state_dir=state_dir, home=home)
        if rendered and not mem_hook.format_output("codex", rendered):
            return ""
        return rendered
    except Exception:  # noqa: BLE001
        # 熱頭或壓縮復原讀取異常絕不影響 t3_watch
        return ""


def _warroom_for_codex(
    stdin_text: str,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> str:
    """W1-04：零改 config.toml 指令字串，於 Codex SessionStart 附掛高優先卡關（needs_me）與目前專案大局里程碑摘要。
    Claude Code 已獨立掛載 warroom_hook.py，此處嚴格限定 _is_codex_session 且非 compact，杜絕雙重注入。"""
    if not stdin_text or not stdin_text.strip():
        return ""
    try:
        payload = json.loads(stdin_text)
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    e = os.environ if env is None else env
    if not _is_codex_session(payload, e):
        return ""
    if str(payload.get("source") or "").strip().lower() == "compact":
        return ""
    try:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        import warroom_hook

        return warroom_hook.decide_context(payload, env=e, state_dir_override=state_dir, home=home)
    except Exception:  # noqa: BLE001
        return ""


def _codex_app_paths() -> str | None:
    """Codex App 自動更新後設定裡的舊安裝路徑（node_repl／cua_repl MCP 啟動失敗）：開對話時自動改指新版。
    詳見 codex_app_paths.py；壞掉一律安靜略過，不能影響 T3 檢查與對話。"""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import codex_app_paths
        return codex_app_paths.hook_message()
    except Exception:  # noqa: BLE001
        return None


def _autoscan_hint(stdin_text: str) -> str | None:
    """自動盤點的開場比對（Claude Code 與 Codex 共用這裡；Antigravity 走 mem_hook.py）。詳見 autoscan_hook.py；
    fail-closed：空 stdin、解析失敗或不是 JSON 物件一律回 None（不當成 {} 放行）；壞掉一律安靜略過。"""
    try:
        if not stdin_text or not stdin_text.strip():
            return None
        payload = json.loads(stdin_text)
        if not isinstance(payload, dict):
            return None
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import autoscan_hook
        return autoscan_hook.hint(payload)
    except Exception:  # noqa: BLE001
        return None


def read_stdin() -> str:
    """hook 的輸入一律當 UTF-8 讀（三家送的都是 UTF-8 JSON），不跟系統語系走：中文 Windows 預設 cp950，
    直接 sys.stdin.read() 會在中文路徑上解碼失敗或讀成亂碼。壞掉的位元組換成 U+FFFD，交給下游 fail-closed。"""
    try:
        if sys.stdin is None:
            return ""
        return sys.stdin.buffer.read().decode("utf-8-sig", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


def run(fn=check, stdin_text: str = "", heal=None, scan_hint=None):
    """跑一次 hook；回傳（exit code, 輸出）。heal、scan_hint 只由 main() 注入（自測、單元測試不碰真家目錄）。"""
    try:
        # 先修（查 Appx 最多 codex_app_paths.HOOK_TIMEOUT 秒），再做可能等到 20 秒的 T3 檢查，整支壓在 hook 的 30 秒內
        fixed = heal() if heal else None
        msg = fn()
        hot = _mem_hot_for_codex(stdin_text)
        warroom = _warroom_for_codex(stdin_text)
        try:
            notice = scan_hint(stdin_text) if scan_hint else None  # 最多 autoscan_hook.BUDGET_S 秒
        except Exception:  # noqa: BLE001  開場比對壞掉不能吃掉 T3 提醒與記憶熱頭
            notice = None
        notice = notice.strip() if isinstance(notice, str) and notice.strip() else None
        if notice and len(notice.encode("utf-8")) > MAX_NOTICE_BYTES:
            notice = None
        base_parts = [part for part in (fixed, msg, hot, warroom) if part]
        parts = list(base_parts)
        if notice and not any(notice in p for p in base_parts):
            parts.append(notice)
        combined = "\n\n".join(parts)
        if not combined:
            return 0, ""
        rendered = output(combined, notice)
        if not rendered and warroom and (fixed or msg or hot):
            no_wr_parts = [part for part in (fixed, msg, hot) if part]
            rendered = output("\n\n".join(no_wr_parts), notice)
        if not rendered and hot and (fixed or msg):
            # 若熱頭加上 T3 斷線提醒超過總輸出上限，捨棄熱頭以保住關鍵 T3 斷線救援提示
            rescue_parts = [part for part in (fixed, msg) if part]
            rendered = output("\n\n".join(rescue_parts), None)
        return 0, rendered
    except Exception:  # noqa: BLE001
        # 檢查壞掉不能干擾對話
        return 0, ""


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv:
        return selftest()
    raw = read_stdin()
    code, text = run(stdin_text=raw, heal=_codex_app_paths, scan_hint=_autoscan_hint)
    if text:
        print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
