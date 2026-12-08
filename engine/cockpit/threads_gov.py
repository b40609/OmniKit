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
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

SIDECAR_VERSION = 1
DONE_TAG = "【完成待收尾】"
NEEDS_ME_TAGS = ("【等你決定】", "【卡住】")
IN_PROGRESS_TAG = "【進行中】"
STATUS_TAGS = (*NEEDS_ME_TAGS, IN_PROGRESS_TAG, DONE_TAG)
SICK_STALL_HOURS = 24.0
FAILED_STATES = ("failed", "interrupted")
THREAD_ID_RE = re.compile(r"\A[\w:.\-]{2,300}\Z")
_T3_URI_NETLOC_RE = re.compile(r"\A[A-Za-z0-9._-]+\Z")
_ALLOWED_HTTP_HOSTS = frozenset({"127.0.0.1", "localhost"})


class SidecarReadError(RuntimeError):
    """threads.json 存在但無法讀取或結構損毀時拋出，避免靜默覆寫原檔或在主線不明時產出 GC 提案。"""


def _has_ctrl_or_ws(text: str) -> bool:
    return any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in text)


def _valid_thread_id(cand: str) -> bool:
    if not cand or _has_ctrl_or_ws(cand):
        return False
    return bool(THREAD_ID_RE.fullmatch(cand))


def _valid_port(netloc: str, parsed_port_fn) -> bool:
    if ":" in netloc:
        # 拒絕空連接埠（例如 http://localhost:/threads/x）與非法埠號
        host_port = netloc.rsplit("@", 1)[-1]
        if host_port.endswith("]"):
            return True
        _, sep, port_str = host_port.rpartition(":")
        if sep and (not port_str or not port_str.isdigit()):
            return False
    try:
        port = parsed_port_fn()
    except ValueError:
        return False
    return port is None or (1 <= port <= 65535)


def _collector():
    from . import collector  # 延遲載入：collector 也會 import 這個模組

    return collector


def sidecar_path(state_dir: Path) -> Path:
    return _collector().cockpit_dir(state_dir) / "threads.json"


def extract_thread_id(link: str | None) -> str:
    """從 T3 連結取出 thread id。只接受官方白名單來源：
    `t3-thread://v2/<env>/<id>`、`t3://thread/<id>`、`https://app.t3.codes/threads/<env>/<id>`、
    `http://127.0.0.1[:port]/threads/.../<id>`、`http://localhost[:port]/threads/.../<id>`、
    markdown `[標題](上述連結)` 與合法裸 id；外部網域、含換行／控制字元或破損 URI 一律回空字串。"""
    raw = str(link or "").strip(" \t")
    if not raw or "\n" in raw or "\r" in raw:
        return ""
    m = re.search(r"\]\(([^)\s]+)\)", raw)
    if m:
        raw = m.group(1)
    raw = raw.strip("`<> \t")
    if not raw or "\\" in raw or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in raw):
        return ""
    if "://" not in raw:
        return raw if _valid_thread_id(raw) else ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        return ""
    # 嚴格檢查整條 URI 解碼後的 path/query/fragment，拒絕任何路徑段中的編碼換行（如 env%0A）或控制字元
    for decoded in (unquote(parsed.path), unquote(parsed.query), unquote(parsed.fragment)):
        if "\\" in decoded or _has_ctrl_or_ws(decoded):
            return ""
    scheme = parsed.scheme.lower()
    raw_path_parts = [p for p in parsed.path.split("/") if p]
    if scheme in ("http", "https"):
        if not _valid_port(parsed.netloc, lambda: parsed.port):
            return ""
        host = (parsed.hostname or "").lower()
        if scheme == "https" and host != "app.t3.codes":
            return ""
        if scheme == "http" and host not in _ALLOWED_HTTP_HOSTS:
            return ""
        parts = [unquote(p) for p in raw_path_parts]
        if any(not p or p in (".", "..") or _has_ctrl_or_ws(p) for p in parts):
            return ""
        if "threads" not in parts:
            return ""
        idx = parts.index("threads")
        tail = parts[idx + 1:]
        cand = tail[-1] if tail else ""
    elif scheme in ("t3", "t3-thread"):
        if not parsed.netloc or not _T3_URI_NETLOC_RE.fullmatch(parsed.netloc) or not raw_path_parts:
            return ""
        parts = [unquote(p) for p in raw_path_parts]
        if any(not p or p in (".", "..") or _has_ctrl_or_ws(p) for p in parts):
            return ""
        cand = parts[-1]
    else:
        return ""
    return cand if _valid_thread_id(cand) else ""


def extract_link_url(link: str | None) -> str:
    """markdown `[標題](連結)` 取出連結；本來就是網址就原樣回。"""
    raw = str(link or "").strip()
    m = re.search(r"\]\(([^)\s]+)\)", raw)
    return (m.group(1) if m else raw).strip("`<> ")


def load_sidecar_status(state_dir: Path) -> tuple[dict[str, Any], str | None]:
    """讀取 threads.json 並回傳 (doc, error)。檔案不存在不是錯誤；存在但讀失敗或結構壞掉時回報 error。"""
    empty = {"version": SIDECAR_VERSION, "mainlines": {}, "deferred": {}}
    path = sidecar_path(state_dir)
    try:
        exists = path.exists()
    except OSError as exc:
        return empty, f"threads.json 無法存取：{type(exc).__name__}"
    if not exists:
        return empty, None
    if not path.is_file():
        return empty, "threads.json 不是一般檔案"
    try:
        doc = json.loads(_collector().read_utf8(path))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return empty, f"threads.json 讀取或解析失敗：{type(exc).__name__}"
    if not isinstance(doc, dict):
        return empty, f"threads.json 結構錯誤（頂層應為物件，實際為 {type(doc).__name__}）"
    raw_mainlines = doc.get("mainlines")
    if raw_mainlines is None:
        raw_mainlines = {}
    if not isinstance(raw_mainlines, dict):
        return empty, "threads.json 的 mainlines 欄位應為物件"
    cleaned: dict[str, dict[str, Any]] = {}
    for k, v in raw_mainlines.items():
        if not isinstance(v, dict):
            return empty, f"threads.json 項目 {k!r} 結構錯誤"
        raw_tid = v.get("thread_id")
        if not isinstance(raw_tid, str) or not extract_thread_id(raw_tid):
            return empty, f"threads.json 項目 {k!r} 的 thread_id 無效（應為合法字串，實際為 {type(raw_tid).__name__}）"
        cleaned[str(k)] = v
    raw_deferred = doc.get("deferred")
    if raw_deferred is None:
        raw_deferred = {}
    if not isinstance(raw_deferred, dict):
        return empty, "threads.json 的 deferred 欄位應為物件"
    cleaned_deferred: dict[str, dict[str, Any]] = {}
    for k, v in raw_deferred.items():
        if not isinstance(v, dict):
            return empty, f"threads.json deferred 項目 {k!r} 結構錯誤"
        raw_tid = v.get("thread_id") or k
        tid = extract_thread_id(raw_tid) if isinstance(raw_tid, str) else ""
        if not tid:
            return empty, f"threads.json deferred 項目 {k!r} 的 thread_id 無效"
        cleaned_deferred[tid] = v
    return {"version": SIDECAR_VERSION, "mainlines": cleaned, "deferred": cleaned_deferred}, None


def load_sidecar(state_dir: Path, *, strict: bool = False) -> dict[str, Any]:
    doc, err = load_sidecar_status(state_dir)
    if strict and err:
        raise SidecarReadError(err)
    return doc


def register_mainline(state_dir: Path, project_id: str, thread_id: str, *, now: datetime | None = None,
                      title: str = "") -> dict[str, Any]:
    """登記（或改登記）一個專案的主線；寫在 snapshot 同一把跨行程鎖之外的獨立鎖（threads.lock）內。
    若既有 threads.json 讀失敗或結構損毀，直接拋 SidecarReadError 保留原檔、絕不覆寫。"""
    col = _collector()
    pid = col.validate_project_id(project_id)
    tid = extract_thread_id(thread_id)
    if not tid:
        raise ValueError(f"看不出合法的 T3 thread id：{thread_id!r}")
    lock = col.cockpit_dir(state_dir) / "threads.lock"
    with col.file_lock(lock):
        doc = load_sidecar(state_dir, strict=True)
        # 統一專案鍵大小寫：移除同小寫名稱的舊鍵，避免 P 與 p 並存分裂
        for old_k in [k for k in doc["mainlines"] if k.lower() == pid.lower() and k != pid]:
            del doc["mainlines"][old_k]
        doc["mainlines"][pid] = {
            "thread_id": tid,
            "title": col.sanitize(title, 120) if title else "",
            "source": "user",
            "registered_at": col.iso_utc(col.utc_now(now)),
        }
        col.write_utf8_atomic(sidecar_path(state_dir), json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    return doc["mainlines"][pid]


def set_thread_deferred(
    state_dir: Path,
    thread_id: str,
    *,
    deferred: bool,
    project_id: str = "",
    title: str = "",
    note: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """將單條 T3 對話標記為暫緩（稍後處理）或解除暫緩；共用 threads.lock 原子寫入並保留既有 mainlines。
    若既有 threads.json 讀失敗或結構損毀，直接拋 SidecarReadError 保留原檔、絕不覆寫。"""
    col = _collector()
    tid = extract_thread_id(thread_id)
    if not tid:
        raise ValueError(f"看不出合法的 T3 thread id：{thread_id!r}")
    clean_pid = col.validate_project_id(project_id) if str(project_id or "").strip() else ""
    lock = col.cockpit_dir(state_dir) / "threads.lock"
    with col.file_lock(lock):
        doc = load_sidecar(state_dir, strict=True)
        def_map = dict(doc.get("deferred") or {})
        entry: dict[str, Any] | None = None
        if deferred:
            prev = def_map.get(tid) if isinstance(def_map.get(tid), dict) else {}
            entry = {
                "thread_id": tid,
                "project_id": clean_pid or str(prev.get("project_id") or ""),
                "title": col.sanitize(title, 140) if title else str(prev.get("title") or ""),
                "note": col.sanitize(note, 200) if note else str(prev.get("note") or ""),
                "deferred_at": col.iso_utc(col.utc_now(now)),
            }
            def_map[tid] = entry
        else:
            def_map.pop(tid, None)
        doc["deferred"] = def_map
        col.write_utf8_atomic(sidecar_path(state_dir), json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    return {"thread_id": tid, "deferred": bool(deferred), "entry": entry}


def deferred_map(state_dir: Path) -> dict[str, dict[str, Any]]:
    """已手動暫緩的對話映射：thread_id → {thread_id, project_id, title, note, deferred_at}。"""
    doc, _err = load_sidecar_status(state_dir)
    return dict(doc.get("deferred") or {})


def all_deferred_ids(state_dir: Path) -> set[str]:
    """所有已手動暫緩的 thread_id 集合（用於 GC 保護）。"""
    return set(deferred_map(state_dir).keys())


def resolve_mainlines(state_dir: Path, now_links: dict[str, str] | None = None) -> tuple[dict[str, dict[str, Any]], set[str], str | None]:
    """統一解析 sidecar 與 NOW.md 主線映射、硬不變量排除集合與 sidecar 健康狀態。"""
    doc, err = load_sidecar_status(state_dir)
    out: dict[str, dict[str, Any]] = {}
    ids: set[str] = set()
    for pid, link in (now_links or {}).items():
        tid = extract_thread_id(link)
        if tid:
            ids.add(tid)
            out[str(pid).lower()] = {"project_id": pid, "thread_id": tid, "source": "now_md", "link": extract_link_url(link)}
    for pid, ent in doc["mainlines"].items():
        tid = extract_thread_id(ent.get("thread_id"))
        if tid:
            ids.add(tid)
            prior = out.get(str(pid).lower(), {})
            link = prior.get("link", "") if prior.get("thread_id") == tid else ""
            out[str(pid).lower()] = {"project_id": pid, "thread_id": tid, "source": "sidecar", "link": link}
    return out, ids, err


def mainline_map(state_dir: Path, now_links: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """專案 id（小寫）→ {thread_id, source, project_id}。sidecar 顯式登記優先，NOW.md 主線連結當保底。"""
    mains, _ids, _err = resolve_mainlines(state_dir, now_links)
    return mains


def all_mainline_ids(state_dir: Path, now_links: dict[str, str] | None = None) -> set[str]:
    """硬不變量用：sidecar 與 NOW.md 兩邊登記過的主線 id 全部算進來（同一專案兩邊不同時兩個都保護）。"""
    _mains, ids, _err = resolve_mainlines(state_dir, now_links)
    return ids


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


def _log_hit(th: dict[str, Any], _project_id: str, log_rows: list[dict[str, Any]]) -> bool:
    """嚴格以本條對話的結構化 thread_id 識別欄位核對委派紀錄（絕不掃 note/summary 等自由文字，避免別條對話的備註誤背書）。"""
    tid = str(th.get("thread_id") or "").strip()
    if not tid:
        return False
    explicit_id_fields = ("thread_id", "child_thread_id", "t3_thread_id")
    link_fields = ("thread_link", "link")
    for r in log_rows:
        explicit_vals = [r.get(k).strip() for k in explicit_id_fields if isinstance(r.get(k), str) and r.get(k).strip()]
        if explicit_vals:
            if tid in explicit_vals:
                return True
            # 該筆紀錄已明確屬於其他對話 ID，絕不拿它的備註或其他欄位替本條對話背書
            continue
        wid = r.get("work_id")
        if isinstance(wid, str) and wid.strip() == tid:
            return True
        for lk in link_fields:
            lv = r.get(lk)
            if isinstance(lv, str) and extract_thread_id(lv) == tid:
                return True
    return False


def _known_zero_open_prs(val: Any) -> bool:
    """必須明確已知開放 PR 數為 0；None（未知）、非整數、bool 或非 0 一律視為未通過。"""
    return isinstance(val, int) and not isinstance(val, bool) and val == 0


def _verify_deliverable_artifact(th: dict[str, Any], project_path: Path | None = None) -> bool:
    """若有明確 deliverable_ref，即時重驗交付來源（git commit／PR URL／本機檔）；否則採已驗證之 deliverable_hint。"""
    ref = str(th.get("deliverable_ref") or "").strip()
    if ref:
        return _collector()._verify_deliverable_ref(ref, project_path)
    return bool(th.get("deliverable_hint"))


def _verify_done_artifact(th: dict[str, Any]) -> bool:
    """若有明確 .done 檔案路徑，必須為絕對路徑且磁碟檔案存在（拒絕依賴 cwd 的相對路徑）；否則採已驗證結果。"""
    dpath = str(th.get("done_marker_path") or "").strip()
    if dpath:
        return _collector()._is_existing_abs_file(dpath)
    return bool(th.get("done_marker"))


def _artifact_missing_reasons(log_ok: bool, deliver_ok: bool, done_ok: bool) -> list[str]:
    return [name for ok, name in (
        (log_ok, "log.jsonl 找不到這條對話（thread_id）的委派紀錄"),
        (deliver_ok, "最後一則回覆沒有可重查的實際交付（存在檔案、已驗證 commit 或 PR URL）"),
        (done_ok, "找不到已驗證存在的 .done 完成標記檔"),
    ) if not ok]


def recheck_proposal_artifacts(prop: dict[str, Any], *, thread_entry: dict[str, Any] | None = None,
                               log_rows: list[dict[str, Any]] | None = None,
                               project_path: Path | None = None) -> dict[str, Any]:
    """讀取既有快照的 GC 提案時，實時重驗磁碟 .done 檔、可重查交付（含 git commit／本地檔）與最新 log.jsonl，
    避免移走 log.jsonl 或 .done 後快照快取繼續回報 artifacts_verified=true。"""
    out = dict(prop)
    arts = dict(out.get("artifacts") or {}) if isinstance(out.get("artifacts"), dict) else {}
    if not arts:
        return out
    th = thread_entry or {}
    tid = str(out.get("thread_id") or th.get("thread_id") or "")
    done_path = str(out.get("done_marker_path") or th.get("done_marker_path") or "").strip()
    deliver_ref = str(out.get("deliverable_ref") or th.get("deliverable_ref") or "").strip()

    log_ok = bool(arts.get("log_entry"))
    if log_rows is not None and tid:
        log_ok = _log_hit({"thread_id": tid}, str(out.get("project_id") or ""), log_rows)

    deliver_ok = bool(arts.get("deliverable"))
    if deliver_ok:
        deliver_ok = bool(deliver_ref) and _collector()._verify_deliverable_ref(deliver_ref, project_path)

    done_ok = bool(arts.get("done_marker"))
    if done_path:
        done_ok = _collector()._is_existing_abs_file(done_path)
    elif done_ok:
        # 沒有實體 .done 絕對路徑佐證時，不可在重驗時宣稱磁碟 .done 存在
        done_ok = False

    missing = _artifact_missing_reasons(log_ok, deliver_ok, done_ok)
    out["artifacts"] = {"log_entry": log_ok, "deliverable": deliver_ok, "done_marker": done_ok}
    out["artifacts_verified"] = not missing
    out["artifacts_reason"] = "；".join(missing) if missing else "三件套齊全"
    return out


def _latest_run(runs: Any) -> dict[str, Any] | None:
    """從 recentRuns 挑出最新一筆 run（依 completedAt / startedAt / ordinal，不盲信索引 0 順序）。"""
    if not isinstance(runs, list):
        return None
    dict_runs = [r for r in runs if isinstance(r, dict)]
    if not dict_runs:
        return None

    def _key(item: tuple[int, dict[str, Any]]) -> tuple[float, int, int]:
        idx, r = item
        dt = _parse(r.get("completedAt") or r.get("completed_at") or r.get("startedAt") or r.get("started_at"))
        ts_val = dt.timestamp() if dt is not None else float("-inf")
        ord_raw = r.get("ordinal")
        ord_val = int(ord_raw) if isinstance(ord_raw, int) and not isinstance(ord_raw, bool) else -1
        # 若缺時間戳與 ordinal，保留原始位置靠前優先（預設 newest-first）
        return (ts_val, ord_val, -idx)

    return max(enumerate(dict_runs), key=_key)[1]


def check_settle_guard(
    thread: dict[str, Any],
    scheduled_tasks: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """TAX-05（PC-HIST-022 / PC-HIST-023）settle 前確定性守衛：
    - 嚴禁封存仍綁定啟用中未來排程（enabled=true 且 nextRunAt 非空／在未來）之對話；
    - 嚴禁封存最後一個 run 為 failed / interrupted 或對話狀態為 failed / interrupted 之對話；
    - 嚴禁封存最後回覆標有【等你決定】／【進行中】／【卡住】或尚有未關閉 PR 之對話。"""
    ref = _collector().utc_now(now)
    tid = str(thread.get("thread_id") or thread.get("threadId") or thread.get("id") or "").strip()
    reasons: list[str] = []
    bound_schedules: list[dict[str, Any]] = []

    # 1. 檢查未來排程死綁（PC-HIST-022）
    for task in scheduled_tasks or ():
        if not isinstance(task, dict):
            continue
        if task.get("enabled") is not True:
            continue
        btid = str(task.get("boundThreadId") or task.get("bound_thread_id") or task.get("thread_id") or "").strip()
        if not tid or btid != tid:
            continue
        next_raw = task.get("nextRunAt") or task.get("next_run_at")
        if not next_raw:
            continue
        next_dt = _parse(next_raw)
        # 只要 nextRunAt 無法解析卻非空，或大於現在，即視為未來排程（fail-closed）
        if next_dt is None or next_dt >= ref:
            sid = str(task.get("scheduledTaskId") or task.get("id") or "")
            title = str(task.get("title") or sid or "未命名排程")[:60]
            bound_schedules.append({"id": sid, "title": title, "next_run_at": str(next_raw)})
    if bound_schedules:
        names = "、".join(f"{s['title']}({s['next_run_at']})" for s in bound_schedules[:3])
        reasons.append(f"仍綁定 {len(bound_schedules)} 支啟用中未來排程（{names}），請先改為 boundThreadId: null 再封存")

    # 2. 檢查最後一個 run 或對話狀態是否為 failed / interrupted（PC-HIST-023）
    status = str(thread.get("status") or "").strip().lower()
    recent_runs = thread.get("recentRuns") or thread.get("recent_runs") or []
    last_run_status = str(thread.get("last_run_status") or "").strip().lower()
    if not last_run_status:
        latest = _latest_run(recent_runs)
        if latest is not None:
            last_run_status = str(latest.get("status") or "").strip().lower()
    if status in FAILED_STATES or last_run_status in FAILED_STATES:
        eff = last_run_status if last_run_status in FAILED_STATES else status
        reasons.append(f"最後 run 狀態為 {eff}，嚴禁直接封存，請先將未完項落盤 NOW.md 或重開接手")

    # 3. 檢查未完結狀態標籤
    tag = str(thread.get("status_tag") or "").strip()
    if tag in (*NEEDS_ME_TAGS, IN_PROGRESS_TAG):
        reasons.append(f"最後回覆標有未完結標籤 {tag}，不可封存")

    # 4. 檢查是否仍有未關閉 PR
    open_prs = thread.get("open_pr_count")
    if open_prs is None:
        open_prs = thread.get("openPullRequestCount")
    if isinstance(open_prs, int) and not isinstance(open_prs, bool) and open_prs > 0:
        reasons.append(f"仍有 {open_prs} 個未關閉 PR，不可封存")

    return {
        "allow": not reasons,
        "thread_id": tid,
        "reasons": reasons,
        "bound_schedules": bound_schedules,
    }


def evaluate_gc_dry_run(projects: list[dict[str, Any]], mainline_ids: set[str], *, now: datetime | None = None,
                        log_path: Path | None = None, sidecar_error: str | None = None,
                        deferred_ids: set[str] | None = None,
                        scheduled_tasks: list[dict[str, Any]] | tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    """GC 預演（只提案，不 settle）。

    硬不變量：
    - sidecar_error 非空時暫停產出任何提案（主線保護名單不明時絕不建議結案）。
    - mainline_ids 裡的 thread 無條件排除（即使 pinned=False 且末句是【完成待收尾】）。
    - 手動暫緩（deferred_ids／deferred／manual_deferred）或 T3 snoozed 對話無條件排除。
    - open_pr_count 必須明確已知為整數 0（未知不得進入提案）。
    - 工件三件套：log.jsonl 以 thread_id 精確核對、可重查交付、已驗證存在之 `.done` 完成標記。
    """
    if sidecar_error:
        return {"proposals": [], "excluded_mainlines": 0, "checked": 0, "executed": False,
                "paused": True, "paused_reason": sidecar_error}
    ref = _collector().utc_now(now)
    log_rows = _read_log_lines(log_path)
    def_ids = {str(x) for x in (deferred_ids or set()) if x}
    proposals: list[dict[str, Any]] = []
    excluded_mainlines = 0
    checked = 0
    for p in projects:
        pid = str(p.get("id") or "")
        proj_path = Path(str(p["path"])) if p.get("path") else None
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
            if th.get("deferred") or th.get("manual_deferred") or tid in def_ids:
                continue
            if not _known_zero_open_prs(th.get("open_pr_count")):
                continue
            if _future_marker(th, ref):
                continue
            if not check_settle_guard(th, scheduled_tasks, now=ref)["allow"]:
                continue
            if th.get("status_tag") != DONE_TAG:
                continue
            log_ok = _log_hit(th, pid, log_rows)
            deliver_ok = _verify_deliverable_artifact(th, proj_path)
            done_ok = _verify_done_artifact(th)
            missing = _artifact_missing_reasons(log_ok, deliver_ok, done_ok)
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
                "done_marker_path": str(th.get("done_marker_path") or ""),
                "deliverable_ref": str(th.get("deliverable_ref") or ""),
                "action": "dry_run",
            })
    proposals.sort(key=lambda x: (not x["artifacts_verified"], x.get("updated_at") or ""))
    return {"proposals": proposals, "excluded_mainlines": excluded_mainlines, "checked": checked,
            "executed": False, "paused": False, "paused_reason": None}


def detect_sick_threads(projects: list[dict[str, Any]], *, overload_items: int = 1000,
                        now: datetime | None = None, stall_hours: float = SICK_STALL_HOURS) -> list[dict[str, Any]]:
    """病態單：失敗／中斷且超載（item_count >= overload_items），或失敗／中斷後停滯超過 stall_hours。"""
    ref = _collector().utc_now(now)
    out = []
    for p in projects:
        for th in (p.get("t3") or {}).get("threads") or []:
            if th.get("deferred") or th.get("manual_deferred") or th.get("snoozed"):
                continue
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
