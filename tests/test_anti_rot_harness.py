"""OmniKit Anti-Rot Harness v1（4 道確定性防上下文壓縮失真護欄 ＋ thread_triage.py）完整單元與整合測試。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import anti_rot
import claude_allow
import codex_hooks
import harness_hooks
import hook_bench
import mem_gate
import profiles
import sync
import t3_watch
import thread_triage
import transcript_parser


@pytest.fixture(autouse=True)
def _isolate_sys_temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """確保測試 tmp_path 在 Windows (%TEMP%) 與 Linux (/tmp) 下不誤觸 G3 系統暫存根目錄攔截，並單獨設立 sys_temp 測 G3。"""
    fake_temp = tmp_path / "sys_temp"
    fake_temp.mkdir(exist_ok=True)
    roots = [mem_gate._norm_raw(fake_temp), mem_gate._norm_real(fake_temp)]
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: roots)


def _setup_workspace(tmp_path: Path):
    home = tmp_path / "home"
    state = tmp_path / "state"
    p_alpha = tmp_path / "repos" / "ProjAlpha"
    p_beta = tmp_path / "repos" / "ProjBeta"
    (home / ".t3" / "scratch").mkdir(parents=True)
    (home / ".t3" / "worktrees" / "ProjAlpha").mkdir(parents=True)
    for p in (p_alpha, p_beta):
        (p / ".git" / "worktrees").mkdir(parents=True)
    (state / "cockpit").mkdir(parents=True)
    (state / "cockpit" / "config.json").write_text(
        json.dumps(
            {
                "projects": [
                    {"id": "ProjAlpha", "path": str(p_alpha), "domain": "personal"},
                    {"id": "ProjBeta", "path": str(p_beta), "domain": "personal"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return home, state, p_alpha, p_beta


def _make_linked_worktree(main_repo: Path, wt_dir: Path, name: str, branch: str = "feat/demo") -> Path:
    wt_dir.mkdir(parents=True, exist_ok=True)
    meta_dir = main_repo / ".git" / "worktrees" / name
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "commondir").write_text("../..\n", encoding="utf-8")
    (meta_dir / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
    (wt_dir / ".git").write_text(f"gitdir: {meta_dir.as_posix()}\n", encoding="utf-8")
    return wt_dir


# ---------- 防線 1：對話錨點帳本、機密遮罩、跨平台路徑與 < 30ms 效能 ----------


def test_defense1_anchors_extraction_secrets_redaction_and_zero_repo_pollution(tmp_path: Path) -> None:
    home, state, p_alpha, _p_beta = _setup_workspace(tmp_path)
    rep_alpha = p_alpha / "reports" / "strategy_alpha.md"
    rep_beta = p_alpha / "reports" / "strategy_beta.md"
    rep_alpha.parent.mkdir(parents=True)
    rep_alpha.write_text("# Alpha 動能突破策略規格\n核心條件：突破 20 日高點\n", encoding="utf-8")
    rep_beta.write_text("# Beta 均值回歸策略規格\n核心條件：偏離 2 倍標準差\n", encoding="utf-8")

    fake_sk = "sk-" + "proj-" + ("a1" * 10)
    fake_gh = "ghp_" + ("b2" * 16)
    tfile = tmp_path / "claude-session.jsonl"
    win_style_path = str(p_alpha / "src" / "alpha.py").replace("/", "\\")
    posix_style_path = (p_alpha / "src" / "alpha.py").as_posix()

    entries = [
        {
            "type": "user",
            "timestamp": "2026-12-08T01:00:00Z",
            "message": {
                "content": (
                    f"請幫我處理：1. 對照 Alpha 與 Beta 策略報告 2. 一併檢查 ProjBeta 風控是否相容？"
                    f" 測試假金鑰 api_key=dummy_val_000 與 {fake_sk} 與 {fake_gh}"
                )
            },
        },
        {
            "type": "assistant",
            "timestamp": "2026-12-08T01:01:00Z",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "u1", "name": "Read", "input": {"file_path": str(rep_alpha)}},
                    {"type": "tool_use", "id": "u2", "name": "Read", "input": {"file_path": str(rep_beta)}},
                    # 敏感路徑：必須完全跳過不進 entity_bindings
                    {"type": "tool_use", "id": "u3", "name": "Read", "input": {"file_path": str(p_alpha / ".env")}},
                    {"type": "tool_use", "id": "u4", "name": "Read", "input": {"file_path": str(p_alpha / "oauth_token.json")}},
                    {"type": "tool_use", "id": "u5", "name": "Read", "input": {"file_path": str(p_alpha / "certs" / "prod.pem")}},
                    # 範例檔與跨平台反斜線／正斜線寫入同一檔案：應放行且去重合併為單一筆 write
                    {"type": "tool_use", "id": "u6", "name": "Read", "input": {"file_path": str(p_alpha / ".env.example")}},
                    {"type": "tool_use", "id": "u7", "name": "Read", "input": {"file_path": win_style_path}},
                    {
                        "type": "tool_use",
                        "id": "u8",
                        "name": "Write",
                        "input": {"file_path": posix_style_path, "content": "class AlphaStrategy:\n    pass\n"},
                    },
                ]
            },
        },
    ]
    tfile.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")

    before_alpha_files = sorted(p.relative_to(p_alpha).as_posix() for p in p_alpha.rglob("*") if p.is_file())
    payload = {
        "hook_event_name": "PreCompact",
        "session_id": "sess-1208",
        "cwd": str(p_alpha),
        "transcript_path": str(tfile),
    }
    anti_rot.handle_precompact(payload, env={}, state_dir=state, home=home)
    after_alpha_files = sorted(p.relative_to(p_alpha).as_posix() for p in p_alpha.rglob("*") if p.is_file())
    assert after_alpha_files == before_alpha_files, "錨點帳本絕不可污染業務專案目錄"

    ap = anti_rot.anchors_path("sess-1208", env={}, state_dir=state, home=home)
    assert ap.is_file() and ap.parent == state / "harness"
    raw_saved = ap.read_text(encoding="utf-8")
    for leaked in ("dummy_val_000", "a1" * 8, "b2" * 8, "oauth_token", "prod.pem"):
        assert leaked not in raw_saved

    doc = anti_rot.load_anchors("sess-1208", env={}, state_dir=state, home=home)
    assert len(doc["user_prompts"]) == 1
    p0 = doc["user_prompts"][0]
    assert p0["has_numbered_items"] is True
    assert p0["has_questions"] is True
    assert len(p0["preview"]) <= 200
    assert doc["touched_projects"] == ["ProjAlpha", "ProjBeta"]
    assert doc["cross_project"] is True
    assert doc["metrics"]["turns"] == 9  # 1 則真實 user + 8 次獨立 tool_use
    assert doc["metrics"]["transcript_bytes"] == tfile.stat().st_size

    paths_recorded = [b["path"] for b in doc["entity_bindings"]]
    assert any(p.endswith("strategy_alpha.md") for p in paths_recorded)
    assert any(p.endswith("strategy_beta.md") for p in paths_recorded)
    assert any(p.endswith(".env.example") for p in paths_recorded)
    assert not any(p.endswith("/.env") for p in paths_recorded)
    alpha_entries = [b for b in doc["entity_bindings"] if b["path"].endswith("src/alpha.py")]
    assert len(alpha_entries) == 1 and alpha_entries[0]["op"] == "write"

    # 增量快路徑耗時驗證 < 30ms
    t0 = time.perf_counter()
    anti_rot.sync_anchors_from_payload(payload, env={}, state_dir=state, home=home)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 30.0


# ---------- 防線 2：三家壓縮瞬間復原核對注入（<= 1,200B）＋ 盲審隔離閘 ----------


def test_defense2_claude_and_codex_compact_injection_and_blind_isolation(tmp_path: Path) -> None:
    home, state, p_alpha, _ = _setup_workspace(tmp_path)
    tfile = tmp_path / "compact-sess.jsonl"
    tfile.write_text(
        json.dumps({
            "type": "user",
            "timestamp": "2026-12-08T02:00:00Z",
            "message": {"content": "1. 實作六大復原核對 2. 嚴守 1200 bytes 上限 3. 確認盲審目錄 0 byte？"},
        }, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )

    # 1. Claude PreCompact -> SessionStart(source="compact")
    anti_rot.handle_precompact(
        {"hook_event_name": "PreCompact", "session_id": "c-sess", "cwd": str(p_alpha), "transcript_path": str(tfile)},
        env={}, state_dir=state, home=home,
    )
    out_claude = anti_rot.handle_session_start_compact(
        {"hook_event_name": "SessionStart", "source": "compact", "session_id": "c-sess",
         "cwd": str(p_alpha), "transcript_path": str(tfile)},
        env={}, state_dir=state, home=home,
    )
    parsed = json.loads(out_claude)
    ctx = parsed["hookSpecificOutput"]["additionalContext"]
    assert 0 < len(ctx.encode("utf-8")) <= 1200
    assert "原件必讀" in ctx and "file:line" in ctx and "[編號題][問句]" in ctx
    assert "/omnikit-handoff" in ctx

    # 驗證 sentinel 會被 transcript_parser 乾淨剝除，不污染長期記憶索引
    assert transcript_parser.strip_injected_sentinels(ctx) == ""
    assert transcript_parser.is_injected({"type": "user", "content": ctx}) is True

    # 2. Codex 經 t3_watch._mem_hot_for_codex 於 source="compact" 自動注入（且 CLAUDECODE=1 時跳過防重）
    codex_tf = tmp_path / ".codex" / "sessions" / "rollout-1.jsonl"
    codex_tf.parent.mkdir(parents=True)
    codex_tf.write_text(
        json.dumps({"type": "session_meta", "payload": {"cwd": str(p_alpha)}}) + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "1. 檢查 Codex 壓縮 2. 驗證交接指令？"}}) + "\n"
        + json.dumps({"type": "compacted", "payload": {"window_number": 2}}) + "\n",
        encoding="utf-8",
    )
    codex_payload = json.dumps({
        "hook_event_name": "SessionStart",
        "source": "compact",
        "session_id": "cx-sess",
        "cwd": str(p_alpha),
        "transcript_path": str(codex_tf),
    })
    codex_ctx = t3_watch._mem_hot_for_codex(codex_payload, env={"OMNIKIT_STATE_DIR": str(state)}, state_dir=state, home=home)
    assert 0 < len(codex_ctx.encode("utf-8")) <= 1200
    assert "$omnikit-handoff" in codex_ctx and "紅燈" in codex_ctx
    claude_compact_payload = json.dumps({
        "hook_event_name": "SessionStart",
        "source": "compact",
        "session_id": "c-sess",
        "cwd": str(p_alpha),
        "transcript_path": str(tfile),
    })
    assert t3_watch._mem_hot_for_codex(
        claude_compact_payload, env={"OMNIKIT_STATE_DIR": str(state), "CLAUDECODE": "1"}, state_dir=state, home=home
    ) == ""

    # 3. 盲審與評測目錄隔離閘（G1–G7 全擋，嚴格 0 bytes）
    wt_blind = _make_linked_worktree(p_alpha, home / ".t3" / "worktrees" / "ProjAlpha" / "blind-review-stage1", "wt-b", "blind/stage1")
    wt_scratch = _make_linked_worktree(p_alpha, home / ".t3" / "scratch" / "wt-stage1", "wt-s", "feat/x")
    for bad_payload, bad_env in (
        ({"hook_event_name": "SessionStart", "source": "compact", "session_id": "c-sess", "cwd": str(wt_blind)}, {}),
        ({"hook_event_name": "SessionStart", "source": "compact", "session_id": "c-sess", "cwd": str(wt_scratch)}, {}),
        ({"hook_event_name": "SessionStart", "source": "compact", "session_id": "c-sess", "cwd": str(p_alpha)}, {"OMNIKIT_BLIND": "1"}),
        ({"hook_event_name": "SessionStart", "source": "compact", "session_id": "c-sess", "cwd": str(p_alpha)}, {"OMNIKIT_EVAL_ISOLATED": "1"}),
        ({"hook_event_name": "SessionStart", "source": "compact", "session_id": "c-sess", "cwd": str(p_alpha)}, {"OMNIKIT_MEM": "off"}),
        ({"hook_event_name": "SessionStart", "source": "compact", "session_id": "c-sess", "cwd": str(p_alpha), "agent_id": "sub-1"}, {}),
    ):
        assert anti_rot.handle_session_start_compact(bad_payload, env=bad_env, state_dir=state, home=home) == ""


def test_defense2_antigravity_compaction_probe_contract_and_no_false_positive(tmp_path: Path) -> None:
    home, state, p_alpha, _ = _setup_workspace(tmp_path)
    env_iso = {"OMNIKIT_STATE_DIR": str(state)}
    agy_tf = tmp_path / "agy-transcript.jsonl"

    # 模型自己在 PLANNER_RESPONSE 或 GENERIC 工具輸出寫到 "<CONTEXT_SUMMARY>" 字串：絕不可誤判為壓縮！
    agy_tf.write_text(
        json.dumps({"type": "USER_INPUT", "created_at": "2026-12-08T01:00:00Z", "content": "實作壓縮探針"}) + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "content": "我會在程式碼搜尋 `<CONTEXT_SUMMARY>` 與 `Provider context handoff`。",
        }) + "\n"
        + json.dumps({
            "type": "GENERIC",
            "source": "MODEL",
            "content": "Created At: 2026-12-08\nFound <CONTEXT_SUMMARY> in test file",
        }) + "\n",
        encoding="utf-8",
    )
    pre_call = {
        "hookEventName": "PreToolUse",
        "conversationId": "agy-conv-1",
        "workspacePaths": [str(p_alpha)],
        "transcriptPath": str(agy_tf),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
    }
    res0 = harness_hooks.handle(pre_call, env=env_iso)
    assert res0 == {"decision": "allow"}
    assert anti_rot.load_anchors("agy-conv-1", env=env_iso, state_dir=state, home=home)["metrics"]["compaction_count"] == 0

    # 第 1 次真實壓縮（Antigravity 原生 CHECKPOINT）：PreToolUse 提示一次合法 JSON，下一次呼叫不再重複提示
    with agy_tf.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "CHECKPOINT", "source": "SYSTEM", "content": "# Resuming from a compaction\nsummary"}) + "\n")
    res1 = harness_hooks.handle(pre_call, env=env_iso)
    assert res1["decision"] == "allow"
    assert "原件必讀" in res1["reason"] and len(res1["reason"].encode("utf-8")) <= 1200
    assert harness_hooks.handle(pre_call, env=env_iso) == {"decision": "allow"}

    # Stop 端：同一次壓縮若尚未經 Stop 核對，Stop 提醒一次（decision: continue），第二次 continuationActive 必放行 {}
    stop_call = {
        "hookEventName": "Stop",
        "conversationId": "agy-conv-1",
        "cwd": str(p_alpha),
        "transcriptPath": str(agy_tf),
        "continuationActive": False,
    }
    s1 = harness_hooks.handle(stop_call, env=env_iso)
    assert s1["decision"] == "continue" and "第 1 次上下文壓縮" in s1["reason"]
    s2 = harness_hooks.handle({**stop_call, "continuationActive": True}, env=env_iso)
    assert s2 == {}
    # 新一輪沒有新壓縮時 Stop 亦直接放行 {}
    assert harness_hooks.handle(stop_call, env=env_iso) == {}

    # 第 2 次壓縮（Provider context handoff）：再次觸發並升為紅燈
    with agy_tf.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "Provider context handoff:\n<CONTEXT_SUMMARY>\ns2\n</CONTEXT_SUMMARY>"}) + "\n")
    res2 = harness_hooks.handle(pre_call, env=env_iso)
    assert res2["decision"] == "allow" and "紅燈" in res2["reason"] and "c=2" in res2["reason"]


# ---------- 防線 3：baseline.md 原件必讀條款 ＋ Stop 跨專案勾稽守衛 ----------


def test_defense3_baseline_rule_and_cross_project_stop_guard(tmp_path: Path) -> None:
    baseline_txt = (ROOT / "data" / "rules" / "baseline.md").read_text(encoding="utf-8")
    assert "壓縮後原件必讀" in baseline_txt
    assert "file:line" in baseline_txt
    shared_compiled = profiles.compose_shared(ROOT / "data")
    assert "壓縮後原件必讀" in shared_compiled

    _home, state, p_alpha, p_beta = _setup_workspace(tmp_path)
    env_iso = {"OMNIKIT_STATE_DIR": str(state)}
    tf = tmp_path / "cross-proj.jsonl"
    tf.write_text(
        json.dumps({
            "type": "user",
            "timestamp": "2026-12-08T03:00:00Z",
            "message": {"content": "修改 ProjAlpha 介面並確認姐妹專案 ProjBeta 是否需同步更新"},
        }, ensure_ascii=False)
        + "\n"
        + json.dumps({
            "type": "assistant",
            "timestamp": "2026-12-08T03:01:00Z",
            "message": {
                "id": "a1",
                "content": [
                    {"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": str(p_alpha / "api.py"), "content": "x = 1\n"}},
                    {"type": "text", "text": "我已經把 ProjAlpha 的 api.py 更新完畢！"},
                ],
            },
        }, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )

    # 漏提 ProjBeta：第一次 Stop 攔回提醒，第二次（stop_hook_active 或同輪重試）必放行
    r1 = harness_hooks.handle(
        {"hook_event_name": "Stop", "session_id": "xp-1", "cwd": str(p_alpha), "transcript_path": str(tf)},
        env=env_iso,
    )
    assert r1 and r1["decision"] == "block" and "ProjBeta" in r1["reason"]
    assert harness_hooks.handle(
        {"hook_event_name": "Stop", "session_id": "xp-1", "cwd": str(p_alpha), "transcript_path": str(tf), "stop_hook_active": True},
        env=env_iso,
    ) is None

    # 若模型回覆已同時交代 ProjAlpha 與 ProjBeta 邊界：第一次即直接放行不誤攔
    tf_good = tmp_path / "cross-proj-good.jsonl"
    tf_good.write_text(
        json.dumps({
            "type": "user",
            "timestamp": "2026-12-08T03:00:00Z",
            "message": {"content": "檢查 ProjAlpha 與 ProjBeta"},
        }, ensure_ascii=False)
        + "\n"
        + json.dumps({
            "type": "assistant",
            "timestamp": "2026-12-08T03:01:00Z",
            "message": {
                "id": "a2",
                "content": [
                    {"type": "tool_use", "id": "w2", "name": "Write", "input": {"file_path": str(p_beta / "note.md"), "content": "# Note\n"}},
                    {"type": "text", "text": "已完成 ProjBeta 文件更新，並確認 ProjAlpha 無須改碼對位。"},
                ],
            },
        }, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    assert harness_hooks.handle(
        {"hook_event_name": "Stop", "session_id": "xp-good", "cwd": str(p_alpha), "transcript_path": str(tf_good)},
        env=env_iso,
    ) is None


# ---------- 防線 4：紅綠燈水位表、thread_triage.py、Hook 註冊接線與錯誤恢復 ----------


def test_defense4_waterline_thresholds_and_thread_triage_cli(tmp_path: Path) -> None:
    assert anti_rot.evaluate_waterline({"turns": 299, "transcript_bytes": 799 * 1024, "compaction_count": 0}) == "green"
    assert anti_rot.evaluate_waterline({"turns": 300, "transcript_bytes": 1000, "compaction_count": 0}) == "yellow"
    assert anti_rot.evaluate_waterline({"turns": 50, "transcript_bytes": 800 * 1024, "compaction_count": 0}) == "yellow"
    assert anti_rot.evaluate_waterline({"turns": 50, "transcript_bytes": 1000, "compaction_count": 1}) == "yellow"
    assert anti_rot.evaluate_waterline({"turns": 500, "transcript_bytes": 1000, "compaction_count": 0}) == "red"
    assert anti_rot.evaluate_waterline({"turns": 120, "transcript_bytes": 1000, "compaction_count": 2}) == "red"
    assert thread_triage.classify_record(items=1050)[0] == "extreme"

    # thread_triage.py CLI 端到端驗證（T3 JSON 清單 + 本機對話紀錄目錄）
    t3_file = tmp_path / "t3-list.json"
    t3_file.write_text(
        json.dumps([
            {"threadId": "th-1", "project": "ProjAlpha", "title": "超長主線", "itemCount": 2050, "status": "completed"},
            {"threadId": "th-2", "project": "ProjBeta", "title": "高風險開發", "itemCount": 758, "status": "completed"},
            {"threadId": "th-3", "project": "ProjAlpha", "title": "異常取消任務", "itemCount": 310, "status": "cancelled"},
            {"threadId": "th-4", "project": "ProjBeta", "title": "健康短對話", "itemCount": 35, "status": "completed"},
        ], ensure_ascii=False),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "thread_triage.py"), "--t3-json", str(t3_file), "--batch-size", "2", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    rep = json.loads(proc.stdout)
    assert rep["summary"]["extreme"] == 1
    assert rep["summary"]["high"] == 1
    assert rep["summary"]["abnormal_exit"] == 1
    assert rep["summary"]["selected_for_audit"] == 3
    assert rep["summary"]["batch_count"] == 2
    assert rep["batches"][0]["thread_ids"] == ["th-1", "th-2"]


def test_three_cli_hook_wiring_and_fail_open_error_logging(tmp_path: Path) -> None:
    # 1. Claude 薄 plugin hooks.json 同時包含 PreCompact（exec form）與 SessionStart（matcher="compact"）
    _, hooks_obj, _ = sync.claude_plugin_payloads(ROOT, {}, exec_form=True)
    assert "PreCompact" in hooks_obj
    pc_hook = hooks_obj["PreCompact"][0]["hooks"][0]
    assert "args" in pc_hook and pc_hook["args"][-1].endswith("anti_rot.py")
    ss_compact = [g for g in hooks_obj["SessionStart"] if g.get("matcher") == "compact"]
    assert len(ss_compact) == 1 and "anti_rot.py" in ss_compact[0]["hooks"][0]["command"]

    # 2. Codex config.toml 註冊 [[hooks.PreCompact]]
    cmd = codex_hooks.codex_command(claude_allow.ANTIROT)
    toml_txt = codex_hooks.add("", cmd, claude_allow.ANTIROT)
    assert toml_txt is not None
    parsed_toml = tomllib.loads(toml_txt)
    assert parsed_toml["hooks"]["PreCompact"][0]["hooks"][0]["timeout"] == 10

    # 3. hook_bench 四大真實翻車案例與 < 30ms 門檻
    bench_res = hook_bench.bench_anti_rot_papercuts(4)
    assert bench_res["all_cases_passed"] is True
    assert bench_res["incremental_noop"]["p50"] <= 30.0
    assert bench_res["incremental_append_and_render"]["p50"] <= 30.0

    # 4. anti_rot.py 面對異常拋錯時 fail-open exit 0 並寫入 hook-errors.jsonl
    err_state = tmp_path / "err_state"
    env_err = {k: v for k, v in os.environ.items() if k != "OMNIKIT_STATE"}
    env_err["OMNIKIT_STATE_DIR"] = str(err_state)
    code = (
        f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import anti_rot; "
        "anti_rot.handle_cli_json = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom_secret_1234567890123456789012345')); "
        "sys.exit(anti_rot.main([]))"
    )
    r = subprocess.run([sys.executable, "-c", code], input=b"{}", capture_output=True, env=env_err, check=False)
    assert r.returncode == 0 and r.stdout == b""
    err_log = err_state / "harness" / "hook-errors.jsonl"
    assert err_log.is_file()
    row = json.loads(err_log.read_text(encoding="utf-8").splitlines()[0])
    assert row["hook"] == "anti_rot" and row["exc_type"] == "RuntimeError" and "<redacted>" in row["msg"]


def test_r1_regression_no_double_compaction_count_across_claude_and_codex(tmp_path: Path) -> None:
    """回歸測試（BLOCK-1）：PreCompact + 宿主寫入 compact_boundary/compacted + SessionStart(compact)
    第 1 次壓縮必須精準計為 c=1（黃燈），第 2 次壓縮才升為 c=2（紅燈），含延遲 flush 亦不雙計。"""
    home, state, p_alpha, _ = _setup_workspace(tmp_path)

    # 1. Claude 標準真實序列：第 1 次壓縮 -> c=1 黃燈；第 2 次壓縮 -> c=2 紅燈
    tf_claude = tmp_path / "claude-real-compact.jsonl"
    tf_claude.write_text(
        json.dumps({"type": "user", "timestamp": "2026-12-08T01:00:00Z", "message": {"content": "第一階段開發任務"}}, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    pre_p = {"hook_event_name": "PreCompact", "session_id": "cl-real", "cwd": str(p_alpha), "transcript_path": str(tf_claude)}
    ss_p = {
        "hook_event_name": "SessionStart",
        "source": "compact",
        "session_id": "cl-real",
        "cwd": str(p_alpha),
        "transcript_path": str(tf_claude),
    }

    anti_rot.handle_precompact(pre_p, env={}, state_dir=state, home=home)
    with tf_claude.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
        f.write(json.dumps({"type": "user", "isCompactSummary": True, "message": {"content": "compact summary 1"}}) + "\n")

    out1 = json.loads(anti_rot.handle_session_start_compact(ss_p, env={}, state_dir=state, home=home))
    ctx1 = out1["hookSpecificOutput"]["additionalContext"]
    doc1 = anti_rot.load_anchors("cl-real", env={}, state_dir=state, home=home)
    assert doc1["metrics"]["compaction_count"] == 1
    assert doc1["metrics"]["waterline"] == "yellow"
    assert "c=1 黃燈" in ctx1 and "紅燈" not in ctx1

    # 第 2 次壓縮 -> 精準升為 c=2 紅燈
    with tf_claude.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "message": {"content": "第二階段開發任務"}}, ensure_ascii=False) + "\n")
    anti_rot.handle_precompact(pre_p, env={}, state_dir=state, home=home)
    with tf_claude.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
        f.write(json.dumps({"type": "user", "isCompactSummary": True, "message": {"content": "compact summary 2"}}) + "\n")

    out2 = json.loads(anti_rot.handle_session_start_compact(ss_p, env={}, state_dir=state, home=home))
    ctx2 = out2["hookSpecificOutput"]["additionalContext"]
    doc2 = anti_rot.load_anchors("cl-real", env={}, state_dir=state, home=home)
    assert doc2["metrics"]["compaction_count"] == 2
    assert doc2["metrics"]["waterline"] == "red"
    assert "c=2 紅燈" in ctx2

    # 2. 延遲 flush 序列：SessionStart(compact) 先跑，compact_boundary 稍後才寫入磁碟 -> 仍為 c=1 黃燈
    tf_delayed = tmp_path / "claude-delayed.jsonl"
    tf_delayed.write_text(json.dumps({"type": "user", "message": {"content": "延遲寫檔測試"}}) + "\n", encoding="utf-8")
    anti_rot.handle_precompact(
        {"hook_event_name": "PreCompact", "session_id": "cl-delay", "cwd": str(p_alpha), "transcript_path": str(tf_delayed)},
        env={}, state_dir=state, home=home,
    )
    anti_rot.handle_session_start_compact(
        {"hook_event_name": "SessionStart", "source": "compact", "session_id": "cl-delay",
         "cwd": str(p_alpha), "transcript_path": str(tf_delayed)},
        env={}, state_dir=state, home=home,
    )
    with tf_delayed.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
        f.write(json.dumps({"type": "user", "isCompactSummary": True, "message": {"content": "delayed summary"}}) + "\n")
    doc_delayed = anti_rot.sync_anchors_from_payload(
        {"hook_event_name": "Stop", "session_id": "cl-delay", "cwd": str(p_alpha), "transcript_path": str(tf_delayed)},
        env={}, state_dir=state, home=home,
    )
    assert doc_delayed is not None and doc_delayed["metrics"]["compaction_count"] == 1
    assert doc_delayed["metrics"]["waterline"] == "yellow"

    # 3. Codex 標準序列：PreCompact -> compacted(window_number=1) + event_msg(compacted) -> SessionStart(compact)
    tf_codex = tmp_path / ".codex" / "sessions" / "rollout-real.jsonl"
    tf_codex.parent.mkdir(parents=True, exist_ok=True)
    tf_codex.write_text(
        json.dumps({"type": "session_meta", "payload": {"cwd": str(p_alpha)}}) + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "檢查 Codex 單次壓縮"}}) + "\n"
        + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "檢查 Codex 單次壓縮"}]}}) + "\n",
        encoding="utf-8",
    )
    anti_rot.handle_precompact(
        {"hook_event_name": "PreCompact", "session_id": "cx-real", "cwd": str(p_alpha), "transcript_path": str(tf_codex)},
        env={}, state_dir=state, home=home,
    )
    with tf_codex.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "compacted", "payload": {"window_number": 1}}) + "\n")
        f.write(json.dumps({"type": "event_msg", "payload": {"type": "compacted"}}) + "\n")
    cx_txt = anti_rot.render_compact_recovery(
        {"hook_event_name": "SessionStart", "source": "compact", "session_id": "cx-real",
         "cwd": str(p_alpha), "transcript_path": str(tf_codex)},
        env={}, state_dir=state, home=home,
    )
    doc_cx = anti_rot.load_anchors("cx-real", env={}, state_dir=state, home=home)
    assert doc_cx["metrics"]["compaction_count"] == 1
    assert doc_cx["metrics"]["waterline"] == "yellow"
    assert len(doc_cx["user_prompts"]) == 1  # 同輪 event_msg + response_item 不重複記錄 user_prompts
    assert "c=1 黃燈" in cx_txt


def test_r1_regression_whitelist_step_counting_skips_internal_noise(tmp_path: Path) -> None:
    """回歸測試（BLOCK-2）：真實 Claude / Codex 對話檔含大量 api-request、attachment、atis-latch、thinking、
    tool_result、token_count 雜訊列時，白名單計步零膨脹，且 anti_rot 與 thread_triage 步數 100% 一致。"""
    home, state, p_alpha, _ = _setup_workspace(tmp_path)
    tf = tmp_path / "noisy-claude.jsonl"
    rows: list[dict] = [
        {"type": "session-owner", "owner": "cli"},
        {"type": "custom-title", "title": "demo"},
        {"type": "user", "cwd": str(p_alpha), "message": {"content": "執行 20 次工具檢查"}},
        {"type": "last-prompt", "prompt": "執行 20 次工具檢查"},
    ]
    # 模擬 20 輪工具往返，每輪塞入 8 行真實內部系統雜訊 + 同 message.id 串流分塊
    for i in range(20):
        mid = f"msg_turn_{i}"
        tid = f"toolu_{i}"
        rows.extend([
            {"type": "api-request-route", "turn": i},
            {"type": "api-request", "turn": i},
            {"type": "atis-latch", "turn": i},
            {"type": "attachment", "attachment": {"type": "ide_state"}},
            {"type": "assistant", "message": {"id": mid, "content": [{"type": "thinking", "thinking": "思考中"}]}},
            {"type": "assistant", "message": {"id": mid, "content": [{"type": "text", "text": f"呼叫工具 {i}"}]}},
            {"type": "assistant", "message": {"id": mid, "content": [
                {"type": "text", "text": f"呼叫工具 {i}"},
                {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": "echo ok"}},
            ]}},
            # 模擬串流重複寫出同一個 tool_use id
            {"type": "assistant", "message": {"id": mid, "content": [
                {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": "echo ok"}},
            ]}},
            {"type": "progress", "data": {"step": i}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}},
        ])
    # 最終獨立文字收尾回覆（同 message.id 分兩行串流只計 1 步）
    rows.append({"type": "assistant", "message": {"id": "msg_final", "content": [{"type": "thinking", "thinking": "done"}]}})
    rows.append({"type": "assistant", "message": {"id": "msg_final", "content": [{"type": "text", "text": "全部完成"}]}})
    rows.append({"type": "assistant", "message": {"id": "msg_final", "content": [{"type": "text", "text": "全部完成！"}]}})

    assert len(rows) > 200  # 原始 JSONL 超過 200 行
    tf.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    doc = anti_rot.sync_anchors_from_payload(
        {"hook_event_name": "Stop", "session_id": "noisy-1", "cwd": str(p_alpha), "transcript_path": str(tf)},
        env={}, state_dir=state, home=home,
    )
    assert doc is not None
    # 精確步數：1 則 user + 20 次獨立 tool_use（同 mid 的前置 text 與重複 tid 已去重？注意前置 text 先於 tool_use 出現：
    # 前置 text 計 1 + tool_use 計 1 -> 每輪至多 2 步，總步數 <= 42 步，遠低於 200+ 行與 300 步黃燈！）
    assert 22 <= doc["metrics"]["turns"] <= 42
    assert doc["metrics"]["waterline"] == "green"

    inspected = thread_triage.inspect_transcript_file(tf, reg_projects=mem_gate.registered_projects(state))
    assert inspected is not None
    assert inspected["items"] == doc["metrics"]["turns"]
    assert inspected["tier"] == "low"


def test_r1_enhancements_locking_json_shrink_unsticky_cross_project_and_selftest_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """驗證 5 項強化：多執行緒鎖定零競爭、JSON 跳脫超長自動縮減不丟棄、跨專案守衛後續單專案輪次不黏死、harness_hooks selftest 環境隔離。"""
    import threading

    home, state, p_alpha, p_beta = _setup_workspace(tmp_path)
    env_iso = {"OMNIKIT_STATE_DIR": str(state)}

    # 1. JSON 跳脫高膨脹字串（大量雙引號）不靜默丟棄，自動縮減輸出合法 JSON
    tf_heavy = tmp_path / "heavy-escape.jsonl"
    quote_storm = '請檢查：1. ' + ('"A" ' * 80) + '2. ' + ('"B" ' * 80) + "?"
    heavy_rows = [
        {"type": "user", "timestamp": "2026-12-08T01:00:00Z", "message": {"content": quote_storm}},
        {"type": "user", "timestamp": "2026-12-08T01:01:00Z", "message": {"content": quote_storm}},
        {"type": "user", "timestamp": "2026-12-08T01:02:00Z", "message": {"content": quote_storm}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": f"w{i}", "name": "Write", "input": {
                "file_path": str(p_alpha / f'mod_{i}.py'),
                "content": f"def fn_{i}():\n    pass\n",
            }}
            for i in range(6)
        ]}},
    ]
    tf_heavy.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in heavy_rows) + "\n", encoding="utf-8")
    raw_json = anti_rot.handle_session_start_compact(
        {"hook_event_name": "SessionStart", "source": "compact", "session_id": "heavy-1",
         "cwd": str(p_alpha), "transcript_path": str(tf_heavy)},
        env=env_iso, state_dir=state, home=home,
    )
    assert raw_json != "" and len(raw_json.encode("utf-8")) <= anti_rot.MAX_SESSION_START_JSON_BYTES
    assert "原件必讀" in json.loads(raw_json)["hookSpecificOutput"]["additionalContext"]

    # 2. 跨專案守衛：第 1 輪跨專案已交代後，第 2 輪純單一專案小改不應永久黏死誤攔
    tf_sticky = tmp_path / "sticky-check.jsonl"
    tf_sticky.write_text(
        json.dumps({"type": "user", "message": {"content": "核對 ProjAlpha 與 ProjBeta"}}, ensure_ascii=False) + "\n"
        + json.dumps({"type": "assistant", "message": {"id": "a1", "content": [
            {"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": str(p_alpha / "a.py"), "content": "x = 1\n"}},
            {"type": "text", "text": "已完成 ProjAlpha 更新，ProjBeta 經查無須變動。"},
        ]}}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    assert harness_hooks.handle(
        {"hook_event_name": "Stop", "session_id": "sticky-1", "cwd": str(p_alpha), "transcript_path": str(tf_sticky)},
        env=env_iso,
    ) is None
    # 第 2 輪使用者只改 ProjAlpha 單一檔案，回覆只提 ProjAlpha -> 直接放行不誤攔
    with tf_sticky.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "message": {"content": "修一下 a.py 的變數命名"}}, ensure_ascii=False) + "\n")
        f.write(json.dumps({"type": "assistant", "message": {"id": "a2", "content": [
            {"type": "tool_use", "id": "t2", "name": "Write", "input": {"file_path": str(p_alpha / "a.py"), "content": "val = 1\n"}},
            {"type": "text", "text": "已修好 a.py 變數命名。"},
        ]}}, ensure_ascii=False) + "\n")
    assert harness_hooks.handle(
        {"hook_event_name": "Stop", "session_id": "sticky-1", "cwd": str(p_alpha), "transcript_path": str(tf_sticky)},
        env=env_iso,
    ) is None
    # 但若第 3 輪實際跨寫了 ProjBeta 的檔案卻沒在回覆提 ProjAlpha/ProjBeta 之一 -> 仍會精準攔住！
    with tf_sticky.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "message": {"content": "順便補個設定"}}, ensure_ascii=False) + "\n")
        f.write(json.dumps({"type": "assistant", "message": {"id": "a3", "content": [
            {"type": "tool_use", "id": "t3", "name": "Write", "input": {"file_path": str(p_beta / "b.py"), "content": "y = 2\n"}},
            {"type": "text", "text": "已補上 ProjBeta 的 b.py。"},
        ]}}, ensure_ascii=False) + "\n")
    r_turn3 = harness_hooks.handle(
        {"hook_event_name": "Stop", "session_id": "sticky-1", "cwd": str(p_alpha), "transcript_path": str(tf_sticky)},
        env=env_iso,
    )
    assert r_turn3 is not None and r_turn3["decision"] == "block" and "ProjAlpha" in r_turn3["reason"]

    # 3. 8 執行緒併發讀改寫同一 session anchors：零例外、零 .tmp 殘留
    errs: list[str] = []

    def _worker() -> None:
        for _ in range(10):
            try:
                anti_rot.sync_anchors_from_payload(
                    {"hook_event_name": "Stop", "session_id": "heavy-1", "cwd": str(p_alpha), "transcript_path": str(tf_heavy)},
                    env=env_iso, state_dir=state, home=home,
                )
                anti_rot.check_waterline_transition(
                    {"hook_event_name": "Stop", "session_id": "heavy-1", "cwd": str(p_alpha), "transcript_path": str(tf_heavy)},
                    env=env_iso, state_dir=state, home=home,
                )
            except Exception as exc:  # noqa: BLE001
                errs.append(repr(exc))

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errs
    assert not [p for p in (state / "harness").iterdir() if p.suffix == ".tmp"]

    # 4. 外部設定 OMNIKIT_STATE_DIR 時 harness_hooks.selftest() 依然隔離通過
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(state))
    assert harness_hooks.selftest() == 0


def test_r2_regression_posttooluse_accumulated_edits_do_not_make_stop_sticky(tmp_path: Path) -> None:
    """回歸測試（R2 BLOCK-A）：真實經過 harness_hooks PostToolUse 累積 edited_files(sid) 後，
    後續單一專案改檔輪次與純問答零改檔輪次絕不可黏死誤攔。"""
    _home, state, p_alpha, p_beta = _setup_workspace(tmp_path)
    env_iso = {"OMNIKIT_STATE_DIR": str(state)}

    def ok_runner(_cmd: list[str]) -> tuple[int, str]:
        return 0, ""

    fa = p_alpha / "a.py"
    fb = p_beta / "b.py"
    fa.write_text("x = 1\n", encoding="utf-8")
    fb.write_text("y = 2\n", encoding="utf-8")

    # --- 場景 A：第 1 輪跨改兩專案 .py（經 PostToolUse 記入 edited-<sid>.json）並於回覆完整交代 ---
    tf_a = tmp_path / "r2-sticky-a.jsonl"
    tf_a.write_text(
        json.dumps({"type": "user", "message": {"content": "同步修改 ProjAlpha 與 ProjBeta"}}, ensure_ascii=False) + "\n"
        + json.dumps({"type": "assistant", "message": {"id": "a1", "content": [
            {"type": "tool_use", "id": "u1", "name": "Write", "input": {"file_path": str(fa), "content": "x = 1\n"}},
            {"type": "tool_use", "id": "u2", "name": "Write", "input": {"file_path": str(fb), "content": "y = 2\n"}},
            {"type": "text", "text": "已完成 ProjAlpha 與 ProjBeta 兩邊同步更新。"},
        ]}}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    for fp in (fa, fb):
        assert harness_hooks.handle(
            {"hook_event_name": "PostToolUse", "tool_name": "Write", "session_id": "r2-a",
             "tool_input": {"file_path": str(fp), "content": "x = 1\n"}},
            runner=ok_runner, env=env_iso,
        ) is None
    assert harness_hooks.handle(
        {"hook_event_name": "Stop", "session_id": "r2-a", "cwd": str(p_alpha), "transcript_path": str(tf_a)},
        runner=ok_runner, env=env_iso,
    ) is None

    # A 第 2 輪：只改 ProjAlpha 的 a.py（回覆未提 ProjBeta），此時 edited_files 仍含歷史 fb，但本輪未碰 ProjBeta -> 必須放行
    with tf_a.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "message": {"content": "微調 a.py"}}, ensure_ascii=False) + "\n")
        f.write(json.dumps({"type": "assistant", "message": {"id": "a2", "content": [
            {"type": "tool_use", "id": "u3", "name": "Edit", "input": {"file_path": str(fa), "old_string": "1", "new_string": "2"}},
            {"type": "text", "text": "已微調 a.py 數值。"},
        ]}}, ensure_ascii=False) + "\n")
    assert harness_hooks.handle(
        {"hook_event_name": "PostToolUse", "tool_name": "Edit", "session_id": "r2-a",
         "tool_input": {"file_path": str(fa), "old_string": "1", "new_string": "2"}},
        runner=ok_runner, env=env_iso,
    ) is None
    assert harness_hooks.handle(
        {"hook_event_name": "Stop", "session_id": "r2-a", "cwd": str(p_alpha), "transcript_path": str(tf_a)},
        runner=ok_runner, env=env_iso,
    ) is None

    # A 第 3 輪：純問答、本輪零改檔 -> 必須放行
    with tf_a.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "message": {"content": "目前進度如何？"}}, ensure_ascii=False) + "\n")
        f.write(json.dumps({"type": "assistant", "message": {"id": "a3", "content": [
            {"type": "text", "text": "目前全部測試綠燈。"},
        ]}}, ensure_ascii=False) + "\n")
    assert harness_hooks.handle(
        {"hook_event_name": "Stop", "session_id": "r2-a", "cwd": str(p_alpha), "transcript_path": str(tf_a)},
        runner=ok_runner, env=env_iso,
    ) is None

    # --- 場景 B：第 1 輪只改過 ProjAlpha 單一專案；第 2 輪純問答提到 ProjBeta 但本輪零改檔 -> 必須放行 ---
    tf_b = tmp_path / "r2-sticky-b.jsonl"
    tf_b.write_text(
        json.dumps({"type": "user", "message": {"content": "建立 a.py"}}, ensure_ascii=False) + "\n"
        + json.dumps({"type": "assistant", "message": {"id": "b1", "content": [
            {"type": "tool_use", "id": "ub1", "name": "Write", "input": {"file_path": str(fa), "content": "x = 1\n"}},
            {"type": "text", "text": "已建立 a.py。"},
        ]}}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    harness_hooks.handle(
        {"hook_event_name": "PostToolUse", "tool_name": "Write", "session_id": "r2-b",
         "tool_input": {"file_path": str(fa), "content": "x = 1\n"}},
        runner=ok_runner, env=env_iso,
    )
    assert harness_hooks.handle(
        {"hook_event_name": "Stop", "session_id": "r2-b", "cwd": str(p_alpha), "transcript_path": str(tf_b)},
        runner=ok_runner, env=env_iso,
    ) is None
    with tf_b.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "message": {"content": "順便問一下 ProjBeta 是什麼定位？"}}, ensure_ascii=False) + "\n")
        f.write(json.dumps({"type": "assistant", "message": {"id": "b2", "content": [
            {"type": "text", "text": "ProjBeta 是負責獨立報表的服務。"},
        ]}}, ensure_ascii=False) + "\n")
    assert harness_hooks.handle(
        {"hook_event_name": "Stop", "session_id": "r2-b", "cwd": str(p_alpha), "transcript_path": str(tf_b)},
        runner=ok_runner, env=env_iso,
    ) is None


def test_r2_regression_codex_agents_md_host_injection_stripped_and_failed_precompact_retry(tmp_path: Path) -> None:
    """回歸測試（R2 BLOCK-B & BLOCK-C）：
    1. Codex 0.174 rollout 開頭注入的 `# AGENTS.md instructions ... <INSTRUCTIONS>...</INSTRUCTIONS>` 與 `<environment_context>`
       絕不可佔據 P1 使用者原話錨點、不可灌高 user_turns / turns、亦不可誤染 touched_projects；
    2. PreCompact 壓縮失敗或被 Esc 取消後重試（或取消後繼續正常對話），絕不可多算一次壓縮誤亮紅燈。"""
    home, state, p_alpha, _p_beta = _setup_workspace(tmp_path)

    # 1. BLOCK-B：模擬真實 Codex 0.174 rollout 開頭注入 AGENTS.md（內含編號題、問句與姐妹專案名 ProjBeta）
    codex_tf = tmp_path / ".codex" / "sessions" / "rollout-0174.jsonl"
    codex_tf.parent.mkdir(parents=True, exist_ok=True)
    agents_md_injection = (
        f"# AGENTS.md instructions for {p_alpha}\n\n"
        "<INSTRUCTIONS>\n"
        "<!-- omnikit:rules:begin -->\n"
        "1. 第一條規則：檢查 ProjBeta 相容性？\n"
        "2. 第二條規則：不可跳過驗證？\n"
        "<!-- omnikit:rules:end -->\n"
        "</INSTRUCTIONS>"
    )
    env_ctx_injection = f"<environment_context>\n  <cwd>{p_alpha}</cwd>\n  <shell>pwsh</shell>\n</environment_context>"
    real_user_q = "請幫我完成：1. 修正訂單撮合延遲 2. 補上單元測試，預估耗時多少？"
    codex_rows = [
        {"type": "session_meta", "payload": {"cwd": str(p_alpha)}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": agents_md_injection},
                    {"type": "input_text", "text": env_ctx_injection},
                ],
            },
        },
        {"type": "event_msg", "payload": {"type": "user_message", "message": real_user_q}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": real_user_q}],
            },
        },
        {"type": "compacted", "payload": {"window_number": 1}},
    ]
    codex_tf.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in codex_rows) + "\n", encoding="utf-8")

    recovery = anti_rot.render_compact_recovery(
        {"hook_event_name": "SessionStart", "source": "compact", "session_id": "cx-0174",
         "cwd": str(p_alpha), "transcript_path": str(codex_tf)},
        env={}, state_dir=state, home=home,
    )
    doc_cx = anti_rot.load_anchors("cx-0174", env={}, state_dir=state, home=home)
    assert len(doc_cx["user_prompts"]) == 1
    assert "修正訂單撮合延遲" in doc_cx["user_prompts"][0]["preview"]
    assert "AGENTS.md instructions" not in doc_cx["user_prompts"][0]["preview"]
    assert "AGENTS.md instructions" not in recovery
    assert "P1[編號題][問句]: 請幫我完成：1. 修正訂單撮合延遲" in recovery
    # AGENTS.md 內文提到的 ProjBeta 不得誤污染 touched_projects
    assert doc_cx["touched_projects"] == ["ProjAlpha"]

    triage_rec = thread_triage.inspect_transcript_file(codex_tf, reg_projects=mem_gate.registered_projects(state))
    assert triage_rec is not None and "修正訂單撮合延遲" in triage_rec["title"]
    assert "AGENTS.md" not in triage_rec["title"]

    # 2. BLOCK-C：PreCompact#1（失敗／Esc 取消，無 boundary）-> PreCompact#2（重試）-> compact_boundary -> SessionStart(compact)
    tf_retry = tmp_path / "compact-retry.jsonl"
    tf_retry.write_text(json.dumps({"type": "user", "message": {"content": "測試壓縮失敗後重試"}}) + "\n", encoding="utf-8")
    pre_retry = {"hook_event_name": "PreCompact", "session_id": "cl-retry", "cwd": str(p_alpha), "transcript_path": str(tf_retry)}
    anti_rot.handle_precompact(pre_retry, env={}, state_dir=state, home=home)  # 第 1 次失敗
    anti_rot.handle_precompact(pre_retry, env={}, state_dir=state, home=home)  # 第 2 次重試
    with tf_retry.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
        f.write(json.dumps({"type": "user", "isCompactSummary": True, "message": {"content": "summary"}}) + "\n")
    out_retry = json.loads(anti_rot.handle_session_start_compact(
        {"hook_event_name": "SessionStart", "source": "compact", "session_id": "cl-retry",
         "cwd": str(p_alpha), "transcript_path": str(tf_retry)},
        env={}, state_dir=state, home=home,
    ))
    doc_retry = anti_rot.load_anchors("cl-retry", env={}, state_dir=state, home=home)
    assert doc_retry["metrics"]["compaction_count"] == 1
    assert doc_retry["metrics"]["waterline"] == "yellow"
    assert "c=1 黃燈" in out_retry["hookSpecificOutput"]["additionalContext"]

    # Esc 取消壓縮後不重試、直接繼續正常聊天 -> pending_precompact 自動撤銷回 c=0 綠燈
    tf_esc = tmp_path / "compact-esc.jsonl"
    tf_esc.write_text(json.dumps({"type": "user", "message": {"content": "第一句"}}) + "\n", encoding="utf-8")
    anti_rot.handle_precompact(
        {"hook_event_name": "PreCompact", "session_id": "cl-esc", "cwd": str(p_alpha), "transcript_path": str(tf_esc)},
        env={}, state_dir=state, home=home,
    )
    with tf_esc.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "message": {"content": "取消壓縮繼續問第二句"}}) + "\n")
    doc_esc = anti_rot.sync_anchors_from_payload(
        {"hook_event_name": "Stop", "session_id": "cl-esc", "cwd": str(p_alpha), "transcript_path": str(tf_esc)},
        env={}, state_dir=state, home=home,
    )
    assert doc_esc is not None and doc_esc["metrics"]["compaction_count"] == 0
    assert doc_esc["metrics"]["waterline"] == "green"
