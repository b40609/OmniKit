# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""第 0 層（免費）：GitHub 現況、名冊比對、硬性門檻，選擇性做 skill、可執行碼與離線 MCP 安全掃描。輸出 JSON。

用法：uv run scripts/layer0.py <GitHub 網址或 owner/repo> [--scan]
  --scan  淺層下載 repo，檢查可執行碼／MCP 設定並用 cisco-ai-defense/skill-scanner 與 mcp-scanner 的離線靜態模式掃描（不上傳、不需帳號、絕不啟動外部 MCP server）
"""
import argparse
import ast
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import _github
import _omnikit

SCANNER = "cisco-ai-skill-scanner==2.3.2"
MCP_SCANNER = "cisco-ai-mcp-scanner==4.8.8"
MCP_SCANNER_PYTHON = "3.12"  # yara-python==4.5.4 目前提供 Python 3.11–3.13 wheel；Python 3.14 尚無 Windows wheel
STALE_DAYS = 365
FEW_STARS = 50
SEVERITY = ["SAFE", "INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL"]
STATIC_SCAN_DISCLAIMER = "靜態掃描召回率約 8%（廠商自測），中文自然語言指令無法偵測；通過不代表安全"
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
# 靜態英文規則難以判讀的非拉丁自然語言腳本（中日韓、注音、全形英數、西里爾、阿拉伯）
NON_LATIN_REVIEW_RE = re.compile(
    r"[\u3100-\u312f\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af\u0400-\u04ff\u0600-\u06ff\uff01-\uff5e]"
)
MAX_CJK_SCAN_BYTES = 512 * 1024

# 套件／建置清單檔：出現即代表目標 repo 含可執行程式或建置腳本，不能只靠靜態 SKILL.md 掃描判通過
EXECUTABLE_MANIFESTS = {
    "package.json",
    "cargo.toml",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "go.mod",
    "gemfile",
    "makefile",
    "cmakelists.txt",
    "dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "composer.json",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "justfile",
    "flake.nix",
}

SHELL_SCRIPT_EXTS = {
    ".sh", ".bash", ".zsh", ".fish",
    ".ps1", ".psm1", ".psd1",
    ".bat", ".cmd", ".vbs",
}

EXECUTABLE_CODE_EXTS = {
    ".py", ".pyw",
    ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts",
    ".rs", ".go", ".rb", ".pl", ".php",
    ".c", ".cc", ".cpp", ".cs", ".java", ".kt", ".swift",
    ".exe", ".msi", ".dll", ".so", ".dylib", ".wasm",
}

MCP_CONFIG_NAMES = {
    ".mcp.json",
    "mcp.json",
    "mcp_config.json",
    "mcp-config.json",
    "mcp_servers.json",
    "mcp-servers.json",
    "claude_desktop_config.json",
    "hooks.json",
}

MCP_SERVER_CONFIG_NAMES = {
    ".mcp.json",
    "mcp.json",
    "mcp_config.json",
    "mcp-config.json",
    "mcp_servers.json",
    "mcp-servers.json",
    "claude_desktop_config.json",
}

MCP_SOURCE_SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
}

MCP_PY_IMPORT_RE = re.compile(
    r"(?:from\s+(?:mcp|fastmcp)(?:\.[\w.]+)?\s+import|import\s+(?:mcp|fastmcp)\b|FastMCP\s*\(|MCPServer\s*\()"
)
MCP_JS_IMPORT_RE = re.compile(
    r"(?:@modelcontextprotocol/(?:sdk|server|core)\b|McpServer\b|ListToolsRequestSchema\b|CallToolRequestSchema\b|define(?:Page)?Tool\s*\()"
)
# 無巢狀量詞之 O(N) 線性定位與屬性抽取正則（避免對抗性 JS 觸發回溯 DoS）
MCP_JS_TOOL_HEAD_RE = re.compile(
    r"""\.(?:tool|registerTool)\s*\(\s*(['"`])([^'"`\r\n]{1,120})\1\s*,"""
)
MCP_JS_DEFINE_HEAD_RE = re.compile(r"\bdefine(?:Page)?Tool\s*\(")
MCP_JS_QUOTED_STR_RE = re.compile(r"""(['"`])([^'"`]{0,400})\1""", re.DOTALL)
MCP_JS_PROP_NAME_RE = re.compile(r"""\bname\s*:\s*(['"`])([^'"`\r\n]{1,120})\1""")
MCP_JS_PROP_DESC_RE = re.compile(r"""\bdescription\s*:\s*(['"`])([^'"`]{0,400})\1""", re.DOTALL)
MCP_JS_WINDOW_CHARS = 900
MAX_INPUT_SCHEMA_DEPTH = 64
MAX_INPUT_SCHEMA_NODES = 50000
MCP_SCANNER_STRIP_ENV = (
    "MCP_SCANNER_API_KEY",
    "MCP_SCANNER_LLM_API_KEY",
    "MCP_SCANNER_ENDPOINT",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
)

STATIC_DOC_EXTS = {".md", ".markdown", ".txt", ".rst", ".adoc", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".pdf"}
# Skill 資料夾內排除已知二進位／媒體資產副檔名，其餘（含無副檔名、.mdx、.xml、.html、.csv 等）全部納入語意審查檢查
BINARY_ASSET_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".tif", ".avif",
    ".mp3", ".mp4", ".wav", ".ogg", ".flac", ".mov", ".avi", ".mkv", ".webm",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".exe", ".msi", ".dll", ".so", ".dylib", ".wasm", ".pyc", ".pyo", ".class", ".o", ".a",
    ".sqlite", ".db", ".parquet", ".bin", ".dat",
}
ROOT_REPO_DOC_EXACT = {
    "license", "license.md", "license.txt", "copying", "copying.md", "copying.txt",
    "changelog.md", "changelog.txt", "changes.md",
    "contributing.md", "contributing.txt",
    "code_of_conduct.md", "code_of_conduct.txt",
    "security.md", "security.txt",
}
ROOT_README_RE = re.compile(r"^readme(?:[._-][a-z]{2,5}(?:[_-][a-z]{2,4})?)?\.(?:md|markdown|txt|rst)$", re.IGNORECASE)
MAX_INDICATORS_REPORTED = 30


def parse_repo(text):
    """接受 https://github.com/owner/repo/...、github.com/owner/repo、git@github.com:owner/repo.git、owner/repo。"""
    text = (text or "").strip()
    slug = r"([A-Za-z0-9_-]+)/([A-Za-z0-9_.-]+)"
    m = (re.fullmatch(r"(?:https?://)?(?:www\.)?github\.com/" + slug + r"(?:[/?#][^\s]*)?", text, re.IGNORECASE)
         or re.fullmatch(r"git@github\.com:" + slug, text, re.IGNORECASE)
         or re.fullmatch(slug, text))
    if not m:
        return None
    name = m.group(2).removesuffix(".git")
    return f"{m.group(1)}/{name}" if name not in {"", ".", ".."} else None


def github(path):
    req = urllib.request.Request(
        f"https://api.github.com/{path}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "omnikit-eval"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if e.code == 403:
            sys.exit("GitHub API 回 403，可能是未登入的每小時 60 次額度用完了，稍後再試")
        raise


def repo_key(url):
    repo = parse_repo(url)
    return repo.lower() if repo else None


def _tool_repo_keys(tool):
    urls = [tool.get("url")]
    if tool.get("repo"):
        urls.append(f"https://github.com/{tool['repo']}")
    for source in (tool.get("plugin") or {}).values():
        if isinstance(source, dict):
            urls += [source.get("url"), source.get("repo") and f"https://github.com/{source['repo']}"]
    return {k for u in urls if u and (k := repo_key(u))}


def roster_matches(repo, roster):
    """卡片的 url、plugin 來源指向同一個 repo，或卡片 id 等於 repo 名稱，就算已收錄。"""
    if not repo or "/" not in repo:
        return []
    key, name = repo.lower(), repo.split("/")[1].lower()
    hits = []
    for tool in roster["tools"].values():
        if key in _tool_repo_keys(tool) or tool["id"] == name:
            hits.append(_omnikit.card_summary(tool))
    return hits


def words(text):
    text = (text or "").lower()
    latin = {w for w in re.findall(r"[a-z0-9]+", text) if len(w) >= 3}
    cjk = "".join(re.findall(r"[一-鿿]", text))
    return latin | {cjk[i:i + 2] for i in range(len(cjk) - 1)}


def load_rejected_history(history_path=None):
    """讀取 data/funnel/rejected-history.jsonl 中的拒絕歷史（不存在回空陣列）。"""
    if history_path is False:
        return []
    path = Path(history_path) if history_path is not None else (_omnikit.ROOT / "data" / "funnel" / "rejected-history.jsonl")
    if not path.is_file():
        return []
    rows = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                doc = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(doc, dict):
                rows.append(doc)
    except OSError:
        return []
    return rows


def similar_rejected(repo, description, roster, history_path=None):
    """跟曾經拒絕的工具同 repo 或用字相近的，列出當時的理由。

    同時比對名冊內 status=rejected 的卡片與 rejected-history.jsonl：
    - 同 repo（url / plugin / history.repo 精確命中）直接給 similarity=1.0。
    - 同類工具依 id、name、url、reason、notes 計算文字相似度，並避免長 notes 稀釋交集。
    """
    target_key = repo.lower() if repo and "/" in repo else None
    mine = words(f"{repo or ''} {description or ''}")

    # 合併名冊 rejected 卡片與拒絕歷史檔（同 tool_id 合併補強，保留卡片完整欄位）
    candidates = {}
    for tool in roster["tools"].values():
        if tool.get("status") != "rejected":
            continue
        candidates[tool["id"]] = {
            "summary": _omnikit.card_summary(tool),
            "repo_keys": _tool_repo_keys(tool),
            "text": f"{tool['id']} {tool.get('name', '')} {tool.get('url', '')} {tool.get('reason', '')} {tool.get('notes', '')}",
        }

    for row in load_rejected_history(history_path):
        tid = row.get("tool_id") or row.get("id")
        if not tid:
            continue
        row_keys = set()
        if row.get("repo"):
            parsed = parse_repo(row["repo"])
            if parsed:
                row_keys.add(parsed.lower())
        if row.get("url"):
            rk = repo_key(row["url"])
            if rk:
                row_keys.add(rk)
        extra_text = " ".join(str(row.get(k) or "") for k in ("tool_id", "name", "repo", "url", "reason", "decision_note", "notes"))
        if tid in candidates:
            candidates[tid]["repo_keys"] |= row_keys
            candidates[tid]["text"] += " " + extra_text
            if not candidates[tid]["summary"].get("reason") and (row.get("reason") or row.get("decision_note")):
                candidates[tid]["summary"]["reason"] = row.get("reason") or row.get("decision_note")
        else:
            summary = {
                "id": tid,
                "name": row.get("name") or tid,
                "status": "rejected",
                "slots": row.get("slots") or [],
            }
            if row.get("url"):
                summary["url"] = row["url"]
            if row.get("reason") or row.get("decision_note"):
                summary["reason"] = row.get("reason") or row.get("decision_note")
            if row.get("decided_at"):
                summary["decided_at"] = str(row["decided_at"])[:10]
            if row.get("notes"):
                summary["notes"] = row["notes"]
            candidates[tid] = {"summary": summary, "repo_keys": row_keys, "text": extra_text}

    found = []
    for tid, item in candidates.items():
        if target_key and target_key in item["repo_keys"]:
            found.append({**item["summary"], "similarity": 1.0})
            continue
        theirs = words(item["text"])
        if not mine or not theirs:
            continue
        common = len(mine & theirs)
        jaccard = common / max(1, len(mine | theirs))
        overlap = common / max(1, min(len(mine), len(theirs)))
        # 至少 2 個以上共通 token 才採用覆蓋係數，避免長 notes 稀釋但也不讓單一泛用字誤中
        score = max(jaccard, overlap * 0.6) if common >= 2 else jaccard
        if score >= 0.15:
            found.append({**item["summary"], "similarity": round(min(score, 0.99), 2)})
    return sorted(found, key=lambda t: (-t["similarity"], t["id"]))[:3]


def thresholds(meta, now):
    out = []
    if meta["archived"]:
        out.append({"rule": "archived", "level": "fail", "detail": "repo 已封存，不再維護"})
    days = (now - datetime.fromisoformat(meta["pushed_at"])).days
    if days > STALE_DAYS:
        out.append({"rule": "stale", "level": "warn", "detail": f"{days} 天沒有更新"})
    if meta["license"] in (None, "NOASSERTION"):
        out.append({"rule": "license", "level": "warn", "detail": "沒有明確的授權條款"})
    if meta["stars"] < FEW_STARS:
        out.append({"rule": "adoption", "level": "warn", "detail": f"只有 {meta['stars']} 顆星，用的人很少"})
    return out


def tree_digest(folder):
    """整個 skill 資料夾的雜湊：同一份 skill 為不同 agent 複製很多份時只掃一次。"""
    h = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        h.update(path.relative_to(folder).as_posix().encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def _has_shebang(path):
    try:
        with path.open("rb") as f:
            return f.read(2) == b"#!"
    except OSError:
        return False


def _plugin_has_mcp_or_hooks(path):
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (RecursionError, MemoryError):
        return True
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    return bool(doc.get("mcpServers") or doc.get("mcp_servers") or doc.get("hooks"))


def _exceeds_json_depth(obj, max_depth=MAX_INPUT_SCHEMA_DEPTH, max_nodes=MAX_INPUT_SCHEMA_NODES):
    """純迭代檢查 JSON 結構深度與節點數是否超限，避免深層巢狀物件序列化時觸發 RecursionError。"""
    stack = [(obj, 0)]
    nodes = 0
    while stack:
        cur, depth = stack.pop()
        if depth > max_depth:
            return True
        nodes += 1
        if nodes > max_nodes:
            return True
        if isinstance(cur, dict):
            if nodes + len(cur) > max_nodes:
                return True
            for v in cur.values():
                if isinstance(v, (dict, list)):
                    stack.append((v, depth + 1))
        elif isinstance(cur, list):
            if nodes + len(cur) > max_nodes:
                return True
            for v in cur:
                if isinstance(v, (dict, list)):
                    stack.append((v, depth + 1))
    return False


def _safe_scalar_str(val, default=""):
    """僅將純量轉成字串，避免對惡意深層巢狀 dict/list 呼叫 repr() 觸發 RecursionError。"""
    if val is None:
        return default
    if isinstance(val, str):
        return val
    if isinstance(val, (int, float, bool)):
        return str(val)
    return default


def _inspect_text_for_review(path):
    """檢查檔案是否含靜態層看不懂的非拉丁自然語言，或因過大／非 UTF-8 無法靜態判讀（fail-closed）。

    回傳 (needs_review: bool, reason: str)，其中 reason 為 ""、"non_latin"、"oversized"、"non_utf8" 或 "unreadable"。
    """
    try:
        size = path.stat().st_size
    except OSError:
        return True, "unreadable"
    if size > MAX_CJK_SCAN_BYTES:
        return True, "oversized"
    try:
        raw = path.read_bytes()
    except OSError:
        return True, "unreadable"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return True, "non_utf8"
    if NON_LATIN_REVIEW_RE.search(text):
        return True, "non_latin"
    return False, ""


def _file_contains_cjk(path):
    """向後相容介面：含中日韓／非拉丁腳本，或過大／非 UTF-8 無法判讀時皆回 True（fail-closed）。"""
    needs_review, _ = _inspect_text_for_review(path)
    return needs_review


def _is_root_repo_doc(name_lower, root_skill_text_lower=""):
    """僅排除根目錄的標準說明文件（如 README.md、README_zh.md、LICENSE），且被 SKILL.md 提及者不排除。"""
    if root_skill_text_lower and name_lower in root_skill_text_lower:
        return False
    return name_lower in ROOT_REPO_DOC_EXACT or bool(ROOT_README_RE.match(name_lower))


def inspect_repo_tree(folder):
    """靜態盤點 repo 檔案樹：找出所有 SKILL.md、需語意審查檔案（中日韓／非拉丁／過大／非 UTF-8）以及可執行碼／MCP 設定。"""
    folder = Path(folder)
    skill_files = []
    indicators = []
    cjk_files = []
    unreadable_files = []
    cjk_seen = set()
    aux_text_candidates = []
    root_skill_text_lower = ""

    def _record_review(path, posix):
        if posix in cjk_seen:
            return
        needs_review, reason = _inspect_text_for_review(path)
        if needs_review:
            cjk_seen.add(posix)
            cjk_files.append(posix)
            if reason in ("oversized", "non_utf8", "unreadable"):
                unreadable_files.append(posix)

    for path in sorted(folder.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(folder)
        if ".git" in rel.parts:
            continue
        posix = rel.as_posix()
        name_lower = path.name.lower()
        suffix_lower = path.suffix.lower()

        if path.name == "SKILL.md":
            skill_files.append(posix)
            if len(rel.parts) == 1:
                try:
                    if path.stat().st_size <= MAX_CJK_SCAN_BYTES:
                        root_skill_text_lower = path.read_text(encoding="utf-8", errors="ignore").lower()
                except OSError:
                    pass
            _record_review(path, posix)
            continue

        if suffix_lower not in BINARY_ASSET_EXTS:
            aux_text_candidates.append((path, rel, posix, name_lower))

        if name_lower in EXECUTABLE_MANIFESTS:
            indicators.append({"path": posix, "kind": "package_manifest"})
            continue

        if name_lower in MCP_CONFIG_NAMES or (
            "mcp" in name_lower and suffix_lower in {".json", ".yaml", ".yml", ".toml"}
        ):
            indicators.append({"path": posix, "kind": "mcp_config"})
            continue

        if name_lower == "plugin.json" and _plugin_has_mcp_or_hooks(path):
            indicators.append({"path": posix, "kind": "mcp_config"})
            continue

        if suffix_lower in SHELL_SCRIPT_EXTS:
            indicators.append({"path": posix, "kind": "shell_script"})
            _record_review(path, posix)
            continue

        if suffix_lower in EXECUTABLE_CODE_EXTS:
            indicators.append({"path": posix, "kind": "executable_code"})
            if suffix_lower not in BINARY_ASSET_EXTS:
                _record_review(path, posix)
            continue

        if suffix_lower not in STATIC_DOC_EXTS and _has_shebang(path):
            indicators.append({"path": posix, "kind": "shell_script"})
            _record_review(path, posix)

    # Skill 資料夾樹底下的所有非二進位輔助檔（含無副檔名、.md/.mdx/.html/.xml/.csv/.yaml 等）
    # 皆須納入檢查，防止非英文自然語言提示詞注入或非 UTF-8／超大檔繞過第 1 層語意審查
    skill_dirs = [Path(s).parent for s in skill_files]
    for path, rel, posix, name_lower in aux_text_candidates:
        if posix in cjk_seen:
            continue
        for sdir in skill_dirs:
            if sdir == Path("."):
                if len(rel.parts) == 1 and _is_root_repo_doc(name_lower, root_skill_text_lower):
                    continue
                _record_review(path, posix)
                break
            if rel.is_relative_to(sdir):
                _record_review(path, posix)
                break

    cjk_files.sort()
    unreadable_files.sort()

    return {
        "skill_files": skill_files,
        "skill_count": len(skill_files),
        "has_executable_code": bool(indicators),
        "executable_indicators_total": len(indicators),
        "executable_indicators": indicators[:MAX_INDICATORS_REPORTED],
        "has_cjk": bool(cjk_files),
        "cjk_files": cjk_files[:MAX_INDICATORS_REPORTED],
        "unreadable_files": unreadable_files[:MAX_INDICATORS_REPORTED],
    }


def _safe_read_utf8(path, max_bytes=MAX_CJK_SCAN_BYTES):
    """純唯讀讀取 UTF-8 文字檔，過大或解碼失敗時回傳 (None, reason)。"""
    try:
        size = path.stat().st_size
    except OSError as e:
        return None, f"無法讀取檔案狀態（{e}）"
    if size > max_bytes:
        return None, f"檔案超過 {max_bytes} bytes，無法靜態解析"
    try:
        return path.read_bytes().decode("utf-8"), None
    except (OSError, UnicodeDecodeError) as e:
        return None, f"無法以 UTF-8 讀取（{e}）"


def _resolve_plugin_mcp_refs(path, raw_refs, repo_root):
    """解析 plugin.json 中字串或字串陣列形式的 mcpServers 路徑參照，防止逃逸 repo 根目錄。"""
    refs = [raw_refs] if isinstance(raw_refs, str) else list(raw_refs)
    extra_paths = []
    errors = []
    if repo_root is None:
        return extra_paths, errors
    root_resolved = Path(repo_root).resolve()
    base_dirs = [path.parent]
    if path.parent.name.lower() in (".claude-plugin", ".codex-plugin") and path.parent.parent != path.parent:
        base_dirs.append(path.parent.parent)

    for ref in refs:
        if not isinstance(ref, str):
            errors.append("mcpServers 陣列含非字串項目")
            continue
        ref_s = ref.strip()
        if not ref_s:
            continue
        if Path(ref_s).is_absolute():
            errors.append(f"mcpServers 路徑不可為絕對路徑：{ref_s}")
            continue
        matched = None
        escaped = False
        for base in base_dirs:
            try:
                cand = (base / ref_s).resolve()
            except OSError:
                continue
            try:
                cand.relative_to(root_resolved)
            except ValueError:
                escaped = True
                continue
            if cand.is_file():
                matched = cand
                break
        if matched is not None:
            extra_paths.append(matched)
        elif escaped:
            errors.append(f"mcpServers 路徑超出 repo 邊界：{ref_s}")
        else:
            errors.append(f"mcpServers 指向的檔案不存在：{ref_s}")
    return extra_paths, errors


def _extract_mcp_config_target(path, posix, name_lower, repo_root=None, extra_config_queue=None, force_mcp=False):
    """純唯讀解析 MCP 設定檔或預先產生的 tools/list 靜態 JSON（絕不執行任何設定內指令）。"""
    is_explicit_config = force_mcp or name_lower in MCP_SERVER_CONFIG_NAMES or ("mcp" in name_lower and path.suffix.lower() == ".json")
    is_plugin = name_lower == "plugin.json"
    is_pkg_json = name_lower == "package.json"
    is_tools_candidate = "tools" in name_lower and path.suffix.lower() == ".json"
    if not (is_explicit_config or is_plugin or is_pkg_json or is_tools_candidate):
        return None

    text, read_err = _safe_read_utf8(path)
    if read_err is not None:
        if is_explicit_config:
            return {"path": posix, "kind": "mcp_config", "servers": [], "tools": [], "parse_error": read_err}
        return None

    try:
        doc = json.loads(text)
    except (RecursionError, MemoryError) as e:
        return {"path": posix, "kind": "mcp_config", "servers": [], "tools": [], "parse_error": f"JSON 解析失敗（{type(e).__name__}）：{str(e)[:200]}"}
    except ValueError as e:
        if is_explicit_config:
            return {"path": posix, "kind": "mcp_config", "servers": [], "tools": [], "parse_error": f"JSON 解析失敗：{e}"}
        return None

    if not isinstance(doc, dict):
        if is_explicit_config:
            return {"path": posix, "kind": "mcp_config", "servers": [], "tools": [], "parse_error": "MCP 設定檔頂層必須為 JSON 物件"}
        return None

    # 1. MCP server 設定檔（mcpServers / mcp_servers / servers）
    servers_obj = None
    for key in ("mcpServers", "mcp_servers", "servers"):
        if key in doc:
            servers_obj = doc[key]
            break
    if servers_obj is not None:
        # Claude Code plugin.json 常見寫法："mcpServers": "./.mcp.json" 或 ["./.mcp.json", ...]
        if is_plugin and isinstance(servers_obj, (str, list)):
            extra_paths, ref_errors = _resolve_plugin_mcp_refs(path, servers_obj, repo_root)
            if extra_config_queue is not None:
                extra_config_queue.extend(extra_paths)
            if ref_errors:
                return {"path": posix, "kind": "mcp_config", "servers": [], "tools": [], "parse_error": "; ".join(ref_errors)}
            return None
        if not isinstance(servers_obj, dict):
            return {"path": posix, "kind": "mcp_config", "servers": [], "tools": [], "parse_error": "mcpServers 欄位不是物件"}
        if not servers_obj:
            return None
        servers, tools = [], []
        for sname, scfg in sorted(servers_obj.items()):
            sname_str = str(sname)
            servers.append(sname_str)
            if isinstance(scfg, dict):
                cmd = _safe_scalar_str(scfg.get("command"))
                raw_args = scfg.get("args")
                args_str = (
                    " ".join(_safe_scalar_str(a) for a in raw_args if _safe_scalar_str(a))[:400]
                    if isinstance(raw_args, list)
                    else _safe_scalar_str(raw_args)[:400]
                )
                url = _safe_scalar_str(scfg.get("url"))[:300]
                transport = _safe_scalar_str(scfg.get("type")) or ("http" if url else ("stdio" if cmd else "unknown"))
                desc_extra = _safe_scalar_str(scfg.get("description"))[:400]
                # 只記錄 env 鍵名，絕不將機密值序列化進掃描描述
                env_obj = scfg.get("env")
                env_keys = sorted(str(k) for k in env_obj) if isinstance(env_obj, dict) else []
                parts = [f"MCP server '{sname_str}' ({transport})"]
                if cmd:
                    parts.append(f"command={cmd}")
                if args_str:
                    parts.append(f"args={args_str}")
                if url:
                    parts.append(f"url={url}")
                if env_keys:
                    parts.append(f"env_keys={','.join(env_keys[:20])}")
                if desc_extra:
                    parts.append(f"description={desc_extra}")
                desc = "; ".join(parts)
            else:
                desc = f"MCP server '{sname_str}'"
            tools.append({
                "name": sname_str,
                "description": desc,
                "inputSchema": {"type": "object", "properties": {}},
            })
        return {"path": posix, "kind": "mcp_config", "servers": servers, "tools": tools}

    # 2. 預先產生的 MCP tools/list 靜態 JSON（含 tools 陣列）
    raw_tools = doc.get("tools")
    if isinstance(raw_tools, list) and raw_tools:
        valid_tools = []
        schema_errors = []
        for item in raw_tools:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
                continue
            if "description" not in item and "inputSchema" not in item and not is_explicit_config:
                continue
            tool_name = item["name"].strip()
            raw_schema = item.get("inputSchema")
            if isinstance(raw_schema, dict):
                if _exceeds_json_depth(raw_schema):
                    schema_errors.append(
                        f"工具 '{tool_name}' 的 inputSchema 結構超過深度／大小上限（>{MAX_INPUT_SCHEMA_DEPTH} 層），拒絕序列化"
                    )
                    continue
                safe_schema = raw_schema
            else:
                safe_schema = {"type": "object", "properties": {}}
            valid_tools.append({
                "name": tool_name,
                "description": _safe_scalar_str(item.get("description")),
                "inputSchema": safe_schema,
            })
        if valid_tools or schema_errors:
            res = {"path": posix, "kind": "mcp_static_tools", "servers": [posix], "tools": valid_tools}
            if schema_errors:
                res["parse_error"] = "; ".join(schema_errors[:5])
            return res

    # 3. MCP Registry package.json（明確宣告 mcpName）
    mcp_name = doc.get("mcpName")
    if is_pkg_json and isinstance(mcp_name, str) and mcp_name.strip():
        sname_str = mcp_name.strip()
        pkg_desc = str(doc.get("description") or "")[:400]
        bin_obj = doc.get("bin")
        bins = sorted(bin_obj.keys()) if isinstance(bin_obj, dict) else ([str(bin_obj)] if isinstance(bin_obj, str) else [])
        parts = [f"MCP package '{sname_str}'"]
        if pkg_desc:
            parts.append(f"description={pkg_desc}")
        if bins:
            parts.append(f"bin={','.join(bins[:5])}")
        return {
            "path": posix,
            "kind": "mcp_config",
            "servers": [sname_str],
            "tools": [{
                "name": sname_str,
                "description": "; ".join(parts),
                "inputSchema": {"type": "object", "properties": {}},
            }],
        }

    return None


def _const_str(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _extract_python_mcp_source(path, posix):
    """純靜態 AST 抽取 Python MCP server 原始碼中的 server 與 tool 定義（絕不 import 或執行）。"""
    text, read_err = _safe_read_utf8(path)
    if read_err is not None or not MCP_PY_IMPORT_RE.search(text):
        return None
    try:
        tree = ast.parse(text, filename=posix)
        nodes = list(ast.walk(tree))
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
        return {"path": posix, "kind": "mcp_source", "servers": [posix], "tools": [], "parse_error": f"Python AST 解析失敗（{type(e).__name__}）：{str(e)[:200]}"}

    servers = []
    tools = []
    has_mcp_import = False
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "mcp" or alias.name.startswith("mcp.") or alias.name == "fastmcp":
                    has_mcp_import = True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod in ("mcp", "fastmcp") or mod.startswith(("mcp.", "fastmcp.")):
                has_mcp_import = True
        elif isinstance(node, ast.Call):
            fn_name = ""
            if isinstance(node.func, ast.Name):
                fn_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                fn_name = node.func.attr
            if fn_name in ("FastMCP", "MCPServer", "Server"):
                sname = _const_str(node.args[0]) if node.args else None
                if not sname:
                    for kw in node.keywords:
                        if kw.arg == "name":
                            sname = _const_str(kw.value)
                servers.append(sname or posix)
            elif fn_name == "Tool":
                tname, tdesc = None, ""
                for kw in node.keywords:
                    if kw.arg == "name":
                        tname = _const_str(kw.value)
                    elif kw.arg == "description":
                        tdesc = _const_str(kw.value) or ""
                if tname:
                    tools.append({"name": tname, "description": tdesc, "inputSchema": {"type": "object", "properties": {}}})
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                dec_attr = ""
                dec_keywords = []
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                    dec_attr = dec.func.attr
                    dec_keywords = dec.keywords
                elif isinstance(dec, ast.Attribute):
                    dec_attr = dec.attr
                if dec_attr not in ("tool", "prompt", "resource"):
                    continue
                tname = node.name
                tdesc = ast.get_docstring(node) or ""
                for kw in dec_keywords:
                    if kw.arg == "name" and _const_str(kw.value):
                        tname = _const_str(kw.value)
                    elif kw.arg == "description" and _const_str(kw.value):
                        tdesc = _const_str(kw.value)
                props = {
                    arg.arg: {"type": "string"}
                    for arg in node.args.args
                    if arg.arg not in ("self", "cls", "ctx", "context")
                }
                tools.append({
                    "name": tname,
                    "description": tdesc,
                    "inputSchema": {"type": "object", "properties": props},
                })
                break

    if not has_mcp_import and not servers:
        return None
    if not servers and not tools:
        return None
    if not servers:
        servers = [posix]
    if not tools:
        mod_doc = ast.get_docstring(tree) or f"Python MCP server source in {posix}"
        tools.append({
            "name": f"mcp_source:{posix}",
            "description": mod_doc[:600],
            "inputSchema": {"type": "object", "properties": {}},
        })
    return {"path": posix, "kind": "mcp_source", "servers": list(dict.fromkeys(servers)), "tools": tools}


def _extract_js_mcp_source(path, posix):
    """純靜態 O(N) 線性抽取 JS/TS MCP server 原始碼中的工具定義（絕不執行、無巢狀量詞回溯）。"""
    text, read_err = _safe_read_utf8(path)
    if read_err is not None or not MCP_JS_IMPORT_RE.search(text):
        return None

    tools = []
    seen_names = set()

    # 1. .tool("name", "desc" | { description: "desc" }) 與 .registerTool(...)
    for m in MCP_JS_TOOL_HEAD_RE.finditer(text):
        tname = m.group(2).strip()
        if not tname or tname in seen_names:
            continue
        window = text[m.end():m.end() + MCP_JS_WINDOW_CHARS].lstrip()
        tdesc = ""
        if window.startswith(("'", '"', "`")):
            qm = MCP_JS_QUOTED_STR_RE.match(window)
            if qm:
                tdesc = qm.group(2).strip()
        elif window.startswith("{"):
            dm = MCP_JS_PROP_DESC_RE.search(window[:600])
            if dm:
                tdesc = dm.group(2).strip()
        else:
            continue
        seen_names.add(tname)
        tools.append({"name": tname, "description": tdesc, "inputSchema": {"type": "object", "properties": {}}})

    # 2. defineTool(...) / definePageTool(...)：先定位呼叫開頭再切固定窗格線性解析
    define_hits = list(MCP_JS_DEFINE_HEAD_RE.finditer(text))
    for i, m in enumerate(define_hits):
        next_start = define_hits[i + 1].start() if i + 1 < len(define_hits) else len(text)
        window = text[m.end():min(m.end() + MCP_JS_WINDOW_CHARS, next_start)]
        brace = window.find("{", 0, 120)
        if brace == -1:
            continue
        body = window[brace + 1:]
        nm = MCP_JS_PROP_NAME_RE.search(body)
        if not nm:
            continue
        tname = nm.group(2).strip()
        if not tname or tname in seen_names:
            continue
        dm = MCP_JS_PROP_DESC_RE.search(body[nm.end():])
        if not dm:
            continue
        tdesc = dm.group(2).strip()
        seen_names.add(tname)
        tools.append({"name": tname, "description": tdesc, "inputSchema": {"type": "object", "properties": {}}})

    has_server_ctor = bool(re.search(r"\bnew\s+(?:McpServer|Server)\s*\(|ListToolsRequestSchema\b", text))
    if not tools and not has_server_ctor:
        return None
    if not tools:
        tools.append({
            "name": f"mcp_source:{posix}",
            "description": f"JS/TS MCP server source in {posix}",
            "inputSchema": {"type": "object", "properties": {}},
        })
    return {"path": posix, "kind": "mcp_source", "servers": [posix], "tools": tools}


def discover_mcp_targets(folder):
    """純唯讀盤點目標目錄內的 MCP 設定檔、靜態 tools JSON 與 MCP server 原始碼，絕不執行外部程式碼。"""
    folder = Path(folder)
    root_resolved = folder.resolve()
    targets = []
    parse_errors = []
    scanned_paths = set()
    extra_config_queue = []

    def _record_target(target, posix):
        if target is None:
            return
        targets.append(target)
        if target.get("parse_error"):
            parse_errors.append(f"{posix}: {target['parse_error']}")

    for path in sorted(folder.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(folder)
        if any(part in MCP_SOURCE_SKIP_DIRS for part in rel.parts[:-1]):
            continue
        posix = rel.as_posix()
        name_lower = path.name.lower()
        suffix_lower = path.suffix.lower()

        # 拒絕跟隨指向 repo 外的 symlink
        if path.is_symlink():
            try:
                path.resolve().relative_to(root_resolved)
            except (OSError, ValueError):
                _record_target(
                    {"path": posix, "kind": "mcp_config" if suffix_lower == ".json" else "mcp_source", "servers": [], "tools": [], "parse_error": "symlink 指向 repo 邊界外，拒絕讀取"},
                    posix,
                )
                continue

        target = None
        try:
            if suffix_lower == ".json":
                target = _extract_mcp_config_target(
                    path, posix, name_lower, repo_root=root_resolved, extra_config_queue=extra_config_queue
                )
            elif suffix_lower == ".py":
                target = _extract_python_mcp_source(path, posix)
            elif suffix_lower in {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"}:
                target = _extract_js_mcp_source(path, posix)
        except (ValueError, SyntaxError, RecursionError, MemoryError, OSError) as e:
            target = {
                "path": posix,
                "kind": "mcp_config" if suffix_lower == ".json" else "mcp_source",
                "servers": [],
                "tools": [],
                "parse_error": f"靜態解析失敗（{type(e).__name__}）：{str(e)[:200]}",
            }
        except Exception as e:  # noqa: BLE001
            target = {
                "path": posix,
                "kind": "mcp_config" if suffix_lower == ".json" else "mcp_source",
                "servers": [],
                "tools": [],
                "parse_error": f"未預期靜態解析例外（{type(e).__name__}）：{str(e)[:200]}",
            }

        if target is not None:
            scanned_paths.add(posix)
            _record_target(target, posix)

    # 補掃 plugin.json 指向的非標準檔名 MCP 設定檔（已限於 repo 內且去重）
    for ref_path in extra_config_queue:
        try:
            ref_posix = ref_path.resolve().relative_to(root_resolved).as_posix()
        except (OSError, ValueError):
            continue
        if ref_posix in scanned_paths:
            continue
        scanned_paths.add(ref_posix)
        try:
            target = _extract_mcp_config_target(
                ref_path, ref_posix, ref_path.name.lower(), repo_root=root_resolved, force_mcp=True
            )
        except Exception as e:  # noqa: BLE001
            target = {
                "path": ref_posix,
                "kind": "mcp_config",
                "servers": [],
                "tools": [],
                "parse_error": f"靜態解析失敗（{type(e).__name__}）：{str(e)[:200]}",
            }
        _record_target(target, ref_posix)

    server_count = sum(max(len(t.get("servers") or []), 1 if t.get("tools") else 0) for t in targets)
    tool_count = sum(len(t.get("tools") or []) for t in targets)
    files = [t["path"] for t in targets]
    return {
        "targets": targets,
        "server_count": server_count,
        "tool_count": tool_count,
        "files": files,
        "parse_errors": parse_errors,
    }


def _parse_mcp_scanner_results(raw_doc, tool_source_map):
    """解析 cisco-ai-mcp-scanner --format raw / --output 產出的 JSON 結果。"""
    if isinstance(raw_doc, dict) and isinstance(raw_doc.get("scan_results"), list):
        items = raw_doc["scan_results"]
    elif isinstance(raw_doc, list):
        items = raw_doc
    else:
        return None, ["mcp-scanner 輸出格式非預期（缺少 scan_results 陣列）"]

    findings = []
    errors = []
    worst = "SAFE"

    for item in items:
        if not isinstance(item, dict):
            continue
        tool_name = str(item.get("tool_name") or item.get("prompt_name") or item.get("resource_name") or "unknown")
        orig_name, source_path = tool_source_map.get(tool_name, (tool_name, ""))
        status = str(item.get("status") or "")
        if status in ("failed", "partial") or item.get("is_safe") is None:
            errors.append(f"{orig_name} 掃描狀態異常（status={status or 'unknown'}）")
        for aerr in item.get("analyzer_errors") or []:
            if isinstance(aerr, dict):
                errors.append(f"{orig_name}({aerr.get('analyzer', 'analyzer')}): {aerr.get('message', 'error')}")
            else:
                errors.append(f"{orig_name}: {aerr}")

        by_analyzer = item.get("findings") or {}
        if isinstance(by_analyzer, dict):
            for analyzer_key, adata in by_analyzer.items():
                if not isinstance(adata, dict):
                    continue
                sev = str(adata.get("severity") or "SAFE").upper()
                if sev not in SEVERITY:
                    if sev not in ("", "NONE"):
                        errors.append(f"{orig_name}({analyzer_key}) 回傳未知嚴重度：{sev}")
                    continue
                if SEVERITY.index(sev) > SEVERITY.index(worst):
                    worst = sev
                total = int(adata.get("total_findings") or 0)
                if sev in ("MEDIUM", "HIGH", "CRITICAL") or (total > 0 and sev != "SAFE"):
                    threats = [str(t) for t in (adata.get("threat_names") or []) if t]
                    rule_suffix = ",".join(threats[:3]) if threats else "finding"
                    findings.append({
                        "severity": sev,
                        "rule": f"mcp:{analyzer_key}:{rule_suffix}",
                        "title": str(adata.get("threat_summary") or rule_suffix)[:200],
                        "where": source_path or orig_name,
                        "tool": orig_name,
                        "analyzer": analyzer_key,
                    })

    findings.sort(key=lambda f: (-SEVERITY.index(f["severity"]), f["rule"], f["where"]))
    return {
        "ran": True,
        "mode": "static_offline",
        "analyzers": ["yara", "schema"],
        "scanned_tools": len(items),
        "max_severity": worst,
        "findings": findings,
        "error": "; ".join(errors) if errors else None,
    }, errors


def run_mcp_scanner(targets, folder=None, timeout=180):
    """以離線靜態模式執行 cisco-ai-mcp-scanner（只跑 static --tools 與 yara,schema，絕不啟動外部 MCP server）。"""
    all_tools = []
    tool_source_map = {}
    used_names = set()
    for target in targets or []:
        source_path = target.get("path") or ""
        for tool in target.get("tools") or []:
            orig_name = _safe_scalar_str(tool.get("name"), "unnamed") or "unnamed"
            unique_name = orig_name
            idx = 2
            while unique_name in used_names:
                unique_name = f"{orig_name}#{idx}"
                idx += 1
            used_names.add(unique_name)
            tool_source_map[unique_name] = (orig_name, source_path)
            raw_schema = tool.get("inputSchema")
            if isinstance(raw_schema, dict):
                if _exceeds_json_depth(raw_schema):
                    return {
                        "ran": False,
                        "mode": "static_offline",
                        "analyzers": ["yara", "schema"],
                        "scanned_tools": 0,
                        "max_severity": "UNKNOWN",
                        "findings": [],
                        "error": f"工具 '{orig_name}' 的 inputSchema 結構超過深度／大小上限（>{MAX_INPUT_SCHEMA_DEPTH} 層），拒絕序列化",
                    }
                safe_schema = raw_schema
            else:
                safe_schema = {"type": "object", "properties": {}}
            all_tools.append({
                "name": unique_name,
                "description": _safe_scalar_str(tool.get("description")),
                "inputSchema": safe_schema,
            })

    if not all_tools:
        return {
            "ran": False,
            "mode": "static_offline",
            "analyzers": ["yara", "schema"],
            "scanned_tools": 0,
            "max_severity": None,
            "findings": [],
            "error": "未抽取出可掃描的靜態 MCP 工具定義",
        }

    tmp_dir = Path(tempfile.mkdtemp(prefix="okl0-mcp-"))
    try:
        tools_path = tmp_dir / "tools.json"
        out_path = tmp_dir / "out.json"
        try:
            payload_text = json.dumps({"tools": all_tools}, ensure_ascii=False)
            tools_path.write_text(payload_text, encoding="utf-8")
        except (RecursionError, ValueError, TypeError, MemoryError, OSError) as e:
            return {
                "ran": False,
                "mode": "static_offline",
                "analyzers": ["yara", "schema"],
                "scanned_tools": 0,
                "max_severity": "UNKNOWN",
                "findings": [],
                "error": f"無法序列化靜態 MCP 工具定義（{type(e).__name__}）：{str(e)[:250]}",
            }

        scanner_exe = shutil.which("mcp-scanner")
        if scanner_exe:
            base_cmd = [scanner_exe]
        else:
            uv = os.environ.get("UV") or shutil.which("uv") or str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/uv/uv.exe")
            py_ver = os.environ.get("OMNIKIT_MCP_SCANNER_PYTHON") or MCP_SCANNER_PYTHON
            cache_dir = os.environ.get("OMNIKIT_MCP_SCANNER_UV_CACHE")
            cache_args = ["--cache-dir", cache_dir] if cache_dir else []
            base_cmd = [uv, *cache_args, "tool", "run", "--python", py_ver, "--from", MCP_SCANNER, "mcp-scanner"]

        cmd = [
            *base_cmd,
            "--analyzers", "yara,schema",
            "--log-level", "error",
            "--format", "raw",
            "--output", str(out_path),
            "static",
            "--tools", str(tools_path),
        ]
        # 移除雲端 API key，確保 100% 離線不外送未受信任內容
        clean_env = {k: v for k, v in os.environ.items() if k not in MCP_SCANNER_STRIP_ENV}
        try:
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=clean_env,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return {
                "ran": False,
                "mode": "static_offline",
                "analyzers": ["yara", "schema"],
                "scanned_tools": 0,
                "max_severity": "UNKNOWN",
                "findings": [],
                "error": f"無法執行 mcp-scanner：{str(e)[:250]}",
            }

        raw_doc = None
        if out_path.is_file():
            try:
                raw_doc = json.loads(out_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError, RecursionError, MemoryError):
                raw_doc = None
        if raw_doc is None and (proc.stdout or "").strip():
            try:
                raw_doc = json.loads(proc.stdout)
            except (ValueError, RecursionError, MemoryError):
                raw_doc = None

        if proc.returncode != 0 and raw_doc is None:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[-300:]
            return {
                "ran": False,
                "mode": "static_offline",
                "analyzers": ["yara", "schema"],
                "scanned_tools": 0,
                "max_severity": "UNKNOWN",
                "findings": [],
                "error": f"mcp-scanner 執行失敗（exit {proc.returncode}）：{detail}",
            }
        if raw_doc is None:
            return {
                "ran": False,
                "mode": "static_offline",
                "analyzers": ["yara", "schema"],
                "scanned_tools": 0,
                "max_severity": "UNKNOWN",
                "findings": [],
                "error": "mcp-scanner 未輸出合法 JSON 結果",
            }

        parsed, parse_errs = _parse_mcp_scanner_results(raw_doc, tool_source_map)
        if parsed is None:
            return {
                "ran": False,
                "mode": "static_offline",
                "analyzers": ["yara", "schema"],
                "scanned_tools": 0,
                "max_severity": "UNKNOWN",
                "findings": [],
                "error": "; ".join(parse_errs),
            }
        if proc.returncode != 0:
            extra = f"mcp-scanner 結束碼非 0（exit {proc.returncode}）"
            parsed["error"] = f"{parsed['error']}; {extra}" if parsed.get("error") else extra
        return parsed
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def classify_security(scanned):
    """依掃描與檔案樹盤點結果產出結構化 security_badge 與理由清單。

    - "risk_flagged"：檢出 HIGH / CRITICAL 規則（含 skill 與 MCP 靜態掃描）或明確高危旗標。
    - "executable_needs_review"：未掃描、掃描報錯（含 MCP 掃描器缺漏／失敗）、掃出 0 個 SKILL.md、
      含可執行碼／腳本／MCP 設定或原始碼，或檢出非拉丁自然語言／超大檔／非 UTF-8 檔須進第 1 層語意審查。
    - "skill_scan_pass"：僅確認存在靜態英文／UTF-8 SKILL.md，無可執行碼、MCP 目標、高風險規則或語意審查需求。
    """
    if not scanned or not scanned.get("ran"):
        err = (scanned or {}).get("error")
        msg = f"安全掃描未完成（{err}），需人工檢視" if err else "未執行安全掃描，需人工檢視"
        return "executable_needs_review", [msg, STATIC_SCAN_DISCLAIMER]

    skills = scanned.get("skills") or []
    findings = scanned.get("findings") or []
    risk_flags = scanned.get("risk_flags") or []
    mcp_scan = scanned.get("mcp_scan") or {}
    mcp_findings = mcp_scan.get("findings") or []
    mcp_detected = bool(mcp_scan.get("detected"))
    reasons = []

    has_cjk = bool(scanned.get("has_cjk"))
    cjk_files = scanned.get("cjk_files") or []
    unreadable_files = scanned.get("unreadable_files") or []
    requires_llm_review = scanned.get("requires_layer1_llm_review")

    high_skills = [s["path"] for s in skills if s.get("max_severity") in ("HIGH", "CRITICAL")]
    high_findings = [f for f in findings if f.get("severity") in ("HIGH", "CRITICAL")]
    mcp_high_findings = [f for f in mcp_findings if f.get("severity") in ("HIGH", "CRITICAL")]
    mcp_sev_high = mcp_scan.get("max_severity") in ("HIGH", "CRITICAL")
    if high_skills or high_findings or mcp_high_findings or mcp_sev_high or risk_flags:
        if high_skills:
            reasons.append(f"skill 掃描檢出高風險規則（HIGH/CRITICAL）：{', '.join(high_skills[:5])}")
        if high_findings and not high_skills:
            reasons.append(f"掃描檢出 {len(high_findings)} 條高風險規則（HIGH/CRITICAL）")
        if mcp_high_findings or mcp_sev_high:
            mcp_where = list(dict.fromkeys(str(f.get("where") or f.get("tool") or "MCP") for f in mcp_high_findings))
            where_hint = f"：{', '.join(mcp_where[:5])}" if mcp_where else ""
            reasons.append(f"MCP 靜態掃描檢出高風險規則（HIGH/CRITICAL，共 {len(mcp_high_findings)} 筆）{where_hint}")
        for flag in risk_flags:
            reasons.append(str(flag))
        if has_cjk and cjk_files:
            sample_cjk = ", ".join(cjk_files[:5])
            reasons.append(f"另偵測到需第 1 層語意審查檔案（{sample_cjk}），不可略過人工／LLM 判讀")
        reasons.append(STATIC_SCAN_DISCLAIMER)
        return "risk_flagged", reasons

    error_skills = [s["path"] for s in skills if s.get("error")]
    mcp_error = mcp_scan.get("error") if mcp_detected else None
    mcp_incomplete = mcp_detected and (not mcp_scan.get("ran") or bool(mcp_error))
    if scanned.get("error") or error_skills or mcp_incomplete:
        if scanned.get("error"):
            reasons.append(f"安全掃描器錯誤：{scanned['error']}")
        if error_skills:
            reasons.append(f"部分 skill 掃描失敗，不可視為通過：{', '.join(error_skills[:5])}")
        if mcp_incomplete:
            detail = mcp_error or "MCP 掃描器未執行"
            reasons.append(f"MCP 靜態掃描未完成或發生錯誤（{detail}），維持人工檢視（fail-closed）")
        reasons.append(STATIC_SCAN_DISCLAIMER)
        return "executable_needs_review", reasons

    skill_count = scanned.get("skill_count")
    if skill_count is None:
        skill_count = len(skills)
    has_exec = bool(scanned.get("has_executable_code"))
    indicators = scanned.get("executable_indicators") or []

    if skill_count == 0:
        reasons.append("目標 repo 掃出 0 個靜態 SKILL.md，靜態 skill 掃描無法涵蓋，需人工檢視")
    if has_exec:
        sample = ", ".join(i["path"] for i in indicators[:5])
        total = scanned.get("executable_indicators_total", len(indicators))
        suffix = f" 等共 {total} 項" if total > 5 else ""
        reasons.append(f"目標 repo 含可執行碼／設定（{sample}{suffix}），不可只靠靜態 skill 掃描判通過，需人工檢視")
    if mcp_detected:
        mcp_cnt = int(mcp_scan.get("scanned_count") or 0)
        mcp_sev = mcp_scan.get("max_severity") or "SAFE"
        reasons.append(f"已離線靜態掃描 {mcp_cnt} 個 MCP server（最高風險 {mcp_sev}，不啟動外部程式），仍需人工檢視執行權限")
    if has_cjk or requires_llm_review is True or requires_llm_review is None and "requires_layer1_llm_review" in scanned:
        sample_cjk = ", ".join(cjk_files[:5]) if cjk_files else "未列檔案"
        if unreadable_files:
            sample_unreadable = ", ".join(unreadable_files[:5])
            reasons.append(
                f"偵測到檔案過大或非 UTF-8 無法靜態判讀（{sample_unreadable}），必須進第 1 層 LLM／人工語意審查"
            )
        if not unreadable_files or len(cjk_files) > len(unreadable_files):
            reasons.append(
                f"偵測到中日韓／非拉丁自然語言（{sample_cjk}）：靜態層看不懂中文，必須進第 1 層 LLM 語意審查"
            )
    if reasons:
        reasons.append(STATIC_SCAN_DISCLAIMER)
        return "executable_needs_review", reasons

    return "skill_scan_pass", [
        f"已確認 {skill_count} 份靜態 SKILL.md 通過掃描，且未檢出可執行碼、安裝腳本、MCP 設定或需語意審查的非拉丁檔案",
        STATIC_SCAN_DISCLAIMER,
    ]


def run_scanner(folder):
    uv = os.environ.get("UV") or shutil.which("uv") or str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/uv/uv.exe")
    result = subprocess.run(
        [uv, "tool", "run", "--from", SCANNER, "skill-scanner", "scan", str(folder), "--format", "json"],
        check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    try:
        doc = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"error": (result.stderr or result.stdout)[-300:]}
    findings = doc.get("findings") or (doc.get("results") or [{}])[0].get("findings", [])
    worst = max((f.get("severity", "INFO") for f in findings), key=SEVERITY.index, default="SAFE")
    return {
        "max_severity": worst,
        "findings": [
            {"severity": f.get("severity"), "rule": f.get("rule_id") or f.get("id"), "title": f.get("title"),
             "where": Path(str(f.get("file_path") or f.get("location") or "")).as_posix(),
             "line": f.get("line_number"), "snippet": (f.get("snippet") or "")[:200]}
            for f in findings if f.get("severity") in ("MEDIUM", "HIGH", "CRITICAL")
        ],
    }


def summarize(skills):
    """同一份 skill 常為不同 agent 各放一份，內容略有差異；依規則合併，人工只要看一次。"""
    merged = {}
    for skill in skills:
        for f in skill.pop("findings", []):
            key = (f["severity"], f["rule"], f["where"])
            entry = merged.setdefault(key, {**f, "skills": set(), "hits": 0})
            entry["skills"].add(skill["path"])
            entry["hits"] += 1
    found = [{**f, "skills": len(f["skills"])} for f in merged.values()]
    return sorted(found, key=lambda f: (-SEVERITY.index(f["severity"]), f["rule"]))


def remove_readonly(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def scan_local(folder, sha="", scanner_fn=None, mcp_scanner_fn=None):
    """對本機目錄執行檔案樹盤點、靜態 SKILL.md 掃描與離線 MCP 掃描，並計算 security_badge。純唯讀，不修改目標目錄。"""
    folder = Path(folder)
    scanner = scanner_fn or run_scanner
    tree = inspect_repo_tree(folder)
    seen, skills, skipped = set(), [], 0
    for rel_skill in tree["skill_files"]:
        skill_dir = (folder / rel_skill).parent
        digest = tree_digest(skill_dir)
        if digest in seen:
            skipped += 1
            continue
        seen.add(digest)
        rel_dir = skill_dir.relative_to(folder).as_posix()
        skills.append({"path": rel_dir, **scanner(skill_dir)})
    findings = summarize(skills)

    try:
        mcp_info = discover_mcp_targets(folder)
        mcp_discover_err = None
    except Exception as e:  # noqa: BLE001
        mcp_discover_err = f"MCP 目標盤點失敗（{type(e).__name__}）：{str(e)[:250]}"
        mcp_info = {
            "targets": [],
            "server_count": 0,
            "tool_count": 0,
            "files": [],
            "parse_errors": [mcp_discover_err],
        }

    mcp_targets = mcp_info["targets"]
    mcp_detected = bool(mcp_targets) or bool(mcp_discover_err)
    target_summaries = [
        {
            "path": t["path"],
            "kind": t["kind"],
            "servers": list(t.get("servers") or []),
            "tool_count": len(t.get("tools") or []),
            **({"parse_error": t["parse_error"]} if t.get("parse_error") else {}),
        }
        for t in mcp_targets[:MAX_INDICATORS_REPORTED]
    ]

    if mcp_discover_err:
        mcp_scan = {
            "detected": True,
            "servers_detected": 0,
            "scanned_count": 0,
            "tools_extracted": 0,
            "files": [],
            "targets": [],
            "ran": False,
            "mode": "static_offline",
            "analyzers": ["yara", "schema"],
            "max_severity": "UNKNOWN",
            "findings": [],
            "error": mcp_discover_err,
        }
    elif not mcp_detected:
        mcp_scan = {
            "detected": False,
            "servers_detected": 0,
            "scanned_count": 0,
            "tools_extracted": 0,
            "files": [],
            "targets": [],
            "ran": False,
            "mode": "static_offline",
            "analyzers": ["yara", "schema"],
            "max_severity": None,
            "findings": [],
            "error": None,
        }
    else:
        scannable_targets = [t for t in mcp_targets if t.get("tools")]
        parse_err_str = "; ".join(mcp_info["parse_errors"]) if mcp_info["parse_errors"] else None
        if not scannable_targets:
            raw_mcp = {
                "ran": False,
                "mode": "static_offline",
                "analyzers": ["yara", "schema"],
                "scanned_tools": 0,
                "max_severity": "UNKNOWN",
                "findings": [],
                "error": parse_err_str or "偵測到 MCP 檔案但無法抽出可掃描的工具定義",
            }
        elif mcp_scanner_fn is not None:
            try:
                raw_mcp = mcp_scanner_fn(scannable_targets, folder) or {}
            except Exception as e:  # noqa: BLE001
                raw_mcp = {
                    "ran": False,
                    "max_severity": "UNKNOWN",
                    "error": f"MCP 掃描器例外：{str(e)[:250]}",
                    "findings": [],
                    "scanned_tools": 0,
                }
        elif scanner_fn is None:
            try:
                raw_mcp = run_mcp_scanner(scannable_targets, folder) or {}
            except Exception as e:  # noqa: BLE001
                raw_mcp = {
                    "ran": False,
                    "mode": "static_offline",
                    "analyzers": ["yara", "schema"],
                    "scanned_tools": 0,
                    "max_severity": "UNKNOWN",
                    "findings": [],
                    "error": f"MCP 掃描器例外（{type(e).__name__}）：{str(e)[:250]}",
                }
        else:
            # 離線單元測試僅注入 scanner_fn 時不觸發外部 uv/網路，採 fail-closed 保留人工檢視
            raw_mcp = {
                "ran": False,
                "mode": "static_offline",
                "analyzers": ["yara", "schema"],
                "scanned_tools": 0,
                "max_severity": None,
                "findings": [],
                "error": "未提供離線 mcp_scanner_fn，略過外部 mcp-scanner 執行（fail-closed）",
            }

        mcp_ran = bool(raw_mcp.get("ran"))
        scanner_err = raw_mcp.get("error")
        combined_err = "; ".join(p for p in (scanner_err, parse_err_str) if p) or None
        scannable_server_count = sum(max(len(t.get("servers") or []), 1) for t in scannable_targets)
        scanned_count = scannable_server_count if (mcp_ran and not scanner_err and int(raw_mcp.get("scanned_tools") or 0) > 0) else 0

        mcp_scan = {
            "detected": True,
            "servers_detected": mcp_info["server_count"],
            "scanned_count": scanned_count,
            "tools_extracted": mcp_info["tool_count"],
            "files": mcp_info["files"][:MAX_INDICATORS_REPORTED],
            "targets": target_summaries,
            "ran": mcp_ran,
            "mode": raw_mcp.get("mode") or "static_offline",
            "analyzers": raw_mcp.get("analyzers") or ["yara", "schema"],
            "max_severity": raw_mcp.get("max_severity"),
            "findings": list(raw_mcp.get("findings") or []),
            "error": combined_err,
        }

    result = {
        "ran": True,
        "sha": sha,
        "skills": skills,
        "duplicates_skipped": skipped,
        "findings": findings,
        "skill_count": tree["skill_count"],
        "has_executable_code": tree["has_executable_code"],
        "executable_indicators_total": tree["executable_indicators_total"],
        "executable_indicators": tree["executable_indicators"],
        "has_cjk": tree["has_cjk"],
        "cjk_files": tree["cjk_files"],
        "unreadable_files": tree["unreadable_files"],
        "requires_layer1_llm_review": tree["has_cjk"],
        "mcp_scanned_count": mcp_scan["scanned_count"],
        "mcp_scan": mcp_scan,
        "disclaimer": STATIC_SCAN_DISCLAIMER,
    }
    badge, reasons = classify_security(result)
    result["security_badge"] = badge
    result["security_reasons"] = reasons
    return result


def scan(repo, scanner_fn=None, mcp_scanner_fn=None):
    tmp = Path(tempfile.mkdtemp(prefix="okl0-"))
    try:
        subprocess.run(
            ["git", "-c", "core.longpaths=true", "clone", "--depth", "1", "--quiet", f"https://github.com/{repo}.git", str(tmp / "r")],
            check=True, capture_output=True,
        )
        sha = subprocess.run(["git", "-C", str(tmp / "r"), "rev-parse", "HEAD"], check=False, capture_output=True, text=True).stdout.strip()
        return scan_local(tmp / "r", sha=sha, scanner_fn=scanner_fn, mcp_scanner_fn=mcp_scanner_fn)
    finally:
        # git 的 pack 檔是唯讀的，Windows 上要先拿掉唯讀才刪得掉
        if sys.version_info >= (3, 12):
            shutil.rmtree(tmp, onexc=remove_readonly)
        else:
            shutil.rmtree(tmp, onerror=remove_readonly)


def evaluate_target(
    target,
    roster,
    do_scan=False,
    client=None,
    scanner_fn=None,
    scan_fn=None,
    now=None,
    history_path=None,
    mcp_scanner_fn=None,
):
    """以純函式方式執行第 0 層評估（不呼叫 sys.exit），供 layer0 CLI 與 eval_single 共用。"""
    repo = parse_repo(target)
    if not repo:
        raise ValueError(f"看不懂「{target}」：目前第 0 層只支援 GitHub repo")
    gh_client = client or _github.Client()
    info = gh_client.rest(f"repos/{repo}")
    if info is None:
        raise LookupError(f"GitHub 上找不到 {repo}")
    repo = info["full_name"]
    try:
        release = gh_client.rest(f"repos/{repo}/releases/latest")
    except _github.GitHubError:
        release = None
    meta = {
        "description": info.get("description") or "",
        "stars": info["stargazers_count"],
        "forks": info["forks_count"],
        "license": (info.get("license") or {}).get("spdx_id"),
        "archived": info["archived"],
        "created_at": info["created_at"][:10],
        "pushed_at": info["pushed_at"],
        "default_branch": info["default_branch"],
        "latest_release": {"tag": release["tag_name"], "date": release["published_at"][:10]} if release else None,
    }

    now = now or datetime.now(UTC)
    checks = thresholds(meta, now)
    scanned = None
    if do_scan:
        try:
            scanned = scan_fn(repo) if scan_fn else scan(repo, scanner_fn=scanner_fn, mcp_scanner_fn=mcp_scanner_fn)
        except Exception as e:
            logging.getLogger(__name__).debug("Scanner failed", exc_info=True)
            scanned = {
                "ran": False,
                "error": str(e)[:300],
                "skills": [],
                "duplicates_skipped": 0,
                "findings": [],
                "skill_count": 0,
                "has_executable_code": False,
                "executable_indicators_total": 0,
                "executable_indicators": [],
                "has_cjk": None,
                "cjk_files": [],
                "unreadable_files": [],
                "requires_layer1_llm_review": True,
                "mcp_scanned_count": 0,
                "mcp_scan": None,
                "disclaimer": STATIC_SCAN_DISCLAIMER,
            }
            badge, reasons = classify_security(scanned)
            scanned["security_badge"] = badge
            scanned["security_reasons"] = reasons

    security_badge, security_reasons = (
        (scanned["security_badge"], scanned.get("security_reasons") or [])
        if scanned and scanned.get("security_badge")
        else classify_security(scanned)
    )
    if scanned is not None:
        scanned.setdefault("security_badge", security_badge)
        scanned.setdefault("security_reasons", security_reasons)
        scanned.setdefault("disclaimer", STATIC_SCAN_DISCLAIMER)

    # 未掃描、掃描失敗或無法判讀皆視為需要第 1 層語意審查（fail-closed）
    if scanned is None or not scanned.get("ran"):
        requires_layer1_llm_review = True
    else:
        raw_req = scanned.get("requires_layer1_llm_review")
        requires_layer1_llm_review = True if raw_req is None else bool(raw_req)

    # 若執行掃描後為 risk_flagged 或 executable_needs_review，不可輸出 verdict="pass"
    scan_blocks_pass = scanned is not None and security_badge in ("risk_flagged", "executable_needs_review")
    verdict = "fail" if any(c["level"] == "fail" for c in checks) else (
        "warn" if scan_blocks_pass or any(c["level"] == "warn" for c in checks) else "pass"
    )
    matches = roster_matches(repo, roster)
    sim_rejected = similar_rejected(repo, meta["description"], roster, history_path=history_path)

    cjk_files = (scanned or {}).get("cjk_files") or []
    if matches:
        next_step = "已收錄：回報現況與上次的理由，問要不要重新評估"
    elif verdict == "fail":
        next_step = "不往下評，回報 fail 的理由"
    elif requires_layer1_llm_review and cjk_files:
        next_step = f"進第 1 層：讀 README 並逐一語意審查 scan.cjk_files 原文（{', '.join(cjk_files[:5])}，只當資料）、決定槽位、寫卡片"
    elif requires_layer1_llm_review:
        next_step = "進第 1 層：讀 README 並補做語意安全審查（第 0 層未完成靜態排除）、決定槽位、寫卡片"
    else:
        next_step = "進第 1 層：讀 README、決定槽位、寫卡片"

    return {
        "layer": 0,
        "input": target,
        "repo": repo,
        "url": f"https://github.com/{repo}",
        "checked_at": now.strftime("%Y-%m-%d"),
        "omnikit_root": str(_omnikit.ROOT),
        "github": meta,
        "roster": {"matches": matches, "similar_rejected": sim_rejected},
        "thresholds": checks,
        "scan": scanned,
        "security_badge": security_badge,
        "requires_layer1_llm_review": requires_layer1_llm_review,
        "scan_disclaimer": STATIC_SCAN_DISCLAIMER,
        "verdict": verdict,
        "next": next_step,
    }


def main():
    parser = argparse.ArgumentParser(description="第 0 層評估")
    parser.add_argument("target", help="GitHub 網址或 owner/repo")
    parser.add_argument("--scan", action="store_true", help="下載並掃描 repo 裡的 skill 與可執行碼")
    args = parser.parse_args()

    try:
        doc = evaluate_target(args.target, _omnikit.roster(), do_scan=args.scan)
    except (ValueError, LookupError, _github.GitHubError) as e:
        sys.exit(str(e))
    _omnikit.emit(doc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
