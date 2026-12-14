"""Routing v4 PR-3（證據層、授權白名單、時間衰減 Beta 後驗、字典序編譯器與簽核流）證偽測試。

覆蓋 spec-v4.md 第 3 節 PR-3 全部外部證偽判準、R3 N-4／N-5 與 PR-2 R1 五項 P2：
- M-01：import-v3 後，三種夾具（三家齊全含 Fable、僅 Claude+Neon、僅 Claude 單廠牌）× 14 任務
  × {無作者, claude-opus, claude-sonnet, gemini-pro, gemini-carbon, codex-sol, claude-fable}
  逐位元組與 PR-2 基準 brief_text 完全一致；
- M-02：隨附 model-priors.yaml 對 v3 預設路由每格皆過職務下限不誤停；
- G-01：非白名單授權帶數值（如 artificialanalysis.ai）或公開 repo 出現 benchmarks.json 必被 validate.py 擋下；
- P1-3：未知模型 local/unknown-coder（tier=null）必被 verifier/architect/risk-lead 排除，僅進 scout/builder 且排末位；
- P1-B：跨家 T2 可進 reviewer_code（<= T3）、跨家 T4 被拒；reviewer_arch 拒低 tier 且作者 null 時要求 <= T2；
- P0-1：無計畫檔下跑不帶 --track 之 brief 對 state 與 repo 零寫檔；
- Beta 90% CI 與三條件提案、plan/apply/rollback、pins 合規檢查與 PR-2 五項 P2 回歸。
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import dispatch
import routing_compiler
import validate

POL = dispatch.policy(ROOT / "data")
PRIORS = routing_compiler.load_priors(ROOT / "data")


def _tree_hashes(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def test_m01_import_v3_byte_identical_across_three_fixtures(tmp_path: Path) -> None:
    """M-01（含 R3 N-4）：三種夾具 × 14 任務 × 全部作者維度，import-v3 後與 PR-2 基準 brief_text 逐位元組一致。"""
    fixtures = {
        "all_three": {
            "instances": {
                "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet", "claude-fable"], "owner": "self", "tos_ack": "ok"},
                "ag_a": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro", "gemini-fast"], "owner": "self", "tos_ack": "ok"},
                "cx_a": {"driver": "codex", "classes": ["codex-sol", "codex-astra", "codex-terra", "codex-luna"], "owner": "self", "tos_ack": "ok"},
            },
            "opt_in_classes": ["claude-fable"],
            "visibility": "visible",
        },
        "claude_and_neon": {
            "instances": {
                "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self", "tos_ack": "ok"},
                "ag_n": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "ok"},
            },
            "visibility": "visible",
        },
        "claude_only": {
            "instances": {
                "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self", "tos_ack": "ok"},
            },
            "visibility": "visible",
        },
    }
    authors = [None, "claude-opus", "claude-sonnet", "gemini-pro", "gemini-carbon", "codex-sol", "claude-fable"]
    tasks = list(POL["tasks"].keys())
    assert len(tasks) == 14

    state = tmp_path / "state"
    routing_compiler.import_v3(ROOT / "data", state, POL)
    eff_pol = dispatch.effective_policy(POL, state)

    checked = 0
    for fname, mine in fixtures.items():
        t_base = dispatch.resolved(POL, mine, "claude")
        t_v4 = dispatch.resolved(eff_pol, mine, "claude")
        for task in tasks:
            for author in authors:
                b_base = dispatch.brief_pick(POL, mine, t_base, None, task, author)
                b_v4 = dispatch.brief_pick(eff_pol, mine, t_v4, None, task, author)
                txt_base = dispatch.brief_text({**b_base, "profile": fname})
                txt_v4 = dispatch.brief_text({**b_v4, "profile": fname})
                assert txt_v4.encode("utf-8") == txt_base.encode("utf-8"), (
                    f"M-01 漂移：{fname} / {task} / author={author}\nBASE:\n{txt_base}\nV4:\n{txt_v4}"
                )
                checked += 1
    assert checked == 3 * 14 * 7

    # 專驗 R2 P1-A 反例：claude_and_neon 下 major-change 維持 Neon 審、hard-bug 同樣優先 Neon
    t_cn = dispatch.resolved(eff_pol, fixtures["claude_and_neon"], "claude")
    r_mc = dispatch.brief_pick(eff_pol, fixtures["claude_and_neon"], t_cn, None, "major-change", "claude-opus")["review"]
    r_hb = dispatch.brief_pick(eff_pol, fixtures["claude_and_neon"], t_cn, None, "hard-bug", "claude-opus")["review"]
    assert r_mc["source"] == "cross_vendor" and r_mc["class"] == "gemini-pro"
    assert (r_hb["source"], r_hb["class"], r_hb["thinking"]) == ("cross_vendor", "gemini-pro", "xhigh")


def test_g01_validate_blocks_non_allowlist_scores_and_repo_benchmarks_json(tmp_path: Path) -> None:
    """G-01：非白名單授權帶數值分數或倉庫內放 benchmarks.json，validate.check_routing_priors 必回錯誤。"""
    # 倉庫現有 model-priors.yaml 必通過
    assert validate.check_routing_priors(ROOT / "data") == []

    # 夾具 1：塞入 artificialanalysis.ai 帶數值分數（非 citation / 含 score）
    d1 = tmp_path / "case1" / "data"
    (d1 / "routing").mkdir(parents=True)
    bad_priors = {
        "schema_version": 1,
        "models": {
            "m-bad": {
                "source": "artificialanalysis.ai",
                "license": "proprietary",
                "checked": "2026-12-06",
                "tiers": {"coding": "T1"},
                "score": 0.91,
            }
        },
    }
    (d1 / "routing" / "model-priors.yaml").write_text(yaml.safe_dump(bad_priors, allow_unicode=True), encoding="utf-8")
    errs1 = validate.check_routing_priors(d1)
    assert errs1 and any("artificialanalysis" in e or "開放白名單" in e or "分數" in e for e in errs1)

    # 夾具 2：白名單授權但偷帶連續分數 0.82 亦必擋
    d2 = tmp_path / "case2" / "data"
    (d2 / "routing").mkdir(parents=True)
    bad_float = {
        "schema_version": 1,
        "models": {
            "m-float": {
                "source": "models.dev",
                "license": "MIT",
                "checked": "2026-12-06",
                "tiers": {"coding": 0.82},
            }
        },
    }
    (d2 / "routing" / "model-priors.yaml").write_text(yaml.safe_dump(bad_float, allow_unicode=True), encoding="utf-8")
    errs2 = validate.check_routing_priors(d2)
    assert errs2 and any("T1–T4" in e or "連續數值" in e for e in errs2)

    # 夾具 3：合法非白名單 citation（零數值、無 tiers）應放行；但放進 benchmarks.json 立刻阻擋
    d3 = tmp_path / "case3" / "data"
    (d3 / "routing").mkdir(parents=True)
    ok_cite = {
        "schema_version": 1,
        "models": {
            "ref-aa": {
                "kind": "citation",
                "source": "artificialanalysis.ai",
                "license": "proprietary",
                "checked": "2026-12-06",
            }
        },
    }
    (d3 / "routing" / "model-priors.yaml").write_text(yaml.safe_dump(ok_cite, allow_unicode=True), encoding="utf-8")
    assert validate.check_routing_priors(d3) == []
    (d3 / "routing" / "benchmarks.json").write_text('{"models": {}}', encoding="utf-8")
    errs3 = validate.check_routing_priors(d3)
    assert errs3 and any("benchmarks.json" in e for e in errs3)


def test_p1_3_unknown_model_excluded_from_high_risk_and_last_in_economy() -> None:
    """P1-3 與 M-02：未知模型 local/unknown-coder（tier=null）不得進 verifier/architect/risk-lead，僅進 scout/builder 且排末位。"""
    mine = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self", "tos_ack": "ok"},
            "ag_a": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro", "gemini-fast"], "owner": "self", "tos_ack": "ok"},
        }
    }
    inv = {
        "instances": {
            "ag_a": {
                "driver": "antigravity",
                "primary_driver": True,
                "models": [
                    {"id": "local/unknown-coder", "filter_status": "keep", "probe_status": "verified", "options": []},
                ],
            }
        }
    }
    compiled = routing_compiler.compile_plan(POL, mine, PRIORS, inventory=inv)

    # 未知模型嚴格排除於 verifier / architect / risk-lead
    for high_risk in ("verifier", "architect", "risk-lead"):
        cls_list = [c["class"] for c in compiled["duties"][high_risk]["candidates"]]
        assert "auto:local/unknown-coder" not in cls_list
        assert compiled["duties"][high_risk]["blocked_capability_floor"] is False  # M-02：隨附 priors 過下限

    # 未知模型可進 scout / builder 但必排末位
    for econ in ("scout", "builder"):
        cls_list = [c["class"] for c in compiled["duties"][econ]["candidates"]]
        assert "auto:local/unknown-coder" in cls_list
        assert cls_list[-1] == "auto:local/unknown-coder"

    # 過期超過 90 天的先驗一律視為 null（絕非 0.70）
    future = datetime(2027, 6, 1, tzinfo=UTC)
    stale_pr = routing_compiler.resolve_model_prior("claude-opus-5-5", PRIORS, now=future)
    assert stale_pr["stale"] is True and all(v is None for v in stale_pr["tiers"].values())


def test_p1_b_reviewer_code_floor_le_t3_and_reviewer_arch_null_author() -> None:
    """P1-B 與 R3 N-5：跨家 T2 可進 reviewer_code（<= T3）、跨家 T4 被拒；reviewer_arch 作者 null 時要求 <= T2。"""
    mine = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "ok"},
            "ag_a": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "ok"},
            "cx_a": {"driver": "codex", "classes": ["codex-sol", "codex-luna"], "owner": "self", "tos_ack": "ok"},
        }
    }
    compiled = routing_compiler.compile_plan(POL, mine, PRIORS)
    med_rev_classes = [o["class"] for o in compiled["reviews_by_level"]["medium"]]
    assert "gemini-pro" in med_rev_classes  # T2 <= T3 放行
    assert "codex-sol" in med_rev_classes   # T2 <= T3 放行
    assert "codex-luna" not in med_rev_classes  # T4 被拒

    # reviewer_arch 比較：作者未知（null）保守要求 <= T2
    assert routing_compiler.check_reviewer_arch_eligible("T1", "T1") is True
    assert routing_compiler.check_reviewer_arch_eligible("T2", "T1") is False
    assert routing_compiler.check_reviewer_arch_eligible("T2", None) is True
    assert routing_compiler.check_reviewer_arch_eligible("T3", None) is False
    assert routing_compiler.check_reviewer_arch_eligible(None, "T3") is False


def test_p0_1_brief_without_track_is_strictly_readonly(tmp_path: Path) -> None:
    """P0-1：無計畫檔時跑不帶 --track 之 brief（含 effective_policy），對 state 零寫檔。"""
    state = tmp_path / "empty_state"
    state.mkdir()
    before = _tree_hashes(state)
    eff = dispatch.effective_policy(POL, state)
    assert eff is POL
    mine = dispatch.personal(dispatch.SAMPLE_PROFILE)
    t = dispatch.resolved(eff, mine, "claude")
    b = dispatch.brief_pick(eff, mine, t, None, "code-small", "claude-opus")
    txt = dispatch.brief_text({**b, "profile": "sample"})
    assert len(txt.encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES
    assert _tree_hashes(state) == before
    assert not routing_compiler.compiled_plan_path(state).exists()


def test_beta_posterior_three_conditions_and_plan_apply_rollback(tmp_path: Path) -> None:
    """Beta 後驗時間衰減與提案三條件缺一不可；plan 寫 pending、apply 備份 plan-history、rollback 秒退。"""
    now = datetime(2026, 12, 6, tzinfo=UTC)
    rows: list[dict] = []
    # 挑戰者 gemini-4-neon 24 筆全過（近期）；現任 claude-opus-5-5 24 筆 10 過 14 敗（近期）
    for i in range(24):
        ts = (now - timedelta(days=i % 10)).isoformat(timespec="seconds")
        rows.append({
            "schema_version": 2, "origin": "field", "role": "reviewer", "task": "code-small",
            "level": "medium", "class": "claude-opus", "model": "claude-opus-5-5", "thinking": "high",
            "judged_model": "gemini-4-neon", "judged_thinking": "xhigh",
            "verdict": "pass", "subject_pass": True, "review_findings": 0,
            "project": "Demo", "work_id": f"neon-{i}", "ts": ts,
        })
        rows.append({
            "schema_version": 2, "origin": "field", "role": "reviewer", "task": "code-small",
            "level": "medium", "class": "gemini-pro", "model": "gemini-4-neon", "thinking": "high",
            "judged_model": "claude-opus-5-5", "judged_thinking": "high",
            "verdict": "pass", "subject_pass": (i < 10), "review_findings": 0 if i < 10 else 2,
            "project": "Demo", "work_id": f"opus-{i}", "ts": ts,
        })
    # 作者自評紀錄不得計入後驗
    rows.append({
        "schema_version": 2, "origin": "field", "role": "author", "task": "code-small",
        "level": "medium", "class": "codex-luna", "model": "gpt-6-luna", "thinking": "high",
        "verdict": "pass", "first_pass": True, "model_ok": True,
        "project": "Demo", "work_id": "self-eval", "ts": now.isoformat(timespec="seconds"),
    })
    posts = routing_compiler.compute_posteriors(rows, POL, PRIORS, now=now)
    c_post = posts[("builder", "gemini-4-neon", "xhigh")]
    i_post = posts[("builder", "claude-opus-5-5", "high")]
    assert ("builder", "gpt-6-luna", "high") not in posts  # 作者自評不採計
    assert c_post["n_raw"] == 24 and c_post["n_eff"] > 15.0
    ok_swap, _ = routing_compiler.should_propose_swap(c_post, i_post)
    assert ok_swap is True

    # 舊紀錄衰減導致 n_eff < 8.0 時即使 n_raw >= 20 仍不得提案
    old_rows = [{**r, "ts": (now - timedelta(days=90)).isoformat(timespec="seconds")} for r in rows if r["role"] == "reviewer"]
    old_posts = routing_compiler.compute_posteriors(old_rows, POL, PRIORS, now=now)
    old_c = old_posts[("builder", "gemini-4-neon", "xhigh")]
    assert old_c["n_raw"] == 24 and old_c["n_eff"] < 8.0
    assert routing_compiler.should_propose_swap(old_c, i_post)[0] is False

    # 完整簽核流：先驗 P1-1（零 log 與現任勝出皆不產提案），再以挑戰者 24 筆勝出觸發 plan → apply → rollback
    state = tmp_path / "flow"
    mine = dispatch.personal(dispatch.SAMPLE_PROFILE)
    routing_compiler.import_v3(ROOT / "data", state, POL, mine, now=now)
    p_empty = routing_compiler.plan(ROOT / "data", state, POL, mine, now=now, rows=[])
    assert p_empty["has_pending"] is False and p_empty["diffs"] == []
    assert not routing_compiler.pending_plan_path(state).exists()

    # 現任（gemini-4-neon xhigh）勝過挑戰者（claude-opus-5-5 high）時，不應提出替換
    p_inc_wins = routing_compiler.plan(ROOT / "data", state, POL, mine, now=now, rows=rows)
    assert p_inc_wins["has_pending"] is False

    # 挑戰者（claude-opus-5-5 high）24 筆全過勝過現任（gemini-4-neon xhigh）24 筆 10 過 14 敗 -> 滿足三條件才提案
    challenger_rows: list[dict] = []
    for i in range(24):
        ts = (now - timedelta(days=i % 10)).isoformat(timespec="seconds")
        challenger_rows.append({
            "schema_version": 2, "origin": "field", "role": "reviewer", "task": "code-small",
            "level": "medium", "class": "gemini-pro", "model": "gemini-4-neon", "thinking": "high",
            "judged_model": "claude-opus-5-5", "judged_thinking": "high",
            "verdict": "pass", "subject_pass": True, "review_findings": 0,
            "project": "Demo", "work_id": f"win-opus-{i}", "ts": ts,
        })
        challenger_rows.append({
            "schema_version": 2, "origin": "field", "role": "reviewer", "task": "code-small",
            "level": "medium", "class": "claude-opus", "model": "claude-opus-5-5", "thinking": "high",
            "judged_model": "gemini-4-neon", "judged_thinking": "xhigh",
            "verdict": "pass", "subject_pass": (i < 10), "review_findings": 0 if i < 10 else 2,
            "project": "Demo", "work_id": f"lose-neon-{i}", "ts": ts,
        })
    p_res = routing_compiler.plan(ROOT / "data", state, POL, mine, now=now, rows=challenger_rows)
    assert p_res["has_pending"] is True and routing_compiler.pending_plan_path(state).is_file()
    assert any("claude-opus" in e["reason"] for e in p_res["evidence"])
    # plan 尚未 apply 前，compiled-plan.json 仍維持原 import-v3
    assert routing_compiler.load_compiled_plan(state)["source"] == "import-v3"
    a_res = routing_compiler.apply(state, now=now)
    assert a_res["applied"] is True and a_res["backup_path"] is not None
    assert not routing_compiler.pending_plan_path(state).exists()
    assert routing_compiler.load_compiled_plan(state)["source"] == "compiler"
    rb_res = routing_compiler.rollback(state, now=now)
    assert rb_res["rolled_back"] is True
    assert routing_compiler.load_compiled_plan(state)["source"] == "import-v3"


def test_pins_validation_and_pr2_review_five_p2_regressions(tmp_path: Path) -> None:
    """pins 合規檢核 ＋ PR-2 R1 PASS 五項 P2 完整回歸。"""
    # pins 指向不存在類別必報錯；合法 pin 排第 1
    bad_mine = {"pins": {"lead": "nonexistent-model"}}
    assert any("不存在" in e for e in dispatch.check(POL, bad_mine))
    with pytest.raises(ValueError):
        routing_compiler.compile_plan(POL, bad_mine, PRIORS)

    good_mine = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "ok"},
            "ag_a": {"driver": "antigravity", "classes": ["gemini-pro", "gemini-carbon"], "owner": "self", "tos_ack": "ok"},
        },
        "pins": {"lead": "gemini-pro"},
    }
    cp = routing_compiler.compile_plan(POL, good_mine, PRIORS)
    assert cp["duties"]["lead"]["candidates"][0]["class"] == "gemini-pro"
    assert cp["duties"]["lead"]["candidates"][0]["pinned"] is True

    # PR-2 P2-1：docs／readonly 維持「這一級政策沒有設第二意見審查」且不附 same_vendor
    cl_only = {"instances": {"cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self"}}}
    t_cl = dispatch.resolved(POL, cl_only, "claude")
    r_docs = dispatch.brief_pick(POL, cl_only, t_cl, None, "docs", "claude-sonnet")["review"]
    assert r_docs["source"] == "none" and "沒有設第二意見審查" in r_docs["why"] and "same_vendor" not in r_docs

    # PR-2 P2-2：sonnet-trial 按 role 分組，medium 審查紀錄不混入作者統計基準
    sonnet_rows = [
        {"schema_version": 2, "origin": "field", "level": "medium", "task": "code-small",
         "class": "claude-opus", "model": "claude-opus-5-5", "thinking": "high",
         "role": "reviewer", "verdict": "pass", "model_ok": True, "first_pass": True, "ts": "2026-12-06T00:00:00Z"},
        {"schema_version": 2, "origin": "field", "level": "medium", "task": "code-small",
         "class": "claude-sonnet", "model": "claude-sonnet-5-5", "thinking": "medium",
         "role": "author", "verdict": "fail", "model_ok": False, "first_pass": False, "ts": "2026-12-06T00:01:00Z"},
    ]
    st = dispatch.stats(POL, sonnet_rows)
    assert st["trials"]["sonnet-trial"][0]["baseline_n"] == 0  # reviewer 紀錄不混入作者基準

    # PR-2 P2-3 & P2-4：duty_for 對 prework/judge 回 None，verify 區分 verifier 與 reviewer_arch
    assert dispatch.duty_for("major-change", role="prework") is None
    assert dispatch.duty_for("code-small", role="judge") is None
    assert dispatch.duty_for("verify", role="reviewer") == "verifier"
    assert dispatch.duty_for("verify", role="reviewer", target="review") == "reviewer_arch"
    assert dispatch.duty_for("verify", author_class="claude-opus") == "reviewer_arch"

    # PR-2 P2-5：headless profile 推導外部管道走 agy_cli 而非強制 delegate_task
    headless_mine = {"visibility": "headless"}
    args_h = SimpleNamespace(
        task="code-small", role="reviewer", cls="gemini-pro", thinking="high",
        channel=None, instance="ag_alt", duration_sec=5.0,
        effort_trial=None, trial=None, work="demo-h", project="Demo",
        control=False, verdict="pass", retries=0, escalations=0,
        final_class=None, note=None, origin="field", error=None, error_text=None,
        infra=None, scope=None, scope_capped=False, unverified=False,
        subject_pass="yes", model_ok="yes", defect_kind=None,
        retries_infra=0, retries_quality=0, judged_model=None, judged_thinking=None,
        eval_ref_json=None, review_findings=0, level=None, first_pass=None,
    )
    rec_h = dispatch.make_record(POL, args_h, "2026-12-02-1", "sample", "Demo", mine=headless_mine)
    assert rec_h["channel"] == "agy_cli" and rec_h["instance"] == "ag_alt"

    # 本機私有基準快取刷新：失敗保留上一份有效快取
    bm_st = tmp_path / "bm"
    doc1, err1 = routing_compiler.refresh_benchmarks(
        bm_st,
        lambda: {"aider": {"axis": "coding", "checked": "2026-12-06", "entries": [{"model": "claude-opus-5-5", "score": 90.0, "at": "xhigh"}]}},
    )
    assert err1 is None and doc1["models"]["claude-opus-5-5"]["tiers"]["coding"] == "T1"
    doc2, err2 = routing_compiler.refresh_benchmarks(bm_st, lambda: (_ for _ in ()).throw(RuntimeError("network down")))
    assert err2 is not None and doc2["models"]["claude-opus-5-5"]["tiers"]["coding"] == "T1"


def test_r1_p1_2_pins_cannot_bypass_hard_floor_or_terms_and_task_key_works(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR-3 R1 P1-2 / P2-1 / P2-2：pin 嚴禁繞過高風險硬下限與規約 forbidden；任務名作鍵必生效。"""
    mine = dispatch.personal(dispatch.SAMPLE_PROFILE)

    # 1. T3 模型（claude-sonnet）不可 pin 到硬下限 T1 之 architect，validate_pins / check / compile_plan 全擋
    m_arch = {**mine, "pins": {"architect": "claude-sonnet"}}
    v_errs = routing_compiler.validate_pins(POL, m_arch, priors=PRIORS)
    assert v_errs and any("硬下限" in e and "architect" in e for e in v_errs)
    assert any("硬下限" in e for e in dispatch.check(POL, m_arch))
    with pytest.raises(ValueError, match="硬下限"):
        routing_compiler.compile_plan(POL, m_arch, PRIORS)

    # 2. T3 模型（gemini-fast）不可 pin 到硬下限 T2 之 verifier
    m_ver = {**mine, "pins": {"verifier": "gemini-fast"}}
    assert any("verifier" in e and "硬下限" in e for e in routing_compiler.validate_pins(POL, m_ver, priors=PRIORS))

    # 3. 任務名作鍵（orders -> risk-lead）且達 T1 硬下限必通過並置頂
    m_task = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "ok"},
            "ag_a": {"driver": "antigravity", "classes": ["gemini-carbon"], "owner": "self", "tos_ack": "ok"},
        },
        "pins": {"orders": "claude-opus"},
    }
    assert routing_compiler.validate_pins(POL, m_task, priors=PRIORS) == []
    cp = routing_compiler.compile_plan(POL, m_task, PRIORS)
    assert cp["duties"]["risk-lead"]["candidates"][0]["class"] == "claude-opus"
    assert cp["duties"]["risk-lead"]["candidates"][0]["pinned"] is True

    # 4. P2-1：dispatch.check 傳入 terms 擋下 forbidden pin（包含未列該 driver 實例的預設 auth_mode）
    import accounts

    monkeypatch.setattr(accounts, "terms_row", lambda _t, _d, _a=None: ("test", {"auto_dispatch": "forbidden"}))
    m_forbid = {"pins": {"lead": "claude-opus"}}  # 無 instances 也必以預設 auth_mode 攔截
    chk_errs = dispatch.check(POL, m_forbid)
    assert any("provider-terms.md" in e and "forbidden" in e for e in chk_errs)


def test_r1_p1_3_compiled_reviewer_arch_enforces_tier_and_preserves_governance_flags(tmp_path: Path) -> None:
    """PR-3 R1 P1-3：reviewer_arch 排除 T3/T4、保留 usage_gate/author_families，且 brief_pick 強制 <= author_tier。"""
    mine_full = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet", "claude-fable"], "owner": "self", "tos_ack": "ok"},
            "ag_a": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro", "gemini-fast"], "owner": "self", "tos_ack": "ok"},
            "cx_a": {"driver": "codex", "classes": ["codex-sol", "codex-luna"], "owner": "self", "tos_ack": "ok"},
        },
        "opt_in_classes": ["claude-fable"],
        "visibility": "visible",
    }
    cp = routing_compiler.compile_plan(POL, mine_full, PRIORS, status="accepted")

    # 1. high/architecture 審查清單絕不含 T3/T4（gemini-fast / claude-sonnet / codex-luna）
    high_revs = cp["reviews_by_level"]["high"]
    high_classes = [o["class"] for o in high_revs]
    assert "gemini-fast" not in high_classes
    assert "claude-sonnet" not in high_classes
    assert "codex-luna" not in high_classes
    # 治理欄位保留：codex-sol 維持 usage_gate=below_threshold；claude-fable 維持 author_families=['gemini']
    sol_opt = next(o for o in high_revs if o["class"] == "codex-sol")
    assert sol_opt.get("usage_gate") == "below_threshold"
    fable_opt = next(o for o in high_revs if o["class"] == "claude-fable")
    assert fable_opt.get("author_families") == ["gemini"]

    # 2. 寫入 compiled-plan.json 並走 effective_policy -> resolved -> brief_pick 端到端實測
    state = tmp_path / "st"
    cpath = routing_compiler.compiled_plan_path(state)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    cpath.write_text(json.dumps(cp, ensure_ascii=False, indent=2), encoding="utf-8")
    eff = dispatch.effective_policy(POL, state)

    # 2a. 作者 claude-opus（T1），所有 T1 跨家不可用（只剩 T2 codex-sol 與 T3 gemini-fast）-> 絕不降級誤派
    mine_no_t1_cross = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "ok"},
            "ag_a": {"driver": "antigravity", "classes": ["gemini-fast"], "owner": "self", "tos_ack": "ok"},
            "cx_a": {"driver": "codex", "classes": ["codex-sol"], "owner": "self", "tos_ack": "ok"},
        },
        "visibility": "visible",
    }
    t_no_t1 = dispatch.resolved(eff, mine_no_t1_cross, "claude")
    rev_t1 = dispatch.brief_pick(eff, mine_no_t1_cross, t_no_t1, None, "major-change", "claude-opus")["review"]
    assert rev_t1["source"] == "none", f"T1 作者不應降級派 T2/T3 審查：{rev_t1}"

    # 2a-bis. 跨家提供升格 T1 之 gemini-pro（Neon xhigh）時，編譯計畫放行審查 T1 claude-opus／claude-fable
    mine_t1_neon = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-fable"], "owner": "self", "tos_ack": "ok"},
            "ag_a": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "ok"},
        },
        "opt_in_classes": ["claude-fable"],
        "visibility": "visible",
    }
    t_t1_neon = dispatch.resolved(eff, mine_t1_neon, "claude")
    for author_t1 in ("claude-opus", "claude-fable"):
        rev_neon = dispatch.brief_pick(eff, mine_t1_neon, t_t1_neon, None, "major-change", author_t1)["review"]
        assert (rev_neon["source"], rev_neon["class"], rev_neon["thinking"]) == ("cross_vendor", "gemini-pro", "xhigh")

    # 2b. 作者 gemini-orchestrator（T2），只剩 codex-sol（T2）時，用量未超標可派、超標受 usage_gate 攔截
    mine_t2 = {
        "instances": {
            "ag_a": {"driver": "antigravity", "classes": ["gemini-orchestrator"], "owner": "self", "tos_ack": "ok"},
            "cx_a": {"driver": "codex", "classes": ["codex-sol"], "owner": "self", "tos_ack": "ok"},
        },
        "visibility": "visible",
    }
    t_ok = dispatch.resolved(eff, mine_t2, "antigravity", usage={"cx_a": {"pct": 30.0, "threshold": 70, "over": False}})
    rev_ok = dispatch.brief_pick(eff, mine_t2, t_ok, None, "major-change", "gemini-orchestrator")["review"]
    assert rev_ok["source"] == "cross_vendor" and rev_ok["class"] == "codex-sol"

    t_over = dispatch.resolved(eff, mine_t2, "antigravity", usage={"cx_a": {"pct": 85.0, "threshold": 70, "over": True}})
    rev_over = dispatch.brief_pick(eff, mine_t2, t_over, None, "major-change", "gemini-orchestrator")["review"]
    assert rev_over["source"] == "none"


def test_r1_p1_4_g01_blocks_citation_scores_and_extra_top_keys(tmp_path: Path) -> None:
    """PR-3 R1 P1-4：MIT+citation 夾帶分數／字串分數，或 models 外頂層夾帶 leaderboard，validate 必全擋。"""
    # 1. R1 重現腳本 A（頂層 leaderboard + MIT citation 帶 tiers/quality_index）
    d1 = tmp_path / "repro_a" / "data"
    (d1 / "routing").mkdir(parents=True)
    (d1 / "routing" / "model-priors.yaml").write_text(
        "leaderboard: {gpt-x: 0.93, claude-y: 0.88}\n"
        "models:\n"
        "  m1:\n"
        "    kind: citation\n"
        "    source: artificialanalysis.ai\n"
        "    license: MIT\n"
        "    checked: '2026-12-01'\n"
        "    tiers: {coding: 0.93}\n"
        "    quality_index: 0.88\n",
        encoding="utf-8",
    )
    errs1 = validate.check_routing_priors(d1)
    assert any("leaderboard" in e for e in errs1)
    assert any("citation" in e and "tiers" in e for e in errs1)
    assert any("quality_index" in e or "分數" in e for e in errs1)

    # 2. 字串偽裝分數（"0.93" / "92%"）亦必擋
    d2 = tmp_path / "str_score" / "data"
    (d2 / "routing").mkdir(parents=True)
    (d2 / "routing" / "model-priors.yaml").write_text(
        "schema_version: 1\n"
        "models:\n"
        "  m2:\n"
        "    kind: citation\n"
        "    source: models.dev\n"
        "    license: MIT\n"
        "    checked: '2026-12-06'\n"
        "    note: '0.93'\n",
        encoding="utf-8",
    )
    errs2 = validate.check_routing_priors(d2)
    assert errs2 and any("0.93" in e or "數值" in e for e in errs2)


def test_r1_p2_apply_hash_guard_multi_rollback_fallback_and_judged_model(tmp_path: Path) -> None:
    """PR-3 R1 P2-3 / P2-4 / P2-5：apply 基準雜湊防盲蓋、連續多步 rollback、審查全篩空回退、缺 judged_model 不錯歸審查者。"""
    now = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    state = tmp_path / "st_p2"
    mine = dispatch.personal(dispatch.SAMPLE_PROFILE)
    routing_compiler.import_v3(ROOT / "data", state, POL, mine, now=now)

    # 1. P2-3a：plan 之後現行計畫被外部改寫，apply 預設拒覆蓋，--force 才放行
    mine_p1 = {**mine, "pins": {"builder": "claude-opus"}}
    res1 = routing_compiler.plan(ROOT / "data", state, POL, mine_p1, now=now + timedelta(seconds=1), rows=[])
    assert res1["has_pending"] is True
    cpath = routing_compiler.compiled_plan_path(state)
    tampered = json.loads(cpath.read_text(encoding="utf-8"))
    tampered["external_edit"] = True
    cpath.write_text(json.dumps(tampered, ensure_ascii=False, indent=2), encoding="utf-8")
    with pytest.raises(ValueError, match="拒絕盲覆蓋"):
        routing_compiler.apply(state, now=now + timedelta(seconds=2))
    ap1 = routing_compiler.apply(state, now=now + timedelta(seconds=3), force=True)
    assert ap1["applied"] is True

    # 2. P2-3b：再簽核第二版，接著連續 rollback 兩次應分別退回 v1（compiler）與 v0（import-v3），且留下 pre-rollback 備份
    mine_p2 = {**mine, "pins": {"lead": "claude-opus"}}
    res2 = routing_compiler.plan(ROOT / "data", state, POL, mine_p2, now=now + timedelta(seconds=4), rows=[])
    assert res2["has_pending"] is True
    ap2 = routing_compiler.apply(state, now=now + timedelta(seconds=5))
    assert ap2["applied"] is True

    rb1 = routing_compiler.rollback(state, now=now + timedelta(seconds=6))
    assert rb1["rolled_back"] is True and rb1["pre_rollback_backup"] is not None
    assert Path(rb1["pre_rollback_backup"]).name.startswith("pre-rollback-")
    assert routing_compiler.load_compiled_plan(state)["source"] == "compiler"

    rb2 = routing_compiler.rollback(state, now=now + timedelta(seconds=7))
    assert rb2["rolled_back"] is True and rb2["restored_from"] != rb1["restored_from"]
    assert routing_compiler.load_compiled_plan(state)["source"] == "import-v3"

    # 3. P2-4：compiled-plan.json 審查清單原非空但所指類別全改名消失時，effective_policy 回退保留靜態 second_opinion
    st_fb = tmp_path / "st_fb"
    fb_path = routing_compiler.compiled_plan_path(st_fb)
    fb_path.parent.mkdir(parents=True, exist_ok=True)
    fb_path.write_text(json.dumps({
        "status": "accepted",
        "routes_by_level": {},
        "reviews_by_level": {"high": [{"class": "renamed-removed-model", "thinking": "high"}]},
    }, ensure_ascii=False), encoding="utf-8")
    eff_fb = dispatch.effective_policy(POL, st_fb)
    assert eff_fb["levels"]["high"]["second_opinion"] == POL["levels"]["high"]["second_opinion"]

    # 4. P2-5：非 verify 審查缺 judged_model 且 subject_pass=False 時跳過，不錯歸審查者自己模型
    missing_jm_rows = [
        {
            "schema_version": 2, "origin": "field", "role": "reviewer", "task": "code-small",
            "level": "medium", "class": "claude-opus", "model": "claude-opus-5-5", "thinking": "high",
            "verdict": "pass", "subject_pass": False, "review_findings": 3,
            "project": "Demo", "work_id": f"no-jm-{i}", "ts": now.isoformat(timespec="seconds"),
        }
        for i in range(5)
    ]
    posts_jm = routing_compiler.compute_posteriors(missing_jm_rows, POL, PRIORS, now=now)
    assert posts_jm == {}
