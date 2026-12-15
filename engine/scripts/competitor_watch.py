# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""範圍 C（外部競品與收錄交叉檢視）確定性前置漏斗腳本。

三種觸發模式共用同一套純唯讀前置引擎（所有 OmniKit＋OmniKeep 用戶開箱可用）：
1. 增量巡檢（推薦，每週定時或手動一句話觸發）：
   uv run engine/scripts/competitor_watch.py scan --since-last [--mark-seen]
2. 固定天數全盤檢視：
   uv run engine/scripts/competitor_watch.py scan --days 7
3. 丟特定專案即時對決：
   uv run engine/scripts/competitor_watch.py target <github-url-or-owner/repo> [--project OmniKit]
4. 離線自測：
   uv run engine/scripts/competitor_watch.py --selftest

安全、通用與反雜訊原則：
- 對 OmniKeep 資料庫採 SQLite URI `?mode=ro` 與 `PRAGMA query_only = ON`，絕不寫入。
- 查詢同時比對 created_at 與 updated_at，避免 OmniKeep 把新貼文歸併進既有卡片時漏掃。
- 預設只掃手動收錄（`origin='manual'`）並排除 agent 寫回的 `source_type='insight'`，防自我迎合迴圈。
- 共用層絕不寫死個人專案名：自動掃描 `~/.omnikit/status/*/NOW.md`（與 `~/.omnikit/local-status/*/NOW.md`）
  並依內容自動推導領域關鍵詞；進階個人設定放在 repo 外的 `~/.omnikit/watch.yaml`。
- 輸出採兩層結構：Layer A（各專案關聯全景分組表）＋ Layer B（最多 N 項深挖標的，預設 3 項，附五選一強制處置）。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OMNIKEEP_DB_CANDIDATES = (
    Path.home() / "Desktop" / "OmniKeep" / "omnikeep.db",
    Path.home() / "OmniKeep" / "omnikeep.db",
    Path.home() / ".omnikeep" / "omnikeep.db",
)
DEFAULT_STATE_DIR = Path(os.environ.get("OMNIKIT_STATE_DIR") or (Path.home() / ".omnikit"))
DEFAULT_STATUS_DIR = DEFAULT_STATE_DIR / "status"
DEFAULT_LOCAL_STATUS_DIR = DEFAULT_STATE_DIR / "local-status"
DEFAULT_WATCH_CONFIG = DEFAULT_STATE_DIR / "watch.yaml"
DEFAULT_CURSOR_PATH = DEFAULT_STATE_DIR / "state" / "watch_cursor.json"
DEFAULT_SCAN_BATCH_SIZE = 300

# 左邊界排除子網域（docs.github.com / gist.github.com / api.github.com）；
# 右邊界以 lookahead 容許中文全形標點、半形逗號、反引號、方括號與句尾。
GITHUB_REPO_RE = re.compile(
    r"(?<![\w.-])(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?=[^A-Za-z0-9_.-]|$)",
    re.IGNORECASE,
)
BARE_REPO_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
NON_REPO_OWNERS = frozenset({
    "topics", "search", "orgs", "settings", "explore", "trending", "marketplace",
    "sponsors", "features", "pricing", "about", "login", "signup", "blog",
    "collections", "events", "issues", "pulls", "notifications", "new",
    "enterprise", "customer-stories", "readme", "security", "solutions",
    "user-attachments", "apps", "advisories", "users", "codespaces", "copilot",
    "site", "contact",
})

# 快車道僅認明確競品／必深挖標記，避免 Telegram 順手備註（「下次去」「看一下」）繞過雜訊過濾。
FAST_TRACK_MARKERS = ("#競品", "#watch", "重造輪子", "#必深挖", "[必深挖]", "lens:must")
INTENT_LENS_LABELS: dict[str, str] = {
    "method": "看方法",
    "tool": "評工具",
    "ui": "借介面",
    "must": "必深挖",
}
INTENT_LENS_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("must", ("lens:must", "[必深挖]", "#必深挖")),
    ("method", ("lens:method", "[看方法]", "#看方法")),
    ("tool", ("lens:tool", "[評工具]", "#評工具")),
    ("ui", ("lens:ui", "[借介面]", "#借介面")),
)
URL_RE = re.compile(r"https?://[^\s<>\"'`)\]}，。、；！？]+", re.IGNORECASE)
FOLLOWUP_SKIP_DOMAINS = frozenset({
    "instagram.com", "www.instagram.com", "facebook.com", "www.facebook.com",
    "fb.watch", "threads.net", "www.threads.net", "threads.com", "www.threads.com",
    "x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com",
    "pbs.twimg.com", "video.twimg.com", "t.co",
    "youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com", "i.ytimg.com",
})
FOLLOWUP_MEDIA_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mov", ".m4a", ".mp3", ".svg")
SUB_TOOL_RE = re.compile(
    r"(?m)^[ \t]*(?:\*\*)?No\.\s*0?(\d{1,2})[ \t]+([^\n*`]{2,70}?)(?:\*\*)?[ \t]*(?:[（(:：]|$)"
)
_SUB_TOOL_STOPWORDS = frozenset({
    "priority", "reason", "step", "rule", "issue", "thing", "question", "point", "option", "choice", "tip",
})
NOISE_CATEGORY_KEYWORDS = (
    "投資", "財經", "股票", "股市", "理財", "生活", "美食", "旅遊", "娛樂",
    "影視", "新聞", "時事", "健康", "運動", "穿搭", "房地產", "政治", "八卦",
    "finance", "lifestyle", "travel", "food", "news",
)

# 內容明確屬於工程方法論／開源工具／設計系統／多代理與工作流時，即使被分類到「生活」「投資」也不應被誤殺。
ENGINEERING_METHOD_KEYWORDS = (
    "開源", "回測", "過擬合", "mcpt", "walk-forward", "量化策略", "參數掃描",
    "設計系統", "design.md", "彈出層", "規則檔", "元件庫", "ui automation",
    "mcp", "skill", "agent", "cli", "hook", "linter", "rag", "ocr",
    "antigravity", "多帳號", "封號", "指揮台", "任務卡", "滑動", "桌寵", "桌面貓",
    "token", "工作流", "比稿", "提示詞", "wiki", "知識圖譜",
)

# 共用層僅內建公開產品本身之關鍵詞；任何使用者的其他專案均由 NOW.md 自動推導或透過 ~/.omnikit/watch.yaml 擴充。
BUILTIN_DOMAIN_HINTS: dict[str, tuple[str, ...]] = {
    "omnikit": (
        "skill", "skills", "mcp", "claude code", "codex", "antigravity",
        "openspec", "skill router", "harness", "skill-scanner", "mcp-scanner",
        "dispatch", "subagent", "plugin", "obsidian-skills", "skillspector",
        "deep research", "deep-research", "blast-radius", "windows-mcp",
    ),
    "omnikeep": (
        "second brain", "第二大腦", "obsidian", "vault", "mcpvault", "bookmark",
        "rss", "radar", "rag", "fts5", "sqlite-vec", "qmd", "rerank", "reranker",
        "embedding", "llm gateway", "freellmapi", "omniroute", "free llm",
        "telegram bot", "read-later", "docling", "markitdown", "gemini-api-cli",
    ),
}

# 通用領域特徵庫：自動閱讀任意使用者的專案 NOW.md，若命中觸發詞即自動附加對應領域關鍵詞（開箱即用，無需硬編碼專案名）。
DOMAIN_VOCAB_CLUSTERS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("回測", "量化", "選股", "台股", "財報", "因子", "okx", "模擬盤", "交易", "backtest", "quant", "trading"),
        ("量化", "回測", "過擬合", "mcpt", "walk-forward", "參數掃描", "參數平原", "策略回測", "quant", "backtest", "trading", "day-trader", "台股策略", "券商 api"),
    ),
    (
        ("品牌", "視覺", "logo", "design.md", "設計系統", "svg", "配色", "字體", "前端", "ui"),
        ("設計系統", "design.md", "refero", "彈出層", "ui 元件", "shadcn", "diagram-design", "html 圖表", "svg", "品牌風格", "21st.dev"),
    ),
    (
        ("line", "telegram", "discord", "轉送", "webhook", "訊息橋接", "通訊軟體"),
        ("line bot", "line webhook", "通訊軟體", "訊息橋接", "openclaw", "astrbot"),
    ),
    (
        ("tauri", "桌寵", "系統匣", "desktop", "額度面板", "webview"),
        ("tauri", "desktop pet", "windows-mcp", "動態島", "perch", "桌面自動化", "ui automation"),
    ),
    (
        ("pdf", "ocr", "文件解析", "知識庫", "多模態", "markdown"),
        ("docling", "markitdown", "ocr", "pdf 解析", "純文字知識庫", "gemini-api-cli"),
    ),
)

# 英文單字與日常用語高度重疊的專案名，不把裸專案名本身當自動配對詞
GENERIC_PROJECT_NAMES = frozenset({"brand", "line", "docs", "test", "app", "web", "tools", "site", "data"})

FIVE_DISPOSITIONS = (
    ("adopt_or_integrate", "直接導入或改接現有方案（免重造輪子）"),
    ("steal_pattern", "只借鏡關鍵模式或規格到既有專案"),
    ("replace_or_retire", "取代或退役我方已落後／過重的自建方案"),
    ("watch_with_trigger", "暫不動作，但明訂可檢驗的觸發／改判條件"),
    ("dismiss_with_evidence", "明確排除，記下反例與現任差距免日後重踩"),
)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with contextlib.suppress(OSError, ValueError, AttributeError):
                stream.reconfigure(encoding="utf-8", errors="replace")


def load_watch_config(config_path: Path | None = None) -> dict[str, Any]:
    """讀取本機個人擴充設定檔 ~/.omnikit/watch.yaml（不存在或格式錯誤時靜默回傳空字典）。"""
    path = config_path if config_path is not None else DEFAULT_WATCH_CONFIG
    if not path or not path.is_file():
        return {}
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, yaml.YAMLError, UnicodeDecodeError):
        return {}


def _parse_iso_dt(raw: Any) -> datetime | None:
    """將 ISO 時間戳正規化為 UTC datetime（無時區視為 UTC，與 SQLite julianday() 一致）。"""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    try:
        return dt.astimezone(UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _item_effective_ts(item: dict[str, Any]) -> str:
    return str(item.get("updated_at") or "").strip() or str(item.get("created_at") or "").strip()


def _ts_sort_key(ts: str) -> tuple[int, datetime, str]:
    dt = _parse_iso_dt(ts)
    if dt is not None:
        return (1, dt, ts)
    return (0, datetime.min.replace(tzinfo=UTC), ts)


def _same_instant(ts_a: str, ts_b: str) -> bool:
    a = str(ts_a or "").strip()
    b = str(ts_b or "").strip()
    if not a or not b:
        return False
    dt_a = _parse_iso_dt(a)
    dt_b = _parse_iso_dt(b)
    if dt_a is not None and dt_b is not None:
        return dt_a == dt_b
    return a == b


def cursor_watermark_ids(cursor_doc: dict[str, Any] | None) -> list[str]:
    """取得上次水位線時間點已交付的項目 ID 清單（相容舊版僅存 seen_ids 的 cursor 檔）。"""
    if not isinstance(cursor_doc, dict):
        return []
    raw = cursor_doc.get("watermark_seen_ids")
    if isinstance(raw, list):
        return [str(i).strip() for i in raw if str(i).strip()]
    legacy = cursor_doc.get("seen_ids")
    if isinstance(legacy, list):
        return [str(i).strip() for i in legacy if str(i).strip()]
    return []


def load_cursor(cursor_path: Path) -> dict[str, Any]:
    """讀取增量掃描水位線（~/.omnikit/state/watch_cursor.json）。"""
    if not cursor_path or not cursor_path.is_file():
        return {}
    try:
        doc = json.loads(cursor_path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def save_cursor(
    cursor_path: Path,
    *,
    last_scan_at: str,
    seen_ids: list[str],
    watermark_seen_ids: list[str] | None = None,
) -> None:
    """以原子寫入方式更新增量水位線（seen_ids 保留最近 500 筆；watermark_seen_ids 完整保留同時間戳已交付 ID）。"""
    cursor_path.parent.mkdir(parents=True, exist_ok=True)
    deduped = list(dict.fromkeys(str(i).strip() for i in seen_ids if str(i).strip()))[-500:]
    payload: dict[str, Any] = {
        "schema_version": 2 if watermark_seen_ids is not None else 1,
        "last_scan_at": last_scan_at,
        "seen_ids": deduped,
    }
    if watermark_seen_ids is not None:
        payload["watermark_seen_ids"] = list(dict.fromkeys(str(i).strip() for i in watermark_seen_ids if str(i).strip()))
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".watch-cursor-", suffix=".tmp", dir=str(cursor_path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, cursor_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def normalize_repo(text: str) -> str | None:
    """從 GitHub URL 或 owner/repo 字串萃取正規化的 owner/repo。"""
    s = (text or "").strip()
    if not s:
        return None
    m = GITHUB_REPO_RE.search(s)
    if m:
        owner, repo = m.group(1), m.group(2)
    else:
        m2 = BARE_REPO_RE.match(s)
        if not m2:
            return None
        owner, repo = m2.group(1), m2.group(2)
    if owner.lower() in NON_REPO_OWNERS:
        return None
    repo = repo.rstrip(".,;:!?").removesuffix(".git")
    if not owner or not repo or repo.startswith("."):
        return None
    return f"{owner}/{repo}"


def extract_github_repos(*texts: str) -> list[str]:
    """從多段文字／網址中萃取不重複的 GitHub owner/repo 清單（保留首次出現順序）。"""
    seen: dict[str, str] = {}
    for text in texts:
        if not text:
            continue
        for m in GITHUB_REPO_RE.finditer(text):
            owner, repo = m.group(1), m.group(2).rstrip(".,;:!?")
            if owner.lower() in NON_REPO_OWNERS:
                continue
            repo = repo.removesuffix(".git")
            if not owner or not repo or repo.startswith("."):
                continue
            key = f"{owner}/{repo}".lower()
            seen.setdefault(key, f"{owner}/{repo}")
    return list(seen.values())


def resolve_db_path(explicit: str | None, watch_cfg: dict[str, Any] | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_file() else None
    env_db = os.environ.get("OMNIKEEP_DB", "").strip()
    if env_db:
        p = Path(env_db).expanduser()
        if p.is_file():
            return p
    cfg_db = str((watch_cfg or {}).get("omnikeep_db") or "").strip()
    if cfg_db:
        p = Path(cfg_db).expanduser()
        if p.is_file():
            return p
    for cand in DEFAULT_OMNIKEEP_DB_CANDIDATES:
        if cand.is_file():
            return cand
    return None


def load_roster_tools(data_dir: Path) -> dict[str, dict[str, Any]]:
    """讀取 OmniKit data/tools/*.yaml 建立索引（依 id 與正規化 repo 雙向查表）。"""
    tools_dir = data_dir / "tools"
    by_id: dict[str, dict[str, Any]] = {}
    by_repo: dict[str, dict[str, Any]] = {}
    if not tools_dir.is_dir():
        return {"by_id": by_id, "by_repo": by_repo}
    for path in sorted(tools_dir.glob("*.yaml")):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError, UnicodeDecodeError):
            continue
        if not isinstance(doc, dict):
            continue
        tid = str(doc.get("id") or path.stem)
        entry = {
            "id": tid,
            "name": str(doc.get("name") or tid),
            "status": str(doc.get("status") or ""),
            "slots": list(doc.get("slots") or []),
            "url": str(doc.get("url") or ""),
            "reason": str(doc.get("reason") or ""),
            "decided_at": str(doc.get("decided_at") or ""),
        }
        by_id[tid.lower()] = entry
        for repo in extract_github_repos(entry["url"]):
            by_repo[repo.lower()] = entry
    return {"by_id": by_id, "by_repo": by_repo}


def extract_now_persona(text: str, *, max_chars: int = 320) -> dict[str, Any]:
    """從專案 NOW.md 抽出結構化即時畫像（未完路徑、不滿意待改、進行中、待決、定了不做），供 Stage 1 語意對齊。"""
    sections: dict[str, list[str]] = {
        "todo": [],
        "unsatisfied": [],
        "active": [],
        "decisions": [],
        "wont_do": [],
    }
    cur = ""
    for raw in text.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith("## "):
            h = s[3:].strip()
            if "完工路徑" in h and "不在" not in h:
                cur = "todo"
            elif "不滿意" in h:
                cur = "unsatisfied"
            elif "進行中" in h:
                cur = "active"
            elif "等" in h and "決定" in h:
                cur = "decisions"
            elif "定了不做" in h:
                cur = "wont_do"
            else:
                cur = ""
            continue
        if not cur:
            continue
        if cur == "todo":
            if re.match(r"^(?:[-*]|\d+\.)\s*\[\s\]", s):
                cleaned = re.sub(r"^(?:[-*]|\d+\.)\s*\[\s\]\s*", "", s)
                sections["todo"].append(cleaned[:90])
        elif cur == "unsatisfied":
            if re.match(r"^[-*]\s*\[\s\]", s):
                cleaned = re.sub(r"^[-*]\s*\[\s\]\s*", "", s)
                sections["unsatisfied"].append(cleaned[:90])
        elif s.startswith(("- ", "* ")) or re.match(r"^\d+\.\s+", s):
            cleaned = re.sub(r"^(?:[-*]|\d+\.)\s+", "", s)
            if cleaned in ("無", "無。"):
                continue
            sections[cur].append(cleaned[:95])

    parts: list[str] = []
    if sections["unsatisfied"]:
        parts.append("待改：" + "；".join(sections["unsatisfied"][:2]))
    if sections["todo"]:
        parts.append("未完：" + "；".join(sections["todo"][:2]))
    if sections["decisions"]:
        parts.append("待決：" + "；".join(sections["decisions"][:2]))
    if sections["active"]:
        parts.append("進行：" + "；".join(sections["active"][:2]))
    if sections["wont_do"]:
        parts.append("不做：" + "；".join(sections["wont_do"][:1]))

    summary = " ｜ ".join(parts)
    if len(summary) > max_chars:
        summary = summary[: max_chars - 1] + "…"
    return {
        "summary": summary,
        "todo": sections["todo"][:3],
        "unsatisfied": sections["unsatisfied"][:2],
        "decisions": sections["decisions"][:3],
        "wont_do": sections["wont_do"][:2],
    }


def _infer_keywords_from_now_text(name: str, text: str) -> set[str]:
    """從專案 NOW.md 前段與核心結構區段自動推導領域關鍵詞（讓任何用戶開箱免設定即可配對）。"""
    persona = extract_now_persona(text, max_chars=800)
    sample = ("\n".join(text.splitlines()[:60]) + "\n" + persona["summary"]).lower()
    inferred: set[str] = set()
    for triggers, expanded in DOMAIN_VOCAB_CLUSTERS:
        hits = sum(1 for t in triggers if t in sample)
        if hits >= 2:
            inferred.update(expanded)
    return inferred


def load_project_profiles(
    status_dir: Path,
    *,
    extra_status_dirs: list[Path] | None = None,
    watch_cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """從狀態板目錄（~/.omnikit/status/*/NOW.md 與 local-status）及 ~/.omnikit/watch.yaml 擷取活躍專案定位卡。"""
    cfg = watch_cfg or {}
    cfg_projects = cfg.get("projects") if isinstance(cfg.get("projects"), dict) else {}
    dirs_to_scan: list[Path] = [status_dir]
    if extra_status_dirs:
        dirs_to_scan.extend(extra_status_dirs)
    for raw_dir in cfg.get("extra_status_dirs") or []:
        if isinstance(raw_dir, str) and raw_dir.strip():
            dirs_to_scan.append(Path(raw_dir).expanduser())

    by_name: dict[str, dict[str, Any]] = {}
    for root in dirs_to_scan:
        if not root or not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith(("_", ".")):
                continue
            now_file = child / "NOW.md"
            if not now_file.is_file():
                continue
            try:
                text = now_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            heading = lines[0].lstrip("# ").strip() if lines else child.name
            path_line = next((ln for ln in lines[:12] if "專案路徑" in ln), "")
            conclusions = [ln for ln in lines if ln.startswith(("1.", "2.", "3.", "- [ ]"))][:4]
            low_name = child.name.lower()
            keywords = {h.lower() for h in BUILTIN_DOMAIN_HINTS.get(low_name, ())}
            keywords.update(_infer_keywords_from_now_text(child.name, text))
            if low_name not in GENERIC_PROJECT_NAMES:
                keywords.add(low_name)
            for token in re.findall(r"[A-Za-z][A-Za-z0-9_-]{3,}", heading):
                low_tok = token.lower()
                if low_tok not in GENERIC_PROJECT_NAMES:
                    keywords.add(low_tok)
            persona = extract_now_persona(text)
            if low_name not in by_name:
                by_name[low_name] = {
                    "name": child.name,
                    "heading": heading,
                    "now_path": str(now_file),
                    "project_path": path_line,
                    "highlights": conclusions,
                    "persona": persona,
                    "keywords": keywords,
                }
            else:
                by_name[low_name]["keywords"].update(keywords)
                if persona["summary"] and not (by_name[low_name].get("persona") or {}).get("summary"):
                    by_name[low_name]["persona"] = persona

    # 合併 ~/.omnikit/watch.yaml 個人專案關鍵詞設定（可追加既有專案或註冊未有 NOW.md 的專案）
    for pname, pspec in cfg_projects.items():
        if not isinstance(pname, str) or not pname.strip():
            continue
        spec = pspec if isinstance(pspec, dict) else {}
        if spec.get("enabled") is False:
            by_name.pop(pname.lower(), None)
            continue
        extra_kws = {str(k).strip().lower() for k in (spec.get("keywords") or []) if str(k).strip()}
        low_name = pname.lower()
        if low_name in by_name:
            by_name[low_name]["keywords"].update(extra_kws)
        else:
            if low_name not in GENERIC_PROJECT_NAMES:
                extra_kws.add(low_name)
            by_name[low_name] = {
                "name": pname,
                "heading": str(spec.get("heading") or pname),
                "now_path": str(spec.get("now_path") or ""),
                "project_path": str(spec.get("project_path") or ""),
                "highlights": [],
                "keywords": extra_kws,
            }

    profiles: list[dict[str, Any]] = []
    for key in sorted(by_name):
        entry = by_name[key]
        entry["keywords"] = sorted(entry["keywords"])
        profiles.append(entry)
    return profiles


def match_projects(text_blob: str, projects: list[dict[str, Any]]) -> list[tuple[str, list[str]]]:
    """依文字內容比對最相關的活躍專案與命中關鍵詞。"""
    low = (text_blob or "").lower()
    matches: list[tuple[str, list[str]]] = []
    for proj in projects:
        hits = []
        for kw in proj["keywords"]:
            if not kw:
                continue
            if re.fullmatch(r"[a-z0-9_-]+", kw):
                if re.search(rf"(?<![a-z0-9_]){re.escape(kw)}(?![a-z0-9_])", low):
                    hits.append(kw)
            elif kw in low:
                hits.append(kw)
        if hits:
            matches.append((proj["name"], hits[:6]))
    matches.sort(key=lambda pair: (-len(pair[1]), pair[0].lower()))
    return matches


def _open_readonly_db(db_path: Path) -> sqlite3.Connection:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _item_after_cursor(
    eff_ts: str,
    row_id: str,
    since_clean: str,
    since_dt: datetime | None,
    seen_set: set[str] | None,
) -> bool:
    """判斷項目是否位於游標 (since_clean, seen_set) 之後（尚未交付）。"""
    row_dt = _parse_iso_dt(eff_ts)
    if since_dt is not None and row_dt is not None:
        if row_dt < since_dt:
            return False
        return not (row_dt == since_dt and (seen_set is None or row_id in seen_set))
    if eff_ts < since_clean:
        return False
    return not (eff_ts == since_clean and (seen_set is None or row_id in seen_set))


def _cursor_would_exclude(
    eff_ts: str,
    row_id: str,
    target_ts: str,
    target_dt: datetime | None,
    target_ids: set[str],
) -> bool:
    """判斷若將共用游標推進到 (target_ts, target_ids)，該筆項目是否會被後續 --since-last 排除。"""
    row_dt = _parse_iso_dt(eff_ts)
    if target_dt is not None and row_dt is not None:
        if row_dt < target_dt:
            return True
        return bool(row_dt == target_dt and row_id in target_ids)
    if eff_ts < target_ts:
        return True
    return bool(eff_ts == target_ts and row_id in target_ids)


def fetch_recent_items(
    db_path: Path,
    days: int = 7,
    include_radar: bool = False,
    *,
    since_iso: str = "",
    seen_ids: Iterable[str] | None = None,
    limit: int = DEFAULT_SCAN_BATCH_SIZE,
    oldest_first: bool = False,
    meta: dict[str, Any] | None = None,
    cursor_guard_since: str = "",
    cursor_guard_seen_ids: Iterable[str] | None = None,
    cursor_guard_target_ts: str = "",
    cursor_guard_target_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """唯讀查詢 OmniKeep 手動收錄（同時比對 created_at 與 updated_at，排除 radar 與 agent 寫回的 insight）。

    - 增量模式（since_iso 非空或 oldest_first=True）一律由舊到新分批取最多 limit 筆，並於 meta 回填 has_more/remaining_items；
    - 當提供 seen_ids（含空集合）時，放行與 since_iso 相同時間戳但尚未在 seen_ids 內的晚到項目，排除已交付 ID；
    - 未提供 seen_ids（None）時維持嚴格大於 since_iso 語意以相容舊呼叫端。
    """
    conn = _open_readonly_db(db_path)
    try:
        # 顯式啟用唯讀 DEFERRED 交易（配合 PRAGMA query_only=ON 絕不取寫鎖），讓兩階段與 citations 共用一致快照
        if not conn.in_transaction:
            try:
                conn.execute("BEGIN DEFERRED")
            except sqlite3.OperationalError:
                pass
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(items)").fetchall()}
        wanted = [
            "id", "url", "source_type", "category_name", "title_l1", "summary_l1",
            "tech_tags", "is_starred", "is_read", "origin", "user_note", "intent",
            "agent_status", "created_at", "updated_at", "deep_analysis", "content_raw",
        ]
        select_cols = [c for c in wanted if c in cols]
        if "id" not in select_cols or "created_at" not in select_cols:
            raise ValueError("omnikeep.db 的 items 資料表缺少必要欄位（id / created_at）")

        ts_expr = "COALESCE(NULLIF(TRIM(updated_at), ''), created_at)" if "updated_at" in cols else "created_at"
        since_clean = str(since_iso or "").strip()
        seen_set: set[str] | None = (
            {str(x).strip() for x in seen_ids if str(x).strip()}
            if seen_ids is not None
            else None
        )
        batch_limit = max(1, int(limit))
        asc_order = bool(oldest_first or since_clean)

        if since_clean:
            # SQL 端放寬 1 秒容差，避免 julianday() 浮點精度或時區字面差異誤砍同時間戳／微秒晚到項目
            where = [f"julianday({ts_expr}) >= julianday(?) - (1.0 / 86400.0)"]
            params: list[Any] = [since_clean]
        else:
            day_window = f"-{max(1, int(days))} days"
            where = [f"julianday({ts_expr}) >= julianday('now', ?)"]
            params = [day_window]

        if not include_radar and "origin" in cols:
            where.append("(origin = 'manual' OR origin IS NULL OR origin = '')")
        # 排除 agent 透過 writeback_insight 寫回的報告，避免自我迎合迴圈
        if "source_type" in cols:
            where.append("(source_type IS NULL OR source_type != 'insight')")

        # 第一階段僅取輕量 (id, eff_ts)，以精確 UTC datetime 過濾與排序，再切本批 ID 避免截斷漏讀與大記憶體占用
        key_sql = f"SELECT id, {ts_expr} AS _eff_ts FROM items WHERE {' AND '.join(where)}"
        since_dt = _parse_iso_dt(since_clean) if since_clean else None
        matched_keys: list[tuple[tuple[int, datetime, str], str, str]] = []
        for kr in conn.execute(key_sql, params):
            row_id = str(kr["id"])
            eff_ts = str(kr["_eff_ts"] or "").strip()
            if since_clean and not _item_after_cursor(eff_ts, row_id, since_clean, since_dt, seen_set):
                continue
            matched_keys.append((_ts_sort_key(eff_ts), row_id, eff_ts))

        matched_keys.sort(key=lambda tup: (tup[0], tup[1]), reverse=not asc_order)
        total_matched = len(matched_keys)
        selected_slice = matched_keys[:batch_limit]
        selected_ids = [row_id for _, row_id, _ in selected_slice]
        selected_id_set = set(selected_ids)
        stage1_ts_by_id = {row_id: eff_ts for _, row_id, eff_ts in selected_slice}
        remaining_items = max(0, total_matched - len(selected_ids))

        # 游標連續性守衛（同一唯讀快照內）：確認將共用游標推進到目標水位線時，不會跳過原游標後尚未交付的任何項目
        cursor_gap_items = 0
        guard_since = str(cursor_guard_since or "").strip()
        guard_target_ts = str(cursor_guard_target_ts or "").strip()
        guard_target_ids = {str(x).strip() for x in (cursor_guard_target_ids or ()) if str(x).strip()}
        if guard_target_ts:
            check_target_ts = guard_target_ts
            check_target_ids = guard_target_ids
        elif selected_slice:
            max_s1_key = max(tup[0] for tup in selected_slice)
            check_target_ts = next(eff for tk, _, eff in selected_slice if tk == max_s1_key)
            check_target_ids = {rid for _, rid, eff in selected_slice if _same_instant(eff, check_target_ts)}
        else:
            check_target_ts = ""
            check_target_ids = set()

        if check_target_ts:
            check_target_dt = _parse_iso_dt(check_target_ts)
            # (1) 檢查本次已查得之 matched_keys 中未入選者是否會被目標游標跳過（涵蓋 --since-last 強傳較晚 --mark-seen-at）
            if guard_target_ts or not asc_order:
                for _, row_id, eff_ts in matched_keys:
                    if row_id in selected_id_set:
                        continue
                    if _cursor_would_exclude(eff_ts, row_id, check_target_ts, check_target_dt, check_target_ids):
                        cursor_gap_items += 1
            # (2) 固定回看（非 --since-last）但已存在舊增量游標時，檢查原游標之後、不在本批內的項目是否會被目標游標吃掉
            if not since_clean and guard_since:
                guard_since_dt = _parse_iso_dt(guard_since)
                # 只有在目標游標會把原游標往前推（或停在同瞬間）時才可能造成跳過；低於原游標者不會倒退原游標
                advances_old = (
                    _ts_sort_key(check_target_ts) >= _ts_sort_key(guard_since)
                    or bool(guard_target_ts)
                )
                if advances_old:
                    guard_seen_set: set[str] | None = (
                        {str(x).strip() for x in cursor_guard_seen_ids if str(x).strip()}
                        if cursor_guard_seen_ids is not None
                        else None
                    )
                    guard_where = [f"julianday({ts_expr}) >= julianday(?) - (1.0 / 86400.0)"]
                    if not include_radar and "origin" in cols:
                        guard_where.append("(origin = 'manual' OR origin IS NULL OR origin = '')")
                    if "source_type" in cols:
                        guard_where.append("(source_type IS NULL OR source_type != 'insight')")
                    guard_sql = f"SELECT id, {ts_expr} AS _eff_ts FROM items WHERE {' AND '.join(guard_where)}"
                    gap_ids: set[str] = set()
                    for gkr in conn.execute(guard_sql, [guard_since]):
                        g_id = str(gkr["id"])
                        if g_id in selected_id_set:
                            continue
                        g_ts = str(gkr["_eff_ts"] or "").strip()
                        if not _item_after_cursor(g_ts, g_id, guard_since, guard_since_dt, guard_seen_set):
                            continue
                        if _cursor_would_exclude(g_ts, g_id, check_target_ts, check_target_dt, check_target_ids):
                            gap_ids.add(g_id)
                    cursor_gap_items = max(cursor_gap_items, len(gap_ids))

        if meta is not None:
            meta["total_matched"] = total_matched
            meta["remaining_items"] = remaining_items
            meta["has_more"] = remaining_items > 0
            meta["limit"] = batch_limit
            meta["oldest_first"] = asc_order
            meta["stage1_ts_by_id"] = stage1_ts_by_id
            meta["cursor_gap_items"] = cursor_gap_items

        if not selected_ids:
            return []

        # 第二階段依選中 ID 分塊查回完整欄位與 citations（每塊 <= 200 防觸 SQLite 變數上限）
        rows_by_id: dict[str, dict[str, Any]] = {}
        chunk_size = 200
        for idx in range(0, len(selected_ids), chunk_size):
            chunk = selected_ids[idx : idx + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            row_sql = f"SELECT {', '.join(select_cols)} FROM items WHERE id IN ({placeholders})"
            for r in conn.execute(row_sql, chunk).fetchall():
                d = dict(r)
                if "content_raw" in d and isinstance(d["content_raw"], str) and len(d["content_raw"]) > 8000:
                    d["content_raw"] = d["content_raw"][:8000]
                rid = str(d["id"])
                s1_ts = stage1_ts_by_id.get(rid, "")
                # 防護非 MVCC 環境（如 shared-cache 記憶體測試）在兩段之間發生並發更新導致游標超前跳過未交付項目
                if s1_ts and _ts_sort_key(_item_effective_ts(d)) > _ts_sort_key(s1_ts):
                    d["_snapshot_eff_ts"] = s1_ts
                rows_by_id[rid] = d
        rows = [rows_by_id[rid] for rid in selected_ids if rid in rows_by_id]

        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        citations_by_parent: dict[str, list[dict[str, str]]] = {}
        if "item_citations" in tables and rows:
            ids = [str(r["id"]) for r in rows]
            for idx in range(0, len(ids), chunk_size):
                chunk = ids[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                cit_rows = conn.execute(
                    f"SELECT source_parent_id, target_name, target_canonical_url, mention_context "
                    f"FROM item_citations WHERE source_parent_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for cr in cit_rows:
                    citations_by_parent.setdefault(str(cr["source_parent_id"]), []).append({
                        "name": cr["target_name"] or "",
                        "url": cr["target_canonical_url"] or "",
                        "context": cr["mention_context"] or "",
                    })

        for r in rows:
            tags_raw = r.get("tech_tags")
            if isinstance(tags_raw, str):
                try:
                    parsed = json.loads(tags_raw)
                    r["tech_tags"] = [str(t) for t in parsed] if isinstance(parsed, list) else []
                except (json.JSONDecodeError, TypeError, ValueError):
                    r["tech_tags"] = []
            elif isinstance(tags_raw, list):
                r["tech_tags"] = [str(t) for t in tags_raw]
            else:
                r["tech_tags"] = []
            r["citations"] = citations_by_parent.get(str(r["id"]), [])
        return rows
    finally:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        conn.close()


def extract_intent_lens(item: dict[str, Any]) -> list[str]:
    """從 items.intent 與 items.user_note 萃取使用者標記的關注角度鏡頭（method / tool / ui / must）。"""
    blob = " ".join([
        str(item.get("intent") or ""),
        str(item.get("user_note") or ""),
    ]).lower()
    if not blob.strip():
        return []
    found: list[str] = []
    for lens_key, markers in INTENT_LENS_PATTERNS:
        if any(mk.lower() in blob for mk in markers):
            found.append(lens_key)
    return found


def extract_followup_urls(primary_url: str, content_raw: str) -> list[str]:
    """從原文與留言段落抽出應追讀的外部長文／部落格／文件 URL（排除社群貼文、媒體檔與純 GitHub repo 根頁）。"""
    if not content_raw:
        return []
    primary_norm = (primary_url or "").strip().rstrip("/").lower()
    found: list[str] = []
    seen: set[str] = set()
    for m in URL_RE.finditer(content_raw):
        raw_u = m.group(0).rstrip(".,;:!?)」』》】")
        low_u = raw_u.lower().rstrip("/")
        if not low_u or low_u == primary_norm or low_u in seen:
            continue
        if any(low_u.split("#", 1)[0].split("?", 1)[0].endswith(ext) for ext in FOLLOWUP_MEDIA_EXTS):
            continue
        host_part = low_u.split("://", 1)[-1].split("/", 1)[0]
        if host_part in FOLLOWUP_SKIP_DOMAINS:
            continue
        # 純 github.com/<owner>/<repo> 已由 repo 抽取負責，不重複列為長文
        if host_part in ("github.com", "www.github.com"):
            path_segs = [s for s in low_u.split("://", 1)[-1].split("/")[1:] if s]
            if len(path_segs) <= 2:
                continue
        seen.add(low_u)
        found.append(raw_u)
        if len(found) >= 5:
            break
    return found


def extract_sub_tools(content_raw: str) -> list[str]:
    """從合集貼文（如 No.01 ... / 編號粗體清單）抽出子工具名稱清單，防止合集只看第一個標題。"""
    if not content_raw:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for m in SUB_TOOL_RE.finditer(content_raw):
        name = re.sub(r"\s+", " ", m.group(2)).strip(" -—–:：|")
        key = name.lower()
        first_word = key.split(" ", 1)[0]
        if first_word in _SUB_TOOL_STOPWORDS:
            continue
        if len(name) >= 2 and key not in seen:
            seen.add(key)
            found.append(name)
            if len(found) >= 12:
                return found
    if len(found) >= 2:
        return found
    found = []
    seen.clear()
    # 備援：若內文含 >= 3 個編號粗體子項目（如 `1. **ToolName**`），亦視為合集展開
    bullet_hits: list[str] = []
    for m in re.finditer(r"(?m)^[ \t]*(?:\d{1,2}[.)][ \t]+|[-*][ \t]+)\*\*([A-Za-z0-9_./\u4e00-\u9fff -]{2,45})\*\*", content_raw):
        name = re.sub(r"\s+", " ", m.group(1)).strip(" -—–:：|")
        key = name.lower()
        if len(name) >= 2 and key not in seen:
            seen.add(key)
            bullet_hits.append(name)
            if len(bullet_hits) >= 12:
                break
    return bullet_hits if len(bullet_hits) >= 3 else []


def _is_fast_track(item: dict[str, Any], extra_markers: tuple[str, ...] = ()) -> tuple[bool, list[str]]:
    """僅備註含明確競品／必深挖標記（#競品 / #watch / 重造輪子 / #必深挖）或 intent 含 lens:must 才進必查快車道。
    一般備註與單純加星只於評分加權，不跳過分類雜訊過濾。
    """
    reasons: list[str] = []
    intent_val = str(item.get("intent") or "").strip().lower()
    if "lens:must" in intent_val:
        reasons.append("意圖標記 lens:must")
    note = str(item.get("user_note") or "").strip()
    if note:
        low_note = note.lower()
        for mk in (*FAST_TRACK_MARKERS, *extra_markers):
            if mk and mk.lower() in low_note:
                reasons.append(f"備註含 {mk}")
                break
    return bool(reasons), reasons


def _has_engineering_method(item: dict[str, Any], extra_allow: tuple[str, ...] = ()) -> str:
    blob = " ".join([
        item.get("title_l1") or "",
        item.get("summary_l1") or "",
        " ".join(item.get("tech_tags") or []),
    ]).lower()
    for kw in (*ENGINEERING_METHOD_KEYWORDS, *extra_allow):
        if kw and kw.lower() in blob:
            return kw
    return ""


def _is_noise_item(
    item: dict[str, Any],
    repos: list[str],
    project_hits: list[tuple[str, list[str]]],
    extra_allow: tuple[str, ...] = (),
) -> str:
    if repos or _has_engineering_method(item, extra_allow):
        return ""
    cat = (item.get("category_name") or "").lower()
    title = (item.get("title_l1") or "").lower()
    for kw in NOISE_CATEGORY_KEYWORDS:
        if kw in cat or kw in title:
            return f"非工程／生活雜訊（命中 {kw}）"
    if project_hits:
        return ""
    return ""


def verify_github_repo(repo: str, runner=None) -> dict[str, Any]:
    """透過本機 gh CLI 取得一手 GitHub repo 指標（星數、授權、最後 push、最新 release）。"""
    checked_on = date.today().isoformat()
    exec_fn = runner or subprocess.run

    def _gh_json(endpoint: str) -> tuple[dict[str, Any] | None, str]:
        try:
            proc = exec_fn(
                ["gh", "api", endpoint],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=20,
            )
        except FileNotFoundError:
            return None, "找不到 gh CLI"
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            return None, str(exc)
        if proc.returncode != 0:
            lines = (proc.stderr or proc.stdout or "").strip().splitlines()
            err = lines[0] if lines else f"exit {proc.returncode}"
            return None, err
        try:
            return json.loads(proc.stdout), ""
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            return None, f"JSON 解析失敗: {exc}"

    info, err = _gh_json(f"repos/{repo}")
    if err or not isinstance(info, dict):
        return {"repo": repo, "verified_on": checked_on, "ok": False, "error": err or "empty"}

    rel, _ = _gh_json(f"repos/{repo}/releases/latest")
    latest_tag = (rel.get("tag_name") or "") if isinstance(rel, dict) else ""
    lic = info.get("license") or {}
    return {
        "repo": info.get("full_name") or repo,
        "verified_on": checked_on,
        "ok": True,
        "stars": info.get("stargazers_count"),
        "license": lic.get("spdx_id") or "NONE",
        "archived": bool(info.get("archived")),
        "pushed_at": (info.get("pushed_at") or "")[:10],
        "latest_release": latest_tag,
        "description": (info.get("description") or "").strip(),
        "html_url": info.get("html_url") or f"https://github.com/{repo}",
    }


_GENERIC_REPO_TOKENS = frozenset({
    "app", "api", "bot", "cli", "web", "doc", "docs", "kit", "mcp", "sdk", "lib", "core", "src", "dev", "tool", "tools",
})


def _mention_in_raw(token: str, raw_lower: str) -> bool:
    """檢查工具或 repo 名稱是否真的出現在原文內容裡（英文短詞加詞邊界，避開子字串誤命中）。"""
    tok = re.sub(r"^[^\w\u4e00-\u9fff]+|[^\w\u4e00-\u9fff]+$", "", str(token or "").strip().lower())
    if len(tok) < 3 or tok in _GENERIC_REPO_TOKENS:
        return False
    if tok.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", raw_lower))
    return tok in raw_lower


def build_scan_packet(
    items: list[dict[str, Any]],
    roster: dict[str, dict[str, Any]],
    projects: list[dict[str, Any]],
    *,
    days: int = 7,
    since_iso: str = "",
    max_deep: int = 3,
    verify_gh: bool = True,
    gh_verifier=None,
    watch_cfg: dict[str, Any] | None = None,
    batch_auto: bool = False,
    has_more: bool = False,
    remaining_items: int = 0,
    ordered_oldest_first: bool = True,
    cursor_gap_items: int = 0,
    cursor_advance_blocked: bool = False,
) -> dict[str, Any]:
    """執行兩段降噪漏斗的第 1 段確定性篩選，產出含即時畫像、全量對焦表（0 靜默漏項）與 Top N 雙軌深挖基底的結構化檢視包。"""
    cfg = watch_cfg or {}
    extra_markers = tuple(str(x) for x in (cfg.get("fast_track_markers") or []) if str(x).strip())
    extra_allow = tuple(str(x) for x in (cfg.get("extra_allow_keywords") or []) if str(x).strip())

    candidates: list[dict[str, Any]] = []
    filtered_out: list[dict[str, Any]] = []
    max_item_ts = ""
    max_item_key: tuple[int, datetime, str] | None = None

    for item in items:
        item_ts = str(item.get("_snapshot_eff_ts") or "").strip() or _item_effective_ts(item)
        if item_ts:
            tkey = _ts_sort_key(item_ts)
            if max_item_key is None or tkey > max_item_key:
                max_item_key = tkey
                max_item_ts = item_ts
        cit_list = item.get("citations") or []
        cit_urls = " ".join(str(c.get("url") or "") for c in cit_list)
        cit_names = " ".join(f"{c.get('name') or ''} {c.get('context') or ''}" for c in cit_list)
        has_raw_col = "content_raw" in item
        raw_content = str(item.get("content_raw") or "")
        raw_lower = raw_content.lower()

        all_extracted_repos = extract_github_repos(
            str(item.get("url") or ""),
            raw_content,
            cit_urls,
            str(item.get("title_l1") or ""),
            str(item.get("summary_l1") or ""),
            str(item.get("deep_analysis") or "")[:4000],
        )
        if has_raw_col:
            verified_repos = extract_github_repos(str(item.get("url") or ""), raw_content)
            verified_lower = {r.lower() for r in verified_repos}

            # 若 citation 對應的 repo 名或工具名實際出現在原文中（例：原文提 Archify 但沒貼網址），視為原文佐證之已驗 repo
            cit_names_by_repo: dict[str, list[str]] = {}
            for c in cit_list:
                for cr in extract_github_repos(str(c.get("url") or "")):
                    cit_names_by_repo.setdefault(cr.lower(), []).append(str(c.get("name") or ""))

            inferred_repos: list[str] = []
            for r in all_extracted_repos:
                rl = r.lower()
                if rl in verified_lower:
                    continue
                repo_slug = r.split("/", 1)[-1]
                cand_names = [repo_slug, *cit_names_by_repo.get(rl, ())]
                if raw_lower.strip() and any(_mention_in_raw(nm, raw_lower) for nm in cand_names):
                    verified_repos.append(r)
                    verified_lower.add(rl)
                else:
                    inferred_repos.append(r)
            repos = verified_repos
        else:
            verified_repos = all_extracted_repos
            inferred_repos = []
            repos = all_extracted_repos

        lenses = extract_intent_lens(item)
        followup_urls = extract_followup_urls(str(item.get("url") or ""), raw_content)
        sub_tools = extract_sub_tools(raw_content)

        blob = " ".join([
            str(item.get("title_l1") or ""),
            str(item.get("summary_l1") or ""),
            str(item.get("category_name") or ""),
            " ".join(str(t) for t in (item.get("tech_tags") or [])),
            str(item.get("user_note") or ""),
            str(item.get("intent") or ""),
            cit_names,
            " ".join(repos),
            " ".join(sub_tools),
        ])
        proj_hits = match_projects(blob, projects)
        fast_track, ft_reasons = _is_fast_track(item, extra_markers)
        eng_hit = _has_engineering_method(item, extra_allow)

        if not fast_track and not lenses:
            noise_reason = _is_noise_item(item, repos, proj_hits, extra_allow)
            if noise_reason:
                filtered_out.append({
                    "id": item.get("id"),
                    "title": item.get("title_l1") or "(無標題)",
                    "category": item.get("category_name") or "",
                    "url": item.get("url") or "",
                    "user_note": item.get("user_note") or "",
                    "intent_lenses": lenses,
                    "verified_repos": verified_repos,
                    "inferred_repos": inferred_repos,
                    "sub_tools": sub_tools,
                    "followup_urls": followup_urls,
                    "reason": noise_reason,
                })
                continue

        # 名冊比對同時涵蓋已驗與推斷 repo（推斷命中標 inferred=True，避免已評估工具被重評）
        roster_hits = []
        seen_roster_ids: set[str] = set()
        for r in verified_repos:
            hit = roster["by_repo"].get(r.lower())
            if hit and hit["id"] not in seen_roster_ids:
                seen_roster_ids.add(hit["id"])
                roster_hits.append({"repo": r, "inferred": False, **hit})
        for r in inferred_repos:
            hit = roster["by_repo"].get(r.lower())
            if hit and hit["id"] not in seen_roster_ids:
                seen_roster_ids.add(hit["id"])
                roster_hits.append({"repo": r, "inferred": True, **hit})

        score = 0
        score_reasons: list[str] = []
        if fast_track:
            score += 60
            score_reasons.append(f"快車道(+60: {', '.join(ft_reasons)})")
        elif str(item.get("user_note") or "").strip():
            score += 10
            score_reasons.append("含一般備註(+10)")
        if lenses:
            lens_names = ", ".join(INTENT_LENS_LABELS.get(lv, lv) for lv in lenses)
            score += 25
            score_reasons.append(f"意圖鏡頭(+25: {lens_names})")
        if item.get("is_starred"):
            score += 25
            score_reasons.append("已加星(+25)")
        if verified_repos:
            score += 20
            score_reasons.append(f"含已驗 GitHub repo(+20: {len(verified_repos)} 個)")
        elif eng_hit:
            score += 12
            score_reasons.append(f"工程方法論(+12: {eng_hit})")
        if len(sub_tools) >= 2:
            score += 6
            score_reasons.append(f"合集多工具(+6: {len(sub_tools)} 個)")
        if followup_urls:
            score += 4
            score_reasons.append(f"含待追讀長文(+4: {len(followup_urls)} 條)")
        if proj_hits:
            total_kw = sum(len(kws) for _, kws in proj_hits)
            pts = 8 if total_kw == 1 else min(36, total_kw * 8)
            score += pts
            score_reasons.append(
                f"命中活躍專案(+{pts}: {', '.join(p for p, _ in proj_hits[:3])})"
            )
        if any(h["status"] == "rejected" for h in roster_hits) and not fast_track:
            score -= 15
            score_reasons.append("曾於名冊拒絕(-15)")

        # 既不在快車道、無意圖鏡頭、沒有已驗 GitHub repo、無合集子工具、無長文也沒命中任何活躍專案 → 降噪過濾（但 Stage 1 仍完整露出）
        if not fast_track and not lenses and not repos and not proj_hits and len(sub_tools) < 2:
            filtered_out.append({
                "id": item.get("id"),
                "title": item.get("title_l1") or "(無標題)",
                "category": item.get("category_name") or "",
                "url": item.get("url") or "",
                "user_note": item.get("user_note") or "",
                "intent_lenses": lenses,
                "verified_repos": verified_repos,
                "inferred_repos": inferred_repos,
                "sub_tools": sub_tools,
                "followup_urls": followup_urls,
                "reason": "未命中活躍專案關鍵詞且無已驗 GitHub repo（非快車道）",
            })
            continue

        updated_raw = str(item.get("updated_at") or item.get("created_at") or "")
        created_raw = str(item.get("created_at") or "")
        candidates.append({
            "id": item.get("id"),
            "created_at": created_raw[:19],
            "updated_at": updated_raw[:19],
            "merged_update": bool(updated_raw and created_raw and updated_raw[:10] != created_raw[:10]),
            "title": item.get("title_l1") or "(無標題)",
            "category": item.get("category_name") or "",
            "url": item.get("url") or "",
            "summary": item.get("summary_l1") or "",
            "user_note": item.get("user_note") or "",
            "intent": item.get("intent") or "",
            "intent_lenses": lenses,
            "is_starred": bool(item.get("is_starred")),
            "fast_track": fast_track,
            "fast_track_reasons": ft_reasons,
            "repos": repos,
            "verified_repos": verified_repos,
            "inferred_repos": inferred_repos,
            "sub_tools": sub_tools,
            "followup_urls": followup_urls,
            "matched_projects": [{"project": p, "keywords": kws} for p, kws in proj_hits],
            "roster_matches": roster_hits,
            "score": score,
            "score_reasons": score_reasons,
        })

    # 嚴格依分數由高到低，同分時快車道優先、再按更新時間新到舊
    candidates.sort(key=lambda c: (c["score"], int(c["fast_track"]), c["updated_at"]), reverse=True)

    # 挑選深挖名單時以首個正規化 GitHub repo 去重，避免同一個 repo 的貼文與專案卡佔走兩個名額
    deep_limit = max(1, min(max_deep, 5))
    deep_candidates: list[dict[str, Any]] = []
    overflow: list[dict[str, Any]] = []
    seen_primary_repos: set[str] = set()
    for cand in candidates:
        primary_repo = cand["repos"][0].lower() if cand["repos"] else ""
        if len(deep_candidates) < deep_limit and (not primary_repo or primary_repo not in seen_primary_repos):
            deep_candidates.append(cand)
            if primary_repo:
                seen_primary_repos.add(primary_repo)
        else:
            overflow.append(cand)

    # Stage 1 全量項目清單（0 靜默漏項：保留所有手動收錄的狀態與重點線索）
    deep_ids = {c["id"] for c in deep_candidates}
    all_items: list[dict[str, Any]] = []
    for cand in candidates:
        all_items.append({
            "id": cand["id"],
            "title": cand["title"],
            "category": cand["category"],
            "url": cand["url"],
            "status": "deep" if cand["id"] in deep_ids else "overflow",
            "score": cand["score"],
            "intent_lenses": cand["intent_lenses"],
            "user_note": cand["user_note"],
            "matched_projects": [m["project"] for m in cand["matched_projects"][:3]],
            "verified_repos": cand["verified_repos"],
            "inferred_repos": cand["inferred_repos"],
            "sub_tools": cand["sub_tools"],
            "followup_urls": cand["followup_urls"],
            "filter_reason": "",
        })
    for fo in filtered_out:
        all_items.append({
            "id": fo["id"],
            "title": fo["title"],
            "category": fo["category"],
            "url": fo.get("url") or "",
            "status": "low_signal",
            "score": 0,
            "intent_lenses": fo.get("intent_lenses") or [],
            "user_note": fo.get("user_note") or "",
            "matched_projects": [],
            "verified_repos": fo.get("verified_repos") or [],
            "inferred_repos": fo.get("inferred_repos") or [],
            "sub_tools": fo.get("sub_tools") or [],
            "followup_urls": fo.get("followup_urls") or [],
            "filter_reason": fo["reason"],
        })

    # Layer A：全景按專案分組（讓使用者 30 秒掃完所有相關收錄，不因 Top 3 截斷漏看全景）
    by_project: dict[str, list[dict[str, Any]]] = {}
    for cand in candidates:
        proj_names = [m["project"] for m in cand["matched_projects"][:2]] or ["通用／待歸類"]
        for pn in proj_names:
            by_project.setdefault(pn, []).append({
                "id": cand["id"],
                "title": cand["title"],
                "score": cand["score"],
                "fast_track": cand["fast_track"],
                "merged_update": cand["merged_update"],
                "intent_lenses": cand["intent_lenses"],
                "repos": cand["repos"][:2],
                "sub_tools_count": len(cand["sub_tools"]),
                "followup_count": len(cand["followup_urls"]),
                "roster_status": [f"{h['id']}:{h['status']}" for h in cand["roster_matches"]],
            })

    gh_facts: dict[str, dict[str, Any]] = {}
    if verify_gh:
        verifier = gh_verifier or verify_github_repo
        to_check: list[str] = []
        for cand in deep_candidates:
            for r in cand["repos"]:
                if r.lower() not in {x.lower() for x in to_check}:
                    to_check.append(r)
                if len(to_check) >= 10:
                    break
            if len(to_check) >= 10:
                break
        for repo in to_check:
            gh_facts[repo] = verifier(repo)

    def _persona_summary(p: dict[str, Any]) -> str:
        raw_p = p.get("persona")
        if isinstance(raw_p, dict):
            s = str(raw_p.get("summary") or "").strip()
            if s:
                return s
        elif isinstance(raw_p, str) and raw_p.strip():
            return raw_p.strip()
        return str(p.get("heading") or p["name"])

    watch_persona = [
        {
            "project": p["name"],
            "persona": _persona_summary(p),
        }
        for p in projects
    ]

    watermark_item_ids = list(
        dict.fromkeys(
            str(it.get("id")).strip()
            for it in items
            if max_item_ts
            and str(it.get("id") or "").strip()
            and _same_instant(str(it.get("_snapshot_eff_ts") or "").strip() or _item_effective_ts(it), max_item_ts)
        )
    )

    return {
        "mode": "scan",
        "batch_auto": bool(batch_auto),
        "ordered_oldest_first": bool(ordered_oldest_first),
        "cursor_gap_items": max(0, int(cursor_gap_items)),
        "cursor_advance_blocked": bool(cursor_advance_blocked or int(cursor_gap_items) > 0),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "max_item_updated_at": max_item_ts,
        "watermark_item_ids": watermark_item_ids,
        "days": days,
        "since_iso": since_iso,
        "max_deep": deep_limit,
        "has_more": bool(has_more),
        "counts": {
            "scanned_items": len(items),
            "remaining_items": max(0, int(remaining_items)),
            "deep_candidates": len(deep_candidates),
            "overflow_candidates": len(overflow),
            "filtered_out": len(filtered_out),
            "active_projects": len(projects),
        },
        "watch_persona": watch_persona,
        "active_projects": [
            {"name": p["name"], "heading": p["heading"], "now_path": p["now_path"], "persona": _persona_summary(p)}
            for p in projects
        ],
        "all_items": all_items,
        "by_project": by_project,
        "deep_candidates": deep_candidates,
        "overflow_candidates": overflow,
        "filtered_out": filtered_out,
        "gh_verified": gh_facts,
        "dispositions": [{"id": k, "desc": v} for k, v in FIVE_DISPOSITIONS],
    }


def build_target_packet(
    raw_target: str,
    roster: dict[str, dict[str, Any]],
    projects: list[dict[str, Any]],
    *,
    project_filter: str = "",
    note: str = "",
    verify_gh: bool = True,
    gh_verifier=None,
) -> dict[str, Any]:
    """建構單一目標即時觸發（target 模式）檢視包。"""
    repo = normalize_repo(raw_target)
    gh_info = None
    if repo and verify_gh:
        verifier = gh_verifier or verify_github_repo
        gh_info = verifier(repo)

    roster_hit = roster["by_repo"].get(repo.lower()) if repo else None
    if not roster_hit:
        slug = (repo.split("/")[-1] if repo else raw_target).lower()
        cand_hit = roster["by_id"].get(slug)
        # 只有名冊條目本身未填 url 時才用 slug 兜底比對，避免不同 owner 同名誤判
        if cand_hit and not cand_hit.get("url"):
            roster_hit = cand_hit

    blob_parts = [raw_target, repo or "", note]
    if isinstance(gh_info, dict) and gh_info.get("ok"):
        blob_parts.append(gh_info.get("description") or "")
    matched = match_projects(" ".join(blob_parts), projects)
    if project_filter:
        chosen = [p for p in projects if p["name"].lower() == project_filter.lower()]
        if chosen and all(m[0].lower() != project_filter.lower() for m in matched):
            matched.insert(0, (chosen[0]["name"], ["使用者指定"]))

    return {
        "mode": "target",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "raw_target": raw_target,
        "normalized_repo": repo,
        "user_note": note,
        "project_filter": project_filter,
        "gh_verified": gh_info,
        "roster_match": roster_hit,
        "matched_projects": [{"project": p, "keywords": kws} for p, kws in matched],
        "active_projects": [
            {"name": p["name"], "heading": p["heading"], "now_path": p["now_path"], "highlights": p["highlights"]}
            for p in projects
            if not project_filter or p["name"].lower() == project_filter.lower()
        ],
        "dispositions": [{"id": k, "desc": v} for k, v in FIVE_DISPOSITIONS],
    }


def render_markdown(packet: dict[str, Any]) -> str:
    """把檢視包轉為高密度繁體中文 Markdown（嚴禁 LaTeX 語法）。"""
    lines: list[str] = []
    if packet["mode"] == "scan":
        c = packet["counts"]
        scope_label = f"自上次水位線 {packet['since_iso']} 以來" if packet.get("since_iso") else f"近 {packet['days']} 天"
        mode_note = "（無人值守批次模式 `--batch-auto`）" if packet.get("batch_auto") else "（兩段式：Stage 1 全量對焦 -> Stage 2 雙軌深挖）"
        lines.append(f"# 範圍 C 競品與收錄交叉檢視包（{scope_label}）{mode_note}")
        lines.append(f"- 產生時間：{packet['generated_at']}")
        lines.append(
            f"- 漏斗統計：掃描 {c['scanned_items']} 筆手動收錄 -> 建議深挖 **{c['deep_candidates']}** 項"
            f"（上限 {packet['max_deep']}）、觀察備選 {c['overflow_candidates']} 項、低訊號標記 {c['filtered_out']} 項（Stage 1 全量露出、0 靜默漏項）"
        )
        rem_cnt = int(c.get("remaining_items") or 0)
        asc_mode = packet.get("ordered_oldest_first", True) is not False
        if packet.get("has_more") or rem_cnt > 0:
            if asc_mode:
                lines.append(
                    f"- 分批提示：本批依時間由舊到新取前 {c['scanned_items']} 筆，尚有 **{rem_cnt}** 筆待下一輪接續（交付並推進水位線後再執行 `--since-last` 即可不漏續讀）"
                )
            else:
                lines.append(
                    f"- 分批提示：本批依時間由新到舊取最新 {c['scanned_items']} 筆，尚有 **{rem_cnt}** 筆較舊項目未顯示（請改用 `--since-last` 由舊到新分批，勿以本批最新時間推進水位線）"
                )
        lines.append(
            "- 活躍專案定位："
            + ("、".join(p["name"] for p in packet["active_projects"]) or "（未偵測到 NOW.md）")
        )
        lines.append("")

        # 活躍專案即時畫像（動態從各專案 NOW.md 合成）
        persona_list = packet.get("watch_persona") or []
        if persona_list:
            lines.append("## 活躍專案即時畫像（watch_persona，動態讀取 NOW.md）")
            for wp in persona_list:
                lines.append(f"- **{wp['project']}**：{wp['persona']}")
            lines.append("")

        # Stage 1：全量收錄對焦表（0 靜默漏項）
        all_items = packet.get("all_items") or []
        if all_items:
            status_labels = {"deep": "建議深挖", "overflow": "備選", "low_signal": "低訊號"}
            lines.append(f"## Stage 1：全量收錄對焦清單（共 {len(all_items)} 筆，0 靜默漏項）")
            lines.append("| ID | 標題與補充線索 | 關注鏡頭／備註 | 推斷關聯專案 | 狀態 |")
            lines.append("|---|---|---|---|---|")
            for it in all_items:
                title_clean = str(it["title"]).replace("|", "｜").replace("\n", " ")[:68]
                extras = []
                if it.get("sub_tools"):
                    extras.append(f"合集{len(it['sub_tools'])}工具")
                if it.get("followup_urls"):
                    extras.append(f"長文{len(it['followup_urls'])}條")
                if it.get("inferred_repos") and not it.get("verified_repos"):
                    extras.append("待核實repo")
                extra_s = f"（{'／'.join(extras)}）" if extras else ""
                lens_bits = [INTENT_LENS_LABELS.get(lv, lv) for lv in (it.get("intent_lenses") or [])]
                note_short = str(it.get("user_note") or "").replace("|", "｜").replace("\n", " ")[:36]
                intent_col = "；".join(x for x in ("+".join(lens_bits), note_short) if x) or "—"
                proj_col = "、".join(it.get("matched_projects") or []) or (it.get("filter_reason") or "待歸類")
                proj_col = proj_col.replace("|", "｜")[:36]
                st_col = status_labels.get(it["status"], it["status"])
                if it["score"] > 0:
                    st_col = f"{st_col}({it['score']})"
                lines.append(f"| `{it['id']}` | {title_clean}{extra_s} | {intent_col} | {proj_col} | {st_col} |")
            if not packet.get("batch_auto"):
                lines.append("")
                lines.append("> 互動對焦提示：執行互動 `/omnikit-watch` 時，先讓使用者掃完上方 Stage 1 清單並確認本輪重點項目與關注角度（看方法／評工具／借介面），再進 Stage 2 雙軌深挖。")
                gap_cnt = int(packet.get("cursor_gap_items") or 0)
                can_adv = (
                    not packet.get("cursor_advance_blocked")
                    and gap_cnt == 0
                    and (
                        packet.get("ordered_oldest_first", True) is not False
                        or not (packet.get("has_more") or int(c.get("remaining_items") or 0) > 0)
                    )
                )
                if packet.get("max_item_updated_at") and can_adv:
                    wm_ids = packet.get("watermark_item_ids") or []
                    ids_flag = f' --mark-seen-ids "{",".join(wm_ids)}"' if wm_ids else ""
                    lines.append(
                        f"> 結案精確水位線（不漏期間新收錄）：`--mark-seen-at \"{packet['max_item_updated_at']}\"{ids_flag}`"
                    )
                elif gap_cnt > 0 or packet.get("cursor_advance_blocked"):
                    lines.append(
                        f"> 游標保護提示：原增量水位線之後尚有 **{gap_cnt}** 筆未涵蓋於本輪的待讀項目，不提供共用游標推進指令；請改用 `--since-last` 由舊到新分批續讀。"
                    )
            lines.append("")

        # Layer A：全景分組表
        by_project = packet.get("by_project") or {}
        if by_project:
            lines.append("## Layer A：各專案關聯全景（30 秒總覽）")
            for pname in sorted(by_project, key=lambda k: (k == "通用／待歸類", k.lower())):
                entries = by_project[pname]
                lines.append(f"### {pname}（{len(entries)} 筆）")
                for e in entries[:8]:
                    flags = []
                    if e["fast_track"]:
                        flags.append("快車道")
                    if e.get("intent_lenses"):
                        flags.append("鏡頭:" + "+".join(INTENT_LENS_LABELS.get(lv, lv) for lv in e["intent_lenses"]))
                    if e["merged_update"]:
                        flags.append("歸併更新")
                    if e.get("sub_tools_count", 0) >= 2:
                        flags.append(f"合集{e['sub_tools_count']}項")
                    if e.get("followup_count", 0) >= 1:
                        flags.append(f"長文{e['followup_count']}條")
                    if e["roster_status"]:
                        flags.append("名冊:" + ",".join(e["roster_status"]))
                    flag_str = f" [{'｜'.join(flags)}]" if flags else ""
                    repo_str = f" (`{', '.join(e['repos'])}`)" if e["repos"] else ""
                    lines.append(f"- [{e['id']}] {e['title']}{repo_str}{flag_str}（分 {e['score']}）")
                if len(entries) > 8:
                    lines.append(f"- ...其餘 {len(entries) - 8} 筆略")
            lines.append("")

        # Layer B：Top N 強制深挖
        lines.append(f"## Layer B：建議深挖標的（最多 {packet['max_deep']} 項）")
        if not packet["deep_candidates"]:
            lines.append("- 本期無符合條件的外部競品或工具候選，無需硬產報告。")
        for idx, cand in enumerate(packet["deep_candidates"], 1):
            badge = " [快車道]" if cand["fast_track"] else ""
            merged = " [歸併新貼文]" if cand.get("merged_update") else ""
            lines.append(f"### {idx}. [{cand['id']}] {cand['title']}{badge}{merged}（分數 {cand['score']}）")
            lines.append(f"- 分類 / 時間：{cand['category']} | 建於 {cand['created_at']} / 動於 {cand.get('updated_at', cand['created_at'])}")
            lines.append(f"- 連結：{cand['url']}")
            if cand.get("intent_lenses"):
                lens_text = "、".join(INTENT_LENS_LABELS.get(lv, lv) for lv in cand["intent_lenses"])
                lines.append(f"- 關注角度鏡頭：{lens_text}")
            if cand["user_note"]:
                lines.append(f"- 使用者備註：{cand['user_note']}")
            if cand["matched_projects"]:
                p_str = "；".join(
                    f"{m['project']}（{', '.join(m['keywords'])}）" for m in cand["matched_projects"][:3]
                )
                lines.append(f"- 關聯我方專案：{p_str}")
            if cand["repos"]:
                repo_bits = []
                for r in cand["repos"]:
                    gh = packet["gh_verified"].get(r)
                    if gh and gh.get("ok"):
                        rel = f" / {gh['latest_release']}" if gh.get("latest_release") else ""
                        arch = " [已封存]" if gh.get("archived") else ""
                        repo_bits.append(
                            f"`{gh['repo']}` (★{gh['stars']}, {gh['license']}, push {gh['pushed_at']}{rel}{arch}, {gh['verified_on']} gh api)"
                        )
                    elif gh and not gh.get("ok"):
                        repo_bits.append(f"`{r}` (gh api 查詢失敗：{gh.get('error')})")
                    else:
                        repo_bits.append(f"`{r}`")
                lines.append("- 已驗 GitHub Repo（原文出現）：" + "；".join(repo_bits))
            if cand.get("inferred_repos"):
                lines.append(
                    "- 推斷待核實 Repo（僅見於摘要／引用，防錯掛汙染）："
                    + "、".join(f"`{r}`" for r in cand["inferred_repos"])
                )
            if cand.get("sub_tools"):
                lines.append(f"- 合集子工具清單（{len(cand['sub_tools'])} 項，不可只看首項）：" + "、".join(cand["sub_tools"]))
            if cand.get("followup_urls"):
                lines.append("- 原文／留言待追讀長文 URL：" + "；".join(cand["followup_urls"]))
            if cand["roster_matches"]:
                rm = "；".join(
                    f"{h['id']}{'[待核實]' if h.get('inferred') else ''} ({h['status']}: {h['reason'][:60]})"
                    for h in cand["roster_matches"]
                )
                lines.append(f"- 名冊查重命中：{rm}")
            lines.append(f"- 篩選依據：{'；'.join(cand['score_reasons'])}")
            lines.append(f"- 白話摘要：{cand['summary'][:200]}")
            lines.append("")

        if packet["overflow_candidates"]:
            lines.append("## 其餘候選（本期未列 Top N，Stage 1 可點名追挖）")
            for ov in packet["overflow_candidates"][:10]:
                extra_ov = []
                if ov.get("sub_tools"):
                    extra_ov.append(f"合集{len(ov['sub_tools'])}項")
                if ov.get("followup_urls"):
                    extra_ov.append(f"長文{len(ov['followup_urls'])}條")
                extra_ov_s = f"，{'／'.join(extra_ov)}" if extra_ov else ""
                lines.append(f"- [{ov['id']}] {ov['title']}（分數 {ov['score']}，repos: {', '.join(ov['repos']) or '無'}{extra_ov_s}）")
            lines.append("")

        if packet["filtered_out"]:
            lines.append(f"## 降噪濾除摘要（共 {len(packet['filtered_out'])} 筆，Stage 1 已完整列出供糾偏）")
            for fo in packet["filtered_out"][:8]:
                lines.append(f"- [{fo['id']}] {fo['title']} — {fo['reason']}")
            if len(packet["filtered_out"]) > 8:
                lines.append(f"- ...其餘 {len(packet['filtered_out']) - 8} 筆略")
            lines.append("")
    else:
        lines.append(f"# 範圍 C 即時單一專案對決包：{packet['normalized_repo'] or packet['raw_target']}")
        lines.append(f"- 產生時間：{packet['generated_at']}")
        if packet["user_note"]:
            lines.append(f"- 使用者提問：{packet['user_note']}")
        gh = packet.get("gh_verified")
        if isinstance(gh, dict):
            if gh.get("ok"):
                rel = f"｜最新 Release：{gh['latest_release']}" if gh.get("latest_release") else ""
                lines.append(
                    f"- 一手 GitHub 實測（{gh['verified_on']} gh api）：★{gh['stars']}｜授權 {gh['license']}｜最後 push {gh['pushed_at']}{rel}｜封存={gh['archived']}"
                )
                if gh.get("description"):
                    lines.append(f"- 官方簡介：{gh['description']}")
            else:
                lines.append(f"- GitHub 實測失敗：{gh.get('error')}")
        if packet.get("roster_match"):
            rm = packet["roster_match"]
            lines.append(
                f"- OmniKit 名冊查重：`{rm['id']}`（狀態 `{rm['status']}`，槽位 {rm['slots']}，原因：{rm['reason']}）"
            )
        if packet["matched_projects"]:
            p_str = "；".join(
                f"{m['project']}（{', '.join(m['keywords'])}）" for m in packet["matched_projects"]
            )
            lines.append(f"- 關聯我方專案：{p_str}")
        lines.append("")

    lines.append("## Stage 2 雙軌深度檢視與五選一處置協定（禁建 pending 墳場）")
    lines.append("對每一個深挖標的，執行 Agent 必須同時給出雙軌分析，禁止只以「專案規模／定位不同」直接否決而不拆解方法：")
    lines.append("- **軌 A：方法／架構解構（預設必答）**：(1) 問題定義 -> (2) 核心機制與工程取捨 -> (3) 映射到我方專案可借鑑處 -> (4) 最小可行切面；若含合集子工具或留言長文 URL，必須逐項展開或追讀全文。")
    lines.append("- **軌 B：工具／導入判定（涉及具體工具／Repo 時必答）**：")
    lines.append("  1. **一手原始碼驗證**：檢視實際程式碼／`SKILL.md`／tool schema，禁止只轉述貼文或 README 行銷文。")
    lines.append("  2. **防迎合反例**：至少列 1 條具體缺陷、平台限制（含 Windows 實況）或社群反例。")
    lines.append("  3. **改判條件**：明確寫出「什麼可檢驗的未來事實會推翻本結論」。")
    lines.append("  4. **五選一結案處置（必擇一，禁止留 pending）**：")
    for code, desc in FIVE_DISPOSITIONS:
        lines.append(f"     - `{code}`：{desc}")
    return "\n".join(lines) + "\n"


def run_selftest() -> int:
    """完全離線的自我驗證，確保過濾、快車道、動態關鍵詞、水位線、updated_at 歸併、去重與 target 模式皆正確。"""
    with tempfile.TemporaryDirectory(prefix="omnikit-scope-c-selftest-") as td:
        tmp = Path(td)
        db_path = tmp / "omnikeep.db"
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            CREATE TABLE items (
                id TEXT PRIMARY KEY, url TEXT, source_type TEXT, category_name TEXT,
                title_l1 TEXT, summary_l1 TEXT, tech_tags TEXT, is_starred INTEGER,
                is_read INTEGER, origin TEXT, user_note TEXT, agent_status TEXT,
                created_at TEXT, updated_at TEXT, deep_analysis TEXT
            );
            CREATE TABLE item_citations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, source_parent_id TEXT,
                target_name TEXT, target_canonical_url TEXT, mention_context TEXT
            );
        """)
        now_iso = datetime.now(UTC).isoformat(timespec="seconds")
        old_iso = "2026-01-01T00:00:00+00:00"
        rows = [
            ("i1", "https://threads.net/p/1", "web", "AI工具", "OpenSpec Skill Router",
             "自然語言自動路由 Skills", '["Claude","Skills"]', 1, 0, "manual", "#競品 OmniKit", "none", now_iso, now_iso, ""),
            ("i2", "https://github.com/bitbonsai/mcpvault", "web", "知識管理", "MCPVault Obsidian",
             "Obsidian Vault MCP 讀寫工具", '["Obsidian","MCP"]', 0, 0, "manual", "", "none", now_iso, now_iso, ""),
            ("i3", "https://example.com/food", "web", "美食", "台北拉麵清單",
             "週末吃拉麵推薦", '["生活"]', 0, 0, "manual", "下次去", "none", now_iso, now_iso, ""),
            ("i4", "https://github.com/acme/radar-item", "web", "AI工具", "雷達自動抓的",
             "不該被手動模式撈出", '["Agent"]', 0, 0, "radar", "", "none", now_iso, now_iso, ""),
            ("i5", "https://github.com/acme/old-rejected", "web", "AI工具", "曾被拒絕的代理",
             "以前拒絕過的 mcp skill 套件", '["MCP"]', 0, 0, "manual", "", "none", now_iso, now_iso, ""),
            ("i6", "https://github.com/tobi/qmd", "web", "搜尋", "QMD Hybrid Reranker",
             "Markdown 本地語意檢索與 Reranker", '["RAG","QMD"]', 1, 0, "manual", "", "none", now_iso, now_iso, ""),
            ("i7", "omnikeep://insight/ins_1", "insight", "Insight", "Agent 自己回寫的結論",
             "不該再進漏斗形成自我迎合", '["AgentInsight"]', 1, 0, "manual", "", "none", now_iso, now_iso, ""),
            ("i8_merged", "https://github.com/google-gemini/gemini-api-cli", "web", "Github", "gemini-api-cli",
             "舊卡片但今天歸併了新貼文", '["CLI"]', 0, 0, "manual", "", "none", old_iso, now_iso, ""),
        ]
        conn.executemany("INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        conn.execute(
            "INSERT INTO item_citations (source_parent_id, target_name, target_canonical_url, mention_context) VALUES (?,?,?,?)",
            ("i1", "OpenSpec", "https://github.com/Fission-AI/OpenSpec", "Skill Router"),
        )
        conn.commit()
        conn.close()

        data_dir = tmp / "data"
        (data_dir / "tools").mkdir(parents=True)
        (data_dir / "tools" / "old-rejected.yaml").write_text(
            "id: old-rejected\nname: Old Rejected\nstatus: rejected\nslots: [mcp]\n"
            "url: https://github.com/acme/old-rejected\nreason: Windows 閃退\n",
            encoding="utf-8",
        )
        status_dir = tmp / "status"
        (status_dir / "OmniKit").mkdir(parents=True)
        (status_dir / "OmniKit" / "NOW.md").write_text("# OmniKit — 目前狀態\n- 專案路徑：/tmp/OmniKit\n", encoding="utf-8")
        (status_dir / "OmniKeep").mkdir(parents=True)
        (status_dir / "OmniKeep" / "NOW.md").write_text("# OmniKeep：現在\n- 專案路徑：/tmp/OmniKeep\n", encoding="utf-8")
        (status_dir / "QuantDemo").mkdir(parents=True)
        (status_dir / "QuantDemo" / "NOW.md").write_text("# QuantDemo\n台股量化回測與選股系統\n", encoding="utf-8")

        items = fetch_recent_items(db_path, days=7, include_radar=False)
        assert {i["id"] for i in items} == {"i1", "i2", "i3", "i5", "i6", "i8_merged"}, "應納入歸併更新項並排除 radar/insight"

        roster = load_roster_tools(data_dir)
        projects = load_project_profiles(status_dir)
        qproj = next(p for p in projects if p["name"] == "QuantDemo")
        assert "mcpt" in qproj["keywords"], "應從 NOW.md 自動推導量化領域關鍵詞"

        fake_gh = lambda r: {"repo": r, "verified_on": "2026-11-28", "ok": True, "stars": 1234, "license": "MIT", "archived": False, "pushed_at": "2026-11-27", "latest_release": "v1.0.0", "description": "demo"}
        pkt = build_scan_packet(items, roster, projects, days=7, max_deep=3, verify_gh=True, gh_verifier=fake_gh)

        assert pkt["counts"]["deep_candidates"] == 3, "應嚴格截斷最多 3 項"
        assert [f["id"] for f in pkt["filtered_out"]] == ["i3"], "美食加一般備註仍應被濾除"
        assert pkt["deep_candidates"][0]["id"] == "i1", "明確 #競品 快車道應排第一"
        assert "Fission-AI/OpenSpec" in pkt["deep_candidates"][0]["repos"]
        assert len(pkt["all_items"]) == len(items), "Stage 1 應零隱藏呈現全量項目"
        assert len(pkt["watch_persona"]) == len(projects), "應動態合成各專案畫像"
        md_out = render_markdown(pkt)
        assert "Stage 1：全量收錄對焦清單" in md_out
        assert "Layer A：各專案關聯全景" in md_out
        assert "軌 A：方法／架構解構" in md_out

        # 新能力離線驗證：F1② 錯掛 repo 隔離、意圖鏡頭加權、合集子工具與留言長文抽取
        sample_rich = [
            {
                "id": "rich1",
                "url": "https://threads.net/p/rich1",
                "category_name": "AI",
                "title_l1": "合集與長文測試",
                "summary_l1": "介紹 3 款工具",
                "tech_tags": ["Agent"],
                "is_starred": 0,
                "user_note": "",
                "intent": "lens:method",
                "created_at": now_iso,
                "updated_at": now_iso,
                "content_raw": (
                    "No.01 AlphaTool（自動化分類）\n"
                    "No.02 BetaTool（長文索引）\n"
                    "留言完整文章：https://short.example.tw/skills-over-mcp\n"
                ),
                "citations": [{"name": "WrongGuess", "url": "https://github.com/wrong/guess-repo", "context": "LLM 猜測"}],
                "deep_analysis": "",
            },
        ]
        rich_pkt = build_scan_packet(sample_rich, roster, projects, days=7, max_deep=3, verify_gh=False)
        rc = rich_pkt["deep_candidates"][0]
        assert rc["verified_repos"] == [] and rc["inferred_repos"] == ["wrong/guess-repo"], "不可把 F1② 錯掛 repo 當已驗 repo"
        assert rc["intent_lenses"] == ["method"]
        assert rc["sub_tools"] == ["AlphaTool", "BetaTool"]
        assert rc["followup_urls"] == ["https://short.example.tw/skills-over-mcp"]

        # 水位線增量驗證
        cursor_p = tmp / "cursor.json"
        save_cursor(cursor_p, last_scan_at=now_iso, seen_ids=["i1", "i2"])
        cur_doc = load_cursor(cursor_p)
        assert cur_doc["last_scan_at"] == now_iso
        assert fetch_recent_items(db_path, since_iso=now_iso) == []
        # 同時間戳晚到項目：帶入 watermark_seen_ids 時必須撈出未見 ID 且不重複已見 ID
        save_cursor(
            cursor_p,
            last_scan_at=now_iso,
            seen_ids=["i1", "i2"],
            watermark_seen_ids=["i1", "i2", "i3", "i5", "i6", "i8_merged"],
        )
        assert fetch_recent_items(db_path, since_iso=now_iso, seen_ids=cursor_watermark_ids(load_cursor(cursor_p))) == []
        conn_late = sqlite3.connect(db_path)
        conn_late.execute(
            "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("000_late", "https://github.com/acme/late", "web", "AI工具", "同秒晚到",
             "同時間戳晚到不漏讀", '["Agent"]', 0, 0, "manual", "", "none", now_iso, now_iso, ""),
        )
        conn_late.commit()
        conn_late.close()
        late_rows = fetch_recent_items(db_path, since_iso=now_iso, seen_ids=cursor_watermark_ids(load_cursor(cursor_p)))
        assert [r["id"] for r in late_rows] == ["000_late"], "同時間戳晚到項目不可漏讀"

        t_pkt = build_target_packet(
            "https://github.com/acme/old-rejected",
            roster,
            projects,
            project_filter="OmniKit",
            note="確認這工具是否改好了",
            verify_gh=True,
            gh_verifier=fake_gh,
        )
        assert t_pkt["normalized_repo"] == "acme/old-rejected"
        assert t_pkt["roster_match"]["status"] == "rejected"
        assert "Windows 閃退" in render_markdown(t_pkt)

    print("SELFTEST PASS: competitor_watch.py（兩段式對焦、watch_persona、意圖鏡頭、防錯掛 Repo、合集展開、留言長文、水位線、target 模式）全部通過。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="OmniKit 範圍 C：外部競品與收錄交叉檢視漏斗")
    parser.add_argument("--selftest", action="store_true", help="執行離線自我測試（不碰真實資料庫與網路）")
    sub = parser.add_subparsers(dest="command")

    p_scan = sub.add_parser("scan", help="掃描 OmniKeep 手動收錄並產出全景＋Top N 檢視包")
    p_scan.add_argument("--days", type=int, default=7, help="回看天數（預設 7；若啟用 --since-last 且有水位線則優先用水位線）")
    p_scan.add_argument("--since-last", action="store_true", help="只掃描上次水位線之後新增或更新的收錄（無水位線時退回 --days）")
    p_scan.add_argument("--mark-seen", action="store_true", help="交付輸出成功後，把本批最大時間戳與同時間戳已交付 ID 寫入增量水位線")
    p_scan.add_argument("--mark-seen-at", default="", help="搭配或單獨使用：顯式指定要推進至的水位線 ISO 時間戳（例 Stage 1 的 max_item_updated_at）")
    p_scan.add_argument("--mark-seen-ids", default="", help="選填：搭配 --mark-seen-at 使用，以逗號分隔該時間戳已交付的項目 ID")
    p_scan.add_argument("--mark-seen-ids-file", type=Path, default=None, help="選填：搭配 --mark-seen-at 使用，從檔案讀入已交付項目 ID（JSON 陣列或逗號／換行分隔）")
    p_scan.add_argument("--batch-size", type=int, default=DEFAULT_SCAN_BATCH_SIZE, help=f"單批最多處理筆數（預設 {DEFAULT_SCAN_BATCH_SIZE}，超出者待下一輪續讀）")
    p_scan.add_argument("--cursor", type=Path, default=DEFAULT_CURSOR_PATH, help="增量水位線檔案路徑")
    p_scan.add_argument("--config", type=Path, default=DEFAULT_WATCH_CONFIG, help="個人擴充設定檔路徑（預設 ~/.omnikit/watch.yaml）")
    p_scan.add_argument("--max-deep", type=int, default=3, help="最多深挖幾項（預設 3，上限 5）")
    p_scan.add_argument("--db", default="", help="omnikeep.db 路徑（預設自動偵測）")
    p_scan.add_argument("--data", type=Path, default=ROOT / "data", help="OmniKit data/ 路徑")
    p_scan.add_argument("--status-dir", type=Path, default=DEFAULT_STATUS_DIR, help="狀態板 ~/.omnikit/status 路徑")
    p_scan.add_argument("--include-radar", action="store_true", help="也納入自動雷達項目（預設僅掃手動收錄）")
    p_scan.add_argument("--batch-auto", action="store_true", help="無人值守排程模式：略過 Stage 1 互動停等提示")
    p_scan.add_argument("--no-gh", action="store_true", help="不呼叫 gh api 查一手星數")
    p_scan.add_argument("--format", choices=["markdown", "json"], default="markdown")

    p_target = sub.add_parser("target", help="針對單一 GitHub URL 或 owner/repo 產出即時對決包")
    p_target.add_argument("target", help="GitHub URL 或 owner/repo")
    p_target.add_argument("--project", default="", help="指定要比對的我方專案名稱（如 OmniKit、OmniKeep）")
    p_target.add_argument("--note", default="", help="使用者提問或比較重點")
    p_target.add_argument("--config", type=Path, default=DEFAULT_WATCH_CONFIG, help="個人擴充設定檔路徑（預設 ~/.omnikit/watch.yaml）")
    p_target.add_argument("--data", type=Path, default=ROOT / "data", help="OmniKit data/ 路徑")
    p_target.add_argument("--status-dir", type=Path, default=DEFAULT_STATUS_DIR, help="狀態板 ~/.omnikit/status 路徑")
    p_target.add_argument("--no-gh", action="store_true", help="不呼叫 gh api")
    p_target.add_argument("--format", choices=["markdown", "json"], default="markdown")

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.selftest:
        return run_selftest()
    if not args.command:
        parser.print_help()
        return 2

    watch_cfg = load_watch_config(getattr(args, "config", DEFAULT_WATCH_CONFIG))
    roster = load_roster_tools(args.data)
    extra_dirs = [DEFAULT_LOCAL_STATUS_DIR] if args.status_dir == DEFAULT_STATUS_DIR else []
    projects = load_project_profiles(args.status_dir, extra_status_dirs=extra_dirs, watch_cfg=watch_cfg)

    pending_cursor_update: tuple[str, list[str], list[str]] | None = None
    if args.command == "scan":
        db_path = resolve_db_path(args.db, watch_cfg)
        if db_path is None:
            print("錯誤：找不到 omnikeep.db，請以 --db、環境變數 OMNIKEEP_DB 或 ~/.omnikit/watch.yaml 指定路徑。", file=sys.stderr)
            return 1
        since_iso = ""
        cursor_doc = load_cursor(args.cursor)
        prev_cursor_ts = str(cursor_doc.get("last_scan_at") or "").strip()
        prev_cursor_wm_ids = cursor_watermark_ids(cursor_doc) if prev_cursor_ts else None
        cursor_seen_ids: list[str] | None = None
        want_mark = bool(args.mark_seen or str(args.mark_seen_at or "").strip())
        if args.since_last and prev_cursor_ts:
            since_iso = prev_cursor_ts
            cursor_seen_ids = prev_cursor_wm_ids
        explicit_ts = str(args.mark_seen_at or "").strip()
        explicit_ids: list[str] = []
        if want_mark:
            explicit_ids = [s.strip() for s in str(args.mark_seen_ids or "").split(",") if s.strip()]
            ids_file = getattr(args, "mark_seen_ids_file", None)
            if ids_file is not None:
                raw_ids_txt = Path(ids_file).read_text(encoding="utf-8-sig").strip()
                if raw_ids_txt.startswith("["):
                    parsed_ids = json.loads(raw_ids_txt)
                    if not isinstance(parsed_ids, list):
                        raise ValueError("--mark-seen-ids-file 的 JSON 必須是字串陣列")
                    explicit_ids.extend(str(x).strip() for x in parsed_ids if str(x).strip())
                else:
                    explicit_ids.extend(s.strip() for s in re.split(r"[\s,]+", raw_ids_txt) if s.strip())
            explicit_ids = list(dict.fromkeys(explicit_ids))
        fetch_meta: dict[str, Any] = {}
        try:
            items = fetch_recent_items(
                db_path,
                days=args.days,
                include_radar=args.include_radar,
                since_iso=since_iso,
                seen_ids=cursor_seen_ids,
                limit=args.batch_size,
                oldest_first=True,
                meta=fetch_meta,
                cursor_guard_since=prev_cursor_ts,
                cursor_guard_seen_ids=prev_cursor_wm_ids,
                cursor_guard_target_ts=explicit_ts,
                cursor_guard_target_ids=explicit_ids if explicit_ts else None,
            )
        except sqlite3.OperationalError as exc:
            print(f"錯誤：無法唯讀開啟資料庫 {db_path}（{exc}）；若為 WAL 模式且服務已停止，請確認有目錄讀取權限或先啟動服務。", file=sys.stderr)
            return 1
        cursor_gap_items = int(fetch_meta.get("cursor_gap_items") or 0)
        cursor_advance_blocked = cursor_gap_items > 0
        packet = build_scan_packet(
            items,
            roster,
            projects,
            days=args.days,
            since_iso=since_iso,
            max_deep=args.max_deep,
            verify_gh=not args.no_gh,
            watch_cfg=watch_cfg,
            batch_auto=bool(args.batch_auto),
            has_more=bool(fetch_meta.get("has_more")),
            remaining_items=int(fetch_meta.get("remaining_items") or 0),
            ordered_oldest_first=bool(fetch_meta.get("oldest_first", True)),
            cursor_gap_items=cursor_gap_items,
            cursor_advance_blocked=cursor_advance_blocked,
        )
        if want_mark and cursor_advance_blocked:
            print(
                f"警告：偵測到原增量水位線之後尚有 {cursor_gap_items} 筆未涵蓋於本輪的待讀項目，已拒絕推進共用游標（請改用 --since-last 由舊到新分批續讀）。",
                file=sys.stderr,
            )
        elif want_mark:
            newest_ts = explicit_ts or str(packet.get("max_item_updated_at") or "").strip()
            if newest_ts:
                if explicit_ts:
                    # 手動結案必須以呼叫端明確交付的 ID 為準；未傳 --mark-seen-ids 時絕不拿當次重掃結果冒充原批 ID（避免吞掉互動期間晚到的同時間戳項目）
                    batch_wm_ids = explicit_ids
                else:
                    batch_wm_ids = list(packet.get("watermark_item_ids") or [])
                prev_ts = prev_cursor_ts
                if prev_ts and _same_instant(newest_ts, prev_ts):
                    merged_wm_ids = list(dict.fromkeys(cursor_watermark_ids(cursor_doc) + batch_wm_ids))
                elif prev_ts and not explicit_ts and _ts_sort_key(newest_ts) < _ts_sort_key(prev_ts):
                    newest_ts = prev_ts
                    merged_wm_ids = cursor_watermark_ids(cursor_doc)
                else:
                    merged_wm_ids = list(dict.fromkeys(batch_wm_ids))
                prev_ids = list(cursor_doc.get("seen_ids") or [])
                new_ids = (
                    explicit_ids
                    if explicit_ts
                    else [str(i.get("id")).strip() for i in items if str(i.get("id") or "").strip()]
                )
                pending_cursor_update = (newest_ts, prev_ids + new_ids, merged_wm_ids)
    elif args.command == "target":
        packet = build_target_packet(
            args.target,
            roster,
            projects,
            project_filter=args.project,
            note=args.note,
            verify_gh=not args.no_gh,
        )
    else:
        parser.print_help()
        return 2

    if args.format == "json":
        rendered = json.dumps(packet, ensure_ascii=False, indent=2)
    else:
        rendered = render_markdown(packet)
    sys.stdout.write(rendered + "\n")
    sys.stdout.flush()

    if pending_cursor_update is not None:
        newest_ts, next_seen_ids, next_wm_ids = pending_cursor_update
        save_cursor(
            args.cursor,
            last_scan_at=newest_ts,
            seen_ids=next_seen_ids,
            watermark_seen_ids=next_wm_ids,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
