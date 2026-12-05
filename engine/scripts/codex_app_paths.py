# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
r"""Codex App（Microsoft Store／MSIX 版）自動更新後，把 Codex 設定裡指向「已被移除的舊版安裝資料夾」的路徑改指到新版。

為什麼要有這支（2026-12-05 實機查證，Codex App 26.1120.6357.0 → 26.1123.13983.0）：
Codex App 每次啟動會把下列設定寫成帶版本號的絕對路徑
`C:\Program Files\WindowsApps\OpenAI.Codex_<版本>_<架構>__<發行者>\app\resources\...`：
- `config.toml` 的 `[mcp_servers.node_repl]`（command 與 env）及 `notify`
- `plugins/cache/openai-bundled/unified-computer-use/<版本>/.mcp.json` 的 `cua_repl`
App 在背景自動更新後舊資料夾會被移除，但 App 本體還沒重新開啟、沒重寫設定之前，T3 或 CLI 開的 Codex 對話
會報 `MCP client for node_repl / cua_repl failed to start`，整段對話少了這兩個 MCP。

做法：只把路徑裡的資料夾名（`OpenAI.Codex_<版本>_<架構>__<發行者>`）換成目前安裝的那一個，其餘位元組一字不動，
所以 TOML 原字串與 JSON 跳脫兩種寫法都適用；寫入前每個檔各留一份 `.bak-codexapp-<舊版本>`（已存在就不覆寫）。
只有「舊資料夾不存在、新資料夾存在」才會改；App 下次自己啟動時仍會用新版重寫，兩者不衝突。

接線：t3_watch.py（Claude Code 與 Codex 的 SessionStart hook）每次開對話自動修；doctor.py 健檢列出狀態。
手動：uv run engine/scripts/codex_app_paths.py check｜fix
自我測試：uv run engine/scripts/codex_app_paths.py --selftest
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

PACKAGE = "OpenAI.Codex"
# 套件資料夾名：OpenAI.Codex_26.1123.13983.0_x64__2p2nqsd0c76g0（發行者 ID 固定 13 碼小寫英數）
FOLDER_RE = re.compile(r"OpenAI\.Codex_(\d+(?:\.\d+){1,3})_(x64|arm64|x86|neutral)__([0-9a-z]{13})", re.IGNORECASE)
BACKUP_TAG = ".bak-codexapp-"


def windows_apps(environ=None) -> Path:
    env = os.environ if environ is None else environ
    base = env.get("ProgramW6432") or env.get("ProgramFiles") or r"C:\Program Files"
    return Path(base) / "WindowsApps"


def codex_dirs(home: Path | None = None, environ=None) -> list[Path]:
    """~/.codex 加上 homes.discover() 找到的其他可寫 Codex 設定目錄（與 doctor.py 同一套）。"""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import homes
    home = homes.HOME if home is None else home
    found = homes.discover(home, environ)
    dirs = [home / ".codex", *[f.path for f in found if f.agent == "codex" and f.writable]]
    return list(dict.fromkeys(dirs))


def target_files(dirs: list[Path]) -> list[Path]:
    """Codex App 會寫入安裝路徑的設定檔：config.toml 與各 plugin 快取版本底下的 .mcp.json。"""
    out = []
    for d in dirs:
        cfg = d / "config.toml"
        if cfg.is_file():
            out.append(cfg)
        cache = d / "plugins" / "cache"
        if cache.is_dir():
            out += sorted(p for p in cache.glob("*/*/*/.mcp.json") if p.is_file())
    return out


def stale_names(text: str, base: Path, is_dir=Path.is_dir) -> list[str]:
    """文字裡提到、但磁碟上已不存在的 Codex App 安裝資料夾名（去重、保留出現順序）。"""
    names = dict.fromkeys(m.group(0) for m in FOLDER_RE.finditer(text))
    return [n for n in names if not is_dir(base / n)]


def installed_folder(run=subprocess.run) -> str | None:
    """目前安裝的 Codex App 資料夾名；不是 Windows、沒裝或查不到就回 None。WindowsApps 不能列舉，只能問 Appx。"""
    if os.name != "nt" and run is subprocess.run:
        return None
    try:
        r = run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-AppxPackage -Name {PACKAGE} | Sort-Object Version -Descending | Select-Object -First 1).InstallLocation"],
                capture_output=True, text=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    m = FOLDER_RE.search((r.stdout or "").strip())
    return m.group(0) if m else None


def _version(folder: str) -> str:
    m = FOLDER_RE.fullmatch(folder)
    return m.group(1) if m else folder


def scan(files: list[Path], base: Path, is_dir=Path.is_dir) -> dict[Path, list[str]]:
    out = {}
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        names = stale_names(text, base, is_dir)
        if names:
            out[f] = names
    return out


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f"{path.name}.codexapp-{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def heal(files: list[Path], base: Path, *, is_dir=Path.is_dir, locate=installed_folder) -> dict:
    """把過期資料夾名換成目前安裝的。回傳 {"stale": {檔: [舊名]}, "new": 新名或 None, "fixed": [檔], "errors": [(檔, 原因)]}。"""
    stale = scan(files, base, is_dir)
    result = {"stale": stale, "new": None, "fixed": [], "errors": []}
    if not stale:
        return result
    new = locate()
    if not new or not is_dir(base / new):
        result["errors"] = [(f, "找不到目前安裝的 Codex App（Get-AppxPackage 查不到或資料夾不存在）") for f in stale]
        return result
    result["new"] = new
    for f, names in stale.items():
        try:
            raw = f.read_bytes()
            data = raw
            for old in names:
                if old != new:
                    data = data.replace(old.encode("utf-8"), new.encode("utf-8"))
            if data == raw:
                continue
            bak = f.with_name(f"{f.name}{BACKUP_TAG}{_version(names[0])}")
            if not bak.exists():
                bak.write_bytes(raw)
            _write_atomic(f, data)
            result["fixed"].append(f)
        except OSError as e:
            result["errors"].append((f, str(e)))
    return result


def hook_message(home: Path | None = None, environ=None, *, base: Path | None = None,
                 is_dir=Path.is_dir, locate=installed_folder) -> str | None:
    """給 SessionStart hook 用：有修就回一句話給 agent；沒事回 None。任何例外交給呼叫端吞掉。"""
    base = windows_apps(environ) if base is None else base
    res = heal(target_files(codex_dirs(home, environ)), base, is_dir=is_dir, locate=locate)
    if res["fixed"]:
        olds = sorted({_version(n) for f in res["fixed"] for n in res["stale"][f]})
        where = "、".join(str(f) for f in res["fixed"])
        return (f"OmniKit：Codex App 已自動更新到 {_version(res['new'])}，但 Codex 設定還指著已移除的舊版 "
                f"{'、'.join(olds)}（node_repl／cua_repl 等 MCP 會啟動失敗）；已改指新版：{where}"
                f"（原檔留 {BACKUP_TAG}<舊版本> 備份）。這段 Codex 對話若已報 MCP failed to start，開新對話即恢復。")
    if res["errors"]:
        where = "、".join(f"{f}（{why}）" for f, why in res["errors"])
        return (f"OmniKit：Codex 設定裡的 Codex App 安裝路徑已失效，自動修復失敗：{where}。"
                f"請開一次 Codex App 讓它重寫設定，或跑 uv run engine/scripts/codex_app_paths.py fix 看原因。")
    return None


def selftest() -> int:
    fails = []

    def ok(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    old, new = "OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0", "OpenAI.Codex_26.1123.13983.0_x64__2p2nqsd0c76g0"
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        base, home = t / "WindowsApps", t / "home"
        (base / new).mkdir(parents=True)
        codex = home / ".codex"
        mcp = codex / "plugins" / "cache" / "openai-bundled" / "unified-computer-use" / "26.1120.50957" / ".mcp.json"
        mcp.parent.mkdir(parents=True)
        bs = "\\"
        toml = (f"notify = [ \"C:{bs*2}Program Files{bs*2}WindowsApps{bs*2}{old}{bs*2}app{bs*2}x.exe\", \"turn-ended\" ]\r\n"
                f"[mcp_servers.node_repl]\r\ncommand = 'C:{bs}Program Files{bs}WindowsApps{bs}{old}{bs}app{bs}node_repl.exe'\r\n"
                f"[mcp_servers.t3]\r\nurl = \"http://127.0.0.1:3773/mcp\"\r\n")
        (codex / "config.toml").write_bytes(toml.encode("utf-8"))
        js = '{"mcpServers": {"cua_repl": {"command": "C:\\\\Program Files\\\\WindowsApps\\\\' + old + '\\\\app\\\\node_repl.exe", "note": "中文"}}}'
        mcp.write_text(js, encoding="utf-8")
        files = target_files([codex])
        ok("找得到 config.toml 與 plugin 快取的 .mcp.json", files == [codex / "config.toml", mcp])
        st = scan(files, base)
        ok("舊資料夾不存在：兩個檔都標成過期", st == {codex / "config.toml": [old], mcp: [old]})

        calls = []
        res = heal(files, base, locate=lambda: calls.append(1) or new)
        cfg_after = (codex / "config.toml").read_bytes()
        ok("修好兩個檔，只換資料夾名（CRLF、其他段落、中文一字不動）",
           res["fixed"] == [codex / "config.toml", mcp]
           and cfg_after == toml.replace(old, new).encode("utf-8")
           and mcp.read_text(encoding="utf-8") == js.replace(old, new))
        bak = codex / f"config.toml{BACKUP_TAG}26.1120.6357.0"
        ok("留了原檔備份", bak.read_bytes() == toml.encode("utf-8"))
        ok("修完再跑：不再查 Appx、不改檔", heal(files, base, locate=lambda: calls.append(1) or new)["fixed"] == []
           and len(calls) == 1)

        # 新版也被移除（例如又更新一次）且查不到安裝：不動檔，回報錯誤
        (codex / "config.toml").write_bytes(toml.encode("utf-8"))
        res2 = heal([codex / "config.toml"], base, locate=lambda: None)
        ok("查不到目前安裝：不改檔、回報錯誤", res2["fixed"] == [] and len(res2["errors"]) == 1
           and (codex / "config.toml").read_bytes() == toml.encode("utf-8"))
        res3 = heal([codex / "config.toml"], base, locate=lambda: "OpenAI.Codex_27.1.1.0_x64__2p2nqsd0c76g0")
        ok("Appx 回報的資料夾不存在：不改檔", res3["fixed"] == [] and res3["errors"])
        ok("備份已存在不覆寫", bak.read_bytes() == toml.encode("utf-8"))

        # 路徑都還有效：什麼都不做、不查 Appx
        (base / old).mkdir()
        calls.clear()
        ok("舊資料夾還在（App 尚未更新）：不動、不查 Appx",
           heal(files, base, locate=lambda: calls.append(1) or new) == {"stale": {}, "new": None, "fixed": [], "errors": []}
           and not calls)
        (base / old).rmdir()

        # hook_message：經 homes.discover 掃到 ~/.codex，修完回一句話
        msg = hook_message(home, {}, base=base, locate=lambda: new)
        ok("hook_message：修好後回報新舊版本與檔案", msg is not None and "26.1123.13983.0" in msg
           and "26.1120.6357.0" in msg and str(codex / "config.toml") in msg)
        ok("hook_message：沒事回 None", hook_message(home, {}, base=base, locate=lambda: new) is None)
        ok("沒有 Codex 設定目錄：回 None", hook_message(t / "empty", {}, base=base, locate=lambda: new) is None)
    print("codex_app_paths selftest", "FAIL" if fails else "OK")
    return 1 if fails else 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in argv:
        return selftest()
    cmd = argv[0] if argv else "check"
    if cmd not in ("check", "fix"):
        print("用法：codex_app_paths.py check｜fix｜--selftest")
        return 2
    files, base = target_files(codex_dirs()), windows_apps()
    if cmd == "check":
        st = scan(files, base)
        if not st:
            print(f"OK：掃了 {len(files)} 個 Codex 設定檔，Codex App 安裝路徑都有效")
            return 0
        for f, names in st.items():
            print(f"過期：{f} → {'、'.join(names)}")
        print("修復：uv run engine/scripts/codex_app_paths.py fix")
        return 1
    res = heal(files, base)
    for f in res["fixed"]:
        print(f"已修：{f}（{'、'.join(res['stale'][f])} → {res['new']}）")
    for f, why in res["errors"]:
        print(f"失敗：{f}（{why}）")
    if not res["stale"]:
        print(f"OK：掃了 {len(files)} 個 Codex 設定檔，沒有需要修的")
    return 1 if res["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
