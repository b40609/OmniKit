"""工作包 2 回歸測試：Phase 3 papercut.py、Uber×Anthropic skill_eval.py 漏斗與 Skill Linter 0 軟警告。"""
from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
EVAL_SCRIPTS = ROOT / "engine" / "skills" / "omnikit-eval" / "scripts"
for p in (str(SCRIPTS), str(EVAL_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import doctor
import done_check
import papercut
import routing_compiler
import skill_eval
import validate

# ---------- 1. Skill Linter 0 硬錯、0 軟警告與 omnikit-setup 分流 ----------

def test_repo_skills_zero_errors_and_zero_soft_warnings():
    skills_root = ROOT / "engine" / "skills"
    limit = validate.skill_body_limit(ROOT / "data")
    errs, warns = validate.check_skills(
        skills_root,
        body_max_bytes=limit,
        require_codex_manual_policy=True,
    )
    assert errs == []
    assert warns == []

    # omnikit-setup 已分流至 references/advanced.md，主檔體積低於 12,000 B
    setup_md = skills_root / "omnikit-setup" / "SKILL.md"
    setup_adv = skills_root / "omnikit-setup" / "references" / "advanced.md"
    assert setup_adv.is_file() and setup_adv.stat().st_size > 2000
    assert setup_md.stat().st_size < 12000

    # omnikit-eval 已涵蓋 skill_eval.py 與 papercut.py 漏斗並具錯誤恢復表
    eval_text = (skills_root / "omnikit-eval" / "SKILL.md").read_text(encoding="utf-8")
    assert "skill_eval.py" in eval_text
    assert "papercut.py" in eval_text
    assert "## 錯誤恢復" in eval_text


# ---------- 2. Phase 3 papercut.py 四道護欄、跨三家捕獲、接線與回歸重開 ----------

def test_papercut_guards_lifecycle_and_cross_provider_capture(tmp_path: Path):
    t0 = datetime(2026, 12, 3, 4, 0, 0, tzinfo=UTC)
    st = tmp_path / "state"

    # 非 OmniKit surface 拒收
    rej = papercut.record_papercut(st, surface="project:demo", summary="業務按鈕異常", now=t0)
    assert rej["ok"] is False and rej["rejected_reason"] == "invalid_surface"

    # 24 小時上限（20 筆不同 session 新指紋；第 21 筆遭配額攔截）
    st_q = tmp_path / "state-24h"
    for i in range(papercut.MAX_NEW_PER_24H):
        r = papercut.record_papercut(
            st_q,
            surface="script:validate.py",
            summary=f"獨特邊界案例-{i}-alpha",
            signal="manual",
            session_id=f"sess-{i}",
            now=t0 + timedelta(minutes=i),
        )
        assert r["ok"] is True
    over = papercut.record_papercut(
        st_q,
        surface="script:validate.py",
        summary="第 21 筆超額獨特案例",
        signal="manual",
        session_id="sess-over",
        now=t0 + timedelta(hours=1),
    )
    assert over["ok"] is False and over["rejected_reason"] == "quota_exceeded"

    # Codex 與 Antigravity 對話紀錄被動確定性捕獲
    codex_tr = tmp_path / "codex.jsonl"
    codex_tr.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in [
            {"type": "session_meta", "payload": {"id": "cx-1"}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "shell_command", "call_id": "c1",
                                                  "arguments": json.dumps({"command": "uv run engine/scripts/mem.py recall --badflag"})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1",
                                                  "output": "error: unrecognized arguments: --badflag"}},
        ]) + "\n",
        encoding="utf-8",
    )
    cx_got = papercut.capture_from_stop(
        {"session_id": "cx-1", "transcript_path": str(codex_tr)},
        env={"OMNIKIT_STATE_DIR": str(st)},
        now=t0,
    )
    assert len(cx_got) == 1
    pc_id = cx_got[0]["item"]["id"]
    assert cx_got[0]["item"]["surface"] == "script:mem.py"
    assert cx_got[0]["item"]["status"] == "ready_for_triage"

    # Antigravity 對話紀錄捕獲（skill_eval 閘門腳本需真崩潰或 argparse 錯誤才記，避免把正常 exit 2 停損當翻車）
    agy_tr = tmp_path / "agy.jsonl"
    agy_tr.write_text(
        json.dumps({
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "content": "完成",
            "tool_calls": [{
                "name": "run_command",
                "args": {"CommandLine": "uv run engine/skills/omnikit-eval/scripts/skill_eval.py l0 --bad-opt"},
                "is_error": True,
                "error": "error: unrecognized arguments: --bad-opt",
            }],
        }, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    agy_got = papercut.capture_from_stop(
        {"hookEventName": "Stop", "conversationId": "ag-1", "transcriptPath": str(agy_tr)},
        env={"OMNIKIT_STATE_DIR": str(st)},
        now=t0,
    )
    assert len(agy_got) == 1 and agy_got[0]["item"]["surface"] == "skill:omnikit-eval"

    # 防誤報回歸（含 R1 B1）：別的專案 scripts/run.py、scripts/setup.py、fs_guard 包業務 pytest 失敗、閘門正常非零退出、git grep 與使用者拒跑皆必 0 誤報
    assert papercut._infer_omnikit_surface('uv run "C:\\OmniKit\\engine\\scripts\\dispatch.py" brief --task verify') == (
        "script:dispatch.py",
        "dispatch.py brief",
    )
    assert papercut._infer_omnikit_surface("python scripts/run.py --port 8080") is None
    assert papercut._infer_omnikit_surface("python scripts/setup.py install", cwd="C:\\Users\\demo\\other-app") is None
    assert papercut._infer_omnikit_surface("uv run engine/scripts/custom_app_only.py") is None
    assert papercut._infer_omnikit_surface("python myomnikit/scripts/run.py") is None
    assert papercut._infer_omnikit_surface("cd ../shop && python scripts/run.py", cwd="C:\\Users\\demo\\OmniKit") is None
    assert papercut._infer_omnikit_surface("uv run engine/scripts/build.py", cwd="C:\\Users\\demo\\game-engine") is None
    assert papercut._infer_omnikit_surface("uv run scripts/setup.py scan", cwd="C:\\Users\\demo\\.claude\\skills\\omnikit-setup") == (
        "skill:omnikit-setup",
        "setup.py scan",
    )
    fp_tr = tmp_path / "fp_noise.jsonl"
    fp_tr.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in [
            {"type": "assistant", "cwd": "C:\\work\\my-webapp", "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "python scripts/run.py --port 8080"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "is_error": True, "content": "Traceback (most recent call last):\nRuntimeError: port busy"}]}},
            {"type": "assistant", "cwd": "C:\\work\\my-webapp", "message": {"content": [{"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": "python scripts/setup.py install"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b2", "is_error": True, "content": "Command exited with code 1"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b3", "name": "Bash", "input": {"command": "uv run engine/scripts/fs_guard.py run --watch . -- pytest tests/"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b3", "is_error": True, "content": "FAILED tests/test_app.py - 3 failed\nCommand exited with code 1"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b4", "name": "Bash", "input": {"command": "uv run engine/scripts/fs_guard.py run --watch . -- python app.py"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b4", "is_error": True, "content": "Traceback (most recent call last):\n  File \"app.py\", line 1\nValueError: app bug"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b5", "name": "Bash", "input": {"command": "uv run engine/scripts/validate.py"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b5", "is_error": True, "content": "名冊驗證失敗：1 個錯誤\nCommand exited with code 1"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b6", "name": "Bash", "input": {"command": "uv run engine/skills/omnikit-eval/scripts/skill_eval.py budget-check --planned-runs 30"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b6", "is_error": True, "content": "額度停損閘 [阻斷]\nCommand exited with code 2"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b7", "name": "Bash", "input": {"command": "uv run engine/scripts/dispatch.py brief --task verify --author-class gemini --work w1 --track"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b7", "is_error": True, "content": "【審查斷路器觸發】工作包「w1」已累計 3 輪審查（硬上限 3 輪）：禁止自動派發第 4 輪審查！"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "b8", "name": "Bash", "input": {"command": "uv run engine/skills/omnikit-dispatch/scripts/run.py brief --task verify --author-class gemini --track"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b8", "is_error": True, "content": "【審查斷路器防繞過】專案「OmniKit」已有達上限之審查工作包（w1：3/3 輪），禁止省略 --work 繞過 3 輪斷路器！"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "n1", "name": "Bash", "input": {"command": "git grep -n ValueError engine/scripts/status.py"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "n1", "is_error": False, "content": "engine/scripts/status.py:120: except ValueError:"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "n2", "name": "Bash", "input": {"command": "uv run engine/skills/omnikit-research/scripts/sweep.py channels"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "n2", "is_error": True, "content": "The user doesn't want to proceed with this tool use."}]}},
        ]) + "\n",
        encoding="utf-8",
    )
    st_fp = tmp_path / "state-fp"
    assert papercut.capture_from_stop(
        {"session_id": "fp-1", "transcript_path": str(fp_tr)},
        env={"OMNIKIT_STATE_DIR": str(st_fp)},
        now=t0,
    ) == []

    # 但 fs_guard.py / validate.py 自身發生 Traceback 真崩潰時仍須精準捕獲
    crash_tr = tmp_path / "real_crash.jsonl"
    crash_tr.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "fg1", "name": "Bash", "input": {"command": "uv run engine/scripts/fs_guard.py run --watch . -- echo hi"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "fg1", "is_error": True, "content": "Traceback (most recent call last):\n  File \"engine/scripts/fs_guard.py\", line 99\nKeyError: 'bad'"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "v1", "name": "Bash", "input": {"command": "uv run engine/scripts/validate.py"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "v1", "is_error": True, "content": "Traceback (most recent call last):\n  File \"engine/scripts/validate.py\", line 10\nAttributeError: boom"}]}},
        ]) + "\n",
        encoding="utf-8",
    )
    st_crash = tmp_path / "state-crash"
    crash_got = papercut.capture_from_stop(
        {"session_id": "cr-1", "transcript_path": str(crash_tr)},
        env={"OMNIKIT_STATE_DIR": str(st_crash)},
        now=t0,
    )
    assert {r["item"]["surface"] for r in crash_got} == {"script:fs_guard.py", "script:validate.py"}

    # dispatch.py 跨程序鎖逾時等真實環境錯仍照記（僅排除第 4 輪審查斷路器硬攔截）
    dlock_tr = tmp_path / "dispatch_lock_err.jsonl"
    dlock_tr.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "d1", "name": "Bash", "input": {"command": "uv run engine/scripts/dispatch.py brief --task verify --work w2 --track"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "d1", "is_error": True, "content": "【審查斷路器】取得跨程序鎖定檔逾時，為防併發競態已拒絕放行，請稍後重試"}]}},
        ]) + "\n",
        encoding="utf-8",
    )
    st_dlock = tmp_path / "state-dlock"
    dlock_got = papercut.capture_from_stop(
        {"session_id": "dl-1", "transcript_path": str(dlock_tr)},
        env={"OMNIKIT_STATE_DIR": str(st_dlock)},
        now=t0,
    )
    assert len(dlock_got) == 1 and dlock_got[0]["item"]["surface"] == "script:dispatch.py"

    # 鎖逾時 fail-closed（絕不無鎖寫入覆蓋狀態）
    st_lock = tmp_path / "state-lock"
    lock_file = papercut.harness_dir(st_lock) / ".papercuts.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text("99999\n", encoding="utf-8")
    with papercut._state_lock(st_lock, timeout_sec=0.05) as got_lock:
        assert got_lock is False
    lock_file.unlink()

    # done_check.handle 結尾被動觸發（絕不改動 done_check 放行結果）
    st_dc = tmp_path / "state-dc"
    out_dc = done_check.handle(
        {"hook_event_name": "Stop", "session_id": "cx-dc", "transcript_path": str(codex_tr), "last_assistant_message": "【進行中】仍在排查"},
        env={"OMNIKIT_DONE_CHECK": "block", "OMNIKIT_STATE_DIR": str(st_dc)},
    )
    assert out_dc is None
    assert len(papercut.list_papercuts(st_dc)) == 1

    # doctor.check_papercuts 與 routing_compiler.digest 連動（含 regression_reopened 升級 WARN）
    res_ok = papercut.resolve_papercut(st, pc_id, commit="abcdef1", now=t0 + timedelta(minutes=10))
    assert res_ok["ok"] is True
    reopen = papercut.capture_from_stop(
        {"session_id": "cx-2", "transcript_path": str(codex_tr)},
        env={"OMNIKIT_STATE_DIR": str(st)},
        now=t0 + timedelta(minutes=20),
    )
    assert reopen[0]["action"] == "reopened"
    assert reopen[0]["item"]["status"] == "regression_reopened"

    doc_rows = doctor.check_papercuts(st)
    assert len(doc_rows) == 1 and doc_rows[0]["status"] == doctor.WARN and pc_id in doc_rows[0]["detail"]

    diff = routing_compiler.digest(st, ROOT / "data", mine={}, days=7, now=t0 + timedelta(hours=1))
    kinds = {it["kind"] for it in diff["items"]}
    assert "papercut_reopened" in kinds

    # 純唯讀保證：doctor.check_papercuts 與 summarize(readonly=True) 面對逾 30 天 open 項目絕不改寫狀態檔
    st_ro = tmp_path / "state-ro"
    papercut.record_papercut(st_ro, surface="rule:baseline", summary="逾 30 天待過期項", signal="manual", session_id="ro1", now=t0)
    raw_before = papercut.state_path(st_ro).read_bytes()
    ro_sum = papercut.summarize(st_ro, now=t0 + timedelta(days=35), readonly=True)
    assert ro_sum["by_status"].get("expired") == 1
    assert papercut.state_path(st_ro).read_bytes() == raw_before
    _ = doctor.check_papercuts(st_ro)
    assert papercut.state_path(st_ro).read_bytes() == raw_before


# ---------- 3. skill_eval.py Uber×Anthropic 漏斗、校準閘、額度停損閘與官方消融 ----------

def test_skill_eval_funnel_calibration_budget_and_ablation_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 1. papercut -> promote -> skill_eval calibrate (dry-run) -> ablation (dry-run) 串接
    st = tmp_path / "state"
    t0 = datetime(2026, 12, 3, 5, 0, 0, tzinfo=UTC)
    rec = papercut.record_papercut(
        st,
        surface="skill:omnikit-verify",
        summary="驗收報告漏抓無條件 test.skip 假綠燈",
        signal="manual",
        repro="launcher.test.cjs line 10 test.skip",
        session_id="s-eval",
        now=t0,
    )
    assert rec["ok"] is True
    pc_id = rec["item"]["id"]

    suite = tmp_path / "omnikit-verify-suite"
    prom = papercut.promote_papercut(st, pc_id, out_dir=suite / "evals", skill="omnikit-verify", fmt="claude-eval", now=t0)
    assert prom["ok"] is True
    case_name = prom["case_name"]
    assert (suite / "evals" / case_name / "prompt.md").is_file()
    assert (suite / "evals" / case_name / "graders" / "papercut-regression-check.md").is_file()
    assert (suite / "evals" / case_name / "graders" / "skill-fired.md").is_file()

    # 校準閘：嚴格過濾 100% 與環境錯，僅放行 40%-90%（或明確授權之零錯 papercut）
    report_path = tmp_path / "bare.json"
    report_path.write_text(json.dumps({
        "cases": [
            {"name": "easy-3line", "arms": {"without": [{"passed": True}, {"passed": True}, {"passed": True}]}},
            {"name": "broken-win", "arms": {"without": [{"passed": False, "error": "Windows sandbox not supported"}]}},
            {"name": case_name, "tags": ["papercut"], "arms": {"without": [{"passed": True}, {"passed": False}, {"passed": True}]}},
        ]
    }), encoding="utf-8")

    cal = skill_eval.run_calibration(suite, from_result=report_path)
    assert cal["kept_cases"] == [case_name]
    assert {d["name"]: d["decision"] for d in cal["dropped"]} == {
        "easy-3line": "drop_too_easy",
        "broken-win": "drop_env_error",
    }

    # 空校準檔必阻斷 ablation
    empty_cal = tmp_path / "empty-cal.json"
    empty_cal.write_text(json.dumps({"kept_cases": []}), encoding="utf-8")
    blocked_empty = skill_eval.run_ablation(suite, calibration_path=empty_cal, dry_run=True)
    assert blocked_empty["ok"] is False and blocked_empty["blocked_by"] == "calibration_gate_empty"

    # 通過校準但超過單帳號週額度 10% 停損閘必阻斷
    cal_file = tmp_path / "cal.json"
    cal_file.write_text(json.dumps(cal), encoding="utf-8")
    blocked_quota = skill_eval.run_ablation(
        suite, calibration_path=cal_file, runs=15, est_pct_per_run=0.5, max_weekly_pct=10.0, dry_run=True,
    )
    assert blocked_quota["ok"] is False and blocked_quota["blocked_by"] == "quota_stop_loss"

    # 正常 dry-run 通過雙閘，組出官方 claude plugin eval --ablation with-without + 記憶隔離環境
    monkeypatch.setattr(
        skill_eval,
        "check_quota_budget",
        lambda **kw: {"ok": True, "planned_runs": kw["planned_runs"], "estimated_weekly_pct": 3.0, "max_weekly_pct": 10.0, "max_cost_usd": kw["max_cost_usd"], "blocked_reasons": []},
    )
    ok_ab = skill_eval.run_ablation(suite, calibration_path=cal_file, runs=3, max_cost_usd=0.35, dry_run=True)
    assert ok_ab["ok"] is True
    assert ok_ab["kept_cases"] == [case_name]
    assert "--ablation" in ok_ab["command"] and "with-without" in ok_ab["command"]
    assert "--no-publish" in ok_ab["command"]
    assert ok_ab["isolated_env"]["OMNIKIT_BLIND"] == "1"
    assert ok_ab["isolated_env"]["OMNIKIT_MEM"] == "off"

    # Windows 上 build_claude_eval_cmd 自動過濾 Bash/PowerShell 防沙盒全掛
    cmd_tools = skill_eval.build_claude_eval_cmd(
        claude_bin="claude",
        target_dir=suite,
        ablation="with-without",
        runs=1,
        allow_tools=["Read", "Glob", "Bash", "PowerShell"],
    )
    if os.name == "nt":
        assert "Bash" not in cmd_tools and "PowerShell" not in cmd_tools
    assert "Read" in cmd_tools and "Glob" in cmd_tools

    # CLI argparse 回歸（防 Python 3.14 % 格式化崩潰）與無效參數／損毀或非物件 JSON 防護
    monkeypatch.undo()
    assert skill_eval.main(["l0", "ok", "--json"]) == 0
    assert papercut.main(["--state-dir", str(st), "summary", "--json"]) == 0
    bad_budget = skill_eval.check_quota_budget(planned_runs=1, max_weekly_pct=0.0, quota_snapshot={"remaining_pct": 80.0})
    assert bad_budget["ok"] is False
    bad_json = tmp_path / "broken.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    assert skill_eval.run_calibration(suite, from_result=bad_json)["ok"] is False
    assert skill_eval.run_ablation(suite, calibration_path=bad_json, dry_run=True)["ok"] is False
    arr_json = tmp_path / "array.json"
    arr_json.write_text("[1, 2, 3]", encoding="utf-8")
    assert skill_eval.run_calibration(suite, from_result=arr_json)["ok"] is False
    assert skill_eval.run_ablation(suite, calibration_path=arr_json, dry_run=True)["ok"] is False

    # 部分環境錯誤掩護 100% 過易題（2 passed + 1 timeout -> 有效通過率 100% > 90%）必須淘汰
    masked_cal = skill_eval.evaluate_calibration_report({
        "cases": [{
            "name": "masked-too-easy",
            "arms": {"without": [
                {"passed": True},
                {"passed": True},
                {"passed": False, "error": "sandbox timed out"},
            ]},
        }]
    })
    assert masked_cal["kept_cases"] == []
    assert masked_cal["dropped"][0]["decision"] == "drop_too_easy"

    # 多題真子集消融改用暫存 staged 目錄（避開 claude plugin eval --case 不支援 {a,b} 缺陷）且缺失考題 fail-closed
    multi_suite = tmp_path / "multi-skill"
    multi_suite.mkdir(parents=True)
    (multi_suite / "SKILL.md").write_text("---\nname: multi-skill\ndescription: demo\n---\n# Demo\n", encoding="utf-8")
    _suite(multi_suite, "case-a", "case-b", "case-c")
    subset_cal = tmp_path / "subset-cal.json"
    subset_cal.write_text(json.dumps({"kept_cases": ["case-a", "case-b"]}), encoding="utf-8")
    seen_staged: dict[str, list[str]] = {}

    def fake_runner(cmd, **kw):
        tdir = Path(cmd[-1])
        seen_staged["cases"] = sorted(p.name for p in (tdir / "evals").iterdir() if p.is_dir())
        seen_staged["has_skill_md"] = [(tdir / "SKILL.md").is_file()]
        out_idx = cmd.index("--json") + 1
        report = {"partial": False, "cases": [_case("case-a"), _case("case-b")]}
        Path(cmd[out_idx]).write_text(json.dumps(report), encoding="utf-8")
        class _P:
            returncode = 0
            stderr = ""
        return _P()

    monkeypatch.setattr(
        skill_eval,
        "check_quota_budget",
        lambda **kw: {"ok": True, "planned_runs": kw["planned_runs"], "estimated_weekly_pct": 2.0, "max_weekly_pct": 10.0, "max_cost_usd": kw["max_cost_usd"], "blocked_reasons": []},
    )
    multi_res = skill_eval.run_ablation(multi_suite, calibration_path=subset_cal, runs=1, runner=fake_runner)
    assert multi_res["ok"] is True
    assert multi_res["staged_subset"] is True
    assert seen_staged["cases"] == ["case-a", "case-b"]
    assert seen_staged["has_skill_md"] == [True]
    missing_cal = tmp_path / "missing-cal.json"
    missing_cal.write_text(json.dumps({"kept_cases": ["case-a", "nonexistent-case"]}), encoding="utf-8")
    miss_res = skill_eval.run_ablation(multi_suite, calibration_path=missing_cal, runs=1, dry_run=True)
    assert miss_res["ok"] is False and miss_res["blocked_by"] == "missing_kept_cases"

    # 空 evals 目錄配多題校準檔必 fail-closed（不可回退跑整個原目錄）
    empty_suite = tmp_path / "empty-skill"
    empty_suite.mkdir(parents=True)
    empty_suite_res = skill_eval.run_ablation(empty_suite, calibration_path=subset_cal, runs=1, dry_run=True)
    assert empty_suite_res["ok"] is False and empty_suite_res["blocked_by"] == "missing_kept_cases"

    # resolve_state_dir 與 done_check 一致：局部 env 缺省時退讀行程 OMNIKIT_STATE_DIR
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(tmp_path / "proc-state"))
    assert papercut.resolve_state_dir(env={"OMNIKIT_DONE_CHECK": "block"}) == tmp_path / "proc-state"


# ---------- 評測證據完整性：經過正式 runner、事前題單與 CLI 結果檔 ----------


def _trial(passed, *, plugin=False):
    graders = [{"name": "answer", "passed": passed, "scored": True}]
    if plugin:
        graders.append({"name": "skill-fired", "passed": True, "withOnly": True, "scored": False})
    return {"passed": passed, "graders": graders, "score": int(passed)}


def _case(name="a", on=True, off=False):
    return {"name": name, "graders": [{"name": "answer", "type": "llm"},
                                     {"name": "skill-fired", "type": "tool_used", "config": {"tool": "Skill"}}],
            "arms": {"with": [_trial(on, plugin=True)], "without": [_trial(off)]}}


def _suite(root, *names):
    for name in names:
        case = root / "evals" / name
        (case / "graders").mkdir(parents=True)
        (case / "prompt.md").write_text("example", encoding="utf-8")
        (case / "graders/answer.md").write_text("---\ntype: llm\n---\nCheck answer", encoding="utf-8")
        (case / "graders/skill-fired.md").write_text("---\ntype: tool_used\ntool: Skill\n---\n", encoding="utf-8")
    return root


def _runner(report, code=0):
    def run(cmd, **kwargs):
        from subprocess import CompletedProcess

        assert kwargs["env"]["OMNIKIT_BLIND"] == "1"
        assert "--no-publish" in cmd
        Path(cmd[cmd.index("--json") + 1]).write_text(json.dumps(report), encoding="utf-8")
        return CompletedProcess(cmd, code, stderr="example diagnostic")
    return run


def _ablate(root, report, code=0, runs=1):
    return skill_eval.run_ablation(
        root, runs=runs, allow_uncalibrated=True, quota_snapshot={"remaining_pct": 90},
        runner=_runner(report, code),
    )


@pytest.mark.parametrize("fault", [
    "cost", "missing", "environment", "unrelated", "asymmetric", "string", "skipped", "exit", "wrong",
    "partial", "duplicate", "empty", "missing-grade", "bad-grade", "aborted", "extra", "both-short",
    "null-run", "null-grade", "both-missing-grade", "error-on-pass", "exit2", "bad-partial",
])
def test_ablation_rejects_unusable_evidence(tmp_path, fault):
    case = _case()
    report = {"partial": False, "cases": [case]}
    on, off = case["arms"]["with"][0], case["arms"]["without"][0]
    code = 0
    if fault == "cost":
        code = 2
        report.update(partial=True, partialReason="cost_ceiling", costUsd=0.51)
        case["arms"]["without"] = []
    elif fault == "missing":
        del case["arms"]["without"]
    elif fault == "environment":
        off["error"] = "quota reached"
    elif fault == "unrelated":
        on["graders"][1]["name"] = "format"
    elif fault == "asymmetric":
        case["arms"]["with"].append(_trial(False, plugin=True))
    elif fault == "string":
        on["passed"] = "false"
    elif fault == "skipped":
        off["skippedPaidGraders"] = True
    elif fault == "exit":
        code = 1  # with 全對，無門檻失敗可解釋退出碼
    elif fault == "wrong":
        case["name"] = "b"
    elif fault == "partial":
        report["partial"] = True
    elif fault == "duplicate":
        report["cases"].append(_case())
    elif fault == "empty":
        report["cases"] = []
    elif fault == "missing-grade":
        off["graders"] = []
    elif fault == "bad-grade":
        on["graders"][1]["passed"] = "false"
    elif fault == "aborted":
        off["aborted"] = {"reason": "mock budget"}
    elif fault == "extra":
        report["cases"].append(_case("b"))
    elif fault == "null-run":
        case["arms"]["without"] = [None]
    elif fault == "null-grade":
        on["graders"].append(None)
    elif fault == "both-missing-grade":
        on["graders"].pop(0)
        off["graders"] = []
    elif fault == "error-on-pass":
        on["error"] = "timeout"
    elif fault == "exit2":
        code = 2
    elif fault == "bad-partial":
        report["partial"] = "false"

    result = _ablate(_suite(tmp_path, "a"), report, code, runs=2 if fault == "both-short" else 1)
    assert result["ok"] is False, (fault, result.get("verdict"), result.get("l2_ablation"))
    assert result["result_received"] is True and result["exit_code"] == code
    assert result["comparable"] is False and result["positive_lift"] is None
    assert result["verdict"] == "insufficient_evidence" and result["issues"]
    assert result["l2_ablation"]["mean_delta"] is None
    assert set(result["expected_runs"]) == {"a"}
    if fault == "cost":
        assert result["partial_reason"] == "cost_ceiling" and result["cost_usd"] == 0.51
        assert result["actual_runs"]["a"] == {"with": 1, "without": 0}


@pytest.mark.parametrize("on, off, code, effect, delta", [
    (True, False, 0, "uplift", 1), (True, True, 0, "flat", 0), (False, True, 1, "regression", -1),
])
def test_ablation_distinguishes_complete_results(tmp_path, on, off, code, effect, delta):
    result = _ablate(_suite(tmp_path, "a"), {"partial": False, "cases": [_case("a", on, off)]}, code)
    assert result["ok"] and result["comparable"] and result["result_received"]
    assert result["effect"] == effect and result["positive_lift"] is (delta > 0)
    assert result["l2_ablation"]["mean_delta"] == delta
    assert (result["verdict"] == "keep_skill") is (delta > 0)


def test_ablation_checks_original_plan_independent_of_order(tmp_path):
    suite = _suite(tmp_path, "a", "b")
    report = {"partial": False, "cases": [_case("b"), _case("a")]}
    assert _ablate(suite, report)["verdict"] == "keep_skill"
    report["cases"][1] = _case("b")
    assert not _ablate(suite, report)["ok"]
    report["cases"].pop()
    assert not _ablate(suite, report)["ok"]
    cal = tmp_path / "cal.json"
    for invalid in ({"kept_cases": ["a", "a"]}, {"kept_cases": "a"}, {"kept_cases": ["a"], "ok": False}):
        cal.write_text(json.dumps(invalid), encoding="utf-8")
        assert not skill_eval.run_ablation(suite, calibration_path=cal, dry_run=True)["ok"]


def test_calibration_distinguishes_isolated_single_from_truncated_pair(tmp_path):
    baseline = [_trial(True), _trial(False), _trial(True)]
    report = {"partial": False, "suite": {"ablation": "none", "plugins": []},
              "cases": [{"name": "a", "graders": [{"name": "answer", "type": "llm"}],
                         "arms": {"with": baseline}}]}
    src = tmp_path / "raw.json"

    def replay():
        src.write_text(json.dumps(report), encoding="utf-8")
        return skill_eval.run_calibration(tmp_path, from_result=src)

    assert replay()["kept_cases"] == ["a"]
    report["suite"]["plugins"] = [{"name": "example"}]
    assert replay()["kept_cases"] == []
    report["suite"]["ablation"] = "with-without"
    assert replay()["kept_cases"] == []
    report["cases"][0]["arms"]["without"] = []
    assert replay()["kept_cases"] == []
    del report["suite"]
    assert replay()["kept_cases"] == []
    del report["cases"][0]["arms"]["without"]
    assert replay()["kept_cases"] == []


@pytest.mark.parametrize("fault", ["cost", "name", "short", "skipped", "bad-bool", "duplicate", "exit", "partial"])
def test_live_calibration_rejects_incomplete_results(tmp_path, fault):
    runs = [_trial(True), _trial(False), _trial(True)]
    report = {"partial": False, "cases": [{"name": "a", "arms": {"with": runs}}]}
    code = 1
    if fault == "cost":
        report.update(partial=True, partialReason="cost_ceiling")
        code = 2
    elif fault == "name":
        report["cases"][0]["name"] = "wrong"
    elif fault == "short":
        runs.pop()
    elif fault == "skipped":
        runs[1]["skippedPaidGraders"] = True
    elif fault == "bad-bool":
        runs[1]["passed"] = 0
    elif fault == "duplicate":
        report["cases"] *= 2
    elif fault == "exit":
        code = 2
    elif fault == "partial":
        report["partial"] = True
    suite = _suite(tmp_path, "a")
    for trial in runs:
        trial["graders"].append({"name": "skill-fired", "passed": True})
    result = skill_eval.run_calibration(suite, runner=_runner(report, code), quota_snapshot={"remaining_pct": 90})
    assert not result["ok"] and not result["ready_for_ablation"] and not result["kept_cases"]
    assert result["issues"] and result["exit_code"] == code


def test_bare_calibration_binds_case_content(tmp_path):
    suite = _suite(tmp_path, "folder")
    prompt = suite / "evals/folder/prompt.md"
    prompt.write_text("---\nname: example\n---\noriginal", encoding="utf-8")
    trials = [_trial(True), _trial(False), _trial(True)]
    for trial in trials:
        trial["graders"].append({"name": "skill-fired", "passed": True})
    report = {"partial": False, "cases": [{"name": "example", "arms": {"with": trials, "without": []}}]}
    quota = {"remaining_pct": 90}
    result = skill_eval.run_calibration(suite, runner=_runner(report, 1), quota_snapshot=quota)
    assert result["ok"] and result["kept_cases"] == ["example"]
    assert result["expected_runs"]["example"] == {"with": 3}
    cal = tmp_path / "cal.json"
    cal.write_text(json.dumps(result), encoding="utf-8")
    assert skill_eval.run_ablation(suite, calibration_path=cal, dry_run=True, quota_snapshot=quota)["ok"]
    prompt.write_text("---\nname: example\n---\nchanged", encoding="utf-8")
    blocked = skill_eval.run_ablation(suite, calibration_path=cal, dry_run=True, quota_snapshot=quota)
    assert blocked["blocked_by"] == "changed_cases"
    _suite(tmp_path, "example")
    assert skill_eval.run_calibration(suite, dry_run=True)["blocked_by"] == "invalid_plan"


def test_no_trigger_no_recommendation(tmp_path):
    suite = _suite(tmp_path, "a")
    grader = suite / "evals/a/graders/skill-fired.md"
    grader.write_text("---\ntype: llm\narm: with-only\n---\nCheck formatting", encoding="utf-8")
    case = _case()
    case["graders"][1] = {"name": "skill-fired", "type": "llm", "arm": "with-only"}
    report = {"partial": False, "cases": [case]}
    result = _ablate(suite, report)
    assert result["comparable"] and result["positive_lift"]
    assert result["l1_trigger"]["skill_fired_rate"] is None
    assert result["verdict"] == "trigger_unconfirmed"
    case["runsPerCase"] = 1
    assert skill_eval.summarize_ablation_result(report)["verdict"] == "insufficient_evidence"


def test_calibration_cli_failed_replay_replaces_stale_success(tmp_path):
    src, out = tmp_path / "source.json", tmp_path / "cal.json"
    out.write_text('{"ok":true, "kept_cases":["a"]}', encoding="utf-8")
    args = ["calibrate", str(tmp_path), "--from-result", str(src), "--out", str(out), "--json"]
    for data in ("{", "[]", '{"partial":true,"cases":[]}'):
        src.write_text(data, encoding="utf-8")
        assert skill_eval.main(args) == 2
        result = json.loads(out.read_text(encoding="utf-8"))
        assert not result["ok"] and not result.get("kept_cases")
        assert result["result_received"] is data.startswith('{"partial"')


def test_ablation_unreadable_result(tmp_path):
    from subprocess import CompletedProcess

    def broken(cmd, **kwargs):
        Path(cmd[cmd.index("--json") + 1]).write_text("invalid", encoding="utf-8")
        return CompletedProcess(cmd, 2)

    result = skill_eval.run_ablation(_suite(tmp_path, "a"), allow_uncalibrated=True,
                                      quota_snapshot={"remaining_pct": 90}, runner=broken)
    assert result["exit_code"] == 2 and not result["result_received"]
    assert not result["comparable"] and result["positive_lift"] is None


@pytest.mark.parametrize("fault", [
    "missing-delta", "bad-delta", "invalid-score", "invalid-aggregate", "wrong-delta",
    "wrong-baseline", "wrong-mean", "missing-score", "valid",
])
def test_versioned_cli_evidence(tmp_path, fault):
    # 用既有 CLI 原檔驗證可比較旗標，報告的 delta 是分數差，不能直接當成通過率差。
    path = ROOT / "data/evals/2026-12-09-text-rule-debt-audit/results/v2/E2-ablation.raw.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    case = report["cases"][0]
    if fault == "missing-delta":
        del case["aggregates"]["delta"]
    elif fault == "bad-delta":
        case["aggregates"]["delta"] = "0.3"
    elif fault == "invalid-score":
        case["arms"]["with"][0]["score"] = True
    elif fault == "invalid-aggregate":
        report["aggregates"]["casesPassed"] = 0
    elif fault == "wrong-delta":
        case["aggregates"]["delta"] = -0.5
    elif fault == "wrong-baseline":
        case["aggregates"]["passRateWithout"] = 0
    elif fault == "wrong-mean":
        report["aggregates"]["meanDelta"] = False
    elif fault == "missing-score":
        del case["arms"]["without"][0]["score"]
    src = tmp_path / "input.json"
    src.write_text(json.dumps(report), encoding="utf-8")
    result = skill_eval.run_calibration(tmp_path, from_result=src)
    assert result["ok"] is (fault == "valid")
    assert result["kept_cases"] == ([case["name"]] if fault == "valid" else [])


@pytest.mark.parametrize("indicator", [None, {"withOnly": True}, {"withOnly": True, "scored": False}])
def test_bare_non_scoring_indicator(tmp_path, indicator):
    root = _suite(tmp_path, "a")
    trials = [_trial(True), _trial(False), _trial(True)]
    if indicator is not None:
        for trial in trials:
            trial["graders"].append({"name": "skill-fired", "passed": False, **indicator})
    report = {"partial": False, "cases": [{"name": "a", "arms": {"with": trials}}]}
    cal = skill_eval.run_calibration(root, runner=_runner(report, 1), quota_snapshot={"remaining_pct": 90})
    assert cal["ok"] and cal["kept_cases"] == ["a"]


@pytest.mark.parametrize("bad", [{"aborted": {"reason": "cost_ceiling"}}, {"aborted": True},
                                 {"error": "  "}, {"error": False}])
def test_legacy_abort_cannot_mask_easy_case_or_use_override(bad):
    failed = {"passed": False, **bad}
    for runs in ([{"passed": True}, {"passed": True}, failed], [failed] * 3):
        cal = skill_eval.evaluate_calibration_report(
            {"cases": [{"name": "pc-example", "arms": {"without": runs}}]}, allow_papercut_zero=True,
        )
        assert not cal["ok"] and not cal["kept_cases"]


def test_bare_drops_only_case_with_environment_failure(tmp_path):
    root = _suite(tmp_path, "good", "denied")
    denied = _trial(False)
    denied["graders"][0]["evidence"] = "permission denied"
    good = [_trial(True), _trial(False), _trial(True)]
    for trial in [*good, denied]:
        trial["graders"].append({"name": "skill-fired", "passed": True})
    report = {"partial": False, "cases": [{"name": "good", "arms": {"with": good}},
                                         {"name": "denied", "arms": {"with": [denied] * 3}}]}
    cal = skill_eval.run_calibration(root, runner=_runner(report, 1), quota_snapshot={"remaining_pct": 90})
    assert cal["ok"] and cal["kept_cases"] == ["good"]
    assert cal["dropped"][0]["decision"] == "drop_env_error"


def test_offline_declared_runs_and_explicit_override(tmp_path):
    src = tmp_path / "input.json"
    case = {"name": "a", "runsPerCase": 5, "graders": [{"name": "answer", "type": "llm"}],
            "arms": {"with": [_trial(True), _trial(False), _trial(True)]}}
    report = {"partial": False, "suite": {"ablation": "none", "plugins": []}, "cases": [case]}
    src.write_text(json.dumps(report), encoding="utf-8")
    assert not skill_eval.run_calibration(tmp_path, from_result=src)["ok"]
    assert skill_eval.run_calibration(tmp_path, from_result=src, runs=3)["kept_cases"] == ["a"]
    case["runsPerCase"] = True
    src.write_text(json.dumps(report), encoding="utf-8")
    assert not skill_eval.run_calibration(tmp_path, from_result=src, runs=3)["ok"]
