# /// script
# requires-python = ">=3.11"
# ///
"""OmniKit 共用主動推播與門鈴通知模組（W3：出口 1）。

職責：
1. 統一提供三種通知管道（零第三方依賴，純標準庫）：
   - desktop：Windows 桌面 Toast（PowerShell WinRT ToastText02；指令固定不變，文字只走環境變數）
   - telegram：Telegram Bot API sendMessage（僅由環境變數或本機私密檔讀取 token/chat_id，絕不落盤與印出原文）
   - webhook：HTTPS 或本機 127.0.0.1/localhost JSON Webhook
2. 狀態跳變偵測（比對前後兩次 snapshot.json）：
   - 首次無基準快照絕不誤炸通知
   - 僅在專案新進入高優 blocked_on_me（urgent_blocked）或出現新阻塞原因，或結構化里程碑向前推進時產生極簡通知卡
   - 自動忽略陳年擱置（stale_pending / active_deferred）與停泊雜訊
3. 24 小時去重冷卻帳本（~/.omnikit/cockpit/doorbell-state.json）：
   - 同一 (project_id, event_kind, fingerprint) 24 小時內只推一次；全管道失敗時不鎖冷卻
   - 全管道失敗的事件記進 doorbell-pending.json，之後的巡檢逐次拉長間隔補發；事情已解決或逾 24 小時就丟棄
   - 遇 CI、OMNIKIT_NO_NOTIFY、「OmniKit 通知靜音」（notify/mute.json）或盲審／記憶隔離旗標自動靜默

用法：
  uv run engine/scripts/notify.py --selftest
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

try:
    import statedir as _statedir  # type: ignore
except ImportError:
    _statedir = None

import file_lock

DEFAULT_COOLDOWN_S = 24 * 3600
RETENTION_S = 7 * 24 * 3600
PENDING_TTL_S = 24 * 3600
RETRY_MAX_DELAY_S = 3600
# 要蓋過別的行程正在送的那一批（每個管道最多等 10 秒）
LOCK_TIMEOUT_S = 120.0
DEFAULT_DOORBELL_CHANNELS = ("desktop", "telegram")
TELEGRAM_API_BASE = "https://api.telegram.org"

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off", ""})
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SAFE_LINK_RE = re.compile(
    r"^(?:t3-thread|t3)://|^https://app\.t3\.codes/|^http://(?:127\.0\.0\.1|localhost)(?::\d+)?/",
    re.IGNORECASE,
)
_SECRET_PATTERNS = (
    re.compile(r"(?i)bot\d{5,}:[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bya29\.[A-Za-z0-9._-]{10,}"),
    re.compile(r'(?i)(token|api_key|password|secret)["\']?\s*[:=]\s*["\']?[^\s"\',}]{6,}'),
)

# PowerShell 把彎引號（U+2018、U+2019、U+201A、U+201B）也當單引號，跳脫很容易漏；所以指令是常數，
# 標題與內文一律由子行程的環境變數帶入，絕不拼進指令。CreateTextNode 會自己做 XML 轉義，這裡不能先轉。
TOAST_TITLE_ENV = "OMNIKIT_TOAST_TITLE"
TOAST_MESSAGE_ENV = "OMNIKIT_TOAST_MESSAGE"
TOAST_BUILD_PS = (
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
    "$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
    "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
    "$t = $xml.GetElementsByTagName('text');"
    f"$t.Item(0).AppendChild($xml.CreateTextNode([string]$env:{TOAST_TITLE_ENV})) > $null;"
    f"$t.Item(1).AppendChild($xml.CreateTextNode([string]$env:{TOAST_MESSAGE_ENV})) > $null;"
)
TOAST_SHOW_PS = (
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml);"
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('OmniKit').Show($toast)"
)

# 測試用的替身：收到「標題\n內文」（兩段都已清成單行），也就是實際要顯示的原文
DesktopRunner = Callable[[str], bool]
HttpPoster = Callable[[str, bytes], bool]


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_ts(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _clean_line(text: Any, limit: int = 240) -> str:
    s = _CTRL_RE.sub(" ", str(text or "")).strip()
    s = " ".join(s.split())
    return s[:limit] + ("…" if len(s) > limit else "")


def redact_secrets(text: Any, *, extra_secrets: tuple[str, ...] = (), limit: int = 240) -> str:
    """遮罩所有疑似金鑰與明文憑證，確保錯誤與日誌絕不洩密。"""
    s = str(text or "")
    for sec in extra_secrets:
        val = str(sec or "").strip()
        if len(val) >= 4:
            s = s.replace(val, "[REDACTED]")
    for pat in _SECRET_PATTERNS:
        s = pat.sub("[REDACTED]", s)
    return _clean_line(s, limit=limit)


def _is_truthy(val: Any) -> bool:
    return str(val or "").strip().lower() in _TRUTHY


def _is_falsy_explicit(val: Any) -> bool:
    s = str(val or "").strip().lower()
    return s in ("0", "false", "no", "off")


def _is_muted(state_dir: Path) -> bool:
    """「OmniKit 通知靜音」：與 tips.py 共用 notify/mute.json 的 all。"""
    try:
        doc = json.loads((state_dir / "notify" / "mute.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and bool(doc.get("all"))


def silence_reason(env: dict[str, str] | None = None, state_dir: Path | None = None) -> str | None:
    """檢查全域靜默與隔離旗標（CI、OMNIKIT_NO_NOTIFY、通知靜音、盲審／記憶隔離）。"""
    e = os.environ if env is None else env
    ci_val = str(e.get("CI") or "").strip().lower()
    if ci_val and ci_val not in _FALSY:
        return "CI 環境自動靜默"
    if _is_truthy(e.get("OMNIKIT_NO_NOTIFY")):
        return "已設定 OMNIKIT_NO_NOTIFY 靜默"
    if _is_falsy_explicit(e.get("OMNIKIT_MEM")) or _is_truthy(e.get("OMNIKIT_BLIND_EVAL")):
        return "記憶／盲審隔離模式靜默"
    # 與 mem_gate.py G1 同一套判定：這兩個旗標只要有值就算隔離
    if any(str(e.get(k) or "").strip() for k in ("OMNIKIT_BLIND", "OMNIKIT_EVAL_ISOLATED")):
        return "記憶／盲審隔離模式靜默"
    if state_dir is not None and _is_muted(state_dir):
        return "已開啟 OmniKit 通知靜音"
    return None


def _default_state_dir(env: dict[str, str] | None = None) -> Path:
    e = os.environ if env is None else env
    raw = str(e.get("OMNIKIT_STATE_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    if _statedir is not None:
        return _statedir.state_dir()
    return Path.home() / ".omnikit"


def _load_local_secrets(state_dir: Path | None) -> dict[str, str]:
    """唯讀載入本機私密通知設定（~/.omnikit/notify-secrets.json，絕不入版控與回傳）。"""
    if state_dir is None:
        return {}
    path = state_dir / "notify-secrets.json"
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    return {str(k): str(v).strip() for k, v in doc.items() if isinstance(v, (str, int)) and str(v).strip()}


def _is_safe_webhook_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme == "https" and bool(parsed.hostname):
        return True
    return parsed.scheme == "http" and (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")


def _safe_link(url: Any) -> str:
    s = str(url or "").strip()
    return s if _SAFE_LINK_RE.match(s) else ""


def _post_json(url: str, payload: bytes, *, user_agent: str = "omnikit-notify", timeout: float = 10.0) -> tuple[bool, str | None]:
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": user_agent},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ok = 200 <= int(getattr(resp, "status", 0)) < 300
            return ok, None if ok else f"HTTP {getattr(resp, 'status', 'unknown')}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return False, str(exc)


# ---------- 三大通知管道 ----------


def send_desktop(
    title: str,
    message: str,
    *,
    env: dict[str, str] | None = None,
    runner: DesktopRunner | None = None,
) -> dict[str, Any]:
    """透過 Windows WinRT Toast 發送桌面通知。"""
    e = os.environ if env is None else env
    if _is_truthy(e.get("OMNIKIT_NO_NOTIFY")):
        return {"sent": False, "mode": "desktop", "reason": "已設定 OMNIKIT_NO_NOTIFY 靜默"}
    if runner is None:
        ci_val = str(e.get("CI") or "").strip().lower()
        if ci_val and ci_val not in _FALSY:
            return {"sent": False, "mode": "desktop", "reason": "CI 環境自動靜默"}
    if os.name != "nt" and runner is None:
        return {"sent": False, "mode": "desktop", "reason": "桌面 Toast 目前只在 Windows 實作", "skipped": True}

    toast_title = _clean_line(title, limit=80) or "OmniKit 通知"
    toast_msg = _clean_line(message, limit=240)
    if runner is not None:
        try:
            ok = bool(runner(f"{toast_title}\n{toast_msg}"))
            return {"sent": ok, "mode": "desktop", "reason": None if ok else "桌面通知執行失敗"}
        except Exception as exc:  # noqa: BLE001
            return {"sent": False, "mode": "desktop", "reason": redact_secrets(exc)}
    try:
        encoded = base64.b64encode((TOAST_BUILD_PS + TOAST_SHOW_PS).encode("utf-16-le")).decode("ascii")
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-EncodedCommand", encoded],
            capture_output=True,
            timeout=10,
            check=False,
            env={**os.environ, TOAST_TITLE_ENV: toast_title, TOAST_MESSAGE_ENV: toast_msg},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {"sent": proc.returncode == 0, "mode": "desktop", "reason": None if proc.returncode == 0 else f"exit {proc.returncode}"}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"sent": False, "mode": "desktop", "reason": redact_secrets(exc)}


def send_webhook(
    title: str,
    message: str,
    *,
    count: int = 1,
    extra: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    poster: HttpPoster | None = None,
) -> dict[str, Any]:
    """透過 HTTPS（或本機 127.0.0.1/localhost）Webhook 發送 JSON 通知。"""
    e = os.environ if env is None else env
    if _is_truthy(e.get("OMNIKIT_NO_NOTIFY")):
        return {"sent": False, "mode": "webhook", "reason": "已設定 OMNIKIT_NO_NOTIFY 靜默"}
    if poster is None:
        ci_val = str(e.get("CI") or "").strip().lower()
        if ci_val and ci_val not in _FALSY:
            return {"sent": False, "mode": "webhook", "reason": "CI 環境自動靜默"}

    local_sec = _load_local_secrets(state_dir)
    url = str(e.get("OMNIKIT_NOTIFY_WEBHOOK_URL") or local_sec.get("webhook_url") or "").strip()
    if not url:
        return {"sent": False, "mode": "webhook", "reason": "未設定環境變數 OMNIKIT_NOTIFY_WEBHOOK_URL", "skipped": True}
    if not _is_safe_webhook_url(url):
        return {"sent": False, "mode": "webhook", "reason": "Webhook 網址必須是 https://（或本機 127.0.0.1）", "skipped": True}

    body_doc: dict[str, Any] = {"title": _clean_line(title, limit=120), "message": _clean_line(message, limit=600), "count": int(count)}
    if extra:
        body_doc.update(extra)
    payload = json.dumps(body_doc, ensure_ascii=False).encode("utf-8")
    if poster is not None:
        try:
            ok = bool(poster(url, payload))
            return {"sent": ok, "mode": "webhook", "reason": None if ok else "webhook 推播失敗"}
        except Exception as exc:  # noqa: BLE001
            return {"sent": False, "mode": "webhook", "reason": redact_secrets(exc, extra_secrets=(url,))}

    ok, err = _post_json(url, payload, user_agent="omnikit-notify")
    return {"sent": ok, "mode": "webhook", "reason": redact_secrets(err, extra_secrets=(url,)) if err else None}


def send_telegram(
    title: str,
    message: str,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    poster: HttpPoster | None = None,
) -> dict[str, Any]:
    """透過 Telegram Bot API（標準庫 urllib）發送純文字門鈴卡片；絕不記錄或外洩 Bot Token。"""
    e = os.environ if env is None else env
    if _is_truthy(e.get("OMNIKIT_NO_NOTIFY")):
        return {"sent": False, "mode": "telegram", "reason": "已設定 OMNIKIT_NO_NOTIFY 靜默"}
    if poster is None:
        ci_val = str(e.get("CI") or "").strip().lower()
        if ci_val and ci_val not in _FALSY:
            return {"sent": False, "mode": "telegram", "reason": "CI 環境自動靜默"}

    local_sec = _load_local_secrets(state_dir)
    token = str(e.get("OMNIKIT_TELEGRAM_BOT_TOKEN") or local_sec.get("telegram_bot_token") or "").strip()
    chat_id = str(e.get("OMNIKIT_TELEGRAM_CHAT_ID") or local_sec.get("telegram_chat_id") or "").strip()
    if not token or not chat_id:
        return {"sent": False, "mode": "telegram", "reason": "未設定 Telegram Bot Token 或 Chat ID", "skipped": True}

    text = f"{_clean_line(title, limit=120)}\n{str(message or '').strip()}"[:1200]
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    payload = json.dumps(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
        ensure_ascii=False,
    ).encode("utf-8")

    if poster is not None:
        try:
            ok = bool(poster(url, payload))
            return {"sent": ok, "mode": "telegram", "reason": None if ok else "telegram 推播失敗"}
        except Exception as exc:  # noqa: BLE001
            return {"sent": False, "mode": "telegram", "reason": redact_secrets(exc, extra_secrets=(token, url))}

    ok, err = _post_json(url, payload, user_agent="omnikit-notify")
    return {"sent": ok, "mode": "telegram", "reason": redact_secrets(err, extra_secrets=(token, url)) if err else None}


def send_notification(
    alerts: list[dict[str, Any]],
    mode: str = "hook",
    *,
    title: str = "OmniKit 帳號警示",
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    runner: DesktopRunner | None = None,
    poster: HttpPoster | None = None,
) -> dict[str, Any]:
    """向下相容 account_pool.py 的統一通知入口：none / hook / desktop / webhook / telegram。"""
    if not alerts or mode in ("none", "hook"):
        return {"sent": False, "mode": mode, "reason": "無警示或由對話 hook 顯示"}
    body = "；".join(str(a.get("message") or "") for a in alerts[:3] if isinstance(a, dict))
    if mode == "desktop":
        return send_desktop(title, body, env=env, runner=runner)
    if mode == "webhook":
        return send_webhook(title, body, count=len(alerts), env=env, state_dir=state_dir, poster=poster)
    if mode == "telegram":
        return send_telegram(title, body, env=env, state_dir=state_dir, poster=poster)
    return {"sent": False, "mode": mode, "reason": f"不支援的通知模式：{mode}"}


# ---------- 狀態跳變偵測（前後兩次 snapshot.json 比對） ----------


def _norm_reasons(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        txt = _clean_line(item, limit=120)
        if txt and txt not in out:
            out.append(txt)
    return out[:6]


_COUNTED_REASON_RE = re.compile(r"^(\d+) ([^：（]+)(.*)$")


def _reason_parts(reason: str) -> tuple[str, int | None, str]:
    """把「3 件等你決定」拆成（種類, 件數, 細節）；括號裡的補充說明會自己變動，不算細節。"""
    m = _COUNTED_REASON_RE.match(reason)
    if m is None:
        return reason, None, ""
    return m.group(2).strip(), int(m.group(1)), re.sub(r"（[^）]*）", "", m.group(3)).strip()


def _new_reasons(curr: list[str], prev: list[str]) -> list[str]:
    """真的多出來的阻塞原因：新種類、件數變多，或件數相同但換了對象。件數變少是有進展，不響鈴。"""
    before = {kind: (count, detail) for kind, count, detail in map(_reason_parts, prev)}
    out = []
    for reason in curr:
        kind, count, detail = _reason_parts(reason)
        if kind not in before:
            out.append(reason)
            continue
        old_count, old_detail = before[kind]
        if count is not None and old_count is not None and (count > old_count or (count == old_count and detail != old_detail)):
            out.append(reason)
    return out


def _is_urgent_blocked(proj: dict[str, Any] | None) -> bool:
    if not isinstance(proj, dict):
        return False
    return str(proj.get("lane") or "") == "blocked_on_me" and str(proj.get("block_tier") or "") == "urgent_blocked"


def _int_or_none(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _event_fingerprint(project_id: str, event_kind: str, basis: str) -> str:
    raw = f"{project_id.casefold()}|{event_kind}|{_clean_line(basis, limit=240)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _event_base(proj: dict[str, Any], base: str) -> dict[str, Any]:
    pid = str(proj["id"])
    ms = proj.get("milestone") if isinstance(proj.get("milestone"), dict) else {}
    return {
        "project_id": pid,
        "name": _clean_line(proj.get("name") or pid, limit=60),
        "phase": _clean_line(ms.get("current_phase") or "", limit=60) or "進行中",
        "link": _safe_link(proj.get("primary_t3_url")) or f"{base}/#devmap?project={pid}",
    }


def _urgent_event(proj: dict[str, Any], reasons: list[str], base: str) -> dict[str, Any]:
    head = _event_base(proj, base)
    focus = reasons or [head["phase"]]
    summary = "；".join(focus[:2])
    return {
        **head,
        "event_kind": "urgent_blocked",
        "fingerprint": _event_fingerprint(head["project_id"], "urgent_blocked", "|".join(sorted(focus[:3]))),
        "reason_kinds": [_reason_parts(r)[0] for r in focus],
        "summary": summary,
        "title": f"OmniKit 等你決定｜{head['name']}",
        "message": f"[{head['phase']}] {summary}\n{head['link']}",
    }


def _milestone_event(proj: dict[str, Any], prev_done: int, base: str) -> dict[str, Any]:
    head = _event_base(proj, base)
    ms = proj["milestone"]
    spec = str(ms.get("active_spec_id") or "")
    done, total = int(ms["milestones_done"]), int(ms["milestones_total"])
    pct = _int_or_none(ms.get("pct"))
    if pct is None:
        pct = max(0, min(100, round(done * 100 / total)))
    completed = done >= total or pct >= 100
    next_ms = _clean_line(ms.get("next_milestone") or "", limit=80)
    tail = f" · 下一步：{next_ms}" if (next_ms and not completed) else ""
    summary = f"進度 {prev_done} -> {done}/{total} ({pct}%){tail}"
    return {
        **head,
        "event_kind": "milestone_advance",
        "fingerprint": _event_fingerprint(head["project_id"], "milestone_advance", f"{spec}|{done}/{total}"),
        "spec_id": spec,
        "prev_done": prev_done,
        "done": done,
        "summary": summary,
        "title": f"OmniKit 里程碑{'完成' if completed else '推進'}｜{head['name']}",
        "message": f"[{head['phase']}] {summary}\n{head['link']}",
    }


def detect_snapshot_transitions(
    prev_snap: dict[str, Any] | None,
    curr_snap: dict[str, Any] | None,
    *,
    dashboard_base: str = "http://127.0.0.1:3780",
) -> list[dict[str, Any]]:
    """比對前後兩次 snapshot.json，僅抽取「新進入高優卡關」與「里程碑向前推進」事件。"""
    if not isinstance(prev_snap, dict) or not isinstance(curr_snap, dict):
        return []
    prev_list = prev_snap.get("projects")
    curr_list = curr_snap.get("projects")
    if not isinstance(prev_list, list) or not isinstance(curr_list, list):
        return []

    prev_by_id: dict[str, dict[str, Any]] = {
        str(p.get("id") or "").casefold(): p
        for p in prev_list
        if isinstance(p, dict) and p.get("id")
    }

    events: list[dict[str, Any]] = []
    base = dashboard_base.rstrip("/")
    for curr in curr_list:
        if not isinstance(curr, dict) or not curr.get("id"):
            continue
        pid = str(curr["id"])
        prev = prev_by_id.get(pid.casefold())
        ms = curr.get("milestone") if isinstance(curr.get("milestone"), dict) else {}

        # 1. 新進入高優卡關（urgent_blocked）或出現新的阻塞原因
        if _is_urgent_blocked(curr):
            curr_reasons = _norm_reasons(curr.get("block_reasons"))
            prev_urgent = _is_urgent_blocked(prev)
            prev_reasons = _norm_reasons((prev or {}).get("block_reasons")) if prev_urgent else []
            new_reasons = _new_reasons(curr_reasons, prev_reasons)
            if (not prev_urgent) or bool(new_reasons):
                events.append(_urgent_event(curr, new_reasons or curr_reasons, base))

        # 2. 結構化里程碑向前推進（需要前一次存在同一專案基準，防首次建檔誤報）
        if prev is not None:
            prev_ms = prev.get("milestone") if isinstance(prev.get("milestone"), dict) else {}
            c_done = _int_or_none(ms.get("milestones_done"))
            c_tot = _int_or_none(ms.get("milestones_total"))
            p_done = _int_or_none(prev_ms.get("milestones_done"))
            c_spec = str(ms.get("active_spec_id") or "")
            p_spec = str(prev_ms.get("active_spec_id") or "")
            same_track = (not c_spec and not p_spec) or (c_spec == p_spec)
            if same_track and c_done is not None and c_tot is not None and c_tot > 0 and p_done is not None and c_done > p_done:
                events.append(_milestone_event(curr, p_done, base))

    return events


# ---------- 24 小時去重冷卻帳本與派送 ----------


def doorbell_state_path(state_dir: Path) -> Path:
    return state_dir / "cockpit" / "doorbell-state.json"


def doorbell_pending_path(state_dir: Path) -> Path:
    return state_dir / "cockpit" / "doorbell-pending.json"


def _event_key(ev: dict[str, Any]) -> str:
    return f"{ev['project_id']}|{ev['event_kind']}|{ev['fingerprint']}"


def _load_pending(path: Path) -> dict[str, dict[str, Any]]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    items = doc.get("pending") if isinstance(doc, dict) else None
    if not isinstance(items, dict):
        return {}
    need = ("project_id", "event_kind", "fingerprint", "title", "message", "link")
    return {
        k: rec
        for k, rec in items.items()
        if isinstance(rec, dict) and isinstance(rec.get("event"), dict) and all(isinstance(rec["event"].get(f), str) for f in need)
    }


def _refresh_event(ev: dict[str, Any], curr_snap: dict[str, Any], base: str, covered: set[str]) -> dict[str, Any] | None:
    """補發前照現況重寫文字；事情已解決、已被更新的進度取代，或這一輪的新事件已講到（covered）就回 None。"""
    pid = ev["project_id"].casefold()
    proj = next((p for p in curr_snap.get("projects") or [] if isinstance(p, dict) and str(p.get("id") or "").casefold() == pid), None)
    if ev["event_kind"] == "urgent_blocked":
        if not _is_urgent_blocked(proj):
            return None
        reasons = _norm_reasons(proj.get("block_reasons"))
        if not reasons:
            return None if covered else _urgent_event(proj, [], base)
        wanted = set(ev.get("reason_kinds") or [])
        left = [r for r in reasons if (not wanted or _reason_parts(r)[0] in wanted) and _reason_parts(r)[0] not in covered]
        return _urgent_event(proj, left, base) if left else None
    # 里程碑推進：同一份規格才比得出新舊；專案不在快照裡或已換下一份規格時，原本那句仍是事實，照舊送
    ms = proj.get("milestone") if isinstance(proj, dict) and isinstance(proj.get("milestone"), dict) else {}
    done, prev_done = _int_or_none(ms.get("milestones_done")), _int_or_none(ev.get("prev_done"))
    if done is None or prev_done is None or str(ms.get("active_spec_id") or "") != str(ev.get("spec_id") or ""):
        return ev
    if done != _int_or_none(ev.get("done")) or (_int_or_none(ms.get("milestones_total")) or 0) <= 0:
        return None
    return _milestone_event(proj, prev_done, base)


def _retry_delay_s(attempts: int) -> int:
    """第一次失敗後下一輪就補發，之後逐次加倍，最長一小時。"""
    return 0 if attempts <= 1 else min(RETRY_MAX_DELAY_S, 60 * 2 ** min(attempts, 10))


def _load_doorbell_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema_version": 1, "sent": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema_version": 1, "sent": {}}
    if not isinstance(doc, dict) or not isinstance(doc.get("sent"), dict):
        return {"schema_version": 1, "sent": {}}
    return {"schema_version": 1, "sent": dict(doc["sent"])}


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    file_lock.atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _doorbell_lock(state_dir: Path):
    """去重帳本與補發清單共用一把鎖（跨執行緒、跨行程）：讀、送、寫要一氣呵成，否則會重複響鈴或互蓋紀錄。"""
    return file_lock.reentrant_file_lock(state_dir / "cockpit" / "doorbell.lock", timeout=LOCK_TIMEOUT_S)


def normalize_channels(channels: Any) -> list[str]:
    """管道名稱去空白、轉小寫後去重，保留原順序：["Desktop", "desktop"] 只響一次。"""
    return list(dict.fromkeys(c for c in (str(raw).strip().lower() for raw in channels) if c))


def dispatch_doorbell_events(
    state_dir: Path,
    events: list[dict[str, Any]],
    *,
    channels: tuple[str, ...] | list[str] = DEFAULT_DOORBELL_CHANNELS,
    cooldown_s: int = DEFAULT_COOLDOWN_S,
    now: datetime | None = None,
    env: dict[str, str] | None = None,
    runner: DesktopRunner | None = None,
    poster: HttpPoster | None = None,
) -> dict[str, Any]:
    """對跳變事件套用 24h 去重冷卻並派送到啟用管道（僅於成功送出時寫入冷卻帳本）。"""
    e = os.environ if env is None else env
    ch_list = normalize_channels(channels)
    reason = silence_reason(e, state_dir)
    if reason is not None:
        return {
            "silenced": True,
            "reason": reason,
            "channels": ch_list,
            "events": len(events),
            "sent": 0,
            "deduped": 0,
            "results": [],
        }
    if not events or not ch_list:
        return {
            "silenced": False,
            "reason": None,
            "channels": ch_list,
            "events": len(events),
            "sent": 0,
            "deduped": 0,
            "results": [],
        }

    with _doorbell_lock(state_dir):
        return _dispatch_locked(state_dir, events, ch_list, cooldown_s=cooldown_s, now=now, env=e, runner=runner, poster=poster)


def _dispatch_locked(
    state_dir: Path,
    events: list[dict[str, Any]],
    ch_list: list[str],
    *,
    cooldown_s: int,
    now: datetime | None,
    env: Any,
    runner: DesktopRunner | None,
    poster: HttpPoster | None,
) -> dict[str, Any]:
    e = env
    now_dt = _utc_now(now)
    path = doorbell_state_path(state_dir)
    ledger = _load_doorbell_state(path)
    sent_map: dict[str, Any] = ledger["sent"]

    # 順手清理超過保留期的舊去重紀錄
    dirty = False
    for k in list(sent_map.keys()):
        rec = sent_map.get(k)
        ts = _parse_ts(rec.get("ts") if isinstance(rec, dict) else rec)
        if ts is None or (now_dt - ts).total_seconds() > RETENTION_S:
            sent_map.pop(k, None)
            dirty = True

    sent_count = 0
    deduped_count = 0
    results: list[dict[str, Any]] = []

    for ev in events:
        key = _event_key(ev)
        prev_rec = sent_map.get(key)
        prev_ts = _parse_ts(prev_rec.get("ts") if isinstance(prev_rec, dict) else prev_rec)
        if prev_ts is not None and 0 <= (now_dt - prev_ts).total_seconds() < cooldown_s:
            deduped_count += 1
            results.append({"key": key, "status": "deduped", "channels": []})
            continue

        delivered: list[str] = []
        ch_outcomes: list[dict[str, Any]] = []
        for ch in ch_list:
            if ch == "desktop":
                r = send_desktop(ev["title"], ev["message"], env=e, runner=runner)
            elif ch == "telegram":
                r = send_telegram(ev["title"], ev["message"], env=e, state_dir=state_dir, poster=poster)
            elif ch == "webhook":
                r = send_webhook(
                    ev["title"],
                    ev["message"],
                    count=1,
                    extra={"project_id": ev["project_id"], "event_kind": ev["event_kind"], "link": ev["link"]},
                    env=e,
                    state_dir=state_dir,
                    poster=poster,
                )
            else:
                r = {"sent": False, "mode": ch, "reason": f"不支援的通知模式：{ch}", "skipped": True}
            ch_outcomes.append(r)
            if r.get("sent"):
                delivered.append(ch)

        if delivered:
            sent_count += 1
            sent_map[key] = {
                "ts": _iso_utc(now_dt),
                "project_id": ev["project_id"],
                "event_kind": ev["event_kind"],
                "channels": delivered,
            }
            dirty = True
            results.append({"key": key, "status": "sent", "channels": delivered, "outcomes": ch_outcomes})
        else:
            results.append({"key": key, "status": "not_sent", "channels": [], "outcomes": ch_outcomes})

    if dirty:
        _write_json_atomic(path, ledger)

    return {
        "silenced": False,
        "reason": None,
        "channels": ch_list,
        "events": len(events),
        "sent": sent_count,
        "deduped": deduped_count,
        "results": results,
    }


def process_snapshot_doorbell(
    state_dir: Path,
    prev_snap: dict[str, Any] | None,
    curr_snap: dict[str, Any] | None,
    *,
    channels: tuple[str, ...] | list[str] = DEFAULT_DOORBELL_CHANNELS,
    dashboard_base: str = "http://127.0.0.1:3780",
    cooldown_s: int = DEFAULT_COOLDOWN_S,
    now: datetime | None = None,
    env: dict[str, str] | None = None,
    runner: DesktopRunner | None = None,
    poster: HttpPoster | None = None,
) -> dict[str, Any]:
    """一站式門鈴入口：比對快照跳變、補上先前送不出去的事件 → 24h 去重 → 推播啟用管道。"""
    events = detect_snapshot_transitions(prev_snap, curr_snap, dashboard_base=dashboard_base)
    batch = {_event_key(ev): ev for ev in events}
    with _doorbell_lock(state_dir):
        return _process_locked(
            state_dir, batch, curr_snap, base=dashboard_base.rstrip("/"),
            channels=channels, cooldown_s=cooldown_s, now=now, env=env, runner=runner, poster=poster,
        )


def _process_locked(
    state_dir: Path,
    batch: dict[str, dict[str, Any]],
    curr_snap: dict[str, Any] | None,
    *,
    base: str,
    now: datetime | None,
    **dispatch_kw: Any,
) -> dict[str, Any]:
    now_dt = _utc_now(now)
    path = doorbell_pending_path(state_dir)
    loaded = _load_pending(path)
    covered: dict[str, set[str]] = {}
    for ev in batch.values():
        covered.setdefault(ev["project_id"].casefold(), set()).update(ev.get("reason_kinds") or [])

    pending: dict[str, dict[str, Any]] = {}
    for key, rec in loaded.items():
        first = _parse_ts(rec.get("first_failed_at"))
        if first is None or (now_dt - first).total_seconds() > PENDING_TTL_S:
            continue
        if isinstance(curr_snap, dict):
            ev = _refresh_event(rec["event"], curr_snap, base, covered.get(rec["event"]["project_id"].casefold(), set()))
            if ev is None:
                continue
            key, rec = _event_key(ev), {**rec, "event": ev}
        # 重寫後可能變成同一件事：留較晚才失敗的那筆，補發期限與間隔照它算
        twin = pending.get(key)
        if twin is None or first > (_parse_ts(twin.get("first_failed_at")) or first):
            pending[key] = rec

    if isinstance(curr_snap, dict):
        for key, rec in pending.items():
            last = _parse_ts(rec.get("last_failed_at"))
            waited = (now_dt - last).total_seconds() if last is not None else RETRY_MAX_DELAY_S
            if key not in batch and waited >= _retry_delay_s(_int_or_none(rec.get("attempts")) or 0):
                batch[key] = rec["event"]

    res = dispatch_doorbell_events(state_dir, list(batch.values()), now=now, **dispatch_kw)

    for item in res["results"]:
        key = item["key"]
        # 沒設定或不支援的管道重試也不會成功，只有真的試過而失敗的才排補發
        if item["status"] != "not_sent" or all(o.get("skipped") for o in item["outcomes"]):
            pending.pop(key, None)
            continue
        old = pending.get(key) or {}
        pending[key] = {
            "event": batch[key],
            "attempts": (_int_or_none(old.get("attempts")) or 0) + 1,
            "first_failed_at": old.get("first_failed_at") or _iso_utc(now_dt),
            "last_failed_at": _iso_utc(now_dt),
        }
    if pending != loaded:
        _write_json_atomic(path, {"schema_version": 1, "pending": pending})
    return res


# ---------- 離線自我測試 ----------


def selftest() -> int:
    failures: list[str] = []

    def ok(name: str, cond: bool) -> None:
        if cond:
            print(f"ok   {name}")
        else:
            print(f"FAIL {name}")
            failures.append(name)

    with tempfile.TemporaryDirectory(prefix="omnikit-notify-st-") as td:
        sdir = Path(td)
        t0 = datetime(2026, 12, 15, 8, 0, 0, tzinfo=UTC)

        # 1. 三管道離線發送與安全護欄
        seen_toast: list[str] = []
        r_desk = send_desktop("OmniKit 測試", "A & B <tag> 'q' \u2019); evil #", env={}, runner=lambda t: (seen_toast.append(t) or True))
        ok("desktop Toast 文字原樣傳遞、不先轉義", r_desk["sent"] and seen_toast == ["OmniKit 測試\nA & B <tag> 'q' \u2019); evil #"])
        ok("desktop 指令是常數，只從環境變數取文字",
           f"$env:{TOAST_TITLE_ENV}" in TOAST_BUILD_PS and f"$env:{TOAST_MESSAGE_ENV}" in TOAST_BUILD_PS)

        seen_tg: list[tuple[str, bytes]] = []
        fake_tok = "123456789:" + "FAKE_SAMPLE_TOKEN_" + "000001"
        r_tg = send_telegram(
            "OmniKit 門鈴",
            "Alpha 等你決定",
            env={"OMNIKIT_TELEGRAM_BOT_TOKEN": fake_tok, "OMNIKIT_TELEGRAM_CHAT_ID": "998877"},
            poster=lambda u, b: (seen_tg.append((u, b)) or True),
        )
        ok("telegram 透過環境變數送出 JSON 卡片", r_tg["sent"] and seen_tg[0][0].endswith("/sendMessage") and b"998877" in seen_tg[0][1])

        def boom_post(u: str, _b: bytes) -> bool:
            raise RuntimeError(f"failed calling {u}")

        r_tg_err = send_telegram(
            "OmniKit 門鈴",
            "boom",
            env={"OMNIKIT_TELEGRAM_BOT_TOKEN": fake_tok, "OMNIKIT_TELEGRAM_CHAT_ID": "998877"},
            poster=boom_post,
        )
        ok("telegram 錯誤訊息必遮罩 Bot Token（零外洩）", (not r_tg_err["sent"]) and fake_tok not in (r_tg_err["reason"] or "") and "[REDACTED]" in (r_tg_err["reason"] or ""))

        r_wh_bad = send_webhook("t", "m", env={"OMNIKIT_NOTIFY_WEBHOOK_URL": "http://localhost.evil.test/h"})
        ok("webhook 擋下偽裝 localhost.evil.test 的非 HTTPS 網址", not r_wh_bad["sent"])

        # 2. 狀態跳變偵測（首次不炸、急迫卡關觸發、陳年擱置不炸、里程碑推進觸發）
        snap0 = {
            "projects": [
                {"id": "Alpha", "name": "Alpha", "lane": "active", "block_tier": "none", "milestone": {"milestones_done": 1, "milestones_total": 3, "pct": 33, "current_phase": "W1"}},
                {"id": "OldProj", "name": "OldProj", "lane": "blocked_on_me", "block_tier": "stale_pending", "block_reasons": ["陳年待決"]},
            ]
        }
        snap1 = {
            "projects": [
                {"id": "Alpha", "name": "Alpha", "lane": "blocked_on_me", "block_tier": "urgent_blocked", "block_reasons": ["新拍板 PR #101"], "primary_t3_url": "t3-thread://v2/e/alpha", "milestone": {"milestones_done": 2, "milestones_total": 3, "pct": 67, "current_phase": "W2"}},
                {"id": "OldProj", "name": "OldProj", "lane": "blocked_on_me", "block_tier": "stale_pending", "block_reasons": ["陳年待決"]},
            ]
        }
        ok("首次無前份快照不誤炸事件", detect_snapshot_transitions(None, snap1) == [])
        evs = detect_snapshot_transitions(snap0, snap1)
        kinds = [e["event_kind"] for e in evs]
        ok("比對快照偵測急迫卡關與里程碑推進，忽略陳年擱置", kinds == ["urgent_blocked", "milestone_advance"] and all(e["project_id"] == "Alpha" for e in evs))

        # 3. 24h 去重冷卻與過期重發
        res1 = process_snapshot_doorbell(
            sdir, snap0, snap1, channels=["desktop", "telegram"], now=t0,
            env={"OMNIKIT_TELEGRAM_BOT_TOKEN": fake_tok, "OMNIKIT_TELEGRAM_CHAT_ID": "998877"},
            runner=lambda _s: True, poster=lambda _u, _b: True,
        )
        res2 = process_snapshot_doorbell(
            sdir, snap0, snap1, channels=["desktop", "telegram"], now=t0 + timedelta(hours=23),
            env={"OMNIKIT_TELEGRAM_BOT_TOKEN": fake_tok, "OMNIKIT_TELEGRAM_CHAT_ID": "998877"},
            runner=lambda _s: True, poster=lambda _u, _b: True,
        )
        res3 = process_snapshot_doorbell(
            sdir, snap0, snap1, channels=["desktop", "telegram"], now=t0 + timedelta(hours=25),
            env={"OMNIKIT_TELEGRAM_BOT_TOKEN": fake_tok, "OMNIKIT_TELEGRAM_CHAT_ID": "998877"},
            runner=lambda _s: True, poster=lambda _u, _b: True,
        )
        ok("24 小時內相同事件去重不重推，逾 24 小時可再推", res1["sent"] == 2 and res2["sent"] == 0 and res2["deduped"] == 2 and res3["sent"] == 2)

        # 4. 靜默閘門（CI / OMNIKIT_NO_NOTIFY / 記憶隔離）
        s_ci = process_snapshot_doorbell(sdir, snap0, snap1, now=t0 + timedelta(hours=60), env={"CI": "true"}, runner=lambda _s: True)
        s_no = process_snapshot_doorbell(sdir, snap0, snap1, now=t0 + timedelta(hours=60), env={"OMNIKIT_NO_NOTIFY": "1"}, runner=lambda _s: True)
        s_iso = process_snapshot_doorbell(sdir, snap0, snap1, now=t0 + timedelta(hours=60), env={"OMNIKIT_MEM": "off"}, runner=lambda _s: True)
        ok("CI / OMNIKIT_NO_NOTIFY / OMNIKIT_MEM=off 一律靜默", s_ci["silenced"] and s_no["silenced"] and s_iso["silenced"])
        ok("OMNIKIT_BLIND / OMNIKIT_EVAL_ISOLATED 有值就靜默", all(silence_reason({k: "1"}) for k in ("OMNIKIT_BLIND", "OMNIKIT_EVAL_ISOLATED")))

        # 5. 件數變少不響、失敗後補發
        ok("待決件數變少不算新原因、變多才算",
           _new_reasons(["2 件等你決定"], ["3 件等你決定"]) == [] and _new_reasons(["4 件等你決定"], ["3 件等你決定"]) == ["4 件等你決定"])
        rdir = sdir / "retry"
        r_bad = process_snapshot_doorbell(rdir, snap0, snap1, channels=["desktop"], now=t0, env={}, runner=lambda _s: False)
        r_next = process_snapshot_doorbell(rdir, snap1, snap1, channels=["desktop"], now=t0 + timedelta(minutes=1), env={}, runner=lambda _s: True)
        ok("全管道失敗的事件下一輪補發", r_bad["sent"] == 0 and r_next["sent"] == 2)

    print(f"\n{'notify.py selftest：全部通過' if not failures else f'notify.py selftest：{len(failures)} 項失敗'}")
    return 1 if failures else 0


def main() -> int:
    if "--selftest" in sys.argv[1:]:
        return selftest()
    print("用法：uv run engine/scripts/notify.py --selftest")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
