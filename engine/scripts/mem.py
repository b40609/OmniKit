# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""OmniKit 跨對話 × 跨模型記憶核心（omnikit-mem Phase 1，核心實作 <= 900 行）。

契約（2026-11-29 定案規格 × 2026-12-02 兩階段盲審 §2–§4；2026-12-08 預設層：踩坑與收尾摘要見 mem_notes.py、三步檢索見 mem_search.py）：
- 真相源：~/.omnikit/status/<project_id>/decisions/YYYY/D-YYYYMMDD-NN-<slug>.md（Git 版控）；
- 可刪衍生快取：~/.omnikit/mem/<project_id_casefold>/index.sqlite（中文 bigram + unicode61）
  與內容尋址凍結熱頭 hot.<digest[:16]>.txt（<= 1,000 B，無時分秒）；
- 獨立對話增量庫：~/.omnikit/mem/<project_id_casefold>/episodic.sqlite（水位線增量，不混入可重建庫）。
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cred_redact
import harness_hooks
import mem_gate
import privacy_rules
import statedir
import status as status_mod
import transcript_parser

ROOT = Path(__file__).resolve().parents[2]
HOT_VERSION, HOT_MAX_BYTES, MAX_HOT_ITEMS = "hv1", 1000, 5
NOW_BEGIN = "<!-- omnikit-mem:decisions:begin -->"
NOW_END = "<!-- omnikit-mem:decisions:end -->"
INDEX_SCHEMA, EPISODIC_SCHEMA = 1, 1

_PRIVATE_TAG_RE = re.compile(r"(?is)<private>.*?</private>")
_URL_CRED_RE = re.compile(r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]{0,31}://)([^:\s/@]{1,64}):([^@\s/]{1,128})@")
_VENDOR_SECRET_RES = (
    re.compile(r"(?<![A-Za-z0-9_-])sk-(?:(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{12,}|[A-Za-z0-9]{16,})"),
    re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,})"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bya29\.[A-Za-z0-9._-]{15,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----"),
)
_KV_SECRET_RE = re.compile(
    r'(?i)(\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret[_-]?key|client[_-]?secret|password|passwd|auth[_-]?token)\b["\']?\s*[:=]\s*["\']?)([^\s"\',;}{]{6,})'
)
_HEX32_RE = re.compile(r"(?<![A-Za-z0-9])[0-9a-fA-F]{32,}(?![A-Za-z0-9])")
_IMPERATIVE_RE = re.compile(
    r"^(?:以後(?:一律|都要|不要|禁止)?|記住(?:以後)?(?:不要|要|一律)|你必須|必須一律|永遠(?:不要|要)|每次都要|一律(?:不要|禁止)|禁止(?:你|模型)|請永遠|"
    r"(?:always|never|you\s+must|do\s+not\s+ever|from\s+now\s+on|remember\s+to\s+always)\b)",
    re.IGNORECASE,
)
_REL_TIME_RE = re.compile(
    r"(?:明天|後天|下週|下周|上週|上周|昨天|前天|最近|剛才|剛剛|等一下|這幾天|過幾天|下個月|"
    r"\b(?:tomorrow|yesterday|next\s+week|last\s+week|recently|just\s+now|soon|in\s+a\s+few\s+days)\b)",
    re.IGNORECASE,
)
_ABS_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_TIME_HHMM_RE = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)")
_CONTRACT_TIME_RE = re.compile(r"\d{1,2}:\d{2}")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_EN_TOK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_SLUG_RE = re.compile(r"[^\w-]+")
_DECISION_ID_RE = re.compile(r"^D-(\d{8})-(\d{2,})(?:-.+)?$")
_SKILL_MENTION_RE = re.compile(r"engine/skills/([a-z0-9][a-z0-9-]*)")
_TREE_LABELS = {
    "decisions": "結構化決策真相源", "specs": "鎖定驗收規格", "handoffs": "跨對話交接紀錄",
    "reports": "調研與審查報告", "archive": "歸檔歷史狀態", "inbox": "待評估收件匣", "episodic": "歷史對話正文索引",
}


def state_root(state_dir: Path | None = None) -> Path:
    return state_dir if state_dir is not None else statedir.state_dir()


def mem_dir(state_dir: Path, project_id: str) -> Path:
    return state_dir / "mem" / status_mod.validate_project_id(project_id).casefold()


def status_proj_dir(state_dir: Path, project_id: str) -> Path:
    return state_dir / "status" / status_mod.validate_project_id(project_id)


@contextlib.contextmanager
def mem_lock(state_dir: Path, project_id: str):
    """複用 status_mod 跨行程鎖（保護同一狀態目錄內之決策檔與索引寫入）。"""
    status_mod.validate_project_id(project_id)
    with status_mod.status_lock(state_dir):
        yield


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.replace("\r\n", "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".omnikit-mem-", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def is_excluded_path(path: str | Path) -> bool:
    norm = str(path).replace("\\", "/").lower()
    if "/.omnikit/harness/papercuts" in norm or "/harness/papercuts" in norm or norm.endswith("/tripwire-hits.jsonl"):
        return True
    return harness_hooks.is_secret_path(str(path))


def _private_denylist_patterns(state_dir: Path | None = None, env: dict[str, str] | None = None) -> list[re.Pattern[str]]:
    local = (state_dir / "private-denylist.txt") if state_dir is not None else privacy_rules.LOCAL
    try:
        raw, _ = privacy_rules.source(None, env, local)
        pats = privacy_rules.parse(raw)
    except (OSError, ValueError):
        return []
    out: list[re.Pattern[str]] = []
    for p in pats:
        with contextlib.suppress(re.error):
            out.append(re.compile(p))
    return out


def redact(text: str, *, state_dir: Path | None = None, env: dict[str, str] | None = None) -> str:
    """四層去敏（<private>、私有 denylist、供應商/KV/Hex/URL憑證、回饋環 sentinel）。"""
    if not text:
        return ""
    s = transcript_parser.strip_injected_sentinels(_PRIVATE_TAG_RE.sub("", text))
    for pat in _private_denylist_patterns(state_dir, env):
        s = pat.sub("«redacted»", s)
    s = _URL_CRED_RE.sub(r"\1«redacted»:«redacted»@", s)
    for pat in _VENDOR_SECRET_RES:
        s = pat.sub("«redacted»", s)
    s = cred_redact.redact(s, "«redacted»")
    return _HEX32_RE.sub("«redacted»", _KV_SECRET_RE.sub(r"\1«redacted»", s))


def cjk_bigram_tokens(text: str) -> str:
    """中文 bigram 分詞＋保留英文識別字，解決 FTS5 trigram 搜 2 字中文 0 命中問題。"""
    toks: list[str] = []
    for run in _CJK_RUN_RE.findall(text or ""):
        if len(run) == 1:
            toks.append(run)
        else:
            toks.extend(run[i : i + 2] for i in range(len(run) - 1))
    toks.extend(en.lower() for en in _EN_TOK_RE.findall(text or ""))
    return " ".join(toks)


def tree_context_for(project_id: str, rel_path: str) -> str:
    parts = [p for p in str(rel_path or "").replace("\\", "/").lstrip("/").split("/") if p]
    if not parts:
        return project_id
    label = _TREE_LABELS.get(parts[0], parts[0])
    sub = "/".join(parts[:-1]) if len(parts) > 1 else parts[0]
    return f"{project_id}/{sub}（{label}）"


def check_admission(title: str, why: str, revisit_when: str, body: str = "") -> tuple[str, str]:
    """記憶准入規則：回傳 ('accept'|'proposed'|'reject', reason)。"""
    t, w, rv = (title or "").strip(), (why or "").strip(), (revisit_when or "").strip()
    if not t:
        return "reject", "title 不可為空"
    if not w:
        return "reject", "why 為必填欄位"
    if len(w) > 200:
        return "reject", f"why 超過 200 字元上限（目前 {len(w)}）"
    if not rv:
        return "reject", "revisit_when 為必填欄位"
    for fname, val in (("title", t), ("why", w), ("body", (body or "").strip())):
        if val and _IMPERATIVE_RE.search(val):
            return "reject", f"{fname} 為指令祈使口吻，應改寫規則檔 AGENTS.md 而非決策記憶"
    combined = f"{t} {w} {rv}"
    m_rel = _REL_TIME_RE.search(combined)
    if m_rel and not _ABS_DATE_RE.search(combined):
        return "proposed", f"含未錨定之相對時間詞「{m_rel.group(0)}」，自動轉為 proposed 待審"
    return "accept", "ok"


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if s in ("", "null", "None", "~"):
        return None
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [x.strip().strip("\"'") for x in inner.split(",") if x.strip().strip("\"'")] if inner else []
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'") else s


def _fmt_scalar(val: Any) -> str:
    if val is None or val == "":
        return "null"
    if isinstance(val, list):
        return "[" + ", ".join(str(x) for x in val) + "]"
    s = str(val).replace("\n", " ").strip()
    return json.dumps(s, ensure_ascii=False) if any(ch in s for ch in ':#[]{}"') else s


def parse_decision_file(path: Path) -> tuple[dict[str, Any], str]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")
    if not raw.startswith("---\n") or "\n---\n" not in raw:
        return {}, raw
    head, body = raw.split("\n---\n", 1)
    meta = {k.strip(): _parse_scalar(v) for ln in head.splitlines()[1:]
            if ln.strip() and not ln.lstrip().startswith("#") and ":" in ln for k, v in (ln.split(":", 1),)}
    return meta, body.strip()


def format_decision_file(meta: dict[str, Any], body: str) -> str:
    order = ("id", "title", "status", "decided_by", "domain", "valid_from", "recorded_at",
             "invalid_at", "supersedes", "superseded_by", "why", "revisit_when", "source", "tags")
    keys = [k for k in order if k in meta] + [k for k in meta if k not in order]
    head = "\n".join(["---", *(f"{k}: {_fmt_scalar(meta[k])}" for k in keys), "---"])
    return head + ("\n\n" + body.strip() if (body or "").strip() else "") + "\n"


def list_decisions(state_dir: Path, project_id: str) -> list[dict[str, Any]]:
    pdir, ddir = status_proj_dir(state_dir, project_id), status_proj_dir(state_dir, project_id) / "decisions"
    if not ddir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(ddir.rglob("*.md")):
        with contextlib.suppress(OSError):
            meta, body = parse_decision_file(p)
            if meta.get("id"):
                out.append({"path": p, "rel": p.relative_to(pdir).as_posix(), "meta": meta, "body": body})
    return out


def compute_source_digest(state_dir: Path, project_id: str, domain: str) -> str:
    """遞迴掃描真相檔 decisions／pitfalls／summaries 的 *.md（排序 relpath|size|mtime_ns）＋ project_id ＋ domain ＋ hv1 ＋遮罩規則版本（規則變嚴時舊索引要重建）。"""
    pdir, h, rows = status_proj_dir(state_dir, project_id), hashlib.sha256(), []
    for sub in ("decisions", *mem_notes.NOTE_FOLDERS):
        for p in ((pdir / sub).rglob("*.md") if (pdir / sub).is_dir() else ()):
            with contextlib.suppress(OSError):
                st = p.stat()
                rows.append(f"{p.relative_to(pdir / sub).as_posix() if sub == 'decisions' else p.relative_to(pdir).as_posix()}|{st.st_size}|{st.st_mtime_ns}")
    for r in sorted(rows):
        h.update((r + "\n").encode())
    h.update(f"pid={project_id}|domain={domain}|ver={HOT_VERSION}|redact={cred_redact.RULES_VERSION}\n".encode())
    return h.hexdigest()


def _skill_conflict_warnings(decisions: list[dict[str, Any]], repo_root: Path | None) -> list[str]:
    if repo_root is None or not (sroot := repo_root / "engine" / "skills").is_dir():
        return []
    hits: set[str] = set()
    for item in decisions:
        m = item["meta"]
        vf = str(m.get("valid_from") or "")[:10]
        if not _ABS_DATE_RE.fullmatch(vf):
            continue
        with contextlib.suppress(ValueError):
            vf_date = date.fromisoformat(vf)
            for sname in _SKILL_MENTION_RE.findall(f"{m.get('title') or ''} {m.get('why') or ''}"):
                sf = sroot / sname / "SKILL.md"
                with contextlib.suppress(OSError):
                    if sf.is_file() and datetime.fromtimestamp(sf.stat().st_mtime).date() > vf_date:
                        hits.add(f"⚠ skill {sname} 在決策後改過")
    return sorted(hits)


def _domain_matches(dec_domain: str, target_domain: str) -> bool:
    d, t = (dec_domain or "").strip().lower(), (target_domain or "").strip().lower()
    if not d or not t:
        return False
    return d == t or (d.endswith("/*") and t.startswith(d[:-1])) or t.startswith(d + "/")


def _date_sort_num(val: Any) -> int:
    return int(re.sub(r"\D", "", str(val or "0000-00-00")[:10]) or "0")


def render_hot_header(
    state_dir: Path, project_id: str, domain: str, *, repo_root: Path | None = ROOT, env: dict[str, str] | None = None,
    tail: list[str] | None = None,
) -> str:
    """產出決定性凍結熱頭（<= 1,000 UTF-8 B、無時分秒、超過從尾端整條裁切）；tail 為開場注入的動態尾段（摘要、查詢指令）。"""
    active = [
        d for d in list_decisions(state_dir, project_id)
        if str(d["meta"].get("status") or "").lower() == "active"
        and str(d["meta"].get("decided_by") or "").lower() == "user"
        and not d["meta"].get("invalid_at")
        and _domain_matches(str(d["meta"].get("domain") or ""), domain)
    ]
    if not active and not tail:
        return ""
    active.sort(key=lambda d: (str(d["meta"].get("domain") or ""), -_date_sort_num(d["meta"].get("valid_from")), str(d["meta"].get("id") or "")))
    picked = active[:MAX_HOT_ITEMS]
    head = f"⟦omnikit-mem {HOT_VERSION} {project_id}⟧"
    footer = "\n".join([*_skill_conflict_warnings(picked, repo_root),
                        *(tail or [mem_notes.query_line(project_id, env=env)]), "⟦/omnikit-mem⟧"])
    items: list[str] = []
    for d in picked:
        m = d["meta"]
        title = _TIME_HHMM_RE.sub("", redact(str(m.get("title") or ""), state_dir=state_dir, env=env)).strip()
        rv = _TIME_HHMM_RE.sub("", redact(str(m.get("revisit_when") or ""), state_dir=state_dir, env=env)).strip()[:40]
        sup = m.get("supersedes") or []
        sup_tag = f"［取代 {sup[0]}］" if isinstance(sup, list) and sup else ""
        items.append(f"- {m['id']}（{str(m.get('valid_from') or '')[:10]}）：{title}{sup_tag}（revisit：{rv}）")
    while True:
        cand = _CONTRACT_TIME_RE.sub("", "\n".join([head, *([f"有效決策（{domain}）："] if items else []), *items, footer]))
        if len(cand.encode("utf-8")) <= HOT_MAX_BYTES and (items or tail):
            return cand
        if not items:
            return ""
        items.pop()


def hot_cache_path(state_dir: Path, project_id: str, digest: str) -> Path:
    return mem_dir(state_dir, project_id) / f"hot.{digest[:16]}.txt"


def write_hot_cache(
    state_dir: Path, project_id: str, domain: str, *, repo_root: Path | None = ROOT, env: dict[str, str] | None = None
) -> tuple[Path, str]:
    digest = compute_source_digest(state_dir, project_id, domain)
    text = render_hot_header(state_dir, project_id, domain, repo_root=repo_root, env=env)
    target = hot_cache_path(state_dir, project_id, digest)
    _atomic_write_text(target, text)
    old = sorted(mem_dir(state_dir, project_id).glob("hot.*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in (s for s in old[3:] if s != target):
        stale.unlink(missing_ok=True)
    return target, text


def read_hot_header_readonly(
    state_dir: Path, project_id: str, domain: str, *, repo_root: Path | None = ROOT, env: dict[str, str] | None = None
) -> str:
    """Hook 專用：絕不寫檔。內容尋址快取命中直接 read_bytes，miss 則記憶體即時從 frontmatter 計算。"""
    cached = hot_cache_path(state_dir, project_id, compute_source_digest(state_dir, project_id, domain))
    if cached.is_file():
        with contextlib.suppress(OSError, UnicodeDecodeError):
            return cached.read_bytes().decode("utf-8")
    return render_hot_header(state_dir, project_id, domain, repo_root=repo_root, env=env)


def render_now_managed(state_dir: Path, project_id: str, *, env: dict[str, str] | None = None) -> dict[str, Any]:
    """原子重繪 NOW.md 受管定案區；標記缺失或重複拒絕寫入，標記外逐位元組不變。"""
    now_f = status_proj_dir(state_dir, project_id) / "NOW.md"
    if not now_f.is_file():
        return {"ok": False, "error": f"找不到 {now_f}"}
    raw = now_f.read_bytes().decode("utf-8")
    b_cnt, e_cnt = raw.count(NOW_BEGIN), raw.count(NOW_END)
    if b_cnt != 1 or e_cnt != 1:
        return {"ok": False, "error": f"NOW.md 受管區標記異常（begin={b_cnt}, end={e_cnt}），拒絕寫入"}
    b_idx, e_idx = raw.index(NOW_BEGIN), raw.index(NOW_END)
    if e_idx < b_idx:
        return {"ok": False, "error": "NOW.md 受管區 end 標記早於 begin 標記"}
    active = [d for d in list_decisions(state_dir, project_id)
              if str(d["meta"].get("status") or "").lower() == "active" and not d["meta"].get("invalid_at")]
    active.sort(key=lambda d: (-_date_sort_num(d["meta"].get("valid_from")), str(d["meta"].get("id") or "")))
    rows = [
        f"- `{d['meta']['id']}`（{str(d['meta'].get('valid_from') or '')[:10]}｜{d['meta'].get('domain')}）："
        f"**{redact(str(d['meta'].get('title') or ''), state_dir=state_dir, env=env)}** — "
        f"{redact(str(d['meta'].get('why') or ''), state_dir=state_dir, env=env)}"
        f"（改判：{redact(str(d['meta'].get('revisit_when') or ''), state_dir=state_dir, env=env)}）"
        for d in active[:12]
    ]
    inner = "\n" + ("\n".join(rows) if rows else "- （尚無結構化定案）") + "\n"
    updated = raw[: b_idx + len(NOW_BEGIN)] + inner + raw[e_idx:]
    if updated != raw:
        _atomic_write_text(now_f, updated)
    return {"ok": True, "path": str(now_f), "active_count": len(active)}


def load_forgotten(state_dir: Path, project_id: str) -> set[str]:
    p = mem_dir(state_dir, project_id) / "forget.jsonl"
    if not p.is_file():
        return set()
    ids: set[str] = set()
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(ln)
            if isinstance(obj, dict) and obj.get("doc_id"):
                ids.add(str(obj["doc_id"]))
    return ids


def forget_doc(state_dir: Path, project_id: str, doc_id: str, reason: str = "", domain: str = "") -> dict[str, Any]:
    """索引層遺忘（不刪 Git 決策檔，記錄墓碑並立即剔除 SQLite 索引）。"""
    mdir = mem_dir(state_dir, project_id)
    mdir.mkdir(parents=True, exist_ok=True)
    row = {"ts": date.today().isoformat(), "doc_id": doc_id, "reason": redact(reason, state_dir=state_dir), **({"domain": domain} if domain else {})}  # 那一筆寫下時的領域
    with mem_lock(state_dir, project_id):
        with (mdir / "forget.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        for db_name in ("index.sqlite", "episodic.sqlite"):
            db = mdir / db_name
            if db.is_file():  # closing：中途出錯也把連線關掉（Windows 上沒關的連線會讓之後的換檔失敗）
                with contextlib.suppress(sqlite3.Error), contextlib.closing(sqlite3.connect(str(db))) as conn, conn:
                    for tbl in ("docs", "fts_zh", "fts_en"):
                        conn.execute(f"DELETE FROM {tbl} WHERE doc_id = ?", (doc_id,))
    return {"ok": True, "doc_id": doc_id}


def _init_fts_schema(conn: sqlite3.Connection, schema_ver: int) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS docs (doc_id TEXT PRIMARY KEY, kind TEXT NOT NULL, rel_path TEXT NOT NULL, "
        "title TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL, decided_by TEXT NOT NULL, "
        "domain TEXT NOT NULL, valid_from TEXT NOT NULL, recorded_at TEXT NOT NULL, invalid_at TEXT, "
        "superseded_by TEXT, why TEXT NOT NULL, revisit_when TEXT NOT NULL, tree_context TEXT NOT NULL)"
    )
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts_zh USING fts5(doc_id UNINDEXED, title, body, tokenize='unicode61')")
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts_en USING fts5(doc_id UNINDEXED, title, body, tokenize='unicode61 remove_diacritics 2')")
    conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('schema', ?)", (str(schema_ver),))


def _insert_doc(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    cols = ("doc_id", "kind", "rel_path", "title", "body", "status", "decided_by", "domain",
            "valid_from", "recorded_at", "invalid_at", "superseded_by", "why", "revisit_when", "tree_context")
    conn.execute(f"INSERT OR REPLACE INTO docs ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                 tuple(row[c] for c in cols))
    joined = f"{row['why']} {row['revisit_when']} {row['body']}"
    conn.execute("DELETE FROM fts_zh WHERE doc_id = ?", (row["doc_id"],))
    conn.execute("DELETE FROM fts_en WHERE doc_id = ?", (row["doc_id"],))
    conn.execute("INSERT INTO fts_zh(doc_id, title, body) VALUES (?, ?, ?)",
                 (row["doc_id"], cjk_bigram_tokens(row["title"]), cjk_bigram_tokens(joined)))
    conn.execute("INSERT INTO fts_en(doc_id, title, body) VALUES (?, ?, ?)", (row["doc_id"], row["title"], joined))


def _doc_row(
    doc_id: str, kind: str, rel_path: str, title: str, body: str, domain: str, valid_from: str,
    tree_context: str, *, status_v: str = "active", decided_by: str = "user", recorded_at: str = "",
    invalid_at: str | None = None, superseded_by: str | None = None, why: str = "", revisit_when: str = "",
) -> dict[str, Any]:
    return {
        "doc_id": doc_id, "kind": kind, "rel_path": rel_path, "title": title, "body": body,
        "status": status_v, "decided_by": decided_by, "domain": domain, "valid_from": valid_from,
        "recorded_at": recorded_at or valid_from, "invalid_at": invalid_at,
        "superseded_by": superseded_by, "why": why, "revisit_when": revisit_when, "tree_context": tree_context,
    }


def rebuild_index(
    state_dir: Path, project_id: str, *, domain: str = "", env: dict[str, str] | None = None
) -> dict[str, Any]:
    """從真相源確定性重建可刪快取 index.sqlite（tmp 寫完原子 os.replace）。"""
    pid = status_mod.validate_project_id(project_id)
    pdir, mdir = status_proj_dir(state_dir, pid), mem_dir(state_dir, pid)
    mdir.mkdir(parents=True, exist_ok=True)
    proj_domain = domain or mem_gate.infer_domain(pid, str(pdir))
    forgotten, digest = load_forgotten(state_dir, pid), compute_source_digest(state_dir, pid, proj_domain)
    with mem_lock(state_dir, pid):
        fd, tmp_name = tempfile.mkstemp(prefix=".idx-", suffix=".sqlite", dir=str(mdir))
        os.close(fd)
        tmp_db, count = Path(tmp_name), 0
        try:
            conn = sqlite3.connect(str(tmp_db))
            _init_fts_schema(conn, INDEX_SCHEMA)
            conn.executemany("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)",
                             [("source_digest", digest), ("rebuilt_at", date.today().isoformat())])
            for d in list_decisions(state_dir, pid):
                m = d["meta"]
                did = str(m.get("id") or "")
                if not did or did in forgotten:
                    continue
                _insert_doc(conn, _doc_row(
                    did, "decision", d["rel"], redact(str(m.get("title") or did), state_dir=state_dir, env=env),
                    redact(d["body"], state_dir=state_dir, env=env), str(m.get("domain") or proj_domain).lower(),
                    str(m.get("valid_from") or "")[:10], tree_context_for(pid, d["rel"]),
                    status_v=str(m.get("status") or "active").lower(),
                    decided_by=str(m.get("decided_by") or "user").lower(),
                    recorded_at=str(m.get("recorded_at") or m.get("valid_from") or "")[:10],
                    invalid_at=str(m.get("invalid_at"))[:10] if m.get("invalid_at") else None,
                    superseded_by=str(m.get("superseded_by")) if m.get("superseded_by") else None,
                    why=redact(str(m.get("why") or ""), state_dir=state_dir, env=env),
                    revisit_when=redact(str(m.get("revisit_when") or ""), state_dir=state_dir, env=env),
                ))
                count += 1
            for sub_name in ("specs", "handoffs", "reports"):
                sfolder = pdir / sub_name
                if not sfolder.is_dir():
                    continue
                for fp in sorted(sfolder.rglob("*.md")):
                    rel = fp.relative_to(pdir).as_posix()
                    doc_id = f"doc:{rel}"
                    if is_excluded_path(fp) or doc_id in forgotten:
                        continue
                    try:
                        raw = fp.read_text(encoding="utf-8-sig", errors="replace")[:32768]
                    except OSError:
                        continue
                    title = next((ln.lstrip("# ").strip() for ln in raw.splitlines() if ln.strip()), fp.stem)
                    m_dt = _ABS_DATE_RE.search(fp.name)
                    dt_s = m_dt.group(0) if m_dt else date.fromtimestamp(fp.stat().st_mtime).isoformat()
                    _insert_doc(conn, _doc_row(
                        doc_id, sub_name[:-1], rel, redact(title[:160], state_dir=state_dir, env=env),
                        redact(raw, state_dir=state_dir, env=env), mem_notes.doc_domain(raw, proj_domain), dt_s,
                        tree_context_for(pid, rel), decided_by="doc",  # 文件自己寫了 domain 就照它，不跟著專案改領域
                    ))
                    count += 1
            count += mem_notes.index_notes(conn, state_dir, pid, proj_domain, forgotten, env=env)
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.close()
            for suffix in ("-wal", "-shm"):
                Path(str(tmp_db) + suffix).unlink(missing_ok=True)
            os.replace(tmp_db, mdir / "index.sqlite")
        except Exception:
            tmp_db.unlink(missing_ok=True)
            raise
        write_hot_cache(state_dir, pid, proj_domain, env=env)
    return {"ok": True, "project_id": pid, "indexed": count, "source_digest": digest}


def index_session_incremental(
    state_dir: Path, project_id: str, transcript_path: str | Path, *,
    provider: str = "", session_id: str = "", domain: str = "", env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """依 (provider, session_id, size, mtime_ns, byte_offset) 增量索引對話至獨立 episodic.sqlite。"""
    tpath = Path(transcript_path)
    if not tpath.is_file() or is_excluded_path(tpath):
        return {"ok": True, "skipped": True, "added": 0}
    pid = status_mod.validate_project_id(project_id)
    proj_domain = domain or mem_gate.infer_domain(pid, "")
    mdir = mem_dir(state_dir, pid)
    mdir.mkdir(parents=True, exist_ok=True)
    forgotten, st, sid = load_forgotten(state_dir, pid), tpath.stat(), session_id or tpath.stem
    # closing：讀 transcript 中途丟例外也把連線關掉，不靠 GC
    with mem_lock(state_dir, pid), contextlib.closing(sqlite3.connect(str(mdir / "episodic.sqlite"))) as conn:
        _init_fts_schema(conn, EPISODIC_SCHEMA)
        conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('rebuildable', 'false')")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS watermarks (key TEXT PRIMARY KEY, provider TEXT NOT NULL, "
            "session_id TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, byte_offset INTEGER NOT NULL)"
        )
        wm_key = f"{provider or 'auto'}:{sid}"
        row = conn.execute("SELECT size, mtime_ns, byte_offset FROM watermarks WHERE key = ?", (wm_key,)).fetchone()
        if row and int(row[0]) == st.st_size and int(row[1]) == st.st_mtime_ns:
            return {"ok": True, "skipped": True, "added": 0}
        # 來源檔比上次讀到的位置還短（被截短或改寫）：已收錄的舊原文一則都不刪（只有明確 forget 才刪），新內容從頭讀、另起一代編號
        rewound, gen_row = bool(row) and st.st_size < int(row[2]), conn.execute("SELECT v FROM meta WHERE k = ?", (f"rewind:{wm_key}",)).fetchone()
        gen = int(gen_row[0] if gen_row else 0) + int(rewound)
        if rewound:
            conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (f"rewind:{wm_key}", str(gen)))
        offset = int(row[2]) if (row and not rewound) else 0
        with tpath.open("rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
            new_offset = fh.tell()
        entries: list[dict[str, Any]] = []
        for ln in chunk.decode("utf-8", errors="replace").splitlines():
            with contextlib.suppress(ValueError, RecursionError):  # 極深巢狀的一行（工具輸出）略過，不讓 Stop 中斷
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    entries.append(obj)
        prov = provider or transcript_parser.detect_provider(entries)
        added = 0
        for idx, item in enumerate(transcript_parser.iter_content(entries, exclude_injected=True)):
            doc_id = f"ep:{prov}:{sid}:{f'r{gen}.' if gen else ''}{offset}:{idx}"
            if doc_id in forgotten:
                continue
            safe_files = [fp for fp in item["files"] if not is_excluded_path(fp)]
            body_txt = item["text"] + (f"\n修改檔案：{', '.join(safe_files)}" if safe_files else "")
            body = redact(body_txt, state_dir=state_dir, env=env).strip()
            if not body:
                continue
            ts_d = item["ts"][:10] if _ABS_DATE_RE.match(item["ts"][:10]) else date.today().isoformat()
            _insert_doc(conn, _doc_row(
                doc_id, "episodic", f"episodic/{prov}/{sid}", f"{prov} {item['role']} ({ts_d})", body[:4000],
                proj_domain, ts_d, f"{pid}/episodic/{prov}（{_TREE_LABELS['episodic']}）", decided_by=item["role"],
            ))
            added += 1
        conn.execute(
            "INSERT OR REPLACE INTO watermarks(key, provider, session_id, size, mtime_ns, byte_offset) VALUES (?,?,?,?,?,?)",
            (wm_key, prov, sid, st.st_size, st.st_mtime_ns, new_offset),
        )
        conn.commit()
    return {"ok": True, "added": added, "provider": prov, "offset": new_offset}


def _ro_connect(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{quote(db.resolve().as_posix(), safe='/:')}?mode=ro", uri=True, timeout=0.5)


def _index_integrity_state(idx_db: Path, expected_digest: str) -> tuple[bool, bool]:
    """檢查索引檔完整性與時效，回傳 (corrupt, stale)。"""
    if not idx_db.is_file():
        return False, True
    try:
        if idx_db.stat().st_size == 0:
            return True, True
        with contextlib.closing(_ro_connect(idx_db)) as conn:
            if str((conn.execute("PRAGMA quick_check").fetchone() or ("",))[0]).lower() != "ok":
                return True, True
            conn.execute("SELECT (SELECT count(*) FROM docs), (SELECT count(*) FROM fts_zh)").fetchone()
            row = conn.execute("SELECT v FROM meta WHERE k = 'source_digest'").fetchone()
        return False, (row is None) or (str(row[0]) != expected_digest)
    except (OSError, sqlite3.Error):
        return True, True


def _search_db(db: Path, query: str, limit: int, *, raise_corrupt: bool = False) -> list[tuple[dict[str, Any], float]]:
    zh_q = " OR ".join(f'"{t}"' for t in dict.fromkeys(cjk_bigram_tokens(query).split()[:12]))
    en_q = " OR ".join(f'"{t.lower()}"' for t in dict.fromkeys(_EN_TOK_RE.findall(query or "")[:12]))
    if not db.is_file() or (not zh_q and not en_q):
        return []
    scores: dict[str, float] = {}
    try:
        with contextlib.closing(_ro_connect(db)) as conn:
            conn.row_factory = sqlite3.Row
            for tbl, q in ((t, qs) for t, qs in (("fts_zh", zh_q), ("fts_en", en_q)) if qs):
                try:
                    for r in conn.execute(f"SELECT doc_id, bm25({tbl}) AS rank FROM {tbl} WHERE {tbl} MATCH ? ORDER BY rank LIMIT ?",
                                          (q, limit * 3)).fetchall():
                        did = str(r["doc_id"])
                        scores[did] = max(scores.get(did, 0.0), -float(r["rank"]) if r["rank"] is not None else 0.1)
                except sqlite3.OperationalError as exc:
                    if not any(k in str(exc).lower() for k in ("fts5", "syntax error", "no such column")):
                        raise
            if not scores:
                return []
            marks = ",".join("?" for _ in scores)
            out = [(dict(d), scores[str(d["doc_id"])]) for d in conn.execute(f"SELECT * FROM docs WHERE doc_id IN ({marks})", list(scores)).fetchall()]
    except sqlite3.Error:
        if raise_corrupt:
            raise
        return []
    return sorted(out, key=lambda pair: (-pair[1], pair[0]["doc_id"]))


def _hit_row(doc_id: str, project_id: str, kind: str, status_v: str, title: str, why: str, revisit_when: str,
             valid_from: str, tree_context: str, score: float, snippet: str, note: str | None = None) -> dict[str, Any]:
    return {
        "doc_id": doc_id, "project_id": project_id, "kind": kind, "status": status_v, "title": title,
        "why": why, "revisit_when": revisit_when, "valid_from": valid_from, "tree_context": tree_context,
        "score": round(score, 4), "snippet": snippet, **({"note": note} if note else {}),
    }


def recall(
    state_dir: Path, project_id: str, query: str, *, domain: str = "", as_of: str | None = None,
    known_as_of: str | None = None, cross_project: bool = False, include_sessions: bool = True,
    limit: int = 10, env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """雙時序＋domain 硬隔離檢索；預設只回現役，命中失效決策自動指向新定案。"""
    e = os.environ if env is None else env
    if (str(e.get("OMNIKIT_MEM") or "").strip().lower() in mem_gate.OFF_VALUES
            or str(e.get("OMNIKIT_BLIND") or "").strip() or str(e.get("OMNIKIT_EVAL_ISOLATED") or "").strip()):
        return {"ok": True, "isolated": True, "results": []}
    pid = status_mod.validate_project_id(project_id)
    target_domain = domain or mem_gate.infer_domain(pid, str(status_proj_dir(state_dir, pid)))
    target_pids = [pid] + (
        [p["project_id"] for p in mem_gate.registered_projects(state_dir)
         if p["project_id"].casefold() != pid.casefold() and _domain_matches(p["domain"], target_domain)]
        if cross_project else []
    )
    hits: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for cur_pid in target_pids:
        mdir, pdir = mem_dir(state_dir, cur_pid), status_proj_dir(state_dir, cur_pid)
        idx_db, cur_domain = mdir / "index.sqlite", mem_gate.infer_domain(cur_pid, str(pdir))
        has_sources = any((pdir / s).is_dir() for s in ("decisions", "specs", "handoffs", "reports", *mem_notes.NOTE_FOLDERS))
        if has_sources and any(_index_integrity_state(idx_db, compute_source_digest(state_dir, cur_pid, cur_domain))):
            with contextlib.suppress(OSError, sqlite3.Error):
                rebuild_index(state_dir, cur_pid, domain=cur_domain, env=e)
        dec_by_id = {str(d["meta"].get("id")): d["meta"] for d in list_decisions(state_dir, cur_pid)}
        for db in [idx_db] + ([mdir / "episodic.sqlite"] if include_sessions else []):
            try:
                rows_found = _search_db(db, query, limit, raise_corrupt=(db == idx_db and has_sources))
            except sqlite3.Error:
                rows_found = []
                with contextlib.suppress(OSError, sqlite3.Error):
                    rebuild_index(state_dir, cur_pid, domain=cur_domain, env=e)
                    rows_found = _search_db(db, query, limit)
            for doc, score in rows_found:
                if not _domain_matches(doc["domain"], target_domain) or (known_as_of and doc["recorded_at"] and doc["recorded_at"] > known_as_of):
                    continue
                if as_of:
                    if (doc["valid_from"] and doc["valid_from"] > as_of) or (doc["invalid_at"] and doc["invalid_at"] <= as_of):
                        continue
                elif doc["status"] == "retracted":
                    continue
                elif doc["status"] == "superseded" or doc["invalid_at"]:
                    sup_id = doc.get("superseded_by")
                    if sup_id and sup_id in dec_by_id and sup_id not in seen_ids:
                        newer = dec_by_id[sup_id]
                        seen_ids.add(sup_id)
                        hits.append(_hit_row(sup_id, cur_pid, "decision", str(newer.get("status") or "active"),
                                             str(newer.get("title") or sup_id), str(newer.get("why") or ""),
                                             str(newer.get("revisit_when") or ""), str(newer.get("valid_from") or "")[:10],
                                             doc["tree_context"], score, str(newer.get("why") or ""), f"原命中 {doc['doc_id']} 已被 {sup_id} 取代"))
                    continue
                if doc["doc_id"] not in seen_ids:
                    seen_ids.add(doc["doc_id"])
                    hits.append(_hit_row(doc["doc_id"], cur_pid, doc["kind"], doc["status"], doc["title"], doc["why"],
                                         doc["revisit_when"], doc["valid_from"], doc["tree_context"], score, doc["body"] or doc["why"]))
    top = sorted(hits, key=lambda r: (-float(r["score"]), r["doc_id"]))[:limit]
    for row in top:  # 決策檔與對話原文庫可能是舊規則寫的：輸出前再遮一次，截短放在遮罩之後
        for field in ("title", "why", "revisit_when", "snippet"):
            row[field] = redact(str(row[field] or ""), state_dir=state_dir, env=e)
        row["snippet"] = row["snippet"][:240]
    return {"ok": True, "project_id": pid, "domain": target_domain, "results": top}


def decide(
    state_dir: Path, project_id: str, *, title: str, why: str, revisit_when: str, body: str = "",
    domain: str = "", decided_by: str = "user", supersedes: list[str] | None = None, tags: list[str] | None = None,
    source: str = "", valid_from: str = "", slug: str = "", repo_root: Path | None = ROOT, env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """寫入新決策檔、處理雙向 supersedes、重繪 NOW.md 與凍結熱頭並重建索引。"""
    pid = status_mod.validate_project_id(project_id)
    adm_status, adm_reason = check_admission(title, why, revisit_when, body)
    if adm_status == "reject":
        return {"ok": False, "rejected": True, "reason": adm_reason}
    proj_domain = (domain or mem_gate.infer_domain(pid, str(status_proj_dir(state_dir, pid)))).strip().lower()
    day = (valid_from or date.today().isoformat())[:10]
    status_val = "proposed" if (adm_status == "proposed" or decided_by.lower() != "user") else "active"
    sup_list = [s.strip() for s in (supersedes or []) if s.strip()]
    similar = recall(state_dir, pid, title, domain=proj_domain, include_sessions=False, limit=3, env=env).get("results") or []
    with mem_lock(state_dir, pid):
        ymd = day.replace("-", "")
        used = max((int(m.group(2)) for d in list_decisions(state_dir, pid)
                    if (m := _DECISION_ID_RE.match(str(d["meta"].get("id") or ""))) and m.group(1) == ymd), default=0)
        safe_title = redact(title.strip(), state_dir=state_dir, env=env)  # 代號也是檔名，要從遮過的標題取
        clean_slug = _SLUG_RE.sub("-", redact(slug.strip(), state_dir=state_dir, env=env).lower() or safe_title.lower()).strip("-")[:40] or "decision"
        did = f"D-{ymd}-{used + 1:02d}-{clean_slug}"
        target = status_proj_dir(state_dir, pid) / "decisions" / day[:4] / f"{did}.md"
        meta: dict[str, Any] = {
            "id": did, "title": safe_title, "status": status_val, "decided_by": decided_by.strip().lower(), "domain": proj_domain, "valid_from": day,
            "recorded_at": date.today().isoformat(), "invalid_at": None, "supersedes": sup_list,
            "superseded_by": None, "why": redact(why.strip(), state_dir=state_dir, env=env),
            "revisit_when": redact(revisit_when.strip(), state_dir=state_dir, env=env),
            "source": redact(source.strip(), state_dir=state_dir, env=env) or None, "tags": [redact(t.strip(), state_dir=state_dir, env=env) for t in (tags or []) if t.strip()],
        }
        _atomic_write_text(target, format_decision_file(meta, redact(body, state_dir=state_dir, env=env)))
        superseded_paths: list[str] = []
        if sup_list:
            for d in list_decisions(state_dir, pid):
                if str(d["meta"].get("id")) in sup_list:
                    d["meta"].update({"status": "superseded", "invalid_at": day, "superseded_by": did})
                    _atomic_write_text(d["path"], format_decision_file(d["meta"], d["body"]))
                    superseded_paths.append(str(d["path"]))
    rebuild_index(state_dir, pid, domain=proj_domain, env=env)
    now_res = render_now_managed(state_dir, pid, env=env)
    return {
        "ok": True, "id": did, "status": status_val, "admission_note": adm_reason, "path": str(target),
        "superseded": superseded_paths, "similar_active": [{"id": s["doc_id"], "title": s["title"]} for s in similar],
        "skill_hints": _skill_conflict_warnings([{"meta": meta, "body": body}], repo_root),
        "now_rendered": bool(now_res.get("ok")),
    }


def retract(state_dir: Path, project_id: str, decision_id: str, *, reason: str = "", env: dict[str, str] | None = None) -> dict[str, Any]:
    pid = status_mod.validate_project_id(project_id)
    found = None
    with mem_lock(state_dir, pid):
        for d in list_decisions(state_dir, pid):
            if str(d["meta"].get("id")) == decision_id:
                d["meta"].update({"status": "retracted", "invalid_at": date.today().isoformat()})
                if reason:
                    d["body"] = (d["body"] + f"\n\n撤回理由：{redact(reason, state_dir=state_dir, env=env)}").strip()
                _atomic_write_text(d["path"], format_decision_file(d["meta"], d["body"]))
                found = d
                break
    if found is None:
        return {"ok": False, "error": f"找不到決策 {decision_id}"}
    rebuild_index(state_dir, pid, domain=str(found["meta"].get("domain") or mem_gate.infer_domain(pid, "")), env=env)
    render_now_managed(state_dir, pid, env=env)
    return {"ok": True, "id": decision_id, "status": "retracted"}


def lint_decisions(state_dir: Path, project_id: str) -> list[str]:
    """驗證決策檔一致性：id==檔名、同日 NN 不重複、domain 必填、supersedes 雙向一致、准入合規。"""
    errors: list[str] = []
    by_id: dict[str, dict[str, Any]] = {}
    seen_day_nn: set[tuple[str, str]] = set()
    for d in list_decisions(state_dir, project_id):
        m = d["meta"]
        did = str(m.get("id") or "")
        if did != d["path"].stem:
            errors.append(f"{d['rel']}: id ({did}) 與檔名主幹 ({d['path'].stem}) 不符")
        if (dm := _DECISION_ID_RE.match(did)):
            key = (dm.group(1), dm.group(2))
            if key in seen_day_nn:
                errors.append(f"{d['rel']}: 同日序號重複 {key[0]}-{key[1]}")
            seen_day_nn.add(key)
        for req in ("domain", "why", "revisit_when"):
            if not str(m.get(req) or "").strip():
                errors.append(f"{d['rel']}: 缺少必填欄位 {req}")
        if str(m.get("status") or "").lower() == "superseded" and not m.get("superseded_by"):
            errors.append(f"{d['rel']}: status=superseded 必須填寫 superseded_by")
        adm, reason = check_admission(str(m.get("title") or ""), str(m.get("why") or ""), str(m.get("revisit_when") or ""))
        if adm == "reject":
            errors.append(f"{d['rel']}: 違反准入規則（{reason}）")
        by_id[did] = m
    for did, m in by_id.items():
        for old_id in (m.get("supersedes") or []):
            if old_id not in by_id:
                errors.append(f"{did}: supersedes 指向不存在的 {old_id}")
            elif by_id[old_id].get("superseded_by") != did:
                errors.append(f"{did}: supersedes {old_id} 但舊檔 superseded_by 不一致")
    return errors


def doctor_status(state_dir: Path, project_id: str, *, repo_root: Path | None = ROOT) -> dict[str, Any]:
    pid = status_mod.validate_project_id(project_id)
    decs, dom = list_decisions(state_dir, pid), mem_gate.infer_domain(pid, str(status_proj_dir(state_dir, pid)))
    digest, idx_db = compute_source_digest(state_dir, pid, dom), mem_dir(state_dir, pid) / "index.sqlite"
    idx_present = idx_db.is_file()
    idx_corrupt, idx_stale = _index_integrity_state(idx_db, digest) if idx_present else (False, bool(decs))
    return {
        "ok": not idx_corrupt, "project_id": pid, "lint_errors": len(lint_decisions(state_dir, pid)), "source_digest": digest,
        "decisions_active": sum(1 for d in decs if str(d["meta"].get("status") or "").lower() == "active"),
        "decisions_proposed": sum(1 for d in decs if str(d["meta"].get("status") or "").lower() == "proposed"),
        "hot_bytes": len(read_hot_header_readonly(state_dir, pid, dom, repo_root=repo_root).encode("utf-8")),
        "index_present": idx_present, "index_stale": idx_stale, "index_corrupt": idx_corrupt,
        **({"hint": f"索引已損毀，請執行 {mem_notes.base_command()} rebuild --project {pid}"} if idx_corrupt else {}),
    }


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            s.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    ap = argparse.ArgumentParser(description="OmniKit 跨對話 × 跨模型記憶引擎（omnikit-mem Phase 1）")
    ap.add_argument("--state-dir", type=Path, default=None)
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    req_p, as_json = ("--project", {"required": True}), ("--json", {"action": "store_true"})
    q_opts = (req_p, ("--domain", {"default": ""}), ("--as-of", {"default": None}), ("--known-as-of", {"default": None}),
              ("--cross-project", {"action": "store_true"}), ("--decisions-only", {"action": "store_true"}),
              ("--limit", {"type": int, "default": 10}), as_json)
    spec_cmds: list[tuple[str, str | None, tuple[tuple[str, dict[str, Any]], ...]]] = [
        ("decide", None, (req_p, ("--title", {"required": True}), ("--why", {"required": True}),
                          ("--revisit-when", {"required": True}), ("--body", {"default": ""}), ("--domain", {"default": ""}),
                          ("--decided-by", {"default": "user"}), ("--supersedes", {"action": "append", "default": []}),
                          ("--tag", {"action": "append", "default": []}), ("--source", {"default": ""}),
                          ("--valid-from", {"default": ""}), ("--slug", {"default": ""}), as_json)),
        ("recall", "query", q_opts),
        ("search", "query", q_opts),
        ("retract", "decision_id", (req_p, ("--reason", {"default": ""}), as_json)),
        ("forget", "doc_id", (req_p, ("--reason", {"default": ""}), as_json)),
        ("index-session", "transcript", (req_p, ("--provider", {"default": ""}), ("--session-id", {"default": ""}), as_json)),
        ("hot", None, (req_p, ("--domain", {"default": ""}))),
        *((c, None, (req_p, as_json)) for c in ("render", "rebuild", "lint", "doctor")),
    ]
    for name, pos, opts in spec_cmds:
        p = sub.add_parser(name)
        if pos:
            p.add_argument(pos)
        for flag, kw in opts:
            p.add_argument(flag, **kw)
    args = ap.parse_args(argv)
    if args.selftest:
        with tempfile.TemporaryDirectory(prefix="ok-mem-st-") as tmp:
            st = Path(tmp)
            res = decide(st, "Demo", title="採用中文 bigram 分詞", why="trigram 搜 2 字中文 0 命中", revisit_when="超過 50000 筆", domain="personal")
            assert res["ok"] and recall(st, "Demo", "中文", domain="personal")["results"][0]["doc_id"] == res["id"]
            assert len((hot := read_hot_header_readonly(st, "Demo", "personal")).encode("utf-8")) <= HOT_MAX_BYTES and not _CONTRACT_TIME_RE.search(hot)
        print("mem.py selftest：全部通過")
        return 0
    st = state_root(args.state_dir)
    if args.cmd == "hot":
        print(read_hot_header_readonly(st, args.project, args.domain or mem_gate.infer_domain(args.project, str(status_proj_dir(st, args.project)))))
        return 0
    def _run_recall() -> dict[str, Any]:
        return recall(st, args.project, args.query, domain=args.domain, as_of=args.as_of, known_as_of=args.known_as_of,
                      cross_project=args.cross_project, include_sessions=not args.decisions_only, limit=args.limit)
    dispatch: dict[str, Any] = {
        "decide": lambda: decide(st, args.project, title=args.title, why=args.why, revisit_when=args.revisit_when,
                                 body=args.body, domain=args.domain, decided_by=args.decided_by, supersedes=args.supersedes,
                                 tags=args.tag, source=args.source, valid_from=args.valid_from, slug=args.slug),
        "recall": _run_recall, "search": _run_recall, "rebuild": lambda: rebuild_index(st, args.project),
        "retract": lambda: retract(st, args.project, args.decision_id, reason=args.reason),
        "forget": lambda: forget_doc(st, args.project, args.doc_id, reason=args.reason),
        "render": lambda: (write_hot_cache(st, args.project, mem_gate.infer_domain(args.project, str(status_proj_dir(st, args.project)))),
                           render_now_managed(st, args.project))[1],
        "index-session": lambda: index_session_incremental(st, args.project, args.transcript, provider=args.provider, session_id=args.session_id),
        "lint": lambda: {"ok": not (errs := lint_decisions(st, args.project)), "errors": errs}, "doctor": lambda: doctor_status(st, args.project),
    }
    if args.cmd not in dispatch:
        ap.print_help()
        return 2
    out = dispatch[args.cmd]()
    print(json.dumps(out, ensure_ascii=False, indent=2 if getattr(args, "json", False) else None))
    return 0 if out.get("ok", True) else 1


import mem_notes  # 循環匯入（mem_notes 也用到本檔）放最後

if __name__ == "__main__":
    sys.exit(main())
