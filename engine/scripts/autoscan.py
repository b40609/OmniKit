# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""自動盤點（Q25–Q27，狀態：實驗中，不進 README；要過 Q21 三關才改標穩定）。

接線（2026-12-09）：使用者主動觸發走 omnikit-setup（/omnikit-setup、/ok 設定；只重新盤點用 /ok 盤點，
setup.py autoscan 轉發到這支）；開場比對走 autoscan_hook.py（掛在 t3_watch.py 與 mem_hook.py 既有的 SessionStart），
從沒跑過 scan 的電腦沒有基線檔，開場比對一律 0 輸出，等於預設不啟用。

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
  uv run engine/scripts/autoscan.py report [--scan <json>] [--out <md>]
      把統計轉成一頁建議配置（--scan 預設讀 scan 的預設輸出 ~/.omnikit/autoscan/scan.json；沒給 --out 就印到 stdout）。
  uv run engine/scripts/autoscan.py --selftest

安全與隱私（硬性）：
- 不開任何存放登入憑證或金鑰的檔案（autoscan_history.is_sensitive：credentials、auth、token、oauth、.env、
  secrets 資料夾、~/.claude.json、google_accounts.json、T3 的 statev2.sqlite…）；只能從憑證檔得知的事標「未知」。
  每次開檔都經 autoscan_history.guarded_open（看得到的路徑與解析連結後的實際路徑都檢查）；
  homes.discover 讀 OmniKit／T3 設定、privacy_rules 讀公開規則與私有清單，也拿 guarded_reader 當 reader。
- 輸出只有計數與名稱；寫出前來源資料的字串（含「鍵是資料」的字典的鍵，見 DATA_KEYED）都過 privacy_rules.redactor()：
  金鑰樣式、信箱、路徑裡的使用者名稱、公開規則與私有清單命中的片段換成 <已遮蔽>，另外遮目前登入的使用者名稱。
  固定欄名、程式自己寫的文字與機器比對值（指紋、家族、driver）不去敏，結構不會被改壞；程式自己產生的固定列舉
  （語言碼、權限模式、內建實例名等，見 KEEP_VALUES／DATA_KEYED）在該出現的位置完全相同才原樣保留。
  不同的鍵去敏後撞成同一個時計數加總，不會互相覆蓋。
- 外部 JSON（各家設定、快取、--t3-tasks、上次的統計）每個欄位都先檢查型別；格式不對的部分當作沒有，不中止掃描或比對。
- T3 實例 id 是使用者自取的別名，統計與報告只放代號（instance_code：內建三個預設實例照原名，其他 inst-雜湊前 8 碼）。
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
FP_VERSION = 2  # 2：帳號指紋納入本機 Antigravity CLI；版本不同的舊基準當作沒有基準
PRIMARY_DRIVERS = {"claudeAgent": "claude-code", "codex": "codex", "antigravity": "antigravity"}
IMPLICIT_T3_INSTANCES = frozenset(PRIMARY_DRIVERS)  # T3 內建、沒寫進 providerInstances 也存在的預設實例
AGY_CLI_SUBDIRS = ("antigravity", "antigravity-cli", "antigravity-ide")
INSTANCE_CODE_RE = re.compile(r"inst-[0-9a-f]{8}")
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
    ("Antigravity 純 CLI 的預設模型與可用模型清單：本機沒找到非憑證的離線來源；agy models 會先連網抓清單（2026-12-09 實測可讀，供按需 recommend --agy-cli 使用），"
     "開場比對不連網所以不用，不納入開場指紋。"),
    ("T3 排程任務綁哪個實例：只存在 statev2.sqlite（含 auth_sessions、webhook_secret），依規不開；"
     "T3 MCP list_scheduled_tasks 的回應目前不含模型欄位。"),
]


# ---------- 讀檔（全部經過 hist.guarded_open；homes 與 privacy_rules 也拿 guarded_reader 當 reader） ----------

def guarded_reader(path) -> str:
    """給 homes.discover 與 privacy_rules.redactor 的 reader：讀 OmniKit 設定、T3 設定與私有清單也走同一道守門。
    每次呼叫時才查 hist 的函式，掃描器內外看到的是同一個入口。"""
    return hist.guarded_read_text(path)


def read_text(path, max_bytes=4 * 1024 * 1024):
    try:
        return hist.guarded_read_text(path, max_bytes)
    except OSError:
        return None


def read_json(path):
    """外部 JSON：讀不到或格式不對回 None。極深的巢狀會讓 json 丟 RecursionError（不是 ValueError），一樣當格式不對。
    回傳的內容型別不保證，呼叫端每個欄位都要先檢查型別再用。"""
    t = read_text(path)
    if t is None:
        return None
    try:
        return json.loads(t)
    except (ValueError, RecursionError):
        return None


def read_toml(path):
    t = read_text(path)
    if t is None:
        return None
    try:
        return tomllib.loads(t)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError):
        return None


def safe_cache_models(path, kind):
    """模型快取：經 guarded_open 讀進來，再交給 cachescan 白名單投影（不解碼 auth 等其他鍵）；憑證檔一律不開。"""
    limit = cachescan.T3_CACHE_MAX_BYTES
    try:
        with hist.guarded_open(path, "rb") as f:
            raw = f.read(limit + 1)
    except OSError:
        return None
    text = None
    if len(raw) <= limit:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = None  # 不在 except 裡回傳，免得例外鏈夾帶原始位元組
    if text is None:
        return None
    project = cachescan.project_t3_cache_models if kind == "t3" else cachescan.project_codex_models_cache
    try:
        proj = project(text, is_text=True)
    except cachescan.CacheFormatError:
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


def instance_code(iid) -> str:
    """T3 實例在統計與報告裡的代號。實例 id 是使用者自取的別名（可能含人名或代號），輸出一律不放原名：
    T3 內建的三個預設實例（claudeAgent、codex、antigravity）是公開的固定名稱，照原名；
    其他用 inst- 加雜湊前 8 碼，同一個實例每次掃描、統計與報告裡都一樣，可以互相對照。"""
    s = str(iid)
    if s in IMPLICIT_T3_INSTANCES:
        return s
    return "inst-" + hashlib.sha256(("omnikit-autoscan/instance:" + s).encode("utf-8")).hexdigest()[:8]


# ---------- 設定目錄 ----------

def config_dirs(home: Path, environ: dict):
    """三家 CLI 的設定目錄（預設＋homes.discover 的明確清單），只回存在的。Antigravity 回 (資料夾, 是否 T3 實例)。"""
    try:
        found = homes.discover(home, environ, reader=guarded_reader)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
        # homes 讀的 OmniKit 設定與 T3 設定是外部 JSON：欄位型別不對（例如 driver 是陣列）或巢狀太深時，
        # 只少列明確宣告的額外目錄，預設目錄照算；scan 與開場 check 都不能因此中止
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


def cli_accounts(dirs: dict) -> dict:
    """本機 CLI 的帳號來源（不經 T3）：完整掃描的 families 與快速比對的帳號指紋共用這一份，兩邊才不會一邊認列、一邊漏比。
    Antigravity 只算 ~/.gemini 底下實際存在的 CLI／IDE 資料夾（T3 實例目錄另外由 T3 設定的實例代表）。"""
    agy = [d / sub for d, via in dirs["antigravity"] if not via for sub in AGY_CLI_SUBDIRS if (d / sub).is_dir()]
    return {"claude-code": list(dirs["claude-code"]), "codex": list(dirs["codex"]), "antigravity": agy}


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
    """--t3-tasks：T3 MCP list_scheduled_tasks 的回應，或自備的 [{enabled, modelSelection:{instanceId, model}}]。
    外部檔案：實例與模型只收非空字串（比照 parse_t3_settings），其他型別當作沒寫。"""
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
            except (ValueError, RecursionError):
                ms = None
        ms = ms if isinstance(ms, dict) else {}
        iid, model = ms.get("instanceId"), ms.get("model")
        out.append({"enabled": t.get("enabled") is not False,
                    "instance": iid if isinstance(iid, str) and iid else None,
                    "model": model if isinstance(model, str) else None})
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
        # 排序：修改時間相同時 max 取第一個，不讓選到哪個檔跟著檔案系統的列檔順序變
        files = [p for p in sorted(cat.glob("*-cc.json")) if p.is_file() and not hist.is_sensitive(p)]
    except OSError:
        files = []
    if not files:
        return None, None
    try:
        newest = max(files, key=lambda p: p.stat().st_mtime)
    except OSError:  # 列出之後被刪掉
        return None, None
    doc = read_json(newest)
    catalog = doc.get("catalog") if isinstance(doc, dict) else None
    if not isinstance(catalog, dict):
        return None, None
    cfg = catalog.get("config") if isinstance(catalog.get("config"), dict) else {}
    models = cfg.get("models") if isinstance(cfg.get("models"), list) else []  # 內部快取沒有公開格式：不是陣列就當沒有
    ids = [m.get("id") for m in models if isinstance(m, dict) and isinstance(m.get("id"), str)]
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
            add_models(f"t3:{instance_code(iid)}", safe_cache_models(t3_base / "caches" / f"{iid}.json", "t3"))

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
    cli = cli_accounts(dirs)
    agy_local = bool(cli["antigravity"])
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
    issues = [{**i, "instance": instance_code(i["instance"])} for i in issues]

    by_driver = {}
    for spec in instances.values():
        row = by_driver.setdefault(spec["driver"] or "unknown", {"enabled": 0, "disabled": 0})
        row["enabled" if spec["enabled"] else "disabled"] += 1
    families = set()
    for spec in instances.values():
        if spec["enabled"] and spec["driver"] in PRIMARY_DRIVERS:
            families.add(PRIMARY_DRIVERS[spec["driver"]])
    cli_families = {a for a, found in cli.items() if found}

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
          "instances": [{"id": instance_code(iid), "driver": spec["driver"], "enabled": spec["enabled"]}
                        for iid, spec in sorted(instances.items())],
          "by_driver": by_driver,
          "selections": [{**s, "instance": instance_code(s["instance"])} for s in selections]}
    fp_raw = {
        "accounts": [f"t3:{s['driver']}:{iid}:{int(s['enabled'])}" for iid, s in instances.items()]
        + [f"cli:{a}:{sha([os.path.normcase(str(x))])}" for a, found in cli.items() for x in found],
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
    return {"version": FP_VERSION, "at": now, **parts, "unknown_models": sorted(fp_raw["unknown_models"]),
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

# 去敏只管來源資料（字串值，與「鍵是資料」的字典的鍵）；程式自己定的欄名、固定文字與機器比對值原樣保留，
# 免得使用者名稱剛好跟欄名同字（例如 history）時把結構改壞。路徑不含 list 索引，"*" 配任一段。
#
# 程式自己產生的固定列舉（家族、driver、T3 內建實例名、語言碼、已知權限模式與佔位符、shell 名、常見副檔名、
# 已知工具名、OmniKit 自己的 skill 名、路由表上的模型名）在它該出現的位置「整個字串完全相同」才原樣保留：
# 這些是公開的固定名稱，不是使用者資料。登入名去敏是不分大小寫的子字串替換，登入名剛好是 codex、ant、han、ted、
# read、dan、don、ash、tsx、kit 這類常見字時，不保留它們就會把統計與建議改壞（甚至把每步先問改成放寬）。
# 不在白名單的字串照常去敏；同一個字串出現在別的位置（例如專案名剛好叫 codex）也照常去敏。
_W = ("history", "windows", "*")
PROVIDERS = frozenset(PRIMARY_DRIVERS.values())
DRIVERS = frozenset(PRIMARY_DRIVERS)
MODE_PLACEHOLDERS = frozenset({hist.MIXED_MODE, hist.UNKNOWN_MODE})
CLAUDE_MODE_NAMES = frozenset(autoscan_report.CLAUDE_MODES)
# granular 是本機 Codex 紀錄裡實際出現的 approval 名稱（自主程度不歸類，見 autoscan_report.mode_bucket）；
# custom 與 ? 是 autoscan_history._codex_mode 自己的佔位
CODEX_APPROVAL_NAMES = autoscan_report.CODEX_APPROVALS | {"granular", "custom", "?"}
CODEX_SANDBOX_NAMES = autoscan_report.CODEX_SANDBOXES | {"?"}
OS_NAMES = frozenset({"Windows", "Linux", "Darwin"})
ARCH_NAMES = frozenset({"AMD64", "x86_64", "ARM64", "arm64", "aarch64", "x86", "i386", "i686"})
# _locale 只會產生 BCP-47 的「語言-地區」（Windows 的 GetUserDefaultLocaleName，或 LANG 正規化成 xx-XX），
# 可再夾一段文字系統（zh-Hant-TW）；其他格式照常去敏
LOCALE_RE = re.compile(r"[a-z]{2,3}(?:-[A-Z][a-z]{3})?-(?:[A-Z]{2}|\d{3})")
# 路由表模型名可以帶的後綴只有上下文長度（[1m] 這類）
PUBLIC_MODEL_RE = re.compile(r"[A-Za-z0-9._\-]+(?:\[\d+[kKmM]\])?")
# Antigravity 設定 userSettings.permissionPreset 的列舉值（本機 agy.exe 裡的字串，2026-12-08 查）
AGY_PERMISSION_PRESETS = frozenset(f"AGENT_PERMISSION_PRESET_{x}" for x in (
    "UNSPECIFIED", "NONE", "AUTO", "DEFAULT", "REQUEST_REVIEW", "TURBO", "VETTED"))
RULE_FILE_NAMES = frozenset({"CLAUDE.md", "AGENTS.md", "AGENTS.override.md", "GEMINI.md", "config/AGENTS.md",
                             "config/GEMINI.md"})
COMMON_EXTS = frozenset({".md", ".py", ".json", ".jsonc", ".jsonl", ".txt", ".ts", ".mts", ".cts", ".js", ".mjs", ".cjs",
                         ".yml", ".yaml", ".toml", ".ini", ".cfg", ".sh", ".ps1", ".bat", ".cmd", ".rs", ".go", ".java",
                         ".kt", ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".sql", ".csv", ".xml", ".svg",
                         ".lock", ".ipynb", ".lua", ".dart"})
KNOWN_EXTS = hist.FRONTEND_EXTS | COMMON_EXTS | {hist.NO_EXT, hist.OTHER_EXT}
KNOWN_TOOLS = frozenset({*hist.CLAUDE_WRITE_TOOLS, *hist.AGY_WRITE_TOOLS,
                         "Read", "Bash", "PowerShell", "Grep", "Glob", "Skill", "Task", "Agent", "WebFetch", "WebSearch",
                         "TodoWrite", "ToolSearch", "shell", "apply_patch", "update_plan", "web_search", "view_image",
                         "image_generation", "read_file", "view_file", "run_command", "grep_search", "search_web"})


def _public_names(sub, pattern):
    """這個 repo 公開的名稱（engine/skills 的資料夾名、data/rules 的檔名）：只列目錄，不開檔。"""
    try:
        return frozenset(p.name for p in (ROOT / sub).glob(pattern))
    except OSError:
        return frozenset()


PUBLIC_SKILLS = frozenset(sid for sid, _ in autoscan_report.CORE_SKILLS) | _public_names("engine/skills", "*/")
RULE_NAMES = RULE_FILE_NAMES | _public_names("data/rules", "*.md")


def _in(vocab):
    def keep(v, pub):
        return v in vocab
    return keep


def _is_code(v, pub=None) -> bool:
    """實例代號：T3 內建的三個預設實例名，或 inst- 加雜湊。"""
    return v in IMPLICIT_T3_INSTANCES or bool(INSTANCE_CODE_RE.fullmatch(v))


def _is_public_model(v, pub) -> bool:
    """路由表（repo 裡公開的分派政策）上的模型名。整個字串只能是模型名用的字元，加選用的上下文長度後綴
    （例如 Claude 的 [1m]），去掉思考檔位與後綴後完全相同才算。norm_model 會丟掉結尾任何 [...]，括號裡可能是
    金鑰、信箱或路徑，所以不能單獨拿 norm_model 當放行條件。"""
    return isinstance(v, str) and bool(PUBLIC_MODEL_RE.fullmatch(v)) and norm_model(v) in pub


def _is_locale(v, pub) -> bool:
    return bool(LOCALE_RE.fullmatch(v))


# 值是固定列舉、實例代號或公開名稱時原樣保留的欄位（list 的每一項同一個路徑）
KEEP_VALUES = {
    ("accounts", "families"): _in(PROVIDERS), ("accounts", "families_t3_enabled"): _in(PROVIDERS),
    ("accounts", "families_cli_config"): _in(PROVIDERS), ("rules", "max_agent"): _in(PROVIDERS),
    ("t3", "instances", "driver"): _in(DRIVERS), ("issues", "problem"): _in({"missing", "disabled"}),
    ("t3", "instances", "id"): _is_code, ("t3", "selections", "instance"): _is_code, ("issues", "instance"): _is_code,
    ("system", "shells"): _in(SHELLS), ("system", "os", "system"): _in(OS_NAMES), ("system", "os", "arch"): _in(ARCH_NAMES),
    ("system", "locale"): _is_locale,
    ("rules", "agents", "*", "config_dirs", "files", "name"): _in(RULE_NAMES),
    ("agents", "codex", "config_dirs", "approval_policy"): _in(CODEX_APPROVAL_NAMES),
    ("agents", "codex", "config_dirs", "sandbox_mode"): _in(CODEX_SANDBOX_NAMES),
    ("agents", "antigravity", "permission_preset"): _in(AGY_PERMISSION_PRESETS),
    **{p: _is_public_model for p in (("models", "available"), ("models", "routing_known"), ("models", "unknown_to_routing"),
                                     ("t3", "selections", "model"), ("issues", "model"), ("fingerprint", "unknown_models"),
                                     ("agents", "*", "config_dirs", "default_model"))},
}


def _key_keep(pred):
    def key(k, redact, pub):
        return k if pred(k, pub) else redact(k)
    return key


def _source_key(k, redact, pub):
    """models.sources 的鍵：「t3:實例代號」或「家族:第幾個設定目錄」。"""
    head, sep, rest = k.partition(":")
    if sep and ((head == "t3" and _is_code(rest)) or (head in PROVIDERS and rest.isascii() and rest.isdigit())):
        return k
    if sep and head in PROVIDERS | {"t3"}:
        return head + sep + redact(rest)
    return redact(k)


def _mode_key(k, redact, pub):
    """permission_modes 的鍵：「家族:模式」；Codex 的模式是「approval/sandbox」，兩段各自比白名單。"""
    head, sep, rest = k.partition(":")
    if not sep or head not in PROVIDERS:
        return redact(k)
    if rest in MODE_PLACEHOLDERS or (head == "claude-code" and rest in CLAUDE_MODE_NAMES):
        return k
    if head == "codex":
        approval, slash, sandbox = rest.partition("/")
        if slash:
            return (f"{head}:{approval if approval in CODEX_APPROVAL_NAMES else redact(approval)}"
                    f"/{sandbox if sandbox in CODEX_SANDBOX_NAMES else redact(sandbox)}")
    return head + sep + redact(rest)


# 鍵是資料的字典 → 鍵怎麼處理（值都是計數或比例；去敏後撞成同一個鍵的會加總，見 _merge）
DATA_KEYED = {
    ("t3", "by_driver"): _key_keep(_in(DRIVERS | {"unknown"})),
    ("models", "sources"): _source_key,
    _W + ("by_provider",): _key_keep(_in(PROVIDERS)),
    _W + ("automated_sessions_excluded",): _key_keep(_in(PROVIDERS)),
    _W + ("permission_modes",): _mode_key,
    _W + ("projects",): _key_keep(_in(autoscan_report.PLACEHOLDER_PROJECTS)),
    _W + ("languages", "sessions"): _key_keep(_in(hist.LANG_CODES)),
    _W + ("languages", "share"): _key_keep(_in(hist.LANG_CODES)),
    _W + ("edited_file_types", "edits"): _key_keep(_in(KNOWN_EXTS)),
    _W + ("edited_file_types", "sessions"): _key_keep(_in(KNOWN_EXTS)),
    _W + ("tools",): _key_keep(_in(KNOWN_TOOLS)),
    _W + ("skills",): _key_keep(_in(PUBLIC_SKILLS)),
    _W + ("slash_commands",): _key_keep(_in(PUBLIC_SKILLS)),
    _W + ("models_used_sessions",): _key_keep(_is_public_model),
}
# 程式自己寫的固定文字與機器比對值：整個子樹不去敏（"*" 配任一段）
FIXED_VALUES = (("schema",), ("status",), ("generated_at",), ("notice",), ("options",), ("unverified",),
                ("elapsed_seconds",), ("fingerprint", "version"), ("fingerprint", "at"), ("fingerprint", "accounts"),
                ("fingerprint", "default_model"), ("fingerprint", "models"), ("fingerprint", "combined"),
                ("t3", "selections", "where"), ("issues", "where"), ("scheduled_tasks",), ("system", "version_probes"),
                ("agents", "*", "config_dirs", "source"), ("agents", "antigravity", "default_model_status"))


def _path_match(path, pattern) -> bool:
    return len(path) == len(pattern) and all(q in ("*", p) for p, q in zip(path, pattern, strict=True))


def _prefix_match(path, pattern) -> bool:
    return len(path) >= len(pattern) and _path_match(path[:len(pattern)], pattern)


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _merge(a, b):
    """兩個不同的鍵去敏後變成同一個鍵：計數與比例相加（巢狀字典逐欄相加），不讓後一筆蓋掉前一筆。"""
    if _number(a) and _number(b):
        s = a + b
        return round(s, 3) if isinstance(s, float) else s
    if isinstance(a, dict) and isinstance(b, dict):
        out = dict(a)
        for k, v in b.items():
            out[k] = _merge(out[k], v) if k in out else v
        return out
    return a  # 型別不同（不該發生）：留先到的


def sanitize(obj, redact, path=(), public_models=frozenset()):
    """依位置去敏（規則見上面的表）。public_models：路由表認得的模型名（正規化後），這些名字原樣保留。"""
    pub = frozenset(public_models)

    def walk(o, p):
        if isinstance(o, str):
            if any(_prefix_match(p, f) for f in FIXED_VALUES):
                return o
            keep = next((k for pat, k in KEEP_VALUES.items() if _path_match(p, pat)), None)
            return o if keep is not None and keep(o, pub) else redact(o)
        if isinstance(o, dict):
            key_fn = next((k for pat, k in DATA_KEYED.items() if _path_match(p, pat)), None)
            if key_fn is None:
                return {k: walk(v, (*p, k)) for k, v in o.items()}
            out = {}
            for k, v in o.items():
                nk, nv = (key_fn(k, redact, pub) if isinstance(k, str) else k), walk(v, (*p, "*"))
                out[nk] = _merge(out[nk], nv) if nk in out else nv
            if len(out) < len(o) and all(_number(v) for v in out.values()):
                out = dict(sorted(out.items(), key=lambda kv: -kv[1]))  # 加總後照多到少重排，跟 most_common 一致
            return out
        if isinstance(o, (list, tuple, set)):
            return [walk(v, p) for v in o]
        return o

    return walk(obj, tuple(path))


def make_redactor(home: Path, environ: dict):
    lits = {x for x in privacy_rules.current_user_literals(environ) | {home.name} if x.lower() not in GENERIC_USERS}
    local = homes.state_dir_for(home, environ) / "private-denylist.txt"
    red, info = privacy_rules.redactor(environ=environ, local=local, extra_literals=lits, reader=guarded_reader)
    return red, info


def valid_fingerprint(fp) -> bool:
    """上次掃描的指紋能不能拿來比：版本相同、三類雜湊是字串、unknown_models 是字串清單。"""
    return (isinstance(fp, dict) and fp.get("version") == FP_VERSION
            and all(isinstance(fp.get(k), str) for k in ("accounts", "default_model", "models"))
            and isinstance(fp.get("unknown_models"), list) and all(isinstance(x, str) for x in fp["unknown_models"]))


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
    # 舊版公開代號仍會出現在歷史統計。保留完整名稱，但不當成現役路由。
    out = sanitize(out, red, public_models=[*acct["models"]["routing_known"], "claude-opus-5-5"])
    out["redaction"] = info
    return out


def quick_check(home: Path, environ: dict, against: Path):
    """快速比對：回 (要印的一行或 None, 原因)。不跑外部指令、不讀對話紀錄。"""
    prev = read_json(against)
    if not isinstance(prev, dict) or not isinstance(prev.get("fingerprint"), dict):
        return None, "還沒有上次的掃描結果"
    old = prev["fingerprint"]
    if not valid_fingerprint(old):
        # 舊版或欄位型別不對（檔案損毀、被改過）：當作沒有可用基準，跟還沒掃過一樣安靜結束
        return None, "上次的掃描結果版本不同或格式不對，當作還沒掃過"
    dirs = config_dirs(home, environ)
    _, fp_raw = collect_accounts(home, environ, dirs)
    red, _ = make_redactor(home, environ)
    cur = sanitize(fingerprint(fp_raw, ""), red, ("fingerprint",))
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
            f"想更新建議配置請在對話打 /ok 盤點（Codex 用 $ok 盤點），"
            f"或跑 uv run ~/.omnikit/current/engine/scripts/autoscan.py scan；不會自動改設定。")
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
    r.add_argument("--scan", help="統計 JSON（預設：scan 的預設輸出）")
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
        else:
            # 開場提示叫使用者跑的是 scan；scan 只寫統計，下一步印出實際路徑（不假設 ~/.omnikit/current 存在）
            print(f"看一頁建議配置：uv run {Path(__file__).resolve().as_posix()} report")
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
        doc = read_json(args.scan or default_out(home, environ))
        if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
            print("讀不到掃描結果或格式不對", file=sys.stderr)
            return 2
        try:
            md = autoscan_report.render(doc)
        except (TypeError, ValueError, AttributeError, KeyError, IndexError, RecursionError, ArithmeticError):
            # 統計檔是外部輸入（可能被手改或截斷）：欄位型別不對時照實回報，不丟 traceback
            print("掃描結果的欄位格式不對，請重新跑 scan", file=sys.stderr)
            return 2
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
