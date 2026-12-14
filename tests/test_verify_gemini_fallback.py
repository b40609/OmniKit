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
    """verify 跨家審查仍嚴守不同家：單家 Gemini 不自審；雙家時 Gemini 作者由 codex-sol 審、GPT 作者由 gemini-pro 審。"""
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
    assert (r_gem["source"], r_gem["class"], r_gem["thinking"]) == ("cross_vendor", "codex-sol", "high")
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
    assert any(line.startswith("log：") and "--class codex-sol" in line for line in dispatch.brief_text(b_cross).splitlines())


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
    assert dispatch.brief_pick(POL, mine, t_q, None, "major-change", "claude-opus", data=ROOT / "data")["review"]["class"] == "codex-sol"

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
