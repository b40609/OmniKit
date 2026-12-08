# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""omnikit-mem 預設層的兩種新記憶：踩坑與發現（pitfall）、收尾摘要（summary）。

定案（2026-12-08 需求對齊 Q9、Q10、Q14、Q24）：
- 記憶分三種。決策只有使用者拍板的才算（mem.py 的 decide）；agent 只能自動寫這裡的兩種。
- 真相檔是文字檔，跟決策放同一層：`<狀態目錄>/status/<專案>/pitfalls|summaries/YYYY/<ID>.md`。
  `index.sqlite` 只是可重建的索引（mem.rebuild_index 會呼叫這裡的 index_notes）。
- agent 寫的一律 `decided_by: agent`、`verified: false`，被搜出時帶日期與「未驗證，用前先查」。
- 忘掉（forget）：踩坑與摘要直接刪真相檔，並在 forget.jsonl 留一筆墓碑（那個 ID 之後不再發給別的筆記）；
  決策與文件維持 mem.forget_doc 的索引層遺忘（不刪檔）；對話原文的那一則會從 episodic.sqlite 實體刪掉（供應商的 transcript 檔不動）。
- 領域（Q12）：每條記憶寫下時的領域記在真相檔裡；專案事後改領域，舊領域寫的內容在搜尋、前後文、全文、列表與開場注入都不會交給新領域。
- 標成已取代（supersede）：踩坑與摘要改 frontmatter；對話原文與文件記在文字檔 `superseded.jsonl`。
  決策的取代只走 `decide --supersedes`（要使用者拍板）。
- 上一場沒寫摘要：Stop hook 記下「最後一場」，下一場開場只提醒補那一場，節錄有 bytes 上限。
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mem
import mem_gate
import status as status_mod

NOTE_KINDS: dict[str, tuple[str, str]] = {"pitfall": ("pitfalls", "P"), "summary": ("summaries", "S")}
NOTE_FOLDERS = tuple(folder for folder, _ in NOTE_KINDS.values())
MAX_BODY_CHARS = {"pitfall": 1200, "summary": 800}
COMPACT_BODY_CHARS = 4000        # 壓縮摘要（Claude PostCompact 給的 compact_summary）保留的長度
SUMMARY_LINE_BYTES = 240         # 開場注入的「上一場」那一行上限
BACKFILL_MAX_BYTES = 4500        # 補摘要時印出的原文節錄上限（約 1,500 tokens）
MIN_BACKFILL_DOCS = 4            # 上一場少於這麼多則訊息就不提醒補摘要
COMMAND = "omnikit-mem"
CLI_SCRIPT = "omnikit_mem.py"
UNVERIFIED = "未驗證，用前先查"


def _env(env: dict[str, str] | None) -> dict[str, str]:
    return os.environ if env is None else env  # type: ignore[return-value]


def isolated(env: dict[str, str] | None = None) -> bool:
    """盲審與評測對話不讀也不寫記憶（Q12）：環境變數層的判斷；資料夾層的判斷在 omnikit_mem.resolve_project。"""
    e = _env(env)
    return (str(e.get("OMNIKIT_MEM") or "").strip().lower() in mem_gate.OFF_VALUES
            or bool(str(e.get("OMNIKIT_BLIND") or "").strip()) or bool(str(e.get("OMNIKIT_EVAL_ISOLATED") or "").strip()))


def base_command(env: dict[str, str] | None = None) -> str:
    """任何資料夾都能跑的單一指令：PATH 上找得到 omnikit-mem 就用它，否則退回 uv run 絕對路徑。"""
    e = _env(env)
    if shutil.which(COMMAND, path=str(e.get("PATH") or "")):
        return COMMAND
    return f'uv run "{(mem.ROOT / "engine" / "scripts" / CLI_SCRIPT).as_posix()}"'


def query_line(project_id: str, env: dict[str, str] | None = None) -> str:
    return f'查：{base_command(env)} search "<關鍵詞>" -p {project_id}'


def command_line(project_id: str, env: dict[str, str] | None = None) -> str:
    """開場注入的那一行指令：查詢為主，順帶寫入時機（找到根因、收尾）。"""
    return (f'記憶指令：{base_command(env)} search "<關鍵詞>" -p {project_id}'
            f'（找到根因改 pitfall "<根因>"；收尾改 summary "<一句>"；使用者拍板改 decide，見 --help）')


def _one_line(text: str, limit_bytes: int) -> str:
    flat = " ".join((text or "").split())
    raw = flat.encode("utf-8")
    if len(raw) <= limit_bytes:
        return flat
    return raw[: max(0, limit_bytes - 3)].decode("utf-8", errors="ignore").rstrip() + "…"


# ---------- 真相檔讀寫 ----------

def list_notes(state_dir: Path, project_id: str, kinds: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    pdir = mem.status_proj_dir(state_dir, project_id)
    out: list[dict[str, Any]] = []
    for kind, (folder, _) in NOTE_KINDS.items():
        if (kinds and kind not in kinds) or not (pdir / folder).is_dir():
            continue
        for p in sorted((pdir / folder).rglob("*.md")):
            with contextlib.suppress(OSError):
                meta, body = mem.parse_decision_file(p)
                if meta.get("id"):
                    meta.setdefault("kind", kind)
                    out.append({"path": p, "rel": p.relative_to(pdir).as_posix(), "meta": meta, "body": body})
    return out


def find_note(state_dir: Path, project_id: str, note_id: str) -> dict[str, Any] | None:
    return next((n for n in list_notes(state_dir, project_id) if str(n["meta"].get("id")) == note_id), None)


def in_domain(meta: dict[str, Any], domain: str) -> bool:
    """這條記憶寫下時的領域，現在的領域看不看得到（Q12：工作與個人永不互通）。

    記憶的領域寫在真相檔裡、寫入當下就定了；專案事後在名冊改領域，舊領域寫的內容不跟著搬過去。沒標領域的舊檔跟著專案走。
    """
    own = str(meta.get("domain") or "").strip()
    return not own or mem._domain_matches(own, domain)


def _row_for(pid: str, note: dict[str, Any], proj_domain: str, state_dir: Path, env: dict[str, str] | None) -> dict[str, Any]:
    m = note["meta"]
    return mem._doc_row(
        str(m["id"]), str(m.get("kind") or "pitfall"), note["rel"],
        mem.redact(str(m.get("title") or m["id"]), state_dir=state_dir, env=env),
        mem.redact(note["body"], state_dir=state_dir, env=env), str(m.get("domain") or proj_domain).lower(),
        str(m.get("valid_from") or "")[:10], mem.tree_context_for(pid, note["rel"]),
        status_v=str(m.get("status") or "active").lower(), decided_by=str(m.get("decided_by") or "agent").lower(),
        recorded_at=str(m.get("recorded_at") or m.get("valid_from") or "")[:10],
        invalid_at=str(m.get("invalid_at"))[:10] if m.get("invalid_at") else None,
        superseded_by=str(m.get("superseded_by")) if m.get("superseded_by") else None,
    )


def index_notes(conn: sqlite3.Connection, state_dir: Path, project_id: str, proj_domain: str,
                forgotten: set[str], *, env: dict[str, str] | None = None) -> int:
    """給 mem.rebuild_index 呼叫：把踩坑與摘要的真相檔寫進（可重建的）索引。"""
    count = 0
    for note in list_notes(state_dir, project_id):
        if str(note["meta"]["id"]) in forgotten:
            continue
        mem._insert_doc(conn, _row_for(project_id, note, proj_domain, state_dir, env))
        count += 1
    return count


def proj_domain_of(state_dir: Path, pid: str, domain: str = "", env: dict[str, str] | None = None) -> str:
    """專案的領域：呼叫端有給就用；否則查已登記專案；再不然照路徑推斷。全檔一律走這裡，索引指紋才不會來回跳。"""
    if domain.strip():
        return domain.strip().lower()
    for p in mem_gate.registered_projects(state_dir, env=env):
        if p["project_id"].casefold() == pid.casefold():
            return p["domain"]
    return mem_gate.infer_domain(pid, str(mem.status_proj_dir(state_dir, pid)), env=env)


def _reindex(state_dir: Path, pid: str, domain: str, env: dict[str, str] | None) -> None:
    mem.rebuild_index(state_dir, pid, domain=domain, env=dict(_env(env)))


def ensure_index(state_dir: Path, project_id: str, *, domain: str = "", env: dict[str, str] | None = None) -> bool:
    """每個專案都要有索引：缺、壞或過期就重建。回傳這次有沒有重建。"""
    pid = status_mod.validate_project_id(project_id)
    domain = proj_domain_of(state_dir, pid, domain, env)
    idx = mem.mem_dir(state_dir, pid) / "index.sqlite"
    if not any(mem._index_integrity_state(idx, mem.compute_source_digest(state_dir, pid, domain))):
        return False
    _reindex(state_dir, pid, domain, env)
    return True


def write_note(
    state_dir: Path, project_id: str, kind: str, text: str, *, title: str = "", written_by: str = "agent",
    session: str = "", domain: str = "", tags: list[str] | None = None, source: str = "", day: str = "",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """寫一條踩坑或收尾摘要（文字真相檔）並更新索引。盲審與評測對話一律拒寫。"""
    if kind not in NOTE_KINDS:
        return {"ok": False, "error": f"不支援的記憶種類：{kind}（只有 pitfall、summary；決策請用 decide，且只有使用者拍板才算）"}
    if isolated(env):
        return {"ok": False, "isolated": True, "error": "盲審或評測對話：記憶已隔離，不寫入"}
    pid = status_mod.validate_project_id(project_id)
    limit = COMPACT_BODY_CHARS if source == "compact" else MAX_BODY_CHARS[kind]
    body = mem.redact(text or "", state_dir=state_dir, env=env).strip()
    if len(body) < 4:
        return {"ok": False, "error": "內容太短或去敏後為空"}
    first = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
    if mem._IMPERATIVE_RE.search(first):
        return {"ok": False, "error": "這是指令口吻（以後一律…、always…）：規則請寫進 AGENTS.md，記憶只記發生過的事"}
    if len(body) > limit:
        body = body[: limit - 1].rstrip() + "…"
    folder, prefix = NOTE_KINDS[kind]
    proj_domain = proj_domain_of(state_dir, pid, domain, env)
    today = (day or date.today().isoformat())[:10]
    ttl = mem.redact(title.strip(), state_dir=state_dir, env=env) or first.lstrip("#-* ")[:60]
    who = "user" if written_by.strip().lower() == "user" else "agent"
    with mem.mem_lock(state_dir, pid):
        ymd = today.replace("-", "")
        # 序號不重複發：忘掉的筆記留有墓碑，它用過的序號也算已用。否則同一天同標題的新筆記會拿到一模一樣的 ID，
        # 有人拿舊 ID 重試 forget 就會刪到新的那一條。
        taken = [str(n["meta"]["id"]) for n in list_notes(state_dir, pid, (kind,))] + sorted(mem.load_forgotten(state_dir, pid))
        used = max((int(i.split("-")[2]) for i in taken if i.startswith(f"{prefix}-{ymd}-") and i.split("-")[2].isdigit()),
                   default=0)
        slug = mem._SLUG_RE.sub("-", ttl.lower()).strip("-")[:32].strip("-") or kind
        nid = f"{prefix}-{ymd}-{used + 1:02d}-{slug}"
        target = mem.status_proj_dir(state_dir, pid) / folder / today[:4] / f"{nid}.md"
        meta: dict[str, Any] = {
            "id": nid, "title": ttl, "status": "active", "decided_by": who, "domain": proj_domain,
            "valid_from": today, "recorded_at": date.today().isoformat(), "invalid_at": None, "superseded_by": None,
            "source": source.strip() or None, "tags": [t.strip() for t in (tags or []) if t.strip()],
            "kind": kind, "verified": "true" if who == "user" else "false", "session": session.strip() or None,
        }
        mem._atomic_write_text(target, mem.format_decision_file(meta, body))
    _reindex(state_dir, pid, proj_domain, env)
    return {"ok": True, "id": nid, "kind": kind, "path": str(target), "unverified": who != "user",
            "label": "" if who == "user" else UNVERIFIED}


def _update_meta(note: dict[str, Any], changes: dict[str, Any]) -> None:
    note["meta"].update(changes)
    mem._atomic_write_text(note["path"], mem.format_decision_file(note["meta"], note["body"]))


def _doc_exists(state_dir: Path, pid: str, doc_id: str) -> bool:
    for name in ("index.sqlite", "episodic.sqlite"):
        db = mem.mem_dir(state_dir, pid) / name
        if db.is_file():
            with contextlib.suppress(sqlite3.Error), contextlib.closing(mem._ro_connect(db)) as conn:
                if conn.execute("SELECT 1 FROM docs WHERE doc_id = ?", (doc_id,)).fetchone():
                    return True
    return False


def supersede(state_dir: Path, project_id: str, old_id: str, *, by: str = "", reason: str = "", undo: bool = False,
              env: dict[str, str] | None = None) -> dict[str, Any]:
    """標成已取代（Q14）：之後搜尋時排在所有現役結果後面，並標出取代它的那一條。"""
    if isolated(env):
        return {"ok": False, "isolated": True, "error": "盲審或評測對話：記憶已隔離，不寫入"}
    pid = status_mod.validate_project_id(project_id)
    if mem._DECISION_ID_RE.match(old_id):
        return {"ok": False, "error": "決策的取代要使用者拍板：請用 decide --supersedes <舊ID>"}
    today = date.today().isoformat()
    with mem.mem_lock(state_dir, pid):
        note = find_note(state_dir, pid, old_id)
        if note is not None:
            _update_meta(note, {"status": "active", "invalid_at": None, "superseded_by": None} if undo
                         else {"status": "superseded", "invalid_at": today, "superseded_by": by.strip() or None})
        else:
            if not _doc_exists(state_dir, pid, old_id):
                return {"ok": False, "error": f"找不到 {old_id}（先用 search 確認 ID）"}
            mdir = mem.mem_dir(state_dir, pid)
            mdir.mkdir(parents=True, exist_ok=True)
            row = {"ts": today, "doc_id": old_id, "by": by.strip(), "reason": reason, **({"undo": True} if undo else {})}
            with (mdir / "superseded.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    if note is not None:
        _reindex(state_dir, pid, proj_domain_of(state_dir, pid, "", env), env)
    return {"ok": True, "doc_id": old_id, "status": "active" if undo else "superseded", "superseded_by": by.strip()}


def forget(state_dir: Path, project_id: str, doc_id: str, *, reason: str = "",
           env: dict[str, str] | None = None) -> dict[str, Any]:
    """忘掉（Q14）：踩坑與摘要刪真相檔並留墓碑；其他來源走索引層遺忘（墓碑，重建也不復生）。

    對話原文的 forget 會把那一則從 episodic.sqlite 實體刪掉（供應商自己的 transcript 檔不動）。
    同一個 ID 重試：已經忘掉的回報「先前已忘掉」，不動任何東西。
    """
    if isolated(env):
        return {"ok": False, "isolated": True, "error": "盲審或評測對話：記憶已隔離，不寫入"}
    pid = status_mod.validate_project_id(project_id)
    note = find_note(state_dir, pid, doc_id)
    if note is None:
        if not _doc_exists(state_dir, pid, doc_id):
            if doc_id in mem.load_forgotten(state_dir, pid):
                return {"ok": True, "doc_id": doc_id, "deleted_file": False, "already": True}
            return {"ok": False, "error": f"找不到 {doc_id}（先用 search 確認 ID）"}
        res = mem.forget_doc(state_dir, pid, doc_id, reason=reason)
        return {**res, "deleted_file": False}
    with mem.mem_lock(state_dir, pid):
        mdir = mem.mem_dir(state_dir, pid)
        mdir.mkdir(parents=True, exist_ok=True)
        with (mdir / "forget.jsonl").open("a", encoding="utf-8") as fh:  # 先留墓碑再刪檔：這個 ID 之後不會再發給別的筆記
            fh.write(json.dumps({"ts": date.today().isoformat(), "doc_id": doc_id, "reason": reason, "kind": "note"},
                                ensure_ascii=False) + "\n")
        note["path"].unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            note["path"].parent.rmdir()  # 只在年份資料夾已空時才會成功
    _reindex(state_dir, pid, proj_domain_of(state_dir, pid, "", env), env)
    return {"ok": True, "doc_id": doc_id, "deleted_file": True}


# ---------- 上一場：記號、歸屬、補摘要 ----------

def _marker_path(state_dir: Path, pid: str) -> Path:
    return mem.mem_dir(state_dir, pid) / "last-session.json"


def read_last_session(state_dir: Path, project_id: str) -> dict[str, Any]:
    p = _marker_path(state_dir, project_id)
    with contextlib.suppress(OSError, ValueError):
        obj = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(obj, dict) and obj.get("key"):
            return obj
    return {}


def note_session_stop(state_dir: Path, project_id: str, provider: str, session_id: str, added: int, *,
                      compacted: bool = False, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Stop／壓縮時呼叫：記下最後一場，並把這一場寫的、還沒標對話的記憶歸給它。對話代號就是 session id。"""
    pid = status_mod.validate_project_id(project_id)
    key = session_id.strip()
    if not key:
        return {}
    with mem.mem_lock(state_dir, pid):
        prev = read_last_session(state_dir, pid)
        same = prev.get("key") == key
        marker = {
            "key": key, "provider": provider or "auto", "session_id": session_id, "date": date.today().isoformat(),
            "stop_ts": int(time.time()), "docs": (int(prev.get("docs") or 0) if same else 0) + max(0, int(added)),
            "compactions": (int(prev.get("compactions") or 0) if same else 0) + (1 if compacted else 0),
        }
        mem._atomic_write_text(_marker_path(state_dir, pid), json.dumps(marker, ensure_ascii=False) + "\n")
        claimed = 0
        for note in list_notes(state_dir, pid):
            if not note["meta"].get("session"):
                _update_meta(note, {"session": key})
                claimed += 1
    if claimed:
        _reindex(state_dir, pid, proj_domain_of(state_dir, pid, "", env), env)
    return {**marker, "claimed": claimed}


def session_has_summary(state_dir: Path, project_id: str, key: str) -> bool:
    return any(str(n["meta"].get("session") or "") == key and str(n["meta"].get("source") or "") != "compact"
               for n in list_notes(state_dir, project_id, ("summary",)))


def pending_backfill(state_dir: Path, project_id: str, *, current_key: str = "") -> dict[str, Any] | None:
    """上一場（不是現在這一場）夠長卻沒有收尾摘要時，回傳那一場的記號；只看最後一場。"""
    last = read_last_session(state_dir, project_id)
    if not last or last.get("key") == current_key or last.get("dismissed"):
        return None
    if int(last.get("docs") or 0) < MIN_BACKFILL_DOCS or session_has_summary(state_dir, project_id, str(last["key"])):
        return None
    return last


def dismiss_backfill(state_dir: Path, project_id: str, key: str) -> bool:
    with mem.mem_lock(state_dir, project_id):
        last = read_last_session(state_dir, project_id)
        if not last or last.get("key") != key:
            return False
        last["dismissed"] = True
        mem._atomic_write_text(_marker_path(state_dir, project_id), json.dumps(last, ensure_ascii=False) + "\n")
    return True


def latest_summary(state_dir: Path, project_id: str, domain: str = "") -> dict[str, Any] | None:
    """最新一條現役摘要；給了 domain 就只看這個領域看得到的（見 in_domain）。"""
    rows = [n for n in list_notes(state_dir, project_id, ("summary",))
            if str(n["meta"].get("status") or "active").lower() == "active" and (not domain or in_domain(n["meta"], domain))]
    rows.sort(key=lambda n: (str(n["meta"].get("source") or "") != "compact", str(n["meta"].get("valid_from") or ""),
                             str(n["meta"].get("id") or "")))
    return rows[-1] if rows else None


def session_rows(state_dir: Path, project_id: str, key: str, domain: str = "") -> list[tuple[str, str, str]]:
    """某一場對話收錄的原文（doc_id, 角色, 內文）；給了 domain 就只回這個領域看得到的。"""
    tail = "/" + key.strip()
    db = mem.mem_dir(state_dir, project_id) / "episodic.sqlite"
    rows: list[tuple[str, str, str]] = []
    if db.is_file() and len(tail) > 1:
        with contextlib.suppress(sqlite3.Error), contextlib.closing(mem._ro_connect(db)) as conn:
            rows = [(str(r[0]), str(r[1]), str(r[2])) for r in conn.execute(
                "SELECT doc_id, decided_by, body, domain FROM docs WHERE kind = 'episodic' AND substr(rel_path, -length(?)) = ? "
                "ORDER BY rowid", (tail, tail)) if not domain or mem._domain_matches(str(r[3]), domain)]
    return rows


def start_tail(state_dir: Path, project_id: str, *, current_key: str = "", domain: str = "",
               env: dict[str, str] | None = None) -> list[str]:
    """開場注入的動態尾段：一句上一場摘要（或提醒補那一場）。沒有就回空清單。"""
    pending = pending_backfill(state_dir, project_id, current_key=current_key)
    if pending and domain and not session_rows(state_dir, project_id, str(pending["key"]), domain):
        pending = None  # 那一場是別的領域收錄的（專案改過領域）：這裡補不了，也不提醒
    if pending:
        cmd = f"{base_command(env)} backfill --session {pending['key']} -p {project_id}"
        return [f"上一場（{pending.get('date')}）沒寫收尾摘要：跑 {cmd}，照印出的節錄補一句"]
    last = latest_summary(state_dir, project_id, domain)
    if last is None:
        return []
    m = last["meta"]
    tag = "" if str(m.get("decided_by") or "") == "user" else f"〔{UNVERIFIED}〕"
    body = mem.redact(last["body"], state_dir=state_dir, env=env)
    return [_one_line(f"上一場（{str(m.get('valid_from') or '')[:10]}）{tag}：{body}", SUMMARY_LINE_BYTES)]


def render_start(state_dir: Path, project_id: str, domain: str, *, current_key: str = "",
                 repo_root: Path | None = mem.ROOT, env: dict[str, str] | None = None) -> str:
    """開場注入全文（<= 1,000 bytes）：決策、一句上一場摘要、一行可用的指令。什麼都沒有就回空字串。"""
    tail = start_tail(state_dir, project_id, current_key=current_key, domain=domain, env=env)
    # 沒有摘要、踩坑或原文可查時：有決策才注入，否則 0 bytes
    if (not tail and not _has_memory(state_dir, project_id)
            and not mem.render_hot_header(state_dir, project_id, domain, repo_root=repo_root, env=env)):
        return ""
    return mem.render_hot_header(state_dir, project_id, domain, repo_root=repo_root, env=env,
                                 tail=[*tail, command_line(project_id, env)])


def _has_memory(state_dir: Path, project_id: str) -> bool:
    """這個專案除了決策以外有沒有東西可查（踩坑、摘要或對話原文）。"""
    if list_notes(state_dir, project_id):
        return True
    db = mem.mem_dir(state_dir, project_id) / "episodic.sqlite"
    if db.is_file():
        with contextlib.suppress(sqlite3.Error), contextlib.closing(mem._ro_connect(db)) as conn:
            return conn.execute("SELECT 1 FROM docs LIMIT 1").fetchone() is not None
    return False


def backfill_excerpt(state_dir: Path, project_id: str, key: str, *, max_bytes: int = BACKFILL_MAX_BYTES,
                     domain: str = "", env: dict[str, str] | None = None) -> dict[str, Any]:
    """印出某一場的原文節錄（第一則使用者訊息＋倒數幾則助理回覆），有 bytes 上限；寫摘要由當下的 agent 做。"""
    pid = status_mod.validate_project_id(project_id)
    rows = session_rows(state_dir, pid, key, domain)
    if not rows:
        return {"ok": False, "error": f"找不到 {key} 的對話原文"}
    parts: list[str] = []
    budget = max_bytes
    head_tag, reply_tag = "【開頭的要求】", "【助理】"
    tag_bytes = len(reply_tag.encode("utf-8")) + 1  # 標籤與換行也算在上限內
    first_user = next((b for _, role, b in rows if role == "user"), "")
    if first_user:
        head = head_tag + _one_line(first_user, max(0, min(700, budget // 4) - len(head_tag.encode("utf-8"))))
        parts.append(head)
        budget -= len(head.encode("utf-8")) + 1
    tail_parts: list[str] = []
    for _, role, body in reversed(rows):
        if role != "assistant" or budget < 200:
            continue
        piece = reply_tag + _one_line(body, min(1400, budget - tag_bytes))
        tail_parts.append(piece)
        budget -= len(piece.encode("utf-8")) + 1
    parts.extend(reversed(tail_parts))
    cmd = f'{base_command(env)} summary "<一到三句：做了什麼、結論、沒做完的>" --session {key} -p {pid}'
    return {"ok": True, "key": key, "messages": len(rows), "text": "\n".join(parts), "next": cmd}
