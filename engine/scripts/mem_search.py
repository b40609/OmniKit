# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""omnikit-mem 三步檢索（Q11）：search 精簡索引 → context 前後文 → get 全文。

為什麼另開一支：mem.py 有 900 行硬上限，而且舊的 `_search_db` 有三個實測弱點
（只取問句前 12 個雙字詞、從不回「查無」、已取代的舊紀錄會排進前面）。這裡的排序每一項都有獨立於考題的理由：

- 用完整問句的所有詞（不截斷），先用 FTS 取候選，再在 Python 裡重算分數；
- 分數 = 各詞 IDF × 詞頻飽和（BM25 形狀），乘上「涵蓋率」（命中的詞佔問句資訊量的比例）
  與「集中度」（這些詞是否擠在同一小段）。只重複命中單一常見詞的長文不該贏過多個關鍵詞都命中的短文；
- 問句的詞沒有任何一小段同時命中（集中度太低）就回「查無」，不硬湊結果；
  這只擋得住「幾乎沒有交集」的查詢，擋不住「前提合理但沒發生過」的問題（字面上本來就會命中相關詞）；
- 已標成取代的一律排在現役後面；同分時新的在前（狀態類的事實後寫的較可能仍有效）；
- 每筆只回一行（來源 ID、日期、類型、最相關的一小段），預設 3 筆，整份輸出不超過 960 bytes。

全部唯讀：只開 `mode=ro` 連線，不建表、不重建索引（索引缺或過期由呼叫端處理）。
"""
from __future__ import annotations

import contextlib
import math
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mem
import mem_gate
import mem_notes
import mem_semantic
import status as status_mod

DEFAULT_LIMIT = 3
MAX_TOTAL_BYTES = 960          # 第一步整份輸出的硬上限（實際印到 stdout 的 UTF-8 bytes，含每行固定欄位與行尾）
NEWLINE_BYTES = 2              # 每行行尾算 2 bytes：Windows 的 stdout 會把換行寫成 CRLF，最後一行後面也有一個
MIN_SNIPPET_BYTES = 40         # 每筆節錄至少要有這麼多 bytes 才值得列；放不下就少列幾筆
CANDIDATES_PER_TABLE = 200     # 每張 FTS 表取多少候選進重排
MAX_QUERY_TERMS = 96           # 防呆上限（遠高於一般問句；舊版是 12）
MIN_LOCAL = 0.10               # 集中度低於這個值的結果不回；一筆都不剩就回「查無」
WINDOW_CHARS = 320             # 集中度用的視窗寬度（約一小段話）
K1, B_LEN = 1.2, 0.3           # 詞頻飽和與長度正規化（對話訊息長短差很大，b 取低）
COV_POW, LOCAL_BASE = 1.0, 0.5 # 分數 = BM25 × 涵蓋率^COV_POW ×（LOCAL_BASE＋集中度）
PRIOR_DECISION, PRIOR_NOTE, PRIOR_FINAL, PRIOR_RECENCY = 1.3, 1.2, 1.15, 0.10
UNVERIFIED = "未驗證，用前先查"
# 不把 ID 印回去：踩坑與摘要的 ID 帶著標題字樣，而讀的人可能站在看不到那一筆的領域
NOT_FOUND = "找不到這個 ID 的記憶（先用 search 確認 ID；別的領域寫下的記憶這裡讀不到）"
AGENT_KINDS = frozenset({"pitfall", "summary"})
KIND_LABELS = {"decision": "決策", "pitfall": "踩坑", "summary": "摘要", "episodic": "對話",
               "handoff": "交接", "report": "報告", "spec": "規格"}
# 問句虛詞（雙字）：不帶內容，留著只會拉低涵蓋率的鑑別力
_STOP_BIGRAMS = frozenset((
    "什麼", "怎麼", "為什", "麼樣", "多少", "哪個", "哪些", "哪種", "哪裡", "哪一", "那次", "上次",
    "這次", "是否", "如何", "請問", "有沒", "沒有", "是不", "不是", "可以", "時候", "的時", "因為",
    "所以", "還是", "或是", "以及", "然後", "就是", "我們", "你們", "他們", "一個", "一下", "要怎",
    "該怎", "會不", "能不", "是多", "有多", "了嗎",
))
_STOP_EN = frozenset((
    "a", "an", "the", "of", "to", "in", "on", "for", "and", "or", "is", "are",
    "was", "were", "be", "do", "does", "did", "what", "which", "how", "why", "when",
))
_CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
_WS_RE = re.compile(r"\s+")


def _is_cjk(ch: str) -> bool:
    return bool(_CJK_RE.match(ch))


def query_terms(query: str) -> list[dict[str, Any]]:
    """把問句拆成檢索詞：英數識別字（整顆）＋中文雙字詞；去掉問句虛詞與重複。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    q = query or ""
    for tok in mem._EN_TOK_RE.findall(q):
        low = tok.lower().strip(".-_")
        if not low or low in seen or low in _STOP_EN or (len(low) == 1 and not low.isdigit()):
            continue
        seen.add(low)
        parts = [re.escape(p) for p in re.split(r"[-_.]+", low) if p]
        if not parts:
            continue
        tail = "(?:s|es)?" if low.isalpha() and len(low) >= 3 else ""
        rx = re.compile(r"(?<![a-z0-9])" + r"[\W_]{0,2}".join(parts) + tail + r"(?![a-z0-9])")
        out.append({"t": low, "kind": "en", "rx": rx, "fts": '"' + low.replace('"', "") + '"'})
    for run in mem._CJK_RUN_RE.findall(q):
        grams = [run] if len(run) == 1 else [run[i:i + 2] for i in range(len(run) - 1)]
        for g in grams:
            if g in seen or g in _STOP_BIGRAMS or len(g) < 2:
                continue
            seen.add(g)
            out.append({"t": g, "kind": "zh", "fts": f'"{g}"'})
    return out[:MAX_QUERY_TERMS]


def _count(term: dict[str, Any], low_body: str) -> int:
    if term["kind"] == "zh":
        return low_body.count(term["t"])
    return sum(1 for _ in term["rx"].finditer(low_body))


def _positions(term: dict[str, Any], low_body: str, cap: int = 40) -> list[int]:
    pos: list[int] = []
    if term["kind"] == "zh":
        i = low_body.find(term["t"])
        while i >= 0 and len(pos) < cap:
            pos.append(i)
            i = low_body.find(term["t"], i + 1)
    else:
        for m in term["rx"].finditer(low_body):
            pos.append(m.start())
            if len(pos) >= cap:
                break
    return pos


def _db_stats(conn: sqlite3.Connection, terms: list[dict[str, Any]]) -> tuple[int, float, dict[str, int]]:
    n, avg = conn.execute("SELECT count(*), avg(length(body)) FROM docs").fetchone()
    df: dict[str, int] = {}
    for t in terms:
        tbl = "fts_zh" if t["kind"] == "zh" else "fts_en"
        try:
            df[t["t"]] = int(conn.execute(f"SELECT count(*) FROM {tbl} WHERE {tbl} MATCH ?", (t["fts"],)).fetchone()[0])
        except sqlite3.Error:
            df[t["t"]] = 0
    return int(n or 0), float(avg or 1.0), df


def _candidates(conn: sqlite3.Connection, terms: list[dict[str, Any]]) -> list[sqlite3.Row]:
    ids: dict[str, None] = {}
    for tbl, kind in (("fts_zh", "zh"), ("fts_en", "en")):
        expr = " OR ".join(t["fts"] for t in terms if t["kind"] == kind)
        if not expr:
            continue
        with contextlib.suppress(sqlite3.Error):
            for (did,) in conn.execute(
                f"SELECT doc_id FROM {tbl} WHERE {tbl} MATCH ? ORDER BY bm25({tbl}) LIMIT ?", (expr, CANDIDATES_PER_TABLE)
            ):
                ids[str(did)] = None
    if not ids:
        return []
    out: list[sqlite3.Row] = []
    keys = list(ids)
    for i in range(0, len(keys), 400):
        chunk = keys[i:i + 400]
        out.extend(conn.execute(f"SELECT * FROM docs WHERE doc_id IN ({','.join('?' for _ in chunk)})", chunk).fetchall())
    return out


def _best_window(hits: dict[str, list[int]], idf: dict[str, float], width: int = WINDOW_CHARS) -> tuple[int, float]:
    """找出涵蓋最多資訊量的一段：回傳（起點, 該段命中的 IDF 總和）。"""
    events = sorted((p, t) for t, ps in hits.items() for p in ps)
    best_start, best_val, lo = 0, 0.0, 0
    inside: dict[str, int] = {}
    val = 0.0
    for hi, (p_hi, t_hi) in enumerate(events):
        if inside.get(t_hi, 0) == 0:
            val += idf[t_hi]
        inside[t_hi] = inside.get(t_hi, 0) + 1
        while events[lo][0] < p_hi - width:
            t_lo = events[lo][1]
            inside[t_lo] -= 1
            if inside[t_lo] == 0:
                val -= idf[t_lo]
            lo += 1
        if val > best_val + 1e-9:
            best_val, best_start = val, events[lo][0]
    return best_start, best_val


def _clip_bytes(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[: max(0, limit - 3)].decode("utf-8", errors="ignore").rstrip() + "…"


def _snippet(body: str, hits: dict[str, list[int]], idf: dict[str, float], limit_bytes: int) -> str:
    """用「節錄裝得下的寬度」重找最密集的一段，往前對齊句界，壓成單行並裁到 bytes 上限。"""
    start, _ = _best_window(hits, idf, width=max(24, limit_bytes // 3))
    lo = max(0, start - 12)
    cut = max(body.rfind(ch, lo, start + 1) for ch in "\n。；;｜|")
    begin = cut + 1 if cut >= 0 else lo
    flat = _WS_RE.sub(" ", body[begin: begin + limit_bytes]).strip()
    return ("…" if begin > 0 else "") + _clip_bytes(flat, limit_bytes - (3 if begin > 0 else 0))


def _turn_finals(conn: sqlite3.Connection) -> set[str]:
    """每一輪最後一則助理訊息（Stop 增量批次裡 idx 最大者）＝該輪的收尾回報，視為準摘要。"""
    best: dict[str, tuple[int, str, str]] = {}
    with contextlib.suppress(sqlite3.Error):
        for did, role in conn.execute("SELECT doc_id, decided_by FROM docs WHERE kind = 'episodic'"):
            head, _, idx = str(did).rpartition(":")
            if idx.isdigit() and (head not in best or int(idx) > best[head][0]):
                best[head] = (int(idx), str(did), str(role))
    return {did for _, did, role in best.values() if role == "assistant"}


def score_db(db: Path, terms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """對單一資料庫算分；回傳每筆含 score、coverage、最佳視窗起點的列表（未排序、未過濾狀態）。"""
    if not db.is_file() or not terms:
        return []
    try:
        with contextlib.closing(mem._ro_connect(db)) as conn:
            conn.row_factory = sqlite3.Row
            n, avg_len, df = _db_stats(conn, terms)
            rows = _candidates(conn, terms)
            finals = _turn_finals(conn) if rows and db.name == "episodic.sqlite" else set()
    except sqlite3.Error:
        return []
    if not rows or n <= 0:
        return []
    idf = {t["t"]: math.log(1.0 + (n - df.get(t["t"], 0) + 0.5) / (df.get(t["t"], 0) + 0.5)) for t in terms}
    total_idf = sum(idf.values()) or 1.0
    out: list[dict[str, Any]] = []
    for r in rows:
        doc = dict(r)
        title, body = doc.get("title") or "", doc.get("body") or ""
        if title and body.lstrip("#-* ").startswith(title):
            title = ""  # 踩坑與摘要的標題取自內文第一行：不重複算分、不佔節錄
        text = "\n".join(x for x in (title, doc.get("why") or "", body) if x)
        low = text.lower()
        norm = K1 * (1.0 - B_LEN + B_LEN * (len(low) / max(avg_len, 1.0)))
        bm, matched_idf, hits = 0.0, 0.0, {}
        for t in terms:
            tf = _count(t, low)
            if tf <= 0:
                continue
            bm += idf[t["t"]] * (tf / (tf + norm))
            matched_idf += idf[t["t"]]
            hits[t["t"]] = _positions(t, low)
        if not hits:
            continue
        cov = matched_idf / total_idf
        win_start, win_val = _best_window({k: v for k, v in hits.items() if v}, idf)
        local = win_val / total_idf
        doc.update({
            "_text": text, "_score": bm * (cov ** COV_POW) * (LOCAL_BASE + local), "_cov": cov, "_local": local, "_win": win_start,
            "_hits": hits, "_idf": idf, "_final": doc["doc_id"] in finals,
        })
        out.append(doc)
    return out


def _isolated(env: dict[str, str] | None) -> bool:
    e = os.environ if env is None else env
    return (str(e.get("OMNIKIT_MEM") or "").strip().lower() in mem_gate.OFF_VALUES
            or bool(str(e.get("OMNIKIT_BLIND") or "").strip()) or bool(str(e.get("OMNIKIT_EVAL_ISOLATED") or "").strip()))


def load_marks(state_dir: Path, project_id: str) -> dict[str, str]:
    """讀「已取代」標記（文字檔 superseded.jsonl：{doc_id, by, date, reason}），回傳 {舊ID: 新ID 或空字串}。"""
    import json
    p = mem.mem_dir(state_dir, project_id) / "superseded.jsonl"
    marks: dict[str, str] = {}
    if p.is_file():
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            with contextlib.suppress(ValueError):
                obj = json.loads(ln)
                if isinstance(obj, dict) and obj.get("doc_id"):
                    if obj.get("undo"):
                        marks.pop(str(obj["doc_id"]), None)
                    else:
                        marks[str(obj["doc_id"])] = str(obj.get("by") or "")
    return marks


def _prior(doc: dict[str, Any], newest: str, oldest: str) -> float:
    """與問句無關的先驗：提煉過的記憶與收尾回報優先於零散旁白；同樣相關時新的略優先。"""
    kind = doc["kind"]
    p = 1.0
    if kind == "decision" and doc.get("decided_by") == "user":
        p *= PRIOR_DECISION
    elif kind in AGENT_KINDS:
        p *= PRIOR_NOTE
    elif kind == "episodic" and doc.get("_final"):
        p *= PRIOR_FINAL
    d = str(doc.get("valid_from") or "")[:10]
    if d and newest > oldest and oldest <= d <= newest:
        span = _days(oldest, newest)
        if span > 0:
            p *= 1.0 + PRIOR_RECENCY * (_days(oldest, d) / span)
    return p


def _days(a: str, b: str) -> int:
    from datetime import date
    try:
        return (date.fromisoformat(b) - date.fromisoformat(a)).days
    except ValueError:
        return 0


def format_line(rank: int, r: dict[str, Any]) -> str:
    tags = ""
    if r.get("superseded"):
        tags += "［已取代" + (f"→{r['superseded_by']}" if r.get("superseded_by") else "") + "］"
    if r.get("unverified"):
        tags += f"〔{UNVERIFIED}〕"
    where = f"@{r['foreign']}" if r.get("foreign") else ""  # 跨專案的結果標出專案，context／get 要帶 -p 那個專案
    return f"{rank}. {r['id']}｜{r['date']}｜{KIND_LABELS.get(r['kind'], r['kind'])}{where}{tags}｜{r['snippet']}"


def search(
    state_dir: Path, project_id: str, query: str, *, limit: int = DEFAULT_LIMIT, domain: str = "",
    cross_project: bool = False, kinds: set[str] | None = None, include_sessions: bool = True,
    env: dict[str, str] | None = None, max_bytes: int = MAX_TOTAL_BYTES, min_local: float = MIN_LOCAL,
    semantic_backend: Any = None, cwd: str | Path | None = None, home: Path | None = None,
) -> dict[str, Any]:
    """第一步：回精簡索引。預設只搜當前專案；cross_project 也只跨同一個 domain。選配語意層未啟用或故障時透明退回純 FTS5。"""
    if _isolated(env):
        return {"ok": True, "isolated": True, "abstained": True, "results": [], "text": ""}
    pid = status_mod.validate_project_id(project_id)
    terms = query_terms(query)
    target_domain = mem_notes.proj_domain_of(state_dir, pid, domain, env)
    pids = [pid]
    if cross_project:
        pids += [p["project_id"] for p in mem_gate.registered_projects(state_dir, env=env)
                 if p["project_id"].casefold() != pid.casefold() and mem._domain_matches(p["domain"], target_domain)]
    try:
        sem_backend, sem_cfg = mem_semantic.resolve_backend(
            state_dir, pid, explicit_backend=semantic_backend, cwd=cwd, env=env, home=home,
        )
    except Exception:  # noqa: BLE001
        sem_backend, sem_cfg = None, {}
    scored: list[dict[str, Any]] = []
    if sem_backend is None:
        for cur in pids:
            mdir = mem.mem_dir(state_dir, cur)
            forgotten, marks = mem.load_forgotten(state_dir, cur), load_marks(state_dir, cur)
            for db in [mdir / "index.sqlite"] + ([mdir / "episodic.sqlite"] if include_sessions else []):
                for doc in score_db(db, terms):
                    if doc["doc_id"] in forgotten or not mem._domain_matches(doc["domain"], target_domain):
                        continue
                    if doc["status"] in ("retracted", "proposed") or (kinds and doc["kind"] not in kinds):
                        continue
                    if doc["_local"] < min_local:
                        continue
                    doc["_pid"] = cur
                    sup_by = marks.get(doc["doc_id"])
                    doc["_superseded"] = doc["status"] == "superseded" or bool(doc.get("invalid_at")) or sup_by is not None
                    doc["_sup_by"] = sup_by or doc.get("superseded_by") or ""
                    scored.append(doc)
        if not scored:
            return _result(pid, target_domain, query, [])
        dates = sorted(str(d.get("valid_from") or "")[:10] for d in scored if d.get("valid_from"))
        oldest, newest = (dates[0], dates[-1]) if dates else ("", "")
        for d in scored:
            d["_final_score"] = d["_score"] * _prior(d, newest, oldest)
    else:
        pool: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        fts_passed_docs: list[dict[str, Any]] = []
        for cur in pids:
            mdir = mem.mem_dir(state_dir, cur)
            forgotten, marks = mem.load_forgotten(state_dir, cur), load_marks(state_dir, cur)
            idx_db = mdir / "index.sqlite"
            dbs = [idx_db] + ([mdir / "episodic.sqlite"] if include_sessions else [])
            for db in dbs:
                for doc in score_db(db, terms):
                    if doc["doc_id"] in forgotten or not mem._domain_matches(doc["domain"], target_domain):
                        continue
                    if doc["status"] in ("retracted", "proposed") or (kinds and doc["kind"] not in kinds):
                        continue
                    doc["_pid"] = cur
                    sup_by = marks.get(doc["doc_id"])
                    doc["_superseded"] = doc["status"] == "superseded" or bool(doc.get("invalid_at")) or sup_by is not None
                    doc["_sup_by"] = sup_by or doc.get("superseded_by") or ""
                    doc["_fts_passed"] = doc["_local"] >= min_local
                    if doc["_fts_passed"]:
                        fts_passed_docs.append(doc)
                    skey = mem_semantic.doc_score_key(doc)
                    seen_keys.add(skey)
                    pool.append(doc)
                extra_docs = (
                    mem_semantic.load_eligible_truth_docs_readonly(
                        state_dir, cur, forgotten=forgotten, target_domain=target_domain, kinds=kinds, env=env,
                    )
                    if db == idx_db and not idx_db.is_file()
                    else mem_semantic.load_eligible_docs(db, forgotten=forgotten, target_domain=target_domain, kinds=kinds)
                )
                for doc in extra_docs:
                    doc["_pid"] = cur
                    skey = mem_semantic.doc_score_key(doc)
                    if skey in seen_keys:
                        continue
                    seen_keys.add(skey)
                    sup_by = marks.get(doc["doc_id"])
                    doc["_superseded"] = doc["status"] == "superseded" or bool(doc.get("invalid_at")) or sup_by is not None
                    doc["_sup_by"] = sup_by or doc.get("superseded_by") or ""
                    doc.update({"_score": 0.0, "_cov": 0.0, "_local": 0.0, "_win": 0, "_hits": {}, "_idf": {}, "_fts_passed": False})
                    pool.append(doc)
        sem_scores = mem_semantic.safe_score_documents(
            sem_backend, query, pool,
            state_dir=state_dir, project_id=pid,
            timeout_s=float(sem_cfg.get("timeout_s") or 1.5), env=env,
        )
        if sem_scores is None:
            scored = fts_passed_docs
            if not scored:
                return _result(pid, target_domain, query, [])
            dates = sorted(str(d.get("valid_from") or "")[:10] for d in scored if d.get("valid_from"))
            oldest, newest = (dates[0], dates[-1]) if dates else ("", "")
            for d in scored:
                d["_final_score"] = d["_score"] * _prior(d, newest, oldest)
        else:
            weight = float(sem_cfg.get("weight") if sem_cfg.get("weight") is not None else 0.35)
            for d in pool:
                skey = mem_semantic.doc_score_key(d)
                sem_val = sem_scores.get(skey, sem_scores.get(str(d["doc_id"]), 0.0))
                fts_raw = float(d["_score"]) if d["_fts_passed"] else 0.0
                if not d["_fts_passed"] and sem_val < mem_semantic.MIN_SEMANTIC_SCORE:
                    continue
                d["_fts_raw"] = fts_raw
                d["_sem_score"] = sem_val
                scored.append(d)
            if not scored:
                return _result(pid, target_domain, query, [])
            dates = sorted(str(d.get("valid_from") or "")[:10] for d in scored if d.get("valid_from"))
            oldest, newest = (dates[0], dates[-1]) if dates else ("", "")
            max_fts = max((d["_fts_raw"] for d in scored), default=0.0)
            for d in scored:
                if max_fts > 0.0:
                    hybrid = (1.0 - weight) * (d["_fts_raw"] / max_fts) + weight * d["_sem_score"]
                else:
                    hybrid = d["_sem_score"]
                d["_final_score"] = hybrid * _prior(d, newest, oldest)
    # 現役永遠排在已取代之前；同層依分數，再依日期新到舊
    ranked = sorted(scored, key=lambda d: (d["_superseded"], -d["_final_score"], _neg_date(d), d["doc_id"]))
    picked = ranked[: max(1, limit)]
    rows = [{
        "id": d["doc_id"], "project_id": d["_pid"], "kind": d["kind"], "date": str(d.get("valid_from") or "")[:10],
        "status": "superseded" if d["_superseded"] else d["status"], "superseded": d["_superseded"],
        "superseded_by": d["_sup_by"], "unverified": d["kind"] in AGENT_KINDS and d.get("decided_by") != "user",
        "score": round(d["_final_score"], 4), "coverage": round(d["_cov"], 3), "local": round(d["_local"], 3),
        "snippet": "", "foreign": d["_pid"] if d["_pid"].casefold() != pid.casefold() else "",
    } for d in picked]
    # 預算算的是「真的印到 stdout 的 bytes」：每一行的固定欄位（序號、ID、日期、類型、標籤、分隔）與行尾都算進去，
    # 剩下的才平分給節錄。固定欄位就放不下時少列幾筆（從排名後面的拿掉）並在最後一行講明，不超額。
    fixed = [len(format_line(i + 1, r).encode("utf-8")) + NEWLINE_BYTES for i, r in enumerate(rows)]
    keep = len(rows)

    def room(n: int) -> int:
        more = len(_more_line(len(rows) - n).encode("utf-8")) + NEWLINE_BYTES if n < len(rows) else 0
        return max_bytes - sum(fixed[:n]) - more

    while keep > 1 and room(keep) < keep * MIN_SNIPPET_BYTES:
        keep -= 1
    budget = max(0, room(keep)) // keep
    for d, row in zip(picked[:keep], rows[:keep]):
        if budget >= 8:
            row["snippet"] = _snippet(*_safe_text(d, terms, state_dir, env), d["_idf"], budget)
    return _result(pid, target_domain, query, rows[:keep], omitted=len(rows) - keep)


def _safe_text(d: dict[str, Any], terms: list[dict[str, Any]], state_dir: Path,
               env: dict[str, str] | None) -> tuple[str, dict[str, list[int]]]:
    """節錄用的內文。對話原文庫不會重建，可能是舊遮罩規則寫的：取節錄前先整篇再遮，命中位置跟著重算。"""
    text = mem.redact(d["_text"], state_dir=state_dir, env=env)
    if text == d["_text"]:
        return text, d["_hits"]
    low = text.lower()
    return text, {t["t"]: ps for t in terms if t["t"] in d["_hits"] and (ps := _positions(t, low))}


def _neg_date(d: dict[str, Any]) -> int:
    return -mem._date_sort_num(d.get("valid_from"))


def _more_line(omitted: int) -> str:
    return f"（另有 {omitted} 筆排在後面沒列出：整份輸出有 bytes 上限，加關鍵詞或 --kind 縮小範圍）"


def _result(pid: str, domain: str, query: str, rows: list[dict[str, Any]], *, omitted: int = 0) -> dict[str, Any]:
    if not rows:
        text = f"查無符合的記憶（專案 {pid}）。換關鍵詞再查，或這件事可能沒發生過。"
    else:
        text = "\n".join([*(format_line(i + 1, r) for i, r in enumerate(rows)), *([_more_line(omitted)] if omitted else [])])
    return {"ok": True, "project_id": pid, "domain": domain, "query": query, "abstained": not rows,
            "results": rows, "omitted": omitted, "text": text}


# ---------- 第二步：前後文；第三步：全文 ----------

def _find_doc(state_dir: Path, pid: str, doc_id: str, domain: str) -> tuple[dict[str, Any] | None, Path | None]:
    """依 ID 取一筆。跟第一步同一條領域邊界：這一筆寫下時的領域，現在的領域看不到就當作沒有（Q12）。"""
    if doc_id in mem.load_forgotten(state_dir, pid):
        return None, None
    for name in ("index.sqlite", "episodic.sqlite"):
        db = mem.mem_dir(state_dir, pid) / name
        if not db.is_file():
            continue
        with contextlib.suppress(sqlite3.Error), contextlib.closing(mem._ro_connect(db)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM docs WHERE doc_id = ?", (doc_id,)).fetchone()
            if row is not None:
                return (dict(row), db) if mem._domain_matches(str(row["domain"]), domain) else (None, None)
    return None, None


def _head_line(state_dir: Path, pid: str, doc: dict[str, Any], env: dict[str, str] | None) -> str:
    sup_by = load_marks(state_dir, pid).get(doc["doc_id"])
    superseded = doc["status"] == "superseded" or bool(doc.get("invalid_at")) or sup_by is not None
    row = {"id": doc["doc_id"], "date": str(doc.get("valid_from") or "")[:10], "kind": doc["kind"],
           "superseded": superseded, "superseded_by": sup_by or doc.get("superseded_by") or "",
           "unverified": doc["kind"] in AGENT_KINDS and doc.get("decided_by") != "user", "snippet": mem.redact(doc.get("title") or "", state_dir=state_dir, env=env)}
    return format_line(0, row).split(". ", 1)[1]


def _focus(body: str, query: str, limit_bytes: int) -> str:
    """有問句就取最相關的一段，沒有就取開頭；保留換行。"""
    terms = query_terms(query) if query else []
    low = body.lower()
    hits = {t["t"]: _positions(t, low) for t in terms}
    hits = {k: v for k, v in hits.items() if v}
    if not hits:
        return _clip_bytes(body.strip(), limit_bytes)
    start, _ = _best_window(hits, dict.fromkeys(hits, 1.0), width=max(60, limit_bytes // 3))
    begin = max(0, start - limit_bytes // 6)
    cut = body.rfind("\n", 0, begin + 1)
    begin = cut + 1 if cut >= 0 and begin - cut < 200 else begin
    return ("…" if begin > 0 else "") + _clip_bytes(body[begin:].strip(), limit_bytes)


def context(state_dir: Path, project_id: str, doc_id: str, *, query: str = "", before: int = 2, after: int = 2,
            max_bytes: int = 2400, domain: str = "", env: dict[str, str] | None = None) -> dict[str, Any]:
    """第二步：看某一筆的前後文。對話原文回同一場的前後幾則；其他種類回該筆最相關的一段。"""
    if _isolated(env):
        return {"ok": True, "isolated": True, "text": ""}
    pid = status_mod.validate_project_id(project_id)
    target_domain = mem_notes.proj_domain_of(state_dir, pid, domain, env)
    doc, db = _find_doc(state_dir, pid, doc_id, target_domain)
    if doc is None or db is None:
        return {"ok": False, "error": NOT_FOUND, "text": ""}
    lines = [_head_line(state_dir, pid, doc, env)]
    if doc["kind"] != "episodic":
        body = mem.redact(doc.get("body") or doc.get("why") or "", state_dir=state_dir, env=env)
        lines.append(_focus(body, query, max_bytes - len(lines[0].encode("utf-8")) - 8))
        return {"ok": True, "id": doc_id, "text": "\n".join(lines)}
    forgotten = mem.load_forgotten(state_dir, pid)
    with contextlib.closing(mem._ro_connect(db)) as conn:
        rows = [(str(r[0]), str(r[1]), str(r[2])) for r in conn.execute(
            "SELECT doc_id, decided_by, body, domain FROM docs WHERE rel_path = ? ORDER BY rowid", (doc["rel_path"],))
            if str(r[0]) not in forgotten and mem._domain_matches(str(r[3]), target_domain)]
    pos = next((i for i, r in enumerate(rows) if r[0] == doc_id), 0)
    lo, hi = max(0, pos - max(0, before)), min(len(rows), pos + max(0, after) + 1)
    side = max(160, (max_bytes // 2) // max(1, hi - lo - 1)) if hi - lo > 1 else 0
    for i in range(lo, hi):
        did, role, raw = rows[i]
        body = mem.redact(raw, state_dir=state_dir, env=env)
        who = "使用者" if role == "user" else "助理"
        if i == pos:
            lines.append(f"▶ {who}：" + _focus(body, query, max_bytes // 2))
        else:
            lines.append(f"{'↑' if i < pos else '↓'} {who}（{did}）：" + _clip_bytes(_WS_RE.sub(" ", body).strip(), side))
    return {"ok": True, "id": doc_id, "session": doc["rel_path"], "position": [pos + 1, len(rows)], "text": "\n".join(lines)}


def get(state_dir: Path, project_id: str, doc_id: str, *, max_bytes: int = 0, domain: str = "",
        env: dict[str, str] | None = None) -> dict[str, Any]:
    """第三步：取全文。有文字真相檔的讀真相檔（去敏後），對話原文讀索引裡存的那一則。"""
    if _isolated(env):
        return {"ok": True, "isolated": True, "text": ""}
    pid = status_mod.validate_project_id(project_id)
    doc, _ = _find_doc(state_dir, pid, doc_id, mem_notes.proj_domain_of(state_dir, pid, domain, env))
    if doc is None:
        return {"ok": False, "error": NOT_FOUND, "text": ""}
    body = mem.redact(doc.get("body") or "", state_dir=state_dir, env=env)
    src = mem.status_proj_dir(state_dir, pid) / str(doc.get("rel_path") or "")
    if doc["kind"] != "episodic" and src.is_file() and not mem.is_excluded_path(src):
        with contextlib.suppress(OSError):
            body = mem.redact(src.read_text(encoding="utf-8-sig", errors="replace"), state_dir=state_dir, env=env)
    text = _head_line(state_dir, pid, doc, env) + "\n" + body.strip()
    return {"ok": True, "id": doc_id, "text": _clip_bytes(text, max_bytes) if max_bytes > 0 else text}
