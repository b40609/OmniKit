# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""自動盤點（Q25–Q27，狀態：實驗中，預設不啟用、不進 README、還沒接進安裝流程與開場 hook）。

裝完 OmniKit 後在本機統計這台的 agent 環境與使用習慣，產出一份統計 JSON；agent 之後只讀這份統計，不讀對話原文。
建議報告由 autoscan_report.py 用固定規則產生（不呼叫模型）。報告只是建議：這支程式不套用任何設定。

三個子指令：
  uv run engine/scripts/autoscan.py scan [--out <json>] [--report <md>] [--no-history] [--days 60]
        [--t3-tasks <json>] [--no-exec]
      完整掃描。開始前在 stderr 印一行告知（只在本機統計、不上傳、不讀金鑰檔；--no-history 可關掉歷史掃描）。
      --out 預設 ~/.omnikit/autoscan/scan.json；--report 另外寫一頁建議配置（Markdown）。
      --t3-tasks：T3 的排程任務只存在 statev2.sqlite，該庫有 auth_sessions 與 webhook_secret 欄位，依規不開；
      有需要時由 agent 用 T3 MCP 的 list_scheduled_tasks 匯出成 JSON 再餵進來（沒給就標「未知」）。
      --no-exec：不跑任何外部指令（git／uv／node／python 的 --version 也不跑）。
  uv run engine/scripts/autoscan.py check [--against <json>] [--verbose]
      快速比對（開場用）：只重算「帳號實例與啟用狀態、預設模型、可用模型名字」的指紋跟上次掃描比。
      相同（或還沒掃過）不輸出任何東西；不同印一行說是哪一類變了，請使用者跑 scan。不呼叫模型、不連網、不跑外部指令。
  uv run engine/scripts/autoscan.py report --scan <json> [--out <md>]
      把統計轉成一頁建議配置。
  uv run engine/scripts/autoscan.py --selftest

安全與隱私（硬性）：
- 不開任何存放登入憑證或金鑰的檔案（autoscan_history.is_sensitive：credentials、auth、token、oauth、.env、
  secrets 資料夾、~/.claude.json、google_accounts.json、T3 的 statev2.sqlite…）；只能從憑證檔得知的事標「未知」。
- 輸出只有計數與名稱；寫出前每個字串（含字典的鍵）都過 privacy_rules.redactor()：金鑰樣式、信箱、路徑裡的使用者名稱、
  公開規則與私有清單命中的片段換成 <已遮蔽>，另外遮目前登入的使用者名稱。
- 對輸出檔以外的地方零寫入（含不寫 __pycache__）；只在需要時建立輸出檔的上層資料夾。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import tomllib
from datetime import UTC, datetime
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import autoscan_history as hist
import autoscan_report
import cachescan
import homes
import privacy_rules

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "data" / "rules" / "dispatch-policy.md"
SCHEMA = "omnikit-autoscan/1"
STATUS = "實驗中"
NOTICE = ("OmniKit 自動盤點：只在本機統計（不上傳、不呼叫模型、不連網），不開金鑰與登入憑證檔，只輸出計數與名稱；"
          "加 --no-history 可不掃對話紀錄。")
RESIDENT_TARGET = 5000
PRIMARY_DRIVERS = {"claudeAgent": "claude-code", "codex": "codex", "antigravity": "antigravity"}
IMPLICIT_T3_INSTANCES = frozenset(PRIMARY_DRIVERS)  # T3 內建、沒寫進 providerInstances 也存在的預設實例
SELECTION_KEYS = {"defaultModelSelection": "T3 預設模型", "fallbackModelSelection": "T3 備援模型",
                  "textGenerationModelSelection": "T3 文字生成模型"}
SAFE_VERSION_CMDS = {"git": ("--version",), "uv": ("--version",), "node": ("--version",),
                     "python": ("--version",), "python3": ("--version",)}
SHELLS = ("bash", "pwsh", "powershell", "cmd", "zsh", "fish")
RUNTIMES = ("git", "uv", "python", "python3", "node", "npm", "bun", "deno", "go", "cargo", "dotnet", "java",
            "docker", "gh")
LEVEL_SUFFIX = re.compile(r"-(?:minimal|low|medium|high|xhigh|max|ultra)$")
VERSION_RE = re.compile(r"\d+(?:\.\d+)+")
VIRTUAL_GPU_RE = re.compile(r"(?i)basic (?:display|render)|virtual|remote|mirror|indirect display|parsec")
GENERIC_USERS = frozenset({"user", "admin", "administrator", "owner", "pc", "default", "root", "runner", "home"})
UNVERIFIED = [
    "三家對話紀錄的檔案格式不是官方公開文件，依 2026-12-08 這台實機檔案寫成；格式改了會少算，不會報錯。",
    ("Claude Code 純 CLI 的可用模型清單：讀 <設定目錄>/cache/model-catalog/ 最新的 *-cc.json（本機觀察到的內部快取；"
     "官方設定文件只有 availableModels 白名單，預設不設＝全部可用，沒有公開的本機清單）。"),
    ("Codex 純 CLI 的可用模型清單：讀 <CODEX_HOME>/models_cache.json。檔名與 300 秒 TTL 已對官方原始碼 "
     "openai/codex 的 codex-rs/models-manager 核對，是 Codex 上次開啟時抓的清單；欄位格式沒有公開文件。"),
    ("Antigravity 純 CLI 的預設模型與可用模型清單：本機沒找到非憑證的來源；agy models 會先連網抓清單，"
     "開場比對不連網所以不用，標待驗證、不納入指紋。"),
    ("T3 排程任務綁哪個實例：只存在 statev2.sqlite（含 auth_sessions、webhook_secret），依規不開；"
     "T3 MCP list_scheduled_tasks 的回應目前不含模型欄位。"),
]


# ---------- 讀檔（全部經過 hist.guarded_open） ----------

def read_text(path, max_bytes=4 * 1024 * 1024):
    p = Path(path)
    try:
        if not p.is_file() or p.stat().st_size > max_bytes:
            return None
        with hist.guarded_open(p, "rb") as f:
            return f.read().decode("utf-8-sig", errors="replace")
    except OSError:
        return None


def read_json(path):
    t = read_text(path)
    if t is None:
        return None
    try:
        return json.loads(t)
    except ValueError:
        return None


def read_toml(path):
    t = read_text(path)
    if t is None:
        return None
    try:
        return tomllib.loads(t)
    except (tomllib.TOMLDecodeError, ValueError):
        return None


def safe_cache_models(path, kind):
    """經 cachescan 白名單讀模型快取（不解碼 auth 等其他鍵）；憑證檔一律不開。"""
    p = Path(path)
    if hist.is_sensitive(p) or not p.is_file():
        return None
    try:
        proj = (cachescan.project_t3_cache_models(p) if kind == "t3" else cachescan.project_codex_models_cache(p))
    except (OSError, UnicodeDecodeError, cachescan.CacheFormatError):
        return None
    return [m["id"] for m in (proj or {}).get("models") or [] if isinstance(m.get("id"), str)]


def which(name, environ):
    return shutil.which(name, path=environ.get("PATH", "")) if environ.get("PATH") else None


def norm_model(mid) -> str:
    s = str(mid or "").strip().lower()
    s = re.sub(r"\[[^\]]*\]$", "", s)
    return LEVEL_SUFFIX.sub("", s)


def sha(items) -> str:
    return hashlib.sha256("\n".join(sorted(items)).encode("utf-8")).hexdigest()[:16]


# ---------- 設定目錄 ----------

def config_dirs(home: Path, environ: dict):
    """三家 CLI 的設定目錄（預設＋homes.discover 的明確清單），只回存在的。Antigravity 回 (資料夾, 是否 T3 實例)。"""
    try:
        found = homes.discover(home, environ)
    except OSError:
        found = []
    out = {"claude-code": [], "codex": [], "antigravity": []}
    for agent, d in (("claude-code", home / ".claude"), ("codex", home / ".codex")):
        if d.is_dir():
            out[agent].append(d)
    if (home / ".gemini").is_dir():
        out["antigravity"].append((home / ".gemini", False))
    for f in found:
        if f.agent in ("claude-code", "codex") and Path(f.path).is_dir():
            if all(os.path.normcase(str(Path(f.path))) != os.path.normcase(str(x)) for x in out[f.agent]):
                out[f.agent].append(Path(f.path))
        elif f.agent == "antigravity" and Path(f.path).is_dir():
            out["antigravity"].append((Path(f.path), True))
    return out


def t3_paths(home: Path, environ: dict):
    base = homes.t3_base_dir(home, environ)
    return base, base / "userdata"


# ---------- 帳號與模型 ----------

def parse_t3_settings(doc):
    """T3 settings.json → (instances, selections)。只取白名單欄位：實例 id、driver、enabled；模型選擇的實例與模型名。"""
    instances, selections = {}, []
    if not isinstance(doc, dict):
        return instances, selections
    raw = doc.get("providerInstances") if isinstance(doc.get("providerInstances"), dict) else {}
    for iid, spec in raw.items():
        spec = spec if isinstance(spec, dict) else {}
        drv = spec.get("driver") if isinstance(spec.get("driver"), str) else None
        instances[str(iid)] = {"driver": drv, "enabled": spec.get("enabled") if isinstance(spec.get("enabled"), bool) else True}

    def sel(where, v):
        if isinstance(v, dict) and isinstance(v.get("instanceId"), str):
            selections.append({"where": where, "instance": v["instanceId"],
                               "model": v.get("model") if isinstance(v.get("model"), str) else None})

    for key, label in SELECTION_KEYS.items():
        sel(label, doc.get(key))
    overrides = doc.get("projectSettingsOverrides") if isinstance(doc.get("projectSettingsOverrides"), dict) else {}
    for n, (_, ov) in enumerate(sorted(overrides.items()), 1):
        if isinstance(ov, dict):
            for key, label in SELECTION_KEYS.items():
                sel(f"{label}（專案覆寫第 {n} 個）", ov.get(key))
    return instances, selections


def load_t3_tasks(path):
    """--t3-tasks：T3 MCP list_scheduled_tasks 的回應，或自備的 [{enabled, modelSelection:{instanceId, model}}]。"""
    doc = read_json(path) if path else None
    if doc is None:
        return None
    tasks = doc.get("tasks") if isinstance(doc, dict) else doc
    out = []
    for t in tasks if isinstance(tasks, list) else []:
        if not isinstance(t, dict):
            continue
        ms = t.get("modelSelection") or t.get("model_selection")
        if isinstance(t.get("model_selection_json"), str):
            try:
                ms = json.loads(t["model_selection_json"])
            except ValueError:
                ms = None
        out.append({"enabled": t.get("enabled") is not False,
                    "instance": ms.get("instanceId") if isinstance(ms, dict) else None,
                    "model": ms.get("model") if isinstance(ms, dict) else None})
    return out


def selection_issues(instances, selections):
    """預設模型／排程任務指向停用或不存在的實例。T3 內建的三個預設實例沒寫進設定也算存在。"""
    issues = []
    for s in selections:
        iid = s.get("instance")
        if not iid:
            continue
        spec = instances.get(iid)
        if spec is None and iid not in IMPLICIT_T3_INSTANCES:
            issues.append({**s, "problem": "missing"})
        elif spec is not None and spec.get("enabled") is False:
            issues.append({**s, "problem": "disabled"})
    return issues


def routing_models(policy=POLICY):
    """路由表（分派政策 model_classes）認得的模型名。用 regex 讀，不載 yaml，開場比對才快。"""
    text = read_text(policy) or ""
    m = re.search(r"^model_classes:\s*$([\s\S]*?)^(?:[A-Za-z_]+:\s*$)", text, re.MULTILINE)
    block = m.group(1) if m else ""
    return sorted({norm_model(x) for x in re.findall(r"\bmodel:\s*([A-Za-z0-9._\-]+)", block)})


def claude_catalog(d: Path):
    """Claude Code 的模型目錄快取（最新的 *-cc.json）：(可用模型, 目前選的模型)。格式待驗證。"""
    cat = d / "cache" / "model-catalog"
    try:
        files = [p for p in cat.glob("*-cc.json") if p.is_file() and not hist.is_sensitive(p)]
    except OSError:
        files = []
    if not files:
        return None, None
    newest = max(files, key=lambda p: p.stat().st_mtime)
    doc = read_json(newest)
    catalog = doc.get("catalog") if isinstance(doc, dict) else None
    if not isinstance(catalog, dict):
        return None, None
    cfg = catalog.get("config") if isinstance(catalog.get("config"), dict) else {}
    ids = [m.get("id") for m in cfg.get("models") or [] if isinstance(m, dict) and isinstance(m.get("id"), str)]
    st = catalog.get("state") if isinstance(catalog.get("state"), dict) else {}
    return ids or None, st.get("model") if isinstance(st.get("model"), str) else None


def collect_accounts(home: Path, environ: dict, dirs: dict, t3_tasks=None):
    """帳號實例、預設模型、可用模型、問題清單與指紋要用的原料（只有 id、driver、啟用狀態、模型名）。"""
    t3_base, userdata = t3_paths(home, environ)
    t3_doc = read_json(userdata / "settings.json")
    instances, selections = parse_t3_settings(t3_doc)
    t3_installed = t3_base.is_dir() or bool(which("t3", environ))
    version = (read_text(userdata / "desktop-last-started-version") or "").strip()
    version = version if VERSION_RE.fullmatch(version.split("-")[0] or "x") else None

    available, model_sources = {}, {}

    def add_models(src, ids):
        if ids:
            model_sources[src] = len(ids)
            for mid in ids:
                available.setdefault(norm_model(mid), set()).add(src)

    for iid, spec in sorted(instances.items()):
        if spec["enabled"] and spec["driver"] in PRIMARY_DRIVERS:
            add_models(f"t3:{iid}", safe_cache_models(t3_base / "caches" / f"{iid}.json", "t3"))

    cli_defaults, agents = [], {}
    claude_rows = []
    for i, d in enumerate(dirs["claude-code"], 1):
        st = read_json(d / "settings.json")
        ids, current = claude_catalog(d)
        add_models(f"claude-code:{i}", ids)
        model = st.get("model") if isinstance(st, dict) and isinstance(st.get("model"), str) else None
        src = "settings.json" if model else ("模型目錄快取（待驗證）" if current else None)
        claude_rows.append({"default_model": model or current, "source": src, "model_list": bool(ids)})
        cli_defaults.append(f"claude[{i}]:{model or current or ''}")
    agents["claude-code"] = {"installed": bool(dirs["claude-code"] or which("claude", environ)),
                             "on_path": bool(which("claude", environ)), "config_dirs": claude_rows}
    codex_rows = []
    for i, d in enumerate(dirs["codex"], 1):
        cfg = read_toml(d / "config.toml") or {}
        model = cfg.get("model") if isinstance(cfg.get("model"), str) else None
        prof = cfg.get("profile") if isinstance(cfg.get("profile"), str) else None
        profiles = cfg.get("profiles") if isinstance(cfg.get("profiles"), dict) else {}
        if prof and isinstance(profiles.get(prof), dict) and isinstance(profiles[prof].get("model"), str):
            model = profiles[prof]["model"]
        ids = safe_cache_models(d / "models_cache.json", "codex")
        add_models(f"codex:{i}", ids)
        codex_rows.append({"default_model": model, "source": "config.toml" if model else None, "model_list": bool(ids),
                           "approval_policy": cfg.get("approval_policy") if isinstance(cfg.get("approval_policy"), str) else None,
                           "sandbox_mode": cfg.get("sandbox_mode") if isinstance(cfg.get("sandbox_mode"), str) else None})
        cli_defaults.append(f"codex[{i}]:{model or ''}")
    agents["codex"] = {"installed": bool(dirs["codex"] or which("codex", environ)),
                       "on_path": bool(which("codex", environ)), "config_dirs": codex_rows}
    gem = home / ".gemini"
    agy_cfg = read_json(gem / "config" / "config.json")
    preset = None
    if isinstance(agy_cfg, dict) and isinstance(agy_cfg.get("userSettings"), dict):
        v = agy_cfg["userSettings"].get("permissionPreset")
        preset = v if isinstance(v, str) else None
    agy_dirs = [d for d, via in dirs["antigravity"] if not via]
    agy_local = any((d / sub).is_dir() for d in agy_dirs for sub in ("antigravity", "antigravity-cli", "antigravity-ide"))
    agents["antigravity"] = {"installed": agy_local or bool(which("agy", environ) or which("antigravity", environ)),
                             "on_path": bool(which("agy", environ) or which("antigravity", environ)),
                             "permission_preset": preset, "default_model": None,
                             "default_model_status": "待驗證（本機沒找到非憑證來源）", "model_list": False}
    for f in selections:
        cli_defaults.append(f"{f['where']}:{f['instance']}/{f.get('model') or ''}")

    t3_task_rows = load_t3_tasks(t3_tasks)
    task_sel = [{"where": f"T3 排程任務第 {n} 個", "instance": t["instance"], "model": t["model"]}
                for n, t in enumerate(t3_task_rows or [], 1) if t["enabled"] and t["instance"]]
    issues = selection_issues(instances, selections + task_sel) if (instances or selections or task_sel) else []

    by_driver = {}
    for spec in instances.values():
        row = by_driver.setdefault(spec["driver"] or "unknown", {"enabled": 0, "disabled": 0})
        row["enabled" if spec["enabled"] else "disabled"] += 1
    families = set()
    for spec in instances.values():
        if spec["enabled"] and spec["driver"] in PRIMARY_DRIVERS:
            families.add(PRIMARY_DRIVERS[spec["driver"]])
    cli_families = {a for a in ("claude-code", "codex") if dirs[a]} | ({"antigravity"} if agy_local else set())

    known = routing_models()
    primary_available = sorted(available)
    unknown = [m for m in primary_available if m not in known]
    sched = {"t3": ({"status": "已讀（--t3-tasks）", "tasks": len(t3_task_rows),
                     "enabled": sum(1 for t in t3_task_rows if t["enabled"]),
                     "with_instance": sum(1 for t in t3_task_rows if t["instance"])}
                    if t3_task_rows is not None else
                    {"status": "未知", "reason": "只存在 statev2.sqlite（含登入工作階段與 webhook 密鑰），依規不開；可用 --t3-tasks 餵 MCP 匯出"}),
             "claude-code": {"tasks": sum(_count_dirs(d / "scheduled-tasks") for d in dirs["claude-code"]),
                             "binds_instance": False},
             "codex": {"automations": sum(_count_files(d / "automations") for d in dirs["codex"]), "binds_instance": False}}
    t3 = {"installed": t3_installed, "settings_readable": t3_doc is not None, "version": version,
          "instances": [{"id": iid, "driver": spec["driver"], "enabled": spec["enabled"]}
                        for iid, spec in sorted(instances.items())],
          "by_driver": by_driver, "selections": selections}
    fp_raw = {
        "accounts": [f"t3:{s['driver']}:{iid}:{int(s['enabled'])}" for iid, s in instances.items()]
        + [f"cli:{a}:{sha([os.path.normcase(str(x))])}" for a in ("claude-code", "codex") for x in dirs[a]],
        "default_model": cli_defaults,
        "models": primary_available,
        "unknown_models": unknown,
    }
    return {
        "agents": agents,
        "t3": t3,
        "accounts": {"families_t3_enabled": sorted(families), "families_cli_config": sorted(cli_families),
                     "families": sorted(families | cli_families),
                     "instances_total": len(instances), "instances_enabled": sum(1 for s in instances.values() if s["enabled"])},
        "issues": issues,
        "scheduled_tasks": sched,
        "models": {"available": primary_available, "sources": model_sources, "routing_known": known,
                   "unknown_to_routing": unknown},
    }, fp_raw


def _count_dirs(d: Path) -> int:
    try:
        return sum(1 for p in d.iterdir() if p.is_dir()) if d.is_dir() else 0
    except OSError:
        return 0


def _count_files(d: Path) -> int:
    try:
        return sum(1 for p in d.iterdir() if p.is_file() and not p.name.startswith(".")) if d.is_dir() else 0
    except OSError:
        return 0


def fingerprint(fp_raw: dict, now: str) -> dict:
    parts = {k: sha(fp_raw[k]) for k in ("accounts", "default_model", "models")}
    return {"version": 1, "at": now, **parts, "unknown_models": sorted(fp_raw["unknown_models"]),
            "combined": sha([f"{k}={v}" for k, v in parts.items()])}


# ---------- 電腦規格 ----------

def _win_memory():
    import ctypes

    class MEMSTAT(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    st = MEMSTAT()
    st.dwLength = ctypes.sizeof(MEMSTAT)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        return st.ullTotalPhys
    return None


def _win_reg_values(path, names):
    import winreg
    out = []
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path)
    except OSError:
        return out
    with root:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            try:
                with winreg.OpenKey(root, sub) as k:
                    row = {}
                    for n in names:
                        try:
                            row[n] = winreg.QueryValueEx(k, n)[0]
                        except OSError:
                            pass
                    if row:
                        out.append(row)
            except OSError:
                continue
    return out


def _gpus():
    if sys.platform == "win32":
        rows = _win_reg_values(r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}",
                               ("DriverDesc", "HardwareInformation.qwMemorySize"))
        out = []
        for r in rows:
            name = r.get("DriverDesc")
            if (isinstance(name, str) and name and not VIRTUAL_GPU_RE.search(name)
                    and name not in [g["name"] for g in out]):
                mem = r.get("HardwareInformation.qwMemorySize")
                out.append({"name": name, "vram_gb": round(mem / 2**30, 1) if isinstance(mem, int) and mem > 0 else None})
        return out
    out = []
    base = Path("/proc/driver/nvidia/gpus")
    if base.is_dir():
        for d in base.iterdir():
            t = read_text(d / "information") or ""
            m = re.search(r"^Model:\s*(.+)$", t, re.MULTILINE)
            if m:
                out.append({"name": m.group(1).strip(), "vram_gb": None})
    return out


def _cpu_name():
    if sys.platform == "win32":
        rows = _win_reg_values(r"HARDWARE\DESCRIPTION\System\CentralProcessor", ("ProcessorNameString",))
        return rows[0]["ProcessorNameString"].strip() if rows else None
    t = read_text("/proc/cpuinfo") or ""
    m = re.search(r"^model name\s*:\s*(.+)$", t, re.MULTILINE)
    return m.group(1).strip() if m else (platform.processor() or None)


def _memory_bytes():
    try:
        if sys.platform == "win32":
            return _win_memory()
        t = read_text("/proc/meminfo") or ""
        m = re.search(r"^MemTotal:\s*(\d+)\s*kB", t, re.MULTILINE)
        return int(m.group(1)) * 1024 if m else None
    except (OSError, AttributeError, ValueError):
        return None


def _locale(environ):
    """系統語系（例如 zh-TW）；新電腦沒有對話紀錄時拿來推回覆語言。"""
    try:
        if sys.platform == "win32":
            import ctypes
            buf = ctypes.create_unicode_buffer(85)
            if ctypes.windll.kernel32.GetUserDefaultLocaleName(buf, 85):
                return buf.value or None
            return None
    except (OSError, AttributeError):
        return None
    raw = environ.get("LC_ALL") or environ.get("LANG") or ""
    m = re.match(r"([a-z]{2})[_-]([A-Za-z]{2})", raw)
    return f"{m.group(1)}-{m.group(2).upper()}" if m else None


def _version(cmd_path, args):
    try:
        r = subprocess.run([cmd_path, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=8, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = VERSION_RE.search((r.stdout or "") + " " + (r.stderr or ""))
    return m.group(0) if (m and r.returncode == 0) else None


def collect_system(home: Path, environ: dict, allow_exec=True):
    mem = _memory_bytes()
    try:
        du = shutil.disk_usage(home if home.exists() else home.anchor or "/")
        disk = {"free_gb": round(du.free / 2**30, 1), "total_gb": round(du.total / 2**30, 1)}
    except OSError:
        disk = None
    tools = {}
    for name in dict.fromkeys(SHELLS + RUNTIMES):
        p = which(name, environ)
        if not p:
            continue
        row = {"installed": True}
        if allow_exec and name in SAFE_VERSION_CMDS:
            row["version"] = _version(p, SAFE_VERSION_CMDS[name])
        tools[name] = row
    return {"os": {"system": platform.system(), "release": platform.release(), "version": platform.version(),
                   "arch": platform.machine()},
            "locale": _locale(environ),
            "cpu": {"name": _cpu_name(), "logical_cores": os.cpu_count()},
            "memory_gb": round(mem / 2**30, 1) if mem else None,
            "gpus": _gpus(), "disk": disk,
            "shells": sorted(n for n in SHELLS if n in tools),
            "runtimes": {k: v for k, v in tools.items() if k in RUNTIMES},
            "version_probes": "略過（--no-exec）" if not allow_exec else "只跑 " + "、".join(SAFE_VERSION_CMDS) + " 的 --version"}


# ---------- 常駐規則 ----------

def _imports(text):
    """CLAUDE.md 的 @匯入（行首 @，略過程式碼區塊）。"""
    out, fence = [], False
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("```"):
            fence = not fence
            continue
        if not fence and s.startswith("@") and len(s) > 1 and " " not in s:
            out.append(s[1:])
    return out


def expand_claude_md(path: Path, home: Path, depth=0, seen=None):
    """展開 @匯入（最多 5 層、防循環）。回傳 [(檔名, bytes, 層數)] 與找不到的匯入數。"""
    seen = set() if seen is None else seen
    key = os.path.normcase(str(path))
    if depth > 5 or key in seen or not path.is_file() or hist.is_sensitive(path):
        return [], 0
    seen.add(key)
    text = read_text(path)
    if text is None:
        return [], 0
    rows, missing = [(path.name, len(text.encode("utf-8")), depth)], 0
    for imp in _imports(text):
        target = Path(imp[2:]) if imp.startswith(("~/", "~\\")) else Path(imp)
        target = home / target if imp.startswith(("~/", "~\\")) else (target if target.is_absolute() else path.parent / target)
        if not target.is_file():
            missing += 1
            continue
        sub, miss = expand_claude_md(target, home, depth + 1, seen)
        rows += sub
        missing += miss
    return rows, missing


def _always_on(text: str) -> bool:
    """Antigravity 模組化規則：frontmatter 的 trigger 是 always_on（或 alwaysOn）才算常駐。"""
    m = re.match(r"\A---\s*\n(.*?)\n---", text.lstrip("\ufeff"), re.DOTALL)
    if not m:
        return False
    trig = re.search(r"(?m)^trigger\s*:\s*[\"']?([A-Za-z_]+)", m.group(1))
    return bool(trig) and trig.group(1).replace("_", "").lower() == "alwayson"


def collect_rules(home: Path, dirs: dict):
    agents = {}
    homes_rows = []
    for i, d in enumerate(dirs["claude-code"], 1):
        rows, missing = expand_claude_md(d / "CLAUDE.md", home)
        homes_rows.append({"config_dir": i, "files": [{"name": n, "bytes": b, "import_depth": dep} for n, b, dep in rows],
                           "total_bytes": sum(b for _, b, _ in rows), "missing_imports": missing})
    if homes_rows:
        agents["claude-code"] = {"config_dirs": homes_rows, "total_bytes": max(r["total_bytes"] for r in homes_rows)}
    codex_rows = []
    for i, d in enumerate(dirs["codex"], 1):
        f = d / "AGENTS.override.md" if (d / "AGENTS.override.md").is_file() else d / "AGENTS.md"
        t = read_text(f) if f.is_file() else None
        n = len(t.encode("utf-8")) if t is not None else 0
        codex_rows.append({"config_dir": i, "files": [{"name": f.name, "bytes": n}] if t is not None else [], "total_bytes": n})
    if codex_rows:
        agents["codex"] = {"config_dirs": codex_rows, "total_bytes": max(r["total_bytes"] for r in codex_rows)}
    gem = home / ".gemini"
    files = []
    # 官方文件 antigravity.google/docs/rules：CLI 全域規則是這四個獨立檔（免 frontmatter、一律生效）
    # 加上 config/rules/*.md（要 frontmatter；只有 trigger 是 always_on 的才常駐），全部累加
    for name in ("AGENTS.md", "GEMINI.md", "config/AGENTS.md", "config/GEMINI.md"):
        t = read_text(gem / name)
        if t is not None:
            files.append({"name": name, "bytes": len(t.encode("utf-8"))})
    rules_dir = gem / "config" / "rules"
    if rules_dir.is_dir():
        for f in sorted(rules_dir.glob("*.md")):
            t = read_text(f)
            if t is not None and _always_on(t):
                files.append({"name": "config/rules/" + f.name, "bytes": len(t.encode("utf-8"))})
    if files:
        agents["antigravity"] = {"config_dirs": [{"config_dir": 1, "files": files, "total_bytes": sum(f["bytes"] for f in files)}],
                                 "total_bytes": sum(f["bytes"] for f in files)}
    biggest = max(agents.items(), key=lambda kv: kv[1]["total_bytes"]) if agents else (None, {"total_bytes": 0})
    return {"agents": agents, "max_total_bytes": biggest[1]["total_bytes"], "max_agent": biggest[0],
            "target_bytes": RESIDENT_TARGET}


# ---------- 主流程 ----------

def sanitize(obj, redact):
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            out[redact(k) if isinstance(k, str) else k] = sanitize(v, redact)
        return out
    if isinstance(obj, (list, tuple, set)):
        return [sanitize(v, redact) for v in obj]
    return obj


def make_redactor(home: Path, environ: dict):
    lits = {x for x in privacy_rules.current_user_literals(environ) | {home.name} if x.lower() not in GENERIC_USERS}
    local = homes.state_dir_for(home, environ) / "private-denylist.txt"
    red, info = privacy_rules.redactor(environ=environ, local=local, extra_literals=lits)
    return red, info


def scan(home: Path, environ: dict, *, history=True, days=60, recent=30, t3_tasks=None, allow_exec=True, now=None):
    t0 = time.perf_counter()
    now_ts = time.time() if now is None else now
    now_iso = datetime.fromtimestamp(now_ts, UTC).isoformat(timespec="seconds")
    dirs = config_dirs(home, environ)
    acct, fp_raw = collect_accounts(home, environ, dirs, t3_tasks)
    out = {"schema": SCHEMA, "status": STATUS, "generated_at": now_iso, "notice": NOTICE,
           "options": {"history": history, "days": days, "recent_days": recent, "exec": allow_exec}}
    out.update(acct)
    if history:
        sources = {"claude-code": dirs["claude-code"], "codex": dirs["codex"], "antigravity": dirs["antigravity"]}
        sessions, read_stats = hist.collect(sources, now=now_ts, days=days, home=home)
        out["history"] = {"enabled": True, "read": read_stats,
                          "windows": {f"{days}d": hist.summarize(sessions, days=days, now=now_ts),
                                      f"{recent}d": hist.summarize(sessions, days=recent, now=now_ts)}}
    else:
        out["history"] = {"enabled": False}
    out["system"] = collect_system(home, environ, allow_exec)
    out["rules"] = collect_rules(home, dirs)
    out["fingerprint"] = fingerprint(fp_raw, now_iso)
    out["unverified"] = UNVERIFIED
    out["elapsed_seconds"] = round(time.perf_counter() - t0, 2)
    red, info = make_redactor(home, environ)
    out = sanitize(out, red)
    out["redaction"] = info
    return out


def quick_check(home: Path, environ: dict, against: Path):
    """快速比對：回 (要印的一行或 None, 原因)。不跑外部指令、不讀對話紀錄。"""
    prev = read_json(against)
    if not isinstance(prev, dict) or not isinstance(prev.get("fingerprint"), dict):
        return None, "還沒有上次的掃描結果"
    old = prev["fingerprint"]
    dirs = config_dirs(home, environ)
    _, fp_raw = collect_accounts(home, environ, dirs)
    red, _ = make_redactor(home, environ)
    cur = sanitize(fingerprint(fp_raw, ""), red)
    cats = []
    if cur["accounts"] != old.get("accounts"):
        cats.append("帳號實例或啟用狀態")
    if cur["default_model"] != old.get("default_model"):
        cats.append("預設模型")
    new_unknown = sorted(set(cur["unknown_models"]) - set(old.get("unknown_models") or []))
    if new_unknown:
        shown = "、".join(new_unknown[:3]) + (f" 等 {len(new_unknown)} 個" if len(new_unknown) > 3 else "")
        cats.append(f"出現路由表不認得的模型名字（{shown}）")
    if not cats:
        # Q27：可用模型清單只在出現路由表不認得的名字時才提示；只是認得的模型增減，不打擾使用者
        return None, ("相同" if cur["models"] == old.get("models") else "只有路由表認得的模型增減，照 Q27 不提示")
    when = str(old.get("at") or "")[:10]
    line = (f"OmniKit 自動盤點：{'、'.join(cats)}跟上次掃描{f'（{when}）' if when else ''}不同，"
            f"請跑 uv run engine/scripts/autoscan.py scan 更新建議配置。")
    return line, "不同"


def default_out(home: Path, environ: dict) -> Path:
    return homes.state_dir_for(home, environ) / "autoscan" / "scan.json"


def write_output(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def main(argv=None, *, home: Path | None = None, environ: dict | None = None):
    environ = dict(os.environ) if environ is None else environ
    home = Path(environ.get("OMNIKIT_AUTOSCAN_HOME") or home or Path.home())
    ap = argparse.ArgumentParser(description="OmniKit 自動盤點（實驗中）")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("scan", help="完整掃描，寫出統計 JSON")
    s.add_argument("--out")
    s.add_argument("--report", help="另外寫一頁建議配置（Markdown）")
    s.add_argument("--no-history", action="store_true", help="不掃對話紀錄")
    s.add_argument("--days", type=int, default=60)
    s.add_argument("--recent-days", type=int, default=30)
    s.add_argument("--t3-tasks", help="T3 MCP list_scheduled_tasks 匯出的 JSON（選用）")
    s.add_argument("--no-exec", action="store_true", help="不跑任何外部指令")
    c = sub.add_parser("check", help="快速比對帳號與模型設定是否跟上次掃描不同")
    c.add_argument("--against")
    c.add_argument("--verbose", action="store_true")
    r = sub.add_parser("report", help="把統計轉成一頁建議配置")
    r.add_argument("--scan", required=True)
    r.add_argument("--out")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.cmd == "scan":
        print(NOTICE, file=sys.stderr)
        res = scan(home, environ, history=not args.no_history, days=args.days, recent=args.recent_days,
                   t3_tasks=args.t3_tasks, allow_exec=not args.no_exec)
        out = Path(args.out) if args.out else default_out(home, environ)
        write_output(out, json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        hs = res["history"]
        extra = (f"，讀 {hs['read']['files']} 個紀錄檔、{hs['read']['bytes'] / 1e6:.1f} MB" if hs.get("enabled") else "，未掃對話紀錄")
        print(f"已寫出統計：{out}（{res['elapsed_seconds']} 秒{extra}）")
        if args.report:
            md = autoscan_report.render(res)
            write_output(Path(args.report), md)
            print(f"已寫出建議配置：{args.report}")
        return 0
    if args.cmd == "check":
        t0 = time.perf_counter()
        against = Path(args.against) if args.against else default_out(home, environ)
        line, why = quick_check(home, environ, against)
        if line:
            print(line)
        if args.verbose:
            print(f"（{why}，{(time.perf_counter() - t0) * 1000:.0f} ms）", file=sys.stderr)
        return 0
    if args.cmd == "report":
        doc = read_json(args.scan)
        if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
            print("讀不到掃描結果或格式不對", file=sys.stderr)
            return 2
        md = autoscan_report.render(doc)
        if args.out:
            write_output(Path(args.out), md)
            print(f"已寫出建議配置：{args.out}")
        else:
            sys.stdout.write(md)
        return 0
    ap.print_help()
    return 2


# ---------- 自我測試 ----------

def selftest():
    import tempfile
    failures = []

    def ok(name, cond):
        print(f"{'通過' if cond else '失敗'}：{name}")
        if not cond:
            failures.append(name)

    inst, sels = parse_t3_settings({
        "providerInstances": {"ag_main": {"driver": "antigravity", "enabled": True},
                              "ag_old": {"driver": "antigravity", "enabled": False}},
        "defaultModelSelection": {"instanceId": "ag_old", "model": "gemini-4-neon"},
        "fallbackModelSelection": {"instanceId": "ag_gone", "model": "x"},
        "textGenerationModelSelection": {"instanceId": "claudeAgent", "model": "y"},
        "projectSettingsOverrides": {"p1": {"textGenerationModelSelection": {"instanceId": "ag_main", "model": "z"}}}})
    iss = selection_issues(inst, sels)
    ok("預設模型指向停用實例報 disabled、不存在報 missing、T3 內建實例與啟用實例不報",
       [(i["where"], i["problem"]) for i in iss] == [("T3 預設模型", "disabled"), ("T3 備援模型", "missing")])
    ok("模型名正規化去掉思考檔位與括號後綴", norm_model("Gemini-4-Neon-xhigh") == "gemini-4-neon"
       and norm_model("claude-opus-5-5[1m]") == "claude-opus-5-5")
    ok("路由表讀得到 model_classes 的模型名", "gpt-6.2-sol" in routing_models() and "gemini-4-neon" in routing_models())
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        env = {"PATH": ""}
        res = scan(home, env, allow_exec=False)
        rep = autoscan_report.build(res)
        ok("全新空家目錄：不報錯、對話 0 場、問題 0 題", res["history"]["windows"]["60d"]["sessions"] == 0
           and rep["questions"] == [] and rep["fresh"] is True)
        line, why = quick_check(home, env, Path(tmp) / "none.json")
        ok("快速比對：還沒掃過時不輸出", line is None and "還沒有" in why)
        prev = Path(tmp) / "scan.json"
        prev.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
        ok("快速比對：設定沒變時不輸出", quick_check(home, env, prev)[0] is None)
        ud = home / ".t3" / "userdata"
        ud.mkdir(parents=True)
        (ud / "settings.json").write_text(json.dumps({"providerInstances": {"cl_a": {"driver": "claudeAgent"}}}),
                                          encoding="utf-8")
        line, _ = quick_check(home, env, prev)
        ok("快速比對：多了帳號實例就印一行並點名帳號", bool(line) and "帳號實例" in line and line.count("\n") == 0)
        (home / ".env").write_text("SECRET=1", encoding="utf-8")
        ok("憑證檔守門：.env、auth.json、.credentials.json、secrets 資料夾一律拒絕",
           all(hist.is_sensitive(p) for p in (home / ".env", home / ".codex" / "auth.json",
                                              home / ".claude" / ".credentials.json", ud / "secrets" / "x.json",
                                              home / ".claude.json", ud / "statev2.sqlite"))
           and not hist.is_sensitive(ud / "settings.json") and read_text(home / ".env") is None)
    print("全部通過" if not failures else f"{len(failures)} 項失敗")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
