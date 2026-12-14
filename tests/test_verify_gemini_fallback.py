"""verify 優先 Neon xhigh（順位 gemini-pro → claude-opus → gemini-carbon → codex-sol）與同桶冷卻回歸測試。
實例名與帳號資料全部為假代號，不讀寫真實家目錄。"""
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))
import account_pool as ap
import dispatch
import routing_compiler

POL = dispatch.policy(ROOT / "data")
GPT_CLASSES = ["codex-sol", "codex-astra", "codex-terra", "codex-luna"]
GEM_CLASSES = ["gemini-carbon", "gemini-pro", "gemini-fast"]
LEGACY_GEM_CLASSES = ["gemini-carbon", "gemini-fast"]  # 未提供 Neon 的舊實例


def test_verify_route_order_neon_then_claude_then_carbon_then_codex_sol():
    """三家都有時，verify 順位為 gemini-pro xhigh → claude-opus xhigh → gemini-carbon high → codex-sol xhigh（gpt-shadow 仍在最後）。"""
    mine = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"]},
            "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
            "ag_main": {"driver": "antigravity", "classes": GEM_CLASSES},
        }
    }
    table = dispatch.resolved(POL, mine, "antigravity")
    routes = [o for o in table["verify"]["options"] if o["kind"] == "route"]
    assert [(o["class"], o["thinking"]) for o in routes] == [
        ("gemini-pro", "xhigh"),
        ("claude-opus", "xhigh"),
        ("gemini-carbon", "high"),
        ("codex-sol", "xhigh"),
    ]
    b = dispatch.brief_pick(POL, mine, table, None, "verify", None)
    assert (b["primary"]["class"], b["primary"]["thinking"]) == ("gemini-pro", "xhigh")
    assert (b["backup"]["class"], b["backup"]["thinking"]) == ("claude-opus", "xhigh")

    # 無 Neon 的舊實例：自動退回 claude-opus xhigh → gemini-carbon high
    legacy_mine = {
        "instances": {
            "cl_a": mine["instances"]["cl_a"],
            "cx_a": mine["instances"]["cx_a"],
            "ag_main": {"driver": "antigravity", "classes": LEGACY_GEM_CLASSES},
        }
    }
    b_leg = dispatch.brief_pick(POL, legacy_mine, dispatch.resolved(POL, legacy_mine, "antigravity"), None, "verify", None)
    assert (b_leg["primary"]["class"], b_leg["primary"]["thinking"]) == ("claude-opus", "xhigh")
    assert (b_leg["backup"]["class"], b_leg["backup"]["thinking"]) == ("gemini-carbon", "high")


def test_verify_without_claude_uses_gemini_primary_and_codex_backup():
    """無 Claude、有 Gemini 與 Codex 時，verify 主路由優先吃 gemini-pro xhigh（無 Neon 實例退 gemini-carbon high），codex-sol xhigh 留作備援。"""
    mine = {
        "instances": {
            "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
            "ag_main": {"driver": "antigravity", "classes": GEM_CLASSES},
        }
    }
    table = dispatch.resolved(POL, mine, "antigravity")
    b = dispatch.brief_pick(POL, mine, table, None, "verify", None)
    assert (b["primary"]["class"], b["primary"]["thinking"], b["primary"]["instance"]) == (
        "gemini-pro",
        "xhigh",
        "ag_main",
    )
    assert (b["backup"]["class"], b["backup"]["thinking"], b["backup"]["instance"]) == (
        "codex-sol",
        "xhigh",
        "cx_a",
    )

    legacy_mine = {
        "instances": {
            "cx_a": mine["instances"]["cx_a"],
            "ag_main": {"driver": "antigravity", "classes": LEGACY_GEM_CLASSES},
        }
    }
    b_leg = dispatch.brief_pick(POL, legacy_mine, dispatch.resolved(POL, legacy_mine, "antigravity"), None, "verify", None)
    assert (b_leg["primary"]["class"], b_leg["primary"]["thinking"], b_leg["primary"]["instance"]) == (
        "gemini-carbon",
        "high",
        "ag_main",
    )
    assert (b_leg["backup"]["class"], b_leg["backup"]["thinking"], b_leg["backup"]["instance"]) == (
        "codex-sol",
        "xhigh",
        "cx_a",
    )


def test_verify_falls_back_cleanly_when_either_gemini_or_codex_is_depleted():
    """無 Claude 時，Codex 見底仍可走 gemini-pro xhigh；Gemini 桶不可用時則自動退回 codex-sol xhigh。"""
    mine = {
        "instances": {
            "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
            "ag_main": {"driver": "antigravity", "classes": GEM_CLASSES},
        }
    }
    t_codex_gone = dispatch.resolved(POL, mine, "antigravity", depleted={"cx_a": "5 小時額度已見底（測試）"})
    b1 = dispatch.brief_pick(POL, mine, t_codex_gone, None, "verify", None)
    assert (b1["primary"]["class"], b1["primary"]["thinking"], b1["primary"]["instance"]) == (
        "gemini-pro",
        "xhigh",
        "ag_main",
    )
    assert b1["backup"] is None

    t_gem_gone = dispatch.resolved(
        POL,
        mine,
        "antigravity",
        judge=lambda iid, model: (False, "Gemini 冷卻（測試）") if model in ("gemini-4-neon", "gemini-4-carbon") else (True, "ok"),
    )
    b2 = dispatch.brief_pick(POL, mine, t_gem_gone, None, "verify", None)
    assert (b2["primary"]["class"], b2["primary"]["thinking"], b2["primary"]["instance"]) == (
        "codex-sol",
        "xhigh",
        "cx_a",
    )
    assert b2["backup"] is None


def test_verify_cross_family_review_guard_still_enforced():
    """verify 跨家審查仍嚴守不同家與對等層級：單家 Gemini 不自審；雙家時 T1 Gemini 作者由對等 T1 codex-astra 審、GPT 作者由 gemini-pro 審。"""
    gem_only = {"instances": {"ag_main": {"driver": "antigravity", "classes": GEM_CLASSES}}}
    t_only = dispatch.resolved(POL, gem_only, "antigravity")
    b_only = dispatch.brief_pick(POL, gem_only, t_only, None, "verify", None)
    assert (b_only["primary"]["class"], b_only["primary"]["thinking"]) == ("gemini-pro", "xhigh")
    b_self = dispatch.brief_pick(POL, gem_only, t_only, None, "verify", "gemini-pro")
    assert b_self["review"]["source"] == "none" and not b_self["review"].get("class")

    gem_gpt = {
        "instances": {
            "ag_main": {"driver": "antigravity", "classes": GEM_CLASSES},
            "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
        }
    }
    t_both = dispatch.resolved(POL, gem_gpt, "antigravity")
    r_gem = dispatch.brief_pick(POL, gem_gpt, t_both, None, "verify", "gemini-pro")["review"]
    assert (r_gem["source"], r_gem["class"], r_gem["thinking"]) == ("cross_vendor", "codex-astra", "xhigh")
    r_gpt = dispatch.brief_pick(POL, gem_gpt, t_both, None, "verify", "codex-sol")["review"]
    assert (r_gpt["source"], r_gpt["class"], r_gpt["thinking"]) == ("cross_vendor", "gemini-pro", "xhigh")


def test_verify_plain_brief_emits_no_self_review_log_command_when_only_gemini_is_available():
    """單家 Gemini 下指定 --author-class gemini-pro 時，純文字 brief_text 不得退回主路由印出同模型自審 log 指令。"""
    gem_only = {"instances": {"ag_main": {"driver": "antigravity", "classes": GEM_CLASSES}}}
    t_only = dispatch.resolved(POL, gem_only, "antigravity")
    b_self = dispatch.brief_pick(POL, gem_only, t_only, None, "verify", "gemini-pro")
    b_self["work_id"] = "probe-self"
    rendered = dispatch.brief_text(b_self)
    assert "審查（作者 gemini-pro）：" in rendered
    assert not any(line.startswith(("log：", "改用備援時 log：")) for line in rendered.splitlines()), rendered

    # 對照：未帶 --author-class 的一般 verify 主路由與有跨家審查者時，仍正常輸出 log 指令
    b_primary = dispatch.brief_pick(POL, gem_only, t_only, None, "verify", None)
    assert any(line.startswith("log：") and "--class gemini-pro" in line for line in dispatch.brief_text(b_primary).splitlines())

    gem_gpt = {
        "instances": {
            "ag_main": {"driver": "antigravity", "classes": GEM_CLASSES},
            "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
        }
    }
    t_both = dispatch.resolved(POL, gem_gpt, "antigravity")
    b_cross = dispatch.brief_pick(POL, gem_gpt, t_both, None, "verify", "gemini-pro")
    assert any(line.startswith("log：") and "--class codex-astra" in line for line in dispatch.brief_text(b_cross).splitlines())


def test_neon_xhigh_global_routes_and_real_account_pool_bucket_cooldown(tmp_path: Path):
    """三家含 Fable 與單家 Gemini 皆全域優先 Neon xhigh；實測 account_pool 同桶冷卻退跨家、model_forbidden 才退 Carbon。"""
    t0 = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
    mine = {
        "instances": {
            "ag_main": {"driver": "antigravity", "classes": GEM_CLASSES},
            "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-fable"]},
        },
        "opt_in_classes": ["claude-fable"],
    }
    all_high_tasks = (
        "synthesis", "major-change", "design-decision",
        "accounting", "risk", "orders",
        "hard-bug", "acceptance-loop", "verify", "architecture",
    )
    # 1. 三家含 Fable 正常狀態：全部高階／難題／驗收／架構主路由與跨家審查均優先 Neon xhigh
    table = dispatch.resolved(POL, mine, "antigravity")
    for task in all_high_tasks:
        picked = dispatch.brief_pick(POL, mine, table, None, task, data=ROOT / "data")
        assert picked.get("floor_blocked") is None, (task, picked.get("floor_blocked"))
        assert (picked["primary"]["model"], picked["primary"]["thinking"], picked["primary"]["thinking_name"]) == (
            "gemini-4-neon", "xhigh", "thought_level",
        ), (task, picked["primary"])
        for author in ("claude-opus", "claude-fable", "codex-sol"):
            review = dispatch.brief_pick(POL, mine, table, None, task, author, data=ROOT / "data")["review"]
            assert (review["source"], review["model"], review["thinking"]) == (
                "cross_vendor", "gemini-4-neon", "xhigh",
            ), (task, author, review)
        for author in ("gemini-pro", "gemini-carbon"):
            review = dispatch.brief_pick(POL, mine, table, None, task, author, data=ROOT / "data")["review"]
            assert review["source"] == "cross_vendor" and not review["class"].startswith("gemini-")

    # 2. 單家 Gemini：全部高階／T1／難題／架構均由 Neon xhigh 承接、不觸發硬下限停派且絕不自審
    only = {"instances": {"ag_main": {"driver": "antigravity", "classes": GEM_CLASSES}}}
    t_only = dispatch.resolved(POL, only, "antigravity")
    for task in all_high_tasks:
        res = dispatch.brief_pick(POL, only, t_only, None, task, "gemini-pro", data=ROOT / "data")
        assert res.get("floor_blocked") is None
        assert (res["primary"]["class"], res["primary"]["thinking"]) == ("gemini-pro", "xhigh")
        assert res["review"]["source"] == "none"

    # 3. 真實 account_pool 同桶冷卻（quota_exhausted）：同帳號 Neon 與 Carbon 同時冷卻，退至跨家 Claude／Codex
    st_quota = tmp_path / "quota"
    ap.record_error(st_quota, "ag_main", "quota_exhausted", driver="antigravity", model="gemini-4-neon", now=t0)
    doc_q = ap.load_state(st_quota)
    assert ap.is_blocked(doc_q, "ag_main", driver="antigravity", model="gemini-4-neon", now=t0)[0] is True
    assert ap.is_blocked(doc_q, "ag_main", driver="antigravity", model="gemini-4-carbon", now=t0)[0] is True

    def judge_q(iid: str, model: str):
        drv = mine["instances"][iid]["driver"]
        blk, why, _ = ap.is_blocked(doc_q, iid, driver=drv, model=model, now=t0)
        return (not blk), why

    t_q = dispatch.resolved(POL, mine, "antigravity", judge=judge_q)
    assert dispatch.brief_pick(POL, mine, t_q, None, "verify", data=ROOT / "data")["primary"]["class"] == "claude-opus"
    assert dispatch.brief_pick(POL, mine, t_q, None, "major-change", data=ROOT / "data")["primary"]["class"] == "claude-fable"
    assert dispatch.brief_pick(POL, mine, t_q, None, "hard-bug", data=ROOT / "data")["primary"]["class"] == "claude-opus"
    assert dispatch.brief_pick(POL, mine, t_q, None, "major-change", "claude-opus", data=ROOT / "data")["review"]["class"] == "codex-astra"

    # 4. 單模型受限（model_forbidden 僅擋 Neon）：同實例退由 Carbon high 接手審查與無 Claude 主路由
    st_forb = tmp_path / "forb"
    ap.record_error(st_forb, "ag_main", "model_forbidden", driver="antigravity", model="gemini-4-neon", now=t0)
    doc_f = ap.load_state(st_forb)
    assert ap.is_blocked(doc_f, "ag_main", driver="antigravity", model="gemini-4-neon", now=t0)[0] is True
    assert ap.is_blocked(doc_f, "ag_main", driver="antigravity", model="gemini-4-carbon", now=t0)[0] is False

    def judge_f(iid: str, model: str):
        drv = mine["instances"][iid]["driver"]
        blk, why, _ = ap.is_blocked(doc_f, iid, driver=drv, model=model, now=t0)
        return (not blk), why

    t_f_only = dispatch.resolved(POL, only, "antigravity", judge=judge_f)
    for task in all_high_tasks:
        p = dispatch.brief_pick(POL, only, t_f_only, None, task, data=ROOT / "data")["primary"]
        assert (p["class"], p["thinking"]) == ("gemini-carbon", "high"), (task, p)
    t_f_three = dispatch.resolved(POL, mine, "antigravity", judge=judge_f)
    for author in ("claude-opus", "claude-fable", "codex-sol"):
        r = dispatch.brief_pick(POL, mine, t_f_three, None, "verify", author, data=ROOT / "data")["review"]
        assert (r["class"], r["thinking"]) == ("gemini-carbon", "high")


def test_compiled_plan_neon_t1_pinned_carbon_and_verify_escalation(tmp_path: Path):
    """編譯計畫下 Neon=T1 可審 Fable、手動 pin Carbon 不被 fallback_for 架空，且 verify Neon 失敗升級直接至 Opus xhigh。"""
    priors = routing_compiler.load_priors(ROOT / "data")
    assert priors["models"]["gemini-4-neon"]["tiers"] == {"coding": "T1", "reasoning": "T1", "review": "T1"}

    # 1. 手動 pin gemini-carbon 為 verifier：編譯計畫移除反轉 fallback_for，絕不被 gemini-pro 靜默架空
    gem_pin = {
        "instances": {"ag_main": {"driver": "antigravity", "classes": GEM_CLASSES, "owner": "self", "tos_ack": "ok"}},
        "pins": {"verifier": "gemini-carbon"},
    }
    st = tmp_path / "st_pin"
    (st / "dispatch").mkdir(parents=True)
    plan = routing_compiler.compile_plan(POL, gem_pin, priors, status="accepted")
    (st / "dispatch" / "compiled-plan.json").write_text(json.dumps(plan), encoding="utf-8")
    eff = dispatch.effective_policy(POL, st)
    t_pin = dispatch.resolved(eff, gem_pin, "antigravity")
    carb = next(o for o in t_pin["verify"]["options"] if o["kind"] == "route" and o["class"] == "gemini-carbon")
    assert not carb["skip"] and carb["superseded"] is None, carb
    b_pin = dispatch.brief_pick(eff, gem_pin, t_pin, None, "verify", data=ROOT / "data", state=st)
    assert b_pin["primary"]["class"] == "gemini-carbon"

    # 2. verify Neon xhigh 失敗升級直接到 claude-opus xhigh（不經 claude-opus high）
    sample = dispatch.personal(dispatch.SAMPLE_PROFILE)
    ch = routing_compiler.dynamic_escalation_chain(POL, sample, "verify", "gemini-pro", "xhigh", priors=priors)
    assert ch["steps"][0]["to"]["class"] == "claude-opus" and ch["steps"][0]["to"]["thinking"] == "xhigh", ch["steps"][0]
    assert ch["terminated_with_stop"] is True


def test_r2_cross_vendor_review_six_defects_regression(tmp_path: Path):
    """R2 跨家複審（Astra 6.3 xhigh）6 項阻擋缺陷 A–F 完整回歸防呆測試。"""
    priors = routing_compiler.load_priors(ROOT / "data")
    ag = {"driver": "antigravity", "classes": GEM_CLASSES, "owner": "self", "tos_ack": "ok"}
    cl = {"driver": "claudeAgent", "classes": ["claude-opus", "claude-fable"], "owner": "self", "tos_ack": "ok"}
    mine_ac = {"instances": {"ag_main": ag, "cl_a": cl}}

    def _eff(mine, **kw):
        st = tmp_path / f"st_{abs(hash(json.dumps(mine, sort_keys=True))) % 100000}_{len(kw)}"
        (st / "dispatch").mkdir(parents=True, exist_ok=True)
        plan = routing_compiler.compile_plan(POL, mine, priors, status="accepted", **kw)
        (st / "dispatch" / "compiled-plan.json").write_text(json.dumps(plan), encoding="utf-8")
        return dispatch.effective_policy(POL, st), st

    def _pair(pol, mine, task, author=None, **kw):
        b = dispatch.brief_pick(pol, mine, dispatch.resolved(pol, mine, "antigravity", **kw), None, task, author, data=ROOT / "data")
        p_id = (b["primary"]["class"], b["primary"]["thinking"]) if b.get("primary") else None
        r_id = (b["review"]["class"], b["review"]["thinking"]) if b.get("review") and b["review"].get("class") else None
        return p_id, r_id, bool(b.get("floor_blocked"))

    # A：編譯後高風險／中級主路由維持 Neon xhigh、一般審查不被 Hydrogen 越位、80% gate 選 Carbon 不選 Opus
    eff_ac, _ = _eff(mine_ac)
    for task in ("orders", "synthesis", "code-small", "ui-small", "verify", "hard-bug", "architecture"):
        assert _pair(eff_ac, mine_ac, task, "claude-opus") == _pair(POL, mine_ac, task, "claude-opus"), task
    for pct, expected_cls in ((79, "claude-fable"), (80, "gemini-carbon")):
        usage = {"cl_a": {"pct": pct, "threshold": 80, "over": pct >= 80}}
        for pol in (POL, eff_ac):
            t = dispatch.resolved(pol, mine_ac, "antigravity", judge=lambda i, v: (v != "gemini-4-neon", "denied"), usage=usage)
            b = dispatch.brief_pick(pol, mine_ac, t, None, "major-change", data=ROOT / "data")
            assert b["primary"]["class"] == expected_cls, (pct, b["primary"])

    # B：靜態與編譯一致，T1 Neon 作者在 architecture 絕不被 T2 Sol 審，無 T1 時觸發 single_vendor_high_risk_gate
    mine_sol = {"instances": {"ag_main": ag, "cx_a": {"driver": "codex", "classes": ["codex-sol"], "owner": "self", "tos_ack": "ok"}}}
    b_sol = dispatch.brief_pick(POL, mine_sol, dispatch.resolved(POL, mine_sol, "antigravity"), None, "architecture", "gemini-pro", data=ROOT / "data")
    assert b_sol["review"]["source"] == "none" and bool(b_sol.get("single_vendor_high_risk_gate"))
    mine_both = {"instances": {"ag_main": ag, "cx_a": {"driver": "codex", "classes": ["codex-sol", "codex-astra"], "owner": "self", "tos_ack": "ok"}}}
    b_astra = dispatch.brief_pick(POL, mine_both, dispatch.resolved(POL, mine_both, "antigravity"), None, "architecture", "gemini-pro", data=ROOT / "data")
    assert (b_astra["review"]["class"], b_astra["review"]["thinking"]) == ("codex-astra", "xhigh")
    assert not b_astra.get("single_vendor_high_risk_gate")

    # C：本機基準將 Neon 降級時，靜態與編譯皆解鎖合格 T1 Carbon 不誤停
    mine_gem = {"instances": {"ag_main": ag}}
    bm = {"models": {"gemini-4-neon": {"checked": "2026-12-14", "tiers": {"reasoning": "T2", "review": "T3"}}}}
    st_bm = tmp_path / "st_bm"
    (st_bm / "dispatch").mkdir(parents=True)
    (st_bm / "dispatch" / "benchmarks.json").write_text(json.dumps(bm), encoding="utf-8")
    for task in ("orders", "architecture", "verify"):
        b_c = dispatch.brief_pick(POL, mine_gem, dispatch.resolved(POL, mine_gem, "antigravity"), None, task, data=ROOT / "data", state=st_bm)
        assert not b_c.get("floor_blocked") and (b_c["primary"]["class"], b_c["primary"]["thinking"]) == ("gemini-carbon", "high"), (task, b_c)

    # D：只 pin risk-lead 為 Carbon，不得剝除 lead 的 fallback_for: gemini-pro，synthesis 跨家備援維持 codex-sol
    mine_pin = {
        "instances": {"ag_main": ag, "cx_a": {"driver": "codex", "classes": ["codex-sol"], "owner": "self", "tos_ack": "ok"}},
        "pins": {"risk-lead": "gemini-carbon"},
    }
    eff_pin, _ = _eff(mine_pin)
    flags = [(o["duty"], o.get("fallback_for")) for o in eff_pin["levels"]["high"]["route"] if o["class"] == "gemini-carbon"]
    assert ("lead", "gemini-pro") in flags and ("risk-lead", None) in flags, flags
    b_syn = dispatch.brief_pick(eff_pin, mine_pin, dispatch.resolved(eff_pin, mine_pin, "antigravity"), None, "synthesis", data=ROOT / "data")
    assert b_syn["backup"]["class"] == "codex-sol"

    # E：medium（docs）自 Hydrogen 起跑第 2 次失敗升至 higher，直達 Opus xhigh
    ch_e = routing_compiler.dynamic_escalation_chain(POL, mine_ac, "docs", "gemini-fast", "xhigh", priors=priors)
    seq_e = [(s["to"]["class"], s["to"]["thinking"]) if isinstance(s["to"], dict) else "stop" for s in ch_e["steps"]]
    assert seq_e[0] == ("gemini-pro", "xhigh") and seq_e[1] == ("claude-opus", "xhigh"), seq_e

    # F：逐步無狀態呼叫 next_escalation() 在 architecture 絕不產生 Neon <-> Fable 2-cycle
    path = [("gemini-pro", "xhigh")]
    for _ in range(4):
        nxt = routing_compiler.next_escalation(POL, mine_ac, "architecture", *path[-1], priors=priors)["to"]
        if nxt == "stop":
            break
        path.append((nxt["class"], nxt["thinking"]))
    assert len(path) == len(set(path)) and path == [("gemini-pro", "xhigh"), ("claude-fable", "high")], path
