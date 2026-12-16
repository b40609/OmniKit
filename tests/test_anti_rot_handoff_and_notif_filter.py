"""軌 1 回歸測試：Delegated task node 通知過濾、safety_decisions 壓縮／換手回灌、Antigravity 主動交接水位閉環。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import anti_rot
import harness_hooks
import homes
import mem_gate


def _setup_iso_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path, dict[str, str]]:
    home = tmp_path / "home"
    state = tmp_path / "state"
    proj = tmp_path / "repos" / "DemoProj"
    (home / ".t3" / "scratch").mkdir(parents=True)
    (proj / ".git").mkdir(parents=True)
    (state / "cockpit").mkdir(parents=True)
    (state / "cockpit" / "config.json").write_text(
        json.dumps({"projects": [{"id": "DemoProj", "path": str(proj), "domain": "personal"}]}),
        encoding="utf-8",
    )
    fake_tmp = tmp_path / "fake_sys_tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(
        mem_gate,
        "_temp_roots",
        lambda _e: [mem_gate._norm_raw(fake_tmp), mem_gate._norm_real(fake_tmp)],
    )
    env = homes.isolated_environ(home)
    env["OMNIKIT_STATE_DIR"] = str(state)
    return home, state, proj, env


def test_clean_user_prompt_filters_delegated_task_notifications_without_false_positive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """系統派工完成通知（單則與多則連續）必濾除不佔用 V1..V4；使用者正常討論相同詞彙則完整保留。"""
    home, state, proj, env = _setup_iso_env(tmp_path, monkeypatch)

    single_notif = (
        "<USER_REQUEST>\n"
        "Delegated task node:delegated-task:cmd%3Apr107 (PR #107 審查) in child thread "
        "thread:delegated-task:cmd%3Apr107 [completed]:\n"
        "**VERDICT: PASS**\n"
        "- 123 passed\n"
        "</USER_REQUEST>"
    )
    assert anti_rot.clean_user_prompt(single_notif) == ""

    multi_notif = (
        "Delegated task node:delegated-task:a (子任務 A) in child thread abc-123 [completed]:\n結果 A\n\n"
        "Delegated task node:delegated-task:b (子任務 B) in child thread def-456 [failed]:\n錯誤 B\n"
    )
    assert anti_rot.clean_user_prompt(multi_notif) == ""

    normal_question = (
        "<USER_REQUEST>\n"
        "<t3_code_instructions>\n## T3 Code\n" + ("x" * 7000) + "\n</t3_code_instructions>\n"
        "<user_request>\n請把 Delegated task node: 通知從 anti_rot 濾掉，不要擠掉原話。\n</user_request>\n"
        "</USER_REQUEST>"
    )
    cleaned = anti_rot.clean_user_prompt(normal_question)
    assert "Delegated task node:" in cleaned and "T3 Code" not in cleaned

    # 實測對話紀錄：真實原話 + 連續 4 筆系統派工通知 + CHECKPOINT truncated -> V1..V4 只留真實原話
    tf = tmp_path / "agy-notif.jsonl"
    entries = [
        {"type": "USER_INPUT", "created_at": "2026-12-16T01:00:00Z", "content": normal_question},
        {"type": "USER_INPUT", "created_at": "2026-12-16T01:05:00Z", "content": single_notif},
        {"type": "USER_INPUT", "created_at": "2026-12-16T01:06:00Z", "content": multi_notif},
        {"type": "CHECKPOINT", "source": "SYSTEM", "content": "# Resuming from a compaction\n(truncated)"},
    ]
    tf.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")
    payload = {
        "hookEventName": "PreToolUse",
        "conversationId": "agy-notif-1",
        "workspacePaths": [str(proj)],
        "transcriptPath": str(tf),
        "toolCall": {"name": "read_file", "args": {"Path": str(proj / "a.py")}},
    }
    recovery = anti_rot.probe_pretool_recovery(payload, env=env, state_dir=state, home=home)
    assert recovery is not None
    doc = anti_rot.load_anchors("agy-notif-1", env=env, state_dir=state, home=home)
    assert len(doc["user_prompts"]) == 1
    assert len(doc["verbatim_prompts"]) == 1
    assert "VERDICT: PASS" not in recovery and "結果 A" not in recovery
    assert "不要擠掉原話" in recovery


def test_safety_decisions_extracted_redacted_and_injected_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """安全紅線與定案短句自動存入 safety_decisions（排除純問句、遮罩金鑰），於壓縮／換手時在 <= 1,200 B 內回灌。"""
    home, state, proj, env = _setup_iso_env(tmp_path, monkeypatch)
    fake_tok = "sk-proj-" + ("a9" * 12)
    tf = tmp_path / "safety-dec.jsonl"
    entries = [
        {
            "type": "USER_INPUT",
            "created_at": "2026-12-16T02:00:00Z",
            "content": (
                f"定案保留本機暫停設定，嚴禁自動同步與改寫主工作區；"
                f"另外 token={fake_tok} 不可印出。"
                "請問要不要順便重跑全部基準？"
            ),
        },
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "已確認。"},
    ]
    tf.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")

    # 第 1 次（provider A）建立錨點
    p1 = {
        "hookEventName": "PreToolUse",
        "conversationId": "sess-sd-1",
        "workspacePaths": [str(proj)],
        "transcriptPath": str(tf),
        "providerInstanceId": "ag_a",
        "model": "gemini-4-neon",
        "toolCall": {"name": "read_file", "args": {"Path": str(proj / "README.md")}},
    }
    assert anti_rot.probe_pretool_recovery(p1, env=env, state_dir=state, home=home) is None
    doc = anti_rot.load_anchors("sess-sd-1", env=env, state_dir=state, home=home)
    sds = doc["safety_decisions"]
    assert len(sds) == 2
    assert any("嚴禁自動同步" in x for x in sds)
    assert all("a9a9a9" not in x for x in sds)
    assert all("要不要順便重跑" not in x for x in sds)

    # 第 2 次（換手至 provider B）視同壓縮觸發回灌，含 4b.[安全與定案錨點] 且嚴守 <= 1,200 B
    p2 = {**p1, "providerInstanceId": "ag_b"}
    rec = anti_rot.probe_pretool_recovery(p2, env=env, state_dir=state, home=home)
    assert rec is not None
    assert len(rec.encode("utf-8")) <= anti_rot.MAX_INJECT_BYTES
    assert "4b.[安全與定案錨點]" in rec and "嚴禁自動同步" in rec and "a9a9a9" not in rec


def test_agy_waterline_yellow_stop_and_red_pretool_once_with_blind_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Antigravity 首次跨黃燈於 Stop 主動提醒起草交接一次（不重覆）；跨紅燈於 PreToolUse 一次性注入警告；盲審目錄永遠靜音。"""
    home, _state, proj, env = _setup_iso_env(tmp_path, monkeypatch)

    # 建一份 305 步（無壓縮）的 Antigravity transcript 觸發黃燈
    tf = tmp_path / "agy-wl.jsonl"
    lines = [json.dumps({"type": "USER_INPUT", "content": "開始任務"}, ensure_ascii=False)]
    for i in range(304):
        lines.append(
            json.dumps(
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": f"step {i}"},
                ensure_ascii=False,
            )
        )
    tf.write_text("\n".join(lines) + "\n", encoding="utf-8")

    pre_payload = {
        "hookEventName": "PreToolUse",
        "conversationId": "agy-wl-1",
        "workspacePaths": [str(proj)],
        "transcriptPath": str(tf),
        "toolCall": {"name": "read_file", "args": {"Path": str(proj / "a.py")}},
    }
    # 黃燈階段 PreToolUse 不打擾工具執行
    out_pre_yellow = harness_hooks.handle(pre_payload, env=env)
    assert out_pre_yellow == {"decision": "allow"}

    # 黃燈階段 Stop 首次升級：回傳 continue 提醒模型主動更新 NOW.md 與起草交接檔
    stop_payload = {
        "hookEventName": "Stop",
        "conversationId": "agy-wl-1",
        "workspacePaths": [str(proj)],
        "transcriptPath": str(tf),
        "continuationActive": False,
    }
    out_stop_1 = harness_hooks.handle(stop_payload, env=env)
    assert out_stop_1 is not None and out_stop_1.get("decision") == "continue"
    assert "黃燈預警區" in out_stop_1["reason"] and "NOW.md" in out_stop_1["reason"]

    # 同一黃燈水位第二次 Stop（即使 continuationActive=False）不重複提醒
    out_stop_2 = harness_hooks.handle(stop_payload, env=env)
    assert out_stop_2 == {}

    # 追加 200 步跨過 500 步紅燈門檻 -> PreToolUse 立即以 allow + reason 告知紅燈（不阻擋工具），之後不再重複
    with tf.open("a", encoding="utf-8") as fh:
        for i in range(200):
            fh.write(
                json.dumps(
                    {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": f"red step {i}"},
                    ensure_ascii=False,
                )
                + "\n"
            )
    out_pre_red = harness_hooks.handle(pre_payload, env=env)
    assert out_pre_red is not None and out_pre_red.get("decision") == "allow"
    assert "紅燈高失真區" in out_pre_red.get("reason", "")
    # 紅燈已透過 PreToolUse 告知，後續 PreToolUse 與 Stop 不重複吵
    assert harness_hooks.handle(pre_payload, env=env) == {"decision": "allow"}
    assert harness_hooks.handle(stop_payload, env=env) == {}

    # 盲審 scratch 目錄：即便 505 步紅燈也嚴格靜音放行
    blind_dir = home / ".t3" / "scratch" / "blind-eval"
    blind_dir.mkdir(parents=True)
    blind_stop = {
        "hookEventName": "Stop",
        "conversationId": "agy-wl-blind",
        "workspacePaths": [str(blind_dir)],
        "transcriptPath": str(tf),
        "continuationActive": False,
    }
    assert harness_hooks.handle(blind_stop, env=env) == {}


def test_r1_review_regressions_token_mask_multiblock_stop_gate_and_linear_perf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #108 R1 4 項 P1 ＋ 2 項 P2 回歸：中文緊鄰 token 遮罩與讀回清洗、多區塊通知不吃後續原話、Stop 防重不吞紅燈、52k 截斷線性效能、壓縮併入 NOW.md 交接與無問號問句排除。"""
    import time

    home, state, proj, env = _setup_iso_env(tmp_path, monkeypatch)

    # P1-A：中文緊貼 token=合成值 必被遮罩，絕不落盤或於換手回傳；舊檔含非字串或未遮罩項讀回也清洗
    marker = "DUMMY" + ("X" * 18)
    doc_a = anti_rot.empty_anchors("r1-mask")
    anti_rot._record_user_prompt(doc_a, "前" * 400 + f"。禁止印出token={marker}", "", [])
    saved_f = anti_rot.save_anchors(doc_a, env=env, state_dir=state, home=home)
    assert saved_f is not None
    assert marker not in saved_f.read_text(encoding="utf-8")
    rendered_a = anti_rot.render_six_checks(anti_rot.load_anchors("r1-mask", env=env, state_dir=state, home=home), trigger="handoff")
    assert marker not in rendered_a
    # 讀回髒檔（含非字串與舊未遮罩條目）亦重新清洗
    raw_doc = json.loads(saved_f.read_text(encoding="utf-8"))
    raw_doc["safety_decisions"] = [123, None, f"禁止印出token={marker}", "嚴禁自動部署正式環境"]
    saved_f.write_text(json.dumps(raw_doc, ensure_ascii=False), encoding="utf-8")
    reloaded = anti_rot.load_anchors("r1-mask", env=env, state_dir=state, home=home)
    assert all(isinstance(x, str) and marker not in x for x in reloaded["safety_decisions"])
    assert "嚴禁自動部署正式環境" in reloaded["safety_decisions"]

    # P1-B：Codex response_item 多 input_text 區塊與 T3 雙 <user_request> 中，派工通知絕不吃掉後續獨立使用者指令
    notif_line = "Delegated task node:delegated-task:a (A) in child thread abc-123 [completed]:\r\nOK"
    user_cmd = "定案禁止部署正式環境。"
    doc_b = anti_rot.empty_anchors("r1-blocks")
    anti_rot._process_entry(
        doc_b,
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": notif_line}, {"type": "input_text", "text": user_cmd}],
            },
        },
        0,
        [],
    )
    assert any(user_cmd in vp for vp in doc_b["verbatim_prompts"])
    assert any("定案禁止部署正式環境" in sd for sd in doc_b["safety_decisions"])

    dual_t3 = (
        "<USER_REQUEST>\n<t3_code_instructions>rules</t3_code_instructions>\n"
        f"<user_request>\n{notif_line}\n</user_request>\n"
        f"<user_request>\n{user_cmd}\n</user_request>\n</USER_REQUEST>"
    )
    assert user_cmd in anti_rot.clean_user_prompt(dual_t3)

    # P1-C：AGY 未傳 continuationActive 時，499 步 Stop 黃燈 -> +1 步 Stop 放行但不偷核銷 red -> 下次 PreToolUse 必送達紅燈
    tf_c = tmp_path / "r1-stop-red.jsonl"
    lines_c = [json.dumps({"type": "USER_INPUT", "content": "開始任務"}, ensure_ascii=False)]
    lines_c.extend(
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": f"s{i}"}, ensure_ascii=False)
        for i in range(498)
    )
    tf_c.write_text("\n".join(lines_c) + "\n", encoding="utf-8")
    p_stop = {
        "hookEventName": "Stop",
        "conversationId": "r1-lost-red",
        "workspacePaths": [str(proj)],
        "transcriptPath": str(tf_c),
    }
    p_pre = {**p_stop, "hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(proj / "x.py")}}}
    r1 = harness_hooks.handle(p_stop, env=env) or {}
    assert r1.get("decision") == "continue" and "黃燈" in r1.get("reason", "")
    with tf_c.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "step-500"}, ensure_ascii=False) + "\n")
    r2 = harness_hooks.handle(p_stop, env=env) or {}
    assert r2 == {}
    assert anti_rot.load_anchors("r1-lost-red", env=env, state_dir=state, home=home)["hook_state"]["notified_waterline"] == "yellow"
    r3 = harness_hooks.handle(p_pre, env=env) or {}
    assert r3.get("decision") == "allow" and "紅燈" in r3.get("reason", "")
    assert anti_rot.load_anchors("r1-lost-red", env=env, state_dir=state, home=home)["hook_state"]["notified_waterline"] == "red"
    assert harness_hooks.handle(p_stop, env=env) == {}

    # P1-D：52,020 字截斷通知線性時間處理（絕無平方級回溯）
    t0 = time.perf_counter()
    assert anti_rot.clean_user_prompt("Delegated task node:" + ("a" * 52000)) == "Delegated task node:" + ("a" * 52000)
    assert (time.perf_counter() - t0) < 0.5

    # P2-1 & P2-2：壓縮同時跨黃燈之 Six Checks 含主動交接 NOW.md；無問號「是否…」不收、4 字硬禁令「不要部署」收錄、截斷狀態通知濾除
    tf_p2 = tmp_path / "r1-p2-compact.jsonl"
    p2_lines = [json.dumps({"type": "USER_INPUT", "content": "任務開始"}, ensure_ascii=False)]
    p2_lines.extend(
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": f"k{i}"}, ensure_ascii=False)
        for i in range(298)
    )
    p2_lines.append(
        json.dumps({"type": "CHECKPOINT", "source": "SYSTEM", "content": "# Resuming from a compaction\n(truncated)"}, ensure_ascii=False)
    )
    tf_p2.write_text("\n".join(p2_lines) + "\n", encoding="utf-8")
    p_p2 = {
        "hookEventName": "PreToolUse",
        "conversationId": "r1-p2-comp",
        "workspacePaths": [str(proj)],
        "transcriptPath": str(tf_p2),
        "toolCall": {"name": "read_file", "args": {"Path": str(proj / "a.py")}},
    }
    rec_p2 = harness_hooks.handle(p_p2, env=env) or {}
    assert "NOW.md" in rec_p2.get("reason", "")
    assert len(rec_p2.get("reason", "").encode("utf-8")) <= anti_rot.MAX_INJECT_BYTES
    assert anti_rot._extract_safety_decisions("是否禁止部署正式環境。不要部署。") == ["不要部署"]
    assert anti_rot.clean_user_prompt(notif_line.split("]")[0]) == ""

    # 追加加固邊界：前綴變數名／中文冒號／Claude 多 text 區塊與 T3 外框混排皆安全遮罩且不吞指令
    m2 = "SYNTH" + ("Z" * 16)
    doc_extra = anti_rot.empty_anchors("r1-extra-mask")
    anti_rot._record_user_prompt(
        doc_extra,
        f"禁止印出my_token={m2}。禁止印出密碼：{m2}。定案只跑測試。",
        "",
        [],
    )
    assert m2 not in json.dumps(doc_extra, ensure_ascii=False)
    assert any("定案只跑測試" in sd for sd in doc_extra["safety_decisions"])

    doc_cl = anti_rot.empty_anchors("r1-claude-blocks")
    anti_rot._process_entry(
        doc_cl,
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "text", "text": notif_line},
                    {"type": "text", "text": user_cmd},
                ],
            },
        },
        0,
        [],
    )
    assert any(user_cmd in vp for vp in doc_cl["verbatim_prompts"])
    assert any("定案禁止部署正式環境" in sd for sd in doc_cl["safety_decisions"])


