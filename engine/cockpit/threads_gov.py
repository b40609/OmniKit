"""主線 sidecar 登記、掉 pin 偵測、GC dry-run 與病態單偵測（M1，2026-12-01 盲審定案）。

- `~/.omnikit/cockpit/threads.json`：各專案主線 thread_id 的顯式登記（跨行程鎖保護）。
  NOW.md 的「主線對話」連結當保底，不覆蓋使用者顯式登記。
- `pin_drift`：已登記主線 `pinned is False` 的清單（T3 的 snooze 會清掉 pin，主線一掉 pin 就可能被自動封存）。
- `evaluate_gc_dry_run`：只產出結案提案，不執行 settle。硬不變量：任何登記在 sidecar 或 NOW.md 的主線無條件排除。
- `detect_sick_threads`：失敗／中斷且超載，或失敗後停滯超過 24 小時的病態單。

只用標準函式庫；鎖與原子寫入沿用 collector 的實作（函式內延遲載入，避免循環 import）。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

SIDECAR_VERSION = 1
DONE_TAG = "【完成待收尾】"
NEEDS_ME_TAGS = ("【等你決定】", "【卡住】")
IN_PROGRESS_TAG = "【進行中】"
STATUS_TAGS = (*NEEDS_ME_TAGS, IN_PROGRESS_TAG, DONE_TAG)
SICK_STALL_HOURS = 24.0
FAILED_STATES = ("failed", "interrupted")
THREAD_ID_RE = re.compile(r"^[\w:.\-]{2,300}$")


def _collector():
    from . import collector  # 延遲載入：collector 也會 import 這個模組

    return collector


def sidecar_path(state_dir: Path) -> Path:
    return _collector().cockpit_dir(state_dir) / "threads.json"


def extract_thread_id(link: str | None) -> str:
    """從 T3 連結取出 thread id。支援 `t3-thread://v2/<env>/<id>`、`https://app.t3.codes/threads/<env>/<id>`、
    `t3://thread/<id>`、markdown `[標題](連結)` 與裸 id；認不出回空字串。"""
    raw = str(link or "").strip()
    if not raw:
        return ""
    m = re.search(r"\]\(([^)\s]+)\)", raw)
    if m:
        raw = m.group(1)
    raw = raw.strip("`<> ")
    if "://" not in raw:
        return raw if THREAD_ID_RE.match(raw) else ""
    parsed = urlparse(raw)
    parts = [unquote(p) for p in (parsed.netloc + parsed.path).split("/") if p]
    if not parts:
        return ""
    if parsed.scheme in ("http", "https") and "threads" in parts:
        idx = parts.index("threads")
        tail = parts[idx + 1:]
        cand = tail[-1] if tail else ""
    else:
        cand = parts[-1]
    return cand if THREAD_ID_RE.match(cand) else ""


def extract_link_url(link: str | None) -> str:
    """markdown `[標題](連結)` 取出連結；本來就是網址就原樣回。"""
    raw = str(link or "").strip()
    m = re.search(r"\]\(([^)\s]+)\)", raw)
    return (m.group(1) if m else raw).strip("`<> ")


def load_sidecar(state_dir: Path) -> dict[str, Any]:
    path = sidecar_path(state_dir)
    try:
        doc = json.loads(_collector().read_utf8(path)) if path.is_file() else {}
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    mainlines = doc.get("mainlines") if isinstance(doc.get("mainlines"), dict) else {}
    return {"version": SIDECAR_VERSION, "mainlines": {str(k): v for k, v in mainlines.items() if isinstance(v, dict)}}


def register_mainline(state_dir: Path, project_id: str, thread_id: str, *, now: datetime | None = None,
                      title: str = "") -> dict[str, Any]:
    """登記（或改登記）一個專案的主線；寫在 snapshot 同一把跨行程鎖之外的獨立鎖（threads.lock）內。"""
    col = _collector()
    pid = col.validate_project_id(project_id)
    tid = extract_thread_id(thread_id)
    if not tid:
        raise ValueError(f"看不出 thread id：{thread_id!r}")
    lock = col.cockpit_dir(state_dir) / "threads.lock"
    with col.file_lock(lock):
        doc = load_sidecar(state_dir)
        doc["mainlines"][pid] = {
            "thread_id": tid,
            "title": col.sanitize(title, 120) if title else "",
            "source": "user",
            "registered_at": col.iso_utc(col.utc_now(now)),
        }
        col.write_utf8_atomic(sidecar_path(state_dir), json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    return doc["mainlines"][pid]


def mainline_map(state_dir: Path, now_links: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """專案 id（小寫）→ {thread_id, source, project_id}。sidecar 顯式登記優先，NOW.md 主線連結當保底。"""
    out: dict[str, dict[str, Any]] = {}
    for pid, link in (now_links or {}).items():
        tid = extract_thread_id(link)
        if tid:
            out[str(pid).lower()] = {"project_id": pid, "thread_id": tid, "source": "now_md", "link": extract_link_url(link)}
    for pid, ent in load_sidecar(state_dir)["mainlines"].items():
        tid = extract_thread_id(ent.get("thread_id"))
        if tid:
            out[str(pid).lower()] = {"project_id": pid, "thread_id": tid, "source": "sidecar", "link": ""}
    return out


def all_mainline_ids(state_dir: Path, now_links: dict[str, str] | None = None) -> set[str]:
    """硬不變量用：sidecar 與 NOW.md 兩邊登記過的主線 id 全部算進來（同一專案兩邊不同時兩個都保護）。"""
    ids = {extract_thread_id(v) for v in (now_links or {}).values()}
    ids |= {extract_thread_id(e.get("thread_id")) for e in load_sidecar(state_dir)["mainlines"].values()}
    return {i for i in ids if i}


def pin_drift(projects: list[dict[str, Any]], mainlines: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """已登記主線但 `pinned is False` 的清單（沒拿到 pinned 欄位的不算，避免誤報）。"""
    out = []
    for p in projects:
        ml = mainlines.get(str(p.get("id") or "").lower())
        if not ml:
            continue
        for th in (p.get("t3") or {}).get("threads") or []:
            if th.get("thread_id") == ml["thread_id"] and th.get("pinned") is False:
                out.append({
                    "project_id": p.get("id"), "project_name": p.get("name") or p.get("id"),
                    "thread_id": th.get("thread_id"), "title": th.get("title") or "",
                    "snoozed": bool(th.get("snoozed")), "snoozed_until": th.get("snoozed_until"),
                    "source": ml.get("source"),
                })
    return out


def _parse(ts: Any) -> datetime | None:
    return _collector().parse_timestamp(ts) if ts else None


def _future_marker(th: dict[str, Any], now: datetime) -> str:
    """有沒有掛未來排程／背景工作的線索；有就回原因字串。"""
    until = _parse(th.get("snoozed_until"))
    if until and until > now:
        return f"snooze 到 {th.get('snoozed_until')}"
    if int(th.get("pending_background_tasks") or 0) > 0:
        return "還有背景工作"
    if th.get("blocked_on_thread_wait"):
        return "在等別的對話"
    if th.get("schedule_hint"):
        return "最後一則回覆提到排程／回查"
    return ""


def _read_log_lines(log_path: Path | None) -> list[dict[str, Any]]:
    if log_path is None or not log_path.is_file():
        return []
    rows = []
    try:
        text = _collector().read_utf8(log_path)
    except OSError:
        return []
    for line in text.splitlines()[-2000:]:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            obj["_raw"] = line
            rows.append(obj)
    return rows


def _log_hit(th: dict[str, Any], project_id: str, log_rows: list[dict[str, Any]]) -> bool:
    tid = str(th.get("thread_id") or "")
    if tid and any(tid in r["_raw"] for r in log_rows):
        return True
    inst = str(th.get("provider_instance_id") or th.get("provider") or "")
    start = _parse(th.get("created_at"))
    end = _parse(th.get("updated_at"))
    if not inst or not start or not end:
        return False
    end = end + timedelta(hours=12)
    for r in log_rows:
        if str(r.get("project") or "").lower() != project_id.lower() or str(r.get("instance") or "") != inst:
            continue
        ts = _parse(r.get("ts"))
        if ts and start <= ts <= end:
            return True
    return False


def evaluate_gc_dry_run(projects: list[dict[str, Any]], mainline_ids: set[str], *, now: datetime | None = None,
                        log_path: Path | None = None) -> dict[str, Any]:
    """GC 預演（只提案，不 settle）。

    硬不變量：mainline_ids 裡的 thread 無條件排除（即使 pinned=False 且末句是【完成待收尾】）。
    其他未結案對話要同時滿足 Carbon 五條件＋末句【完成待收尾】才成為提案，並附工件三件套核對：
    log.jsonl 紀錄、可重查交付（連結／commit／PR）、`.done` 完成標記線索；缺任何一件 artifacts_verified=False 並寫原因。
    """
    ref = _collector().utc_now(now)
    log_rows = _read_log_lines(log_path)
    proposals: list[dict[str, Any]] = []
    excluded_mainlines = 0
    checked = 0
    for p in projects:
        pid = str(p.get("id") or "")
        for th in (p.get("t3") or {}).get("threads") or []:
            tid = str(th.get("thread_id") or "")
            if not tid:
                continue
            checked += 1
            if tid in mainline_ids or th.get("is_mainline"):
                excluded_mainlines += 1
                continue
            if th.get("settled") or th.get("pinned") is not False or th.get("snoozed"):
                continue
            if int(th.get("open_pr_count") or 0) != 0:
                continue
            if _future_marker(th, ref):
                continue
            if th.get("status_tag") != DONE_TAG:
                continue
            log_ok = _log_hit(th, pid, log_rows)
            deliver_ok = bool(th.get("deliverable_hint"))
            done_ok = bool(th.get("done_marker"))
            missing = [name for ok, name in ((log_ok, "log.jsonl 找不到這條對話的委派紀錄"),
                                             (deliver_ok, "最後一則回覆沒有可重查的交付（連結、commit 或 PR）"),
                                             (done_ok, "沒有 .done／完成標記線索")) if not ok]
            proposals.append({
                "kind": "gc_proposal",
                "project_id": pid, "project_name": p.get("name") or pid,
                "thread_id": tid, "title": th.get("title") or "",
                "status_tag": th.get("status_tag"), "updated_at": th.get("updated_at"),
                "provider_instance_id": th.get("provider_instance_id") or th.get("provider") or "",
                "model": th.get("model") or "",
                "open_url": th.get("app_link") or th.get("link") or "",
                "artifacts": {"log_entry": log_ok, "deliverable": deliver_ok, "done_marker": done_ok},
                "artifacts_verified": not missing,
                "artifacts_reason": "；".join(missing) if missing else "三件套齊全",
                "action": "dry_run",
            })
    proposals.sort(key=lambda x: (not x["artifacts_verified"], x.get("updated_at") or ""))
    return {"proposals": proposals, "excluded_mainlines": excluded_mainlines, "checked": checked,
            "executed": False}


def detect_sick_threads(projects: list[dict[str, Any]], *, overload_items: int = 1000,
                        now: datetime | None = None, stall_hours: float = SICK_STALL_HOURS) -> list[dict[str, Any]]:
    """病態單：失敗／中斷且超載（item_count >= overload_items），或失敗／中斷後停滯超過 stall_hours。"""
    ref = _collector().utc_now(now)
    out = []
    for p in projects:
        for th in (p.get("t3") or {}).get("threads") or []:
            status = str(th.get("status") or "")
            if status not in FAILED_STATES:
                continue
            items = int(th.get("item_count") or 0)
            upd = _parse(th.get("updated_at"))
            stalled_h = (ref - upd).total_seconds() / 3600.0 if upd else None
            reasons = []
            if items >= overload_items:
                reasons.append(f"超載 {items} 項（>= {overload_items}）")
            if stalled_h is not None and stalled_h > stall_hours:
                reasons.append(f"{status} 後停滯 {stalled_h:.0f} 小時")
            if not reasons:
                continue
            out.append({
                "kind": "sick", "project_id": p.get("id"), "project_name": p.get("name") or p.get("id"),
                "thread_id": th.get("thread_id"), "title": th.get("title") or "",
                "is_mainline": bool(th.get("is_mainline")), "status_tag": th.get("status_tag") or "",
                "reason": f"{status}：" + "、".join(reasons),
                "provider_instance_id": th.get("provider_instance_id") or th.get("provider") or "",
                "model": th.get("model") or "", "updated_at": th.get("updated_at") or "",
                "item_count": items,
                "open_url": th.get("app_link") or th.get("link") or "",
            })
    out.sort(key=lambda x: x.get("updated_at") or "")
    return out
