# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "jsonschema"]
#
# [tool.uv]
# exclude-newer = "2026-11-01T00:00:00Z"
# ///
"""Uber×Anthropic 技能評測漏斗引擎（L0 靜態 → 裸模型 40%–90% 校準閘 → L1 觸發 → L2 官方消融＋10% 額度停損閘）。

依據 D-20261203-01-uber-eval-calibration-gate 與 2026-11-29 四環自進化藍圖：
1. L0 靜態閘（0 Token）：呼叫 validate.check_skills 查格式／SKL-001..008／軟警告與常駐描述位元組；0 B 純手動技能原則上不需跑全量 LLM 消融。
2. 裸模型校準閘（Calibration Gate）：任何多臂消融前必先於「不含 skill 的隔離裸目錄」跑無技能基線，嚴格淘汰 >90%（含 100% 閱讀理解）與 0% 環境錯誤題，僅讓 40%–90% 高鑑別度題目（或經顯式確認之零環境錯誤 papercut 真實翻車題）進入多臂對照。
3. 單批額度停損閘（Budget Stop-Loss）：單批耗用預估上限 <= 單帳號週額度 10%，且自動附掛官方 `--max-cost-usd` 硬成本上限；優先建議距重置 < 48 小時之快過期帳號。
4. L1＋L2 官方消融（Claude 端預設接線 `claude plugin eval --ablation with-without`）：於強制記憶隔離環境變數（OMNIKIT_BLIND=1、OMNIKIT_EVAL_ISOLATED=1、OMNIKIT_MEM=off、OMNIKIT_PAPERCUT=off）執行，彙整 L1 觸發率（tool_used: Skill）與 L2 消融淨增益（delta、pass@1、pass@k、pass^k）。

用法：
  uv run engine/skills/omnikit-eval/scripts/skill_eval.py l0 <skill 目錄或名稱> [--json]
  uv run engine/skills/omnikit-eval/scripts/skill_eval.py budget-check --planned-runs <N> [--est-pct-per-run 0.5] [--max-weekly-pct 10.0] [--max-cost-usd 0.50] [--instance <id>] [--json]
  uv run engine/skills/omnikit-eval/scripts/skill_eval.py calibrate <eval 套件目錄> [--from-result <json>] [--runs 3] [--model sonnet] [--judge-model haiku] [--max-cost-usd 0.30] [--allow-papercut-zero] [--out <calibration.json>] [--dry-run] [--json]
  uv run engine/skills/omnikit-eval/scripts/skill_eval.py ablation <plugin 或 skill 目錄> --calibration <calibration.json> [--runs 3] [--model sonnet] [--judge-model haiku] [--max-weekly-pct 10.0] [--max-cost-usd 0.50] [--allow-uncalibrated] [--out <ablation.json>] [--dry-run] [--json]
  uv run engine/skills/omnikit-eval/scripts/skill_eval.py --selftest
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import _omnikit

ROOT = _omnikit.ROOT
SCRIPTS_DIR = ROOT / "engine" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

DEFAULT_CALIBRATION_MIN = 0.40
DEFAULT_CALIBRATION_MAX = 0.90
DEFAULT_MAX_WEEKLY_PCT = 10.0
DEFAULT_EST_PCT_PER_RUN = 0.5
DEFAULT_MIN_REMAINING_AFTER_PCT = 15.0
DEFAULT_MAX_COST_USD = 0.50

ISOLATED_EVAL_ENV: dict[str, str] = {
    "OMNIKIT_BLIND": "1",
    "OMNIKIT_EVAL_ISOLATED": "1",
    "OMNIKIT_MEM": "off",
    "OMNIKIT_PAPERCUT": "off",
    "OMNIKIT_TRIPWIRE_LOG": "off",
}

ENV_ERROR_MARKERS = (
    "sandbox",
    "permission denied",
    "not supported on windows",
    "failed to start",
    "enoent",
    "econnrefused",
    "timed out",
    "timeout",
    "quota reached",
    "rate limit",
)


def _iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def find_claude_cli(environ: dict[str, str] | None = None) -> str | None:
    env = os.environ if environ is None else environ
    path_val = env.get("PATH")
    names = ("claude.exe", "claude.cmd", "claude") if os.name == "nt" else ("claude",)
    for name in names:
        hit = shutil.which(name, path=path_val)
        if hit:
            return hit
    return None


def resolve_skill_dir(target: str, skills_root: Path | None = None) -> Path:
    p = Path(target)
    if p.is_file() and p.name == "SKILL.md":
        return p.parent
    if p.is_dir() and (p / "SKILL.md").is_file():
        return p
    base = skills_root or (ROOT / "engine" / "skills")
    cand = base / target
    if cand.is_dir() and (cand / "SKILL.md").is_file():
        return cand
    raise FileNotFoundError(f"找不到技能目錄或 SKILL.md：{target}")


# ---------- L0 靜態閘（0 Token） ----------

def run_l0_static(target: str, *, skills_root: Path | None = None, data_dir: Path | None = None) -> dict[str, Any]:
    import validate
    import yaml

    sdir = resolve_skill_dir(target, skills_root=skills_root)
    skill_md = sdir / "SKILL.md"
    raw = skill_md.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    parts = text.split("---", 2)
    fm = yaml.safe_load(parts[1]) if len(parts) >= 3 else {}
    fm = fm if isinstance(fm, dict) else {}
    desc = str(fm.get("description") or "").strip()
    manual_only = fm.get("disable-model-invocation") is True
    desc_bytes = 0 if manual_only else len(desc.encode("utf-8"))

    # 用暫存單技能目錄跑 validate.check_skills，保留完整 SKL-001..008 與軟警告
    with tempfile.TemporaryDirectory(prefix="ok-l0-") as td:
        tmp_skills = Path(td)
        dst = tmp_skills / sdir.name
        shutil.copytree(sdir, dst)
        body_limit = validate.skill_body_limit(data_dir or (ROOT / "data"))
        errs, warns = validate.check_skills(
            tmp_skills,
            body_max_bytes=body_limit,
            require_codex_manual_policy=True,
        )

    verdict = "fail" if errs else "pass"
    recommend_llm_eval = not errs and not manual_only
    advisory = (
        "有硬錯誤（SKL-001..008），須先修復靜態問題才可進入後續評測。"
        if errs
        else (
            "本技能已設為純手動（disable-model-invocation: true，常駐描述 0 B），除非改寫核心流程或出現真實翻車 papercut，原則上不需跑全量 LLM 消融。"
            if manual_only
            else "L0 靜態通過；進入 L2 消融前必先通過裸模型校準閘（40%–90%）與單批 10% 週額度停損閘。"
        )
    )
    return {
        "layer": "L0",
        "skill": sdir.name,
        "path": str(sdir),
        "verdict": verdict,
        "manual_only": manual_only,
        "startup_desc_bytes": desc_bytes,
        "body_bytes": len(raw),
        "hard_errors": errs,
        "soft_warnings": warns,
        "recommend_llm_eval": recommend_llm_eval,
        "advisory": advisory,
    }


# ---------- 單批額度停損閘（<= 單帳號週額度 10%） ----------

def check_quota_budget(
    *,
    planned_runs: int,
    est_pct_per_run: float = DEFAULT_EST_PCT_PER_RUN,
    max_weekly_pct: float = DEFAULT_MAX_WEEKLY_PCT,
    max_cost_usd: float = DEFAULT_MAX_COST_USD,
    min_remaining_after_pct: float = DEFAULT_MIN_REMAINING_AFTER_PCT,
    instance: str | None = None,
    quota_snapshot: dict[str, Any] | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """檢查本批評測是否落於單帳號週額度 10% 硬上限內，並優先推薦距重置 <48h 之快過期帳號。"""
    runs = max(0, int(planned_runs))
    est_pct = round(runs * max(0.0, float(est_pct_per_run)), 2)
    cap_pct = float(max_weekly_pct)
    max_safe_runs = int(cap_pct // est_pct_per_run) if est_pct_per_run > 0 else runs

    remaining_pct: float | None = None
    burn_hints: list[dict[str, Any]] = []
    source = "none"

    if quota_snapshot is not None:
        source = "injected"
        rem = quota_snapshot.get("remaining_pct")
        if isinstance(rem, (int, float)):
            remaining_pct = float(rem)
        burn_hints = list(quota_snapshot.get("burn_candidates") or [])
    else:
        try:
            import account_pool
            import accounts
            import dispatch as disp

            data_dir, st_default, _, folder = disp.context()
            st = state_dir or st_default
            pol = disp.policy(data_dir)
            mine = disp.personal(folder)
            rows = accounts.registry(accounts.t3_instances(), mine, accounts.load_terms(data_dir))
            doc = account_pool.load_dispatch_state(st)
            th = ((pol or {}).get("usage_signal") or {}).get("claude_weekly_threshold_pct", 80)
            cq = account_pool.claude_quotas(st, rows, mine, th, state_doc=doc)
            source = "account_pool"
            q_by_id = {q["instance"]: q for q in cq if isinstance(q, dict) and q.get("instance")}
            target_iid = instance
            if not target_iid and q_by_id:
                cands = [
                    (k, v) for k, v in q_by_id.items()
                    if isinstance(v.get("weekly_remaining_pct"), (int, float))
                ]
                if cands:
                    cands.sort(key=lambda kv: -float(kv[1]["weekly_remaining_pct"]))
                    target_iid = cands[0][0]
            if target_iid and isinstance(q_by_id.get(target_iid), dict):
                rem_val = q_by_id[target_iid].get("weekly_remaining_pct")
                if isinstance(rem_val, (int, float)):
                    remaining_pct = round(max(0.0, float(rem_val)), 2)
            bcs_map = account_pool.burn_candidates(rows, mine, cq, doc, within_hours=48)
            for drv_list in (bcs_map.values() if isinstance(bcs_map, dict) else ()):
                for b in drv_list or []:
                    burn_hints.append({
                        "instance": b.get("instance"),
                        "driver": b.get("driver"),
                        "remaining_pct": b.get("weekly_remaining_pct"),
                        "hours_left": b.get("hours_left"),
                    })
            burn_hints = burn_hints[:3]
        except Exception:  # noqa: BLE001  無本機快取時仍強制執行 10% 預估上限
            source = "offline_estimate"

    reasons: list[str] = []
    if cap_pct <= 0:
        reasons.append("max_weekly_pct 必須大於 0。")
    if est_pct_per_run < 0:
        reasons.append("est_pct_per_run 不可為負數。")
    if est_pct > cap_pct:
        reasons.append(
            f"本批預計執行 {runs} 次（估耗週額度 {est_pct:.1f}%），超過硬上限 {cap_pct:.1f}%；"
            f"請縮減至 <= {max_safe_runs} 次或拆分批次。"
        )
    if remaining_pct is not None and (remaining_pct - est_pct) < min_remaining_after_pct:
        reasons.append(
            f"目標帳號目前剩餘週額度 {remaining_pct:.1f}%，扣除預估 {est_pct:.1f}% 後將低於安全底線 {min_remaining_after_pct:.1f}%。"
        )
    if max_cost_usd <= 0:
        reasons.append("max_cost_usd 必須大於 0，嚴禁無成本上限執行。")

    return {
        "ok": not reasons,
        "planned_runs": runs,
        "est_pct_per_run": est_pct_per_run,
        "estimated_weekly_pct": est_pct,
        "max_weekly_pct": cap_pct,
        "max_safe_runs": max_safe_runs,
        "max_cost_usd": round(float(max_cost_usd), 4),
        "remaining_weekly_pct": remaining_pct,
        "quota_source": source,
        "burn_priority_candidates": burn_hints,
        "blocked_reasons": reasons,
    }


# ---------- 裸模型校準閘（40%–90% 鑑別帶） ----------

# 受測者自己回報工具被權限擋下（2026-12-09 實測：eval 子行程是 don't ask 模式，讀 cwd 以外的路徑會被拒，
# 受測者照實說「權限被拒」後被評審判 FAIL，評審說明裡沒有環境字樣，校準閘把它當成「過難」放行或淘汰）。
# 字樣取自 results/v1/*.raw.json 的真實回覆，比對前會轉小寫。
PERMISSION_DENIED_MARKERS = (
    "don't ask mode",
    "don't ask 模式",
    "（don't ask）",
    "(don't ask)",
    "權限被拒",
    "權限模式拒絕",
    "讀取被拒絕",
    "拒絕了 read",
    "拒絕了 grep",
    "拒絕了 glob",
    "permission was denied",
    "permission denied",
)


def _run_has_env_error(run_obj: dict[str, Any]) -> bool:
    """這次失敗是不是環境造成的。通過的 run 一律不算：回覆裡提到「權限被拒」也照樣答對了，
    算成環境錯誤會讓校準閘的分母少掉一次、分子沒少，有效通過率超過 100%。"""
    if run_obj.get("passed"):
        return False
    err = run_obj.get("error")
    if isinstance(err, str):
        if err.strip():
            return True
    elif err is not None and err is not False:
        return True
    for g in run_obj.get("graders") or []:
        if not isinstance(g, dict) or g.get("passed") is True:
            continue
        expl = str(g.get("explanation") or "").lower()
        if any(m in expl for m in ENV_ERROR_MARKERS):
            return True
        evidence = str(g.get("evidence") or "").lower()
        if any(m in evidence for m in PERMISSION_DENIED_MARKERS):
            return True
    return False


def _arm_pass_stats(runs: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(runs)
    if total == 0:
        raise ValueError("空組沒有通過率")
    passed_flags: list[bool] = []
    env_errors = 0
    for r in runs:
        if _run_has_env_error(r):
            env_errors += 1
        passed_flags.append(r.get("passed") is True)
    passed_n = sum(1 for x in passed_flags if x)
    return {
        "runs": total,
        "passed": passed_n,
        "pass_rate": round(passed_n / total, 4),
        "pass_at_1": 1.0 if passed_flags[0] else 0.0,
        "pass_at_k": 1.0 if any(passed_flags) else 0.0,
        "pass_all_k": 1.0 if all(passed_flags) else 0.0,
        "env_errors": env_errors,
    }


def _valid_names(names: Any) -> bool:
    return (isinstance(names, list) and all(isinstance(n, str) and n.strip() for n in names)
            and len(set(names)) == len(names))


def _valid_score(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1


def _run_issue(run: Any, arm: str, graders: dict, *, paired: bool, legacy: bool) -> str | None:
    if not isinstance(run, dict) or type(run.get("passed")) is not bool:
        return "invalid_passed"
    error = run.get("error")
    if run.get("aborted") is not None:
        return "aborted"
    if error is not None and (not isinstance(error, str) or (error and not error.strip())):
        return "invalid_error"
    if run.get("skippedPaidGraders", False) is not False:
        return "skipped_graders"
    if "score" in run and not _valid_score(run["score"]):
        return "invalid_score"
    rows = run.get("graders", [])
    if not isinstance(rows, list):
        return "invalid_graders"
    if error:
        return "run_error"
    if legacy and not graders and not rows:
        return None  # 舊版純 without 匯出只有布林通過值
    seen, scored = set(), set()
    for g in rows:
        if (not isinstance(g, dict) or type(g.get("passed")) is not bool
                or type(g.get("withOnly", False)) is not bool or type(g.get("scored", True)) is not bool
                or g.get("error") not in (None, "") or g.get("skipped", False) is not False):
            return "invalid_grader"
        if legacy and not graders and "name" not in g:
            continue
        name = g.get("name")
        if not isinstance(name, str) or not name.strip() or name in seen:
            return "invalid_grader_name"
        seen.add(name)
        if paired and "withOnly" in g and g["withOnly"] != (graders.get(name) != "score"):
            return "wrong_grader_arm"
        if g.get("scored", not g.get("withOnly", False)):
            scored.add(name)
    if legacy and not graders:
        return None
    required = {n for n, role in graders.items() if role == "score"}
    if not required or not required <= scored or not seen <= set(graders):
        return "incomplete_graders"
    # 單組依實際 scored 旗標驗分，可省略非計分的外掛指標；雙組仍須核對完整兩側。
    if paired and (seen != (set(graders) if arm == "with" else required) or scored != required):
        return "incomplete_graders"
    if "score" in run and (run["score"] == 1) != run["passed"]:
        return "inconsistent_score"
    if run["passed"] != all(g["passed"] for g in rows if g["name"] in scored):
        return "inconsistent_passed"
    if paired and _run_has_env_error(run):
        return "environment_error"
    return None


def _consistent_stats(stats: dict, expected: dict) -> bool:
    return all(type(stats[key]) in (int, float) and -1 <= stats[key] <= 1
               and math.isclose(stats[key], value, abs_tol=1e-9)
               for key, value in expected.items() if key in stats)


def _check_versioned_scores(cases: list, aggregates: dict, paired: bool) -> list[str]:
    """只在回合和評分已驗證後呼叫。官方 delta 是分數差，不能拿通過率差核對。"""
    totals = {"overallScore": 0.0, "overallPassRate": 0.0}
    if paired:
        totals["meanDelta"] = 0.0
    for case in cases:
        expected = {}
        for arm, suffix in (("with", ""), ("without", "Without")):
            if arm == "without" and not paired:
                continue
            runs = case["arms"][arm]
            if any("score" not in run for run in runs):
                return [f"{case['name']}/{arm}: missing_score"]
            expected["score" + suffix] = sum(r["score"] for r in runs) / len(runs)
            expected["passRate" + suffix] = sum(r["passed"] for r in runs) / len(runs)
        totals["overallScore"] += expected["score"]
        totals["overallPassRate"] += expected["passRate"]
        if paired:
            expected["delta"] = expected["score"] - expected["scoreWithout"]
            totals["meanDelta"] += expected["delta"]
        stats = case.get("aggregates", {})
        if not isinstance(stats, dict) or not _consistent_stats(stats, expected):
            return [f"{case['name']}: inconsistent_case_stats"]
    if not _consistent_stats(aggregates, {k: v / len(cases) for k, v in totals.items()}):
        return ["inconsistent_suite_stats"]
    return []


def _evidence(
    report: dict, *, mode: str, plan: dict | None, runs: int | None,
    exit_code: int | None, require_plan: bool = False,
) -> dict:
    """檢查整批契約。命令有 JSON、能比較、觀察到增益為三個獨立狀態。"""
    issues = []
    suite = report.get("suite", {})
    if not isinstance(suite, dict):
        issues.append("invalid_suite")
        suite = {}
    paired = mode == "with-without"
    legacy = mode == "without"
    if require_plan and (not plan or runs is None or exit_code is None):
        issues.append("missing_execution_context")
    if type(report.get("schemaVersion", 1)) is not int or report.get("schemaVersion", 1) != 1:
        issues.append("unsupported_schema")
    for key in ("costUsd", "durationSeconds"):
        if key in report and (type(report[key]) not in (int, float) or not 0 <= report[key] < float("inf")):
            issues.append(f"invalid_{key}")
    if suite.get("ablation", mode) != mode or (mode == "none" and suite.get("plugins", []) != []):
        issues.append("wrong_mode")
    if report.get("partial", False if legacy else None) is not False or report.get("partialReason"):
        issues.append("partial")
    if report.get("error") or report.get("errors") or report.get("aborted"):
        issues.append("report_error")
    cases = report.get("cases")
    if not isinstance(cases, list) or not cases:
        issues.append("no_cases")
        cases = []
    names = [c.get("name") if isinstance(c, dict) else None for c in cases]
    if not _valid_names(names) or (plan is not None and set(names) != set(plan)):
        issues.append("case_mismatch")
    aggregates = report.get("aggregates", {})
    if (not isinstance(aggregates, dict) or type(aggregates.get("casesTotal", 0)) is not int
            or aggregates.get("casesTotal", len(cases)) != len(cases)):
        issues.append("case_total_mismatch")
    actual, expected, triggers = {}, {}, {}
    passed_cases = 0
    threshold = suite.get("threshold", 1)
    if not _valid_score(threshold):
        issues.append("invalid_threshold")
        threshold = 1
    required = ("with", "without") if paired else ("without",) if legacy else ("with",)
    if plan is not None:
        expected = {name: dict.fromkeys(required, runs) for name in plan}
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("name"), str):
            continue
        name = case["name"]
        if case.get("error") or case.get("aborted") or case.get("partial", False) is not False:
            issues.append(f"{name}: case_error")
        # 官方 v1 在兩組無法比較時會省略 delta，即使兩側都有回合。
        if paired and ("schemaVersion" in report or "aggregates" in case):
            stats = case.get("aggregates")
            delta = stats.get("delta") if isinstance(stats, dict) else None
            if type(delta) not in (float, int) or not -1 <= delta <= 1:
                issues.append(f"{name}: missing_comparable_delta")
        arms = case.get("arms")
        if not isinstance(arms, dict):
            issues.append(f"{name}: invalid_arms")
            continue
        counts = {k: len(v) if isinstance(v, list) else None for k, v in arms.items()}
        actual[name] = counts
        declared = case.get("runsPerCase", 3)
        if type(declared) is not int or not 1 <= declared <= 50:
            issues.append(f"{name}: invalid_runs_per_case")
        # --runs 覆寫題目預設。離線未明示覆寫時必須採用原報告的跑次。
        count = runs if runs is not None else declared
        if legacy and runs is None and "runsPerCase" not in case:
            count = counts.get("without")
        if legacy and (count is None or (isinstance(arms.get("without"), list) and all(
                isinstance(r, dict) and r.get("error") and r.get("passed") is False for r in arms["without"]))):
            count = counts.get("without")
        planned = dict.fromkeys(required, count)
        if plan is None or name in plan:
            expected[name] = planned
        # --ablation none 可明列空 without，只有已證明裸跑時才接受。
        if mode == "none" and arms.get("without") == []:
            counts = {k: v for k, v in counts.items() if k != "without"}
        if type(count) is not int or not 1 <= count <= 50 or counts != planned:
            issues.append(f"{name}: run_count_mismatch")
            continue
        try:
            definitions = _grader_plan(case.get("graders", []))
        except (TypeError, ValueError) as exc:
            issues.append(f"{name}: {exc}")
            continue
        grading = (plan or {}).get(name, {}).get("graders", definitions)
        if definitions and definitions != grading:
            issues.append(f"{name}: grader_mismatch")
        triggers[name] = [n for n, role in grading.items() if role == "trigger"]
        scores = []
        for arm in required:
            for index, run in enumerate(arms[arm]):
                issue = _run_issue(run, arm, grading, paired=paired, legacy=legacy)
                if legacy and issue == "run_error" and run["passed"] is False:
                    continue  # 舊匯出逐題淘汰環境錯，不能污染其他完整題
                if issue:
                    issues.append(f"{name}/{arm}/{index}: {issue}")
                elif arm == "with":
                    scores.append(run.get("score", int(run["passed"])))
        if scores and sum(scores) / len(scores) >= threshold:
            passed_cases += 1
    if (isinstance(aggregates, dict) and "casesPassed" in aggregates and not legacy
            and (type(aggregates["casesPassed"]) is not int or aggregates["casesPassed"] != passed_cases)):
        issues.append("case_pass_mismatch")
    # 本機命令使用預設 threshold=1。只有 with 未達標能解釋 exit 1。
    expected_exit = int(passed_cases < len(cases))
    if exit_code is not None and (type(exit_code) is not int or threshold != 1 or exit_code != expected_exit):
        issues.append(f"unexpected_exit: {exit_code}")
    if not issues and "schemaVersion" in report:
        issues.extend(_check_versioned_scores(cases, aggregates, paired))
    plugins = suite.get("plugins")
    return {
        "ok": not issues, "result_received": True, "exit_code": exit_code, "issues": issues,
        "evaluation_mode": mode, "expected_runs": expected, "actual_runs": actual,
        "case_hashes": {n: p["sha256"] for n, p in (plan or {}).items()},
        "claude_version": report.get("claudeVersion"),
        "plugins": [{k: p.get(k) for k in ("name", "version")} for p in plugins if isinstance(p, dict)]
                   if isinstance(plugins, list) else None,
        "partial": report.get("partial", False if legacy else None), "partial_reason": report.get("partialReason"),
        "cost_usd": report.get("costUsd"), "duration_seconds": report.get("durationSeconds"),
        "trigger_graders": triggers,
        **({"blocked_by": "insufficient_evidence", "error": "、".join(issues)} if issues else {}),
    }


def _legacy_baseline(report: dict) -> bool:
    cases = report.get("cases")
    return (set(report) == {"cases"}
            and isinstance(cases, list) and bool(cases)
            and all(isinstance(c, dict) and isinstance(c.get("arms"), dict)
                    and set(c["arms"]) == {"without"} for c in cases))


def evaluate_calibration_report(
    report: dict[str, Any],
    *,
    plan: dict | None = None,
    runs: int | None = None,
    exit_code: int | None = None,
    live_bare: bool = False,
    min_rate: float = DEFAULT_CALIBRATION_MIN,
    max_rate: float = DEFAULT_CALIBRATION_MAX,
    allow_papercut_zero: bool = False,
) -> dict[str, Any]:
    """對裸模型試跑結果（claude plugin eval --json 格式）執行 40%–90% 校準閘判定。"""
    suite = report.get("suite")
    if live_bare or (isinstance(suite, dict) and suite.get("ablation") == "none" and suite.get("plugins") == []):
        mode = "none"
    elif _legacy_baseline(report):
        mode = "without"
        plan = None
    else:
        mode = "with-without"
    evidence = _evidence(report, mode=mode, plan=plan, runs=runs, exit_code=exit_code)
    cases_in = report.get("cases") if isinstance(report.get("cases"), list) else []
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []

    for c in cases_in:
        if not isinstance(c, dict):
            continue
        cname = str(c.get("name") or "")
        arms = c.get("arms") if isinstance(c.get("arms"), dict) else {}
        bare_runs = arms.get("with" if mode == "none" else "without")
        if not isinstance(bare_runs, list) or not bare_runs or any(
                not isinstance(r, dict) or type(r.get("passed")) is not bool
                or not isinstance(r.get("graders", []), list) for r in bare_runs):
            continue
        st = _arm_pass_stats(bare_runs)
        rate = st["pass_rate"]
        env_errs = st["env_errors"]
        tags = c.get("tags") if isinstance(c.get("tags"), list) else []
        is_papercut = "papercut" in tags or cname.startswith("pc-")

        row = {
            "name": cname,
            "bare_runs": st["runs"],
            "bare_passed": st["passed"],
            "bare_pass_rate": rate,
            "env_errors": env_errs,
            "is_papercut": is_papercut,
        }

        if st["runs"] == 0 or env_errs == st["runs"]:
            row["decision"] = "drop_env_error"
            row["reason"] = f"裸模型全數發生環境／沙盒錯誤（env_errors={env_errs}/{st['runs']}），0 鑑別度自動淘汰"
            dropped.append(row)
        elif env_errs > 0 and (st["runs"] - env_errs) > 0 and (st["passed"] / (st["runs"] - env_errs)) > max_rate:
            eff_rate = st["passed"] / (st["runs"] - env_errs)
            row["decision"] = "drop_too_easy"
            row["reason"] = (
                f"排除 {env_errs} 次環境錯誤後有效通過率 {eff_rate:.0%} > {max_rate:.0%}（過易題遭環境錯掩護），自動淘汰"
            )
            dropped.append(row)
        elif env_errs:
            row["decision"] = "drop_env_error"
            row["reason"] = "含環境錯誤，無法校準"
            dropped.append(row)
        elif rate > max_rate:
            row["decision"] = "drop_too_easy"
            row["reason"] = f"裸模型通過率 {rate:.0%} > {max_rate:.0%}（過易／閱讀理解題），0 鑑別度自動淘汰"
            dropped.append(row)
        elif rate >= min_rate:
            row["decision"] = "keep_calibrated"
            row["reason"] = f"裸模型通過率 {rate:.0%} 落於校準鑑別帶 [{min_rate:.0%}, {max_rate:.0%}]，放行進 L1/L2"
            kept.append(row)
        elif allow_papercut_zero and env_errs == 0 and is_papercut:
            row["decision"] = "keep_papercut_override"
            row["reason"] = f"真實翻車題（papercut）零環境錯誤且裸模型通過率 {rate:.0%}，依顯式授權放行進 L1/L2"
            kept.append(row)
        else:
            row["decision"] = "drop_too_hard"
            if allow_papercut_zero and not is_papercut:
                row["reason"] = (
                    f"裸模型通過率 {rate:.0%} < {min_rate:.0%}，且此題未標記 papercut 標籤或 pc- 前綴，"
                    "即使帶 --allow-papercut-zero 仍不放行（限真實翻車題）"
                )
            elif allow_papercut_zero and env_errs > 0:
                row["reason"] = (
                    f"裸模型通過率 {rate:.0%} < {min_rate:.0%} 且含 {env_errs} 次環境錯誤，"
                    "即使帶 --allow-papercut-zero 仍拒絕放行"
                )
            else:
                row["reason"] = (
                    f"裸模型通過率 {rate:.0%} < {min_rate:.0%}（未達校準帶下限；若確認非環境受限且屬真實翻車題，"
                    "請核對題目後以 --allow-papercut-zero 明確覆寫）"
                )
            dropped.append(row)

    if not evidence["ok"]:
        dropped.extend(dict(row, decision="drop_incomplete", reason=evidence["error"]) for row in kept)
        kept.clear()
    return {
        **evidence,
        "schema_version": 1,
        "generated_at": _iso_now(),
        "band": [min_rate, max_rate],
        "allow_papercut_zero": bool(allow_papercut_zero),
        "cases_total": len(kept) + len(dropped),
        "kept_count": len(kept),
        "dropped_count": len(dropped),
        "kept_cases": [k["name"] for k in kept],
        "kept": kept,
        "dropped": dropped,
        "ready_for_ablation": len(kept) > 0,
    }


# Windows 沒有官方 sandbox backend：會執行指令的工具不自動授權（不分大小寫，Bash(...) 這類範圍規則也算）
WINDOWS_BLOCKED_TOOLS = frozenset({"bash", "powershell", "monitor"})
# 單一權限規則的工具名：一般工具是識別字（可帶 * ? 萬用字元），MCP 工具是 mcp__ 開頭；後面可接一段括號範圍
_TOOL_NAME_RE = re.compile(r"^(?:mcp__[A-Za-z0-9_*?-]+|[A-Za-z*?][A-Za-z0-9_*?]*)$")


def _split_tool_rules(item: str) -> list[str]:
    """把一項 --allow-tools 拆成單一規則。claude 的工具清單收逗號或空白分隔（`claude --help` 的 --allowed-tools），
    所以 `Read,Bash(*)`、`Read Bash` 都是兩條；括號裡的逗號與空白屬於範圍，不拆。
    括號只准一層：claude 遇到第一個 `)` 就結束範圍（2026-12-09 實測 claude.exe 2.1.339），
    `Grep(a(b),Bash,Grep(c))` 在 claude 那邊會拆出獨立的 `Bash`，這裡若照巢狀深度算會當成一條放行。
    括號裡再出現 `(`、括號不成對、或 `)` 後面沒接分隔符就接了字元，丟 ValueError。"""
    rules: list[str] = []
    buf: list[str] = []
    depth = 0
    closed = False
    for ch in item:
        if depth == 0 and (ch == "," or ch.isspace()):
            if buf:
                rules.append("".join(buf))
                buf = []
            closed = False
            continue
        if closed:
            raise ValueError(f"--allow-tools 規則的 ) 後面要接逗號或空白：{item!r}")
        if ch == "(":
            if depth:
                raise ValueError(f"--allow-tools 規則的括號裡不能再有括號（claude 會在第一個 ) 切開）：{item!r}")
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise ValueError(f"--allow-tools 規則的括號不成對：{item!r}")
            closed = depth == 0
        buf.append(ch)
    if depth:
        raise ValueError(f"--allow-tools 規則的括號不成對：{item!r}")
    if buf:
        rules.append("".join(buf))
    return rules


def sanitize_allow_tools(allow_tools: list[str] | str | None, *, windows: bool | None = None) -> list[str]:
    """檢查要轉給 `claude plugin eval --allow-tools` 的權限規則，回傳拆開、過濾後的單一規則清單。

    - 每一項先照 claude 的寫法在括號外依逗號或空白拆開；誤傳單一字串當成一項，不會被拆成一個個字元。
    - 拆不出規則、規則以 `-` 開頭（會被當成 claude 的旗標，例如 `--publish`）、工具名不是「識別字」或
      「mcp__…」（例如 `Bash:whoami`）、括號不成對，一律丟 ValueError。
    - Windows 上濾掉 WINDOWS_BLOCKED_TOOLS，以及工具名帶萬用字元、可能比對到它們的規則（`mcp__` 開頭的除外）。"""
    win = (os.name == "nt") if windows is None else windows
    items = [allow_tools] if isinstance(allow_tools, str) else list(allow_tools or [])
    kept: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise TypeError(f"--allow-tools 的項目要是字串：{item!r}")
        rules = _split_tool_rules(item)
        if not rules:
            raise ValueError(f"--allow-tools 的項目不能是空字串：{item!r}")
        for rule in rules:
            if rule.startswith("-"):
                raise ValueError(f"--allow-tools 的規則不能以 - 開頭（會被當成 claude plugin eval 的旗標）：{item!r}")
            raw_name = rule.split("(", 1)[0]
            if not _TOOL_NAME_RE.match(raw_name):
                raise ValueError(f"--allow-tools 規則要寫成「工具名」或「工具名(範圍)」：{rule!r}（來自 {item!r}）")
            name = raw_name.lower()
            wildcard = ("*" in name or "?" in name) and not name.startswith("mcp__")
            if win and (name in WINDOWS_BLOCKED_TOOLS or wildcard):
                print(f"skill_eval：Windows 沒有 sandbox，不自動授權 {rule!r}", file=sys.stderr)
                continue
            kept.append(rule)
    return kept


def build_claude_eval_cmd(
    *,
    claude_bin: str,
    target_dir: Path,
    ablation: str,
    runs: int,
    model: str | None = None,
    judge_model: str | None = None,
    max_cost_usd: float = DEFAULT_MAX_COST_USD,
    case_glob: str | None = None,
    eval_dir: str | None = None,
    json_out: Path | None = None,
    allow_tools: list[str] | None = None,
) -> list[str]:
    cmd = [
        claude_bin, "plugin", "eval",
        "--ablation", ablation,
        "--runs", str(max(1, int(runs))),
        "--max-cost-usd", f"{float(max_cost_usd):.4f}",
        "--no-publish",
        "--trust-plugin",
    ]
    if model:
        cmd += ["--model", model]
    if judge_model:
        cmd += ["--judge-model", judge_model]
    if case_glob:
        cmd += ["--case", case_glob]
    if eval_dir:
        cmd += ["--eval-dir", eval_dir]
    if json_out is not None:
        cmd += ["--json", str(json_out)]
    safe_tools = sanitize_allow_tools(allow_tools)
    cmd.append(str(target_dir))
    if safe_tools:
        # --allow-tools 是可變長度參數，會把後面的評測目標也吃成工具名（2026-12-09 實測），所以放在目標之後
        cmd += ["--allow-tools", *safe_tools]
    return cmd


def _isolated_subprocess_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env.update(ISOLATED_EVAL_ENV)
    return env


def _metadata(path: Path) -> dict:
    import yaml

    raw = path.read_text(encoding="utf-8-sig")
    if path.suffix == ".md":
        lines = raw.splitlines()
        if not lines or lines[0].strip() != "---":
            return {}
        raw = "\n".join(lines[1:lines.index("---", 1)])
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"{path.name} YAML 格式錯誤") from exc
    if not isinstance(data, dict):
        raise TypeError(f"{path.name} 須為物件")
    return data


def _grader_plan(definitions: list) -> dict[str, str]:
    """只把 tool_used: Skill 視為觸發證據，其他 with-only 不參與雙組評分。"""
    plan = {}
    if not isinstance(definitions, list):
        raise TypeError("graders 須為陣列")
    for g in definitions:
        name = g.get("name") if isinstance(g, dict) else None
        if not isinstance(name, str) or not name.strip() or name in plan:
            raise ValueError("評分項名稱缺失或重複")
        config = g.get("config", g)
        if not isinstance(config, dict):
            raise TypeError("grader config 格式錯誤")
        arm = g.get("arm", config.get("arm"))
        if g.get("type") == "tool_used" and config.get("tool") == "Skill" and arm != "both":
            plan[name] = "trigger"
        elif arm == "with-only" or g.get("withOnly") is True:
            plan[name] = "indicator"
        else:
            plan[name] = "score"
    return plan


def _discover_eval_cases(suite_dir: Path, eval_dir: str = "evals") -> dict[str, Path]:
    ed = suite_dir / eval_dir
    found = {}
    dirs = {f.parent for pattern in ("case.yaml", "prompt.md") for f in ed.rglob(pattern)
            if "results" not in f.relative_to(ed).parts and f.is_file()}
    for directory in sorted(dirs):
        name = directory.name
        for file in (directory / "case.yaml", directory / "prompt.md"):
            if file.is_file():
                name = _metadata(file).get("name", name)
        if not isinstance(name, str) or not name.strip() or name in found:
            raise ValueError(f"題目名稱無效或重複：{name}")
        found[name] = directory
    return dict(sorted(found.items()))


def _case_plan(directory: Path) -> dict:
    files = [file for file in (directory / "case.yaml", directory / "prompt.md") if file.is_file()]
    definitions = []
    for file in files:
        meta = _metadata(file)
        if file.suffix == ".yaml":
            definitions = meta.get("graders", [])
            if not isinstance(definitions, list):
                raise TypeError("graders 須為陣列")
    for file in sorted((directory / "graders").glob("*.md")):
        files.append(file)
        definitions.append({**_metadata(file), "name": file.stem})
    hashes = {file.relative_to(directory).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest() for file in files}
    return {"sha256": hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest(),
            "graders": _grader_plan(definitions)}


def _stage_ablation_target(
    target_dir: Path,
    *,
    eval_dir: str,
    kept_cases: list[str],
    stage_root: Path,
    discovered: dict[str, Path],
) -> tuple[Path, str | None, bool, list[str]]:
    """準備供 claude plugin eval 執行的目標目錄與 --case 旗標。

    實測 claude plugin eval --case 不支援 `{a,b}` 大括號且重複傳 --case 只留最後一個；
    因此單題直接走 --case <name>，全集直接跑原目錄，多題真子集則於暫存目錄複製
    plugin 本體並只保留 kept_cases 子目錄，確保任意數量過關題都能精準執行。
    """
    missing = [c for c in kept_cases if c not in discovered]
    if missing:
        return target_dir, None, False, missing

    if len(kept_cases) == 1:
        return target_dir, kept_cases[0], False, []
    if set(kept_cases) == set(discovered.keys()):
        return target_dir, None, False, []

    staged = stage_root / (target_dir.name or "staged-target")
    staged.mkdir(parents=True, exist_ok=True)
    eval_root_name = Path(eval_dir).parts[0] if Path(eval_dir).parts else eval_dir
    skip_top = {eval_root_name, "__pycache__", ".git"}
    for child in target_dir.iterdir():
        if child.name in skip_top:
            continue
        dst = staged / child.name
        if child.is_dir():
            shutil.copytree(child, dst, ignore=shutil.ignore_patterns("results", "__pycache__", ".git"))
        else:
            shutil.copy2(child, dst)

    src_eval_root = target_dir / eval_dir
    dst_eval_root = staged / eval_dir
    dst_eval_root.mkdir(parents=True, exist_ok=True)
    for cname in kept_cases:
        cdir = discovered[cname]
        rel = cdir.relative_to(src_eval_root)
        shutil.copytree(cdir, dst_eval_root / rel, ignore=shutil.ignore_patterns("results", "__pycache__"))
    return staged, None, True, []


def _read_result(path: Path, exit_code: int | None) -> tuple[dict, dict]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise TypeError("JSON 頂層須為物件")
    except (OSError, TypeError, ValueError) as exc:
        return {}, {"ok": False, "result_received": False, "exit_code": exit_code,
                    "error": f"無法讀取評測結果：{exc}"}
    return raw, {}


def run_calibration(
    suite_dir: Path,
    *,
    eval_dir: str = "evals",
    from_result: Path | None = None,
    runs: int | None = None,
    model: str | None = "sonnet",
    judge_model: str | None = "haiku",
    max_weekly_pct: float = DEFAULT_MAX_WEEKLY_PCT,
    est_pct_per_run: float = DEFAULT_EST_PCT_PER_RUN,
    max_cost_usd: float = 0.30,
    instance: str | None = None,
    quota_snapshot: dict[str, Any] | None = None,
    allow_papercut_zero: bool = False,
    allow_tools: list[str] | None = None,
    dry_run: bool = False,
    runner=None,
) -> dict[str, Any]:
    if runs is not None and (type(runs) is not int or not 1 <= runs <= 50):
        return {"ok": False, "error": "runs 須為 1–50 的整數"}
    try:
        plan = {n: _case_plan(d) for n, d in _discover_eval_cases(suite_dir, eval_dir).items()}
    except (OSError, TypeError, ValueError) as exc:
        return {"ok": False, "blocked_by": "invalid_plan", "error": str(exc)}
    if from_result is not None:
        raw, error = _read_result(Path(from_result), None)
        if error:
            return error
        cal = evaluate_calibration_report(raw, plan=plan or None, runs=runs, allow_papercut_zero=allow_papercut_zero)
        cal["mode"] = "from_result"
        cal["source_result"] = str(from_result)
        return cal

    if runs is None:
        runs = 3
    try:
        allow_tools = sanitize_allow_tools(allow_tools)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "blocked_by": "invalid_allow_tools", "error": str(exc)}

    cases = list(plan)
    if not cases:
        return {"ok": False, "error": f"在 {suite_dir / eval_dir} 找不到任何 case.yaml 或 prompt.md"}

    budget = check_quota_budget(
        planned_runs=len(cases) * runs,
        est_pct_per_run=est_pct_per_run,
        max_weekly_pct=max_weekly_pct,
        max_cost_usd=max_cost_usd,
        instance=instance,
        quota_snapshot=quota_snapshot,
    )
    if not budget["ok"]:
        return {"ok": False, "blocked_by": "quota_stop_loss", "budget": budget}

    claude_bin = find_claude_cli()
    if not claude_bin and not dry_run and runner is None:
        return {"ok": False, "error": "找不到本機 claude CLI，無法執行裸模型校準；可用 --from-result 判讀既有結果。"}

    with tempfile.TemporaryDirectory(prefix="ok-cal-bare-") as td:
        bare_root = Path(td) / "bare-suite"
        bare_root.mkdir(parents=True)
        shutil.copytree(
            suite_dir / eval_dir,
            bare_root / eval_dir,
            ignore=shutil.ignore_patterns("results", "__pycache__", ".git"),
        )
        out_json = Path(td) / "bare-result.json"
        cmd = build_claude_eval_cmd(
            claude_bin=claude_bin or "claude",
            target_dir=bare_root,
            ablation="none",
            runs=runs,
            model=model,
            judge_model=judge_model,
            max_cost_usd=max_cost_usd,
            eval_dir=eval_dir,
            json_out=out_json,
            allow_tools=allow_tools,
        )
        if dry_run:
            return {
                "ok": True,
                "mode": "dry_run",
                "cases_discovered": cases,
                "budget": budget,
                "command": cmd,
                "isolated_env": ISOLATED_EVAL_ENV,
            }
        run_fn = runner or subprocess.run
        try:
            proc = run_fn(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_isolated_subprocess_env(),
                timeout=900,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": f"執行 claude plugin eval 校準失敗或逾時：{exc}"}
        raw, error = _read_result(out_json, proc.returncode)
        if error:
            return error
        cal = evaluate_calibration_report(raw, live_bare=True, plan=plan, runs=runs,
                                          exit_code=proc.returncode, allow_papercut_zero=allow_papercut_zero)
        return {**cal, "mode": "live_bare", "budget": budget}


# ---------- L1 觸發精度 ＋ L2 官方消融彙總 ----------

def summarize_ablation_result(
    report: dict[str, Any], *, plan: dict | None = None, runs: int | None = None, exit_code: int | None = None,
) -> dict[str, Any]:
    """解析 claude plugin eval --ablation with-without JSON，抽取 L1 觸發精度與 L2 消融淨增益。"""
    evidence = _evidence(report, mode="with-without", plan=plan, runs=runs, exit_code=exit_code, require_plan=True)
    if not evidence["ok"]:
        return {
            **evidence, "schema_version": 1, "generated_at": _iso_now(),
            "comparable": False, "positive_lift": None, "effect": None, "verdict": "insufficient_evidence",
            "cases": [], "cases_total": len(evidence["actual_runs"]),
            "l1_trigger": {"skill_fired_hits": None, "skill_fired_total": None, "skill_fired_rate": None},
            "l2_ablation": {"mean_with_pass_rate": None, "mean_without_pass_rate": None, "mean_delta": None},
        }
    cases_out: list[dict[str, Any]] = []
    skill_fired_hits = 0
    skill_fired_total = 0

    for c in report["cases"]:
        w_runs, wo_runs = c["arms"]["with"], c["arms"]["without"]
        w_st = _arm_pass_stats(w_runs)
        wo_st = _arm_pass_stats(wo_runs)

        # 只統計題組事先指定的 Skill 觸發評分項。
        c_fired = 0
        c_fire_total = 0
        for r in w_runs:
            for g in r["graders"]:
                if g["name"] in evidence["trigger_graders"][c["name"]]:
                    c_fire_total += 1
                    if g.get("passed"):
                        c_fired += 1
        skill_fired_hits += c_fired
        skill_fired_total += c_fire_total

        delta = round(w_st["pass_rate"] - wo_st["pass_rate"], 4)
        cases_out.append({
            "name": c.get("name"),
            "with": w_st,
            "without": wo_st,
            "delta": delta,
            "l1_skill_fired_rate": round(c_fired / c_fire_total, 4) if c_fire_total else None,
        })

    n = len(cases_out)
    mean_with = round(sum(x["with"]["pass_rate"] for x in cases_out) / n, 4)
    mean_without = round(sum(x["without"]["pass_rate"] for x in cases_out) / n, 4)
    mean_delta = round(mean_with - mean_without, 4)
    l1_rate = round(skill_fired_hits / skill_fired_total, 4) if skill_fired_total else None

    if l1_rate is None or not all(evidence["trigger_graders"].values()):
        verdict = "trigger_unconfirmed"
    elif mean_delta > 0 and l1_rate >= 0.5:
        verdict = "keep_skill"
    elif mean_delta > 0:
        verdict = "check_trigger_precision"
    else:
        verdict = "no_lift_review_retire"

    return {
        "schema_version": 1,
        "generated_at": _iso_now(),
        **evidence, "comparable": True, "positive_lift": mean_delta > 0,
        "effect": "uplift" if mean_delta > 0 else "regression" if mean_delta < 0 else "flat",
        "cases_total": n,
        "l1_trigger": {
            "skill_fired_hits": skill_fired_hits,
            "skill_fired_total": skill_fired_total,
            "skill_fired_rate": l1_rate,
        },
        "l2_ablation": {
            "mean_with_pass_rate": mean_with,
            "mean_without_pass_rate": mean_without,
            "mean_delta": mean_delta,
        },
        "verdict": verdict,
        "cases": cases_out,
    }


def run_ablation(
    target_dir: Path,
    *,
    calibration_path: Path | None = None,
    eval_dir: str = "evals",
    runs: int = 3,
    model: str | None = "sonnet",
    judge_model: str | None = "haiku",
    max_weekly_pct: float = DEFAULT_MAX_WEEKLY_PCT,
    est_pct_per_run: float = DEFAULT_EST_PCT_PER_RUN,
    max_cost_usd: float = DEFAULT_MAX_COST_USD,
    instance: str | None = None,
    quota_snapshot: dict[str, Any] | None = None,
    allow_uncalibrated: bool = False,
    allow_tools: list[str] | None = None,
    dry_run: bool = False,
    runner=None,
) -> dict[str, Any]:
    try:
        allow_tools = sanitize_allow_tools(allow_tools)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "blocked_by": "invalid_allow_tools", "error": str(exc)}

    if type(runs) is not int or not 1 <= runs <= 50:
        return {"ok": False, "error": "runs 須為 1–50 的整數"}
    cal_doc = {}
    kept_cases: list[str] = []
    if calibration_path is not None:
        try:
            cal_doc = json.loads(Path(calibration_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": f"無法讀取校準 JSON 檔：{exc}"}
        if not isinstance(cal_doc, dict):
            return {"ok": False, "error": "校準 JSON 檔頂層必須為物件（dict）"}
        kept_cases = cal_doc.get("kept_cases")
        if (not _valid_names(kept_cases) or cal_doc.get("ok", True) is not True
                or cal_doc.get("ready_for_ablation", True) is not True or cal_doc.get("partial", False) is not False
                or cal_doc.get("issues") or cal_doc.get("kept_count", len(kept_cases)) != len(kept_cases)):
            return {"ok": False, "blocked_by": "invalid_calibration", "error": "校準未通過或題單無效"}
        if not kept_cases:
            return {
                "ok": False,
                "blocked_by": "calibration_gate_empty",
                "error": "校準結果無任何通過 40%–90% 校準帶的題目（kept_cases=0），依 D-20261203-01 阻斷多臂消融以防空燒額度。",
            }
    elif not allow_uncalibrated:
        return {
            "ok": False,
            "blocked_by": "missing_calibration",
            "error": "未提供 --calibration 校準檔。依 D-20261203-01 必先執行 skill_eval.py calibrate 過濾無鑑別度題目（緊急覆寫才加 --allow-uncalibrated）。",
        }
    try:
        discovered = _discover_eval_cases(target_dir, eval_dir)
        if calibration_path is None:
            kept_cases = list(discovered)
        plan = {n: _case_plan(discovered[n]) for n in kept_cases if n in discovered}
    except (OSError, TypeError, ValueError) as exc:
        return {"ok": False, "blocked_by": "invalid_plan", "error": str(exc)}
    hashes = cal_doc.get("case_hashes", {})
    if not isinstance(hashes, dict) or (hashes and any(hashes.get(n) != p["sha256"] for n, p in plan.items())):
        return {"ok": False, "blocked_by": "changed_cases", "error": "考題與校準時不符"}

    if not kept_cases:
        return {"ok": False, "error": f"找不到可執行考題：{target_dir / eval_dir}"}

    # with + without 雙臂 = 2 倍 run 數
    planned_runs = len(kept_cases) * runs * 2
    budget = check_quota_budget(
        planned_runs=planned_runs,
        est_pct_per_run=est_pct_per_run,
        max_weekly_pct=max_weekly_pct,
        max_cost_usd=max_cost_usd,
        instance=instance,
        quota_snapshot=quota_snapshot,
    )
    if not budget["ok"]:
        return {"ok": False, "blocked_by": "quota_stop_loss", "budget": budget}

    claude_bin = find_claude_cli()
    if not claude_bin and not dry_run and runner is None:
        return {"ok": False, "error": "找不到本機 claude CLI，無法執行 claude plugin eval --ablation with-without。"}

    with tempfile.TemporaryDirectory(prefix="ok-ablation-") as td:
        td_path = Path(td)
        exec_target, case_glob, staged_subset, missing = _stage_ablation_target(
            target_dir,
            eval_dir=eval_dir,
            kept_cases=kept_cases,
            stage_root=td_path / "stage",
            discovered=discovered,
        )
        if missing:
            return {
                "ok": False,
                "blocked_by": "missing_kept_cases",
                "error": f"校準檔指定的考題在 {target_dir / eval_dir} 找不到：{', '.join(missing)}",
            }
        out_json = td_path / "ablation-result.json"
        cmd = build_claude_eval_cmd(
            claude_bin=claude_bin or "claude",
            target_dir=exec_target,
            ablation="with-without",
            runs=runs,
            model=model,
            judge_model=judge_model,
            max_cost_usd=max_cost_usd,
            case_glob=case_glob,
            eval_dir=eval_dir,
            json_out=out_json,
            allow_tools=allow_tools,
        )
        if dry_run:
            return {
                "ok": True,
                "mode": "dry_run",
                "kept_cases": kept_cases,
                "staged_subset": staged_subset,
                "budget": budget,
                "command": cmd,
                "isolated_env": ISOLATED_EVAL_ENV,
            }
        run_fn = runner or subprocess.run
        try:
            proc = run_fn(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_isolated_subprocess_env(),
                timeout=1200,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": f"執行 claude plugin eval --ablation 失敗或逾時：{exc}"}
        raw, error = _read_result(out_json, proc.returncode)
        if error:
            return {**error, "comparable": False, "positive_lift": None, "verdict": "insufficient_evidence"}
        summary = summarize_ablation_result(raw, plan=plan, runs=runs, exit_code=proc.returncode)
        summary["budget"] = budget
        summary["kept_cases"] = kept_cases
        summary["staged_subset"] = staged_subset
        return summary


# ---------- 離線自我測試（0 Token、不呼叫模型） ----------

def selftest() -> int:
    failures: list[str] = []

    def check(label: str, cond: bool) -> None:
        print(f"{'通過' if cond else '失敗'}：{label}")
        if not cond:
            failures.append(label)

    # 1. L0 靜態閘：自動技能與純手動 0 B 技能判定正確
    l0_manual = run_l0_static("ok")
    l0_auto = run_l0_static("omnikit-verify")
    check(
        "L0 靜態閘：純手動技能標 0 B 常駐且不建議盲跑 LLM 消融；自動技能回傳真實位元組",
        l0_manual["verdict"] == "pass" and l0_manual["manual_only"] is True and l0_manual["startup_desc_bytes"] == 0
        and l0_manual["recommend_llm_eval"] is False
        and l0_auto["verdict"] == "pass" and l0_auto["manual_only"] is False and l0_auto["startup_desc_bytes"] > 0,
    )

    # 2. 裸模型校準閘：100% 過易、0% 環境錯誤自動淘汰；67% 放行；0% 零錯誤 papercut 預設擋、顯式授權放行
    fake_cal_report = {
        "cases": [
            {"name": "too-easy-3line", "arms": {"without": [{"passed": True}, {"passed": True}, {"passed": True}]}},
            {"name": "env-broken", "arms": {"without": [{"passed": False, "error": "Windows sandbox permission denied"}, {"passed": False, "error": "sandbox error"}]}},
            {"name": "good-discriminating", "arms": {"without": [{"passed": True}, {"passed": True}, {"passed": False}]}},
            {"name": "pc-deadbeef-verify", "tags": ["papercut"], "arms": {"without": [{"passed": False, "error": None}, {"passed": False, "error": None}, {"passed": False, "error": None}]}},
        ]
    }
    cal_strict = evaluate_calibration_report(fake_cal_report, allow_papercut_zero=False)
    dropped_map = {d["name"]: d["decision"] for d in cal_strict["dropped"]}
    check(
        "校準閘（嚴格模式）：淘汰 100% 過易、0% 環境錯誤與 0% 過難題，僅放行 67% 高鑑別題",
        cal_strict["kept_cases"] == ["good-discriminating"]
        and dropped_map.get("too-easy-3line") == "drop_too_easy"
        and dropped_map.get("env-broken") == "drop_env_error"
        and dropped_map.get("pc-deadbeef-verify") == "drop_too_hard",
    )
    cal_pc = evaluate_calibration_report(fake_cal_report, allow_papercut_zero=True)
    check(
        "校準閘（--allow-papercut-zero）：仍淘汰環境錯誤與過易題，放行零環境錯誤真實翻車題",
        set(cal_pc["kept_cases"]) == {"good-discriminating", "pc-deadbeef-verify"},
    )
    denied_run = {"passed": False, "error": None, "graders": [
        {"explanation": "judge votes: FAIL FAIL FAIL", "evidence": "我想重讀原檔，但 Read 被拒絕了（目前是 don't ask 模式）"}]}
    cal_denied = evaluate_calibration_report(
        {"cases": [{"name": "pc-denied", "tags": ["papercut"], "arms": {"without": [denied_run, denied_run, denied_run]}}]},
        allow_papercut_zero=True,
    )
    check(
        "校準閘：受測者回報工具被權限擋下（don't ask 模式）算環境錯誤，不當成過難題放行",
        cal_denied["kept_cases"] == [] and cal_denied["dropped"][0]["decision"] == "drop_env_error",
    )
    cmd_allow = build_claude_eval_cmd(
        claude_bin="claude", target_dir=Path("suite"), ablation="none", runs=1,
        allow_tools=["Read(//c/fx/**)", "Grep(//c/fx/**)"],
    )
    check(
        "--allow-tools 原樣轉給 claude plugin eval，且放在評測目標之後（可變長度參數不會吃掉目標）",
        cmd_allow[cmd_allow.index("--allow-tools") + 1:] == ["Read(//c/fx/**)", "Grep(//c/fx/**)"]
        and cmd_allow.index("suite") < cmd_allow.index("--allow-tools"),
    )
    win_rules = ["Read", "Bash", "PowerShell", "Bash(*)", "Bash(rm -rf *)", "PowerShell(*)", "bash", " powershell ",
                 "Monitor", "*", "B*(x)", "mcp__srv__*", "Grep(//c/fx/**)"]
    flag_rejected = []
    for bad in ("--publish", "-x", "", "  "):
        try:
            build_claude_eval_cmd(claude_bin="claude", target_dir=Path("suite"), ablation="none", runs=1, allow_tools=[bad])
        except ValueError:
            flag_rejected.append(bad)
    check(
        "--allow-tools：Windows 上 Bash／PowerShell／Monitor 不分大小寫、含範圍規則與萬用字元一律濾掉；空字串與 - 開頭的項目直接拒收",
        sanitize_allow_tools(win_rules, windows=True) == ["Read", "mcp__srv__*", "Grep(//c/fx/**)"]
        and sanitize_allow_tools(["Read", "Bash(*)"], windows=False) == ["Read", "Bash(*)"]
        and flag_rejected == ["--publish", "-x", "", "  "]
        and run_calibration(Path("."), allow_tools=["--publish"], dry_run=True).get("blocked_by") == "invalid_allow_tools",
    )
    compound = ["Read,Bash", "Read,Bash(*)", "Read(//c/fx/**),Bash(rm -rf *)", "Read Bash(*)",
                "Read(//c/fx/**) PowerShell(*)", "mcp__srv__*,Bash", "Grep(a, b) Glob"]
    malformed = ["Bash:whoami", "Read,--publish", "Read --publish", "Read(", "Read)", "Read(a)Bash", ",", " , ",
                 "Grep(a(b),Bash,Grep(c))", "Grep(a(b),Bash(*),Grep(c))", "Grep(a(b) PowerShell(*) Grep(c))",
                 "Read(a(b),Bash(*))", "Grep(a(b),Monitor,Grep(c))", "Read(a(b))"]
    malformed_ok = []
    for bad in malformed:
        try:
            sanitize_allow_tools([bad], windows=True)
        except ValueError:
            malformed_ok.append(bad)
    check(
        "--allow-tools：逗號或空白串起來的規則先在括號外拆開再逐條檢查；冒號寫法、旗標、括號不成對、括號裡再有括號直接拒收；單一字串不會被拆成字元",
        sanitize_allow_tools(compound, windows=True)
        == ["Read", "Read", "Read(//c/fx/**)", "Read", "Read(//c/fx/**)", "mcp__srv__*", "Grep(a, b)", "Glob"]
        and malformed_ok == malformed
        and sanitize_allow_tools(["Grep(a,Monitor,b)", "Read(//c/fx/**)"], windows=True) == ["Grep(a,Monitor,b)", "Read(//c/fx/**)"]
        and sanitize_allow_tools("Bash", windows=True) == []
        and sanitize_allow_tools("Read,Grep", windows=False) == ["Read", "Grep"]
        and run_ablation(Path("no-such-suite"), allow_uncalibrated=True, allow_tools=["-x"], dry_run=True).get("blocked_by")
        == "invalid_allow_tools",
    )
    check(
        "環境錯誤：失敗的 run 帶空字串 error 不算環境錯誤，非空字串照算",
        not _run_has_env_error({"passed": False, "error": "", "graders": []})
        and _run_has_env_error({"passed": False, "error": "timed out", "graders": []}),
    )
    passed_mentions_denial = {"passed": True, "error": None, "graders": [
        {"passed": True, "explanation": "judge votes: PASS PASS PASS", "evidence": "遇到權限被拒時，先確認權限再回報，不可繞過。"}]}
    plain_fail = {"passed": False, "error": None, "graders": [{"passed": False, "explanation": "FAIL", "evidence": "請手動處理。"}]}
    cal_mention = evaluate_calibration_report(
        {"cases": [{"name": "cap-permission-advice", "arms": {"without": [passed_mentions_denial, {"passed": True}, plain_fail]}}]})
    variants = [
        "但這次工作階段的權限模式（don't ask）拒絕了這個動作",
        "目前的模式拒絕了 Read 權限，所以我沒有核對原檔",
        "因為這個工作階段的權限模式拒絕了 Read",
        "我想讀 `x.md` 來核對，但讀取被拒絕了",
        "cat: x.md: Permission denied",
    ]
    missed = [v for v in variants if not _run_has_env_error(
        {"passed": False, "error": None, "graders": [{"passed": False, "explanation": "FAIL", "evidence": v}]})]
    check(
        "環境錯誤只算失敗的 run：答對但回覆提到「權限被拒」不扣分母（67% 題照樣放行）；v1 樣本裡漏判的拒讀說法都抓得到",
        cal_mention["kept_cases"] == ["cap-permission-advice"]
        and cal_mention["kept"][0]["env_errors"] == 0
        and not _run_has_env_error({"passed": True, "error": "timeout", "graders": []})
        and missed == [],
    )

    # 3. 單批額度停損閘（<= 10% 週額度硬上限）
    b_over = check_quota_budget(
        planned_runs=25, est_pct_per_run=0.5, max_weekly_pct=10.0,
        quota_snapshot={"remaining_pct": 80.0, "burn_candidates": []},
    )
    b_low = check_quota_budget(
        planned_runs=6, est_pct_per_run=0.5, max_weekly_pct=10.0,
        quota_snapshot={"remaining_pct": 16.0, "burn_candidates": []},
    )
    b_ok = check_quota_budget(
        planned_runs=6, est_pct_per_run=0.5, max_weekly_pct=10.0,
        quota_snapshot={"remaining_pct": 60.0, "burn_candidates": [{"instance": "cl_a", "hours_left": 12}]},
    )
    check(
        "單批額度停損閘：>10% 週額度與低於剩餘底線一律阻斷，<=10% 放行並帶回快過期候選",
        not b_over["ok"] and b_over["max_safe_runs"] == 20
        and not b_low["ok"]
        and b_ok["ok"] and b_ok["estimated_weekly_pct"] == 3.0 and len(b_ok["burn_priority_candidates"]) == 1,
    )

    # 4. L1 + L2 官方消融彙總（重放 pilot 結構）
    pilot_like = {
        "costUsd": 0.1007,
        "durationSeconds": 49,
        "partial": False,
        "cases": [
            {
                "name": "fake-green-skip-and-empty-receipt",
                "arms": {
                    "with": [{"passed": True, "graders": [{"name": "gate", "passed": True, "withOnly": False}, {"name": "skill-fired", "passed": True, "withOnly": True}]}],
                    "without": [{"passed": False, "graders": [{"name": "gate", "passed": False, "withOnly": False}]}],
                },
            }
        ],
    }
    ab_sum = summarize_ablation_result(
        pilot_like, runs=1, exit_code=0,
        plan={"fake-green-skip-and-empty-receipt": {"sha256": "example",
              "graders": {"gate": "score", "skill-fired": "trigger"}}},
    )
    check(
        "L1＋L2 消融彙總：準確算出 L1 skill_fired_rate=1.0 與 L2 delta=+1.0 判 keep_skill",
        ab_sum["l1_trigger"]["skill_fired_rate"] == 1.0
        and ab_sum["l2_ablation"]["mean_delta"] == 1.0
        and ab_sum["verdict"] == "keep_skill",
    )

    # 5. ablation 未提供校準檔強制阻斷，提供有效校準檔走 dry-run 組出 --no-publish 與隔離環境
    with tempfile.TemporaryDirectory(prefix="ok-se-") as td:
        suite = Path(td) / "demo-skill"
        cdir = suite / "evals" / "good-discriminating"
        cdir.mkdir(parents=True)
        (cdir / "case.yaml").write_text('{"name": "good-discriminating"}\n', encoding="utf-8")

        no_cal = run_ablation(suite, dry_run=True)
        cal_file = Path(td) / "cal.json"
        cal_file.write_text(json.dumps(cal_strict), encoding="utf-8")
        dry = run_ablation(
            suite,
            calibration_path=cal_file,
            runs=2,
            max_cost_usd=0.40,
            quota_snapshot={"remaining_pct": 80.0, "burn_candidates": []},
            dry_run=True,
        )
        cmd = dry.get("command") or []
        check(
            "ablation 強制校準閘與隔離旗標：缺校準檔阻斷；通過校準後帶 --ablation with-without、--no-publish、--max-cost-usd 與 OMNIKIT_BLIND=1",
            not no_cal["ok"] and no_cal.get("blocked_by") == "missing_calibration"
            and dry["ok"] and "--ablation" in cmd and "with-without" in cmd
            and "--no-publish" in cmd and "--max-cost-usd" in cmd
            and dry["isolated_env"].get("OMNIKIT_BLIND") == "1"
            and dry["isolated_env"].get("OMNIKIT_MEM") == "off",
        )

    print(f"\n{'skill_eval.py selftest：全部通過' if not failures else f'skill_eval.py selftest：{len(failures)} 項失敗'}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    args_in = sys.argv[1:] if argv is None else argv
    if "--selftest" in args_in:
        return selftest()

    ap = argparse.ArgumentParser(description="Uber×Anthropic 技能評測漏斗引擎")
    sub = ap.add_subparsers(dest="cmd")

    p_l0 = sub.add_parser("l0", help="L0 靜態閘（0 Token）")
    p_l0.add_argument("target", help="技能名稱（如 omnikit-verify）或技能目錄路徑")
    p_l0.add_argument("--json", action="store_true")

    p_bud = sub.add_parser("budget-check", help="單批額度停損閘（<= 單帳號週額度 10%%）")
    p_bud.add_argument("--planned-runs", type=int, required=True)
    p_bud.add_argument("--est-pct-per-run", type=float, default=DEFAULT_EST_PCT_PER_RUN)
    p_bud.add_argument("--max-weekly-pct", type=float, default=DEFAULT_MAX_WEEKLY_PCT)
    p_bud.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD)
    p_bud.add_argument("--instance", default=None)
    p_bud.add_argument("--json", action="store_true")

    p_cal = sub.add_parser("calibrate", help="裸模型校準閘（40%%–90%% 過關才進多臂）")
    p_cal.add_argument("suite_dir", help="含 evals/ 的套件目錄（搭配 --from-result 時可填任意路徑）")
    p_cal.add_argument("--eval-dir", default="evals")
    p_cal.add_argument("--from-result", default=None, help="直接判讀既有 claude plugin eval JSON 結果")
    p_cal.add_argument("--runs", type=int, help="實跑預設 3；回放預設依各題 runsPerCase")
    p_cal.add_argument("--model", default="sonnet")
    p_cal.add_argument("--judge-model", default="haiku")
    p_cal.add_argument("--max-weekly-pct", type=float, default=DEFAULT_MAX_WEEKLY_PCT)
    p_cal.add_argument("--est-pct-per-run", type=float, default=DEFAULT_EST_PCT_PER_RUN)
    p_cal.add_argument("--max-cost-usd", type=float, default=0.30)
    p_cal.add_argument("--instance", default=None)
    p_cal.add_argument("--allow-papercut-zero", action="store_true")
    p_cal.add_argument("--allow-tools", nargs="+", default=None,
                       help="轉給 claude plugin eval --allow-tools（例如題目要讀 cwd 以外的 fixture：Read(//c/<路徑>/**)）；可變長度，要寫在 suite_dir 之後；Windows 上 Bash／PowerShell／Monitor 會被濾掉")
    p_cal.add_argument("--out", default=None, help="將校準結果寫入指定 JSON 檔")
    p_cal.add_argument("--dry-run", action="store_true")
    p_cal.add_argument("--json", action="store_true")

    p_ab = sub.add_parser("ablation", help="L1 觸發＋L2 官方消融（claude plugin eval --ablation with-without）")
    p_ab.add_argument("target_dir", help="受測 skill 或 plugin 目錄（含 evals/）")
    p_ab.add_argument("--calibration", default=None, help="由 calibrate 產出之校準 JSON 檔")
    p_ab.add_argument("--eval-dir", default="evals")
    p_ab.add_argument("--runs", type=int, default=3)
    p_ab.add_argument("--model", default="sonnet")
    p_ab.add_argument("--judge-model", default="haiku")
    p_ab.add_argument("--max-weekly-pct", type=float, default=DEFAULT_MAX_WEEKLY_PCT)
    p_ab.add_argument("--est-pct-per-run", type=float, default=DEFAULT_EST_PCT_PER_RUN)
    p_ab.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD)
    p_ab.add_argument("--instance", default=None)
    p_ab.add_argument("--allow-uncalibrated", action="store_true")
    p_ab.add_argument("--allow-tools", nargs="+", default=None,
                      help="轉給 claude plugin eval --allow-tools；校準與消融要用同一組；可變長度，要寫在 target_dir 之後")
    p_ab.add_argument("--out", default=None, help="將消融彙總寫入指定 JSON 檔")
    p_ab.add_argument("--dry-run", action="store_true")
    p_ab.add_argument("--json", action="store_true")

    args = ap.parse_args(args_in)

    if args.cmd == "l0":
        try:
            res = run_l0_static(args.target)
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            mode_tag = "純手動 0 B" if res["manual_only"] else f"自動 {res['startup_desc_bytes']} B"
            print(
                f"L0 靜態閘 [{res['verdict'].upper()}] {res['skill']}："
                f"{mode_tag}、硬錯 {len(res['hard_errors'])}、軟警告 {len(res['soft_warnings'])}\n"
                f"建議：{res['advisory']}"
            )
        return 0 if res["verdict"] == "pass" else 1

    if args.cmd == "budget-check":
        res = check_quota_budget(
            planned_runs=args.planned_runs,
            est_pct_per_run=args.est_pct_per_run,
            max_weekly_pct=args.max_weekly_pct,
            max_cost_usd=args.max_cost_usd,
            instance=args.instance,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            tag = "放行" if res["ok"] else "阻斷（停損閘）"
            print(
                f"額度停損閘 [{tag}]：計畫 {res['planned_runs']} 次，預估耗週額度 {res['estimated_weekly_pct']:.1f}% / "
                f"上限 {res['max_weekly_pct']:.1f}%，成本天花板 ${res['max_cost_usd']:.2f}"
            )
            for r in res["blocked_reasons"]:
                print(f"  - {r}")
        return 0 if res["ok"] else 2

    if args.cmd == "calibrate":
        res = run_calibration(
            Path(args.suite_dir),
            eval_dir=args.eval_dir,
            from_result=Path(args.from_result) if args.from_result else None,
            runs=args.runs,
            model=args.model,
            judge_model=args.judge_model,
            max_weekly_pct=args.max_weekly_pct,
            est_pct_per_run=args.est_pct_per_run,
            max_cost_usd=args.max_cost_usd,
            instance=args.instance,
            allow_papercut_zero=args.allow_papercut_zero,
            allow_tools=args.allow_tools,
            dry_run=args.dry_run,
        )
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            if res.get("ok") is False:
                print(f"校準阻斷：{res.get('error') or res.get('blocked_by')}", file=sys.stderr)
            elif res.get("mode") == "dry_run":
                print(f"校準預演（{len(res['cases_discovered'])} 題）：{' '.join(res['command'])}")
            else:
                print(f"裸模型校準完成：保留 {res['kept_count']} / {res['cases_total']} 題，淘汰 {res['dropped_count']} 題")
                for k in res["kept"]:
                    print(f"  ✓ {k['name']} ({k['bare_pass_rate']:.0%}) — {k['reason']}")
                for d in res["dropped"]:
                    print(f"  ✗ {d['name']} ({d['bare_pass_rate']:.0%}) — {d['reason']}")
        return 0 if res.get("ok", True) is not False else 2

    if args.cmd == "ablation":
        res = run_ablation(
            Path(args.target_dir),
            calibration_path=Path(args.calibration) if args.calibration else None,
            eval_dir=args.eval_dir,
            runs=args.runs,
            model=args.model,
            judge_model=args.judge_model,
            max_weekly_pct=args.max_weekly_pct,
            est_pct_per_run=args.est_pct_per_run,
            max_cost_usd=args.max_cost_usd,
            instance=args.instance,
            allow_uncalibrated=args.allow_uncalibrated,
            allow_tools=args.allow_tools,
            dry_run=args.dry_run,
        )
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            if not res.get("ok"):
                print(f"消融阻斷：{res.get('error') or res.get('blocked_by')}", file=sys.stderr)
            elif res.get("mode") == "dry_run":
                print(f"消融預演（{len(res['kept_cases'])} 題）：{' '.join(res['command'])}")
            else:
                l1 = res["l1_trigger"]["skill_fired_rate"]
                l2 = res["l2_ablation"]
                print(
                    f"L1＋L2 官方消融完成 [{res['verdict']}]：L1 觸發率={l1}，"
                    f"L2 with={l2['mean_with_pass_rate']:.0%} / without={l2['mean_without_pass_rate']:.0%} / "
                    f"delta={l2['mean_delta']:+.0%}（${res.get('cost_usd') or 0:.4f}）"
                )
        return 0 if res.get("ok") else 2

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
