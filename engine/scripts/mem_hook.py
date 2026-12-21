# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""omnikit-mem 三家 Hook 入口（SessionStart 唯讀開場注入 ＋ Stop 靜默增量索引 ＋ 壓縮前後保底）。

契約（對齊 Wave 2 B2 鎖定契約 §2–§3 與 P2-3/P2-4）：
- SessionStart：先跑 mem_gate.should_inject（G1–G7），通過後唯讀讀取內容尋址凍結熱頭（絕不寫檔），
  熱頭 <= 1,000 B，整份 JSON <= 1,400 B，超 800 ms 自動靜默輸出 0 bytes；
  - Claude Code / Codex：{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}
  - Antigravity（偵測 hookEventName camelCase）：{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}
- Stop：增量索引當前對話紀錄至 episodic.sqlite（盲審路徑跳過、逾時 <= 3s、任何錯誤 exit 0），
  且 Antigravity Stop 一律輸出空字串（絕不輸出任何內容避免觸發 continuation）。
  還沒登記的專案（git 專案根目錄）在第一次 Stop 時自動登記並建索引；記下「最後一場」供下一場開場判斷要不要補摘要。
- PreCompact（Claude Code、Codex）：壓縮前先把原文增量索引完，並記一次壓縮；不輸出任何內容、不擋壓縮。
- PostCompact（Claude Code 2.1.76 起；輸入帶 compact_summary）：把壓縮摘要存成一條收尾摘要（source: compact，
  標「未驗證，用前先查」）。Codex 的 PostCompact 文件沒有這個欄位，Antigravity 沒有壓縮事件：兩家退回收尾時寫。
- 自動盤點開場比對（2026-12-09，實驗中，Q26–Q27）：Antigravity 沒有跑 t3_watch.py，所以它的 SessionStart 在這裡
  接 autoscan_hook.hint（由 main() 注入；只對 Antigravity 的輸入，Claude 交給 t3_watch 免得印兩次）。有提示時多一個
  injectSteps。熱頭自己的 <= 1,400 B 契約不變；提示單獨 <= MAX_NOTICE_BYTES、合起來 <= MAX_JSON_WITH_NOTICE_BYTES，
  超過就捨棄提示、保住熱頭。閘門與 G1–G7 無關（OMNIKIT_MEM=off 不關這行）。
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
import mem_notes
import transcript_parser

MAX_JSON_BYTES = 1400
START_BUDGET_S = 0.8
# 自動盤點提示（只有 Antigravity 走這裡）：熱頭自己的 1,400 B 契約不動，提示另外算。
# 提示單獨 <= 600 B（目前最長的四類變更約 420 B），熱頭＋提示整份 JSON <= 2,000 B；超過一律捨棄提示、保住熱頭。
MAX_NOTICE_BYTES = 600
MAX_JSON_WITH_NOTICE_BYTES = 2000


def render_context(
    payload: dict[str, Any] | None,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    repo_root: Path | None = mem.ROOT,
) -> str:
    """回傳開場注入全文：決策、一句上一場摘要、一行可用的指令（不通過盲審閘或沒東西可講時回空字串，絕不寫檔）。"""
    t0 = time.monotonic()
    allowed, _, proj = mem_gate.should_inject(payload, env=env, state_dir=state_dir, home=home)
    if not allowed or not proj:
        return ""
    e = os.environ if env is None else env
    h = home if home is not None else Path.home()
    sdir = state_dir if state_dir is not None else Path(e.get("OMNIKIT_STATE_DIR") or (h / ".omnikit"))
    p = payload if isinstance(payload, dict) else {}
    current = str(p.get("session_id") or p.get("conversationId") or p.get("sessionId") or "").strip()
    text = mem_notes.render_start(sdir, proj["project_id"], proj["domain"], current_key=current, repo_root=repo_root, env=e)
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


def format_agy_steps(text: str, *extras: str | None) -> str:
    """Antigravity：熱頭之外依序附加額外 injectSteps（如戰情里程碑摘要、自動盤點提示）。

    熱頭照舊單獨守 MAX_JSON_BYTES（超過就不注入熱頭）；每段額外提示單獨守 MAX_NOTICE_BYTES，
    全部合起來守 MAX_JSON_WITH_NOTICE_BYTES。任一段超限只略過該段，絕不因額外提示丟掉熱頭。
    """
    base = format_output("agy", text)
    steps: list[dict[str, Any]] = [{"systemMessage": {"systemMessage": text}}] if base else []
    cur_encoded = base
    for extra in extras:
        clean = extra.strip() if isinstance(extra, str) else ""
        if not clean or len(clean.encode("utf-8")) > MAX_NOTICE_BYTES:
            continue
        cand_steps = [*steps, {"systemMessage": {"systemMessage": clean}}]
        encoded = json.dumps({"injectSteps": cand_steps}, ensure_ascii=False)
        if len(encoded.encode("utf-8")) <= MAX_JSON_WITH_NOTICE_BYTES:
            steps = cand_steps
            cur_encoded = encoded
    return cur_encoded


def format_agy_with_notice(text: str, notice: str | None) -> str:
    """Antigravity：熱頭之外再加一個自動盤點提示的 injectSteps（向下相容包裝）。"""
    return format_agy_steps(text, notice)


def _warroom_for_agy(
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> str | None:
    """W1-04：Antigravity SessionStart 呈現高優先卡關（needs_me）與目前專案大局里程碑摘要。
    先過 mem_gate.should_inject（G1–G7）與 OMNIKIT_WARROOM_HOOK / OMNIKIT_MEM 雙閘門，盲審或未登記路徑嚴格回 None。"""
    try:
        e = os.environ if env is None else env
        if str(e.get("OMNIKIT_WARROOM_HOOK") or "").strip().lower() in mem_gate.OFF_VALUES:
            return None
        allowed, _, _ = mem_gate.should_inject(payload, env=env, state_dir=state_dir, home=home)
        if not allowed:
            return None
        h = home if home is not None else Path.home()
        sdir = state_dir if state_dir is not None else Path(e.get("OMNIKIT_STATE_DIR") or (h / ".omnikit"))
        import extension_probes

        warroom_hook = extension_probes.try_import_optional("warroom_hook", environ=e)
        if warroom_hook is None:
            return None
        ctx = warroom_hook.decide_context(payload, env=e, state_dir_override=sdir, home=h)
        return ctx.strip() if isinstance(ctx, str) and ctx.strip() else None
    except Exception:  # noqa: BLE001
        return None


def _autoscan_hint(payload: dict[str, Any], *, env: dict[str, str] | None = None, home: Path | None = None) -> str | None:
    """自動盤點開場比對（autoscan_hook.py）；env／home 跟熱頭用同一組（不給就是真實環境）；壞掉一律回 None。"""
    try:
        import autoscan_hook
        return autoscan_hook.hint(payload, env=env, home=home)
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
    if not is_agy:
        return format_output("claude", text)
    warroom_note = _warroom_for_agy(payload, env=env, state_dir=state_dir, home=home)
    notice = None
    if scan_hint is not None:
        try:
            raw_notice = scan_hint(payload, env=env, home=home)
            notice = raw_notice.strip() if isinstance(raw_notice, str) and raw_notice.strip() else None
        except Exception:  # noqa: BLE001  開場比對壞掉不能吃掉記憶熱頭
            notice = None
    if not warroom_note and not notice:
        return format_output("agy", text)
    return format_agy_steps(text, warroom_note, notice)


def project_for_write(payload: dict[str, Any], e: dict[str, str], sdir: Path, h: Path) -> dict[str, str] | None:
    """寫入用的專案判斷：先過同一套盲審閘；只有「這個資料夾還沒登記」（G5）時才試著自動登記 git 專案根目錄。"""
    allowed, reason, proj = mem_gate.should_inject(payload, env=e, state_dir=sdir, home=h)
    if allowed and proj:
        return proj
    if reason.split(":")[0] != "G5":
        return None
    import omnikit_mem
    cwd = str(transcript_parser.normalize(payload)[0].get("cwd") or "").strip()
    if not cwd:
        return None
    status_v, found, _ = omnikit_mem.resolve_project(cwd, state_dir=sdir, env=dict(e), home=h, auto_register=True)
    return found if status_v == "ok" else None


def handle_stop(
    stdin_text: str,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
    compacted: bool = False,
) -> str:
    """Stop（或壓縮前）增量索引至 episodic.sqlite（Antigravity 一律回傳空字串，不觸發 continuation）。"""
    try:
        payload = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    norm, is_agy = transcript_parser.normalize(payload)
    if norm.get("stop_hook_active"):
        return ""
    e = os.environ if env is None else env
    h = home if home is not None else Path.home()
    sdir = state_dir if state_dir is not None else Path(e.get("OMNIKIT_STATE_DIR") or (h / ".omnikit"))
    proj = project_for_write(payload, e, sdir, h)
    if not proj:
        return ""
    tpath = str(norm.get("agy_transcript") if is_agy else (norm.get("transcript_path") or "")).strip()
    if not tpath:
        return ""
    sid = str(norm.get("session_id") or "")
    res = mem.index_session_incremental(
        sdir,
        proj["project_id"],
        tpath,
        provider="agy" if is_agy else "",
        session_id=sid,
        domain=proj["domain"],
        env=e,
    )
    injected = ""
    with contextlib.suppress(Exception):  # 擷取開場注入失敗不能連帶跳過記號與認領
        injected = mem_notes.extract_start_injection(tpath, proj["project_id"])
    with contextlib.suppress(Exception):
        mem_notes.note_session_stop(sdir, proj["project_id"], str(res.get("provider") or ("agy" if is_agy else "")),
                                    sid or Path(tpath).stem, int(res.get("added") or 0), compacted=compacted,
                                    domain=proj["domain"], env=e, start_injection=injected)
        mem_notes.ensure_index(sdir, proj["project_id"], domain=proj["domain"], env=e)
    if is_agy:
        with contextlib.suppress(Exception):
            import inbox
            reply = transcript_parser.agy_last_message(tpath)
            if reply:
                inbox.capture_considered_from_hook(payload, reply, provider="agy", env=e, state_dir=sdir, home=h)
    return ""


def handle_post_compact(
    stdin_text: str,
    *,
    env: dict[str, str] | None = None,
    state_dir: Path | None = None,
    home: Path | None = None,
) -> str:
    """壓縮完成後：輸入帶壓縮摘要（Claude Code 的 compact_summary）就存成一條收尾摘要；沒有就什麼都不做。一律不輸出。"""
    try:
        payload = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    summary = str(payload.get("compact_summary") or "").strip()
    if not summary:
        return ""
    e = os.environ if env is None else env
    h = home if home is not None else Path.home()
    sdir = state_dir if state_dir is not None else Path(e.get("OMNIKIT_STATE_DIR") or (h / ".omnikit"))
    proj = project_for_write(payload, e, sdir, h)
    if not proj:
        return ""
    mem_notes.write_note(sdir, proj["project_id"], "summary", summary, title="壓縮摘要（自動）", source="compact",
                         session=str(payload.get("session_id") or ""), domain=proj["domain"], env=e)
    return ""


def event_of(raw: str, args: list[str]) -> str:
    """這次是哪個事件：指令列旗標優先（--stop、--compact），否則看輸入的 hook_event_name。"""
    if "--stop" in args:
        return "Stop"
    try:
        obj = json.loads(raw) if raw.strip() else {}
    except ValueError:
        obj = {}
    ev = str(obj.get("hook_event_name") or obj.get("hookEventName") or "").strip() if isinstance(obj, dict) else ""
    if "--compact" in args and ev not in ("PreCompact", "PostCompact"):
        return "PreCompact"
    return ev


def _is_stop_event(raw: str, args: list[str]) -> bool:
    return event_of(raw, args) in ("Stop", "SubagentStop")


def dispatch(raw: str, args: list[str], *, env: dict[str, str] | None = None, state_dir: Path | None = None,
             home: Path | None = None, scan_hint=None) -> str:
    """依事件分派。env／state_dir／home 不給就用真實環境（正式入口 main 就是這樣）；測試一律要帶暫存的那一組。
    scan_hint 只交給開場（handle_start），由 main() 注入。"""
    where: dict[str, Any] = {"env": env, "state_dir": state_dir, "home": home}
    ev = event_of(raw, args)
    if ev in ("Stop", "SubagentStop"):
        return handle_stop(raw, **where)
    if ev == "PreCompact":
        handle_stop(raw, compacted=True, **where)
        return ""
    if ev == "PostCompact":
        return handle_post_compact(raw, **where)
    return handle_start(raw, scan_hint=scan_hint, **where)


def read_stdin() -> str:
    """hook 輸入一律當 UTF-8 讀（三家送的都是 UTF-8 JSON），不跟系統語系走：中文 Windows 預設 cp950，
    直接 sys.stdin.read() 會在中文路徑上解碼失敗（整份輸入變空）或讀成亂碼。壞掉的位元組換成 U+FFFD，
    下游（mem_gate 找不到該路徑、autoscan_hook 見 U+FFFD 就靜默）一律 fail-closed。"""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        return sys.stdin.buffer.read().decode("utf-8-sig", errors="replace")
    except (OSError, ValueError, AttributeError):
        return ""


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--selftest" in args:
        assert handle_start("{}") == ""
        assert handle_stop("{}") == ""
        assert _is_stop_event('{"hookEventName": "Stop"}', []) is True
        assert _is_stop_event('{"hook_event_name": "SessionStart"}', []) is False
        assert event_of("{}", ["--compact"]) == "PreCompact" and event_of('{"hook_event_name": "PostCompact"}', ["--compact"]) == "PostCompact"
        assert handle_post_compact("{}") == "" and handle_post_compact('{"compact_summary": ""}') == ""
        assert dispatch('{"hook_event_name": "PreCompact"}', []) == ""
        # 自動盤點開場比對：只對 Antigravity；Claude 的輸入（沒有 hookEventName）不加提示
        agy = handle_start('{"hookEventName": "SessionStart"}', scan_hint=lambda p, **k: "OmniKit 自動盤點：x")
        assert json.loads(agy) == {"injectSteps": [{"systemMessage": {"systemMessage": "OmniKit 自動盤點：x"}}]}
        assert handle_start('{"hook_event_name": "SessionStart"}', scan_hint=lambda p, **k: "OmniKit 自動盤點：x") == ""
        assert format_agy_with_notice("熱頭", "x" * 2000) == format_output("agy", "熱頭")
        near_full = "熱" * 333  # 999 B：接近 mem.HOT_MAX_BYTES 的真實熱頭，加上最長的四類提示（約 420 B）也要留住提示
        assert "y" * 420 in format_agy_with_notice(near_full, "y" * 420)
        assert [s["systemMessage"]["systemMessage"] for s in json.loads(format_agy_steps("熱頭", "戰情", "盤點"))["injectSteps"]] == ["熱頭", "戰情", "盤點"]
        print("mem_hook.py selftest：全部通過")
        return 0
    raw = read_stdin()
    try:
        out = dispatch(raw, args, scan_hint=_autoscan_hint)
    except Exception:  # noqa: BLE001  Hook 故障絕不阻斷對話
        return 0
    if out:
        sys.stdout.buffer.write(out.encode("utf-8"))
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
