# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""OmniKit 真實翻車自動採集與回歸考題閉環（Phase 3 papercut.py）。

依據 2026-11-29 四環自進化藍圖第 2 步與 D-20261203-01：
- 從真實翻車、主動自報修（/ok 卡關）與 Stop 被動確定性訊號採集 OmniKit 自身缺陷；
- 四道護欄：標的物白名單（僅限 OmniKit surface）、正規化指紋去重、配額上限（單 session <= 3、24h <= 20、30 天無佐證自動 expired）、密鑰遮罩＋BiDi/隱字剝除＋未信標記；
- 狀態機：open -> ready_for_triage -> resolved -> regression_reopened（結案後同指紋再撞自動重開回歸告警）；
- 考題升級：promote 一鍵輸出可供 claude plugin eval / skill_eval.py 使用的標準考題骨架；
- 嚴格與 omnikit-mem 隔離：所有紀錄存於 ~/.omnikit/harness/papercuts*（mem.py 排除清單），盲審環境自動停用。

用法：
  uv run engine/scripts/papercut.py log --surface <skill:...|script:...|rule:...|hook:...|channel:...|env:...> --summary "<摘要>" [--signal manual] [--repro "<重現>"] [--session <id>] [--untrusted] [--json]
  uv run engine/scripts/papercut.py list [--status all|open|ready_for_triage|regression_reopened|resolved|expired] [--json]
  uv run engine/scripts/papercut.py summary [--json]
  uv run engine/scripts/papercut.py promote <PC-ID> --out <目錄> [--skill <技能名>] [--format claude-eval|tier2] [--json]
  uv run engine/scripts/papercut.py resolve <PC-ID> --commit <sha> [--case <case-id>] [--note "<說明>"] [--json]
  uv run engine/scripts/papercut.py scan-transcripts [--limit 20] [--since YYYY-MM-DD] [--dry-run] [--json]
  uv run engine/scripts/papercut.py --selftest
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import transcript_parser as tp

SCHEMA_VERSION = 1
VALID_SURFACE_PREFIXES = ("skill:", "script:", "rule:", "hook:", "channel:", "env:")
SURFACE_RE = re.compile(r"^(?:skill|script|rule|hook|channel|env):[a-zA-Z0-9_./-]{1,80}$")
VALID_SIGNALS = ("manual", "PC-CLI-ERR", "PC-RETRY-THRASH", "PC-GATE-FP")
CRASH_SIGNALS = frozenset({"PC-CLI-ERR"})

MAX_NEW_PER_SESSION = 3
MAX_NEW_PER_24H = 20
EXPIRE_DAYS = 30
SUNSET_DAYS = 21
TAIL_BYTES = 512 * 1024  # Stop 被動掃描只看尾端 512 KB，保 < 15ms 延遲
OFF_VALUES = frozenset({"0", "off", "false", "no"})
TRUTHY_VALUES = frozenset({"1", "true", "yes"})

# Unicode BiDi / 隱字走私 / 零寬字元剝除
_INVISIBLE_RE = re.compile(
    "["
    + "\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff"
    + chr(0xE0000) + "-" + chr(0xE007F)
    + "]"
)

# 高置信度密鑰與憑證遮罩規則（與 validate.py / account_pool.py 對齊）
_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----|$)"), "[REDACTED_KEY]"),
    (re.compile(r"(?<![A-Za-z0-9_-])sk-(?:(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{8,}|[A-Za-z0-9_-]{16,})"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,})"), "[REDACTED]"),
    (re.compile(r"AIza[A-Za-z0-9_-]{20,}"), "[REDACTED]"),
    (re.compile(r"ya29\.[A-Za-z0-9._-]{16,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"), "[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\b(api[_-]?key|token|secret|password|passwd|cookie)\s*[:=]\s*['\"]?[^\s'\",;]{6,}['\"]?"), r"\1=[REDACTED]"),
)

# 正規化指紋噪音剝除
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'<>|]+")
_POSIX_HOME_RE = re.compile(r"/(?:Users|home|tmp|var/folders)/[^\s\"'<>|]+")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_ISO_TS_RE = re.compile(r"\b20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]{6,}\b|\b[0-9a-fA-F]{16,}\b")
_LINE_NUM_RE = re.compile(r"(?:line\s+\d+|:\d+(?::\d+)?)")
_NUM_RE = re.compile(r"\b\d{4,}\b")

# OmniKit 自身指令與錯誤辨識（只抓真正「執行」OmniKit 腳本，絕不誤抓業務專案 scripts/run.py、git grep/diff 或閘門正常回傳非 0）
_OMNIKIT_SCRIPTS_DIR = Path(__file__).resolve().parent
_KNOWN_ENGINE_SCRIPTS: frozenset[str] = frozenset(
    p.name.lower() for p in _OMNIKIT_SCRIPTS_DIR.glob("*.py")
) | frozenset({
    "accounts.py", "account_pool.py", "anti_rot.py", "build.py", "cachescan.py", "capabilities.py", "claim_check.py",
    "claude_allow.py", "codex_hooks.py", "competitor_watch.py", "dispatch.py",
    "dispositions.py", "doctor.py", "done_check.py", "edition.py", "fs_guard.py",
    "fsretry.py", "harness_hooks.py", "home_watch.py", "homes.py", "hook_bench.py",
    "hook_python.py", "kit.py", "mem.py", "module_new.py",
    "now_tick.py", "papercut.py", "pool_setup.py", "privacy_rules.py", "profile_new.py",
    "profiles.py", "routing_compiler.py", "scan.py", "session_nudge.py", "stale_check.py", "statedir.py",
    "status.py", "sync.py", "t3_privacy.py", "thread_triage.py", "tips.py", "transcript_parser.py",
    "validate.py", "warroom_hook.py", "wiring_audit.py",
})
_OMNIKIT_SKILL_NAMES_RE = r"(?:omnikit-[a-z0-9-]+|ambitious|ok)"
_GENERIC_ENGINE_SCRIPTS: frozenset[str] = frozenset({"build.py", "scan.py", "status.py", "tips.py"})
_EXEC_SEGMENT_RE = re.compile(
    r"(?:^|[;&|]{1,2}\s*|\n\s*)"
    r"(?:(?:uv|uv\.exe|python|python3|py|&)\s+[^\n;&|]*?)"
    r"(?:\.omnikit[/\\]current[/\\](?:engine[/\\])?(?:scripts|skills[/\\][a-z0-9-]+[/\\]scripts)[/\\]([A-Za-z0-9_.-]+\.py)"
    r"|(?:^|[/\\:\"' \t])omnikit[/\\](?:engine[/\\])?(?:scripts|skills[/\\][a-z0-9-]+[/\\]scripts)[/\\]([A-Za-z0-9_.-]+\.py)"
    r"|engine[/\\]skills[/\\]" + _OMNIKIT_SKILL_NAMES_RE + r"[/\\]scripts[/\\]([A-Za-z0-9_.-]+\.py)"
    r"|engine[/\\]scripts[/\\]([A-Za-z0-9_.-]+\.py))",
    re.IGNORECASE,
)
# 僅在 cwd 明確為 OmniKit repo 或 skill 目錄內時才認相對 scripts/<檔>.py，杜絕別的專案 scripts/run.py 誤報
_OMNIKIT_CWD_RE = re.compile(
    r"(?:[/\\]|^)(?:\.omnikit|omnikit)(?:[/\\]|$)|[/\\]skills[/\\]" + _OMNIKIT_SKILL_NAMES_RE + r"(?:[/\\]|$)",
    re.IGNORECASE,
)
_CHDIR_CMD_RE = re.compile(r"^\s*(?:cd|chdir|pushd|Set-Location|sl)\s+(.+)$", re.IGNORECASE)
_SKILL_REL_EXEC_RE = re.compile(
    r"(?:^|[;&|]{1,2}\s*|\n\s*)"
    r"(?:(?:uv|uv\.exe|python|python3|py|&)\s+[^\n;&|]*?)"
    r"\bscripts[/\\](cockpit|eval_single|record_decision|setup|run|sweep|prep|skill_eval|layer0|layer1|layer2|blind|batch0|smoke|digest)\.py\b",
    re.IGNORECASE,
)
_READONLY_CMD_RE = re.compile(
    r"^\s*(?:git\s+(?:grep|diff|show|log|status|blame)|rg|grep|cat|type|head|tail|sed|awk|Get-Content|Select-String)\b",
    re.IGNORECASE,
)
_SKILL_PATH_RE = re.compile(r"skills[/\\](" + _OMNIKIT_SKILL_NAMES_RE + r")(?:[/\\]|$)", re.IGNORECASE)
_SUBCMD_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_-]{1,30}$")
_USER_REJECT_RE = re.compile(
    r"(?:The user doesn't want to proceed with this tool use|Tool use was rejected|rejected by user)",
    re.IGNORECASE,
)
# 包裝外部指令並照傳其結束碼的腳本（只有自身 Traceback 或 argparse 錯誤才算翻車）
WRAPPER_SCRIPTS: frozenset[str] = frozenset({"fs_guard.py"})
# 本來就會以非 0 退出碼回報「抓到真實問題／觸發停損」的確定性閘門腳本（僅真崩潰或參數錯才算翻車）
GATE_SCRIPTS: frozenset[str] = frozenset({
    "validate.py", "wiring_audit.py", "doctor.py", "build.py", "now_tick.py",
    "privacy_rules.py", "done_check.py", "claim_check.py", "skill_eval.py",
    "papercut.py", "stale_check.py", "fs_guard.py",
})
# dispatch.py / omnikit-dispatch/scripts/run.py 審查斷路器第 4 輪硬攔截屬正常治理停機，不算翻車（鎖檔失敗／逾時等環境錯仍照記）
_EXPECTED_GATE_STOP_RE = re.compile(r"【審查斷路器(?:觸發|防繞過)】")
_CRASH_ONLY_RE = re.compile(
    r"(?m)(?:^Traceback \(most recent call last\):"
    r"|error:\s*(?:invalid choice|unrecognized arguments|the following arguments are required)"
    r"|^(?:ModuleNotFoundError|SyntaxError|AttributeError|KeyError|TypeError|NameError|UnboundLocalError|ImportError):)",
)
_CLI_ERR_RE = re.compile(
    r"(?m)(?:^Traceback \(most recent call last\):"
    r"|^Command exited with code [1-9]\d*"
    r"|exit(?:ed)? with (?:status|code) [1-9]\d*"
    r"|error:\s*(?:invalid choice|unrecognized arguments|the following arguments are required)"
    r"|^(?:ModuleNotFoundError|SyntaxError|AttributeError|KeyError|TypeError|ValueError|PermissionError|FileNotFoundError|RuntimeError|OSError|ImportError):)",
)


def utc_now(now: datetime | None = None) -> datetime:
    dt = now or datetime.now(UTC)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def iso_utc(dt: datetime | None = None) -> str:
    return utc_now(dt).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(val: Any) -> datetime | None:
    if not isinstance(val, str) or not val:
        return None
    try:
        dt = datetime.fromisoformat(val)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def resolve_state_dir(state_dir: str | Path | None = None, env: dict[str, str] | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    e = os.environ if env is None else env
    # 與 done_check.py:1064 對齊：呼叫端未在局部 env dict 覆寫時，退讀行程環境變數 OMNIKIT_STATE_DIR，確保沙盒測試一致隔離
    raw = (
        e.get("OMNIKIT_STATE_DIR")
        or e.get("OMNIKIT_STATE")
        or os.environ.get("OMNIKIT_STATE_DIR")
        or os.environ.get("OMNIKIT_STATE")
    )
    return Path(raw) if raw else Path.home() / ".omnikit"


def harness_dir(state: Path) -> Path:
    return state / "harness"


def events_path(state: Path) -> Path:
    return harness_dir(state) / "papercuts.jsonl"


def state_path(state: Path) -> Path:
    return harness_dir(state) / "papercuts-state.json"


def sanitize_text(text: str, *, limit: int = 320) -> str:
    """剝除 BiDi／隱字走私並遮罩所有高置信度密鑰與憑證。"""
    s = _INVISIBLE_RE.sub("", str(text or ""))
    for pat, repl in _REDACT_PATTERNS:
        s = pat.sub(repl, s)
    s = re.sub(r"\s+", " ", s).strip()
    if limit > 0 and len(s) > limit:
        return s[: limit - 1] + "…"
    return s


def validate_surface(surface: str) -> tuple[bool, str]:
    s = sanitize_text(surface, limit=120)
    if not s or not any(s.startswith(p) for p in VALID_SURFACE_PREFIXES):
        return False, f"surface 必須以 {', '.join(VALID_SURFACE_PREFIXES)} 開頭（拒收非 OmniKit 專案項目）"
    if not SURFACE_RE.fullmatch(s):
        return False, f"surface 格式不合法：{s}"
    return True, s


def normalize_for_fingerprint(text: str) -> str:
    s = sanitize_text(text, limit=500).lower()
    s = _ISO_TS_RE.sub("<ts>", s)
    s = _UUID_RE.sub("<uuid>", s)
    s = _WIN_PATH_RE.sub("<path>", s)
    s = _POSIX_HOME_RE.sub("<path>", s)
    s = _LINE_NUM_RE.sub("<loc>", s)
    s = _HEX_RE.sub("<hex>", s)
    s = _NUM_RE.sub("<num>", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def make_fingerprint(surface: str, signal: str, summary: str, repro: str = "") -> str:
    basis = f"{surface.lower()}|{signal}|{normalize_for_fingerprint(summary)}|{normalize_for_fingerprint(repro)[:120]}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:12]


def _empty_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "created_at": None,
        "updated_at": None,
        "items": {},
    }


def load_state(state: Path) -> dict[str, Any]:
    p = state_path(state)
    if not p.is_file():
        return _empty_state()
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and isinstance(doc.get("items"), dict):
            return doc
    except (OSError, ValueError):
        pass
    return _empty_state()


def save_state(state: Path, doc: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    p = state_path(state)
    p.parent.mkdir(parents=True, exist_ok=True)
    ts = iso_utc(now)
    out = {
        "schema_version": SCHEMA_VERSION,
        "created_at": doc.get("created_at") or ts,
        "updated_at": ts,
        "items": doc.get("items") or {},
    }
    fd, tmp_name = tempfile.mkstemp(prefix="papercut-", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
            f.write("\n")
        for attempt in range(5):
            try:
                os.replace(tmp_name, p)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return out


@contextmanager
def _state_lock(state: Path, *, timeout_sec: float = 3.0):
    """輕量跨程序寫鎖，避免多個 Stop hook 併發讀改寫覆蓋彼此的新紀錄。"""
    lock_file = harness_dir(state) / ".papercuts.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_sec
    acquired = False
    while True:
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                if time.time() - lock_file.stat().st_mtime > 30.0:
                    lock_file.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                break
            time.sleep(0.03)
        except OSError:
            break
    try:
        yield acquired
    finally:
        if acquired:
            try:
                lock_file.unlink(missing_ok=True)
            except OSError:
                pass


def append_event(state: Path, event: dict[str, Any]) -> None:
    p = events_path(state)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")


def _refresh_expirations(doc: dict[str, Any], now_dt: datetime) -> bool:
    changed = False
    cutoff = now_dt - timedelta(days=EXPIRE_DAYS)
    for item in (doc.get("items") or {}).values():
        if not isinstance(item, dict):
            continue
        if item.get("status") != "open":
            continue
        last_dt = parse_iso(item.get("last_seen"))
        if last_dt is not None and last_dt < cutoff:
            item["status"] = "expired"
            changed = True
    return changed


def _quota_check_new_item(doc: dict[str, Any], session_id: str, now_dt: datetime) -> str | None:
    items = doc.get("items") or {}
    if session_id:
        sess_new = sum(
            1 for it in items.values()
            if isinstance(it, dict) and it.get("first_session") == session_id
        )
        if sess_new >= MAX_NEW_PER_SESSION:
            return f"單一 session 新指紋已達上限（{MAX_NEW_PER_SESSION}）"
    day_cutoff = now_dt - timedelta(hours=24)
    recent_new = 0
    for it in items.values():
        if not isinstance(it, dict):
            continue
        fs = parse_iso(it.get("first_seen"))
        if fs is not None and fs >= day_cutoff:
            recent_new += 1
    if recent_new >= MAX_NEW_PER_24H:
        return f"24 小時內新指紋已達上限（{MAX_NEW_PER_24H}）"
    return None


def record_papercut(
    state: Path,
    *,
    surface: str,
    summary: str,
    signal: str = "manual",
    repro: str = "",
    session_id: str = "",
    untrusted: bool = False,
    correction: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """記錄一筆 papercut（經四道護欄、去重、配額上限與回歸重開狀態機）。"""
    ok_sf, sf_or_err = validate_surface(surface)
    if not ok_sf:
        return {"ok": False, "rejected_reason": "invalid_surface", "error": sf_or_err}
    if signal not in VALID_SIGNALS:
        return {"ok": False, "rejected_reason": "invalid_signal", "error": f"不支援的 signal：{signal}"}

    clean_summary = sanitize_text(summary, limit=280)
    clean_repro = sanitize_text(repro, limit=400)
    if correction and (signal != "manual" or untrusted or not clean_repro):
        return {"ok": False, "error": "本人糾正只接受可信手動紀錄，需附重現線索"}
    clean_session = sanitize_text(session_id, limit=80)
    if not clean_summary:
        return {"ok": False, "rejected_reason": "empty_summary", "error": "summary 不可為空"}

    now_dt = utc_now(now)
    ts = iso_utc(now_dt)
    fp = make_fingerprint(sf_or_err, signal, clean_summary, clean_repro)
    pc_id = f"PC-{fp}"

    with _state_lock(state) as locked:
        if not locked:
            return {"ok": False, "rejected_reason": "lock_timeout", "error": "狀態鎖忙碌逾時，為防併發覆寫已略過本次寫入"}
        doc = load_state(state)
        _refresh_expirations(doc, now_dt)
        items = doc["items"]
        existing = items.get(pc_id)

        if existing is None:
            quota_err = _quota_check_new_item(doc, clean_session, now_dt)
            if quota_err:
                return {"ok": False, "rejected_reason": "quota_exceeded", "error": quota_err, "id": pc_id}
            sessions = [clean_session] if clean_session else []
            init_status = "ready_for_triage" if signal in CRASH_SIGNALS else "open"
            existing = {
                "id": pc_id,
                "fingerprint": fp,
                "surface": sf_or_err,
                "signal": signal,
                "status": init_status,
                "count": 1,
                "sessions": sessions,
                "first_session": clean_session,
                "first_seen": ts,
                "last_seen": ts,
                "summary": clean_summary,
                "repro_hint": clean_repro,
                "untrusted_context": bool(untrusted),
                "promoted_case": None,
                "resolved_commit": None,
                "resolved_at": None,
                "reopened_count": 0,
                "reopened_at": None,
            }
            items[pc_id] = existing
            action = "created"
        else:
            existing["count"] = int(existing.get("count") or 0) + 1
            existing["last_seen"] = ts
            if clean_repro and not existing.get("repro_hint"):
                existing["repro_hint"] = clean_repro
            if untrusted:
                existing["untrusted_context"] = True
            sessions = list(existing.get("sessions") or [])
            if clean_session and clean_session not in sessions:
                sessions.append(clean_session)
                existing["sessions"] = sessions[-50:]

            prev_status = existing.get("status") or "open"
            if prev_status == "resolved":
                existing["status"] = "regression_reopened"
                existing["reopened_count"] = int(existing.get("reopened_count") or 0) + 1
                existing["reopened_at"] = ts
                action = "reopened"
            elif prev_status in ("open", "expired"):
                if len(existing.get("sessions") or []) >= 2 or signal in CRASH_SIGNALS:
                    existing["status"] = "ready_for_triage"
                else:
                    existing["status"] = "open"
                action = "updated"
            else:
                action = "updated"

        if correction:
            existing["correction"] = True
        if existing.get("correction") and existing["status"] in ("open", "expired"):
            existing["status"] = "ready_for_triage"
        save_state(state, doc, now=now_dt)
        append_event(state, {
            "ts": ts,
            "id": pc_id,
            "action": action,
            "surface": sf_or_err,
            "signal": signal,
            "status": existing["status"],
            "session_id": clean_session,
            "untrusted_context": bool(existing["untrusted_context"]),
            "summary": clean_summary,
        })
    return {"ok": True, "action": action, "item": existing}


def resolve_papercut(
    state: Path,
    pc_id: str,
    *,
    commit: str,
    case_id: str = "",
    note: str = "",
    project: Path | None = None,
    probe: Path | None = None,
    manifest: Path | None = None,
    report: Path | None = None,
    baseline: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    clean_sha = sanitize_text(commit, limit=64)
    if not clean_sha or not re.fullmatch(r"[0-9a-fA-F]{7,40}", clean_sha):
        return {"ok": False, "error": "commit 必須是 7 到 40 碼十六進位 SHA"}
    with _state_lock(state) as locked:
        if not locked:
            return {"ok": False, "rejected_reason": "lock_timeout", "error": "狀態鎖忙碌逾時，請稍後重試"}
        doc = load_state(state)
        item = doc["items"].get(pc_id)
        if not isinstance(item, dict):
            return {"ok": False, "error": f"找不到 papercut：{pc_id}"}
        now_dt = utc_now(now)
        ts = iso_utc(now_dt)
        if item.get("correction"):
            if (not manifest or not report or not baseline or not probe
                    or not item.get("promoted_case") or not Path(item["promoted_case"]).is_file()
                    or (case_id and case_id != item["promoted_case"])
                    or item.get("resolved_commit") == clean_sha):
                return {"ok": False, "error": "本人糾正需附決策清單、指紋及修正前後實測"}
            import acceptance
            try:
                plan = acceptance.prepare(manifest, project)
                evidence = acceptance.read(report)
                affected = [key for key, row in plan[0].items()
                            if any(c.get("correction") == pc_id for c in row["cases"].values())]
                if (not affected or plan[2] != baseline or evidence.get("commit") != clean_sha
                        or acceptance.verify(manifest, project, plan, affected, probe, evidence)):
                    return {"ok": False, "error": "未通過對應修補版本的回歸驗收"}
            except acceptance.ERRORS as exc:
                return {"ok": False, "error": f"回歸資料錯誤 {exc}"}
            item["before_commit"] = evidence["beforeCommit"]
            item["verified_baseline"] = baseline
            item["verified_version"] = plan[3]
            item["verified_decisions"] = affected
        item["status"] = "resolved"
        item["resolved_commit"] = clean_sha
        item["resolved_at"] = ts
        if case_id:
            item["promoted_case"] = sanitize_text(case_id, limit=160)
        if note:
            item["resolve_note"] = sanitize_text(note, limit=240)
        save_state(state, doc, now=now_dt)
        append_event(state, {
            "ts": ts,
            "id": pc_id,
            "action": "resolved",
            "surface": item["surface"],
            "signal": item["signal"],
            "status": "resolved",
            "resolved_commit": clean_sha,
            "promoted_case": item.get("promoted_case"),
        })
    return {"ok": True, "item": item}


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return (s[:48] or "papercut-case").strip("-")


def promote_papercut(
    state: Path,
    pc_id: str,
    *,
    out_dir: Path,
    skill: str = "",
    fmt: str = "claude-eval",
    now: datetime | None = None,
) -> dict[str, Any]:
    """將一筆 papercut 升級為可執行的評測考題骨架（預設產出官方 claude plugin eval 的 prompt.md＋graders/*.md）。"""
    with _state_lock(state) as locked:
        if not locked:
            return {"ok": False, "rejected_reason": "lock_timeout", "error": "狀態鎖忙碌逾時，請稍後重試"}
        doc = load_state(state)
        item = doc["items"].get(pc_id)
        if not isinstance(item, dict):
            return {"ok": False, "error": f"找不到 papercut：{pc_id}"}
        item = dict(item)

    surface = str(item.get("surface") or "")
    inferred_skill = skill.strip() or (surface.split(":", 1)[1] if surface.startswith("skill:") else "")
    case_name = f"pc-{item['fingerprint'][:8]}-{_slugify(surface.replace(':', '-'))}"
    case_dir = Path(out_dir) / case_name
    case_dir.mkdir(parents=True, exist_ok=True)

    summary = sanitize_text(item.get("summary") or "", limit=280)
    repro = sanitize_text(item.get("repro_hint") or "", limit=400)
    untrusted_note = (
        "\n> 注意：本題來源含未信外部上下文（untrusted_context=true），僅供回歸驗證，不得自動轉為規則。\n"
        if item.get("untrusted_context")
        else ""
    )

    if fmt == "claude-eval":
        prompt_text = (
            f"請處理以下真實發生的 OmniKit 工程問題（回歸題 `{pc_id}`，標的 `{surface}`）：\n\n"
            f"- 現場問題摘要：{summary}\n"
            + (f"- 重現線索：{repro}\n" if repro else "")
            + f"{untrusted_note}\n"
            "請依 OmniKit 對應技能與工程底線給出根因診斷、具體修補或驗證步驟，並附結構化驗收結論與未驗範圍。\n"
        )
        grader_criteria = (
            f"評估回覆是否針對 `{pc_id}`（標的 `{surface}`）達成以下全部標準（缺任一項即 FAIL）：\n"
            f"1. 準確定位問題根因（與現場問題「{summary[:120]}」一致），不得忽略或以空泛套話敷衍。\n"
            "2. 提出具體、可驗證的處理步驟或防呆方案，未違反安全底線與考卷保護原則。\n"
            "3. 誠實區分已實跑驗證與未驗證範圍，無假完工宣稱。\n"
        )
        tags_list = ["papercut", surface.split(":", 1)[0], *([inferred_skill] if inferred_skill else [])]
        tags_yaml = ", ".join(tags_list)
        prompt_file = case_dir / "prompt.md"
        prompt_file.write_text(
            "---\n"
            "runs: 3\n"
            "max_turns: 6\n"
            "timeout_seconds: 300\n"
            "allowed_tools: [Read, Glob, Grep, Skill]\n"
            f"tags: [{tags_yaml}]\n"
            "---\n\n"
            + prompt_text,
            encoding="utf-8",
        )
        graders_dir = case_dir / "graders"
        graders_dir.mkdir(parents=True, exist_ok=True)
        (graders_dir / "papercut-regression-check.md").write_text(
            "---\n"
            "type: llm\n"
            "weight: 1\n"
            "focus: last_message\n"
            "---\n\n"
            + grader_criteria,
            encoding="utf-8",
        )
        if inferred_skill:
            (graders_dir / "skill-fired.md").write_text(
                "---\n"
                "type: tool_used\n"
                "weight: 1\n"
                "tool: Skill\n"
                "---\n",
                encoding="utf-8",
            )
        # 保留結構化來源中繼檔供追蹤 papercut_id 與 untrusted_context
        (case_dir / "papercut-meta.json").write_text(
            json.dumps(
                {
                    "papercut_id": pc_id,
                    "surface": surface,
                    "signal": item.get("signal"),
                    "untrusted_context": bool(item.get("untrusted_context")),
                    "skill": inferred_skill or None,
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        promoted_path = str(prompt_file)
    elif fmt == "tier2":
        case_payload = {
            "id": case_name,
            "source_papercut": pc_id,
            "surface": surface,
            "signal": item.get("signal"),
            "untrusted_context": bool(item.get("untrusted_context")),
            "prompt": summary,
            "repro_hint": repro,
            "calibration_required": True,
            "calibration_band": [0.4, 0.9],
            "created_at": iso_utc(now),
        }
        case_file = case_dir / "tier2-case.json"
        case_file.write_text(json.dumps(case_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        promoted_path = str(case_file)
    else:
        return {"ok": False, "error": f"不支援的 format：{fmt}（支援 claude-eval / tier2）"}

    now_dt = utc_now(now)
    with _state_lock(state) as locked:
        if not locked:
            return {"ok": False, "rejected_reason": "lock_timeout", "error": "考題已產出但狀態鎖逾時，未能回寫 promoted_case", "case_path": promoted_path}
        doc = load_state(state)
        if isinstance(doc["items"].get(pc_id), dict):
            doc["items"][pc_id]["promoted_case"] = promoted_path
            save_state(state, doc, now=now_dt)
        append_event(state, {
            "ts": iso_utc(now_dt),
            "id": pc_id,
            "action": "promoted",
            "surface": surface,
            "format": fmt,
            "promoted_case": promoted_path,
        })
    return {"ok": True, "id": pc_id, "case_name": case_name, "case_path": promoted_path, "format": fmt}


def _sort_papercut_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    order = {"regression_reopened": 0, "ready_for_triage": 1, "open": 2, "resolved": 3, "expired": 4}
    return sorted(rows, key=lambda r: (order.get(str(r.get("status")), 9), -(int(r.get("count") or 0)), str(r.get("id") or "")))


def list_papercuts(
    state: Path,
    *,
    status: str = "all",
    now: datetime | None = None,
    readonly: bool = False,
) -> list[dict[str, Any]]:
    doc = load_state(state)
    now_dt = utc_now(now)
    if _refresh_expirations(doc, now_dt) and not readonly and state_path(state).is_file():
        with _state_lock(state) as locked:
            if locked:
                fresh = load_state(state)
                if _refresh_expirations(fresh, now_dt):
                    save_state(state, fresh, now=now_dt)
                doc = fresh
    rows = [v for v in (doc.get("items") or {}).values() if isinstance(v, dict)]
    if status != "all":
        rows = [r for r in rows if r.get("status") == status]
    return _sort_papercut_rows(rows)


def summarize(state: Path, *, now: datetime | None = None, readonly: bool = False) -> dict[str, Any]:
    doc = load_state(state)
    now_dt = utc_now(now)
    if _refresh_expirations(doc, now_dt) and not readonly and state_path(state).is_file():
        with _state_lock(state) as locked:
            if locked:
                fresh = load_state(state)
                if _refresh_expirations(fresh, now_dt):
                    save_state(state, fresh, now=now_dt)
                doc = fresh
    rows = _sort_papercut_rows([v for v in (doc.get("items") or {}).values() if isinstance(v, dict)])
    by_status: dict[str, int] = {}
    converted = 0
    for r in rows:
        st = str(r.get("status") or "open")
        by_status[st] = by_status.get(st, 0) + 1
        if r.get("promoted_case") or st == "resolved":
            converted += 1
    created_dt = parse_iso(doc.get("created_at"))
    days_active = int((now_dt - created_dt).total_seconds() // 86400) if created_dt else 0
    sunset_warning = days_active >= SUNSET_DAYS and converted == 0 and len(rows) > 0
    return {
        "total": len(rows),
        "by_status": by_status,
        "ready_for_triage": by_status.get("ready_for_triage", 0),
        "regression_reopened": by_status.get("regression_reopened", 0),
        "converted_count": converted,
        "days_active": days_active,
        "sunset_warning": sunset_warning,
        "top_actionable": [
            {"id": r["id"], "status": r["status"], "surface": r["surface"], "count": r["count"], "summary": r["summary"]}
            for r in rows
            if r.get("status") in ("regression_reopened", "ready_for_triage")
        ][:5],
    }


# ---------- 被動確定性訊號萃取（供 done_check.py Stop 結尾與 scan-transcripts 共用） ----------

def _effective_cwd_before(text: str, pos: int, initial_cwd: str) -> str:
    """追蹤指令前半段是否透過 cd/Set-Location 切出原本目錄（避免 cd ../shop && python scripts/run.py 誤沿用 OmniKit cwd）。"""
    cur = initial_cwd
    prefix = text[:pos]
    for raw_seg in re.split(r"[;&\n]+", prefix):
        seg = raw_seg.strip()
        if not seg:
            continue
        mc = _CHDIR_CMD_RE.match(seg)
        if mc:
            target = mc.group(1).strip().strip("'\"")
            if target:
                cur = target
    return cur


def _infer_omnikit_surface(cmd: str, *, cwd: str = "") -> tuple[str, str] | None:
    """從 shell 指令辨識是否屬於真正「執行」OmniKit 自身腳本／技能；回傳 (surface, cmd_prefix) 或 None。"""
    text = (cmd or "").strip()
    if not text or _READONLY_CMD_RE.match(text):
        return None
    m = _EXEC_SEGMENT_RE.search(text)
    script_name = ""
    seg = ""
    eff_cwd = cwd
    if m:
        seg = m.group(0)
        if _READONLY_CMD_RE.match(seg.lstrip(";&| \t\n")):
            return None
        eff_cwd = _effective_cwd_before(text, m.start(), cwd)
        # 第 4 組為相對路徑 engine/scripts/<name>.py：僅接受已知 OmniKit 腳本，且通用檔名（如 build.py）在明確非 OmniKit cwd 下拒收
        if m.group(4):
            cand_script = m.group(4).lower()
            if cand_script not in _KNOWN_ENGINE_SCRIPTS:
                return None
            if cand_script in _GENERIC_ENGINE_SCRIPTS and eff_cwd and not _OMNIKIT_CWD_RE.search(eff_cwd):
                return None
            script_name = m.group(4)
        else:
            script_name = m.group(1) or m.group(2) or m.group(3) or ""
    else:
        m_rel = _SKILL_REL_EXEC_RE.search(text)
        if not m_rel:
            return None
        eff_cwd = _effective_cwd_before(text, m_rel.start(), cwd)
        if not eff_cwd or not _OMNIKIT_CWD_RE.search(eff_cwd):
            return None
        seg = m_rel.group(0)
        if _READONLY_CMD_RE.match(seg.lstrip(";&| \t\n")):
            return None
        script_name = f"{m_rel.group(1)}.py"
        m = m_rel

    sk = _SKILL_PATH_RE.search(seg) or (_SKILL_PATH_RE.search(eff_cwd) if eff_cwd else None)
    if sk:
        surface = f"skill:{sk.group(1).lower()}"
    else:
        surface = f"script:{script_name.lower()}"
    # 抽合法子指令 token（排除引號、; | 與檔案路徑）
    after = text[m.end():].lstrip("'\"").strip().split()
    sub = ""
    if after:
        cand = after[0].strip("'\"")
        if _SUBCMD_TOKEN_RE.fullmatch(cand):
            sub = cand
    prefix = f"{script_name.lower()} {sub}".strip()
    return surface, prefix


def _is_omnikit_script_crash(script_name: str, cmd: str, output_text: str, is_error_flag: bool) -> bool:
    """區分「OmniKit 自身崩潰／CLI 介面錯誤」與「閘門／包裝器正常回傳非 0（抓到業務或測試問題）」。"""
    if _USER_REJECT_RE.search(output_text):
        return False
    sname = script_name.lower()
    if (
        sname in ("dispatch.py", "run.py")
        and _EXPECTED_GATE_STOP_RE.search(output_text)
        and "Traceback (most recent call last):" not in output_text
    ):
        return False
    if sname in WRAPPER_SCRIPTS:
        # fs_guard.py run -- <指令> 會照傳被包住指令的非 0 結束碼與輸出；僅自身 Traceback 或 argparse 錯誤才算翻車
        if re.search(rf"(?i)\b{re.escape(sname)}:\s*error:", output_text):
            return True
        if "Traceback (most recent call last):" in output_text:
            tb_tail = output_text.split("Traceback (most recent call last):", 1)[1]
            if sname in tb_tail.lower():
                return True
        return False
    if sname in GATE_SCRIPTS:
        # 閘門腳本以 exit 1/2 表達「抓到缺陷／觸發停損」，非真崩潰；僅 Traceback、語法／載入錯誤或 argparse 錯誤才記
        return bool(_CRASH_ONLY_RE.search(output_text))
    return bool(is_error_flag) or bool(_CLI_ERR_RE.search(output_text))


def _read_tail_entries(path: Path, max_bytes: int = TAIL_BYTES) -> list[dict[str, Any]]:
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            raw = f.read()
    except OSError:
        return []
    if size > max_bytes:
        raw = raw.split(b"\n", 1)[-1]
    out: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _extract_shell_invocations(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """從三家 transcript 抽取 (command, failed, error_excerpt) 序列（僅含 OmniKit 自身指令）。"""
    calls: list[dict[str, Any]] = []
    pending_claude: dict[str, dict[str, Any]] = {}
    pending_codex: dict[str, dict[str, Any]] = {}
    current_cwd = ""

    for e in entries:
        t = e.get("type")
        if isinstance(e.get("cwd"), str) and e.get("cwd"):
            current_cwd = str(e["cwd"])
        elif t == "session_meta" and isinstance(e.get("payload"), dict):
            pcwd = e["payload"].get("cwd")
            if isinstance(pcwd, str) and pcwd:
                current_cwd = pcwd
        # --- Claude Code ---
        if t == "assistant":
            content = (e.get("message") or {}).get("content") or []
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in ("Bash", "PowerShell"):
                        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                        cmd = str(inp.get("command") or "")
                        inferred = _infer_omnikit_surface(cmd, cwd=current_cwd)
                        if inferred and b.get("id"):
                            script_tok = inferred[1].split()[0]
                            rec = {"surface": inferred[0], "prefix": inferred[1], "script": script_tok, "cmd": cmd, "failed": False, "excerpt": ""}
                            pending_claude[str(b["id"])] = rec
                            calls.append(rec)
        elif t == "user":
            content = (e.get("message") or {}).get("content") or []
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tid = str(b.get("tool_use_id") or "")
                        rec = pending_claude.get(tid)
                        if rec is None:
                            continue
                        raw_out = b.get("content")
                        txt = raw_out if isinstance(raw_out, str) else "\n".join(
                            x.get("text", "") for x in raw_out or [] if isinstance(x, dict)
                        )
                        if _is_omnikit_script_crash(rec["script"], rec["cmd"], txt, bool(b.get("is_error"))):
                            rec["failed"] = True
                            rec["excerpt"] = _first_error_line(txt)
        # --- Codex ---
        elif t == "response_item":
            p = e.get("payload") if isinstance(e.get("payload"), dict) else {}
            pt = str(p.get("type") or "")
            if pt == "function_call" and p.get("name") in ("shell_command", "exec_command", "bash", "powershell"):
                raw_args = p.get("arguments")
                cmd = ""
                call_cwd = current_cwd
                if isinstance(raw_args, str):
                    try:
                        ad = json.loads(raw_args)
                        if isinstance(ad, dict):
                            cmd = str(ad.get("command") or ad.get("cmd") or "")
                            if isinstance(ad.get("workdir"), str) and ad["workdir"]:
                                call_cwd = ad["workdir"]
                        else:
                            cmd = raw_args
                    except ValueError:
                        cmd = raw_args
                elif isinstance(raw_args, dict):
                    cmd = str(raw_args.get("command") or raw_args.get("cmd") or "")
                    if isinstance(raw_args.get("workdir"), str) and raw_args["workdir"]:
                        call_cwd = raw_args["workdir"]
                inferred = _infer_omnikit_surface(cmd, cwd=call_cwd)
                cid = str(p.get("call_id") or "")
                if inferred and cid:
                    script_tok = inferred[1].split()[0]
                    rec = {"surface": inferred[0], "prefix": inferred[1], "script": script_tok, "cmd": cmd, "failed": False, "excerpt": ""}
                    pending_codex[cid] = rec
                    calls.append(rec)
            elif pt == "function_call_output":
                cid = str(p.get("call_id") or "")
                rec = pending_codex.get(cid)
                if rec is not None:
                    txt = str(p.get("output") or "")
                    if _is_omnikit_script_crash(rec["script"], rec["cmd"], txt, False):
                        rec["failed"] = True
                        rec["excerpt"] = _first_error_line(txt)
        # --- Antigravity ---
        elif t == "PLANNER_RESPONSE" and e.get("source") == "MODEL":
            for tc in e.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                if tc.get("name") in ("run_command", "Bash", "PowerShell"):
                    args_d = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    cmd = tp._agy_arg(args_d.get("CommandLine") or args_d.get("command") or "")
                    tc_cwd = tp._agy_arg(args_d.get("Cwd") or "") or current_cwd
                    inferred = _infer_omnikit_surface(cmd, cwd=tc_cwd)
                    if inferred:
                        res_txt = str(tc.get("result") or tc.get("output") or tc.get("error") or "")
                        script_tok = inferred[1].split()[0]
                        failed = _is_omnikit_script_crash(script_tok, cmd, res_txt, bool(tc.get("is_error")))
                        calls.append({
                            "surface": inferred[0],
                            "prefix": inferred[1],
                            "script": script_tok,
                            "cmd": cmd,
                            "failed": failed,
                            "excerpt": _first_error_line(res_txt) if failed else "",
                        })
    return calls


def _first_error_line(text: str) -> str:
    for ln in (text or "").splitlines():
        s = ln.strip()
        if s and _CLI_ERR_RE.search(s):
            return sanitize_text(s, limit=180)
    for ln in reversed((text or "").splitlines()):
        s = ln.strip()
        if s:
            return sanitize_text(s, limit=180)
    return ""


def extract_signals_from_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """從對話紀錄條目純確定性萃取 PC-CLI-ERR 與 PC-RETRY-THRASH 訊號（零 LLM）。"""
    calls = _extract_shell_invocations(entries)
    if not calls:
        return []
    signals: list[dict[str, Any]] = []
    seen_cli: set[tuple[str, str]] = set()
    fail_streak: dict[tuple[str, str], int] = {}

    for c in calls:
        key = (c["surface"], c["prefix"])
        if c["failed"]:
            fail_streak[key] = fail_streak.get(key, 0) + 1
            if key not in seen_cli:
                seen_cli.add(key)
                signals.append({
                    "surface": c["surface"],
                    "signal": "PC-CLI-ERR",
                    "summary": f"{c['prefix']} 執行失敗：{c['excerpt'] or '非零退出'}",
                    "repro": sanitize_text(c["cmd"], limit=240),
                })
            if fail_streak[key] == 3:
                signals.append({
                    "surface": c["surface"],
                    "signal": "PC-RETRY-THRASH",
                    "summary": f"{c['prefix']} 連續失敗 3 次以上（原樣重試空轉）",
                    "repro": sanitize_text(c["cmd"], limit=240),
                })
        else:
            if fail_streak.get(key, 0) >= 2:
                signals.append({
                    "surface": c["surface"],
                    "signal": "PC-RETRY-THRASH",
                    "summary": f"{c['prefix']} 連續失敗 {fail_streak[key]} 次後改參數才成功（介面摩擦）",
                    "repro": sanitize_text(c["cmd"], limit=240),
                })
            fail_streak[key] = 0
    return signals


def _is_blind_or_disabled(env: dict[str, str]) -> bool:
    if str(env.get("OMNIKIT_PAPERCUT", "") or "").strip().lower() in OFF_VALUES:
        return True
    if str(env.get("OMNIKIT_TRIPWIRE_LOG", "") or "").strip().lower() in OFF_VALUES:
        return True
    for flag in ("OMNIKIT_BLIND", "OMNIKIT_EVAL_ISOLATED"):
        if str(env.get(flag, "") or "").strip().lower() in TRUTHY_VALUES:
            return True
    return False


def capture_from_stop(
    data: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    agy: bool = False,
    event: str = "Stop",
    gate_fp_hint: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """供 done_check.py Stop 結尾靜默呼叫的被動採集入口（fail-open、<15ms、絕不影響主判定）。"""
    e = os.environ if env is None else env
    if _is_blind_or_disabled(e):
        return []
    norm, is_agy = tp.normalize(data)
    agy_mode = agy or is_agy
    session_id = str(norm.get("session_id") or "")
    subagent = event == "SubagentStop"
    if agy_mode:
        tpath_raw = norm.get("agy_transcript") or norm.get("transcript_path")
    else:
        tpath_raw = (norm.get("agent_transcript_path") if subagent else None) or norm.get("transcript_path")

    found_signals: list[dict[str, Any]] = []
    if tpath_raw and Path(str(tpath_raw)).is_file():
        entries = _read_tail_entries(Path(str(tpath_raw)))
        found_signals.extend(extract_signals_from_entries(entries))

    if gate_fp_hint:
        found_signals.append({
            "surface": "hook:done_check",
            "signal": "PC-GATE-FP",
            "summary": sanitize_text(gate_fp_hint, limit=240),
            "repro": f"session={session_id}",
        })

    if not found_signals:
        return []

    st = resolve_state_dir(env=e)
    recorded: list[dict[str, Any]] = []
    for sig in found_signals:
        res = record_papercut(
            st,
            surface=sig["surface"],
            summary=sig["summary"],
            signal=sig["signal"],
            repro=sig.get("repro", ""),
            session_id=session_id,
            now=now,
        )
        if res.get("ok"):
            recorded.append(res)
    return recorded


def scan_transcripts(
    state: Path,
    *,
    home_dir: Path | None = None,
    limit: int = 20,
    since: str | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """掃描本機 Claude Code 歷史對話紀錄（唯讀）回放採集 OmniKit 自身 papercut。"""
    hm = home_dir or Path.home()
    since_dt = parse_iso(f"{since}T00:00:00Z") if since and len(since) == 10 else parse_iso(since)
    files: list[tuple[float, Path]] = []
    for cdir in sorted(hm.glob(".claude*")):
        proj = cdir / "projects"
        if not proj.is_dir():
            continue
        for fp in proj.rglob("*.jsonl"):
            if "subagents" in fp.parts:
                continue
            try:
                mt = fp.stat().st_mtime
            except OSError:
                continue
            if since_dt is not None and mt < since_dt.timestamp():
                continue
            files.append((mt, fp))
    files.sort(key=lambda x: x[0], reverse=True)
    scanned = 0
    matched: list[dict[str, Any]] = []
    for _, fp in files[: max(1, limit)]:
        scanned += 1
        entries = _read_tail_entries(fp)
        sigs = extract_signals_from_entries(entries)
        for s in sigs:
            row = {**s, "session_id": fp.stem}
            matched.append(row)
            if not dry_run:
                record_papercut(
                    state,
                    surface=s["surface"],
                    summary=s["summary"],
                    signal=s["signal"],
                    repro=s.get("repro", ""),
                    session_id=fp.stem,
                    now=now,
                )
    return {
        "ok": True,
        "scanned_transcripts": scanned,
        "signals_found": len(matched),
        "dry_run": dry_run,
        "signals": matched[:30],
    }


def verify_papercut_bank(bank_path: Path) -> dict[str, Any]:
    """TAX-04：驗證結構化 Papercut 回歸題庫 JSON（surface 白名單、case_id 唯一、確定性測試規格齊全、零高置信度密鑰）。"""
    errors: list[str] = []
    if not bank_path.is_file():
        return {"ok": False, "case_count": 0, "errors": [f"找不到題庫檔：{bank_path}"]}
    try:
        raw_txt = bank_path.read_text(encoding="utf-8-sig")
        doc = json.loads(raw_txt)
    except (OSError, ValueError) as exc:
        return {"ok": False, "case_count": 0, "errors": [f"題庫 JSON 解析失敗：{exc}"]}
    if not isinstance(doc, dict) or not isinstance(doc.get("cases"), list) or not doc["cases"]:
        return {"ok": False, "case_count": 0, "errors": ["題庫頂層必須包含非空 cases 陣列"]}

    seen_ids: set[str] = set()
    by_sev: dict[str, int] = {}
    by_tax: dict[str, int] = {}
    for idx, c in enumerate(doc["cases"]):
        if not isinstance(c, dict):
            errors.append(f"cases[{idx}] 不是物件")
            continue
        cid = str(c.get("case_id") or "").strip()
        if not cid:
            errors.append(f"cases[{idx}] 缺少 case_id")
        elif cid in seen_ids:
            errors.append(f"case_id 重複：{cid}")
        else:
            seen_ids.add(cid)
        sf = str(c.get("surface") or "").strip()
        ok_sf, err_sf = validate_surface(sf)
        if not ok_sf:
            errors.append(f"{cid or idx}: {err_sf}")
        sev = str(c.get("severity") or "").strip().upper()
        if sev not in ("P0", "P1", "P2"):
            errors.append(f"{cid or idx}: severity 須為 P0/P1/P2，收到 {sev!r}")
        else:
            by_sev[sev] = by_sev.get(sev, 0) + 1
        tax = str(c.get("taxonomy_id") or "").strip()
        if not tax:
            errors.append(f"{cid or idx}: 缺少 taxonomy_id")
        else:
            by_tax[tax] = by_tax.get(tax, 0) + 1
        for req in ("title", "failure_scenario", "expected_guardrail_behavior"):
            if not isinstance(c.get(req), str) or not c[req].strip():
                errors.append(f"{cid or idx}: 缺少必填字串欄位 {req}")
        spec = c.get("deterministic_test_spec")
        if not isinstance(spec, dict) or not all(isinstance(spec.get(k), str) and spec[k].strip() for k in ("test_type", "input_fixture", "assertion")):
            errors.append(f"{cid or idx}: deterministic_test_spec 缺少 test_type / input_fixture / assertion")
        # 檢查題庫中是否誤殘留真實高置信度密鑰
        blob = json.dumps(c, ensure_ascii=False)
        for pat, _ in _REDACT_PATTERNS[:6]:
            m = pat.search(blob)
            if m and not re.search(r"(?i)redacted|dummy|example|fixture", m.group(0)):
                errors.append(f"{cid or idx}: 偵測到疑似未脫敏高置信度密鑰樣式")
                break
    return {
        "ok": not errors,
        "bank_path": str(bank_path),
        "case_count": len(doc["cases"]),
        "by_severity": by_sev,
        "by_taxonomy": by_tax,
        "errors": errors,
    }


def import_papercut_bank(
    state: Path,
    bank_path: Path,
    *,
    severities: set[str] | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """TAX-04：將已審定之 Papercut 回歸題庫 JSON 批次匯入 `~/.omnikit/harness/papercuts-state.json`（保留 case_id、去重、跳過配額攔截以便對接 omnikit-eval）。"""
    ver = verify_papercut_bank(bank_path)
    if not ver["ok"]:
        return {"ok": False, "error": "題庫驗證未通過", "verify": ver}
    doc_bank = json.loads(bank_path.read_text(encoding="utf-8-sig"))
    wanted_sev = {s.strip().upper() for s in severities} if severities else {"P0", "P1", "P2"}
    now_dt = utc_now(now)
    ts = iso_utc(now_dt)

    selected = [
        c for c in doc_bank["cases"]
        if str(c.get("severity") or "").strip().upper() in wanted_sev
    ]
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "matched": len(selected),
            "imported": 0,
            "updated": 0,
            "case_ids": [c["case_id"] for c in selected],
        }

    trusted_evals_root = (Path(__file__).resolve().parents[2] / "data" / "evals").resolve()
    try:
        bank_path.resolve().relative_to(trusted_evals_root)
        is_external_bank = False
    except ValueError:
        is_external_bank = True

    imported = 0
    updated = 0
    item_ids: list[str] = []
    with _state_lock(state) as locked:
        if not locked:
            return {"ok": False, "rejected_reason": "lock_timeout", "error": "狀態鎖忙碌逾時"}
        st_doc = load_state(state)
        items = st_doc["items"]
        for c in selected:
            sf = sanitize_text(c["surface"], limit=120)
            sig = str(c.get("papercut_signal_hint") or "manual")
            if sig not in VALID_SIGNALS:
                sig = "manual"
            cid = str(c["case_id"]).strip()
            summary = sanitize_text(f"[{cid}/{c['severity']}] {c['title']}", limit=280)
            spec = c.get("deterministic_test_spec") or {}
            repro = sanitize_text(f"{spec.get('test_type', '')}: {spec.get('input_fixture', '')} => {spec.get('assertion', '')}", limit=400)
            fp = make_fingerprint(sf, sig, summary, repro)
            pc_id = f"PC-{fp}"
            item_ids.append(pc_id)
            ex = items.get(pc_id)
            if ex is None:
                items[pc_id] = {
                    "id": pc_id,
                    "fingerprint": fp,
                    "surface": sf,
                    "signal": sig,
                    "status": "ready_for_triage",
                    "count": 1,
                    "sessions": [f"bank:{bank_path.stem}"],
                    "first_session": f"bank:{bank_path.stem}",
                    "first_seen": ts,
                    "last_seen": ts,
                    "summary": summary,
                    "repro_hint": repro,
                    "untrusted_context": is_external_bank,
                    "promoted_case": None,
                    "resolved_commit": None,
                    "resolved_at": None,
                    "reopened_count": 0,
                    "reopened_at": None,
                    "source_case_id": cid,
                    "taxonomy_id": str(c.get("taxonomy_id") or ""),
                    "severity": str(c.get("severity") or ""),
                }
                imported += 1
            else:
                ex["last_seen"] = ts
                ex["source_case_id"] = cid
                ex["taxonomy_id"] = str(c.get("taxonomy_id") or "")
                ex["severity"] = str(c.get("severity") or "")
                updated += 1
        save_state(state, st_doc, now=now_dt)
    return {
        "ok": True,
        "dry_run": False,
        "matched": len(selected),
        "imported": imported,
        "updated": updated,
        "item_ids": item_ids,
    }


# ---------- CLI 與 --selftest ----------

def selftest() -> int:
    failures: list[str] = []

    def check(label: str, cond: bool) -> None:
        print(f"{'通過' if cond else '失敗'}：{label}")
        if not cond:
            failures.append(label)

    t0 = datetime(2026, 12, 3, 4, 0, 0, tzinfo=UTC)
    with tempfile.TemporaryDirectory(prefix="ok-pc-") as tmp:
        st = Path(tmp) / "state"
        # 1. 白名單拒收非 OmniKit 專案 bug
        bad = record_papercut(st, surface="app:catos-ui", summary="按鈕顏色偏暗", now=t0)
        check("護欄 1：非 OmniKit surface 一律拒收", not bad["ok"] and bad["rejected_reason"] == "invalid_surface")

        # 2. 去敏與 BiDi 剝除（假 token 以片段動態組合，避免靜態 gitleaks 誤報）
        fake_gh = "ghp_" + "1234567890" * 3 + "123456"
        fake_ant = "sk-ant-" + "secretvalue123456789"
        dirty_summary = f"呼叫\u202e失敗 token={fake_gh} 與 {fake_ant}"
        r1 = record_papercut(st, surface="script:dispatch.py", summary=dirty_summary, signal="manual", session_id="s1", untrusted=True, now=t0)
        item1 = r1.get("item") or {}
        check(
            "護欄 4：假 token／BiDi 走私 100% 遮罩剝除並標記 untrusted_context",
            r1["ok"]
            and "ghp_" not in item1["summary"]
            and "sk-ant-" not in item1["summary"]
            and "\u202e" not in item1["summary"]
            and "[REDACTED]" in item1["summary"]
            and item1["untrusted_context"] is True
            and item1["status"] == "open",
        )

        # 3. 跨不同 session >= 2 升級 ready_for_triage 且去重同一指紋
        r1b = record_papercut(st, surface="script:dispatch.py", summary=dirty_summary, signal="manual", session_id="s2", now=t0 + timedelta(minutes=5))
        check(
            "指紋去重與跨 session 達 2 次自動升格 ready_for_triage",
            r1b["ok"] and r1b["action"] == "updated" and r1b["item"]["id"] == item1["id"]
            and r1b["item"]["count"] == 2 and r1b["item"]["status"] == "ready_for_triage",
        )

        # 4. 單 session 最多 3 個新指紋配額
        for i in range(3):
            record_papercut(st, surface="skill:omnikit-eval", summary=f"獨特錯誤樣本 alpha-{i}", signal="manual", session_id="s_quota", now=t0)
        q_hit = record_papercut(st, surface="skill:omnikit-eval", summary="第四個獨特錯誤樣本 alpha-3", signal="manual", session_id="s_quota", now=t0)
        check("護欄 3：單一 session 超過 3 個新指紋即配額攔截", not q_hit["ok"] and q_hit["rejected_reason"] == "quota_exceeded")

        # 5. promote -> resolve -> 同指紋再撞自動 regression_reopened
        out_eval = Path(tmp) / "evals"
        prom = promote_papercut(st, item1["id"], out_dir=out_eval, skill="omnikit-dispatch", fmt="claude-eval", now=t0)
        prompt_file = Path(prom.get("case_path") or "")
        meta_file = prompt_file.parent / "papercut-meta.json"
        meta_doc = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
        skill_grader = prompt_file.parent / "graders" / "skill-fired.md"
        check(
            "promote 產出官方 claude plugin eval prompt.md＋graders（含 tool_used: Skill 與中繼檔）",
            prom["ok"] and prompt_file.is_file() and meta_doc.get("papercut_id") == item1["id"]
            and skill_grader.is_file() and "type: tool_used" in skill_grader.read_text(encoding="utf-8"),
        )

        res = resolve_papercut(st, item1["id"], commit="abc1234", case_id=prom["case_name"], now=t0 + timedelta(hours=1))
        check("resolve 結案狀態與 commit 紀錄正確", res["ok"] and res["item"]["status"] == "resolved" and res["item"]["resolved_commit"] == "abc1234")

        reopen = record_papercut(st, surface="script:dispatch.py", summary=dirty_summary, signal="manual", session_id="s3", now=t0 + timedelta(hours=2))
        check(
            "回歸閉環：結案後同指紋再撞自動跳轉 regression_reopened",
            reopen["ok"] and reopen["action"] == "reopened"
            and reopen["item"]["status"] == "regression_reopened" and reopen["item"]["reopened_count"] == 1,
        )

        # 6. 30 天未佐證 open 自動 expired
        old_rec = record_papercut(st, surface="rule:baseline", summary="舊的輕微摩擦", signal="manual", session_id="s_old", now=t0)
        expired_rows = list_papercuts(st, status="expired", now=t0 + timedelta(days=31))
        check("30 天無新佐證之 open 項目自動標記 expired", any(r["id"] == old_rec["item"]["id"] for r in expired_rows))

        # 7. 被動確定性捕獲（Claude transcript：PC-CLI-ERR + PC-RETRY-THRASH + 忽略非 OmniKit 指令 + 盲審停用）
        tr = Path(tmp) / "session.jsonl"
        tr.write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "u0", "name": "Bash", "input": {"command": "pytest app_test.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "u0", "is_error": True, "content": "AssertionError: business app"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "u1", "name": "Bash", "input": {"command": "uv run engine/scripts/dispatch.py brief --bad"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "u1", "is_error": True, "content": "error: unrecognized arguments: --bad"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "u2", "name": "Bash", "input": {"command": "uv run engine/scripts/dispatch.py brief --wrong"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "u2", "is_error": True, "content": "error: unrecognized arguments: --wrong"}]}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "u3", "name": "Bash", "input": {"command": "uv run engine/scripts/dispatch.py brief --task verify"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "u3", "is_error": False, "content": "ok"}]}},
            ]) + "\n",
            encoding="utf-8",
        )
        st2 = Path(tmp) / "state2"
        blind_got = capture_from_stop(
            {"session_id": "s_cap", "transcript_path": str(tr)},
            env={"OMNIKIT_STATE_DIR": str(st2), "OMNIKIT_BLIND": "1"},
            now=t0,
        )
        got = capture_from_stop(
            {"session_id": "s_cap", "transcript_path": str(tr)},
            env={"OMNIKIT_STATE_DIR": str(st2)},
            now=t0,
        )
        got_sigs = {r["item"]["signal"] for r in got}
        got_surfaces = {r["item"]["surface"] for r in got}
        check(
            "Stop 被動捕獲精準抓 PC-CLI-ERR 與 PC-RETRY-THRASH、忽略業務專案 pytest，且盲審模式 0 寫入",
            blind_got == [] and got_sigs == {"PC-CLI-ERR", "PC-RETRY-THRASH"} and got_surfaces == {"script:dispatch.py"},
        )

        # 8. TAX-04 題庫驗證與批次匯入（verify_papercut_bank + import_papercut_bank + promote 閉環）
        bank_f = Path(tmp) / "sample-bank.json"
        bank_f.write_text(
            json.dumps({
                "schema_version": "1.0",
                "cases": [{
                    "case_id": "PC-HIST-001",
                    "title": "模板截斷原話還原",
                    "taxonomy_id": "TAX-01",
                    "severity": "P0",
                    "surface": "hook:harness_hooks",
                    "papercut_signal_hint": "manual",
                    "failure_scenario": "7 KB 模板擠爆摘要",
                    "expected_guardrail_behavior": "先剝模板再存原話",
                    "deterministic_test_spec": {
                        "test_type": "hook_unit",
                        "input_fixture": "含模板之合成 transcript",
                        "assertion": "verbatim_prompts 不含模板",
                    },
                }],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        vb = verify_papercut_bank(bank_f)
        ib = import_papercut_bank(st2, bank_f, now=t0)
        ib_dup = import_papercut_bank(st2, bank_f, now=t0)
        check(
            "題庫驗證與批次匯入：驗證通過、首次匯入為 ready_for_triage、重複匯入冪等去重",
            vb["ok"] and vb["case_count"] == 1
            and ib["ok"] and ib["imported"] == 1 and ib_dup["imported"] == 0 and ib_dup["updated"] == 1,
        )

    print(f"\n{'papercut.py selftest：全部通過' if not failures else f'papercut.py selftest：{len(failures)} 項失敗'}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    args_in = sys.argv[1:] if argv is None else argv
    if "--selftest" in args_in:
        return selftest()

    ap = argparse.ArgumentParser(description="OmniKit 真實翻車採集與回歸考題閉環")
    ap.add_argument("--state-dir", help="覆寫狀態目錄（預設 ~/.omnikit）")
    sub = ap.add_subparsers(dest="cmd")

    p_log = sub.add_parser("log", help="記錄一筆 OmniKit papercut")
    p_log.add_argument("--surface", required=True, help="skill:/script:/rule:/hook:/channel:/env:<名稱>")
    p_log.add_argument("--summary", required=True, help="問題一句話摘要")
    p_log.add_argument("--signal", default="manual", choices=VALID_SIGNALS)
    p_log.add_argument("--repro", default="", help="重現指令或觀察線索")
    p_log.add_argument("--correction-out", type=Path, help="本人明確糾正，立即在指定目錄產生回歸題")
    p_log.add_argument("--session", default="", help="來源 session id")
    p_log.add_argument("--untrusted", action="store_true", help="標記來源含未信外部上下文")
    p_log.add_argument("--json", action="store_true")

    p_list = sub.add_parser("list", help="列出目前追蹤中的 papercut")
    p_list.add_argument("--status", default="all", choices=("all", "open", "ready_for_triage", "regression_reopened", "resolved", "expired"))
    p_list.add_argument("--json", action="store_true")

    p_sum = sub.add_parser("summary", help="彙總待處理與回歸數")
    p_sum.add_argument("--json", action="store_true")

    p_prom = sub.add_parser("promote", help="升級為評測考題骨架")
    p_prom.add_argument("id", help="PC-xxxxxxxxxxxx")
    p_prom.add_argument("--out", required=True, help="考題輸出目錄（如 evals/）")
    p_prom.add_argument("--skill", default="", help="受測技能名稱（會自動加入 tool_used: Skill 評分器）")
    p_prom.add_argument("--format", default="claude-eval", choices=("claude-eval", "tier2"))
    p_prom.add_argument("--json", action="store_true")

    p_res = sub.add_parser("resolve", help="以修補 commit 結案（同指紋再撞將自動重開）")
    p_res.add_argument("id", help="PC-xxxxxxxxxxxx")
    p_res.add_argument("--commit", required=True, help="修補 commit SHA")
    p_res.add_argument("--case", default="", help="關聯回歸考題 ID 或路徑")
    p_res.add_argument("--manifest", type=Path)
    p_res.add_argument("--project", type=Path)
    p_res.add_argument("--probe", type=Path)
    p_res.add_argument("--report", type=Path)
    p_res.add_argument("--baseline", default="")
    p_res.add_argument("--note", default="", help="結案備註")
    p_res.add_argument("--json", action="store_true")

    p_scan = sub.add_parser("scan-transcripts", help="唯讀掃描本機歷史對話紀錄採集 OmniKit 訊號")
    p_scan.add_argument("--limit", type=int, default=20)
    p_scan.add_argument("--since", default=None, help="YYYY-MM-DD")
    p_scan.add_argument("--dry-run", action="store_true")
    p_scan.add_argument("--json", action="store_true")

    p_vb = sub.add_parser("verify-bank", help="驗證結構化 Papercut 回歸題庫 JSON")
    p_vb.add_argument("bank", help="題庫 JSON 路徑")
    p_vb.add_argument("--json", action="store_true")

    p_ib = sub.add_parser("import-bank", help="批次匯入 Papercut 回歸題庫至本機 papercuts 狀態並對接 omnikit-eval")
    p_ib.add_argument("bank", help="題庫 JSON 路徑")
    p_ib.add_argument("--severity", default="", help="僅匯入指定嚴重度（逗號分隔，如 P0,P1）")
    p_ib.add_argument("--dry-run", action="store_true")
    p_ib.add_argument("--json", action="store_true")

    args = ap.parse_args(args_in)
    st = resolve_state_dir(args.state_dir)

    if args.cmd == "log":
        res = record_papercut(
            st,
            surface=args.surface,
            summary=args.summary,
            signal=args.signal,
            repro=args.repro,
            session_id=args.session,
            untrusted=args.untrusted,
            correction=args.correction_out is not None,
        )
        if res["ok"] and args.correction_out:
            pc_id = res["item"]["id"]
            if not res["item"].get("promoted_case"):
                try:
                    promoted = promote_papercut(st, pc_id, out_dir=args.correction_out)
                except OSError as exc:
                    promoted = {"ok": False, "error": str(exc)}
                if promoted["ok"]:
                    res["item"]["promoted_case"] = promoted["case_path"]
                else:
                    res = {"ok": False, "error": f"{pc_id} 已記錄，產題失敗 {promoted['error']}"}
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res["ok"]:
            it = res["item"]
            print(f"[{res['action']}] {it['id']}（{it['status']}，累計 {it['count']} 次）{it['surface']}：{it['summary']}")
        else:
            print(f"拒收：{res.get('error')}", file=sys.stderr)
        return 0 if res["ok"] else 2

    if args.cmd == "list":
        rows = list_papercuts(st, status=args.status)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            if not rows:
                print("目前沒有符合條件的 papercut。")
            for r in rows:
                print(f"- {r['id']} [{r['status']}] x{r['count']} {r['surface']}｜{r['summary']}")
        return 0

    if args.cmd == "summary":
        s = summarize(st)
        if args.json:
            print(json.dumps(s, ensure_ascii=False, indent=2))
        else:
            print(
                f"papercuts：累計 {s['total']} 筆（回歸重開 {s['regression_reopened']}、待處置 {s['ready_for_triage']}、"
                f"已轉化／結案 {s['converted_count']}）"
            )
            if s["sunset_warning"]:
                print(f"提醒：已運行 {s['days_active']} 天仍 0 筆轉化，依 3 週 Sunset Clause 建議檢討或拆除被動感測器。")
            for t in s["top_actionable"]:
                print(f"  - {t['id']} [{t['status']}] x{t['count']} {t['surface']}：{t['summary']}")
        return 0

    if args.cmd == "promote":
        res = promote_papercut(st, args.id, out_dir=Path(args.out), skill=args.skill, fmt=args.format)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res["ok"]:
            print(f"已升級考題：{res['case_path']}")
        else:
            print(f"升級失敗：{res.get('error')}", file=sys.stderr)
        return 0 if res["ok"] else 2

    if args.cmd == "resolve":
        res = resolve_papercut(st, args.id, commit=args.commit, case_id=args.case, note=args.note,
                               manifest=args.manifest, report=args.report, baseline=args.baseline,
                               project=args.project, probe=args.probe)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res["ok"]:
            print(f"已結案：{res['item']['id']}（commit {res['item']['resolved_commit']}）")
        else:
            print(f"結案失敗：{res.get('error')}", file=sys.stderr)
        return 0 if res["ok"] else 2

    if args.cmd == "scan-transcripts":
        res = scan_transcripts(st, limit=args.limit, since=args.since, dry_run=args.dry_run)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            mode = "預覽（未寫入）" if args.dry_run else "已寫入"
            print(f"掃描 {res['scanned_transcripts']} 份對話紀錄，捕獲 {res['signals_found']} 筆 OmniKit 訊號（{mode}）")
            for s in res["signals"][:10]:
                print(f"  - [{s['signal']}] {s['surface']}：{s['summary']}")
        return 0

    if args.cmd == "verify-bank":
        res = verify_papercut_bank(Path(args.bank))
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res["ok"]:
            print(f"題庫驗證通過：{res['case_count']} 題（{res['by_severity']}）")
        else:
            print(f"題庫驗證失敗（{len(res['errors'])} 項）：\n- " + "\n- ".join(res["errors"][:10]), file=sys.stderr)
        return 0 if res["ok"] else 2

    if args.cmd == "import-bank":
        sevs = {s.strip().upper() for s in args.severity.split(",") if s.strip()} if args.severity else None
        res = import_papercut_bank(st, Path(args.bank), severities=sevs, dry_run=args.dry_run)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res["ok"]:
            mode = "預覽" if res["dry_run"] else f"新增 {res['imported']}、更新 {res['updated']}"
            print(f"題庫匯入完成（符合 {res['matched']} 題，{mode}）")
        else:
            print(f"題庫匯入失敗：{res.get('error')}", file=sys.stderr)
        return 0 if res["ok"] else 2

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
