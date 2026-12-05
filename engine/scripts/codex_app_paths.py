# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
r"""Codex App（Microsoft Store／MSIX 版）自動更新後，把 Codex 設定裡指向「已被移除的舊版安裝資料夾」的路徑改指到新版。

為什麼要有這支（2026-12-05 實機查證，Codex App 26.1120.6357.0 → 26.1123.13983.0）：
Codex App 每次啟動會把下列設定寫成帶版本號的絕對路徑
`C:\Program Files\WindowsApps\OpenAI.Codex_<版本>_<架構>__<發行者>\app\resources\...`：
- `config.toml` 的 `[mcp_servers.node_repl]`（command 與 env）及 `notify`
- 已啟用 plugin 的快取 `plugins/cache/<發行者>/<plugin>/<版本>/.mcp.json`（例如 unified-computer-use 的 `cua_repl`）
App 在背景自動更新後舊資料夾會被移除，但 App 本體還沒重新開啟、沒重寫設定之前，T3 或 CLI 開的 Codex 對話
會報 `MCP client for node_repl / cua_repl failed to start`，整段對話少了這兩個 MCP。

做法（PR #54 第 1 輪審查後改為比對完整路徑）：
- 認「磁碟代號開頭、以 OpenAI.Codex_<版本>_<架構>__<發行者> 結尾」的完整安裝路徑，分隔符可為 `\\`（TOML／JSON 跳脫）、
  `\`（TOML 原字串）或 `/`；只有那個完整路徑的資料夾不存在才算過期（別處同名資料夾、其他磁碟區的安裝都不誤判）。
- 新路徑用 Get-AppxPackage 回報的完整 InstallLocation（可能不在 C:），依原本的分隔寫法換上，其餘內容一字不動。
- 寫入前先把原檔完整備份成 `.bak-codexapp-<舊版本>`（暫存檔再換名；已存在就不覆寫）；換上前重讀一次，
  若檔案在這期間被 Codex App 改過就放棄，下次開對話再修，不蓋掉 App 剛存的設定。
App 下次自己啟動時仍會用新版重寫，兩者不衝突。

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
import tomllib
from pathlib import Path

PACKAGE = "OpenAI.Codex"
NAME_PAT = r"OpenAI\.Codex_(?P<ver>\d+(?:\.\d+){1,3})_(?:x64|arm64|x86|neutral)__[0-9a-z]{13}"
# 完整安裝路徑：磁碟代號、同一種分隔符串起的各層、最後一層是套件資料夾名
PATH_RE = re.compile(r"(?P<prefix>[A-Za-z]:(?P<sep>\\\\|\\|/)(?:[^\\/\"';\r\n]+(?P=sep))*?)(?P<name>" + NAME_PAT + r")(?![\w.])",
                     re.IGNORECASE)
NAME_RE = re.compile(NAME_PAT, re.IGNORECASE)
BACKUP_TAG = ".bak-codexapp-"
HOOK_TIMEOUT = 4  # SessionStart 裡查 Appx 最多等幾秒（t3_watch 整支要在 hook 的 30 秒內）


def codex_dirs(home: Path | None = None, environ=None) -> list[Path]:
    """~/.codex 加上 homes.discover() 找到的其他可寫 Codex 設定目錄（與 doctor.py 同一套）。"""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import homes
    home = homes.HOME if home is None else home
    found = homes.discover(home, environ)
    dirs = [home / ".codex", *[f.path for f in found if f.agent == "codex" and f.writable]]
    return list(dict.fromkeys(dirs))


def _version_key(p: Path):
    parts = p.name.split(".")
    if all(x.isdigit() for x in parts):
        return (1, tuple(int(x) for x in parts), 0.0)
    try:
        return (0, (), p.stat().st_mtime)
    except OSError:
        return (0, (), 0.0)


def enabled_plugins(cfg: Path) -> set[str]:
    """config.toml 裡 enabled = true 的 plugin（"<plugin>@<發行者>"）。讀不到或格式壞掉就當沒有。"""
    try:
        doc = tomllib.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    plugins = doc.get("plugins") if isinstance(doc, dict) else None
    if not isinstance(plugins, dict):
        return set()
    return {k for k, v in plugins.items() if isinstance(v, dict) and v.get("enabled") is True}


def target_files(dirs: list[Path]) -> list[Path]:
    """Codex App 會寫入安裝路徑、且 Codex 啟動時真的會讀的設定檔：config.toml，
    以及已啟用 plugin 最新版本快取的 .mcp.json（停用的 plugin、舊版本快取不算）。"""
    out = []
    for d in dirs:
        cfg = d / "config.toml"
        if not cfg.is_file():
            continue
        out.append(cfg)
        cache = d / "plugins" / "cache"
        for key in sorted(enabled_plugins(cfg)):
            name, _, pub = key.partition("@")
            pdir = cache / pub / name
            try:
                versions = [v for v in pdir.iterdir() if v.is_dir()] if pub and pdir.is_dir() else []
            except OSError:
                continue
            if versions:
                mcp = max(versions, key=_version_key) / ".mcp.json"
                if mcp.is_file():
                    out.append(mcp)
    return out


def _real(prefix: str, sep: str, name: str) -> Path:
    return Path(prefix.replace(sep, "\\") + name) if os.name == "nt" else Path(prefix.replace(sep, "/") + name)


def stale_paths(text: str, is_dir=Path.is_dir) -> list[tuple[str, str, str]]:
    """文字裡提到、但磁碟上已不存在的 Codex App 安裝路徑：[(原文寫法, 分隔符, 版本)]（去重、保留順序）。"""
    out, seen = [], set()
    for m in PATH_RE.finditer(text):
        raw = m.group("prefix") + m.group("name")
        if raw in seen:
            continue
        seen.add(raw)
        if not is_dir(_real(m.group("prefix"), m.group("sep"), m.group("name"))):
            out.append((raw, m.group("sep"), m.group("ver")))
    return out


def _read(f: Path) -> str | None:
    try:
        return f.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def inspect(files: list[Path], is_dir=Path.is_dir) -> tuple[dict[Path, list[tuple[str, str, str]]], int]:
    """回傳（{檔: 過期路徑}, 提到 Codex App 安裝路徑的檔數）。讀不到的檔（被鎖、編碼壞）略過。"""
    stale, mentioned = {}, 0
    for f in files:
        text = _read(f)
        if text is None or not PATH_RE.search(text):
            continue
        mentioned += 1
        found = stale_paths(text, is_dir)
        if found:
            stale[f] = found
    return stale, mentioned


def scan(files: list[Path], is_dir=Path.is_dir) -> dict[Path, list[tuple[str, str, str]]]:
    return inspect(files, is_dir)[0]


def installed_location(run=subprocess.run, timeout: float = 15) -> str | None:
    """目前安裝的 Codex App 完整 InstallLocation（可能不在系統磁碟）；不是 Windows、沒裝、逾時或查不到回 None。"""
    if os.name != "nt" and run is subprocess.run:
        return None
    try:
        r = run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-AppxPackage -Name {PACKAGE} | Sort-Object Version -Descending | Select-Object -First 1).InstallLocation"],
                capture_output=True, text=True, timeout=timeout, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    loc = (r.stdout or "").strip().splitlines()
    loc = loc[0].strip() if loc else ""
    return loc if NAME_RE.search(Path(loc).name or "") else None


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


def _render(loc: str, sep: str) -> str:
    return loc.replace("\\", "/").replace("/", sep)


def heal(files: list[Path], *, is_dir=Path.is_dir, locate=installed_location, before_replace=None) -> dict:
    """把過期安裝路徑換成目前安裝的。回傳 {"stale": {檔: [(原文, 分隔符, 版本)]}, "new": 新路徑或 None,
    "fixed": [檔], "errors": [(檔, 原因)]}。before_replace 只給自測模擬「讀完到換上之間檔案被改」。"""
    stale = scan(files, is_dir)
    result = {"stale": stale, "new": None, "fixed": [], "errors": []}
    if not stale:
        return result
    new = locate()
    if not new or not is_dir(Path(new)):
        result["errors"] = [(f, "找不到目前安裝的 Codex App（Get-AppxPackage 查不到、逾時或資料夾不存在）") for f in stale]
        return result
    result["new"] = new
    for f, olds in stale.items():
        try:
            raw = f.read_bytes()
            text = raw.decode("utf-8")
            for old, sep, _ in olds:
                text = text.replace(old, _render(new, sep))
            data = text.encode("utf-8")
            if data == raw:
                continue
            bak = f.with_name(f"{f.name}{BACKUP_TAG}{olds[0][2]}")
            if not bak.exists():
                _write_atomic(bak, raw)  # 備份要嘛完整、要嘛不存在，不會留半截被當成完整備份
            if before_replace:
                before_replace(f)
            if f.read_bytes() != raw:
                result["errors"].append((f, "檔案剛被其他程式（多半是 Codex App）改過，這次不動，下次開對話再修"))
                continue
            _write_atomic(f, data)
            result["fixed"].append(f)
        except (OSError, UnicodeDecodeError) as e:
            result["errors"].append((f, str(e)))
    return result


def hook_message(home: Path | None = None, environ=None, *, is_dir=Path.is_dir, locate=None) -> str | None:
    """給 SessionStart hook 用：有修就回一句話給 agent；沒事回 None。任何例外交給呼叫端吞掉。"""
    locate = locate or (lambda: installed_location(timeout=HOOK_TIMEOUT))
    res = heal(target_files(codex_dirs(home, environ)), is_dir=is_dir, locate=locate)
    if res["fixed"]:
        olds = sorted({ver for f in res["fixed"] for _, _, ver in res["stale"][f]})
        new_ver = NAME_RE.search(res["new"]).group("ver")
        where = "、".join(str(f) for f in res["fixed"])
        return (f"OmniKit：Codex App 已自動更新到 {new_ver}，但 Codex 設定還指著已移除的舊版 "
                f"{'、'.join(olds)}（node_repl／cua_repl 等 MCP 會啟動失敗）；已改指新版：{where}"
                f"（原檔留 {BACKUP_TAG}<舊版本> 備份）。這段 Codex 對話若已報 MCP failed to start，開新對話即恢復。")
    if res["errors"]:
        where = "、".join(f"{f}（{why}）" for f, why in res["errors"])
        return (f"OmniKit：Codex 設定裡的 Codex App 安裝路徑已失效，這次沒有修好：{where}。"
                f"可開一次 Codex App 讓它重寫設定，或跑 uv run engine/scripts/codex_app_paths.py fix。")
    return None


def selftest() -> int:
    fails = []

    def ok(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    old, new = "OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0", "OpenAI.Codex_26.1123.13983.0_x64__2p2nqsd0c76g0"
    bs = "\\"
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        wa, home = t / "WindowsApps", t / "home"
        (wa / new).mkdir(parents=True)
        new_loc = str(wa / new)
        codex = home / ".codex"
        cache = codex / "plugins" / "cache" / "openai-bundled"
        mcp = cache / "unified-computer-use" / "26.1120.50957" / ".mcp.json"
        mcp.parent.mkdir(parents=True)
        old_mcp = cache / "unified-computer-use" / "26.1117.1" / ".mcp.json"
        old_mcp.parent.mkdir(parents=True)
        off_mcp = cache / "visualize" / "1.0.0" / ".mcp.json"
        off_mcp.parent.mkdir(parents=True)
        wa_s = str(wa)
        wa_j = wa_s.replace(bs, bs * 2)
        toml = (f"notify = [ \"{wa_j}{bs*2}{old}{bs*2}app{bs*2}x.exe\", \"turn-ended\" ]\r\n"
                f"[mcp_servers.node_repl]\r\ncommand = '{wa_s}{bs}{old}{bs}app{bs}node_repl.exe'\r\n"
                f"[mcp_servers.t3]\r\nurl = \"http://127.0.0.1:3773/mcp\"\r\n"
                f"[plugins.\"unified-computer-use@openai-bundled\"]\r\nenabled = true\r\n"
                f"[plugins.\"visualize@openai-bundled\"]\r\nenabled = false\r\n")
        (codex / "config.toml").write_bytes(toml.encode("utf-8"))
        js = '{"mcpServers": {"cua_repl": {"command": "' + wa_j.replace(bs, bs) + bs * 2 + old + bs * 2 + 'node_repl.exe", "note": "中文"}}}'
        for p in (mcp, old_mcp, off_mcp):
            p.write_text(js, encoding="utf-8")
        files = target_files([codex])
        ok("只掃 config.toml 與已啟用 plugin 最新版本的 .mcp.json（停用、舊版本快取不算）",
           files == [codex / "config.toml", mcp])
        st = scan(files)
        ok("舊資料夾不存在：兩個檔都標成過期", list(st) == [codex / "config.toml", mcp])

        calls = []
        res = heal(files, locate=lambda: calls.append(1) or new_loc)
        want_toml = toml.replace(f"{wa_j}{bs*2}{old}", new_loc.replace(bs, bs * 2)).replace(f"{wa_s}{bs}{old}", new_loc)
        ok("修好兩個檔，只換安裝路徑（CRLF、其他段落、中文一字不動；TOML 跳脫與原字串各自保持寫法）",
           res["fixed"] == [codex / "config.toml", mcp]
           and (codex / "config.toml").read_bytes() == want_toml.encode("utf-8")
           and mcp.read_text(encoding="utf-8") == js.replace(wa_j + bs * 2 + old, new_loc.replace(bs, bs * 2)))
        bak = codex / f"config.toml{BACKUP_TAG}26.1120.6357.0"
        ok("留了完整的原檔備份", bak.read_bytes() == toml.encode("utf-8"))
        ok("修完再跑：不再查 Appx、不改檔", heal(files, locate=lambda: calls.append(1) or new_loc)["fixed"] == []
           and len(calls) == 1)

        # 審查 #1：別處（非安裝位置）有同名資料夾且路徑有效，不得被改
        portable = t / "portable" / old / "independent.exe"
        portable.parent.mkdir(parents=True)
        portable.touch()
        cfg2 = t / "scope" / "config.toml"
        cfg2.parent.mkdir()
        cfg2.write_text(f"[a]\ncommand = '{wa_s}{bs}{old}{bs}x.exe'\n[b]\ncommand = '{portable}'\n", encoding="utf-8")
        heal([cfg2], locate=lambda: new_loc)
        doc2 = tomllib.loads(cfg2.read_text(encoding="utf-8"))
        ok("審查 #1：只改過期的那條，別處同名資料夾的有效路徑不動",
           doc2["b"]["command"] == str(portable) and new in doc2["a"]["command"])

        # 審查 #5：安裝在其他磁碟區（Appx 回報的 InstallLocation 不在預設 WindowsApps）
        other = t / "D" / "WindowsApps" / new
        other.mkdir(parents=True)
        cfg5 = t / "vol" / "config.toml"
        cfg5.parent.mkdir()
        cfg5.write_text(f"[a]\ncommand = '{other}{bs}x.exe'\n[b]\ncommand = '{wa_s}{bs}{old}{bs}x.exe'\n", encoding="utf-8")
        ok("審查 #5：其他磁碟區上存在的安裝路徑不判過期", [o for o, _, _ in scan([cfg5])[cfg5]] == [f"{wa_s}{bs}{old}"])
        heal([cfg5], locate=lambda: str(other))
        doc5 = tomllib.loads(cfg5.read_text(encoding="utf-8"))
        ok("審查 #5：改指 Appx 回報的完整 InstallLocation", doc5["b"]["command"] == f"{other}{bs}x.exe")

        # 以 ; 分隔的路徑清單（NODE_REPL_TRUSTED_CODE_PATHS）：前一段不得被併進安裝路徑
        cfg_l = t / "list" / "config.toml"
        cfg_l.parent.mkdir()
        cfg_l.write_text(f"P = '{codex};{new_loc}{bs}node_modules;{wa_s}{bs}{old}{bs}node_modules'\n", encoding="utf-8")
        ok("; 分隔的路徑清單：有效的那段不判過期，只抓過期的那段",
           [o for o, _, _ in scan([cfg_l])[cfg_l]] == [f"{wa_s}{bs}{old}"])
        heal([cfg_l], locate=lambda: new_loc)
        ok("; 分隔的路徑清單：修完各段都有效",
           tomllib.loads(cfg_l.read_text(encoding="utf-8"))["P"] == f"{codex};{new_loc}{bs}node_modules;{new_loc}{bs}node_modules")

        # 審查 #2：讀完到換上之間 Codex App 存了新設定，不得蓋掉
        cfg_r = t / "race" / "config.toml"
        cfg_r.parent.mkdir()
        cfg_r.write_text(f"command = '{wa_s}{bs}{old}{bs}x.exe'\n", encoding="utf-8")

        def app_saves(p):
            p.write_text(f"model = \"app-new\"\ncommand = '{wa_s}{bs}{old}{bs}x.exe'\n", encoding="utf-8")
        res_r = heal([cfg_r], locate=lambda: new_loc, before_replace=app_saves)
        ok("審查 #2：檔案在修復途中被改過就放棄，保留 App 剛存的內容",
           res_r["fixed"] == [] and res_r["errors"] and "app-new" in cfg_r.read_text(encoding="utf-8"))

        # 審查 #3：備份走暫存檔再換名，寫到一半失敗不會留下半截備份
        cfg_b = t / "bak" / "config.toml"
        cfg_b.parent.mkdir()
        cfg_b.write_text(f"command = '{wa_s}{bs}{old}{bs}x.exe'\n", encoding="utf-8")
        real_wb = Path.write_bytes

        def flaky(self, data):
            if self.name.startswith(f"config.toml{BACKUP_TAG}"):
                real_wb(self, data[:8])
                raise OSError(28, "No space left on device")
            return real_wb(self, data)
        Path.write_bytes = flaky
        try:
            res_b = heal([cfg_b], locate=lambda: new_loc)
        finally:
            Path.write_bytes = real_wb
        bak_b = cfg_b.with_name(f"config.toml{BACKUP_TAG}26.1120.6357.0")
        ok("審查 #3：備份寫入失敗：不留半截備份、原檔不動、回報錯誤",
           not bak_b.exists() and res_b["fixed"] == [] and res_b["errors"] and old in cfg_b.read_text(encoding="utf-8"))
        res_b2 = heal([cfg_b], locate=lambda: new_loc)
        ok("審查 #3：重試時備份完整", res_b2["fixed"] == [cfg_b] and old in bak_b.read_text(encoding="utf-8"))

        # 查不到目前安裝、或回報的資料夾不存在：不動檔
        cfg_n = t / "none" / "config.toml"
        cfg_n.parent.mkdir()
        cfg_n.write_text(f"command = '{wa_s}{bs}{old}{bs}x.exe'\n", encoding="utf-8")
        before = cfg_n.read_bytes()
        r1 = heal([cfg_n], locate=lambda: None)
        r2 = heal([cfg_n], locate=lambda: str(wa / "OpenAI.Codex_27.1.1.0_x64__2p2nqsd0c76g0"))
        ok("查不到目前安裝或資料夾不存在：不改檔、回報錯誤",
           r1["errors"] and r2["errors"] and cfg_n.read_bytes() == before)

        # 審查 #4：Appx 查詢逾時要遵守呼叫端給的秒數
        seen = {}

        def fake_run(cmd, **kw):
            seen["timeout"] = kw.get("timeout")
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        ok("審查 #4：Appx 查詢逾時回 None 並使用指定秒數",
           installed_location(run=fake_run, timeout=HOOK_TIMEOUT) is None and seen["timeout"] == HOOK_TIMEOUT)
        ok("Appx 回報的路徑取完整 InstallLocation",
           installed_location(run=lambda c, **k: subprocess.CompletedProcess(c, 0, f"{new_loc}\r\n", "")) == new_loc)

        # hook_message：經 homes.discover 掃到 ~/.codex
        (codex / "config.toml").write_bytes(toml.encode("utf-8"))
        msg = hook_message(home, {}, locate=lambda: new_loc)
        ok("hook_message：修好後回報新舊版本與檔案", msg is not None and "26.1123.13983.0" in msg
           and "26.1120.6357.0" in msg and str(codex / "config.toml") in msg)
        ok("hook_message：沒事回 None", hook_message(home, {}, locate=lambda: new_loc) is None)
        ok("沒有 Codex 設定目錄：回 None", hook_message(t / "empty", {}, locate=lambda: new_loc) is None)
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
    files = target_files(codex_dirs())
    if cmd == "check":
        st = scan(files)
        if not st:
            print(f"OK：掃了 {len(files)} 個 Codex 設定檔，Codex App 安裝路徑都有效")
            return 0
        for f, olds in st.items():
            print(f"過期：{f} → {'、'.join(o for o, _, _ in olds)}")
        print("修復：uv run engine/scripts/codex_app_paths.py fix")
        return 1
    res = heal(files)
    for f in res["fixed"]:
        print(f"已修：{f}（→ {res['new']}）")
    for f, why in res["errors"]:
        print(f"失敗：{f}（{why}）")
    if not res["stale"]:
        print(f"OK：掃了 {len(files)} 個 Codex 設定檔，沒有需要修的")
    return 1 if res["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
