"""Cockpit 記憶瀏覽頁（Q16 第一版：只做看、搜、忘，不做線上編輯）的後端。

邊界（全部沿用 omnikit-mem 的同一套函式，不另寫第二份規則）：
- 盲審、評測或 OMNIKIT_MEM=off（mem_notes.isolated）：不讀也不寫，回 isolated。
- 專案根目錄落在隔離區（盲審 worktree、暫存資料夾；omnikit_mem.isolation_reason）的專案不列、不讀、不寫。
- 領域（Q12）：每個專案以它登記的領域為準。列表與搜尋只回這個領域看得到的（in_domain、mem_search.search 的 domain），
  忘掉與標成已取代只動領域完全相同的那一筆（mem_notes.forget／supersede 的 same_domain），別的領域寫下的當作找不到。
- 決策：網頁一律唯讀（比 CLI 更嚴）。決策的取代要使用者拍板走 `omnikit-mem decide --supersedes`。
- 上一場開場注入：只讀 last-session.json 裡 Stop 擷取的實錄，且寫入時的領域要與專案現在的領域完全相同才顯示；
  另附「下一場開場會注入」的預覽（mem_notes.render_start，純計算不寫檔），兩者標示分開。
"""
from __future__ import annotations

import contextlib
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import collector

SCRIPTS_DIR = collector.ROOT / "engine" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import mem
import mem_gate
import mem_notes
import mem_optional
import mem_search
import omnikit_mem
import status as status_mod

UNVERIFIED = mem_notes.UNVERIFIED
BODY_PREVIEW_CHARS = 600
SEARCH_MAX_BYTES = 8000
SEARCH_LIMIT = 20
KIND_LABELS = {"decision": "決策", "pitfall": "踩坑", "summary": "收尾摘要"}


class MemoryDenied(PermissionError):
    """這個專案或這筆記憶在目前的邊界下不能動（決策唯讀、隔離區）。"""


def _isolation(state_dir: Path, env: dict[str, str], home: Path) -> str:
    if mem_notes.isolated(env):
        return "盲審、評測或 OMNIKIT_MEM=off：記憶已隔離，不讀也不寫"
    return ""


def _project_isolated(root: str, *, state_dir: Path, env: dict[str, str], home: Path) -> bool:
    if not root:
        return False
    with contextlib.suppress(OSError, ValueError):
        return bool(omnikit_mem.isolation_reason(root, state_dir=state_dir, env=env, home=home))
    return True  # 判斷不了就當隔離，寧可不列


def _has_memory_dir(state_dir: Path, pid: str) -> bool:
    with contextlib.suppress(ValueError, OSError):
        pdir = mem.status_proj_dir(state_dir, pid)
        return any((pdir / d).is_dir() for d in ("decisions", *mem_notes.NOTE_FOLDERS)) or mem.mem_dir(state_dir, pid).is_dir()
    return False


def list_projects(state_dir: Path, *, env: dict[str, str], home: Path) -> dict[str, Any]:
    why = _isolation(state_dir, env, home)
    if why:
        return {"ok": True, "isolated": True, "reason": why, "projects": []}
    rows: list[dict[str, Any]] = []
    for p in mem_gate.registered_projects(state_dir, env=env):
        pid = str(p.get("project_id") or "")
        if not pid or _project_isolated(str(p.get("root") or ""), state_dir=state_dir, env=env, home=home):
            continue
        rows.append({"id": pid, "domain": str(p.get("domain") or ""), "has_memory": _has_memory_dir(state_dir, pid)})
    rows.sort(key=lambda r: (not r["has_memory"], r["id"].casefold()))
    return {"ok": True, "isolated": False, "projects": rows}


def _resolve(state_dir: Path, project_id: str, *, env: dict[str, str], home: Path) -> tuple[str, str]:
    """回 (專案代號, 專案現在的領域)。隔離區或名冊外的代號一律丟 MemoryDenied／ValueError。"""
    why = _isolation(state_dir, env, home)
    if why:
        raise MemoryDenied(why)
    pid = status_mod.validate_project_id(project_id)
    known = {str(p["project_id"]).casefold(): p for p in mem_gate.registered_projects(state_dir, env=env)}
    hit = known.get(pid.casefold())
    if hit is None:
        if not _has_memory_dir(state_dir, pid):
            raise FileNotFoundError(f"找不到專案 {pid} 的記憶")
        return pid, mem_notes.proj_domain_of(state_dir, pid, "", env)
    if _project_isolated(str(hit.get("root") or ""), state_dir=state_dir, env=env, home=home):
        raise MemoryDenied("這個專案在隔離區（盲審、評測或暫存資料夾）：不讀也不寫")
    return str(hit["project_id"]), str(hit.get("domain") or "") or mem_notes.proj_domain_of(state_dir, pid, "", env)


def _row(kind: str, meta: dict[str, Any], body: str, *, state_dir: Path, env: dict[str, str]) -> dict[str, Any]:
    by = str(meta.get("decided_by") or "agent").strip().lower() or "agent"
    status_v = str(meta.get("status") or "active").strip().lower() or "active"
    if status_v == "active" and meta.get("invalid_at"):
        status_v = "superseded"
    preview = mem.redact(" ".join(str(body or "").split()), state_dir=state_dir, env=env)
    if len(preview) > BODY_PREVIEW_CHARS:
        preview = preview[:BODY_PREVIEW_CHARS].rstrip() + "…"
    return {
        "id": str(meta.get("id") or ""),
        "kind": kind,
        "kind_label": KIND_LABELS.get(kind, kind),
        "date": str(meta.get("valid_from") or "")[:10],
        "session": str(meta.get("session") or ""),
        "by": by,
        "by_label": "使用者" if by == "user" else "agent",
        "status": status_v,
        "verified": by == "user" or meta.get("verified") is True,
        "label": "" if by == "user" else UNVERIFIED,
        "domain": str(meta.get("domain") or ""),
        "title": mem.redact(str(meta.get("title") or ""), state_dir=state_dir, env=env),
        "superseded_by": str(meta.get("superseded_by") or ""),
        "body": preview,
        "editable": kind != "decision",
    }


def _last_start(state_dir: Path, pid: str, domain: str, *, env: dict[str, str]) -> dict[str, Any]:
    marker = mem_notes.read_last_session(state_dir, pid)
    recorded = str(marker.get("start_injection") or "")
    own = str(marker.get("start_domain") or "")
    visible = bool(recorded) and mem_notes.same_domain(own, domain)
    out: dict[str, Any] = {
        "has_session": bool(marker),
        "date": str(marker.get("date") or "") if visible or not recorded else "",
        "provider": str(marker.get("provider") or "") if visible or not recorded else "",
        "session": str(marker.get("key") or "") if visible or not recorded else "",
        "recorded": visible,
        "text": recorded if visible else "",
        "bytes": len(recorded.encode("utf-8")) if visible else 0,
    }
    try:
        nxt = mem_notes.render_start(state_dir, pid, domain, env=env)
    except (OSError, ValueError, sqlite3.Error):
        nxt = ""
    out["next_preview"] = nxt
    out["next_preview_bytes"] = len(nxt.encode("utf-8"))
    return out


def _optional_summary(state_dir: Path, pid: str, domain: str) -> dict[str, Any]:
    cfg = mem_optional.load_config(state_dir, pid)  # 唯讀：沒有檔就回預設全關
    ext = cfg.get("extract") or {}
    sem = cfg.get("semantic") or {}
    spare = bool((ext.get("spare_cli") or {}).get("enabled")) and not mem_optional.is_work_domain(domain)
    local = bool((ext.get("local_model") or {}).get("enabled"))
    semantic = bool(sem.get("enabled"))
    return {
        "status": mem_optional.STATUS,
        "enabled_any": spare or local or semantic or str(ext.get("driver") or "default") != "default",
        "driver": str(ext.get("driver") or "default"),
        "spare_cli": spare,
        "local_model": local,
        "semantic": semantic,
        "semantic_provider": str(sem.get("provider") or "none"),
        "work_domain_spare_forbidden": mem_optional.is_work_domain(domain),
    }


def project_view(state_dir: Path, project_id: str, *, env: dict[str, str], home: Path) -> dict[str, Any]:
    pid, domain = _resolve(state_dir, project_id, env=env, home=home)
    forgotten = mem.load_forgotten(state_dir, pid)
    lists: dict[str, list[dict[str, Any]]] = {"decision": [], "pitfall": [], "summary": []}
    for d in mem.list_decisions(state_dir, pid):
        m = d["meta"]
        if str(m.get("id") or "") in forgotten or not mem_notes.in_domain(m, domain):
            continue
        lists["decision"].append(_row("decision", m, d.get("body") or "", state_dir=state_dir, env=env))
    for n in mem_notes.list_notes(state_dir, pid):
        m = n["meta"]
        kind = str(m.get("kind") or "")
        if kind not in lists or str(m.get("id") or "") in forgotten or not mem_notes.in_domain(m, domain):
            continue
        lists[kind].append(_row(kind, m, n.get("body") or "", state_dir=state_dir, env=env))
    for rows in lists.values():
        rows.sort(key=lambda r: (r["date"], r["id"]), reverse=True)
    return {
        "ok": True,
        "project_id": pid,
        "domain": domain,
        "lists": lists,
        "counts": {k: len(v) for k, v in lists.items()},
        "last_start": _last_start(state_dir, pid, domain, env=env),
        "optional": _optional_summary(state_dir, pid, domain),
    }


def search(state_dir: Path, project_id: str, query: str, *, env: dict[str, str], home: Path,
           limit: int = SEARCH_LIMIT) -> dict[str, Any]:
    pid, domain = _resolve(state_dir, project_id, env=env, home=home)
    q = " ".join(str(query or "").split())[:200]
    if not q:
        raise ValueError("請輸入要搜尋的關鍵詞")
    with contextlib.suppress(OSError, ValueError, sqlite3.Error):
        mem_notes.ensure_index(state_dir, pid, domain=domain, env=env)
    res = mem_search.search(state_dir, pid, q, limit=max(1, min(50, int(limit))), domain=domain, cross_project=False,
                            include_sessions=True, env=env, max_bytes=SEARCH_MAX_BYTES, cwd=None, home=home)
    rows = []
    for r in res.get("results") or []:
        kind = str(r.get("kind") or "")
        rid = str(r.get("id") or "")
        unverified = bool(r.get("unverified"))
        rows.append({
            "id": rid,
            "kind": kind,
            "kind_label": mem_search.KIND_LABELS.get(kind, kind),
            "date": str(r.get("date") or "")[:10],
            "status": str(r.get("status") or "active"),
            "label": UNVERIFIED if unverified else "",
            "snippet": str(r.get("snippet") or ""),
            "superseded_by": str(r.get("superseded_by") or ""),
            "editable": kind != "decision" and not mem._DECISION_ID_RE.match(rid),
        })
    return {"ok": True, "project_id": pid, "domain": domain, "query": q, "results": rows,
            "omitted": int(res.get("omitted") or 0), "isolated": bool(res.get("isolated"))}


def _guard_mutation(state_dir: Path, project_id: str, doc_id: str, *, env: dict[str, str], home: Path) -> tuple[str, str, str]:
    pid, domain = _resolve(state_dir, project_id, env=env, home=home)
    did = str(doc_id or "").strip()
    if not did or len(did) > 200:
        raise ValueError("缺少記憶 ID")
    if mem._DECISION_ID_RE.match(did):
        raise MemoryDenied("決策在網頁上唯讀：要改請使用者拍板後跑 omnikit-mem decide --supersedes <舊ID>")
    with contextlib.suppress(OSError, ValueError, sqlite3.Error):
        mem_notes.ensure_index(state_dir, pid, domain=domain, env=env)
    return pid, domain, did


def forget(state_dir: Path, project_id: str, doc_id: str, *, env: dict[str, str], home: Path) -> dict[str, Any]:
    pid, domain, did = _guard_mutation(state_dir, project_id, doc_id, env=env, home=home)
    res = mem_notes.forget(state_dir, pid, did, reason="cockpit", domain=domain, env=env)
    if not res.get("ok"):
        raise FileNotFoundError(str(res.get("error") or f"找不到 {did}"))
    return {**res, "project_id": pid}


def supersede(state_dir: Path, project_id: str, doc_id: str, *, by: str = "", env: dict[str, str],
              home: Path) -> dict[str, Any]:
    pid, domain, did = _guard_mutation(state_dir, project_id, doc_id, env=env, home=home)
    res = mem_notes.supersede(state_dir, pid, did, by=str(by or "").strip()[:200], reason="cockpit", domain=domain, env=env)
    if not res.get("ok"):
        raise FileNotFoundError(str(res.get("error") or f"找不到 {did}"))
    return {**res, "project_id": pid}
