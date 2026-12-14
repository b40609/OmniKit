"""2026-11-30 Q5（WP1）：GPT（Codex）接線、審查者可選、降檔閘（effort trial）。
實例名、帳號名都是假的；個人 profile 不進公開 repo。"""
import argparse
import copy
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))
import account_pool as ap
import dispatch

T0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
POL = dispatch.policy(ROOT / "data")
SAMPLE = dispatch.personal(dispatch.SAMPLE_PROFILE)  # Claude＋Gemini，沒有 GPT
GPT_CLASSES = ["codex-sol", "codex-astra", "codex-terra", "codex-luna"]
CLAUDE_ONLY = {"instances": {"c1": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"]}}}
CLAUDE_GEM = {"instances": {
    "c1": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"]},
    "ag": {"driver": "antigravity", "classes": ["gemini-pro", "gemini-fast", "gemini-carbon"]}}}
GPT_ONLY = {"instances": {"cx": {"driver": "codex", "classes": GPT_CLASSES}}}
THREE = {"instances": {**CLAUDE_GEM["instances"], **GPT_ONLY["instances"]}}
EFFORT = "effort-opus-high-vs-xhigh"


def fam(cls):
    return dispatch.model_family(POL, cls)


def families_in(b):
    """brief 會叫人派的類別（主路由、備援、前置、審查、手動、同家降級、已跳過）所屬的家族。"""
    out = set()
    for key in ("primary", "backup", "prework"):
        if b.get(key):
            out.add(fam(b[key]["class"]))
    r = b.get("review") or {}
    for o in (r, r.get("manual") or {}, r.get("same_vendor") or {}, r.get("cross_fallback") or {}):
        if o.get("class"):
            out.add(fam(o["class"]))
    out |= {fam(s["class"]) for s in b.get("skipped") or []}
    return out


def ends(e):
    """升級條目的兩端（from／to 可以是類別字串、級別名、stop 或 {class, thinking}）。"""
    f, t = e["from"], e["to"]
    fc, fth = (f.get("class"), f.get("thinking")) if isinstance(f, dict) else (f, None)
    tc, tth = (t.get("class"), t.get("thinking")) if isinstance(t, dict) else (t, e.get("thinking"))
    return fc, fth, tc, tth


def strip_gpt(pol):
    """把 GPT 類別的選項、升級與試行全部拿掉，當成「加 GPT 之前」的政策。"""
    p = copy.deepcopy(pol)
    gpt = {c for c, spec in p["model_classes"].items() if spec.get("driver") == "codex"}
    for lv in p["levels"].values():
        for kind in ("prework", "route", "second_opinion"):
            if lv.get(kind):
                lv[kind] = [o for o in lv[kind] if o["class"] not in gpt]
    p["escalation"] = [e for e in p["escalation"] if ends(e)[0] not in gpt and ends(e)[2] not in gpt]
    return p


# ---------- 1. 政策與 check ----------

def test_gpt_classes_explicit_options_and_check_passes():
    classes = POL["model_classes"]
    assert [c for c, s in classes.items() if s["driver"] == "codex"] == GPT_CLASSES
    assert {classes[c]["model"] for c in GPT_CLASSES} == {"gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6-luna"}
    assert all(classes[c]["options"] == {"serviceTier": "default"} for c in GPT_CLASSES)
    assert "ultra" in dispatch.THINKING and dispatch.thinking_option("codex") == "reasoningEffort"
    # 舊代不進類別
    assert not {"gpt-6.1-sol", "gpt-6-astra", "gpt-6-sol"} & {s["model"] for s in classes.values()}
    assert dispatch.check(POL, SAMPLE) == []
    for mine in (CLAUDE_ONLY, CLAUDE_GEM, GPT_ONLY, THREE):
        assert dispatch.check(POL, mine) == []


def test_check_rejects_missing_service_tier_and_max_ultra_defaults():
    bad = copy.deepcopy(POL)
    bad["model_classes"]["codex-sol"]["options"] = {}
    assert any("serviceTier" in e for e in dispatch.check(bad))
    bad = copy.deepcopy(POL)
    bad["levels"]["higher"]["route"].append({"class": "codex-sol", "thinking": "ultra"})
    bad["levels"]["verify"]["second_opinion"].append({"class": "codex-astra", "thinking": "max"})
    errs = dispatch.check(bad)
    assert sum("只在使用者明確指定時用" in e for e in errs) >= 2
    bad = copy.deepcopy(POL)
    bad["escalation"].append({"from": {"class": "codex-luna", "thinking": "high"}, "to": {"class": "codex-sol", "thinking": "ultra"}})
    assert any("ultra" in e for e in dispatch.check(bad))


def test_every_gpt_route_option_is_after_existing_and_in_shadow_trial():
    for lv in POL["levels"].values():
        route = lv.get("route") or []
        gpt_idx = [i for i, o in enumerate(route) if fam(o["class"]) == "codex"]
        other_idx = [i for i, o in enumerate(route) if fam(o["class"]) != "codex"]
        if gpt_idx and other_idx:
            assert min(gpt_idx) > max(other_idx), "GPT 不搶現有順位：只能排在現有選項之後"
        assert all(route[i].get("trial") == "gpt-shadow" for i in gpt_idx)
        for o in (lv.get("second_opinion") or []):
            if fam(o["class"]) == "codex":
                assert o.get("usage_gate") == "below_threshold"
            assert o["thinking"] not in dispatch.MANUAL_ONLY_THINKING


def test_escalation_for_gpt_is_monotonic():
    gpt_edges = []
    for e in POL["escalation"]:
        fc, fth, tc, tth = ends(e)
        if fc in GPT_CLASSES:
            gpt_edges.append((fc, tc))
            if tc == fc:
                assert dispatch.THINKING.index(tth) > dispatch.THINKING.index(fth)
            assert tth not in dispatch.MANUAL_ONLY_THINKING
    # GPT 內部單調：Luna／Terra → Sol → Astra，不會從 Astra 回到 Sol
    assert ("codex-astra", "codex-sol") not in gpt_edges and ("codex-sol", "codex-astra") in gpt_edges
    assert {tc for fc, tc in gpt_edges if fc == "codex-astra"} <= {"codex-astra", "claude-opus", "stop"}
    sv = POL["second_opinion_burn"]["same_vendor"]
    assert sv["codex-sol"]["class"] == "codex-astra" and sv["codex-astra"]["class"] == "codex-sol"


def test_forbid_thinking_codex_family_key():
    mine = {"forbid_thinking": {"codex": ["low"]}}
    assert dispatch.check(POL, mine) == []
    assert dispatch.forbidden_thinking(POL, "codex-astra", mine) == {"low"}
    assert dispatch.forbidden_thinking(POL, "gemini-carbon", mine) == set()
    assert any("forbid_thinking 的鍵" in e for e in dispatch.check(POL, {"forbid_thinking": {"gpt-family": ["low"]}}))


# ---------- 2. 沒有 GPT 實例：行為跟以前一樣 ----------

def _sig(o):
    return o and (o["class"], o["thinking"], o["instance"])


def _rv(b):
    r = b["review"]
    return r and (r.get("source"), r.get("class"), r.get("thinking"))


@pytest.mark.parametrize("mine", [SAMPLE, CLAUDE_ONLY, CLAUDE_GEM, None], ids=["sample", "claude", "claude+gemini", "bare"])
def test_no_gpt_instance_keeps_previous_routing(mine):
    old_pol = strip_gpt(POL)
    t_new, t_old = dispatch.resolved(POL, mine, "claude"), dispatch.resolved(old_pol, mine, "claude")
    for lv in t_new.values():
        assert all(o["skip"] and not o["instances"] for o in lv["options"] if fam(o["class"]) == "codex")
    authors = [None, "claude-opus", "claude-fable", "claude-sonnet", "gemini-carbon", "gemini-pro", "antigravity-opus"]
    for task in POL["tasks"]:
        for author in authors:
            new = dispatch.brief_pick(POL, mine, t_new, None, task, author)
            old = dispatch.brief_pick(old_pol, mine, t_old, None, task, author)
            for key in ("primary", "backup", "prework"):
                assert _sig(new[key]) == _sig(old[key]), (task, author, key)
            assert _rv(new) == _rv(old), (task, author)
            assert "codex" not in families_in(new)


# ---------- 3. 有 GPT：Gemini 冷卻時接手審查、GPT 產出換家審 ----------

def gemini_blocked_judge(iid, model):
    if model in ("gemini-4-carbon", "gemini-4-neon"):
        return False, "Gemini Models 冷卻中（測試）"
    return True, "ok"


def test_gemini_cooldown_picks_codex_sol_high_with_explicit_options():
    t = dispatch.resolved(POL, THREE, "claude", judge=gemini_blocked_judge)
    b = dispatch.brief_pick(POL, THREE, t, None, "synthesis", "claude-opus")
    r = b["review"]
    # R2-B：對等審查守衛下，審 T1 claude-opus 改派對等 T1 codex-astra high；審 T3 claude-sonnet 則由 codex-sol high 接手
    assert (r["source"], r["class"], r["thinking"], r["instance"]) == ("cross_vendor", "codex-astra", "high", "cx")
    assert r["thinking_name"] == "reasoningEffort" and r["options"] == {"serviceTier": "default"}
    text = dispatch.brief_text({**b, "profile": "t"})
    assert "codex-astra（gpt-6.2-astra）reasoningEffort high、serviceTier: default" in text
    assert "任務說明寫明：級別 high、reasoningEffort high、serviceTier: default（審查路由）" in text
    sol_only = {"instances": {**THREE["instances"], "cx": {"driver": "codex", "classes": ["codex-sol"]}}}
    t_sol = dispatch.resolved(POL, sol_only, "claude", judge=gemini_blocked_judge)
    b_t3 = dispatch.brief_pick(POL, sol_only, t_sol, None, "synthesis", "claude-sonnet")
    assert (b_t3["review"]["class"], b_t3["review"]["thinking"]) == ("codex-sol", "high")
    assert dispatch.brief_pick(POL, sol_only, t_sol, None, "synthesis", "claude-opus")["review"]["source"] == "none"
    # 高風險審 T1 用對等 Astra xhigh
    acc = dispatch.brief_pick(POL, THREE, t, None, "accounting", "claude-opus")["review"]
    assert (acc["class"], acc["thinking"]) == ("codex-astra", "xhigh")
    # 有 Carbon 時 GPT 不搶第一順位
    t_ok = dispatch.resolved(POL, THREE, "claude", judge=lambda i, m: (m != "gemini-4-neon", "cooldown"))
    assert dispatch.brief_pick(POL, THREE, t_ok, None, "synthesis", "claude-opus")["review"]["class"] == "gemini-carbon"


@pytest.mark.parametrize("alias", ["gpt", "codex", "GPT", "codex-sol", "codex-astra"])
def test_gpt_author_reviewed_by_neon_with_carbon_and_opus_fallback(alias):
    # 2026-12-01：有 Fable 的 profile 也一樣（Fable 只審 Gemini 產出，見 test_dispatch_pr30_fixes）
    with_fable = {"instances": {**THREE["instances"], "c1": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-fable"]}}}
    for mine in (THREE, with_fable):
        for judge in (None, lambda i, m: (m != "gemini-4-neon", "cooldown"), gemini_blocked_judge):
            t = dispatch.resolved(POL, mine, "claude", judge=judge)
            for task in ("synthesis", "major-change", "accounting", "architecture", "verify", "hard-bug"):
                r = dispatch.brief_pick(POL, mine, t, None, task, alias)["review"]
                assert fam(r["author_class"]) == "codex"
                expected = ("gemini-pro", "xhigh") if judge is None else (
                    ("claude-opus", "xhigh") if judge is gemini_blocked_judge else ("gemini-carbon", "high"))
                assert (r["class"], r["thinking"]) == expected, (task, r)


def test_family_aliases_and_unknown_author():
    assert dispatch.resolve_author_class(POL, "claude") == "claude-opus"
    assert dispatch.resolve_author_class(POL, "gemini") == "gemini-carbon"
    assert dispatch.resolve_author_class(POL, "gpt") == dispatch.resolve_author_class(POL, "codex") == "codex-sol"
    t = dispatch.resolved(POL, THREE, "claude")
    with pytest.raises(SystemExit):
        dispatch.brief_pick(POL, THREE, t, None, "synthesis", "openai")


def test_neon_reviews_claude_and_gpt_output():
    t = dispatch.resolved(POL, THREE, "claude", judge=lambda i, m: (m not in ("gemini-4-carbon", "gpt-6.2-sol", "gpt-6.2-astra"), "x"))
    r = dispatch.brief_pick(POL, THREE, t, None, "synthesis", "claude-opus")["review"]
    assert r["class"] == "gemini-pro"
    r = dispatch.brief_pick(POL, THREE, t, None, "synthesis", "gpt")["review"]
    assert (r["class"], r["thinking"]) == ("gemini-pro", "xhigh")


def test_codex_usage_gate_blocks_gpt_reviewer_over_threshold():
    usage = {"cx": {"over": True, "pct": 85.0, "threshold": 80}}
    t = dispatch.resolved(POL, THREE, "claude", judge=gemini_blocked_judge, usage=usage)
    sol = next(o for o in t["high"]["options"] if o["class"] == "codex-sol" and o["kind"] == "second_opinion")
    assert sol["skip"] and sol["blocked"] and "85%" in sol["blocked"][0]["why"]
    # 路由（route）的 GPT 選項不掛 usage_gate：只訂 GPT 的人不會被擋
    astra = next(o for o in t["high"]["options"] if o["class"] == "codex-astra" and o["kind"] == "route")
    assert astra["instances"] == ["cx"]


# ---------- 4. 三種假 profile：不出現沒有的家族，單家印同家降級提示 ----------

@pytest.mark.parametrize("name,mine,agent,allowed", [
    ("claude", CLAUDE_ONLY, "claude", {"claude"}),
    ("claude+gemini", CLAUDE_GEM, "claude", {"claude", "gemini"}),
    ("gpt", GPT_ONLY, "codex", {"codex"}),
])
def test_fake_profiles_never_show_absent_families(name, mine, agent, allowed):
    t = dispatch.resolved(POL, mine, agent)
    for task in POL["tasks"]:
        for author in (None, "claude", "gemini", "gpt", "claude-sonnet", "codex-astra"):
            b = dispatch.brief_pick(POL, mine, t, None, task, author)
            got = families_in(b)
            assert got <= allowed, (name, task, author, got)
            assert len(dispatch.brief_text({**b, "profile": name}).encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES


def test_single_vendor_prints_same_vendor_degraded_hint():
    t = dispatch.resolved(POL, GPT_ONLY, "codex")
    b = dispatch.brief_pick(POL, GPT_ONLY, t, None, "synthesis", "gpt")
    r = b["review"]
    assert r["source"] == "none" and r["same_vendor"]["class"] == "codex-astra" and r["same_vendor"]["instances"] == ["cx"]
    text = dispatch.brief_text({**b, "profile": "gpt"})
    assert "同家降級（只有一家，不算跨家審查" in text and "serviceTier: default" in text
    t = dispatch.resolved(POL, CLAUDE_ONLY, "claude")
    r = dispatch.brief_pick(POL, CLAUDE_ONLY, t, None, "synthesis", "claude-sonnet")["review"]
    assert r["same_vendor"]["class"] == "claude-opus" and r["same_vendor"]["thinking"] == "xhigh"
    # 兩家以上不印同家降級（照原本的跨家審查）
    t = dispatch.resolved(POL, CLAUDE_GEM, "claude")
    assert "same_vendor" not in dispatch.brief_pick(POL, CLAUDE_GEM, t, None, "synthesis", "claude-opus")["review"]


def test_manual_accounts_hint_when_no_auto_cross_reviewer():
    # 2026-12-01：Gemini 手動帳號照 11-30 追加第 3 點暫停推薦（見 test_dispatch_pr30_fixes），這裡用 GPT 手動帳號驗同一套篩選
    rows = [
        {"id": "cx_m1", "driver": "codex", "usage_scope": "manual_only", "registered": True, "owner": None, "in_t3": True, "enabled": True},
        {"id": "cx_m2", "driver": "codex", "usage_scope": "manual_only", "registered": True, "owner": None, "in_t3": False, "enabled": True},
        {"id": "cx_other", "driver": "codex", "usage_scope": "manual_only", "registered": False, "owner": None, "in_t3": True, "enabled": True},
        {"id": "ag_m1", "driver": "antigravity", "usage_scope": "manual_only", "registered": True, "owner": None, "in_t3": True, "enabled": True},
        {"id": "c1", "driver": "claudeAgent", "usage_scope": "auto_dispatch", "registered": True, "owner": "self", "in_t3": True, "enabled": True},
    ]
    manual = dispatch.manual_candidates(rows)
    assert [m["instance"] for m in manual] == ["cx_m1"], "沒登記（擁有人未確認）、不在 T3、Gemini 手動帳號都不列"
    mine = {"instances": {**CLAUDE_ONLY["instances"], "cx_m1": {"driver": "codex", "classes": []}}}
    t = dispatch.resolved(POL, mine, "claude")
    b = dispatch.brief_pick(POL, mine, t, None, "synthesis", "claude-opus", manual=manual)
    m = b["review"]["manual"]
    assert b["review"]["source"] == "none" and (m["class"], m["thinking"], m["instances"]) == ("codex-astra", "high", ["cx_m1"])
    text = dispatch.brief_text({**b, "profile": "t"})
    assert "可手動派（手動帳號，要使用者同意）：codex-astra" in text and "cx_m1" in text and "serviceTier: default" in text
    # 沒有手動帳號時維持原本的「不做跨家審查」
    assert "manual" not in dispatch.brief_pick(POL, CLAUDE_ONLY, dispatch.resolved(POL, CLAUDE_ONLY, "claude"), None,
                                               "synthesis", "claude-opus", manual=[])["review"]


# ---------- 5. Codex 用量：只讀 usageLimits.windows ----------

def write_codex_cache(home, iid, weekly, session, reset):
    d = home / ".t3" / "caches"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{iid}.json").write_text(json.dumps({
        "auth": {"note": "auth-field-must-not-leak"},  # 假的 auth 欄位，只用來確認不會被讀出
        "usageLimits": {"checkedAt": ap.iso_utc(T0), "resetCredits": 3, "windows": [
            {"id": "primary", "kind": "session", "label": "Session", "usedPercent": session, "windowDurationMins": 300,
             "resetsAt": ap.iso_utc(T0 + timedelta(hours=2))},
            {"id": "secondary", "kind": "weekly", "label": "Weekly", "usedPercent": weekly, "windowDurationMins": 10080,
             "resetsAt": ap.iso_utc(reset)}]}}), encoding="utf-8")


def codex_rows():
    return [{"id": "cx", "driver": "codex", "account": "K", "label": "K", "auto": (True, ""), "usage_scope": "auto_dispatch",
             "registered": True, "owner": "self", "in_t3": True, "enabled": True},
            {"id": "cx_anne", "driver": "codex", "account": "A", "label": "A", "auto": (False, "只給手動"),
             "usage_scope": "manual_only", "registered": False, "owner": None, "in_t3": True, "enabled": True}]


@pytest.fixture
def auto_ok(monkeypatch):
    import accounts
    monkeypatch.setattr(accounts, "can_auto", lambda r, what, now=None: (r["usage_scope"] != "manual_only", ""))


def test_t3_codex_windows_map_session_and_weekly(tmp_path):
    write_codex_cache(tmp_path, "cx", 71, 14, T0 + timedelta(days=6))
    snap = ap.t3_usage_snapshot("cx", tmp_path)
    assert snap["seven_day"]["used_percentage"] == 71 and snap["five_hour"]["used_percentage"] == 14
    assert "auth-field" not in json.dumps(snap) and set(snap) == {"five_hour", "seven_day", "recorded_at", "source"}


def test_usage_all_lists_codex_session_and_weekly(tmp_path, auto_ok):
    write_codex_cache(tmp_path, "cx", 71, 14, T0 + timedelta(days=6))
    view = ap.quota_view_data(tmp_path / "state", POL, None, codex_rows(), home=tmp_path, now=T0)
    q = next(x for x in view["codex"] if x["instance"] == "cx")
    assert (q["weekly_used_pct"], q["five_hour_used_pct"], q["threshold"], q["status"]) == (71.0, 14.0, 80, "ok")
    assert view["codex_selection"]["chosen"] == "cx"
    text = ap.usage_view_text(view)
    assert "Codex（GPT）帳號額度" in text and "週已用 71%" in text and "5h 已用 14%" in text
    assert "cx_anne（A，手動）：未知" in text
    assert "auth-field" not in text and "auth-field" not in json.dumps(view, default=str)


def test_codex_weekly_first_order_and_threshold(tmp_path, auto_ok):
    write_codex_cache(tmp_path, "cx", 85, 10, T0 + timedelta(days=6))
    rows = codex_rows()
    qs = ap.codex_quotas(tmp_path / "state", rows, None, 80, home=tmp_path, now=T0)
    u = dispatch.instance_usage(next(q for q in qs if q["instance"] == "cx"), 80)
    assert u["over"] is True and u["pct"] == 85.0
    sel = ap.select_claude_instance(rows, None, qs, {}, now=T0, driver="codex")
    assert sel["ordered"] == ["cx"]


# ---------- 6. 降檔閘 ----------

def rec(th, i, first=True, dur=100.0, findings=None, work=None, name=EFFORT, level="high"):
    return {"schema_version": 2, "ts": f"2026-11-{10 + i // 10:02d}T{i % 10:02d}:00:00+00:00", "project": "P", "task": "synthesis",
            "level": level, "channel": "native", "instance": "native", "class": "claude-opus", "model": "claude-opus-5-5",
            "thinking": th, "first_pass": first, "retries": 0 if first else 1, "escalations": 0, "final_class": "claude-opus",
            "verdict": "pass", "error_kind": None, "origin": "field", "role": "author", "infra_issue": None,
            "scope": "complete", "unverified": False, "subject_pass": None, "model_ok": first, "defect_kind": None if first else "other",
            "retries_infra": 0, "retries_quality": 0 if first else 1, "judged_model": "claude-opus-5-5", "judged_thinking": th,
            "duration_sec": dur, "work_id": work or f"w-{th}-{i}", "eval_ref": None, "inferred": [],
            "effort_trial": name, "review_findings": findings}


def arm_rows(th, n_pass, n=20, dur=100.0, defects=1, reviewed=12):
    out = []
    for i in range(n):
        f = None
        if i < reviewed:
            f = 1 if i < defects else 0
        out.append(rec(th, i, first=i < n_pass, dur=dur, findings=f))
    return out


def effort_verdict(rows):
    return dispatch.stats(POL, rows)["trials"][EFFORT][0]


def test_effort_gate_recommends_downgrade_only_when_all_conditions_hold():
    p = effort_verdict(arm_rows("high", 18, dur=100.0) + arm_rows("xhigh", 19, dur=200.0))
    assert p["recommend"] and p["verdict"].startswith("建議降檔，等你拍板")
    assert p["arm"]["n"] == p["baseline"]["n"] == 20 and p["speedup_pct"] == 50.0 and p["gap_pp"] == 5.0
    text = dispatch.stats_text(dispatch.stats(POL, arm_rows("high", 18, dur=100.0) + arm_rows("xhigh", 19, dur=200.0)))
    assert f"降檔閘 {EFFORT}" in text and "試 high：20 筆" in text and "基準 xhigh：20 筆" in text and "95% CI" in text
    assert "建議降檔，等你拍板" in text and "不自動改" in text


@pytest.mark.parametrize("rows,expect", [
    (arm_rows("high", 18, n=19) + arm_rows("xhigh", 19), "樣本不足"),
    (arm_rows("high", 14) + arm_rows("xhigh", 19, dur=200.0), "維持 xhigh：high 一次通過率低 25.0 個百分點"),
    (arm_rows("high", 18, reviewed=5) + arm_rows("xhigh", 19, dur=200.0), "審查樣本不足"),
    (arm_rows("high", 18, defects=11, reviewed=12) + arm_rows("xhigh", 19, defects=0, reviewed=12, dur=200.0), "真缺陷率顯著較高"),
    (arm_rows("high", 18, dur=180.0) + arm_rows("xhigh", 19, dur=200.0), "中位耗時只快 10.0%"),
])
def test_effort_gate_keeps_baseline_otherwise(rows, expect):
    p = effort_verdict(rows)
    assert not p["recommend"] and expect in p["verdict"], p["verdict"]


def test_effort_gate_counts_only_tagged_rows_and_linked_reviews():
    untagged = [dict(r, effort_trial=None) for r in arm_rows("high", 20)]
    assert effort_verdict(untagged + arm_rows("xhigh", 19))["arm"]["n"] == 0
    arm = arm_rows("high", 18, reviewed=0) + arm_rows("xhigh", 19, reviewed=0, dur=200.0)
    carbon = {"class": "gemini-carbon", "model": "gemini-4-carbon", "judged_model": "gemini-4-carbon"}
    # 審查要在被審那一版之後（PR #30 複審：早於產出的審查不配給它）
    def after(r):
        return r["ts"].replace(":00:00+", ":30:00+")
    reviews = [dict(rec("high", 0), effort_trial=None, role="reviewer", subject_pass=(i != 0), work_id=r["work_id"],
                    ts=after(r), **carbon) for i, r in enumerate(arm[:12])]
    reviews += [dict(rec("high", 0), effort_trial=None, role="reviewer", subject_pass=True, work_id=r["work_id"],
                     ts=after(r), **carbon) for r in arm[20:32]]
    p = effort_verdict(arm + reviews)
    assert p["arm"]["reviewed_n"] == 12 and p["arm"]["defects"] == 1 and p["baseline"]["reviewed_n"] == 12
    assert p["recommend"]


def test_effort_gate_inactive_by_default_brief_unchanged():
    mine = {**CLAUDE_ONLY}
    assert dispatch.active_effort_trials(POL, mine) == {} and dispatch.effort_assignments(POL, mine) == {}
    t = dispatch.resolved(POL, mine, "claude")
    for task in POL["tasks"]:
        a = dispatch.brief_pick(POL, mine, t, None, task, "claude")
        b = dispatch.brief_pick(POL, mine, t, None, task, "claude", effort={})
        assert a == b and not a.get("effort_trial")
        assert "降檔閘" not in dispatch.brief_text({**a, "profile": "t"})
    assert "降檔閘" not in dispatch.show_text(t, "t", True, pol=POL, mine=mine)


def test_effort_gate_alternates_arms_per_work_package():
    mine = {**CLAUDE_ONLY, "effort_trials": [EFFORT], "effort_overrides": {"high.claude-opus": "xhigh"}}
    assert dispatch.check(POL, mine) == []
    assert dispatch.effort_assignments(POL, mine)[EFFORT]["thinking"] == "high", "沒有紀錄從低檔開始"
    log = [rec("high", 1, work="w1")]
    assert dispatch.effort_assignments(POL, mine, log)[EFFORT]["thinking"] == "xhigh"
    assert dispatch.effort_assignments(POL, mine, log, work_id="w1", project="P")[EFFORT]["thinking"] == "high"
    log2 = log + [rec("xhigh", 2, work="w2")]
    assert dispatch.effort_assignments(POL, mine, log2)[EFFORT]["thinking"] == "high", "一樣多就跟最近一次相反"
    pend = [{"effort_trial": EFFORT, "thinking": "high", "ts": "2026-11-30T00:00:00+00:00", "work_id": "w3"}]
    assert dispatch.effort_assignments(POL, mine, log2, pend)[EFFORT]["thinking"] == "xhigh", "pending 也算"
    t = dispatch.resolved(POL, mine, "claude")
    eff = dispatch.effort_assignments(POL, mine, log)
    b = dispatch.brief_pick(POL, mine, t, None, "synthesis", effort=eff)
    assert (b["primary"]["class"], b["primary"]["thinking"], b["primary"]["effort_trial"]) == ("claude-opus", "xhigh", EFFORT)
    text = dispatch.brief_text({**b, "profile": "t"})
    assert f"降檔閘 {EFFORT}：這次是 xhigh 臂" in text and f"--effort-trial {EFFORT}" in text
    # 降檔閘只套在指定的級別：docs（medium）照原本
    d = dispatch.brief_pick(POL, mine, t, None, "docs", effort=eff)
    assert not d["primary"].get("effort_trial")


def test_effort_trial_record_validation_and_pending_roundtrip(tmp_path):
    def ns(**kw):
        base = {"task": "synthesis", "cls": "claude-opus", "thinking": "high", "verdict": "pass", "first_pass": None,
                "retries": 0, "retries_infra": None, "retries_quality": None, "escalations": 0, "final_class": None,
                "origin": None, "role": None, "infra": None, "scope": None, "scope_capped": False, "unverified": False,
                "subject_pass": None, "model_ok": None, "defect": None, "duration_sec": None, "work": None,
                "eval_ref_json": None, "channel": "native", "instance": None, "level": None, "project": "P",
                "control": False, "error": None, "error_text": None, "note": None, "effort_trial": None,
                "review_findings": None}
        base.update(kw)
        return argparse.Namespace(**base)
    r = dispatch.make_record(POL, ns(effort_trial=EFFORT, review_findings=2), "v", "p", "P", T0)
    assert list(r)[-3:] == ["effort_trial", "review_findings", "trial"] and r["effort_trial"] == EFFORT and r["review_findings"] == 2
    assert tuple(r) == dispatch.LOG_FIELDS == tuple(POL["log"]["fields"])
    for bad in ({"effort_trial": "nope"}, {"effort_trial": EFFORT, "thinking": "medium"},
                {"effort_trial": EFFORT, "task": "docs"}, {"effort_trial": EFFORT, "cls": "claude-sonnet"},
                {"review_findings": -1}):
        with pytest.raises(SystemExit):
            dispatch.make_record(POL, ns(**bad), "v", "p", "P", T0)
    mine = {**CLAUDE_ONLY, "effort_trials": [EFFORT]}
    t = dispatch.resolved(POL, mine, "claude")
    b = dispatch.brief_pick(POL, mine, t, None, "synthesis", effort=dispatch.effort_assignments(POL, mine))
    b["work_id"] = "wp-7"
    _, path = dispatch.write_pending(tmp_path, b, now=T0)
    pend = json.loads(path.read_text(encoding="utf-8"))
    assert pend["effort_trial"] == EFFORT and pend["work_id"] == "wp-7" and dispatch.list_pending(tmp_path) == [pend]
    a = dispatch.apply_pending(ns(task=None, cls=None, thinking=None, channel=None), pend, pol=POL, now=T0)
    assert a.effort_trial == EFFORT and a.work == "wp-7"
    a = dispatch.apply_pending(ns(task=None, cls=None, thinking="xhigh", channel=None), pend, pol=POL, now=T0)
    assert a.effort_trial is None, "換了思考程度就不算這一臂"


def test_personal_effort_trials_validation():
    assert any("effort_trials" in e for e in dispatch.check(POL, {"effort_trials": ["sonnet-trial"]}))
    assert any("effort_trials" in e for e in dispatch.check(POL, {"effort_trials": "x"}))
    bad = copy.deepcopy(POL)
    bad["trials"][EFFORT]["arm"] = "xhigh"
    bad["trials"][EFFORT]["baseline"] = "high"
    assert any("arm 是要試的低檔" in e for e in dispatch.check(bad))


# ---------- 7. gpt-shadow：每個角色各自 >= 20 筆＋Wilson 才印轉正建議 ----------

def shadow_rows(cls, role, n, n_ok, level="high", th="high"):
    """影子試行的假紀錄：GPT 類別帶 brief 會印的 --trial gpt-shadow（2026-12-01 起只算帶標記的紀錄）；基準 Opus 不帶。"""
    out = []
    for i in range(n):
        r = rec(th, i, first=i < n_ok, name=None, level=level)
        r.update({"class": cls, "model": POL["model_classes"][cls]["model"], "judged_model": POL["model_classes"][cls]["model"],
                  "role": role, "work_id": f"{cls}-{role}-{i}", "task": "verify" if role == "reviewer" else "synthesis",
                  "trial": "gpt-shadow" if fam(cls) == "codex" else None})
        out.append(r)
    return out


def test_gpt_shadow_groups_by_class_and_role_and_promotes():
    rows = (shadow_rows("codex-astra", "author", 20, 18) + shadow_rows("claude-opus", "author", 12, 11)
            + shadow_rows("codex-sol", "reviewer", 5, 5, level="verify", th="xhigh"))
    per = dispatch.stats(POL, rows)["trials"]["gpt-shadow"]
    astra = next(p for p in per if p.get("group_class") == "codex-astra" and p.get("group_role") == "author")
    assert astra["promote"] and astra["verdict"].startswith("達轉正門檻，等你拍板")
    sol = next(p for p in per if p.get("group_class") == "codex-sol")
    assert not sol["promote"] and "樣本不足" in sol["verdict"]
    low = shadow_rows("codex-astra", "author", 20, 12) + shadow_rows("claude-opus", "author", 12, 11)
    p = next(p for p in dispatch.stats(POL, low)["trials"]["gpt-shadow"] if p.get("group_class") == "codex-astra")
    assert not p["promote"] and p["verdict"].startswith("不轉正")
    text = dispatch.stats_text(dispatch.stats(POL, rows))
    assert "試行 gpt-shadow（high、codex-astra、author）：達轉正門檻，等你拍板" in text


# ---------- 8. 設定訪談：Codex 實例設成自動派時預設帶 GPT 類別（GPT 可選） ----------

def test_pool_setup_codex_auto_dispatch_gets_gpt_classes():
    import pool_setup
    import yaml
    answers = {"profile": "alice", "instances": {
        "codex": {"driver": "codex", "account": "A", "owner": "self", "usage_scope": "auto_dispatch", "tos_ack": "測試同意"},
        "codex_shared": {"driver": "codex", "account": "B", "usage_scope": "manual_only"}}}
    assert pool_setup.validate_pool_answers(answers, ROOT / "data") == []
    md = pool_setup.render_dispatch_md(answers, ROOT / "data", today="2026-11-30")
    parsed = yaml.load(dispatch.FENCE.search(md).group(1), dispatch.NoDupLoader)  # SafeLoader 的子類別
    assert parsed["instances"]["codex"]["classes"] == GPT_CLASSES
    assert parsed["instances"]["codex_shared"]["classes"] == [], "手動帳號照樣留空"
    assert dispatch.check(POL, parsed) == []
