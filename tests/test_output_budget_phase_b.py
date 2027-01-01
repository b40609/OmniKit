"""Output Budget Phase B 確定性 Stop 守衛（output_budget.py）與三家隔離整合測試。

全部使用 engine/scripts/homes.py::isolated_environ 與 tmp_path，絕不碰觸真家目錄。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import claude_allow
import codex_hooks
import doctor
import harness_hooks
import homes
import hook_python
import output_budget


def _iso(tmp_path: Path, name: str = "home", **extra: str) -> tuple[Path, Path, dict[str, str]]:
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    env = homes.isolated_environ(home)
    state = home / ".omnikit"
    env["OMNIKIT_STATE_DIR"] = str(state)
    env["OMNIKIT_TRIPWIRE_LOG"] = "off"
    env.pop("OMNIKIT_OUTPUT_BUDGET", None)
    env.pop("OMNIKIT_OUTPUT_BUDGET_MAX_LINES", None)
    env.pop("OMNIKIT_OUTPUT_BUDGET_MAX_CHARS", None)
    env.pop("OMNIKIT_OUTPUT_BUDGET_LOG_ALL", None)
    env.pop("OMNIKIT_HARNESS", None)
    env.pop("OMNIKIT_DONE_CHECK", None)
    env.update(extra)
    return home, state, env


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def test_strip_fenced_code_blocks_and_prose_metrics() -> None:
    code_body = "\n".join(f"x_{i} = {i}" for i in range(40))
    table_in_code = "| a | b | c | d | e |\n| --- | --- | --- | --- | --- |\n| 1 | 2 | 3 | 4 | 5 |\n"
    reply = (
        "摘要第一行。\n"
        f"```python\n{code_body}\n{table_in_code}```\n"
        "~~~~markdown\n"
        "```inner```\n"
        "`https://inside-fence.example.com`\n"
        "~~~~\n"
        "含反引號 `inline` 與 U+2028\u2028同一行。\n"
        "```not-a-fence`with-backtick\n"
        "結尾一行。\n"
    )
    prose, blocks = output_budget.strip_fenced_code_blocks(reply)
    assert blocks == 2
    assert "x_20" not in prose
    assert "inside-fence.example.com" not in prose
    assert "not-a-fence`with-backtick" in prose

    m = output_budget.analyze_reply(reply)
    assert m["prose_lines"] == 4
    assert m["fenced_blocks"] == 2
    assert m["violations"] == []

    # 未閉合圍欄延伸至文末，不計入純散文
    unclosed = "開頭\n```text\n" + "\n".join(f"line {i}" for i in range(30))
    m_unclosed = output_budget.analyze_reply(unclosed)
    assert m_unclosed["prose_lines"] == 1
    assert m_unclosed["violations"] == []

    # 少行但字數超標觸發 prose-chars
    dense = "字" * (output_budget.DEFAULT_MAX_PROSE_CHARS + 50)
    m_dense = output_budget.analyze_reply(dense)
    assert m_dense["prose_lines"] == 1
    assert "prose-chars" in m_dense["violations"]


def test_wide_table_and_backticked_links_and_done_check_compat(tmp_path: Path) -> None:
    ok_tbl = "| a | b | c | d |\n| --- | :---: | ---: | --- |\n| 1 | 2 | 3 | 4 |\n"
    assert output_budget.analyze_reply(ok_tbl)["violations"] == []

    wide_tbl = "| a | b | c | d | e |\n| --- | --- | --- | --- | --- |\n| 1 | 2 | 3 | 4 | 5 |\n"
    m_wide = output_budget.analyze_reply(wide_tbl)
    assert m_wide["max_table_cols"] == 5
    assert "wide-table" in m_wide["violations"]

    # 舊版分析參數保留供回放，實際 Stop 一律遵守三行格式。
    receipt_tbl = (
        "| 驗證層級 | 範圍 | 指令 | 結果 | 證據位置 |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| 單測 | 核心 | pytest | pass | tests/a.py |\n"
        "沒驗的範圍：無\n"
    )
    assert "wide-table" not in output_budget.analyze_reply(receipt_tbl, done_check_block=True)["violations"]
    assert "wide-table" in output_budget.analyze_reply(receipt_tbl, done_check_block=False)["violations"]
    _, _, env = _iso(tmp_path, OMNIKIT_OUTPUT_BUDGET="log")
    for mode in ("block", "log"):
        result = output_budget.evaluate_stop(
            {"hook_event_name": "Stop"}, reply_text=receipt_tbl,
            env={**env, "OMNIKIT_DONE_CHECK": mode},
        )
        assert "wide-table" in result["metrics"]["violations"]
    assert "wide-table" in output_budget.analyze_reply(receipt_tbl + "\n已完成 report.md.done", done_check_block=True)["violations"]

    # 裸 URL / Markdown 連結包反引號觸發；一般指令與識別字不誤報
    links_txt = (
        "連結 `https://example.com/a`、`file:///C:/tmp/a.md`、`t3-thread://v2/x/y`、`[說明](https://example.com)`。\n"
        "指令 `curl https://example.com`、`git status`、`engine/scripts/output_budget.py` 應放行。\n"
    )
    m_links = output_budget.analyze_reply(links_txt)
    assert m_links["backticked_links"] == 4
    assert "backticked-link" in m_links["violations"]

    clean_cmd = "請執行 `curl https://example.com/health` 或 `pytest -q`。\n"
    assert output_budget.analyze_reply(clean_cmd)["backticked_links"] == 0


def test_exemptions_user_detail_negation_and_report_in_file() -> None:
    long_reply = "\n".join(f"第 {i} 點重點說明" for i in range(25))

    for prompt in (
        "請詳細展開說明原因",
        "幫我逐條列出所有差異",
        "寫一份報告整理這週進度",
        "不用精簡，全部講清楚",
        "Please explain step-by-step in detail",
        "Give me a walkthrough tutorial",
        "Do not summarize, write a report",
    ):
        res = output_budget.analyze_reply(long_reply, user_text=prompt)
        assert res["exempt_reason"] == "user-requested-detail", prompt

    for prompt in (
        "不要詳細，3 行內回答",
        "別展開，給結論就好",
        "Keep it short, not detailed",
        "修完這個 bug 就好",
    ):
        res = output_budget.analyze_reply(long_reply, user_text=prompt)
        assert res["exempt_reason"] is None, prompt

    # report-in-file：外移連結清單（非連結行在預算內、總字數在預算內）
    file_links = "完整報告已寫入以下檔案：\n" + "\n".join(
        f"- [part-{i}.md](file:///C:/tmp/part-{i}.md)" for i in range(18)
    )
    assert output_budget.analyze_reply(file_links)["exempt_reason"] == "report-in-file"

    # 若雖附檔案連結但仍傾倒大量純散文行，不豁免
    file_plus_bloat = "詳見 [report.md](file:///C:/tmp/report.md)\n" + long_reply
    assert output_budget.analyze_reply(file_plus_bloat)["exempt_reason"] is None


def test_kit_yaml_and_env_mode_resolution(tmp_path: Path) -> None:
    _, state, env = _iso(tmp_path, "cfg")
    # 預設為 log
    cfg = output_budget.config_of(env)
    assert cfg["mode"] == "log"
    assert cfg["max_lines"] == output_budget.DEFAULT_MAX_PROSE_LINES
    assert cfg["max_chars"] == output_budget.DEFAULT_MAX_PROSE_CHARS

    # kit.yaml 精準讀 active_profile，不被其他 profile 干擾
    kit_file = state / "kit.yaml"
    kit_file.parent.mkdir(parents=True, exist_ok=True)
    kit_file.write_text(
        "schema: 1\n"
        "active_profile: example_b\n"
        "profiles:\n"
        "  default:\n"
        "    output_budget:\n"
        "      mode: off\n"
        "  example_b:\n"
        "    done_check: block\n"
        "    output_budget:\n"
        "      mode: enforce  # 啟用攔截\n"
        "      max_lines: 10\n"
        "      max_chars: 600\n",
        encoding="utf-8",
    )
    cfg_b = output_budget.config_of(env)
    assert cfg_b["mode"] == "enforce"
    assert cfg_b["max_lines"] == 10
    assert cfg_b["max_chars"] == 600
    assert cfg_b["kit_done_check"] == "block"

    # 純量 off 與環境變數覆寫
    kit_file.write_text(
        "active_profile: default\nprofiles:\n  default:\n    output_budget: off\n",
        encoding="utf-8",
    )
    assert output_budget.config_of(env)["mode"] == "off"
    assert output_budget.config_of({**env, "OMNIKIT_OUTPUT_BUDGET": "enforce"})["mode"] == "enforce"
    assert output_budget.config_of({**env, "OMNIKIT_OUTPUT_BUDGET": "enforce", "OMNIKIT_HARNESS": "off"})["mode"] == "off"

    # flow mapping
    kit_file.write_text(
        "active_profile: default\nprofiles:\n  default:\n    output_budget: {mode: block, max_lines: 8}\n",
        encoding="utf-8",
    )
    cfg_flow = output_budget.config_of(env)
    assert cfg_flow["mode"] == "enforce"
    assert cfg_flow["max_lines"] == 8


def test_three_provider_stop_payloads_log_and_enforce(tmp_path: Path) -> None:
    home, state, env = _iso(tmp_path, "providers")
    sentinel = "SECRET_REPLY_PHRASE_NEVER_PERSIST_99182"
    long_body = sentinel + "\n" + "\n".join(f"散文第 {i} 行" for i in range(22))
    log_f = state / "harness" / "output-budget.jsonl"

    # 1. Claude Code（經 harness_hooks.handle）：預設 log 不擋，落盤無原文
    cl_tr = home / "claude.jsonl"
    _write_jsonl(cl_tr, [
        {"type": "user", "message": {"role": "user", "content": "修完這個問題"}},
    ])
    cl_payload = {
        "hook_event_name": "Stop",
        "session_id": "cl-sess-1",
        "transcript_path": str(cl_tr),
        "last_assistant_message": long_body,
        "stop_hook_active": False,
    }
    assert harness_hooks.handle(cl_payload, env=env) is None
    raw_log = log_f.read_text(encoding="utf-8")
    assert sentinel not in raw_log
    assert "cl-sess-1" not in raw_log
    first_row = json.loads(raw_log.strip().splitlines()[-1])
    assert first_row["provider"] == "claude"
    assert first_row["action"] == "logged"
    assert "prose-lines" in first_row["violations"]

    # Claude enforce：首次 block，stop_hook_active=True 放行
    env_enf = {**env, "OMNIKIT_OUTPUT_BUDGET": "enforce"}
    cl_blk = harness_hooks.handle(cl_payload, env=env_enf)
    assert isinstance(cl_blk, dict) and cl_blk.get("decision") == "block"
    assert harness_hooks.handle({**cl_payload, "stop_hook_active": True}, env=env_enf) is None

    # 2. Antigravity（經 harness_hooks.handle，camelCase + transcriptPath）
    agy_tr = home / "agy.jsonl"
    _write_jsonl(agy_tr, [
        {"type": "USER_INPUT", "source": "USER", "content": "幫我看一下狀態"},
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": long_body},
    ])
    agy_payload = {
        "hookEventName": "Stop",
        "conversationId": "agy-conv-1",
        "transcriptPath": str(agy_tr),
    }
    # log 模式回傳 {}
    assert harness_hooks.handle(agy_payload, env=env) == {}
    # enforce 模式無 continuationActive：首次 continue，第二次單次防重放行 {}
    agy_r1 = harness_hooks.handle(agy_payload, env=env_enf)
    agy_r2 = harness_hooks.handle(agy_payload, env=env_enf)
    assert isinstance(agy_r1, dict) and agy_r1.get("decision") == "continue"
    assert agy_r2 == {}
    # 若明確 continuationActive=True 立即放行 {}
    assert harness_hooks.handle({**agy_payload, "continuationActive": True}, env=env_enf) == {}

    # 3. Codex（經 output_budget.handle，含尚未寫入 task_complete 的 response_item fallback）
    cdx_tr = home / "codex.jsonl"
    _write_jsonl(cdx_tr, [
        {"type": "session_meta", "payload": {"id": "cdx-1"}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "查一下狀態"}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": long_body}]}},
    ])
    cdx_payload = {
        "hook_event_name": "Stop",
        "session_id": "cdx-sess-1",
        "transcript_path": str(cdx_tr),
    }
    assert output_budget.handle(cdx_payload, env=env) is None
    cdx_r1 = output_budget.handle(cdx_payload, env=env_enf)
    cdx_r2 = output_budget.handle(cdx_payload, env=env_enf)
    assert isinstance(cdx_r1, dict) and cdx_r1.get("decision") == "block"
    assert cdx_r2 is None

    # 無 session_id 且無 stop_hook_active 時保守降級為 logged，絕不死循環
    assert output_budget.handle({"hook_event_name": "Stop", "last_assistant_message": long_body}, env=env_enf) is None

    # 確認整份日誌完全不含任何回覆原文或 session_id 明文
    final_log = log_f.read_text(encoding="utf-8")
    assert sentinel not in final_log
    assert "cdx-sess-1" not in final_log
    assert "agy-conv-1" not in final_log
    # 確認使用者要求詳細時（Codex transcript）不阻擋且記為 exempt
    cdx_detail_tr = home / "codex_detail.jsonl"
    _write_jsonl(cdx_detail_tr, [
        {"type": "session_meta", "payload": {"id": "cdx-2"}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "請詳細說明"}]}},
        {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": long_body}},
    ])
    assert output_budget.handle({"hook_event_name": "Stop", "session_id": "cdx-sess-2", "transcript_path": str(cdx_detail_tr)}, env=env_enf) is None
    last_row = json.loads(log_f.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert last_row["action"] == "exempt"
    assert last_row["exempt_reason"] == "user-requested-detail"


def test_codex_wiring_and_cli_fail_open_and_stdlib(tmp_path: Path) -> None:
    assert claude_allow.OUTPUT_BUDGET in codex_hooks.SCRIPTS
    assert codex_hooks.EVENTS[claude_allow.OUTPUT_BUDGET] == "Stop"
    assert codex_hooks.EVENTS[claude_allow.HARNESS] == "PreToolUse"
    assert set(doctor.CODEX_SCRIPTS) == set(codex_hooks.SCRIPTS)
    assert claude_allow.OUTPUT_BUDGET not in claude_allow.SCRIPTS
    assert hook_python.stdlib_only(SCRIPTS / "output_budget.py")

    # CLI 收到損壞 JSON 時 fail-open（exit 0）且將錯誤記錄於隔離 state
    _, state, env = _iso(tmp_path, "cli")
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "output_budget.py")],
        input=b"{broken-json",
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0
    err_log = state / "harness" / "hook-errors.jsonl"
    assert err_log.is_file()
    assert "JSONDecodeError" in err_log.read_text(encoding="utf-8")


def test_r1_codex_current_turn_reply_and_no_stale_task_complete(tmp_path: Path) -> None:
    """R1 缺陷 1 回歸：前輪已有 task_complete、本輪僅有 response_item 時，必須量測本輪而非前輪。"""
    home, _, env = _iso(tmp_path, "r1_cdx")
    tr = home / "tr.jsonl"
    long_msg = "\n".join(f"x{i}" for i in range(20))
    _write_jsonl(tr, [
        {"type": "session_meta"},
        {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "ok"}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "next"}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": long_msg}},
    ])
    d = {"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tr)}
    assert output_budget.evaluate_stop(d, env=env)["metrics"]["prose_lines"] == 20

    # 反向：前輪 20 行、本輪 1 行，不得誤判為 20 行
    _write_jsonl(tr, [
        {"type": "session_meta"},
        {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": long_msg}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "next"}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "ok"}},
    ])
    assert output_budget.evaluate_stop(d, env=env)["metrics"]["prose_lines"] == 1

    # 新一輪尚未有 assistant 回覆時，不得沿用前輪回覆
    _write_jsonl(tr, [
        {"type": "session_meta"},
        {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": long_msg}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "next"}},
    ])
    assert output_budget.evaluate_stop(d, env=env)["should_block"] is False


def test_r1_once_guard_idempotent_concurrent_and_turn_counting(tmp_path: Path) -> None:
    """R1 缺陷 2 & 3 回歸：同回合 3 次必 [T, F, F]、並發必僅 1 次 True、Claude tool_result 不加回合、Antigravity USER_INPUT 正確加回合。"""
    from concurrent.futures import ThreadPoolExecutor

    home, _, env = _iso(tmp_path, "r1_guard", OMNIKIT_OUTPUT_BUDGET="enforce")
    long_msg = "\n".join(f"x{i}" for i in range(20))
    tr = home / "tr.jsonl"
    _write_jsonl(tr, [
        {"type": "session_meta"},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "check"}},
    ])
    d = {"hook_event_name": "Stop", "session_id": "example", "transcript_path": str(tr), "last_assistant_message": long_msg}
    assert [bool(output_budget.handle(d, env=env)) for _ in range(3)] == [True, False, False]

    # 並發 6 執行緒同時呼叫，同一回合只能有 1 次阻擋
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: bool(output_budget.handle({**d, "session_id": "race"}, env=env)), range(6)))
    assert results.count(True) == 1

    # 跨新回合（新增 user 訊息）再次允許阻擋一次
    _write_jsonl(tr, [
        {"type": "session_meta"},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "check"}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "check2"}},
    ])
    assert [bool(output_budget.handle(d, env=env)) for _ in range(2)] == [True, False]

    # Claude：同回合穿插多個 tool_result 不算新回合，只擋第一次
    cl_tr = home / "cl.jsonl"
    _write_jsonl(cl_tr, [{"type": "user", "message": {"content": "check"}}])
    cl_d = {"hook_event_name": "Stop", "session_id": "cl-r1", "transcript_path": str(cl_tr), "last_assistant_message": long_msg}
    cl_hits: list[bool] = []
    for _ in range(3):
        cl_hits.append(bool(harness_hooks.handle(cl_d, env=env)))
        with cl_tr.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}) + "\n")
    assert cl_hits == [True, False, False]

    # Antigravity：三個不同 USER_INPUT 回合皆各擋一次
    agy_tr = home / "agy.jsonl"
    agy_d = {"hookEventName": "Stop", "conversationId": "agy-r1", "transcriptPath": str(agy_tr)}
    agy_decisions: list[str | None] = []
    for i in range(3):
        with agy_tr.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "USER_INPUT", "source": "USER", "content": f"check {i}"}) + "\n")
            f.write(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": long_msg}) + "\n")
        res = harness_hooks.handle(agy_d, env=env)
        agy_decisions.append(res.get("decision") if isinstance(res, dict) else None)
    assert agy_decisions == ["continue", "continue", "continue"]


def test_r1_nested_flow_mapping_negation_and_markdown_edge_cases() -> None:
    """R1 缺陷 4、5、6 回歸：巢狀 flow mapping 不外洩、遠距否定不豁免、引用圍欄與跨行 code span 精準解析。"""
    # 4. 巢狀 flow mapping
    parsed = output_budget._parse_kit_output_budget(
        "profiles:\n  default:\n    output_budget: {mode: off, nested: {x: 1, mode: enforce, y: 1}}\n"
    )
    assert parsed.get("mode") == "off"

    # 5. 遠距否定句與子句邊界
    long_msg = "\n".join(f"x{i}" for i in range(20))
    for u in ("不要太詳細", "Please do not explain in detail", "no need for a detailed walkthrough", "avoid verbose output"):
        assert output_budget.analyze_reply(long_msg, user_text=u)["exempt_reason"] is None, u
    for u in ("不要用表格，但請逐條詳細說明", "不用精簡，請完整寫出"):
        assert output_budget.analyze_reply(long_msg, user_text=u)["exempt_reason"] == "user-requested-detail", u

    # 6. 引用區塊圍欄與跨行 code span
    quoted_fence = "> ~~~\n" + "> x\n" * 20 + "> ~~~"
    assert output_budget.analyze_reply(quoted_fence)["violations"] == []

    multiline_cmd = "``curl\n`https://example.com`\n-o out``"
    assert output_budget.analyze_reply(multiline_cmd)["violations"] == []

    multiline_bare_url = "`\nhttps://example.com\n`"
    assert "backticked-link" in output_budget.analyze_reply(multiline_bare_url)["violations"]


def test_r2_legacy_codex_user_message_explicit_flag_off_noop_and_yaml_apostrophe(tmp_path: Path) -> None:
    """R2 缺陷 1–4 回歸：舊版 Codex event_msg.user_message／task_started、stop_hook_active=False 不繞過單次防重、off 零寫檔、YAML 撇號不亂引號狀態。"""
    home, _, env = _iso(tmp_path, "r2", OMNIKIT_OUTPUT_BUDGET="enforce", OMNIKIT_HARNESS="on")
    tr = home / "example.jsonl"
    d = {"hook_event_name": "Stop", "session_id": "example", "transcript_path": str(tr)}

    def ev(kind: str, **kw: object) -> dict:
        return {"type": "event_msg", "payload": {"type": kind, **kw}}

    # 1. 舊版 Codex event_msg.user_message + task_started：不得沿用前輪回覆且 user_turns 正確為 2
    _write_jsonl(tr, [
        {"type": "session_meta"},
        ev("user_message", message="first"),
        ev("task_complete", last_agent_message="old\n" * 20),
        ev("task_started", turn_id="t2"),
        ev("user_message", message="next"),
    ])
    r = output_budget.evaluate_stop(d, env=env)
    assert r["should_block"] is False
    assert r["user_turns"] == 2
    assert r["metrics"] == {}

    # 混合 Codex（同回合同時有 response_item user 與 event_msg.user_message）：不重複計次
    _write_jsonl(tr, [
        {"type": "session_meta"},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "same"}},
        ev("user_message", message="same"),
    ])
    assert output_budget.evaluate_stop(d, env=env)["user_turns"] == 1

    # 2 & 3. 顯式 stop_hook_active=False 仍受同回合單次防重保護；off 模式絕不刪除既存防重檔
    _write_jsonl(tr, [{"type": "user", "message": {"content": "check"}}])
    long_msg = "x\n" * 20
    for fn in (output_budget.handle, harness_hooks.handle):
        q = {**d, "session_id": f"sid-{fn.__module__}", "stop_hook_active": False, "last_assistant_message": long_msg}
        assert [bool(fn(q, env=env)) for _ in range(3)] == [True, False, False]
        guard = output_budget._guard_file(q["session_id"], env)
        assert guard.exists()
        fn(q, env={**env, "OMNIKIT_OUTPUT_BUDGET": "off"})
        assert guard.exists()

    # 4. YAML flow mapping 中未加引號純量的英文撇號不得破壞巢狀深度
    s = "profiles:\n  default:\n    output_budget: {mode: off, a: don't, b: {c: won't, mode: enforce, d: 1}}\n"
    assert output_budget._parse_kit_output_budget(s).get("mode") == "off"
    s2 = "profiles:\n  default:\n    output_budget: {a: 'quoted, {mode: enforce}', mode: off} # don't break\n"
    assert output_budget._parse_kit_output_budget(s2).get("mode") == "off"


def test_r3_transient_transcript_read_error_and_yaml_space_apostrophe(tmp_path: Path, monkeypatch) -> None:
    """R3 末輪回歸：transcript 暫時讀取失敗（PermissionError）不得重置回合為 0；YAML 空白後撇號（class of '24）不亂引號狀態。"""
    home, state, env = _iso(tmp_path, "r3", OMNIKIT_OUTPUT_BUDGET="enforce", OMNIKIT_HARNESS="on")
    p = home / "tr.jsonl"
    _write_jsonl(p, [{"type": "user", "message": {"content": "check"}}])
    long_msg = "x\n" * 20

    for fn in (output_budget.handle, harness_hooks.handle):
        d = {
            "hook_event_name": "Stop",
            "session_id": f"r3-{fn.__module__}",
            "transcript_path": str(p),
            "stop_hook_active": False,
            "last_assistant_message": long_msg,
        }
        a = bool(fn(d, env=env))
        monkeypatch.setattr(output_budget.transcript_parser, "read_jsonl", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("locked")))
        b = bool(fn(d, env=env))
        monkeypatch.undo()
        c = bool(fn(d, env=env))
        assert [a, b, c] == [True, False, False], fn.__module__

    # 即使 transcript 被暫時截斷成 0 回合再恢復為 1 回合，也不重複攔截（1 -> 0 -> 1）
    assert output_budget.consume_once_guard("r3-mono", env=env, turns=1) is True
    assert output_budget.consume_once_guard("r3-mono", env=env, turns=0) is False
    assert output_budget.consume_once_guard("r3-mono", env=env, turns=1) is False
    assert output_budget.consume_once_guard("r3-mono", env=env, turns=2) is True

    # YAML 空白後撇號（plain scalar `class of '24` 與 `class of '25`）
    kit_file = state / "kit.yaml"
    kit_file.parent.mkdir(parents=True, exist_ok=True)
    kit_file.write_text(
        "profiles:\n  default:\n    output_budget: {mode: off, a: class of '24, b: {c: class of '25, mode: enforce, d: 1}}\n",
        encoding="utf-8",
    )
    env_yaml = {k: v for k, v in env.items() if k != "OMNIKIT_OUTPUT_BUDGET"}
    assert output_budget.config_of(env_yaml)["mode"] == "off"
    assert bool(output_budget.handle({"hook_event_name": "Stop", "session_id": "yaml", "stop_hook_active": False, "last_assistant_message": long_msg}, env=env_yaml)) is False
