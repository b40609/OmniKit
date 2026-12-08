# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""omnikit-mem 三家 Hook 入口（SessionStart 唯讀注入凍結熱頭 ＋ Stop 靜默增量索引）。

契約（對齊 Wave 2 B2 鎖定契約 §2–§3 與 P2-3/P2-4）：
- SessionStart：先跑 mem_gate.should_inject（G1–G7），通過後唯讀讀取內容尋址凍結熱頭（絕不寫檔），
  熱頭 <= 1,000 B，整份 JSON <= 1,400 B，超 800 ms 自動靜默輸出 0 bytes；
  - Claude Code / Codex：{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}
  - Antigravity（偵測 hookEventName camelCase）：{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}
- Stop：增量索引當前對話紀錄至 episodic.sqlite（盲審路徑跳過、逾時 <= 3s、任何錯誤 exit 0），
  且 Antigravity Stop 一律輸出空字串（絕不輸出任何內容避免觸發 continuation）。
- 自動盤點開場比對（2026-12-09，實驗中，Q26–Q27）：Antigravity 沒有跑 t3_watch.py，所以它的 SessionStart 在這裡
  接 autoscan_hook.hint（由 main() 注入；只對 Antigravity 的輸入，Claude 交給 t3_watch 免得印兩次）。有提示時多一個
  injectSteps；跟熱頭合起來超過 1,400 B 就捨棄提示、保住熱頭。閘門與 G1–G7 無關（OMNIKIT_MEM=off 不關這行）。
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mem
import mem_gate
import transcript_parser

MAX_JSON_BYTES = 1400
START_BUDGET_S = 0.8


def render_context(
    payload: dict[str, Any] | None,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    repo_root: Path | None = mem.ROOT,
) -> str:
    """回傳純文字熱頭（不通過盲審閘或無有效決策時回傳空字串，絕不寫檔）。"""
    t0 = time.monotonic()
    allowed, _, proj = mem_gate.should_inject(payload, env=env, state_dir=state_dir, home=home)
    if not allowed or not proj:
        return ""
    e = os.environ if env is None else env
    h = home if home is not None else Path.home()
    sdir = state_dir if state_dir is not None else Path(e.get("OMNIKIT_STATE_DIR") or (h / ".omnikit"))
    text = mem.read_hot_header_readonly(sdir, proj["project_id"], proj["domain"], repo_root=repo_root, env=e)
    if time.monotonic() - t0 > START_BUDGET_S or not text:
        return ""
    return text


def format_output(provider: str, text: str) -> str:
    """依供應商格式化 SessionStart JSON 並守住 <= 1,400 UTF-8 bytes。"""
    if not text:
        return ""
    if provider == "agy":
        obj: dict[str, Any] = {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    else:
        obj = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
    encoded = json.dumps(obj, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > MAX_JSON_BYTES:
        return ""
    return encoded


def format_agy_with_notice(text: str, notice: str | None) -> str:
    """Antigravity：熱頭之外再加一個自動盤點提示的 injectSteps；超過 MAX_JSON_BYTES 就只留熱頭（絕不因提示丟掉熱頭）。"""
    if not notice:
        return format_output("agy", text)
    steps = [{"systemMessage": {"systemMessage": part}} for part in (text, notice) if part]
    encoded = json.dumps({"injectSteps": steps}, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > MAX_JSON_BYTES:
        return format_output("agy", text)
    return encoded


def _autoscan_hint(payload: dict[str, Any]) -> str | None:
    """自動盤點開場比對（autoscan_hook.py）；壞掉一律回 None。"""
    try:
        import autoscan_hook
        return autoscan_hook.hint(payload)
    except Exception:  # noqa: BLE001
        return None


def handle_start(
    stdin_text: str,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    repo_root: Path | None = mem.ROOT,
    scan_hint=None,
) -> str:
    """scan_hint 只由 main() 注入（單元測試不碰真家目錄）；只用在 Antigravity 的輸入。"""
    try:
        payload = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    is_agy = "hookEventName" in payload
    text = render_context(payload, env=env, state_dir=state_dir, home=home, repo_root=repo_root)
    if not is_agy or scan_hint is None:
        return format_output("agy" if is_agy else "claude", text)
    try:
        notice = scan_hint(payload)
    except Exception:  # noqa: BLE001  開場比對壞掉不能吃掉記憶熱頭
        notice = None
    return format_agy_with_notice(text, notice.strip() if isinstance(notice, str) and notice.strip() else None)


def handle_stop(
    stdin_text: str,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> str:
    """Stop 增量索引至 episodic.sqlite（Antigravity 一律回傳空字串，不觸發 continuation）。"""
    try:
        payload = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    norm, is_agy = transcript_parser.normalize(payload)
    if norm.get("stop_hook_active"):
        return ""
    allowed, _, proj = mem_gate.should_inject(payload, env=env, state_dir=state_dir, home=home)
    if not allowed or not proj:
        return ""
    tpath = str(norm.get("agy_transcript") if is_agy else (norm.get("transcript_path") or "")).strip()
    if not tpath:
        return ""
    e = os.environ if env is None else env
    h = home if home is not None else Path.home()
    sdir = state_dir if state_dir is not None else Path(e.get("OMNIKIT_STATE_DIR") or (h / ".omnikit"))
    mem.index_session_incremental(
        sdir,
        proj["project_id"],
        tpath,
        provider="agy" if is_agy else "",
        session_id=str(norm.get("session_id") or ""),
        domain=proj["domain"],
        env=e,
    )
    if is_agy:
        with contextlib.suppress(Exception):
            import inbox
            reply = transcript_parser.agy_last_message(tpath)
            if reply:
                inbox.capture_considered_from_hook(payload, reply, provider="agy", env=e, state_dir=sdir, home=h)
    return ""


def _is_stop_event(raw: str, args: list[str]) -> bool:
    if "--stop" in args:
        return True
    try:
        obj = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return False
    if not isinstance(obj, dict):
        return False
    ev = str(obj.get("hook_event_name") or obj.get("hookEventName") or "").strip()
    return ev in ("Stop", "SubagentStop")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--selftest" in args:
        assert handle_start("{}") == ""
        assert handle_stop("{}") == ""
        assert _is_stop_event('{"hookEventName": "Stop"}', []) is True
        assert _is_stop_event('{"hook_event_name": "SessionStart"}', []) is False
        # 自動盤點開場比對：只對 Antigravity；Claude 的輸入（沒有 hookEventName）不加提示
        agy = handle_start('{"hookEventName": "SessionStart"}', scan_hint=lambda p: "OmniKit 自動盤點：x")
        assert json.loads(agy) == {"injectSteps": [{"systemMessage": {"systemMessage": "OmniKit 自動盤點：x"}}]}
        assert handle_start('{"hook_event_name": "SessionStart"}', scan_hint=lambda p: "OmniKit 自動盤點：x") == ""
        assert format_agy_with_notice("熱頭", "x" * 2000) == format_output("agy", "熱頭")
        print("mem_hook.py selftest：全部通過")
        return 0
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    except (OSError, ValueError):
        raw = ""
    try:
        out = handle_stop(raw) if _is_stop_event(raw, args) else handle_start(raw, scan_hint=_autoscan_hint)
    except Exception:  # noqa: BLE001  Hook 故障絕不阻斷對話
        return 0
    if out:
        sys.stdout.buffer.write(out.encode("utf-8"))
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
