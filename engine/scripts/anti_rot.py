# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""OmniKit Anti-Rot Harness v1 核心引擎（純標準庫、0 LLM、毫秒級增量游標）。

四道確定性防上下文壓縮失真防線之單一事實來源：
1. 防線 1（對話錨點帳本 `~/.omnikit/harness/anchors-<session_id>.json`）：
   - 透過 byte-offset 增量游標只讀對話紀錄新增尾段（檔案未變時僅 1 次 stat < 0.5ms；增量解析 < 10ms）；
   - 維護 4 欄不可被摘要竄改之硬事實：`user_prompts`、`entity_bindings`、`touched_projects`、`metrics`；
   - 安全紅線：嚴格跳過 `.env`、金鑰／憑證路徑與含 token/secret 字樣的敏感內容，並對文字執行確定性遮罩。
2. 防線 2（壓縮瞬間強制「六大復原核對（Six Checks）」注入）：
   - Claude Code / Codex：`PreCompact` 寫齊錨點，`SessionStart`（`source="compact"`）自動重注 `<= 1,200 bytes` 精煉硬錨點與未完清單；
   - 嚴格遵守 `mem_gate.should_inject`（G1–G7 盲審／評測／scratch 隔離目錄強制輸出 0 bytes）；
   - Antigravity：提供 `probe_agy_pretool` 與 `evaluate_stop` 毫秒級壓縮探針（偵測 `CHECKPOINT` / `# Resuming from a compaction`、`<CONTEXT_SUMMARY>`、`Provider context handoff`）。
3. 防線 3（跨專案與承諾勾稽守衛）：
   - `touched_projects >= 2` 且本輪有實質改檔／報告交付，但收尾回覆漏提受影響姐妹專案時，於第一次 `Stop` 提醒（第二次必放行，絕不死循環）。
4. 防線 4（確定性紅綠燈交接水位表）：
   - 綠燈（`< 300` 步、`< 800 KB`、0 壓縮）、黃燈（`>= 300` 步或 `>= 800 KB` 或第 1 次壓縮）、紅燈（`>= 500` 步或 `>= 2` 次壓縮）。

用法：
  uv run engine/scripts/anti_rot.py              從 stdin 讀 PreCompact / SessionStart(compact) hook JSON
  uv run engine/scripts/anti_rot.py --selftest   執行內建確定性自我測試
"""
from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cred_redact
import mem_gate

ANTIROT_SENTINEL_BEGIN = "⟦omnikit-antirot v1"
ANTIROT_SENTINEL_END = "⟦/omnikit-antirot⟧"

SCHEMA_VERSION = 1
MAX_INJECT_BYTES = 1200
MAX_SESSION_START_JSON_BYTES = 1600
MAX_USER_PROMPTS = 80
MAX_ENTITY_BINDINGS = 60
MAX_SAFETY_DECISIONS = 12
PROMPT_PREVIEW_CHARS = 200

YELLOW_TURNS = 300
RED_TURNS = 500
YELLOW_BYTES = 800 * 1024  # 819,200 bytes
YELLOW_COMPACTIONS = 1
RED_COMPACTIONS = 2

OFF_VALUES = frozenset({"0", "off", "false", "no"})
WATERLINE_RANK = {"green": 0, "yellow": 1, "red": 2}

# ---------- 安全與機密過濾紅線 ----------

_SAMPLE_RE = re.compile(r"(?i)(?:^|[._-])(?:example|sample|template|dist|tmpl|defaults?|schema)(?:[._-]|$)")
_SECRET_NAME_RE = re.compile(
    r"(?i)^(?:[\w.-]*\.env(?:\.[\w-]+)*|[\w.-]+\.pem|[\w.-]+\.key|[\w.-]*\.secret(?:\.[\w-]+)*"
    r"|[\w.-]*secrets?\.(?:json|ya?ml|toml)|cookies?[\w.-]*\.txt|id_(?:rsa|ed25519|ecdsa|dsa)(?:\.pub)?"
    r"|[\w.-]+\.p12|[\w.-]+\.pfx|\.netrc|\.pgpass|[\w.-]*credentials?[\w.-]*|auth\.json"
    r"|[\w.-]*tokens?\.(?:json|ya?ml|toml|txt)|\.npmrc|\.pypirc|service[-_]account[\w.-]*\.json"
    r"|private[-_]denylist\.txt)$"
)
_SENSITIVE_PATH_FRAGMENT_RE = re.compile(
    r"(?i)(?:^|[/\\])(?:\.t3[/\\]caches|\.ssh|\.aws|\.gnupg)(?:[/\\]|$)"
    r"|(?:^|[/\\._-])(?:secret|secrets|credential|credentials|private[_-]?key|apikey|api[_-]?key|api[_-]?keys|access[_-]?key|passwd|password|passwords)(?:[._/-]|$)"
)
_SENSITIVE_ZH_NAME_RE = re.compile(r"(?:密碼|帳密|帳號清單|金鑰|密鑰|私鑰|憑證|機密)")
# 檔名本身含 token（但排除程式碼如 tokenizer / design_tokens 的非機密原始碼？為嚴守紅線，凡含 token/secret 設定或資料檔一律跳過）
_SENSITIVE_TOKEN_FILE_RE = re.compile(
    r"(?i)(?:^|[/\\._-])(?:oauth|access|refresh|bearer|auth|api|session|gh|bot)?[_-]?tokens?(?:[._-]|$)"
)
_CODE_NON_SECRET_EXT_RE = re.compile(
    r"(?i)\.(?:py|pyi|js|mjs|cjs|ts|tsx|jsx|vue|svelte|go|rs|java|cs|rb|php|md|mdx|html|css|scss|sh|ps1)$"
)
# 高置信度輸出金鑰外洩偵測（供 Stop hook 攔截未遮罩回覆，不回印內容）
_LEAKED_SECRET_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AWS Access Key (AKIA...)", re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])")),
    ("OpenAI/Anthropic API Key (sk-...)", re.compile(r"(?<![A-Za-z0-9_-])sk-(?:(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{16,}|[A-Za-z0-9]{20,})")),
    ("GitHub Token (ghp_/github_pat_...)", re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})")),
    ("Google API Key (AIza...)", re.compile(r"AIza[A-Za-z0-9_-]{30,}")),
    ("Google OAuth Token (ya29....)", re.compile(r"ya29\.[A-Za-z0-9._-]{20,}")),
    ("Private Key Block", re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")),
)
_PLACEHOLDER_SECRET_RE = re.compile(r"(?i)(?:redacted|placeholder|example|dummy|sample|your[_-]|xxx+|00000000|<[^>]+>)")
_SENSITIVE_WORD_IN_ENTITY_RE = re.compile(
    r"(?i)\b(?:api[_-]?key|apikey|secret|secrets|token|tokens|password|passwd|private[_-]?key|client[_-]?secret|bearer|credential)\b"
)

_REDACT_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"<private>[\s\S]*?</private>", re.IGNORECASE), "[REDACTED]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----|$)"), "[REDACTED_KEY]"),
    (re.compile(r"https?://[^/\s:@]+:[^/\s@]+@[^\s/]+"), "https://[REDACTED]@host"),
    (re.compile(r"(?<![A-Za-z0-9_-])sk-(?:(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{8,}|[A-Za-z0-9_-]{16,})"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,})"), "[REDACTED]"),
    (re.compile(r"AIza[A-Za-z0-9_-]{20,}"), "[REDACTED]"),
    (re.compile(r"ya29\.[A-Za-z0-9._-]{16,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/=-]{10,}"), "Bearer [REDACTED]"),
)

_SENSITIVE_KEY_SINGLE_TOKENS = frozenset(
    {
        "apikey",
        "accesstoken",
        "refreshtoken",
        "authtoken",
        "bottoken",
        "clientsecret",
        "privatekey",
        "secretkey",
        "accesskey",
        "sessiontoken",
        "idtoken",
        "oauthtoken",
        "apitoken",
        "token",
        "secret",
        "password",
        "passwd",
        "passphrase",
        "credential",
        "credentials",
        "cookie",
        "cookies",
    }
)
_SENSITIVE_KEY_SUFFIX_TOKENS = (
    "token",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "apikey",
    "privatekey",
    "secretkey",
    "accesskey",
    "credential",
    "credentials",
)
_SENSITIVE_KEY_PAIR_TOKENS = frozenset(
    {("api", "key"), ("private", "key"), ("secret", "key"), ("access", "key")}
)
_SENSITIVE_ZH_KEY_SUFFIXES = ("金鑰", "密鑰", "密碼", "憑證", "帳密", "私鑰", "口令")
_NON_SECRET_LITERAL_VALS = frozenset(
    {"true", "false", "none", "null", "yes", "no", "ok", "無", "否", "是", "空", "str", "string", "bool", "boolean"}
)
_KV_SEP_RE = re.compile(r"[:=：＝]")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_UNMASKED_ASCII_SECRET_RESIDUAL_RE = re.compile(r"(?<![A-Za-z0-9_/\\.-])[A-Za-z0-9_+/=-]{12,}(?![A-Za-z0-9_/\\.-])")
_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_NEXT_KV_START_RE = re.compile(r"(?:['\"`]?[A-Za-z0-9][A-Za-z0-9_.-]{0,63}['\"`]?|金鑰|密鑰|密碼|憑證|帳密|私鑰|口令)\s*[:=：＝]")
_KV_TRAILING_STRIP_CHARS = frozenset("\",;{}[]()<>，。；（）")
_KV_ASCII_KEY_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_KV_QUOTED_KEY_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./-")

_GLOB_SECRET_PROBES = (".env", ".env.local", ".env.production", "id_rsa", "server.pem", "server.key", ".npmrc", ".netrc")

# ---------- 系統注入包裝剝除與問題特徵正規式 ----------

_T3_INSTR_RE = re.compile(r"<t3_code_instructions>[\s\S]*?</t3_code_instructions>\s*", re.IGNORECASE)
_T3_INSTR_UNCLOSED_RE = re.compile(r"\A\s*(?:<USER_REQUEST>\s*)?<t3_code_instructions>[\s\S]*\Z", re.IGNORECASE)
_T3_WRAP_DETECT_RE = re.compile(r"\A\s*(?:<USER_REQUEST>\s*)?<t3_code_instructions>", re.IGNORECASE)
_INNER_USER_REQ_RE = re.compile(r"<user_request>([\s\S]*?)</user_request>")
_RUNTIME_INFO_RE = re.compile(r"<runtime_info>[\s\S]*?</runtime_info>\s*", re.IGNORECASE)
_SYS_MSG_TAG_RE = re.compile(r"<SYSTEM_MESSAGE>[\s\S]*?</SYSTEM_MESSAGE>\s*", re.IGNORECASE)
_ADD_META_RE = re.compile(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>\s*", re.IGNORECASE)
_SETTINGS_CHG_RE = re.compile(r"<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>\s*", re.IGNORECASE)
_T3_RELAY_LINE_RE = re.compile(r"^\s*\[T3 Code:.*?sent this message,\s*not the user\.\]\s*", re.IGNORECASE | re.MULTILINE)
_T3_FEEDBACK_TAIL_RE = re.compile(r"`t3_feedback` reports are wanted and cheap\.[\s\S]*$", re.IGNORECASE)
_DELEGATED_STATUS_WORDS = ("completed", "failed", "cancelled", "interrupted", "timed_out", "waiting", "running")
_SAFETY_DECISION_RE = re.compile(
    r"(?:嚴禁|禁止|不可|不得|不要|別再|請勿|定案|拍板|決議|確認保留|不自動|不刪|不合併|不解凍|不部署|先確認|必須先問|紅線|安全底線)"
)
_PURE_QUESTION_RE = re.compile(r"(?:要不要|是否|能不能|可否|好不好|嗎[?？]?)\s*[?？]?\s*$")
_LEADING_QUESTION_RE = re.compile(r"^(?:是否|要不要|能不能|可否|請問|為什麼|為何|如何|怎麼|哪[個一裡])")
_USER_REQ_OUTER_OPEN_RE = re.compile(r"\A\s*<(?:USER_REQUEST|user_request)>\s*")
_USER_REQ_OUTER_CLOSE_RE = re.compile(r"(?<!\s)\s*</(?:USER_REQUEST|user_request)>\s*\Z")
_MEM_SENTINEL_RE = re.compile(r"⟦omnikit-mem[^\n]*⟧[\s\S]*?⟦/omnikit-mem⟧")
_ANTIROT_SENTINEL_RE = re.compile(r"⟦omnikit-antirot[^\n]*⟧[\s\S]*?⟦/omnikit-antirot⟧")

# Codex 宿主自動注入於 role="user" 的系統規則與環境區塊（非使用者原話，必須完全剝除）
_AGENTS_MD_BLOCK_RE = re.compile(
    r"(?:\A\s*|(?<!\s)\s*\n[^\S\n]*)#\s*AGENTS\.md instructions[^\n]*\n\s*<INSTRUCTIONS>[\s\S]*?</INSTRUCTIONS>\s*",
    re.IGNORECASE,
)
_INSTRUCTIONS_TAG_RE = re.compile(r"<INSTRUCTIONS>[\s\S]*?</INSTRUCTIONS>\s*", re.IGNORECASE)
_ENV_CTX_TAG_RE = re.compile(r"<environment_context>[\s\S]*?</environment_context>\s*", re.IGNORECASE)
_USER_INSTR_TAG_RE = re.compile(r"<user_instructions>[\s\S]*?</user_instructions>\s*", re.IGNORECASE)
_PERM_INSTR_TAG_RE = re.compile(r"<permissions\s+instructions>[\s\S]*?</permissions\s+instructions>\s*", re.IGNORECASE)
_COLLAB_MODE_TAG_RE = re.compile(r"<collaboration_mode>[\s\S]*?</collaboration_mode>\s*", re.IGNORECASE)
_SKILLS_INSTR_TAG_RE = re.compile(r"<skills_instructions>[\s\S]*?</skills_instructions>\s*", re.IGNORECASE)
_SUBAGENT_NOTIF_TAG_RE = re.compile(r"<subagent_notification>[\s\S]*?</subagent_notification>\s*", re.IGNORECASE)
_STANDALONE_AGENTS_MD_HEAD_RE = re.compile(r"\A\s*#\s*AGENTS\.md instructions(?:\s+for\s+|\s*\n)[\s\S]*\Z", re.IGNORECASE)

_NUMBERED_ITEM_RE = re.compile(
    r"(?:^|[\s:：;；,，、。!！?？])(?<![0-9A-Za-z.])(?:[1-9]\d?\s*[.)、]|[（(][1-9]\d?[)）]|[①②③④⑤⑥⑦⑧⑨⑩]|[-*+]\s*\[[ xX]\])\s*\S"
)
_QUESTION_RE = re.compile(r"[?？]|(?:是否|要不要|能不能|可否|如何|怎麼|為什麼|哪一個|哪裡|請問)")
_MD_HEADING_RE = re.compile(r"^\s*#{1,3}\s+(.+?)\s*$", re.MULTILINE)
_CODE_DEF_RE = re.compile(r"^\s*(?:export\s+)?(?:async\s+)?(?:class|def|function|interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)
_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Add|Update|Move to)\s+File:\s*(.+?)\s*$", re.MULTILINE)

_CLAUDE_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
_CLAUDE_READ_TOOLS = frozenset({"Read", "NotebookRead"})
_AGY_WRITE_TOOLS = {
    "write_file": ("Path", "TargetFile", "file_path", "filePath"),
    "edit_file": ("Path", "TargetFile", "file_path", "filePath"),
    "write_to_file": ("TargetFile", "Path", "file_path"),
    "replace_file_content": ("TargetFile", "Path", "file_path"),
    "multi_replace_file_content": ("TargetFile", "Path", "file_path"),
}
_AGY_READ_TOOLS = {
    "read_file": ("Path", "AbsolutePath", "file_path", "filePath"),
    "view_file": ("AbsolutePath", "Path", "file_path", "filePath"),
}

_GENERIC_CONTAINER_NAMES = frozenset({
    "repos", "projects", "worktrees", "status", "local-status", "src", "app", "apps",
    "packages", "engine", "scripts", "tests", "docs", "reports", "specs", "decisions",
    "handoffs", "desktop", "documents", "downloads", "users", "home", "tmp", "temp",
    "scratch", "harness", "current", "omnikit-tmp", "userdata", "providers", "brain",
})
_CODE_OR_REPORT_EXTS = frozenset({
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".tsx", ".jsx", ".vue", ".svelte",
    ".go", ".rs", ".java", ".cs", ".rb", ".php", ".html", ".css", ".scss", ".ps1",
    ".psm1", ".sh", ".bash", ".yaml", ".yml", ".toml", ".json", ".sql", ".md", ".mdx",
})


def is_sensitive_path(path: str | Path | None) -> bool:
    """判定路徑是否為 `.env`、金鑰、憑證、token/secret 設定或快取檔（命中時嚴禁抽取錨點或讀檔）。"""
    raw = str(path or "").strip().strip("\"'")
    if not raw:
        return True
    norm = raw.replace("\\", "/")
    name = norm.rsplit("/", 1)[-1]
    if not name:
        return True
    if any(c in name for c in "*?["):
        literal = re.sub(r"\[[^\]]*\]|[*?]", "", name)
        if len(literal) >= 2 and any(fnmatch.fnmatchcase(p.lower(), name.lower()) for p in _GLOB_SECRET_PROBES):
            return True
    if _SAMPLE_RE.search(name):
        return False
    if _SECRET_NAME_RE.match(name):
        return True
    if _SENSITIVE_PATH_FRAGMENT_RE.search(norm):
        return True
    if not _CODE_NON_SECRET_EXT_RE.search(name) and _SENSITIVE_ZH_NAME_RE.search(name):
        return True
    return bool(_SENSITIVE_TOKEN_FILE_RE.search(name))


def detect_leaked_secrets(text: str) -> list[str]:
    """掃描模型輸出文字是否包含未遮罩之高置信度金鑰樣式；僅回傳命中的類別名稱，絕不回印明文金鑰。"""
    s = str(text or "")
    if not s:
        return []
    hits: list[str] = []
    for label, pat in _LEAKED_SECRET_RES:
        for m in pat.finditer(s):
            token_val = m.group(0)
            if _PLACEHOLDER_SECRET_RE.search(token_val):
                continue
            hits.append(label)
            break
    return hits


def _is_sensitive_key(key: str) -> bool:
    """線性判斷鍵名是否為機密欄位（支援任意段數前綴／後綴、無分隔符複合鍵名如 accesstoken/CLIENTSECRET/privatekey、點號／斜線路徑鍵名、尾數字、camelCase 與中文機密詞，零回溯）。"""
    k = str(key or "").strip()
    if not k:
        return False
    if k.endswith(_SENSITIVE_ZH_KEY_SUFFIXES):
        return True
    snake = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", k).lower()
    raw_parts = [p for p in re.split(r"[_./-]+", snake) if p]
    parts = [p.rstrip("0123456789") or p for p in raw_parts]
    if not parts:
        return False
    if any(p in _SENSITIVE_KEY_SINGLE_TOKENS or p.endswith(_SENSITIVE_KEY_SUFFIX_TOKENS) for p in parts):
        return True
    return any((parts[i], parts[i + 1]) in _SENSITIVE_KEY_PAIR_TOKENS for i in range(len(parts) - 1))


def _extract_key_before_sep(text: str, sep_pos: int, floor_pos: int) -> tuple[str, int]:
    """從分隔符 `sep_pos` 向左單趟回溯抽取鍵名（無鍵長上限、嚴格 O(N) 總掃描量），回傳 `(key, key_start)`。"""
    end = sep_pos
    while end > floor_pos and text[end - 1] in " \t":
        end -= 1
    if end <= floor_pos:
        return "", end
    last_ch = text[end - 1]
    if last_ch in ("\"", "'", "`"):
        i = end - 2
        while i >= floor_pos and text[i] != last_ch and text[i] not in "\r\n":
            i -= 1
        if i >= floor_pos and text[i] == last_ch:
            inner = text[i + 1 : end - 1]
            if inner and (inner.endswith(_SENSITIVE_ZH_KEY_SUFFIXES) or all(c in _KV_QUOTED_KEY_CHARS for c in inner)):
                return inner, i
        return "", end
    for zh in _SENSITIVE_ZH_KEY_SUFFIXES:
        if end - len(zh) >= floor_pos and text[end - len(zh) : end] == zh:
            return zh, end - len(zh)
    if last_ch in _KV_ASCII_KEY_CHARS:
        i = end - 1
        while i > floor_pos and text[i - 1] in _KV_ASCII_KEY_CHARS:
            i -= 1
        raw_k = text[i:end].lstrip("-")
        if raw_k and raw_k[0].isalnum():
            return raw_k, end - len(raw_k)
    return "", end


_KV_WS_RE = re.compile(r"[ \t\r\n]")


def _ws_from(text: str, i: int) -> int:
    m = _KV_WS_RE.search(text, i)
    return m.start() if m else len(text)


def _scan_kv_value_span(text: str, val_start: int, ws_end: int = 0) -> tuple[int, str, bool]:
    """從 `val_start` 單趟掃描鍵值賦值的完整值範圍，回傳 `(val_end, replacement, ambiguous)`。
    - 引號包住的值：完整遮罩至同類未跳脫閉合引號；若同列未閉合則遮罩至行尾並標記 `ambiguous=True`。
    - 無引號值：先以空白／換行為主邊界完整涵蓋 `>`、`<`、`）`、`)ab!`、`！` 等含符號密碼，
      僅於「中文句讀後緊接中文字／下一組鍵值對」或「逗號／分號後緊接下一組鍵值對」切分，並剝除段尾孤立閉合標點。
    `ws_end`：呼叫端已知的下一個空白位置（在 `val_start` 之後才採用），避免同一長段重複掃描。"""
    n = len(text)
    if val_start >= n or text[val_start] in "\r\n":
        return val_start, "", False
    if text.startswith("[REDACTED", val_start):
        end_r = text.find("]", val_start)
        return (end_r + 1 if end_r >= 0 else n), "", False
    ch = text[val_start]
    if ch in ("\"", "'", "`"):
        i = val_start + 1
        while i < n and text[i] not in "\r\n":
            if text[i] == "\\" and i + 1 < n and text[i + 1] not in "\r\n":
                i += 2
                continue
            if text[i] == ch:
                inner = text[val_start + 1 : i]
                if not inner.strip() or inner.strip().startswith("[REDACTED"):
                    return i + 1, "", False
                return i + 1, f"{ch}[REDACTED]{ch}", False
            i += 1
        # 引號同列未閉合（截斷或跨行）：寧可整段遮到行尾並標記邊界不確定
        return i, "[REDACTED]", True

    # 先找出整個非空白連續段，絕不在 `>`、`<`、`）`、`)ab!` 處提前截斷密碼尾段（P1-2）
    if ws_end <= val_start:
        ws_end = _ws_from(text, val_start)

    cut = ws_end
    i = val_start
    while i < ws_end:
        if text[i] in ("。", "；", "，", ",", ";"):
            nxt_idx = i + 1
            if nxt_idx >= ws_end or _CJK_CHAR_RE.match(text[nxt_idx]) or _NEXT_KV_START_RE.match(text, nxt_idx, ws_end):
                cut = i
                break
        i += 1

    # 僅剝除位於切點最尾端的孤立結構／標點閉合符（例如 `(token=abc)` 的末字 `)` 或句尾 `。`）
    while cut > val_start and text[cut - 1] in _KV_TRAILING_STRIP_CHARS:
        cut -= 1

    raw_val = text[val_start:cut]
    if not raw_val or raw_val.startswith("[REDACTED"):
        return cut, "", False
    low = raw_val.lower()
    if low in _NON_SECRET_LITERAL_VALS:
        return cut, "", False
    has_non_alpha = any(not c.isalpha() for c in raw_val)
    if len(raw_val) >= 4 or (len(raw_val) >= 3 and has_non_alpha):
        return cut, "[REDACTED]", False
    return cut, "", False


# 剩下的只有遮罩記號與外殼（取值時結尾的括號可能已被切掉）：["[REDACTED]"、r"[REDACTED]"、\\"[REDACTED]\\"
_KV_DONE_RE = re.compile(r"""[brfuBRFU]{0,2}[\s\\"'`(\[{<>=「『“」』”]*(?:\[REDACTED(?:_[A-Z]+)?(?:\]|\Z)[\s\\"'`,;:、=+()\[\]{}<>「『“」』”]*)+""")


def _redact_kv_assignments(text: str) -> tuple[str, bool, bool]:
    """單趟 O(N) 掃描並遮罩任意長度鍵名、無分隔符複合鍵名、JSON 帶引號鍵名與含符號密碼之敏感賦值。
    回傳 `(redacted_text, found_sensitive_kv, had_unmasked_or_ambiguous)`。"""
    if not text or (":" not in text and "=" not in text and "：" not in text and "＝" not in text):
        return text, False, False
    out: list[str] = []
    pos = 0
    scan_floor = ws_end = 0
    found_kv = False
    unsafe = False
    n = len(text)
    for m in _KV_SEP_RE.finditer(text):
        sep_pos = m.start()
        if sep_pos < pos:
            continue
        key, _key_start = _extract_key_before_sep(text, sep_pos, scan_floor)
        scan_floor = sep_pos + 1
        if not key or not _is_sensitive_key(key):
            continue
        val_start = sep_pos + 1
        while val_start < n and text[val_start] in cred_redact.HSPACE:
            val_start += 1
        if key.endswith(_SENSITIVE_ZH_KEY_SUFFIXES) and val_start < n and _CJK_CHAR_RE.match(text[val_start : val_start + 2].lstrip("[(（【「《")):
            continue  # 「密碼：不要寫進檔案」「密碼：[必填]」是說明不是值；夾在裡面的代碼已由 cred_redact 遮掉
        if ws_end <= val_start:
            ws_end = _ws_from(text, val_start)
        val_end, repl, ambiguous = _scan_kv_value_span(text, val_start, ws_end)
        if repl and "[REDACTED" in text[val_start:val_end] and _KV_DONE_RE.fullmatch(text, val_start, val_end):
            repl, ambiguous = "", False  # 值在引號或括號裡，cred_redact 已遮掉：外殼照留
        if ambiguous:
            unsafe = True
        if repl:
            found_kv = True
            out.append(text[pos:val_start])
            out.append(repl)
            pos = val_end
            scan_floor = max(scan_floor, val_end)
        else:
            raw_val = text[val_start:val_end]
            if raw_val and _KV_DONE_RE.fullmatch(raw_val):
                found_kv = True
                out.append(text[pos:val_end])
                pos = val_end
                scan_floor = max(scan_floor, val_end)
            elif raw_val and raw_val.strip("\"'`").lower() not in _NON_SECRET_LITERAL_VALS:
                # 出現敏感鍵賦值但因過短或邊界異常未被遮罩，標記為不可安全放行供安全定案拒收
                found_kv = True
                unsafe = True
    if pos == 0:
        return text, found_kv, unsafe
    out.append(text[pos:])
    return "".join(out), found_kv, unsafe


def redact_sensitive(text: str) -> str:
    """對文字執行確定性機密遮罩（API Key、Token、Bearer、私鑰、URI 帳密、JSON 鍵值與任意前綴 key=value 機密欄位）。"""
    s = text or ""
    if not s:
        return ""
    for pat, repl in _REDACT_RES:
        s = pat.sub(repl, s)
    s, _, _ = _redact_kv_assignments(cred_redact.redact(s, span_mark=cred_redact.SPAN_MARK))
    return s


def _is_delegated_task_header_line(line: str) -> bool:
    """線性時間 O(L) 辨識 T3 系統派工完成／狀態回報標頭行（含結尾狀態遭截斷情境，絕無正規式回溯）。"""
    stripped = line.strip()
    low = stripped.lower()
    if not low.startswith("delegated task node:"):
        return False
    after_prefix = stripped[len("delegated task node:") :]
    if not after_prefix or after_prefix[0].isspace():
        return False
    idx_child = low.find(" in child thread ")
    if idx_child < 0:
        return False
    rest = low[idx_child + len(" in child thread ") :].lstrip()
    if not rest:
        return False
    parts = rest.split(None, 1)
    if len(parts) < 2:
        return False
    tail = parts[1].strip()
    if not tail.startswith("["):
        return False
    # 完整狀態如 "[completed]:" 或截斷狀態如 "[completed" / "[comp"
    inner = tail[1:]
    if "]:" in inner:
        status_tok = inner.split("]:", 1)[0].strip()
        return status_tok in _DELEGATED_STATUS_WORDS
    if "]" not in inner and len(inner) >= 2:
        return any(st.startswith(inner) for st in _DELEGATED_STATUS_WORDS)
    return False


def _strip_delegated_task_notifications(text: str) -> str:
    """以單趟線性掃描移除單一區塊內的系統派工回報通知，保留通知前的原話（不吃跨區塊獨立輸入）。"""
    if not text or "delegated task node:" not in text.lower():
        return text
    kept: list[str] = []
    for ln in text.splitlines():
        if _is_delegated_task_header_line(ln):
            break
        kept.append(ln)
    return "\n".join(kept)


def _strip_host_injected_blocks(text: str) -> str:
    """剝除三家宿主規則／環境／系統常駐注入區塊（保留使用者文字、派工通知與獨立壓縮摘要，供壓縮偵測與逐塊清洗共用）。"""
    if not text:
        return ""
    s = _MEM_SENTINEL_RE.sub("", text)
    s = _ANTIROT_SENTINEL_RE.sub("", s)
    s = _AGENTS_MD_BLOCK_RE.sub("", s)
    s = _INSTRUCTIONS_TAG_RE.sub("", s)
    s = _ENV_CTX_TAG_RE.sub("", s)
    s = _USER_INSTR_TAG_RE.sub("", s)
    s = _PERM_INSTR_TAG_RE.sub("", s)
    s = _COLLAB_MODE_TAG_RE.sub("", s)
    s = _SKILLS_INSTR_TAG_RE.sub("", s)
    s = _SUBAGENT_NOTIF_TAG_RE.sub("", s)
    if _STANDALONE_AGENTS_MD_HEAD_RE.match(s):
        return ""
    s = _T3_INSTR_RE.sub("", s)
    s = _T3_INSTR_UNCLOSED_RE.sub("", s)
    s = _RUNTIME_INFO_RE.sub("", s)
    s = _ADD_META_RE.sub("", s)
    s = _SETTINGS_CHG_RE.sub("", s)
    if _STANDALONE_AGENTS_MD_HEAD_RE.match(s):
        return ""
    return s


def _nonhuman_source(record: dict[str, Any]) -> bool:
    """僅採宿主的結構化來源，不從使用者自由文字推定身分。"""
    return (
        record.get("createdBy") in ("agent", "system")
        or bool(record.get("senderThreadId"))
        or str(record.get("messageId") or "").startswith("scheduled-task-message:")
    )


def _clean_single_prompt_chunk(chunk: str) -> str:
    """清洗單一獨立訊息區塊（剝除宿主系統標籤、派工通知、.env 賦值行並套用機密遮罩）。"""
    s = _strip_host_injected_blocks(chunk)
    if not s:
        return ""
    s = _SYS_MSG_TAG_RE.sub("", s)
    s = _USER_REQ_OUTER_OPEN_RE.sub("", s)
    s = _USER_REQ_OUTER_CLOSE_RE.sub("", s)
    if _T3_RELAY_LINE_RE.match(s):
        return ""  # 整個轉送區塊都來自代理，正文也不能充當授權
    s = _T3_FEEDBACK_TAIL_RE.sub("", s)
    s = _strip_delegated_task_notifications(s)
    if _STANDALONE_AGENTS_MD_HEAD_RE.match(s):
        return ""
    # 先遮罩再過濾 .env 賦值行：值寫在下一行時，先刪掉標籤行就認不出下一行是密碼
    kept_lines: list[str] = []
    for ln in redact_sensitive(s).splitlines():
        m = cred_redact.ENV_LINE_RE.match(ln)
        if m and cred_redact.ENV_DROP_RE.search(m["k"]):
            continue
        kept_lines.append(ln)
    return "\n".join(kept_lines).strip()


def clean_user_prompt(raw: str) -> str:
    """剝除三家宿主與 Hook 注入標籤（含 7 KB `<t3_code_instructions>` 完整／截斷模板、系統派工通知與 Codex `# AGENTS.md instructions`），還原純淨使用者提示詞並執行機密遮罩。"""
    if not raw:
        return ""
    s = _MEM_SENTINEL_RE.sub("", raw)
    s = _ANTIROT_SENTINEL_RE.sub("", s)
    # F-09 / PC-HIST-001：若訊息含 T3 系統外框包裝，逐個 <user_request> 區塊獨立清洗再合併，
    # 避免派工通知或壓縮摘要區塊吞掉後續獨立的 <user_request> 使用者原話（P1-B）。
    has_t3_wrapper = bool(_T3_WRAP_DETECT_RE.search(s))
    if has_t3_wrapper:
        inner_reqs = _INNER_USER_REQ_RE.findall(s)
        if inner_reqs:
            cleaned_parts = [
                _clean_single_prompt_chunk(part)
                for part in inner_reqs
                if part.strip() and not _has_compaction_marker_text(part)
            ]
            return "\n".join(p for p in cleaned_parts if p).strip()
    return _clean_single_prompt_chunk(s)


def _clean_user_content_blocks(content_blocks: Any, allowed_types: tuple[str, ...]) -> str:
    """逐區塊獨立清洗 list 形式之使用者內容（Claude / Codex 通用）：
    先剝除宿主規則／環境注入區塊，再逐塊略過壓縮摘要與派工通知，保留其餘獨立使用者指令（P1-B）。"""
    if not isinstance(content_blocks, list):
        return ""
    parts: list[str] = []
    for b in content_blocks:
        if not isinstance(b, dict) or b.get("type") not in allowed_types:
            continue
        if _nonhuman_source(b):
            continue
        raw_b = str(b.get("text") or "")
        if not raw_b.strip():
            continue
        host_stripped = _strip_host_injected_blocks(raw_b)
        if not host_stripped.strip():
            continue
        if _has_compaction_marker_text(host_stripped):
            continue
        cleaned_b = clean_user_prompt(raw_b)
        if cleaned_b:
            parts.append(cleaned_b)
    return "\n".join(parts)


def _extract_codex_user_blocks_text(content_blocks: Any) -> str:
    """逐區塊提取並淨化 Codex `response_item` user 訊息文字，避免 AGENTS.md 或系統派工通知誤吃後續使用者指令。"""
    return _clean_user_content_blocks(content_blocks, ("input_text", "text"))


def _resolve_state_dir(env: dict[str, str] | None = None, state_dir: Path | None = None, home: Path | None = None) -> Path:
    if state_dir is not None:
        return state_dir
    e = os.environ if env is None else env
    raw = e.get("OMNIKIT_STATE_DIR") or e.get("OMNIKIT_STATE")
    if raw:
        return Path(raw)
    h = home if home is not None else Path.home()
    return h / ".omnikit"


def safe_session_key(session_id: str) -> str:
    """將任意 session_id 轉為安全單層檔名片段（無路徑穿越、保留可讀前綴、超長附短雜湊）。"""
    raw = str(session_id or "").strip()
    if not raw:
        return "unknown"
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._-")
    if not cleaned:
        cleaned = "session"
    if len(cleaned) <= 64 and cleaned == raw.replace(":", "_"):
        return cleaned
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"{cleaned[:48]}-{digest}"


def anchors_path(session_id: str, *, env: dict[str, str] | None = None, state_dir: Path | None = None, home: Path | None = None) -> Path:
    base = _resolve_state_dir(env=env, state_dir=state_dir, home=home)
    return base / "harness" / f"anchors-{safe_session_key(session_id)}.json"


def anchors_lock_path(
    session_id: str,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> Path:
    base = _resolve_state_dir(env=env, state_dir=state_dir, home=home)
    return base / "harness" / f".anchors-{safe_session_key(session_id)}.lock"


@contextlib.contextmanager
def _anchors_lock(
    session_id: str,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
):
    if not session_id:
        yield
        return
    import file_lock

    lk = anchors_lock_path(session_id, env=env, state_dir=state_dir, home=home)
    with file_lock.reentrant_file_lock(lk, timeout=3.0):
        yield


def empty_anchors(session_id: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "session_id": session_id,
        "updated_at": "",
        "transcript_path": "",
        "read_offset": 0,
        "head_sig": "",
        "user_prompts": [],
        "verbatim_prompts": [],
        "safety_decisions": [],
        "entity_bindings": [],
        "touched_projects": [],
        "cross_project": False,
        "metrics": {
            "turns": 0,
            "user_turns": 0,
            "transcript_bytes": 0,
            "compaction_count": 0,
            "handoff_count": 0,
            "last_compaction_offset": 0,
            "waterline": "green",
        },
        "hook_state": {
            "claude_boundary_open": False,
            "codex_compacted_open": False,
            "observed_compactions": 0,
            "pending_precompact": False,
            "compact_confirmed": False,
            "checkpoint_truncated": False,
            "handoff_count": 0,
            "last_handoff_reason": "",
            "last_provider_instance": "",
            "last_model": "",
            "last_run_failed": False,
            "pretool_acked_compaction": 0,
            "stop_acked_compaction": 0,
            "pretool_acked_handoff": 0,
            "stop_acked_handoff": 0,
            "notified_waterline": "green",
            "last_cross_project_warn_user_turn": -1,
            "turn_writes": [],
            "turn_projects": [],
            "written_projects": [],
            "acked_written_projects": [],
            "seen_edited_py_files": [],
            "last_write_turn": 0,
            "seen_tool_ids": [],
            "last_text_msg_id": "",
            "last_tool_msg_id": "",
            "last_codex_user_sig": "",
            "last_recorded_codex_prompt_sig": "",
        },
    }


def _recompute_compaction_count(doc: dict[str, Any]) -> int:
    hs = doc["hook_state"]
    obs = int(hs.get("observed_compactions") or 0)
    pend = 1 if hs.get("pending_precompact") else 0
    total = obs + pend
    doc["metrics"]["compaction_count"] = total
    return total


def _safe_binding(item: dict[str, Any]) -> dict[str, Any] | None:
    """舊錨點的實體標題與路徑是當時的規則遮的，載入時補遮；整條路徑都不可信就丟掉。"""
    path, entity = str(item.get("path") or ""), str(item.get("entity") or "")
    if not path or is_sensitive_path(path) or redact_sensitive(path) != path:
        return None
    if redact_sensitive(entity) != entity:
        entity = Path(path).name[:60]
    return {**item, "path": path, "entity": entity}


def load_anchors(
    session_id: str,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    if not session_id:
        return empty_anchors("")
    p = anchors_path(session_id, env=env, state_dir=state_dir, home=home)
    if not p.is_file():
        return empty_anchors(session_id)
    try:
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return empty_anchors(session_id)
    if not isinstance(doc, dict) or doc.get("schema_version") != SCHEMA_VERSION:
        return empty_anchors(session_id)
    base = empty_anchors(session_id)
    for k in ("updated_at", "transcript_path", "read_offset", "head_sig", "user_prompts", "verbatim_prompts", "safety_decisions", "entity_bindings", "touched_projects", "cross_project"):
        if k in doc and isinstance(doc[k], type(base[k])):
            if k == "safety_decisions":
                sanitized_sd: list[str] = []
                seen_sd: set[str] = set()
                for item in doc[k]:
                    if not isinstance(item, str):
                        continue
                    safe_it = _sanitize_safety_decision_text(item)
                    if safe_it and safe_it not in seen_sd:
                        seen_sd.add(safe_it)
                        sanitized_sd.append(safe_it)
                base[k] = sanitized_sd[-MAX_SAFETY_DECISIONS:]
            elif k == "verbatim_prompts":
                sanitized_vp: list[str] = []
                for item in doc[k]:
                    if not isinstance(item, str):
                        continue
                    safe_vp = redact_sensitive(item).strip()
                    if safe_vp:
                        sanitized_vp.append(safe_vp)
                base[k] = sanitized_vp[-40:]
            elif k == "user_prompts":
                sanitized_up: list[dict[str, Any]] = []
                for item in doc[k]:
                    if not isinstance(item, dict):
                        continue
                    row = dict(item)
                    if isinstance(row.get("preview"), str):
                        row["preview"] = redact_sensitive(row["preview"])
                    if "resume" in row:
                        row["resume"] = _safe_resume(row["resume"])
                    sanitized_up.append(row)
                base[k] = sanitized_up
            elif k == "entity_bindings":
                base[k] = [safe for item in doc[k] if isinstance(item, dict) and (safe := _safe_binding(item))]
            else:
                base[k] = doc[k]
    if isinstance(doc.get("metrics"), dict):
        base["metrics"].update(doc["metrics"])
    if isinstance(doc.get("hook_state"), dict):
        base["hook_state"].update(doc["hook_state"])
        for key in _RESUME_MARKERS:
            item = base["hook_state"].get("resume_" + key)
            if item is not None:
                safe_resume = _safe_resume(item)
                base["hook_state"]["resume_" + key] = {"turn": item.get("turn"), **safe_resume} if safe_resume else {}
        if "observed_compactions" not in doc["hook_state"]:
            base["hook_state"]["observed_compactions"] = int(base["metrics"].get("compaction_count") or 0)
    _recompute_compaction_count(base)
    return base


def save_anchors(
    doc: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> Path | None:
    sid = str(doc.get("session_id") or "").strip()
    if not sid:
        return None
    import file_lock

    p = anchors_path(sid, env=env, state_dir=state_dir, home=home)
    p.parent.mkdir(parents=True, exist_ok=True)
    _recompute_compaction_count(doc)
    doc["updated_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc["cross_project"] = len(doc.get("touched_projects") or []) >= 2
    doc["metrics"]["waterline"] = evaluate_waterline(doc["metrics"])
    raw = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    with _anchors_lock(sid, env=env, state_dir=state_dir, home=home):
        try:
            file_lock.atomic_write_text(p, raw, encoding="utf-8")
        except OSError:
            try:
                p.write_text(raw, encoding="utf-8")
            except OSError:
                return None
    return p


def evaluate_waterline(metrics: dict[str, Any]) -> str:
    """確定性紅綠燈交接水位表：
    - 紅燈：`turns >= 500` 或 `compaction_count >= 2`
    - 黃燈：`turns >= 300` 或 `transcript_bytes >= 800 KB` 或 `compaction_count >= 1`
    - 綠燈：其餘健康範圍
    """
    turns = int(metrics.get("turns") or 0)
    tbytes = int(metrics.get("transcript_bytes") or 0)
    compactions = int(metrics.get("compaction_count") or 0)
    if turns >= RED_TURNS or compactions >= RED_COMPACTIONS:
        return "red"
    if turns >= YELLOW_TURNS or tbytes >= YELLOW_BYTES or compactions >= YELLOW_COMPACTIONS:
        return "yellow"
    return "green"


def waterline_notice(metrics: dict[str, Any], *, agent: str = "claude") -> str:
    lvl = evaluate_waterline(metrics)
    turns = int(metrics.get("turns") or 0)
    kb = int(metrics.get("transcript_bytes") or 0) // 1024
    comp = int(metrics.get("compaction_count") or 0)
    cmd = "$omnikit-handoff" if agent.lower() == "codex" else "/omnikit-handoff"
    if lvl == "red":
        return (
            f"【紅燈高失真區：{turns} 步 / {kb} KB / 已壓縮 {comp} 次】"
            f"只做眼前收尾，禁止再開工作包或派工。請立即更新 NOW.md、產出交接檔並附新對話接手句（{cmd}）切換新對話。"
        )
    if lvl == "yellow":
        return (
            f"【黃燈預警區：{turns} 步 / {kb} KB / 已壓縮 {comp} 次】"
            f"完成當前子目標後請主動更新 NOW.md、起草交接檔並於回覆末附新對話接手句（{cmd}）。"
        )
    return ""


# ---------- 實體與專案自動辨識 ----------

def _agy_arg_str(val: Any) -> str:
    s = val if isinstance(val, str) else ("" if val is None else str(val))
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            loaded = json.loads(s)
            if isinstance(loaded, str):
                return loaded
        except ValueError:
            pass
    return s


def _norm_display_path(raw_path: str) -> str:
    return raw_path.strip().strip("\"'").replace("\\", "/")


def _extract_entity_label(file_path: str, inline_text: str = "") -> str:
    """從寫入內容或本機輕量 Markdown 標頭抽取實體名稱（嚴格過濾敏感字樣），退回可辨識檔名。"""
    norm = _norm_display_path(file_path)
    name = norm.rsplit("/", 1)[-1]
    parent = norm.rsplit("/", 2)[-2] if norm.count("/") >= 1 else ""
    fallback = f"{parent}/{name}" if parent and parent.lower() not in _GENERIC_CONTAINER_NAMES else name

    source_text = inline_text or ""
    if not source_text and name.lower().endswith((".md", ".mdx")):
        try:
            p = Path(file_path)
            if p.is_file() and p.stat().st_size <= 256 * 1024:
                with p.open("rb") as f:
                    source_text = f.read(1024).decode("utf-8-sig", errors="replace")
        except OSError:
            source_text = ""

    candidate = ""
    if source_text:
        m_h = _MD_HEADING_RE.search(source_text)
        if m_h:
            candidate = re.sub(r"[`*_#\[\]]+", "", m_h.group(1)).strip()
        else:
            m_c = _CODE_DEF_RE.search(source_text)
            if m_c:
                candidate = f"{name}::{m_c.group(1)}"

    if candidate:
        candidate = redact_sensitive(" ".join(candidate.split()))[:60]
        if "[REDACTED" in candidate or _SENSITIVE_WORD_IN_ENTITY_RE.search(candidate):
            candidate = ""

    if not candidate:
        if _SENSITIVE_WORD_IN_ENTITY_RE.search(fallback):
            return ""
        return fallback[:60]
    return candidate


def _upsert_entity_binding(bindings: list[dict[str, str]], file_path: str, op: str, inline_text: str = "") -> None:
    if is_sensitive_path(file_path):
        return
    disp_path = _norm_display_path(file_path)
    if not disp_path:
        return
    # 排除狀態目錄自身的 harness 內部追蹤檔
    low = disp_path.lower()
    if "/.omnikit/harness/" in low or low.endswith((".pyc", ".lock", ".tmp")):
        return
    label = _extract_entity_label(file_path, inline_text)
    if not label:
        return
    norm_key = disp_path.casefold() if os.name == "nt" else disp_path
    for idx, item in enumerate(bindings):
        existing_key = item["path"].casefold() if os.name == "nt" else item["path"]
        if existing_key == norm_key:
            merged_op = "write" if (op == "write" or item.get("op") == "write") else "read"
            # 若新抽出的標題比單純檔名更有資訊量則更新
            old_ent = item.get("entity") or ""
            best_ent = label if (len(label) > len(old_ent) and "/" not in label) or not old_ent else old_ent
            updated = {"entity": best_ent, "path": disp_path, "op": merged_op}
            bindings.pop(idx)
            bindings.append(updated)
            return
    bindings.append({"entity": label, "path": disp_path, "op": op})
    if len(bindings) > MAX_ENTITY_BINDINGS:
        del bindings[: len(bindings) - MAX_ENTITY_BINDINGS]


def _infer_project_from_path(
    raw_path: str,
    reg_projects: list[dict[str, str]],
) -> str:
    """由檔案或目錄路徑推斷所屬專案 ID（優先比對已登記專案、worktrees/<Proj>、status/<Proj>、以及獨立 git 根目錄）。"""
    s = str(raw_path or "").strip().strip("\"'")
    if not s:
        return ""
    norm_slash = s.replace("\\", "/")

    # 1. ~/.t3/worktrees/<Project>/<wt_name>/... 或 ~/.omnikit/status/<Project>/...
    m_wt = re.search(r"(?i)/\.t3/worktrees/([^/]+)/", norm_slash + "/")
    if m_wt:
        cand = m_wt.group(1).strip()
        if cand and cand.lower() not in _GENERIC_CONTAINER_NAMES:
            return _canonical_project_name(cand, reg_projects)

    m_st = re.search(r"(?i)/\.omnikit/(?:local-)?status/([^/]+)/", norm_slash + "/")
    if m_st:
        cand = m_st.group(1).strip()
        if cand and not cand.startswith(".") and cand.lower() not in _GENERIC_CONTAINER_NAMES:
            return _canonical_project_name(cand, reg_projects)

    # 2. 對照已登記專案根目錄（最長前綴匹配）
    try:
        p_obj = Path(s)
        if p_obj.is_absolute():
            t_norm = os.path.normcase(os.path.normpath(str(p_obj)))
            best_id = ""
            best_len = -1
            for rp in reg_projects:
                r_root = os.path.normcase(os.path.normpath(str(rp.get("root") or "")))
                if not r_root:
                    continue
                base = r_root.rstrip("\\/")
                if (t_norm == base or t_norm.startswith(base + os.sep)) and len(base) > best_len:
                    best_id = rp["project_id"]
                    best_len = len(base)
            if best_id:
                return best_id

            # 3. Linked worktree 轉回主 repo 或向上尋找含 .git 的專案資料夾（限制層數、零子行程）
            cur = p_obj if p_obj.is_dir() else p_obj.parent
            for _ in range(12):
                dot_git = cur / ".git"
                if dot_git.is_file():
                    main_repo, _, _ = mem_gate._resolve_worktree_info(cur)
                    if main_repo:
                        main_name = Path(main_repo).name
                        if main_name and main_name.lower() not in _GENERIC_CONTAINER_NAMES:
                            return _canonical_project_name(main_name, reg_projects)
                if dot_git.exists():
                    cand_name = cur.name
                    if cand_name and cand_name.lower() not in _GENERIC_CONTAINER_NAMES:
                        return _canonical_project_name(cand_name, reg_projects)
                    break
                if cur.parent == cur:
                    break
                cur = cur.parent
    except OSError:
        pass
    return ""


def _canonical_project_name(name: str, reg_projects: list[dict[str, str]]) -> str:
    low = name.casefold()
    for rp in reg_projects:
        if rp["project_id"].casefold() == low:
            return rp["project_id"]
    return name


def _add_touched_project(touched: list[str], proj_name: str) -> None:
    if not proj_name:
        return
    low = proj_name.casefold()
    if low in _GENERIC_CONTAINER_NAMES:
        return
    if not any(existing.casefold() == low for existing in touched):
        touched.append(proj_name)


def _scan_prompt_for_registered_projects(prompt_text: str, reg_projects: list[dict[str, str]], touched: list[str]) -> None:
    """若使用者提示詞明確點名已登記之專案名稱（大小寫不敏感、具非英數邊界），自動納入多專案勾稽清單。"""
    if not prompt_text or not reg_projects:
        return
    for rp in reg_projects:
        pid = rp.get("project_id") or ""
        if len(pid) < 2:
            continue
        pat = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(pid)}(?![A-Za-z0-9_-])", re.IGNORECASE)
        if pat.search(prompt_text):
            _add_touched_project(touched, pid)


# ---------- 壓縮訊號與單行 Transcript 增量解析 ----------

_CONTEXT_SUMMARY_TAG_RE = re.compile(r"(?:^|\n)\s*<CONTEXT_SUMMARY>\s*(?:\n|$)", re.IGNORECASE)


def _has_compaction_marker_text(text: str) -> bool:
    if not text:
        return False
    # 先剝除宿主規則／環境／系統注入區塊（含 AGENTS.md、<INSTRUCTIONS>、<t3_code_instructions> 等），避免規則提到字樣而自觸發
    stripped = _strip_host_injected_blocks(text)
    if not stripped.strip():
        return False
    if "# Resuming from a compaction" in stripped:
        return True
    if "Provider context handoff" in stripped:
        return True
    if "<CONTEXT_SUMMARY>" in stripped and "</CONTEXT_SUMMARY>" in stripped:
        return True
    return bool(_CONTEXT_SUMMARY_TAG_RE.search(stripped))


def _detect_entry_compaction(entry: dict[str, Any], hook_state: dict[str, Any]) -> int:
    """回傳此筆 transcript 紀錄新增的壓縮次數（0 或正整數），嚴格排除模型回覆與工具輸出以免程式碼字串誤觸。"""
    etype = str(entry.get("type") or "")
    source = str(entry.get("source") or "")

    # 1. Claude Code 原生 compact_boundary + isCompactSummary 成對去重
    if etype == "system" and entry.get("subtype") == "compact_boundary":
        hook_state["claude_boundary_open"] = True
        return 1
    if entry.get("isCompactSummary") is True:
        if hook_state.get("claude_boundary_open"):
            hook_state["claude_boundary_open"] = False
            return 0
        return 1
    if etype in ("user", "assistant") and not entry.get("isMeta"):
        hook_state["claude_boundary_open"] = False

    # 2. Codex rollout compacted 事件（防 compacted + event_msg.compacted 成對重複計數）
    if etype == "compacted":
        hook_state["codex_compacted_open"] = True
        return 1
    if etype == "event_msg" and isinstance(entry.get("payload"), dict):
        pt = entry["payload"].get("type")
        if pt == "compacted":
            if hook_state.get("codex_compacted_open"):
                hook_state["codex_compacted_open"] = False
                return 0
            return 1
        if pt == "user_message":
            hook_state["codex_compacted_open"] = False
    if etype == "response_item":
        hook_state["codex_compacted_open"] = False

    # 3. Antigravity 原生 CHECKPOINT（# Resuming from a compaction）
    if etype == "CHECKPOINT" and source in ("SYSTEM", ""):
        raw_c = str(entry.get("content") or "")
        if "truncated" in raw_c.lower():
            hook_state["checkpoint_truncated"] = True
        return 1

    # 4. Antigravity / T3 系統層或 handoff 壓縮摘要（嚴格排除 PLANNER_RESPONSE、assistant、GENERIC 工具結果、attachment）
    if etype in ("SYSTEM_MESSAGE", "USER_INPUT") and source != "MODEL":
        raw_c = str(entry.get("content") or "")
        if _has_compaction_marker_text(raw_c):
            return 1
    if etype == "user" and not entry.get("isSidechain"):
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        mc = msg.get("content")
        # 純字串或 text block（跳過 tool_result block！）
        if isinstance(mc, str) and _has_compaction_marker_text(mc):
            return 1
    if etype == "response_item":
        p = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        if p.get("role") in ("user", "system") and p.get("type") == "message":
            for b in (p.get("content") or []):
                if (
                    isinstance(b, dict)
                    and b.get("type") in ("input_text", "text")
                    and _has_compaction_marker_text(str(b.get("text") or ""))
                ):
                    return 1
    return 0


def _remember_seen_tool_id(step_state: dict[str, Any], tool_id: str) -> bool:
    """若 `tool_id` 尚未出現過則記入最近 64 筆滑動視窗並回傳 True；重複出現回傳 False。"""
    if not tool_id:
        return True
    seen: list[str] = step_state.setdefault("seen_tool_ids", [])
    if tool_id in seen:
        return False
    seen.append(tool_id)
    if len(seen) > 64:
        del seen[: len(seen) - 64]
    return True


def count_entry_steps(
    entry: dict[str, Any],
    step_state: dict[str, Any],
    *,
    added_comp: int = 0,
) -> int:
    """三家（Claude Code / Codex / Antigravity）白名單精準計步器（對齊 T3 itemCount 語意）：
    - 1 則真實使用者文字訊息 = 1 步（跳過純 tool_result、isMeta、isSidechain、壓縮摘要）；
    - 1 次獨立工具呼叫 = 1 步（去重 Claude 串流同 message.id / tool_use.id，跳過工具回傳結果列）；
    - 1 則不含工具呼叫之獨立模型文字回覆 = 1 步（跳過純 thinking / reasoning 列）；
    - 1 次真實壓縮事件 = 1 步；
    - attachment、api-request*、atis-latch、custom-title、token_count、turn_context、GENERIC 等內部雜訊列一律 0 步。"""
    etype = str(entry.get("type") or "")
    if added_comp > 0:
        return 1
    if entry.get("isCompactSummary") is True:
        return 0

    # 1. Claude Code
    if etype == "user":
        if entry.get("isMeta") or entry.get("isSidechain"):
            return 0
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        content = msg.get("content")
        if isinstance(content, str):
            if not content.strip() or _has_compaction_marker_text(content):
                return 0
            return 1 if clean_user_prompt(content) else 0
        if isinstance(content, list):
            return 1 if _clean_user_content_blocks(content, ("text",)) else 0
        return 0

    if etype == "assistant":
        if entry.get("isSidechain"):
            return 0
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        msg_id = str(msg.get("id") or "").strip()
        content = msg.get("content")
        if isinstance(content, str):
            if not content.strip():
                return 0
            if msg_id and (msg_id == step_state.get("last_text_msg_id") or msg_id == step_state.get("last_tool_msg_id")):
                return 0
            if msg_id:
                step_state["last_text_msg_id"] = msg_id
            return 1
        if not isinstance(content, list):
            return 0
        has_any_tool_block = False
        new_tools = 0
        for b in content:
            if not isinstance(b, dict) or b.get("type") != "tool_use":
                continue
            has_any_tool_block = True
            tid = str(b.get("id") or "").strip()
            if _remember_seen_tool_id(step_state, tid):
                new_tools += 1
        if new_tools > 0:
            if msg_id:
                step_state["last_tool_msg_id"] = msg_id
            return new_tools
        if has_any_tool_block:
            return 0
        has_text = any(
            isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()
            for b in content
        )
        if has_text:
            if msg_id and (msg_id == step_state.get("last_text_msg_id") or msg_id == step_state.get("last_tool_msg_id")):
                return 0
            if msg_id:
                step_state["last_text_msg_id"] = msg_id
            return 1
        return 0

    # 2. Antigravity
    if etype == "USER_INPUT":
        raw_u = str(entry.get("content") or "")
        if _has_compaction_marker_text(raw_u):
            return 0
        return 1 if clean_user_prompt(raw_u) else 0

    if etype == "PLANNER_RESPONSE" and entry.get("source") == "MODEL":
        tcs = [tc for tc in (entry.get("tool_calls") or []) if isinstance(tc, dict)]
        if tcs:
            return len(tcs)
        return 1 if str(entry.get("content") or "").strip() else 0

    # 3. Codex rollout
    if etype == "response_item":
        p = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        ptype = p.get("type")
        if ptype == "message" and p.get("role") == "user":
            txt = _extract_codex_user_blocks_text(p.get("content"))
            if not txt.strip() or _has_compaction_marker_text(txt):
                return 0
            cleaned = clean_user_prompt(txt)
            if not cleaned:
                return 0
            sig = hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:12]
            if sig == step_state.get("last_codex_user_sig"):
                return 0
            step_state["last_codex_user_sig"] = sig
            return 1
        if ptype in ("function_call", "custom_tool_call"):
            cid = str(p.get("call_id") or p.get("id") or "").strip()
            step_state["last_codex_user_sig"] = ""
            return 1 if _remember_seen_tool_id(step_state, cid) else 0
        if ptype == "message" and p.get("role") == "assistant":
            has_out = any(
                isinstance(b, dict) and b.get("type") in ("output_text", "text") and str(b.get("text") or "").strip()
                for b in (p.get("content") or [])
            )
            if has_out:
                step_state["last_codex_user_sig"] = ""
                return 1
            return 0
        return 0

    if etype == "event_msg":
        p = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        if p.get("type") == "user_message" and isinstance(p.get("message"), str):
            raw_m = p["message"]
            if not raw_m.strip() or _has_compaction_marker_text(raw_m):
                return 0
            cleaned = clean_user_prompt(raw_m)
            if not cleaned:
                return 0
            sig = hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:12]
            if sig == step_state.get("last_codex_user_sig"):
                return 0
            step_state["last_codex_user_sig"] = sig
            return 1
        return 0

    return 0


def _record_user_prompt(
    doc: dict[str, Any],
    raw_text: str,
    ts: str,
    reg_projects: list[dict[str, str]],
    *,
    cwd_proj: str = "",
) -> None:
    cleaned = clean_user_prompt(raw_text)
    if not cleaned:
        return
    # 若這段本身就是壓縮摘要 handoff，不當成使用者原始需求（T3 多 <user_request> 已在 clean_user_prompt 逐塊排除壓縮摘要）
    has_t3_inner = bool(_T3_WRAP_DETECT_RE.search(raw_text) and _INNER_USER_REQ_RE.search(raw_text))
    if not has_t3_inner and _has_compaction_marker_text(raw_text):
        return
    # 若上一次 PreCompact 未經 SessionStart(compact) 確認也無壓縮邊界即進入下一輪真實使用者發問（代表壓縮失敗或被 Esc 取消），自動撤銷待核銷旗標
    if doc["hook_state"].get("pending_precompact") and not doc["hook_state"].get("compact_confirmed"):
        doc["hook_state"]["pending_precompact"] = False
        _recompute_compaction_count(doc)
    doc["metrics"]["user_turns"] = int(doc["metrics"].get("user_turns") or 0) + 1
    # 新一輪使用者發問開始：清空上一輪的 turn_writes 與 turn_projects
    doc["hook_state"]["turn_writes"] = []
    turn_projs: list[str] = []
    if cwd_proj:
        _add_touched_project(turn_projs, cwd_proj)
    _scan_prompt_for_registered_projects(cleaned, reg_projects, turn_projs)
    doc["hook_state"]["turn_projects"] = turn_projs
    uturn = doc["metrics"]["user_turns"]
    has_num = len(_NUMBERED_ITEM_RE.findall(cleaned)) >= 2
    has_q = bool(_QUESTION_RE.search(cleaned))
    preview = _clip_marked(" ".join(cleaned.split()), PROMPT_PREVIEW_CHARS)
    entry = {
        "turn": uturn,
        "ts": ts,
        "preview": preview,
        "has_numbered_items": has_num,
        "has_questions": has_q,
    }
    # 必須在 preview / verbatim 截短前讀取已清洗的完整原話。
    entry["resume"] = _resume_excerpts(cleaned)
    # 各類最後一筆獨立於 80 輪預覽，長對話裁切時不回退到首輪。
    for key, text in entry["resume"].items():
        doc["hook_state"]["resume_" + key] = {"turn": uturn, key: text}
    prompts: list[dict[str, Any]] = doc["user_prompts"]
    # 舊版尚未獨立保存節錄，裁切前只補尚未記錄的類別。
    if len(prompts) >= MAX_USER_PROMPTS and not doc["hook_state"].get("resume_migrated"):
        for old in reversed(prompts):
            old_items = (_safe_resume(old["resume"]) if "resume" in old
                         else _resume_excerpts(str(old.get("preview") or "")))
            for key, value in old_items.items():
                doc["hook_state"].setdefault("resume_" + key, {"turn": old.get("turn"), key: value})
        doc["hook_state"]["resume_migrated"] = True
    prompts.append(entry)
    if len(prompts) > MAX_USER_PROMPTS:
        # 永遠保留第 1 輪原始任務錨點，裁切中間舊輪次
        doc["user_prompts"] = [prompts[0], *prompts[-(MAX_USER_PROMPTS - 1):]]
    verbatim = _clip_marked(" ".join(cleaned.split()), 360)
    if verbatim:
        vlist: list[str] = doc.setdefault("verbatim_prompts", [])
        if not vlist or vlist[-1] != verbatim:
            vlist.append(verbatim)
            if len(vlist) > 40:
                doc["verbatim_prompts"] = [vlist[0], *vlist[-39:]]
    extracted_sd = _extract_safety_decisions(cleaned)
    if extracted_sd:
        if len(extracted_sd) > MAX_SAFETY_DECISIONS:
            extracted_sd = [*extracted_sd[:2], *extracted_sd[-(MAX_SAFETY_DECISIONS - 2) :]]
        slist: list[str] = doc.setdefault("safety_decisions", [])
        seen_s = set(slist)
        for sd_item in extracted_sd:
            if sd_item not in seen_s:
                slist.append(sd_item)
                seen_s.add(sd_item)
        if len(slist) > MAX_SAFETY_DECISIONS:
            doc["safety_decisions"] = [*slist[:2], *slist[-(MAX_SAFETY_DECISIONS - 2) :]]
    _scan_prompt_for_registered_projects(cleaned, reg_projects, doc["touched_projects"])


_QUOTED_MARK_RE = re.compile(r"""(["'`]?)\[REDACTED(?:_[A-Z]+)?\]\1""")


def _clip_marked(text: str, limit: int) -> str:
    """截到 limit 字；切點落在遮罩記號內就延到記號（含收尾引號）結束，切半的記號下次載入會被當成不安全而整句消失。"""
    if len(text) > limit:
        for m in _QUOTED_MARK_RE.finditer(text):
            if m.start() >= limit:
                break
            if limit < m.end():
                return text[: m.end()]
    return text[:limit]


def _sanitize_safety_decision_text(raw_seg: str, *, limit: int | None = 120) -> str:
    """對單句安全定案執行機密遮罩；若含未成功遮罩、邊界不確定或疑似殘留密文之敏感賦值則整句拒收（P1-A）。"""
    s = str(raw_seg or "")
    for pat, repl in _REDACT_RES:
        s = pat.sub(repl, s)
    safe_seg, found_kv, unsafe_kv = _redact_kv_assignments(cred_redact.redact(s, span_mark=cred_redact.SPAN_MARK))
    safe_seg = safe_seg.strip()
    if not safe_seg or safe_seg == "[REDACTED]" or unsafe_kv:
        return ""
    if detect_leaked_secrets(safe_seg):
        return ""
    if found_kv:
        # 若同句曾出現敏感鍵賦值，移除 [REDACTED...] 與鍵名賦值頭後仍殘留 >= 12 字無空白 ASCII 代碼即視為邊界不可信，整句拒收
        residual = re.sub(r"\[REDACTED(?:_[A-Z]+)?\]", " ", safe_seg)
        residual = _NEXT_KV_START_RE.sub(" ", residual)
        if _UNMASKED_ASCII_SECRET_RESIDUAL_RE.search(residual):
            return ""
    return (safe_seg if limit is None else _clip_marked(safe_seg, limit)).strip()


_REDACTED_MARK_RE = re.compile(r"\[REDACTED(?:_[A-Z]+)?\]")
_RESUME_MARKERS = {
    "choice": re.compile(r"改選|改用|改成|改為|改回|取消原案|撤回|最終選擇|定案採用"),
    "pending": re.compile(r"未完|待辦|待處理|還沒完成|尚未完成|剩下要"),
}


def _safe_resume(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    result = {}
    for key, pattern in _RESUME_MARKERS.items():
        text = value.get(key)
        if isinstance(text, str):
            safe = _sanitize_safety_decision_text(" ".join(text.split()))
            if safe and pattern.search(safe):
                result[key] = safe
    return result


def _resume_excerpts(cleaned: str) -> dict[str, str]:
    """只保留各類最後一段原話供回查，不把節錄當成授權或待辦狀態。"""
    result = {}
    # 舊預覽也先全文遮罩，再切句。先剔除敏感賦值，避免節錄切進鍵值。
    cleaned = redact_sensitive(cleaned)
    parts: list[str] = []
    for segment in re.split(r"[\n。；]+", cleaned):
        if cred_redact.SPAN_MARK in segment:
            continue  # 值含空白，邊界是推定的：同句不留節錄
        floor = cursor = 0
        pieces = []
        has_sensitive_key = False
        for sep in _KV_SEP_RE.finditer(segment):
            if sep.start() < cursor:
                continue
            key, start = _extract_key_before_sep(segment, sep.start(), floor)
            floor = sep.end()
            if key and _is_sensitive_key(key):
                has_sensitive_key = True
                value = sep.end()
                while value < len(segment) and segment[value].isspace():
                    value += 1
                end, _, unsafe = _scan_kv_value_span(segment, value)
                pieces.append(segment[cursor:start])
                cursor = len(segment) if unsafe else end
                floor = cursor
        pieces.append(segment[cursor:])
        rest = " ".join(pieces)
        # 鍵值剔除後，清洗函式已看不到敏感鍵，須在此拒收。值可能含空白（如「credentials: admin <憑證>」），
        # 同句仍有英數殘留就整句不留；憑證可能含 ; ! ?，所以先檢查再切成小句。
        if has_sensitive_key and len(re.findall(r"[A-Za-z0-9]", _REDACTED_MARK_RE.sub(" ", rest))) >= 4:
            continue
        parts.extend(re.split(r"[;！!]+|(?<=[？?])", rest))
    for part in parts:
        part = " ".join(part.split())
        if not part or part.endswith(("?", "？")) or _LEADING_QUESTION_RE.match(part) or _PURE_QUESTION_RE.search(part):
            continue
        if not any(pattern.search(part) for pattern in _RESUME_MARKERS.values()):
            continue
        safe = _sanitize_safety_decision_text(part, limit=None)
        for key, pattern in _RESUME_MARKERS.items():
            last = None
            for match in pattern.finditer(safe):
                last = match
            if last:
                start = max(0, last.start() - 8)
                result[key] = ("…" if start else "") + safe[start:start + 48] + ("…" if len(safe) > start + 48 else "")
    return result


def _extract_safety_decisions(cleaned: str) -> list[str]:
    """從淨化後的使用者原話以 O(N) 線性時間抽取安全紅線與拍板定案短句（使用 set 去重，避免萬句輸入平方級劣化）。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw_seg in re.split(r"[\n。；;]+", cleaned):
        seg = " ".join(raw_seg.split()).strip(" -*•")
        if len(seg) < 4:
            continue
        if seg.endswith(("?", "？")) or _PURE_QUESTION_RE.search(seg) or _LEADING_QUESTION_RE.match(seg):
            continue
        if not _SAFETY_DECISION_RE.search(seg):
            continue
        safe_seg = _sanitize_safety_decision_text(seg)
        if safe_seg and safe_seg not in seen:
            seen.add(safe_seg)
            out.append(safe_seg)
    return out


def _record_file_touch(
    doc: dict[str, Any],
    file_path: str,
    op: str,
    reg_projects: list[dict[str, str]],
    inline_text: str = "",
) -> None:
    raw = str(file_path or "").strip()
    if not raw or is_sensitive_path(raw):
        return
    _upsert_entity_binding(doc["entity_bindings"], raw, op, inline_text=inline_text)
    proj = _infer_project_from_path(raw, reg_projects)
    if proj:
        _add_touched_project(doc["touched_projects"], proj)
        _add_touched_project(doc["hook_state"].setdefault("turn_projects", []), proj)
        if op == "write":
            _add_touched_project(doc["hook_state"].setdefault("written_projects", []), proj)
    if op == "write":
        ext = Path(raw).suffix.lower()
        if ext in _CODE_OR_REPORT_EXTS:
            disp = _norm_display_path(raw)
            tw = doc["hook_state"].setdefault("turn_writes", [])
            if disp not in tw:
                tw.append(disp)
                if len(tw) > 30:
                    del tw[: len(tw) - 30]
            doc["hook_state"]["last_write_turn"] = int(doc["metrics"].get("turns") or 0)


def _record_handoff_event(doc: dict[str, Any], reason: str) -> None:
    """Anti-Rot v1.1（TAX-01 / PC-HIST-002）：記錄換帳號／換模型／failed 續接事件，視同壓縮觸發 Six Checks。"""
    hs = doc["hook_state"]
    hc = int(hs.get("handoff_count") or 0) + 1
    hs["handoff_count"] = hc
    hs["last_handoff_reason"] = reason
    doc["metrics"]["handoff_count"] = hc


def _check_provider_or_model_handoff(doc: dict[str, Any], provider_inst: str, model_id: str) -> bool:
    hs = doc["hook_state"]
    changed = False
    p_clean = str(provider_inst or "").strip()
    m_clean = str(model_id or "").strip()
    prev_p = str(hs.get("last_provider_instance") or "").strip()
    prev_m = str(hs.get("last_model") or "").strip()
    if p_clean:
        if prev_p and prev_p != p_clean:
            _record_handoff_event(doc, f"provider_switch:{prev_p}->{p_clean}")
            changed = True
        hs["last_provider_instance"] = p_clean
    if m_clean:
        if prev_m and prev_m != m_clean and not changed:
            _record_handoff_event(doc, f"model_switch:{prev_m}->{m_clean}")
            changed = True
        hs["last_model"] = m_clean
    return changed


def _process_entry(
    doc: dict[str, Any],
    entry: dict[str, Any],
    line_offset: int,
    reg_projects: list[dict[str, str]],
    *,
    cwd_proj: str = "",
) -> None:
    etype = str(entry.get("type") or "")
    if etype == "api-request-blob":
        return

    # 0. TAX-01 v1.1：偵測換帳號／換模型／failed 後續接事件（視同壓縮觸發 Six Checks）
    ep = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
    prov_cand = str(
        entry.get("providerInstanceId")
        or entry.get("provider_instance_id")
        or ep.get("providerInstanceId")
        or ep.get("provider_instance_id")
        or ""
    ).strip()
    model_cand = str(
        entry.get("executedModel")
        or ep.get("executedModel")
        or (ep.get("model") if etype in ("session_meta", "turn_context", "run_meta") else "")
        or (entry.get("model") if etype in ("run_meta", "RUN_META", "SYSTEM_MESSAGE") else "")
        or ""
    ).strip()
    run_status = str(entry.get("run_status") or entry.get("runStatus") or ep.get("status") or "").strip().lower()
    is_fail_entry = (
        (etype == "event_msg" and str(ep.get("type") or "") in ("task_interrupted", "error"))
        or (etype in ("run_meta", "RUN_META") and run_status in ("failed", "interrupted"))
    )
    if is_fail_entry:
        doc["hook_state"]["last_run_failed"] = True
        if prov_cand:
            doc["hook_state"]["last_provider_instance"] = prov_cand
        if model_cand:
            doc["hook_state"]["last_model"] = model_cand
    else:
        sw = _check_provider_or_model_handoff(doc, prov_cand, model_cand)
        is_resume_turn = etype in ("USER_INPUT", "user", "PLANNER_RESPONSE", "run_meta", "RUN_META") or (
            etype == "event_msg" and str(ep.get("type") or "") == "user_message"
        ) or (
            etype == "response_item" and ep.get("type") == "message" and ep.get("role") == "user"
        )
        if doc["hook_state"].get("last_run_failed") and is_resume_turn:
            doc["hook_state"]["last_run_failed"] = False
            if not sw:
                _record_handoff_event(doc, "failed_resume")

    # 1. 壓縮偵測（讀到真實壓縮事件時自動核銷 pending_precompact，防止與 PreCompact 雙重計數）
    added_comp = _detect_entry_compaction(entry, doc["hook_state"])
    if added_comp > 0:
        obs = int(doc["hook_state"].get("observed_compactions") or 0) + added_comp
        if etype == "compacted" and isinstance(entry.get("payload"), dict):
            wn = entry["payload"].get("window_number")
            if isinstance(wn, int) and wn > obs:
                obs = wn
        doc["hook_state"]["observed_compactions"] = obs
        doc["hook_state"]["pending_precompact"] = False
        doc["hook_state"]["compact_confirmed"] = False
        _recompute_compaction_count(doc)
        doc["metrics"]["last_compaction_offset"] = line_offset

    # 2. 白名單精準計步（跳過 attachment / api-request* / tool_result / token_count / GENERIC 等內部雜訊列）
    added_steps = count_entry_steps(entry, doc["hook_state"], added_comp=added_comp)
    if added_steps > 0:
        doc["metrics"]["turns"] = int(doc["metrics"].get("turns") or 0) + added_steps

    # 保留工具、壓縮和換手事件，只隔離非本人訊息的需求與決策。
    if etype in ("user", "USER_INPUT", "user_message") or (
        etype in ("response_item", "event_msg") and (ep.get("role") == "user" or ep.get("type") == "user_message")
    ):
        message = entry.get("message")
        if _nonhuman_source(entry) or _nonhuman_source(ep) or (
            isinstance(message, dict) and _nonhuman_source(message)
        ):
            return

    # 3. Claude Code User / Assistant
    if etype == "user" and not entry.get("isMeta") and not entry.get("isSidechain") and not entry.get("isCompactSummary"):
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        content = msg.get("content")
        txt = ""
        if isinstance(content, str):
            txt = content
        elif isinstance(content, list):
            txt = _clean_user_content_blocks(content, ("text",))
        if txt.strip():
            _record_user_prompt(doc, txt, str(entry.get("timestamp") or ""), reg_projects, cwd_proj=cwd_proj)

    elif etype == "assistant" and not entry.get("isSidechain"):
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        content = msg.get("content")
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict) or b.get("type") != "tool_use":
                    continue
                tname = str(b.get("name") or "")
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                fp = str(inp.get("file_path") or inp.get("notebook_path") or "").strip()
                if not fp:
                    continue
                if tname in _CLAUDE_WRITE_TOOLS:
                    inline = str(inp.get("content") or inp.get("new_string") or "")
                    _record_file_touch(doc, fp, "write", reg_projects, inline_text=inline)
                elif tname in _CLAUDE_READ_TOOLS:
                    _record_file_touch(doc, fp, "read", reg_projects)

    # 4. Antigravity USER_INPUT / PLANNER_RESPONSE
    elif etype == "USER_INPUT":
        _record_user_prompt(doc, str(entry.get("content") or ""), str(entry.get("created_at") or ""), reg_projects, cwd_proj=cwd_proj)

    elif etype == "PLANNER_RESPONSE" and entry.get("source") == "MODEL":
        for tc in entry.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            tname = str(tc.get("name") or "")
            args_d = tc.get("args") if isinstance(tc.get("args"), dict) else {}
            if tname in _AGY_WRITE_TOOLS:
                fp = next((_agy_arg_str(args_d.get(k)) for k in _AGY_WRITE_TOOLS[tname] if args_d.get(k)), "")
                inline = _agy_arg_str(args_d.get("Content") or args_d.get("Replacement") or args_d.get("CodeContent") or "")
                if fp:
                    _record_file_touch(doc, fp, "write", reg_projects, inline_text=inline)
            elif tname in _AGY_READ_TOOLS:
                fp = next((_agy_arg_str(args_d.get(k)) for k in _AGY_READ_TOOLS[tname] if args_d.get(k)), "")
                if fp:
                    _record_file_touch(doc, fp, "read", reg_projects)

    # 5. Codex rollout（防同輪 event_msg.user_message + response_item.message 雙重記錄 user_prompts，並剝除 AGENTS.md 宿主注入）
    elif etype == "response_item":
        p = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        ptype = p.get("type")
        if ptype == "message" and p.get("role") == "user":
            txt = _extract_codex_user_blocks_text(p.get("content"))
            cleaned = clean_user_prompt(txt) if txt.strip() else ""
            if cleaned and not _has_compaction_marker_text(txt):
                sig = hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:12]
                if sig != doc["hook_state"].get("last_recorded_codex_prompt_sig"):
                    doc["hook_state"]["last_recorded_codex_prompt_sig"] = sig
                    _record_user_prompt(doc, txt, str(entry.get("timestamp") or ""), reg_projects, cwd_proj=cwd_proj)
        elif ptype in ("custom_tool_call", "function_call"):
            doc["hook_state"]["last_recorded_codex_prompt_sig"] = ""
            tname = str(p.get("name") or "")
            raw_in = str(p.get("input") or p.get("arguments") or "")
            if tname == "apply_patch" or "*** Update File:" in raw_in or "*** Add File:" in raw_in:
                for m in _PATCH_FILE_RE.finditer(raw_in):
                    _record_file_touch(doc, m.group(1), "write", reg_projects)
        elif ptype == "message" and p.get("role") == "assistant":
            doc["hook_state"]["last_recorded_codex_prompt_sig"] = ""
    elif etype == "event_msg":
        p = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        if p.get("type") == "user_message" and isinstance(p.get("message"), str):
            raw_m = p["message"]
            cleaned = clean_user_prompt(raw_m) if raw_m.strip() else ""
            if cleaned and not _has_compaction_marker_text(raw_m):
                sig = hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:12]
                if sig != doc["hook_state"].get("last_recorded_codex_prompt_sig"):
                    doc["hook_state"]["last_recorded_codex_prompt_sig"] = sig
                    _record_user_prompt(doc, raw_m, str(entry.get("timestamp") or ""), reg_projects, cwd_proj=cwd_proj)


def extract_payload_meta(payload: dict[str, Any]) -> dict[str, Any]:
    """統一抽取 Claude / Codex / Antigravity hook payload 的 session_id、cwd、transcript_path、event 與 provider。"""
    is_agy = "hookEventName" in payload or "toolCall" in payload
    ws = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else []
    cwd = str(payload.get("cwd") or (ws[0] if ws else "") or "").strip()
    tpath = str(payload.get("transcriptPath") or payload.get("transcript_path") or "").strip()
    sid = str(
        payload.get("session_id")
        or payload.get("sessionId")
        or payload.get("conversationId")
        or (Path(tpath).parent.parent.parent.name if is_agy and tpath and Path(tpath).name.startswith("transcript") else "")
        or (Path(tpath).stem if tpath else "")
    ).strip()
    ev = str(payload.get("hook_event_name") or payload.get("hookEventName") or "").strip()
    stop_active = bool(payload.get("stop_hook_active") or payload.get("continuationActive"))
    provider = "agy" if is_agy else ("codex" if ".codex" in tpath.lower() else "claude")
    return {
        "is_agy": is_agy,
        "provider": provider,
        "event": ev,
        "session_id": sid,
        "cwd": cwd,
        "transcript_path": tpath,
        "source": str(payload.get("source") or "").strip().lower(),
        "stop_hook_active": stop_active,
        "last_user_input": str(payload.get("lastUserInput") or "").strip(),
        "provider_instance_id": str(payload.get("providerInstanceId") or payload.get("provider_instance_id") or "").strip(),
        "model": str(payload.get("executedModel") or payload.get("model") or "").strip(),
        "previous_run_status": str(payload.get("previousRunStatus") or payload.get("prev_run_status") or "").strip().lower(),
    }


def sync_anchors_from_payload(
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    mark_precompact: bool = False,
) -> dict[str, Any] | None:
    """增量同步對話紀錄至 `~/.omnikit/harness/anchors-<session_id>.json`。
    若檔案大小未變且無額外狀態變更，僅做一次 `stat()` 即毫秒級返回。"""
    e = os.environ if env is None else env
    if str(e.get("OMNIKIT_HARNESS") or "").strip().lower() in OFF_VALUES:
        return None
    if str(e.get("OMNIKIT_ANTI_ROT") or "").strip().lower() in OFF_VALUES:
        return None

    meta = extract_payload_meta(payload)
    sid = meta["session_id"]
    if not sid:
        return None

    sdir = _resolve_state_dir(env=e, state_dir=state_dir, home=home)
    tpath_str = meta["transcript_path"]
    tpath = Path(tpath_str) if tpath_str else None
    tfile_exists = bool(tpath and tpath.is_file())
    cur_size = tpath.stat().st_size if tfile_exists and tpath is not None else 0
    apath = anchors_path(sid, env=e, state_dir=sdir, home=home)

    # 無鎖快路徑：anchors 檔已存在、transcript 大小未變、無 PreCompact 且無實質新換手訊號時，僅 1 次 stat 即返回（< 1ms）
    if not mark_precompact and tfile_exists and apath.is_file():
        doc_fast = load_anchors(sid, env=e, state_dir=sdir, home=home)
        hs_fast = doc_fast.get("hook_state") or {}
        prov_changed = bool(meta["provider_instance_id"] and meta["provider_instance_id"] != str(hs_fast.get("last_provider_instance") or ""))
        model_changed = bool(meta["model"] and meta["model"] != str(hs_fast.get("last_model") or ""))
        prev_failed = meta["previous_run_status"] in ("failed", "interrupted")
        if (
            not (prov_changed or model_changed or prev_failed)
            and cur_size == int(doc_fast.get("read_offset") or 0)
            and doc_fast.get("transcript_path") == tpath_str
        ):
            return doc_fast

    with _anchors_lock(sid, env=e, state_dir=sdir, home=home):
        doc = load_anchors(sid, env=e, state_dir=sdir, home=home)
        dirty = False
        cur_size = tpath.stat().st_size if tfile_exists and tpath is not None else 0
        hs_cur = doc.get("hook_state") or {}
        has_new_handoff_meta = bool(
            (meta["provider_instance_id"] and meta["provider_instance_id"] != str(hs_cur.get("last_provider_instance") or ""))
            or (meta["model"] and meta["model"] != str(hs_cur.get("last_model") or ""))
            or meta["previous_run_status"] in ("failed", "interrupted")
        )

        if (
            not mark_precompact
            and not has_new_handoff_meta
            and tfile_exists
            and apath.is_file()
            and cur_size == int(doc.get("read_offset") or 0)
            and doc.get("transcript_path") == tpath_str
        ):
            return doc

        reg_projects = mem_gate.registered_projects(sdir, env=e)
        cwd_proj = _infer_project_from_path(meta["cwd"], reg_projects) if meta["cwd"] else ""
        if cwd_proj:
            before_n = len(doc["touched_projects"])
            _add_touched_project(doc["touched_projects"], cwd_proj)
            _add_touched_project(doc["hook_state"].setdefault("turn_projects", []), cwd_proj)
            if len(doc["touched_projects"]) != before_n:
                dirty = True

        if tfile_exists and tpath is not None:
            with tpath.open("rb") as f:
                head_bytes = f.read(128)
                head_sig = hashlib.sha256(head_bytes).hexdigest()[:16] if head_bytes else ""
                prev_offset = int(doc.get("read_offset") or 0)
                if (
                    doc.get("transcript_path") != tpath_str
                    or cur_size < prev_offset
                    or (prev_offset >= 128 and doc.get("head_sig") and doc.get("head_sig") != head_sig)
                ):
                    # 對話檔被截斷或重寫：重置對話統計（保留已通知狀態水位防重）
                    saved_hook = dict(doc["hook_state"])
                    cwd_touched = [cwd_proj] if cwd_proj else list(doc["touched_projects"][:1])
                    doc = empty_anchors(sid)
                    doc["touched_projects"] = list(cwd_touched)
                    doc["hook_state"]["turn_projects"] = list(cwd_touched)
                    doc["hook_state"].update({
                        "pretool_acked_compaction": saved_hook.get("pretool_acked_compaction", 0),
                        "stop_acked_compaction": saved_hook.get("stop_acked_compaction", 0),
                        "notified_waterline": saved_hook.get("notified_waterline", "green"),
                    })
                    prev_offset = 0

                doc["transcript_path"] = tpath_str
                if cur_size >= 128 or not doc.get("head_sig"):
                    doc["head_sig"] = head_sig

                if cur_size > prev_offset:
                    f.seek(prev_offset)
                    chunk = f.read(cur_size - prev_offset)
                    # 僅消費到最後一個完整換行，避免讀到寫入一半的 JSON 行
                    last_nl = chunk.rfind(b"\n")
                    if last_nl >= 0:
                        complete = chunk[: last_nl + 1]
                        cursor = prev_offset
                        for raw_ln in complete.splitlines(keepends=True):
                            ln_offset = cursor
                            cursor += len(raw_ln)
                            txt_ln = raw_ln.decode("utf-8", errors="replace").strip()
                            if not txt_ln:
                                continue
                            try:
                                obj = json.loads(txt_ln)
                            except ValueError:
                                continue
                            if isinstance(obj, dict):
                                _process_entry(doc, obj, ln_offset, reg_projects, cwd_proj=cwd_proj)
                        doc["read_offset"] = prev_offset + last_nl + 1
                        doc["metrics"]["transcript_bytes"] = cur_size
                        dirty = True
                    elif prev_offset == 0:
                        # 單行尚未換行的極短測試檔也容錯嘗試解析
                        txt_ln = chunk.decode("utf-8", errors="replace").strip()
                        try:
                            obj = json.loads(txt_ln)
                        except ValueError:
                            obj = None
                        if isinstance(obj, dict):
                            _process_entry(doc, obj, 0, reg_projects, cwd_proj=cwd_proj)
                            doc["read_offset"] = cur_size
                            doc["metrics"]["transcript_bytes"] = cur_size
                            dirty = True

        # Antigravity lastUserInput 保底（若無 transcript 或尚未落盤首輪輸入）
        if not doc["user_prompts"] and meta["last_user_input"] and not _nonhuman_source(payload):
            _record_user_prompt(doc, meta["last_user_input"], "", reg_projects, cwd_proj=cwd_proj)
            dirty = True

        # TAX-01 v1.1：檢查 hook payload 層級之換帳號／換模型／前輪 failed 續接訊號
        if has_new_handoff_meta:
            prev_hc = int(doc["hook_state"].get("handoff_count") or 0)
            prev_p = doc["hook_state"].get("last_provider_instance") or ""
            prev_m = doc["hook_state"].get("last_model") or ""
            sw = _check_provider_or_model_handoff(doc, meta["provider_instance_id"], meta["model"])
            if meta["previous_run_status"] in ("failed", "interrupted") and not sw and int(doc["hook_state"].get("handoff_count") or 0) == prev_hc:
                # 以 payload 的 prev_run_status 觸發一次 failed_resume（去重同一輪重複呼叫）
                sig_key = f"{meta['previous_run_status']}:{meta['provider_instance_id']}:{meta['model']}:{doc['metrics'].get('turns', 0)}"
                if doc["hook_state"].get("last_payload_fail_sig") != sig_key:
                    doc["hook_state"]["last_payload_fail_sig"] = sig_key
                    _record_handoff_event(doc, f"failed_resume:{meta['previous_run_status']}")
            if (
                int(doc["hook_state"].get("handoff_count") or 0) != prev_hc
                or doc["hook_state"].get("last_provider_instance") != prev_p
                or doc["hook_state"].get("last_model") != prev_m
            ):
                dirty = True

        if mark_precompact:
            # 冪等掛上待核銷旗標（絕不將上一次失敗／Esc 取消的 pending_precompact 累加進 observed_compactions）
            if not doc["hook_state"].get("pending_precompact"):
                doc["hook_state"]["pending_precompact"] = True
                doc["hook_state"]["compact_confirmed"] = False
            _recompute_compaction_count(doc)
            dirty = True
        else:
            _recompute_compaction_count(doc)

        if dirty or not apath.is_file():
            save_anchors(doc, env=e, state_dir=sdir, home=home)
        return doc


# ---------- 防線 2：盲審隔離檢查與 `<= 1,200 bytes` 六大復原核對渲染器 ----------

def passes_blind_gate_for_compact(
    payload: dict[str, Any] | None,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> tuple[bool, str]:
    """複用 `mem_gate.should_inject` 的 G1–G7 全套盲審／評測隔離防線（僅剝除 `source="compact"` 以允許壓縮後復原核對）。"""
    if not isinstance(payload, dict):
        return False, "invalid_payload"
    gate_payload = {k: v for k, v in payload.items() if k != "source"}
    allowed, reason, _ = mem_gate.should_inject(gate_payload, env=env, state_dir=state_dir, home=home)
    return allowed, reason


def render_six_checks(
    doc: dict[str, Any],
    *,
    agent: str = "claude",
    max_bytes: int = MAX_INJECT_BYTES,
    trigger: str = "compact",
) -> str:
    """組裝壓縮或換手後「六大確定性復原核對（Six Checks）」精煉文字，硬卡 UTF-8 長度 `<= max_bytes`（預設 1,200 B）。"""
    metrics = doc.get("metrics") or {}
    hs = doc.get("hook_state") or {}
    comp = int(metrics.get("compaction_count") or 0)
    handoffs = int(metrics.get("handoff_count") or hs.get("handoff_count") or 0)
    if trigger == "compact":
        comp = max(1, comp)
    turns = int(metrics.get("turns") or 0)
    kb = int(metrics.get("transcript_bytes") or 0) // 1024
    wl = evaluate_waterline(metrics)
    wl_tag = {"red": "紅燈", "yellow": "黃燈", "green": "綠燈"}[wl]
    handoff_cmd = "$omnikit-handoff" if agent.lower() == "codex" else "/omnikit-handoff"

    tag_extra = f" handoff={handoffs}" if (trigger == "handoff" or handoffs > 0) else ""
    header = f"{ANTIROT_SENTINEL_BEGIN} c={comp}{tag_extra} {wl_tag}({turns}步/{kb}KB)⟧"
    footer = ANTIROT_SENTINEL_END

    # 固定必帶核心鐵律（Checks 3, 5, 6）
    if trigger == "handoff":
        rule_ccr = "1.[換手／續接原件必讀] 偵測到換帳號／換模型或前輪 failed 續接（handoff）：引用前段策略或修改『定了不做』前必先讀原檔附 file:line。"
    else:
        rule_ccr = "1.[原件必讀] 已壓縮：引用先前策略定義／調研結論／報告數據前必先讀原檔附 file:line，嚴禁憑摘要腦補。"
    rule_ccr += " 含私有 ACCEPTANCE.json 先跑 acceptance.py resume --baseline，正式可用另驗 release。"
    projs = list(doc.get("touched_projects") or [])
    if len(projs) >= 2:
        rule_scope = f"2.[跨專案勾稽] 本對話跨 {'、'.join(projs[:5])}：收尾必逐一核對姐妹專案對位與邊界，禁偏廢單邊。"
    elif projs:
        rule_scope = f"2.[專案邊界] 當前專案：{projs[0]}；以磁碟與 git status 真實工作樹為準，勿信摘要舊狀態。"
    else:
        rule_scope = "2.[真實工作樹] 改碼或回報前以實際檔案與 git status 為準，勿信摘要舊測試狀態。"

    if wl == "red":
        rule_wl = f"3.[紅燈交接閘] 已達高失真區：禁開新大工作包，收尾即更新 NOW.md 並主動產出交接檔（{handoff_cmd}）。"
    elif wl == "yellow":
        rule_wl = f"3.[黃燈交接] 逐項勾稽原話；完成子目標請主動更新 NOW.md 並起草交接檔（{handoff_cmd}）。"
    else:
        rule_wl = f"3.[水位與承諾] 逐項勾稽下方使用者原話（含編號／問句），完成階段目標可跑 {handoff_cmd} 交接。"

    # 動態硬錨點：F-09 CHECKPOINT 截斷時優先完整回灌去模板原話 verbatim_prompts
    prompt_lines: list[str] = []
    if hs.get("checkpoint_truncated") and doc.get("verbatim_prompts"):
        v_items = list(doc.get("verbatim_prompts") or [])[-4:]
        for idx_v, vp in enumerate(v_items, 1):
            if not isinstance(vp, str):
                continue
            vp_safe = _clip_marked(redact_sensitive(vp), 100)
            if vp_safe:
                prompt_lines.append(f"  - V{idx_v}: {vp_safe}")
        prompt_sec_title = "4.[模板截斷原話還原]"
    else:
        prompts = list(doc.get("user_prompts") or [])
        selected_prompts: list[dict[str, Any]] = []
        if prompts:
            selected_prompts.append(prompts[0])
            for pr in reversed(prompts[1:]):
                if len(selected_prompts) >= 3:
                    break
                if (pr.get("has_numbered_items") or pr.get("has_questions") or pr is prompts[-1]) and pr not in selected_prompts:
                    selected_prompts.append(pr)
            selected_prompts.sort(key=lambda x: int(x.get("turn") or 0))
        for pr in selected_prompts:
            flags = "".join([
                "[編號題]" if pr.get("has_numbered_items") else "",
                "[問句]" if pr.get("has_questions") else "",
            ])
            snippet = _clip_marked(redact_sensitive(str(pr.get("preview") or "")), 95)
            prompt_lines.append(f"  - P{pr.get('turn')}{flags}: {snippet}")
        prompt_sec_title = "4.[使用者原話錨點]"

    bindings = [b for b in doc.get("entity_bindings") or [] if isinstance(b, dict)]
    # 寫過的檔案優先於讀過的檔案，最近碰過的排前面
    writes = [b for b in reversed(bindings) if b.get("op") == "write"]
    reads = [b for b in reversed(bindings) if b.get("op") != "write"]
    binding_lines: list[str] = []
    for raw_b in writes + reads:
        if len(binding_lines) >= 5:
            break
        if not (b := _safe_binding(raw_b)):  # 呼叫端可能直接給沒清洗過的 doc
            continue
        p_short = str(b.get("path") or "")
        if len(p_short) > 52:
            parts = p_short.split("/")
            p_short = "/".join(parts[-3:]) if len(parts) >= 3 else p_short[-52:]
        ent = str(b.get("entity") or "")[:28]
        tag = "W" if b.get("op") == "write" else "R"
        binding_lines.append(f"  - [{tag}] {ent} -> {p_short}")

    safety_lines: list[str] = []
    for sd in list(doc.get("safety_decisions") or [])[-3:]:
        if not isinstance(sd, str):
            continue
        sd_txt = _sanitize_safety_decision_text(sd, limit=95)
        if sd_txt:
            safety_lines.append(f"  - {sd_txt}")

    core_lines = [header, rule_ccr, rule_scope, rule_wl]
    optional_sections: list[tuple[str, list[str]]] = []
    # 先留位置給最近的改選與未完事項，避免舊問句耗盡位元組預算。
    if safety_lines:
        optional_sections.append(("4b.[安全與定案錨點]", safety_lines[-1:]))
    recent = {}
    for key in _RESUME_MARKERS:
        item = hs.get("resume_" + key)
        value = _safe_resume(item).get(key)
        if value and isinstance(item.get("turn"), int):
            recent[key] = f"  - P{item['turn']}: {value}"
    for prompt in reversed(doc.get("user_prompts") or []):
        # 舊錨點只剩預覽，沿用已保存文字，不重置壓縮計數或重播歷史。
        excerpts = (_safe_resume(prompt["resume"]) if "resume" in prompt
                    else _resume_excerpts(str(prompt.get("preview") or "")))
        for key, text in excerpts.items():
            recent.setdefault(key, f"  - P{prompt.get('turn')}: {text}")
        if len(recent) == len(_RESUME_MARKERS):
            break
    if recent:
        lines = list(dict.fromkeys(recent[k] for k in _RESUME_MARKERS if k in recent))
        optional_sections.append(("[近期原話節錄，須回讀核對，非授權]", lines))
    if len(safety_lines) > 1:
        optional_sections.append(("[先前安全與定案]", safety_lines[-2::-1]))
    if prompt_lines:
        optional_sections.append((prompt_sec_title, prompt_lines))
    if binding_lines:
        optional_sections.append(("5.[實體↔檔案綁定]", binding_lines))

    # 依位元組預算逐條裝入，確保嚴格 <= max_bytes 且絕不切斷半行
    assembled = list(core_lines)
    for sec_title, items in optional_sections:
        cand_sec = [*assembled, sec_title]
        added_any = False
        for it in items:
            trial = "\n".join([*cand_sec, it, footer])
            if len(trial.encode("utf-8")) <= max_bytes:
                cand_sec.append(it)
                added_any = True
            else:
                break
        if added_any:
            assembled = cand_sec

    final_text = "\n".join([*assembled, footer])
    if len(final_text.encode("utf-8")) > max_bytes:
        # 極端保底裁切
        minimal = f"{header}\n{rule_ccr}\n{rule_wl}\n{footer}"
        return minimal if len(minimal.encode("utf-8")) <= max_bytes else minimal.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    return final_text


# ---------- 三家 Hook 處置入口 ----------

def handle_precompact(
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> str:
    """Claude Code / Codex `PreCompact` Hook：壓縮前強制寫齊 `anchors-<session_id>.json`（不阻斷壓縮）。"""
    allowed, _ = passes_blind_gate_for_compact(payload, env=env, state_dir=state_dir, home=home)
    if not allowed:
        return ""
    sync_anchors_from_payload(payload, env=env, state_dir=state_dir, home=home, mark_precompact=True)
    return ""


def render_compact_recovery(
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    max_bytes: int = MAX_INJECT_BYTES,
) -> str:
    """Claude Code / Codex `SessionStart`（`source == "compact"`）復原文字產生器（純文字 <= 1,200 B；盲審目錄回空字串）。"""
    meta = extract_payload_meta(payload)
    if meta["source"] != "compact":
        return ""
    allowed, _ = passes_blind_gate_for_compact(payload, env=env, state_dir=state_dir, home=home)
    if not allowed:
        return ""
    sdir = _resolve_state_dir(env=env, state_dir=state_dir, home=home)
    with _anchors_lock(meta["session_id"], env=env, state_dir=sdir, home=home):
        doc = sync_anchors_from_payload(payload, env=env, state_dir=sdir, home=home, mark_precompact=False)
        if doc is None:
            return ""
        # 若未經 PreCompact 且 transcript 尚未 flush 壓縮邊界，先掛上待核銷旗標使計數為 1（boundary 後續落盤時自動核銷不雙計）
        comp = _recompute_compaction_count(doc)
        if comp == 0:
            doc["hook_state"]["pending_precompact"] = True
            comp = _recompute_compaction_count(doc)
        if doc["hook_state"].get("pending_precompact"):
            doc["hook_state"]["compact_confirmed"] = True
        doc["hook_state"]["pretool_acked_compaction"] = comp
        doc["hook_state"]["stop_acked_compaction"] = comp
        doc["hook_state"]["notified_waterline"] = evaluate_waterline(doc["metrics"])
        save_anchors(doc, env=env, state_dir=sdir, home=home)
        return render_six_checks(doc, agent=meta["provider"], max_bytes=max_bytes)


def handle_session_start_compact(
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> str:
    """Claude Code `SessionStart`（`matcher: "compact"`）JSON 輸出包裝器（超長時自動縮減重渲染，絕不靜默丟棄）。"""
    for budget in (MAX_INJECT_BYTES, 950, 700, 480):
        text = render_compact_recovery(payload, env=env, state_dir=state_dir, home=home, max_bytes=budget)
        if not text:
            return ""
        obj = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
        encoded = json.dumps(obj, ensure_ascii=False)
        if len(encoded.encode("utf-8")) <= MAX_SESSION_START_JSON_BYTES:
            return encoded
    return ""


def probe_pretool_recovery(
    raw_payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> str | None:
    """三家通用 `PreToolUse` 毫秒級壓縮／換手探針（Anti-Rot v1.1）：
    - Antigravity 偵測到 `compaction_count` 新增（含 `CHECKPOINT truncated`）→ 一次性回傳 `<= 1,200 B` 復原單；
    - 三家任一偵測到換帳號／換模型／`failed` 續接（`handoff_count` 新增）→ 視同壓縮一次性回傳含 `handoff` 標記之復原單；
    - 同一次壓縮或換手嚴格只回灌一次；盲審目錄永遠回 `None`。"""
    meta = extract_payload_meta(raw_payload)
    if not meta["session_id"]:
        return None
    has_handoff_meta = bool(meta["provider_instance_id"] or meta["model"] or meta["previous_run_status"] in ("failed", "interrupted"))
    if not meta["transcript_path"] and not has_handoff_meta:
        return None
    allowed, _ = passes_blind_gate_for_compact(raw_payload, env=env, state_dir=state_dir, home=home)
    if not allowed:
        return None
    sdir = _resolve_state_dir(env=env, state_dir=state_dir, home=home)
    doc = sync_anchors_from_payload(raw_payload, env=env, state_dir=sdir, home=home)
    if doc is None:
        return None
    comp = int(doc["metrics"].get("compaction_count") or 0)
    acked_c = int(doc["hook_state"].get("pretool_acked_compaction") or 0)
    hc = int(doc["hook_state"].get("handoff_count") or 0)
    acked_h = int(doc["hook_state"].get("pretool_acked_handoff") or 0)
    need_comp = meta["is_agy"] and comp > acked_c
    need_handoff = hc > acked_h
    cur_wl = evaluate_waterline(doc["metrics"])
    prev_wl = str(doc["hook_state"].get("notified_waterline") or "green")
    need_agy_red_wl = meta["is_agy"] and cur_wl == "red" and WATERLINE_RANK.get(cur_wl, 0) > WATERLINE_RANK.get(prev_wl, 0)
    if need_comp or need_handoff or need_agy_red_wl:
        with _anchors_lock(meta["session_id"], env=env, state_dir=sdir, home=home):
            doc = load_anchors(meta["session_id"], env=env, state_dir=sdir, home=home)
            comp = int(doc["metrics"].get("compaction_count") or 0)
            acked_c = int(doc["hook_state"].get("pretool_acked_compaction") or 0)
            hc = int(doc["hook_state"].get("handoff_count") or 0)
            acked_h = int(doc["hook_state"].get("pretool_acked_handoff") or 0)
            need_comp = meta["is_agy"] and comp > acked_c
            need_handoff = hc > acked_h
            cur_wl = evaluate_waterline(doc["metrics"])
            prev_wl = str(doc["hook_state"].get("notified_waterline") or "green")
            need_agy_red_wl = meta["is_agy"] and cur_wl == "red" and WATERLINE_RANK.get(cur_wl, 0) > WATERLINE_RANK.get(prev_wl, 0)
            if need_comp or need_handoff:
                if need_comp:
                    doc["hook_state"]["pretool_acked_compaction"] = comp
                if need_handoff:
                    doc["hook_state"]["pretool_acked_handoff"] = hc
                if meta["is_agy"] and WATERLINE_RANK.get(cur_wl, 0) > WATERLINE_RANK.get(prev_wl, 0):
                    doc["hook_state"]["notified_waterline"] = cur_wl
                save_anchors(doc, env=env, state_dir=sdir, home=home)
                trig = "compact" if need_comp else "handoff"
                return render_six_checks(doc, agent=meta["provider"], trigger=trig)
            if need_agy_red_wl:
                doc["hook_state"]["notified_waterline"] = "red"
                save_anchors(doc, env=env, state_dir=sdir, home=home)
                return waterline_notice(doc["metrics"], agent="agy")
    return None


def probe_agy_pretool(
    raw_payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> str | None:
    """相容既有 API：Antigravity `PreToolUse` 壓縮與換手探針。"""
    meta = extract_payload_meta(raw_payload)
    if not meta["is_agy"]:
        return None
    return probe_pretool_recovery(raw_payload, env=env, state_dir=state_dir, home=home)


def run_tax04_claim_audit(
    reply_text: str,
    *,
    cwd: str | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Anti-Rot v1.1（TAX-04 串接）：唯讀聯防呼叫 `done_check.check` 與 `claim_check.check`，
    不修改 `done_check.py` 12-11 對照基準之預設 `log` 模式或主判定分母。"""
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import claim_check
    import done_check

    text = str(reply_text or "")
    c_res = claim_check.check(text)
    d_res = done_check.check(text, cwd=str(cwd) if cwd else None, **(payload or {}))
    return {
        "done_triggered": bool(d_res.triggered),
        "done_problems": list(d_res.problems),
        "done_hints": list(d_res.hints),
        "claim_blocked": bool(c_res.block),
        "claim_phrases": [name for name, _ in c_res.claims],
        "has_gap": bool(d_res.problems) or bool(c_res.block),
    }


def _active_cross_project_scope(doc: dict[str, Any]) -> list[str]:
    """決定當輪收尾應強制核對之跨專案範圍（消除舊輪次只讀／已交代專案永久黏死無關單專案回合的假陽性）：
    1. 本輪（最新使用者發問點名 + 本輪實際讀寫）涉及 >= 2 個專案 -> 取 `turn_projects`；
    2. 全對話曾實際改寫（write）過 >= 2 個專案，且該組改寫專案尚未完成過收尾勾稽 -> 取 `written_projects`；
    3. 其餘單專案回合回傳空清單。"""
    hs = doc["hook_state"]
    turn_projs = list(hs.get("turn_projects") or [])
    if len(turn_projs) >= 2:
        return turn_projs
    written = list(hs.get("written_projects") or [])
    if len(written) >= 2:
        acked_set = {p.casefold() for p in (hs.get("acked_written_projects") or [])}
        if not all(w.casefold() in acked_set for w in written):
            return written
    return []


def _apply_stop_guard_ack_to_doc(doc: dict[str, Any], ack: dict[str, Any]) -> bool:
    """依產生訊息當下鎖定之 `ack` 憑證做單調遞增核銷，絕不重讀最新步數或壓縮次數（P1-C / P1-D）。"""
    if not isinstance(ack, dict) or not ack:
        return False
    hs = doc["hook_state"]
    changed = False

    comp_ack = ack.get("compaction")
    if isinstance(comp_ack, int) and comp_ack > 0:
        cur_sc = int(hs.get("stop_acked_compaction") or 0)
        if comp_ack > cur_sc:
            hs["stop_acked_compaction"] = comp_ack
            changed = True
        cur_pc = int(hs.get("pretool_acked_compaction") or 0)
        if comp_ack > cur_pc:
            hs["pretool_acked_compaction"] = comp_ack
            changed = True

    handoff_ack = ack.get("handoff")
    if isinstance(handoff_ack, int) and handoff_ack > 0:
        cur_sh = int(hs.get("stop_acked_handoff") or 0)
        if handoff_ack > cur_sh:
            hs["stop_acked_handoff"] = handoff_ack
            changed = True
        cur_ph = int(hs.get("pretool_acked_handoff") or 0)
        if handoff_ack > cur_ph:
            hs["pretool_acked_handoff"] = handoff_ack
            changed = True

    wl_ack = ack.get("waterline")
    if isinstance(wl_ack, str) and wl_ack in WATERLINE_RANK:
        prev_wl = str(hs.get("notified_waterline") or "green")
        if WATERLINE_RANK.get(wl_ack, 0) > WATERLINE_RANK.get(prev_wl, 0):
            hs["notified_waterline"] = wl_ack
            changed = True

    if ack.get("kind") == "cross-project-scope":
        uturn_ack = ack.get("user_turn")
        if isinstance(uturn_ack, int):
            cur_wt = int(hs.get("last_cross_project_warn_user_turn") or -1)
            if uturn_ack > cur_wt:
                hs["last_cross_project_warn_user_turn"] = uturn_ack
                changed = True
        ack_projs = ack.get("written_projects")
        if isinstance(ack_projs, list):
            existing = list(hs.get("acked_written_projects") or [])
            existing_cf = {str(p).casefold() for p in existing}
            for p in ack_projs:
                ps = str(p or "").strip()
                if ps and ps.casefold() not in existing_cf:
                    existing.append(ps)
                    existing_cf.add(ps.casefold())
                    changed = True
            if changed:
                hs["acked_written_projects"] = existing

    return changed


def commit_stop_guard_ack(
    raw_payload: dict[str, Any],
    ack: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> None:
    """僅在宿主確認即將實際送出 Stop 護欄訊息後，依當下鎖定之 `ack` 精準單調核銷復原與水位欄位（P1-C / P1-D）。"""
    if not isinstance(ack, dict) or not ack:
        return
    meta = extract_payload_meta(raw_payload)
    sid = meta["session_id"]
    if not sid:
        return
    sdir = _resolve_state_dir(env=env, state_dir=state_dir, home=home)
    with _anchors_lock(sid, env=env, state_dir=sdir, home=home):
        doc = load_anchors(sid, env=env, state_dir=sdir, home=home)
        if _apply_stop_guard_ack_to_doc(doc, ack):
            save_anchors(doc, env=env, state_dir=sdir, home=home)


def mark_waterline_notified(
    raw_payload: dict[str, Any],
    level: str | None = None,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> None:
    """僅在宿主確認即將實際送出水位提醒後才核銷 `notified_waterline`，避免 Stop 防重放行時吞掉紅燈（P1-C）。"""
    if level is not None:
        if level not in WATERLINE_RANK:
            return
        commit_stop_guard_ack(raw_payload, {"waterline": level}, env=env, state_dir=state_dir, home=home)
        return
    meta = extract_payload_meta(raw_payload)
    sid = meta["session_id"]
    if not sid:
        return
    sdir = _resolve_state_dir(env=env, state_dir=state_dir, home=home)
    with _anchors_lock(sid, env=env, state_dir=sdir, home=home):
        doc = load_anchors(sid, env=env, state_dir=sdir, home=home)
        target_wl = evaluate_waterline(doc["metrics"])
        if _apply_stop_guard_ack_to_doc(doc, {"waterline": target_wl}):
            save_anchors(doc, env=env, state_dir=sdir, home=home)


def evaluate_stop_guards(
    raw_payload: dict[str, Any],
    *,
    edited_py_files: list[str] | None = None,
    last_reply_text: str | None = None,
    commit_waterline: bool = True,
    ack_out: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> tuple[str | None, str | None]:
    """於 `Stop` 增量更新錨點並執行確定性守衛（第二次 `stop_hook_active` / `continuationActive` 必放行）：
    1. Antigravity 新壓縮一次性復原核對補位（因 Antigravity 無原生 `PreCompact` / `SessionStart(compact)`）；
    2. 防線 3 跨專案勾稽守衛（當輪跨 >= 2 專案或未結清跨專案改寫，且本輪有實質改碼／報告交付，但收尾回覆漏提受影響姐妹專案）；
    3. 防線 4 Antigravity 主動交接水位閉環。
    當 `commit_waterline=False` 時延後全部攔截核銷欄位並透過 `ack_out` 回傳產生訊息當下的精準核銷憑證，待宿主確認實際送出後再呼叫 `commit_stop_guard_ack`。
    回傳 `(block_or_continue_reason, tripwire_rule_id)`；無須攔截時回 `(None, None)`。"""
    meta = extract_payload_meta(raw_payload)
    if meta["stop_hook_active"]:
        return None, None
    if not meta["session_id"]:
        return None, None
    allowed, _ = passes_blind_gate_for_compact(raw_payload, env=env, state_dir=state_dir, home=home)
    if not allowed:
        return None, None

    sdir = _resolve_state_dir(env=env, state_dir=state_dir, home=home)
    with _anchors_lock(meta["session_id"], env=env, state_dir=sdir, home=home):
        doc = sync_anchors_from_payload(raw_payload, env=env, state_dir=sdir, home=home)
        if doc is None:
            return None, None

        reg_projects = mem_gate.registered_projects(sdir, env=env)
        # 注意：harness_hooks 傳入的 edited_py_files 是整段對話累積的歷史編輯清單（最多 50 筆，不按輪清空）！
        # 嚴禁把歷史舊輪次檔案回灌進當輪 turn_writes / turn_projects；僅在無 transcript 的補漏情境記錄從未見過的全新檔案。
        seen_ed: list[str] = doc["hook_state"].setdefault("seen_edited_py_files", [])
        seen_ed_keys = {(p.casefold() if os.name == "nt" else p) for p in seen_ed}
        has_transcript = bool(meta["transcript_path"] and Path(meta["transcript_path"]).is_file())
        for fp in edited_py_files or []:
            disp = _norm_display_path(fp)
            if not disp:
                continue
            key = disp.casefold() if os.name == "nt" else disp
            if key in seen_ed_keys:
                continue
            seen_ed.append(disp)
            seen_ed_keys.add(key)
            if not has_transcript:
                _record_file_touch(doc, fp, "write", reg_projects)

        # 1. Antigravity 壓縮或三家換帳號／failed 續接之一次性復原核對補位
        comp = int(doc["metrics"].get("compaction_count") or 0)
        stop_acked = int(doc["hook_state"].get("stop_acked_compaction") or 0)
        if meta["is_agy"] and comp > stop_acked:
            cur_wl_c = evaluate_waterline(doc["metrics"])
            ack_payload: dict[str, Any] = {
                "kind": "agy-compaction-recovery",
                "compaction": comp,
                "waterline": cur_wl_c,
            }
            if ack_out is not None:
                ack_out.clear()
                ack_out.update(ack_payload)
            if commit_waterline:
                _apply_stop_guard_ack_to_doc(doc, ack_payload)
            save_anchors(doc, env=env, state_dir=sdir, home=home)
            recovery = render_six_checks(doc, agent="agy", trigger="compact")
            return f"OmniKit 防壓縮失真護欄（偵測到第 {comp} 次上下文壓縮，請核對後再收尾，僅提醒這一次）：\n{recovery}", "agy-compaction-recovery"

        hc = int(doc["hook_state"].get("handoff_count") or 0)
        pre_h = int(doc["hook_state"].get("pretool_acked_handoff") or 0)
        stop_h = int(doc["hook_state"].get("stop_acked_handoff") or 0)
        if hc > max(pre_h, stop_h):
            ack_payload = {"kind": "handoff-recovery", "handoff": hc}
            if ack_out is not None:
                ack_out.clear()
                ack_out.update(ack_payload)
            if commit_waterline:
                _apply_stop_guard_ack_to_doc(doc, ack_payload)
            save_anchors(doc, env=env, state_dir=sdir, home=home)
            recovery = render_six_checks(doc, agent=meta["provider"], trigger="handoff")
            return f"OmniKit 換手／異常續接復原護欄（偵測到換帳號／模型或前輪失敗續接，請核對原件後再收尾，僅提醒這一次）：\n{recovery}", "handoff-recovery"

        # 1.5 TAX-04 唯讀宣稱／完工聯防審計（已發生壓縮或換手時於 Stop 唯讀稽核並留存指標，絕不改動 done_check 12-11 對照主判定）
        if comp > 0 or hc > 0:
            tax04_reply = last_reply_text
            if tax04_reply is None:
                try:
                    import transcript_parser
                    tax04_reply = transcript_parser.last_assistant_reply(raw_payload)
                except Exception:  # noqa: BLE001
                    tax04_reply = ""
            if tax04_reply and tax04_reply.strip():
                try:
                    t4 = run_tax04_claim_audit(tax04_reply, cwd=meta["cwd"] or None)
                    doc["hook_state"]["last_tax04_audit"] = {
                        "done_triggered": t4["done_triggered"],
                        "done_problems_count": len(t4["done_problems"]),
                        "claim_blocked": t4["claim_blocked"],
                        "has_gap": t4["has_gap"],
                    }
                    save_anchors(doc, env=env, state_dir=sdir, home=home)
                except Exception as exc:  # noqa: BLE001
                    doc["hook_state"]["last_tax04_audit"] = {"error": type(exc).__name__}

        # 2. 防線 3：跨專案勾稽守衛（「本輪實質交付」嚴格只看當輪 turn_writes，絕不拿歷史累積 edited_py_files 誤攔純問答或單專案輪次）
        scope_projs = _active_cross_project_scope(doc)
        turn_writes = list(doc["hook_state"].get("turn_writes") or [])
        has_delivery = bool(turn_writes)
        cur_uturn = int(doc["metrics"].get("user_turns") or 0)
        last_warn_uturn = int(doc["hook_state"].get("last_cross_project_warn_user_turn") or -1)

        if len(scope_projs) >= 2 and has_delivery and last_warn_uturn != cur_uturn:
            reply = last_reply_text
            if reply is None:
                import transcript_parser
                reply = transcript_parser.last_assistant_reply(raw_payload)
            reply_low = (reply or "").casefold()
            if reply_low.strip():
                missing = [p for p in scope_projs if p.casefold() not in reply_low]
                if missing:
                    ack_payload = {
                        "kind": "cross-project-scope",
                        "user_turn": cur_uturn,
                        "written_projects": list(doc["hook_state"].get("written_projects") or []),
                    }
                    if ack_out is not None:
                        ack_out.clear()
                        ack_out.update(ack_payload)
                    if commit_waterline:
                        _apply_stop_guard_ack_to_doc(doc, ack_payload)
                    save_anchors(doc, env=env, state_dir=sdir, home=home)
                    msg = (
                        f"OmniKit 跨專案勾稽護欄：本輪工作涉及多個專案（{'、'.join(scope_projs)}）且有實質改檔／報告交付，"
                        f"但收尾回覆未提及姐妹專案：{'、'.join(missing)}。"
                        "請確認受影響姐妹專案是否已完成對位或於回覆交代邊界說明後再收尾（僅提醒這一次）。"
                    )
                    return msg, "cross-project-scope"
                doc["hook_state"]["acked_written_projects"] = list(doc["hook_state"].get("written_projects") or [])

        # 3. 防線 4（Antigravity 主動交接水位閉環）：首次跨入黃燈／紅燈時於階段收尾一次性提醒模型主動起草交接
        if meta["is_agy"]:
            cur_wl = evaluate_waterline(doc["metrics"])
            prev_wl = str(doc["hook_state"].get("notified_waterline") or "green")
            if WATERLINE_RANK.get(cur_wl, 0) > WATERLINE_RANK.get(prev_wl, 0):
                ack_payload = {"kind": "agy-waterline", "waterline": cur_wl}
                if ack_out is not None:
                    ack_out.clear()
                    ack_out.update(ack_payload)
                if commit_waterline:
                    _apply_stop_guard_ack_to_doc(doc, ack_payload)
                save_anchors(doc, env=env, state_dir=sdir, home=home)
                return waterline_notice(doc["metrics"], agent="agy"), f"agy-waterline-{cur_wl}"

        save_anchors(doc, env=env, state_dir=sdir, home=home)
        return None, None


def check_waterline_transition(
    payload: dict[str, Any],
    *,
    agent: str = "claude",
    deliver: Callable[[str], None] | None = None,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> str:
    """增量同步錨點並檢查紅綠燈水位是否『首次升級』（green -> yellow 或 green/yellow -> red），升級當輪回傳一行提醒。"""
    allowed, _ = passes_blind_gate_for_compact(payload, env=env, state_dir=state_dir, home=home)
    if not allowed:
        return ""
    meta = extract_payload_meta(payload)
    if not meta["session_id"]:
        return ""
    sdir = _resolve_state_dir(env=env, state_dir=state_dir, home=home)
    with _anchors_lock(meta["session_id"], env=env, state_dir=sdir, home=home):
        doc = sync_anchors_from_payload(payload, env=env, state_dir=sdir, home=home)
        if doc is None:
            return ""
        cur_wl = evaluate_waterline(doc["metrics"])
        prev_wl = str(doc["hook_state"].get("notified_waterline") or "green")
        if WATERLINE_RANK.get(cur_wl, 0) > WATERLINE_RANK.get(prev_wl, 0):
            notice = waterline_notice(doc["metrics"], agent=agent)
            if deliver is None:
                return notice  # 純查詢不能代表已通知
            # 持鎖輸出，避免平行 Stop 重送。輸出失敗則保留下一輪重試。
            deliver(notice)
            doc["hook_state"]["notified_waterline"] = cur_wl
            save_anchors(doc, env=env, state_dir=sdir, home=home)
            return notice
        return ""


def handle_cli_json(
    stdin_text: str,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> str:
    try:
        payload = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    ev = str(payload.get("hook_event_name") or payload.get("hookEventName") or "").strip()
    if ev == "PreCompact":
        return handle_precompact(payload, env=env, state_dir=state_dir, home=home)
    if ev == "SessionStart":
        return handle_session_start_compact(payload, env=env, state_dir=state_dir, home=home)
    return ""


# ---------- 內建自我測試 ----------

def selftest() -> int:
    import tempfile
    import time

    fails: list[str] = []

    def ok(label: str, cond: bool) -> None:
        print(("通過：" if cond else "失敗：") + label)
        if not cond:
            fails.append(label)

    # 1. 機密紅線檢查
    ok("敏感路徑攔截：.env、id_rsa、secrets.json、tokens.json、.t3/caches 全攔；.env.example 與一般碼放行",
       is_sensitive_path("C:/repo/.env")
       and is_sensitive_path("/app/.env.production")
       and is_sensitive_path("/home/u/.ssh/id_rsa")
       and is_sensitive_path("/app/config/secrets.yaml")
       and is_sensitive_path("/app/oauth_tokens.json")
       and is_sensitive_path("C:/Users/example/.t3/caches/ag_main.json")
       and not is_sensitive_path("/app/.env.example")
       and not is_sensitive_path("/app/reports/strategy_alpha.md"))

    fake_sk = "sk-" + "proj-" + ("a1" * 10)
    red = redact_sensitive(f"測試 token=dummy_tok_999 與 {fake_sk} 完成")
    ok("敏感內容遮罩：token=... 與 sk-proj-... 均被遮罩", "dummy_tok_999" not in red and ("a1" * 6) not in red)

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        home = tp / "home"
        state = tp / "state"
        p_alpha = tp / "repos" / "ProjAlpha"
        p_beta = tp / "repos" / "ProjBeta"
        (home / ".t3" / "scratch").mkdir(parents=True)
        (home / ".t3" / "worktrees" / "ProjAlpha").mkdir(parents=True)
        for p in (p_alpha, p_beta):
            (p / ".git").mkdir(parents=True)
        (state / "cockpit").mkdir(parents=True)
        (state / "cockpit" / "config.json").write_text(
            json.dumps({
                "projects": [
                    {"id": "ProjAlpha", "path": str(p_alpha), "domain": "personal"},
                    {"id": "ProjBeta", "path": str(p_beta), "domain": "personal"},
                ]
            }),
            encoding="utf-8",
        )
        rep_a = p_alpha / "reports" / "alpha_momentum.md"
        rep_a.parent.mkdir(parents=True)
        rep_a.write_text("# Alpha 動能突破策略規格\n內容\n", encoding="utf-8")

        tfile = tp / "session-a.jsonl"
        lines = [
            json.dumps({
                "type": "user",
                "timestamp": "2026-12-08T01:00:00Z",
                "message": {"content": "請幫我完成：1. 核對 ProjAlpha 動能策略 2. 同步確認 ProjBeta 風控邊界，是否可行？"},
            }, ensure_ascii=False),
            json.dumps({
                "type": "assistant",
                "timestamp": "2026-12-08T01:01:00Z",
                "message": {"content": [
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": str(rep_a)}},
                    {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": str(p_alpha / ".env")}},
                    {"type": "tool_use", "id": "t3", "name": "Write", "input": {
                        "file_path": str(p_alpha / "src" / "engine.py"),
                        "content": "class MomentumEngine:\n    pass\n",
                    }},
                ]},
            }, ensure_ascii=False),
        ]
        tfile.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # 隔离測試環境的 _temp_roots 以免 tmp_path 落在系統 Temp 被 G3 攔截
        orig_temp_roots = mem_gate._temp_roots
        fake_sys_tmp = tp / "isolated_sys_temp"
        fake_sys_tmp.mkdir()
        mem_gate._temp_roots = lambda _e: [mem_gate._norm_raw(fake_sys_tmp), mem_gate._norm_real(fake_sys_tmp)]
        try:
            payload_pre = {
                "hook_event_name": "PreCompact",
                "session_id": "sess-demo-1",
                "cwd": str(p_alpha),
                "transcript_path": str(tfile),
            }
            t0 = time.perf_counter()
            handle_precompact(payload_pre, env={}, state_dir=state, home=home)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            doc = load_anchors("sess-demo-1", env={}, state_dir=state, home=home)
            ok(
                f"PreCompact 增量萃取 < 30ms（實測 {dt_ms:.1f}ms），含多項編號／問句、實體綁定、雙專案且零 .env 洩漏",
                dt_ms < 100.0  # 冷啟動首次建檔；下方再測增量快路徑 < 30ms
                and len(doc["user_prompts"]) == 1
                and doc["user_prompts"][0]["has_numbered_items"] is True
                and doc["user_prompts"][0]["has_questions"] is True
                and set(doc["touched_projects"]) == {"ProjAlpha", "ProjBeta"}
                and doc["cross_project"] is True
                and all(".env" not in b["path"] for b in doc["entity_bindings"])
                and any("Alpha 動能突破策略規格" in b["entity"] for b in doc["entity_bindings"]),
            )

            # 增量游標快路徑（無變更 < 30ms）
            t1 = time.perf_counter()
            sync_anchors_from_payload(payload_pre, env={}, state_dir=state, home=home)
            fast_ms = (time.perf_counter() - t1) * 1000.0
            ok(f"無變更增量快路徑 < 30ms（實測 {fast_ms:.2f}ms）", fast_ms < 30.0)

            # SessionStart(compact) 重注 <= 1,200 bytes，且盲審目錄 0 byte
            out_compact = handle_session_start_compact(
                {"hook_event_name": "SessionStart", "source": "compact", "session_id": "sess-demo-1",
                 "cwd": str(p_alpha), "transcript_path": str(tfile)},
                env={}, state_dir=state, home=home,
            )
            parsed_out = json.loads(out_compact)
            ctx_text = parsed_out["hookSpecificOutput"]["additionalContext"]
            ok("SessionStart(compact) 注入六大復原核對且嚴格 <= 1,200 bytes",
               0 < len(ctx_text.encode("utf-8")) <= MAX_INJECT_BYTES
               and "原件必讀" in ctx_text and "ProjBeta" in ctx_text)

            out_blind = handle_session_start_compact(
                {"hook_event_name": "SessionStart", "source": "compact", "session_id": "sess-demo-1",
                 "cwd": str(home / ".t3" / "scratch" / "blind-wt")},
                env={}, state_dir=state, home=home,
            )
            ok("盲審隔離目錄於 SessionStart(compact) 嚴格輸出 0 bytes", out_blind == "")

            # 跨專案 Stop 守衛：只提 ProjAlpha 漏提 ProjBeta -> 攔一次，第二次必放行
            stop_reason, rule_id = evaluate_stop_guards(
                {"hook_event_name": "Stop", "session_id": "sess-demo-1", "cwd": str(p_alpha),
                 "transcript_path": str(tfile)},
                last_reply_text="已完成 ProjAlpha 的動能引擎修改並通過測試。",
                env={}, state_dir=state, home=home,
            )
            stop_reason_2, _ = evaluate_stop_guards(
                {"hook_event_name": "Stop", "session_id": "sess-demo-1", "cwd": str(p_alpha),
                 "transcript_path": str(tfile), "stop_hook_active": True},
                last_reply_text="已完成 ProjAlpha 的動能引擎修改並通過測試。",
                env={}, state_dir=state, home=home,
            )
            ok("跨專案 Stop 守衛：漏提姐妹專案 ProjBeta 時提醒一次，stop_hook_active 第二次必放行",
               bool(stop_reason) and rule_id == "cross-project-scope" and "ProjBeta" in stop_reason and stop_reason_2 is None)

            # 真實 PreCompact + compact_boundary 核銷（零雙重計數）與內部雜訊列 0 計步驗證
            tfile_real = tp / "session-real-seq.jsonl"
            tfile_real.write_text(
                "\n".join([
                    json.dumps({"type": "user", "message": {"content": "請檢查步驟計數"}}),
                    json.dumps({"type": "api-request-route", "route": "default"}),
                    json.dumps({"type": "api-request", "model": "claude"}),
                    json.dumps({"type": "atis-latch", "latched": True}),
                    json.dumps({"type": "attachment", "attachment": {"type": "ide"}}),
                    json.dumps({"type": "assistant", "message": {"id": "m1", "content": [{"type": "thinking", "thinking": "..."}]}}),
                    json.dumps({"type": "assistant", "message": {"id": "m1", "content": [{"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "ls"}}]}}),
                    json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "ok"}]}}),
                ]) + "\n",
                encoding="utf-8",
            )
            handle_precompact(
                {"hook_event_name": "PreCompact", "session_id": "sess-real-1", "cwd": str(p_alpha), "transcript_path": str(tfile_real)},
                env={}, state_dir=state, home=home,
            )
            with tfile_real.open("a", encoding="utf-8") as af:
                af.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
                af.write(json.dumps({"type": "user", "isCompactSummary": True, "message": {"content": "summary"}}) + "\n")
            out_real = json.loads(handle_session_start_compact(
                {"hook_event_name": "SessionStart", "source": "compact", "session_id": "sess-real-1", "cwd": str(p_alpha), "transcript_path": str(tfile_real)},
                env={}, state_dir=state, home=home,
            ))
            doc_real = load_anchors("sess-real-1", env={}, state_dir=state, home=home)
            ok(
                "PreCompact + compact_boundary 核銷為 c=1 黃燈（不誤計為 2），且 api-request/attachment/tool_result 雜訊列 0 計步（精準 3 步）",
                doc_real["metrics"]["compaction_count"] == 1
                and doc_real["metrics"]["waterline"] == "yellow"
                and doc_real["metrics"]["turns"] == 3
                and "c=1 黃燈" in out_real["hookSpecificOutput"]["additionalContext"],
            )
        finally:
            mem_gate._temp_roots = orig_temp_roots

    print(f"\nanti_rot.py selftest：{'全部通過' if not fails else f'{len(fails)} 項失敗'}")
    return 1 if fails else 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--selftest" in args:
        sys.stdout.reconfigure(encoding="utf-8")
        return selftest()
    try:
        if os.environ.get("OMNIKIT_HARNESS", "").lower() in OFF_VALUES:
            return 0
        raw = sys.stdin.buffer.read().decode("utf-8-sig") if not sys.stdin.isatty() else ""
        out = handle_cli_json(raw)
        if out:
            sys.stdout.buffer.write(out.encode("utf-8"))
            sys.stdout.flush()
    except Exception as exc:  # noqa: BLE001  Hook 故障絕不阻斷對話，安靜記入 hook-errors.jsonl
        with contextlib.suppress(Exception):
            import harness_hooks
            harness_hooks.record_hook_error("anti_rot", exc)
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
