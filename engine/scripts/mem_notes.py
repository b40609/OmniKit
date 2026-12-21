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
  改動更嚴：忘掉、標成已取代、略過補摘要、收尾時認領筆記，都只動領域完全相同的那一筆（same_domain），別的領域寫的當作找不到。
  報告、規格、交接這類文件，frontmatter 有寫 `domain:` 的留在那個領域，沒寫的跟著專案走（doc_domain）。
- 標成已取代（supersede）：踩坑與摘要改 frontmatter；對話原文與文件記在文字檔 `superseded.jsonl`。
  決策的取代只走 `decide --supersedes`（要使用者拍板）。
- 上一場沒寫摘要：Stop hook 記下「最後一場」，下一場開場只提醒補那一場，節錄有 bytes 上限。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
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
import transcript_parser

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


def same_domain(own: str | None, domain: str) -> bool:
    """改動用的領域比對（忘掉、標成已取代、略過補摘要、帶 -p 的寫入）：要完全相同。

    讀取可以由子領域讀上層（in_domain）；改動不行，否則 work/acme 能刪改全公司共用的 work，
    專案改領域後新領域也能刪改舊領域寫下的東西。沒標領域的舊資料跟著專案走。
    """
    mine = str(own or "").strip().lower()
    return not mine or mine == str(domain or "").strip().lower()


_FRONTMATTER_RE = re.compile(r"---[ \t]*\n(.*?)\n---[ \t]*(?:\n|$)", re.DOTALL)


def doc_domain(raw: str, proj_domain: str) -> str:
    """報告、規格、交接這類文件的領域：開頭的 frontmatter 有寫 `domain:` 就照它（寫下時的領域），沒寫才跟著專案走。

    專案事後改領域時，明寫了領域的文件不會被重新標成新領域而交給新領域讀。
    """
    m = _FRONTMATTER_RE.match((raw or "").lstrip("\ufeff").replace("\r\n", "\n"))
    for ln in (m.group(1).splitlines() if m else ()):
        key, sep, val = ln.partition(":")
        if sep and key.strip().lower() == "domain" and (own := val.strip().strip("\"'").lower()):
            return own
    return proj_domain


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


def _doc_domain(state_dir: Path, pid: str, doc_id: str) -> str | None:
    """索引或對話原文裡那一筆寫下時的領域；兩邊都沒有這個 ID 回 None。"""
    for name in ("index.sqlite", "episodic.sqlite"):
        db = mem.mem_dir(state_dir, pid) / name
        if db.is_file():
            with contextlib.suppress(sqlite3.Error), contextlib.closing(mem._ro_connect(db)) as conn:
                row = conn.execute("SELECT domain FROM docs WHERE doc_id = ?", (doc_id,)).fetchone()
                if row is not None:
                    return str(row[0] or "")
    return None


def _not_found(doc_id: str) -> dict[str, Any]:
    """找不到，或那一筆是別的領域寫下的：兩種情況回同一句話，不讓人從回覆分辨出別的領域有沒有這個 ID。"""
    return {"ok": False, "error": f"找不到 {doc_id}（先用 search 確認 ID）"}


def supersede(state_dir: Path, project_id: str, old_id: str, *, by: str = "", reason: str = "", undo: bool = False,
              domain: str = "", env: dict[str, str] | None = None) -> dict[str, Any]:
    """標成已取代（Q14）：之後搜尋時排在所有現役結果後面，並標出取代它的那一條。

    只能動「這個領域寫下的」那一筆（same_domain；domain 不給就用專案現在的領域）：別的領域寫下的當作找不到，真相檔與標記檔都不動。
    """
    if isolated(env):
        return {"ok": False, "isolated": True, "error": "盲審或評測對話：記憶已隔離，不寫入"}
    pid = status_mod.validate_project_id(project_id)
    if mem._DECISION_ID_RE.match(old_id):
        return {"ok": False, "error": "決策的取代要使用者拍板：請用 decide --supersedes <舊ID>"}
    today = date.today().isoformat()
    dom = proj_domain_of(state_dir, pid, domain, env)
    with mem.mem_lock(state_dir, pid):
        note = find_note(state_dir, pid, old_id)
        if note is not None:
            if not same_domain(note["meta"].get("domain"), dom):
                return _not_found(old_id)
            _update_meta(note, {"status": "active", "invalid_at": None, "superseded_by": None} if undo
                         else {"status": "superseded", "invalid_at": today, "superseded_by": by.strip() or None})
        else:
            own = _doc_domain(state_dir, pid, old_id)
            if own is None or not same_domain(own, dom):
                return _not_found(old_id)
            mdir = mem.mem_dir(state_dir, pid)
            mdir.mkdir(parents=True, exist_ok=True)
            row = {"ts": today, "doc_id": old_id, "by": by.strip(), "reason": reason, **({"undo": True} if undo else {})}
            with (mdir / "superseded.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    if note is not None:
        _reindex(state_dir, pid, dom, env)
    return {"ok": True, "doc_id": old_id, "status": "active" if undo else "superseded", "superseded_by": by.strip()}


def _forgotten_here(state_dir: Path, pid: str, doc_id: str, domain: str) -> bool:
    """這個 ID 是不是「這個領域」先前忘掉的。墓碑沒記領域的（舊資料）跟著專案走。"""
    p = mem.mem_dir(state_dir, pid) / "forget.jsonl"
    with contextlib.suppress(OSError):
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            with contextlib.suppress(ValueError):
                obj = json.loads(ln)
                if isinstance(obj, dict) and str(obj.get("doc_id")) == doc_id and same_domain(obj.get("domain"), domain):
                    return True
    return False


def forget(state_dir: Path, project_id: str, doc_id: str, *, reason: str = "", domain: str = "",
           env: dict[str, str] | None = None) -> dict[str, Any]:
    """忘掉（Q14）：踩坑與摘要刪真相檔並留墓碑；其他來源走索引層遺忘（墓碑，重建也不復生）。

    對話原文的 forget 會把那一則從 episodic.sqlite 實體刪掉（供應商自己的 transcript 檔不動）。
    同一個 ID 重試：已經忘掉的回報「先前已忘掉」，不動任何東西。
    只能忘「這個領域寫下的」那一筆（same_domain；domain 不給就用專案現在的領域）：別的領域寫下的當作找不到，
    真相檔、對話原文與墓碑都不動。
    """
    if isolated(env):
        return {"ok": False, "isolated": True, "error": "盲審或評測對話：記憶已隔離，不寫入"}
    pid = status_mod.validate_project_id(project_id)
    dom = proj_domain_of(state_dir, pid, domain, env)
    note = find_note(state_dir, pid, doc_id)
    if note is None:
        own = _doc_domain(state_dir, pid, doc_id)
        if own is None:
            if _forgotten_here(state_dir, pid, doc_id, dom):
                return {"ok": True, "doc_id": doc_id, "deleted_file": False, "already": True}
            return _not_found(doc_id)
        if not same_domain(own, dom):
            return _not_found(doc_id)
        res = mem.forget_doc(state_dir, pid, doc_id, reason=reason, domain=own or dom)
        return {**res, "deleted_file": False}
    own = str(note["meta"].get("domain") or "").strip().lower()
    if not same_domain(own, dom):
        return _not_found(doc_id)
    with mem.mem_lock(state_dir, pid):
        mdir = mem.mem_dir(state_dir, pid)
        mdir.mkdir(parents=True, exist_ok=True)
        with (mdir / "forget.jsonl").open("a", encoding="utf-8") as fh:  # 先留墓碑再刪檔：這個 ID 之後不會再發給別的筆記
            fh.write(json.dumps({"ts": date.today().isoformat(), "doc_id": doc_id, "reason": reason, "kind": "note",
                                 "domain": own or dom}, ensure_ascii=False) + "\n")
        note["path"].unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            note["path"].parent.rmdir()  # 只在年份資料夾已空時才會成功
    _reindex(state_dir, pid, dom, env)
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


START_INJECTION_MAX_BYTES = 1400   # 記號裡留存的「這一場開場實際注入」上限（與 SessionStart 整份 JSON 上限同）
START_INJECTION_SCAN_BYTES = 512 * 1024   # 只掃 transcript 開頭這麼多 bytes：開場注入一定在最前面
START_INJECTION_MAX_NODES = 20000         # 走訪單行 JSON 的節點上限（非遞迴，深層巢狀也不會爆堆疊）
_START_BLOCK_RE = re.compile(r"⟦omnikit-mem [^\s⟧]+ [^\s⟧]+⟧[\s\S]*?⟦/omnikit-mem⟧")
_START_HEAD_RE = re.compile(r"⟦omnikit-mem [^\s⟧]+ ([^\s⟧]+)⟧")
_START_PARTS_RE = re.compile(r"(⟦omnikit-mem [^\s⟧]+ [^\s⟧]+⟧)([\s\S]*?)(⟦/omnikit-mem⟧)?")
_START_END = "⟦/omnikit-mem⟧"
START_DOMAIN_RE = re.compile(r"有效決策（([^）\n]+)）：")


def _walk_strings(obj: Any, *, max_nodes: int = START_INJECTION_MAX_NODES) -> list[str]:
    """依文件順序收集 JSON 裡的字串；用明確的堆疊走訪，節點數有上限，不會 RecursionError。"""
    out: list[str] = []
    stack: list[Any] = [obj]
    seen = 0
    while stack and seen < max_nodes:
        cur = stack.pop()
        seen += 1
        if isinstance(cur, str):
            out.append(cur)
        elif isinstance(cur, dict):
            stack.extend(reversed(list(cur.values())))
        elif isinstance(cur, list):
            stack.extend(reversed(cur))
    return out


def _is_hook_injection(entry: Any) -> bool:
    """這一筆是不是三家 Hook／系統注入（不是使用者、工具輸出或 agent 寫的字）。

    先過 transcript_parser.is_injected，再收窄到 Hook 與系統注入的那幾種：使用者貼進來、工具印出來、
    isMeta 的指令輸出或壓縮摘要裡的 ⟦omnikit-mem⟧ 區塊都不算開場注入。
    """
    if not isinstance(entry, dict) or not transcript_parser.is_injected(entry):
        return False
    t = entry.get("type")
    if t == "attachment":
        att = entry.get("attachment") if isinstance(entry.get("attachment"), dict) else {}
        return att.get("type") in ("hook_additional_context", "hook_success")
    if t == "SYSTEM_MESSAGE":
        return entry.get("source") == "SYSTEM_SDK"
    if t == "response_item":
        payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        return payload.get("role") == "developer"
    return False


def _loads_deep_json_iterative(line: str, max_depth: int = 4096) -> Any:
    """迭代式 JSON 解析退路：僅供 json.loads 觸發 RecursionError 後呼叫（故純量 "null" 不會進入），於巢狀深度 1000..max_depth 安全解析；超過上限或語法錯誤回 None。"""
    n = len(line)
    i = 0
    stack: list[Any] = []
    keys: list[str | None] = []
    types: list[str] = []
    expect_key = False
    expect_colon = False
    expect_sep = False
    dec = json.JSONDecoder()
    root_done = False
    root_val: Any = None

    def _attach(val: Any) -> bool:
        nonlocal root_done, root_val, expect_sep
        if not stack:
            root_val = val
            root_done = True
            return True
        if types[-1] == "[":
            stack[-1].append(val)
        else:
            k = keys[-1]
            if k is None:
                return False
            stack[-1][k] = val
            keys[-1] = None
        expect_sep = True
        return True

    while i < n:
        ch = line[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if root_done:
            return None
        if expect_colon:
            if ch != ":":
                return None
            expect_colon = False
            i += 1
            continue
        if expect_sep:
            if ch == ",":
                expect_sep = False
                if types[-1] == "{":
                    expect_key = True
                i += 1
                continue
            if (ch == "]" and types[-1] == "[") or (ch == "}" and types[-1] == "{"):
                done = stack.pop()
                types.pop()
                keys.pop()
                expect_sep = False
                if not _attach(done):
                    return None
                i += 1
                continue
            return None
        if expect_key:
            if ch == "}" and not stack[-1]:
                done = stack.pop()
                types.pop()
                keys.pop()
                expect_key = False
                if not _attach(done):
                    return None
                i += 1
                continue
            if ch != '"':
                return None
            try:
                k, i = json.decoder.scanstring(line, i + 1)
            except ValueError:
                return None
            keys[-1] = k
            expect_key = False
            expect_colon = True
            continue
        if ch == "[":
            if len(stack) >= max_depth:
                return None
            stack.append([])
            types.append("[")
            keys.append(None)
            i += 1
            continue
        if ch == "{":
            if len(stack) >= max_depth:
                return None
            stack.append({})
            types.append("{")
            keys.append(None)
            expect_key = True
            i += 1
            continue
        if ch == "]" and stack and types[-1] == "[" and not stack[-1]:
            done = stack.pop()
            types.pop()
            keys.pop()
            if not _attach(done):
                return None
            i += 1
            continue
        try:
            val, i = dec.raw_decode(line, i)
        except (ValueError, RecursionError):
            return None
        if not _attach(val):
            return None
    return root_val if (root_done and not stack) else None


def extract_start_injection(transcript_path: str | Path, project_id: str = "", *,
                            max_scan_bytes: int = START_INJECTION_SCAN_BYTES) -> str:
    """從這一場的 transcript 開頭找出開場注入的 ⟦omnikit-mem⟧ 區塊。

    SessionStart 契約是絕不寫檔，所以「開場實際注入了什麼」改由 Stop 從 transcript 擷取後記進 last-session.json（Q16）。
    只認 Hook／系統注入的那幾筆（_is_hook_injection），且區塊標頭的專案代號要是 project_id（給了的話）；
    解不開的行一律略過（認不出身分就不收）。找不到、讀不到、格式怪異一律回空字串，不丟例外。
    """
    want = str(project_id or "").strip().casefold()
    try:
        with open(transcript_path, "rb") as fh:
            head = fh.read(max(0, int(max_scan_bytes)))
        for line in head.decode("utf-8", errors="ignore").splitlines():
            if "omnikit-mem" not in line:  # 標記本身是 ASCII：JSON 把左括號轉義時也篩得到
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            except RecursionError:
                entry = _loads_deep_json_iterative(line)
                if entry is None:
                    continue
            if not _is_hook_injection(entry):
                continue
            for text in _walk_strings(entry):
                for m in _START_BLOCK_RE.finditer(text):
                    hm = _START_HEAD_RE.match(m.group(0))
                    if want and (hm is None or hm.group(1).casefold() != want):
                        continue
                    return m.group(0)  # 這裡不截斷：先去敏再截（redact_start_block），憑證才不會被切半認不出
    except Exception:  # noqa: BLE001  契約：Stop 不能因為擷取失敗而漏寫記號
        return ""
    return ""


def redact_start_block(text: str, *, state_dir: Path | None = None, env: dict[str, str] | None = None,
                       max_bytes: int = START_INJECTION_MAX_BYTES) -> str:
    """開場注入區塊去敏＋截斷，寫入記號與網頁顯示都走這裡。

    mem.redact 會把 ⟦omnikit-mem⟧ 整塊剝掉（防召回回饋環），所以拆成頭、內容、尾，只對內容過 mem.redact 再接回；
    先去敏再截斷，憑證才不會被切半後認不出來。截斷保留換行與結尾標記。開頭不是區塊標頭（格式不對）就回空字串。
    """
    m = _START_PARTS_RE.fullmatch((text or "").strip())
    if not m:
        return ""
    head, body = m.group(1), m.group(2)
    inner = mem.redact(body, state_dir=state_dir, env=env)
    if body.startswith("\n") and not inner.startswith("\n"):
        inner = "\n" + inner
    if body.endswith("\n") and not inner.endswith("\n"):
        inner += "\n"
    budget = max(0, max_bytes - len(head.encode("utf-8")) - len(_START_END.encode("utf-8")))
    raw = inner.encode("utf-8")
    if len(raw) > budget:
        inner = raw[: max(0, budget - 6)].decode("utf-8", errors="ignore").rstrip() + "\n…\n"
    return head + inner + _START_END


def start_block_domain(text: str) -> str:
    """開場注入區塊自己寫的領域（「有效決策（work）：」那一行）；沒有決策那一行就回空字串。"""
    m = START_DOMAIN_RE.search(text or "")
    return m.group(1).strip().lower() if m else ""


def note_session_stop(state_dir: Path, project_id: str, provider: str, session_id: str, added: int, *,
                      compacted: bool = False, domain: str = "", env: dict[str, str] | None = None,
                      start_injection: str = "") -> dict[str, Any]:
    """Stop／壓縮時呼叫：記下最後一場，並把這一場寫的、還沒標對話的記憶歸給它。對話代號就是 session id。

    只認領這個領域寫下的記憶（same_domain）：專案改過領域後，舊領域留下的筆記不會被新領域的對話改寫。
    start_injection：這一場開場實際注入的內容（extract_start_injection 擷取）。同一場以第一次記下的為準：
    之後的 Stop／壓縮不改內容也不改領域（專案中途改領域時，不能把舊領域的開場內容洗成新領域）。
    寫入前先過 redact_start_block（只對區塊內容去敏）；這一場的領域（start_domain）第一次 Stop 就定錨，
    優先取區塊自己寫的「有效決策（X）」，沒有才用這一刻專案的領域。
    """
    pid = status_mod.validate_project_id(project_id)
    key = session_id.strip()
    if not key:
        return {}
    dom = proj_domain_of(state_dir, pid, domain, env)
    with mem.mem_lock(state_dir, pid):
        prev = read_last_session(state_dir, pid)
        same = prev.get("key") == key
        marker = {
            "key": key, "provider": provider or "auto", "session_id": session_id, "date": date.today().isoformat(),
            "stop_ts": int(time.time()), "docs": (int(prev.get("docs") or 0) if same else 0) + max(0, int(added)),
            "compactions": (int(prev.get("compactions") or 0) if same else 0) + (1 if compacted else 0),
        }
        # 這一場的領域在第一次 Stop 就定錨；之後同一場的 Stop／壓縮只能沿用，不能改
        anchor = str(prev.get("start_domain") or "").strip().lower() if same else ""
        kept = str(prev.get("start_injection") or "") if same else ""
        if kept:  # 舊記號沒有領域就維持空白（網頁不顯示），不拿這一刻的領域補
            marker["start_injection"] = kept
            marker["start_domain"] = anchor
        else:
            if start_injection.strip():
                clean = redact_start_block(start_injection, state_dir=state_dir, env=env)
                block_dom = start_block_domain(clean)
                anchor = anchor or block_dom or str(dom or "").strip().lower()
                if clean and (not block_dom or block_dom == anchor):  # 區塊自己寫的領域跟定錨不同就不收
                    marker["start_injection"] = clean
            marker["start_domain"] = anchor or str(dom or "").strip().lower()
        mem._atomic_write_text(_marker_path(state_dir, pid), json.dumps(marker, ensure_ascii=False) + "\n")
        claimed = 0
        for note in list_notes(state_dir, pid):
            if not note["meta"].get("session") and same_domain(note["meta"].get("domain"), dom):
                _update_meta(note, {"session": key})
                claimed += 1
    if claimed:
        _reindex(state_dir, pid, dom, env)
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


def dismiss_backfill(state_dir: Path, project_id: str, key: str, *, domain: str = "",
                     env: dict[str, str] | None = None) -> bool:
    """這一場不補摘要了。那一場要是別的領域收錄的（這個領域一則原文都沒有），就不動記號、回 False。"""
    dom = proj_domain_of(state_dir, project_id, domain, env)
    if not session_rows(state_dir, project_id, key, dom, exact=True):
        return False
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


def session_rows(state_dir: Path, project_id: str, key: str, domain: str = "", *, exact: bool = False) -> list[tuple[str, str, str]]:
    """某一場對話收錄的原文（doc_id, 角色, 內文）；給了 domain 就只回這個領域看得到的（exact：只回正好這個領域收錄的，改動用）。"""
    fits = same_domain if exact else mem._domain_matches
    tail = "/" + key.strip()
    db = mem.mem_dir(state_dir, project_id) / "episodic.sqlite"
    rows: list[tuple[str, str, str]] = []
    if db.is_file() and len(tail) > 1:
        with contextlib.suppress(sqlite3.Error), contextlib.closing(mem._ro_connect(db)) as conn:
            rows = [(str(r[0]), str(r[1]), str(r[2])) for r in conn.execute(
                "SELECT doc_id, decided_by, body, domain FROM docs WHERE kind = 'episodic' AND substr(rel_path, -length(?)) = ? "
                "ORDER BY rowid", (tail, tail)) if not domain or fits(str(r[3]), domain)]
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
