# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""/ambitious Step 0 確定性前置查證引擎（本機原件盤點 ＋ OmniKeep 活卡與內化即焚帳本雙源檢索 ＋ 狀態庫報告/決策/規格檢索）。

設計原則：
1. 嚴格唯讀：對 omnikeep.db 一律採用 SQLite URI `?mode=ro` 與 `PRAGMA query_only = ON`，絕不寫入或建鎖。
2. 突破 trigram 盲區：OmniKeep 的 `items_fts` 使用 `tokenize='trigram'`，搜 2 字中文（如「快取」「盲審」「風控」）會 0 命中；
   本腳本自動將 >= 3 字元詞元路由至 FTS5 索引，2 字中文詞元路由至參數化 LIKE 雙軌合併，並置頂 `approve_l2`、`lens:must` 與星標項。
3. 跨專案內化即焚橋接契約（G4）：當 OmniKeep 執行內化清零（DB Zero）後，已消化卡片從 `omnikeep.db` 移除並寫入同目錄
   `internalized_ledger.jsonl`（支援 `INTERNALIZED_LEDGER_PATH` 覆寫，無 DB 僅有 ledger 亦能查）：
   - 命中 `disposition == "internalized"`：標記 `[internalized-><target_project>]` 並附 `ref`；
   - 命中 `disposition == "dismissed"`：標記 `[dismissed]` 並附反證 `ref`，防止重提已被淘汰證偽的工具或方案；
   - `inspect_local_project()` 同步掃描 `<status>/<project>/{decisions,specs,reports}/**/*.md`，確保活池 0 筆時仍 100% 命中已內化精華。
4. 零依賴優雅降級：未安裝 OmniKeep 的電腦直接回報 `db_found: false, ledger_found: false` 並 exit 0，絕不阻斷工作流。

用法：
  uv run scripts/prep.py context "<問題或關鍵詞>" [--project <專案路徑>] [--db <omnikeep.db>] [--ledger <internalized_ledger.jsonl>] [--limit 8] [--json]
  uv run scripts/prep.py --selftest
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

LEDGER_FILENAME = "internalized_ledger.jsonl"
DEFAULT_DB_CANDIDATES = (
    Path.home() / "Desktop" / "OmniKeep" / "omnikeep.db",
    Path.home() / "OmniKeep" / "omnikeep.db",
    Path.home() / ".omnikeep" / "omnikeep.db",
)
SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "dist", "build", "__pycache__",
    ".next", "target", ".pytest_cache", ".tmp-pytest", ".claude",
})
CODE_DOC_EXTS = frozenset({
    ".py", ".rs", ".ts", ".tsx", ".js", ".mjs", ".vue", ".go", ".ps1", ".sh", ".yaml", ".yml", ".json", ".md", ".toml",
})
STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "how", "what", "why",
    "如何", "怎麼", "什麼", "一個", "我們", "目前", "進行", "實作", "設計", "方案", "問題", "功能", "系統",
})


def resolve_omnikeep_db(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit if explicit.is_file() else None
    env_p = os.environ.get("OMNIKEEP_DB", "").strip()
    if env_p:
        p = Path(env_p).expanduser()
        return p if p.is_file() else None
    for cand in DEFAULT_DB_CANDIDATES:
        if cand.is_file():
            return cand
    return None


def resolve_internalized_ledger(
    db_path: Path | None = None,
    explicit_db: Path | None = None,
    explicit_ledger: Path | None = None,
) -> Path | None:
    """解析 OmniKeep 內化即焚帳本路徑：支援顯式參數、INTERNALIZED_LEDGER_PATH、指定 DB 同目錄與預設候選目錄（無 DB 僅有 ledger 亦可用）。"""
    if explicit_ledger is not None:
        return explicit_ledger if explicit_ledger.is_file() else None
    env_l = os.environ.get("INTERNALIZED_LEDGER_PATH", "").strip()
    if env_l:
        lp = Path(env_l).expanduser()
        return lp if lp.is_file() else None
    search_parents: list[Path] = []
    if explicit_db is not None:
        search_parents.append(explicit_db.parent)
    if db_path is not None and db_path.parent not in search_parents:
        search_parents.append(db_path.parent)
    if explicit_db is None:
        env_db = os.environ.get("OMNIKEEP_DB", "").strip()
        if env_db:
            search_parents.append(Path(env_db).expanduser().parent)
        for cand in DEFAULT_DB_CANDIDATES:
            if cand.parent not in search_parents:
                search_parents.append(cand.parent)
    for parent in search_parents:
        cand_l = parent / LEDGER_FILENAME
        if cand_l.is_file():
            return cand_l
    return None


def _resolve_project_name(pdir: Path) -> str:
    """在 git worktree 內開發時透過 --git-common-dir 取回主倉庫名稱（避免 worktree 目錄名導致對不上 status/<專案>）。"""
    git_exe = shutil.which("git")
    if git_exe and (pdir / ".git").exists():
        kw: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 4,
            "stdin": subprocess.DEVNULL,
            "env": {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
        }
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run([git_exe, "-C", str(pdir), "rev-parse", "--path-format=absolute", "--git-common-dir"], check=False, **kw)
            if proc.returncode == 0 and proc.stdout.strip():
                common = Path(proc.stdout.strip())
                if common.name == ".git" and common.parent.name:
                    return common.parent.name
        except (OSError, subprocess.SubprocessError):
            pass
    return pdir.name


def extract_query_terms(query: str) -> list[str]:
    """從自然語言題目切出檢索詞元（保留英文/代號與中文詞組，過濾常見停用詞）。"""
    raw = str(query or "").strip()
    if not raw:
        return []
    terms: list[str] = []
    for m in re.finditer(r"[A-Za-z0-9_./-]{2,}", raw):
        w = m.group(0).strip("._/-")
        if len(w) >= 2 and w.lower() not in STOPWORDS:
            terms.append(w)
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", raw):
        if seg in STOPWORDS:
            continue
        if len(seg) <= 6:
            terms.append(seg)
        else:
            sub_parts = [s for s in re.split(r"[與和及的之在對把將並或]", seg) if len(s) >= 2 and s not in STOPWORDS]
            for sp in sub_parts:
                terms.append(sp[:6])
    seen: set[str] = set()
    out: list[str] = []
    for t in terms:
        k = t.lower()
        if k not in seen:
            seen.add(k)
            out.append(t)
    return out[:10]


def _fts_escape(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _norm_url(raw: str) -> str:
    """依 RFC 3986 正規化 URL：僅將 scheme 與 host 轉小寫，保留 path/query/fragment 大小寫並去除尾斜線。"""
    from urllib.parse import urlsplit, urlunsplit

    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        parts = urlsplit(s)
    except ValueError:
        return s.rstrip("/")
    if not parts.scheme or not parts.netloc:
        return s.rstrip("/")
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not host:
        return s.rstrip("/")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        host_port = f"{host}:{port}"
    else:
        host_port = host
    userinfo = ""
    if parts.username is not None:
        userinfo = parts.username + (f":{parts.password}" if parts.password is not None else "") + "@"
    netloc = f"{userinfo}{host_port}"
    path = parts.path.rstrip("/") if parts.path and parts.path != "/" else ("" if parts.path == "/" else parts.path)
    return urlunsplit((scheme, netloc, path, parts.query, parts.fragment))


def _load_ledger_entries(ledger_path: Path | None) -> tuple[dict[str, dict[str, Any]], dict[str, str], int]:
    """讀取 internalized_ledger.jsonl，依出現順序以最新處置覆蓋同 item_id / canonical_url 紀錄。
    回傳 (by_key, url_to_key, bad_lines)。"""
    if ledger_path is None or not ledger_path.is_file():
        return {}, {}, 0
    by_key: dict[str, dict[str, Any]] = {}
    url_to_key: dict[str, str] = {}
    bad = 0
    try:
        lines = ledger_path.read_text("utf-8", errors="replace").splitlines()
    except OSError:
        return {}, {}, 0
    for idx, raw in enumerate(lines):
        s = raw.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except ValueError:
            bad += 1
            continue
        if not isinstance(row, dict):
            bad += 1
            continue
        disp = str(row.get("disposition") or "").strip().lower()
        if disp not in ("internalized", "dismissed"):
            continue
        iid = str(row.get("item_id") or row.get("id") or "").strip()
        curl = str(row.get("canonical_url") or row.get("repo_canonical_url") or row.get("url") or "").strip()
        key = iid or _norm_url(curl) or f"ledger_{idx}"
        row_urls = [
            _norm_url(str(row.get(u_field) or ""))
            for u_field in ("url", "canonical_url", "repo_canonical_url")
            if str(row.get(u_field) or "").strip()
        ]
        row_urls = [u for u in row_urls if u]
        stale_keys = {url_to_key[u_val] for u_val in row_urls if u_val in url_to_key and url_to_key[u_val] != key}
        for sk in stale_keys:
            by_key.pop(sk, None)
            for uk, uv in list(url_to_key.items()):
                if uv == sk:
                    del url_to_key[uk]
        by_key[key] = row
        for u_val in row_urls:
            url_to_key[u_val] = key
    return by_key, url_to_key, bad


def _score_ledger_entries(
    by_key: dict[str, dict[str, Any]],
    terms: list[str],
    *,
    current_project: str = "",
) -> list[tuple[float, dict[str, Any]]]:
    if not by_key or not terms:
        return []
    low_terms = [t.lower() for t in terms]
    cur_proj_low = current_project.strip().lower()
    scored: list[tuple[float, dict[str, Any]]] = []
    for key, row in by_key.items():
        disp = str(row.get("disposition") or "").strip().lower()
        title_str = str(row.get("title_l1") or row.get("title") or "（無標題）").strip()
        summary_raw = str(row.get("summary_l1") or row.get("summary") or "").strip()
        target_proj = str(row.get("target_project") or "").strip()
        ref_str = str(row.get("ref") or row.get("spec_or_commit_ref") or row.get("evidence") or "").strip()
        note_str = str(row.get("note") or "").strip()
        url_str = str(row.get("url") or row.get("source_url") or row.get("canonical_url") or row.get("repo_canonical_url") or "").strip()
        haystack = " ".join((
            title_str, summary_raw, url_str,
            str(row.get("canonical_url") or ""),
            str(row.get("repo_canonical_url") or ""),
            target_proj, ref_str, note_str,
        )).lower()
        hit_cnt = sum(1 for t in low_terms if t in haystack)
        if hit_cnt <= 0:
            continue
        title_low = title_str.lower()
        title_hits = sum(1 for t in low_terms if t in title_low)
        badges: list[str] = []
        if disp == "internalized":
            badge = f"internalized->{target_proj}" if target_proj else "internalized"
            badges.append(badge)
            score = hit_cnt * 14.0 + title_hits * 35.0 + 38.0
            if cur_proj_low and target_proj.lower() == cur_proj_low:
                score += 25.0
        else:
            badges.append("dismissed")
            score = hit_cnt * 12.0 + title_hits * 30.0 + 20.0

        summary = " ".join(summary_raw.split())
        if len(summary) > 160:
            summary = summary[:159] + "…"
        iid = str(row.get("item_id") or row.get("id") or key).strip()
        scored.append((
            score,
            {
                "id": iid,
                "title": title_str,
                "url": url_str,
                "badges": badges,
                "disposition": disp,
                "target_project": target_proj,
                "ref": ref_str,
                "note": note_str,
                "purged": bool(row.get("purged", True)),
                "source": "ledger",
                "matched_terms": hit_cnt,
                "summary": summary,
                "updated_at": str(row.get("ts") or ""),
            },
        ))
    return scored


def search_omnikeep(
    db_path: Path | None,
    query: str,
    *,
    ledger_path: Path | None = None,
    explicit_db: Path | None = None,
    current_project: str = "",
    limit: int = 8,
    include_archived: bool = False,
) -> dict[str, Any]:
    terms = extract_query_terms(query)
    resolved_ledger = resolve_internalized_ledger(db_path, explicit_db=explicit_db if explicit_db is not None else db_path, explicit_ledger=ledger_path)
    db_ok = db_path is not None and db_path.is_file()
    ledger_ok = resolved_ledger is not None and resolved_ledger.is_file()

    base_out: dict[str, Any] = {
        "db_found": db_ok,
        "db_path": str(db_path) if db_ok else None,
        "ledger_found": ledger_ok,
        "ledger_path": str(resolved_ledger) if ledger_ok else None,
        "terms": terms,
        "hits": [],
    }
    if (not db_ok and not ledger_ok) or not terms:
        return base_out

    ledger_by_key, ledger_url_map, ledger_bad = _load_ledger_entries(resolved_ledger)
    if ledger_bad:
        base_out["ledger_bad_lines"] = ledger_bad
    ledger_scored = _score_ledger_entries(ledger_by_key, terms, current_project=current_project)

    db_scored: list[tuple[float, dict[str, Any]]] = []
    db_error: str | None = None
    db_note: str | None = None

    if db_ok and db_path is not None:
        fts_terms = [t for t in terms if len(t) >= 3]
        short_terms = [t for t in terms if len(t) < 3]
        uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(uri, uri=True, timeout=2.0)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only = ON")
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
            if "items" not in tables:
                db_note = "缺少 items 資料表"
            else:
                cols = {r[1] for r in con.execute("PRAGMA table_info(items)")}
                has_fts = "items_fts" in tables
                cand_ids: dict[str, int] = {}

                if has_fts and fts_terms:
                    for t in fts_terms:
                        try:
                            rows = con.execute(
                                "SELECT id FROM items_fts WHERE items_fts MATCH ? LIMIT 60",
                                (_fts_escape(t),),
                            ).fetchall()
                            for r in rows:
                                iid = str(r[0] or "")
                                if iid:
                                    cand_ids[iid] = cand_ids.get(iid, 0) + 1
                        except sqlite3.Error:
                            short_terms.append(t)
                else:
                    short_terms = list(terms)

                like_cols = [c for c in ("title_l1", "summary_l1", "tech_tags", "deep_analysis", "user_note") if c in cols]
                if short_terms and like_cols:
                    for t in short_terms:
                        pat = f"%{t}%"
                        where_or = " OR ".join(f"COALESCE({c}, '') LIKE ?" for c in like_cols)
                        sql = f"SELECT id FROM items WHERE ({where_or}) LIMIT 60"
                        for r in con.execute(sql, tuple(pat for _ in like_cols)):
                            iid = str(r[0] or "")
                            if iid:
                                cand_ids[iid] = cand_ids.get(iid, 0) + 1

                if cand_ids:
                    sel_cols = [
                        c for c in (
                            "id", "title_l1", "url", "summary_l1", "tech_tags", "is_starred",
                            "origin", "source_type", "intent", "eval_track", "user_note",
                            "merged_into_id", "archived_at", "updated_at", "created_at",
                        ) if c in cols
                    ]
                    id_list = list(cand_ids.keys())[:200]
                    placeholders = ",".join("?" for _ in id_list)
                    fetched = con.execute(f"SELECT {', '.join(sel_cols)} FROM items WHERE id IN ({placeholders})", id_list).fetchall()

                    for row in fetched:
                        d = dict(row)
                        if str(d.get("source_type") or "") == "insight":
                            continue
                        if str(d.get("merged_into_id") or "").strip():
                            continue
                        iid = str(d.get("id") or "").strip()
                        raw_url = str(d.get("url") or "").strip()
                        # 若該卡已在內化帳本有明確處置，交由帳本項目呈現（避免 purge=False 時雙重列印或漏標處置）
                        if iid in ledger_by_key or (raw_url and _norm_url(raw_url) in ledger_url_map):
                            continue
                        if not include_archived and str(d.get("archived_at") or "").strip():
                            continue

                        hit_cnt = cand_ids.get(iid, 1)
                        title_str = str(d.get("title_l1") or "（無標題）").strip()
                        title_low = title_str.lower()
                        title_hits = sum(1 for t in terms if t.lower() in title_low)
                        intent_str = f"{d.get('intent') or ''} {d.get('user_note') or ''}"
                        eval_tr = str(d.get("eval_track") or "")
                        starred = bool(d.get("is_starred"))
                        origin = str(d.get("origin") or "")

                        score = hit_cnt * 12.0 + title_hits * 35.0
                        badges: list[str] = []
                        if eval_tr == "approve_l2":
                            score += 45.0
                            badges.append("approve_l2")
                        if "lens:must" in intent_str or "必深挖" in intent_str:
                            score += 40.0
                            badges.append("lens:must")
                        if starred:
                            score += 20.0
                            badges.append("⭐️")
                        if origin == "manual":
                            score += 15.0
                            badges.append("manual")

                        summary = " ".join(str(d.get("summary_l1") or "").split())
                        if len(summary) > 160:
                            summary = summary[:159] + "…"

                        db_scored.append((
                            score,
                            {
                                "id": iid,
                                "title": title_str,
                                "url": raw_url,
                                "badges": badges,
                                "disposition": "active",
                                "source": "db",
                                "matched_terms": hit_cnt,
                                "summary": summary,
                                "updated_at": str(d.get("updated_at") or d.get("created_at") or ""),
                            },
                        ))
        except sqlite3.Error as exc:
            db_error = str(exc)
        finally:
            if con is not None:
                con.close()

    combined = db_scored + ledger_scored
    combined.sort(key=lambda x: (x[0], x[1].get("updated_at") or ""), reverse=True)
    base_out["hits"] = [item for _, item in combined[: max(1, limit)]]
    if db_note:
        base_out["note"] = db_note
    if db_error:
        base_out["error"] = db_error
    return base_out


def _extract_markdown_section(text: str, heading_kw: str, max_items: int = 8) -> list[str]:
    in_sec = False
    out: list[str] = []
    for raw in text.splitlines():
        s = raw.strip()
        if s.startswith("## "):
            in_sec = heading_kw in s
            continue
        if in_sec and s.startswith(("- ", "* ", "1.", "2.", "3.")):
            cleaned = re.sub(r"^[-*]\s+|\d+\.\s+", "", s)
            if not cleaned.startswith("~~"):
                out.append(cleaned[:200])
                if len(out) >= max_items:
                    break
    return out


def _find_status_project_dir(state: Path, proj_name: str) -> Path | None:
    low_target = proj_name.lower()
    for sub in ("status", "local-status"):
        root = state / sub
        if not root.is_dir():
            continue
        exact = root / proj_name
        if exact.is_dir():
            return exact
        for child in sorted(root.iterdir()):
            if child.is_dir() and child.name.lower() == low_target:
                return child
    return None


def _scan_internalized_status_docs(status_proj_dir: Path | None, lower_terms: list[str], limit: int = 10) -> list[dict[str, Any]]:
    """掃描 <status>/<project>/{decisions,specs,reports} 下的已內化規格、決策與深度報告。"""
    if status_proj_dir is None or not status_proj_dir.is_dir():
        return []
    scored: list[tuple[int, str, dict[str, Any]]] = []
    kind_boost = {"specs": 3, "decisions": 2, "reports": 1}
    for kind in ("specs", "decisions", "reports"):
        kdir = status_proj_dir / kind
        if not kdir.is_dir():
            continue
        for md in sorted(kdir.rglob("*.md")):
            if not md.is_file() or md.name.endswith(".md.done"):
                continue
            try:
                head_txt = md.read_text("utf-8", errors="replace")[:4096]
            except OSError:
                continue
            first_h1 = next((ln.lstrip("#").strip() for ln in head_txt.splitlines()[:12] if ln.lstrip().startswith("#")), md.stem)
            rel_s = md.relative_to(status_proj_dir).as_posix()
            low_name = rel_s.lower()
            low_h1 = first_h1.lower()
            low_body = head_txt.lower()
            if lower_terms:
                hit_score = 0
                matched_n = 0
                for t in lower_terms:
                    in_n = t in low_name
                    in_h = t in low_h1
                    in_b = t in low_body
                    if in_n or in_h or in_b:
                        matched_n += 1
                        hit_score += (4 if in_n else 0) + (3 if in_h else 0) + (1 if in_b else 0)
                if matched_n == 0:
                    continue
                hit_score += kind_boost.get(kind, 0)
            else:
                if kind not in ("specs", "decisions"):
                    continue
                matched_n = 0
                hit_score = kind_boost.get(kind, 0)
            scored.append((
                hit_score,
                md.name,
                {
                    "kind": kind,
                    "title": first_h1[:120],
                    "path": str(md.resolve()),
                    "rel_path": rel_s,
                    "matched_terms": matched_n,
                },
            ))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [item for _, _, item in scored[:limit]]


def inspect_local_project(
    project_dir: Path,
    terms: list[str],
    *,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    pdir = project_dir.resolve()
    state = state_dir if state_dir is not None else Path(os.environ.get("OMNIKIT_STATE_DIR") or (Path.home() / ".omnikit"))
    proj_name = _resolve_project_name(pdir)

    ag_file = pdir / "AGENTS.md"
    cl_file = pdir / "CLAUDE.md"
    sproj_dir = _find_status_project_dir(state, proj_name)
    now_file = (sproj_dir / "NOW.md") if (sproj_dir is not None and (sproj_dir / "NOW.md").is_file()) else None
    not_doing: list[str] = []
    conclusions: list[str] = []
    if now_file is not None:
        try:
            ntxt = now_file.read_text("utf-8", errors="replace")
            not_doing = _extract_markdown_section(ntxt, "定了不做", max_items=8)
            conclusions = _extract_markdown_section(ntxt, "目前結論", max_items=4)
        except OSError:
            pass

    lower_terms = [t.lower() for t in terms if len(t) >= 2]
    internalized_docs = _scan_internalized_status_docs(sproj_dir, lower_terms, limit=10)

    matched_files: list[tuple[int, str]] = []
    test_file_count = 0
    scanned = 0
    if pdir.is_dir():
        for root_s, dirs, files in os.walk(pdir):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for fn in files:
                scanned += 1
                if scanned > 4000:
                    break
                fp = Path(root_s) / fn
                rel = fp.relative_to(pdir).as_posix()
                low_fn = fn.lower()
                if low_fn.startswith("test_") or low_fn.endswith(("_test.py", ".test.ts", ".test.js", ".spec.ts", ".spec.js")):
                    test_file_count += 1
                if fp.suffix.lower() not in CODE_DOC_EXTS:
                    continue
                low_rel = rel.lower()
                hit_score = sum(3 if t in low_fn else (1 if t in low_rel else 0) for t in lower_terms)
                if hit_score > 0:
                    matched_files.append((hit_score, rel))
            if scanned > 4000:
                break

    matched_files.sort(key=lambda x: (-x[0], len(x[1]), x[1]))
    return {
        "project": proj_name,
        "project_path": str(pdir),
        "agents_md": str(ag_file) if ag_file.is_file() else None,
        "claude_md_bridge": (cl_file.read_text("utf-8", errors="replace").strip() == "@AGENTS.md") if cl_file.is_file() else False,
        "now_md": str(now_file) if now_file else None,
        "not_doing_redlines": not_doing,
        "recent_conclusions": conclusions,
        "internalized_docs": internalized_docs,
        "test_files_count": test_file_count,
        "primary_source_candidates": [rel for _, rel in matched_files[:10]],
    }


def render_text(report: dict[str, Any]) -> str:
    loc = report["local"]
    okp = report["omnikeep"]
    lines = [
        f"# /ambitious Step 0 前置查證摘要（專案：{loc['project']}）",
        f"- 專案路徑：{loc['project_path']}",
        f"- 專案規則：{'AGENTS.md 已就緒' if loc['agents_md'] else '無 AGENTS.md'}"
        + ("（CLAUDE.md -> @AGENTS.md 已橋接）" if loc["claude_md_bridge"] else ""),
        f"- 既有測試檔數量：{loc['test_files_count']} 個（考卷保護區，嚴禁刪減既有斷言）",
    ]
    if loc["primary_source_candidates"]:
        lines.append("- 待直讀本機一手原件候選：" + "、".join(f"`{p}`" for p in loc["primary_source_candidates"]))
    if loc.get("internalized_docs"):
        lines.append("\n## 狀態庫已內化規格／決策／報告（Step 0 優先直讀）")
        for doc in loc["internalized_docs"]:
            lines.append(f"- `[{doc['kind']}]` {doc['title']} — `{doc['path']}`")
    if loc["not_doing_redlines"]:
        lines.append("\n## 狀態板「定了不做」紅線（未滿足改判條件前禁止重提）")
        for item in loc["not_doing_redlines"]:
            lines.append(f"- {item}")
    lines.append("\n## OmniKeep 私藏與內化即焚帳本雙源檢索結果")
    if not okp["db_found"] and not okp.get("ledger_found"):
        lines.append("- 本機未偵測到 omnikeep.db 與 internalized_ledger.jsonl（直接以本機原件與狀態庫文件進行）。")
    elif not okp["hits"]:
        srcs = [p for p in (okp.get("db_path"), okp.get("ledger_path")) if p]
        lines.append(f"- 已查 {' ＋ '.join(srcs)}（詞元：{'、'.join(okp['terms']) or '無'}）：0 筆命中。")
    else:
        srcs = [p for p in (okp.get("db_path"), okp.get("ledger_path")) if p]
        lines.append(f"- 已查 {' ＋ '.join(srcs)}（詞元：{'、'.join(okp['terms'])}），命中前 {len(okp['hits'])} 筆：")
        for h in okp["hits"]:
            b_str = f" [{'/'.join(h['badges'])}]" if h["badges"] else ""
            ref_s = ""
            if h.get("disposition") == "internalized" and h.get("ref"):
                ref_s = f"（→ 內化參照：`{h['ref']}`）"
            elif h.get("disposition") == "dismissed":
                why_d = h.get("ref") or h.get("note") or "已驗證淘汰"
                ref_s = f"（⚠️ 已淘汰反證，無新證據禁重提：`{why_d}`）"
            lines.append(f"  - `[{h['id']}]`{b_str} {h['title']} — {h['summary']}{ref_s}")
    return "\n".join(lines)


def selftest() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    fails: list[str] = []

    def check(label: str, cond: bool) -> None:
        print(f"{'通過' if cond else '失敗'}：{label}")
        if not cond:
            fails.append(label)

    with tempfile.TemporaryDirectory(prefix="ok-amb-") as tmp:
        root = Path(tmp)
        db = root / "omnikeep.db"
        con = sqlite3.connect(str(db))
        con.executescript(
            """
            CREATE TABLE items (
                id TEXT PRIMARY KEY,
                title_l1 TEXT,
                url TEXT,
                summary_l1 TEXT,
                tech_tags TEXT,
                deep_analysis TEXT,
                content_raw TEXT,
                is_starred INTEGER DEFAULT 0,
                origin TEXT DEFAULT 'manual',
                source_type TEXT DEFAULT 'web',
                intent TEXT DEFAULT '',
                eval_track TEXT DEFAULT '',
                user_note TEXT DEFAULT '',
                merged_into_id TEXT DEFAULT '',
                archived_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT '2026-12-01'
            );
            CREATE VIRTUAL TABLE items_fts USING fts5(
                id UNINDEXED, title_l1, summary_l1, tech_tags, deep_analysis, content_raw,
                tokenize='trigram'
            );
            """
        )
        sample_rows = [
            ("id_qmd", "tobi/qmd 混合檢索", "https://github.com/tobi/qmd", "樹狀目錄脈絡頭與本機搜尋", "rag", "支援快取與重排序", "", 1, "manual", "github", "lens:tool", "approve_l2"),
            ("id_cjk2", "Prompt 快取命中率防護", "https://example.com/cache", "嚴禁動態秒級時間戳破壞快取", "prompt", "保護 95% 命中率", "", 0, "manual", "article", "lens:must", ""),
            ("id_ins", "AI 自動回寫洞察", "https://example.com/ins", "快取與混合檢索二手整理", "", "", "", 0, "agent", "insight", "", ""),
            ("id_arch", "舊封存筆記", "https://example.com/old", "混合檢索舊文", "", "", "", 0, "manual", "article", "", ""),
        ]
        for r in sample_rows:
            archived = "2026-11-01" if r[0] == "id_arch" else ""
            con.execute(
                "INSERT INTO items (id,title_l1,url,summary_l1,tech_tags,deep_analysis,content_raw,is_starred,origin,source_type,intent,eval_track,archived_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*r, archived),
            )
            con.execute(
                "INSERT INTO items_fts (id,title_l1,summary_l1,tech_tags,deep_analysis,content_raw) VALUES (?,?,?,?,?,?)",
                (r[0], r[1], r[3], r[4], r[5], r[6]),
            )
        con.commit()
        con.close()

        # 1. >= 3 字元 FTS5 命中＋approve_l2 置頂＋排除 insight 與封存
        res_fts = search_omnikeep(db, "混合檢索 architecture")
        ids_fts = [h["id"] for h in res_fts["hits"]]
        check("FTS5 >=3 字元檢索命中 qmd、置頂 approve_l2 並排除 insight 與封存項",
              ids_fts == ["id_qmd"] and "approve_l2" in res_fts["hits"][0]["badges"])

        # 2. 2 字中文詞突破 SQLite trigram 0 命中限制
        res_2c = search_omnikeep(db, "快取")
        ids_2c = [h["id"] for h in res_2c["hits"]]
        check("2 字中文詞自動走參數化 LIKE 雙軌命中且 lens:must 排第一",
              ids_2c[:2] == ["id_cjk2", "id_qmd"])

        # 3. 缺少 omnikeep.db 與 ledger 時優雅降級不報錯
        empty_dir = root / "empty_okp"
        empty_dir.mkdir()
        res_none = search_omnikeep(empty_dir / "nonexistent.db", "快取", explicit_db=empty_dir / "nonexistent.db")
        check("無 omnikeep.db 且無 ledger 時優雅回傳 db_found=False, ledger_found=False",
              res_none["db_found"] is False and res_none["ledger_found"] is False and res_none["hits"] == [])

        # 4. G4 跨專案內化即焚契約：omnikeep.db 清零（0 筆活卡）甚至移除 DB 檔後，仍能從 internalized_ledger.jsonl 命中 internalized 與 dismissed
        con_zero = sqlite3.connect(str(db))
        con_zero.execute("DELETE FROM items")
        con_zero.execute("DELETE FROM items_fts")
        con_zero.commit()
        con_zero.close()
        ledger = root / LEDGER_FILENAME
        ledger_rows = [
            {
                "ts": "2026-12-02T01:10:00+08:00",
                "disposition": "internalized",
                "item_id": "0efce2240fe3",
                "url": "https://github.com/aicodeking/leanrea",
                "canonical_url": "https://github.com/aicodeking/leanrea",
                "repo_canonical_url": "https://github.com/aicodeking/leanrea",
                "title_l1": "leanrea 按需逆向工程技能",
                "summary_l1": "8KB 單檔取代常駐 8000 token 的 rea Eager MCP",
                "target_project": "OmniKit",
                "ref": "OmniKit/reports/2026-12-02-OmniKeep全庫深挖與十器官終極藍圖.md",
                "purged": True,
            },
            {
                "ts": "2026-12-02T01:12:00+08:00",
                "disposition": "dismissed",
                "item_id": "bad_mem_01",
                "url": "https://github.com/example/claude-mem",
                "canonical_url": "https://github.com/example/claude-mem",
                "repo_canonical_url": "https://github.com/example/claude-mem",
                "title_l1": "claude-mem 常駐自動記憶外掛",
                "summary_l1": "逆向工程與常駐記憶背景 worker 污染上下文",
                "target_project": "OmniKit",
                "ref": "OmniKit/reports/2026-11-27-claude-mem-替代品-飽和調研.md",
                "purged": True,
                "note": "背景 bun worker 殘留且跨專案洩漏，已下架淘汰",
            },
        ]
        ledger.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in ledger_rows) + "\n", encoding="utf-8")
        res_zero = search_omnikeep(db, "逆向工程 leanrea", current_project="OmniKit")
        by_hid = {h["id"]: h for h in res_zero["hits"]}
        check("DB Zero（0 筆活卡）時仍從同目錄 internalized_ledger.jsonl 命中 internalized 與 dismissed 並附 ref",
              res_zero["db_found"] is True
              and res_zero["ledger_found"] is True
              and "0efce2240fe3" in by_hid
              and "internalized->OmniKit" in by_hid["0efce2240fe3"]["badges"]
              and by_hid["0efce2240fe3"]["ref"].endswith("十器官終極藍圖.md")
              and "bad_mem_01" in by_hid
              and "dismissed" in by_hid["bad_mem_01"]["badges"])

        # 4b. 物理刪除 omnikeep.db、僅存 internalized_ledger.jsonl 時亦能命中
        db.unlink()
        res_ledger_only = search_omnikeep(None, "逆向工程", explicit_db=db, current_project="OmniKit")
        check("無 omnikeep.db 僅存 internalized_ledger.jsonl 時亦能命中並渲染內化參照與淘汰反證",
              res_ledger_only["db_found"] is False
              and res_ledger_only["ledger_found"] is True
              and len(res_ledger_only["hits"]) == 2
              and "內化參照" in render_text({"local": {"project": "OmniKit", "project_path": str(root), "agents_md": None, "claude_md_bridge": False, "test_files_count": 0, "primary_source_candidates": [], "internalized_docs": [], "not_doing_redlines": []}, "omnikeep": res_ledger_only})
              and "已淘汰反證" in render_text({"local": {"project": "OmniKit", "project_path": str(root), "agents_md": None, "claude_md_bridge": False, "test_files_count": 0, "primary_source_candidates": [], "internalized_docs": [], "not_doing_redlines": []}, "omnikeep": res_ledger_only}))

        # 5. 本機專案、NOW.md 紅線與 status/<project>/{decisions,specs,reports}/*.md 同步檢索
        proj = root / "DemoProj"
        (proj / "src").mkdir(parents=True)
        (proj / "tests").mkdir(parents=True)
        (proj / "AGENTS.md").write_text("# Guardrails\n", encoding="utf-8")
        (proj / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
        (proj / "src" / "cache_engine.py").write_text("pass\n", encoding="utf-8")
        (proj / "tests" / "test_cache.py").write_text("def test_x(): assert 1 == 1\n", encoding="utf-8")
        st = root / "state"
        s_demo = st / "status" / "DemoProj"
        for sub_d in ("decisions", "specs", "reports"):
            (s_demo / sub_d).mkdir(parents=True)
        (s_demo / "NOW.md").write_text(
            "# DemoProj\n\n## 目前結論\n- 採用單一計算源\n\n## 定了不做\n- 2026-12-01｜禁用付費爬蟲｜使用者原話不考慮\n- ~~2026-11-29｜舊規則已改判~~\n",
            encoding="utf-8",
        )
        (s_demo / "specs" / "S-2026-12-02-cache-lock.md").write_text("# S-2026-12-02：Prompt 快取鎖定契約\n零動態秒級時間戳。\n", encoding="utf-8")
        (s_demo / "decisions" / "D-001-cache.md").write_text("# D-001：快取分層決策\nwhy: 保護 95% 命中率\n", encoding="utf-8")
        (s_demo / "reports" / "2026-12-02-cache-bench.md").write_text("# 快取基準實測報告\n延遲下降 80%。\n", encoding="utf-8")
        (s_demo / "reports" / "2026-12-02-cache-bench.md.done").write_text("done\n", encoding="utf-8")

        loc = inspect_local_project(proj, ["cache", "快取"], state_dir=st)
        doc_kinds = {d["kind"] for d in loc["internalized_docs"]}
        check("本機專案盤點正確識別 AGENTS.md 橋接、測試考卷數、定了不做紅線及 status/{specs,decisions,reports} 已內化文件（排除 .done）",
              loc["claude_md_bridge"] is True
              and loc["test_files_count"] == 1
              and "src/cache_engine.py" in loc["primary_source_candidates"]
              and len(loc["not_doing_redlines"]) == 1
              and "禁用付費爬蟲" in loc["not_doing_redlines"][0]
              and doc_kinds == {"specs", "decisions", "reports"}
              and len(loc["internalized_docs"]) == 3)

    print(f"\n{'prep.py selftest：全部通過' if not fails else f'prep.py selftest：{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="/ambitious Step 0 前置查證引擎")
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p_ctx = sub.add_parser("context", help="盤點本機專案原件與雙源檢索 omnikeep.db ＋ internalized_ledger.jsonl ＋ 狀態庫文件")
    p_ctx.add_argument("query", help="問題描述或核心關鍵詞")
    p_ctx.add_argument("--project", type=Path, default=Path.cwd(), help="目標專案路徑（預設目前目錄）")
    p_ctx.add_argument("--db", type=Path, default=None, help="指定 omnikeep.db 路徑")
    p_ctx.add_argument("--ledger", type=Path, default=None, help="指定 internalized_ledger.jsonl 路徑")
    p_ctx.add_argument("--limit", type=int, default=8)
    p_ctx.add_argument("--include-archived", action="store_true")
    p_ctx.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.cmd == "context":
        proj_name = _resolve_project_name(args.project.resolve())
        db_p = resolve_omnikeep_db(args.db)
        ok_res = search_omnikeep(
            db_p,
            args.query,
            ledger_path=args.ledger,
            explicit_db=args.db,
            current_project=proj_name,
            limit=args.limit,
            include_archived=args.include_archived,
        )
        terms = ok_res["terms"] or extract_query_terms(args.query)
        loc_res = inspect_local_project(args.project, terms)
        report = {"local": loc_res, "omnikeep": ok_res}
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render_text(report))
        return 0

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
