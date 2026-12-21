# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Claude Code 與 Codex 的 Stop hook：該開新對話時提醒使用者。只提醒，不做任何動作（只記下哪則提示講過了）。

三種訊號（換主題只能靠模型判斷，不在這裡）：
1. 笨區水位預警（2026-11-29 補入）：
   在尚未發生自動壓縮前，本回合上下文首次跨過 SMART_ZONE_TOKENS（預設 180,000，可用環境變數
   OMNIKIT_SMART_ZONE_TOKENS 調整、設 0 停用）時溫和提醒一次，之後不再重複打擾。
   若提供 session_id 與 state_dir，會記錄已提醒的會話避免跨回合中斷漏報或同回合重複觸發。
2. 自動壓縮：這段對話累計第 1、3、9、27… 次自動壓縮發生在這一回合時提醒（不限模型上限）。
3. 任務告一段落：這一回合成功跑了 git push，而且是這段對話的第一次（之後每回合都 push，不再提醒）。
子對話不提醒：單輪 sdk 起頭之派發子任務與非互動 CLI 子對話皆跳過；但 T3 Code／Claude 桌面版（entrypoint 為
t3-code 或 claude-desktop）中累積 >= 2 則使用者訊息之互動主線會納入提醒。
另外兩種小提示（tips.py，內容在 data/tips.json）：
- 主線 session 的第一回合結束時，講一則用法提示（一天最多一則、每則只講一次；新的官方功能加進 data/tips.json 就會講到）。
  子對話、Codex 的 exec（非互動）、CI 都不講。
- Claude Code 這段對話第一次 git push 時，/insights 的報告超過 14 天沒更新就提醒一句（14 天內只提醒一次）。
2026-11-17 起不再附 notify.py 的工具通知（有更好的選擇、試用到期）：建議與週報已停用，notify.py 留著但沒有人叫。

從 stdin 讀 hook 輸入，再讀 transcript_path 的 JSONL（Claude Code 的對話紀錄或 Codex 的 rollout，
自動分辨）；一般提醒使用 systemMessage，水位升級時以 Stop 的 block/reason 要求模型收尾。任何錯誤都安靜結束（exit 0），提醒壞掉不能干擾對話。

註冊：install.ps1 經 claude_allow.py 寫進 ~/.claude/settings.json 的 hooks.Stop，
經 codex_hooks.py 寫進 ~/.codex/config.toml 的 [[hooks.Stop]]。
自我測試：uv run engine/scripts/session_nudge.py --selftest
"""
import json
import os
import re
import sys
import tempfile
from pathlib import Path

SHELLS = {"Bash", "PowerShell"}
# 只認指令開頭或 ; & | 之後的 git push，commit 訊息裡提到 git push 不算
PUSH = re.compile(r"(?:^|[;&|]\s*)git(?:\s+-C\s+\S+)*\s+push\b(?!.*--dry-run)", re.MULTILINE)
PUSHED = "這一回合已推送到遠端。這件事若告一段落，下一件事建議開新對話。"
DEFAULT_SMART_ZONE_TOKENS = 180_000
INTERACTIVE_SDK_ENTRYPOINTS = {"t3-code", "claude-desktop"}
# Codex rollout 只解析含這些字的行；大型 rollout 可達上百 MB
CODEX_MARKS = ('"task_started"', '"compacted"', '"UserMessage"', '"CommandExecution"',
               '"user_message"', '"exec_command_end"', '"token_count"')


def smart_zone_limit() -> int:
    raw = os.environ.get("OMNIKIT_SMART_ZONE_TOKENS", "").strip()
    if not raw:
        return DEFAULT_SMART_ZONE_TOKENS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_SMART_ZONE_TOKENS


def _handoff_cmd(agent: str) -> str:
    return "$omnikit-handoff（或 $ok 交接）" if agent.lower() == "codex" else "/omnikit-handoff（或 /ok 交接）"


def smart_zone_msg(tokens: int, agent: str) -> str:
    return (f"這段對話上下文已達約 {tokens // 1000}k tokens（進入長上下文衰減區）。"
            f"若這件事告一段落建議開新對話；還沒做完可輸入 {_handoff_cmd(agent)} 保留脈絡。")


def _load_nudged_ids(state_dir: Path | None) -> set[str]:
    if state_dir is None:
        return set()
    p = state_dir / "harness" / "smart-zone-nudged.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return {x for x in data[-500:] if isinstance(x, str)} if isinstance(data, list) else set()
    except (OSError, ValueError):
        return set()


def _mark_nudged_id(state_dir: Path | None, session_id: str | None) -> None:
    if state_dir is None or not session_id:
        return
    p = state_dir / "harness" / "smart-zone-nudged.json"
    cur: list[str] = []
    try:
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                cur = [x for x in raw if isinstance(x, str)]
    except (OSError, ValueError):
        cur = []  # 檔案損毀或截斷時自癒重建
    try:
        if session_id not in cur:
            cur.append(session_id)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(cur[-500:], ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def claude_ctx_tokens(e: dict) -> int:
    if e.get("type") != "assistant" or e.get("isSidechain"):
        return 0
    u = (e.get("message") or {}).get("usage")
    if not isinstance(u, dict):
        return 0
    return int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)


def is_claude_subagent(entries: list[dict], prompts: list[int]) -> bool:
    """判定是否為不提醒的子對話：sdk 起頭一律跳過，但 T3／桌面版累積 >= 2 則使用者訊息之互動主線例外。"""
    if not prompts:
        return False
    first = entries[prompts[0]]
    if first.get("turnOrigin") != "sdk":
        return False
    return not (len(prompts) >= 2 and str(first.get("entrypoint") or "") in INTERACTIVE_SDK_ENTRYPOINTS)


def codex_ctx_tokens(e: dict) -> int:
    if kind(e) != "token_count":
        return 0
    last = ((e.get("payload") or {}).get("info") or {}).get("last_token_usage")
    if not isinstance(last, dict):
        return 0
    return int(last.get("input_tokens") or 0)


def compacted(n: int, agent: str) -> str:
    return (f"這段對話已自動壓縮 {n} 次，早先的細節可能已經遺失。"
            f"下一件事若跟目前任務無關，建議開新對話；目前的任務要接著做，輸入 {_handoff_cmd(agent)} 就好。")


def is_prompt(e: dict) -> bool:
    """使用者自己送出的訊息；tool_result、系統插入的與壓縮後的摘要不算。"""
    if e.get("type") != "user" or e.get("isMeta") or e.get("isSidechain") or e.get("isCompactSummary"):
        return False
    content = (e.get("message") or {}).get("content")
    return isinstance(content, str) or any(b.get("type") == "text" for b in content or [])


def auto_compacted(e: dict) -> bool:
    return e.get("type") == "system" and e.get("subtype") == "compact_boundary" \
        and (e.get("compactMetadata") or {}).get("trigger") == "auto"


def pushed(entries: list[dict]) -> bool:
    blocks = [b for e in entries
              if isinstance(c := (e.get("message") or {}).get("content"), list) for b in c]
    pushes = {b.get("id") for b in blocks if b.get("type") == "tool_use" and b.get("name") in SHELLS
              and PUSH.search(str((b.get("input") or {}).get("command", "")))}
    return any(b.get("type") == "tool_result" and b.get("tool_use_id") in pushes and not b.get("is_error")
               for b in blocks)


def nudge(entries: list[dict], session_id: str | None = None, state_dir: Path | None = None) -> list[str]:
    prompts = [i for i, e in enumerate(entries) if is_prompt(e)]
    if is_claude_subagent(entries, prompts):
        return []
    start = prompts[-1] if prompts else 0
    msgs = []
    compacts = [i for i, e in enumerate(entries) if auto_compacted(e)]
    during = sum(i >= start for i in compacts)
    if during and compaction_level(len(compacts)) > compaction_level(len(compacts) - during):
        msgs.append(compacted(len(compacts), "Claude"))
    elif not compacts and (limit := smart_zone_limit()) > 0:
        cur_max = max((claude_ctx_tokens(e) for e in entries[start:]), default=0)
        if state_dir is not None and session_id:
            if cur_max >= limit and session_id not in _load_nudged_ids(state_dir):
                msgs.append(smart_zone_msg(cur_max, "Claude"))
                _mark_nudged_id(state_dir, session_id)
        else:
            prev_max = max((claude_ctx_tokens(e) for e in entries[:start]), default=0)
            if prev_max < limit <= cur_max:
                msgs.append(smart_zone_msg(cur_max, "Claude"))
    if pushed(entries[start:]) and not pushed(entries[:start]):
        msgs.append(PUSHED)
    return msgs


def kind(e: dict) -> str | None:
    p = e.get("payload")
    return p.get("type") if isinstance(p, dict) else None


def compaction_level(n: int) -> int:
    """第 1、3、9、27… 次壓縮各升一級。"""
    level = 0
    while n >= 3 ** level:
        level += 1
    return level


def codex_items(entries: list[dict]):
    """item_completed 與舊版事件（user_message、exec_command_end）統一成 item；兩種寫法都看過。"""
    for e in entries:
        k = kind(e)
        if k == "item_completed":
            yield e["payload"].get("item") or {}
        elif k == "user_message":
            yield {"type": "UserMessage"}
        elif k == "exec_command_end":
            yield {**e["payload"], "type": "CommandExecution"}


def codex_pushed(items) -> bool:
    for it in items:
        argv = it.get("command") or []
        argv = [argv] if isinstance(argv, str) else [str(a) for a in argv]
        if it.get("type") == "CommandExecution" and it.get("exit_code") == 0 \
                and any(PUSH.search(a) for a in [*argv, " ".join(argv)]):
            return True
    return False


def codex_nudge(entries: list[dict], turn_id: str | None = None,
                session_id: str | None = None, state_dir: Path | None = None) -> list[str]:
    """Codex rollout：回合從 task_started 開始；壓縮次數是 compacted 的 window_number。"""
    starts = [i for i, e in enumerate(entries) if kind(e) == "task_started"]
    start = next((i for i in reversed(starts) if entries[i]["payload"].get("turn_id") == turn_id),
                 starts[-1] if starts else 0)
    end = next((i for i in starts if i > start), len(entries))
    items = list(codex_items(entries[start:end]))
    if not any(it.get("type") == "UserMessage" for it in items):
        return []  # 手動 /compact 這類沒有使用者訊息的回合

    msgs = []
    windows = [(i, e["payload"].get("window_number", 0)) for i, e in enumerate(entries[:end])
               if e.get("type") == "compacted" and isinstance(e.get("payload"), dict)]
    during = [w for i, w in windows if i > start]
    if during:
        # 分頁後的 rollout 可能不含之前的壓縮紀錄，就當這一回合的第一次壓縮之前是 n - 1 次
        prev = next((w for i, w in reversed(windows) if i < start), during[0] - 1)
        if compaction_level(during[-1]) > compaction_level(prev):
            msgs.append(compacted(during[-1], "Codex"))
    elif not windows and (limit := smart_zone_limit()) > 0:
        cur_max = max((codex_ctx_tokens(e) for e in entries[start:end]), default=0)
        if state_dir is not None and session_id:
            if cur_max >= limit and session_id not in _load_nudged_ids(state_dir):
                msgs.append(smart_zone_msg(cur_max, "Codex"))
                _mark_nudged_id(state_dir, session_id)
        else:
            prev_max = max((codex_ctx_tokens(e) for e in entries[:start]), default=0)
            if prev_max < limit <= cur_max:
                msgs.append(smart_zone_msg(cur_max, "Codex"))

    if codex_pushed(items) and not codex_pushed(codex_items(entries[:start])):
        msgs.append(PUSHED)
    return msgs


def read_jsonl(path: str) -> list[dict]:
    entries, codex = [], False
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f):
            if codex and not any(m in line for m in CODEX_MARKS):
                continue
            try:
                e = json.loads(line)
            except ValueError:  # 寫到一半的最後一行
                continue
            codex = codex or (n == 0 and e.get("type") == "session_meta")
            entries.append(e)
    return entries


def is_codex(entries: list[dict]) -> bool:
    return bool(entries) and entries[0].get("type") == "session_meta"


def first_turn(entries: list[dict]) -> bool:
    """主線 session 的第一回合：使用者只送過一則訊息，不是子對話，也不是 Codex 的 exec（非互動）。"""
    if is_codex(entries):
        if "exec" in str((entries[0].get("payload") or {}).get("originator", "")).lower():
            return False
        return sum(1 for it in codex_items(entries) if it.get("type") == "UserMessage") == 1
    prompts = [e for e in entries if is_prompt(e)]
    return len(prompts) == 1 and prompts[0].get("turnOrigin") != "sdk"


def notice(entries: list[dict], due=None) -> list[str]:
    """第一回合才問 tips.py 有沒有要講的用法提示；任何錯誤都當成沒有。"""
    if not first_turn(entries):
        return []
    try:
        if due is None:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from tips import due
        msg = due("codex" if is_codex(entries) else "claude")
    except Exception:  # noqa: BLE001
        return []
    return [msg] if msg else []


def account_alerts(entries: list[dict], due=None) -> list[str]:
    """主線第一回合查 pool-state.json 有沒有未解決的高優先帳號異常（驗證鎖、登入過期、停權）；純讀 JSON，錯誤安靜略過。"""
    if not first_turn(entries):
        return []
    try:
        if due is None:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import extension_probes
            account_pool = extension_probes.try_import_optional("account_pool")
            if account_pool is None:
                return []
            import statedir
            msg = account_pool.due_alert(statedir.STATE)
        else:
            msg = due()
    except Exception:  # noqa: BLE001
        return []
    return [msg] if msg else []


def discovery_alerts(entries: list[dict], check=None) -> list[str]:
    """主線第一回合零耗額查環境快取有無未驗證新模型格或快取損毀；只印單行提示，絕不自動發探測。"""
    if not first_turn(entries):
        return []
    try:
        if check is None:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import extension_probes
            accounts = extension_probes.try_import_optional("accounts")
            dispatch = extension_probes.try_import_optional("dispatch")
            if accounts is None or dispatch is None:
                return []
            import profiles
            import statedir
            sdir = statedir.STATE
            data = profiles.DATA
            pname, _ = profiles.resolve(data, sdir)
            pfolder = profiles.folder(data, sdir, pname)
            mine = dispatch.personal(pfolder) if pfolder else None
            if not mine:
                return []
            hint, errs = accounts.unverified_probe_hint(sdir, data, mine=mine)
            if errs:
                return [f"環境模型快取異常（{errs[0]}）"]
            return [hint] if hint else []
        msg = check()
        return [msg] if msg else []
    except Exception:  # noqa: BLE001
        return []


def insights(entries: list[dict], msgs: list[str], due=None) -> list[str]:
    """Claude Code 這一回合有「已推送」的提醒時，順便問 tips.py 要不要提醒跑 /insights；任何錯誤都當成沒有。"""
    if is_codex(entries) or PUSHED not in msgs:
        return []
    try:
        if due is None:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from tips import insights_due as due
        msg = due()
    except Exception:  # noqa: BLE001
        return []
    return [msg] if msg else []


def main() -> int:
    try:
        data = json.load(sys.stdin)
        if data.get("stop_hook_active"):
            return 0
        entries = read_jsonl(data["transcript_path"])
        sid = data.get("session_id") or Path(data["transcript_path"]).stem
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import statedir
        sdir = statedir.state_dir()
        msgs = codex_nudge(entries, data.get("turn_id"), sid, sdir) if is_codex(entries) else nudge(entries, sid, sdir)
        msgs += insights(entries, msgs)
        msgs += account_alerts(entries)
        msgs += discovery_alerts(entries)
        msgs += notice(entries)
        try:
            import transcript_parser
            reply = transcript_parser.last_message(data)
            if reply and ("考慮" in reply or "considered" in reply.lower()):
                import inbox
                inbox.capture_considered_from_hook(
                    data, reply, provider="codex" if is_codex(entries) else "claude", state_dir=sdir
                )
        except Exception:  # noqa: BLE001, S110  捕捉收件匣失敗不得阻斷 Stop hook
            pass
    except Exception:  # noqa: BLE001
        return 0
    output_started = False

    def deliver(reason: str) -> None:
        nonlocal output_started
        # Stop 的 reason 會傳回模型；systemMessage 同時保留給使用者。
        output = {"decision": "block", "reason": reason,
                  "systemMessage": "OmniKit：" + " ".join([*msgs, reason])}
        output_started = True
        print(json.dumps(output), flush=True)

    try:
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import extension_probes
        anti_rot = extension_probes.try_import_optional("anti_rot")
        if anti_rot is not None:
            codex = is_codex(entries)
            if codex:
                origin = (entries[0].get("payload") or {}) if entries else {}
                source = origin.get("source")
                child = "exec" in str(origin.get("originator", "")).lower() or (
                    isinstance(source, dict) and "subagent" in source
                )
            else:
                child = is_claude_subagent(entries, [i for i, e in enumerate(entries) if is_prompt(e)])
            if not child and anti_rot.check_waterline_transition(
                {**data, "session_id": sid}, agent="codex" if codex else "claude",
                state_dir=sdir, deliver=deliver,
            ):
                return 0
    except Exception:  # noqa: BLE001  在輸出前失敗時仍保留一般提示
        if output_started:
            return 0
    if msgs:
        print(json.dumps({"systemMessage": "OmniKit：" + " ".join(msgs)}))
    return 0


def selftest() -> int:
    saved_sz = os.environ.pop("OMNIKIT_SMART_ZONE_TOKENS", None)
    try:
        return _selftest_body()
    finally:
        if saved_sz is not None:
            os.environ["OMNIKIT_SMART_ZONE_TOKENS"] = saved_sz
        else:
            os.environ.pop("OMNIKIT_SMART_ZONE_TOKENS", None)


def _selftest_body() -> int:
    def prompt(text="hi", origin="human", entrypoint=None):
        d = {"type": "user", "message": {"content": text}, "turnOrigin": origin}
        if entrypoint is not None:
            d["entrypoint"] = entrypoint
        return d

    def reply(tokens, *blocks, sidechain=False):
        d = {"type": "assistant", "message": {"usage": {"input_tokens": 2, "cache_read_input_tokens": tokens - 2},
                                              "content": list(blocks)}}
        if sidechain:
            d["isSidechain"] = True
        return d

    def shell(cmd, ok=True, name="Bash"):
        return [reply(1, {"type": "tool_use", "id": cmd, "name": name, "input": {"command": cmd}}),
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cmd, "is_error": not ok}]}}]

    def squeeze(trigger="auto"):
        """自動壓縮：邊界紀錄後面跟著一則摘要，摘要不是使用者送的。"""
        return [{"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": trigger}},
                {"type": "user", "isCompactSummary": True, "turnOrigin": "human", "message": {"content": "摘要"}}]

    assert nudge([]) == []
    assert nudge([prompt(), reply(90_000), prompt(), reply(179_999)]) == []  # 未達笨區門檻
    sz = nudge([prompt(), reply(90_000), prompt(), reply(180_000)])
    assert len(sz) == 1 and "180k tokens" in sz[0]  # 本回合首次跨過 180k 提醒一次
    assert nudge([prompt(), reply(180_000), prompt(), reply(900_000)]) == []  # 之後不再重複打擾
    assert nudge([prompt(origin="sdk"), reply(90_000), prompt(), reply(250_000)]) == []  # 一般 sdk 子對話不提醒
    assert nudge([prompt(origin="sdk", entrypoint="t3-code"), reply(250_000)]) == []  # T3 單輪派發子任務不提醒
    t3_main = nudge([prompt(origin="sdk", entrypoint="t3-code"), reply(90_000),
                     prompt(origin="sdk", entrypoint="t3-code"), reply(200_000)])
    assert len(t3_main) == 1 and "200k tokens" in t3_main[0]  # T3 多輪互動主線跨 180k 提醒
    assert nudge([prompt(), reply(90_000), reply(220_000, sidechain=True)]) == []  # B1 sidechain 不計入主線水位
    # B2/B3：有 state_dir 時，跨線回合中斷後下一回合會補提醒，且同回合重觸發絕不重複
    with tempfile.TemporaryDirectory() as sd:
        sdp = Path(sd)
        hist = [prompt(), reply(190_000), prompt(), reply(210_000)]
        assert len(nudge(hist, "sess-1", sdp)) == 1  # 補提醒
        assert nudge(hist, "sess-1", sdp) == []  # 同回合再觸發不重複
        assert nudge([*hist, prompt(), reply(250_000)], "sess-1", sdp) == []  # 後續回合不重複
        # N3：狀態檔截斷或含非字串時不崩潰且可自癒
        sf = sdp / "harness" / "smart-zone-nudged.json"
        sf.write_text('["bad"', encoding="utf-8")
        assert len(nudge(hist, "sess-2", sdp)) == 1
        assert nudge(hist, "sess-2", sdp) == []  # 截斷後已自癒重建
        sf.write_text('[{"x": 1}, "sess-2"]', encoding="utf-8")
        assert nudge(hist, "sess-2", sdp) == []  # 含非字串元素不拋 TypeError
    assert nudge([prompt(), *squeeze(), prompt(), reply(250_000)]) == []  # 已壓縮過不疊加笨區提醒
    os.environ["OMNIKIT_SMART_ZONE_TOKENS"] = "0"
    try:
        assert nudge([prompt(), reply(90_000), prompt(), reply(900_000)]) == []  # 環境變數設 0 停用
    finally:
        os.environ.pop("OMNIKIT_SMART_ZONE_TOKENS", None)
    first = nudge([prompt(), reply(1), prompt(), *squeeze(), reply(1)])
    assert len(first) == 1 and "壓縮 1 次" in first[0]  # 第一次自動壓縮
    assert nudge([prompt(), *squeeze(), prompt(), reply(1)]) == []  # 上一回合壓縮的不算
    assert nudge([prompt(), *squeeze(), prompt(), *squeeze(), reply(1)]) == []  # 第 2 次不提醒
    assert len(nudge([prompt(), *squeeze(), *squeeze(), prompt(), *squeeze(), reply(1)])) == 1  # 第 3 次
    assert nudge([prompt(), prompt("/compact"), *squeeze("manual"), reply(1)]) == []  # 手動壓縮
    assert len(nudge([prompt(), *shell("git push origin main 2>&1 | Out-String"), reply(5)])) == 1
    assert len(nudge([prompt(), *shell("cd x && git -C repo push", name="PowerShell")])) == 1
    assert nudge([prompt(), *shell("git push origin main", ok=False)]) == []  # 推送失敗
    assert nudge([prompt(), *shell("git push --dry-run")]) == []
    assert nudge([prompt(), *shell("git commit -m '記得 git push'")]) == []
    assert nudge([*shell("git push"), prompt()]) == []  # 上一回合推送的不算
    assert nudge([prompt(), *shell("git push"), prompt(), *shell("git push origin main")]) == []  # 只提醒第一次
    assert len(nudge([prompt(), *shell("git push", ok=False), prompt(), *shell("git push")])) == 1
    assert len(nudge([{"type": "user", "message": {"content": "hi"}}, *shell("git push")])) == 1  # 舊紀錄沒有 turnOrigin
    # 子對話：第一則訊息由別的對話送出，之後使用者自己接著講也一樣不提醒
    assert nudge([prompt(origin="sdk"), *shell("git push"), *squeeze()]) == []
    assert nudge([prompt(origin="sdk"), reply(1), prompt(), *shell("git push"), *squeeze()]) == []

    # Codex rollout
    def ev(**payload):
        return {"type": "event_msg", "payload": payload}

    def turn(tid, *rest):
        return [ev(type="task_started", turn_id=tid), ev(type="item_completed", item={"type": "UserMessage"}), *rest]

    def tokens(n):
        return ev(type="token_count", info={"last_token_usage": {"input_tokens": n}})

    def compact(n):
        return {"type": "compacted", "payload": {"window_number": n}}

    def run(cmd, code=0):
        argv = cmd if isinstance(cmd, list) else ["C:\\Program Files\\PowerShell\\7\\pwsh.exe", "-Command", cmd]
        return ev(type="item_completed", item={"type": "CommandExecution", "command": argv, "exit_code": code})

    meta = {"type": "session_meta", "payload": {}}
    assert codex_nudge([meta]) == []
    assert codex_nudge([meta, *turn("a", tokens(90_000)), *turn("b", tokens(179_000))]) == []  # 未達門檻
    csz = codex_nudge([meta, *turn("a", tokens(90_000)), *turn("b", tokens(210_000))])
    assert len(csz) == 1 and "210k tokens" in csz[0]  # Codex 首次跨過 180k 提醒一次
    assert codex_nudge([meta, *turn("a", tokens(90_000)), *turn("b", tokens(210_000))], turn_id="a") == []  # B4 turn a 不吃 turn b
    assert codex_nudge([meta, *turn("a", tokens(200_000)), *turn("b", tokens(900_000))]) == []  # 不重複提醒
    first = codex_nudge([meta, *turn("a", tokens(90_000)), *turn("b", tokens(95_000), compact(1), tokens(20_000))])
    assert len(first) == 1 and "壓縮 1 次" in first[0]  # 第一次壓縮
    assert codex_nudge([meta, *turn("a", compact(1)), *turn("b", compact(2))]) == []  # 第 2 次不提醒
    assert len(codex_nudge([meta, *turn("a", compact(2)), *turn("b", compact(3))])) == 1  # 第 3 次
    assert len(codex_nudge([meta, *turn("a", compact(1)), *turn("b", compact(2), compact(3), compact(4))])) == 1
    assert len(codex_nudge([meta, *turn("b", compact(9))])) == 1  # 分頁後的 rollout：之前算 8 次
    assert codex_nudge([meta, *turn("b", compact(8))]) == []
    assert codex_nudge([meta, *turn("a"), ev(type="task_started", turn_id="b"), compact(1)]) == []  # 手動壓縮
    assert codex_nudge([meta, *turn("a", run("git push origin main"))]) == [PUSHED]
    assert codex_nudge([meta, *turn("a", run(["git", "-C", "repo", "push"]))]) == [PUSHED]
    assert codex_nudge([meta, *turn("a", run("git push origin main", code=1))]) == []  # 推送失敗
    assert codex_nudge([meta, *turn("a", run("git commit -m '記得 git push'"))]) == []
    assert codex_nudge([meta, *turn("a", run("git push")), *turn("b")]) == []  # 上一回合推送的不算
    assert codex_nudge([meta, *turn("a", run("git push")), *turn("b")], turn_id="a") == [PUSHED]
    assert codex_nudge([meta, *turn("a", run("git push")), *turn("b", run("git push"))]) == []  # 只提醒第一次
    legacy = [meta, ev(type="task_started", turn_id="a"), ev(type="user_message", message="hi"), tokens(120_000),
              ev(type="exec_command_end", command=["pwsh.exe", "-Command", "git push"], exit_code=0)]
    assert codex_nudge(legacy) == [PUSHED]  # 舊版事件寫法

    # read_jsonl 分辨格式；Codex 只留下用得到的行，最後一行寫到一半也不會壞
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "rollout.jsonl"
        lines = [meta, {"type": "response_item", "payload": {"type": "message"}}, *turn("a", compact(1))]
        path.write_text("\n".join(json.dumps(e) for e in lines) + '\n{"type":', encoding="utf-8")
        entries = read_jsonl(str(path))
        assert is_codex(entries) and len(entries) == 4 and len(codex_nudge(entries, "a")) == 1
        path.write_text(json.dumps(prompt()) + "\n", encoding="utf-8")
        assert not is_codex(read_jsonl(str(path)))
    # /insights 提醒：只在 Claude Code 這一回合有「已推送」時問
    assert insights([prompt()], [PUSHED], lambda: "跑 insights") == ["跑 insights"]
    assert insights([prompt()], [], lambda: "跑 insights") == []  # 沒有推送
    assert insights([meta, *turn("a")], [PUSHED], lambda: "跑 insights") == []  # Codex 沒有 /insights
    assert insights([prompt()], [PUSHED], lambda: None) == []
    assert insights([prompt()], [PUSHED], lambda: 1 / 0) == []  # 壞了不干擾
    # 用法提示：只在主線 session 的第一回合問 tips.py
    asked = []

    def fake_due(agent):
        asked.append(agent)
        return "通知"

    assert notice([prompt(), reply(1)], fake_due) == ["通知"] and asked == ["claude"]
    assert notice([prompt(), reply(1), prompt(), reply(1)], fake_due) == []  # 第二回合
    assert notice([prompt(origin="sdk"), reply(1)], fake_due) == []  # 子對話
    assert notice([prompt(), *squeeze(), reply(1)], fake_due) == ["通知"]  # 壓縮摘要不算使用者訊息
    assert notice([meta, *turn("a")], fake_due) == ["通知"] and asked[-1] == "codex"
    assert notice([meta, *turn("a"), *turn("b")], fake_due) == []
    assert notice([{"type": "session_meta", "payload": {"originator": "codex_exec"}}, *turn("a")], fake_due) == []
    assert notice([prompt()], lambda agent: None) == []
    assert notice([prompt()], lambda agent: 1 / 0) == []  # notify 壞了不干擾
    assert account_alerts([prompt(), reply(1)], lambda: "帳號警示：ag 需驗證") == ["帳號警示：ag 需驗證"]
    assert account_alerts([prompt(), reply(1), prompt(), reply(1)], lambda: "帳號警示") == []  # 第二回合不提
    assert account_alerts([prompt(origin="sdk"), reply(1)], lambda: "帳號警示") == []  # 子對話不提
    assert account_alerts([prompt()], lambda: 1 / 0) == []  # 壞了不干擾
    print("session_nudge selftest OK")
    return 0


if __name__ == "__main__":
    sys.exit(selftest() if "--selftest" in sys.argv else main())
