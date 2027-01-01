# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""OmniKit 單一事實來源（~/.omnikit/kit.yaml）與工作台套件管理核心。

回應跨家兩階段盲審（P0-2、P0-4、P1-8、P1-9、P1-10、P1-12、P2-1）：
1. 唯一寫入權威：GUI、精靈、CLI 統一透過 kit.patch() 寫入 ~/.omnikit/kit.yaml，
   具備跨行程排他鎖（locks/kit.lock）、rev 樂觀鎖、未知鍵完整保留，並在同把鎖內鏡像寫入 profile.json。
2. 純讀取零副作用：kit.load() 在檔案不存在時只回傳記憶體預設結構（rev=0），絕不在 -WhatIf 或 --check 時偷寫檔案。
3. 三方漂移偵測（state/applied.json）：比對「意圖（kit.yaml）」、「上次套用指紋（applied.json）」、「即時現況」，
   區分「尚未套用」與「使用者外部手改」；支援 adopt（收進設定）、restore（還原面板設定）、snooze（暫緩 7 天）。
4. 精選工作台套件目錄、Context 預算價目表與本機鎖定版本外掛啟停器：
   marketplace 一律指向本機鎖定版本（~/.omnikit/current），對全部設定目錄同步啟用與停用，離線時優雅標記「待連網再裝」。

用法：
  uv run engine/scripts/kit.py show [--json]
  uv run engine/scripts/kit.py check [--json]
  uv run engine/scripts/kit.py set-profile <名稱>
  uv run engine/scripts/kit.py toggle <tool_id> --tier <resident|on_demand|disabled> [--json]
  uv run engine/scripts/kit.py drift [--resolve <id> --action <adopt|restore|snooze>] [--json]
  uv run engine/scripts/kit.py dump [--out <檔案>]
  uv run engine/scripts/kit.py next [--refresh] [--json] [--gc-dry-run] [--register-mainline <專案> <thread_id>]
  uv run engine/scripts/kit.py --selftest
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import edition
import file_lock
import homes
import profiles
import statedir
from fsretry import retry

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_VERSION = 1
KIT_HEADER = (
    "# ~/.omnikit/kit.yaml — 由 OmniKit 控制面板與 CLI 統一管理（單一事實來源）\n"
    "# 可手動編輯，但 YAML 註解在下次寫入時會重新排版；備註請寫在 notes 欄位。\n"
)

# 開場 Context 成本估算表（token 數；0 代表按需讀取不占開場常駐額度）
# 分母基準：200,000 tokens（5% = 10,000 tokens 轉黃提醒，10% = 20,000 tokens 轉紅警告）
CONTEXT_WINDOW_REF = 200_000
WARN_TOKENS = 10_000
DANGER_TOKENS = 20_000

BUILTIN_COSTS = {
    "baseline_rules": {"claude-code": 1350, "codex": 1350, "antigravity": 1350},
    "core_skills": {"claude-code": 620, "codex": 620, "antigravity": 620},
    "chrome-devtools-mcp": {"claude-code": 280, "codex": 1850, "antigravity": 1850},
}

TOOL_COSTS: dict[str, dict[str, int]] = {
    "chrome-devtools-mcp": {"claude-code": 280, "codex": 1850, "antigravity": 1850},
    "gitleaks": {"claude-code": 0, "codex": 0, "antigravity": 0},
    "frontend-design": {"claude-code": 140, "codex": 140, "antigravity": 140},
    "skill-creator": {"claude-code": 140, "codex": 0, "antigravity": 140},
    "claude-code-setup": {"claude-code": 120, "codex": 0, "antigravity": 0},
    "impeccable": {"claude-code": 180, "codex": 180, "antigravity": 180},
    "bmad": {"claude-code": 320, "codex": 320, "antigravity": 320},
    "mattpocock-skills": {"claude-code": 7, "codex": 7, "antigravity": 7},
    "rea": {"claude-code": 260, "codex": 1400, "antigravity": 1400},
    "deja-vu": {"claude-code": 0, "codex": 0, "antigravity": 0},
    "exa": {"claude-code": 220, "codex": 950, "antigravity": 950},
    "t3-code": {"claude-code": 0, "codex": 0, "antigravity": 0},
}

# L1 / L2 免金鑰開箱預設勾選清單（status 皆為 default 且無須外部 API Key）
DEFAULT_ENABLED_TOOLS = (
    "chrome-devtools-mcp",
    "gitleaks",
    "frontend-design",
    "skill-creator",
    "claude-code-setup",
)

NEEDS_API_KEY = {"exa": "EXA_API_KEY"}

MANUAL_INSTALL_HINTS: dict[str, str] = {
    "gitleaks": "winget install Gitleaks.Gitleaks",
    "impeccable": "npx skills add pbakaus/impeccable",
    "bmad": "npx bmad-method install",
    "mattpocock-skills": "只選裝 bbadaa63 的 pr（自動）與 grilling（純手動），依 data/tools/mattpocock-skills.yaml 套用兩項設定，勿裝整包。",
    "deja-vu": "gh release download -R vshulcz/deja-vu",
    "t3-code": "前往 https://t3.codes 下載安裝桌面版",
    "exa": "設定環境變數 EXA_API_KEY 後於終端機登記 MCP",
}


CODEX_VALID_VERBOSITIES = frozenset({"low", "medium", "high"})
OUTPUT_BUDGET_MODES = frozenset({"off", "log", "enforce"})
DEFAULT_OUTPUT_BUDGET: dict[str, Any] = {
    "native_concise": True,
    "claude_output_style": "Concise",
    "codex_model_verbosity": "low",
    "mode": "log",
}
DEFAULT_HOOKS: dict[str, bool] = {
    "warroom_hook": True,
    "home_watch": True,
}
_OFF_TOKENS = frozenset({"0", "off", "false", "no", "none"})
_ON_TOKENS = frozenset({"1", "on", "true", "yes"})


def normalize_done_check(val: Any) -> str:
    """正規化 done_check 設定值（處理 YAML 無引號 off 被讀成 False 的情況，預設為 log）。"""
    if val is False:
        return "off"
    if val is True or val is None:
        return "log"
    s = str(val).strip().lower()
    if s in ("0", "off", "false", "no"):
        return "off"
    if s == "block":
        return "block"
    return "log"


def _normalize_output_budget_mode(val: Any) -> str:
    if val is False:
        return "off"
    if val is True or val is None:
        return "log"
    s = str(val).strip().lower()
    if s in ("0", "off", "false", "no"):
        return "off"
    if s in ("enforce", "block"):
        return "enforce"
    return "log"


def _normalize_optional_style(val: Any, default: str | None) -> str | None:
    if val is None or val is False:
        return None
    if val is True:
        return default
    s = str(val).strip()
    if not s or s.lower() in _OFF_TOKENS:
        return None
    return s


def _normalize_codex_verbosity(val: Any, default: str | None) -> str | None:
    raw = _normalize_optional_style(val, default)
    if raw is None:
        return None
    low = raw.lower()
    return low if low in CODEX_VALID_VERBOSITIES else None


def normalize_output_budget(val: Any) -> dict[str, Any]:
    """正規化 kit.yaml 中 profile.output_budget 設定，確保非法值絕不會寫入三家原生設定檔。"""
    if val is False or (isinstance(val, str) and val.strip().lower() in _OFF_TOKENS):
        return {
            "native_concise": False,
            "claude_output_style": None,
            "codex_model_verbosity": None,
            "mode": "off",
        }
    if not isinstance(val, dict):
        return dict(DEFAULT_OUTPUT_BUDGET)
    raw_nc = val.get("native_concise", DEFAULT_OUTPUT_BUDGET["native_concise"])
    if isinstance(raw_nc, bool):
        native_concise = raw_nc
    elif isinstance(raw_nc, str):
        low = raw_nc.strip().lower()
        native_concise = low not in _OFF_TOKENS
    else:
        native_concise = bool(raw_nc) if raw_nc is not None else True
    claude_style = (
        _normalize_optional_style(val["claude_output_style"], DEFAULT_OUTPUT_BUDGET["claude_output_style"])
        if "claude_output_style" in val
        else DEFAULT_OUTPUT_BUDGET["claude_output_style"]
    )
    codex_verb = (
        _normalize_codex_verbosity(val["codex_model_verbosity"], DEFAULT_OUTPUT_BUDGET["codex_model_verbosity"])
        if "codex_model_verbosity" in val
        else DEFAULT_OUTPUT_BUDGET["codex_model_verbosity"]
    )
    mode = _normalize_output_budget_mode(val.get("mode", DEFAULT_OUTPUT_BUDGET["mode"]))
    return {
        "native_concise": native_concise,
        "claude_output_style": claude_style,
        "codex_model_verbosity": codex_verb,
        "mode": mode,
    }


def output_budget_settings(state: Path | None = None, *, environ: dict[str, str] | None = None) -> dict[str, Any]:
    """純讀取目前 active_profile 的輸出預算有效設定（支援環境變數覆寫，零副作用不寫檔）。
    回傳欄位：native_concise、claude_output_style、codex_model_verbosity、mode。
    當 native_concise 為 False 時，claude_output_style 與 codex_model_verbosity 有效值一律為 None。"""
    doc = load(state)
    act = str(doc.get("active_profile") or "default")
    pspec = (doc.get("profiles") or {}).get(act) or {}
    cfg = normalize_output_budget(pspec.get("output_budget"))
    env = os.environ if environ is None else environ
    if "OMNIKIT_NATIVE_CONCISE" in env:
        raw_nc = str(env["OMNIKIT_NATIVE_CONCISE"]).strip().lower()
        if raw_nc in _OFF_TOKENS:
            cfg["native_concise"] = False
        elif raw_nc in _ON_TOKENS:
            cfg["native_concise"] = True
    if "OMNIKIT_CLAUDE_OUTPUT_STYLE" in env:
        cfg["claude_output_style"] = _normalize_optional_style(
            env["OMNIKIT_CLAUDE_OUTPUT_STYLE"], DEFAULT_OUTPUT_BUDGET["claude_output_style"]
        )
    if "OMNIKIT_CODEX_MODEL_VERBOSITY" in env:
        cfg["codex_model_verbosity"] = _normalize_codex_verbosity(
            env["OMNIKIT_CODEX_MODEL_VERBOSITY"], DEFAULT_OUTPUT_BUDGET["codex_model_verbosity"]
        )
    if "OMNIKIT_OUTPUT_BUDGET" in env:
        cfg["mode"] = _normalize_output_budget_mode(env["OMNIKIT_OUTPUT_BUDGET"])
    if not cfg["native_concise"]:
        cfg["claude_output_style"] = None
        cfg["codex_model_verbosity"] = None
    return cfg


def _normalize_hook_flag(val: Any, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        if val == 0:
            return False
        if val == 1:
            return True
        return default
    if isinstance(val, str):
        low = val.strip().lower()
        if low in _OFF_TOKENS:
            return False
        if low in _ON_TOKENS:
            return True
    return default


def normalize_hooks(val: Any) -> dict[str, bool]:
    """正規化 kit.yaml 中 profile.hooks 開關（warroom_hook／home_watch），支援純量 off／false／0 簡寫。"""
    if isinstance(val, bool):
        return {k: val for k in DEFAULT_HOOKS}
    if isinstance(val, int):
        if val == 0:
            return {k: False for k in DEFAULT_HOOKS}
        if val == 1:
            return {k: True for k in DEFAULT_HOOKS}
        return dict(DEFAULT_HOOKS)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in _OFF_TOKENS:
            return {k: False for k in DEFAULT_HOOKS}
        if low in _ON_TOKENS:
            return {k: True for k in DEFAULT_HOOKS}
        return dict(DEFAULT_HOOKS)
    if not isinstance(val, dict):
        return dict(DEFAULT_HOOKS)
    return {
        k: _normalize_hook_flag(val.get(k), default)
        for k, default in DEFAULT_HOOKS.items()
    }


def _merge_hooks_for_storage(existing: Any, patch_val: Any = None, *, has_patch: bool = False) -> dict[str, Any]:
    """保留既有與補丁中的未知 hooks 鍵，僅將已知鍵正規化為布林值，避免寫回時丟失未知欄位。"""
    known = normalize_hooks(existing)
    unknowns: dict[str, Any] = {}
    if isinstance(existing, dict):
        for k, v in existing.items():
            if k not in DEFAULT_HOOKS:
                unknowns[k] = copy.deepcopy(v)
    if not has_patch:
        out: dict[str, Any] = {}
        if isinstance(existing, dict):
            for k, v in existing.items():
                out[k] = known[k] if k in DEFAULT_HOOKS else copy.deepcopy(v)
        for k, v in known.items():
            out.setdefault(k, v)
        return out
    if isinstance(patch_val, dict):
        out = {}
        if isinstance(existing, dict):
            for k, v in existing.items():
                out[k] = known[k] if k in DEFAULT_HOOKS else copy.deepcopy(v)
        for k, v in known.items():
            out.setdefault(k, v)
        for k, v in patch_val.items():
            if k in DEFAULT_HOOKS:
                out[k] = _normalize_hook_flag(v, DEFAULT_HOOKS[k])
            else:
                out[k] = copy.deepcopy(v)
        return out
    patched_known = normalize_hooks(patch_val)
    return {**unknowns, **patched_known}


def hook_toggles(state: Path | None = None, *, environ: dict[str, str] | None = None) -> dict[str, bool]:
    """純讀取目前 active_profile 的 hook 啟停設定（環境變數優先於 kit.yaml，零寫入）。"""
    doc = load(state)
    act = str(doc.get("active_profile") or "default")
    pspec = (doc.get("profiles") or {}).get(act) or {}
    cfg = normalize_hooks(pspec.get("hooks"))
    env = os.environ if environ is None else environ
    for key, env_name in (("warroom_hook", "OMNIKIT_WARROOM_HOOK"), ("home_watch", "OMNIKIT_HOME_WATCH")):
        raw = str(env.get(env_name, "") or "").strip().lower()
        if raw in _OFF_TOKENS:
            cfg[key] = False
        elif raw in _ON_TOKENS:
            cfg[key] = True
    return cfg


def normalize_agent_ids(works_with: list[str] | None) -> list[str]:
    """將工具卡的 works_with（如 claude）統一對齊為 installed_agents 代號（claude-code、codex、antigravity），修 P0-1。"""
    mapping = {
        "claude": "claude-code",
        "claude-code": "claude-code",
        "codex": "codex",
        "antigravity": "antigravity",
        "agy": "antigravity",
    }
    out: list[str] = []
    for raw in works_with or ["claude-code", "codex", "antigravity"]:
        mapped = mapping.get(str(raw).strip().lower(), str(raw).strip().lower())
        if mapped and mapped not in out:
            out.append(mapped)
    return out


def resolve_install_mechanism(tid: str, tool_doc: dict[str, Any]) -> dict[str, str]:
    """回傳工作台工具的真實安裝機制分類（auto_mcp / auto_plugin / manual），杜絕假啟用誤導（修 M-P1-2）。"""
    if tid == "chrome-devtools-mcp":
        return {"mode": "auto_mcp", "badge": "一鍵啟停 MCP", "manual_hint": ""}
    if str(tool_doc.get("status") or "") == "default" and bool(tool_doc.get("plugin")):
        return {"mode": "auto_plugin", "badge": "一鍵安裝外掛", "manual_hint": ""}
    hint = MANUAL_INSTALL_HINTS.get(tid) or f"請參閱 {tool_doc.get('url') or '工具官方文件'} 手動安裝"
    return {"mode": "manual", "badge": "記錄偏好（需手動裝）", "manual_hint": hint}

GOAL_PRESETS: dict[str, dict[str, Any]] = {
    "fullstack-app": {
        "id": "fullstack-app",
        "name": "做網站、介面或實用小工具",
        "summary": "預載瀏覽器實測、前端設計、防假完工驗收與金鑰檢查",
        "domains": ["software-dev"],
        "tools": ["chrome-devtools-mcp", "gitleaks", "frontend-design", "skill-creator", "claude-code-setup"],
    },
    "data-automation": {
        "id": "data-automation",
        "name": "跑數據分析、圖表或自動化腳本",
        "summary": "重視數值單位、來源可重現與真實執行輸出驗證",
        "domains": ["data-science", "software-dev"],
        "tools": ["chrome-devtools-mcp", "gitleaks", "skill-creator"],
    },
    "research-docs": {
        "id": "research-docs",
        "name": "查業界資料、比較方案與寫報告",
        "summary": "啟用多管道飽和調研、證據核實與結構化交接",
        "domains": ["research"],
        "tools": ["chrome-devtools-mcp", "gitleaks"],
    },
    "minimal-safe": {
        "id": "minimal-safe",
        "name": "極簡安全底座（只開護欄與核心技能）",
        "summary": "最省開場額度，保留安全護欄、防假完工與本機狀態板",
        "domains": ["software-dev"],
        "tools": ["gitleaks"],
    },
}


class RevConflictError(ValueError):
    """kit.yaml 的 rev 與預期不符（樂觀鎖衝突）。"""


def kit_path(state: Path | None = None) -> Path:
    base = state if state is not None else statedir.state_dir()
    return base / "kit.yaml"


def applied_path(state: Path | None = None) -> Path:
    base = state if state is not None else statedir.state_dir()
    return base / "state" / "applied.json"


@contextlib.contextmanager
def kit_lock(state: Path | None = None):
    """跨行程與跨執行緒排他鎖；同一執行緒內具備可重入保護，防止 resolve_drift -> profiles.apply -> sync_profile_choice 自死結（修 PR #12 P1-B）。"""
    base = state if state is not None else statedir.state_dir()
    with file_lock.reentrant_file_lock(base / "locks" / "kit.lock"):
        yield


def _atomic_write_bytes(path: Path, data: bytes) -> bool:
    if path.is_file() and retry(path.read_bytes) == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".kit-tmp-", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        retry(os.replace, tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return True


def default_profile_spec() -> dict[str, Any]:
    return {
        "preset": ["fullstack-app"],
        "tools": {tid: {"tier": "resident"} for tid in DEFAULT_ENABLED_TOOLS},
        "done_check": "log",
        "output_budget": dict(DEFAULT_OUTPUT_BUDGET),
        "hooks": dict(DEFAULT_HOOKS),
        "overrides": {},
        "notes": "",
    }


def _default_doc(active_profile: str = "default") -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "rev": 0,
        "active_profile": active_profile,
        "onboarding_completed": active_profile != "default",
        "profiles": {
            active_profile: default_profile_spec(),
        },
        "machine": {
            "server": {"mode": "on_demand", "port": 3780, "autostart": False},
            "status": {"mode": "local", "remote": None, "auto_push": False},
            "budget": {"claude-code": WARN_TOKENS, "codex": WARN_TOKENS, "antigravity": WARN_TOKENS},
        },
    }


def load(state: Path | None = None) -> dict[str, Any]:
    """純讀取 ~/.omnikit/kit.yaml，檔案不存在時回傳記憶體預設結構（絕不寫檔）。"""
    base = state if state is not None else statedir.state_dir()
    p = kit_path(base)
    legacy_prof = profiles.chosen(base) or "default"
    if not p.is_file():
        doc = _default_doc(legacy_prof)
        doc["_exists"] = False
        return doc
    try:
        raw = retry(p.read_bytes).decode("utf-8-sig")
        parsed = yaml.safe_load(raw)
    except (OSError, UnicodeError, yaml.YAMLError):
        doc = _default_doc(legacy_prof)
        doc["_exists"] = False
        doc["_corrupt"] = True
        return doc
    if not isinstance(parsed, dict):
        doc = _default_doc(legacy_prof)
        doc["_exists"] = False
        doc["_corrupt"] = True
        return doc

    base_def = _default_doc(str(parsed.get("active_profile") or legacy_prof))
    merged = copy.deepcopy(parsed)
    merged.setdefault("schema", SCHEMA_VERSION)
    merged.setdefault("rev", 0)
    if not merged.get("active_profile"):
        merged["active_profile"] = legacy_prof
    merged.setdefault("onboarding_completed", merged["active_profile"] != "default")
    if not isinstance(merged.get("profiles"), dict):
        merged["profiles"] = {}
    act = str(merged["active_profile"])
    if act not in merged["profiles"] or not isinstance(merged["profiles"][act], dict):
        merged["profiles"][act] = default_profile_spec()
    else:
        pspec = merged["profiles"][act]
        pspec.setdefault("preset", ["fullstack-app"])
        if not isinstance(pspec.get("tools"), dict):
            pspec["tools"] = {tid: {"tier": "resident"} for tid in DEFAULT_ENABLED_TOOLS}
        pspec["done_check"] = normalize_done_check(pspec.get("done_check", "log"))
        pspec["output_budget"] = normalize_output_budget(pspec.get("output_budget"))
        pspec["hooks"] = _merge_hooks_for_storage(pspec.get("hooks"))
        pspec.setdefault("overrides", {})
        pspec.setdefault("notes", "")

    if not isinstance(merged.get("machine"), dict):
        merged["machine"] = base_def["machine"]
    else:
        for subk, subv in base_def["machine"].items():
            if not isinstance(merged["machine"].get(subk), dict):
                merged["machine"][subk] = copy.deepcopy(subv)
            else:
                for k2, v2 in subv.items():
                    merged["machine"][subk].setdefault(k2, copy.deepcopy(v2))
    merged["_exists"] = True
    return merged


class _NoAliasSafeDumper(yaml.SafeDumper):
    """避免 PyYAML 在寫回共用 dict 時產生 &id001／*id001 錨點別名，確保純標準庫 hook 解析器穩定讀回。"""

    def ignore_aliases(self, data: Any) -> bool:
        return True


def save_unlocked(state: Path, doc: dict[str, Any], *, expected_rev: int | None = None,
                  mirror_profile: bool = True) -> dict[str, Any]:
    """在已持有 kit_lock 的情況下寫入 kit.yaml 並鏡像更新 profile.json（保留未知鍵；原檔損壞時自動先備份 .bak）。"""
    cur = load(state)
    kp = kit_path(state)
    if cur.get("_corrupt") and kp.is_file():
        bak_path = Path(f"{kp}.bak")
        try:
            _atomic_write_bytes(bak_path, retry(kp.read_bytes))
        except OSError:
            pass
    cur_schema = int(cur.get("schema") or SCHEMA_VERSION)
    if cur_schema > SCHEMA_VERSION:
        raise ValueError(f"kit.yaml 的 schema 版本（{cur_schema}）比目前程式（{SCHEMA_VERSION}）新，拒絕覆寫以免遺失設定")
    cur_rev = int(cur.get("rev") or 0)
    if expected_rev is not None and expected_rev != cur_rev:
        raise RevConflictError(f"設定已被其他視窗或指令更新（目前 rev={cur_rev}，送出 rev={expected_rev}），請重新整理後再套用")

    clean = {k: v for k, v in copy.deepcopy(doc).items() if not str(k).startswith("_")}
    clean["schema"] = SCHEMA_VERSION
    clean["rev"] = cur_rev + 1
    active = str(clean.get("active_profile") or "default").strip() or "default"
    clean["active_profile"] = active

    dumped = KIT_HEADER + yaml.dump(
        clean, Dumper=_NoAliasSafeDumper, allow_unicode=True, sort_keys=False, width=120
    )
    _atomic_write_bytes(kp, dumped.replace("\r\n", "\n").encode("utf-8"))

    if mirror_profile:
        prof_file = state / "profile.json"
        if active != "default" or clean.get("onboarding_completed") or prof_file.exists():
            prof_bytes = (json.dumps({"profile": active}, ensure_ascii=False) + "\n").encode("utf-8")
            _atomic_write_bytes(prof_file, prof_bytes)

    clean["_exists"] = True
    return clean


def _patch_in_lock(
    base: Path,
    *,
    active_profile: str | None = None,
    onboarding_completed: bool | None = None,
    profile_patch: dict[str, Any] | None = None,
    machine_patch: dict[str, Any] | None = None,
    expected_rev: int | None = None,
    mirror_profile: bool = True,
) -> dict[str, Any]:
    doc = load(base)
    if active_profile is not None:
        if not profiles.NAME.match(active_profile):
            raise ValueError(f"profile 名稱只能用小寫英數與 -：{active_profile}")
        doc["active_profile"] = active_profile
    act = str(doc["active_profile"])
    if act not in doc["profiles"] or not isinstance(doc["profiles"][act], dict):
        doc["profiles"][act] = default_profile_spec()
    if onboarding_completed is not None:
        doc["onboarding_completed"] = bool(onboarding_completed)
    if profile_patch:
        target_p = doc["profiles"][act]
        for k, v in profile_patch.items():
            if k == "tools" and isinstance(v, dict) and isinstance(target_p.get("tools"), dict):
                merged_t = dict(target_p["tools"])
                for tid, tspec in v.items():
                    if tspec is None:
                        merged_t.pop(tid, None)
                    elif isinstance(tspec, dict):
                        merged_t[tid] = {**(merged_t.get(tid) or {}), **tspec}
                target_p["tools"] = merged_t
            elif k == "done_check":
                target_p["done_check"] = normalize_done_check(v)
            elif k == "output_budget":
                if isinstance(v, dict):
                    merged_ob = {**normalize_output_budget(target_p.get("output_budget")), **v}
                    target_p["output_budget"] = normalize_output_budget(merged_ob)
                else:
                    target_p["output_budget"] = normalize_output_budget(v)
            elif k == "hooks":
                target_p["hooks"] = _merge_hooks_for_storage(target_p.get("hooks"), v, has_patch=True)
            else:
                target_p[k] = copy.deepcopy(v)
    if machine_patch:
        for mk, mv in machine_patch.items():
            if isinstance(mv, dict) and isinstance(doc["machine"].get(mk), dict):
                doc["machine"][mk].update(copy.deepcopy(mv))
            else:
                doc["machine"][mk] = copy.deepcopy(mv)
    return save_unlocked(base, doc, expected_rev=expected_rev, mirror_profile=mirror_profile)


def patch(
    state: Path | None = None,
    *,
    active_profile: str | None = None,
    onboarding_completed: bool | None = None,
    profile_patch: dict[str, Any] | None = None,
    machine_patch: dict[str, Any] | None = None,
    expected_rev: int | None = None,
    mirror_profile: bool = True,
) -> dict[str, Any]:
    """執行緒與跨行程安全的宣告式局部更新（保留所有未知鍵，同步鏡像 profile.json）。"""
    base = state if state is not None else statedir.state_dir()
    with kit_lock(base):
        return _patch_in_lock(
            base,
            active_profile=active_profile,
            onboarding_completed=onboarding_completed,
            profile_patch=profile_patch,
            machine_patch=machine_patch,
            expected_rev=expected_rev,
            mirror_profile=mirror_profile,
        )


def sync_profile_choice(state: Path, profile_name: str) -> None:
    """供 profiles.py --set / profile_new --apply / sync.py connect 統一寫入 active_profile。"""
    patch(
        state,
        active_profile=profile_name,
        onboarding_completed=True if profile_name != "default" else None,
    )


# ---------- 三方漂移偵測（applied.json） ----------

def load_applied(state: Path | None = None) -> dict[str, Any]:
    base = state if state is not None else statedir.state_dir()
    p = applied_path(base)
    if not p.is_file():
        return {"files": {}, "profile": None, "snoozed": {}, "adopted": []}
    try:
        doc = json.loads(retry(p.read_bytes).decode("utf-8-sig"))
        if isinstance(doc, dict):
            doc.setdefault("files", {})
            doc.setdefault("profile", None)
            doc.setdefault("snoozed", {})
            doc.setdefault("adopted", [])
            return doc
    except (OSError, ValueError):
        pass
    return {"files": {}, "profile": None, "snoozed": {}, "adopted": []}


def save_applied(state: Path | None = None, applied: dict[str, Any] | None = None) -> None:
    base = state if state is not None else statedir.state_dir()
    doc = applied or {"files": {}, "profile": None, "snoozed": {}}
    raw = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(applied_path(base), raw)


def _block_hash(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        txt = path.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        return None
    m = profiles.BLOCK.search(txt)
    if not m:
        return "MISSING_BLOCK"
    norm = m.group(0).replace("\r\n", "\n").strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def extra_rule_key(agent: str, folder: Path, home: Path) -> str:
    """回傳額外設定目錄受管規則區塊之穩定漂移追蹤鍵（家目錄下取相對路徑，跨槽取規範化雜湊）。"""
    try:
        rel = folder.resolve().relative_to(home.resolve()).as_posix()
        if rel and rel != "." and not rel.startswith(".."):
            return f"rule:{agent}:{rel}"
    except (OSError, ValueError):
        pass
    norm = os.path.normcase(str(homes.canonical(folder)))
    return f"rule:{agent}:@{hashlib.sha256(norm.encode('utf-8')).hexdigest()[:12]}"


def managed_rule_targets(
    home: Path | None = None,
    state: Path | None = None,
    environ: Any = None,
) -> list[tuple[str, str, Path]]:
    h = home if home is not None else Path.home()
    s = state if state is not None else statedir.state_dir()
    cfg_p = s / "config.json"
    agents = ["claude-code", "codex", "antigravity"]
    if cfg_p.is_file():
        try:
            agents = json.loads(cfg_p.read_text(encoding="utf-8-sig")).get("agents") or agents
        except (OSError, ValueError):
            pass
    out: list[tuple[str, str, Path]] = []
    if "claude-code" in agents and (h / ".claude").is_dir():
        out.append(("rule:claude-code", "Claude Code 全域規則區塊（~/.claude/CLAUDE.md）", h / ".claude" / "CLAUDE.md"))
    if "codex" in agents and (h / ".codex").is_dir():
        out.append(("rule:codex", "Codex 全域規則區塊（~/.codex/AGENTS.md）", h / ".codex" / "AGENTS.md"))
    if "antigravity" in agents and (h / ".gemini").is_dir():
        out.append(("rule:antigravity-shared", "Antigravity 共用規則區塊（~/.gemini/AGENTS.md）", h / ".gemini" / "AGENTS.md"))
        out.append(("rule:antigravity-personal", "Antigravity 個人規則區塊（~/.gemini/GEMINI.md）", h / ".gemini" / "GEMINI.md"))

    found = homes.discover(h, environ)
    seen_paths = {os.path.normcase(str(homes.canonical(p))) for _, _, p in out}
    for f in found:
        if not f.writable or not f.path.is_dir():
            continue
        if f.agent == "claude-code" and "claude-code" in agents:
            target = f.path / "CLAUDE.md"
            norm_t = os.path.normcase(str(homes.canonical(target)))
            if norm_t not in seen_paths:
                seen_paths.add(norm_t)
                out.append((extra_rule_key("claude-code", f.path, h), f"Claude Code 額外規則區塊（{target}）", target))
        elif f.agent == "codex" and "codex" in agents:
            target = f.path / "AGENTS.md"
            norm_t = os.path.normcase(str(homes.canonical(target)))
            if norm_t not in seen_paths:
                seen_paths.add(norm_t)
                out.append((extra_rule_key("codex", f.path, h), f"Codex 額外規則區塊（{target}）", target))
    return out


def record_applied_snapshot(
    state: Path | None = None,
    home: Path | None = None,
    *,
    preserve_keys: set[str] | None = None,
    reset_adopted: bool = False,
    environ: Any = None,
) -> dict[str, Any]:
    """記錄目前受管區塊與 profile 指紋至 applied.json；preserve_keys 內的目標保留舊指紋不覆蓋（供背景同步與保護外部手改用）。"""
    base = state if state is not None else statedir.state_dir()
    prev = load_applied(base)
    prev_files = prev.get("files") or {}
    keep = preserve_keys or set()
    kdoc = load(base)
    files_map: dict[str, str] = {}
    for key, _label, path in managed_rule_targets(home, base, environ=environ):
        if key in keep and key in prev_files:
            files_map[key] = prev_files[key]
            continue
        bh = _block_hash(path)
        if bh is not None:
            files_map[key] = bh
    updated = {
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "profile": kdoc.get("active_profile"),
        "kit_rev": kdoc.get("rev", 0),
        "files": files_map,
        "snoozed": {} if reset_adopted else (prev.get("snoozed") or {}),
        "adopted": [] if reset_adopted else list(prev.get("adopted") or []),
    }
    save_applied(base, updated)
    return updated


def _is_snoozed(snoozed: Any, key: str, today_iso: str) -> bool:
    if not isinstance(snoozed, dict):
        return False
    until = snoozed.get(key)
    return isinstance(until, str) and bool(until) and until > today_iso


def detect_drift(
    state: Path | None = None,
    home: Path | None = None,
    *,
    today: str | None = None,
    environ: Any = None,
) -> list[dict[str, Any]]:
    """三方比對偵測外部手改漂移（背景 sync 遇有漂移的項目應略過覆寫）。"""
    base = state if state is not None else statedir.state_dir()
    h = home if home is not None else Path.home()
    today_iso = today or datetime.now().date().isoformat()
    kdoc = load(base)
    app = load_applied(base)
    snoozed = app.get("snoozed")
    drifts: list[dict[str, Any]] = []

    # 1. 檢查 profile.json 與 kit.yaml 是否被外部改到不一致
    pfile_choice = profiles.chosen(base)
    if kdoc.get("_exists") and pfile_choice and pfile_choice != kdoc.get("active_profile"):
        did = "profile:active"
        if not _is_snoozed(snoozed, did, today_iso):
            drifts.append({
                "id": did,
                "kind": "profile",
                "title": f"設定檔 profile.json 被外部改為「{pfile_choice}」（控制面板記的是「{kdoc.get('active_profile')}」）",
                "observed": pfile_choice,
                "expected": kdoc.get("active_profile"),
            })

    # 2. 檢查受管規則區塊是否與上次套用指紋不同
    recorded_files = app.get("files") or {}
    for key, label, path in managed_rule_targets(h, base, environ=environ):
        prev_hash = recorded_files.get(key)
        if not prev_hash:
            continue
        cur_hash = _block_hash(path)
        if cur_hash is not None and cur_hash != prev_hash and not _is_snoozed(snoozed, key, today_iso):
            detail = "受管區塊已被移除" if cur_hash == "MISSING_BLOCK" else "受管區塊內容被外部手動修改"
            drifts.append({
                "id": key,
                "kind": "rule_block",
                "title": f"{label}：{detail}",
                "path": str(path),
                "observed": cur_hash,
                "expected": prev_hash,
            })
    return drifts


def drifted_rule_keys(
    state: Path | None = None,
    home: Path | None = None,
    *,
    environ: Any = None,
) -> set[str]:
    """回傳目前所有被外部手改過、或使用者已按「採用外部修改 (adopted)」的規則目標 key（背景與一般前景同步皆不覆寫）。"""
    base = state if state is not None else statedir.state_dir()
    h = home if home is not None else Path.home()
    app = load_applied(base)
    recorded_files = app.get("files") or {}
    out: set[str] = {str(x) for x in (app.get("adopted") or []) if str(x).startswith("rule:")}
    for key, _label, path in managed_rule_targets(h, base, environ=environ):
        prev_hash = recorded_files.get(key)
        if not prev_hash:
            continue
        cur_hash = _block_hash(path)
        if cur_hash is not None and cur_hash != prev_hash:
            out.add(key)
    return out


def resolve_drift(
    drift_id: str,
    action: str,
    *,
    state: Path | None = None,
    home: Path | None = None,
    repo_root: Path = ROOT,
    environ: Any = None,
) -> dict[str, Any]:
    """處理漂移橫幅三選一：adopt（採用現況並持續保護）／restore（僅還原該目標成面板設定）／snooze（暫緩 7 天）。"""
    base = state if state is not None else statedir.state_dir()
    h = home if home is not None else Path.home()
    if action not in ("adopt", "restore", "snooze"):
        raise ValueError(f"不支援的漂移處理動作：{action}")

    with kit_lock(base):
        app = load_applied(base)
        if action == "snooze":
            until = (datetime.now().date() + timedelta(days=7)).isoformat()
            app.setdefault("snoozed", {})[drift_id] = until
            save_applied(base, app)
            return {"ok": True, "id": drift_id, "action": "snooze", "snoozed_until": until}

        if drift_id == "profile:active":
            pfile_choice = profiles.chosen(base) or "default"
            if action == "adopt":
                _patch_in_lock(base, active_profile=pfile_choice)
                record_applied_snapshot(base, h, preserve_keys=drifted_rule_keys(base, h, environ=environ), environ=environ)
                return {"ok": True, "id": drift_id, "action": "adopt", "active_profile": pfile_choice}
            kdoc = load(base)
            want_p = str(kdoc.get("active_profile") or "default")
            _patch_in_lock(base, active_profile=want_p)
            if homes.is_real_home(h) and environ is None:
                profiles.apply(repo_root / "data", base, wanted=want_p)
            else:
                # 隔離家目錄：規則只寫進 h；不帶 paths 會落到 profiles.RULES（真家目錄）與真環境找到的其他帳號
                profiles.apply(
                    repo_root / "data",
                    base,
                    paths={
                        "claude-code": h / ".claude" / "CLAUDE.md",
                        "codex": h / ".codex" / "AGENTS.md",
                        "antigravity": h / ".gemini" / "GEMINI.md",
                    },
                    wanted=want_p,
                    claude_extra=[d / "CLAUDE.md" for d in homes.extra("claude-code", h, environ)],
                    codex_extra=[d / "AGENTS.md" for d in homes.extra("codex", h, environ)],
                )
            record_applied_snapshot(base, h, preserve_keys=drifted_rule_keys(base, h, environ=environ), environ=environ)
            return {"ok": True, "id": drift_id, "action": "restore", "active_profile": want_p}

        if drift_id.startswith("rule:"):
            targets = {k: p for k, _, p in managed_rule_targets(h, base, environ=environ)}
            target_path = targets.get(drift_id)
            if action == "adopt":
                if target_path:
                    bh = _block_hash(target_path)
                    if bh:
                        app.setdefault("files", {})[drift_id] = bh
                adopted_set = set(app.get("adopted") or [])
                adopted_set.add(drift_id)
                app["adopted"] = sorted(adopted_set)
                app.get("snoozed", {}).pop(drift_id, None)
                save_applied(base, app)
                return {"ok": True, "id": drift_id, "action": "adopt"}

            # restore：僅單獨還原指定的這一個規則檔，不連坐改寫其他家或其他帳號目錄的手改區塊（修盲審 P1-2 與 SY-06）
            kdoc = load(base)
            want_p = str(kdoc.get("active_profile") or "default")
            agent_for_key = {
                "rule:claude-code": "claude-code",
                "rule:codex": "codex",
                "rule:antigravity-shared": "antigravity",
                "rule:antigravity-personal": "antigravity",
            }.get(drift_id)
            if not agent_for_key and target_path is not None:
                if drift_id.startswith("rule:claude-code:"):
                    agent_for_key = "claude-code"
                elif drift_id.startswith("rule:codex:"):
                    agent_for_key = "codex"
            if not agent_for_key:
                raise ValueError(f"未知的規則目標：{drift_id}")
            is_extra_rule = drift_id.startswith(("rule:claude-code:", "rule:codex:"))
            paths: dict[str, Path | None] = {
                "claude-code": None if (is_extra_rule and agent_for_key == "claude-code") else (h / ".claude" / "CLAUDE.md"),
                "codex": None if (is_extra_rule and agent_for_key == "codex") else (h / ".codex" / "AGENTS.md"),
                "antigravity": h / ".gemini" / "GEMINI.md",
            }
            profiles.apply(
                repo_root / "data", base, paths=paths, wanted=want_p,
                agents=[agent_for_key], take_over=True,
                claude_extra=[target_path] if (is_extra_rule and agent_for_key == "claude-code" and target_path is not None) else [],
                codex_extra=[target_path] if (is_extra_rule and agent_for_key == "codex" and target_path is not None) else [],
            )
            app["adopted"] = [x for x in (app.get("adopted") or []) if x != drift_id]
            app.get("snoozed", {}).pop(drift_id, None)
            if target_path:
                bh = _block_hash(target_path)
                if bh:
                    app.setdefault("files", {})[drift_id] = bh
            save_applied(base, app)
            return {"ok": True, "id": drift_id, "action": "restore"}

    raise ValueError(f"找不到漂移項目：{drift_id}")


# ---------- 工作台目錄、Context 預算與一鍵啟停 ----------

def infer_trust_badge(tool_doc: dict[str, Any]) -> dict[str, str]:
    explicit = tool_doc.get("trust")
    status = tool_doc.get("status") or "pending"
    if explicit == "builtin":
        return {"id": "builtin", "label": "內建防護"}
    if explicit == "custom" or tool_doc.get("private"):
        return {"id": "custom", "label": "本機自訂"}
    if explicit == "curated" or status in ("default", "trial", "on_demand"):
        return {"id": "curated", "label": "實測精選"}
    return {"id": "community", "label": "社群觀察"}


def infer_layer(tid: str, status: str) -> str:
    if tid in ("chrome-devtools-mcp", "gitleaks"):
        return "L1"
    if status == "trial":
        return "L4"
    if tid in DEFAULT_ENABLED_TOOLS and tid not in NEEDS_API_KEY:
        return "L2"
    return "L3"


def compute_context_budget(enabled_tool_ids: list[str] | set[str]) -> dict[str, Any]:
    """計算三家 Agent 開場常駐 Context token 估算與預算狀態。"""
    enabled = set(enabled_tool_ids)
    agents = ("claude-code", "codex", "antigravity")
    totals = {a: BUILTIN_COSTS["baseline_rules"][a] + BUILTIN_COSTS["core_skills"][a] for a in agents}
    for tid in enabled:
        cost = TOOL_COSTS.get(tid)
        if cost:
            for a in agents:
                totals[a] += int(cost.get(a, 0))
    summary = {}
    for a in agents:
        tok = totals[a]
        pct = round((tok / CONTEXT_WINDOW_REF) * 100, 2)
        level = "danger" if tok >= DANGER_TOKENS else ("warn" if tok >= WARN_TOKENS else "ok")
        summary[a] = {
            "tokens": tok,
            "percent_of_200k": pct,
            "level": level,
            "warn_at": WARN_TOKENS,
            "danger_at": DANGER_TOKENS,
        }
    return summary


def build_workbench_catalog(
    state: Path | None = None,
    data_dir: Path | None = None,
    *,
    project_files: list[str] | None = None,
    available_agents: set[str] | None = None,
    require_valid: bool = False,
    for_advice: bool = False,
) -> dict[str, Any]:
    """整合名冊與 kit.yaml 狀態，產出前端工作台商店與開箱精靈需要的精選卡片清單。"""
    base = state if state is not None else statedir.state_dir()
    ddir = data_dir if data_dir is not None else (ROOT / "data")
    import validate as validate_mod

    _errs, roster = validate_mod.check(ddir, state=base, private=True)
    if require_valid and _errs:
        raise ValueError("名冊驗證失敗，保留上次的工具建議。請先執行 validate.py。")
    kdoc = load(base)
    act = str(kdoc.get("active_profile") or "default")
    pspec = (kdoc.get("profiles") or {}).get(act) or default_profile_spec()
    tool_choices: dict[str, dict[str, Any]] = pspec.get("tools") or {}

    slots_by_id = {s["id"]: s for s in roster.get("slots") or []}
    pfiles = {f.lower() for f in (project_files or [])}
    # 自訂 --repo-root 可能只有工具卡。舊名冊保持可用，不混入別的倉庫的推薦規則。
    policy_file = ddir / "tool-selection.yaml"
    policy = yaml.safe_load(policy_file.read_text(encoding="utf-8-sig")) if policy_file.exists() else {}
    if not isinstance(policy, dict):
        raise TypeError("工具比對規則格式不符")
    relevant = {slot: pattern for slot, patterns in policy.get("project_files", {}).items()
                for pattern in patterns if any(fnmatchcase(name, pattern) for name in pfiles)}
    if available_agents is not None:
        relevant.update(dict.fromkeys(policy.get("always", []), ""))

    items: list[dict[str, Any]] = []
    enabled_ids: list[str] = []
    for tid, doc in sorted((roster.get("tools") or {}).items()):
        st = str(doc.get("status") or "pending")
        if st not in ("default", "trial", "on_demand"):
            continue
        layer = infer_layer(tid, st)
        choice = tool_choices.get(tid)
        if isinstance(choice, dict) and choice.get("tier"):
            tier = str(choice["tier"])
        else:
            tier = "resident" if tid in DEFAULT_ENABLED_TOOLS and tid not in NEEDS_API_KEY else "disabled"
        enabled = tier in ("resident", "on_demand")
        if enabled:
            enabled_ids.append(tid)

        rec_reason = ""
        for slot in doc.get("slots") or []:
            if slot in relevant:
                marker = relevant[slot]
                rec_reason = f"專案有 {marker}，適合檢查這項需求" if marker else "提交前檢查是否誤放機密"
                break
        costs = TOOL_COSTS.get(tid) or {"claude-code": 0, "codex": 0, "antigravity": 0}
        mech = resolve_install_mechanism(tid, doc)
        raw_works = doc.get("works_with") or ["claude", "codex", "antigravity"]
        compatible = normalize_agent_ids(raw_works)
        disabled = isinstance(choice, dict) and choice.get("tier") == "disabled"
        if disabled or (available_agents is not None and not available_agents.intersection(compatible)):
            rec_reason = ""
        items.append({
            "slots": list(doc.get("slots") or []),
            "decided_at": str(doc.get("decided_at") or ""),
            "id": tid,
            "name": doc.get("name") or tid,
            "kind": doc.get("kind") or "tool",
            "status": st,
            "layer": layer,
            "tier": tier,
            "enabled": enabled,
            "default_checked": tid in DEFAULT_ENABLED_TOOLS and tid not in NEEDS_API_KEY,
            "needs_key": NEEDS_API_KEY.get(tid),
            "trust": infer_trust_badge(doc),
            "works_with": raw_works,
            "compatible_agents": compatible,
            "has_plugin": bool(doc.get("plugin")),
            "install_mode": mech["mode"],
            "install_badge": mech["badge"],
            "manual_hint": mech["manual_hint"],
            "slot_names": [slots_by_id[s]["name"] for s in (doc.get("slots") or []) if s in slots_by_id],
            "summary": doc.get("reason") or "",
            "trigger_when": doc.get("trigger_when") or "",
            "trial_until": doc.get("trial_until") or "",
            "url": doc.get("url") or "",
            "context_cost": costs,
            "recommended_reason": rec_reason,
        })

    layer_order = {"L1": 0, "L2": 1, "L3": 2, "L4": 3}
    items.sort(key=lambda x: (layer_order.get(x["layer"], 9), 0 if x["enabled"] else 1, x["name"].lower()))
    return {
        "active_profile": act,
        "rev": kdoc.get("rev", 0),
        "onboarding_completed": bool(kdoc.get("onboarding_completed")),
        "done_check": normalize_done_check(pspec.get("done_check", "log")),
        "presets": list(GOAL_PRESETS.values()),
        "items": items,
        "budget": compute_context_budget(enabled_ids),
        **({"policy": policy, "cards": roster["tools"], "slots": slots_by_id,
            "agents": available_agents, "relevant": relevant,
            "off": {k for k, v in tool_choices.items() if isinstance(v, dict) and v.get("tier") == "disabled"}}
           if for_advice else {}),
    }


def apply_tool_toggle(
    tool_id: str,
    tier: str,
    *,
    state: Path | None = None,
    home: Path | None = None,
    repo_root: Path = ROOT,
    runner=None,
    record_consent: bool = True,
    advice_only: bool = False,
) -> dict[str, Any]:
    """更新 kit.yaml 內的單項工具狀態，並實際對本機已安裝的 Agent 同步啟用或停用（指向本機鎖定版本 marketplace）。
    record_consent=False：不是本人操作（安裝時的預設啟用），不動免問核准的同意紀錄。"""
    if advice_only:
        import plugin_flags

        base = state if state is not None else statedir.state_dir()
        with kit_lock(base):
            return plugin_flags.change(home or Path.home(), base, tool_id, tier, _atomic_write_bytes)
    if tier not in ("resident", "on_demand", "disabled"):
        raise ValueError(f"不合法的 tier：{tier}")
    clean_tid = str(tool_id or "").strip()
    if not profiles.NAME.match(clean_tid):
        raise ValueError(f"不合法的工具代號：{tool_id!r}")
    tool_id = clean_tid
    base = state if state is not None else statedir.state_dir()
    h = home if home is not None else Path.home()
    ddir = repo_root / "data"
    tool_file = ddir / "tools" / f"{tool_id}.yaml"
    if not tool_file.is_file():
        raise FileNotFoundError(f"名冊找不到工具：{tool_id}")
    tdoc = yaml.safe_load(tool_file.read_text(encoding="utf-8")) or {}
    if tier != "disabled" and tool_id in NEEDS_API_KEY:
        key_env = NEEDS_API_KEY[tool_id]
        if not os.environ.get(key_env):
            return {
                "ok": False,
                "deferred": True,
                "tool_id": tool_id,
                "message": f"{tdoc.get('name', tool_id)} 需要先設定環境變數 {key_env}（安全底線禁止明文寫入設定檔），已先維持關閉。",
            }

    mech = resolve_install_mechanism(tool_id, tdoc)
    prev_doc = load(base)
    prev_act = str(prev_doc.get("active_profile") or "default")
    prev_tools = ((prev_doc.get("profiles") or {}).get(prev_act) or {}).get("tools") or {}
    prev_choice = prev_tools.get(tool_id)
    prev_tier = (
        str(prev_choice["tier"])
        if isinstance(prev_choice, dict) and prev_choice.get("tier")
        else ("resident" if tool_id in DEFAULT_ENABLED_TOOLS and tool_id not in NEEDS_API_KEY else "disabled")
    )
    updated_kit = patch(base, profile_patch={"tools": {tool_id: {"tier": tier}}})
    enable = tier in ("resident", "on_demand")
    actions: list[str] = []
    warnings: list[str] = []

    def _exec(cmd: list[str], env_extra: dict[str, str] | None = None, timeout: int = 180) -> tuple[int, str, str]:
        if runner is not None:
            return runner(cmd, env_extra or {})
        merged_env = dict(os.environ)
        if not homes.is_real_home(h):
            merged_env = homes.isolated_environ(h, merged_env)
        if env_extra:
            merged_env.update(env_extra)
        kw: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "stdin": subprocess.DEVNULL,
            "env": merged_env,
        }
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(cmd, check=False, **kw)
            return proc.returncode, proc.stdout or "", proc.stderr or ""
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, "", str(exc)

    shadow_shared = homes.t3_codex_shadow_shared_keys(h)

    # 1. 若是 servers.yaml 管理的內建 MCP（如 chrome-devtools-mcp -> chrome_devtools），同步免問核准與實際 MCP server 啟停
    if tool_id == "chrome-devtools-mcp":
        if record_consent:
            edition.record(base, "chrome_devtools", enable)
            actions.append(f"chrome_devtools 免問核准與 MCP 狀態已設為 {'開啟' if enable else '停用並移除'}")
        if not enable:
            codex_exe_m = shutil.which("codex") or ("codex" if runner is not None else None)
            if codex_exe_m:
                found_homes_m = homes.discover(h)
                for xdir in [h / ".codex", *[f.path for f in found_homes_m if f.agent == "codex" and f.writable]]:
                    if xdir.is_dir():
                        is_shadow = os.path.normcase(str(homes.canonical(xdir))) in shadow_shared
                        before_top = homes.t3_codex_top_entries(xdir) if is_shadow else set()
                        _exec([codex_exe_m, "mcp", "remove", "chrome_devtools"], {"CODEX_HOME": str(xdir)})
                        if is_shadow:
                            unexpected = homes.t3_codex_unexpected_shadow_entries(before_top, homes.t3_codex_top_entries(xdir))
                            if unexpected:
                                warnings.append(
                                    f"Codex（{xdir.name}）由 T3 authOverlay shadow 實例共用，執行 codex mcp remove 後新增頂層項目："
                                    f"{', '.join(unexpected)}（請檢查是否與 shadow 重疊）"
                                )

    # 2. 若工具卡帶有 plugin 宣告，透過本機鎖定版本目錄（~/.omnikit/current 或 repo_root）對全部設定目錄啟停
    plug_spec = tdoc.get("plugin") or {}
    cfg_doc = yaml.safe_load((ddir / "omnikit.yaml").read_text(encoding="utf-8")) or {}
    mkt_name = str(cfg_doc.get("marketplace") or "omnikit-b40609")
    plug_name = str(plug_spec.get("name") or tool_id)
    plugin_id = f"{plug_name}@{mkt_name}"
    local_mkt = (base / "current") if ((base / "current" / ".claude-plugin" / "marketplace.json").is_file()) else repo_root

    attempted_cli = 0
    if "claude" in plug_spec and tdoc.get("status") == "default":
        claude_exe = shutil.which("claude") or ("claude" if runner is not None else None)
        if claude_exe:
            found_homes = homes.discover(h)
            cdirs = [h / ".claude", *[f.path for f in found_homes if f.agent == "claude-code" and f.writable]]
            for cdir in cdirs:
                if not cdir.is_dir():
                    continue
                attempted_cli += 1
                cenv = {} if os.path.normcase(str(cdir.resolve())) == os.path.normcase(str((h / ".claude").resolve())) else {"CLAUDE_CONFIG_DIR": str(cdir)}
                if enable:
                    _exec([claude_exe, "plugin", "marketplace", "add", str(local_mkt), "--scope", "user"], cenv)
                    rc_i, _, err_i = _exec([claude_exe, "plugin", "install", plugin_id, "--scope", "user"], cenv)
                    if rc_i == 0:
                        _exec([claude_exe, "plugin", "enable", plugin_id, "--scope", "user"], cenv)
                        actions.append(f"Claude（{cdir.name}）已安裝並啟用 {plugin_id}")
                    else:
                        warnings.append(f"Claude（{cdir.name}）暫無法安裝 {plugin_id}（待連網或稍後重試）：{err_i.strip()[:120]}")
                else:
                    rc_d, _, err_d = _exec([claude_exe, "plugin", "disable", plugin_id, "--scope", "user"], cenv)
                    if rc_d == 0:
                        actions.append(f"Claude（{cdir.name}）已停用 {plugin_id}")
                    else:
                        warnings.append(f"Claude（{cdir.name}）停用 {plugin_id} 回傳非 0：{err_d.strip()[:120]}")

    if "codex" in plug_spec and tdoc.get("status") == "default":
        codex_exe = shutil.which("codex") or ("codex" if runner is not None else None)
        if codex_exe:
            found_homes = homes.discover(h)
            xdirs = [h / ".codex", *[f.path for f in found_homes if f.agent == "codex" and f.writable]]
            for xdir in xdirs:
                if not xdir.is_dir():
                    continue
                xkey = os.path.normcase(str(homes.canonical(xdir)))
                if xkey in shadow_shared:
                    iids = "、".join(iid for iid, _ in shadow_shared[xkey])
                    if enable:
                        warnings.append(
                            f"Codex（{xdir.name}）由 T3 authOverlay shadow 實例（{iids}）共用，已略過直接執行 codex plugin，"
                            f"避免在 shared home 建立 .tmp 觸發 T3 CodexShadowHomeEntryConflictError"
                            f"（建議於 T3 settings.json 移除 setupMode: managed 與 shadowHomePath 改用 direct 模式，"
                            f"再執行 `$env:CODEX_HOME='{xdir}'; codex login` 或 `CODEX_HOME={xdir} codex login` 重新登入）"
                        )
                    else:
                        import tomllib

                        import codex_hooks
                        import sync

                        cfg_p = xdir / "config.toml"
                        if not cfg_p.is_file():
                            actions.append(f"Codex（{xdir.name}，T3 shadow 共用目錄）無 config.toml，已略過 codex plugin CLI")
                        else:
                            try:
                                txt_s, nl_s = codex_hooks.read(cfg_p)
                                doc_s = tomllib.loads(txt_s) if txt_s.strip() else {}
                                if not sync._toml_has_table_prefix(doc_s, ("plugins", plugin_id)):
                                    actions.append(f"Codex（{xdir.name}，T3 shadow 共用目錄）未啟用 {plugin_id}，已略過 codex plugin CLI")
                                else:
                                    new_txt_s, removed_s = sync.remove_codex_toml_tables(txt_s, [("plugins", plugin_id)])
                                    if removed_s and new_txt_s != txt_s:
                                        codex_hooks.write(cfg_p, new_txt_s, nl_s)
                                        actions.append(f"Codex（{xdir.name}，T3 shadow 共用目錄）已離線從 config.toml 移除 {plugin_id}")
                                    else:
                                        warnings.append(
                                            f"Codex（{xdir.name}，T3 shadow 共用目錄）config.toml 中 {plugin_id} 無法安全自動移除（例如 inline table），請手動編輯 {cfg_p}"
                                        )
                            except (OSError, tomllib.TOMLDecodeError) as exc:
                                warnings.append(f"Codex（{xdir.name}，T3 shadow 共用目錄）離線停用 {plugin_id} 失敗：{str(exc)[:100]}")
                    continue
                attempted_cli += 1
                xenv = {"CODEX_HOME": str(xdir)}
                if enable:
                    _exec([codex_exe, "plugin", "marketplace", "add", str(local_mkt)], xenv)
                    rc_x, _, err_x = _exec([codex_exe, "plugin", "add", plugin_id], xenv)
                    if rc_x == 0:
                        actions.append(f"Codex（{xdir.name}）已啟用 {plugin_id}")
                    else:
                        warnings.append(f"Codex（{xdir.name}）略過遠端安裝（{err_x.strip()[:100] or '待連網'}）")
                else:
                    rc_rx, _, err_rx = _exec([codex_exe, "plugin", "remove", plugin_id], xenv)
                    if rc_rx == 0:
                        actions.append(f"Codex（{xdir.name}）已停用 {plugin_id}")
                    else:
                        warnings.append(f"Codex（{xdir.name}）移除 {plugin_id} 回傳非 0：{err_rx.strip()[:100]}")

    if mech["mode"] == "manual" and enable:
        actions.append(f"已在設定檔記錄偏好：{tdoc.get('name', tool_id)}（手動安裝指令：{mech['manual_hint']}）")

    cli_all_failed = bool(mech["mode"] == "auto_plugin" and enable and attempted_cli > 0 and not actions and warnings)
    if cli_all_failed:
        updated_kit = patch(base, profile_patch={"tools": {tool_id: {"tier": prev_tier}}})
    return {
        "ok": not cli_all_failed,
        "deferred": bool(warnings and not actions),
        "tool_id": tool_id,
        "tier": prev_tier if cli_all_failed else tier,
        "install_mode": mech["mode"],
        "manual_hint": mech["manual_hint"],
        "rev": updated_kit.get("rev", 0),
        "actions": actions,
        "warnings": warnings,
        **({"message": warnings[0]} if cli_all_failed else {}),
    }


def init_workbench(
    state: Path | None = None,
    *,
    home: Path | None = None,
    repo_root: Path = ROOT,
    runner=None,
) -> list[str]:
    """安裝時初始化或刷新 kit.yaml 與預設免金鑰精選工具，且在未選 profile 時保留首次破冰引導狀態。"""
    base = state if state is not None else statedir.state_dir()
    warns: list[str] = []
    if not kit_path(base).is_file():
        prof = profiles.chosen(base) or "default"
        patch(base, active_profile=prof, onboarding_completed=(prof != "default"))
        for tid in DEFAULT_ENABLED_TOOLS:
            try:
                res = apply_tool_toggle(tid, "resident", state=base, home=home, repo_root=repo_root, runner=runner, record_consent=False)
                warns.extend(res.get("warnings") or [])
            except Exception as exc:  # noqa: BLE001
                warns.append(f"{tid}: {exc}")
    record_applied_snapshot(base, home)
    return warns


def export_bundle(state: Path | None = None) -> dict[str, Any]:
    """匯出安全的純名冊 ID 工作台設定包（盲審 P2-3：絕不含遠端網址、shell 指令、sha 或私人路徑）。"""
    base = state if state is not None else statedir.state_dir()
    kdoc = load(base)
    act = str(kdoc.get("active_profile") or "default")
    pspec = (kdoc.get("profiles") or {}).get(act) or default_profile_spec()
    safe_tools = {
        tid: {"tier": str(spec.get("tier") or "disabled")}
        for tid, spec in (pspec.get("tools") or {}).items()
        if isinstance(spec, dict) and profiles.NAME.match(str(tid))
    }
    return {
        "omnikit_bundle": 1,
        "exported_at": datetime.now().astimezone().strftime("%Y-%m-%d"),
        "preset": [p for p in (pspec.get("preset") or []) if isinstance(p, str)],
        "done_check": normalize_done_check(pspec.get("done_check", "log")),
        "tools": safe_tools,
    }


# ---------- 自我測試 ----------
# ---------- 第 0 層入口：跨專案戰情台（kit.py next，M1 2026-12-01） ----------

KIND_LABEL = {"needs_me": "輪到你", "harvestable": "可收割", "running": "在跑", "sick": "病態"}
QUOTA_LABEL = {"known_available": "已知可用", "known_exhausted": "已知見底", "unknown": "未知"}


def _cockpit():
    """延遲載入 engine.cockpit（collector、threads_gov）：只有 next 用得到，其他子指令不付這個成本。"""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from engine.cockpit import collector, threads_gov

    return collector, threads_gov


def _home_for_state(state: Path, home: Path | None = None) -> Path | None:
    """當 state 為非預設之隔離狀態目錄且未顯式指定 home 時，回傳隔離家目錄防止穿透讀取宿主 ~/.t3 或 T3CODE_HOME 快取。
    隔離優先：非預設 state 一律不回宿主家目錄（即使 state 是宿主家目錄的直接子目錄如 ~/custom-state 亦退回 state 本身）；
    真家目錄要看額度請顯式傳 home（CLI：--home）。"""
    if home is not None:
        return home
    if homes.canonical(state) == homes.canonical(statedir.state_dir()):
        return None
    candidate = state.parent
    if homes.is_real_home(candidate):
        candidate = state
    if homes.is_real_home(candidate):
        candidate = state / ".isolated-home"
    return candidate


def _isolated_home_note(state: Path, home: Path | None = None) -> str:
    """非預設 state 推得的隔離家目錄底下沒有 T3 額度快取（.t3）時，回一句原因與指引（只影響顯示）；其餘回空字串。
    WP-G 觀察 6：自訂 --state-dir 且未設 OMNIKIT_STATE_DIR 時額度原本只默默顯示 unknown，現改為講明原因。"""
    if home is not None:
        return ""
    eff = _home_for_state(state)
    if eff is None or (eff / ".t3").is_dir():
        return ""
    return f"非預設狀態目錄，額度只讀 {eff} 底下的 .t3、未讀宿主快取；要看真實額度請加 --home <家目錄>"


def _quota_hint(
    state: Path,
    instance_id: str,
    *,
    model: str = "",
    pool_doc: dict[str, Any] | None = None,
    home: Path | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """對話所在實例與模型對應額度桶的狀態（只顯示、不推薦）。
    正交原則：依對話模型選對應模型桶（如 Opus → 3p、Gemini → gemini），且只有 quota_exhausted 冷卻才算額度 known_exhausted；
    paused／停權／驗證鎖保留該桶真實額度狀態並標記不可自動派。"""
    iid = str(instance_id or "")
    if not iid:
        return {"quota_state": "unknown", "text": "沒有實例資訊"}
    try:
        import account_pool

        eff_home = _home_for_state(state, home)
        iso_note = _isolated_home_note(state, home) if note is None else note
        doc = pool_doc if pool_doc is not None else account_pool.load_dispatch_state(state, home=eff_home)
        is_agy = iid.startswith("antigravity")
        bkt = (account_pool.bucket_of("antigravity", model) if model else "gemini") if is_agy else None
        blk, why, code = account_pool.is_blocked(
            doc, iid, driver=("antigravity" if is_agy else None), model=(model or None), bucket=bkt
        )
        if blk and code == "quota_exhausted":
            return {"quota_state": "known_exhausted", "dispatch_allowed": False, "blocked": True,
                    "blocked_code": code, "text": f"額度冷卻：{why}"}
        q_state = "unknown"
        q_text = ""
        if is_agy:
            aq = account_pool.effective_agy_quota((doc.get("accounts") or {}).get(iid) or {}, iid, home=eff_home)
            st = account_pool._agy_bucket_status(aq, bkt, account_pool.utc_now(None)) if aq else None
            if st:
                q_state = st.get("quota_state") or "unknown"
                q_text = st.get("text") or ""
            else:
                q_text = "還沒有額度資料"
        else:
            q_text = "沒有冷卻紀錄（細節看 account_pool.py usage）" if not blk else ""
        if blk:
            block_note = f"不可自動派：{why}"
            full_text = f"{q_text}；{block_note}" if q_text else block_note
            return {"quota_state": q_state, "dispatch_allowed": False, "blocked": True,
                    "blocked_code": code, "text": full_text}
        if q_state == "unknown" and iso_note:
            q_text = f"{q_text}；{iso_note}" if q_text else iso_note
        return {"quota_state": q_state, "blocked": False, "blocked_code": None, "text": q_text}
    except Exception as exc:  # noqa: BLE001  額度讀不到不能讓戰情台掛掉
        return {"quota_state": "unknown", "text": f"讀不到額度：{type(exc).__name__}"}


def next_view(state: Path, *, refresh: bool = False, top: int = 3, home: Path | None = None) -> dict[str, Any]:
    """讀（或 --refresh 重產）snapshot.json，排出跨專案前幾名：輪到你 → 可收割 → 在跑。
    讀取既有快照時一律以最新 threads.json sidecar 與 NOW.md 主線聯集重套排除規則；
    sidecar 讀失敗時暫停產出 GC 提案（避免主線清單不明而建議結案）。"""
    collector, tg = _cockpit()
    if refresh:
        collector.write_snapshot(state, collector.collect_overview(state))
    snap = collector.read_snapshot(state)
    if not snap:
        return {"ok": False, "reason": "還沒有 snapshot.json（跑 kit.py next --refresh 或開 Cockpit 面板產生）",
                "items": [], "pin_drift": [], "sick_count": 0, "gc_count": 0}
    projects = [p for p in (snap.get("projects") or []) if isinstance(p, dict)]
    now_links = {str(p.get("id")): str(((p.get("now") or {}).get("main_thread")) or "")
                 for p in projects if p.get("id")}
    mains, main_ids, sidecar_err = tg.resolve_mainlines(state, now_links)

    raw_queue = [dict(x) for x in (snap.get("attention_queue") or []) if isinstance(x, dict)]
    queue: list[dict[str, Any]] = []
    for x in raw_queue:
        tid = str(x.get("thread_id") or "")
        is_ml = bool(x.get("is_mainline") or (tid and tid in main_ids))
        x["is_mainline"] = is_ml
        if is_ml and x.get("kind") == "harvestable":
            continue
        queue.append(x)

    running: list[dict[str, Any]] = []
    for x in (snap.get("running_threads") or []):
        if not isinstance(x, dict):
            continue
        item = dict(x)
        tid = str(item.get("thread_id") or "")
        if tid and tid in main_ids:
            item["is_mainline"] = True
        running.append(item)

    if any((p.get("t3") or {}).get("threads") for p in projects):
        pin_drift = tg.pin_drift(projects, mains)
    else:
        pin_drift = snap.get("pin_drift") or []

    thread_by_id = {
        str(th.get("thread_id") or ""): th
        for p in projects
        for th in ((p.get("t3") or {}).get("threads") or [])
        if isinstance(th, dict) and th.get("thread_id")
    }
    project_path_by_id = {
        str(p.get("id") or "").lower(): Path(str(p["path"]))
        for p in projects
        if p.get("id") and p.get("path")
    }
    orig_gc = [dict(g) for g in (snap.get("gc_proposals") or []) if isinstance(g, dict)]
    orig_summary = dict(snap.get("gc_summary") or {})
    if sidecar_err:
        gc_proposals: list[dict[str, Any]] = []
        gc_summary = {**orig_summary, "executed": False, "paused": True, "paused_reason": sidecar_err}
    else:
        log_file = state / "dispatch" / "log.jsonl"
        # 無論 log.jsonl 存在與否都即時重驗（檔案被移走時 _read_log_lines 回 []，絕不沿用舊的 log_entry=true）
        log_rows = tg._read_log_lines(log_file)
        kept_gc = [g for g in orig_gc if str(g.get("thread_id") or "") not in main_ids]
        gc_proposals = [
            tg.recheck_proposal_artifacts(
                g,
                thread_entry=thread_by_id.get(str(g.get("thread_id") or "")),
                log_rows=log_rows,
                project_path=project_path_by_id.get(str(g.get("project_id") or "").lower()),
            )
            for g in kept_gc
        ]
        newly_excluded = len(orig_gc) - len(kept_gc)
        proj_ml_count = sum(
            1 for p in projects for th in ((p.get("t3") or {}).get("threads") or [])
            if isinstance(th, dict) and (str(th.get("thread_id") or "") in main_ids or th.get("is_mainline"))
        )
        base_excluded = int(orig_summary.get("excluded_mainlines") or 0) + newly_excluded
        gc_summary = {
            **orig_summary,
            "excluded_mainlines": max(base_excluded, proj_ml_count),
            "executed": False,
            "paused": False,
            "paused_reason": None,
        }

    ordered = ([x for x in queue if x.get("kind") == "needs_me"]
               + [x for x in queue if x.get("kind") == "harvestable"]
               + running)
    eff_home = _home_for_state(state, home)
    iso_note = _isolated_home_note(state, home)
    pool_doc = None
    try:
        import account_pool

        pool_doc = account_pool.load_dispatch_state(state, home=eff_home)
    except Exception:  # noqa: BLE001
        pool_doc = None
    items = []
    for x in ordered[:max(1, top)]:
        items.append({**x, "quota": _quota_hint(state, x.get("provider_instance_id") or "",
                                                model=str(x.get("model") or ""), pool_doc=pool_doc, home=eff_home,
                                                note=iso_note)})
    return {
        "ok": True,
        "schema_version": snap.get("schema_version"),
        "generated_at": snap.get("generated_at"),
        "overview_generated_at": snap.get("overview_generated_at"),
        "items": items,
        "attention_queue": {
            "needs_me": [x for x in queue if x.get("kind") == "needs_me"],
            "harvestable": [x for x in queue if x.get("kind") == "harvestable"],
            "sick": [x for x in queue if x.get("kind") == "sick"],
        },
        "total": {"needs_me": sum(1 for x in queue if x.get("kind") == "needs_me"),
                  "harvestable": sum(1 for x in queue if x.get("kind") == "harvestable"),
                  "running": len(running)},
        "pin_drift": pin_drift,
        "sick_count": len(snap.get("sick_threads") or []),
        "gc_count": len(gc_proposals),
        "gc_proposals": gc_proposals,
        "gc_summary": gc_summary,
        **({"sidecar_error": sidecar_err} if sidecar_err else {}),
    }


def next_text(view: dict[str, Any], *, gc: bool = False) -> str:
    if not view.get("ok"):
        return view.get("reason") or "沒有戰情台資料"
    lines = [f"OmniKit 戰情台（快照 {view.get('generated_at') or '?'}，schema v{view.get('schema_version') or 1}）"]
    if view.get("sidecar_error"):
        lines.append(f"警告：主線清單讀取失敗（{view['sidecar_error']}），已暫停 GC 提案並保留原檔。")
    if not view["items"]:
        lines.append("目前沒有輪到你、可收割或在跑的對話。")
    for i, x in enumerate(view["items"], 1):
        tag = f"{x.get('status_tag')} " if x.get("status_tag") else ""
        main = "（主線）" if x.get("is_mainline") else ""
        lines.append(f"{i}. [{KIND_LABEL.get(x.get('kind'), x.get('kind'))}] {x.get('project_name')}｜{x.get('title') or '（專案層）'}{main}"
                     f" — {tag}{x.get('reason') or ''}")
        q = x.get("quota") or {}
        inst = x.get("provider_instance_id") or "?"
        model = x.get("model") or "?"
        lines.append(f"   實例 {inst}／{model}；額度：{QUOTA_LABEL.get(q.get('quota_state'), '未知')}"
                     + (f"（{q.get('text')}）" if q.get("text") else ""))
        if x.get("open_url"):
            lines.append(f"   開啟：{x['open_url']}")
    t = view.get("total") or {}
    lines.append(f"合計：輪到你 {t.get('needs_me', 0)}、可收割 {t.get('harvestable', 0)}、在跑 {t.get('running', 0)}")
    drift = view.get("pin_drift") or []
    if drift:
        names = "、".join(f"{d.get('project_name')}（{d.get('title') or d.get('thread_id')}）" for d in drift[:3])
        lines.append(f"注意：掉 pin 主線 {len(drift)} 條：{names}（T3 的 snooze 會清 pin，請重新釘選）")
    if view.get("sick_count"):
        lines.append(f"注意：病態單 {view['sick_count']} 條（失敗且超載或停滯逾 24 小時）")
    if gc:
        summ = view.get("gc_summary") or {}
        if summ.get("paused"):
            lines.append(f"GC 預演已暫停：{summ.get('paused_reason') or 'sidecar 異常'}（不產出任何提案）")
        else:
            lines.append(f"GC 預演（只提案、不執行 settle）：提案 {view.get('gc_count', 0)} 條，排除主線 {summ.get('excluded_mainlines', 0)} 條")
            for g in view.get("gc_proposals") or []:
                mark = "工件齊全" if g.get("artifacts_verified") else f"工件不齊：{g.get('artifacts_reason')}"
                lines.append(f"  - {g.get('project_name')}｜{g.get('title')}（{g.get('thread_id')}）— {mark}")
    elif view.get("gc_count"):
        lines.append(f"GC 預演提案 {view['gc_count']} 條（kit.py next --gc-dry-run 看明細）")
    return "\n".join(lines)



def selftest() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    fails: list[str] = []

    def check(label: str, cond: bool) -> None:
        print(f"{'通過' if cond else '失敗'}：{label}")
        if not cond:
            fails.append(label)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        state = root / "state"
        state.mkdir(parents=True)
        home = root / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude-b").mkdir(parents=True)
        (home / ".codex").mkdir(parents=True)
        (state / "config.json").write_text(json.dumps({"agents": ["claude-code", "codex"]}), encoding="utf-8")

        # 1. 純讀取不寫檔（盲審 P0-4：-WhatIf 零副作用）
        d0 = load(state)
        check("load() 在 kit.yaml 不存在時純讀取不寫檔、rev=0",
              not kit_path(state).exists() and d0["rev"] == 0 and d0["active_profile"] == "default")

        # 1b. init_workbench 在全新環境建立 kit.yaml 但不誤寫 profile.json，且嚴格隔離家目錄與保護 T3 shadow home
        init_state = root / "init_state"
        init_state.mkdir(parents=True)
        (init_state / "config.json").write_text(json.dumps({"agents": []}), encoding="utf-8")
        init_home = root / "init_home"
        for dname in (".codex", ".codex-b-shadow", ".codex-b-direct"):
            (init_home / dname).mkdir(parents=True)
        init_t3 = init_home / ".t3" / "userdata" / "settings.json"
        init_t3.parent.mkdir(parents=True)
        init_t3.write_text(json.dumps({"providerInstances": {
            "codex": {"driver": "codex", "enabled": True},
            "codex_shadow": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed", "homePath": "~/.codex-b-shadow"}},
            "codex_direct": {"driver": "codex", "enabled": True, "config": {"homePath": "~/.codex-b-direct"}},
        }}), encoding="utf-8")
        init_cli_calls: list[tuple[list[str], dict[str, str]]] = []

        def fake_init_run(cmd: list[str], env_map: dict[str, str]):
            init_cli_calls.append((list(cmd), dict(env_map)))
            return 0, "ok", ""

        init_warns = init_workbench(init_state, home=init_home, repo_root=ROOT, runner=fake_init_run)
        d_init = load(init_state)
        init_home_norm = os.path.normcase(str(homes.canonical(init_home)))
        init_codex_targets = {
            os.path.normcase(str(homes.canonical(Path(env_map["CODEX_HOME"]))))
            for _, env_map in init_cli_calls
            if env_map.get("CODEX_HOME")
        }
        check("init_workbench 建立預設 kit.yaml（onboarding_completed=False）且不誤寫 profile.json",
              kit_path(init_state).is_file()
              and d_init["onboarding_completed"] is False
              and not (init_state / "profile.json").exists()
              and profiles.onboarding_active(init_state, "default") is True)
        check("init_workbench 傳入隔離 home 與 runner 時所有 CLI 目標皆落在隔離 home 內，且跳過 T3 authOverlay shadow 共用目錄（保留 direct 模式）",
              bool(init_codex_targets)
              and all(t.startswith(init_home_norm + os.sep) for t in init_codex_targets)
              and os.path.normcase(str(homes.canonical(init_home / ".codex-b-shadow"))) not in init_codex_targets
              and os.path.normcase(str(homes.canonical(init_home / ".codex-b-direct"))) in init_codex_targets
              and any("authOverlay shadow" in w and "shadowHomePath" in w and "codex login" in w for w in init_warns))
        init_cli_calls.clear()
        apply_tool_toggle("chrome-devtools-mcp", "disabled", state=init_state, home=init_home, repo_root=ROOT, runner=fake_init_run)
        shadow_mcp_removed = any(
            cmd[1:4] == ["mcp", "remove", "chrome_devtools"]
            and os.path.normcase(str(homes.canonical(Path(env_map.get("CODEX_HOME", "")))))
            == os.path.normcase(str(homes.canonical(init_home / ".codex-b-shadow")))
            for cmd, env_map in init_cli_calls
            if env_map.get("CODEX_HOME")
        )
        check("apply_tool_toggle 停用 chrome-devtools-mcp 時，對 T3 shadow 共用目錄仍照常執行 codex mcp remove（不跳過）", shadow_mcp_removed)

        # 2. patch 寫入、鏡像 profile.json、保留未知鍵與樂觀鎖
        d1 = patch(state, active_profile="alice", onboarding_completed=True, profile_patch={"custom_unknown_flag": 42})
        pjson = json.loads((state / "profile.json").read_text(encoding="utf-8"))
        check("patch() 建立 kit.yaml（rev=1）並原子鏡像寫出 profile.json",
              kit_path(state).is_file() and d1["rev"] == 1 and pjson["profile"] == "alice")

        d2 = patch(state, expected_rev=1, machine_patch={"server": {"port": 3782}})
        check("patch() expected_rev 正確時遞增 rev=2 且保留未知鍵 custom_unknown_flag",
              d2["rev"] == 2 and d2["profiles"]["alice"]["custom_unknown_flag"] == 42
              and d2["machine"]["server"]["port"] == 3782)

        conflict = False
        try:
            patch(state, expected_rev=1, active_profile="bob")
        except RevConflictError:
            conflict = True
        check("patch() expected_rev 過期時拋出 RevConflictError 樂觀鎖保護", conflict)

        # 2b. hooks 局部更新與環境變數覆蓋
        patch(state, profile_patch={"hooks": {"warroom_hook": False}})
        h1 = hook_toggles(state, environ={})
        patch(state, profile_patch={"hooks": {"home_watch": False}})
        h2 = hook_toggles(state, environ={})
        h3 = hook_toggles(state, environ={"OMNIKIT_WARROOM_HOOK": "on", "OMNIKIT_HOME_WATCH": "invalid"})
        check("kit.yaml hooks 支援局部合併關閉與環境變數覆蓋",
              h1 == {"warroom_hook": False, "home_watch": True}
              and h2 == {"warroom_hook": False, "home_watch": False}
              and h3 == {"warroom_hook": True, "home_watch": False})

        # 3. 三方漂移偵測與暫緩／採用
        claude_md = home / ".claude" / "CLAUDE.md"
        claude_md.write_text(f"{profiles.BEGIN}\n@baseline\n{profiles.END}\n", encoding="utf-8")
        record_applied_snapshot(state, home)
        check("剛套用完畢時 detect_drift 為空", detect_drift(state, home) == [])

        claude_md.write_text(f"{profiles.BEGIN}\n@baseline\n@hand-edited\n{profiles.END}\n", encoding="utf-8")
        drifts = detect_drift(state, home)
        check("使用者外部手改 CLAUDE.md 受管區塊後，detect_drift 精準抓出漂移且 drifted_rule_keys 含 rule:claude-code",
              len(drifts) == 1 and drifts[0]["id"] == "rule:claude-code" and "rule:claude-code" in drifted_rule_keys(state, home))

        resolve_drift("rule:claude-code", "snooze", state=state, home=home)
        check("漂移選 snooze 後 7 天內橫幅隱藏，但 drifted_rule_keys 仍保護不讓背景覆寫",
              detect_drift(state, home) == [] and "rule:claude-code" in drifted_rule_keys(state, home))

        resolve_drift("rule:claude-code", "adopt", state=state, home=home)
        check("漂移選 adopt 後橫幅不再告警，且 drifted_rule_keys 持續保護 adopted 手改不被覆寫",
              detect_drift(state, home) == [] and "rule:claude-code" in drifted_rule_keys(state, home))

        # 4. 多目錄 Claude plugin 同步啟用與停用（盲審 P1-9）
        t3_s = home / ".t3" / "userdata" / "settings.json"
        t3_s.parent.mkdir(parents=True)
        t3_s.write_text(json.dumps({"providerInstances": {"cl_b": {"driver": "claudeAgent", "config": {"homePath": str(home / ".claude-b")}}}}), encoding="utf-8")
        seen_cmds: list[tuple[list[str], str | None]] = []

        def fake_run(cmd: list[str], env_map: dict[str, str]):
            seen_cmds.append((cmd[:4], env_map.get("CLAUDE_CONFIG_DIR")))
            return 0, "ok", ""

        res_on = apply_tool_toggle("frontend-design", "resident", state=state, home=home, repo_root=ROOT, runner=fake_run)
        seen_cmds.clear()
        res_off = apply_tool_toggle("frontend-design", "disabled", state=state, home=home, repo_root=ROOT, runner=fake_run)
        check("apply_tool_toggle 停用時對主目錄與額外設定目錄（.claude-b）皆執行 plugin disable",
              res_on["ok"] and res_off["ok"]
              and any(Path(c[0][0]).stem.lower().startswith("claude") and c[0][1:3] == ["plugin", "disable"] and c[1] is None for c in seen_cmds)
              and any(Path(c[0][0]).stem.lower().startswith("claude") and c[0][1:3] == ["plugin", "disable"] and c[1] == str(home / ".claude-b") for c in seen_cmds))

        # 5. Context 預算與安全匯出 Bundle（盲審 P2-1、P2-3）
        cat = build_workbench_catalog(state, ROOT / "data", project_files=["package.json"])
        bundle = export_bundle(state)
        check("build_workbench_catalog 含精選工具、預算數字與前端專案自動推薦標記，且 export_bundle 不含指令或網址",
              len(cat["items"]) >= 8 and cat["budget"]["claude-code"]["tokens"] > 0
              and any(i["recommended_reason"] for i in cat["items"])
              and "url" not in json.dumps(bundle))

        # 6. kit.yaml 損壞時寫入前自動備份 .bak，且無引號 done_check: off 解析為 "off"（修 M-P1-11、Opus P2-7）
        kit_path(state).write_text("active_profile: alice\nprofiles:\n  alice:\n    done_check: off\n", encoding="utf-8")
        check("無引號 done_check: off（YAML False）正規化為 'off'", load(state)["profiles"]["alice"]["done_check"] == "off")

        kit_path(state).write_text("active_profile: [\n", encoding="utf-8")
        patch(state, active_profile="alice")
        bak = Path(f"{kit_path(state)}.bak")
        check("損壞的 kit.yaml 在下次寫入前自動備份為 kit.yaml.bak", bak.is_file() and "active_profile: [" in bak.read_text(encoding="utf-8"))

        # 7. 第 0 層入口 next：沒有快照時提示、不寫檔；有快照時依 輪到你 → 可收割 → 在跑 排前 3 名，主線登記寫進 threads.json
        nstate = Path(tmp) / "next-state"
        empty = next_view(nstate)
        check("kit.py next：沒有 snapshot.json 時回提示、不產生任何檔案", not empty["ok"] and not nstate.exists())
        snap_dir = nstate / "cockpit"
        snap_dir.mkdir(parents=True)
        item = {"project_id": "P", "project_name": "P", "title": "t", "is_mainline": False, "status_tag": "",
                "reason": "r", "provider_instance_id": "claudeAgent", "model": "claude-opus-5-5", "open_url": None}
        (snap_dir / "snapshot.json").write_text(json.dumps({
            "schema_version": 2, "generated_at": "2026-12-01T00:00:00+00:00",
            "attention_queue": [{**item, "kind": "harvestable", "thread_id": "h1", "updated_at": "2026-12-01T00:00:00+00:00"},
                                {**item, "kind": "needs_me", "thread_id": "n1", "updated_at": "2026-12-01T00:01:00+00:00"},
                                {**item, "kind": "sick", "thread_id": "s1", "updated_at": "2026-12-01T00:02:00+00:00"}],
            "running_threads": [{**item, "kind": "running", "thread_id": "r1"}, {**item, "kind": "running", "thread_id": "r2"}],
            "sick_threads": [{"thread_id": "s1"}], "pin_drift": [{"project_name": "P", "thread_id": "m1", "title": "主線"}],
            "gc_proposals": [], "gc_summary": {"excluded_mainlines": 1}}), encoding="utf-8")
        nv = next_view(nstate)
        txt = next_text(nv, gc=True)
        check("kit.py next：前 3 名依 輪到你 → 可收割 → 在跑，病態不進前 3、只計數；文字有掉 pin 與病態提醒、不寫「推薦」",
              [x["thread_id"] for x in nv["items"]] == ["n1", "h1", "r1"] and nv["sick_count"] == 1
              and "掉 pin 主線 1 條" in txt and "病態單 1 條" in txt and "推薦" not in txt and "排除主線 1 條" in txt)
        _col, tg = _cockpit()
        tg.register_mainline(nstate, "P", "t3-thread://v2/env/m1")
        check("kit.py next --register-mainline：寫進 cockpit/threads.json（thread id 從連結取出）",
              json.loads((snap_dir / "threads.json").read_text(encoding="utf-8"))["mainlines"]["P"]["thread_id"] == "m1")

    print(f"\n{'kit.py selftest：全部通過' if not fails else f'kit.py selftest：{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="OmniKit 單一事實來源（kit.yaml）與工作台套件管理")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--state-dir", help="覆寫狀態資料夾路徑")
    parser.add_argument("--repo-root", help="覆寫 repo 根目錄路徑")
    parser.add_argument("--home", help="額度提示讀哪個家目錄的 T3 快取（搭配非預設 --state-dir 時用；預設隔離不讀宿主）")
    sub = parser.add_subparsers(dest="cmd")

    p_show = sub.add_parser("show")
    p_show.add_argument("--json", action="store_true")

    p_chk = sub.add_parser("check")
    p_chk.add_argument("--json", action="store_true")

    p_sp = sub.add_parser("set-profile")
    p_sp.add_argument("name")

    p_tg = sub.add_parser("toggle")
    p_tg.add_argument("tool_id")
    p_tg.add_argument("--tier", choices=("resident", "on_demand", "disabled"), required=True)
    p_tg.add_argument("--json", action="store_true")

    p_dr = sub.add_parser("drift")
    p_dr.add_argument("--resolve")
    p_dr.add_argument("--action", choices=("adopt", "restore", "snooze"))
    p_dr.add_argument("--json", action="store_true")

    p_dm = sub.add_parser("dump")
    p_dm.add_argument("--out")

    sub.add_parser("init-workbench")

    p_nx = sub.add_parser("next", help="跨專案戰情台前 3 名（輪到你 → 可收割 → 在跑）")
    p_nx.add_argument("--refresh", action="store_true", help="先重產 snapshot.json 再讀")
    p_nx.add_argument("--json", action="store_true")
    p_nx.add_argument("--gc-dry-run", action="store_true", help="列出 GC 預演結案提案（不執行 settle）")
    p_nx.add_argument("--register-mainline", nargs=2, metavar=("PROJECT", "THREAD_ID"), help="登記專案主線到 threads.json")
    p_nx.add_argument("--top", type=int, default=3)
    p_nx.add_argument("--home", dest="next_home", help="額度提示讀哪個家目錄的 T3 快取（同頂層 --home）")

    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()

    state = Path(args.state_dir) if args.state_dir else statedir.state_dir()
    repo_root = Path(args.repo_root) if args.repo_root else ROOT

    if args.cmd == "init-workbench":
        warns = init_workbench(state, repo_root=repo_root)
        for w in warns[:5]:
            print(f"[提示] {w}", file=sys.stderr)
        return 0
    if args.cmd == "show":
        cat = build_workbench_catalog(state, repo_root / "data")
        if args.json:
            print(json.dumps(cat, ensure_ascii=False, indent=2))
        else:
            print(f"目前設定（profile）：{cat['active_profile']}（rev {cat['rev']}）")
            for a, b in cat["budget"].items():
                print(f"  開場額度估算 [{a}]：{b['tokens']} tokens（約 {b['percent_of_200k']}%，狀態：{b['level']}）")
            for item in cat["items"]:
                mark = "✓ 已啟用" if item["enabled"] else "· 未啟用"
                print(f"  {mark} [{item['layer']}] {item['name']} ({item['id']}) — {item['trust']['label']}")
        return 0

    if args.cmd == "check":
        drifts = detect_drift(state)
        cat = build_workbench_catalog(state, repo_root / "data")
        payload = {"ok": len(drifts) == 0, "drifts": drifts, "budget": cat["budget"]}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            if not drifts:
                print("設定一致：無外部手改漂移。")
            for d in drifts:
                print(f"漂移：{d['title']}（id={d['id']}）")
        return 0 if not drifts else 1

    if args.cmd == "set-profile":
        sync_profile_choice(state, args.name)
        print(f"已更新 kit.yaml active_profile 為：{args.name}")
        return 0

    if args.cmd == "toggle":
        res = apply_tool_toggle(args.tool_id, args.tier, state=state, repo_root=repo_root)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            for a in res.get("actions") or []:
                print(a)
            for w in res.get("warnings") or []:
                print(f"提示：{w}")
            if res.get("message"):
                print(res["message"])
        return 0 if res.get("ok") else 1

    if args.cmd == "drift":
        if args.resolve and args.action:
            res = resolve_drift(args.resolve, args.action, state=state, repo_root=repo_root)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"已處理漂移 {args.resolve}：{args.action}")
            return 0
        drifts = detect_drift(state)
        if args.json:
            print(json.dumps(drifts, ensure_ascii=False, indent=2))
        else:
            print(f"偵測到 {len(drifts)} 項外部手改漂移")
            for d in drifts:
                print(f"  - [{d['id']}] {d['title']}")
        return 0

    if args.cmd == "next":
        if args.register_mainline:
            _col, tg = _cockpit()
            try:
                ent = tg.register_mainline(state, args.register_mainline[0], args.register_mainline[1])
            except (ValueError, tg.SidecarReadError) as exc:
                print(f"登記失敗：{exc}", file=sys.stderr)
                return 2
            print(json.dumps(ent, ensure_ascii=False) if args.json else
                  f"已登記 {args.register_mainline[0]} 的主線：{ent['thread_id']}（{_col.cockpit_dir(state) / 'threads.json'}）")
            return 0
        cli_home = getattr(args, "next_home", None) or args.home
        view = next_view(state, refresh=args.refresh, top=args.top, home=Path(cli_home) if cli_home else None)
        if args.json:
            print(json.dumps(view, ensure_ascii=False, indent=2))
        else:
            print(next_text(view, gc=args.gc_dry_run))
        return 0 if view.get("ok") else 1

    if args.cmd == "dump":
        b = export_bundle(state)
        txt = json.dumps(b, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            Path(args.out).write_text(txt, encoding="utf-8")
            print(f"已匯出工作台設定包：{args.out}")
        else:
            print(txt, end="")
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
