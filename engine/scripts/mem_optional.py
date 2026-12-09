# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""omnikit-mem 記憶選配層：三層可插拔摘要提煉驅動與備用帳號送出安全邊界（Q5、Q13、Q21）。

狀態：實驗中（選配功能，預設關閉，不進 README；須通過 Q21 三關才改標穩定）。

設計契約：
1. 三層可插拔摘要提煉驅動共用介面（SummaryDriver）：
   - default（預設層）：當下對話 agent 自寫＋hook 存原文保底，下一場依 backfill 節錄補寫；零額外付費、零外部依賴。
   - spare_cli（選配 1）：使用者指定備用帳號之無頭 CLI，閒置時整批提煉（絕不在對話 hook 同步阻塞執行）。
   - local_model（選配 2）：本機模型 HTTP loopback 端點（預設 Ollama 相容介面，嚴禁指向非本機位址或跟隨外部跳轉）。
   任一選配驅動不可用、逾時、回傳異常或出錯時，自動安全退回預設層，絕不中斷記憶讀寫或損壞真相檔。
2. 備用帳號送出五道安全邊界（Q13）：
   - 預設關閉：無設定檔、欄位缺失、型別不符或設定檔損壞一律 fail-closed 視為關閉。
   - 單專案開關：設定存放於 <state_dir>/mem/<project_id_casefold>/optional.json，專案間嚴格獨立。
   - 工作領域硬禁止：domain 為 work 或 work/*（以及空白未知領域）硬禁止開啟與送出（設定寫入與執行期雙重攔截）。
   - 雙重機密去敏與金鑰路徑永不送：來源路徑（原始路徑與 realpath）命中 mem.is_excluded_path 或
     autoscan_history.is_sensitive 一律整筆剔除不開檔、不送出；送出文字經 mem.redact ＋ privacy_rules.redactor
     雙重去敏，並以 harness_hooks.detect_secret_in_output 複驗零殘留。
   - 本機送出日誌最小化：<state_dir>/mem/<project_id_casefold>/outbound.jsonl 嚴格白名單只記
     ts、project_id、driver、records、bytes、ok 六欄，從結構上杜絕寫入任何對話原文、路徑或密鑰。
3. 盲審與評測 0-byte 硬隔離：環境變數（G1）與工作目錄（G3／G6）命中隔離時，不讀、不送、不寫。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import autoscan_history
import harness_hooks
import mem
import mem_gate
import mem_notes
import privacy_rules
import status as status_mod

SCHEMA = "omnikit-mem-optional/1"
STATUS = "實驗中"
CONFIG_FILE = "optional.json"
OUTBOUND_LOG_FILE = "outbound.jsonl"
DRIVERS = ("default", "spare_cli", "local_model")
OUTBOUND_DRIVERS = frozenset({"spare_cli", "local_model"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_LOCAL_EXTRACT_ENDPOINT = "http://127.0.0.1:11434/api/generate"
DEFAULT_LOCAL_SEMANTIC_ENDPOINT = "http://127.0.0.1:11434/api/embed"
MAX_EXTRACT_BYTES = 12_000
_AGY_BIN_RE = re.compile(r"(?i)^(?:agy|antigravity)(?:\.(?:exe|cmd|bat|ps1))?$")
_REDACTED_ONLY_RE = re.compile(r"^(?:«redacted»|<已遮蔽>|[\s\W_])+$", re.UNICODE)
_SAFE_SUBPROCESS_ENV_KEYS = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "TMPDIR",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "LANG", "LC_ALL", "LC_CTYPE", "TERM", "PYTHONIOENCODING", "PYTHONUTF8",
})


class SecretLeakBlockedError(RuntimeError):
    """去敏後仍偵測到疑似密鑰殘留：強制中止送出並退回預設層。"""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """防止本機 loopback 端點以 301/302/307/308 將請求轉導至外部網路。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "禁止選配模型端點跨位址重導向", headers, fp)


def build_loopback_opener() -> urllib.request.OpenerDirector:
    """建立本機直連 opener：顯式以 ProxyHandler({}) 停用系統／環境代理，並禁止跨位址重導向。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


# ---------- 安全邊界基礎判斷 ----------

def is_work_domain(domain: str | None) -> bool:
    """Q13：work 及其子領域（如 work/acme）硬禁止開啟備用帳號提煉；空白未知領域同樣 fail-closed。"""
    d = str(domain or "").strip().lower().replace("\\", "/")
    if not d:
        return True
    return d == "work" or d.startswith("work/")


def is_loopback_url(url: str | None) -> bool:
    """本機模型與語意端點硬限制：僅允許 http/https loopback（127.0.0.1、localhost、::1），且不得帶帳密。"""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").strip().lower()
    return host in LOOPBACK_HOSTS


def is_forbidden_source_path(path: str | Path | None) -> bool:
    """Q13 金鑰路徑與敏感來源檢查：原始路徑與 realpath 雙查，整合 mem.is_excluded_path 與 autoscan_history.is_sensitive。"""
    if path is None:
        return False
    raw = str(path).strip()
    if not raw:
        return False
    candidates = [raw]
    with contextlib.suppress(OSError, ValueError):
        real = os.path.realpath(raw)
        if real and real not in candidates:
            candidates.append(real)
    for cand in candidates:
        if mem.is_excluded_path(cand) or autoscan_history.is_sensitive(cand):
            return True
    return False


def isolation_violation(
    cwd: str | Path | None = None,
    *,
    state_dir: Path | None = None,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> str:
    """盲審與評測隔離統一檢查（G1 環境變數 ＋ G3／G6 工作目錄；省略 cwd 時預設檢核實際當前工作目錄）。"""
    e = os.environ if env is None else env
    if str(e.get("OMNIKIT_MEM") or "").strip().lower() in mem_gate.OFF_VALUES:
        return "G1:OMNIKIT_MEM_off"
    if str(e.get("OMNIKIT_WARROOM_HOOK") or "").strip().lower() in mem_gate.OFF_VALUES:
        return "G1:OMNIKIT_WARROOM_HOOK_off"
    if str(e.get("OMNIKIT_BLIND") or "").strip():
        return "G1:OMNIKIT_BLIND_set"
    if str(e.get("OMNIKIT_EVAL_ISOLATED") or "").strip():
        return "G1:OMNIKIT_EVAL_ISOLATED_set"
    try:
        eff_cwd: str | Path = Path.cwd() if cwd is None else cwd
    except OSError:
        return "G3:cwd_unresolvable"
    why = mem_gate.isolation_reason(eff_cwd, env=e, state_dir=state_dir, home=home)
    if why:
        return why
    return ""


def _has_forbidden_agy_agent_flag(command: list[str]) -> bool:
    """AGENTS.md §4：派送 Antigravity 無頭 CLI 嚴禁傳入自訂 --agent。"""
    if not command:
        return False
    exe = Path(str(command[0]).strip().strip("\"'")).name
    if not _AGY_BIN_RE.match(exe):
        return False
    return any(tok == "--agent" or tok.startswith("--agent=") for tok in command[1:])


def sanitize_for_outbound(
    text: str,
    *,
    state_dir: Path | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Q13 送出前雙重機密去敏＋殘留密鑰守門（不印命中內容）。"""
    if not text:
        return ""
    step1 = mem.redact(text, state_dir=state_dir, env=env)
    local_deny = (state_dir / "private-denylist.txt") if state_dir is not None else privacy_rules.LOCAL
    red_fn, _ = privacy_rules.redactor(
        environ=env,
        local=local_deny,
        extra_literals=privacy_rules.current_user_literals(env),
    )
    step2 = str(red_fn(step1) or "")
    leaked = harness_hooks.detect_secret_in_output(step2)
    if leaked:
        raise SecretLeakBlockedError(f"去敏後仍命中機密特徵（{','.join(leaked)}），已阻斷送出")
    return step2


# ---------- 每專案選配設定（預設關閉，單專案獨立） ----------

def default_config() -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "status": STATUS,
        "extract": {
            "driver": "default",
            "spare_cli": {
                "enabled": False,
                "provider": "",
                "command": [],
                "home_dir": "",
                "timeout_s": 30.0,
            },
            "local_model": {
                "enabled": False,
                "endpoint": DEFAULT_LOCAL_EXTRACT_ENDPOINT,
                "model": "",
                "timeout_s": 20.0,
            },
        },
        "semantic": {
            "enabled": False,
            "provider": "none",
            "endpoint": DEFAULT_LOCAL_SEMANTIC_ENDPOINT,
            "model": "",
            "timeout_s": 1.5,
            "weight": 0.35,
        },
    }


def config_path(state_dir: Path, project_id: str) -> Path:
    return mem.mem_dir(state_dir, project_id) / CONFIG_FILE


def _strict_bool(val: Any) -> bool:
    return val is True


def _safe_float(val: Any, default: float, *, lo: float, hi: float) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return default
    try:
        f = float(val)
    except (OverflowError, ValueError, TypeError):
        return default
    if not math.isfinite(f) or not (lo <= f <= hi):
        return default
    return f


def _valid_loopback_field(section: dict[str, Any], key: str, default_url: str) -> tuple[bool, str]:
    """未提供欄位時沿用預設位址；一旦提供則必須為合法 loopback 字串，否則回 False 強制關閉該部件。"""
    if key not in section:
        return True, default_url
    raw_val = section.get(key)
    if not isinstance(raw_val, str):
        return False, default_url
    cleaned = raw_val.strip()
    if not cleaned or not is_loopback_url(cleaned):
        return False, default_url
    return True, cleaned


def _valid_float_field(section: dict[str, Any], key: str, default: float, *, lo: float, hi: float) -> tuple[bool, float]:
    """未提供數值欄位時沿用預設值；一旦提供則必須為有限且在範圍內的數值，否則回 False 強制關閉該部件。"""
    if key not in section:
        return True, default
    val = section.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False, default
    try:
        f = float(val)
    except (OverflowError, ValueError, TypeError):
        return False, default
    if not math.isfinite(f) or not (lo <= f <= hi):
        return False, default
    return True, f


def _valid_str_field(section: dict[str, Any], key: str) -> tuple[bool, str]:
    if key not in section:
        return True, ""
    val = section.get(key)
    if not isinstance(val, str):
        return False, ""
    return True, val.strip()


def _normalize_config(raw: Any) -> dict[str, Any]:
    """正規化外部 JSON 設定；任何損壞、溢位或欄位型別異常一律 fail-closed 強制關閉該部件。"""
    cfg = default_config()
    if not isinstance(raw, dict):
        return cfg
    ext = raw.get("extract")
    if isinstance(ext, dict):
        drv = ext.get("driver")
        if isinstance(drv, str) and drv in DRIVERS:
            cfg["extract"]["driver"] = drv
        sc = ext.get("spare_cli")
        if isinstance(sc, dict):
            cmd_ok = ("command" not in sc) or (
                isinstance(sc.get("command"), list) and all(isinstance(s, str) for s in sc["command"])
            )
            cmd = [s.strip() for s in sc.get("command", []) if isinstance(s, str) and s.strip()] if cmd_ok else []
            prov_ok, prov_s = _valid_str_field(sc, "provider")
            home_ok, home_s = _valid_str_field(sc, "home_dir")
            to_ok, to_val = _valid_float_field(sc, "timeout_s", 30.0, lo=0.1, hi=300.0)
            cfg["extract"]["spare_cli"] = {
                "enabled": _strict_bool(sc.get("enabled")) and cmd_ok and prov_ok and home_ok and to_ok,
                "provider": prov_s,
                "command": cmd,
                "home_dir": home_s,
                "timeout_s": to_val,
            }
        lm = ext.get("local_model")
        if isinstance(lm, dict):
            ep_ok, ep = _valid_loopback_field(lm, "endpoint", DEFAULT_LOCAL_EXTRACT_ENDPOINT)
            mdl_ok, mdl_s = _valid_str_field(lm, "model")
            to_ok, to_val = _valid_float_field(lm, "timeout_s", 20.0, lo=0.1, hi=300.0)
            cfg["extract"]["local_model"] = {
                "enabled": _strict_bool(lm.get("enabled")) and ep_ok and mdl_ok and to_ok,
                "endpoint": ep,
                "model": mdl_s,
                "timeout_s": to_val,
            }
    sem = raw.get("semantic")
    if isinstance(sem, dict):
        raw_prov = sem.get("provider")
        prov_ok = ("provider" not in sem) or (
            isinstance(raw_prov, str) and raw_prov.strip().lower() in ("none", "ollama", "custom")
        )
        prov = raw_prov.strip().lower() if isinstance(raw_prov, str) and prov_ok else "none"
        sep_ok, sep = _valid_loopback_field(sem, "endpoint", DEFAULT_LOCAL_SEMANTIC_ENDPOINT)
        mdl_ok, mdl_s = _valid_str_field(sem, "model")
        to_ok, to_val = _valid_float_field(sem, "timeout_s", 1.5, lo=0.05, hi=30.0)
        wt_ok, wt_val = _valid_float_field(sem, "weight", 0.35, lo=0.0, hi=1.0)
        cfg["semantic"] = {
            "enabled": _strict_bool(sem.get("enabled")) and prov_ok and prov != "none" and sep_ok and mdl_ok and to_ok and wt_ok,
            "provider": prov,
            "endpoint": sep,
            "model": mdl_s,
            "timeout_s": to_val,
            "weight": wt_val,
        }
    return cfg


def load_config(state_dir: Path, project_id: str) -> dict[str, Any]:
    """唯讀載入單一專案選配設定；無檔案、格式損壞或數值溢位一律安全退回預設全關（0 寫入）。"""
    try:
        path = config_path(state_dir, project_id)
        if not path.is_file():
            return default_config()
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
        return _normalize_config(doc)
    except Exception:  # noqa: BLE001
        return default_config()


def configure_project(
    state_dir: Path,
    project_id: str,
    *,
    domain: str = "",
    extract_driver: str | None = None,
    spare_cli_enabled: bool | None = None,
    spare_cli_provider: str | None = None,
    spare_cli_command: list[str] | None = None,
    spare_cli_home: str | None = None,
    spare_cli_timeout_s: float | None = None,
    local_model_enabled: bool | None = None,
    local_model_endpoint: str | None = None,
    local_model_name: str | None = None,
    local_model_timeout_s: float | None = None,
    semantic_enabled: bool | None = None,
    semantic_provider: str | None = None,
    semantic_endpoint: str | None = None,
    semantic_model: str | None = None,
    semantic_timeout_s: float | None = None,
    semantic_weight: float | None = None,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """更新單一專案的選配設定（嚴守工作領域硬禁止、loopback 限制與隔離區拒寫）。"""
    iso = isolation_violation(cwd, state_dir=state_dir, env=env, home=home)
    if iso:
        return {"ok": False, "isolated": True, "reason": iso, "error": f"盲審或評測隔離區（{iso}），禁止修改記憶設定"}
    pid = status_mod.validate_project_id(project_id)
    dom = mem_notes.proj_domain_of(state_dir, pid, domain, env)

    if extract_driver is not None and extract_driver not in DRIVERS:
        return {"ok": False, "error": f"不支援的摘要提煉驅動：{extract_driver}（可用：{', '.join(DRIVERS)}）"}
    if local_model_endpoint is not None and not is_loopback_url(local_model_endpoint):
        return {"ok": False, "error": "本機模型 endpoint 必須為本機 loopback 位址（127.0.0.1、localhost 或 ::1）"}
    if semantic_endpoint is not None and not is_loopback_url(semantic_endpoint):
        return {"ok": False, "error": "語意搜尋 endpoint 必須為本機 loopback 位址（127.0.0.1、localhost 或 ::1）"}
    if semantic_provider is not None and semantic_provider not in ("none", "ollama", "custom"):
        return {"ok": False, "error": f"不支援的語意搜尋後端：{semantic_provider}（可用：none, ollama, custom）"}
    if spare_cli_command is not None and _has_forbidden_agy_agent_flag(spare_cli_command):
        return {"ok": False, "error": "Antigravity CLI 嚴禁傳入自訂 --agent 參數（AGENTS.md §4）"}

    with mem.mem_lock(state_dir, pid):
        cfg = load_config(state_dir, pid)
        next_driver = extract_driver if extract_driver is not None else cfg["extract"]["driver"]
        next_sc_enabled = spare_cli_enabled if spare_cli_enabled is not None else cfg["extract"]["spare_cli"]["enabled"]
        if (next_sc_enabled is True or next_driver == "spare_cli") and is_work_domain(dom):
            return {
                "ok": False,
                "forbidden_domain": True,
                "domain": dom,
                "error": f"專案 {pid} 屬於工作領域（{dom or '未知'}），依 Q13 硬禁止開啟備用帳號提煉",
            }
        cfg["extract"]["driver"] = next_driver
        sc = cfg["extract"]["spare_cli"]
        if spare_cli_enabled is not None:
            sc["enabled"] = bool(spare_cli_enabled)
        if spare_cli_provider is not None:
            sc["provider"] = spare_cli_provider.strip()
        if spare_cli_command is not None:
            sc["command"] = [str(x).strip() for x in spare_cli_command if str(x).strip()]
        if spare_cli_home is not None:
            sc["home_dir"] = spare_cli_home.strip()
        if spare_cli_timeout_s is not None:
            sc["timeout_s"] = _safe_float(spare_cli_timeout_s, sc["timeout_s"], lo=0.1, hi=300.0)

        lm = cfg["extract"]["local_model"]
        if local_model_enabled is not None:
            lm["enabled"] = bool(local_model_enabled)
        if local_model_endpoint is not None:
            lm["endpoint"] = local_model_endpoint.strip()
        if local_model_name is not None:
            lm["model"] = local_model_name.strip()
        if local_model_timeout_s is not None:
            lm["timeout_s"] = _safe_float(local_model_timeout_s, lm["timeout_s"], lo=0.1, hi=300.0)

        sem = cfg["semantic"]
        if semantic_enabled is not None:
            sem["enabled"] = bool(semantic_enabled)
        if semantic_provider is not None:
            sem["provider"] = semantic_provider.strip().lower()
        if semantic_endpoint is not None:
            sem["endpoint"] = semantic_endpoint.strip()
        if semantic_model is not None:
            sem["model"] = semantic_model.strip()
        if semantic_timeout_s is not None:
            sem["timeout_s"] = _safe_float(semantic_timeout_s, sem["timeout_s"], lo=0.05, hi=30.0)
        if semantic_weight is not None:
            sem["weight"] = _safe_float(semantic_weight, sem["weight"], lo=0.0, hi=1.0)

        cfg["schema"] = SCHEMA
        cfg["status"] = STATUS
        mem._atomic_write_text(config_path(state_dir, pid), json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    return {"ok": True, "project_id": pid, "domain": dom, "status": STATUS, "config": cfg}


# ---------- 本機送出紀錄（Q13：嚴格六欄白名單，零原文、零密鑰） ----------

OUTBOUND_ALLOWED_KEYS = ("ts", "project_id", "driver", "records", "bytes", "ok")


def outbound_log_path(state_dir: Path, project_id: str) -> Path:
    return mem.mem_dir(state_dir, project_id) / OUTBOUND_LOG_FILE


def append_outbound_log(
    state_dir: Path,
    project_id: str,
    *,
    driver: str,
    records: int,
    payload_bytes: int,
    ok: bool,
) -> dict[str, Any]:
    """記錄一筆選配驅動送出元資料：只允許固定六欄，結構上不可能混入對話原文、路徑或密鑰。"""
    pid = status_mod.validate_project_id(project_id)
    drv = driver if driver in OUTBOUND_DRIVERS else "unknown"
    entry: dict[str, Any] = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "project_id": pid,
        "driver": drv,
        "records": max(0, int(records)),
        "bytes": max(0, int(payload_bytes)),
        "ok": bool(ok),
    }
    assert tuple(entry.keys()) == OUTBOUND_ALLOWED_KEYS
    path = outbound_log_path(state_dir, pid)
    with mem.mem_lock(state_dir, pid):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read_outbound_log(
    state_dir: Path,
    project_id: str,
    *,
    limit: int = 50,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> list[dict[str, Any]]:
    """唯讀讀取本機送出紀錄（隔離區回空清單）。"""
    if isolation_violation(cwd, state_dir=state_dir, env=env, home=home):
        return []
    path = outbound_log_path(state_dir, project_id)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    with contextlib.suppress(OSError):
        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            with contextlib.suppress(ValueError):
                obj = json.loads(ln)
                if isinstance(obj, dict) and set(obj.keys()) <= set(OUTBOUND_ALLOWED_KEYS):
                    out.append({
                        "ts": str(obj.get("ts") or ""),
                        "project_id": str(obj.get("project_id") or ""),
                        "driver": str(obj.get("driver") or ""),
                        "records": int(obj.get("records") or 0),
                        "bytes": int(obj.get("bytes") or 0),
                        "ok": bool(obj.get("ok")),
                    })
    return out[-max(1, int(limit)):]


# ---------- Q5 三層可插拔摘要提煉驅動共用介面 ----------

@dataclass(frozen=True)
class ExtractRequest:
    project_id: str
    domain: str
    session_key: str
    redacted_excerpt: str
    record_count: int
    payload_bytes: int
    timeout_s: float = 20.0


@dataclass(frozen=True)
class ExtractOutput:
    driver: str
    summary: str
    delegated_to_agent: bool = False


class SummaryDriver(Protocol):
    name: str

    def extract(self, req: ExtractRequest) -> ExtractOutput: ...


def _build_extract_prompt(req: ExtractRequest) -> str:
    return (
        "請根據以下已去敏的對話節錄，用繁體中文提煉一到三句收尾摘要（做了什麼、結論、未完成事項）。\n"
        "禁止使用祈使規則句（如「以後一律…」「always…」），只客觀陳述已發生的事實，直接輸出摘要正文：\n\n"
        f"{req.redacted_excerpt}\n"
    )


class DefaultSummaryDriver:
    """預設層：不呼叫外部 CLI 或模型，保留當下 agent 自寫與下一場 backfill 節錄保底。"""

    name = "default"

    def extract(self, req: ExtractRequest) -> ExtractOutput:
        _ = req
        return ExtractOutput(driver=self.name, summary="", delegated_to_agent=True)


CliRunner = Callable[[list[str], str, dict[str, str], float], tuple[int, str, str]]


def _default_cli_runner(cmd: list[str], stdin_text: str, env: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
    cp = subprocess.run(
        cmd,
        input=stdin_text.encode("utf-8"),
        env=env,
        capture_output=True,
        timeout=timeout_s,
        shell=False,
        check=False,
    )
    return (
        cp.returncode,
        cp.stdout.decode("utf-8", errors="replace"),
        cp.stderr.decode("utf-8", errors="replace"),
    )


def _build_spare_cli_env(base_env: dict[str, str], spare_home: str) -> dict[str, str]:
    """建立備用 CLI 最小必要環境白名單：阻斷父行程 API 金鑰與主帳號目錄外洩，並關閉記憶與護欄 hook 防遞迴。"""
    child: dict[str, str] = {
        str(k): str(v)
        for k, v in base_env.items()
        if isinstance(k, str) and isinstance(v, str) and k.upper() in _SAFE_SUBPROCESS_ENV_KEYS
    }
    spare_path = Path(spare_home)
    child["HOME"] = spare_home
    child["USERPROFILE"] = spare_home
    child["APPDATA"] = str(spare_path / "AppData" / "Roaming")
    child["LOCALAPPDATA"] = str(spare_path / "AppData" / "Local")
    child["XDG_CONFIG_HOME"] = str(spare_path / ".config")
    child["XDG_DATA_HOME"] = str(spare_path / ".local" / "share")
    child["XDG_STATE_HOME"] = str(spare_path / ".local" / "state")
    child["CLAUDE_CONFIG_DIR"] = spare_home
    child["CODEX_HOME"] = spare_home
    child["OMNIKIT_SPARE_HOME"] = spare_home
    child["OMNIKIT_MEM"] = "off"
    child["OMNIKIT_HARNESS"] = "off"
    return child


class SpareCliSummaryDriver:
    """選配 1：使用者指定備用帳號之無頭 CLI，閒置時整批提煉（強制獨立備用目錄、環境白名單、stdin 餵入、shell=False）。"""

    name = "spare_cli"

    def __init__(
        self,
        command: list[str],
        *,
        home_dir: str = "",
        timeout_s: float = 30.0,
        base_env: dict[str, str] | None = None,
        runner: CliRunner | None = None,
    ) -> None:
        self.command = [str(c).strip() for c in command if str(c).strip()]
        self.home_dir = home_dir.strip() if isinstance(home_dir, str) else ""
        self.timeout_s = timeout_s
        self.base_env = dict(os.environ if base_env is None else base_env)
        self.runner = runner or _default_cli_runner

    def validate_ready(self) -> None:
        if not self.command:
            raise RuntimeError("spare_cli 未設定無頭 CLI 指令")
        if _has_forbidden_agy_agent_flag(self.command):
            raise RuntimeError("Antigravity CLI 嚴禁傳入 --agent")
        if not self.home_dir:
            raise RuntimeError("spare_cli 必須明確指定獨立備用帳號設定目錄（home_dir），禁止沿用主帳號")
        if is_forbidden_source_path(self.home_dir):
            raise RuntimeError("spare_cli home_dir 不可指向金鑰或敏感檔案路徑")
        with contextlib.suppress(OSError, ValueError):
            spare_norm = mem_gate._norm_real(self.home_dir)
            forbidden_roots = [Path.home()]
            for key in ("HOME", "USERPROFILE", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
                raw_p = str(self.base_env.get(key) or "").strip()
                if raw_p:
                    forbidden_roots.append(Path(raw_p))
            for root_p in forbidden_roots:
                with contextlib.suppress(OSError, ValueError):
                    if spare_norm == mem_gate._norm_real(root_p):
                        raise RuntimeError("spare_cli home_dir 不可與父行程主帳號目錄相同")

    def extract(self, req: ExtractRequest) -> ExtractOutput:
        self.validate_ready()
        child_env = _build_spare_cli_env(self.base_env, self.home_dir)
        prompt = _build_extract_prompt(req)
        rc, stdout, _ = self.runner(self.command, prompt, child_env, min(self.timeout_s, req.timeout_s))
        if rc != 0:
            raise RuntimeError(f"spare_cli 非零結束碼：{rc}")
        summary = (stdout or "").strip()
        if not summary:
            raise RuntimeError("spare_cli 回傳空白輸出")
        return ExtractOutput(driver=self.name, summary=summary, delegated_to_agent=False)


HttpTransport = Callable[[str, dict[str, Any], float], dict[str, Any]]


def _default_http_transport(endpoint: str, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    if not is_loopback_url(endpoint):
        raise ValueError("本機模型端點僅限 loopback 位址")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    opener = build_loopback_opener()
    with opener.open(req, timeout=timeout_s) as resp:
        raw = resp.read(256 * 1024)
    doc = json.loads(raw.decode("utf-8", errors="replace"))
    if not isinstance(doc, dict):
        raise TypeError("本機模型回傳非 JSON 物件")
    return doc


class LocalModelSummaryDriver:
    """選配 2：本機模型 HTTP loopback 端點（支援 Ollama /api/generate 與 OpenAI 相容回應格式）。"""

    name = "local_model"

    def __init__(
        self,
        endpoint: str = DEFAULT_LOCAL_EXTRACT_ENDPOINT,
        model: str = "",
        *,
        timeout_s: float = 20.0,
        transport: HttpTransport | None = None,
    ) -> None:
        self.endpoint = endpoint.strip()
        self.model = model.strip()
        self.timeout_s = timeout_s
        self.transport = transport or _default_http_transport

    def validate_ready(self) -> None:
        if not is_loopback_url(self.endpoint):
            raise RuntimeError("local_model endpoint 非本機 loopback 位址")
        if not self.model:
            raise RuntimeError("local_model 未設定模型名稱")

    def extract(self, req: ExtractRequest) -> ExtractOutput:
        self.validate_ready()
        prompt = _build_extract_prompt(req)
        if "/v1/chat/completions" in self.endpoint:
            payload: dict[str, Any] = {
                "model": self.model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
            }
        else:
            payload = {"model": self.model, "prompt": prompt, "stream": False}
        doc = self.transport(self.endpoint, payload, min(self.timeout_s, req.timeout_s))
        summary = ""
        if isinstance(doc.get("response"), str):
            summary = doc["response"].strip()
        elif isinstance(doc.get("choices"), list) and doc["choices"]:
            first = doc["choices"][0]
            if isinstance(first, dict):
                msg = first.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                    summary = msg["content"].strip()
                elif isinstance(first.get("text"), str):
                    summary = first["text"].strip()
        if not summary:
            raise RuntimeError("local_model 回傳無效或空白摘要")
        return ExtractOutput(driver=self.name, summary=summary, delegated_to_agent=False)


# ---------- 送出資料淨組裝與三層故障自動退回協調器 ----------

def _session_episodic_records(state_dir: Path, pid: str, session_key: str) -> list[dict[str, str]]:
    """讀取該場對話在 episodic.sqlite 的原始列（含 domain 與 rel_path），供領域與敏感來源雙重檢核。"""
    tail = "/" + session_key.strip()
    db = mem.mem_dir(state_dir, pid) / "episodic.sqlite"
    if not db.is_file() or len(tail) <= 1:
        return []
    rows: list[dict[str, str]] = []
    with contextlib.suppress(sqlite3.Error), contextlib.closing(mem._ro_connect(db)) as conn:
        for r in conn.execute(
            "SELECT doc_id, decided_by, body, domain, rel_path FROM docs "
            "WHERE kind = 'episodic' AND substr(rel_path, -length(?)) = ? ORDER BY rowid",
            (tail, tail),
        ):
            rows.append({
                "doc_id": str(r[0] or ""),
                "role": str(r[1] or ""),
                "text": str(r[2] or ""),
                "domain": str(r[3] or ""),
                "source_path": str(r[4] or ""),
            })
    return rows


def prepare_outbound_payload(
    records: list[dict[str, Any]],
    *,
    source_files: list[str | Path] | None = None,
    target_domain: str,
    for_spare_cli: bool,
    max_bytes: int = MAX_EXTRACT_BYTES,
    state_dir: Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """過濾金鑰路徑檔案／敏感來源、核對領域並執行雙重去敏，組裝可安全送出的純文字節錄。"""
    if for_spare_cli and is_work_domain(target_domain):
        return {"ok": False, "blocked": "work_domain_forbidden", "excerpt": "", "records": 0, "bytes": 0, "excluded_sources": 0}

    # 第一階段：全批領域預檢（不受 max_bytes 截斷影響；缺領域、非字串領域或混有 work/work/* 一律整批封鎖 0 bytes）
    for item in records:
        if not isinstance(item, dict):
            if for_spare_cli:
                return {"ok": False, "blocked": "work_domain_record", "excerpt": "", "records": 0, "bytes": 0, "excluded_sources": 0}
            continue
        raw_dom = item.get("domain")
        if not isinstance(raw_dom, str) or not raw_dom.strip():
            if for_spare_cli:
                return {"ok": False, "blocked": "work_domain_record", "excerpt": "", "records": 0, "bytes": 0, "excluded_sources": 0}
            continue
        if for_spare_cli and is_work_domain(raw_dom):
            return {"ok": False, "blocked": "work_domain_record", "excerpt": "", "records": 0, "bytes": 0, "excluded_sources": 0}

    excluded_sources = 0
    extra_items: list[dict[str, Any]] = []
    for sf in source_files or []:
        if is_forbidden_source_path(sf):
            excluded_sources += 1
            continue
        p = Path(sf)
        if not p.is_file():
            continue
        try:
            raw_txt = p.read_text(encoding="utf-8-sig", errors="replace")[:max_bytes]
        except OSError:
            continue
        extra_items.append({"role": "file", "text": raw_txt, "domain": target_domain, "source_path": str(p)})

    kept_lines: list[str] = []
    used_bytes = 0
    kept_count = 0

    for item in [*records, *extra_items]:
        if not isinstance(item, dict):
            continue
        raw_dom = item.get("domain")
        if for_spare_cli:
            if not isinstance(raw_dom, str) or not raw_dom.strip() or is_work_domain(raw_dom):
                return {"ok": False, "blocked": "work_domain_record", "excerpt": "", "records": 0, "bytes": 0,
                        "excluded_sources": excluded_sources}
            rec_dom = raw_dom.strip().lower()
        else:
            rec_dom = raw_dom.strip().lower() if isinstance(raw_dom, str) and raw_dom.strip() else target_domain
        if not mem_notes.same_domain(rec_dom, target_domain):
            continue
        src_p = item.get("source_path")
        assoc_files = list(item.get("files")) if isinstance(item.get("files"), list) else []
        raw_text = str(item.get("text") or "").strip()
        for ln in raw_text.splitlines():
            if ln.startswith("修改檔案："):
                assoc_files.extend(x.strip() for x in ln.removeprefix("修改檔案：").split(",") if x.strip())
        if is_forbidden_source_path(src_p) or any(is_forbidden_source_path(f) for f in assoc_files):
            excluded_sources += 1
            continue
        if not raw_text:
            continue
        cleaned = sanitize_for_outbound(raw_text, state_dir=state_dir, env=env).strip()
        if not cleaned or _REDACTED_ONLY_RE.fullmatch(cleaned):
            continue
        role = str(item.get("role") or "note")
        tag = "【使用者】" if role == "user" else ("【助理】" if role == "assistant" else "【摘錄】")
        flat = tag + " ".join(cleaned.split())
        remain = max_bytes - used_bytes - (1 if kept_lines else 0)
        if remain < 48:
            break
        encoded = flat.encode("utf-8")
        if len(encoded) > remain:
            flat = encoded[: max(0, remain - 3)].decode("utf-8", errors="ignore").rstrip() + "…"
        line_bytes = len(flat.encode("utf-8")) + (1 if kept_lines else 0)
        kept_lines.append(flat)
        used_bytes += line_bytes
        kept_count += 1

    excerpt = "\n".join(kept_lines)
    return {
        "ok": bool(kept_count > 0 and excerpt),
        "blocked": "" if kept_count > 0 else "empty_after_filter",
        "excerpt": excerpt,
        "records": kept_count,
        "bytes": len(excerpt.encode("utf-8")),
        "excluded_sources": excluded_sources,
    }


def _fallback_default_result(
    state_dir: Path,
    pid: str,
    session_key: str,
    dom: str,
    env: dict[str, str] | None,
    *,
    fallback_from: str = "",
    reason: str = "",
    excluded_sources: int = 0,
) -> dict[str, Any]:
    """預設層保底回傳：絕不損壞真相檔，提供既有 backfill 節錄供當下或下一場 agent 自寫。"""
    bf = mem_notes.backfill_excerpt(state_dir, pid, session_key, domain=dom, env=env)
    return {
        "ok": True,
        "status": STATUS,
        "project_id": pid,
        "domain": dom,
        "session": session_key,
        "driver": "default",
        "mode": "fallback_default" if fallback_from else "default",
        "fallback_from": fallback_from,
        "fallback_reason": reason,
        "written": False,
        "excluded_sources": excluded_sources,
        "backfill": bf if bf.get("ok") else None,
        "text": (
            f"已退回預設層（原選配驅動 {fallback_from}：{reason}）；真相檔未更動，保留預設 backfill 保底。"
            if fallback_from
            else (bf.get("text") or "預設層：由當下對話 agent 自寫收尾摘要，對話原文已保底收錄。")
        ),
    }


def resolve_configured_driver(
    cfg: dict[str, Any],
    *,
    domain: str,
    env: dict[str, str] | None = None,
    cli_runner: CliRunner | None = None,
    http_transport: HttpTransport | None = None,
) -> tuple[SummaryDriver, str, str]:
    """依專案設定挑選驅動；未啟用或違反安全邊界時回傳 (DefaultSummaryDriver(), fallback_from, reason)。"""
    ext = cfg.get("extract") if isinstance(cfg, dict) else {}
    drv_name = str((ext or {}).get("driver") or "default")
    if drv_name == "default":
        return DefaultSummaryDriver(), "", ""
    if drv_name == "spare_cli":
        sc = (ext or {}).get("spare_cli") or {}
        if sc.get("enabled") is not True:
            return DefaultSummaryDriver(), "", "spare_cli_disabled"
        if is_work_domain(domain):
            return DefaultSummaryDriver(), "spare_cli", "work_domain_forbidden"
        drv = SpareCliSummaryDriver(
            list(sc.get("command") or []),
            home_dir=str(sc.get("home_dir") or ""),
            timeout_s=float(sc.get("timeout_s") or 30.0),
            base_env=env,
            runner=cli_runner,
        )
        return drv, "", ""
    if drv_name == "local_model":
        lm = (ext or {}).get("local_model") or {}
        if lm.get("enabled") is not True:
            return DefaultSummaryDriver(), "", "local_model_disabled"
        drv_lm = LocalModelSummaryDriver(
            endpoint=str(lm.get("endpoint") or DEFAULT_LOCAL_EXTRACT_ENDPOINT),
            model=str(lm.get("model") or ""),
            timeout_s=float(lm.get("timeout_s") or 20.0),
            transport=http_transport,
        )
        return drv_lm, "", ""
    return DefaultSummaryDriver(), drv_name, "unknown_driver"


def distill_session(
    state_dir: Path,
    project_id: str,
    session_key: str,
    *,
    domain: str = "",
    records: list[dict[str, Any]] | None = None,
    source_files: list[str | Path] | None = None,
    driver: SummaryDriver | None = None,
    cli_runner: CliRunner | None = None,
    http_transport: HttpTransport | None = None,
    force: bool = False,
    max_bytes: int = MAX_EXTRACT_BYTES,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """對單一場次執行三層可插拔摘要提煉（任何異常自動安全退回預設層，絕不損壞真相檔）。"""
    iso = isolation_violation(cwd, state_dir=state_dir, env=env, home=home)
    if iso:
        return {"ok": False, "isolated": True, "reason": iso, "written": False, "text": ""}
    pid = status_mod.validate_project_id(project_id)
    key = (session_key or "").strip()
    if not key:
        return {"ok": False, "error": "缺少 session 代號", "written": False}
    dom = mem_notes.proj_domain_of(state_dir, pid, domain, env)
    if not force and mem_notes.session_has_summary(state_dir, pid, key):
        return {
            "ok": True,
            "status": STATUS,
            "project_id": pid,
            "domain": dom,
            "session": key,
            "driver": "default",
            "mode": "already_summarized",
            "written": False,
            "text": f"{key} 已有收尾摘要，略過重複提煉。",
        }

    cfg = load_config(state_dir, pid)
    if driver is not None:
        chosen: SummaryDriver = driver
        if chosen.name == "spare_cli" and is_work_domain(dom):
            return _fallback_default_result(state_dir, pid, key, dom, env,
                                            fallback_from="spare_cli", reason="work_domain_forbidden")
    else:
        chosen, fb_from, fb_why = resolve_configured_driver(
            cfg, domain=dom, env=env, cli_runner=cli_runner, http_transport=http_transport
        )
        if fb_from:
            return _fallback_default_result(state_dir, pid, key, dom, env, fallback_from=fb_from, reason=fb_why)

    if chosen.name == "default":
        return _fallback_default_result(state_dir, pid, key, dom, env)

    # 先確認選配驅動設定齊全，避免未真正送出卻誤記送出 bytes
    validate_fn = getattr(chosen, "validate_ready", None)
    if callable(validate_fn):
        try:
            validate_fn()
        except Exception as exc:  # noqa: BLE001
            return _fallback_default_result(state_dir, pid, key, dom, env,
                                            fallback_from=chosen.name, reason=type(exc).__name__)

    raw_records = records if records is not None else _session_episodic_records(state_dir, pid, key)
    try:
        prepared = prepare_outbound_payload(
            raw_records,
            source_files=source_files,
            target_domain=dom,
            for_spare_cli=(chosen.name == "spare_cli"),
            max_bytes=max_bytes,
            state_dir=state_dir,
            env=env,
        )
    except SecretLeakBlockedError:
        return _fallback_default_result(state_dir, pid, key, dom, env,
                                        fallback_from=chosen.name, reason="secret_leak_blocked")

    if not prepared["ok"]:
        return _fallback_default_result(
            state_dir, pid, key, dom, env,
            fallback_from=chosen.name,
            reason=str(prepared.get("blocked") or "empty_payload"),
            excluded_sources=int(prepared.get("excluded_sources") or 0),
        )

    timeout_s = float(
        (cfg["extract"].get(chosen.name) or {}).get("timeout_s", 20.0)
        if chosen.name in ("spare_cli", "local_model")
        else 20.0
    )
    req = ExtractRequest(
        project_id=pid,
        domain=dom,
        session_key=key,
        redacted_excerpt=prepared["excerpt"],
        record_count=int(prepared["records"]),
        payload_bytes=int(prepared["bytes"]),
        timeout_s=timeout_s,
    )

    try:
        out = chosen.extract(req)
    except Exception as exc:  # noqa: BLE001
        if chosen.name in OUTBOUND_DRIVERS:
            with contextlib.suppress(OSError):
                append_outbound_log(
                    state_dir, pid, driver=chosen.name,
                    records=req.record_count, payload_bytes=req.payload_bytes, ok=False,
                )
        return _fallback_default_result(
            state_dir, pid, key, dom, env,
            fallback_from=chosen.name,
            reason=type(exc).__name__,
            excluded_sources=int(prepared.get("excluded_sources") or 0),
        )

    if chosen.name in OUTBOUND_DRIVERS:
        with contextlib.suppress(OSError):
            append_outbound_log(
                state_dir, pid, driver=chosen.name,
                records=req.record_count, payload_bytes=req.payload_bytes, ok=True,
            )

    if out.delegated_to_agent or not out.summary.strip():
        return _fallback_default_result(
            state_dir, pid, key, dom, env,
            fallback_from=chosen.name if not out.delegated_to_agent else "",
            reason="empty_driver_output" if not out.delegated_to_agent else "",
            excluded_sources=int(prepared.get("excluded_sources") or 0),
        )

    try:
        safe_summary = sanitize_for_outbound(out.summary, state_dir=state_dir, env=env).strip()
        note_res = mem_notes.write_note(
            state_dir,
            pid,
            "summary",
            safe_summary,
            written_by="agent",
            session=key,
            domain=dom,
            source=f"optional:{chosen.name}",
            env=env,
        )
    except Exception as exc:  # noqa: BLE001
        return _fallback_default_result(
            state_dir, pid, key, dom, env,
            fallback_from=chosen.name,
            reason=type(exc).__name__,
            excluded_sources=int(prepared.get("excluded_sources") or 0),
        )

    if not note_res.get("ok"):
        return _fallback_default_result(
            state_dir, pid, key, dom, env,
            fallback_from=chosen.name,
            reason="note_admission_rejected",
            excluded_sources=int(prepared.get("excluded_sources") or 0),
        )

    return {
        "ok": True,
        "status": STATUS,
        "project_id": pid,
        "domain": dom,
        "session": key,
        "driver": chosen.name,
        "mode": "extracted",
        "fallback_from": "",
        "written": True,
        "note_id": note_res["id"],
        "unverified": note_res.get("unverified", True),
        "label": note_res.get("label", mem_notes.UNVERIFIED),
        "records": req.record_count,
        "bytes": req.payload_bytes,
        "excluded_sources": int(prepared.get("excluded_sources") or 0),
        "text": f"已由選配驅動（{chosen.name}，{STATUS}）提煉摘要 {note_res['id']}〔{mem_notes.UNVERIFIED}〕",
    }


def list_unextracted_sessions(state_dir: Path, project_id: str, *, domain: str = "",
                              min_docs: int = mem_notes.MIN_BACKFILL_DOCS,
                              env: dict[str, str] | None = None) -> list[str]:
    """找出該專案在 episodic.sqlite 中訊息數達門檻且尚未有收尾摘要的場次代號（供閒置整批提煉）。"""
    pid = status_mod.validate_project_id(project_id)
    dom = mem_notes.proj_domain_of(state_dir, pid, domain, env)
    db = mem.mem_dir(state_dir, pid) / "episodic.sqlite"
    if not db.is_file():
        return []
    summarized = {
        str(n["meta"].get("session") or "")
        for n in mem_notes.list_notes(state_dir, pid, ("summary",))
        if str(n["meta"].get("source") or "") != "compact" and mem_notes.same_domain(n["meta"].get("domain"), dom)
    }
    counts: dict[str, int] = {}
    order: list[str] = []
    with contextlib.suppress(sqlite3.Error), contextlib.closing(mem._ro_connect(db)) as conn:
        for rel_path, row_dom in conn.execute("SELECT rel_path, domain FROM docs WHERE kind = 'episodic' ORDER BY rowid"):
            if not mem_notes.same_domain(str(row_dom or ""), dom):
                continue
            key = str(rel_path or "").rsplit("/", 1)[-1].strip()
            if not key or key in summarized:
                continue
            if key not in counts:
                order.append(key)
                counts[key] = 0
            counts[key] += 1
    return [k for k in order if counts[k] >= max(1, int(min_docs))]


def distill_pending(
    state_dir: Path,
    project_id: str,
    *,
    domain: str = "",
    max_sessions: int = 5,
    driver: SummaryDriver | None = None,
    cli_runner: CliRunner | None = None,
    http_transport: HttpTransport | None = None,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """閒置時整批提煉單一專案尚未寫收尾摘要的對話場次（未開啟選配驅動時不外送，回報待補場次）。"""
    iso = isolation_violation(cwd, state_dir=state_dir, env=env, home=home)
    if iso:
        return {"ok": False, "isolated": True, "reason": iso, "processed": []}
    pid = status_mod.validate_project_id(project_id)
    dom = mem_notes.proj_domain_of(state_dir, pid, domain, env)
    sessions = list_unextracted_sessions(state_dir, pid, domain=dom, env=env)[: max(1, int(max_sessions))]
    if not sessions:
        return {
            "ok": True,
            "status": STATUS,
            "project_id": pid,
            "domain": dom,
            "processed": [],
            "extracted": 0,
            "fallbacks": 0,
            "text": f"專案 {pid} 目前沒有待整批提煉的對話。",
        }
    processed: list[dict[str, Any]] = []
    extracted_n = 0
    fallback_n = 0
    for sk in sessions:
        res = distill_session(
            state_dir,
            pid,
            sk,
            domain=dom,
            driver=driver,
            cli_runner=cli_runner,
            http_transport=http_transport,
            cwd=cwd,
            env=env,
            home=home,
        )
        processed.append(res)
        if res.get("written"):
            extracted_n += 1
        elif res.get("fallback_from"):
            fallback_n += 1
    return {
        "ok": True,
        "status": STATUS,
        "project_id": pid,
        "domain": dom,
        "processed": processed,
        "extracted": extracted_n,
        "fallbacks": fallback_n,
        "text": f"整批提煉完成（{STATUS}）：處理 {len(processed)} 場，成功寫入 {extracted_n} 筆，退回預設層 {fallback_n} 場。",
    }


def selftest() -> int:
    with tempfile.TemporaryDirectory(prefix="ok-mem-opt-st-") as tmp:
        root = Path(tmp)
        st = root / "state"
        home = root / "home"
        blank_temp = root / "blank-temp"
        proj_dir = root / "repos" / "DemoApp"
        (proj_dir / ".git").mkdir(parents=True)
        blank_temp.mkdir(parents=True)
        home.mkdir()
        env: dict[str, str] = {
            "OMNIKIT_DOMAIN_RULES": "workproj=work,subwork=work/dept",
            "TEMP": str(blank_temp),
            "TMP": str(blank_temp),
            "TMPDIR": str(blank_temp),
        }
        orig_temp_roots = mem_gate._temp_roots
        mem_gate._temp_roots = lambda _e: [mem_gate._norm_raw(blank_temp), mem_gate._norm_real(blank_temp)]
        try:
            # 1. 預設全關
            cfg0 = load_config(st, "DemoApp")
            assert cfg0["status"] == STATUS and cfg0["extract"]["driver"] == "default"
            assert cfg0["extract"]["spare_cli"]["enabled"] is False and cfg0["semantic"]["enabled"] is False

            # 2. 工作領域硬禁止開啟備用帳號
            bad_work = configure_project(st, "WorkProj", extract_driver="spare_cli", spare_cli_enabled=True,
                                         cwd=proj_dir, home=home, env=env)
            assert bad_work["ok"] is False and bad_work.get("forbidden_domain") is True
            bad_sub = configure_project(st, "SubWork", spare_cli_enabled=True, cwd=proj_dir, home=home, env=env)
            assert bad_sub["ok"] is False and bad_sub.get("forbidden_domain") is True

            # 3. 單專案開啟＋備用設定目錄＋送出去敏＋金鑰路徑剔除＋日誌僅六欄
            ok_cfg = configure_project(
                st, "DemoApp", extract_driver="spare_cli", spare_cli_enabled=True,
                spare_cli_command=["spare-cli", "--headless"],
                spare_cli_home=str(home / "spare-account"),
                cwd=proj_dir, home=home, env=env,
            )
            assert ok_cfg["ok"] is True
            assert load_config(st, "OtherApp")["extract"]["spare_cli"]["enabled"] is False

            secret_file = root / ".env"
            fake_env_val = "sk-proj-" + "Q" * 24
            secret_file.write_text(f"API_KEY={fake_env_val}\n", encoding="utf-8")
            captured: list[str] = []

            def fake_runner(cmd: list[str], stdin_txt: str, cenv: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
                assert cenv.get("OMNIKIT_MEM") == "off"
                assert "OMNIKIT_DOMAIN_RULES" not in cenv
                captured.append(stdin_txt)
                return 0, "完成了選配層介面設計與離線批次測試驗證。", ""

            fake_tok = "ghp_" + "A" * 30
            res = distill_session(
                st, "DemoApp", "sess-1",
                records=[{"role": "user", "text": f"請幫忙檢查 token {fake_tok} 的處理", "domain": "personal"}],
                source_files=[secret_file],
                cli_runner=fake_runner,
                cwd=proj_dir, home=home, env=env,
            )
            assert res["ok"] is True and res["written"] is True and res["excluded_sources"] == 1
            assert fake_tok not in captured[0] and "sk-proj-" not in captured[0]
            logs = read_outbound_log(st, "DemoApp", cwd=proj_dir, home=home, env=env)
            assert len(logs) == 1 and tuple(logs[0].keys()) == OUTBOUND_ALLOWED_KEYS
            assert fake_tok not in json.dumps(logs) and "完成了選配層" not in json.dumps(logs)

            # 4. 選配驅動故障自動退回預設層，既有真相檔完好
            notes_before = len(mem_notes.list_notes(st, "DemoApp", ("summary",)))

            def broken_runner(cmd: list[str], stdin_txt: str, cenv: dict[str, str], timeout_s: float) -> tuple[int, str, str]:
                raise subprocess.TimeoutExpired(cmd, timeout_s)

            fb = distill_session(
                st, "DemoApp", "sess-2",
                records=[{"role": "user", "text": "測試逾時退回預設層", "domain": "personal"}],
                cli_runner=broken_runner,
                cwd=proj_dir, home=home, env=env,
            )
            assert fb["ok"] is True and fb["driver"] == "default" and fb["fallback_from"] == "spare_cli"
            assert len(mem_notes.list_notes(st, "DemoApp", ("summary",))) == notes_before
        finally:
            mem_gate._temp_roots = orig_temp_roots
    print("mem_optional.py selftest：全部通過")
    return 0


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            s.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    ap = argparse.ArgumentParser(description=f"OmniKit 記憶選配層核心（{STATUS}）")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
