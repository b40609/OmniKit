"""Routing v4 PR-2（審查分流與 28 格無廠牌職務映射）回歸與證偽測試。

驗證範圍（對照 spec-v4.md 2.3 節與第 3 節 PR-2 外部證偽判準）：
1. 窮舉 28 格（14 任務 × 有／無 --author-class）→ 9 個無廠牌職務唯一映射；hard-bug 與 verifier 拆開防 role 污染；
2. levels.medium 原生支援 code-small／ui-small 之 reviewer_code 跨家審查與 --track（<= 1,500 B、寫入 role=reviewer）；
3. high 以上（major-change、design-decision、hard-bug、verify、architecture）一律走 reviewer_arch（Fable 作者拒用 Neon 降級審）；
4. 守住 dispatch.md:7 與 cross_family_review_guard：單一廠牌維持 source: none；無自動跨家時附可手動派帳號；
5. 修補 v3.1 review-r3.md 缺陷 1：跨 driver 覆寫／顯式外部 --instance 省略 --channel 時不寫出 channel="native" 矛盾紀錄。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import dispatch

POL = dispatch.policy(ROOT / "data")
SAMPLE = dispatch.personal(dispatch.SAMPLE_PROFILE)


def test_exhaustive_28_cells_duty_mapping_and_role_separation() -> None:
    """窮舉 14 任務 × 有／無 --author-class（共 28 格），每格對應唯一內部職務，且 hard-bug 與 verifier 分離。"""
    tasks = list(POL["tasks"].keys())
    assert len(tasks) == 14
    assert set(tasks) == set(dispatch.TASK_DUTY_MAP.keys())

    expected_exec = {
        "docs": ("scout", "author"),
        "readonly": ("scout", "author"),
        "ui-small": ("builder", "author"),
        "code-small": ("builder", "author"),
        "synthesis": ("lead", "author"),
        "major-change": ("lead", "author"),
        "design-decision": ("lead", "author"),
        "accounting": ("risk-lead", "author"),
        "risk": ("risk-lead", "author"),
        "orders": ("risk-lead", "author"),
        "hard-bug": ("debugger", "author"),
        "acceptance-loop": ("debugger", "author"),
        "verify": ("verifier", "reviewer"),
        "architecture": ("architect", "author"),
    }
    expected_rev = {
        "docs": "reviewer_code",
        "readonly": "reviewer_code",
        "ui-small": "reviewer_code",
        "code-small": "reviewer_code",
        "synthesis": "reviewer_arch",
        "major-change": "reviewer_arch",
        "design-decision": "reviewer_arch",
        "accounting": "reviewer_arch",
        "risk": "reviewer_arch",
        "orders": "reviewer_arch",
        "hard-bug": "reviewer_arch",
        "acceptance-loop": "reviewer_arch",
        "verify": "reviewer_arch",
        "architecture": "reviewer_arch",
    }

    seen_duties: set[str] = set()
    for t in tasks:
        exp_d, exp_role = expected_exec[t]
        d_exec = dispatch.duty_for(t)
        assert d_exec == exp_d
        assert dispatch.duty_role(t) == exp_role
        assert dispatch.duty_spec(d_exec)["cross_vendor"] is False
        seen_duties.add(d_exec)

        d_rev = dispatch.duty_for(t, author_class="claude-opus")
        assert d_rev == expected_rev[t]
        assert dispatch.duty_role(t, author_class="claude-opus") == "reviewer"
        assert dispatch.duty_spec(d_rev)["cross_vendor"] is True
        seen_duties.add(d_rev)

    # 9 個內部無廠牌職務全部覆蓋
    assert seen_duties == set(dispatch.DUTIES.keys()) and len(seen_duties) == 9
    # hard-bug 與 verifier 徹底拆開，不污染 role
    assert dispatch.duty_for("hard-bug") == "debugger"
    assert dispatch.duty_role("hard-bug") == "author"
    assert dispatch.duty_for("verify") == "verifier"
    assert dispatch.duty_role("verify") == "reviewer"
    # 歷史投影 role 推導：verify+reviewer → verifier；非 verify+reviewer → 審查職務
    assert dispatch.duty_for("verify", role="reviewer") == "verifier"
    assert dispatch.duty_for("code-small", role="reviewer") == "reviewer_code"
    assert dispatch.duty_for("hard-bug", role="reviewer") == "reviewer_arch"
    # 政策檢查涵蓋職務完整性
    assert dispatch.check(POL, SAMPLE) == []


def test_medium_reviewer_code_supports_cross_vendor_and_track_under_1500b(tmp_path: Path) -> None:
    """PR-2 核心驗收：code-small／ui-small 原生支援跨家 reviewer_code 與 --track，輸出 <= 1,500 B。"""
    mine = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self", "tos_ack": "ok"},
            "ag_a": {"driver": "antigravity", "classes": ["gemini-pro", "gemini-carbon"], "owner": "self", "tos_ack": "ok"},
            "cx_a": {"driver": "codex", "classes": ["codex-sol"], "owner": "self", "tos_ack": "ok"},
        },
        "visibility": "visible",
    }
    table = dispatch.resolved(POL, mine, "claude")

    # Claude 作者改小程式 → 跨家派 Neon xhigh
    b_cl = dispatch.brief_pick(POL, mine, table, None, "code-small", "claude-opus")
    assert b_cl["duty"] == "reviewer_code"
    r_cl = b_cl["review"]
    assert (r_cl["source"], r_cl["duty"], r_cl["class"], r_cl["thinking"]) == (
        "cross_vendor", "reviewer_code", "gemini-pro", "xhigh",
    )

    # 帶 --track 寫入 pending（不報 SystemExit），記錄為 reviewer，且渲染 <= 1,500 bytes
    b_cl.update({"profile": "sample", "work_id": "demo-1", "project": "Demo"})
    bid, ppath = dispatch.write_pending(tmp_path, b_cl)
    assert bid and ppath.is_file()
    pdoc = json.loads(ppath.read_text(encoding="utf-8"))
    assert (pdoc["target"], pdoc["role"], pdoc["class"], pdoc["thinking"], pdoc["instance"]) == (
        "review", "reviewer", "gemini-pro", "xhigh", "ag_a",
    )
    b_cl["brief_id"] = bid
    rendered = dispatch.brief_text(b_cl)
    assert len(rendered.encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES
    assert f"log --from-brief {bid}" in rendered
    assert "gemini-pro" in rendered

    # Gemini 作者改 UI → 跨家派 Opus high
    b_gm = dispatch.brief_pick(POL, mine, table, None, "ui-small", "gemini-pro")
    assert (b_gm["review"]["source"], b_gm["review"]["duty"], b_gm["review"]["class"], b_gm["review"]["thinking"]) == (
        "cross_vendor", "reviewer_code", "claude-opus", "high",
    )

    # Codex 作者改小程式 → 跨家派 Neon xhigh
    b_cx = dispatch.brief_pick(POL, mine, table, None, "code-small", "codex-sol")
    assert (b_cx["review"]["source"], b_cx["review"]["duty"], b_cx["review"]["class"], b_cx["review"]["thinking"]) == (
        "cross_vendor", "reviewer_code", "gemini-pro", "xhigh",
    )

    # docs／readonly 屬純讀檔文件，不自動派程式碼審查（維持與既有測試相容）
    b_docs = dispatch.brief_pick(POL, mine, table, None, "docs", "claude-opus")
    assert b_docs["duty"] == "reviewer_code" and b_docs["review"]["source"] == "none"


def test_single_vendor_and_manual_fallback_guardrails() -> None:
    """守住 dispatch.md:7 與 cross_family_review_guard：單家維持 none；無自動跨家時附可手動派帳號。"""
    claude_only = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self", "tos_ack": "ok"},
        },
        "visibility": "visible",
    }
    t_single = dispatch.resolved(POL, claude_only, "claude")
    for task in ("code-small", "ui-small", "major-change", "hard-bug", "architecture"):
        r = dispatch.brief_pick(POL, claude_only, t_single, None, task, "claude-opus")["review"]
        assert r["source"] == "none", f"單廠牌 {task} 不得自動跨家或同家審查：{r}"
        assert "class" not in r

    # 僅有手動跨家帳號時：source 為 none，但 review.manual 附上可手動派帳號
    manual_ag = [{"instance": "ag_manual", "driver": "antigravity"}]
    r_man = dispatch.brief_pick(POL, claude_only, t_single, None, "code-small", "claude-opus", manual=manual_ag)["review"]
    assert r_man["source"] == "none"
    assert r_man["manual"]["class"] == "gemini-pro"
    assert r_man["manual"]["instances"] == ["ag_manual"]


def test_major_change_and_higher_use_reviewer_arch_and_prefer_neon_xhigh() -> None:
    """high／higher 以上一律走 reviewer_arch；Neon xhigh 已升 T1，靜態政策與編譯計畫均優先以 Neon xhigh 跨家審 Fable 與 Opus。"""
    import routing_compiler

    mine = {
        "instances": {
            "cl_f": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-fable"], "owner": "self", "tos_ack": "ok"},
            "ag_neon": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "ok"},
        },
        "opt_in_classes": ["claude-fable"],
        "visibility": "visible",
    }
    t = dispatch.resolved(POL, mine, "claude")
    b_fable = dispatch.brief_pick(POL, mine, t, None, "major-change", "claude-fable")
    assert b_fable["duty"] == "reviewer_arch"
    assert (b_fable["review"]["source"], b_fable["review"]["class"], b_fable["review"]["thinking"]) == (
        "cross_vendor", "gemini-pro", "xhigh",
    )

    b_hb = dispatch.brief_pick(POL, mine, t, None, "hard-bug", "claude-opus")
    assert b_hb["duty"] == "reviewer_arch"
    assert (b_hb["review"]["source"], b_hb["review"]["class"], b_hb["review"]["thinking"]) == (
        "cross_vendor", "gemini-pro", "xhigh",
    )

    # 編譯計畫與靜態政策完全一致：T1 Neon xhigh 可跨家審查 T1 Fable
    priors = routing_compiler.load_priors(ROOT / "data")
    cp = routing_compiler.compile_plan(POL, mine, priors, status="accepted")
    eff_levels = {
        lv: {**lv_cfg, "second_opinion": cp["reviews_by_level"][lv]}
        for lv, lv_cfg in POL["levels"].items()
    }
    eff_pol = {**POL, "levels": eff_levels, "_model_tiers": cp["model_tiers"]}
    t_cp = dispatch.resolved(eff_pol, mine, "claude")
    r_cp = dispatch.brief_pick(eff_pol, mine, t_cp, None, "major-change", "claude-fable")["review"]
    assert (r_cp["source"], r_cp["class"], r_cp["thinking"]) == ("cross_vendor", "gemini-pro", "xhigh")


def test_cross_driver_override_and_explicit_external_instance_never_write_native_channel() -> None:
    """修補 v3.1 review-r3.md 缺陷 1：跨 driver 覆寫或省略 --channel 但帶外部實例時，不寫 channel='native' 矛盾紀錄。"""
    from types import SimpleNamespace

    # 案例 A：--from-brief 原本是 claudeAgent，改派成 antigravity 的 gemini-pro + --instance ag_alt，未傳 --channel
    pending = {
        "ts": "2026-12-06T00:00:00+00:00",
        "task": "code-small",
        "level": "medium",
        "role": "reviewer",
        "class": "claude-opus",
        "model": "claude-opus-5-5",
        "thinking": "high",
        "channel": "native",
        "instance": "native",
    }
    args_a = SimpleNamespace(
        task=None, role=None, cls="gemini-pro", thinking="high",
        channel=None, instance="ag_alt", duration_sec=None,
        effort_trial=None, trial=None, work="demo-1", project="Demo",
        control=False, verdict="pass", retries=0, escalations=0,
        final_class=None, note=None, origin="field", error=None, error_text=None,
        infra=None, scope=None, scope_capped=False, unverified=False,
        subject_pass="yes", model_ok="yes", defect_kind=None,
        retries_infra=0, retries_quality=0, judged_model=None, judged_thinking=None,
        eval_ref_json=None, review_findings=0,
    )
    dispatch.apply_pending(args_a, pending, pol=POL)
    assert args_a.channel == "delegate_task" and args_a.instance == "ag_alt"

    # 案例 B：不帶 --from-brief，直接 log --instance ag_alt（省略 --channel）亦不得寫出 channel='native'
    args_b = SimpleNamespace(
        task="code-small", role="reviewer", cls="gemini-pro", thinking="high",
        channel=None, instance="ag_alt", duration_sec=12.0,
        effort_trial=None, trial=None, work="demo-1", project="Demo",
        control=False, verdict="pass", retries=0, escalations=0,
        final_class=None, note=None, origin="field", error=None, error_text=None,
        infra=None, scope=None, scope_capped=False, unverified=False,
        subject_pass="yes", model_ok="yes", defect_kind=None,
        retries_infra=0, retries_quality=0, judged_model=None, judged_thinking=None,
        eval_ref_json=None, review_findings=0, level=None, first_pass=None,
    )
    rec = dispatch.make_record(POL, args_b, "2026-12-02-1", "sample", "Demo")
    assert rec["channel"] == "delegate_task" and rec["instance"] == "ag_alt" and rec["role"] == "reviewer"
