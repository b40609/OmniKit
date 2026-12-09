# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""三家（Claude Code、Codex、Antigravity）對話紀錄純標準庫共用解析器。

職責邊界（對齊 Wave 2 B2 鎖定契約 §1，尊重 done_check.py 2026-12-11 前主判定凍結）：
- 提供 claim_check.py、done_check.py、mem.py、session_nudge.py 共用之純解析原語；
- 絕不包含任何完工判定邏輯（session_scan、done_paths_this_turn、_tail_entries 等保留於 done_check.py）；
- 提供 is_injected()、strip_injected_sentinels() 與 iter_content() 給 omnikit-mem 與收件匣使用，
  精準過濾三家 SessionStart 注入與 tool_result 機器輸出，徹底斷開召回回饋環。
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

MEM_SENTINEL_BEGIN = "⟦omnikit-mem"
MEM_SENTINEL_END = "⟦/omnikit-mem⟧"
ANTIROT_SENTINEL_BEGIN = "⟦omnikit-antirot"
ANTIROT_SENTINEL_END = "⟦/omnikit-antirot⟧"

_SENTINEL_BLOCK_RE = re.compile(r"⟦omnikit-(?:mem|antirot)[^\n]*⟧[\s\S]*?⟦/omnikit-(?:mem|antirot)⟧")
_T3_INSTR_RE = re.compile(r"<t3_code_instructions>[\s\S]*?</t3_code_instructions>\s*", re.IGNORECASE)
_RUNTIME_INFO_RE = re.compile(r"<runtime_info>[\s\S]*?</runtime_info>\s*", re.IGNORECASE)
_USER_REQ_WRAP_RE = re.compile(r"</?USER_REQUEST>\s*|</?user_request>\s*")

CLAUDE_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
AGY_WRITE_TOOLS = {
    "write_file": "Path",
    "edit_file": "Path",
    "write_to_file": "TargetFile",
    "replace_file_content": "TargetFile",
    "multi_replace_file_content": "TargetFile",
}


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except (ValueError, RecursionError):  # 極深巢狀的一行略過
                continue
            if isinstance(obj, dict):
                entries.append(obj)
    return entries


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(
        b.get("text", "")
        for b in content or []
        if isinstance(b, dict) and b.get("type") in ("text", "output_text")
    )


def _iter_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(
        b.get("text", "")
        for b in content or []
        if isinstance(b, dict) and b.get("type") in ("text", "output_text", "input_text")
    )


def _parse_ts(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _epoch(ts: Any) -> float | None:
    """ISO 8601 轉 epoch。沒帶時區的回傳 None，避免 UTC/UTC+8 誤判。"""
    dt = _parse_ts(ts)
    if dt is None or dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.timestamp()


def _agy_arg(v: Any) -> str:
    """Antigravity 的工具參數值：有時是帶引號 JSON 字串，有時是原字串。"""
    s = v if isinstance(v, str) else ("" if v is None else str(v))
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            loaded = json.loads(s)
        except ValueError:
            return s
        return loaded if isinstance(loaded, str) else s
    return s


def normalize(data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """將 Antigravity camelCase hook 輸入轉為與 Claude/Codex 統一的 snake_case 結構。"""
    if not isinstance(data, dict) or "hookEventName" not in data:
        return data, False
    paths = data.get("workspacePaths") if isinstance(data.get("workspacePaths"), list) else []
    return {
        "hook_event_name": data.get("hookEventName") or "",
        "session_id": data.get("conversationId") or data.get("sessionId") or "",
        "stop_hook_active": bool(data.get("continuationActive")),
        "cwd": data.get("cwd") or (paths[0] if paths else ""),
        "termination_reason": data.get("terminationReason") or "",
        "agy_transcript": data.get("transcriptPath") or "",
    }, True


def detect_provider(entries: list[dict[str, Any]]) -> str:
    """依對話紀錄首段結構辨識供應商：claude | codex | agy | unknown。"""
    for e in entries[:25]:
        if not isinstance(e, dict):
            continue
        t = e.get("type")
        if t in ("session_meta", "response_item", "turn_context", "event_msg"):
            return "codex"
        if t in ("USER_INPUT", "PLANNER_RESPONSE", "SYSTEM_MESSAGE"):
            return "agy"
        if t in ("user", "assistant", "attachment", "system") and (
            isinstance(e.get("message"), dict) or "sessionId" in e or "attachment" in e
        ):
            return "claude"
    return "unknown"


def final_messages(entries: list[dict[str, Any]]) -> list[str]:
    """每一回合最後一則回覆的文字（Claude Code 與 Codex；保留既有 claim_check 語意）。"""
    if entries and entries[0].get("type") == "session_meta":
        return [
            p.get("last_agent_message")
            for e in entries
            if isinstance(p := e.get("payload"), dict)
            and p.get("type") == "task_complete"
            and p.get("last_agent_message")
        ]
    out: list[str] = []
    last_id = None
    parts: list[str] = []

    def flush() -> None:
        if parts and any(p.strip() for p in parts):
            out.append("\n".join(parts))

    for e in entries:
        msg = e.get("message") or {}
        if e.get("type") == "user" and not e.get("isMeta") and not e.get("isSidechain"):
            content = msg.get("content")
            if isinstance(content, str) or any(
                isinstance(b, dict) and b.get("type") == "text" for b in content or []
            ):
                flush()
                last_id, parts = None, []
        elif e.get("type") == "assistant" and not e.get("isSidechain"):
            mid = msg.get("id")
            text = _text(msg.get("content"))
            if mid != last_id:
                has_text = bool(text.strip())
                if has_text or any(
                    isinstance(b, dict) and b.get("type") == "tool_use"
                    for b in msg.get("content") or []
                ):
                    last_id, parts = mid, []
            if text.strip():
                parts.append(text)
    flush()
    return out


def last_message(data: dict[str, Any]) -> str:
    """從 hook payload 或 transcript_path 取得最後一則模型回覆（相容 Claude / Codex）。"""
    msg = data.get("last_assistant_message")
    if isinstance(msg, str):
        return msg
    path = data.get("transcript_path")
    if not path or not Path(path).exists():
        return ""
    messages = final_messages(read_jsonl(path))
    return messages[-1] if messages else ""


def agy_last_message(path: str | Path | None) -> str:
    if not path or not Path(path).is_file():
        return ""
    last = ""
    for e in read_jsonl(path):
        if e.get("source") == "MODEL" and e.get("type") == "PLANNER_RESPONSE" and isinstance(e.get("content"), str):
            last = e["content"]
    return last


def last_assistant_reply(data: dict[str, Any]) -> str:
    """跨三家統一取得最後一則模型回覆文字（供 inbox／mem 捕捉，不影響 done_check 主判定）。"""
    norm, is_agy = normalize(data)
    if is_agy:
        return agy_last_message(norm.get("agy_transcript") or norm.get("transcript_path"))
    return last_message(norm)


def strip_injected_sentinels(text: str) -> str:
    """剝除 omnikit-mem 熱頭與 omnikit-antirot 復原核對標記區塊，防止召回回饋環。"""
    if not text or (MEM_SENTINEL_BEGIN not in text and ANTIROT_SENTINEL_BEGIN not in text):
        return text or ""
    cleaned = _SENTINEL_BLOCK_RE.sub("", text)
    if MEM_SENTINEL_BEGIN in cleaned or ANTIROT_SENTINEL_BEGIN in cleaned:
        cleaned = "\n".join(
            ln for ln in cleaned.splitlines()
            if MEM_SENTINEL_BEGIN not in ln
            and MEM_SENTINEL_END not in ln
            and ANTIROT_SENTINEL_BEGIN not in ln
            and ANTIROT_SENTINEL_END not in ln
        )
    return cleaned.strip()


def _clean_user_wrappers(text: str) -> str:
    s = _T3_INSTR_RE.sub("", text or "")
    s = _RUNTIME_INFO_RE.sub("", s)
    s = _USER_REQ_WRAP_RE.sub("", s)
    return s.strip()


def is_injected(entry: dict[str, Any]) -> bool:
    """判定該筆 transcript 紀錄是否為系統／Hook 注入內容（應排除於記憶索引外）。"""
    if not isinstance(entry, dict):
        return True
    t = entry.get("type")
    if t == "attachment":
        att = entry.get("attachment") if isinstance(entry.get("attachment"), dict) else {}
        if att.get("type") in ("hook_additional_context", "hook_success"):
            return True
    if t == "SYSTEM_MESSAGE" and entry.get("source") == "SYSTEM_SDK":
        return True
    if t == "api-request-blob":
        return True
    if t == "response_item":
        p = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        if p.get("role") == "developer" or p.get("type") == "additional_tools":
            return True
    if entry.get("isMeta") or entry.get("isCompactSummary"):
        return True
    # 最後防線：整段內容為熱頭或壓縮復原 sentinel
    raw = entry.get("content")
    return bool(
        isinstance(raw, str)
        and (MEM_SENTINEL_BEGIN in raw or ANTIROT_SENTINEL_BEGIN in raw)
        and not strip_injected_sentinels(raw)
    )


def iter_content(
    entries: list[dict[str, Any]],
    *,
    exclude_injected: bool = True,
) -> Iterator[dict[str, Any]]:
    """抽出三家對話的乾淨 User／Assistant 正文與寫檔清單（跳過 tool_result 與系統注入）。"""
    for e in entries:
        if not isinstance(e, dict):
            continue
        if exclude_injected and is_injected(e):
            continue
        t = e.get("type")
        # --- Claude Code ---
        if t == "user" and not e.get("isSidechain"):
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            content = msg.get("content")
            if isinstance(content, str):
                txt = content
            elif isinstance(content, list):
                txt = "\n".join(
                    b.get("text", "") for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            else:
                txt = ""
            txt = _clean_user_wrappers(strip_injected_sentinels(txt) if exclude_injected else txt)
            if txt:
                yield {"role": "user", "text": txt, "files": [], "ts": str(e.get("timestamp") or "")}
        elif t == "assistant" and not e.get("isSidechain"):
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            content = msg.get("content")
            txt = _text(content)
            files: list[str] = []
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in CLAUDE_WRITE_TOOLS:
                        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                        fp = str(inp.get("file_path") or inp.get("notebook_path") or "").strip()
                        if fp:
                            files.append(fp)
            txt = strip_injected_sentinels(txt) if exclude_injected else txt.strip()
            if txt or files:
                yield {"role": "assistant", "text": txt, "files": list(dict.fromkeys(files)),
                       "ts": str(e.get("timestamp") or "")}
        # --- Antigravity ---
        elif t == "USER_INPUT":
            raw = str(e.get("content") or "")
            txt = _clean_user_wrappers(strip_injected_sentinels(raw) if exclude_injected else raw)
            if txt:
                yield {"role": "user", "text": txt, "files": [], "ts": str(e.get("created_at") or "")}
        elif t == "PLANNER_RESPONSE" and e.get("source") == "MODEL":
            raw = str(e.get("content") or "")
            files = []
            for tc in e.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                name = tc.get("name")
                if name in AGY_WRITE_TOOLS:
                    args_d = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    fp = _agy_arg(args_d.get(AGY_WRITE_TOOLS[name])).strip()
                    if fp:
                        files.append(fp)
            txt = strip_injected_sentinels(raw) if exclude_injected else raw.strip()
            if txt or files:
                yield {"role": "assistant", "text": txt, "files": list(dict.fromkeys(files)),
                       "ts": str(e.get("created_at") or "")}
        # --- Codex ---
        elif t == "response_item":
            p = e.get("payload") if isinstance(e.get("payload"), dict) else {}
            role = p.get("role")
            if p.get("type") == "message" and role in ("user", "assistant"):
                raw = _iter_text(p.get("content"))
                txt = strip_injected_sentinels(raw) if exclude_injected else raw.strip()
                if role == "user":
                    txt = _clean_user_wrappers(txt)
                if txt:
                    yield {"role": role, "text": txt, "files": [], "ts": str(e.get("timestamp") or "")}
        elif t == "event_msg":
            p = e.get("payload") if isinstance(e.get("payload"), dict) else {}
            if p.get("type") == "task_complete" and isinstance(p.get("last_agent_message"), str):
                txt = strip_injected_sentinels(p["last_agent_message"]) if exclude_injected else p["last_agent_message"].strip()
                if txt:
                    yield {"role": "assistant", "text": txt, "files": [], "ts": str(e.get("timestamp") or "")}
