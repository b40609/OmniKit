# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""帳號池狀態機、錯誤分類、多帳號額度視圖、選帳號與接手順序（帳號池第二階段，docs/proposals/2026-11-23-account-pool.md）。

設計原則（對應提案第三、四、八節）：
- 設定是資料（profile 的 dispatch.md）、狀態另存本機（~/.omnikit/dispatch/pool-state.json，可刪重建、不進 git、絕不存 token）。
- 正交狀態維度互不覆寫：paused、auth_expired、validation_required、tos_banned、hard_forbidden、forbidden_models、cooldowns。
- 控制面查額度回 200 絕不清除 tos_banned、hard_forbidden、validation_required、auth_expired、paused
  （Antigravity 被封帳號查額度仍回 200，只有資料面真正對話才會回 403 TOS_VIOLATION）。
- 查不到最新額度時保留上次快照並標 stale: true，絕不當成 0% 或 100%。
- 頂層只匯入 Python 標準庫（不匯入 pyyaml），讓 session_nudge.py 等 hook 路徑可直接呼叫 due_alert，零額外負擔。

用法：
  uv run engine/scripts/account_pool.py status [--json]                          所有帳號的健康狀態、冷卻與未解決警示
  uv run engine/scripts/account_pool.py usage [--json]                           多目錄 Claude 快照＋Antigravity 額度視圖
  uv run engine/scripts/account_pool.py failover [--purpose general|cross_review_claude] [--json]
                                                                                 額度用完的接手順序（依 on_exhausted 與狀態）
  uv run engine/scripts/account_pool.py select-claude [--strategy ...] [--persist] [--json]
  uv run engine/scripts/account_pool.py set-claude-quota --instance <id> [--weekly-used <0-100>] [--weekly-resets-at <ISO>]
                                        [--weekday mon..sun --hour-utc <0-23>] [--five-hour-used <0-100>] [--clear]
                                                                                 T3 與狀態列都沒有時，手動登記剩餘額度與重置日
                                                                                 依策略（weekly-first＋黏著＋防震盪）挑 Claude 實例
  uv run engine/scripts/account_pool.py record-error --instance <id> (--kind <類別> | --text <訊息>)
        [--driver <driver>] [--model <模型>] [--resets-at <時間>] [--url <https://...>] [--note <文字>]
  uv run engine/scripts/account_pool.py record-ok --instance <id> [--driver <driver>] [--model <模型>]
  uv run engine/scripts/account_pool.py pause --instance <id> [--reason <原因>]
  uv run engine/scripts/account_pool.py unpause --instance <id>
  uv run engine/scripts/account_pool.py clear --instance <id> [--dimension <維度>] [--force]
  uv run engine/scripts/account_pool.py alerts [--notify none|hook|desktop|webhook] [--json]
  uv run engine/scripts/account_pool.py classify --text <錯誤訊息> [--status <HTTP 碼>] [--model <模型>] [--json]
  uv run engine/scripts/account_pool.py --selftest
"""
import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cachescan
import file_lock

ERROR_KINDS = (
    "rate_limit",
    "quota_exhausted",
    "auth_expired",
    "validation_required",
    "tos_banned",
    "hard_forbidden",
    "model_forbidden",
    "timeout_15min",
    "other",
)
ON_EXHAUSTED_MODES = ("fail_closed", "prompt_manual_switch", "fallback_paid_api")
THINKING_PREFS = ("max_available", "balanced", "economy", "custom")
ACCOUNT_STRATEGIES = ("weekly-first", "least-used", "sticky", "priority")
NOTIFY_MODES = ("none", "hook", "desktop", "webhook")
DIMENSIONS = ("paused", "auth_expired", "validation_required", "tos_banned", "hard_forbidden", "forbidden_models", "cooldowns")

BUCKET_NAMES = {
    "gemini": "Gemini Models",
    "argon": "Gemini 4 Argon",
    "carbon": "Gemini Carbon",
    "3p": "Claude and GPT models",
    "default": "帳號額度",
}

LEVEL_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")
HTTPS_URL = re.compile(r"https://[^\s\"'<>()\[\]{}]+")
ISO_TS = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\b")
SECRET_PATTERNS = (
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bya29\.[A-Za-z0-9._-]{10,}"),
    re.compile(r'(?i)(refresh_token|access_token|api_key|password|secret)["\']?\s*[:=]\s*["\']?[^\s"\',}]{6,}'),
)

HYSTERESIS_PP = 5.0          # 防震盪：剩餘額度領先超過 5 個百分點才切
SWITCH_COOLDOWN_SEC = 300    # 防震盪：切完至少隔 5 分鐘再切
HEADROOM_FLOOR_PP = 10.0     # 原帳號剩餘低於此門檻時不受防震盪綁住
WEEKLY_EARLIER_SEC = 3600    # weekly-first：重置早於原帳號超過 1 小時才視為明顯更早
EXPIRING_SOON_SEC = 48 * 3600  # weekly-first：距每週重置不到 48 小時、還沒用完的帳號最優先（快過期的額度先燒完）
BACKOFF_BASE_SEC = 30        # 無重置時間時的 429 起始冷卻秒數
BACKOFF_MAX_SEC = 1800       # 指數退避上限：30 分鐘（參考 Subpool）
CLAUDE_STALE_HOURS = 12      # Claude 快照超過 12 小時標 stale
AGY_STALE_HOURS = 2          # Antigravity 快照超過 2 小時標 stale
T3_CACHE_STALE_HOURS = 24    # T3 快取的 AG 額度超過 24 小時另外註明過期（T3 PR #43026 自 2026-11-25 停寫）
ALERT_REPEAT_HOURS = 24      # 同一異常 24 小時內只透過 hook 提醒一次


# ---------- 時間與安全工具 ----------

def utc_now(now=None):
    if now is None:
        return datetime.now(UTC)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(now, UTC)
    return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)


def iso_utc(dt):
    return utc_now(dt).isoformat(timespec="seconds")


def parse_ts(val):
    """ISO8601 字串或 unix epoch → UTC datetime；讀不懂回 None。"""
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        try:
            return datetime.fromtimestamp(float(val), UTC)
        except (OSError, OverflowError, ValueError):
            return None
    s = str(val).strip()
    if s.isdigit():
        return parse_ts(int(s))
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def fmt_remain(until_dt, now_dt):
    secs = max(0, int((until_dt - now_dt).total_seconds()))
    if secs < 60:
        return f"{secs} 秒"
    mins = secs // 60
    if mins < 60:
        return f"{mins} 分鐘"
    hours, rem_m = divmod(mins, 60)
    if hours < 24:
        return f"{hours} 小時 {rem_m} 分" if rem_m else f"{hours} 小時"
    days, rem_h = divmod(hours, 24)
    return f"{days} 天 {rem_h} 小時" if rem_h else f"{days} 天"


def fmt_local(dt):
    if dt is None:
        return "未知"
    return dt.astimezone().strftime("%m-%d %H:%M")


def sanitize(text, limit=240):
    """清理錯誤文字：遮罩疑似 token／金鑰並壓成單行短字串，絕不寫進 state 或 log。"""
    s = " ".join(str(text or "").split())
    for pat in SECRET_PATTERNS:
        s = pat.sub("[REDACTED]", s)
    return s[:limit] + ("…" if len(s) > limit else "")


def safe_https_url(url):
    if not url:
        return None
    m = HTTPS_URL.search(str(url))
    if not m:
        return None
    clean = m.group(0).rstrip(".,;:")
    return clean if len(clean) <= 500 else None


def norm_model(model):
    return LEVEL_SUFFIX.sub("", (model or "").strip().lower())


def bucket_of(driver=None, model=None):
    """模型對應的額度桶（依 2026-11-25 agy 1.5.16 /usage 一手實測：Gemini 全系列含 Neon/Carbon/Argon/Hydrogen/Orchestrator 共用 Gemini Models 桶；Claude & GPT 獨立 3p 桶）。"""
    m = norm_model(model)
    if driver == "antigravity" or (driver is None and m.startswith(("gemini-", "gpt-oss-"))):
        if m.startswith(("claude-", "gpt-")):
            return "3p"
        return "gemini"
    return "default"


def norm_dir(path):
    """統一目錄路徑鍵：Windows 忽略大小寫與斜線方向，避免同一個帳號記成兩筆。"""
    p = Path(path)
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p.absolute()
    return os.path.normcase(str(resolved))


# ---------- 錯誤分類器 ----------

def _extract_retry_seconds(text):
    low = text.lower()
    # 先抓 Antigravity 常見的複合相對時間（例如 "Resets in 33m32s"、"Resets in 1h20m15s"）
    m_comp = re.search(
        r"(?:try again|retry|reset(?:s)?)\s+in\s+(?:(\d+)\s*h(?:ours?|rs?)?\s*)?(?:(\d+)\s*m(?:inutes?|ins?)?\s*)?(?:(\d+)\s*s(?:econds?|ecs?)?)?(?:\b|(?=\.))",
        low,
    )
    if m_comp and any(m_comp.groups()):
        h = int(m_comp.group(1) or 0)
        mn = int(m_comp.group(2) or 0)
        s = int(m_comp.group(3) or 0)
        total = h * 3600 + mn * 60 + s
        if total > 0:
            return total
    m = re.search(r"retry[- ]?after\s*[:=]?\s*(\d+)\s*(s|sec|seconds|m|min|minutes|h|hr|hours)?\b", low)
    if m:
        n, unit = int(m.group(1)), (m.group(2) or "s")
        return n * (3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1)
    return None


_HTTP_EXPLICIT_RE = re.compile(
    r"""\b(?:http(?:/\d(?:\.\d)?)?|status(?:\s+code)?|code|error|err)["']?\s*[:=#]?\s*(401|403|429|5\d\d)\b"""
)
_HTTP_BARE_RE = re.compile(
    r"(?:(?P<prev>[a-z_]+)\s+)?(?<![#/\w.:-])\b(?P<code>401|403|429|5\d\d)\b(?![.\d%])(?:\s*(?P<next>[a-z_]+))?"
)
_NON_HTTP_PREV_WORDS = frozenset({
    "line", "lines", "col", "column", "row", "char", "character", "offset", "pos", "position",
    "port", "pid", "uid", "gid", "id", "step", "steps", "item", "items", "page", "pages",
    "after", "in", "for", "within", "took", "elapsed", "total", "count", "max", "min", "limit",
    "version", "pr", "issue", "build", "run",
})
_NON_HTTP_NEXT_UNITS = frozenset({
    "ms", "msec", "msecs", "millisecond", "milliseconds", "us", "ns",
    "s", "sec", "secs", "second", "seconds", "m", "min", "mins", "minute", "minutes",
    "h", "hr", "hrs", "hour", "hours", "d", "day", "days",
    "b", "kb", "mb", "gb", "tb", "byte", "bytes",
    "token", "tokens", "char", "chars", "line", "lines", "item", "items",
    "file", "files", "test", "tests", "passed", "failed", "skipped", "worker", "workers",
})


def _extract_http_code(low: str) -> int | None:
    m_exp = _HTTP_EXPLICIT_RE.search(low)
    if m_exp:
        return int(m_exp.group(1))
    for m in _HTTP_BARE_RE.finditer(low):
        prev_w = m.group("prev")
        next_w = m.group("next")
        if prev_w in _NON_HTTP_PREV_WORDS or next_w in _NON_HTTP_NEXT_UNITS:
            continue
        return int(m.group("code"))
    return None


def classify_error(text, status_code=None, model=None, now=None):
    """把供應商／T3／CLI 的錯誤原文分類成正交狀態種類。回傳 dict，不含敏感資訊。"""
    now_dt = utc_now(now)
    raw = str(text or "")
    low = raw.lower()
    code = int(status_code) if status_code is not None else _extract_http_code(low)
    url = safe_https_url(raw)
    iso_m = ISO_TS.search(raw)
    retry_sec = _extract_retry_seconds(raw)
    resets_at = None
    if iso_m and parse_ts(iso_m.group(1)):
        resets_at = iso_utc(parse_ts(iso_m.group(1)))
    elif retry_sec is not None:
        resets_at = iso_utc(now_dt + timedelta(seconds=retry_sec))
    summary = sanitize(raw)

    if "sent nothing for 15 minutes" in low or "promptinactivitytimeout" in low:
        return {"kind": "timeout_15min", "retry_same": True, "url": None, "resets_at": None,
                "model": norm_model(model) or None, "summary": summary,
                "advice": "先檢查交付檔與 .done 標記，東西都在就照常驗收，不要直接重派"}

    # TOS 封禁（排除純 GCP 專案級 SERVICE_DISABLED）
    if ("tos_violation" in low or "account_banned" in low or "account has been suspended" in low
            or "service has been disabled in this account" in low or "terms of service violation" in low):
        return {"kind": "tos_banned", "retry_same": False, "url": url, "resets_at": None,
                "model": norm_model(model) or None, "summary": summary,
                "advice": "帳號被標記停權，永久移出可用池（不被 200 額度查詢覆寫）；有申訴連結請人工處理"}

    # 真人驗證鎖（不誤判成永久封禁）
    if ("validation_required" in low or "validation_url" in low or "verify your account" in low
            or "human verification" in low or "account verification required" in low):
        return {"kind": "validation_required", "retry_same": False, "url": url, "resets_at": resets_at,
                "model": norm_model(model) or None, "summary": summary,
                "advice": "需要本人點驗證連結解鎖，不當作永久封禁"}

    # 地區／出口限制
    if ("location not supported" in low or "location is not supported" in low
            or "region is not supported" in low or "region not supported" in low
            or "not available in your country" in low or "unsupported_country" in low):
        return {"kind": "hard_forbidden", "retry_same": False, "url": url, "resets_at": None,
                "model": norm_model(model) or None, "summary": summary,
                "advice": "地區或網路出口不支援（403），維持隔離"}

    # 401／認證過期
    if (code == 401 or "invalid_grant" in low or "token expired" in low or "unauthenticated" in low
            or "login required" in low or "not logged in" in low or "session expired" in low
            or "authentication_error" in low or "re-authenticate" in low):
        return {"kind": "auth_expired", "retry_same": False, "url": url, "resets_at": None,
                "model": norm_model(model) or None, "summary": summary,
                "advice": "登入過期或權杖失效（401），移出可用池，請重新登入"}

    # 403 特定模型無權限
    if ((code == 403 or "permission_denied" in low or "forbidden" in low)
            and any(k in low for k in ("model", "tier", "ineligible", "not allowed", "not available for your"))):
        return {"kind": "model_forbidden", "retry_same": False, "url": url, "resets_at": None,
                "model": norm_model(model) or None, "summary": summary,
                "advice": "只停用這個帳號的這個模型，同帳號其他模型照常可用"}

    # 429 速率型 vs 額度型
    is_quota_word = any(k in low for k in (
        "quota", "usage limit", "limit reached", "exhausted", "weekly", "five hour", "5-hour",
        "5 hour", "resets at", "reset_time", "resets in", "out of credits", "resource_exhausted",
    ))
    is_rate_word = any(k in low for k in (
        "rate limit", "rate_limit", "too many requests", "slow down", "overloaded",
        "try again in a few seconds", "no capacity available", "experiencing high traffic",
    ))
    if code == 429 or is_quota_word or is_rate_word:
        if is_quota_word or (iso_m is not None) or (retry_sec is not None and retry_sec > 30):
            return {"kind": "quota_exhausted", "retry_same": False, "url": None, "resets_at": resets_at,
                    "model": norm_model(model) or None, "summary": summary,
                    "advice": "額度耗盡：寫入該桶冷卻至重置時間，照 on_exhausted 接手順序處理"}
        return {"kind": "rate_limit", "retry_same": True, "url": None, "resets_at": resets_at,
                "model": norm_model(model) or None, "summary": summary,
                "advice": "短暫速率限制：原帳號稍等重試，不換帳號"}

    return {"kind": "other", "retry_same": True, "url": None, "resets_at": None,
            "model": norm_model(model) or None, "summary": summary,
            "advice": "暫時性或未分類錯誤，不標壞帳號"}


# ---------- 狀態檔 pool-state.json（六維正交） ----------

def state_path(state):
    return Path(state) / "dispatch" / "pool-state.json"


def _empty_state():
    return {"schema_version": 1, "updated_at": None, "accounts": {}, "sticky": {}, "alerts_sent": {}}


def _empty_account():
    return {
        "paused": False,
        "paused_reason": None,
        "auth_expired": None,
        "validation_required": None,
        "tos_banned": None,
        "hard_forbidden": None,
        "forbidden_models": {},
        "cooldowns": {},
        "quota": None,
    }


LOCK_TIMEOUT_SEC = 10.0   # 等狀態檔鎖最多幾秒
LOCK_STALE_SEC = 60.0     # 相容舊常數名（現改用作業系統核心檔案鎖，持有行程終止時由 OS 自動釋放）
READ_RETRY_DELAYS = (0.05, 0.1, 0.25, 0.5, 1.0)  # Windows 別的行程正在 os.replace 時讀檔會 PermissionError


class _StateLock:
    """零外部相依的跨行程／跨執行緒排他鎖（同執行緒可重入）：委派 file_lock.reentrant_file_lock，無過期鎖 unlink 競態。"""

    def __init__(self, path):
        self.path = Path(path)
        self._stack = []

    def __enter__(self):
        cm = file_lock.reentrant_file_lock(self.path, timeout=LOCK_TIMEOUT_SEC)
        cm.__enter__()
        self._stack.append(cm)
        return self

    def __exit__(self, exc_type=None, exc_val=None, exc_tb=None):
        if self._stack:
            cm = self._stack.pop()
            return bool(cm.__exit__(exc_type, exc_val, exc_tb))
        return False


def state_lock(state):
    return _StateLock(Path(state) / "locks" / "pool-state.lock")


def load_state(state):
    """讀狀態檔。Windows 上別的行程正在 os.replace 時會 PermissionError：重試；重試完還是讀不到，
    或既有非空狀態檔編碼／JSON 損毀時，回傳空狀態並標 _unreadable，save_state 看到就不寫，不會把停權與冷卻標記用空狀態蓋掉（KIT-A-03）。"""
    path = state_path(state)
    doc = None
    for delay in (*READ_RETRY_DELAYS, None):
        try:
            raw_text = path.read_text(encoding="utf-8-sig")
            if not raw_text.strip():
                return _empty_state()
            doc = json.loads(raw_text)
            break
        except PermissionError:
            if delay is None:
                return {**_empty_state(), "_unreadable": True}
            time.sleep(delay)
        except FileNotFoundError:
            return _empty_state()
        except (OSError, ValueError):
            return {**_empty_state(), "_unreadable": True}
    if not isinstance(doc, dict):
        return {**_empty_state(), "_unreadable": True}
    for key in ("accounts", "sticky", "alerts_sent"):
        if key in doc and not isinstance(doc[key], dict):
            return {**_empty_state(), "_unreadable": True}
    out = _empty_state()
    out.update({k: doc[k] for k in ("schema_version", "updated_at", "accounts", "sticky", "alerts_sent") if k in doc})
    if not isinstance(out["accounts"], dict):
        out["accounts"] = {}
    if not isinstance(out["sticky"], dict):
        out["sticky"] = {}
    if not isinstance(out["alerts_sent"], dict):
        out["alerts_sent"] = {}
    return out


def save_state(state, doc, now=None):
    """整份寫回。持鎖、暫存檔名帶 pid 與隨機後綴（兩個行程不會寫同一個 .tmp）；load 時讀不到的空狀態不寫。"""
    if doc.get("_unreadable"):
        return doc
    path = state_path(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {**doc, "schema_version": 1, "updated_at": iso_utc(now)}
    raw = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    with state_lock(state):
        file_lock.atomic_write_text(path, raw)
    return doc


def _acct(doc, instance):
    raw = doc["accounts"].get(instance)
    merged = _empty_account()
    if isinstance(raw, dict):
        merged.update(raw)
        if not isinstance(merged["forbidden_models"], dict):
            merged["forbidden_models"] = {}
        if not isinstance(merged["cooldowns"], dict):
            merged["cooldowns"] = {}
    doc["accounts"][instance] = merged
    return merged


def record_error(state, instance, kind, *, driver=None, model=None, bucket=None, resets_at=None, url=None, reason="", now=None):
    """記錄一次錯誤到 pool-state.json（不覆寫其他正交維度）。回傳 (更新後的 doc, 處理說明)。"""
    if kind not in ERROR_KINDS:
        raise ValueError(f"不認得的錯誤種類：{kind}，可選：{'、'.join(ERROR_KINDS)}")
    now_dt = utc_now(now)
    ts = iso_utc(now_dt)
    clean_reason = sanitize(reason)
    clean_url = safe_https_url(url)

    if kind == "rate_limit":
        return load_state(state), f"{instance}：短暫速率限制（rate_limit），原帳號稍等重試，不寫入封鎖"
    if kind == "timeout_15min":
        return load_state(state), f"{instance}：Antigravity 15 分鐘無活動逾時，先檢查交付檔與 .done，不封鎖帳號"
    if kind == "other":
        return load_state(state), f"{instance}：一般錯誤（other），不封鎖帳號"
    if kind == "model_forbidden" and not norm_model(model):
        raise ValueError("model_forbidden 要帶 --model（只停用該帳號的該模型）")

    with state_lock(state):
        doc = load_state(state)
        acc = _acct(doc, instance)

        if kind == "quota_exhausted":
            # Antigravity 拒絕訊息（如 T3 的 Individual quota reached）沒帶模型也沒指定桶：不猜是哪個桶，
            # 記在 default 桶（is_blocked 對每個桶都會檢查 default），scope 標 unconfirmed，畫面顯示「範圍待確認」。
            unscoped = driver == "antigravity" and not bucket and not norm_model(model)
            b = "default" if unscoped else (bucket or bucket_of(driver, model))
            prev = acc["cooldowns"].get(b) or {}
            streak = int(prev.get("streak", 0)) + 1 if prev.get("kind") == "quota_exhausted" else 1
            until_dt = parse_ts(resets_at)
            if until_dt is None or until_dt <= now_dt:
                wait = min(BACKOFF_MAX_SEC, BACKOFF_BASE_SEC * (2 ** (streak - 1)))
                until_dt = now_dt + timedelta(seconds=wait)
                source = f"指數退避 {wait} 秒（第 {streak} 次）"
            else:
                source = f"重置時間 {fmt_local(until_dt)}"
            acc["cooldowns"][b] = {
                "kind": "quota_exhausted", "since": ts, "until": iso_utc(until_dt),
                "streak": streak, "reason": clean_reason or source,
                "scope": "unconfirmed" if unscoped else "bucket",
                "resets_at_source": "message" if parse_ts(resets_at) and parse_ts(resets_at) > now_dt else "backoff",
            }
            doc = save_state(state, doc, now_dt)
            return doc, f"{instance}（{BUCKET_NAMES.get(b, b)}）：額度冷卻到 {fmt_local(until_dt)}（{source}）"

        if kind == "auth_expired":
            acc["auth_expired"] = {"since": ts, "reason": clean_reason or "登入過期（401）"}
            doc = save_state(state, doc, now_dt)
            return doc, f"{instance}：已標記登入過期（auth_expired），移出可用池"

        if kind == "validation_required":
            entry = {"since": ts, "reason": clean_reason or "需要本人驗證（403）"}
            if clean_url:
                entry["url"] = clean_url
            if parse_ts(resets_at):
                entry["until"] = iso_utc(parse_ts(resets_at))
            acc["validation_required"] = entry
            doc = save_state(state, doc, now_dt)
            return doc, f"{instance}：已標記需要本人驗證（validation_required）" + (f"：{clean_url}" if clean_url else "")

        if kind == "tos_banned":
            entry = {"since": ts, "reason": clean_reason or "403 TOS_VIOLATION"}
            if clean_url:
                entry["url"] = clean_url
            acc["tos_banned"] = entry
            doc = save_state(state, doc, now_dt)
            return doc, f"{instance}：已永久標記停權（tos_banned），不會被額度查詢 200 沖刷"

        if kind == "hard_forbidden":
            acc["hard_forbidden"] = {"since": ts, "reason": clean_reason or "403 地區或出口不支援"}
            doc = save_state(state, doc, now_dt)
            return doc, f"{instance}：已標記地區或出口不支援（hard_forbidden）"

        if kind == "model_forbidden":
            m = norm_model(model)
            acc["forbidden_models"][m] = {"since": ts, "reason": clean_reason or "403 模型無權限"}
            doc = save_state(state, doc, now_dt)
            return doc, f"{instance}：只停用模型 {m}（model_forbidden），同帳號其他模型照常可用"

        return doc, ""


def record_ok(state, instance, *, driver=None, model=None, bucket=None, now=None):
    """資料面真正對話成功：清除暫時性鎖定（auth_expired、validation_required、對應冷卻與模型 403）。
    絕不清除 paused 與 tos_banned（這兩個必須由使用者明確解除）。"""
    now_dt = utc_now(now)
    with state_lock(state):
        doc = load_state(state)
        if instance not in doc["accounts"]:
            return doc, f"{instance}：原本沒有異常紀錄"
        acc = _acct(doc, instance)
        cleared = []
        for k in ("auth_expired", "validation_required"):
            if acc.get(k):
                acc[k] = None
                cleared.append(k)
        b = bucket or (bucket_of(driver, model) if (driver or model) else None)
        to_clear = [b] if b else []
        if b and b != "default":
            to_clear.append("default")
        for ck in to_clear:
            if ck in acc["cooldowns"]:
                acc["cooldowns"].pop(ck, None)
                cleared.append(f"cooldown:{ck}")
        m = norm_model(model)
        if m and m in acc["forbidden_models"]:
            acc["forbidden_models"].pop(m, None)
            cleared.append(f"model:{m}")
        if cleared:
            doc = save_state(state, doc, now_dt)
            return doc, f"{instance}：資料面成功，已清除 {'、'.join(cleared)}"
        return doc, f"{instance}：沒有可清除的暫時鎖定"


def set_paused(state, instance, paused=True, reason="", now=None):
    with state_lock(state):
        doc = load_state(state)
        acc = _acct(doc, instance)
        acc["paused"] = bool(paused)
        acc["paused_reason"] = sanitize(reason) if paused and reason else None
        doc = save_state(state, doc, now)
        return doc, f"{instance}：{'已手動暫停' if paused else '已恢復啟用'}"


def clear_state(state, instance, *, dimension=None, force=False, now=None):
    """清除單一維度或全部狀態；tos_banned 必須 force=True 才清。"""
    dims = [dimension] if dimension else list(DIMENSIONS)
    for d in dims:
        if d not in DIMENSIONS:
            raise ValueError(f"不認得的維度：{d}，可選：{'、'.join(DIMENSIONS)}")
    with state_lock(state):
        doc = load_state(state)
        if instance not in doc["accounts"]:
            return doc, f"{instance}：沒有狀態紀錄"
        acc = _acct(doc, instance)
        cleared, kept = [], []
        for d in dims:
            if d == "tos_banned" and acc.get("tos_banned") and not force:
                kept.append("tos_banned（要加 --force 才清除）")
                continue
            if d == "paused":
                if acc.get("paused"):
                    acc["paused"], acc["paused_reason"] = False, None
                    cleared.append("paused")
            elif d in ("forbidden_models", "cooldowns"):
                if acc.get(d):
                    acc[d] = {}
                    cleared.append(d)
            else:
                if acc.get(d):
                    acc[d] = None
                    cleared.append(d)
        if cleared:
            doc = save_state(state, doc, now)
        msg = f"{instance}：已清除 {'、'.join(cleared) or '無'}"
        if kept:
            msg += f"；保留 {'、'.join(kept)}"
        return doc, msg


def load_dispatch_state(state, *, home=None, now=None):
    """合併 T3 已落盤的用量拒絕；唯讀投影不寫回 pool-state。"""
    import homes

    doc = load_state(state)
    eff_home = Path(home) if home else Path.home()
    t3_root = homes.t3_base_dir(eff_home)
    db = t3_root / "userdata" / "statev2.sqlite"
    if not db.is_file():
        return doc
    # DeskCat 的 quota_v1.json 沒記它屬於哪個 T3 資料目錄；T3CODE_HOME 指到別處時不拿它推翻那邊的拒絕。
    deskcat_ok = homes.canonical(t3_root) == homes.canonical(eff_home / ".t3")
    query = """
        SELECT coalesce(a.provider_instance_id,r.provider_instance_id), i.updated_at,
               json_extract(i.payload_json,'$.failure.resetAt'),
               CASE WHEN json_valid(r.payload_json) THEN CASE WHEN coalesce(a.provider_instance_id,r.provider_instance_id)
                         =json_extract(r.payload_json,'$.modelSelection.instanceId')
                    THEN json_extract(r.payload_json,'$.modelSelection.model') END END
        FROM orchestration_v2_projection_turn_items i
        JOIN orchestration_v2_projection_runs r ON r.run_id=i.run_id
        LEFT JOIN orchestration_v2_projection_provider_turns t ON t.provider_turn_id=i.provider_turn_id
        LEFT JOIN orchestration_v2_projection_run_attempts a ON a.attempt_id=t.run_attempt_id
        WHERE i.type='error' AND i.status='failed'
          AND CASE WHEN json_valid(i.payload_json)
                   THEN json_extract(i.payload_json,'$.failure.class')='usage_limit' ELSE 0 END
          AND i.provider_thread_id LIKE 'provider-thread:provider:antigravity:%'
        ORDER BY i.updated_at
    """
    now_dt = utc_now(now)
    fresh = {}
    shared = []

    def superseded(iid, bucket, at):
        """這次拒絕之後又有一份額度觀測，而且這個桶的 5 小時與每週視窗都還有剩：舊拒絕已過時，不再投影成冷卻。
        2026-12-04 實例：12-03 的拒絕寫著重置在 12-10，把實例擋了 6 天；但 12-04 的快取兩個視窗都滿，實際也跑得動。
        觀測取派工判斷用的同一份 effective_agy_quota（DeskCat 優先，否則 agy /usage 與 T3 快取取較新者），
        時間看 fetched_at（資料本身的觀測時間；刷新失敗只更新 checked_at）。觀測早於拒絕、晚於現在、
        標了 stale 或 error、缺任一視窗、任一視窗見底或不是有限數字，都照舊擋。"""
        if iid not in fresh:
            if not shared:
                shared.append(deskcat_agy_snapshot(home=home) if deskcat_ok else {})
            fresh[iid] = effective_agy_quota(doc["accounts"].get(iid), iid, home, shared=shared[0])
        q = fresh[iid] or {}
        seen = parse_ts(q.get("fetched_at"))
        if (
            q.get("stale")
            or q.get("error")
            or not seen
            or seen <= at
            or seen > now_dt
            or (now_dt - seen).total_seconds() > AGY_STALE_HOURS * 3600
        ):
            return False
        for key in (("gemini", "3p") if bucket == "default" else (bucket,)):
            ent = (q.get("buckets") or {}).get(key) or {}
            pcts = [ent.get("five_hour_remaining_pct"), ent.get("weekly_remaining_pct")]
            if any(type(p) not in (int, float) or not math.isfinite(p) or p <= 0 for p in pcts):
                return False
        return True

    import sqlite3

    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
            for iid, observed, reset, model in conn.execute(query):
                at, until = parse_ts(observed), parse_ts(reset)
                if not iid or not at or at > now_dt:
                    continue
                model = norm_model(model)
                bucket = bucket_of("antigravity", model) if model.startswith(("gemini-", "claude-", "gpt-")) else "default"
                if superseded(iid, bucket, at):
                    continue
                cds = doc["accounts"].setdefault(iid, {}).setdefault("cooldowns", {})
                prior = cds.get(bucket) or {}
                expiry = until or at + timedelta(seconds=BACKOFF_BASE_SEC)
                prior_end = parse_ts(prior.get("until"))
                prior_at = parse_ts(prior.get("since"))
                # T3 對同桶的新版重置提示可取代舊提示；另外登記的本機冷卻仍生效。
                if prior.get("source") != "t3_failure" and prior_end and prior_end > max(now_dt, expiry):
                    continue
                if prior_at and prior_at > at and expiry <= now_dt:
                    continue
                cds[bucket] = {"kind": "quota_exhausted", "since": iso_utc(at), "until": iso_utc(expiry),
                               "resets_at_source": "message" if until else "backoff", "source": "t3_failure",
                               "model": model or None, "scope": "unconfirmed" if bucket == "default" else "bucket"}
    except sqlite3.Error as exc:
        doc["t3_rejections_error"] = getattr(exc, "sqlite_errorname", "sqlite_error")
    return doc


def is_blocked(doc, instance, *, driver=None, model=None, bucket=None, now=None):
    """這個實例（或它底下的某個模型／額度桶）現在是否被狀態檔擋住：(blocked, 原因, 代碼)。"""
    acc = (doc or {}).get("accounts", {}).get(instance)
    if not isinstance(acc, dict):
        acc = {}
    now_dt = utc_now(now)
    if acc.get("paused"):
        why = f"已手動暫停（{acc['paused_reason']}）" if acc.get("paused_reason") else "已手動暫停"
        return True, why, "paused"
    if acc.get("tos_banned"):
        u = acc["tos_banned"].get("url")
        return True, "帳號已標記停權（tos_banned）" + (f"；申訴：{u}" if u else ""), "tos_banned"
    if acc.get("hard_forbidden"):
        return True, f"地區或網路出口不支援（{acc['hard_forbidden'].get('reason') or '403'}）", "hard_forbidden"
    if acc.get("auth_expired"):
        return True, "登入過期（auth_expired），需重新登入", "auth_expired"
    val = acc.get("validation_required")
    if isinstance(val, dict):
        until = parse_ts(val.get("until"))
        if until is None or until > now_dt:
            u = val.get("url")
            return True, "需要本人驗證（validation_required）" + (f"：{u}" if u else ""), "validation_required"
    m = norm_model(model)
    if m and m in (acc.get("forbidden_models") or {}):
        return True, f"這個帳號不支援模型 {m}（model_forbidden）", "model_forbidden"
    cds = acc.get("cooldowns") or {}
    check_buckets = [bucket or bucket_of(driver, model)]
    if "default" not in check_buckets:
        check_buckets.append("default")
    for b in check_buckets:
        cd = cds.get(b)
        if not isinstance(cd, dict):
            continue
        until = parse_ts(cd.get("until"))
        if until and until > now_dt:
            return True, f"{BUCKET_NAMES.get(b, b)} 冷卻中，{fmt_remain(until, now_dt)}後重置（{fmt_local(until)}）", "quota_exhausted"
    if driver == "antigravity" and (doc or {}).get("t3_rejections_error"):
        return True, "T3 拒絕紀錄讀取失敗，稍後重試", "quota_evidence_unavailable"
    return False, "", None


# ---------- Antigravity 額度（agy -p /usage --output-format json） ----------

def parse_agy_usage(raw):
    """解析 agy -p /usage --output-format json 的輸出 → {ok, buckets, description, error}。"""
    text = str(raw or "")
    idx = text.find('{"conversation_id"')
    if idx < 0:
        idx = text.find("{")
    if idx < 0:
        return {"ok": False, "error": "看不到 agy /usage 的 JSON 輸出", "buckets": {}}
    try:
        doc, _ = json.JSONDecoder().raw_decode(text[idx:])
    except ValueError as e:
        return {"ok": False, "error": f"agy /usage 的 JSON 讀不懂：{e}", "buckets": {}}
    if doc.get("status") != "SUCCESS":
        err = sanitize(doc.get("response") or doc.get("error") or f"status={doc.get('status')}")
        return {"ok": False, "error": err, "buckets": {}}
    data = ((doc.get("command") or {}).get("data") or {})
    groups = data.get("groups") or []
    if not isinstance(groups, list) or not groups:
        return {"ok": False, "error": "agy /usage 沒有回傳任何額度分組（groups）", "buckets": {}}
    buckets = {}
    for g in groups:
        if not isinstance(g, dict):
            continue
        name = str(g.get("name") or "")
        low = name.lower()
        key = ("argon" if "argon" in low else
               "carbon" if "carbon" in low else
               "3p" if ("claude" in low or "gpt" in low) else
               "gemini" if "gemini" in low else re.sub(r"[^a-z0-9]+", "_", low).strip("_") or "other")
        entry = {"name": name, "description": g.get("description") or ""}
        for b in g.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            win = b.get("window") or ("weekly" if "week" in str(b.get("id", "")).lower() else "5h")
            frac = b.get("remaining_fraction")
            pct = round(float(frac) * 100.0, 1) if type(frac) in (int, float) and math.isfinite(frac) else None
            prefix = "weekly" if win == "weekly" else "five_hour"
            entry[f"{prefix}_remaining_pct"] = pct
            if b.get("reset_time"):
                entry[f"{prefix}_resets_at"] = b["reset_time"]
        buckets[key] = entry
    return {"ok": True, "buckets": buckets, "description": data.get("description") or "", "error": None}


def _validate_agy_instance(iid, by_id, reg):
    """驗證單一實例是否可作為 agy CLI 額度刷新目標：須存在於名冊、driver=antigravity 且 owner=self。"""
    row = by_id.get(iid)
    if row is None:
        return f"實例 {iid} 不在帳號名冊內，拒絕寫入 agy /usage 額度"
    if row.get("driver") != "antigravity":
        return f"實例 {iid} 不是 Antigravity（driver={row.get('driver')}），拒絕寫入 agy /usage 額度"
    spec = reg.get(iid) if isinstance(reg.get(iid), dict) else {}
    owner = row.get("owner") if row.get("owner") is not None else spec.get("owner")
    if owner != "self":
        return f"Antigravity 實例 {iid} 沒有登記 owner: self（目前 {owner!r}），拒絕寫入 agy /usage 額度"
    return None


def resolve_agy_cli_target(rows, mine=None, *, explicit=None):
    """統一解析並驗證 agy CLI 額度刷新目標（自動綁定與 --agy-instance 共用）。
    回傳 (instance_id, None) 或 (None, error_message)。
    零錯帳：
    - 顯式傳入 explicit：驗證存在於名冊、driver=antigravity、owner=self；
    - 自動綁定：只認單一 `agy_cli: true`（且通過同一套驗證），或全系統唯一 1 筆合法 Antigravity 自動實例。"""
    by_id = {r["id"]: r for r in (rows or []) if isinstance(r, dict) and r.get("id")}
    reg = (mine or {}).get("instances") or {}
    if explicit:
        iid = str(explicit).strip()
        err = _validate_agy_instance(iid, by_id, reg)
        return (None, err) if err else (iid, None)
    marked = [iid for iid, spec in reg.items() if isinstance(spec, dict) and spec.get("agy_cli") is True]
    if len(marked) > 1:
        return None, AGY_CLI_UNBOUND
    if len(marked) == 1:
        iid = marked[0]
        err = _validate_agy_instance(iid, by_id, reg)
        return (None, err) if err else (iid, None)
    agy_ids = {r["id"] for r in (rows or []) if isinstance(r, dict) and r.get("driver") == "antigravity" and r.get("in_t3") is not False}
    agy_ids |= {iid for iid, spec in reg.items() if isinstance(spec, dict) and spec.get("driver") == "antigravity"}
    autos = [r["id"] for r in (rows or []) if isinstance(r, dict) and r.get("driver") == "antigravity" and r.get("auto", (False,))[0]]
    if len(autos) == 1 and agy_ids <= {autos[0]}:
        err = _validate_agy_instance(autos[0], by_id, reg)
        return (None, err) if err else (autos[0], None)
    return None, AGY_CLI_UNBOUND


def agy_cli_target(rows, mine=None):
    """agy CLI 登入的是本機單一帳號（2026-11-23 實測 agy -p 沒有 --gemini-dir）；找對應的合法實例 id，無則回 None。"""
    target, _err = resolve_agy_cli_target(rows, mine)
    return target


AGY_CLI_UNBOUND = ("agy CLI 未綁定實例：有多個 Antigravity 實例時，要在 profile dispatch.md 的那個實例加 `agy_cli: true`，"
                   "或用 --agy-instance 指定；為了不寫錯帳，這次沒有寫入任何實例的額度")


def refresh_agy_usage(state, instance, *, runner=None, now=None):
    """安全跑一次 `agy -p /usage --output-format json` 並更新 pool-state.json 的 quota。
    - 必帶 AGY_CLI_DISABLE_AUTO_UPDATE=true（小寫）與假 BROWSER 防彈窗。
    - 成功只更新 quota，絕不清除 tos_banned／hard_forbidden／validation_required／auth_expired／paused。
    - 失敗保留舊的 buckets 並標 stale: true，絕不歸零或寫成 100%。
    - 先跑 agy（最長 20 秒）拿到結果，才讀狀態檔、只改這個帳號的 quota 再存（KIT-A-03：不然這 20 秒內
      別的行程寫的 tos_banned、cooldowns、paused 會被開頭讀到的舊狀態沖掉）。"""
    now_dt = utc_now(now)
    ts = iso_utc(now_dt)

    def _store(build):
        with state_lock(state):
            doc = load_state(state)
            acc = _acct(doc, instance)
            prev_q = acc.get("quota") if isinstance(acc.get("quota"), dict) else {}
            acc["quota"] = build(prev_q)
            save_state(state, doc, now_dt)
            return acc["quota"]

    def _fail(msg):
        q = _store(lambda prev_q: {
            "source": "agy_usage",
            "fetched_at": prev_q.get("fetched_at"),
            "checked_at": ts,
            "stale": True,
            "error": sanitize(msg),
            "buckets": prev_q.get("buckets") or {},
        })
        return {"ok": False, "instance": instance, "error": q["error"], "quota": q}

    if runner is None:
        exe = shutil.which("agy")
        if not exe:
            return _fail("找不到 agy 指令")
        env = {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true", "BROWSER": ""}
        try:
            r = subprocess.run(
                [exe, "-p", "/usage", "--output-format", "json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                stdin=subprocess.DEVNULL, env=env, timeout=20, check=False,
            )
            raw = (r.stdout or "") + "\n" + (r.stderr or "")
        except (OSError, subprocess.TimeoutExpired) as e:
            return _fail(f"執行 agy /usage 失敗：{e}")
    else:
        raw = runner()

    parsed = parse_agy_usage(raw)
    if not parsed["ok"]:
        return _fail(parsed["error"])

    q = _store(lambda prev_q: {
        "source": "agy_usage",
        "fetched_at": ts,
        "checked_at": ts,
        "stale": False,
        "error": None,
        "buckets": parsed["buckets"],
        "note": "來自本機 agy CLI（agy -p /usage 不含帳號身分，僅代表 agy 登入帳號）",
    })
    return {"ok": True, "instance": instance, "error": None, "quota": q}


# ---------- Claude 多設定目錄額度快照 ----------

def claude_usage_path(state):
    return Path(state) / "dispatch" / "claude-usage.json"


def load_claude_snapshots(state):
    """回傳 {norm_dir: (原始鍵, snap)}，讓 Windows 大小寫與斜線不同也能對應同一個設定目錄。"""
    path = claude_usage_path(state)
    raw = None
    for delay in (*READ_RETRY_DELAYS, None):
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            break
        except PermissionError:
            if delay is None:
                return {}
            time.sleep(delay)
        except (OSError, ValueError):
            return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if not isinstance(v, dict):
            continue
        nk = norm_dir(k)
        # 同一個目錄如果有多筆舊鍵，留 recorded_at 較新的那筆
        if nk not in out or (v.get("recorded_at") or 0) > (out[nk][1].get("recorded_at") or 0):
            out[nk] = (k, v)
    return out


def claude_instance_dirs(home=None, mine=None, t3_raw=None):
    """每個 Claude 實例對應的設定目錄：{instance_id: Path}。
    來源：T3 settings.json 的 homePath（僅主實例沒設才用 ~/.claude）、profile 的 config_dir；
    拒收非字串／空白 config_dir 與指向主目錄 ~/.claude 的副實例。"""
    import homes
    home = Path(home) if home else homes.HOME
    if t3_raw is None:
        t3_raw = homes.t3_instances(home)
    reg = (mine or {}).get("instances") or {}
    default_dir = homes.canonical(home / ".claude")
    default_norm = os.path.normcase(str(default_dir))
    out = {}
    for iid, inst in (t3_raw or {}).items():
        if not isinstance(inst, dict) or inst.get("driver") != "claudeAgent":
            continue
        cfg = inst.get("config") if isinstance(inst.get("config"), dict) else {}
        hp = cfg.get("homePath")
        if isinstance(hp, str) and hp.strip():
            cand = homes.canonical(homes.expand_home(hp, home))
            if iid != "claudeAgent" and os.path.normcase(str(cand)) == default_norm:
                continue
            out[iid] = cand
        elif iid == "claudeAgent":
            out[iid] = default_dir
    for iid, spec in reg.items():
        if not isinstance(spec, dict) or spec.get("driver") != "claudeAgent":
            continue
        if "config_dir" in spec and spec.get("config_dir") is not None:
            cd = spec.get("config_dir")
            if not (isinstance(cd, str) and cd.strip()):
                out.pop(iid, None)
                continue
            cand = homes.canonical(homes.expand_home(cd, home))
            if iid != "claudeAgent" and os.path.normcase(str(cand)) == default_norm:
                out.pop(iid, None)
                continue
            out[iid] = cand
        elif iid not in out and iid == "claudeAgent":
            out[iid] = default_dir
    return out


WINDOW_KINDS = {"session": "five_hour", "weekly": "seven_day"}  # Codex 快取的視窗種類 → 跟 Claude 同形狀的鍵
QUOTA_DRIVERS = ("claudeAgent", "codex")  # 用 T3 快取的 5 小時＋週額度、能依 weekly-first 排序的 driver
# Antigravity 改依額度桶（Gemini Models、Claude & GPT）各自排 weekly-first（select_agy_instances，N06）；
# 額度來源與見底判定跟 failover_plan 同一套（effective_agy_quota＋_agy_bucket_status），所以不放進 QUOTA_DRIVERS。
AGY_QUOTA_BUCKETS = ("gemini", "3p")
AGY_RANK_FRESH_SEC = 30 * 60  # 排序用：額度觀測超過 30 分鐘就當未知、排到新鮮快取的實例後面（見底判定仍照 AGY_STALE_HOURS）
T3_CACHE_MAX_BYTES = cachescan.T3_CACHE_MAX_BYTES
_JSON_WS = cachescan._JSON_WS
CacheFormatError = cachescan.CacheFormatError
_skip_ws = cachescan._skip_ws
_skip_json_string = cachescan._skip_json_string
_skip_json_value = cachescan._skip_json_value
_json_key_name = cachescan._json_key_name


def t3_cache_usage_limits(path):
    """只解析 T3 供應商快取頂層的 usageLimits 物件（委派共用白名單掃描器 cachescan.top_key）：
    頂層其他欄位（auth 等）只掃過字元、不解碼成 Python 物件。沒有 usageLimits 或頂層不是物件回 None；
    格式壞了丟 CacheFormatError（訊息不含內容，也不串接 JSONDecodeError）。"""
    return cachescan.top_key(path, "usageLimits", max_bytes=T3_CACHE_MAX_BYTES)


def _t3_cache_limits(iid, home=None):
    """<T3 資料目錄>/caches/<實例 id>.json 的 usageLimits（dict，含 windows 清單）；讀不到、格式不對都回 None，不帶出任何內容。
    T3 資料目錄跟 load_dispatch_state 讀 statev2.sqlite 同一套解析（homes.t3_base_dir：T3CODE_HOME 優先、當下的家目錄），
    拒絕紀錄與額度快取才不會出自兩個不同的 T3 環境。"""
    import homes
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", str(iid or "")):
        return None
    base = homes.t3_base_dir(Path(home) if home else Path.home())
    try:
        lim = t3_cache_usage_limits(base / "caches" / f"{iid}.json")
    except (OSError, ValueError):
        return None
    if not isinstance(lim, dict) or not isinstance(lim.get("windows"), list):
        return None
    return lim


def t3_usage_snapshot(iid, home=None):
    """T3 Code 的供應商快取 ~/.t3/caches/<實例 id>.json 裡的 usageLimits（T3 自己定時查的 5 小時與每週額度）。
    2026-11-24 實測：T3 在 Claude 實例的快取寫 usageLimits.windows[{id: five_hour|seven_day, usedPercent, resetsAt}]
    與 checkedAt；2026-11-30 實測 Codex 實例寫 windows[{id: primary|secondary, kind: session|weekly, usedPercent, resetsAt}]，
    kind session 當 5 小時窗、weekly 當週窗。同一個檔案也有 auth 區塊：只解析頂層的 usageLimits（t3_cache_usage_limits），
    auth 不解碼、不回傳。回傳跟狀態列快照同形狀的 {five_hour, seven_day, recorded_at, source}；沒有就 None。"""
    lim = _t3_cache_limits(iid, home)
    if lim is None:
        return None
    snap = {}
    for w in lim["windows"]:
        if not isinstance(w, dict):
            continue
        key = w.get("id") if w.get("id") in ("five_hour", "seven_day") else WINDOW_KINDS.get(w.get("kind"))
        if not key or key in snap:
            continue
        used = w.get("usedPercent")
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            continue
        ent = {"used_percentage": float(used)}
        rst = parse_ts(w.get("resetsAt"))
        if rst:
            ent["resets_at"] = int(rst.timestamp())
        snap[key] = ent
    if "seven_day" not in snap:
        return None
    chk = parse_ts(lim.get("checkedAt"))
    snap["recorded_at"] = int(chk.timestamp()) if chk else None
    snap["source"] = "t3_cache"
    return snap


def next_weekly_reset(weekday, hour, now_dt):
    """依登記的「每週幾、幾點（UTC）重置」算出下一次重置時間。weekday：0=週一 … 6=週日。"""
    base = now_dt.replace(hour=int(hour), minute=0, second=0, microsecond=0)
    days = (int(weekday) - base.weekday()) % 7
    cand = base + timedelta(days=days)
    if cand <= now_dt:
        cand += timedelta(days=7)
    return cand


WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def manual_claude_snapshot(state_doc, iid, now_dt):
    """使用者用 set-claude-quota 登記的額度（pool-state.json 的 accounts.<id>.claude_quota）→ 跟狀態列快照同形狀。
    只登記每週幾重置、沒登記 resets_at 時，用 weekly_reset_weekday＋weekly_reset_hour_utc 推下一次重置。"""
    acc = ((state_doc or {}).get("accounts") or {}).get(iid) or {}
    mq = acc.get("claude_quota") if isinstance(acc, dict) else None
    if not isinstance(mq, dict):
        return None
    week = {}
    if isinstance(mq.get("weekly_used_pct"), (int, float)):
        week["used_percentage"] = float(mq["weekly_used_pct"])
    rst = parse_ts(mq.get("weekly_resets_at"))
    wd = mq.get("weekly_reset_weekday")
    if (not rst or rst <= now_dt) and wd in WEEKDAYS:
        nxt = next_weekly_reset(WEEKDAYS[wd], mq.get("weekly_reset_hour_utc") or 0, now_dt)
        if rst and rst <= now_dt:
            week.pop("used_percentage", None)  # 登記的用量屬於已過去的那一週，不沿用
        rst = nxt
    if rst:
        week["resets_at"] = int(rst.timestamp())
    if not week:
        return None
    snap = {"seven_day": week, "source": "manual"}
    if isinstance(mq.get("five_hour_used_pct"), (int, float)):
        five = {"used_percentage": float(mq["five_hour_used_pct"])}
        f_rst = parse_ts(mq.get("five_hour_resets_at"))
        if f_rst:
            five["resets_at"] = int(f_rst.timestamp())
        snap["five_hour"] = five
    rec = parse_ts(mq.get("recorded_at"))
    snap["recorded_at"] = int(rec.timestamp()) if rec else None
    return snap


def set_claude_quota(state, instance, *, weekly_used=None, weekly_resets_at=None, weekday=None, hour_utc=None,
                     five_hour_used=None, five_hour_resets_at=None, clear=False, now=None):
    """登記（或清除）一個 Claude 實例的剩餘額度與重置日，寫進 pool-state.json。不碰任何 token。"""
    now_dt = utc_now(now)
    if clear:
        with state_lock(state):
            doc = load_state(state)
            acc = _acct(doc, instance)
            acc.pop("claude_quota", None)
            save_state(state, doc, now_dt)
            return doc, f"已清除 {instance} 的手動額度登記"
    for name, val in (("weekly_used", weekly_used), ("five_hour_used", five_hour_used)):
        if val is not None and not (0 <= float(val) <= 100):
            raise ValueError(f"{name} 要在 0 到 100 之間")
    if weekday is not None and weekday not in WEEKDAYS:
        raise ValueError(f"weekday 要是 {'、'.join(WEEKDAYS)} 其中之一")
    if hour_utc is not None and not (0 <= int(hour_utc) <= 23):
        raise ValueError("hour_utc 要在 0 到 23 之間")
    rst = None
    if weekly_resets_at is not None:
        rst = parse_ts(weekly_resets_at)
        if not rst:
            raise ValueError("weekly_resets_at 讀不懂（要 ISO8601 或 unix timestamp）")
    f_rst = None
    if five_hour_resets_at is not None:
        f_rst = parse_ts(five_hour_resets_at)
        if not f_rst:
            raise ValueError("five_hour_resets_at 讀不懂")
    with state_lock(state):
        doc = load_state(state)
        acc = _acct(doc, instance)
        mq = dict(acc.get("claude_quota") or {})
        if weekly_used is not None:
            mq["weekly_used_pct"] = round(float(weekly_used), 1)
        if rst is not None:
            mq["weekly_resets_at"] = iso_utc(rst)
        if weekday is not None:
            mq["weekly_reset_weekday"] = weekday
            mq["weekly_reset_hour_utc"] = int(hour_utc or 0)
        if five_hour_used is not None:
            mq["five_hour_used_pct"] = round(float(five_hour_used), 1)
        if f_rst is not None:
            mq["five_hour_resets_at"] = iso_utc(f_rst)
        mq["recorded_at"] = iso_utc(now_dt)
        acc["claude_quota"] = mq
        save_state(state, doc, now_dt)
        return doc, f"已登記 {instance} 的額度：{json.dumps(mq, ensure_ascii=False)}"


def _pick_snapshot(cands, now_ts):
    """多個來源（狀態列、T3 快取、手動登記）挑一個：週重置還沒過、紀錄時間最新的優先；手動登記只在其他都沒有時用。"""
    live = []
    for snap in cands:
        if not snap:
            continue
        w = snap.get("seven_day") or {}
        rst = w.get("resets_at")
        expired = isinstance(rst, (int, float)) and rst <= now_ts
        live.append((0 if not expired else 1, 1 if snap.get("source") == "manual" else 0, -(snap.get("recorded_at") or 0), snap))
    if not live:
        return None
    live.sort(key=lambda t: t[:3])
    return live[0][3]


def claude_quotas(state, rows, mine=None, threshold=80, home=None, t3_raw=None, now=None, state_doc=None,
                  driver="claudeAgent"):
    """全部 Claude 實例（含三個設定目錄）的額度快照列表；driver="codex" 時改看 Codex 實例（codex_quotas）。
    來源依序：Claude Code 狀態列快照（dispatch.py statusline，只有 Claude）、T3 Code 的供應商快取（~/.t3/caches/<id>.json，
    在 T3 裡跑不會觸發狀態列時靠它）、使用者手動登記（set-claude-quota）。同時有多個時取最新的。"""
    now_dt = utc_now(now)
    now_ts = now_dt.timestamp()
    is_claude = driver == "claudeAgent"
    snaps = load_claude_snapshots(state) if is_claude else {}
    dirs = claude_instance_dirs(home, mine, t3_raw) if is_claude else {}
    doc = state_doc if state_doc is not None else load_state(state)
    none_why = ("沒有快照：狀態列、T3 快取（~/.t3/caches）都沒有，也沒手動登記（account_pool.py set-claude-quota）" if is_claude
                else "沒有快照：T3 快取（~/.t3/caches/<實例>.json 的 usageLimits.windows）沒有週視窗，也沒手動登記")
    out = []
    import accounts as _accounts_mod
    for r in rows:
        if r.get("driver") != driver:
            continue
        iid = r["id"]
        cdir = dirs.get(iid)
        sl = snaps.get(norm_dir(cdir)) if cdir else None
        sl_snap = dict(sl[1], source="statusline") if sl else None
        t3_snap = t3_usage_snapshot(iid, home)
        man_snap = manual_claude_snapshot(doc, iid, now_dt)
        if r.get("in_t3") is False:
            end_dt = _accounts_mod.access_end(r)
            if end_dt is not None and end_dt <= now_dt:
                continue  # 已退訂到期且已從 T3 移除的舊實例，不在日常額度列表重複顯示
            if is_claude and iid != "claudeAgent" and cdir is None and t3_snap is None and man_snap is None:
                continue  # 已從 T3 移除、無獨立設定目錄也無快照的孤兒副實例
            if not is_claude and t3_snap is None and man_snap is None:
                continue
        picked = _pick_snapshot([sl_snap, t3_snap, man_snap], now_ts)
        hit = (None, picked) if picked else None
        base = {
            "instance": iid,
            "account": r.get("account") or r.get("label") or iid,
            "config_dir": str(cdir) if cdir else None,
            "enabled": r.get("enabled", True) is not False,
            "auto": bool(r["auto"][0]) if isinstance(r.get("auto"), (tuple, list)) and r["auto"] else False,
            "threshold": threshold,
            "status": "unknown",
            "five_hour_used_pct": None,
            "five_hour_remaining_pct": None,
            "five_hour_resets_at": None,
            "weekly_used_pct": None,
            "weekly_remaining_pct": None,
            "weekly_resets_at": None,
            "over_threshold": None,
            "age_hours": None,
            "source": None,
            "driver": driver,
            "why": none_why,
        }
        if not hit:
            out.append(base)
            continue
        _, snap = hit
        base["source"] = snap.get("source")
        week = snap.get("seven_day") or {}
        five = snap.get("five_hour") or {}
        rec_ts = snap.get("recorded_at")
        age_h = round(max(0.0, (now_ts - rec_ts) / 3600.0), 1) if isinstance(rec_ts, (int, float)) else None
        base["age_hours"] = age_h
        w_reset = parse_ts(week.get("resets_at"))
        f_reset = parse_ts(five.get("resets_at"))
        if w_reset:
            base["weekly_resets_at"] = iso_utc(w_reset)
        if f_reset:
            base["five_hour_resets_at"] = iso_utc(f_reset)
        if "used_percentage" in five:
            f_used = round(float(five["used_percentage"]), 1)
            base["five_hour_used_pct"] = f_used
            base["five_hour_remaining_pct"] = round(max(0.0, 100.0 - f_used), 1)
        if "used_percentage" in week:
            w_used = round(float(week["used_percentage"]), 1)
            base["weekly_used_pct"] = w_used
            base["weekly_remaining_pct"] = round(max(0.0, 100.0 - w_used), 1)
            base["over_threshold"] = w_used >= threshold
        if "used_percentage" not in week:
            out.append(base)
            continue
        if w_reset and w_reset <= now_dt:
            # 保留上次讀到的數字當參考但標 stale（不歸零也不當成 100%）
            base["status"] = "stale"
            base["over_threshold"] = None
            base["why"] = "快照的這一週已過重置時間，等待新快照（數值為舊資料，不當成 0% 或 100%）"
        elif age_h is not None and age_h > CLAUDE_STALE_HOURS:
            base["status"] = "stale"
            base["why"] = f"快照是 {age_h} 小時前的（舊資料，實際用量可能更高）"
        else:
            base["status"] = "ok"
            base["why"] = None
        out.append(base)
    return out


def codex_quotas(state, rows, mine=None, threshold=80, home=None, now=None, state_doc=None):
    """Codex（GPT）實例的 5 小時（session）與週（weekly）額度：只讀 T3 快取的 usageLimits.windows 與手動登記。"""
    return claude_quotas(state, rows, mine, threshold, home=home, now=now, state_doc=state_doc, driver="codex")


def depleted_instances(*selections):
    """select_claude_instance 結果裡額度已見底（5 小時或每週用量 100%）的實例 → 原因；給 dispatch.resolved 的派工資格篩選用。"""
    out = {}
    for sel in selections:
        for c in (sel or {}).get("candidates") or []:
            if c.get("depleted"):
                out[c["instance"]] = c.get("depleted_why") or "快照顯示額度已見底"
    return out


# ---------- Claude 多帳號選擇器（weekly-first＋黏著＋防震盪） ----------

def select_claude_instance(rows, mine, quotas, state_doc, *, strategy=None, now=None, persist_state=None,
                           driver="claudeAgent"):
    """依策略從允許自動挑（auto_select）且沒被狀態檔擋住的 Claude 實例挑出推薦順序；driver="codex" 時挑 Codex 實例
    （同一套 weekly-first，黏著狀態分開記）。只在工作包邊界挑，同一條對話不中途換。"""
    import accounts
    now_dt = utc_now(now)
    qmap = {q["instance"]: q for q in quotas}
    order = {iid: idx for idx, iid in enumerate(((mine or {}).get("instances") or {}).keys())}
    cands = []
    for r in rows:
        if r.get("driver") != driver:
            continue
        iid = r["id"]
        sel_ok, sel_why = accounts.can_auto(r, "auto_select", now=now_dt)
        blk, blk_why, _blk_code = is_blocked(state_doc, iid, driver=driver, now=now_dt)
        q = qmap.get(iid) or {}
        w_rem = q.get("weekly_remaining_pct") if q.get("status") in ("ok", "stale") else None
        h_rem = q.get("five_hour_remaining_pct") if q.get("status") == "ok" else None
        f_reset = parse_ts(q.get("five_hour_resets_at"))
        w_reset = parse_ts(q.get("weekly_resets_at"))
        if f_reset and f_reset <= now_dt:
            h_rem = None  # 5 小時窗口已過，不算見底
        if w_reset and w_reset <= now_dt:
            w_rem = None
        if q.get("status") == "stale" and w_reset is None:
            w_rem = None  # 無重置時間之過期快照無法確認是否仍在同週視窗，不得永久鎖死為見底（修 P-10）
        h_out, w_out = h_rem is not None and h_rem <= 0, w_rem is not None and w_rem <= 0
        depleted = h_out or w_out
        depleted_why = None
        if depleted:  # 派工資格篩選（dispatch.resolved 的 depleted）也照這個擋，主路由與審查都不派
            parts = ([f"5 小時額度已見底（重置 {fmt_local(f_reset)}）" if f_reset else "5 小時額度已見底"] if h_out else []) + (
                [f"每週額度已見底（重置 {fmt_local(w_reset)}）" if w_reset else "每週額度已見底"] if w_out else [])
            depleted_why = "快照顯示" + "、".join(parts)
        end = accounts.access_end(r)  # profile 的 access_ends：訂閱到期後額度整個作廢
        if end is not None and end <= now_dt:
            sel_ok, sel_why = False, f"訂閱已到期（access_ends {fmt_local(end)}）"
        eligible = sel_ok and not blk and not depleted
        if not sel_ok:
            why = sel_why
        elif blk:
            why = blk_why
        elif depleted:
            why = depleted_why
        elif q.get("status") == "ok" and w_rem is not None:
            reset_part = f"，週重置 {fmt_local(w_reset)}" if w_reset else ""
            why = f"週剩 {w_rem:.0f}%" + (f"、5h 剩 {h_rem:.0f}%" if h_rem is not None else "") + reset_part
        elif q.get("status") == "stale":
            why = f"舊快照（{q.get('why')}）"
        else:
            why = "尚無額度快照（照 profile 順序）"
        ends_first = end is not None and end > now_dt and (w_reset is None or w_reset <= now_dt or end < w_reset)
        eff_reset = end if ends_first else w_reset  # 額度實際作廢的時刻：週重置與訂閱到期取早的
        expiring = bool(eligible and eff_reset and eff_reset > now_dt
                        and (eff_reset - now_dt).total_seconds() < EXPIRING_SOON_SEC)
        if expiring and ends_first:
            why = f"訂閱 {fmt_local(end)} 到期，剩 {fmt_remain(end, now_dt)}（< 48 小時，到期前先燒完）；" + why
        elif expiring:
            why = f"距週重置剩 {fmt_remain(w_reset, now_dt)}（< 48 小時，快過期的額度先燒完）；" + why
        cands.append({
            "instance": iid, "account": r.get("account") or r.get("label") or iid,
            "eligible": eligible, "w_rem": w_rem, "h_rem": h_rem, "expiring_soon": expiring,
            "w_reset_ts": eff_reset.timestamp() if eff_reset else None,
            "has_fresh": q.get("status") == "ok" and w_rem is not None,
            "order": order.get(iid, 999), "why": why, "depleted": depleted, "depleted_why": depleted_why,
        })

    elig = [c for c in cands if c["eligible"]]
    strat = strategy or (mine or {}).get("account_strategy") or ("weekly-first" if len(elig) > 1 else "sticky")
    if strat not in ACCOUNT_STRATEGIES:
        strat = "weekly-first"
    if not elig:
        vendor = "Claude" if driver == "claudeAgent" else "Codex"
        return {"chosen": None, "strategy": strat, "reason": f"沒有可自動挑的 {vendor} 實例", "ordered": [], "candidates": cands}

    def sort_key(c):
        if strat == "priority":
            return (c["order"],)
        if strat == "least-used":
            return (0 if c["w_rem"] is not None else 1, -(c["w_rem"] or -1.0), c["order"])
        if strat == "weekly-first":
            # 第一優先：48 小時內就要重置、還沒用完的帳號（快過期的額度先燒完），最快重置的排最前；
            # 其次有新鮮額度且有重置時間者：最快重置排最前，次看剩餘多寡；未知快照排在後面照 profile 順序
            return (
                0 if c["expiring_soon"] else (1 if (c["has_fresh"] and c["w_reset_ts"] is not None) else (2 if c["has_fresh"] else 3)),
                c["w_reset_ts"] if c["w_reset_ts"] is not None else float("inf"),
                -(c["w_rem"] or -1.0),
                c["order"],
            )
        return (c["order"],)

    ranked = sorted(elig, key=sort_key)
    best = ranked[0]
    sticky = ((state_doc or {}).get("sticky") or {}).get(driver) or {}
    cur = next((c for c in elig if c["instance"] == sticky.get("instance")), None)
    chosen = best
    reason = f"策略 {strat}：{best['why']}"

    if cur:
        cur_ok = (cur["w_rem"] is None or cur["w_rem"] > HEADROOM_FLOOR_PP) and (cur["h_rem"] is None or cur["h_rem"] > HEADROOM_FLOOR_PP)
        sw = parse_ts(sticky.get("switched_at"))
        within_cd = sw is not None and (now_dt - sw).total_seconds() < SWITCH_COOLDOWN_SEC
        if strat == "sticky":
            chosen, reason = cur, f"策略 sticky：維持黏著 {cur['instance']}（{cur['why']}）"
        elif cur["instance"] == best["instance"]:
            chosen, reason = cur, f"策略 {strat}：維持 {cur['instance']}（{cur['why']}）"
        elif strat == "weekly-first" and best["expiring_soon"] and not cur["expiring_soon"]:
            # 快過期優先壓過防震盪：原帳號的額度下週還在，best 的不燒就作廢
            chosen, reason = best, f"策略 weekly-first：{best['instance']} 快重置優先（{best['why']}），不受防震盪綁住"
        elif cur_ok and within_cd:
            chosen = cur
            reason = f"防震盪冷卻中（距上次切換不到 {SWITCH_COOLDOWN_SEC // 60} 分鐘）：維持 {cur['instance']}"
        elif strat == "priority":
            # priority 策略明確要求依 profile 順位優先：已過 5 分鐘切換冷卻後直接切回最高順位 best，不受遲滯或無快照黏著鎖死（修 P-06）
            pass
        elif cur_ok and best["w_rem"] is not None and cur["w_rem"] is not None:
            gap = best["w_rem"] - cur["w_rem"]
            earlier = (strat == "weekly-first" and best["w_reset_ts"] is not None and cur["w_reset_ts"] is not None
                       and (cur["w_reset_ts"] - best["w_reset_ts"]) >= WEEKLY_EARLIER_SEC)
            if not earlier and gap <= HYSTERESIS_PP:
                chosen = cur
                reason = f"防震盪遲滯（{best['instance']} 只領先 {gap:.1f} 個百分點，門檻 > {HYSTERESIS_PP:.0f}）：維持 {cur['instance']}"
        elif cur_ok and not best["has_fresh"]:
            chosen, reason = cur, f"候選無新鮮額度快照：維持黏著 {cur['instance']}"

    ordered = [chosen["instance"]] + [c["instance"] for c in ranked if c["instance"] != chosen["instance"]]
    if persist_state is not None and chosen["instance"] != sticky.get("instance"):
        with state_lock(persist_state):
            doc = load_state(persist_state)
            doc.setdefault("sticky", {})[driver] = {"instance": chosen["instance"], "switched_at": iso_utc(now_dt), "reason": reason}
            save_state(persist_state, doc, now_dt)
    return {"chosen": chosen["instance"], "strategy": strat, "reason": reason, "ordered": ordered, "candidates": cands}


# ---------- 第二意見看額度到期（dispatch-policy 的 second_opinion_burn） ----------

def burn_candidates(rows, mine, quotas, state_doc, *, within_hours=None, min_remaining_pct=20.0,
                    forced=(), now=None, home=None):
    """每家（driver）值得先燒的帳號：距週重置不到 within_hours、週剩 >= min_remaining_pct、可自動派、沒被狀態檔擋住。
    Claude 讀 claude_quotas、Codex 讀 codex_quotas（呼叫端把兩家的 quotas 合在一起傳，跟 weekly-first 同一個來源）；
    Antigravity 讀 effective_agy_quota 的各額度桶。
    forced：使用者明說要燒的實例，不看門檻直接列入（仍要可自動派、沒被擋）。
    回傳 {driver: [{instance, weekly_remaining_pct, weekly_resets_at, bucket, forced, why}]}。"""
    import accounts
    now_dt = utc_now(now)
    window = (within_hours if within_hours is not None else EXPIRING_SOON_SEC / 3600) * 3600
    forced = set(forced or ())
    qmap = {q["instance"]: q for q in quotas or []}
    classes = {iid: list((spec or {}).get("classes") or []) for iid, spec in (((mine or {}).get("instances")) or {}).items()}
    out = {}

    def consider(driver, iid, bucket, rem, rst, end=None):
        is_forced = iid in forced
        ends_first = end is not None and end > now_dt and (rst is None or rst <= now_dt or end < rst)
        if ends_first:
            rst = end  # 訂閱比週重置先到：額度在到期那一刻作廢
        hit = (rem is not None and rem >= min_remaining_pct and rst is not None and rst > now_dt
               and (rst - now_dt).total_seconds() < window)
        if ends_first and rem is None and (rst - now_dt).total_seconds() < window:
            hit = True  # 沒有額度快照，但訂閱快到期：照樣先燒
        if not (hit or is_forced):
            return
        if rem is not None and rem <= 0:
            return
        if ends_first:
            why = (f"週剩 {rem:.0f}%、" if rem is not None else "") + f"訂閱 {fmt_local(rst)} 到期（剩 {fmt_remain(rst, now_dt)}）"
        elif rst is not None and rst > now_dt:
            why = f"週剩 {rem:.0f}%、{fmt_remain(rst, now_dt)}後重置（{fmt_local(rst)}）" if rem is not None else f"{fmt_local(rst)} 重置"
        else:
            why = "沒有額度快照"
        if is_forced:
            why = "使用者指定要燒；" + why
        out.setdefault(driver, []).append({"instance": iid, "weekly_remaining_pct": rem,
                                           "weekly_resets_at": iso_utc(rst) if rst else None,
                                           "bucket": bucket, "forced": is_forced, "why": why})

    for r in rows or []:
        iid, drv = r.get("id"), r.get("driver")
        if drv not in ("claudeAgent", "codex", "antigravity") or not classes.get(iid):
            continue
        if not accounts.can_auto(r, "auto_dispatch", now=now_dt)[0]:
            continue
        end = accounts.access_end(r)
        if end is not None and end <= now_dt:
            continue  # 訂閱已到期
        if drv in QUOTA_DRIVERS:
            if is_blocked(state_doc, iid, driver=drv, now=now_dt)[0]:
                continue
            q = qmap.get(iid) or {}
            fresh = q.get("status") == "ok"
            consider(drv, iid, "claude" if drv == "claudeAgent" else "codex", q.get("weekly_remaining_pct") if fresh else None,
                     parse_ts(q.get("weekly_resets_at")) if fresh else None, end)
        else:
            acc = ((state_doc or {}).get("accounts") or {}).get(iid)
            q = effective_agy_quota(acc, iid, home)
            buckets = list(((q or {}).get("buckets") or {}).keys()) or [None]
            for b in buckets:
                check_buckets = (b, "gemini") if b in ("argon", "carbon") else (b or "default",)
                if any(is_blocked(state_doc, iid, driver=drv, bucket=cb, now=now_dt)[0] for cb in check_buckets):
                    continue
                st = _agy_bucket_status(q, b, now_dt) if b else None
                ok = st and not st["stale"] and not st["weekly_reset_passed"]
                consider(drv, iid, b, st["weekly_remaining_pct"] if ok else None,
                         parse_ts(st["weekly_resets_at"]) if ok else None, end)
    for lst in out.values():
        lst.sort(key=lambda c: (parse_ts(c["weekly_resets_at"]).timestamp() if parse_ts(c["weekly_resets_at"]) else float("inf")))
    return out


# ---------- 額度用完接手順序（提案第四節 D1/D2） ----------

def t3_agy_quota(iid, home=None):
    """T3 Code 的供應商快取 ~/.t3/caches/<實例 id>.json 裡的 usageLimits：T3 會替每個登入的 Antigravity 帳號查額度，
    agy CLI 只看得到它自己登入的那一個帳號，所以多帳號以這份為主。
    2026-11-26 實測 windows 的 id：gemini-5h、gemini-weekly、3p-5h、3p-weekly、gemini-argon-wtu-weekly，
    欄位 usedPercent、resetsAt（視窗還沒開始時沒有）、checkedAt。只解析頂層的 usageLimits（t3_cache_usage_limits），
    auth 等其他欄位不解碼、不回傳。回傳跟 pool-state 的 quota 同形狀的 dict；沒有就 None。"""
    lim = _t3_cache_limits(iid, home)
    if lim is None:
        return None
    buckets = {}
    for w in lim["windows"]:
        if not isinstance(w, dict):
            continue
        wid = str(w.get("id") or "").lower()
        used = w.get("usedPercent")
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            continue
        if wid.endswith("-weekly"):
            prefix = "weekly"
        elif wid.endswith("-5h"):
            prefix = "five_hour"
        else:
            continue  # 「Reported quota」這類沒有視窗長度的舊格式不硬猜
        key = ("argon" if "argon" in wid else "3p" if wid.startswith("3p") else
               "gemini" if wid.startswith("gemini") else None)
        if key is None:
            continue
        ent = buckets.setdefault(key, {})
        ent[f"{prefix}_remaining_pct"] = round(max(0.0, 100.0 - float(used)), 1)
        rst = parse_ts(w.get("resetsAt"))
        if rst:
            ent[f"{prefix}_resets_at"] = iso_utc(rst)
    if not buckets:
        return None
    chk = parse_ts(lim.get("checkedAt"))
    ts = iso_utc(chk) if chk else None
    return {"source": "t3_cache", "fetched_at": ts, "checked_at": ts, "stale": False, "error": None, "buckets": buckets}


def deskcat_config_dir(home=None):
    # Explicit homes (tests and isolated installs) never read the active Windows user's data.
    # APPDATA 也要落在這個家目錄底下才採用：homes.isolated_environ 換了 USERPROFILE 卻保留宿主的 APPDATA，
    # 只比 home == Path.home() 會穿透讀到宿主的 DeskCat（PR #48 第 2 輪審查）。
    import homes
    home = Path(home) if home is not None else Path.home()
    appdata = os.environ.get("APPDATA") if home == Path.home() else None
    if appdata and not homes.canonical(Path(appdata)).is_relative_to(homes.canonical(home)):
        appdata = None
    return (Path(appdata) if appdata else home / ".config") / "t3-deskcat"


def deskcat_agy_snapshot(home=None):
    path = deskcat_config_dir(home) / "quota_v1.json"
    try:
        if path.stat().st_size > 4 * 1024 * 1024:
            return {}
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict) or doc.get("schemaVersion") != 1 or not isinstance(doc.get("accounts"), list):
        return {}
    return {
        acc["bindings"]["t3InstanceId"]: acc
        for acc in doc["accounts"]
        if isinstance(acc, dict) and acc.get("provider") == "antigravity"
        and isinstance(acc.get("bindings"), dict) and isinstance(acc["bindings"].get("t3InstanceId"), str)
        and acc.get("accountId") == "ag:" + acc["bindings"]["t3InstanceId"]
    }


def _deskcat_agy_quota(acc):
    buckets = {}
    windows = acc.get("windows")
    for w in windows if isinstance(windows, list) else []:
        if not isinstance(w, dict):
            continue
        remaining = w.get("remainingPercent")
        span = {"5h": "five_hour", "weekly": "weekly"}.get(str(w.get("span")))
        family = w.get("family")
        if family not in ("gemini", "argon", "3p") or not span or type(remaining) not in (int, float) or not 0 <= remaining <= 100:
            continue
        bucket = buckets.setdefault(family, {})
        bucket[f"{span}_remaining_pct"] = remaining
        reset = parse_ts(w.get("resetsAt"))
        if reset:
            bucket[f"{span}_resets_at"] = iso_utc(reset)
    ts = parse_ts(acc.get("updatedAt")) if buckets else None
    return {
        "source": "deskcat" if buckets else None,
        "fetched_at": iso_utc(ts) if ts else None,
        "stale": acc.get("stale", True) is not False,
        "error": "尚未取得額度" if not buckets else None,
        "buckets": buckets,
        "connected": acc.get("agyConnected") is True,
    }


def effective_agy_quota(acc, iid, home=None, *, shared=None):
    """一個 Antigravity 帳號實際採用的額度：DeskCat 有實際桶別數字時優先採用；
    DeskCat 沒有條目或條目無有效窗口（windows=[]）時，退回本機來源（pool-state 的 agy /usage 與 T3 快取取查詢時間較新者），
    並保留 DeskCat 提供的 connected 連結狀態，避免戰情台將已連結帳號誤顯為未連結。
    兩邊都沒有數字時，回傳本機 pool-state 那份（合併 connected）或 DeskCat 空條目，再沒有就 None。"""
    shared = deskcat_agy_snapshot(home) if shared is None else shared
    dc_quota = _deskcat_agy_quota(shared[iid]) if iid in shared else None
    if dc_quota and dc_quota.get("buckets"):
        return dc_quota
    own = acc.get("quota") if isinstance(acc, dict) and isinstance(acc.get("quota"), dict) else None
    cands = [q for q in (own, t3_agy_quota(iid, home)) if q and q.get("buckets")]
    if not cands:
        chosen = own if own is not None else dc_quota
    else:
        floor = parse_ts(0)
        chosen = max(cands, key=lambda q: parse_ts(q.get("fetched_at")) or floor)
    if chosen is not None and dc_quota is not None and chosen is not dc_quota:
        return {**chosen, "connected": dc_quota.get("connected") is True}
    return chosen


def _agy_bucket_status(q, bucket_key, now_dt):
    """檢視一個 Antigravity 帳號（effective_agy_quota 選出的那份額度）的單一額度桶狀態。"""
    if not isinstance(q, dict):
        return None
    b = (q.get("buckets") or {}).get(bucket_key)
    if not isinstance(b, dict):
        return None
    fetched = parse_ts(q.get("fetched_at"))
    age_sec = max(0.0, (now_dt - fetched).total_seconds()) if fetched else None
    age_h = round(age_sec / 3600.0, 1) if age_sec is not None else None
    # 用未四捨五入的秒數判斷過期（修 121 分鐘／24h01m 邊界）；沒有查詢時間一律當舊資料，不能判定見底
    stale = fetched is None or bool(q.get("stale")) or (age_sec is not None and age_sec > AGY_STALE_HOURS * 3600)
    t3_cache_expired = q.get("source") == "t3_cache" and (fetched is None or (age_sec is not None and age_sec > T3_CACHE_STALE_HOURS * 3600))
    f_rem, w_rem = b.get("five_hour_remaining_pct"), b.get("weekly_remaining_pct")
    f_rst, w_rst = parse_ts(b.get("five_hour_resets_at")), parse_ts(b.get("weekly_resets_at"))
    # 重置後要等新觀測才知道目前餘額。
    f_passed = bool(f_rst and f_rst <= now_dt)
    w_passed = bool(w_rst and w_rst <= now_dt)
    parts = []
    if f_passed:
        parts.append("5h 已重置")
    elif f_rem is not None:
        parts.append(f"5h 剩 {f_rem:.0f}%" + (f"（{fmt_local(f_rst)} 重置）" if f_rst else ""))
    if w_passed:
        parts.append("週已重置")
    elif w_rem is not None:
        parts.append(f"週剩 {w_rem:.0f}%" + (f"（{fmt_local(w_rst)} 重置）" if w_rst else ""))
    if t3_cache_expired:
        parts.append("T3 快取已過期（T3 自 2026-11-25 起停寫 Antigravity 額度，數字不代表現況）"
                     + (f"，{age_h:.0f} 小時前" if age_h is not None else "，沒有查詢時間"))
    elif stale:
        parts.append(f"{age_h:.0f} 小時前的資料" if age_h is not None else "舊資料（沒有查詢時間）")
    fresh_zero = (not stale) and ((f_rem is not None and f_rem <= 0 and not f_passed)
                                  or (w_rem is not None and w_rem <= 0 and not w_passed))
    # 舊觀測但已見底：剩餘只會在重置時回升，所以「0% 且重置時間已知、尚未到」即使過期仍算見底。沒有重置時間的舊 0% 不能推斷，仍是 unknown。
    stale_zero = stale and ((f_rem is not None and f_rem <= 0 and f_rst is not None and not f_passed)
                            or (w_rem is not None and w_rem <= 0 and w_rst is not None and not w_passed))
    exhausted = fresh_zero or stale_zero
    has_numbers = any(v is not None for v in (f_rem, w_rem))
    quota_state = ("known_exhausted" if exhausted else "unknown" if stale or f_passed or w_passed or not has_numbers else "known_available")
    # 觀測之後已跨過某個視窗的重置：舊數字不代表現況，顯示待更新直到有新觀測
    pending_refresh = f_passed or w_passed
    if pending_refresh:
        parts.append("跨過重置時間，待更新")
    return {"text": "、".join(parts), "stale": stale, "exhausted": exhausted, "quota_state": quota_state,
            "source": q.get("source"), "age_hours": age_h, "observed_at": q.get("fetched_at"),
            "pending_refresh": pending_refresh,
            "five_hour_remaining_pct": f_rem, "weekly_remaining_pct": w_rem,
            "five_hour_reset_passed": f_passed, "weekly_reset_passed": w_passed,
            "five_hour_resets_at": b.get("five_hour_resets_at"), "weekly_resets_at": b.get("weekly_resets_at")}


def agy_last_rejection(state_doc, iid, now_dt):
    """被動拒絕事件：pool-state 冷卻紀錄裡最近一筆 quota_exhausted（由 record-error 寫入，例如 T3 回報的
    Individual quota reached）。不探測供應商。沒有就 None。bucket 為 None 表示訊息沒標桶、範圍待確認。"""
    acc = ((state_doc or {}).get("accounts") or {}).get(iid)
    best = None
    for b, cd in ((acc or {}).get("cooldowns") or {}).items() if isinstance(acc, dict) else ():
        if not isinstance(cd, dict) or cd.get("kind") != "quota_exhausted":
            continue
        at = parse_ts(cd.get("since"))
        if at is None or (best is not None and at <= best[0]):
            continue
        best = (at, b, cd)
    if best is None:
        return None
    at, b, cd = best
    until = parse_ts(cd.get("until"))
    unconfirmed = b == "default" or cd.get("scope") == "unconfirmed"
    return {
        "at": iso_utc(at),
        "resets_at": iso_utc(until) if until else None,
        "resets_at_source": cd.get("resets_at_source"),
        "bucket": None if unconfirmed else b,
        "scope": "unconfirmed" if unconfirmed else "bucket",
        "active": bool(until and until > now_dt),
        "reason": cd.get("reason"),
        **{key: cd[key] for key in ("source", "model") if cd.get(key)},
    }


def _is_inactive_row(row):
    """已在 T3 停用或下線且不可自動派工的實例（例如已停用的舊帳號）。"""
    if not isinstance(row, dict):
        return False
    auto_flag = bool(row["auto"][0]) if isinstance(row.get("auto"), (tuple, list)) and row["auto"] else False
    if auto_flag:
        return False
    return row.get("enabled") is False or row.get("in_t3") is False


def _is_3p_excluded(mine):
    """個人層 exclude_models 是否已明確排除 Antigravity 3p 桶的 Claude Opus 模型（且未以 include_models 加回）。"""
    if not isinstance(mine, dict):
        return False
    excl = {norm_model(m) for m in (mine.get("exclude_models") or []) if isinstance(m, str)}
    incl = {norm_model(m) for m in (mine.get("include_models") or []) if isinstance(m, str)}
    return "claude-opus-5-5" in excl and "claude-opus-5-5" not in incl


def _agy_registered_buckets(pol, mine, iid, rates):
    """只依實例登記與 profile 模型篩選計算各桶是否已登記（不受冷卻／暫時阻斷影響）。"""
    import accounts

    instance = (((mine or {}).get("instances") or {}).get(iid) or {})
    classes = (pol or {}).get("model_classes") or {}
    registered = [classes[c]["model"] for c in instance.get("classes") or []
                  if c in classes and classes[c].get("driver") == "antigravity" and classes[c].get("model")]
    roles = accounts.role_models(pol, "antigravity")
    buckets = {"gemini": [], "3p": [], "argon": []}
    for model in dict.fromkeys(registered):
        bucket = bucket_of("antigravity", model)
        if bucket == "3p" and model != (classes.get("antigravity-opus") or {}).get("model"):
            continue
        status, _ = accounts.model_status(model, registered, mine, rates, roles, driver="antigravity")
        if status == "keep":
            buckets[bucket].append(model)
    return buckets


def _agy_dispatch_models(pol, mine, iid, state_doc, now_dt, rates, *, home=None):
    import accounts

    reg = _agy_registered_buckets(pol, mine, iid, rates)
    catalog = accounts.cached_model_ids(iid, home=home) if reg.get("gemini") else set()
    out = {}
    for bk, ms in reg.items():
        if bk == "gemini" and catalog:
            ms = [m for m in ms if accounts.norm(m) in catalog]
        out[bk] = [m for m in ms if not is_blocked(state_doc, iid, driver="antigravity", model=m, now=now_dt)[0]]
    return out


GEMINI_IMPORTANT = frozenset({"high", "higher", "verify", "architecture"})


def gemini_budget(status, level, pending=()):
    """評估單一 Gemini 帳號。預留是規劃值（週、5h 百分點），不寫回供應商用量。"""
    def estimate(task_level):
        return (3, 9) if task_level in GEMINI_IMPORTANT else (1, 3)

    st = status or {}
    pending = list(pending)
    costs = [estimate(other) for other in pending]
    budget = estimate(level)
    remaining = []
    parts = []
    reason = ""
    stale = bool(st.get("stale"))
    for i, (key, label) in enumerate((("weekly", "週"), ("five_hour", "5h"))):
        raw = st.get(f"{key}_remaining_pct")
        reset_known = parse_ts(st.get(f"{key}_resets_at")) is not None
        # 過期快照缺 resets_at 時無法判斷是否已重置，維持未知以免永久鎖死（與 _agy_bucket_status 一致）。
        if raw is None or st.get(f"{key}_reset_passed") or (stale and not reset_known):
            parts.append(f"{label}未知")
            continue
        left = raw - sum(cost[i] for cost in costs)
        parts.append(f"{label}{raw:g}%")
        remaining.append(left)
        if left <= 5:
            reason = f"{label}可用 <= 5%，停止自動派工"
        elif not reason and left <= 15 and level not in GEMINI_IMPORTANT:
            reason = f"{label}可用 <= 15%，保留給重要任務"
        elif not reason and left < budget[i]:
            reason = f"{label}不足本次預估用量"
    low = min(remaining, default=None)
    band = 3 if low is None else 2 if low <= 15 else 1 if low <= 30 else 0
    text = "、".join(parts) + f"，待結 {len(costs)}，預估週/5h {budget[0]}/{budget[1]} 百分點"
    return {"blocked": reason, "band": band, "pending": len(costs), "text": text}


def _gemini_pending_levels(pol, *, state=None, home=None, pending=None):
    """統計各 Antigravity 實例在 gemini 桶中尚未結案的任務級別（與 dispatch._gemini_limits 口徑一致）。"""
    import dispatch
    import homes

    if pending is None:
        st_dir = Path(state) if state is not None else homes.state_dir_for(Path(home) if home is not None else Path.home())
        pending = dispatch.list_pending(st_dir)
    active = {}
    classes = (pol or {}).get("model_classes") or {}
    for row in pending or ():
        model = row.get("model") or (classes.get(row.get("class")) or {}).get("model")
        if str(model or "").startswith("gemini-"):
            active.setdefault(row.get("instance"), []).append(row.get("level"))
    return active


def _agy_bucket_dispatch_eval(row, state_doc, aq, bucket_key, now_dt, *, model=None, candidates=None, level="verify", pending=()):
    """顯示視圖（quota_view_data）與接手計畫（failover_plan）共用的 Antigravity 模型桶派工資格判定。
    正交回傳：quota_state（僅額度面）與 dispatch_allowed（自動派工資格，含帳號／桶阻斷與額度見底）。"""
    iid = row["id"]
    blk, why, code = is_blocked(state_doc, iid, driver="antigravity", model=model, bucket=bucket_key, now=now_dt)
    bstat = _agy_bucket_status(aq, bucket_key, now_dt)
    if blk and code == "quota_exhausted":
        q_state = "known_exhausted"
    else:
        q_state = (bstat or {}).get("quota_state") or "unknown"
    auto_ok = bool(row.get("auto", (False,))[0])
    # 僅自動帳號套用保留門檻；預設以 verify 評估整個桶是否仍可承接重要任務，避免 5–15% 保留區誤判整桶停派或剔除手動帳號。
    if bucket_key == "gemini" and auto_ok and not blk and q_state != "known_exhausted":
        reserve = gemini_budget(bstat, level, pending)["blocked"]
        if reserve:
            suffix = f"（{bstat['text']}）" if bstat and bstat.get("text") else ""
            blk, why, code = True, reserve + suffix, "quota_reserve"
    dispatch_allowed = auto_ok and (candidates is None or bool(candidates)) and (not blk) and (not bool(bstat and bstat.get("exhausted")))
    return {
        "blocked": blk,
        "blocked_reason": why,
        "blocked_code": code,
        "bucket_status": bstat,
        "quota_state": q_state,
        "dispatch_allowed": dispatch_allowed,
    }


def select_agy_instances(rows, mine, state_doc, *, bucket="gemini", now=None, home=None, shared=None, fresh_sec=None,
                         pending_by_instance=None):
    """Antigravity 同一額度桶的實例依 weekly-first 排序（N06：2026-12-04 預設 Pro 自動實例連撞 Gemini 額度後補上）。
    只在工作包邊界給排序，不中途換；不探測供應商，只讀 effective_agy_quota（DeskCat 優先，否則 agy /usage 與 T3 快取取較新者）。
    - 冷卻中（is_blocked，含 T3 拒絕投影）、額度見底（_agy_bucket_status.exhausted）、不能自動派的：不列入 ordered；
    - 第一優先：新鮮觀測、週重置（或訂閱到期）不到 48 小時、還沒用完 → 快到期的額度先燒完，最快到期排最前；
    - 其次：新鮮且有重置時間（最快重置排前、剩餘多的排前）→ 新鮮但沒有重置時間；
    - 觀測時間超過 fresh_sec（預設 AGY_RANK_FRESH_SEC）、標 stale、跨過重置待更新或沒有數字：視為未知，排在新鮮實例之後照 profile 順序。
    回傳 {bucket, chosen, ordered, reason, candidates}；沒有可派的實例時 chosen 是 None。"""
    import accounts
    now_dt = utc_now(now)
    fresh_sec = AGY_RANK_FRESH_SEC if fresh_sec is None else fresh_sec
    order = {iid: idx for idx, iid in enumerate(((mine or {}).get("instances") or {}).keys())}
    shared = deskcat_agy_snapshot(home) if shared is None else shared
    accs = (state_doc or {}).get("accounts") or {}
    cands = []
    for r in rows or []:
        if r.get("driver") != "antigravity":
            continue
        iid = r["id"]
        auto_ok, auto_why = accounts.can_auto(r, "auto_dispatch", now=now_dt)
        blk, blk_why, _code = is_blocked(state_doc, iid, driver="antigravity", bucket=bucket, now=now_dt)
        q = effective_agy_quota(accs.get(iid), iid, home, shared=shared)
        st = _agy_bucket_status(q, bucket, now_dt)
        observed = parse_ts((st or {}).get("observed_at"))
        age_sec = (now_dt - observed).total_seconds() if observed else None
        fresh = bool(st and not st["stale"] and not st["pending_refresh"] and st["quota_state"] == "known_available"
                     and age_sec is not None and 0 <= age_sec <= fresh_sec)
        w_rem = st["weekly_remaining_pct"] if fresh else None
        w_reset = parse_ts(st["weekly_resets_at"]) if fresh else None
        end = accounts.access_end(r)
        ends_first = fresh and end is not None and end > now_dt and (w_reset is None or end < w_reset)
        eff_reset = (end if ends_first else w_reset) if fresh else None
        exhausted = bool(st and st["exhausted"])
        reserve = gemini_budget(st, "verify", (pending_by_instance or {}).get(iid, ()))["blocked"] if bucket == "gemini" else ""
        eligible = auto_ok and not blk and not exhausted and not reserve
        expiring = bool(eligible and fresh and eff_reset and eff_reset > now_dt
                        and (eff_reset - now_dt).total_seconds() < EXPIRING_SOON_SEC
                        and (w_rem is None or w_rem > 0))
        if not auto_ok:
            why = auto_why
        elif blk:
            why = blk_why
        elif exhausted:
            why = f"額度見底（{st['text']}）"
        elif reserve:
            why = reserve
        elif fresh:
            why = (f"距重置剩 {fmt_remain(eff_reset, now_dt)}（< 48 小時，快到期的額度先燒完）；" if expiring else "") + (st["text"] or "有新鮮額度")
        elif st and age_sec is not None and age_sec > fresh_sec:
            why = f"額度觀測已 {int(age_sec // 60)} 分鐘（> {fresh_sec // 60} 分鐘），視為未知、排在新鮮快取之後"
        else:
            why = "尚無可用的額度觀測，視為未知（照 profile 順序）" + (f"；{st['text']}" if st and st["text"] else "")
        cands.append({"instance": iid, "eligible": eligible, "fresh": fresh, "expiring_soon": expiring,
                      "bucket_status": st,
                      "w_rem": w_rem, "w_reset_ts": eff_reset.timestamp() if eff_reset else None,
                      "age_sec": age_sec, "order": order.get(iid, 999), "why": why})

    def sort_key(c):
        return (
            0 if c["expiring_soon"] else (1 if (c["fresh"] and c["w_reset_ts"] is not None) else (2 if c["fresh"] else 3)),
            c["w_reset_ts"] if c["w_reset_ts"] is not None else float("inf"),
            -(c["w_rem"] if c["w_rem"] is not None else -1.0),
            c["order"],
        )

    ranked = sorted((c for c in cands if c["eligible"]), key=sort_key)
    if not ranked:
        return {"bucket": bucket, "chosen": None, "ordered": [], "reason": f"沒有可自動派的 Antigravity 實例（{bucket} 桶）",
                "candidates": cands}
    best = ranked[0]
    return {"bucket": bucket, "chosen": best["instance"], "ordered": [c["instance"] for c in ranked],
            "reason": f"策略 weekly-first（{bucket} 桶）：{best['instance']}（{best['why']}）", "candidates": cands}


def failover_plan(pol, mine, rows, state_doc, quotas, *, purpose="general", now=None, home=None, pending=None):
    """計算額度用完的接手順序（提案第四節 D1/D2）。
    purpose: 'general'、'cross_review_claude'（審 Claude 寫的東西時跳過換成 Claude）或 'cross_review_gemini'（審 Gemini 寫的東西時跳過換回 Gemini）。"""
    now_dt = utc_now(now)
    mode = (mine or {}).get("on_exhausted") or "prompt_manual_switch"
    if mode not in ON_EXHAUSTED_MODES:
        mode = "prompt_manual_switch"
    cross_review_claude = purpose == "cross_review_claude"
    cross_review_gemini = purpose == "cross_review_gemini"
    steps = []

    auto_agy = [r for r in rows if r["driver"] == "antigravity" and r["auto"][0]]
    manual_agy = [r for r in rows if r["driver"] == "antigravity" and r["usage_scope"] == "manual_only" and r.get("in_t3") is not False]
    paid_api = [r for r in rows if r["terms"].get("verdict") == "ok" and r["auto"][0]]

    # Step 1–2：自動派工 Antigravity 實例的兩個桶（Gemini Models → Claude & GPT 桶 Opus；agy 1.5.16 起 Argon 已併入 Gemini 大桶）
    import accounts
    rates = accounts.rates_index(Path(home) / ".t3" / "userdata" if home is not None else None)
    pend_map = _gemini_pending_levels(pol, home=home, pending=pending) if auto_agy else {}
    for r in auto_agy:
        iid = r["id"]
        aq = effective_agy_quota((state_doc or {}).get("accounts", {}).get(iid), iid, home)
        # 1. Gemini Models 桶（Neon、Hydrogen、Carbon、Orchestrator）
        models = _agy_dispatch_models(pol, mine, iid, state_doc, now_dt, rates, home=home)
        g_models, opus_models = models["gemini"], models["3p"]
        ev_g = _agy_bucket_dispatch_eval(r, state_doc, aq, "gemini", now_dt, candidates=g_models, pending=pend_map.get(iid, ()))
        bstat = ev_g["bucket_status"]
        if cross_review_gemini:
            steps.append({"step": 1, "stage": "antigravity_gemini", "instance": iid, "bucket": "gemini",
                          "models": g_models, "status": "skipped",
                          "why": "跨家審查 Gemini 寫的東西：跳過換回 Gemini，優先走 Claude 實例（有 Fable 用 Fable 5.2 high，沒有用 Opus xhigh）"})
        elif ev_g["blocked"]:
            steps.append({"step": 1, "stage": "antigravity_gemini", "instance": iid, "bucket": "gemini",
                          "models": g_models, "status": "skipped", "why": ev_g["blocked_reason"]})
        elif not g_models:
            steps.append({"step": 1, "stage": "antigravity_gemini", "instance": iid, "bucket": "gemini",
                          "models": [], "status": "skipped", "why": "沒有已登記且可用的 Gemini 模型"})
        elif not ev_g["dispatch_allowed"]:
            steps.append({"step": 1, "stage": "antigravity_gemini", "instance": iid, "bucket": "gemini",
                          "models": g_models, "status": "skipped",
                          "why": f"額度見底（{bstat['text']}）" if bstat else "不可自動派工"})
        else:
            steps.append({"step": 1, "stage": "antigravity_gemini", "instance": iid, "bucket": "gemini",
                          "models": g_models, "status": "available",
                          "why": "預設自動派工帳號" + (f"（{bstat['text']}）" if bstat and bstat["text"] else "（T3 快取與 agy /usage 都還沒有額度）")})
        steps[-1]["quota_state"] = ev_g["quota_state"]

        # 2. 同帳號 Claude & GPT 桶（只用 Opus；Sonnet 同桶已被規則 2 過濾）
        if cross_review_claude:
            steps.append({"step": 2, "stage": "antigravity_3p", "instance": iid, "bucket": "3p",
                          "models": opus_models, "status": "skipped",
                          "why": "跨家審查 Claude 寫的東西：跳過換成 Claude，避免失去跨家審查意義"})
        else:
            ev_3p = _agy_bucket_dispatch_eval(r, state_doc, aq, "3p", now_dt, model="claude-opus-5-5", candidates=opus_models)
            bstat_3p = ev_3p["bucket_status"]
            if not opus_models and _is_3p_excluded(mine):
                steps.append({"step": 2, "stage": "antigravity_3p", "instance": iid, "bucket": "3p",
                              "models": [], "status": "skipped",
                              "why": "已由 profile exclude_models 排除 Claude 第三方桶（不接手）"})
            elif ev_3p["blocked"]:
                steps.append({"step": 2, "stage": "antigravity_3p", "instance": iid, "bucket": "3p",
                              "models": opus_models, "status": "skipped", "why": ev_3p["blocked_reason"]})
            elif not opus_models:
                steps.append({"step": 2, "stage": "antigravity_3p", "instance": iid, "bucket": "3p",
                              "models": [], "status": "skipped", "why": "沒有已登記且可用的 Opus 模型（不接手）"})
            elif not ev_3p["dispatch_allowed"]:
                steps.append({"step": 2, "stage": "antigravity_3p", "instance": iid, "bucket": "3p",
                              "models": opus_models, "status": "skipped",
                              "why": f"Claude & GPT 桶額度見底（{bstat_3p['text']}）" if bstat_3p else "不可自動派工"})
            else:
                steps.append({"step": 2, "stage": "antigravity_3p", "instance": iid, "bucket": "3p",
                              "models": opus_models, "status": "available",
                              "why": "同帳號 Claude & GPT 桶（Opus，不算輪換；Sonnet 同桶已過濾）" + (f"；{bstat_3p['text']}" if bstat_3p and bstat_3p["text"] else "")})
            steps[-1]["quota_state"] = ev_3p["quota_state"]

    # Step 3：三個 Claude 實例在工作包邊界依額度挑（D3）
    sel = select_claude_instance(rows, mine, quotas, state_doc, now=now_dt)
    if cross_review_claude:
        steps.append({"step": 3, "stage": "claude_pool", "instances": [], "status": "skipped",
                      "why": "跨家審查 Claude 寫的東西：跳過換成 Claude 實例，改走第 4 步或用同模型新對話審"})
    elif sel["chosen"]:
        steps.append({"step": 3, "stage": "claude_pool", "instances": sel["ordered"], "chosen": sel["chosen"],
                      "status": "available", "why": f"工作包邊界依額度挑（{sel['reason']}）；同一條對話不中途換"})
    else:
        steps.append({"step": 3, "stage": "claude_pool", "instances": [], "status": "skipped", "why": sel["reason"]})

    # Step 4：最後防線（依 on_exhausted）
    manual_suggestions = []
    for r in manual_agy:
        aq = effective_agy_quota((state_doc or {}).get("accounts", {}).get(r["id"]), r["id"], home)
        ev = _agy_bucket_dispatch_eval(r, state_doc, aq, "gemini", now_dt)
        bstat = ev["bucket_status"]
        manual_suggestions.append({
            "instance": r["id"], "account": r.get("account") or r.get("label") or r["id"],
            "blocked": ev["blocked"],
            "why": ev["blocked_reason"] if ev["blocked"] else (bstat["text"] if bstat and bstat["text"] else "無異常紀錄（T3 還沒查過這個帳號的額度）"),
            # 正交欄位（與 quota_view_data 共用模型桶判定）：手動帳號一律不給 agent 自動派
            "quota_state": ev["quota_state"],
            "dispatch_allowed": False,
        })
    if mode == "fallback_paid_api" and paid_api:
        steps.append({"step": 4, "stage": "fallback_paid_api", "instances": [r["id"] for r in paid_api],
                      "status": "fallback", "why": "訂閱用完改走 API 金鑰／Vertex 備援（規約 ok）"})
    elif mode == "fail_closed":
        steps.append({"step": 4, "stage": "fail_closed", "status": "stop",
                      "why": "fail_closed：訂閱額度用完即停，不自動花付費 API，等窗口重置"})
    else:
        rec_names = [m["instance"] for m in manual_suggestions if not m["blocked"]]
        hint = f"可手動切換：{'、'.join(rec_names)}" if rec_names else "沒有標記可用的手動帳號"
        steps.append({"step": 4, "stage": "prompt_manual_switch", "status": "manual",
                      "manual_accounts": manual_suggestions,
                      "why": f"停下來列出各帳號狀態與重置時間由你決定（{hint}；1A 手動帳號同號平行上限 2 條，換帳號接續靠交接檔）"})

    for st in steps:
        # status 維持向下相容；dispatch_allowed 只回答「這一步 agent 能不能派」，跟額度知不知道（quota_state）是兩件事
        st["dispatch_allowed"] = st["status"] in ("available", "fallback")
        if st.get("stage", "").startswith("antigravity_"):
            st.setdefault("quota_state", "unknown")
    active = next((s for s in steps if s["status"] in ("available", "fallback")), steps[-1] if steps else None)
    return {"on_exhausted": mode, "purpose": purpose, "active_step": active, "steps": steps, "claude_selection": sel}


# ---------- 警示與通知（提案第八節、第十節） ----------

def pending_alerts(state_doc, rows=None, now=None):
    """列出所有需要使用者介入的帳號異常（validation_required、auth_expired、tos_banned、hard_forbidden）。
    若傳入 rows 且某實例在 T3 已停用或下線（且不可自動派），略過 auth_expired／validation_required／hard_forbidden 假警報；
    tos_banned 涉及同家風控，仍一律保留。"""
    now_dt = utc_now(now)
    row_by_id = {r["id"]: r for r in (rows or []) if isinstance(r, dict) and r.get("id")}
    alerts = []
    for iid, acc in sorted(((state_doc or {}).get("accounts") or {}).items()):
        if not isinstance(acc, dict):
            continue
        inactive = _is_inactive_row(row_by_id.get(iid))
        if acc.get("tos_banned"):
            info = acc["tos_banned"]
            alerts.append({"instance": iid, "kind": "tos_banned", "severity": "critical",
                           "since": info.get("since"), "url": info.get("url"),
                           "message": f"帳號 {iid} 被標記停權（TOS_VIOLATION）" + (f"，申訴：{info['url']}" if info.get("url") else "")})
        if inactive:
            continue
        val = acc.get("validation_required")
        if isinstance(val, dict):
            until = parse_ts(val.get("until"))
            if until is None or until > now_dt:
                alerts.append({"instance": iid, "kind": "validation_required", "severity": "high",
                               "since": val.get("since"), "url": val.get("url"),
                               "message": f"帳號 {iid} 需要本人驗證" + (f"：{val['url']}" if val.get("url") else "（請開 T3 或瀏覽器驗證）")})
        if acc.get("auth_expired"):
            info = acc["auth_expired"]
            alerts.append({"instance": iid, "kind": "auth_expired", "severity": "high",
                           "since": info.get("since"), "url": None,
                           "message": f"帳號 {iid} 登入過期（401），請重新登入"})
        if acc.get("hard_forbidden"):
            info = acc["hard_forbidden"]
            alerts.append({"instance": iid, "kind": "hard_forbidden", "severity": "medium",
                           "since": info.get("since"), "url": None,
                           "message": f"帳號 {iid} 遭遇地區或出口限制（403）"})
    if rows:
        autos = [r for r in rows if r.get("auto", (False,))[0]]
        if autos and all(is_blocked(state_doc, r["id"], driver=r.get("driver"), now=now_dt)[0] for r in autos):
            alerts.append({"instance": "all", "kind": "all_auto_blocked", "severity": "high",
                           "since": iso_utc(now_dt), "url": None,
                           "message": "所有可自動派工的帳號都處於冷卻或異常，請檢視額度或手動切帳號（account_pool.py failover）"})
    return alerts


def due_alert(state, now=None, env=None):
    """給 session_nudge.py Hook 用：純讀 JSON（不 import pyyaml），有高優先帳號異常時回傳一行提醒。
    同一個 (instance, kind, since) 24 小時內只提醒一次；CI 或 OMNIKIT_NO_NOTIFY 不提醒。"""
    env = os.environ if env is None else env
    if env.get("CI") or env.get("OMNIKIT_NO_NOTIFY"):
        return None
    if not state_path(state).is_file():
        return None
    now_dt = utc_now(now)
    fresh = []
    try:
        with state_lock(state):
            doc = load_state(state)
            high = [a for a in pending_alerts(doc, now=now_dt) if a["kind"] in ("validation_required", "auth_expired", "tos_banned")]
            if not high:
                return None
            sent = doc.setdefault("alerts_sent", {})
            for a in high:
                key = f"{a['instance']}:{a['kind']}:{a.get('since') or ''}"
                prev = parse_ts(sent.get(key))
                if prev and (now_dt - prev).total_seconds() < ALERT_REPEAT_HOURS * 3600:
                    continue
                sent[key] = iso_utc(now_dt)
                fresh.append(a["message"])
            if not fresh:
                return None
            save_state(state, doc, now_dt)
    except (OSError, TimeoutError):
        if not fresh:
            return None
    return "帳號警示：" + "；".join(fresh[:3]) + "（看細節：uv run engine/scripts/account_pool.py status）"


def send_notification(alerts, mode="hook", *, env=None, runner=None, poster=None):
    """依使用者偏好的通知管道發送警示：none / hook / desktop（Windows Toast）/ webhook（讀環境變數）。"""
    env = os.environ if env is None else env
    if not alerts or mode in ("none", "hook"):
        return {"sent": False, "mode": mode, "reason": "無警示或由對話 hook 顯示"}
    body = "；".join(a["message"] for a in alerts[:3])
    if mode == "desktop":
        if os.name != "nt" and runner is None:
            return {"sent": False, "mode": mode, "reason": "桌面 Toast 目前只在 Windows 實作"}
        ps_msg = body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("'", "''")
        script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
            "$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
            "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
            "$t = $xml.GetElementsByTagName('text');"
            "$t.Item(0).AppendChild($xml.CreateTextNode('OmniKit 帳號警示')) > $null;"
            f"$t.Item(1).AppendChild($xml.CreateTextNode('{ps_msg}')) > $null;"
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml);"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('OmniKit').Show($toast)"
        )
        if runner is not None:
            ok = runner(script)
            return {"sent": bool(ok), "mode": mode, "reason": None if ok else "桌面通知執行失敗"}
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, timeout=10, check=False,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return {"sent": r.returncode == 0, "mode": mode, "reason": None if r.returncode == 0 else f"exit {r.returncode}"}
        except (OSError, subprocess.SubprocessError) as e:
            return {"sent": False, "mode": mode, "reason": str(e)}
    if mode == "webhook":
        url = (env.get("OMNIKIT_NOTIFY_WEBHOOK_URL") or "").strip()
        if not url:
            return {"sent": False, "mode": mode, "reason": "未設定環境變數 OMNIKIT_NOTIFY_WEBHOOK_URL"}
        if not url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
            return {"sent": False, "mode": mode, "reason": "Webhook 網址必須是 https://（或本機 127.0.0.1）"}
        payload = json.dumps({"title": "OmniKit 帳號警示", "message": body, "count": len(alerts)}, ensure_ascii=False).encode("utf-8")
        if poster is not None:
            ok = poster(url, payload)
            return {"sent": bool(ok), "mode": mode, "reason": None if ok else "webhook 推播失敗"}
        import urllib.error
        import urllib.request

        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json", "User-Agent": "omnikit-pool"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return {"sent": 200 <= resp.status < 300, "mode": mode, "reason": None}
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            return {"sent": False, "mode": mode, "reason": str(e)}
    return {"sent": False, "mode": mode, "reason": f"不支援的通知模式：{mode}"}


# ---------- 文字格式化 ----------

def quota_view_data(state, pol, mine, rows, home=None, now=None, *, pending=None):
    """整理所有 Claude、Codex（GPT）與 Antigravity 實例的整合額度與狀態視圖。"""
    now_dt = utc_now(now)
    doc = load_dispatch_state(state, home=home, now=now_dt)
    sig = (pol or {}).get("usage_signal") or {}
    th = sig.get("claude_weekly_threshold_pct", 80)
    c_quotas = claude_quotas(state, rows, mine, th, home=home, now=now_dt)
    sel = select_claude_instance(rows, mine, c_quotas, doc, now=now_dt)
    x_th = sig.get("codex_weekly_threshold_pct", th)
    x_quotas = codex_quotas(state, rows, mine, x_th, home=home, now=now_dt, state_doc=doc)
    auto = {r["id"]: r["auto"][0] for r in rows}
    for q in x_quotas:
        q["auto"] = auto.get(q["instance"], False)
    x_sel = select_claude_instance(rows, mine, x_quotas, doc, now=now_dt, driver="codex")
    import accounts
    rates = accounts.rates_index(Path(home) / ".t3" / "userdata" if home is not None else None)
    excluded_3p = _is_3p_excluded(mine)
    agy_rows = []
    shared_agy = deskcat_agy_snapshot(home)
    pend_map = _gemini_pending_levels(pol, state=state, home=home, pending=pending) if any(r.get("driver") == "antigravity" for r in rows) else {}
    for r in rows:
        if r.get("driver") != "antigravity":
            continue
        iid = r["id"]
        aq = effective_agy_quota(doc["accounts"].get(iid) or {}, iid, home, shared=shared_agy) or {}
        acct_blk, acct_why, acct_code = is_blocked(doc, iid, driver="antigravity", now=now_dt)
        buckets = {}
        ev_by_bucket = {}
        reg_models = _agy_registered_buckets(pol, mine, iid, rates)
        models = _agy_dispatch_models(pol, mine, iid, doc, now_dt, rates, home=home)
        for bk in ("gemini", "argon", "3p"):
            ev = _agy_bucket_dispatch_eval(r, doc, aq, bk, now_dt, model=("claude-opus-5-5" if bk == "3p" else None),
                                           candidates=models[bk], pending=pend_map.get(iid, ()) if bk == "gemini" else ())
            ev_by_bucket[bk] = ev
            bs = ev["bucket_status"]
            if bs or ev["blocked"]:
                buckets[bk] = {
                    **(bs or {}),
                    "quota_state": ev["quota_state"],
                    "dispatch_allowed": ev["dispatch_allowed"],
                    "excluded": bk == "3p" and excluded_3p,
                    "registered": bool(reg_models.get(bk)),
                    "cooldown": ev["blocked_reason"] if ev["blocked"] else None,
                }
        fetched = parse_ts(aq.get("fetched_at"))
        ev_g = ev_by_bucket["gemini"]
        agy_rows.append({
            "instance": iid, "account": r.get("account") or r.get("label") or iid,
            "usage_scope": r.get("usage_scope"), "auto": r["auto"][0],
            # 正交欄位（與 failover_plan 共用模型桶評估）：quota_state 只講額度，dispatch_allowed 只講 agent 能不能自動派
            "quota_state": ev_g["quota_state"],
            "dispatch_allowed": ev_g["dispatch_allowed"],
            "blocked": acct_blk, "blocked_reason": acct_why, "blocked_code": acct_code,
            "quota_source": aq.get("source"),
            "agy_connected": aq.get("connected", False),
            "quota_fetched_at": aq.get("fetched_at"),
            "quota_age_hours": round(max(0.0, (now_dt - fetched).total_seconds() / 3600.0), 1) if fetched else None,
            "quota_stale": aq.get("stale"),
            "quota_error": aq.get("error"),
            "observed_at": aq.get("fetched_at"),
            "rejection": agy_last_rejection(doc, iid, now_dt),
            "buckets": buckets,
        })
    return {"claude": c_quotas, "claude_selection": sel, "codex": x_quotas, "codex_selection": x_sel,
            "antigravity": agy_rows, "excluded_3p": excluded_3p, "alerts": pending_alerts(doc, rows, now_dt)}


def usage_view_text(view):
    lines = ["Claude 帳號額度（多設定目錄快照）："]
    for q in view["claude"]:
        if q.get("enabled") is False and not q.get("auto"):
            lines.append(f"  {q['instance']}（{q['account']}，已停用）：T3 已停用，不派工")
            continue
        if q["status"] == "unknown":
            lines.append(f"  {q['instance']}（{q['account']}，{q['config_dir']}）：未知（尚無快照）")
        else:
            f_part = f"5h 已用 {q['five_hour_used_pct']:.0f}%" if q["five_hour_used_pct"] is not None else "5h 未知"
            w_part = f"週已用 {q['weekly_used_pct']:.0f}%（剩 {q['weekly_remaining_pct']:.0f}%）" if q["weekly_used_pct"] is not None else "週未知"
            rst = parse_ts(q.get("weekly_resets_at"))
            r_part = f"，週重置 {fmt_local(rst)}" if rst else ""
            stale = f"【舊資料：{q['why']}】" if q["status"] == "stale" else ""
            src = {"statusline": "狀態列", "t3_cache": "T3 快取", "manual": "手動登記"}.get(q.get("source"), q.get("source") or "?")
            lines.append(f"  {q['instance']}（{q['account']}）：{w_part}、{f_part}{r_part}（來源：{src}）{stale}")
    sel = view["claude_selection"]
    if sel.get("chosen"):
        lines.append(f"  推薦下一個工作包用：{sel['chosen']}（{sel['reason']}）")

    if view.get("codex"):
        lines.append("\nCodex（GPT）帳號額度（T3 快取 usageLimits.windows：session 5 小時、weekly 每週）：")
        for q in view["codex"]:
            tag = "自動派" if q.get("auto") else "手動"
            if q["status"] == "unknown":
                lines.append(f"  {q['instance']}（{q['account']}，{tag}）：未知（{q['why']}）")
                continue
            f_part = f"5h 已用 {q['five_hour_used_pct']:.0f}%" if q["five_hour_used_pct"] is not None else "5h 未知"
            w_part = (f"週已用 {q['weekly_used_pct']:.0f}%（剩 {q['weekly_remaining_pct']:.0f}%，門檻 {q['threshold']}%）"
                      if q["weekly_used_pct"] is not None else "週未知")
            rst = parse_ts(q.get("weekly_resets_at"))
            r_part = f"，週重置 {fmt_local(rst)}" if rst else ""
            stale = f"【舊資料：{q['why']}】" if q["status"] == "stale" else ""
            src = {"t3_cache": "T3 快取", "manual": "手動登記"}.get(q.get("source"), q.get("source") or "?")
            lines.append(f"  {q['instance']}（{q['account']}，{tag}）：{w_part}、{f_part}{r_part}（來源：{src}）{stale}")
        x_sel = view.get("codex_selection") or {}
        if x_sel.get("chosen"):
            lines.append(f"  推薦下一個工作包用：{x_sel['chosen']}（{x_sel['reason']}）")

    lines.append("\nAntigravity 帳號額度（T3 快取為主，agy -p /usage 較新時用它）：")
    if view.get("excluded_3p"):
        lines.append("  （註：profile 已透過 exclude_models 排除 Claude 第三方桶（3p），不接手亦略過 3p 冷卻顯示）")
    for a in view["antigravity"]:
        tag = "自動派" if a["auto"] else "手動"
        if a["blocked"]:
            lines.append(f"  {a['instance']}（{a['account']}，{tag}）：不可用 — {a['blocked_reason']}")
            continue
        if a["buckets"]:
            b_parts = []
            for bk, info in a["buckets"].items():
                if bk == "3p" and info.get("excluded"):
                    continue
                txt = info.get("cooldown") or info.get("text") or "未知"
                b_parts.append(f"{BUCKET_NAMES.get(bk, bk)}：{txt}")
            if b_parts:
                lines.append(f"  {a['instance']}（{a['account']}，{tag}）：" + "；".join(b_parts))
            else:
                lines.append(f"  {a['instance']}（{a['account']}，{tag}）：無已啟用之可用額度桶")
        else:
            note = f"刷新失敗：{a['quota_error']}" if a.get("quota_error") else "尚無額度（T3 還沒查過這個帳號，在 T3 用它開一次對話就會有）"
            lines.append(f"  {a['instance']}（{a['account']}，{tag}）：{note}")

    if view["alerts"]:
        lines.append("\n未解決警示：")
        for al in view["alerts"]:
            lines.append(f"  [{al['severity']}] {al['message']}")
    return "\n".join(lines)


def failover_text(plan):
    tag = "跨家審查 Claude 產出" if plan["purpose"] == "cross_review_claude" else "一般自動派工"
    lines = [f"額度用完接手順序（on_exhausted: {plan['on_exhausted']}；情境：{tag}）："]
    for s in plan["steps"]:
        mark = {"available": "可用", "skipped": "跳過", "fallback": "備援", "manual": "人工決定", "stop": "停止"}.get(s["status"], s["status"])
        who = s.get("instance") or ("、".join(s.get("instances") or [])) or s["stage"]
        b = f" / {BUCKET_NAMES.get(s['bucket'], s['bucket'])}" if s.get("bucket") else ""
        lines.append(f"  {s['step']}. [{mark}] {who}{b}：{s['why']}")
        for m in s.get("manual_accounts") or []:
            lines.append(f"     - {m['instance']}（{m['account']}）：{'不可用：' if m['blocked'] else ''}{m['why']}")
    return "\n".join(lines)


def status_text(rows, doc, now=None):
    now_dt = utc_now(now)
    lines = ["帳號池狀態（~/.omnikit/dispatch/pool-state.json）："]
    for r in rows:
        iid = r["id"]
        acc = (doc.get("accounts") or {}).get(iid) or {}
        blk, why, _ = is_blocked(doc, iid, driver=r["driver"], now=now_dt)
        flags = []
        if acc.get("paused"):
            flags.append("paused")
        if acc.get("tos_banned"):
            flags.append("tos_banned")
        if acc.get("hard_forbidden"):
            flags.append("hard_forbidden")
        if acc.get("auth_expired"):
            flags.append("auth_expired")
        if acc.get("validation_required"):
            flags.append("validation_required")
        for m in sorted(acc.get("forbidden_models") or {}):
            flags.append(f"model_forbidden:{m}")
        for b, cd in sorted((acc.get("cooldowns") or {}).items()):
            u = parse_ts(cd.get("until"))
            if u and u > now_dt:
                flags.append(f"cooldown:{b}({fmt_remain(u, now_dt)})")
        state_str = ("阻塞：" + why) if blk else ("正常" + (f"（部分限制：{'、'.join(flags)}）" if flags else ""))
        inactive_tag = "，已停用" if _is_inactive_row(r) else ""
        lines.append(f"  {iid}（{r['driver']}，{r['usage_scope']}{inactive_tag}）：{state_str}")
    alerts = pending_alerts(doc, rows, now_dt)
    if alerts:
        lines.append("\n未解決警示：")
        for a in alerts:
            lines.append(f"  [{a['severity']}] {a['message']}")
    return "\n".join(lines)


# ---------- CLI ----------

def main(argv=None):
    ap = argparse.ArgumentParser(description="帳號池狀態機、錯誤分類、額度視圖與接手順序")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("usage")
    p.add_argument("--refresh-agy", action="store_true", help="舊參數，現在一律唯讀額度快照")
    p.add_argument("--agy-instance", help="供舊指令驗證指定的 Antigravity 實例 ID")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("failover")
    p.add_argument("--purpose", choices=["general", "cross_review_claude", "cross_review_gemini"], default="general")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("select-claude")
    p.add_argument("--strategy", choices=ACCOUNT_STRATEGIES)
    p.add_argument("--persist", action="store_true", help="記下這次挑選為新的黏著帳號")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("set-claude-quota", help="T3 快取與狀態列都沒有時，手動登記 Claude 實例的剩餘額度與重置日")
    p.add_argument("--instance", required=True)
    p.add_argument("--weekly-used", type=float, help="本週已用百分比 0 到 100")
    p.add_argument("--weekly-resets-at", help="每週重置時間（ISO8601 或 unix timestamp）")
    p.add_argument("--weekday", choices=list(WEEKDAYS), help="每週幾重置（沒給 --weekly-resets-at 時推下一次）")
    p.add_argument("--hour-utc", type=int, help="搭配 --weekday：幾點（UTC，0 到 23）")
    p.add_argument("--five-hour-used", type=float)
    p.add_argument("--five-hour-resets-at")
    p.add_argument("--clear", action="store_true", help="清除這個實例的手動登記")

    p = sub.add_parser("record-error")
    p.add_argument("--instance", required=True)
    p.add_argument("--kind", choices=ERROR_KINDS)
    p.add_argument("--text", help="錯誤原文：自動分類（不把疑似 token 存進狀態檔）")
    p.add_argument("--status-code", type=int)
    p.add_argument("--driver")
    p.add_argument("--model")
    p.add_argument("--bucket")
    p.add_argument("--resets-at")
    p.add_argument("--url")
    p.add_argument("--note", default="")

    p = sub.add_parser("record-ok")
    p.add_argument("--instance", required=True)
    p.add_argument("--driver")
    p.add_argument("--model")
    p.add_argument("--bucket")

    p = sub.add_parser("pause")
    p.add_argument("--instance", required=True)
    p.add_argument("--reason", default="")

    p = sub.add_parser("unpause")
    p.add_argument("--instance", required=True)

    p = sub.add_parser("clear")
    p.add_argument("--instance", required=True)
    p.add_argument("--dimension", choices=DIMENSIONS)
    p.add_argument("--force", action="store_true", help="允許清除 tos_banned")

    p = sub.add_parser("alerts")
    p.add_argument("--notify", choices=NOTIFY_MODES, help="依指定模式發送通知（預設讀 profile 的 notify）")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("classify")
    p.add_argument("--text", required=True)
    p.add_argument("--status-code", type=int)
    p.add_argument("--model")
    p.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()

    if args.cmd == "classify":
        res = classify_error(args.text, args.status_code, args.model)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else f"{res['kind']}（retry_same={res['retry_same']}）：{res['advice']}")
        return 0

    import accounts
    import dispatch
    data, state, _, folder = dispatch.context()
    pol = dispatch.policy(data)
    mine = dispatch.effective_personal(folder, state=state, data=data, pol=pol)
    rows = accounts.registry(accounts.t3_instances(), mine, accounts.load_terms(data))

    if args.cmd == "status":
        doc = load_dispatch_state(state)
        if args.json:
            print(json.dumps({"state": doc, "alerts": pending_alerts(doc, rows)}, ensure_ascii=False, indent=2))
        else:
            print(status_text(rows, doc))
        return 0

    if args.cmd == "usage":
        if args.refresh_agy:
            target, err = resolve_agy_cli_target(rows, mine, explicit=args.agy_instance)
            if target is None:
                print(err or AGY_CLI_UNBOUND, file=sys.stderr)
                return 2
        view = quota_view_data(state, pol, mine, rows)
        print(json.dumps(view, ensure_ascii=False, indent=2) if args.json else usage_view_text(view))
        return 0

    if args.cmd == "failover":
        doc = load_dispatch_state(state)
        th = pol["usage_signal"]["claude_weekly_threshold_pct"]
        quotas = claude_quotas(state, rows, mine, th)
        plan = failover_plan(pol, mine, rows, doc, quotas, purpose=args.purpose)
        print(json.dumps(plan, ensure_ascii=False, indent=2) if args.json else failover_text(plan))
        return 0

    if args.cmd == "select-claude":
        doc = load_state(state)
        th = pol["usage_signal"]["claude_weekly_threshold_pct"]
        quotas = claude_quotas(state, rows, mine, th)
        res = select_claude_instance(rows, mine, quotas, doc, strategy=args.strategy, persist_state=state if args.persist else None)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else f"挑選：{res['chosen'] or '無'}（{res['reason']}）")
        return 0

    if args.cmd == "set-claude-quota":
        if args.instance not in {r["id"] for r in rows if r.get("driver") == "claudeAgent"}:
            raise SystemExit(f"{args.instance} 不是已登記的 Claude 實例")
        try:
            _, msg = set_claude_quota(state, args.instance, weekly_used=args.weekly_used, weekly_resets_at=args.weekly_resets_at,
                                      weekday=args.weekday, hour_utc=args.hour_utc, five_hour_used=args.five_hour_used,
                                      five_hour_resets_at=args.five_hour_resets_at, clear=args.clear)
        except ValueError as e:
            raise SystemExit(str(e))
        print(msg)
        return 0

    if args.cmd == "record-error":
        kind = args.kind
        resets_at, url, reason, model = args.resets_at, args.url, args.note, args.model
        if not kind:
            if not args.text:
                raise SystemExit("要給 --kind 或 --text")
            c = classify_error(args.text, args.status_code, args.model)
            kind = c["kind"]
            resets_at = resets_at or c["resets_at"]
            url = url or c["url"]
            reason = reason or c["summary"]
            model = model or c["model"]
        driver = args.driver or next((r["driver"] for r in rows if r["id"] == args.instance), None)
        _, msg = record_error(state, args.instance, kind, driver=driver, model=model, bucket=args.bucket,
                              resets_at=resets_at, url=url, reason=reason)
        print(msg)
        return 0

    if args.cmd == "record-ok":
        driver = args.driver or next((r["driver"] for r in rows if r["id"] == args.instance), None)
        _, msg = record_ok(state, args.instance, driver=driver, model=args.model, bucket=args.bucket)
        print(msg)
        return 0

    if args.cmd == "pause":
        _, msg = set_paused(state, args.instance, True, args.reason)
        print(msg)
        return 0

    if args.cmd == "unpause":
        _, msg = set_paused(state, args.instance, False)
        print(msg)
        return 0

    if args.cmd == "clear":
        _, msg = clear_state(state, args.instance, dimension=args.dimension, force=args.force)
        print(msg)
        return 0

    if args.cmd == "alerts":
        doc = load_state(state)
        als = pending_alerts(doc, rows)
        mode = args.notify or (mine or {}).get("notify") or "hook"
        sent = send_notification(als, mode) if args.notify else None
        if args.json:
            print(json.dumps({"alerts": als, "notify": sent}, ensure_ascii=False, indent=2))
        else:
            if not als:
                print("沒有未解決的帳號警示。")
            for a in als:
                print(f"[{a['severity']}] {a['message']}")
            if sent:
                print(f"通知（{sent['mode']}）：{'已送出' if sent['sent'] else '未送出：' + str(sent['reason'])}")
        return 0

    ap.print_help()
    return 2


# ---------- 自我測試 ----------

def selftest():
    failures = []

    def ok(label, cond):
        print(f"{'通過' if cond else '失敗'}：{label}")
        if not cond:
            failures.append(label)

    t0 = datetime(2026, 11, 23, 6, 0, 0, tzinfo=UTC)

    # 1. 錯誤分類器與敏感資訊遮罩
    c_rate = classify_error("HTTP 429 Too Many Requests: rate limit exceeded, try again in 5 seconds", 429, now=t0)
    c_quota = classify_error("HTTP 429 RESOURCE_EXHAUSTED: weekly quota limit reached, resets at 2026-11-23T12:00:00Z", 429, now=t0)
    c_agy_q = classify_error("Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 33m32s.", now=t0)
    c_cap = classify_error("Our servers are experiencing high traffic right now. (UNAVAILABLE (code 503): No capacity available for model gemini-4-argon-high)", now=t0)
    c_401 = classify_error("401 invalid_grant Bearer secret-token-1234567890", 401, now=t0)
    c_val = classify_error("403 VALIDATION_REQUIRED please visit https://accounts.google.com/verify?id=abc", 403, now=t0)
    c_tos = classify_error("403 PERMISSION_DENIED TOS_VIOLATION appeal at https://support.google.com/appeal", 403, now=t0)
    c_gcp = classify_error("403 SERVICE_DISABLED for project foo", 403, now=t0)
    c_loc = classify_error("403 Location not supported in this region", 403, now=t0)
    c_mod = classify_error("403 model claude-opus-5-5 is not allowed for your tier", 403, model="claude-opus-5-5", now=t0)
    c_t15 = classify_error("Antigravity sent nothing for 15 minutes, so T3 Code stopped the turn", now=t0)
    ok("錯誤分類：速率型 429／503 容量不足（原帳號稍等）vs 額度型 429／複合重置時間（抓到 resets_at）",
       c_rate["kind"] == "rate_limit" and c_rate["retry_same"] is True
       and c_cap["kind"] == "rate_limit" and c_cap["retry_same"] is True
       and c_quota["kind"] == "quota_exhausted" and c_quota["retry_same"] is False
       and c_quota["resets_at"] == "2026-11-23T12:00:00+00:00"
       and c_agy_q["kind"] == "quota_exhausted" and c_agy_q["resets_at"] == "2026-11-23T06:33:32+00:00")
    ok("錯誤分類：401 遮罩 token、403 區分驗證鎖／TOS 封禁／地區／模型權限／15 分鐘逾時；GCP SERVICE_DISABLED 不誤判封禁",
       c_401["kind"] == "auth_expired" and "secret-token" not in c_401["summary"] and "[REDACTED]" in c_401["summary"]
       and c_val["kind"] == "validation_required" and c_val["url"] == "https://accounts.google.com/verify?id=abc"
       and c_tos["kind"] == "tos_banned" and c_tos["url"] == "https://support.google.com/appeal"
       and c_gcp["kind"] != "tos_banned"
       and c_loc["kind"] == "hard_forbidden"
       and c_mod["kind"] == "model_forbidden" and c_mod["model"] == "claude-opus-5-5"
       and c_t15["kind"] == "timeout_15min" and c_t15["retry_same"] is True)

    # 2. 正交狀態機＋200 不沖刷封禁＋失敗保留舊快照標 stale
    sample_agy = json.dumps({
        "conversation_id": "", "status": "SUCCESS", "response": "ok",
        "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "description": "Gemini 4 Neon, Hydrogen", "buckets": [
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.95, "reset_time": "2026-11-30T02:00:00Z"},
                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.80, "reset_time": "2026-11-23T08:00:00Z"}]},
            {"name": "Claude and GPT models", "description": "Opus, Sonnet, GPT-OSS", "buckets": [
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": "2026-11-30T05:00:00Z"}]},
            {"name": "Gemini 4 Argon", "description": "separate", "buckets": [
                {"id": "gemini-argon-wtu-weekly", "window": "weekly", "remaining_fraction": 0.99, "reset_time": "2026-11-30T02:00:00Z"}]},
        ]}},
    })
    with tempfile.TemporaryDirectory() as tmp:
        st = Path(tmp)
        # 額度型 429 只鎖該 bucket，同帳號其他 bucket 照常可用
        record_error(st, "ag_r", "quota_exhausted", driver="antigravity", model="gemini-4-neon",
                     resets_at="2026-11-23T08:00:00Z", now=t0)
        doc = load_state(st)
        ok("429 冷卻按桶隔離：Gemini 桶冷卻中，同屬 Gemini 桶的 Hydrogen/Carbon 一併冷卻，同帳號獨立 3p 桶（Opus）照常可用；重置時間過了自動解鎖",
           is_blocked(doc, "ag_r", driver="antigravity", model="gemini-4-hydrogen", now=t0)[0] is True
           and is_blocked(doc, "ag_r", driver="antigravity", model="gemini-4-carbon", now=t0)[0] is True
           and is_blocked(doc, "ag_r", driver="antigravity", model="claude-opus-5-5", now=t0)[0] is False
           and is_blocked(doc, "ag_r", driver="antigravity", model="gemini-4-neon", now=t0 + timedelta(hours=3))[0] is False)
        # 無重置時間時指數退避
        record_error(st, "ag_b", "quota_exhausted", driver="antigravity", model="gemini-4-neon", now=t0)
        u1 = parse_ts(load_state(st)["accounts"]["ag_b"]["cooldowns"]["gemini"]["until"])
        record_error(st, "ag_b", "quota_exhausted", driver="antigravity", model="gemini-4-neon", now=t0)
        u2 = parse_ts(load_state(st)["accounts"]["ag_b"]["cooldowns"]["gemini"]["until"])
        ok("沒有 resets_at 時指數退避（30s → 60s）", (u1 - t0).total_seconds() == 30 and (u2 - t0).total_seconds() == 60)

        # 速率型 429 不封鎖
        record_error(st, "ag_rate", "rate_limit", driver="antigravity", now=t0)
        ok("速率型 429 不封鎖帳號", is_blocked(load_state(st), "ag_rate", driver="antigravity", now=t0)[0] is False)

        # 正交維度互不覆寫 + 200 額度查詢不沖刷 tos_banned + 失敗保留舊快照標 stale
        record_error(st, "ag_ban", "tos_banned", url="https://support.google.com/appeal", now=t0)
        set_paused(st, "ag_ban", True, "手動測試", now=t0)
        res_q = refresh_agy_usage(st, "ag_ban", runner=lambda: "jetski: info\n" + sample_agy, now=t0)
        doc_ban = load_state(st)
        ok("agy /usage 200 更新額度快照，絕不清除 tos_banned 與 paused",
           res_q["ok"] and doc_ban["accounts"]["ag_ban"]["quota"]["buckets"]["gemini"]["five_hour_remaining_pct"] == 80.0
           and doc_ban["accounts"]["ag_ban"]["tos_banned"] is not None
           and doc_ban["accounts"]["ag_ban"]["paused"] is True)
        res_fail = refresh_agy_usage(st, "ag_ban", runner=lambda: "network error", now=t0 + timedelta(minutes=5))
        q_after = load_state(st)["accounts"]["ag_ban"]["quota"]
        ok("agy /usage 查詢失敗時保留舊快照並標 stale: true，不當成 0% 或 100%",
           not res_fail["ok"] and q_after["stale"] is True and q_after["buckets"]["gemini"]["five_hour_remaining_pct"] == 80.0)

        # KIT-A-03：agy 跑的 20 秒內別的行程寫進的停權標記，refresh 存檔時不能沖掉
        def racing_runner():
            record_error(st, "ag_race", "tos_banned", url="https://support.google.com/appeal", now=t0)
            return sample_agy
        refresh_agy_usage(st, "ag_race", runner=racing_runner, now=t0)
        race_acc = load_state(st)["accounts"]["ag_race"]
        ok("refresh_agy_usage 先跑 agy 再讀檔：期間別的行程寫的 tos_banned 不被沖掉，額度也有更新",
           race_acc["tos_banned"] is not None and race_acc["quota"]["stale"] is False)
        # 讀檔遇到 PermissionError：重試，讀不到就標 _unreadable，save_state 不拿空狀態蓋檔
        before_bytes = state_path(st).read_bytes()
        real_read_text = Path.read_text
        calls = {"n": 0}

        def locked_read(self, *a, **k):
            if self.name == "pool-state.json":
                calls["n"] += 1
                raise PermissionError(13, "模擬別的行程正在 os.replace", None, 32)
            return real_read_text(self, *a, **k)
        global READ_RETRY_DELAYS
        saved_delays, READ_RETRY_DELAYS = READ_RETRY_DELAYS, (0, 0)
        Path.read_text = locked_read
        try:
            doc_locked = load_state(st)
            save_state(st, doc_locked, t0)
        finally:
            Path.read_text = real_read_text
            READ_RETRY_DELAYS = saved_delays
        ok("load_state 遇到 PermissionError 會重試；讀不到時不回乾淨空狀態，save_state 也不會用空狀態蓋掉停權與冷卻",
           calls["n"] == 3 and doc_locked.get("_unreadable") is True and state_path(st).read_bytes() == before_bytes)
        # 多個寫入者同時存檔：暫存檔名不撞、鎖檔會放開、結果是完整 JSON 且 6 個寫入者的帳號全數保留（無遺失更新）
        errs = []

        def writer(i):
            try:
                for _ in range(15):
                    set_paused(st, f"ag_w{i}", True, "並行測試", now=t0)
            except Exception as e:  # noqa: BLE001
                errs.append(repr(e))
        ths = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
        for th in ths:
            th.start()
        for th in ths:
            th.join()
        leftovers = [p.name for p in state_path(st).parent.iterdir() if p.suffix in (".tmp", ".lock")]
        final_doc = json.loads(state_path(st).read_text(encoding="utf-8"))
        saved_writers = {f"ag_w{i}" for i in range(6)} <= set((final_doc.get("accounts") or {}).keys())
        ok(f"6 個寫入者同時存檔：沒有例外、沒有殘留暫存檔或鎖檔、6 個帳號全數保留無遺失更新（例外 {errs[:2]}，殘留 {leftovers}）",
           not errs and not leftovers and isinstance(final_doc, dict) and saved_writers)
        record_ok(st, "ag_ban", driver="antigravity", model="gemini-4-neon", now=t0)
        clear_state(st, "ag_ban", dimension="tos_banned", force=False, now=t0)
        ok("record_ok 與沒帶 --force 的 clear 都不會清掉 tos_banned；加 --force 才清",
           load_state(st)["accounts"]["ag_ban"]["tos_banned"] is not None
           and clear_state(st, "ag_ban", dimension="tos_banned", force=True, now=t0)[0]["accounts"]["ag_ban"]["tos_banned"] is None)

        # 模型級 403 只停該模型
        record_error(st, "ag_m", "model_forbidden", driver="antigravity", model="claude-opus-5-5", now=t0)
        dm = load_state(st)
        ok("model_forbidden 只停該模型，同帳號其他模型照用；record_ok 後解開",
           is_blocked(dm, "ag_m", driver="antigravity", model="claude-opus-5-5", now=t0)[0] is True
           and is_blocked(dm, "ag_m", driver="antigravity", model="gemini-4-neon", now=t0)[0] is False
           and is_blocked(record_ok(st, "ag_m", driver="antigravity", model="claude-opus-5-5", now=t0)[0],
                          "ag_m", driver="antigravity", model="claude-opus-5-5", now=t0)[0] is False)

        # 零錯帳（2026-12-01 Astra P1）：agy_cli 未標註、多個 Antigravity 實例時不猜；缺查詢時間不判見底
        rows_multi = [{"id": "ag_a", "driver": "antigravity", "owner": "self", "in_t3": True, "auto": (True, "")},
                      {"id": "ag_b", "driver": "antigravity", "owner": "self", "in_t3": True, "auto": (False, "")},
                      {"id": "claude_a", "driver": "claudeAgent", "owner": "self", "in_t3": True, "auto": (True, "")}]
        ok("agy_cli_target：多個 Antigravity 實例且沒標 agy_cli 回 None；標了合法實例才回；標在 Claude 或非本人實例拒用",
           agy_cli_target(rows_multi, {"instances": {}}) is None
           and agy_cli_target(rows_multi, {"instances": {"ag_b": {"driver": "antigravity", "owner": "self", "agy_cli": True}}}) == "ag_b"
           and agy_cli_target(rows_multi, {"instances": {"claude_a": {"driver": "claudeAgent", "agy_cli": True}}}) is None
           and resolve_agy_cli_target(rows_multi, {"instances": {}}, explicit="claude_a")[0] is None
           and agy_cli_target(rows_multi[:1], {"instances": {}}) == "ag_a"
           and agy_cli_target([], {"instances": {}}) is None)
        no_ts = _agy_bucket_status({"source": "agy_usage", "buckets": {"gemini": {"weekly_remaining_pct": 0.0}}}, "gemini", t0)
        old_t3 = _agy_bucket_status({"source": "t3_cache", "fetched_at": iso_utc(t0 - timedelta(hours=30)),
                                     "buckets": {"gemini": {"weekly_remaining_pct": 0.0}}}, "gemini", t0)
        ok("_agy_bucket_status：沒有查詢時間 → stale、不算見底、quota_state unknown；T3 快取逾 24 小時註明過期",
           no_ts["stale"] is True and no_ts["exhausted"] is False and no_ts["quota_state"] == "unknown"
           and old_t3["stale"] is True and old_t3["exhausted"] is False and "T3 快取已過期" in old_t3["text"])

        # Hook 警示與 24 小時去重
        record_error(st, "ag_v", "validation_required", url="https://accounts.google.com/v", now=t0)
        a1 = due_alert(st, now=t0, env={})
        a2 = due_alert(st, now=t0 + timedelta(hours=1), env={})
        a3 = due_alert(st, now=t0 + timedelta(hours=25), env={})
        ok("due_alert：高優先異常出提醒（含驗證連結）、24 小時內去重、隔天再提、CI 靜音",
           a1 is not None and "ag_v" in a1 and "https://accounts.google.com/v" in a1
           and a2 is None and a3 is not None
           and due_alert(st, now=t0 + timedelta(hours=50), env={"CI": "true"}) is None)

        # 3. 多目錄 Claude 快照 + weekly-first + 防震盪 + failover 跨家審查例外
        import accounts
        import dispatch
        import profiles
        home = st / "home"
        for d in (".claude", ".claude-alt", ".claude-b"):
            (home / d).mkdir(parents=True)
        t3_raw = {
            "claudeAgent": {"driver": "claudeAgent"},
            "claudeAgent_2": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-alt"}},
            "claudeAgent_claude_b": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-b"}},
        }
        pol = dispatch.policy(profiles.DATA)
        mine = dispatch.personal(dispatch.SAMPLE_PROFILE)
        t3_meta = {
            "claudeAgent": {"driver": "claudeAgent", "label": "Owner", "enabled": True, "auth_mode": None},
            "claudeAgent_2": {"driver": "claudeAgent", "label": "Alt", "enabled": True, "auth_mode": None},
            "claudeAgent_claude_b": {"driver": "claudeAgent", "label": "Burn", "enabled": True, "auth_mode": None},
            "antigravity_main": {"driver": "antigravity", "label": "main", "enabled": True, "auth_mode": None},
            "antigravity_m2": {"driver": "antigravity", "label": "m2", "enabled": True, "auth_mode": None},
            "antigravity_m3": {"driver": "antigravity", "label": "m3", "enabled": True, "auth_mode": None},
            "antigravity_m4": {"driver": "antigravity", "label": "m4", "enabled": True, "auth_mode": None},
            "antigravity_m1": {"driver": "antigravity", "label": "m1", "enabled": True, "auth_mode": None},
            "antigravity_m5": {"driver": "antigravity", "label": "m5", "enabled": True, "auth_mode": None},
            "antigravity_m6": {"driver": "antigravity", "label": "m6", "enabled": True, "auth_mode": None},
        }
        rows = accounts.registry(t3_meta, mine, accounts.load_terms(profiles.DATA), now=t0)
        c_state = st / "cstate"
        ufile = claude_usage_path(c_state)
        ufile.parent.mkdir(parents=True)
        ufile.write_text(json.dumps({
            str((home / ".claude").resolve()): {
                "recorded_at": int(t0.timestamp()) - 100,
                "five_hour": {"used_percentage": 20, "resets_at": int((t0 + timedelta(hours=2)).timestamp())},
                "seven_day": {"used_percentage": 40, "resets_at": int((t0 + timedelta(days=3)).timestamp())},
            },
            str((home / ".claude-alt").resolve()): {
                "recorded_at": int(t0.timestamp()) - 100,
                "five_hour": {"used_percentage": 10, "resets_at": int((t0 + timedelta(hours=2)).timestamp())},
                "seven_day": {"used_percentage": 50, "resets_at": int((t0 + timedelta(days=1)).timestamp())},
            },
            str((home / ".claude-b").resolve()): {
                "recorded_at": int(t0.timestamp()) - 100,
                "five_hour": {"used_percentage": 100, "resets_at": int((t0 + timedelta(hours=1)).timestamp())},
                "seven_day": {"used_percentage": 10, "resets_at": int((t0 + timedelta(hours=5)).timestamp())},
            },
        }), encoding="utf-8")
        qs = claude_quotas(c_state, rows, mine, 80, home=home, t3_raw=t3_raw, now=t0)
        sel1 = select_claude_instance(rows, mine, qs, load_state(c_state), strategy="weekly-first", now=t0, persist_state=c_state)
        ok("Claude 多目錄快照與 weekly-first：排除 5h 見底的 Burn、挑最快週重置的 Alt",
           len(qs) == 3 and all(q["status"] == "ok" for q in qs) and sel1["chosen"] == "claudeAgent_2")
        # Wave 1 B1：已從 T3 移除且訂閱過期／無獨立設定目錄之孤兒實例，絕不假綁 ~/.claude 也不污染 claude_quotas
        mine_zombie = {
            "instances": {
                **(mine.get("instances") or {}),
                "claudeAgent_sub_old": {
                    "driver": "claudeAgent",
                    "account": "OldSub",
                    "owner": "self",
                    "tos_ack": "2026-11-23",
                    "classes": ["claude-opus"],
                    "access_ends": iso_utc(t0 - timedelta(days=2)),
                },
                "claudeAgent_sub_gone": {
                    "driver": "claudeAgent",
                    "account": "GoneSub",
                    "owner": "self",
                    "tos_ack": "2026-11-23",
                    "classes": ["claude-opus"],
                },
            }
        }
        rows_z = accounts.registry(t3_meta, mine_zombie, accounts.load_terms(profiles.DATA), now=t0)
        z_dirs = claude_instance_dirs(home, mine_zombie, t3_raw)
        qs_z = claude_quotas(c_state, rows_z, mine_zombie, 80, home=home, t3_raw=t3_raw, now=t0)
        ok("殭屍帳號根治：已從 T3 移除之副實例不假綁 ~/.claude，且過期／孤兒實例不污染 claude_quotas",
           "claudeAgent_sub_old" not in z_dirs and "claudeAgent_sub_gone" not in z_dirs
           and {q["instance"] for q in qs_z} == {"claudeAgent", "claudeAgent_2", "claudeAgent_claude_b"})
        # 5 分鐘內防震盪：即使切換策略為 least-used（Owner 剩 60% 領先 Alt 剩 50%），5 分鐘內不跳
        sel_cd = select_claude_instance(rows, mine, qs, load_state(c_state), strategy="least-used",
                                        now=t0 + timedelta(minutes=2))
        sel_after = select_claude_instance(rows, mine, qs, load_state(c_state), strategy="least-used",
                                           now=t0 + timedelta(minutes=6))
        ok("防震盪：5 分鐘冷卻內維持原帳號，過 5 分鐘且領先 > 5 個百分點才切換",
           sel_cd["chosen"] == "claudeAgent_2" and sel_after["chosen"] == "claudeAgent")

        # 3b. T3 快取補位與快重置優先（Expiring-Soon Burn First）
        (home / ".t3" / "caches").mkdir(parents=True)
        def t3c(iid, used, reset_dt, five=5):
            (home / ".t3" / "caches" / f"{iid}.json").write_text(json.dumps({
                "auth": {"email": "should-never-be-read@example.test", "type": "oauth"},
                "usageLimits": {"checkedAt": iso_utc(t0 - timedelta(minutes=3)), "windows": [
                    {"id": "five_hour", "usedPercent": five, "resetsAt": iso_utc(t0 + timedelta(hours=3))},
                    {"id": "seven_day", "usedPercent": used, "resetsAt": iso_utc(reset_dt)}]}}), encoding="utf-8")
        t3c("claudeAgent", 10, t0 + timedelta(days=5))
        t3c("claudeAgent_2", 20, t0 + timedelta(days=5, hours=2))
        t3c("claudeAgent_claude_b", 70, t0 + timedelta(hours=24))
        e_state = st / "estate"
        qs_t3 = claude_quotas(e_state, rows, mine, 80, home=home, t3_raw=t3_raw, now=t0)
        snap_b = t3_usage_snapshot("claudeAgent_claude_b", home)
        ok("T3 快取補位：沒有狀態列快照時讀 ~/.t3/caches 的 usageLimits，來源標 t3_cache，絕不帶出 auth 欄位",
           all(q["status"] == "ok" and q["source"] == "t3_cache" for q in qs_t3)
           and "auth" not in snap_b and "example.test" not in json.dumps(qs_t3)
           and t3_usage_snapshot("../evil", home) is None)
        sel_exp = select_claude_instance(rows, mine, qs_t3, load_state(e_state), strategy="weekly-first", now=t0)
        ok("快重置優先：Burn 距重置 24 小時（剩 30%）vs 其他剩 5 天（剩 80% 以上）時必選 Burn",
           sel_exp["chosen"] == "claudeAgent_claude_b" and "48 小時" in sel_exp["reason"])
        # 黏著在 Owner、剛切 1 分鐘（冷卻中）也要切到快過期的 Burn
        doc_e = load_state(e_state)
        doc_e["sticky"]["claudeAgent"] = {"instance": "claudeAgent", "switched_at": iso_utc(t0 - timedelta(minutes=1))}
        save_state(e_state, doc_e, t0)
        sel_exp2 = select_claude_instance(rows, mine, qs_t3, load_state(e_state), strategy="weekly-first", now=t0)
        ok("快重置優先壓過 5 分鐘防震盪與遲滯", sel_exp2["chosen"] == "claudeAgent_claude_b")
        # Burn 已見底（週 100%）就不燒，回到一般 weekly-first
        t3c("claudeAgent_claude_b", 100, t0 + timedelta(hours=24))
        qs_dep = claude_quotas(e_state, rows, mine, 80, home=home, t3_raw=t3_raw, now=t0)
        sel_dep = select_claude_instance(rows, mine, qs_dep, _empty_state(), strategy="weekly-first", now=t0)
        ok("快重置優先只對未耗盡的帳號：Burn 週 100% 時改挑其他", sel_dep["chosen"] == "claudeAgent")
        # 超過 48 小時不算快過期
        t3c("claudeAgent_claude_b", 70, t0 + timedelta(hours=49))
        qs_49 = claude_quotas(e_state, rows, mine, 80, home=home, t3_raw=t3_raw, now=t0)
        ok("距重置 49 小時不算快過期", not any(c["expiring_soon"] for c in
           select_claude_instance(rows, mine, qs_49, _empty_state(), strategy="weekly-first", now=t0)["candidates"]))
        # 手動登記：只登記每週幾重置也能推下一次；狀態列快照比 T3 快取新時用狀態列
        m_state = st / "mstate"
        set_claude_quota(m_state, "claudeAgent_2", weekly_used=30, weekday="wed", hour_utc=21, now=t0)
        msnap = manual_claude_snapshot(load_state(m_state), "claudeAgent_2", t0)
        nxt = datetime.fromtimestamp(msnap["seven_day"]["resets_at"], UTC)
        ok("手動登記：weekday＋hour 推出下一次重置（未來 7 天內、週三 21:00 UTC）",
           nxt > t0 and (nxt - t0) <= timedelta(days=7) and nxt.weekday() == 2 and nxt.hour == 21
           and msnap["seven_day"]["used_percentage"] == 30.0)
        try:
            set_claude_quota(m_state, "x", weekly_used=150)
            bad_rejected = False
        except ValueError:
            bad_rejected = True
        ok("手動登記：參數不合法時報錯", bad_rejected)
        newer = {"seven_day": {"used_percentage": 1, "resets_at": int((t0 + timedelta(days=2)).timestamp())},
                 "recorded_at": int(t0.timestamp()), "source": "statusline"}
        older = {"seven_day": {"used_percentage": 2, "resets_at": int((t0 + timedelta(days=2)).timestamp())},
                 "recorded_at": int(t0.timestamp()) - 600, "source": "t3_cache"}
        man = {"seven_day": {"used_percentage": 3}, "recorded_at": int(t0.timestamp()) + 60, "source": "manual"}
        ok("多來源取最新、手動登記墊底", _pick_snapshot([older, man, newer], t0.timestamp()) is newer
           and _pick_snapshot([None, man], t0.timestamp()) is man)

        # 接手順序（兩桶 4 步）：Gemini 冷卻後直接接手到同帳號 Opus（3p 桶）；跨家審查跳過第 2、3 步；手動清單完整列出全部 6 個手動帳號不截斷
        record_error(c_state, "antigravity_main", "quota_exhausted", driver="antigravity", model="gemini-4-neon",
                     resets_at=iso_utc(t0 + timedelta(hours=2)), now=t0)
        p_gen = failover_plan(pol, mine, rows, load_state(c_state), qs, purpose="general", now=t0, home=home)
        p_rev = failover_plan(pol, mine, rows, load_state(c_state), qs, purpose="cross_review_claude", now=t0, home=home)
        p_rev_g = failover_plan(pol, mine, rows, {}, qs, purpose="cross_review_gemini", now=t0, home=home)

        limited_instances = dict(mine["instances"])
        limited_instances["antigravity_main"] = {**limited_instances["antigravity_main"], "classes": ["gemini-fast"]}
        limited = failover_plan(pol, {**mine, "instances": limited_instances}, rows, {}, qs, now=t0, home=home)
        gemini_step, opus_step = limited["steps"][:2]
        ok("Hydrogen 單模型帳號只列已登記模型", gemini_step["models"] == ["gemini-4-hydrogen"]
           and opus_step["models"] == [] and not opus_step["dispatch_allowed"])

        model_state = st / "model-filter"
        save_state(model_state, {"accounts": {"antigravity_main": {"quota": {
            "source": "agy_usage", "fetched_at": iso_utc(t0), "buckets": {
                "gemini": {"weekly_remaining_pct": 80}, "3p": {"weekly_remaining_pct": 100}}}}}}, now=t0)
        profile = {**mine, "instances": limited_instances, "exclude_models": ["gemini-4-hydrogen"]}
        for included in (False, True):
            profile["include_models"] = ["gemini-4-hydrogen"] if included else []
            plan = failover_plan(pol, profile, rows, {}, qs, now=t0, home=home)
            view = quota_view_data(model_state, pol, profile, rows, home=home, now=t0)
            account = next(a for a in view["antigravity"] if a["instance"] == "antigravity_main")
            ok(f"接手與額度視圖一致套用模型排除與保留（include={included}）",
               plan["steps"][0]["dispatch_allowed"] == account["dispatch_allowed"] == included
               and plan["steps"][1]["dispatch_allowed"] == account["buckets"]["3p"]["dispatch_allowed"] is False)

        # Antigravity 多帳號額度讀 T3 快取：agy CLI 只看得到一個帳號，T3 每個帳號都有
        (home / ".t3" / "caches" / "antigravity_m2.json").write_text(json.dumps({
            "auth": {"email": "should-never-be-read@example.test"},
            "usageLimits": {"checkedAt": iso_utc(t0 - timedelta(minutes=10)), "windows": [
                {"id": "gemini-5h", "usedPercent": 30, "resetsAt": iso_utc(t0 + timedelta(hours=2))},
                {"id": "gemini-weekly", "usedPercent": 100, "resetsAt": iso_utc(t0 + timedelta(days=3))},
                {"id": "3p-5h", "usedPercent": 0},
                {"id": "3p-weekly", "usedPercent": 25, "resetsAt": iso_utc(t0 - timedelta(hours=1))},
                {"id": "claude-quota", "kind": "other", "usedPercent": 50}]}}), encoding="utf-8")
        v_t3 = quota_view_data(c_state, pol, mine, rows, home=home, now=t0)
        km = next(a for a in v_t3["antigravity"] if a["instance"] == "antigravity_m2")
        g_km, p_km = km["buckets"].get("gemini") or {}, km["buckets"].get("3p") or {}
        ok("Antigravity 多帳號讀 T3 快取：每個帳號各自有數字、週見底算 exhausted、過了重置時間標已重置、不帶出 auth",
           km["quota_source"] == "t3_cache" and g_km.get("five_hour_remaining_pct") == 70.0
           and g_km.get("weekly_remaining_pct") == 0.0 and g_km.get("exhausted") is True
           and p_km.get("weekly_reset_passed") is True and p_km.get("exhausted") is False
           and "example.test" not in json.dumps(v_t3, ensure_ascii=False)
           and t3_agy_quota("../evil", home) is None)
        # agy /usage 比 T3 快取新時用 agy 的
        newer = {"accounts": {"antigravity_m2": {"quota": {"source": "agy_usage", "fetched_at": iso_utc(t0), "stale": False,
                 "buckets": {"gemini": {"weekly_remaining_pct": 55.0}}}}}}
        ok("兩個來源取查詢時間較新的那份",
           effective_agy_quota(newer["accounts"]["antigravity_m2"], "antigravity_m2", home)["source"] == "agy_usage"
           and effective_agy_quota({}, "antigravity_m2", home)["source"] == "t3_cache")
        ok("接手順序：兩桶 4 步，Gemini 冷卻後跳到同帳號 Opus；雙向跨家審查各自跳過同供應商；提示完整列出全部 6 個手動帳號",
           len(p_gen["steps"]) == 4 and p_gen["steps"][0]["status"] == "skipped"
           and p_gen["active_step"]["stage"] == "antigravity_3p"
           and p_rev["steps"][1]["status"] == "skipped" and p_rev["steps"][2]["status"] == "skipped"
           and p_rev["active_step"]["stage"] == "prompt_manual_switch"
           and "跨家審查" in p_rev["steps"][1]["why"]
           and p_rev_g["steps"][0]["status"] == "skipped" and "跨家審查 Gemini" in p_rev_g["steps"][0]["why"]
           and p_rev_g["steps"][2]["status"] == "available"
           and all(k in p_gen["steps"][-1]["why"] for k in ("antigravity_m1", "antigravity_m5", "antigravity_m6")))

        # N06：Antigravity 同桶多實例依額度 weekly-first（冷卻跳過、快到期優先、舊快取排後）
        def agy_row(iid):
            return {"id": iid, "driver": "antigravity", "usage_scope": "auto_dispatch", "enabled": True, "registered": True,
                    "owner": "self", "in_t3": True, "tos_ack": "ok", "auth_mode": "oauth",
                    "terms": {"auto_dispatch": "ok", "verdict": "ok"}}

        def agy_cache(h, iid, *, age_min, w_used, w_reset):
            d = h / ".t3" / "caches"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"{iid}.json").write_text(json.dumps({
                "auth": {"email": "never-read@example.test"},
                "usageLimits": {"checkedAt": iso_utc(t0 - timedelta(minutes=age_min)), "windows": [
                    {"id": "gemini-5h", "usedPercent": 10, "resetsAt": iso_utc(t0 + timedelta(hours=2))},
                    {"id": "gemini-weekly", "usedPercent": w_used, "resetsAt": iso_utc(w_reset)}]}}), encoding="utf-8")

        n06 = Path(tmp) / "n06-home"
        agy_cache(n06, "ag_a", age_min=5, w_used=10, w_reset=t0 + timedelta(days=5))
        agy_cache(n06, "ag_b", age_min=5, w_used=60, w_reset=t0 + timedelta(hours=20))
        agy_cache(n06, "ag_stale", age_min=90, w_used=5, w_reset=t0 + timedelta(hours=6))
        n06_mine = {"instances": {k: {"driver": "antigravity", "classes": ["gemini-pro"]} for k in ("ag_stale", "ag_a", "ag_b")}}
        n06_rows = [agy_row(k) for k in ("ag_stale", "ag_a", "ag_b")]
        s_exp = select_agy_instances(n06_rows, n06_mine, _empty_state(), now=t0, home=n06, shared={})
        ok("N06 Antigravity 快到期優先：48 小時內重置的 ag_b 排第一，舊快取 ag_stale 排在新鮮實例之後",
           s_exp["ordered"] == ["ag_b", "ag_a", "ag_stale"] and "example.test" not in json.dumps(s_exp, ensure_ascii=False))
        cd_doc = {"accounts": {"ag_b": {"cooldowns": {"gemini": {"kind": "quota_exhausted", "since": iso_utc(t0),
                                                                "until": iso_utc(t0 + timedelta(hours=3))}}}}}
        s_cd = select_agy_instances(n06_rows, n06_mine, cd_doc, now=t0, home=n06, shared={})
        ok("N06 Antigravity 冷卻中跳過：ag_b 冷卻不列入排序，改由 ag_a 接手",
           s_cd["chosen"] == "ag_a" and "ag_b" not in s_cd["ordered"])
        s_stale = select_agy_instances(n06_rows, n06_mine, _empty_state(), now=t0, home=n06, shared={}, fresh_sec=2 * 3600)
        ok("N06 Antigravity 新鮮度門檻：90 分鐘前的觀測預設當未知；門檻放寬到 2 小時後 ag_stale（6 小時後重置）才算快到期排第一",
           s_stale["ordered"][0] == "ag_stale")

        # 通知模擬（desktop & webhook 不連網）
        sent_d = send_notification([{"message": "測試"}], "desktop", runner=lambda s: "OmniKit" in s)
        sent_w = send_notification([{"message": "測試"}], "webhook", env={"OMNIKIT_NOTIFY_WEBHOOK_URL": "https://example.test/hook"},
                                   poster=lambda u, b: u.startswith("https://") and b"OmniKit" in b)
        bad_w = send_notification([{"message": "測試"}], "webhook", env={"OMNIKIT_NOTIFY_WEBHOOK_URL": "http://insecure.example"})
        ok("通知通道：desktop 與 webhook 可運作，非 https 外部網址被擋下",
           sent_d["sent"] is True and sent_w["sent"] is True and bad_w["sent"] is False)

    print(f"\n{'account_pool.py selftest：全部通過' if not failures else f'account_pool.py selftest：{len(failures)} 項失敗'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
