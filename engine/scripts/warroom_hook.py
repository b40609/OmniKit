# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""SessionStart hook：開對話時把跨專案戰情台前 3 名（輪到你 → 可收割 → 在跑）塞給 agent 當背景（M1 第 0 層入口）。

只讀本機已經存在的 ~/.omnikit/cockpit/snapshot.json（collector.py --write-snapshot、Cockpit 面板或 DeskCat 刷新寫的），
絕不連網、絕不開慢速子行程（不叫 t3、不跑 collector）。

嚴格靜默（輸出 0 bytes、exit 0）的情況：
- 環境變數 OMNIKIT_WARROOM_HOOK=off 或 OMNIKIT_MEM=off（盲審、工具評測隔離用）；
- snapshot.json 不存在、超過 24 小時、損毀，或沒有待處理項目與里程碑；
- stdin 看得出是子代理 session（有 agent_id／agent_type），或是 compact 觸發的 SessionStart；
- cwd 不在 snapshot 登記的任何專案資料夾內，或在暫存目錄裡（未登記目錄、scratch、盲審隔離環境）。

有待處理項目時輸出 <= 600 bytes 的
{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}。

註冊：claude_allow.HOOKS（同時帶進 Claude 薄 plugin 的 hooks.json）。Codex 經 t3_watch，Antigravity 經 mem_hook 共用 decide_context。
自我測試：uv run engine/scripts/warroom_hook.py --selftest
"""
from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

MAX_BYTES = 600
MAX_AGE_H = 24.0
OFF_VALUES = frozenset({"0", "off", "false", "no", "none"})
ON_VALUES = frozenset({"1", "on", "true", "yes"})
KIND_LABEL = {"needs_me": "輪到你", "harvestable": "可收割", "running": "在跑", "sick": "病態"}


def _ensure_scripts_path() -> None:
    if _SCRIPTS_DIR not in sys.path:
        sys.path.insert(0, _SCRIPTS_DIR)


def state_dir(env: dict[str, str] | None = None) -> Path:
    e = os.environ if env is None else env
    raw = str(e.get("OMNIKIT_STATE_DIR") or "").strip()
    if raw:
        return Path(raw)
    keys = ("USERPROFILE", "HOME") if os.name == "nt" else ("HOME", "USERPROFILE")
    for k in keys:
        val = str(e.get(k) or "").strip()
        if val:
            return Path(val) / ".omnikit"
    return Path.home() / ".omnikit"


def is_enabled(state_dir_path: Path | None = None, *, env: dict[str, str] | None = None) -> bool:
    """判定 warroom_hook 是否啟用（隔離旗標 > OMNIKIT_WARROOM_HOOK > kit.yaml active_profile.hooks.warroom_hook > 預設 True）。"""
    e = os.environ if env is None else env
    if (e.get("OMNIKIT_MEM", "").strip().lower() in OFF_VALUES
            or e.get("OMNIKIT_BLIND", "").strip()
            or e.get("OMNIKIT_EVAL_ISOLATED", "").strip()
            or e.get("OMNIKIT_NO_NOTIFY")):
        return False
    raw_flag = str(e.get("OMNIKIT_WARROOM_HOOK", "") or "").strip().lower()
    if raw_flag in OFF_VALUES:
        return False
    if raw_flag in ON_VALUES:
        return True
    sdir = state_dir_path if state_dir_path is not None else state_dir(e)
    try:
        _ensure_scripts_path()
        import output_budget

        if output_budget.read_kit_profile_hooks(sdir).get("warroom_hook") is False:
            return False
    except OSError:
        pass
    return True


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def load_snapshot(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


SUBAGENT_KEYS = ("agent_id", "agent_type", "subagent", "isSubagent")
BALL_LABELS = {"user": "使用者", "agent": "agent", "parked": "停泊"}


def _payload_cwd(payload: dict) -> str:
    ws = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else []
    return str(payload.get("cwd") or (ws[0] if ws else "") or "").strip()


def project_for_cwd(
    doc: dict,
    cwd: str,
    *,
    env: dict[str, str] | None = None,
    sdir: Path | None = None,
    home: Path | None = None,
    payload: dict | None = None,
) -> dict | None:
    if not cwd:
        return None
    # 直接匹配與 linked worktree 都由同一組 G1–G7 判定，隔離檢查失敗時靜默。
    try:
        _ensure_scripts_path()
        import mem_gate

        projects = [p for p in doc.get("projects") or [] if isinstance(p, dict) and p.get("id") and p.get("path")]
        allowed, _, match = mem_gate.should_inject(
            {**(payload or {}), "cwd": cwd}, env=env, state_dir=sdir, home=home,
            projects=[{"root": str(p["path"]), "project_id": str(p["id"])} for p in projects],
        )
        if allowed and match:
            return next(p for p in projects if str(p["id"]) == match["project_id"])
    except Exception:  # noqa: BLE001
        return None
    return None


def resolve_project_milestone(doc: dict, proj: dict | None) -> dict | None:
    if not isinstance(proj, dict):
        return None
    ms = proj.get("milestone")
    if isinstance(ms, dict) and ms.get("source") not in (None, "", "none", "error"):
        return ms
    pid = str(proj.get("id") or "").strip()
    if not pid:
        return None
    b2_proj = ((doc.get("b2") or {}).get("projects") or {}).get(pid.casefold())
    if isinstance(b2_proj, dict):
        b2_ms = b2_proj.get("milestone")
        if isinstance(b2_ms, dict) and b2_ms.get("source") not in (None, "", "none", "error"):
            return b2_ms
    return None


def format_milestone_line(proj: dict | None, ms: dict | None, limit: int = 24) -> str:
    if not isinstance(proj, dict) or not isinstance(ms, dict):
        return ""
    phase = str(ms.get("current_phase") or "").strip()
    done = ms.get("milestones_done")
    total = ms.get("milestones_total")
    pct = ms.get("pct")
    nxt = str(ms.get("next_milestone") or "").strip()
    if not phase and total is None and not nxt:
        return ""
    pname = str(proj.get("name") or proj.get("id") or "")[:14]
    prog_txt = f" {done}/{total}({pct}%)" if (total is not None and pct is not None) else (
        f" {done}/{total}" if total is not None else ""
    )
    phase_short = (phase[:limit] if limit > 0 else "") if phase else "進行中"
    nxt_short = f"→{nxt[:limit]}" if (nxt and limit > 0) else ""
    ball = BALL_LABELS.get(str(ms.get("ball_owner") or ""), "")
    ball_txt = f"［球:{ball}］" if ball else ""
    return f"本案({pname})：{phase_short}{prog_txt}{nxt_short}{ball_txt}".strip()


def pick_items(doc: dict, top: int = 3) -> list[dict]:
    queue = [x for x in doc.get("attention_queue") or [] if isinstance(x, dict)]
    ordered = ([x for x in queue if x.get("kind") == "needs_me"]
               + [x for x in queue if x.get("kind") == "harvestable"]
               + [x for x in doc.get("running_threads") or [] if isinstance(x, dict)])
    return ordered[:top]


def render(doc: dict, items: list[dict], title_limit: int = 24, *, milestone_line: str = "", compact_tail: bool = False) -> str:
    parts = []
    for i, x in enumerate(items, 1):
        title = str(x.get("title") or "")[:title_limit]
        tag = str(x.get("status_tag") or "")[:10]
        parts.append(f"{i}){KIND_LABEL.get(x.get('kind'), x.get('kind'))}｜{str(x.get('project_name') or '')[:16]}｜{title}{tag}")
    extra = []
    drift = len(doc.get("pin_drift") or [])
    sick = len(doc.get("sick_threads") or [])
    if drift:
        extra.append(f"掉pin主線{drift}")
    if sick:
        extra.append(f"病態單{sick}")
    tail = f"（{'、'.join(extra)}）" if extra else ""
    ms_seg = f"。{milestone_line}" if milestone_line else ""
    if not parts:
        if not milestone_line:
            return ""
        return f"OmniKit 路標：{milestone_line}。開場簡報卡點與進度，照本次要求做。"
    ending = "。開場簡報卡點與進度，照本次要求做。" if compact_tail else "。完整清單與額度：uv run engine/scripts/kit.py next；開場簡報卡點與進度，照本次要求做。"
    return f"OmniKit 戰情台跨專案前{len(parts)}：" + "；".join(parts) + tail + ms_seg + ending


def build_context(doc: dict, *, proj: dict | None = None, max_json_bytes: int = MAX_BYTES) -> str:
    items = pick_items(doc) if doc.get("attention_queue") else []
    ms = resolve_project_milestone(doc, proj)
    if not items and not ms:
        return ""
    # 優先保留本案進度與第一筆卡關的標題，先縮短文字，再減少低順位項目。
    for count in range(len(items), (0 if items else -1), -1):
        for limit, compact in ((24, False), (24, True), (16, True), (10, True), (6, True)):
            line = format_milestone_line(proj, ms, limit=limit)
            ctx = render(doc, items[:count], title_limit=limit, milestone_line=line, compact_tail=compact)
            if ctx and len(_encode_context(ctx).encode("utf-8")) <= max_json_bytes:
                return ctx
    return ""


def _encode_context(ctx: str) -> str:
    if not ctx:
        return ""
    return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}},
                      ensure_ascii=False)


def build_output(doc: dict, *, proj: dict | None = None) -> str:
    return _encode_context(build_context(doc, proj=proj))


def decide_context(
    stdin_or_payload: str | dict,
    *,
    env: dict[str, str] | None = None,
    state_dir_override: Path | None = None,
    home: Path | None = None,
    now: datetime | None = None,
    max_json_bytes: int = MAX_BYTES,
) -> str:
    """回傳純文字戰情＋本案大局里程碑摘要（供 Claude warroom_hook、Codex t3_watch、Antigravity mem_hook 共用）；靜默時回空字串。"""
    e = os.environ if env is None else env
    if state_dir_override is not None:
        sdir = state_dir_override
    elif str(e.get("OMNIKIT_STATE_DIR") or "").strip():
        sdir = state_dir(e)
    elif home is not None:
        sdir = Path(home) / ".omnikit"
    else:
        sdir = state_dir(e)
    if not is_enabled(sdir, env=e):
        return ""
    if isinstance(stdin_or_payload, dict):
        payload = stdin_or_payload
    else:
        try:
            payload = json.loads(stdin_or_payload) if stdin_or_payload.strip() else {}
        except ValueError:
            payload = {}
    if not isinstance(payload, dict):
        return ""
    if any(payload.get(k) for k in SUBAGENT_KEYS) or str(payload.get("source") or "").strip().lower() == "compact":
        return ""
    cwd = _payload_cwd(payload)
    if not cwd or "\N{REPLACEMENT CHARACTER}" in cwd:
        return ""
    path = sdir / "cockpit" / "snapshot.json"
    if not path.is_file():
        return ""
    doc = load_snapshot(path)
    if not doc:
        return ""
    made = _parse(doc.get("overview_generated_at") or doc.get("generated_at"))
    ref = now or datetime.now(UTC)
    if made is None or (ref - made).total_seconds() > MAX_AGE_H * 3600 or (made - ref).total_seconds() > 3600:
        return ""
    proj = project_for_cwd(doc, cwd, env=e, sdir=sdir, home=home, payload=payload)
    if proj is None:
        return ""
    return build_context(doc, proj=proj, max_json_bytes=max_json_bytes)


def decide(stdin_text: str, *, env: dict[str, str] | None = None, now: datetime | None = None) -> str:
    """回傳要印的 JSON 字串；空字串代表靜默。"""
    return _encode_context(decide_context(stdin_text, env=env, now=now))


def main() -> int:
    try:
        data = sys.stdin.buffer.read().decode("utf-8-sig", errors="replace") if not sys.stdin.isatty() else ""
    except (OSError, ValueError, AttributeError):
        data = ""
    try:
        out = decide(data)
    except Exception:  # noqa: BLE001  hook 任何錯誤都安靜結束，不能讓對話開不起來
        return 0
    if out:
        sys.stdout.buffer.write(out.encode("utf-8"))
        sys.stdout.flush()
    return 0


def selftest() -> int:
    import tempfile

    fails: list[str] = []

    def ok(label: str, cond: bool) -> None:
        print(("通過：" if cond else "失敗：") + label)
        if not cond:
            fails.append(label)

    now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    with tempfile.TemporaryDirectory() as t:
        base = Path(t)
        st = base / "state"
        (st / "cockpit").mkdir(parents=True)
        # 專案資料夾不能在暫存目錄底下（那會被當成 scratch 靜默），用家目錄底下不存在的路徑模擬已登記專案
        proj = Path.home() / "omnikit-warroom-selftest-proj"
        env = {"OMNIKIT_STATE_DIR": str(st), "TEMP": str(base), "TMP": str(base)}
        stdin = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(proj / "src")})
        ok("snapshot 不存在：靜默", decide(stdin, env=env, now=now) == "")
        snap = st / "cockpit" / "snapshot.json"
        item = {"project_id": "P", "project_name": "Proj", "is_mainline": False, "reason": "r",
                "provider_instance_id": "claudeAgent", "model": "claude-opus-5-5", "updated_at": "2026-12-01T08:00:00+00:00"}
        doc = {"schema_version": 2, "generated_at": "2026-12-01T08:30:00+00:00", "overview_generated_at": "2026-12-01T08:30:00+00:00",
               "projects": [{"id": "P", "name": "Proj", "path": str(proj)}],
               "attention_queue": [{**item, "kind": "harvestable", "thread_id": "h", "title": "可以收的子單", "status_tag": "【完成待收尾】"},
                                   {**item, "kind": "needs_me", "thread_id": "n", "title": "選方案" * 30, "status_tag": "【等你決定】"}],
               "running_threads": [{**item, "kind": "running", "thread_id": "r", "title": "跑測試"},
                                   {**item, "kind": "running", "thread_id": "r2", "title": "第二條"}],
               "sick_threads": [{"thread_id": "s"}], "pin_drift": [{"thread_id": "m"}]}
        snap.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        out = decide(stdin, env=env, now=now)
        ok("已登記專案內開對話：輸出 SessionStart additionalContext，<= 600 bytes",
           bool(out) and len(out.encode("utf-8")) <= MAX_BYTES
           and json.loads(out)["hookSpecificOutput"]["hookEventName"] == "SessionStart")
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""
        ok("前 3 名依 輪到你 → 可收割 → 在跑，並提示掉 pin 與病態單數",
           ctx.index("輪到你") < ctx.index("可收割") < ctx.index("在跑") and "第二條" not in ctx
           and "掉pin主線1" in ctx and "病態單1" in ctx)
        ok("OMNIKIT_WARROOM_HOOK=off：靜默", decide(stdin, env={**env, "OMNIKIT_WARROOM_HOOK": "off"}, now=now) == "")
        ok("OMNIKIT_MEM=off：靜默", decide(stdin, env={**env, "OMNIKIT_MEM": "off"}, now=now) == "")
        ok("未登記目錄：靜默", decide(json.dumps({"cwd": str(Path.home() / "elsewhere")}), env=env, now=now) == "")
        ok("暫存目錄（scratch、盲審隔離）：靜默", decide(json.dumps({"cwd": str(base)}), env=env, now=now) == "")
        ok("沒有 cwd：靜默", decide("{}", env=env, now=now) == "")
        ok("子代理 session：靜默", decide(json.dumps({"cwd": str(proj), "agent_id": "a1"}), env=env, now=now) == "")
        ok("compact 觸發：靜默", decide(json.dumps({"cwd": str(proj), "source": "compact"}), env=env, now=now) == "")
        ok("快照超過 24 小時：靜默", decide(stdin, env=env, now=datetime(2026, 12, 2, 9, 0, tzinfo=UTC)) == "")
        snap.write_text(json.dumps({**doc, "attention_queue": []}, ensure_ascii=False), encoding="utf-8")
        ok("attention_queue 為空（且無里程碑）：靜默", decide(stdin, env=env, now=now) == "")
        doc_ms = {
            **doc,
            "projects": [{
                "id": "P",
                "name": "Proj",
                "path": str(proj),
                "milestone": {
                    "current_phase": "W1 地基",
                    "milestones_done": 2,
                    "milestones_total": 8,
                    "pct": 25,
                    "next_milestone": "W1-03: 全局里程碑",
                    "ball_owner": "agent",
                    "source": "spec+now",
                },
            }],
        }
        snap.write_text(json.dumps(doc_ms, ensure_ascii=False), encoding="utf-8")
        out_ms = decide(stdin, env=env, now=now)
        ctx_ms = json.loads(out_ms)["hookSpecificOutput"]["additionalContext"] if out_ms else ""
        ok("W1-04：帶結構化里程碑時同時輸出前 3 名與本案里程碑且 <= 600 bytes",
           bool(out_ms) and len(out_ms.encode("utf-8")) <= MAX_BYTES
           and "輪到你" in ctx_ms and "2/8(25%)" in ctx_ms)
        snap.write_text('{"schema_version": 2, "attention_qu', encoding="utf-8")
        ok("快照損毀：靜默", decide(stdin, env=env, now=now) == "")
        ok("stdin 不是 JSON：靜默", decide("not json", env=env, now=now) == "")
        snap.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        (st / "kit.yaml").write_text("active_profile: default\nprofiles:\n  default:\n    hooks:\n      warroom_hook: false\n", encoding="utf-8")
        ok("kit.yaml hooks.warroom_hook=false：靜默", decide(stdin, env=env, now=now) == "")
        ok("OMNIKIT_WARROOM_HOOK=on 覆蓋 kit.yaml 關閉", bool(decide(stdin, env={**env, "OMNIKIT_WARROOM_HOOK": "on"}, now=now)))
        ok("OMNIKIT_BLIND=1 壓過 OMNIKIT_WARROOM_HOOK=on 保持靜默",
           decide(stdin, env={**env, "OMNIKIT_WARROOM_HOOK": "on", "OMNIKIT_BLIND": "1"}, now=now) == "")
    print("warroom_hook.py selftest：" + ("全部通過" if not fails else f"{len(fails)} 項失敗"))
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        sys.exit(selftest())
    sys.exit(main())
