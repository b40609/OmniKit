"""Cockpit 記憶瀏覽頁（Q16 第一版：只做看、搜、忘，不做線上編輯）的後端。

邊界（全部沿用 omnikit-mem 的同一套函式，不另寫第二份規則）：
- 盲審、評測或 OMNIKIT_MEM=off（mem_notes.isolated）：不讀也不寫，回 isolated。
- 專案根目錄落在隔離區（盲審 worktree、暫存資料夾；omnikit_mem.isolation_reason）的專案不列、不讀、不寫。
- 名冊（mem/projects.json、cockpit/config.json）讀不懂時不猜領域，整頁不讀不寫（對齊 omnikit_mem.resolve_project 的 registry_corrupt）；
  名冊外的代號（只剩記憶資料夾、沒有登記）一律當作找不到。
- 查詢（GET）0 寫入：不在查詢時重建索引；索引由 Stop hook、寫入記憶與本機帶 token 的忘掉／標成已取代負責。
- 領域（Q12）：每個專案以它登記的領域為準。列表與搜尋只回這個領域看得到的（in_domain、mem_search.search 的 domain），
  忘掉與標成已取代只動領域完全相同的那一筆（mem_notes.forget／supersede 的 same_domain），別的領域寫下的當作找不到。
- 決策：網頁一律唯讀（比 CLI 更嚴）。判斷看真實的決策清單與索引裡的類型，不只看 ID 長相。
  決策的取代要使用者拍板走 `omnikit-mem decide --supersedes`。
- 上一場開場注入：只讀 last-session.json 裡 Stop 擷取的實錄（讀出時再過一次 mem.redact），記號的領域與區塊自己寫的
  「有效決策（X）」都要與專案現在的領域完全相同才顯示；
  另附「下一場開場會注入」的預覽（mem_notes.render_start，純計算不寫檔），兩者標示分開。
"""
from __future__ import annotations

import contextlib
import json
import re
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


_DECISION_ID_LOOSE_RE = re.compile(r"^(?:d|adr)-", re.IGNORECASE)


class MemoryDenied(PermissionError):
    """這個專案或這筆記憶在目前的邊界下不能動（決策唯讀、隔離區、名冊損壞）。"""


def _registry_problem(state_dir: Path) -> str:
    """名冊讀不懂時回一句說明（mem/projects.json 照 omnikit_mem 的規則；cockpit/config.json 要是 JSON 物件）。只讀。"""
    bad = omnikit_mem.registry_error(state_dir)
    if bad:
        return bad
    cfg = state_dir / "cockpit" / "config.json"
    if cfg.is_file():
        try:
            doc = json.loads(cfg.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, ValueError):
            return f"控制面板專案設定損壞：{cfg} 不是完整的 JSON（原檔沒有動）"
        if not isinstance(doc, dict) or not isinstance(doc.get("projects", []), list):
            return f"控制面板專案設定損壞：{cfg} 的 projects 不是清單（原檔沒有動）"
    return ""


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
    bad = _registry_problem(state_dir)
    if bad:
        return {"ok": False, "isolated": False, "registry_corrupt": True, "error": bad, "projects": []}
    rows: list[dict[str, Any]] = []
    for p in mem_gate.registered_projects(state_dir, env=env):
        pid = str(p.get("project_id") or "")
        if not pid or _project_isolated(str(p.get("root") or ""), state_dir=state_dir, env=env, home=home):
            continue
        rows.append({"id": pid, "domain": str(p.get("domain") or ""), "has_memory": _has_memory_dir(state_dir, pid)})
    rows.sort(key=lambda r: (not r["has_memory"], r["id"].casefold()))
    return {"ok": True, "isolated": False, "projects": rows}


def _resolve(state_dir: Path, project_id: str, *, env: dict[str, str], home: Path) -> tuple[str, str, str]:
    """回 (專案代號, 專案現在的領域, 專案根目錄)。

    隔離（MemoryDenied）、名冊損壞（MemoryDenied，不猜領域）、名冊外的代號（FileNotFoundError）一律不放行。
    """
    why = _isolation(state_dir, env, home)
    if why:
        raise MemoryDenied(why)
    pid = status_mod.validate_project_id(project_id)
    bad = _registry_problem(state_dir)
    if bad:
        raise MemoryDenied(f"{bad}：名冊讀不懂就不知道領域，不讀也不寫")
    known = {str(p["project_id"]).casefold(): p for p in mem_gate.registered_projects(state_dir, env=env)}
    hit = known.get(pid.casefold())
    root = str((hit or {}).get("root") or "").strip()
    if hit is None or not root:
        raise FileNotFoundError(f"找不到已登記的專案 {pid}")
    if _project_isolated(root, state_dir=state_dir, env=env, home=home):
        raise MemoryDenied("這個專案在隔離區（盲審、評測或暫存資料夾）：不讀也不寫")
    domain = str(hit.get("domain") or "") or mem_notes.proj_domain_of(state_dir, pid, "", env)
    return str(hit["project_id"]), domain, root


def _decision_ids(state_dir: Path, pid: str) -> set[str]:
    """這個專案所有決策的 ID（不分大小寫）：決策檔清單 ＋ 索引裡 kind 是 decision 的。唯讀。"""
    ids = {str(d["meta"].get("id") or "").casefold() for d in mem.list_decisions(state_dir, pid)}
    db = mem.mem_dir(state_dir, pid) / "index.sqlite"
    if db.is_file():
        with contextlib.suppress(sqlite3.Error), contextlib.closing(mem._ro_connect(db)) as conn:
            ids |= {str(r[0] or "").casefold() for r in conn.execute("SELECT doc_id FROM docs WHERE kind = 'decision'")}
    ids.discard("")
    return ids


def _is_decision(did: str, decisions: set[str]) -> bool:
    return did.casefold() in decisions or bool(mem._DECISION_ID_RE.match(did.upper())) or bool(_DECISION_ID_LOOSE_RE.match(did))


def _row(kind: str, meta: dict[str, Any], body: str, *, state_dir: Path, env: dict[str, str]) -> dict[str, Any]:
    by = str(meta.get("decided_by") or "agent").strip().lower() or "agent"
    status_v = str(meta.get("status") or "active").strip().lower() or "active"
    if status_v == "active" and meta.get("invalid_at"):
        status_v = "superseded"
    preview = " ".join(mem.redact(str(body or ""), state_dir=state_dir, env=env).split())  # 先遮再併行：併成一行會認不出「下一行是密碼」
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
    own = str(marker.get("start_domain") or "").strip().lower()
    block_dom = mem_notes.start_block_domain(recorded)
    here = str(domain or "").strip().lower()
    # 記號沒寫領域（舊資料或被改過）就不顯示；區塊自己寫的領域也要對得上
    visible = bool(recorded) and bool(own) and own == here and (not block_dom or block_dom == here)
    text = mem_notes.redact_start_block(recorded, state_dir=state_dir, env=env) if visible else ""
    out: dict[str, Any] = {
        "has_session": bool(marker),
        "date": str(marker.get("date") or "") if visible or not recorded else "",
        "provider": str(marker.get("provider") or "") if visible or not recorded else "",
        "session": str(marker.get("key") or "") if visible or not recorded else "",
        "recorded": visible,
        "text": text,
        "bytes": len(text.encode("utf-8")),
    }
    try:
        nxt = mem_notes.redact_start_block(mem_notes.render_start(state_dir, pid, domain, env=env),
                                           state_dir=state_dir, env=env, max_bytes=4000)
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
    pid, domain, _root = _resolve(state_dir, project_id, env=env, home=home)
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
    """唯讀搜尋：不重建索引、不寫任何檔（遠端唯讀連線也走這裡）；cwd 用專案根目錄，選配語意層才判得準隔離。"""
    pid, domain, root = _resolve(state_dir, project_id, env=env, home=home)
    q = " ".join(str(query or "").split())[:200]
    if not q:
        raise ValueError("請輸入要搜尋的關鍵詞")
    index_ready = (mem.mem_dir(state_dir, pid) / "index.sqlite").is_file()
    res = mem_search.search(state_dir, pid, q, limit=max(1, min(50, int(limit))), domain=domain, cross_project=False,
                            include_sessions=True, env=env, max_bytes=SEARCH_MAX_BYTES, cwd=root, home=home)
    decisions = _decision_ids(state_dir, pid)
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
            "editable": kind != "decision" and not _is_decision(rid, decisions),
        })
    return {"ok": True, "project_id": pid, "domain": domain, "query": q, "results": rows, "index_ready": index_ready,
            "omitted": int(res.get("omitted") or 0), "isolated": bool(res.get("isolated"))}


def _guard_mutation(state_dir: Path, project_id: str, doc_id: str, *, env: dict[str, str], home: Path) -> tuple[str, str, str]:
    pid, domain, _root = _resolve(state_dir, project_id, env=env, home=home)
    did = str(doc_id or "").strip()
    if not did or len(did) > 200:
        raise ValueError("缺少記憶 ID")
    if _is_decision(did, _decision_ids(state_dir, pid)):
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
