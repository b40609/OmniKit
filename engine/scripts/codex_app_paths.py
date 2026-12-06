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

import functools
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

PACKAGE = "OpenAI.Codex"
NAME_PAT = r"OpenAI\.Codex_(?P<ver>\d+(?:\.\d+){1,3})_(?:x64|arm64|x86|neutral)__[0-9a-z]{13}"
# 完整安裝路徑：（磁碟代號）、同一種分隔符串起的各層、最後一層是套件資料夾名，後面緊接分隔符、引號、; 清單分隔或行尾。
# 不含磁碟代號的 POSIX 絕對路徑也認，讓 Linux CI 的自測（暫存目錄在 /tmp）走同一套邏輯。
# 空白不算結尾（「OpenAI.Codex_… Portable」這類資料夾不是安裝路徑）；另見 _is_stale 的整段路徑存在檢查。
PATH_RE = re.compile(r"(?P<prefix>(?:[A-Za-z]:)?(?P<sep>\\\\|\\|/)(?:[^\\/\"';\r\n]+(?P=sep))*?)(?P<name>" + NAME_PAT
                     + r")(?=[\\/\"';\r\n]|$)", re.IGNORECASE)
TOKEN_END_RE = re.compile(r"[\"';\r\n]")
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


# 照 Codex 的 active_plugin_version（codex-rs/core-plugin-common/src/installed.rs）：合法的版本資料夾名中，
# 有 "local" 就用 local，否則取最大者；兩邊都是 semver 時照 semver 比，否則照字串比。
DEFAULT_PLUGIN_VERSION = "local"
VERSION_SEGMENT_RE = re.compile(r"[A-Za-z0-9_.+-]+")
SEMVER_RE = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?")


def _cmp(a, b) -> int:
    return (a > b) - (a < b)


def _ident_key(x: str):
    """Rust semver 的 prerelease／build 識別字排序：純數字照數值（同值時字串較長＝前導零多的較大）、
    純數字小於非純數字、其他照 ASCII。"""
    return (0, int(x), len(x), "") if x.isdigit() else (1, 0, 0, x)


def _dotted(s: str):
    return tuple(_ident_key(x) for x in s.split("."))  # tuple 比較：前綴相同時較短的較小


def _semver(v: str):
    m = SEMVER_RE.fullmatch(v)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))), m.group(4) or "", m.group(5) or ""


def compare_plugin_versions(left: str, right: str) -> int:
    """照 Rust semver::Version 的 Ord：major.minor.patch → prerelease（沒有的較大）→ build metadata（沒有的較小）。
    任一邊不是 semver 就照字串比（同 Codex 的 compare_plugin_versions）。"""
    a, b = _semver(left), _semver(right)
    if a is None or b is None:
        return _cmp(left, right)
    if a[0] != b[0]:
        return _cmp(a[0], b[0])
    if a[1] != b[1]:
        if not a[1] or not b[1]:
            return 1 if not a[1] else -1
        return _cmp(_dotted(a[1]), _dotted(b[1]))
    if a[2] != b[2]:
        if not a[2] or not b[2]:
            return -1 if not a[2] else 1
        return _cmp(_dotted(a[2]), _dotted(b[2]))
    return 0


def _plain_dir(e: os.DirEntry) -> bool:
    """Codex 用 entry.file_type().is_dir()（不跟隨連結）：symlink、junction 等 reparse point 都不算版本目錄。"""
    try:
        if not e.is_dir(follow_symlinks=False) or e.is_symlink():
            return False
        attrs = getattr(e.stat(follow_symlinks=False), "st_file_attributes", 0)
        return not attrs & 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return False


def active_plugin_version(base: Path) -> str | None:
    try:
        with os.scandir(base) as it:
            names = [e.name for e in it if _plain_dir(e)]
    except OSError:
        return None
    names = [n for n in names if n not in (".", "..") and VERSION_SEGMENT_RE.fullmatch(n)]
    if not names:
        return None
    if DEFAULT_PLUGIN_VERSION in names:
        return DEFAULT_PLUGIN_VERSION
    return max(names, key=functools.cmp_to_key(compare_plugin_versions))


def enabled_plugins(cfg: Path) -> set[str]:
    """config.toml 裡啟用中的 plugin（"<plugin>@<發行者>"）。Codex 對具名 plugin 的 enabled 預設為 true，
    所以只有明寫 enabled = false 的才算停用。讀不到或格式壞掉就當沒有。"""
    try:
        doc = tomllib.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    plugins = doc.get("plugins") if isinstance(doc, dict) else None
    if not isinstance(plugins, dict):
        return set()
    return {k for k, v in plugins.items() if isinstance(v, dict) and v.get("enabled", True) is not False}


def target_files(dirs: list[Path]) -> list[Path]:
    """Codex App 會寫入安裝路徑、且 Codex 啟動時真的會讀的設定檔：config.toml，
    以及已啟用 plugin 目前生效版本（active_plugin_version）快取的 .mcp.json（停用的 plugin、非生效版本不算）。
    同一個實體檔（T3 shadow home 以 symlink 指回共用設定）只列一次。"""
    out = []
    for d in dirs:
        cfg = d / "config.toml"
        if not cfg.is_file():
            continue
        out.append(cfg)
        cache = d / "plugins" / "cache"
        for key in sorted(enabled_plugins(cfg)):
            name, _, pub = key.partition("@")
            if not pub:
                continue
            ver = active_plugin_version(cache / pub / name)
            mcp = cache / pub / name / ver / ".mcp.json" if ver else None
            if mcp and mcp.is_file():
                out.append(mcp)
    seen, uniq = set(), []
    for f in out:
        try:
            key = os.path.normcase(str(f.resolve()))
        except OSError:
            key = os.path.normcase(str(f))
        if key not in seen:
            seen.add(key)
            uniq.append(f)
    return uniq


def _real(prefix: str, sep: str, name: str) -> Path:
    return Path(prefix.replace(sep, "\\") + name) if os.name == "nt" else Path(prefix.replace(sep, "/") + name)


def _is_stale(m: re.Match, is_dir=Path.is_dir) -> bool:
    """這一處比對是不是過期的安裝路徑：安裝資料夾不存在，而且從這裡到字串／清單項目結尾的整段路徑也不存在
    （整段路徑存在＝它其實是別的有效路徑，例如資料夾名剛好以套件名開頭，絕不能改）。"""
    if is_dir(_real(m.group("prefix"), m.group("sep"), m.group("name"))):
        return False
    rest = m.string[m.end():]
    end = TOKEN_END_RE.search(rest)
    tail = rest[:end.start()] if end else rest
    if tail.strip(m.group("sep")):
        native = "\\" if os.name == "nt" else "/"
        full = (m.group("prefix") + m.group("name") + tail).replace(m.group("sep"), native)
        if os.path.lexists(full):
            return False
    return True


def stale_paths(text: str, is_dir=Path.is_dir) -> list[tuple[str, str, str]]:
    """文字裡提到、但磁碟上已不存在的 Codex App 安裝路徑：[(原文寫法, 分隔符, 版本)]（去重、保留順序）。"""
    out, seen = [], set()
    for m in PATH_RE.finditer(text):
        raw = m.group("prefix") + m.group("name")
        if raw not in seen and _is_stale(m, is_dir):
            seen.add(raw)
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


def _tmp_for(path: Path) -> Path:
    return path.with_name(f"{path.name}.codexapp-{os.getpid()}.tmp")


def _drop(tmp: Path) -> None:
    try:
        tmp.unlink()
    except OSError:
        pass


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = _tmp_for(path)
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            _drop(tmp)


def _render(loc: str, sep: str) -> str:
    return loc.replace("\\", "/").replace("/", sep)


def rewrite(text: str, new: str, is_dir=Path.is_dir) -> str:
    """只改「比對到、且資料夾已不存在」的那幾段完整安裝路徑，其他位元組（含別處同名但有效的路徑）一律不動。"""
    def sub(m):
        return _render(new, m.group("sep")) if _is_stale(m, is_dir) else m.group(0)
    return PATH_RE.sub(sub, text)


def heal(files: list[Path], *, is_dir=Path.is_dir, locate=installed_location, before_replace=None) -> dict:
    """把過期安裝路徑換成目前安裝的。回傳 {"stale": {檔: [(原文, 分隔符, 版本)]}, "new": 新路徑或 None,
    "fixed": [檔], "errors": [(檔, 原因)]}。before_replace 只給自測模擬「讀完到換上之間檔案被改」。

    寫入順序：備份（暫存檔再換名）→ 新內容寫進暫存檔 → 重讀原檔、與一開始讀到的不同就放棄 → os.replace。
    重讀與 os.replace 之間仍有極短的空窗：兩個沒有共用鎖的寫入者在任何檔案系統上都無法完全排除，
    這裡把空窗壓到只剩一次 replace；萬一撞上，備份檔仍保有修復前的內容。
    設定檔是 symlink（T3 shadow home 指回共用設定）時改它指向的實體檔，不把連結換成實體檔。"""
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
        tmp = None
        try:
            real = f.resolve() if f.is_symlink() else f
            raw = real.read_bytes()
            data = rewrite(raw.decode("utf-8"), new, is_dir).encode("utf-8")
            if data == raw:
                continue
            bak = real.with_name(f"{real.name}{BACKUP_TAG}{olds[0][2]}")
            if not bak.exists():
                _write_atomic(bak, raw)  # 備份要嘛完整、要嘛不存在，不會留半截被當成完整備份
            tmp = _tmp_for(real)
            tmp.write_bytes(data)
            if before_replace:
                before_replace(real)
            if real.read_bytes() != raw:
                result["errors"].append((f, "檔案剛被其他程式（多半是 Codex App）改過，這次不動，下次開對話再修"))
                continue
            os.replace(tmp, real)
            tmp = None
            result["fixed"].append(f)
        except (OSError, UnicodeDecodeError) as e:
            result["errors"].append((f, str(e)))
        finally:
            if tmp is not None and tmp.exists():
                _drop(tmp)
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
    """跨平台：測試路徑一律用原生寫法（Windows 是 C:\\...、Linux CI 是 /tmp/...），TOML／JSON 跳脫另外組。"""
    fails = []

    def ok(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    def esc(s):  # TOML 基本字串／JSON 的反斜線跳脫（Linux 路徑沒有反斜線，原樣）
        return s.replace("\\", "\\\\")

    old, new = "OpenAI.Codex_26.1120.6357.0_x64__2p2nqsd0c76g0", "OpenAI.Codex_26.1123.13983.0_x64__2p2nqsd0c76g0"
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        wa, home = t / "WindowsApps", t / "home"
        (wa / new).mkdir(parents=True)
        new_loc, old_loc = str(wa / new), str(wa / old)
        old_exe, new_exe = str(wa / old / "app" / "node_repl.exe"), str(wa / new / "app" / "node_repl.exe")
        codex = home / ".codex"
        cache = codex / "plugins" / "cache" / "openai-bundled"
        mcp = cache / "unified-computer-use" / "26.1120.50957" / ".mcp.json"
        older = cache / "unified-computer-use" / "26.1117.31558" / ".mcp.json"
        off_mcp = cache / "visualize" / "1.0.0" / ".mcp.json"
        for p in (mcp, older, off_mcp):
            p.parent.mkdir(parents=True)
        toml = (f"notify = [ \"{esc(old_exe)}\", \"turn-ended\" ]\r\n"
                f"[mcp_servers.node_repl]\r\ncommand = '{old_exe}'\r\n"
                f"[mcp_servers.node_repl.env]\r\nP = '{codex};{old_loc}{os.sep}node_modules'\r\n"
                f"[mcp_servers.t3]\r\nurl = \"http://127.0.0.1:3773/mcp\"\r\n"
                f"[plugins.\"unified-computer-use@openai-bundled\"]\r\nenabled = true\r\n"
                f"[plugins.\"visualize@openai-bundled\"]\r\nenabled = false\r\n")
        (codex / "config.toml").write_bytes(toml.encode("utf-8"))
        js = json.dumps({"mcpServers": {"cua_repl": {"command": old_exe, "note": "中文"}}}, ensure_ascii=False)
        for p in (mcp, older, off_mcp):
            p.write_text(js, encoding="utf-8")
        files = target_files([codex])
        ok("只掃 config.toml 與已啟用 plugin 生效版本的 .mcp.json（停用、非生效版本不算）",
           files == [codex / "config.toml", mcp])
        ok("舊資料夾不存在：兩個檔都標成過期", list(scan(files)) == [codex / "config.toml", mcp])

        calls = []
        res = heal(files, locate=lambda: calls.append(1) or new_loc)
        doc = tomllib.loads((codex / "config.toml").read_text(encoding="utf-8"))
        want_toml = toml.replace(esc(old_exe), esc(new_exe)).replace(old_loc, new_loc)
        ok("修好兩個檔，只換安裝路徑（CRLF、其他段落、中文一字不動；跳脫與原字串各自保持寫法）",
           res["fixed"] == [codex / "config.toml", mcp]
           and (codex / "config.toml").read_bytes() == want_toml.encode("utf-8")
           and doc["notify"][0] == new_exe and doc["mcp_servers"]["node_repl"]["command"] == new_exe
           and doc["mcp_servers"]["node_repl"]["env"]["P"] == f"{codex};{new_loc}{os.sep}node_modules"
           and json.loads(mcp.read_text(encoding="utf-8"))["mcpServers"]["cua_repl"] == {"command": new_exe, "note": "中文"})
        bak = codex / f"config.toml{BACKUP_TAG}26.1120.6357.0"
        ok("留了完整的原檔備份", bak.read_bytes() == toml.encode("utf-8"))
        ok("修完再跑：不再查 Appx、不改檔", heal(files, locate=lambda: calls.append(1) or new_loc)["fixed"] == []
           and len(calls) == 1)

        # 生效版本照 Codex 的 active_plugin_version：有 local 用 local；否則 semver 最大；非 semver 照字串比
        pv = t / "pv"
        for v in ("26.1117.31558", "26.1120.50957", "26.999.1"):
            (pv / "a" / v).mkdir(parents=True)
        (pv / "b" / "26.1120.50957").mkdir(parents=True)
        (pv / "b" / "local").mkdir()
        (pv / "c" / "1.0.0-beta").mkdir(parents=True)
        (pv / "c" / "1.0.0").mkdir()
        ok("生效版本：semver 最大、有 local 優先、正式版大於 prerelease",
           active_plugin_version(pv / "a") == "26.1120.50957" and active_plugin_version(pv / "b") == "local"
           and active_plugin_version(pv / "c") == "1.0.0" and active_plugin_version(pv / "none") is None)
        # 第 3 輪 #2：build metadata 照 Rust semver（數字照數值、數字 < 非數字、前綴短者小、沒有 build 最小）
        chain = ["1.0.0", "1.0.0+demo", "1.0.0+demo.85", "1.0.0+demo.90", "1.0.0+demo.090", "1.0.0+demo.200",
                 "1.0.0+demo.1a0", "1.0.0+demo.a", "1.0.0+memo"]
        ok("build metadata 排序與 Rust semver 文件的範例一致",
           all(compare_plugin_versions(a, b) < 0 for a, b in itertools.pairwise(chain))
           and compare_plugin_versions("1.2.3+10", "1.2.3+2") > 0)
        for v in ("1.2.3+2", "1.2.3+10"):
            (pv / "d" / v).mkdir(parents=True)
        ok("build metadata：選 1.2.3+10", active_plugin_version(pv / "d") == "1.2.3+10")
        # 第 3 輪 #2：版本目錄是 symlink（例如指向別處的 local）不算，Codex 用不跟隨連結的 file_type
        (pv / "e" / "2.0.0").mkdir(parents=True)
        try:
            os.symlink(pv / "e" / "2.0.0", pv / "e" / "local", target_is_directory=True)
            ok("symlink 的 local 版本目錄不算，選實體的 2.0.0", active_plugin_version(pv / "e") == "2.0.0")
        except OSError:
            ok("（此環境不能建 symlink）實體版本目錄照常選到", active_plugin_version(pv / "e") == "2.0.0")
        # 第 3 輪 #3：[plugins."x@y"] 沒寫 enabled 時 Codex 預設啟用
        cfg_p = t / "pd" / "config.toml"
        cfg_p.parent.mkdir()
        cfg_p.write_text('[plugins."a@p"]\n[plugins."b@p"]\nenabled = false\n[plugins."c@p"]\nenabled = true\n',
                         encoding="utf-8")
        ok("沒寫 enabled 的 plugin 視為啟用、明寫 false 的不算", enabled_plugins(cfg_p) == {"a@p", "c@p"})

        # 第 1 輪 #1／第 2 輪 #2：別處同名（或名稱只是前綴）的有效路徑一律不動
        for d in ("portable", f"x{os.sep}{old}-portable", f"y{os.sep}{old}_portable", f"z{os.sep}{old} Portable",
                  f"w{os.sep}{old};x"):
            (t / d).mkdir(parents=True, exist_ok=True)
            (t / d / "independent.exe").touch()
        keep = [str(t / "portable" / "independent.exe"), str(t / "x" / f"{old}-portable" / "independent.exe"),
                str(t / "y" / f"{old}_portable" / "independent.exe"), str(t / "z" / f"{old} Portable" / "independent.exe")]
        (t / "portable" / old).mkdir()
        keep.append(str(t / "portable" / old))
        cfg2 = t / "scope" / "config.toml"
        cfg2.parent.mkdir()
        cfg2.write_text(f"a = '{old_exe}'\n" + "".join(f"k{i} = '{p}'\n" for i, p in enumerate(keep)), encoding="utf-8")
        r2 = heal([cfg2], locate=lambda: new_loc)
        doc2 = tomllib.loads(cfg2.read_text(encoding="utf-8"))
        ok("別處同名、名稱前綴相同（-portable、_portable、空白 Portable）的有效路徑不動，只改過期那條",
           r2["fixed"] == [cfg2] and doc2["a"] == new_exe and [doc2[f"k{i}"] for i in range(len(keep))] == keep)

        # 第 1 輪 #5：安裝在其他磁碟區（Appx 回報的 InstallLocation 不在預設 WindowsApps）
        other = t / "D" / "WindowsApps" / new
        other.mkdir(parents=True)
        cfg5 = t / "vol" / "config.toml"
        cfg5.parent.mkdir()
        cfg5.write_text(f"a = '{other}{os.sep}x.exe'\nb = '{old_loc}{os.sep}x.exe'\n", encoding="utf-8")
        ok("其他磁碟區上存在的安裝路徑不判過期", [o for o, _, _ in scan([cfg5])[cfg5]] == [old_loc])
        heal([cfg5], locate=lambda: str(other))
        ok("改指 Appx 回報的完整 InstallLocation", tomllib.loads(cfg5.read_text(encoding="utf-8"))["b"] == f"{other}{os.sep}x.exe")

        # 第 2 輪 #3：新內容寫進暫存檔之後、換上之前 Codex App 存了新設定：不得蓋掉，也不留暫存檔
        cfg_r = t / "race" / "config.toml"
        cfg_r.parent.mkdir()
        cfg_r.write_text(f"model = \"initial\"\na = '{old_exe}'\n", encoding="utf-8")

        def app_saves(p):
            assert any(x.name.endswith(".tmp") for x in p.parent.iterdir())  # 暫存檔已寫好
            p.write_text(f"model = \"app-new\"\na = '{old_exe}'\n", encoding="utf-8")
        res_r = heal([cfg_r], locate=lambda: new_loc, before_replace=app_saves)
        ok("修復途中被改過就放棄，保留 App 剛存的內容、不留暫存檔",
           res_r["fixed"] == [] and res_r["errors"] and "app-new" in cfg_r.read_text(encoding="utf-8")
           and not [x for x in cfg_r.parent.iterdir() if x.name.endswith(".tmp")])

        # 第 1 輪 #3：備份走暫存檔再換名，寫到一半失敗不留半截備份
        cfg_b = t / "bak" / "config.toml"
        cfg_b.parent.mkdir()
        cfg_b.write_text(f"a = '{old_exe}'\n", encoding="utf-8")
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
        ok("備份寫入失敗：不留半截備份、原檔不動、回報錯誤",
           not bak_b.exists() and res_b["fixed"] == [] and res_b["errors"] and old in cfg_b.read_text(encoding="utf-8"))
        ok("重試時備份完整", heal([cfg_b], locate=lambda: new_loc)["fixed"] == [cfg_b] and old in bak_b.read_text(encoding="utf-8"))

        # 第 2 輪 #5：T3 shadow home 的 config.toml 是指回共用設定的 symlink：改實體檔、連結保持連結、備份不進 shadow
        shared, shadow = t / "shared", t / "shadow"
        shared.mkdir()
        shadow.mkdir()
        (shared / "config.toml").write_text(f"a = '{old_exe}'\n", encoding="utf-8")
        try:
            os.symlink(shared / "config.toml", shadow / "config.toml")
            linked = True
        except OSError:
            linked = False  # 不能建 symlink 的環境（未開開發人員模式的 Windows）：下面改測 resolve 後的結果
        if linked:
            res_s = heal([shadow / "config.toml"], locate=lambda: new_loc)
            ok("symlink 設定檔：改到實體檔、連結仍是連結、shadow 不多出備份",
               res_s["fixed"] == [shadow / "config.toml"] and (shadow / "config.toml").is_symlink()
               and new_exe in (shared / "config.toml").read_text(encoding="utf-8")
               and sorted(x.name for x in shadow.iterdir()) == ["config.toml"]
               and (shared / f"config.toml{BACKUP_TAG}26.1120.6357.0").is_file())
            ok("同一實體檔經不同路徑只列一次",
               len(target_files([shared, shadow])) == 1)
        else:
            ok("（此環境不能建 symlink）實體檔照常修復", heal([shared / "config.toml"], locate=lambda: new_loc)["fixed"])

        # 查不到目前安裝、或回報的資料夾不存在：不動檔
        cfg_n = t / "none" / "config.toml"
        cfg_n.parent.mkdir()
        cfg_n.write_text(f"a = '{old_exe}'\n", encoding="utf-8")
        before = cfg_n.read_bytes()
        r1 = heal([cfg_n], locate=lambda: None)
        r2 = heal([cfg_n], locate=lambda: str(wa / "OpenAI.Codex_27.1.1.0_x64__2p2nqsd0c76g0"))
        ok("查不到目前安裝或資料夾不存在：不改檔、回報錯誤",
           r1["errors"] and r2["errors"] and cfg_n.read_bytes() == before)

        # 第 1 輪 #4：Appx 查詢逾時要遵守呼叫端給的秒數
        seen = {}

        def fake_run(cmd, **kw):
            seen["timeout"] = kw.get("timeout")
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        ok("Appx 查詢逾時回 None 並使用指定秒數",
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
