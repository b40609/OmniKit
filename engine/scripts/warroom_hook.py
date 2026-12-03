# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""SessionStart hook：開對話時把跨專案戰情台前 3 名（輪到你 → 可收割 → 在跑）塞給 agent 當背景（M1 第 0 層入口）。

只讀本機已經存在的 ~/.omnikit/cockpit/snapshot.json（collector.py --write-snapshot、Cockpit 面板或 DeskCat 刷新寫的），
絕不連網、絕不開慢速子行程（不叫 t3、不跑 collector）。

嚴格靜默（輸出 0 bytes、exit 0）的情況：
- 環境變數 OMNIKIT_WARROOM_HOOK=off 或 OMNIKIT_MEM=off（盲審、工具評測隔離用）；
- snapshot.json 不存在、超過 24 小時、損毀，或 attention_queue 為空；
- stdin 看得出是子代理 session（有 agent_id／agent_type），或是 compact 觸發的 SessionStart；
- cwd 不在 snapshot 登記的任何專案資料夾內，或在暫存目錄裡（未登記目錄、scratch、盲審隔離環境）。

有待處理項目時輸出 <= 600 bytes 的
{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}。

註冊：claude_allow.HOOKS（同時帶進 Claude 薄 plugin 的 hooks.json）。Codex 暫不接（改 codex_hooks.py 會要求使用者重新信任 hooks）。
自我測試：uv run engine/scripts/warroom_hook.py --selftest
"""
from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

MAX_BYTES = 600
MAX_AGE_H = 24.0
OFF_VALUES = frozenset({"0", "off", "false", "no"})
KIND_LABEL = {"needs_me": "輪到你", "harvestable": "可收割", "running": "在跑", "sick": "病態"}


def state_dir(env: dict[str, str] | None = None) -> Path:
    e = os.environ if env is None else env
    raw = e.get("OMNIKIT_STATE_DIR", "").strip()
    return Path(raw) if raw else Path.home() / ".omnikit"


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _norm(p: str | Path) -> str:
    try:
        resolved = str(Path(p).resolve())
    except OSError:
        resolved = str(p)
    return os.path.normcase(os.path.normpath(resolved))


def _inside(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip("\\/") + os.sep)


def load_snapshot(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


def _temp_roots(env: dict[str, str] | None = None) -> list[str]:
    """收集所有暫存根目錄（純讀環境變數與系統常規暫存路徑，絕不呼叫會試寫磁碟的 tempfile.gettempdir()）。"""
    e = os.environ if env is None else env
    raw: list[str] = []
    for k in ("TMPDIR", "TEMP", "TMP"):
        v = str(e.get(k) or "").strip()
        if v:
            raw.append(v)
    if os.name == "nt":
        sys_root = str(e.get("SystemRoot") or e.get("WINDIR") or r"C:\Windows").strip()
        if sys_root:
            raw.append(os.path.join(sys_root, "Temp"))
        local_app = str(e.get("LOCALAPPDATA") or "").strip()
        if local_app:
            raw.append(os.path.join(local_app, "Temp"))
    else:
        raw.extend(("/tmp", "/var/tmp"))
    out: list[str] = []
    seen: set[str] = set()
    for p in raw:
        n = _norm(p)
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def project_for_cwd(doc: dict, cwd: str, *, env: dict[str, str] | None = None) -> dict | None:
    if not cwd:
        return None
    c = _norm(cwd)
    if any(_inside(c, root) for root in _temp_roots(env)):
        return None
    best = None
    for p in doc.get("projects") or []:
        if not isinstance(p, dict) or not p.get("path"):
            continue
        root = _norm(p["path"])
        if _inside(c, root) and (best is None or len(root) > len(_norm(best["path"]))):
            best = p
    return best


def pick_items(doc: dict, top: int = 3) -> list[dict]:
    queue = [x for x in doc.get("attention_queue") or [] if isinstance(x, dict)]
    ordered = ([x for x in queue if x.get("kind") == "needs_me"]
               + [x for x in queue if x.get("kind") == "harvestable"]
               + [x for x in doc.get("running_threads") or [] if isinstance(x, dict)])
    return ordered[:top]


def render(doc: dict, items: list[dict], title_limit: int = 24) -> str:
    parts = []
    for i, x in enumerate(items, 1):
        title = str(x.get("title") or "")[:title_limit]
        tag = str(x.get("status_tag") or "")
        parts.append(f"{i}){KIND_LABEL.get(x.get('kind'), x.get('kind'))}｜{str(x.get('project_name') or '')[:16]}｜{title}{tag}")
    extra = []
    drift = len(doc.get("pin_drift") or [])
    sick = len(doc.get("sick_threads") or [])
    if drift:
        extra.append(f"掉pin主線{drift}")
    if sick:
        extra.append(f"病態單{sick}")
    tail = f"（{'、'.join(extra)}）" if extra else ""
    return ("OmniKit 戰情台跨專案前3：" + "；".join(parts) + tail
            + "。完整清單與額度：uv run engine/scripts/kit.py next；只供參考，照使用者這次的要求做。")


def build_output(doc: dict) -> str:
    items = pick_items(doc)
    if not items:
        return ""
    for limit in (24, 16, 10, 6, 0):
        ctx = render(doc, items, title_limit=limit)
        out = json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}},
                         ensure_ascii=False)
        if len(out.encode("utf-8")) <= MAX_BYTES:
            return out
    return ""


def decide(stdin_text: str, *, env: dict[str, str] | None = None, now: datetime | None = None) -> str:
    """回傳要印的字串；空字串代表靜默。"""
    e = os.environ if env is None else env
    if (e.get("OMNIKIT_WARROOM_HOOK", "").strip().lower() in OFF_VALUES
            or e.get("OMNIKIT_MEM", "").strip().lower() in OFF_VALUES
            or e.get("OMNIKIT_BLIND", "").strip()
            or e.get("OMNIKIT_EVAL_ISOLATED", "").strip()):
        return ""
    try:
        payload = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if payload.get("agent_id") or payload.get("agent_type") or str(payload.get("source") or "") == "compact":
        return ""
    path = state_dir(e) / "cockpit" / "snapshot.json"
    if not path.is_file():
        return ""
    doc = load_snapshot(path)
    if not doc:
        return ""
    made = _parse(doc.get("overview_generated_at") or doc.get("generated_at"))
    ref = now or datetime.now(UTC)
    if made is None or (ref - made).total_seconds() > MAX_AGE_H * 3600 or (made - ref).total_seconds() > 3600:
        return ""
    if not [x for x in doc.get("attention_queue") or [] if isinstance(x, dict)]:
        return ""
    cwd = str(payload.get("cwd") or "")
    if project_for_cwd(doc, cwd, env=e) is None:
        return ""
    return build_output(doc)


def main() -> int:
    try:
        data = sys.stdin.read() if not sys.stdin.isatty() else ""
    except (OSError, ValueError):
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
        ok("attention_queue 為空：靜默", decide(stdin, env=env, now=now) == "")
        snap.write_text('{"schema_version": 2, "attention_qu', encoding="utf-8")
        ok("快照損毀：靜默", decide(stdin, env=env, now=now) == "")
        ok("stdin 不是 JSON：靜默", decide("not json", env=env, now=now) == "")
    print("warroom_hook.py selftest：" + ("全部通過" if not fails else f"{len(fails)} 項失敗"))
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        sys.exit(selftest())
    sys.exit(main())
