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
import model_eval
import papercut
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

    # Antigravity 對話紀錄捕獲
    agy_tr = tmp_path / "agy.jsonl"
    agy_tr.write_text(
        json.dumps({
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "content": "完成",
            "tool_calls": [{
                "name": "run_command",
                "args": {"CommandLine": "uv run engine/skills/omnikit-eval/scripts/skill_eval.py l0 nope"},
                "is_error": True,
                "error": "Command exited with code 2",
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

    # 防誤報回歸＋引號包裹路徑子指令萃取：git grep 讀原始碼含 `except ValueError:` 與使用者手動拒跑工具必須 0 誤報
    assert papercut._infer_omnikit_surface('uv run "C:\\OmniKit\\engine\\scripts\\dispatch.py" brief --task verify') == (
        "script:dispatch.py",
        "dispatch.py brief",
    )
    fp_tr = tmp_path / "fp_noise.jsonl"
    fp_tr.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in [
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

    # done_check.handle 結尾被動觸發（絕不改動 done_check 放行結果）
    st_dc = tmp_path / "state-dc"
    out_dc = done_check.handle(
        {"hook_event_name": "Stop", "session_id": "cx-dc", "transcript_path": str(codex_tr), "last_assistant_message": "【進行中】仍在排查"},
        env={"OMNIKIT_DONE_CHECK": "block", "OMNIKIT_STATE_DIR": str(st_dc)},
    )
    assert out_dc is None
    assert len(papercut.list_papercuts(st_dc)) == 1

    # doctor.check_papercuts 與 model_eval.weekly_diff 連動（含 regression_reopened 升級 WARN）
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

    diff = model_eval.weekly_diff(st, ROOT / "data", mine={}, days=7, now=t0 + timedelta(hours=1))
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
    for cname in ("case-a", "case-b", "case-c"):
        cdir = multi_suite / "evals" / cname
        cdir.mkdir(parents=True)
        (cdir / "prompt.md").write_text("---\nmax_turns: 4\n---\ntest\n", encoding="utf-8")
    subset_cal = tmp_path / "subset-cal.json"
    subset_cal.write_text(json.dumps({"kept_cases": ["case-a", "case-b"]}), encoding="utf-8")
    seen_staged: dict[str, list[str]] = {}

    def fake_runner(cmd, **kw):
        tdir = Path(cmd[-1])
        seen_staged["cases"] = sorted(p.name for p in (tdir / "evals").iterdir() if p.is_dir())
        seen_staged["has_skill_md"] = [(tdir / "SKILL.md").is_file()]
        out_idx = cmd.index("--json") + 1
        Path(cmd[out_idx]).write_text(json.dumps({"cases": []}), encoding="utf-8")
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
