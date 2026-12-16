# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""輸出預算確定性守衛（Output Budget Stop Guard，Phase B）。

為什麼要有：常駐規則（data/rules/baseline.md）屬機率性提示，長對話後容易回漂。
本模組於 Stop 階段進行純標準庫確定性量測（不呼叫外部 API、不依賴 pyyaml）：
1. 扣除 fenced code block（CommonMark ``` / ~~~）與 OmniKit sentinel 區塊後，
   量測純散文非空行數（prose_lines）與字數（prose_chars）。
2. 偵測結構雜訊：
   - 5 欄以上 Markdown 表格（wide-table；若啟用 OMNIKIT_DONE_CHECK=block 且該表
     為標準完工回執表，則免判以免與 done_check 互打）。
   - 純散文中以行內反引號包住的 URL 或 Markdown 連結（backticked-link）。
3. 豁免條件：
   - 使用者本輪明確要求展開／詳細／逐條／教學／寫報告（user-requested-detail），
     並排除否定句（如「不要太詳細」「not detailed」）。
   - 純報告內容已外移至檔案並附連結，且非連結散文行仍在預算內（report-in-file）。
4. 模式（優先序：OMNIKIT_OUTPUT_BUDGET 環境變數 > kit.yaml active_profile.output_budget.mode > 預設 log）：
   - off：完全停用，不讀不寫。
   - log（預設）：僅落盤純指標至 <state>/harness/output-budget.jsonl，絕不寫回覆原文。
   - enforce（亦接受 block）：於首次觸發時回傳阻擋（Claude/Codex: decision=block；
     Antigravity: decision=continue），並透過 stop_hook_active 與單次防重鎖確保
     同回合最多攔截一次，絕不死循環。

掛載方式：
- Claude Code 與 Antigravity：由 harness_hooks.py 的 Stop 事件直接呼叫 evaluate_stop()，
  不新增額外行程。
- Codex：codex_hooks.py 一支腳本對一個事件（harness_hooks.py 已掛 PreToolUse），
  故獨立以本檔作為 Stop hook（main()）。

用法：uv run engine/scripts/output_budget.py             從 stdin 讀 Stop hook 輸入
      uv run engine/scripts/output_budget.py --selftest
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import transcript_parser

OFF_TOKENS = frozenset({"0", "off", "false", "no", "none"})
ON_TOKENS = frozenset({"1", "on", "true", "yes"})

# 12 行日常目標 + 4 行寬限，避免邊界 1–2 行抖動誤攔；可由環境變數或 kit.yaml 覆寫
DEFAULT_MAX_PROSE_LINES = 16
DEFAULT_MAX_PROSE_CHARS = 1200
DEFAULT_MAX_TABLE_COLS = 4

LOG_FILENAME = "output-budget.jsonl"
MAX_LOG_BYTES = 2 * 1024 * 1024
GUARD_TTL_SECONDS = 120.0
MIN_BOUND = 1
MAX_LINES_CAP = 500
MAX_CHARS_CAP = 100_000

_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_INLINE_CODE_RE = re.compile(r"(`+)(.+?)\1")
_BARE_LINK_RE = re.compile(
    r"^(?:(?:https?|file|t3-thread)://\S+|\[[^\]\n]+\]\([^)\n]+\))$",
    re.IGNORECASE,
)
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")
_REPORT_CUE_RE = re.compile(
    r"(?:詳見|已寫入|報告位於|完整報告|完整內容已|見檔案|請見|請看|written to|saved to|see file)",
    re.IGNORECASE,
)
_REPORT_LINK_RE = re.compile(
    r"(?:file://\S+|\[[^\]\n]+\]\([^)\n]*\.(?:md|html|htm|txt|pdf|json|csv|yaml|yml)(?:#[^)\n]*)?\))",
    re.IGNORECASE,
)
_USER_DETAIL_RE = re.compile(
    r"(?:"
    r"(?<!不要)(?<!不用)(?<!別)(?<!勿)(?<!不必)(?<!無須)(?<!無需)(?<!不需要)"
    r"(?:詳細|詳述|詳解|展開說明|展開講|請展開|幫我展開|完整說明|完整報告|完整列出|"
    r"逐條|逐行|逐項|逐一說明|一步一步|手把手|教學|教程|寫報告|寫一份報告|撰寫報告|"
    r"深入分析|深入說明|長文|全文列出|完整版)"
    r"|不用精簡|不要精簡|別精簡|不必精簡|不要縮寫|不要省略"
    r"|(?<![A-Za-z])(?<!not )(?<!no )(?<!don't )(?<!do not )"
    r"(?:in detail|detailed|elaborate|step[- ]by[- ]step|walkthrough|tutorial|"
    r"full report|write a report|comprehensive|exhaustive|deep dive|verbose|"
    r"don't summarize|do not summarize|do not abbreviate)(?![A-Za-z])"
    r")",
    re.IGNORECASE,
)
_HOOK_STOP_PREFIX = "Stop hook blocked termination:"
_SYSTEM_MSG_WRAP_RE = re.compile(r"^\s*<SYSTEM_MESSAGE>[\s\S]*?</SYSTEM_MESSAGE>\s*$", re.IGNORECASE)


def _split_lines_strict(text: str) -> list[str]:
    """嚴格以 CRLF／LF 切行，不誤切 U+2028／U+2029 等 Unicode 分隔符。"""
    return text.replace("\r\n", "\n").split("\n")


def _state_dir(env: dict[str, str] | os._Environ[str] | None = None) -> Path:
    e = os.environ if env is None else env
    raw = e.get("OMNIKIT_STATE_DIR") or e.get("OMNIKIT_STATE")
    if raw:
        return Path(raw)
    home = e.get("USERPROFILE") or e.get("HOME")
    return (Path(home) if home else Path.home()) / ".omnikit"


def _strip_yaml_comment(line: str) -> str:
    quote: str | None = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote and (i == 0 or line[i - 1] != "\\"):
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
    return line.rstrip()


def _normalize_mode(val: Any) -> str:
    if val is False:
        return "off"
    if val is True or val is None:
        return "log"
    s = str(val).strip().lower()
    if s in OFF_TOKENS:
        return "off"
    if s in ("enforce", "block"):
        return "enforce"
    return "log"


def _parse_int_bound(raw: Any, default: int, *, minimum: int = MIN_BOUND, maximum: int = MAX_CHARS_CAP) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = int(str(raw).strip().strip("'\""))
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


def _parse_kit_output_budget(txt: str) -> dict[str, Any]:
    """純標準庫解析 kit.yaml 中 active_profile.output_budget（支援縮排區塊、純量 off 與單行 flow mapping）。"""
    txt = txt.lstrip("\ufeff")
    lines = _split_lines_strict(txt)
    active = "default"
    for line in lines:
        clean = _strip_yaml_comment(line)
        m_act = re.match(r"^active_profile:\s*(\S+)", clean)
        if m_act:
            active = m_act.group(1).strip("'\"") or "default"
            break

    in_profiles = False
    prof_indent: int | None = None
    in_target_prof = False
    field_indent: int | None = None
    in_ob = False
    ob_indent: int | None = None
    out: dict[str, Any] = {}

    for raw in lines:
        clean = _strip_yaml_comment(raw)
        if not clean.strip():
            continue
        indent = len(clean) - len(clean.lstrip(" "))
        stripped = clean.strip()
        if indent == 0:
            in_profiles = stripped == "profiles:"
            prof_indent = field_indent = ob_indent = None
            in_target_prof = in_ob = False
            continue
        if not in_profiles:
            continue
        if prof_indent is None:
            prof_indent = indent
        if indent == prof_indent and stripped.endswith(":"):
            pname = stripped[:-1].strip("'\"")
            in_target_prof = pname == active
            field_indent = ob_indent = None
            in_ob = False
            continue
        if indent < prof_indent or not in_target_prof:
            if indent <= prof_indent:
                in_target_prof = in_ob = False
                field_indent = ob_indent = None
            continue
        if field_indent is None:
            field_indent = indent
        if indent == field_indent:
            in_ob = False
            ob_indent = None
            if stripped.startswith("done_check:"):
                dc_val = stripped[len("done_check:"):].strip().strip("'\"")
                if dc_val:
                    out["done_check"] = dc_val.lower()
                continue
            if stripped.startswith("output_budget:"):
                rest = stripped[len("output_budget:"):].strip()
                if not rest:
                    in_ob = True
                elif rest.startswith("{") and rest.endswith("}"):
                    inner = rest[1:-1]
                    for part in inner.split(","):
                        if ":" not in part:
                            continue
                        k, v = part.split(":", 1)
                        k = k.strip().strip("'\"")
                        v = v.strip().strip("'\"")
                        if k in ("mode", "max_lines", "max_chars"):
                            out[k] = v
                else:
                    out["mode"] = rest.strip("'\"")
            continue
        if in_ob and indent > field_indent:
            if ob_indent is None:
                ob_indent = indent
            if indent != ob_indent:
                continue
            if ":" in stripped:
                k, v = stripped.split(":", 1)
                k = k.strip().strip("'\"")
                v = v.strip().strip("'\"")
                if k in ("mode", "max_lines", "max_chars") and v:
                    out[k] = v
    return out


def config_of(env: dict[str, str] | os._Environ[str] | None = None) -> dict[str, Any]:
    """讀取有效設定：mode（off|log|enforce）、max_lines、max_chars。"""
    e = os.environ if env is None else env
    kit_cfg: dict[str, Any] = {}
    try:
        kit_f = _state_dir(e) / "kit.yaml"
        if kit_f.is_file():
            kit_cfg = _parse_kit_output_budget(kit_f.read_text(encoding="utf-8-sig", errors="replace"))
    except OSError:
        kit_cfg = {}

    if str(e.get("OMNIKIT_HARNESS", "")).strip().lower() in OFF_TOKENS:
        mode = "off"
    elif "OMNIKIT_OUTPUT_BUDGET" in e and str(e.get("OMNIKIT_OUTPUT_BUDGET", "")).strip() != "":
        mode = _normalize_mode(e.get("OMNIKIT_OUTPUT_BUDGET"))
    elif "mode" in kit_cfg:
        mode = _normalize_mode(kit_cfg["mode"])
    else:
        mode = "log"

    max_lines = _parse_int_bound(
        e.get("OMNIKIT_OUTPUT_BUDGET_MAX_LINES", kit_cfg.get("max_lines")),
        DEFAULT_MAX_PROSE_LINES,
        minimum=MIN_BOUND,
        maximum=MAX_LINES_CAP,
    )
    max_chars = _parse_int_bound(
        e.get("OMNIKIT_OUTPUT_BUDGET_MAX_CHARS", kit_cfg.get("max_chars")),
        DEFAULT_MAX_PROSE_CHARS,
        minimum=MIN_BOUND,
        maximum=MAX_CHARS_CAP,
    )
    return {"mode": mode, "max_lines": max_lines, "max_chars": max_chars, "kit_done_check": str(kit_cfg.get("done_check") or "")}


def strip_fenced_code_blocks(text: str) -> tuple[str, int]:
    """依 CommonMark 規則移除 fenced code block，回傳 (純散文, 區塊數)。"""
    cleaned = transcript_parser.strip_injected_sentinels(text or "")
    lines = _split_lines_strict(cleaned)
    out: list[str] = []
    close_re: re.Pattern[str] | None = None
    blocks = 0
    for ln in lines:
        if close_re is None:
            m = _FENCE_OPEN_RE.match(ln)
            if m:
                marker = m.group(1)
                info = m.group(2)
                # CommonMark：反引號圍欄的 info string 不得包含反引號
                if marker[0] == "`" and "`" in info:
                    out.append(ln)
                    continue
                close_re = re.compile(rf"^ {{0,3}}{re.escape(marker[0])}{{{len(marker)},}}[ \t]*$")
                blocks += 1
                continue
            out.append(ln)
        elif close_re.match(ln):
            close_re = None
    return "\n".join(out), blocks


def _split_md_table_row(line: str) -> list[str]:
    s = line.strip()
    s = s.removeprefix("|")
    if s.endswith("|") and not s.endswith(r"\|"):
        s = s[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", s)]


def _is_md_table_sep(line: str) -> int:
    if "|" not in line:
        return 0
    cells = _split_md_table_row(line)
    if len(cells) < 2:
        return 0
    if all(_TABLE_SEP_CELL_RE.match(c) for c in cells):
        return len(cells)
    return 0


def _detect_wide_tables(prose_lines_all: list[str], *, max_cols: int, ignore_done_receipt: bool) -> tuple[int, bool]:
    max_found = 0
    flagged = False
    for i in range(1, len(prose_lines_all)):
        sep_cols = _is_md_table_sep(prose_lines_all[i])
        if sep_cols == 0:
            continue
        header_line = prose_lines_all[i - 1]
        if "|" not in header_line:
            continue
        header_cells = _split_md_table_row(header_line)
        if len(header_cells) != sep_cols:
            continue
        max_found = max(max_found, sep_cols)
        if sep_cols > max_cols:
            if ignore_done_receipt and ("驗證層級" in header_line and "證據位置" in header_line):
                continue
            flagged = True
    return max_found, flagged


def _count_backticked_links(prose: str) -> int:
    count = 0
    for m in _INLINE_CODE_RE.finditer(prose):
        inner = m.group(2).strip()
        if _BARE_LINK_RE.match(inner):
            count += 1
    return count


def _last_user_message(raw_data: dict[str, Any], norm: dict[str, Any], is_agy: bool) -> str:
    for key in ("last_user_message", "user_message", "user_prompt", "prompt"):
        val = raw_data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    tr_path = norm.get("agy_transcript") if is_agy else norm.get("transcript_path")
    if not tr_path:
        tr_path = raw_data.get("transcript_path") or raw_data.get("transcriptPath") or ""
    if not tr_path or not Path(tr_path).is_file():
        return ""
    try:
        entries = transcript_parser.read_jsonl(tr_path)
    except OSError:
        return ""
    last_u = ""
    for item in transcript_parser.iter_content(entries, exclude_injected=True):
        if item.get("role") != "user":
            continue
        txt = (item.get("text") or "").strip()
        if not txt or _SYSTEM_MSG_WRAP_RE.match(txt):
            continue
        if _HOOK_STOP_PREFIX in txt and len(txt.splitlines()) <= 15:
            continue
        last_u = txt
    return last_u


def _detect_provider(raw_data: dict[str, Any], is_agy: bool, tr_path: str) -> str:
    if is_agy:
        return "antigravity"
    if "turn_id" in raw_data or "codex_session_id" in raw_data:
        return "codex"
    if tr_path and Path(tr_path).is_file():
        try:
            entries = transcript_parser.read_jsonl(tr_path)
            prov = transcript_parser.detect_provider(entries)
            if prov == "agy":
                return "antigravity"
            if prov in ("claude", "codex"):
                return prov
        except OSError:
            pass
    if "permission_mode" in raw_data or "hook_event_name" in raw_data:
        return "claude"
    return "unknown"


def _done_check_is_block(env: dict[str, str] | os._Environ[str] | None, *, kit_done_check: str = "") -> bool:
    e = os.environ if env is None else env
    v = str(e.get("OMNIKIT_DONE_CHECK", "") or "").strip().lower()
    if v == "block":
        return True
    if v in OFF_TOKENS or v == "log":
        return False
    return kit_done_check.strip().lower() == "block"


def analyze_reply(
    reply_text: str,
    *,
    user_text: str = "",
    max_lines: int = DEFAULT_MAX_PROSE_LINES,
    max_chars: int = DEFAULT_MAX_PROSE_CHARS,
    max_table_cols: int = DEFAULT_MAX_TABLE_COLS,
    done_check_block: bool = False,
) -> dict[str, Any]:
    """純函式分析回覆散文指標、違規代號與豁免原因。"""
    raw = reply_text or ""
    raw_lines_all = _split_lines_strict(raw)
    raw_lines = sum(1 for ln in raw_lines_all if ln.strip())
    raw_chars = sum(len(ln.strip()) for ln in raw_lines_all)

    prose, fenced_blocks = strip_fenced_code_blocks(raw)
    prose_lines_all = _split_lines_strict(prose)
    prose_lines = sum(1 for ln in prose_lines_all if ln.strip())
    prose_chars = sum(len(ln.strip()) for ln in prose_lines_all)

    has_done_path = bool(re.search(r"\.done(?:\b|[\s`'\"）)）])", raw))
    ignore_done_receipt = done_check_block and not has_done_path
    max_cols_found, wide_table = _detect_wide_tables(
        prose_lines_all, max_cols=max_table_cols, ignore_done_receipt=ignore_done_receipt
    )
    backticked_links = _count_backticked_links(prose)

    violations: list[str] = []
    if prose_lines > max_lines:
        violations.append("prose-lines")
    if prose_chars > max_chars:
        violations.append("prose-chars")
    if wide_table:
        violations.append("wide-table")
    if backticked_links > 0:
        violations.append("backticked-link")

    exempt_reason: str | None = None
    if violations:
        if user_text and _USER_DETAIL_RE.search(user_text):
            exempt_reason = "user-requested-detail"
        elif _REPORT_CUE_RE.search(prose) and _REPORT_LINK_RE.search(prose):
            non_link_lines = sum(
                1 for ln in prose_lines_all if ln.strip() and not _REPORT_LINK_RE.search(ln)
            )
            if non_link_lines <= max_lines and prose_chars <= max_chars and not wide_table and backticked_links == 0:
                exempt_reason = "report-in-file"

    return {
        "prose_lines": prose_lines,
        "prose_chars": prose_chars,
        "raw_lines": raw_lines,
        "raw_chars": raw_chars,
        "fenced_blocks": fenced_blocks,
        "max_table_cols": max_cols_found,
        "backticked_links": backticked_links,
        "violations": violations,
        "exempt_reason": exempt_reason,
    }


def _session_hash(sid: str) -> str:
    return hashlib.sha256(sid.encode("utf-8")).hexdigest()[:12] if sid else ""


def log_path(env: dict[str, str] | os._Environ[str] | None = None) -> Path:
    return _state_dir(env) / "harness" / LOG_FILENAME


def write_metric(
    *,
    provider: str,
    mode: str,
    action: str,
    session_id: str,
    metrics: dict[str, Any],
    env: dict[str, str] | os._Environ[str] | None = None,
) -> None:
    """只寫入純數值指標與規則代號至 output-budget.jsonl，絕不寫回覆或使用者原文。"""
    try:
        p = log_path(env)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.is_file() and p.stat().st_size >= MAX_LOG_BYTES:
            return
        row = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "hook": "output_budget",
            "provider": provider,
            "mode": mode,
            "action": action,
            "session_hash": _session_hash(session_id),
            "prose_lines": int(metrics["prose_lines"]),
            "prose_chars": int(metrics["prose_chars"]),
            "raw_lines": int(metrics["raw_lines"]),
            "raw_chars": int(metrics["raw_chars"]),
            "fenced_blocks": int(metrics["fenced_blocks"]),
            "max_table_cols": int(metrics["max_table_cols"]),
            "backticked_links": int(metrics["backticked_links"]),
            "violations": list(metrics["violations"]),
            "exempt_reason": metrics["exempt_reason"],
        }
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        return


def _format_block_reason(metrics: dict[str, Any], max_lines: int, max_chars: int) -> str:
    parts: list[str] = []
    vs = set(metrics["violations"])
    if "prose-lines" in vs:
        parts.append(f"純散文 {metrics['prose_lines']} 行超過上限 {max_lines} 行")
    if "prose-chars" in vs:
        parts.append(f"純散文 {metrics['prose_chars']} 字超過上限 {max_chars} 字")
    if "wide-table" in vs:
        parts.append(f"含 {metrics['max_table_cols']} 欄大表（上限 {DEFAULT_MAX_TABLE_COLS} 欄）")
    if "backticked-link" in vs:
        parts.append(f"有 {metrics['backticked_links']} 處網址／連結被反引號包裹")
    detail = "、".join(parts)
    return (
        f"OmniKit 輸出預算守衛：{detail}（已扣除程式碼區塊）。"
        "請精簡為要點回覆（詳情外移檔案附連結、網址／連結勿包反引號、改 3 行精簡驗證），再收尾（僅擋這一次）。"
    )


def evaluate_stop(
    raw_data: dict[str, Any],
    *,
    reply_text: str | None = None,
    env: dict[str, str] | os._Environ[str] | None = None,
) -> dict[str, Any]:
    """評估單次 Stop 事件，回傳結構化結果（不寫阻擋鎖檔，由呼叫端決定是否真正攔截並再寫日誌）。

    回傳鍵：
    - mode: off | log | enforce
    - provider: claude | codex | antigravity | unknown
    - should_block: bool（僅 mode==enforce 且有未豁免違規時為 True）
    - reason: str（should_block 時的阻擋理由）
    - should_log: bool
    - default_action: logged | exempt | blocked | none
    - metrics: dict
    - session_id: str
    - is_agy: bool
    """
    cfg = config_of(env)
    norm, is_agy = transcript_parser.normalize(raw_data if isinstance(raw_data, dict) else {})
    sid = str(
        norm.get("session_id")
        or (raw_data.get("session_id") if isinstance(raw_data, dict) else "")
        or (raw_data.get("sessionId") if isinstance(raw_data, dict) else "")
        or (raw_data.get("conversationId") if isinstance(raw_data, dict) else "")
        or ""
    )
    if cfg["mode"] == "off":
        return {
            "mode": "off",
            "provider": "antigravity" if is_agy else "unknown",
            "should_block": False,
            "reason": "",
            "should_log": False,
            "default_action": "none",
            "metrics": {},
            "session_id": sid,
            "is_agy": is_agy,
        }

    tr_path = str(
        (norm.get("agy_transcript") if is_agy else norm.get("transcript_path"))
        or (raw_data.get("transcript_path") if isinstance(raw_data, dict) else "")
        or (raw_data.get("transcriptPath") if isinstance(raw_data, dict) else "")
        or ""
    )
    text = reply_text if isinstance(reply_text, str) else transcript_parser.last_assistant_reply(raw_data)
    if (not text or not text.strip()) and tr_path and Path(tr_path).is_file():
        # Codex Stop 時若尚未寫入 task_complete，從 iter_content 回退取最後一則 assistant 訊息
        try:
            entries = transcript_parser.read_jsonl(tr_path)
            for item in transcript_parser.iter_content(entries, exclude_injected=True):
                if item.get("role") == "assistant" and (item.get("text") or "").strip():
                    text = item["text"]
        except OSError:
            pass
    if not text or not text.strip():
        return {
            "mode": cfg["mode"],
            "provider": "antigravity" if is_agy else "unknown",
            "should_block": False,
            "reason": "",
            "should_log": False,
            "default_action": "none",
            "metrics": {},
            "session_id": sid,
            "is_agy": is_agy,
        }

    provider = _detect_provider(raw_data if isinstance(raw_data, dict) else {}, is_agy, tr_path)
    user_text = _last_user_message(raw_data if isinstance(raw_data, dict) else {}, norm, is_agy)
    metrics = analyze_reply(
        text,
        user_text=user_text,
        max_lines=cfg["max_lines"],
        max_chars=cfg["max_chars"],
        done_check_block=_done_check_is_block(env, kit_done_check=str(cfg.get("kit_done_check") or "")),
    )

    e = os.environ if env is None else env
    log_all = str(e.get("OMNIKIT_OUTPUT_BUDGET_LOG_ALL", "")).strip().lower() in ON_TOKENS
    violations = metrics["violations"]
    exempt = metrics["exempt_reason"]

    if not violations:
        return {
            "mode": cfg["mode"],
            "provider": provider,
            "should_block": False,
            "reason": "",
            "should_log": log_all,
            "default_action": "logged" if log_all else "none",
            "metrics": metrics,
            "session_id": sid,
            "is_agy": is_agy,
        }

    if exempt:
        return {
            "mode": cfg["mode"],
            "provider": provider,
            "should_block": False,
            "reason": "",
            "should_log": True,
            "default_action": "exempt",
            "metrics": metrics,
            "session_id": sid,
            "is_agy": is_agy,
        }

    should_block = cfg["mode"] == "enforce"
    reason = _format_block_reason(metrics, cfg["max_lines"], cfg["max_chars"]) if should_block else ""
    return {
        "mode": cfg["mode"],
        "provider": provider,
        "should_block": should_block,
        "reason": reason,
        "should_log": True,
        "default_action": "blocked" if should_block else "logged",
        "metrics": metrics,
        "session_id": sid,
        "is_agy": is_agy,
    }


def _guard_file(sid: str, env: dict[str, str] | os._Environ[str] | None) -> Path:
    return _state_dir(env) / "harness" / f"output-budget-guard-{_session_hash(sid)}.json"


def _user_turn_count(tr_path: str) -> int | None:
    if not tr_path or not Path(tr_path).is_file():
        return None
    try:
        entries = transcript_parser.read_jsonl(tr_path)
    except OSError:
        return None
    return sum(
        1
        for item in transcript_parser.iter_content(entries, exclude_injected=True)
        if item.get("role") == "user" and _HOOK_STOP_PREFIX not in (item.get("text") or "")
    )


def _clear_guard(sid: str, env: dict[str, str] | os._Environ[str] | None) -> None:
    if not sid:
        return
    try:
        _guard_file(sid, env).unlink(missing_ok=True)
    except OSError:
        return


def _consume_once_guard(sid: str, tr_path: str, env: dict[str, str] | os._Environ[str] | None) -> bool:
    """獨立模式（如 Codex）的單次防重：回傳 True 表示本次允許攔截，False 表示同回合已攔過一次。"""
    if not sid:
        return False  # 無 session_id 無法追蹤狀態時保守放行，杜絕死循環
    gf = _guard_file(sid, env)
    now_ts = time.time()
    turns = _user_turn_count(tr_path)
    try:
        if gf.is_file():
            doc = json.loads(gf.read_text(encoding="utf-8-sig"))
            if isinstance(doc, dict) and doc.get("blocked"):
                prev_ts = float(doc.get("ts") or 0.0)
                prev_turns = doc.get("user_turns")
                same_turn = (
                    (turns == prev_turns)
                    if isinstance(turns, int) and isinstance(prev_turns, int)
                    else (now_ts - prev_ts) < GUARD_TTL_SECONDS
                )
                if same_turn and (now_ts - prev_ts) < GUARD_TTL_SECONDS:
                    gf.unlink(missing_ok=True)
                    return False
        gf.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {"blocked": True, "ts": now_ts}
        if isinstance(turns, int):
            payload["user_turns"] = turns
        fd, tmp_name = tempfile.mkstemp(prefix=".ob-guard-", dir=str(gf.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload))
            os.replace(tmp, gf)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
    except (OSError, ValueError):
        return False
    return True


def handle(
    data: dict[str, Any],
    env: dict[str, str] | os._Environ[str] | None = None,
) -> dict[str, Any] | None:
    """獨立 Stop hook 入口（供 Codex 註冊與單元測試直接呼叫）。"""
    raw = data if isinstance(data, dict) else {}
    norm, is_agy = transcript_parser.normalize(raw)
    event = str(norm.get("hook_event_name") or raw.get("hook_event_name") or raw.get("hookEventName") or "")
    if event and event != "Stop":
        return {} if is_agy else None

    sid = str(norm.get("session_id") or raw.get("session_id") or raw.get("sessionId") or raw.get("conversationId") or "")
    tr_path = str(
        (norm.get("agy_transcript") if is_agy else norm.get("transcript_path"))
        or raw.get("transcript_path")
        or raw.get("transcriptPath")
        or ""
    )
    if is_agy:
        active_flag = bool(raw.get("continuationActive") or raw.get("stopHookActive") or raw.get("stop_hook_active"))
        explicit_flag = any(k in raw for k in ("continuationActive", "stopHookActive", "stop_hook_active"))
    else:
        active_flag = bool(raw.get("stop_hook_active"))
        explicit_flag = "stop_hook_active" in raw

    if active_flag:
        _clear_guard(sid, env)
        return {} if is_agy else None
    if explicit_flag:
        _clear_guard(sid, env)

    res = evaluate_stop(raw, env=env)
    if res["mode"] == "off":
        return {} if is_agy else None

    if not res["should_block"]:
        _clear_guard(sid, env)
        if res["should_log"]:
            write_metric(
                provider=res["provider"],
                mode=res["mode"],
                action=res["default_action"],
                session_id=sid,
                metrics=res["metrics"],
                env=env,
            )
        return {} if is_agy else None

    can_block = explicit_flag or _consume_once_guard(sid, tr_path, env)
    if can_block:
        write_metric(
            provider=res["provider"],
            mode=res["mode"],
            action="blocked",
            session_id=sid,
            metrics=res["metrics"],
            env=env,
        )
        return {"decision": "continue" if is_agy else "block", "reason": res["reason"]}

    write_metric(
        provider=res["provider"],
        mode=res["mode"],
        action="skipped_active" if sid else "logged",
        session_id=sid,
        metrics=res["metrics"],
        env=env,
    )
    return {} if is_agy else None


def _record_error(exc: BaseException, env: dict[str, str] | os._Environ[str] | None = None) -> None:
    try:
        p = _state_dir(env) / "harness" / "hook-errors.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.is_file() and p.stat().st_size > 512 * 1024:
            return
        msg = re.sub(r"[A-Za-z0-9_\-+/=.]{24,}", "<redacted>", " ".join(str(exc).split()))[:160]
        row = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "hook": "output_budget",
            "exc_type": type(exc).__name__,
            "msg": msg,
        }
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        return


def main() -> int:
    if "--selftest" in sys.argv[1:]:
        return selftest()
    try:
        if os.environ.get("OMNIKIT_HARNESS", "").strip().lower() in OFF_TOKENS:
            return 0
        raw_bytes = sys.stdin.buffer.read()
        data = json.loads(raw_bytes.decode("utf-8-sig") or "{}")
        out = handle(data if isinstance(data, dict) else {})
        if out is not None:
            sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    except Exception as exc:  # noqa: BLE001  fail-open，絕不卡住對話收尾
        _record_error(exc)
        return 0
    return 0


def selftest() -> int:
    fails: list[str] = []

    def ok(label: str, cond: bool) -> None:
        print(("通過：" if cond else "失敗：") + label)
        if not cond:
            fails.append(label)

    # 1. fenced code block 扣除（含 ``` 與 ~~~ 與未閉合）
    sample = "第一行\n```python\n" + "\n".join(f"x = {i}" for i in range(40)) + "\n```\n第二行\n"
    prose, blocks = strip_fenced_code_blocks(sample)
    ok("fenced code block 正確扣除且計數為 1", blocks == 1 and "x = 10" not in prose and "第一行" in prose and "第二行" in prose)

    # 2. 5 欄大表與反引號連結偵測（不誤殺指令）
    tbl = "| a | b | c | d | e |\n| --- | --- | --- | --- | --- |\n| 1 | 2 | 3 | 4 | 5 |\n"
    m_tbl = analyze_reply(tbl + "見 `https://example.com` 與 `curl https://example.com`")
    ok("偵測 5 欄大表與裸 URL 反引號，不誤殺 shell 指令",
       "wide-table" in m_tbl["violations"] and m_tbl["backticked_links"] == 1)

    # 3. 使用者詳述豁免與否定句排除
    long_reply = "\n".join(f"說明行 {i}" for i in range(25))
    ok("使用者要求詳細說明時豁免", analyze_reply(long_reply, user_text="請詳細展開說明")["exempt_reason"] == "user-requested-detail")
    ok("否定句「不要詳細」不豁免", analyze_reply(long_reply, user_text="不要詳細，簡短就好")["exempt_reason"] is None)

    # 4. log 與 enforce（單次防重）+ 禁寫原文
    with tempfile.TemporaryDirectory(prefix="ok-ob-self-") as td:
        st = Path(td) / "state"
        secret_sentinel = "UNIQUE_REPLY_SENTINEL_DO_NOT_LOG"
        bad_msg = secret_sentinel + "\n" + long_reply
        env_log = {"OMNIKIT_STATE_DIR": str(st), "OMNIKIT_OUTPUT_BUDGET": "log"}
        out_log = handle({"hook_event_name": "Stop", "session_id": "s1", "last_assistant_message": bad_msg}, env=env_log)
        raw_log = (st / "harness" / LOG_FILENAME).read_text(encoding="utf-8")
        ok("log 模式不攔截且落盤不含回覆原文", out_log is None and secret_sentinel not in raw_log and "prose-lines" in raw_log)

        env_enf = {"OMNIKIT_STATE_DIR": str(st), "OMNIKIT_OUTPUT_BUDGET": "enforce"}
        r1 = handle({"hook_event_name": "Stop", "session_id": "s2", "last_assistant_message": bad_msg}, env=env_enf)
        r2 = handle({"hook_event_name": "Stop", "session_id": "s2", "last_assistant_message": bad_msg}, env=env_enf)
        ok("enforce 模式無 stop_hook_active 時單次防重不死循環",
           isinstance(r1, dict) and r1.get("decision") == "block" and r2 is None)

    print(f"\n{'output_budget.py selftest：全部通過' if not fails else f'output_budget.py selftest：{len(fails)} 項失敗'}")
    return 0 if not fails else 1


if __name__ == "__main__":
    raise SystemExit(main())
