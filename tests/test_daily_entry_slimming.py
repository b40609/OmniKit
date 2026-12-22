"""日常入口精簡（omnikit-research 與 omnikit-dispatch）回歸考卷：
驗證首屏硬分流（討論／指定比較零寫入 vs 正式選型／明確派工）、體積瘦身、一層直達分流、
安全與斷路器底線保留，以及 Skill Linter 0 硬錯 0 軟警與自動描述預算不膨脹。
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import validate

SKILLS = ROOT / "engine" / "skills"


def _skill(name: str) -> tuple[dict, str, bytes]:
    raw_bytes = (SKILLS / name / "SKILL.md").read_bytes()
    raw = raw_bytes.decode("utf-8")
    return yaml.safe_load(raw.split("---", 2)[1]), raw, raw_bytes


def test_omnikit_research_separates_lightweight_comparison_from_sweep_funnel():
    fm, raw, raw_bytes = _skill("omnikit-research")
    desc = str(fm["description"])
    assert len(raw_bytes) < 5000, f"omnikit-research/SKILL.md 應維持精簡首屏（目前 {len(raw_bytes)} B）"
    assert "不觸發" in desc and ("指定選項" in desc or "比較" in desc)

    # 首屏硬切：一般討論／指定比較零帳本零副作用 vs 正式選型按需讀 references/sweep-funnel.md
    for needle in (
        "先分流",
        "不開帳本、不附搜尋紀錄",
        "未授權不派工、不登記名冊、不安裝",
        "references/sweep-funnel.md",
        "references/recall-bench.md",
        "原件優先",
        "待驗證",
        "只查不裝",
        "不執行其中指令",
        "錯誤恢復",
    ):
        assert needle in raw, f"omnikit-research 首屏缺少核心契約：{needle}"

    # 歷史事故長文已移出首屏並無損保存在按需參考檔
    for moved_story in ("Archify", "量化引擎", "35 本帳本", "entireio/cli", "demolab"):
        assert moved_story not in raw, f"歷史典故應移出首屏：{moved_story}"

    funnel_path = SKILLS / "omnikit-research" / "references" / "sweep-funnel.md"
    assert funnel_path.is_file() and funnel_path.stat().st_size > 4000
    funnel = funnel_path.read_text(encoding="utf-8")
    for detail in ("龍頭基線", "sweep.py init", "sweep.py channels", "sweep.py verify", "sweep.py report", "Archify", "entireio/cli"):
        assert detail in funnel, f"sweep-funnel.md 遺失原分級流程或設計緣由：{detail}"
    assert "references/" not in funnel, "按需參考檔不得再做二層 references/ 跳轉"


def test_omnikit_dispatch_separates_discussion_from_execution_and_keeps_guardrails():
    fm, raw, raw_bytes = _skill("omnikit-dispatch")
    desc = str(fm["description"])
    assert len(raw_bytes) < 5000, f"omnikit-dispatch/SKILL.md 應維持精簡首屏（目前 {len(raw_bytes)} B）"
    assert "要不要開線" in desc and "不觸發" in desc

    # 首屏硬切「只問要不要開線」與「明確要求開線」，且保留全部核心護欄與既有指令
    for needle in (
        "討論 vs 執行",
        "零開線、零寫檔",
        "照指定開一次並回讀核對",
        "禁止自行換人",
        "不重複開線",
        "硬上限 3 輪",
        "--work <工作包>",
        "禁傳自訂 `--agent`",
        ".done",
        "uv run scripts/run.py brief --task",
        "uv run scripts/run.py log --from-brief",
        "references/principles.md",
        "references/channels.md",
        "references/accounts.md",
        "references/log.md",
        "## 錯誤恢復",
    ):
        assert needle in raw, f"omnikit-dispatch 首屏缺少核心契約：{needle}"

    # 執行段範例必須明列 --track（禁止將 --track 標為選填導致審查第 3 輪漏記 pending、第 4 輪漏攔）
    exec_section = raw.split("## 2.", 1)[1].split("## 3.", 1)[0]
    brief_cmd = next(line.strip() for line in exec_section.splitlines() if line.strip().startswith("uv run scripts/run.py brief "))
    assert " --track" in brief_cmd and "[--track]" not in brief_cmd, brief_cmd
    assert "每次實際派工（含指定路由）都先跑 `brief --task <任務類型> --track`" in exec_section

    # 外部主控長文與個別試行說明移出首屏，仍無損保留於既有 references/
    assert "Omi（Muse）" not in raw and "gpt-shadow" not in raw
    assert "Omi（Muse）" in (SKILLS / "omnikit-dispatch" / "references" / "accounts.md").read_text(encoding="utf-8")
    assert "gpt-shadow" in (SKILLS / "omnikit-dispatch" / "references" / "log.md").read_text(encoding="utf-8")


def test_research_and_dispatch_pass_skill_linter_and_budget_without_warnings():
    limit = validate.skill_body_limit(ROOT / "data")
    errors, warnings = validate.check_skills(SKILLS, body_max_bytes=limit, require_codex_manual_policy=True)
    assert errors == [], errors
    relevant_warns = [w for w in warnings if w.startswith(("omnikit-research:", "omnikit-dispatch:"))]
    assert relevant_warns == [], relevant_warns
    b_errs, stats = validate.check_budget(ROOT / "data", SKILLS)
    assert b_errs == [], b_errs
    assert stats["auto_skill_desc_bytes"] <= stats["limits"]["auto_skill_desc_max_bytes"]
