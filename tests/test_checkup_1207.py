"""2026-12-07 體檢收斂：Gemini Neon／Hydrogen 降檔閘、自訂 --agent 文案更正、Antigravity 依額度挑實例（N06）、
同家動態升級逐級（PR-4 R2 P2）。實例名、帳號名都是假的；個人 profile 不進公開 repo。"""
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))
import account_pool as ap
import dispatch
import routing_compiler

T0 = datetime(2026, 12, 7, 6, 0, tzinfo=UTC)
POL = dispatch.policy(ROOT / "data")
PRIORS = routing_compiler.load_priors(ROOT / "data")
NEON, HYDRO = "effort-neon-high-vs-xhigh", "effort-hydrogen-high-vs-xhigh"
GEM_MINE = {
    "instances": {
        "ag_a": {"driver": "antigravity", "classes": ["gemini-pro", "gemini-fast"], "owner": "self", "tos_ack": "ok"},
        "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self", "tos_ack": "ok"},
    },
    "effort_trials": [NEON, HYDRO],
    "forbid_thinking": {"gemini": ["low", "medium"]},
    "thinking_preference": "max_available",
}


# ---------- 1. Neon／Hydrogen 降檔閘 ----------

@pytest.mark.parametrize("name,cls", [(NEON, "gemini-pro"), (HYDRO, "gemini-fast")])
def test_gemini_effort_trials_registered_with_agreed_thresholds(name, cls):
    tr = POL["trials"][name]
    assert {k: tr[k] for k in ("kind", "class", "levels", "arm", "baseline", "min_samples", "min_reviewed",
                               "max_gap_pp", "min_speedup_pct")} == {
        "kind": "effort", "class": cls, "levels": ["medium"], "arm": "high", "baseline": "xhigh",
        "min_samples": 20, "min_reviewed": 10, "max_gap_pp": 10, "min_speedup_pct": 30}
    assert dispatch.check(POL, GEM_MINE) == []
    assert set(dispatch.active_effort_trials(POL, GEM_MINE)) == {NEON, HYDRO}


@pytest.mark.parametrize("task,cls,name", [("code-small", "gemini-pro", NEON), ("ui-small", "gemini-pro", NEON),
                                           ("readonly", "gemini-fast", HYDRO), ("docs", "gemini-fast", HYDRO)])
def test_gemini_effort_trials_alternate_per_work_package_within_brief_budget(task, cls, name):
    t = dispatch.resolved(POL, GEM_MINE, "claude")
    first = dispatch.effort_assignments(POL, GEM_MINE, work_id="wp-1", project="P")
    b1 = dispatch.brief_pick(POL, GEM_MINE, t, None, task, effort=first)
    assert (b1["primary"]["class"], b1["primary"]["thinking"], b1["primary"]["effort_trial"]) == (cls, "high", name)
    txt1 = dispatch.brief_text({**b1, "profile": "t", "work_id": "wp-1"})
    assert f"降檔閘 {name}：這次是 high 臂" in txt1 and len(txt1.encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES
    author_txt = dispatch.brief_text({**b1, "profile": "t"})  # 作者紀錄樣板要帶這一臂的 --effort-trial
    assert f"--effort-trial {name}" in author_txt and len(author_txt.encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES
    log = [{"effort_trial": name, "thinking": "high", "ts": "2026-12-07T01:00:00+00:00", "work_id": "wp-1", "project": "P"}]
    # 同一個工作包沿用同一臂；下一個工作包換 xhigh 臂
    assert dispatch.effort_assignments(POL, GEM_MINE, log, work_id="wp-1", project="P")[name]["thinking"] == "high"
    second = dispatch.effort_assignments(POL, GEM_MINE, log, work_id="wp-2", project="P")
    assert second[name]["thinking"] == "xhigh"
    b2 = dispatch.brief_pick(POL, GEM_MINE, t, None, task, effort=second)
    assert (b2["primary"]["class"], b2["primary"]["thinking"], b2["primary"]["effort_trial"]) == (cls, "xhigh", name)
    txt2 = dispatch.brief_text({**b2, "profile": "t", "work_id": "wp-2"})
    assert f"降檔閘 {name}：這次是 xhigh 臂" in txt2 and len(txt2.encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES


def test_gemini_effort_trials_skip_other_levels():
    t = dispatch.resolved(POL, GEM_MINE, "claude")
    eff = dispatch.effort_assignments(POL, GEM_MINE)
    for task, v in POL["tasks"].items():
        if v["level"] == "medium":
            continue
        b = dispatch.brief_pick(POL, GEM_MINE, t, None, task, effort=eff)
        assert (b.get("primary") or {}).get("effort_trial") not in (NEON, HYDRO), task


# ---------- 2. 自訂 --agent 文案：保留禁令、更正過時的 4 倍說法 ----------

@pytest.mark.parametrize("rel", ["data/rules/dispatch.md", "data/rules/dispatch-policy.md",
                                 "engine/skills/omnikit-dispatch/SKILL.md", "AGENTS.md"])
def test_custom_agent_ban_kept_and_stale_4x_claim_removed(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert "自訂 `--agent`" in text and ("嚴禁" in text or "禁傳" in text)
    for stale in ("4 倍扣額", "高倍率（4 倍）", "官方確認自訂 `--agent` 扣額為預設 Agent 的 4 倍"):
        assert stale not in text, f"{rel} 仍有過時說法：{stale}"


def test_custom_agent_still_rejected_at_runtime(tmp_path):
    with pytest.raises(SystemExit):
        dispatch.agy_command("agy", "hi", "gemini-4-neon-high", 60, tmp_path / "r.md", custom_agent="custom-bot")


# ---------- 3. N06：Antigravity 依額度挑實例 ----------

def agy_row(iid):
    return {"id": iid, "driver": "antigravity", "usage_scope": "auto_dispatch", "enabled": True, "registered": True,
            "owner": "self", "in_t3": True, "tos_ack": "ok", "auth_mode": "oauth",
            "terms": {"auto_dispatch": "ok", "verdict": "ok"}}


def agy_cache(home, iid, *, age_min, w_used, w_reset, five_used=10):
    d = home / ".t3" / "caches"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{iid}.json").write_text(json.dumps({
        "auth": {"email": "never-read@example.test"},
        "usageLimits": {"checkedAt": ap.iso_utc(T0 - timedelta(minutes=age_min)), "windows": [
            {"id": "gemini-5h", "usedPercent": five_used, "resetsAt": ap.iso_utc(T0 + timedelta(hours=2))},
            {"id": "gemini-weekly", "usedPercent": w_used, "resetsAt": ap.iso_utc(w_reset)}]}}), encoding="utf-8")


def pick(home, ids, doc=None, **kw):
    mine = {"instances": {i: {"driver": "antigravity", "classes": ["gemini-pro"]} for i in ids}}
    return ap.select_agy_instances([agy_row(i) for i in ids], mine, doc or ap._empty_state(), now=T0, home=home,
                                   shared={}, **kw)


def test_agy_cooldown_instance_skipped(tmp_path):
    agy_cache(tmp_path, "ag_a", age_min=5, w_used=10, w_reset=T0 + timedelta(days=5))
    agy_cache(tmp_path, "ag_b", age_min=5, w_used=50, w_reset=T0 + timedelta(hours=10))
    doc = {"accounts": {"ag_b": {"cooldowns": {"gemini": {"kind": "quota_exhausted", "since": ap.iso_utc(T0),
                                                          "until": ap.iso_utc(T0 + timedelta(hours=3))}}}}}
    sel = pick(tmp_path, ("ag_b", "ag_a"), doc)
    assert sel["chosen"] == "ag_a" and sel["ordered"] == ["ag_a"]
    assert next(c for c in sel["candidates"] if c["instance"] == "ag_b")["eligible"] is False
    # 冷卻結束後回到排序裡（快到期優先）
    later = pick(tmp_path, ("ag_b", "ag_a"), {"accounts": {"ag_b": {"cooldowns": {"gemini": {
        "kind": "quota_exhausted", "since": ap.iso_utc(T0 - timedelta(hours=4)), "until": ap.iso_utc(T0 - timedelta(hours=1))}}}}})
    assert later["ordered"] == ["ag_b", "ag_a"]
    # 5 小時窗見底（新鮮觀測）也跳過
    agy_cache(tmp_path, "ag_b", age_min=5, w_used=50, w_reset=T0 + timedelta(hours=10), five_used=100)
    assert pick(tmp_path, ("ag_b", "ag_a"))["ordered"] == ["ag_a"]


def test_agy_expiring_soon_burns_first(tmp_path):
    agy_cache(tmp_path, "ag_a", age_min=5, w_used=10, w_reset=T0 + timedelta(days=5))
    agy_cache(tmp_path, "ag_b", age_min=5, w_used=70, w_reset=T0 + timedelta(hours=20))
    sel = pick(tmp_path, ("ag_a", "ag_b"))
    assert sel["ordered"] == ["ag_b", "ag_a"], "profile 排第一的 ag_a 讓給 48 小時內就重置的 ag_b"
    exp = next(c for c in sel["candidates"] if c["instance"] == "ag_b")
    assert exp["expiring_soon"] is True and "快到期" in exp["why"]
    assert "example.test" not in json.dumps(sel, ensure_ascii=False)


def test_agy_stale_cache_ranked_after_fresh(tmp_path):
    agy_cache(tmp_path, "ag_stale", age_min=45, w_used=5, w_reset=T0 + timedelta(hours=6))
    agy_cache(tmp_path, "ag_a", age_min=5, w_used=10, w_reset=T0 + timedelta(days=5))
    sel = pick(tmp_path, ("ag_stale", "ag_a"))
    assert sel["ordered"] == ["ag_a", "ag_stale"], "舊快取視為未知，排在新鮮快取實例之後"
    st = next(c for c in sel["candidates"] if c["instance"] == "ag_stale")
    assert st["fresh"] is False and st["expiring_soon"] is False and st["eligible"] is True
    assert ap.AGY_RANK_FRESH_SEC == 30 * 60
    # 沒有任何快取的實例同樣排在新鮮實例之後
    sel2 = pick(tmp_path, ("ag_none", "ag_a"))
    assert sel2["ordered"] == ["ag_a", "ag_none"]


def test_resolved_uses_per_class_agy_order():
    mine = {"instances": {"ag_a": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "ok"},
                          "ag_b": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "ok"}}}
    base = dispatch.resolved(POL, mine, "antigravity")
    neon = next(o for o in base["medium"]["options"] if o["class"] == "gemini-pro" and o["kind"] == "route")
    assert neon["instances"] == ["ag_a", "ag_b"]
    t = dispatch.resolved(POL, mine, "antigravity", orders={"gemini-pro": ["ag_b", "ag_a"], "antigravity": ["ag_a", "ag_b"]})
    neon = next(o for o in t["medium"]["options"] if o["class"] == "gemini-pro" and o["kind"] == "route")
    assert neon["instances"] == ["ag_b", "ag_a"], "類別 key 優先於 driver key"


# ---------- 4. PR-4 R2 P2：同家動態升級依候選鏈逐級 ----------

def test_same_family_escalation_steps_through_middle_tier():
    pol = json.loads(json.dumps(POL))
    pol["escalation"] = []  # 只看動態鏈本身
    duty = dispatch.duty_for("code-small")
    cands = [
        {"class": "gemini-carbon", "model": "gemini-4-carbon", "family": "gemini", "tier": "T1", "thinking": "high"},
        {"class": "gemini-pro", "model": "gemini-4-neon", "family": "gemini", "tier": "T2", "thinking": "xhigh"},
        {"class": "gemini-fast", "model": "gemini-4-hydrogen", "family": "gemini", "tier": "T3", "thinking": "xhigh"},
    ]
    mine = {"instances": {"ag_a": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro", "gemini-fast"],
                                   "owner": "self", "tos_ack": "ok"}}}
    ch = routing_compiler.dynamic_escalation_chain(pol, mine, "code-small", "gemini-fast", "xhigh", priors=PRIORS,
                                                   plan_doc={"duties": {duty: {"candidates": cands}}})
    moves = [(s["to"]["class"], s["to"]["tier"]) for s in ch["steps"] if isinstance(s["to"], dict)]
    assert moves == [("gemini-pro", "T2"), ("gemini-carbon", "T1")], f"不可跳過中間層 T2：{ch['steps']}"
    assert all(s["reason"] == "next_candidate_same_family" for s in ch["steps"][:2])
    assert ch["terminated_with_stop"] is True and ch["steps"][-1]["to"] == "stop"
    assert all(s["to"]["thinking"] not in dispatch.MANUAL_ONLY_THINKING for s in ch["steps"] if isinstance(s["to"], dict))


def test_same_family_escalation_four_tiers_monotonic_no_cycle():
    pol = json.loads(json.dumps(POL))
    pol["escalation"] = []
    duty = dispatch.duty_for("code-small")
    cands = [
        {"class": "claude-opus", "model": "claude-opus-5-5", "family": "claude", "tier": "T1", "thinking": "high"},
        {"class": "claude-sonnet", "model": "claude-sonnet-5-5", "family": "claude", "tier": "T2", "thinking": "high"},
        {"class": "auto:claude-mid", "model": "claude-mid", "family": "claude", "tier": "T3", "thinking": "high"},
        {"class": "auto:claude-low", "model": "claude-low", "family": "claude", "tier": "T4", "thinking": "high"},
    ]
    mine = {"instances": {"cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"],
                                   "owner": "self", "tos_ack": "ok"}},
            "forbid_thinking": {"claude-opus": ["xhigh"], "claude-sonnet": ["xhigh"]}}
    ch = routing_compiler.dynamic_escalation_chain(pol, mine, "code-small", "auto:claude-low", "xhigh", priors=PRIORS,
                                                   plan_doc={"duties": {duty: {"candidates": cands}}})
    tiers = [s["to"]["tier"] for s in ch["steps"] if isinstance(s["to"], dict) and s["reason"] == "next_candidate_same_family"]
    assert tiers == ["T3", "T2", "T1"], ch["steps"]
    seen = set()
    prev = routing_compiler.TIER_RANK["T4"]
    for s in ch["steps"]:
        if isinstance(s["to"], dict):
            key = (s["to"]["class"], s["to"]["thinking"])
            assert key not in seen
            seen.add(key)
            assert routing_compiler.TIER_RANK[s["to"]["tier"]] <= prev
            prev = routing_compiler.TIER_RANK[s["to"]["tier"]]
            assert not (s["to"]["class"].startswith("claude-") and s["to"]["thinking"] == "xhigh"), "forbid_thinking 要生效"
    assert ch["terminated_with_stop"] is True


def test_select_agy_instances_unknown_quota_preserves_profile_order_even_with_access_ends(tmp_path):
    """PR #66 R1 P1-1 回歸：雙帳號皆無新鮮額度觀測時，第二順位即使登記訂閱到期日也絕不壓過第一順位。"""
    end = (T0 + timedelta(days=90)).isoformat()
    mine = {
        "instances": {
            "ag_a": {"driver": "antigravity", "classes": ["gemini-pro"]},
            "ag_b": {"driver": "antigravity", "classes": ["gemini-pro"], "access_ends": end},
        }
    }
    rows = [agy_row("ag_a"), {**agy_row("ag_b"), "access_ends": end}]
    res = ap.select_agy_instances(rows, mine, ap._empty_state(), bucket="gemini", now=T0, home=tmp_path, shared={})
    assert res["chosen"] == "ag_a"
    assert res["ordered"] == ["ag_a", "ag_b"]
    assert all(c["w_reset_ts"] is None for c in res["candidates"])
    # 舊快取（> 30 分鐘）視同未知，即使 access_ends 在 48 小時內也不可排在第一順位之前
    soon_end = (T0 + timedelta(hours=24)).isoformat()
    agy_cache(tmp_path, "ag_b", age_min=45, w_used=10, w_reset=T0 + timedelta(days=5))
    rows_soon = [agy_row("ag_a"), {**agy_row("ag_b"), "access_ends": soon_end}]
    res_stale = ap.select_agy_instances(rows_soon, mine, ap._empty_state(), bucket="gemini", now=T0, home=tmp_path, shared={})
    assert res_stale["chosen"] == "ag_a"
    assert res_stale["ordered"] == ["ag_a", "ag_b"]
    assert all(c["w_reset_ts"] is None for c in res_stale["candidates"])


def test_dynamic_escalation_auto_class_enforces_personal_forbid_thinking():
    """PR #66 R1 P1-2 回歸：同家逐級升級遇到僅支援個人禁用檔位的 auto:<slug> 候選時必須跳過，絕不選用禁用檔。"""
    import accounts

    pol = dispatch.policy(ROOT / "data")
    mine = {"forbid_thinking": {"gemini": ["low", "medium"]}}
    models = ("gemini-4-carbon", "gemini-intermediate", "gemini-start")
    option = min(accounts.THINKING_OPTION_IDS)
    inventory = {
        "instances": {
            "ag_a": {
                "driver": "antigravity",
                "models": [
                    {"id": model, "options": [{"id": option, "values": [thinking]}]}
                    for model, thinking in zip(models, ("high", "medium", "xhigh"))
                ],
            }
        }
    }
    priors = dict(
        routing_compiler.load_priors(ROOT / "data"),
        models={model: {"tiers": dict.fromkeys(("coding", "reasoning", "review"), tier)} for model, tier in zip(models, ("T1", "T2", "T3"))},
    )
    plan = routing_compiler.compile_plan(pol, mine, priors, inventory=inventory)
    steps = routing_compiler.dynamic_escalation_chain(
        pol, mine, "code-small", "auto:gemini-start", "xhigh",
        priors=priors, inventory=inventory, plan_doc=plan,
    )["steps"]
    used = [(s["to"]["class"], s["to"]["thinking"]) for s in steps if isinstance(s["to"], dict)]
    assert used, steps
    assert all(th not in mine["forbid_thinking"]["gemini"] for _, th in used), used
    assert used[0] == ("gemini-carbon", "high")


def test_compile_plan_and_posterior_exclude_candidate_with_zero_legal_thinking(tmp_path):
    """PR #66 R2 P1-1 回歸：候選模型所有實測支援檔位皆被禁用時，編譯器不得回填預設檔，後驗掃描亦不得採納。"""
    from unittest.mock import patch

    import accounts

    pol = dispatch.policy(ROOT / "data")
    model = "gemini-intermediate"
    cls_name = f"auto:{model}"
    option = min(accounts.THINKING_OPTION_IDS)
    inv = {"instances": {"ag_a": {"driver": "antigravity", "models": [
        {"id": model, "options": [{"id": option, "values": ["medium"]}]},
    ]}}}
    duty = dispatch.duty_for("code-small")
    inc = next(o for o in pol["levels"]["medium"]["route"] if not o.get("tasks") or "code-small" in o["tasks"])
    inc_model = pol["model_classes"][inc["class"]]["model"]
    pr = dict(
        routing_compiler.load_priors(ROOT / "data"),
        models={
            model: {"tiers": dict.fromkeys(("coding", "reasoning", "review"), "T1")},
            inc_model: {"tiers": dict.fromkeys(("coding", "reasoning", "review"), "T2")},
        },
    )
    mine = {"forbid_thinking": {"gemini": ["low", "medium"]}}
    plan_doc = routing_compiler.compile_plan(pol, mine, pr, inventory=inv)
    assert not any(o["class"] == cls_name for o in plan_doc["routes_by_level"]["medium"])
    assert not any(c["class"] == cls_name for c in plan_doc["duties"][duty]["candidates"])
    assert any(
        e["class"] == cls_name and e["decision"] == "excluded_thinking"
        for e in plan_doc["candidates_explained"][duty]
    )
    # 即使連 high 一併禁用且後驗有 high 強證據，plan() 仍絕不提案採用
    posts = {
        (duty, routing_compiler.canonical_model(inc_model, pr), routing_compiler._thinking_band(inc["thinking"])):
            {"qualified": True, "n_raw": 25, "n_eff": 20.0, "lo90": 0.05, "hi90": 0.25},
        (duty, routing_compiler.canonical_model(model, pr), "high"):
            {"qualified": True, "n_raw": 25, "n_eff": 20.0, "lo90": 0.80, "hi90": 0.95},
    }
    mine_strict = {"forbid_thinking": {"gemini": ["low", "medium", "high"]}}
    with (
        patch.object(routing_compiler, "load_priors", return_value=pr),
        patch.object(accounts, "load_inventory", return_value=inv),
        patch.object(routing_compiler, "compute_posteriors", return_value=posts),
    ):
        res = routing_compiler.plan(ROOT / "data", tmp_path, pol, mine_strict, rows=[])
    if res["has_pending"]:
        pending = json.loads(Path(res["pending_path"]).read_text(encoding="utf-8"))
        assert not [o for o in pending["routes_by_level"]["medium"] if o["class"] == cls_name]


def test_codex_driver_auto_model_respects_codex_forbid_thinking():
    """PR #66 R2 P1-2 回歸：Codex driver 下非 gpt-* 命名之 auto:o3 必須套用 codex 家族 forbid_thinking。"""
    import accounts

    pol = dispatch.policy(ROOT / "data")
    option = min(accounts.THINKING_OPTION_IDS)
    inv = {"instances": {"cx_a": {"driver": "codex", "models": [
        {"id": "o3", "options": [{"id": option, "values": ["medium", "low"]}]},
    ]}}}
    pr = dict(
        routing_compiler.load_priors(ROOT / "data"),
        models={"o3": {"tiers": dict.fromkeys(("coding", "reasoning", "review"), "T1")}},
    )
    mine = {"forbid_thinking": {"codex": ["medium"]}}
    assert dispatch.check(pol, mine) == []
    doc = routing_compiler.compile_plan(pol, mine, pr, inventory=inv)
    routes = sorted({o["thinking"] for o in doc["routes_by_level"]["medium"] if o["class"] == "auto:o3"})
    assert routes == ["low"], routes


def test_dispatch_check_accepts_valid_auto_forbid_thinking_keys_and_rejects_malformed():
    """PR #66 R2 P1-3 回歸：dispatch.check 接受合法 auto:<slug> 鍵，同時拒絕空或格式錯誤的鍵。"""
    pol = dispatch.policy(ROOT / "data")
    assert dispatch.check(pol, {"forbid_thinking": {"auto:gemini-intermediate": ["medium"]}}) == []
    assert dispatch.forbidden_thinking(
        pol, "auto:gemini-intermediate", {"forbid_thinking": {"auto:gemini-intermediate": ["medium"]}}
    ) == {"medium"}
    assert any("forbid_thinking 的鍵" in e for e in dispatch.check(pol, {"forbid_thinking": {"auto:": ["medium"]}}))
    assert any("forbid_thinking 的鍵" in e for e in dispatch.check(pol, {"forbid_thinking": {"auto: bad key": ["medium"]}}))
    assert any("forbid_thinking 的鍵" in e for e in dispatch.check(pol, {"forbid_thinking": {"auto:o3\n": ["medium"]}}))


def test_posterior_supported_thinking_isolated_per_driver(tmp_path):
    """PR #66 R3 P1-1 回歸：後驗掃描不可讓 Antigravity Opus 借用 Claude Code 同名模型的思考檔。"""
    from unittest.mock import patch

    import accounts

    pol = dispatch.policy(ROOT / "data")
    classes = pol["model_classes"]
    opus = classes["antigravity-opus"]["model"]
    duty = dispatch.duty_for("code-small")
    inc = next(o for o in pol["levels"]["medium"]["route"] if not o.get("tasks") or "code-small" in o["tasks"])
    neon = classes[inc["class"]]["model"]
    opt = min(accounts.THINKING_OPTION_IDS)
    pr = dict(
        routing_compiler.load_priors(ROOT / "data"),
        models={
            opus: {"tiers": dict.fromkeys(("coding", "reasoning", "review"), "T1")},
            neon: {"tiers": dict.fromkeys(("coding", "reasoning", "review"), "T2")},
        },
    )
    inv = {"instances": {
        "ag_opus": {"driver": "antigravity", "models": [{"id": opus, "options": [{"id": opt, "values": ["medium"]}]}]},
        "ag_neon": {"driver": "antigravity", "models": [{"id": neon, "options": [{"id": opt, "values": [inc["thinking"]]}]}]},
        "cl_opus": {"driver": "claudeAgent", "models": [{"id": opus, "options": [{"id": opt, "values": ["high"]}]}]},
    }}
    mine = {"forbid_thinking": {"claude-opus": ["high"]}}
    posts = {
        (duty, routing_compiler.canonical_model(neon, pr), routing_compiler._thinking_band(inc["thinking"])):
            {"qualified": True, "n_raw": 25, "n_eff": 20.0, "lo90": 0.05, "hi90": 0.25},
        (duty, routing_compiler.canonical_model(opus, pr), "high"):
            {"qualified": True, "n_raw": 25, "n_eff": 20.0, "lo90": 0.80, "hi90": 0.95},
    }
    with (
        patch.object(routing_compiler, "load_priors", return_value=pr),
        patch.object(accounts, "load_inventory", return_value=inv),
        patch.object(routing_compiler, "compute_posteriors", return_value=posts),
    ):
        res = routing_compiler.plan(ROOT / "data", tmp_path, pol, mine, rows=[])
    if res["has_pending"]:
        pending = json.loads(Path(res["pending_path"]).read_text(encoding="utf-8"))
        agy_routes = [(lv, o["thinking"]) for lv, rows in pending["routes_by_level"].items()
                      for o in rows if o["class"] == "antigravity-opus"]
        assert ("medium", "high") not in agy_routes, agy_routes


def test_antigravity_gpt_oss_respects_codex_forbid_thinking():
    """PR #66 R3 P1-2 回歸：Antigravity 提供的 gpt-oss-120b 歸屬 codex 家族，必須遵守 codex forbid_thinking。"""
    import accounts

    pol = dispatch.policy(ROOT / "data")
    opt = min(accounts.THINKING_OPTION_IDS)
    model = "gpt-oss-120b"
    inv = {"instances": {"ag_a": {"driver": "antigravity", "models": [
        {"id": model, "options": [{"id": opt, "values": ["low", "medium"]}]},
    ]}}}
    pr = dict(
        routing_compiler.load_priors(ROOT / "data"),
        models={model: {"tiers": dict.fromkeys(("coding", "reasoning", "review"), "T1")}},
    )
    mine = {"forbid_thinking": {"codex": ["medium"]}}
    doc = routing_compiler.compile_plan(pol, mine, pr, inventory=inv)
    selected = [(lv, row["thinking"]) for lv, rows in doc["routes_by_level"].items()
                for row in rows if row["class"] == f"auto:{model}"]
    assert ("medium", "low") in selected and all(th != "medium" for _, th in selected), selected
