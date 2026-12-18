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
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import file_lock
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

_BQ_LAYER_RE = re.compile(r"^ {0,3}> ?")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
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
_FORCE_DETAIL_RE = re.compile(
    r"(?:不用精簡|不要精簡|別精簡|不必精簡|不要縮寫|不要省略|不要太精簡|"
    r"(?<![A-Za-z])(?:don't|do not)\s+(?:summarize|abbreviate|be brief)(?![A-Za-z]))",
    re.IGNORECASE,
)
_DETAIL_KEYWORD_RE = re.compile(
    r"(?:詳細|詳述|詳解|展開說明|展開講|請展開|幫我展開|完整說明|完整報告|完整列出|"
    r"逐條|逐行|逐項|逐一說明|一步一步|手把手|教學|教程|寫報告|寫一份報告|撰寫報告|"
    r"深入分析|深入說明|長文|全文列出|完整版|"
    r"(?<![A-Za-z])(?:in detail|detailed|elaborate|step[- ]by[- ]step|walkthrough|tutorial|"
    r"full report|write a report|comprehensive|exhaustive|deep dive|verbose)(?![A-Za-z]))",
    re.IGNORECASE,
)
_CLAUSE_BREAK_RE = re.compile(r"[。！？!?\n；;，,]+")
_NEGATION_RE = re.compile(
    r"(?:不要|不用|不必|無須|無需|不需要|不需|別|勿|切勿|請勿|免得|盡量不|盡量別|無須過|"
    r"(?<![A-Za-z])(?:do\s+not|don't|does\s+not|doesn't|did\s+not|didn't|not|never|no\s+need(?:\s+to|\s+for)?|avoid|skip|without)(?![A-Za-z]))",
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
    expect_scalar_start = True
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if quote == "'":
            if ch == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 2
                    continue
                quote = None
                expect_scalar_start = False
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
                expect_scalar_start = False
        elif expect_scalar_start and ch in ("'", '"'):
            quote = ch
            expect_scalar_start = False
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
        elif ch in (" ", "\t"):
            pass
        elif ch in ("{", "[", ",", ":"):
            expect_scalar_start = True
        else:
            expect_scalar_start = False
        i += 1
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


def _split_top_level_flow(inner: str) -> list[str]:
    """依巢狀深度與 YAML 1.2 引號規則切分 flow mapping 頂層逗號分隔項（僅在 token 首個非空白字元才啟用引號）。"""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    expect_scalar_start = True
    i, n = 0, len(inner)
    while i < n:
        ch = inner[i]
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and inner[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                quote = None
                expect_scalar_start = False
            i += 1
            continue
        if quote == '"':
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == '"':
                quote = None
                expect_scalar_start = False
            i += 1
            continue
        if expect_scalar_start and ch in ("'", '"'):
            quote = ch
            expect_scalar_start = False
            buf.append(ch)
        elif ch in ("{", "["):
            depth += 1
            expect_scalar_start = True
            buf.append(ch)
        elif ch in ("}", "]"):
            depth = max(0, depth - 1)
            expect_scalar_start = False
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf.clear()
            expect_scalar_start = True
        elif ch in (",", ":"):
            expect_scalar_start = True
            buf.append(ch)
        elif ch in (" ", "\t"):
            buf.append(ch)
        else:
            expect_scalar_start = False
            buf.append(ch)
        i += 1
    if buf:
        parts.append("".join(buf))
    return parts


def _split_top_level_kv(item: str) -> tuple[str, str] | None:
    quote: str | None = None
    expect_scalar_start = True
    i, n = 0, len(item)
    while i < n:
        ch = item[i]
        if quote == "'":
            if ch == "'":
                if i + 1 < n and item[i + 1] == "'":
                    i += 2
                    continue
                quote = None
                expect_scalar_start = False
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
                expect_scalar_start = False
        elif expect_scalar_start and ch in ("'", '"'):
            quote = ch
            expect_scalar_start = False
        elif ch == ":":
            return item[:i], item[i + 1:]
        elif ch in (" ", "\t"):
            pass
        else:
            expect_scalar_start = False
        i += 1
    return None


def _unquote_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        return re.sub(r'\\(["\\])', r"\1", inner)
    return s


_PROFILE_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_ANCHOR_PREFIX_RE = re.compile(r"^&([^\s,:\[\]{}]+)(?:\s+(.*))?$")
_ALIAS_RE = re.compile(r"^\*([^\s,:\[\]{}]+)$")
_YAML_FALSY_UNQUOTED = frozenset({"null", "~", "false", "off", "no", "n"})


def _is_quoted_scalar(raw: str) -> bool:
    s = raw.strip()
    return len(s) >= 2 and ((s[0] == "'" and s[-1] == "'") or (s[0] == '"' and s[-1] == '"'))


def _parse_yaml_int_zero_or_one(raw: str) -> int | None:
    """解析未加引號之 YAML 整數字面量（含 0x0、0o0、0b0、00、-0、+0、0x1 等）；僅當值為 0 或 1 時回傳。"""
    s = raw.strip()
    if not s or _is_quoted_scalar(s):
        return None
    num_s = s.replace("_", "")
    try:
        if re.fullmatch(r"[+-]?0+", num_s):
            iv = 0
        elif re.fullmatch(r"[+-]?0[0-7]+", num_s):
            iv = int(num_s, 8)
        elif re.fullmatch(r"[+-]?(?:0[xX][0-9a-fA-F]+|0[oO][0-7]+|0[bB][01]+|[0-9]+)", num_s):
            iv = int(num_s, 0)
        else:
            return None
    except ValueError:
        return None
    return iv if iv in (0, 1) else None


def _is_unquoted_yaml_null(raw: str) -> bool:
    s = raw.strip()
    if not s:
        return True
    if _is_quoted_scalar(s):
        return False
    return s.lower() in ("null", "~")


def _is_unquoted_yaml_falsy_active(raw: str) -> bool:
    """對齊 PyYAML + kit.load：未加引號之 null／~／false／off／no／n／0／0x0／0.0 在 YAML 1.1 中皆為 falsy，應退回 fallback_active。"""
    s = raw.strip()
    if not s:
        return True
    if _is_quoted_scalar(s):
        return False
    low = s.lower()
    if low in _YAML_FALSY_UNQUOTED:
        return True
    if _parse_yaml_int_zero_or_one(s) == 0:
        return True
    return bool(re.fullmatch(r"[+-]?(?:0+\.0*|\.0+)(?:[eE][+-]?[0-9]+)?", s))


def _parse_hook_bool(raw: str) -> bool | None:
    if _is_unquoted_yaml_null(raw):
        return None
    iv = _parse_yaml_int_zero_or_one(raw)
    if iv == 0:
        return False
    if iv == 1:
        return True
    val = _unquote_yaml_scalar(raw).strip().lower()
    if not val:
        return None
    if val in OFF_TOKENS:
        return False
    if val in ON_TOKENS:
        return True
    return None


def _strip_anchor_prefix(rest: str) -> tuple[str | None, str]:
    s = rest.strip()
    m = _ANCHOR_PREFIX_RE.match(s)
    if not m:
        return None, s
    return m.group(1), (m.group(2) or "").strip()


def _flow_brace_delta(text: str) -> int:
    """計算單行（已去除註解）在單／雙引號外的大括號淨增量。"""
    depth = 0
    quote: str | None = None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                quote = None
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    return depth


def _collect_balanced_flow(lines: list[str], start_idx: int, first_rest: str) -> tuple[str, int]:
    """從 start_idx 收集跨行 flow mapping（以 { 開頭直到配對的 } 閉合），回傳（單行合併文字, 結束行索引）。"""
    parts = [first_rest.strip()]
    depth = _flow_brace_delta(parts[0])
    idx = start_idx
    while depth > 0 and idx + 1 < len(lines):
        idx += 1
        nxt = _strip_yaml_comment(lines[idx]).strip()
        if not nxt:
            continue
        parts.append(nxt)
        depth += _flow_brace_delta(nxt)
    return " ".join(parts), idx


def _parse_hooks_value(rest: str, hooks_anchors: dict[str, dict[str, bool]] | None = None) -> dict[str, bool]:
    """解析單行（或已合併跨行）hooks 值（純量布林、flow mapping 或 *alias）；非合法值回空 dict。"""
    anchor, s = _strip_anchor_prefix(rest)
    if not s or s.startswith("["):
        return {}
    m_alias = _ALIAS_RE.match(s)
    if m_alias:
        res = dict((hooks_anchors or {}).get(m_alias.group(1), {}))
        if anchor and hooks_anchors is not None:
            hooks_anchors[anchor] = dict(res)
        return res
    if s.startswith("{"):
        if not s.endswith("}"):
            return {}
        res: dict[str, bool] = {}
        for part in _split_top_level_flow(s[1:-1]):
            fkv = _split_top_level_kv(part)
            if fkv is None:
                continue
            fk = _unquote_yaml_scalar(fkv[0])
            if fk not in ("warroom_hook", "home_watch"):
                continue
            fv = fkv[1].strip()
            if not fv or fv[0] in ("{", "["):
                res.pop(fk, None)
                continue
            parsed_b = _parse_hook_bool(fv)
            if parsed_b is None:
                res.pop(fk, None)
            else:
                res[fk] = parsed_b
        if anchor and hooks_anchors is not None:
            hooks_anchors[anchor] = dict(res)
        return res
    parsed_all = _parse_hook_bool(s)
    if parsed_all is not None:
        res = {"warroom_hook": parsed_all, "home_watch": parsed_all}
        if anchor and hooks_anchors is not None:
            hooks_anchors[anchor] = dict(res)
        return res
    return {}


def _parse_hooks_from_profile_flow(
    prof_flow: str, hooks_anchors: dict[str, dict[str, bool]] | None = None
) -> dict[str, bool]:
    """解析 profile 本身為 flow mapping（如 demo: {hooks: {warroom_hook: false}}）時的 hooks 設定。"""
    _, s = _strip_anchor_prefix(prof_flow)
    if not (s.startswith("{") and s.endswith("}")):
        return {}
    res: dict[str, bool] = {}
    for part in _split_top_level_flow(s[1:-1]):
        kv = _split_top_level_kv(part)
        if kv is None or _unquote_yaml_scalar(kv[0]) != "hooks":
            continue
        res = _parse_hooks_value(kv[1], hooks_anchors)
    return res


def _hooks_from_json_doc(doc: dict[str, Any], fallback_active: str) -> dict[str, bool]:
    """解析 JSON 格式（合法 YAML 1.2 子集）kit.yaml 的 active_profile.hooks，對齊 kit.load 語意。"""
    raw_act = doc.get("active_profile")
    act = str(raw_act) if raw_act else fallback_active
    profs = doc.get("profiles")
    if not isinstance(profs, dict):
        return {}
    pspec = profs.get(act)
    if not isinstance(pspec, dict) or "hooks" not in pspec:
        return {}
    val = pspec.get("hooks")
    if isinstance(val, bool):
        return {"warroom_hook": val, "home_watch": val}
    if isinstance(val, int):
        if val == 0:
            return {"warroom_hook": False, "home_watch": False}
        if val == 1:
            return {"warroom_hook": True, "home_watch": True}
        return {}
    if isinstance(val, str):
        low = val.strip().lower()
        if low in OFF_TOKENS:
            return {"warroom_hook": False, "home_watch": False}
        if low in ON_TOKENS:
            return {"warroom_hook": True, "home_watch": True}
        return {}
    if not isinstance(val, dict):
        return {}
    out: dict[str, bool] = {}
    for k in ("warroom_hook", "home_watch"):
        v = val.get(k)
        if isinstance(v, bool):
            out[k] = v
        elif isinstance(v, int) and v in (0, 1):
            out[k] = bool(v)
        elif isinstance(v, str):
            low = v.strip().lower()
            if low in OFF_TOKENS:
                out[k] = False
            elif low in ON_TOKENS:
                out[k] = True
    return out


def _legacy_profile_name(state_dir: Path) -> str:
    """對齊 profiles.chosen(state)：讀取 profile.json 中的合法 profile 名稱，無效時回傳 default。"""
    pf = Path(state_dir) / "profile.json"
    if not pf.is_file():
        return "default"
    try:
        doc = json.loads(pf.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return "default"
    name = doc.get("profile") if isinstance(doc, dict) else None
    return name if isinstance(name, str) and _PROFILE_NAME_RE.match(name) else "default"


def read_kit_profile_hooks(state_dir: Path) -> dict[str, bool]:
    """純標準庫從狀態目錄讀取 active_profile.hooks（無 active_profile 時對齊 kit.load 退回 profile.json）。"""
    sdir = Path(state_dir)
    kit_f = sdir / "kit.yaml"
    if not kit_f.is_file():
        return {}
    try:
        txt = kit_f.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {}
    return parse_kit_profile_hooks(txt, default_active=_legacy_profile_name(sdir))


def parse_kit_profile_hooks(txt: str, *, default_active: str = "default") -> dict[str, bool]:
    """純標準庫解析 kit.yaml 中 active_profile.hooks（支援引號鍵、縮排區塊、純量 off／false、跨行／根層 flow mapping 與 YAML 錨點別名）。
    僅回傳明確設定且合法的 warroom_hook／home_watch 布林值；未設或非法值由呼叫端維持預設 True。"""
    txt = txt.lstrip("\ufeff")
    fallback_active = (default_active or "default").strip() or "default"
    stripped_doc = txt.strip()
    if stripped_doc.startswith("{"):
        try:
            jdoc = json.loads(stripped_doc)
            if isinstance(jdoc, dict):
                return _hooks_from_json_doc(jdoc, fallback_active)
        except ValueError:
            pass

    lines = _split_lines_strict(txt)
    # 處理整份文件為未加引號 YAML flow mapping（例如 {active_profile: demo, profiles: {demo: {hooks: false}}}）
    first_nonempty = next(
        (i for i, ln in enumerate(lines) if _strip_yaml_comment(ln).strip()),
        None,
    )
    if first_nonempty is not None:
        first_clean = _strip_yaml_comment(lines[first_nonempty]).strip()
        if first_clean.startswith("{"):
            combined, _ = _collect_balanced_flow(lines, first_nonempty, first_clean)
            if combined.startswith("{") and combined.endswith("}"):
                act = fallback_active
                profs_raw: str | None = None
                for part in _split_top_level_flow(combined[1:-1]):
                    kv = _split_top_level_kv(part)
                    if kv is None:
                        continue
                    kname = _unquote_yaml_scalar(kv[0])
                    if kname == "active_profile":
                        if _is_unquoted_yaml_falsy_active(kv[1]):
                            act = fallback_active
                        else:
                            cand = _unquote_yaml_scalar(kv[1]).strip()
                            act = cand if cand else fallback_active
                    elif kname == "profiles":
                        profs_raw = kv[1].strip()
                if profs_raw and profs_raw.startswith("{") and profs_raw.endswith("}"):
                    p_anchors: dict[str, dict[str, bool]] = {}
                    h_anchors: dict[str, dict[str, bool]] = {}
                    p_map: dict[str, dict[str, bool]] = {}
                    for part in _split_top_level_flow(profs_raw[1:-1]):
                        pkv = _split_top_level_kv(part)
                        if pkv is None:
                            continue
                        pname = _unquote_yaml_scalar(pkv[0])
                        pa, prest = _strip_anchor_prefix(pkv[1])
                        m_al = _ALIAS_RE.match(prest)
                        if m_al:
                            ph = dict(p_anchors.get(m_al.group(1), {}))
                        else:
                            ph = _parse_hooks_from_profile_flow(prest, h_anchors)
                        p_map[pname] = ph
                        if pa:
                            p_anchors[pa] = dict(ph)
                    return dict(p_map.get(act, {}))
                return {}

    active = fallback_active
    for line in lines:
        if line.startswith("\t"):
            continue
        clean = _strip_yaml_comment(line)
        if not clean.strip():
            continue
        if len(clean) - len(clean.lstrip(" ")) != 0:
            continue
        kv = _split_top_level_kv(clean.strip())
        if kv is None or _unquote_yaml_scalar(kv[0]) != "active_profile":
            continue
        if _is_unquoted_yaml_falsy_active(kv[1]):
            active = fallback_active
        else:
            cand = _unquote_yaml_scalar(kv[1]).strip()
            active = cand if cand else fallback_active

    profiles_hooks: dict[str, dict[str, bool]] = {}
    profile_anchors: dict[str, dict[str, bool]] = {}
    hooks_anchors: dict[str, dict[str, bool]] = {}

    in_profiles = False
    prof_indent: int | None = None
    cur_prof: str | None = None
    cur_prof_anchor: str | None = None
    cur_prof_hooks: dict[str, bool] = {}
    field_indent: int | None = None
    in_hooks = False
    cur_hooks_anchor: str | None = None
    hooks_indent: int | None = None

    def _flush_hooks_anchor() -> None:
        nonlocal cur_hooks_anchor
        if cur_hooks_anchor is not None:
            hooks_anchors[cur_hooks_anchor] = dict(cur_prof_hooks)
            cur_hooks_anchor = None

    def _flush_profile() -> None:
        nonlocal cur_prof, cur_prof_anchor, cur_prof_hooks, field_indent, in_hooks, hooks_indent
        _flush_hooks_anchor()
        if cur_prof is not None:
            profiles_hooks[cur_prof] = dict(cur_prof_hooks)
            if cur_prof_anchor is not None:
                profile_anchors[cur_prof_anchor] = dict(cur_prof_hooks)
        cur_prof = None
        cur_prof_anchor = None
        cur_prof_hooks = {}
        field_indent = None
        in_hooks = False
        hooks_indent = None

    idx = 0
    n_lines = len(lines)
    while idx < n_lines:
        raw = lines[idx]
        idx += 1
        if raw.startswith("\t"):
            continue
        clean = _strip_yaml_comment(raw)
        if not clean.strip():
            continue
        indent = len(clean) - len(clean.lstrip(" "))
        stripped = clean.strip()
        if indent == 0:
            _flush_profile()
            in_profiles = False
            prof_indent = None
            kv = _split_top_level_kv(stripped)
            if kv is not None and _unquote_yaml_scalar(kv[0]) == "profiles":
                profiles_hooks.clear()
                _, prest_top = _strip_anchor_prefix(kv[1])
                if not prest_top:
                    in_profiles = True
                elif prest_top.startswith("{"):
                    flow_top, end_i = _collect_balanced_flow(lines, idx - 1, prest_top)
                    idx = end_i + 1
                    if flow_top.endswith("}"):
                        for part in _split_top_level_flow(flow_top[1:-1]):
                            pkv_top = _split_top_level_kv(part)
                            if pkv_top is None:
                                continue
                            pname_top = _unquote_yaml_scalar(pkv_top[0])
                            pa_top, pval_top = _strip_anchor_prefix(pkv_top[1])
                            m_al_top = _ALIAS_RE.match(pval_top)
                            if m_al_top:
                                ph_top = dict(profile_anchors.get(m_al_top.group(1), {}))
                            else:
                                ph_top = _parse_hooks_from_profile_flow(pval_top, hooks_anchors)
                            profiles_hooks[pname_top] = ph_top
                            if pa_top:
                                profile_anchors[pa_top] = dict(ph_top)
            continue
        if not in_profiles:
            continue
        if prof_indent is None:
            prof_indent = indent
        if indent == prof_indent:
            _flush_profile()
            pkv = _split_top_level_kv(stripped)
            if pkv is None:
                continue
            pname = _unquote_yaml_scalar(pkv[0])
            p_anchor, prest = _strip_anchor_prefix(pkv[1])
            if not prest:
                cur_prof = pname
                cur_prof_anchor = p_anchor
                cur_prof_hooks = {}
            elif _ALIAS_RE.match(prest):
                alias_key = _ALIAS_RE.match(prest).group(1)  # type: ignore[union-attr]
                aliased = dict(profile_anchors.get(alias_key, {}))
                profiles_hooks[pname] = aliased
                if p_anchor:
                    profile_anchors[p_anchor] = dict(aliased)
            elif prest.startswith("{"):
                flow_prof, end_i = _collect_balanced_flow(lines, idx - 1, prest)
                idx = end_i + 1
                parsed_p = _parse_hooks_from_profile_flow(flow_prof, hooks_anchors)
                profiles_hooks[pname] = parsed_p
                if p_anchor:
                    profile_anchors[p_anchor] = dict(parsed_p)
            else:
                profiles_hooks[pname] = {}
                if p_anchor:
                    profile_anchors[p_anchor] = {}
            continue
        if indent <= prof_indent or cur_prof is None:
            if indent <= prof_indent:
                _flush_profile()
            continue
        if field_indent is None:
            field_indent = indent
        if indent == field_indent:
            _flush_hooks_anchor()
            in_hooks = False
            hooks_indent = None
            kv = _split_top_level_kv(stripped)
            if kv is None or _unquote_yaml_scalar(kv[0]) != "hooks":
                continue
            cur_prof_hooks.clear()
            h_anchor, rest = _strip_anchor_prefix(kv[1])
            if not rest:
                in_hooks = True
                cur_hooks_anchor = h_anchor
            elif rest.startswith("{"):
                flow_h, end_i = _collect_balanced_flow(lines, idx - 1, rest)
                idx = end_i + 1
                cur_prof_hooks.update(_parse_hooks_value(flow_h, hooks_anchors))
                if h_anchor:
                    hooks_anchors[h_anchor] = dict(cur_prof_hooks)
            else:
                cur_prof_hooks.update(_parse_hooks_value(kv[1], hooks_anchors))
            continue
        if in_hooks and indent > field_indent:
            if hooks_indent is None:
                hooks_indent = indent
            if indent != hooks_indent:
                continue
            hkv = _split_top_level_kv(stripped)
            if hkv is None:
                continue
            hk = _unquote_yaml_scalar(hkv[0])
            if hk not in ("warroom_hook", "home_watch"):
                continue
            hv = hkv[1].strip()
            if not hv or hv[0] in ("{", "["):
                cur_prof_hooks.pop(hk, None)
                continue
            parsed_b = _parse_hook_bool(hv)
            if parsed_b is None:
                cur_prof_hooks.pop(hk, None)
            else:
                cur_prof_hooks[hk] = parsed_b
    _flush_profile()
    return dict(profiles_hooks.get(active, {}))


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
                elif rest.startswith("{"):
                    if rest.endswith("}"):
                        inner = rest[1:-1]
                        for part in _split_top_level_flow(inner):
                            kv = _split_top_level_kv(part)
                            if kv is None:
                                continue
                            k = kv[0].strip().strip("'\"")
                            v_raw = kv[1].strip()
                            if not v_raw or v_raw[0] in ("{", "["):
                                continue
                            v = v_raw.strip("'\"")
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
    """讀取有效設定：mode（off|log|enforce）、max_lines、max_chars。
    若環境變數已明確停用（OMNIKIT_HARNESS=off 或 OMNIKIT_OUTPUT_BUDGET=off），立即回傳 off 不讀磁碟。"""
    e = os.environ if env is None else env
    if str(e.get("OMNIKIT_HARNESS", "")).strip().lower() in OFF_TOKENS:
        return {"mode": "off", "max_lines": DEFAULT_MAX_PROSE_LINES, "max_chars": DEFAULT_MAX_PROSE_CHARS, "kit_done_check": ""}
    env_mode_raw = str(e.get("OMNIKIT_OUTPUT_BUDGET", "")).strip()
    env_mode = _normalize_mode(env_mode_raw) if env_mode_raw != "" else None
    if env_mode == "off":
        return {"mode": "off", "max_lines": DEFAULT_MAX_PROSE_LINES, "max_chars": DEFAULT_MAX_PROSE_CHARS, "kit_done_check": ""}

    kit_cfg: dict[str, Any] = {}
    try:
        kit_f = _state_dir(e) / "kit.yaml"
        if kit_f.is_file():
            kit_cfg = _parse_kit_output_budget(kit_f.read_text(encoding="utf-8-sig", errors="replace"))
    except OSError:
        kit_cfg = {}

    if env_mode is not None:
        mode = env_mode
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


def _strip_blockquote_layers(line: str, max_layers: int | None = None) -> tuple[int, str]:
    depth = 0
    rest = line
    while max_layers is None or depth < max_layers:
        m = _BQ_LAYER_RE.match(rest)
        if not m:
            break
        depth += 1
        rest = rest[m.end():]
    return depth, rest


def strip_fenced_code_blocks(text: str) -> tuple[str, int]:
    """依 CommonMark 規則移除 fenced code block（含 blockquote 內圍欄），回傳 (純散文, 區塊數)。"""
    cleaned = transcript_parser.strip_injected_sentinels(text or "")
    lines = _split_lines_strict(cleaned)
    out: list[str] = []
    close_re: re.Pattern[str] | None = None
    fence_bq_depth = 0
    blocks = 0
    for ln in lines:
        if close_re is not None:
            cur_depth, after_bq = _strip_blockquote_layers(ln, max_layers=fence_bq_depth)
            if cur_depth >= fence_bq_depth:
                if close_re.match(after_bq):
                    close_re = None
                continue
            # 離開外層 blockquote：依 CommonMark 自動關閉圍欄並繼續處理本行
            close_re = None
        bq_depth, body = _strip_blockquote_layers(ln)
        m = _FENCE_OPEN_RE.match(body)
        if m:
            marker = m.group(1)
            info = m.group(2)
            # CommonMark：反引號圍欄的 info string 不得包含反引號
            if marker[0] == "`" and "`" in info:
                out.append(ln)
                continue
            close_re = re.compile(rf"^ {{0,3}}{re.escape(marker[0])}{{{len(marker)},}}[ \t]*$")
            fence_bq_depth = bq_depth
            blocks += 1
            continue
        out.append(ln)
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


def _iter_code_spans(text: str) -> list[str]:
    """依 CommonMark 規則解析行內（含跨行、多反引號嚴格等長匹配）code span 內容。"""
    spans: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text[i] != "`":
            i += 1
            continue
        j = i
        while j < n and text[j] == "`":
            j += 1
        open_len = j - i
        k = j
        found_end: int | None = None
        while k < n:
            if text[k] != "`":
                k += 1
                continue
            m = k
            while m < n and text[m] == "`":
                m += 1
            if m - k == open_len:
                found_end = m
                raw_span = text[j:k].replace("\n", " ")
                if len(raw_span) >= 2 and raw_span[0] == " " and raw_span[-1] == " " and raw_span.strip(" "):
                    raw_span = raw_span[1:-1]
                spans.append(raw_span)
                break
            k = m
        i = found_end if found_end is not None else j
    return spans


def _count_backticked_links(prose: str) -> int:
    count = 0
    for span in _iter_code_spans(prose):
        inner = span.strip()
        if _BARE_LINK_RE.match(inner):
            count += 1
    return count


def _user_requested_detail(user_text: str) -> bool:
    """判定使用者是否明確要求詳述／展開，並排除同子句否定前綴（如「不要太詳細」「do not explain in detail」）。"""
    if not user_text:
        return False
    if _FORCE_DETAIL_RE.search(user_text):
        return True
    for m in _DETAIL_KEYWORD_RE.finditer(user_text):
        before = user_text[:m.start()]
        clauses = _CLAUSE_BREAK_RE.split(before)
        clause_prefix = clauses[-1] if clauses else before
        if not _NEGATION_RE.search(clause_prefix[-48:]):
            return True
    return False


def _load_entries_opt(tr_path: str) -> list[dict[str, Any]] | None:
    """讀取 transcript JSONL；檔案不存在或讀取失敗（如 PermissionError）回傳 None（不與空檔 [] 混淆）。"""
    if not tr_path or not Path(tr_path).is_file():
        return None
    try:
        return transcript_parser.read_jsonl(tr_path)
    except OSError:
        return None


def _load_entries(tr_path: str) -> list[dict[str, Any]]:
    return _load_entries_opt(tr_path) or []


def _is_valid_user_text(txt: str) -> bool:
    s = txt.strip()
    if not s or _SYSTEM_MSG_WRAP_RE.match(s):
        return False
    return not (_HOOK_STOP_PREFIX in s and len(s.splitlines()) <= 15)


def _iter_turn_events(entries: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """抽出三家（含舊版 Codex event_msg.user_message／task_started／agent_message）的回合事件序列。
    回傳元素為 ('user', text) | ('assistant', text) | ('turn_reset', '')。
    若同回合在未有 assistant 回覆前同時出現 response_item(user) 與 event_msg.user_message（相同文字），
    自動去重避免重複計次。"""
    events: list[tuple[str, str]] = []
    pending_user_norm: str | None = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        t = entry.get("type")
        if t == "event_msg":
            p = entry.get("payload")
            if isinstance(p, dict):
                pt = p.get("type")
                if pt == "task_started":
                    events.append(("turn_reset", ""))
                    pending_user_norm = None
                    continue
                if pt == "user_message":
                    raw_u = p.get("message") if isinstance(p.get("message"), str) else p.get("text")
                    if isinstance(raw_u, str):
                        cleaned_u = transcript_parser._clean_user_wrappers(
                            transcript_parser.strip_injected_sentinels(raw_u)
                        )
                        if _is_valid_user_text(cleaned_u):
                            norm_u = cleaned_u.strip()
                            if norm_u != pending_user_norm:
                                events.append(("user", norm_u))
                                pending_user_norm = norm_u
                    continue
                if pt == "agent_message":
                    raw_a = p.get("message") if isinstance(p.get("message"), str) else p.get("text")
                    if isinstance(raw_a, str):
                        cleaned_a = transcript_parser.strip_injected_sentinels(raw_a).strip()
                        if cleaned_a:
                            events.append(("assistant", cleaned_a))
                            pending_user_norm = None
                    continue
        for item in transcript_parser.iter_content([entry], exclude_injected=True):
            role = item.get("role")
            txt = (item.get("text") or "").strip()
            if role == "user":
                if _is_valid_user_text(txt) and txt != pending_user_norm:
                    events.append(("user", txt))
                    pending_user_norm = txt
            elif role == "assistant" and txt:
                events.append(("assistant", item["text"]))
                pending_user_norm = None
    return events


def _summarize_entries(entries: list[dict[str, Any]]) -> tuple[str, str, int]:
    """一次掃描回傳 (最新有效 user 文字, 該輪最新 assistant 文字, 總有效 user 回合數)。"""
    last_u = ""
    last_a = ""
    turns = 0
    for kind, txt in _iter_turn_events(entries):
        if kind == "turn_reset":
            last_a = ""
        elif kind == "user":
            last_u = txt
            last_a = ""
            turns += 1
        elif kind == "assistant":
            last_a = txt
    return last_u, last_a, turns


def _last_user_from_entries(entries: list[dict[str, Any]]) -> str:
    return _summarize_entries(entries)[0]


def _last_assistant_from_entries(entries: list[dict[str, Any]]) -> str:
    return _summarize_entries(entries)[1]


def _user_turn_count_from_entries(entries: list[dict[str, Any]]) -> int:
    return _summarize_entries(entries)[2]


def _last_user_message(raw_data: dict[str, Any], entries: list[dict[str, Any]]) -> str:
    for key in ("last_user_message", "user_message", "user_prompt", "prompt"):
        val = raw_data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return _last_user_from_entries(entries)


def _detect_provider(raw_data: dict[str, Any], is_agy: bool, entries: list[dict[str, Any]]) -> str:
    if is_agy:
        return "antigravity"
    if "turn_id" in raw_data or "codex_session_id" in raw_data:
        return "codex"
    if entries:
        prov = transcript_parser.detect_provider(entries)
        if prov == "agy":
            return "antigravity"
        if prov in ("claude", "codex"):
            return prov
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
        if user_text and _user_requested_detail(user_text):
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
    entries_opt = _load_entries_opt(tr_path) if tr_path else None
    entries = entries_opt or []
    provider = _detect_provider(raw_data if isinstance(raw_data, dict) else {}, is_agy, entries)
    entry_last_u, entry_last_a, entry_turns = _summarize_entries(entries) if entries else ("", "", 0)
    user_turns: int | None = entry_turns if entries_opt is not None and entries else None
    explicit_reply = reply_text if (isinstance(reply_text, str) and reply_text.strip()) else None
    if explicit_reply is None and isinstance(raw_data, dict):
        lam = raw_data.get("last_assistant_message")
        if isinstance(lam, str) and lam.strip():
            explicit_reply = lam
    text = explicit_reply if explicit_reply is not None else entry_last_a
    if not text or not text.strip():
        return {
            "mode": cfg["mode"],
            "provider": provider,
            "should_block": False,
            "reason": "",
            "should_log": False,
            "default_action": "none",
            "metrics": {},
            "session_id": sid,
            "is_agy": is_agy,
            "user_turns": user_turns,
        }

    user_text = ""
    if isinstance(raw_data, dict):
        for key in ("last_user_message", "user_message", "user_prompt", "prompt"):
            val = raw_data.get(key)
            if isinstance(val, str) and val.strip():
                user_text = val.strip()
                break
    if not user_text:
        user_text = entry_last_u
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
            "user_turns": user_turns,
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
            "user_turns": user_turns,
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
        "user_turns": user_turns,
    }


def _guard_file(sid: str, env: dict[str, str] | os._Environ[str] | None) -> Path:
    return _state_dir(env) / "harness" / f"output-budget-guard-{_session_hash(sid)}.json"


def _guard_lock_file(sid: str, env: dict[str, str] | os._Environ[str] | None) -> Path:
    return _state_dir(env) / "harness" / f"output-budget-guard-{_session_hash(sid)}.lock"


def _user_turn_count(tr_path: str) -> int | None:
    entries = _load_entries_opt(tr_path)
    if entries is None:
        return None
    return _user_turn_count_from_entries(entries)


def clear_guard(sid: str, env: dict[str, str] | os._Environ[str] | None = None) -> None:
    """清除指定 session 的輸出預算單次防重狀態（收到顯式 stop_hook_active／continuationActive 旗標時呼叫）。"""
    if not sid:
        return
    try:
        lf = _guard_lock_file(sid, env)
        with file_lock.reentrant_file_lock(lf, timeout=5.0):
            _guard_file(sid, env).unlink(missing_ok=True)
    except (OSError, TimeoutError):
        return


_clear_guard = clear_guard


def consume_once_guard(
    sid: str,
    tr_path: str = "",
    env: dict[str, str] | os._Environ[str] | None = None,
    *,
    turns: int | None = None,
) -> bool:
    """跨行程／跨執行緒互斥的同回合單次防重：回傳 True 表示本次允許攔截，False 表示本回合已攔過。

    - 有 transcript 時以精準 user turn 數（不含 Claude tool_result、含 Antigravity USER_INPUT）區分回合；
      同一回合無論重試 2 次、3 次或更多次皆維持 blocked=True 並放行，不刪除防重檔。
      使用者發送新訊息使 user_turns 遞增後即自動進入新回合並允許再次攔截一次。
    - 無 transcript 時以 GUARD_TTL_SECONDS 視窗區分同回合，並於視窗內保留 blocked=True。
    - 無 session_id 時保守回傳 False（不攔截），杜絕死循環。
    """
    if not sid:
        return False
    cur_turns = turns if turns is not None else _user_turn_count(tr_path)
    now_ts = time.time()
    gf = _guard_file(sid, env)
    lf = _guard_lock_file(sid, env)
    try:
        with file_lock.reentrant_file_lock(lf, timeout=5.0):
            if gf.is_file():
                try:
                    doc = json.loads(gf.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    doc = None
                if isinstance(doc, dict) and doc.get("blocked"):
                    prev_ts = float(doc.get("ts") or 0.0)
                    prev_turns = doc.get("user_turns")
                    if isinstance(cur_turns, int) and isinstance(prev_turns, int):
                        if cur_turns <= prev_turns:
                            return False
                    elif (now_ts - prev_ts) < GUARD_TTL_SECONDS:
                        return False
            payload: dict[str, Any] = {"blocked": True, "ts": now_ts}
            if isinstance(cur_turns, int):
                payload["user_turns"] = cur_turns
            file_lock.atomic_write_text(gf, json.dumps(payload), encoding="utf-8")
            return True
    except (OSError, ValueError, TimeoutError):
        return False


_consume_once_guard = consume_once_guard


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
    else:
        active_flag = bool(raw.get("stop_hook_active"))

    if config_of(env)["mode"] == "off":
        return {} if is_agy else None

    if active_flag:
        return {} if is_agy else None

    res = evaluate_stop(raw, env=env)
    if res["mode"] == "off":
        return {} if is_agy else None

    if not res["should_block"]:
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

    can_block = consume_once_guard(sid, tr_path, env, turns=res.get("user_turns"))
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
    import tempfile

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
