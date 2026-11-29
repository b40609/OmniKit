# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""T3 Code 隱私快速套用（選配，預設不套用）。

檢查三件事，doctor 會顯示現況與一行套用指令：
1. T3 產品遙測有沒有關：`DO_NOT_TRACK` 為真值（優先），或 `T3CODE_TELEMETRY_ENABLED` 為假值。
   看程序層（目前這個行程的環境變數）與使用者層（Windows 的使用者環境變數）；Windows 另讀系統層供參考。
   真假值清單照上游 packages/shared/src/otelEnvironment.ts（真：true/yes/on/1/y；假：false/no/off/0/n），
   說明見上游 docs/user/telemetry.md。
2. 每個 Claude 實例（providerInstances 裡 driver 是 claudeAgent）的 `usageAccess`：
   合法值只有 `allowed`、`denied`，沒寫代表還沒回答（上游 packages/contracts/src/providerInstance.ts）。
   `allowed` 時 T3 會讀 Claude 的登入憑證去查 reset credits。
3. `agentFeedback.mode`：合法值 off、on-request、auto，沒寫是 off（上游 packages/contracts/src/settings.ts）。只檢查不改。

套用（要加 --yes 才會改，沒加只印計畫）：
- Windows：設使用者環境變數 DO_NOT_TRACK=1。macOS／Linux 不動 shell 設定檔，只印出要加的那一行。
- 把選定 Claude 實例的 usageAccess 改成 denied：改前先備份 settings.json，文字層級只改那一個欄位，
  保留原本縮排、換行與其他內容；寫回前用 JSON 比對，確認除了這個欄位其他都沒變，不符就不寫。

代價：denied 後 T3 不顯示 Claude 的 reset credits；遙測要完全結束 T3（含背景服務 t3 service）再開才生效。

T3 資料夾照 T3 規則找：有 T3CODE_HOME 用 <T3CODE_HOME>/userdata，否則 ~/.t3/userdata；
找不到就略過 settings.json 相關項目並說明，不報錯中斷。
安全：settings.json 只取上面三類欄位，絕不印出或寫出 token、金鑰、認證檔內容；不碰任何認證檔。

用法：uv run engine/scripts/t3_privacy.py check [--json]
      uv run engine/scripts/t3_privacy.py apply [--yes] [--instance <實例 id> ...] [--skip-telemetry] [--skip-usage]
      uv run engine/scripts/t3_privacy.py --selftest
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

T3_TRUE = ("true", "yes", "on", "1", "y")
T3_FALSE = ("false", "no", "off", "0", "n")
CLAUDE_DRIVER = "claudeAgent"
USAGE_VALUES = ("allowed", "denied")
FEEDBACK_VALUES = ("off", "on-request", "auto")
SCRIPT = "uv run engine/scripts/t3_privacy.py"
APPLY_CMD = f"{SCRIPT} apply --yes"
COST_USAGE = "代價：T3 不再顯示 Claude 的 reset credits"
COST_TELEMETRY = "要完全結束 T3（含背景服務 t3 service）再開才生效"
SHELL_LINE = "export DO_NOT_TRACK=1"
OK, WARN = "ok", "warn"

Layers = dict[str, dict[str, str] | None]


# ---------- 位置 ----------

def t3_userdata(environ: dict | None = None, home: Path | None = None) -> Path:
    """T3 的 userdata 資料夾：T3CODE_HOME（等同 --base-dir）優先，否則 ~/.t3。"""
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else home
    base = str(environ.get("T3CODE_HOME") or "").strip()
    return (Path(base) / "userdata") if base else home / ".t3" / "userdata"


def _where(environ: dict | None) -> str:
    environ = os.environ if environ is None else environ
    return "T3CODE_HOME 指的資料夾" if str(environ.get("T3CODE_HOME") or "").strip() else "~/.t3"


# ---------- 遙測 ----------

def telemetry_off(env: dict | None) -> tuple[bool, str]:
    """回傳 (是否已關, 依據)。DO_NOT_TRACK 優先，與上游一致。"""
    if not env:
        return False, "沒設"
    dnt = str(env.get("DO_NOT_TRACK") or "").strip().lower()
    if dnt in T3_TRUE:
        return True, "DO_NOT_TRACK"
    tel = str(env.get("T3CODE_TELEMETRY_ENABLED") or "").strip().lower()
    if tel in T3_FALSE:
        return True, "T3CODE_TELEMETRY_ENABLED=false"
    return False, "沒設"


def _read_reg_env(machine: bool) -> dict[str, str] | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg
        if machine:
            root, sub = winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
        else:
            root, sub = winreg.HKEY_CURRENT_USER, "Environment"
        out: dict[str, str] = {}
        with winreg.OpenKey(root, sub) as k:
            for name in ("DO_NOT_TRACK", "T3CODE_TELEMETRY_ENABLED"):  # 只讀這兩個名字
                try:
                    out[name] = str(winreg.QueryValueEx(k, name)[0])
                except OSError:
                    pass
        return out
    except OSError:
        return None


def real_layers(environ: dict | None = None) -> Layers:
    environ = os.environ if environ is None else environ
    return {"程序": dict(environ), "使用者": _read_reg_env(False), "系統": _read_reg_env(True)}


def telemetry_row(layers: Layers, platform: str = sys.platform) -> dict:
    proc_off, proc_why = telemetry_off(layers.get("程序"))
    user = layers.get("使用者")
    sysl = layers.get("系統")
    user_off, user_why = telemetry_off(user)
    sys_off, sys_why = telemetry_off(sysl)
    if platform == "win32" and user is not None:
        # T3 桌面版從檔案總管啟動時繼承使用者層與系統層；同名時使用者層蓋過系統層
        merged_off, _ = telemetry_off({**(sysl or {}), **user})
        eff_off = merged_off or proc_off
        parts = [f"使用者層{'已關（' + user_why + '）' if user_off else '沒設'}",
                 f"程序層{'已關（' + proc_why + '）' if proc_off else '沒設'}"]
        if sys_off:
            parts.append(f"系統層已關（{sys_why}）")
        if merged_off and not proc_off:
            parts.append(COST_TELEMETRY + "；若這是在 T3 裡跑的，程序層沒設代表 T3 還沒完全重開過")
        elif proc_off and not merged_off:
            parts.append(f"只有目前這個行程有設，從別處啟動 T3 可能還是開著；要長期生效就跑 {APPLY_CMD} --skip-usage")
    else:
        eff_off = proc_off
        parts = [f"程序層{'已關（' + proc_why + '）' if proc_off else '沒設'}"]
        if not proc_off and platform != "win32":
            parts.append(f"macOS／Linux 請在 shell 設定檔加一行 {SHELL_LINE}，{COST_TELEMETRY}")
    if eff_off:
        return _row("T3 遙測", OK, "已關：" + "；".join(parts))
    return _row("T3 遙測", OK, "選配未套用，遙測開著：" + "；".join(parts) + f"。要關就跑 {APPLY_CMD} --skip-usage，{COST_TELEMETRY}",
                applied=False)


# ---------- settings.json 欄位（只取指定欄位） ----------

def read_fields(settings: Path) -> dict:
    """只取 agentFeedback.mode 與 Claude 實例的 id、enabled、usageAccess；其他欄位一律不取出。"""
    out: dict = {"error": None, "feedback": None, "claude": [], "has_instances": False}
    try:
        doc = json.loads(settings.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        out["error"] = "missing"
        return out
    except (OSError, ValueError) as e:
        out["error"] = f"讀不到或不是合法 JSON（{type(e).__name__}）"
        return out
    if not isinstance(doc, dict):
        out["error"] = "最外層不是物件"
        return out
    fb = doc.get("agentFeedback")
    mode = fb.get("mode") if isinstance(fb, dict) else None
    out["feedback"] = mode if mode in FEEDBACK_VALUES else (None if mode is None else "?")
    insts = doc.get("providerInstances")
    if isinstance(insts, dict):
        out["has_instances"] = True
        for iid, spec in insts.items():
            if isinstance(spec, dict) and spec.get("driver") == CLAUDE_DRIVER:
                ua = spec.get("usageAccess")
                out["claude"].append({
                    "id": str(iid),
                    "enabled": spec.get("enabled") is not False,
                    "usageAccess": ua if ua in USAGE_VALUES else (None if ua is None else "?"),
                })
    return out


def _row(item: str, status: str, detail: str, applied: bool = True) -> dict:
    """doctor 格式的列。選配沒套用不算問題：status 用 ok，另外用 applied=False 標出來。"""
    return {"area": "T3 隱私", "agent": "T3 Code", "item": item, "status": status, "detail": detail, "applied": applied}


def check(home: Path | None = None, environ: dict | None = None, layers: Layers | None = None,
          platform: str = sys.platform, require_t3: bool = True) -> list[dict]:
    """回傳 doctor 格式的列。require_t3=True 時，找不到 T3 資料夾就回空串列（這台沒用 T3，不顯示）。"""
    environ = os.environ if environ is None else environ
    userdata = t3_userdata(environ, home)
    if not userdata.is_dir():
        if require_t3:
            return []
        return [_row("T3 資料夾", OK, f"找不到 {userdata}（{_where(environ)}），略過 T3 隱私檢查")]
    layers = real_layers(environ) if layers is None else layers
    rows = [telemetry_row(layers, platform)]
    f = read_fields(userdata / "settings.json")
    if f["error"] == "missing":
        rows.append(_row("Claude usageAccess", OK, "T3 還沒有 settings.json，略過"))
        return rows
    if f["error"]:
        rows.append(_row("settings.json", WARN, f"{f['error']}，略過 usageAccess 與 Agent feedback 檢查"))
        return rows
    if not f["claude"]:
        rows.append(_row("Claude usageAccess", OK, "settings.json 沒有記錄 Claude 實例"))
    for c in f["claude"]:
        item = f"Claude 實例 {c['id']} usageAccess"
        ua = c["usageAccess"]
        if ua == "denied":
            rows.append(_row(item, OK, "已 denied（T3 不讀 Claude 登入憑證查用量）"))
        elif not c["enabled"]:
            rows.append(_row(item, OK, f"{ua or '未設定'}，實例停用中（啟用前再決定）"))
        else:
            now = "allowed（T3 會讀 Claude 登入憑證查 reset credits）" if ua == "allowed" else (
                "未設定（T3 還沒問過你）" if ua is None else "usageAccess 不是合法值")
            if ua == "?":
                rows.append(_row(item, WARN, f"{now}（合法值只有 allowed、denied）", applied=False))
            else:
                rows.append(_row(item, OK, f"選配未套用，{now}。要改 denied 就跑 {APPLY_CMD} --skip-telemetry --instance {c['id']}（{COST_USAGE}）",
                                 applied=False))
    mode = f["feedback"]
    if mode == "auto":
        rows.append(_row("Agent feedback", OK,
                         "選配未套用，auto（agent 會自動送問題類型與工具名給 T3）：到 Settings → Labs → Agent feedback 改 on-request 或 off（這項不自動改）",
                         applied=False))
    elif mode == "?":
        rows.append(_row("Agent feedback", WARN, "不是合法值（off、on-request、auto）", applied=False))
    else:
        rows.append(_row("Agent feedback", OK, mode or "off（預設）"))
    return rows


# ---------- 只改一個欄位的 JSON 文字編輯 ----------

_WS = " \t\r\n"


def _skip_ws(t: str, i: int) -> int:
    while i < len(t) and t[i] in _WS:
        i += 1
    return i


def _parse(t: str, i: int) -> tuple[dict, int]:
    """回傳 (節點, 結束位置)。物件節點帶 members：[(鍵, 鍵開始, 鍵結束, 值節點)]。"""
    i = _skip_ws(t, i)
    if i >= len(t):
        raise ValueError("JSON 提早結束")
    ch = t[i]
    if ch == "{":
        start, members = i, []
        i = _skip_ws(t, i + 1)
        if t[i] == "}":
            return {"kind": "obj", "start": start, "end": i + 1, "members": members}, i + 1
        while True:
            i = _skip_ws(t, i)
            ks = i
            key_node, i = _parse(t, i)
            if key_node["kind"] != "str":
                raise ValueError("物件鍵不是字串")
            ke = i
            i = _skip_ws(t, i)
            if t[i] != ":":
                raise ValueError("缺少冒號")
            val, i = _parse(t, i + 1)
            members.append((json.loads(t[ks:ke]), ks, ke, val))
            i = _skip_ws(t, i)
            if t[i] == ",":
                i += 1
                continue
            if t[i] == "}":
                return {"kind": "obj", "start": start, "end": i + 1, "members": members}, i + 1
            raise ValueError("物件格式錯誤")
    if ch == "[":
        start = i
        i = _skip_ws(t, i + 1)
        if t[i] == "]":
            return {"kind": "arr", "start": start, "end": i + 1}, i + 1
        while True:
            _, i = _parse(t, i)
            i = _skip_ws(t, i)
            if t[i] == ",":
                i += 1
                continue
            if t[i] == "]":
                return {"kind": "arr", "start": start, "end": i + 1}, i + 1
            raise ValueError("陣列格式錯誤")
    if ch == '"':
        j = i + 1
        while j < len(t):
            if t[j] == "\\":
                j += 2
                continue
            if t[j] == '"':
                return {"kind": "str", "start": i, "end": j + 1}, j + 1
            j += 1
        raise ValueError("字串沒有結尾")
    j = i
    while j < len(t) and t[j] not in _WS + ",}]":
        j += 1
    if j == i:
        raise ValueError(f"位置 {i} 有非預期字元")
    return {"kind": "lit", "start": i, "end": j}, j


def _member(obj: dict, key: str):
    for m in obj["members"]:
        if m[0] == key:
            return m
    return None


def set_string_member(text: str, obj: dict, key: str, value: str) -> str:
    """把物件 obj 的 key 設成字串 value；已有就只換值，沒有就照最後一個成員的縮排補一行。"""
    val = json.dumps(value, ensure_ascii=False)
    m = _member(obj, key)
    if m is not None:
        v = m[3]
        return text[:v["start"]] + val + text[v["end"]:]
    if not obj["members"]:
        return text[:obj["start"]] + "{" + json.dumps(key) + ": " + val + "}" + text[obj["end"]:]
    _, ks, ke, lastv = obj["members"][-1]
    sep = text[ke:lastv["start"]]  # 例如 ": "
    line_start = text.rfind("\n", 0, ks)
    indent = text[line_start + 1:ks] if line_start >= 0 else ""
    if line_start >= 0 and indent.strip() == "":
        nl = "\r\n" if text[line_start - 1:line_start] == "\r" else "\n"
        ins = "," + nl + indent + json.dumps(key) + sep + val
    else:
        ins = ", " + json.dumps(key) + sep + val
    return text[:lastv["end"]] + ins + text[lastv["end"]:]


def deny_usage_text(text: str, instance_ids: list[str]) -> str:
    """回傳只把指定實例 usageAccess 改成 denied 的新文字；結構不符就丟 ValueError。"""
    root, end = _parse(text, 0)
    if _skip_ws(text, end) != len(text) or root["kind"] != "obj":
        raise ValueError("settings.json 不是單一 JSON 物件")
    # 由後往前改，前面成員的位置不會被影響
    targets = []
    insts = _member(root, "providerInstances")
    if insts is None or insts[3]["kind"] != "obj":
        raise ValueError("settings.json 沒有 providerInstances 物件")
    for iid in instance_ids:
        m = _member(insts[3], iid)
        if m is None or m[3]["kind"] != "obj":
            raise ValueError(f"找不到實例 {iid}")
        targets.append(m[3])
    for obj in sorted(targets, key=lambda o: o["start"], reverse=True):
        text = set_string_member(text, obj, "usageAccess", "denied")
    return text


def _verify_only_usage_changed(old_text: str, new_text: str, instance_ids: list[str]) -> bool:
    old, new = json.loads(old_text), json.loads(new_text)
    want = copy.deepcopy(old)
    for iid in instance_ids:
        want["providerInstances"][iid]["usageAccess"] = "denied"
    return new == want


# ---------- 套用 ----------

def set_windows_user_env(name: str, value: str) -> None:
    """寫使用者環境變數並廣播 WM_SETTINGCHANGE，讓之後啟動的程式拿得到。"""
    import ctypes
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
    result = ctypes.c_ulong()
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, ctypes.byref(result))


def apply(home: Path | None = None, environ: dict | None = None, yes: bool = False,
          instances: list[str] | None = None, skip_telemetry: bool = False, skip_usage: bool = False,
          platform: str = sys.platform, layers: Layers | None = None,
          set_user_env: Callable[[str, str], None] | None = None, now: datetime | None = None) -> tuple[int, list[str]]:
    """回傳 (exit code, 輸出行)。沒加 yes 只印計畫，不改任何東西。"""
    environ = os.environ if environ is None else environ
    lines: list[str] = []
    rc = 0

    if not skip_telemetry:
        layers = real_layers(environ) if layers is None else layers
        if platform == "win32":
            user_off, why = telemetry_off(layers.get("使用者"))
            if user_off:
                lines.append(f"遙測：使用者層已關（{why}），不用改。")
            elif yes:
                (set_user_env or set_windows_user_env)("DO_NOT_TRACK", "1")
                lines.append(f"遙測：已設使用者環境變數 DO_NOT_TRACK=1；{COST_TELEMETRY}。")
            else:
                lines.append("遙測：會設使用者環境變數 DO_NOT_TRACK=1。")
        else:
            proc_off, why = telemetry_off(layers.get("程序"))
            if proc_off:
                lines.append(f"遙測：目前行程已關（{why}），不用改。")
            else:
                lines.append(f"遙測：不會自動改 shell 設定檔。請在 ~/.zshrc 或 ~/.bashrc 加這一行：{SHELL_LINE}；{COST_TELEMETRY}。")

    if not skip_usage:
        userdata = t3_userdata(environ, home)
        settings = userdata / "settings.json"
        f = read_fields(settings) if userdata.is_dir() else {"error": "nodir"}
        if f["error"] == "nodir":
            lines.append(f"usageAccess：找不到 T3 資料夾 {userdata}（{_where(environ)}），略過。")
        elif f["error"] == "missing":
            lines.append(f"usageAccess：{settings} 不存在（T3 還沒產生設定），略過。")
        elif f["error"]:
            lines.append(f"usageAccess：settings.json {f['error']}，略過，沒有改。")
            rc = 1
        else:
            known = {c["id"]: c for c in f["claude"]}
            if instances:
                unknown = [i for i in instances if i not in known]
                if unknown:
                    lines.append(f"usageAccess：找不到 Claude 實例 {', '.join(unknown)}（現有：{', '.join(known) or '無'}），沒有改。")
                    return 1, lines
                targets = [i for i in instances if known[i]["usageAccess"] != "denied"]
            else:
                targets = [c["id"] for c in f["claude"] if c["enabled"] and c["usageAccess"] != "denied"]
            if not targets:
                lines.append("usageAccess：沒有要改的 Claude 實例（都已 denied、停用或沒有記錄）。")
            elif not yes:
                lines.append(f"usageAccess：會把 {', '.join(targets)} 改成 denied（先備份 settings.json；{COST_USAGE}）。")
            else:
                raw = settings.read_bytes()
                bom = raw.startswith(b"\xef\xbb\xbf")
                old_text = raw.decode("utf-8-sig")
                try:
                    new_text = deny_usage_text(old_text, targets)
                    ok = _verify_only_usage_changed(old_text, new_text, targets)
                except (ValueError, KeyError, TypeError) as e:
                    lines.append(f"usageAccess：無法安全改寫（{e}），沒有改。請改到 T3 Settings → Providers → Usage access 手動選 denied。")
                    return 1, lines
                if not ok:
                    lines.append("usageAccess：改寫後比對發現不只動到 usageAccess，已放棄，沒有改。")
                    return 1, lines
                stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
                backup = settings.with_name(f"settings.json.omnikit-bak-{stamp}")
                shutil.copy2(settings, backup)
                data = (b"\xef\xbb\xbf" if bom else b"") + new_text.encode("utf-8")
                fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=str(settings.parent))
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(data)
                    os.replace(tmp, settings)
                except OSError:
                    Path(tmp).unlink(missing_ok=True)
                    raise
                lines.append(f"usageAccess：已把 {', '.join(targets)} 改成 denied；備份在 {backup}。{COST_USAGE}。"
                             "T3 開著時若沒反映，重開 T3 後到 Settings → Providers 確認。")

    if not yes:
        lines.append(f"（只是預覽，沒有改任何東西；確定要套用就加 --yes：{APPLY_CMD}）")
    return rc, lines


# ---------- 自測 ----------

def selftest() -> int:
    fails = 0

    def ok(name: str, cond: bool) -> None:
        nonlocal fails
        print(("✓ " if cond else "✗ ") + name)
        fails += 0 if cond else 1

    sample = ('{\n  "favorites": [],\n  "providerInstances": {\n    "claudeAgent": {\n      "driver": "claudeAgent",\n'
              '      "enabled": true,\n      "usageAccess": "allowed"\n    },\n    "claudeAgent_2": {\n'
              '      "driver": "claudeAgent",\n      "enabled": false,\n      "config": {"homePath": "~/.claude-b"}\n    }\n  }\n}\n')
    new = deny_usage_text(sample, ["claudeAgent", "claudeAgent_2"])
    ok("已有欄位只換值", '"usageAccess": "denied"\n    },' in new and '"allowed"' not in new)
    ok("缺欄位照最後一個成員縮排補一行", '"config": {"homePath": "~/.claude-b"},\n      "usageAccess": "denied"\n' in new)
    ok("改寫後只差 usageAccess", _verify_only_usage_changed(sample, new, ["claudeAgent", "claudeAgent_2"]))
    ok("真值清單：DO_NOT_TRACK=yes 算關", telemetry_off({"DO_NOT_TRACK": "yes"})[0])
    ok("T3CODE_TELEMETRY_ENABLED=0 算關", telemetry_off({"T3CODE_TELEMETRY_ENABLED": "0"})[0])
    ok("DO_NOT_TRACK=0 不算關", not telemetry_off({"DO_NOT_TRACK": "0"})[0])
    with tempfile.TemporaryDirectory() as td:
        h = Path(td)
        ud = h / ".t3" / "userdata"
        ud.mkdir(parents=True)
        (ud / "settings.json").write_text(sample, encoding="utf-8")
        env = {}
        rc, _ = apply(home=h, environ=env, yes=False, platform="linux", layers={"程序": {}})
        ok("沒加 --yes 不改檔", rc == 0 and (ud / "settings.json").read_text(encoding="utf-8") == sample)
        calls: list = []
        rc, _ = apply(home=h, environ=env, yes=True, platform="win32", layers={"程序": {}, "使用者": {}},
                      set_user_env=lambda n, v: calls.append((n, v)))
        ok("加 --yes 才改：設 DO_NOT_TRACK=1", calls == [("DO_NOT_TRACK", "1")])
        ok("加 --yes 才改：預設只改啟用中的實例", read_fields(ud / "settings.json")["claude"][0]["usageAccess"] == "denied"
           and read_fields(ud / "settings.json")["claude"][1]["usageAccess"] is None)
        ok("留下備份", len(list(ud.glob("settings.json.omnikit-bak-*"))) == 1)
        rc, lines = apply(home=h / "nope", environ=env, yes=True, platform="linux", layers={"程序": {}})
        ok("找不到 T3 資料夾不報錯", rc == 0 and any("略過" in x for x in lines))
    print(f"\n{'全部通過' if not fails else f'{fails} 項失敗'}")
    return 1 if fails else 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="T3 Code 隱私快速套用（選配，預設不套用）")
    p.add_argument("--selftest", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    pc = sub.add_parser("check", help="顯示 T3 遙測、Claude usageAccess、Agent feedback 現況")
    pc.add_argument("--json", action="store_true")
    pa = sub.add_parser("apply", help="套用：沒加 --yes 只印計畫")
    pa.add_argument("--yes", action="store_true", help="確定要改")
    pa.add_argument("--instance", action="append", default=[], help="只改這個 Claude 實例（可重複；預設全部啟用中的）")
    pa.add_argument("--skip-telemetry", action="store_true", help="不動遙測環境變數")
    pa.add_argument("--skip-usage", action="store_true", help="不動 usageAccess")
    args = p.parse_args()
    if args.selftest:
        return selftest()
    if args.cmd == "apply":
        rc, lines = apply(yes=args.yes, instances=args.instance, skip_telemetry=args.skip_telemetry, skip_usage=args.skip_usage)
        print("\n".join(lines))
        return rc
    rows = check(require_t3=False)
    if getattr(args, "json", False):
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for r in rows:
            mark = "！" if r["status"] != OK else ("✓" if r.get("applied", True) else "○")
            print(f"{mark} {r['item']}：{r['detail']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
