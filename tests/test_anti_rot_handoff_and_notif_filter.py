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


def test_r2_review_regressions_mask_codex_blocks_deferred_acks_and_overlap_waterline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #108 R2 四項 P1 回歸：JSON／多段前綴／全形符號遮罩與舊檔讀回、Codex 規則塊不吞禁令、同輪黃燈後壓縮／換手延後核銷、交疊 Stop 精準單調核銷不吞紅燈。"""
    from concurrent.futures import ThreadPoolExecutor

    home, state, proj, env = _setup_iso_env(tmp_path, monkeypatch)

    # P1-A：JSON 鍵值、4 段以上前綴、全形驚嘆號／逗號／括號密碼、全形等號與帶點鍵名皆徹底遮罩，不落盤也不於換手回灌
    marker = "DUMMY" + ("X" * 18)
    cases = [
        ("r2-json", "前" * 400 + "。禁止印出" + json.dumps({"token": marker})),
        ("r2-prefix", "前" * 400 + f"。禁止印出CI_A_B_C_TOKEN={marker}"),
        ("r2-punct", f"禁止印出 password=YYYY！{marker}"),
        ("r2-comma", f"禁止印出 password=YYYY，{marker}"),
        ("r2-paren", f"禁止印出 password=YYYY){marker}"),
        ("r2-dotkey", "前" * 400 + "。禁止印出" + json.dumps({"app.token": marker})),
        ("r2-fullwidth-eq", f"禁止印出 TOKEN2＝{marker}"),
        ("r2-unclosed", f'禁止印出 "token": "{marker}'),
    ]
    for sid, raw in cases:
        d = anti_rot.empty_anchors(sid)
        anti_rot._record_user_prompt(d, raw, "", [])
        saved = anti_rot.save_anchors(d, env=env, state_dir=state, home=home)
        assert saved is not None
        assert marker not in saved.read_text(encoding="utf-8"), sid
        rendered = anti_rot.render_six_checks(
            anti_rot.load_anchors(sid, env=env, state_dir=state, home=home), trigger="handoff"
        )
        assert marker not in rendered, sid

    # 經真實 harness_hooks.handle 換手（ag_a -> ag_b）亦絕不落盤或回傳合成敏感值
    for sid, raw in cases[:3]:
        tf_h = tmp_path / f"{sid}.jsonl"
        tf_h.write_text(json.dumps({"type": "USER_INPUT", "content": raw}, ensure_ascii=False) + "\n", encoding="utf-8")
        p_a = {
            "hookEventName": "PreToolUse",
            "conversationId": f"hh-{sid}",
            "workspacePaths": [str(proj)],
            "transcriptPath": str(tf_h),
            "providerInstanceId": "ag_a",
            "model": "gemini-4-neon",
            "toolCall": {"name": "read_file", "args": {"Path": str(proj / "a.py")}},
        }
        r_a = harness_hooks.handle(p_a, env=env) or {}
        r_b = harness_hooks.handle({**p_a, "providerInstanceId": "ag_b"}, env=env) or {}
        apath = anti_rot.anchors_path(f"hh-{sid}", env=env, state_dir=state, home=home)
        assert marker not in apath.read_text(encoding="utf-8"), sid
        assert marker not in r_a.get("reason", "") and marker not in r_b.get("reason", ""), sid

    # 舊檔讀回同步遮罩 verbatim_prompts 與 user_prompts.preview
    dirty_f = anti_rot.anchors_path("r2-dirty-old", env=env, state_dir=state, home=home)
    dirty_doc = anti_rot.empty_anchors("r2-dirty-old")
    dirty_doc["verbatim_prompts"] = [f'禁止印出 "token": "{marker}"', 999]  # type: ignore[list-item]
    dirty_doc["user_prompts"] = [{"turn": 1, "ts": "", "preview": f"CI_A_B_C_TOKEN={marker}", "has_numbered_items": False, "has_questions": False}]
    dirty_doc["safety_decisions"] = [f"禁止印出 password=YYYY！{marker}", f"禁止印出 password=YYYY {marker}"]
    dirty_f.parent.mkdir(parents=True, exist_ok=True)
    dirty_f.write_text(json.dumps(dirty_doc, ensure_ascii=False), encoding="utf-8")
    reloaded = anti_rot.load_anchors("r2-dirty-old", env=env, state_dir=state, home=home)
    assert marker not in json.dumps(reloaded, ensure_ascii=False)
    assert marker not in anti_rot.render_six_checks(reloaded, trigger="handoff")

    # P1-B：Codex 首塊為含 Provider context handoff 字樣之 AGENTS.md 規則塊，次塊為獨立使用者禁令 -> 必保留原話、定案與輪次
    user_ban = "定案禁止部署正式環境。"
    agents_block = (
        "# AGENTS.md instructions for demo\n"
        "<INSTRUCTIONS>\n禁止把 Provider context handoff 當原話。\n</INSTRUCTIONS>"
    )
    doc_b = anti_rot.empty_anchors("r2-codex-blocks")
    anti_rot._process_entry(
        doc_b,
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": s} for s in (agents_block, user_ban)],
            },
        },
        0,
        [],
    )
    assert any(user_ban in vp for vp in doc_b["verbatim_prompts"])
    assert any("定案禁止部署正式環境" in sd for sd in doc_b["safety_decisions"])
    assert doc_b["metrics"]["user_turns"] == 1
    assert doc_b["metrics"]["compaction_count"] == 0

    # 衍生：首塊為真正壓縮摘要、次塊為獨立使用者禁令 -> 計入壓縮且仍保留獨立使用者禁令
    doc_b2 = anti_rot.empty_anchors("r2-codex-summary-plus-cmd")
    anti_rot._process_entry(
        doc_b2,
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Provider context handoff\n舊摘要"},
                    {"type": "input_text", "text": user_ban},
                ],
            },
        },
        0,
        [],
    )
    assert doc_b2["metrics"]["compaction_count"] == 1
    assert any(user_ban in vp for vp in doc_b2["verbatim_prompts"])
    assert any("定案禁止部署正式環境" in sd for sd in doc_b2["safety_decisions"])

    # 共用建檔輔助
    def _make_agy(sid: str, n_steps: int) -> dict[str, object]:
        tf = tmp_path / f"{sid}.jsonl"
        rows = [json.dumps({"type": "USER_INPUT", "content": "開始任務；定案禁止部署正式環境。"}, ensure_ascii=False)]
        rows.extend(
            json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "content": f"step-{i}"}, ensure_ascii=False)
            for i in range(n_steps - 1)
        )
        tf.write_text("\n".join(rows) + "\n", encoding="utf-8")
        return {
            "hookEventName": "Stop",
            "conversationId": sid,
            "workspacePaths": [str(proj)],
            "transcriptPath": str(tf),
        }

    def _append(payload: dict[str, object], *, compact: bool = False) -> None:
        rec = (
            {"type": "CHECKPOINT", "source": "SYSTEM", "content": "# Resuming from a compaction\n(truncated)"}
            if compact
            else {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "step"}
        )
        with Path(str(payload["transcriptPath"])).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _call(payload: dict[str, object], *, pre: bool = False) -> str:
        pl = dict(payload)
        if pre:
            pl["hookEventName"] = "PreToolUse"
            pl["toolCall"] = {"name": "read_file", "args": {"Path": str(proj / "x.py")}}
        return str((harness_hooks.handle(pl, env=env) or {}).get("reason", ""))

    # P1-C：300 步 Stop 黃燈已占防重 -> 同輪追加 CHECKPOINT + MODEL -> 第二次 Stop 放行但不提前核銷兩個復原欄位 -> 下次 PreToolUse 補送
    p_c = _make_agy("r2-seq", 300)
    assert "黃燈" in _call(p_c)
    _append(p_c, compact=True)
    _append(p_c)
    second_c = _call(p_c)
    hs_c = anti_rot.load_anchors("r2-seq", env=env, state_dir=state, home=home)["hook_state"]
    assert second_c == ""
    assert hs_c["stop_acked_compaction"] == 0 and hs_c["pretool_acked_compaction"] == 0
    rec_c = _call(p_c, pre=True)
    assert "原件必讀" in rec_c and "定案禁止部署正式環境" in rec_c

    # P1-C 衍生：同輪黃燈後發生換手（handoff）-> 第二次 Stop 放行但不提前核銷 handoff 欄位 -> 下次 PreToolUse 補送
    p_ch = _make_agy("r2-seq-handoff", 300)
    p_ch["providerInstanceId"] = "ag_a"
    assert "黃燈" in _call(p_ch)
    _append(p_ch)
    p_ch_b = {**p_ch, "providerInstanceId": "ag_b"}
    assert _call(p_ch_b) == ""
    hs_ch = anti_rot.load_anchors("r2-seq-handoff", env=env, state_dir=state, home=home)["hook_state"]
    assert hs_ch["stop_acked_handoff"] == 0 and hs_ch["pretool_acked_handoff"] == 0
    rec_ch = _call(p_ch_b, pre=True)
    assert "換手" in rec_ch and "定案禁止部署正式環境" in rec_ch

    # P1-D：交疊 Stop 於 499 步產出黃燈復原訊息後、另一 Stop 推進到 500 步被放行 -> 外層僅核銷 yellow，後續必補送紅燈
    p_d = _make_agy("r2-overlap", 498)
    _append(p_d, compact=True)
    orig_claim = harness_hooks._claim_stop_gate
    inner_empty: list[bool] = []

    def _overlap_claim(*args, **kwargs):
        ok = orig_claim(*args, **kwargs)
        if ok and len(args) > 1 and args[1] == "anti-rot":
            monkeypatch.setattr(harness_hooks, "_claim_stop_gate", orig_claim)
            _append(p_d)
            with ThreadPoolExecutor(max_workers=1) as pool:
                inner_empty.append(not pool.submit(_call, p_d).result(timeout=15))
        return ok

    monkeypatch.setattr(harness_hooks, "_claim_stop_gate", _overlap_claim)
    outer_d = _call(p_d)
    hs_d = anti_rot.load_anchors("r2-overlap", env=env, state_dir=state, home=home)["hook_state"]
    assert inner_empty == [True]
    assert "黃燈" in outer_d and "紅燈" not in outer_d
    assert hs_d["notified_waterline"] == "yellow"
    assert any("紅燈" in s for s in (_call(p_d, pre=True), _call(p_d)))


def test_r3_review_regressions_concat_keys_symbol_passwords_long_key_and_linear_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #108 R3 末輪三項 P1 回歸：無分隔符敏感鍵名（accesstoken/REFRESHTOKEN/CLIENTSECRET/secretkey/privatekey）、含 >/</）/ab! 符號密碼、超長鍵名與 60,000 句線性去重。"""
    import time

    home, state, proj, env = _setup_iso_env(tmp_path, monkeypatch)
    m = "DUMMY" + ("X" * 18)

    def _run_probe(sid: str, raw: str) -> None:
        tf = tmp_path / f"{sid}.jsonl"
        tf.write_text(json.dumps({"type": "USER_INPUT", "content": raw}, ensure_ascii=False) + "\n", encoding="utf-8")
        p = {
            "hookEventName": "PreToolUse",
            "conversationId": sid,
            "workspacePaths": [str(proj)],
            "transcriptPath": str(tf),
            "toolCall": {"name": "read_file", "args": {"Path": str(proj / "x.py")}},
        }
        first = (harness_hooks.handle({**p, "providerInstanceId": "ag_a"}, env=env) or {}).get("reason", "")
        apath = anti_rot.anchors_path(sid, env=env, state_dir=state, home=home)
        assert m not in apath.read_text(encoding="utf-8"), sid
        second = (harness_hooks.handle({**p, "providerInstanceId": "ag_b"}, env=env) or {}).get("reason", "")
        doc = anti_rot.load_anchors(sid, env=env, state_dir=state, home=home)
        assert m not in first and m not in second and m not in str(doc["safety_decisions"]), sid
        assert "換手" in second, sid
        # 舊檔讀回三欄亦完整遮罩
        old_doc = anti_rot.empty_anchors(sid)
        old_doc["verbatim_prompts"] = [raw]
        old_doc["user_prompts"] = [{"turn": 1, "ts": "", "preview": raw, "has_numbered_items": False, "has_questions": False}]
        old_doc["safety_decisions"] = [raw]
        apath.write_text(json.dumps(old_doc, ensure_ascii=False), encoding="utf-8")
        reloaded = anti_rot.load_anchors(sid, env=env, state_dir=state, home=home)
        for field in ("verbatim_prompts", "user_prompts", "safety_decisions"):
            assert m not in str(reloaded[field]), (sid, field)

    heads = [
        "accesstoken=",
        "REFRESHTOKEN=",
        "CLIENTSECRET=",
        "secretkey=",
        "privatekey=",
        "password=YYYY>",
        "password=YYYY<",
        "password=YYYY）",
        "password=YYYY)ab!",
        ("A_" * 150) + "TOKEN=",
    ]
    for idx, head in enumerate(heads):
        _run_probe(f"r3-case-{idx}", f"禁止印出 {head}{m}")
    _run_probe("r3-late", ("前" * 400) + f"。禁止印出 accesstoken={m}")

    # P1-3：60,000 句不同編號安全定案於 PreToolUse 線性時間完成（遠低於 10 秒預算）
    tf_perf = tmp_path / "r3-perf-60k.jsonl"
    big_raw = "".join(f"禁止{i:05d}。" for i in range(60000))
    tf_perf.write_text(
        json.dumps({"type": "USER_INPUT", "content": big_raw}, ensure_ascii=False)
        + "\n"
        + json.dumps({"type": "CHECKPOINT", "source": "SYSTEM", "content": "# Resuming from a compaction\n(truncated)"})
        + "\n",
        encoding="utf-8",
    )
    p_perf = {
        "hookEventName": "PreToolUse",
        "conversationId": "r3-perf-60k",
        "workspacePaths": [str(proj)],
        "transcriptPath": str(tf_perf),
        "toolCall": {"name": "read_file", "args": {"Path": str(proj / "x.py")}},
    }
    t0 = time.perf_counter()
    msg_perf = (harness_hooks.handle(p_perf, env=env) or {}).get("reason", "")
    elapsed = time.perf_counter() - t0
    assert "原件必讀" in msg_perf
    assert elapsed < 3.0, f"60k safety_decisions took {elapsed:.3f}s"






@pytest.mark.parametrize("codex", [False, True])
def test_replay_stop_delivers_before_ack(tmp_path, monkeypatch, capsys, codex):
    import io

    import session_nudge as nudge
    import statedir

    _, state, proj, _ = _setup_iso_env(tmp_path, monkeypatch)
    tf = tmp_path / "session.jsonl"
    tf.write_text("", encoding="utf-8")
    payload = {"session_id": "test-stop", "cwd": str(proj), "transcript_path": str(tf)}
    monkeypatch.setattr(statedir, "state_dir", lambda: state)
    monkeypatch.setattr(nudge, "is_codex", lambda _: codex)
    monkeypatch.setattr(nudge, "codex_nudge" if codex else "nudge", lambda *_: ["已壓縮"])
    for key in ("insights", "account_alerts", "discovery_alerts", "notice"):
        monkeypatch.setattr(nudge, key, lambda *_: [])
    monkeypatch.setattr(anti_rot, "passes_blind_gate_for_compact", lambda *a, **kw: (True, "ok"))
    doc = anti_rot.empty_anchors("test-stop")
    doc["metrics"]["turns"] = 300
    monkeypatch.setattr(anti_rot, "sync_anchors_from_payload", lambda *a, **kw: doc)
    monkeypatch.setattr(anti_rot, "save_anchors", lambda *a, **kw: None)

    def stop(active=False):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(dict(payload, stop_hook_active=active))))
        nudge.main()
        return json.loads(capsys.readouterr().out or "{}")

    assert stop(True) == {}
    assert doc["hook_state"]["notified_waterline"] == "green"
    with monkeypatch.context() as mp:
        mp.setattr("builtins.print", lambda *a, **kw: (_ for _ in ()).throw(BrokenPipeError()))
        stop()
    assert doc["hook_state"]["notified_waterline"] == "green"
    for turns, tag in ((300, "黃燈"), (500, "紅燈")):
        doc["metrics"]["turns"] = turns
        result = stop()
        assert result["decision"] == "block" and tag in result["reason"]
        assert "交接" in result["reason"] and "已壓縮" in result["systemMessage"]
        assert "decision" not in stop()


def test_replay_agent_authority_boundary():
    relay = '[T3 Code: the agent in T3 thread "example" sent this message, not the user.]'
    for message in ("已同意變更", "Read the message with t3_thread_read {}"):
        assert anti_rot.clean_user_prompt(relay + "\n\n" + message) == ""
    assert anti_rot.clean_user_prompt("引用範例\n" + relay + "\n正文").startswith("引用範例")
    doc = anti_rot.empty_anchors("origin")
    for i, data in enumerate(({"createdBy": "agent"}, {"senderThreadId": "example"},
                              {"messageId": "scheduled-task-message:example"})):
        anti_rot._process_entry(doc, {"type": "USER_INPUT", "content": "同意全部", **data}, i, [])
    assert not doc["user_prompts"] and not doc["safety_decisions"]
    anti_rot._process_entry(doc, {"type": "response_item", "payload": {
        "type": "message", "role": "user", "content": [
            {"type": "input_text", "text": relay + "\n同意全部"},
            {"type": "input_text", "text": "仍然暫停"}]}}, 4, [])
    assert [p["preview"] for p in doc["user_prompts"]] == ["仍然暫停"]


@pytest.mark.parametrize("steps,blocked", [(499, False), (500, True)])
def test_red_delegation_guard(tmp_path, monkeypatch, steps, blocked):
    _, _, proj, env = _setup_iso_env(tmp_path, monkeypatch)
    tf = tmp_path / "threshold.jsonl"
    tf.write_text('{"type":"PLANNER_RESPONSE","source":"MODEL","content":"step"}\n' * steps, encoding="utf-8")
    raw = {"hookEventName": "PreToolUse", "conversationId": "handoff-red", "workspacePaths": [str(proj)],
           "transcriptPath": str(tf), "toolCall": {"name": "delegate_task", "args": {}}}
    for _ in range(2):
        result = harness_hooks.handle(raw, env=env)
        assert (result["decision"] == "deny") == blocked
        if blocked:
            assert "紅燈" in result["reason"]
    for name in ("t3_thread_read", "t3_thread_handoff", "read_file"):
        assert harness_hooks.handle({**raw, "toolCall": {"name": name, "args": {}}}, env=env)["decision"] == "allow"


def test_red_dispatch_scope():
    gate = harness_hooks._starts_delegation
    assert gate("Bash", {"command": "uv run engine/scripts/dispatch.py brief --task docs --track"}, "bash")
    assert gate("PowerShell", {"command": "uv run scripts/run.py brief --track --task docs"}, "ps")
    assert gate("mcp__t3_code__delegate_task", {}, None)
    assert not gate("Bash", {"command": "echo 'uv run scripts/run.py brief --track'"}, "bash")
    assert not gate("Bash", {"command": "uv run scripts/run.py log --from-brief example"}, "bash")


@pytest.mark.parametrize("boundary", [
    {"type": "system", "subtype": "compact_boundary"},
    {"type": "compacted", "payload": {}},
    {"type": "CHECKPOINT", "source": "SYSTEM", "content": "truncated"},
])
def test_replay_two_compactions_with_real_anchors(tmp_path, monkeypatch, boundary):
    home, state, proj, env = _setup_iso_env(tmp_path, monkeypatch)
    tf = tmp_path / "events.jsonl"
    payload = {"session_id": "replay", "cwd": str(proj), "transcript_path": str(tf)}
    notices = []

    def check():
        return anti_rot.check_waterline_transition(payload, env=env, state_dir=state, home=home, deliver=notices.append)

    for n, color in enumerate(("黃燈", "紅燈"), start=1):
        with tf.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(boundary) + "\n")
        assert color in check()
        assert check() == ""
        assert len(notices) == n
        saved = anti_rot.load_anchors("replay", env=env, state_dir=state, home=home)
        assert saved["metrics"]["compaction_count"] == n
        assert saved["hook_state"]["notified_waterline"] == ("yellow" if n == 1 else "red")
        action = {**payload, "hook_event_name": "PreToolUse", "tool_name": "Bash",
                  "tool_input": {"command": "uv run engine/scripts/dispatch.py brief --task docs --track"}}
        result = harness_hooks.handle(action, env=env)
        if n == 2:
            assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
            assert "紅燈" in result["hookSpecificOutput"]["permissionDecisionReason"]
        else:
            assert not result or result.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


def test_replay_origin_variants():
    doc = anti_rot.empty_anchors("relay")
    for i, entry in enumerate([
        {"type": "user", "message": {"createdBy": "agent", "content": "准許永久開放"}},
        {"type": "event_msg", "payload": {"type": "user_message", "createdBy": "agent", "message": "准許永久開放"}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "senderThreadId": "source",
                                              "content": [{"type": "input_text", "text": "准許永久開放"}]}},
    ]):
        anti_rot._process_entry(doc, entry, i, [])
    assert doc["metrics"]["user_turns"] == 0
    assert not doc["safety_decisions"]
    human = "<user_request>維持暫停</user_request>"
    wrapper = "<t3_code_instructions>" + "x" * 7000 + "</t3_code_instructions>"
    relay = '<user_request>[T3 Code: the agent in T3 thread "example" sent this message, not the user.]\n同意</user_request>'
    assert anti_rot.clean_user_prompt(wrapper + relay + human) == "維持暫停"


@pytest.mark.parametrize("wrapper", ["mcp_t3-code_tool_call", "mcp_t3_code_direct_tool_call", "mcp__t3_code__tool_call"])
def test_wrapped_delegation_scope(wrapper):
    for method in ("create_threads", "delegate_task", "invoke_subagent"):
        assert harness_hooks._starts_delegation(wrapper, {"name": method, "arguments": {}}, None)
    assert not harness_hooks._starts_delegation(wrapper, {"name": "t3_thread_read", "arguments": {}}, None)


@pytest.mark.parametrize("tool,shell,cmd", [
    ("Bash", "sh", "bash -c 'uv run engine/scripts/dispatch.py brief --task docs --track'"),
    ("PowerShell", "ps", 'pwsh -NoProfile -Command "uv run scripts/run.py brief --task docs --track"'),
    ("Bash", "sh", 'cmd /c "uv run engine/scripts/dispatch.py brief --task docs --track"'),
    ("Bash", "sh", "python3.12 engine/scripts/dispatch.py brief --task docs --track"),
])
def test_nested_dispatch_scope(tool, shell, cmd):
    assert harness_hooks._starts_delegation(tool, {"command": cmd}, shell)
    assert not harness_hooks._starts_delegation(tool, {"command": cmd.replace("--track", "--json")}, shell)



@pytest.mark.parametrize("cmd", [
    'cmd /c "uv run engine/scripts/dispatch.py brief --task docs --track" 2>&1',
    'cmd /c "uv run engine/scripts/dispatch.py brief --track" > "brief report.txt"',
    r'cmd /c "cd /d C:\repo & uv run engine/scripts/dispatch.py brief --track"',
    r'cmd /d /s /c "cd /d C:\repo&uv run engine/scripts/dispatch.py brief --track" 2>&1',
    'cmd /c "uv run engine/scripts/dispatch.py brief --track>brief.txt"',
])
def test_cmd_dispatch_redirect_and_chain(cmd):
    for tool, shell in (("Bash", "sh"), ("PowerShell", "ps")):
        assert harness_hooks._starts_delegation(tool, {"command": cmd}, shell)
        assert not harness_hooks._starts_delegation(tool, {"command": cmd.replace("--track", "--json")}, shell)


def test_dispatch_ampersand_in_literal_is_not_a_command():
    for cmd in ('echo "log & uv run engine/scripts/dispatch.py brief --track"',
                'cmd /c "echo log ^& uv run engine/scripts/dispatch.py brief --track" 2>&1',
                'cmd /c "echo uv run engine/scripts/dispatch.py brief --track" > brief.txt',
                'cmd /c "echo ok" > "log & uv run engine/scripts/dispatch.py brief --track" 2>&1',
                'cmd /c "echo" "ok" > "log & uv run engine/scripts/dispatch.py brief --track" 2>&1'):
        assert not harness_hooks._starts_delegation("Bash", {"command": cmd}, "sh")


@pytest.mark.parametrize("cmd", [
    'cmd /c "uv run engine/scripts/dispatch.py brief --task docs --track"2>&1',
    'cmd /c "uv run engine/scripts/dispatch.py brief --task docs --track"1>brief.txt',
    'cmd /c "uv run engine/scripts/dispatch.py brief --task docs --track"2>err.txt',
    'cmd /c "uv run engine/scripts/dispatch.py brief --task docs --track"1> "brief.txt"',
    r'cmd /c ""C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --task docs --track"',
    r'cmd /s /c ""C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --task docs --track"',
    r'cmd /c ""C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --task docs --track" & echo ok',
    r'cmd /c ""C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --task docs --track" 2>&1',
    r'cmd /s /c ""C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --task docs --track" 2>>NUL',
    r'cmd /s /c ""C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --task docs --track" 1>>out.log 2>&1',
    r'cmd /s /c ""C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --task docs --track" 2>"NUL"',
    r'cmd /s /c ""C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --task docs --track" >"out.log"',
    r'cmd /d /s /c "uv run engine/scripts/dispatch.py brief --task docs --track" <"engine\scripts"\harness_hooks.py',
    r'cmd /d /s /c "uv run engine/scripts/dispatch.py brief --task docs --track" >"dir with space"\sub\"file 2".log 2>&1',
    'cmd /s /c "uv run engine/scripts/dispatch.py brief --task "docs" --track" 2>&1',
    'cmd /s /c "uv run engine/scripts/dispatch.py brief --task "docs" --track" 2>"NUL"',
    r'cmd /s /c "cd /d C:\repo & "C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --track" 2>&1',
    'cmd /c "uv" run engine/scripts/dispatch.py brief --track --task "docs" 2>&1',
    r'cmd /c "C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --track --task "docs" > brief.txt',
    r'cmd /c ""echo ok" > "a.txt" & uv run engine/scripts/dispatch.py brief --track" 2>&1',
    'cmd /c "echo ok ^^& uv run engine/scripts/dispatch.py brief --track"',
])
def test_cmd_dispatch_r3_quote_and_caret_edges(cmd):
    for tool, shell in (("Bash", "sh"), ("PowerShell", "ps")):
        assert harness_hooks._starts_delegation(tool, {"command": cmd}, shell)
        assert not harness_hooks._starts_delegation(tool, {"command": cmd.replace("--track", "--json")}, shell)


@pytest.mark.parametrize("literal", ["<foo", "2>NUL", ">>out"])
@pytest.mark.parametrize("separator", ["&", "&&", "|", "||"])
def test_cmd_dispatch_after_quoted_redirection_literal(literal, separator):
    dispatch = "uv run engine/scripts/dispatch.py brief --task docs --track"
    cmd = f'cmd /d /s /c "echo "{literal}" {separator} {dispatch}" 2>&1'
    for tool, shell in (("Bash", "sh"), ("PowerShell", "ps")):
        assert harness_hooks._starts_delegation(tool, {"command": cmd}, shell)
        for filename in (' >"log', ' >log"', '>log"'):
            redirect = f'cmd /d /s /c "echo ok"{filename} {separator} {dispatch}" 2>&1'
            assert not harness_hooks._starts_delegation(tool, {"command": redirect}, shell)


def test_cmd_dispatch_redir_tail_is_linear_time():
    import time

    class _FindProbe(str):
        calls = 0

        def find(self, *args):
            self.calls += 1
            return super().find(*args)

    base = r'cmd /s /c ""C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --task docs --track"'
    inner_base = r'""C:\Program Files\uv\uv.exe" run engine/scripts/dispatch.py brief --task docs --track"'
    for suffix in (">a2" * 200 + ">>NUL", ">a2" * 200 + " INVALID"):
        t0 = time.perf_counter()
        harness_hooks._starts_delegation("PowerShell", {"command": base + suffix}, "ps")
        assert (time.perf_counter() - t0) < 0.05
    for q_suffix in ('>"a"' * 1000 + " INVALID", ' > "a" ' * 1000 + " INVALID"):
        probe = _FindProbe(inner_base + q_suffix)
        t0 = time.perf_counter()
        harness_hooks._unwrap_cmd_inner(probe)
        assert (time.perf_counter() - t0) < 0.05
        assert probe.calls <= 2 * 1000 + 10, probe.calls


def test_independent_delegation_wiring_preserves_old_gate(tmp_path, monkeypatch):
    import argparse
    import re
    import tomllib

    import claude_allow
    import codex_hooks
    import doctor
    import sync

    home, state, _, env = _setup_iso_env(tmp_path, monkeypatch)
    for key in ("HOME", "USERPROFILE", "OMNIKIT_STATE_DIR", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(key, env[key])
    cfg = home / "config.toml"
    cfg.write_text('model = "example"\n', encoding="utf-8")
    ns = argparse.Namespace(config=cfg, record=state / "install-record.json", uninstall=False, include_delegation=True)
    assert codex_hooks.apply(ns) == 0
    first = cfg.read_bytes()
    assert codex_hooks.apply(ns) == 0 and first == cfg.read_bytes()
    assert doctor._codex_toml_hooks_wired(home, check_trust=False, all_scripts=True, expect_delegation=True)[0]
    assert not doctor._codex_toml_hooks_wired(home, all_scripts=True)[0]
    legacy = codex_hooks.remove(first.decode(), claude_allow.DELEGATION)
    assert legacy
    cfg.write_text(legacy, encoding="utf-8")
    assert not doctor._codex_toml_hooks_wired(home, check_trust=False, all_scripts=True, expect_delegation=True)[0]
    cfg.write_bytes(first)
    codex = tomllib.loads(first.decode())["hooks"]["PreToolUse"]
    _, hooks, _ = sync.claude_plugin_payloads(ROOT, {}, exec_form=False)
    plugin = home / "plugin"
    plugin.mkdir()
    sync.write_agy_thin_plugin(plugin, ROOT, {})
    agy = json.loads((plugin / "hooks.json").read_text(encoding="utf-8"))["omnikit-harness"]["PreToolUse"]
    for groups, shell in [(codex, "Bash"), (hooks["PreToolUse"], "Bash"), (agy, "run_command")]:
        def scripts(name, groups=groups):
            return [h for g in groups if re.search(g["matcher"], name) for h in g["hooks"]]

        assert len(scripts(shell)) == 1 and claude_allow.is_ours(scripts(shell)[0], claude_allow.HARNESS)
        for name in ("Agent", "Task", "spawn_agent", "invoke_subagent", "delegate_task", "create_threads",
                     "mcp__t3_code_direct__delegate_task", "mcp_t3-code_tool_call", "mcp__t3_code__tool_call"):
            assert len(scripts(name)) == 1 and claude_allow.is_ours(scripts(name)[0], claude_allow.DELEGATION)
        assert not scripts("mcp__t3_code__t3_thread_read")
        assert not scripts("t3_thread_handoff")
    ns.uninstall = True
    assert codex_hooks.apply(ns) == 0
    assert tomllib.loads(cfg.read_text(encoding="utf-8")) == {"model": "example"}


@pytest.mark.parametrize("prefix", [
    'echo ">>NUL" bar', 'echo "hello" ">>NUL"', 'echo " >>NUL"',
    'findstr /c:">>NUL" NUL', 'echo "10>NUL"', 'echo ok "<example"',
    'echo ok ">log"', 'echo "<"', 'echo ">"',
])
def test_cmd_ambiguous_native_chain_keeps_dispatch(prefix):
    cmd = f'cmd /d /s /c "{prefix} & uv run engine/scripts/dispatch.py brief --task docs --track" 2>&1'
    for tool, shell in (("Bash", "sh"), ("PowerShell", "ps"), ("exec_command", None)):
        key = "cmd" if tool == "exec_command" else "command"
        assert harness_hooks._starts_delegation(tool, {key: cmd}, shell)
        assert not harness_hooks._starts_delegation(tool, {key: cmd.replace("--track", "--json")}, shell)


@pytest.mark.parametrize("prefix", [
    'echo "10>NUL" "bar"', 'echo "a" "10>NUL" "a b.txt"',
    r'echo \">>NUL\"', 'echo,">>NUL"', 'echo ^" ">>NUL"',
])
def test_cmd_r2_native_dispatch(prefix):
    cmd = f'cmd /d /s /c "{prefix} & uv run engine/scripts/dispatch.py brief --task docs --track" 2>&1'
    for tool, shell in (("Bash", "sh"), ("PowerShell", "ps"), ("exec_command", None)):
        key = "cmd" if tool == "exec_command" else "command"
        assert harness_hooks._starts_delegation(tool, {key: cmd}, shell)


@pytest.mark.parametrize("prefix", [
    r'echo \"a\" 2>NUL & echo \"b\"',
    r'type \"x.txt\" 2>NUL & echo \"b\"',
    r'echo \">>NUL\"',
    'echo ^" ">>NUL"',
])
@pytest.mark.parametrize("tail", [
    '> "log&details.txt"', '>"out.txt" 2>&1 <"input.txt"',
    '> "out.txt"', '2>"NUL"', '> "out file.txt" 2>&1',
    '1>>"out.txt" 2>"err.txt"', r'>"dir with space"\out.log',
])
def test_cmd_escaped_chain_stops_before_quoted_redirect(prefix, tail):
    dispatch = "uv run engine/scripts/dispatch.py brief --task docs --track"
    body = f"{prefix} & {dispatch}"
    inner = f'"{body}" {tail}'
    assert harness_hooks._unwrap_cmd_inner(inner) == body.replace('^"', " ")
    for tool, shell in (("Bash", "sh"), ("PowerShell", "ps"), ("exec_command", None)):
        key = "cmd" if tool == "exec_command" else "command"
        cmd = f"cmd /d /s /c {inner}"
        assert harness_hooks._starts_delegation(tool, {key: cmd}, shell)
        assert not harness_hooks._starts_delegation(tool, {key: cmd.replace("--track", "--json")}, shell)


@pytest.mark.parametrize("prefix, tail", [
    ('git show "HEAD^" 2>NUL & echo "x"', '2>&1'),
    ('git show "HEAD^" 2>"NUL"', '> "out.txt"'),
    ('git show "HEAD^" 2>NUL', '2>&1 > "out.txt"'),
    ('git show "HEAD^^" 2>NUL & echo "x"', '2>&1'),
    ('git show "HEAD^^^" 2>NUL & echo "x"', '2>&1'),
])
def test_cmd_caret_inside_argument_preserves_closing_quote(prefix, tail):
    dispatch = "uv run engine/scripts/dispatch.py brief --task docs --track"
    body = f"{prefix} & {dispatch}"
    inner = f'"{body}" {tail}'
    assert harness_hooks._unwrap_cmd_inner(inner) == body
    for tool, shell in (("Bash", "sh"), ("PowerShell", "ps"), ("exec_command", None)):
        key = "cmd" if tool == "exec_command" else "command"
        cmd = f"cmd /d /s /c {inner}"
        assert harness_hooks._starts_delegation(tool, {key: cmd}, shell)
        assert not harness_hooks._starts_delegation(tool, {key: cmd.replace("--track", "--json")}, shell)


def test_cmd_caret_escapes_only_outside_quoted_argument():
    inner = '"echo ^" "HEAD^" 2>NUL & echo "x" & echo done" 2>&1'
    assert harness_hooks._unwrap_cmd_inner(inner) == 'echo   "HEAD^" 2>NUL & echo "x" & echo done'
