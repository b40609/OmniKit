"""PR #30 跨家審查（GPT Sol high，2026-12-01 BLOCK）9 項的回歸測試。
實例名、帳號名、快取內容都是假的；絕不讀真實的 ~/.t3/caches/*.json。"""
import argparse
import json
import shlex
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
GPT_CLASSES = ["codex-sol", "codex-astra", "codex-terra", "codex-luna"]
EFFORT = "effort-opus-high-vs-xhigh"
AUTH_SENTINEL = "FAKE-AUTH-SENTINEL-7f3a"  # 假的 auth 值：只用來確認不會被解析或帶出


def fam(cls):
    return dispatch.model_family(POL, cls)


# ---------- 1. Codex／Antigravity 快取：只解析 usageLimits，不建立 auth 物件 ----------

def usage_obj(weekly=71, session=14):
    return {"checkedAt": ap.iso_utc(T0), "windows": [
        {"id": "primary", "kind": "session", "usedPercent": session, "resetsAt": ap.iso_utc(T0 + timedelta(hours=2))},
        {"id": "secondary", "kind": "weekly", "usedPercent": weekly, "resetsAt": ap.iso_utc(T0 + timedelta(days=5))}]}


def auth_obj():
    # 誘餌：auth 裡藏一個巢狀的 usageLimits 與一段長得像鍵的字串，頂層掃描不能被騙
    return {"token": AUTH_SENTINEL, "nested": {"usageLimits": usage_obj(weekly=99, session=99)},
            "s": '"usageLimits": {"windows": []}', "esc": 'a\\"b{[', "n": [1, 2.5, True, None]}


def write_cache(home, iid, text):
    d = home / ".t3" / "caches"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{iid}.json").write_text(text, encoding="utf-8")


@pytest.fixture
def decoded(monkeypatch):
    """記下所有 json 解碼出來的物件（json.loads 與 raw_decode 都會經過 JSONDecoder.raw_decode）。"""
    seen = []
    orig = json.JSONDecoder.raw_decode

    def spy(self, s, idx=0):
        obj, end = orig(self, s, idx)
        seen.append(obj)
        return obj, end
    monkeypatch.setattr(json.JSONDecoder, "raw_decode", spy)
    return seen


@pytest.mark.parametrize("order", ["auth_first", "usage_first"])
def test_codex_cache_parses_only_usage_limits(tmp_path, decoded, order):
    parts = [f'"auth": {json.dumps(auth_obj())}', f'"usageLimits": {json.dumps(usage_obj())}']
    if order == "usage_first":
        parts.reverse()
    write_cache(tmp_path, "cx", "{\n  " + ",\n  ".join(parts) + ', "tail": {"x": [1, {"y": "}"}]}\n}')
    snap = ap.t3_usage_snapshot("cx", tmp_path)
    assert snap["seven_day"]["used_percentage"] == 71 and snap["five_hour"]["used_percentage"] == 14
    leaked = AUTH_SENTINEL in repr(decoded)  # 先算成布林，失敗時 pytest 才不會把解出的內容印出來
    auth_dict = any(isinstance(o, dict) and "auth" in o for o in decoded)
    assert not leaked and not auth_dict, "auth 欄位被解析成 Python 物件了"
    assert AUTH_SENTINEL not in json.dumps(snap)


def test_agy_cache_parses_only_usage_limits(tmp_path, decoded):
    usage = {"checkedAt": ap.iso_utc(T0), "windows": [
        {"id": "gemini-weekly", "usedPercent": 30, "resetsAt": ap.iso_utc(T0 + timedelta(days=3))}]}
    write_cache(tmp_path, "ag", json.dumps({"auth": auth_obj(), "usageLimits": usage}))
    q = ap.t3_agy_quota("ag", tmp_path)
    assert q and q["buckets"]["gemini"]["weekly_remaining_pct"] == 70.0
    leaked = AUTH_SENTINEL in repr(decoded) or AUTH_SENTINEL in json.dumps(q)
    assert not leaked


@pytest.mark.parametrize("text", [
    '{"auth": {"token": "' + AUTH_SENTINEL + '"}, "usageLimits": {"windows": [ {"kind": "weekly", "usedPercent": ',
    '{"auth": {"token": "' + AUTH_SENTINEL + '"}, "usageLimits": {"windows": [}' + "}",
    '{"auth": {"token": "' + AUTH_SENTINEL + '", "usageLimits": ',
    '["' + AUTH_SENTINEL + '"]',
    '{"auth": "' + AUTH_SENTINEL + '"}',
])
def test_broken_cache_returns_none_without_leaking_auth(tmp_path, capsys, text):
    write_cache(tmp_path, "cx", text)
    assert ap.t3_usage_snapshot("cx", tmp_path) is None
    assert ap.t3_agy_quota("cx", tmp_path) is None
    path = tmp_path / ".t3" / "caches" / "cx.json"
    try:
        ap.t3_cache_usage_limits(path)
    except ValueError as e:
        # 例外訊息、參數與串接的例外都不帶檔案內容（JSONDecodeError.doc 會帶整份檔案，不能留在 __context__）
        assert AUTH_SENTINEL not in str(e) and AUTH_SENTINEL not in repr(e.args)
        assert e.__context__ is None and e.__cause__ is None
    out = capsys.readouterr()
    assert AUTH_SENTINEL not in out.out and AUTH_SENTINEL not in out.err


def test_cache_reader_rejects_oversized_file(tmp_path, monkeypatch):
    write_cache(tmp_path, "cx", json.dumps({"usageLimits": usage_obj()}))
    monkeypatch.setattr(ap, "T3_CACHE_MAX_BYTES", 10)
    assert ap.t3_usage_snapshot("cx", tmp_path) is None


# ---------- 2. 額度到期改判：brief 的審查要帶 swap 的 options（serviceTier: default） ----------

BURN_MINE = {"instances": {
    "cx_a": {"driver": "codex", "classes": GPT_CLASSES},
    "cx_b": {"driver": "codex", "classes": GPT_CLASSES},
    "c1": {"driver": "claudeAgent", "classes": ["claude-opus"]}}}


def test_burn_review_in_brief_carries_service_tier():
    cands = {"codex": [{"instance": "cx_a", "why": "距週重置 20 小時（測試）"}]}
    burn = dispatch.burn_decision(POL, BURN_MINE, cands, "claude")
    assert burn["triggered"]
    sw = next(s for s in burn["swaps"] if s["author_class"] == "codex-sol")
    assert sw["options"] == {"serviceTier": "default"}
    t = dispatch.resolved(POL, BURN_MINE, "claude")
    b = dispatch.brief_pick(POL, BURN_MINE, t, burn, "verify", "gpt")
    r = b["review"]
    # 2026-12-03：寫的與審的必須不同家；額度到期改判只附成附加工作（burn_extra，仍帶 serviceTier），審查走跨家 claude-opus
    assert (r["source"], r["class"]) == ("cross_vendor", "claude-opus")
    assert r["burn_extra"]["options"] == {"serviceTier": "default"}
    assert '"serviceTier": "default"' in json.dumps(r)
    text = dispatch.brief_text({**b, "profile": "t"})
    assert "codex-astra（gpt-6.2-astra）reasoningEffort high、serviceTier: default" in text
    assert "任務說明寫明：級別 verify、effort xhigh（審查路由）" in text


# ---------- 3. GPT 作者不能派給 Fable 審；有 Fable 時 Opus 備援仍要審 GPT ----------

FABLE_GPT = {"instances": {
    "c_f": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-fable"]},
    "cx": {"driver": "codex", "classes": GPT_CLASSES}}}


def test_fable_review_options_only_review_gemini_output():
    for lv_name, lv in POL["levels"].items():
        for o in lv.get("second_opinion") or []:
            if o["class"] == "claude-fable":
                assert o.get("author_families") == ["gemini"], lv_name


@pytest.mark.parametrize("task", ["synthesis", "accounting", "hard-bug", "verify", "architecture"])
def test_gpt_author_with_fable_and_no_carbon_gets_opus_xhigh(task):
    t = dispatch.resolved(POL, FABLE_GPT, "claude")
    b = dispatch.brief_pick(POL, FABLE_GPT, t, None, task, "gpt")
    r = b["review"]
    assert (r["source"], r["class"], r["thinking"]) == ("cross_vendor", "claude-opus", "xhigh"), (task, r)
    assert r["instance"] == "native" and "c_f" in r["instances"]
    assert "審查（作者 codex-sol）：claude-opus（claude-opus-5-6）effort xhigh" in dispatch.brief_text({**b, "profile": "t"})
    # 已簽核的舊政策仍按原代號顯示，不能把舊路由改標為 5.6。
    legacy = {**POL, "model_classes": {**POL["model_classes"],
              "claude-opus": {**POL["model_classes"]["claude-opus"], "model": "claude-opus-5-5"}}}
    b = dispatch.brief_pick(legacy, FABLE_GPT, dispatch.resolved(legacy, FABLE_GPT, "claude"), None, task, "gpt")
    assert "審查（作者 codex-sol）：claude-opus（claude-opus-5-5）effort xhigh" in dispatch.brief_text({**b, "profile": "t"})
    # Gemini 作者照舊由 Fable 審（有 Fable 時不退回 Opus）
    g = dispatch.brief_pick(POL, FABLE_GPT, t, None, task, "gemini")["review"]
    assert (g["class"], g["thinking"]) == ("claude-fable", "high")


def test_show_marks_opus_backup_still_used_for_other_authors():
    t = dispatch.resolved(POL, FABLE_GPT, "claude")
    opus = next(o for o in t["verify"]["options"] if o["class"] == "claude-opus" and o["kind"] == "second_opinion")
    assert opus["skip"] and opus["superseded"] == "claude-fable" and opus["superseded_for"] == ["gemini"]
    text = dispatch.show_text(t, "t", True, pol=POL, mine=FABLE_GPT)
    assert "審 gemini 產出時已有 claude-fable；審其他家產出仍用這個備援：實例 native、c_f" in text


# ---------- 4. 已耗盡（5 小時或每週 100%）的實例不進主路由與審查候選 ----------

def codex_account(classes=GPT_CLASSES):
    return {"driver": "codex", "classes": list(classes), "owner": "self", "tos_ack": "測試"}


def codex_usage(home, iid, weekly, session):
    write_cache(home, iid, json.dumps({"auth": {"token": AUTH_SENTINEL}, "usageLimits": {
        "checkedAt": datetime.now(UTC).isoformat(), "windows": [
            {"kind": "weekly", "usedPercent": weekly, "resetsAt": (datetime.now(UTC) + timedelta(days=4)).isoformat()},
            {"kind": "session", "usedPercent": session, "resetsAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}]}}))


@pytest.fixture
def synthetic_home(tmp_path, monkeypatch):
    """隔離的家目錄：T3 設定、快取、狀態都在 tmp_path，不碰真實的 ~/.t3 與 ~/.omnikit。"""
    import homes
    home = tmp_path / "home"
    (home / ".t3" / "userdata").mkdir(parents=True)
    monkeypatch.setattr(homes, "HOME", home)
    monkeypatch.setenv("T3CODE_HOME", str(home / ".t3"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def live(home, instances, agent="codex"):
    (home / ".t3" / "userdata" / "settings.json").write_text(json.dumps({"providerInstances": {
        k: {"driver": v["driver"], "enabled": True} for k, v in instances.items()}}), encoding="utf-8")
    mine = {"instances": instances}
    return mine, dispatch.live_view(POL, mine, ROOT / "data", home / "state", agent)


def test_depleted_codex_is_excluded_from_route_and_review(synthetic_home):
    codex_usage(synthetic_home, "cx_a", 30, 100)   # 5 小時用完、週還有
    codex_usage(synthetic_home, "cx_b", 50, 10)
    mine, lv = live(synthetic_home, {"cx_a": codex_account(), "cx_b": codex_account()})
    assert "cx_a" not in lv["codex_selection"]["ordered"]
    b = dispatch.brief_pick(POL, mine, lv["table"], lv["burn"], "verify", None, manual=lv["manual"])
    assert b["primary"]["class"] == "codex-sol" and b["primary"]["instances"] == ["cx_b"]
    sol = next(o for o in lv["table"]["verify"]["options"] if o["class"] == "codex-sol" and o["kind"] == "route")
    assert any(x["instance"] == "cx_a" and "見底" in x["why"] for x in sol["blocked"])
    # 主控是 Claude（原生子代理）時，審 Claude 產出的 GPT 審查者也不能選到見底的 cx_a
    _, lc = live(synthetic_home, {"cx_a": codex_account(), "cx_b": codex_account()}, agent="claude")
    r = dispatch.brief_pick(POL, mine, lc["table"], lc["burn"], "verify", "claude", manual=lc["manual"])["review"]
    assert r["class"] == "codex-sol" and r["instances"] == ["cx_b"]


def test_only_depleted_codex_leaves_no_route_or_review(synthetic_home):
    codex_usage(synthetic_home, "cx_a", 30, 100)
    mine, lv = live(synthetic_home, {"cx_a": codex_account()})
    b = dispatch.brief_pick(POL, mine, lv["table"], lv["burn"], "verify", None, manual=lv["manual"])
    assert b["primary"] is None
    _, lc = live(synthetic_home, {"cx_a": codex_account()}, agent="claude")
    r = dispatch.brief_pick(POL, mine, lc["table"], lc["burn"], "verify", "claude", manual=lc["manual"])["review"]
    assert r["source"] == "none" and not r.get("class")
    sol = next(o for o in lc["table"]["verify"]["options"] if o["class"] == "codex-sol" and o["kind"] == "second_opinion")
    assert sol["skip"] and sol["blocked"][0]["instance"] == "cx_a" and "5 小時額度已見底" in sol["blocked"][0]["why"]


def test_depleted_instances_excluded_from_burn_swaps():
    burn = dispatch.burn_decision(POL, BURN_MINE, {"codex": [{"instance": "cx_a", "why": "x"}]}, "claude",
                                  depleted={"cx_b": "5 小時額度已見底"})
    for s in burn["swaps"]:
        assert "cx_b" not in s["instances"]


def test_resolved_blocks_depleted_claude_and_codex_instances():
    mine = {"instances": {"c1": {"driver": "claudeAgent", "classes": ["claude-opus"]},
                          "cx": {"driver": "codex", "classes": GPT_CLASSES}}}
    t = dispatch.resolved(POL, mine, "codex", depleted={"c1": "見底（測試）", "cx": "見底（測試）"})
    for lv in t.values():
        for o in lv["options"]:
            assert "c1" not in o["instances"] and "cx" not in o["instances"]


def test_depleted_fable_does_not_supersede_opus_backup():
    mine = {"instances": {"c_f": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-fable"]},
                          "c_o": {"driver": "claudeAgent", "classes": ["claude-opus"]},
                          "ag": {"driver": "antigravity", "classes": ["gemini-pro"]}}}
    t = dispatch.resolved(POL, mine, "codex", depleted={"c_f": "見底（測試）"})
    opus = next(o for o in t["verify"]["options"] if o["class"] == "claude-opus" and o["kind"] == "second_opinion")
    assert not opus["superseded"] and opus["instances"] == ["c_o"]
    r = dispatch.brief_pick(POL, mine, t, None, "verify", "gemini")["review"]
    assert (r["class"], r["thinking"], r["instances"]) == ("claude-opus", "xhigh", ["c_o"])


# ---------- 5. 降檔閘：每個 work_id 只計一次；只採計實地、跨家的連結審查 ----------

def rec(th, i, first=True, dur=100.0, findings=None, work=None, name=EFFORT, level="high", cls="claude-opus"):
    model = POL["model_classes"][cls]["model"]
    return {"schema_version": 2, "ts": f"2026-11-{10 + i // 10:02d}T{i % 10:02d}:00:00+00:00", "project": "P",
            "task": "synthesis", "level": level, "channel": "native", "instance": "native", "class": cls, "model": model,
            "thinking": th, "first_pass": first, "retries": 0 if first else 1, "escalations": 0, "final_class": cls,
            "verdict": "pass", "error_kind": None, "origin": "field", "role": "author", "infra_issue": None,
            "scope": "complete", "unverified": False, "subject_pass": None, "model_ok": first,
            "defect_kind": None if first else "other", "retries_infra": 0, "retries_quality": 0 if first else 1,
            "judged_model": model, "judged_thinking": th, "duration_sec": dur, "work_id": work or f"w-{th}-{i}",
            "eval_ref": None, "inferred": [], "effort_trial": name, "review_findings": findings, "trial": None}


def arm_rows(th, n_pass, n=20, dur=100.0, defects=1, reviewed=12):
    return [rec(th, i, first=i < n_pass, dur=dur, findings=(1 if i < defects else 0) if i < reviewed else None)
            for i in range(n)]


def effort_verdict(rows):
    return dispatch.stats(POL, rows)["trials"][EFFORT][0]


def review_of(row, *, cls="gemini-carbon", origin="field", subject_pass=True, minutes=30):
    """審 row 這一版的審查紀錄：時間預設在產出後 30 分鐘（複審 R2：審查要在產出之後才配得上）。"""
    r = rec("high", 0, name=None, cls=cls, work=row["work_id"])
    ts = datetime.fromisoformat(row["ts"]) + timedelta(minutes=minutes)
    r.update({"role": "reviewer", "origin": origin, "subject_pass": subject_pass, "ts": ts.isoformat()})
    return r


def test_effort_gate_counts_each_work_id_once():
    rows = ([dict(r, work_id="one-high") for r in arm_rows("high", 20, dur=60, defects=0, reviewed=20)]
            + [dict(r, work_id="one-xhigh") for r in arm_rows("xhigh", 20, dur=100, defects=0, reviewed=20)])
    p = effort_verdict(rows)
    assert (p["arm"]["n"], p["baseline"]["n"]) == (1, 1)
    assert not p["recommend"] and "樣本不足" in p["verdict"]
    assert p["arm"]["duplicates_dropped"] == 19


def test_effort_gate_work_id_in_both_arms_counts_once():
    rows = arm_rows("high", 20) + arm_rows("xhigh", 20, dur=200.0)
    clash = dict(rows[0], thinking="xhigh", judged_thinking="xhigh", ts="2026-12-01T00:00:00+00:00")
    p = effort_verdict(rows + [clash])
    assert (p["arm"]["n"], p["baseline"]["n"]) == (20, 20)


@pytest.mark.parametrize("cls,origin", [("claude-opus", "eval"), ("claude-opus", "field"), ("gemini-carbon", "eval"),
                                        ("antigravity-opus", "field")])
def test_effort_gate_ignores_same_family_or_non_field_reviews(cls, origin):
    authors = arm_rows("high", 18, dur=60, reviewed=0) + arm_rows("xhigh", 19, dur=100, reviewed=0)
    reviews = [review_of(r, cls=cls, origin=origin) for r in authors]
    p = effort_verdict(authors + reviews)
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (0, 0)
    assert not p["recommend"] and "審查樣本不足" in p["verdict"]


def test_effort_gate_counts_field_cross_family_reviews():
    authors = arm_rows("high", 18, dur=60, reviewed=0) + arm_rows("xhigh", 19, dur=100, reviewed=0)
    reviews = [review_of(r, cls=c) for r, c in zip(authors, ["gemini-carbon", "codex-sol"] * 20, strict=False)]
    p = effort_verdict(authors + reviews)
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (20, 20) and p["recommend"]


# ---------- 6. gpt-shadow：只算 brief 帶標記、角色／模型／檔位對得上路由的紀錄 ----------

def shadow(cls, n, n_ok, *, th="high", role="author", level="high", task="synthesis", trial="gpt-shadow"):
    out = []
    for i in range(n):
        r = rec(th, i, first=i < n_ok, name=None, level=level, cls=cls)
        r.update({"role": role, "task": task, "work_id": f"{cls}-{role}-{th}-{i}", "trial": trial})
        out.append(r)
    return out


def opus_baseline(n=12, ok=11, level="high", role="author", task="synthesis"):
    return shadow("claude-opus", n, ok, level=level, role=role, task=task, trial=None)


def shadow_groups(rows):
    return dispatch.stats(POL, rows)["trials"]["gpt-shadow"]


def test_gpt_shadow_ignores_untagged_and_mismatched_rows():
    untagged_low = shadow("codex-astra", 20, 20, th="low", trial=None)
    p = shadow_groups(untagged_low + opus_baseline(20, 20))
    assert not any(g["promote"] for g in p) and all(g.get("trial_n", 0) == 0 for g in p)
    for bad in (shadow("codex-astra", 20, 20, th="low"),                          # 檔位不是路由的 high
                shadow("codex-astra", 20, 20, role="reviewer"),                   # synthesis 的路由角色是 author
                shadow("codex-sol", 20, 20, th="medium"),                         # high 級沒有 Sol 路由
                [dict(r, judged_model="claude-opus-5-5") for r in shadow("codex-astra", 20, 20)],  # 實際模型換了
                shadow("codex-astra", 20, 20, trial="sonnet-trial")):
        p = shadow_groups(bad + opus_baseline(20, 20))
        assert not any(g["promote"] for g in p) and all(g.get("trial_n", 0) == 0 for g in p)


def test_gpt_shadow_promotes_tagged_rows_with_defect_and_quota_evidence():
    rows = shadow("codex-astra", 20, 18) + opus_baseline()
    rows[0]["review_findings"] = 0
    rows[1]["review_findings"] = 2
    rows.append(dict(shadow("codex-astra", 1, 0)[0], work_id="q1", infra_issue="quota", model_ok=None, first_pass=False))
    g = next(x for x in shadow_groups(rows) if x.get("group_class") == "codex-astra")
    assert g["promote"] and g["trial_n"] == 20
    assert (g["reviewed_n"], g["defects"], g["quota_issues"]) == (2, 1, 1)
    assert "真缺陷：已審 2 筆、確認 1 筆" in g["verdict"] and "額度或限速問題 1 筆" in g["verdict"]
    # verify 級的 Sol xhigh 路由角色是 reviewer
    v = shadow("codex-sol", 20, 19, th="xhigh", role="reviewer", level="verify", task="verify")
    v += opus_baseline(level="verify", role="reviewer", task="verify")
    g = next(x for x in shadow_groups(v) if x.get("group_class") == "codex-sol")
    assert g["promote"] and g["group_role"] == "reviewer"


GPT_ONLY = {"instances": {"cx": {"driver": "codex", "classes": GPT_CLASSES}}}


def ns(**kw):
    base = {"task": "synthesis", "cls": "codex-astra", "thinking": "high", "verdict": "pass", "first_pass": None,
            "retries": 0, "retries_infra": None, "retries_quality": None, "escalations": 0, "final_class": None,
            "origin": None, "role": None, "infra": None, "scope": None, "scope_capped": False, "unverified": False,
            "subject_pass": None, "model_ok": None, "defect": None, "duration_sec": None, "work": None,
            "eval_ref_json": None, "channel": "delegate_task", "instance": "cx", "level": None, "project": "P",
            "control": False, "error": None, "error_text": None, "note": None, "effort_trial": None,
            "review_findings": None, "trial": None}
    base.update(kw)
    return argparse.Namespace(**base)


def test_gpt_shadow_tag_flows_from_brief_to_pending_to_log(tmp_path):
    t = dispatch.resolved(POL, GPT_ONLY, "codex")
    b = dispatch.brief_pick(POL, GPT_ONLY, t, None, "synthesis")
    assert (b["primary"]["class"], b["primary"]["thinking"], b["primary"]["trial"]) == ("codex-astra", "high", "gpt-shadow")
    text = dispatch.brief_text({**b, "profile": "t"})
    assert "--trial gpt-shadow" in text
    _, path = dispatch.write_pending(tmp_path, b, now=T0)
    pend = json.loads(path.read_text(encoding="utf-8"))
    assert pend["trial"] == "gpt-shadow"
    a = dispatch.apply_pending(ns(task=None, cls=None, thinking=None, channel=None, instance=None), pend, pol=POL, now=T0)
    assert a.trial == "gpt-shadow"
    r = dispatch.make_record(POL, a, "v", "p", "P", T0)
    assert r["trial"] == "gpt-shadow" and tuple(r) == dispatch.LOG_FIELDS == tuple(POL["log"]["fields"])
    a = dispatch.apply_pending(ns(task=None, cls=None, thinking="low", channel=None, instance=None), pend, pol=POL, now=T0)
    assert a.trial is None, "換了思考程度就不算試行樣本"
    # Claude 主路由沒有試行標記
    t2 = dispatch.resolved(POL, {"instances": {}}, "claude")
    assert not dispatch.brief_pick(POL, None, t2, None, "synthesis")["primary"].get("trial")


@pytest.mark.parametrize("bad", [{"trial": "nope"}, {"trial": EFFORT}, {"trial": "gpt-shadow", "cls": "claude-opus"}])
def test_log_trial_flag_validation(bad):
    with pytest.raises(SystemExit):
        dispatch.make_record(POL, ns(**bad), "v", "p", "P", T0)


def test_cli_log_accepts_codex_reviewer_and_trial_dry_run(tmp_path, monkeypatch, capsys):
    import profiles
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    monkeypatch.setattr(profiles, "STATE", tmp_path)
    rc = dispatch.main(["log", "--task", "synthesis", "--class", "codex-sol", "--thinking", "high", "--role", "reviewer",
                        "--channel", "delegate_task", "--instance", "cx", "--verdict", "pass", "--subject-pass", "yes",
                        "--dry-run", "--project", "P"])
    out = capsys.readouterr().out
    assert rc == 0 and "（預覽，沒有寫入）" in out
    rec_ = json.loads(out.splitlines()[0])
    assert (rec_["class"], rec_["role"], rec_["trial"]) == ("codex-sol", "reviewer", None)
    rc = dispatch.main(["log", "--task", "synthesis", "--class", "codex-astra", "--thinking", "high", "--trial", "gpt-shadow",
                        "--channel", "delegate_task", "--instance", "cx", "--verdict", "pass", "--dry-run", "--project", "P"])
    assert rc == 0 and json.loads(capsys.readouterr().out.splitlines()[0])["trial"] == "gpt-shadow"
    assert not dispatch.log_path(tmp_path).exists()


# ---------- 7. 降檔閘：真缺陷率 Wilson 區間要重疊 ----------

def test_effort_gate_requires_overlapping_defect_intervals():
    p = effort_verdict(arm_rows("high", 20, dur=60, defects=0, reviewed=20)
                       + arm_rows("xhigh", 20, dur=100, defects=20, reviewed=20))
    assert p["arm"]["defect_wilson_ci"] == [0.0, 0.1611] and p["baseline"]["defect_wilson_ci"] == [0.8389, 1.0]
    assert not p["recommend"] and "沒有重疊" in p["verdict"]


# ---------- 8. brief 不能輸出被 forbid_thinking 禁用的降檔閘檔位 ----------

def test_brief_skips_effort_arm_forbidden_by_personal_layer(tmp_path):
    mine = {"instances": {"c1": {"driver": "claudeAgent", "classes": ["claude-opus"]}},
            "effort_trials": [EFFORT], "forbid_thinking": {"claude-opus": ["high"]}}
    assert any("forbid_thinking 禁用" in e for e in dispatch.check(POL, mine))
    t = dispatch.resolved(POL, mine, "claude")
    eff = dispatch.effort_assignments(POL, mine)
    assert eff[EFFORT]["thinking"] == "high"
    b = dispatch.brief_pick(POL, mine, t, None, "synthesis", effort=eff)
    p = b["primary"]
    assert (p["class"], p["thinking"]) == ("claude-opus", "xhigh") and not p.get("effort_trial")
    assert not b.get("effort_trial") and "forbid_thinking" in p["effort_conflict"]
    text = dispatch.brief_text({**b, "profile": "t"})
    assert "--effort-trial" not in text and "降檔閘 effort-opus-high-vs-xhigh 暫停" in text
    b["work_id"] = "w1"
    _, path = dispatch.write_pending(tmp_path, b, now=T0)
    assert "effort_trial" not in json.loads(path.read_text(encoding="utf-8"))


# ---------- 9. 11-30 追加：Gemini 手動帳號暫不列進 review.manual（登記保留） ----------

def test_manual_hint_skips_gemini_accounts_but_keeps_gpt():
    rows = [
        {"id": "ag_m1", "driver": "antigravity", "usage_scope": "manual_only", "registered": True, "owner": None,
         "in_t3": True, "enabled": True},
        {"id": "cx_m", "driver": "codex", "usage_scope": "manual_only", "registered": True, "owner": "self",
         "in_t3": True, "enabled": True},
    ]
    assert [m["instance"] for m in dispatch.manual_candidates(rows)] == ["cx_m"]
    mine = {"instances": {"c1": {"driver": "claudeAgent", "classes": ["claude-opus"]},
                          "ag_m1": {"driver": "antigravity", "classes": []}}}
    t = dispatch.resolved(POL, mine, "claude")
    only_gemini = dispatch.manual_candidates(rows[:1])
    r = dispatch.brief_pick(POL, mine, t, None, "synthesis", "claude-opus", manual=only_gemini)["review"]
    assert r["source"] == "none" and "manual" not in r
    r = dispatch.brief_pick(POL, mine, t, None, "synthesis", "claude-opus", manual=dispatch.manual_candidates(rows))["review"]
    assert (r["manual"]["class"], r["manual"]["instances"]) == ("codex-sol", ["cx_m"])


# ---------- R2（2026-12-01 GPT Sol high 第二輪複審 BLOCK：2 P1＋3 P2）----------

def test_r2_review_before_output_is_not_counted():
    """P1：審查時間早於受測產出（審的是舊版）不能算已審，也不能因此建議降檔。"""
    authors = arm_rows("high", 20, dur=100, reviewed=0) + arm_rows("xhigh", 20, dur=200, reviewed=0)
    reviews = [review_of(a, minutes=-24 * 60) for a in authors]
    p = effort_verdict(authors + reviews)
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (0, 0)
    assert not p["recommend"] and "審查樣本不足" in p["verdict"]


def test_r2_review_after_newer_version_belongs_to_newer_version():
    """P1：同一個 work_id 之後又有新一版產出，新一版之後的審查不算到最早那筆受測產出。"""
    authors = arm_rows("high", 20, dur=100, reviewed=0) + arm_rows("xhigh", 20, dur=200, reviewed=0)
    newer = [dict(a, ts=(datetime.fromisoformat(a["ts"]) + timedelta(hours=1)).isoformat(), effort_trial=None)
             for a in authors]
    late = [review_of(a, minutes=90, subject_pass=False) for a in authors]   # 新一版之後才審
    p = effort_verdict(authors + newer + late)
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (0, 0)
    early = [review_of(a, minutes=30) for a in authors]                       # 新一版之前審的才算
    p = effort_verdict(authors + newer + early)
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (20, 20)


def test_r2_reviews_without_readable_time_are_not_linked():
    authors = arm_rows("high", 20, dur=100, reviewed=0) + arm_rows("xhigh", 20, dur=200, reviewed=0)
    reviews = [dict(review_of(a), ts="not-a-time") for a in authors]
    p = effort_verdict(authors + reviews)
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (0, 0)


def test_r2_replayed_gpt_shadow_record_counts_once():
    """P1：同一筆有效紀錄重放 20 次只算 1 筆，不能轉正；沒有 work_id 的完全相同紀錄也只算 1 筆。"""
    one = shadow("codex-astra", 1, 1)[0]
    g = next(x for x in shadow_groups([dict(one) for _ in range(20)] + opus_baseline(20, 20))
             if x.get("group_class") == "codex-astra")
    assert g["trial_n"] == 1 and not g["promote"] and "樣本不足" in g["verdict"]
    bare = dict(one, work_id=None)
    g = next(x for x in shadow_groups([dict(bare) for _ in range(20)] + opus_baseline(20, 20))
             if x.get("group_class") == "codex-astra")
    assert g["trial_n"] == 1 and not g["promote"]
    # 基準也去重：同一筆 Opus 重放不能湊滿 min_baseline
    base_one = opus_baseline(1, 1)[0]
    g = next(x for x in shadow_groups(shadow("codex-astra", 20, 20) + [dict(base_one) for _ in range(20)])
             if x.get("group_class") == "codex-astra")
    assert g["baseline_n"] == 1 and not g["promote"] and "基準不足" in g["verdict"]


def test_r2_off_route_quota_rows_are_not_counted():
    """P2：帶 gpt-shadow 但檔位不在路由（Astra low）的額度失敗不算進轉正報告的額度問題。"""
    rows = shadow("codex-astra", 20, 20) + opus_baseline(20, 20)
    bad = dict(shadow("codex-astra", 1, 0, th="low")[0], work_id="q-low", model_ok=None, infra_issue="quota")
    good = dict(shadow("codex-astra", 1, 0)[0], work_id="q-high", model_ok=None, infra_issue="quota",
                judged_model="claude-opus-5-5")  # 撞額度換手、實際模型改掉的仍算
    g = next(x for x in shadow_groups(rows + [bad]) if x.get("group_class") == "codex-astra")
    assert g["quota_issues"] == 0
    g = next(x for x in shadow_groups(rows + [bad, good]) if x.get("group_class") == "codex-astra")
    assert g["quota_issues"] == 1


def test_r2_gpt_backup_keeps_trial_tag_in_text_pending_and_log(tmp_path):
    """P2：Opus 主路由、Astra 備援時，改用備援的 log 樣板帶 --trial；pending 記備援，--from-brief 填備援也帶標記。"""
    t = dispatch.resolved(POL, GPT_ONLY, "claude")
    b = dispatch.brief_pick(POL, GPT_ONLY, t, None, "synthesis")
    bk = b["backup"]
    assert b["primary"]["class"] == "claude-opus" and bk["class"] == "codex-astra" and bk["trial"] == "gpt-shadow"
    text = dispatch.brief_text({**b, "profile": "t"})
    assert "改用備援時 log" in text and "--trial gpt-shadow" in text
    _, path = dispatch.write_pending(tmp_path, b, now=T0)
    pend = json.loads(path.read_text(encoding="utf-8"))
    assert not pend.get("trial") and pend["backup"]["trial"] == "gpt-shadow"
    text2 = dispatch.brief_text({**b, "profile": "t", "brief_id": "b20261201-000000-abcdef"})
    assert "改用備援時 log：uv run scripts/run.py log --from-brief b20261201-000000-abcdef --class codex-astra" in text2
    # 只給 --class（其他由 pending 的備援帶入）或全部顯式給，都帶到試行標記
    for kw in ({"thinking": None, "channel": None, "instance": None},
               {"thinking": bk["thinking"], "channel": bk["channel"], "instance": bk["instance"]}):
        a = dispatch.apply_pending(ns(task=None, cls=bk["class"], **kw), pend, pol=POL, now=T0)
        assert (a.thinking, a.channel, a.instance, a.trial) == (bk["thinking"], bk["channel"], bk["instance"], "gpt-shadow")
        assert dispatch.make_record(POL, a, "v", "p", "P", T0)["trial"] == "gpt-shadow"
    a = dispatch.apply_pending(ns(task=None, cls=bk["class"], thinking="low", channel=None, instance=None),
                               pend, pol=POL, now=T0)
    assert a.trial is None, "換了思考程度就不算試行樣本"
    a = dispatch.apply_pending(ns(task=None, cls=None, thinking=None, channel=None, instance=None), pend, pol=POL, now=T0)
    assert a.cls == "claude-opus" and a.trial is None, "照主路由記就不帶備援的標記"


@pytest.mark.parametrize("cut", ["drop_last_brace", "trailing_garbage", "missing_after_usage"])
def test_r2_truncated_cache_is_not_a_valid_snapshot(tmp_path, cut):
    """P2：缺最外層右大括號、尾端多東西、usageLimits 後面截斷的快取，都不能當有效額度快照（完整 JSON 才採信）。"""
    full = json.dumps({"usageLimits": usage_obj(session=100), "auth": auth_obj()})
    text = {"drop_last_brace": json.dumps({"usageLimits": usage_obj(session=100)})[:-1],
            "trailing_garbage": full + ' {"x": 1}',
            "missing_after_usage": full[:full.index('"auth"') + 12]}[cut]
    with pytest.raises(json.JSONDecodeError):
        json.loads(text)
    write_cache(tmp_path, "cx", text)
    assert ap.t3_usage_snapshot("cx", tmp_path) is None
    write_cache(tmp_path, "cx", full)  # 對照：完整的照常讀到
    assert ap.t3_usage_snapshot("cx", tmp_path)["five_hour"]["used_percentage"] == 100.0


# ---------- R3（2026-12-01 GPT Sol high 第三輪複審 BLOCK：2 P1＋4 P2）----------

def _shift(row, **delta):
    return (datetime.fromisoformat(row["ts"]) + timedelta(**delta)).isoformat()


def test_r3_same_second_or_unreadable_newer_version_unlinks_reviews():
    """P1：log 只記到秒；新一版跟受測產出同一秒、或新一版時間讀不懂，版本界線判不清，審查一律不配。"""
    authors = arm_rows("high", 20, dur=100, reviewed=0) + arm_rows("xhigh", 20, dur=200, reviewed=0)
    reviews = [review_of(a) for a in authors]
    p = effort_verdict(authors + reviews)
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (20, 20) and p["recommend"]
    same = [dict(a, effort_trial=None) for a in authors]                          # 同一秒的新一版
    p = effort_verdict(authors + same + reviews)
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (0, 0) and not p["recommend"]
    bad = [dict(a, effort_trial=None, ts="bad-time") for a in authors]            # 新一版時間讀不懂
    p = effort_verdict(authors + bad + reviews)
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (0, 0) and not p["recommend"]
    later = [dict(a, effort_trial=None, ts=_shift(a, seconds=1)) for a in authors]  # 晚 1 秒：審查屬於新一版
    p = effort_verdict(authors + later + reviews)
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (0, 0)


def test_r3_review_in_same_second_as_non_first_version_is_ambiguous():
    authors = arm_rows("high", 20, dur=100, reviewed=0) + arm_rows("xhigh", 20, dur=200, reviewed=0)
    older = [dict(a, effort_trial=None, ts=_shift(a, hours=-1)) for a in authors]
    same_sec = [review_of(a, minutes=0) for a in authors]
    p = effort_verdict(older + authors + same_sec)
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (0, 0)
    p = effort_verdict(authors + same_sec)  # 第一版同一秒的審查沒有歧義
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (20, 20)


def test_r3_skipped_redispatch_is_not_a_new_version():
    """P2：中間插一筆跳過、沒有產出的重派（verdict=skipped、model_ok=None），不能切斷原產出的審查。"""
    authors = arm_rows("high", 20, dur=100, reviewed=0) + arm_rows("xhigh", 20, dur=200, reviewed=0)
    skipped = [dict(a, effort_trial=None, ts=_shift(a, minutes=10), verdict="skipped", model_ok=None,
                    infra_issue="quota") for a in authors]
    p = effort_verdict(authors + skipped + [review_of(a) for a in authors])
    assert (p["arm"]["reviewed_n"], p["baseline"]["reviewed_n"]) == (20, 20)


def test_r3_dedupe_orders_by_parsed_time_not_string():
    """P1：+08:00 與 Z 混用時要比真正的時間；09:00+08:00（=01:00Z）的失敗比 02:00Z 的成功早。"""
    out = []
    for k in range(3):
        fail = dict(shadow("codex-astra", 1, 0)[0], work_id=f"w{k}", ts="2026-11-20T09:00:00+08:00")
        ok = dict(shadow("codex-astra", 1, 1)[0], work_id=f"w{k}", ts="2026-11-20T02:00:00+00:00")
        out += [ok, fail]
    kept = dispatch.dedupe_samples(out)
    assert len(kept) == 3 and all(p["model_ok"] is False for p in kept)
    same = [dict(r, ts="2026-11-20T01:00:00+00:00") for r in out]                 # 改寫成等價的 Z，結果一樣
    assert all(p["model_ok"] is False for p in dispatch.dedupe_samples(same))
    tie = [dict(shadow("codex-astra", 1, 1)[0], work_id="t", ts="2026-11-20T01:00:00+00:00"),
           dict(shadow("codex-astra", 1, 0)[0], work_id="t", ts="2026-11-20T09:00:00+08:00")]
    assert [p["model_ok"] for p in dispatch.dedupe_samples(tie)] == [False], "同一刻先取失敗"
    assert dispatch.dedupe_samples([dict(tie[0], ts="bad"), tie[1]])[0]["model_ok"] is False, "讀不懂時間的排最後"


def test_r3_same_work_id_in_two_projects_both_count():
    """P2：work_id 只要求專案內唯一；兩個專案各 5 筆同名 ID 的 Opus 基準要算 10 筆。"""
    a = opus_baseline(5, 5)
    b = [dict(r, project="Q") for r in opus_baseline(5, 5)]
    assert len(dispatch.dedupe_samples(a + b)) == 10
    assert len(dispatch.dedupe_samples(a + [dict(r) for r in a])) == 5


def test_same_work_id_in_two_projects_has_independent_reviews():
    first = rec("high", 0, work="w1")
    other = dict(first, project="Q", ts=_shift(first, minutes=5))
    first_review = review_of(first, subject_pass=False, minutes=10)
    reviews = dispatch.linked_cross_reviews([first, other, first_review], POL)
    assert dispatch.defect_evidence([first], reviews, POL) == (1, 1)
    assert dispatch.defect_evidence([other], reviews, POL) == (0, 0)
    other_review = dict(review_of(other), project="Q")
    reviews = dispatch.linked_cross_reviews([first, other, first_review, other_review], POL)
    assert dispatch.defect_evidence([first, other], reviews, POL) == (2, 1)


def test_effort_arms_distinguish_projects_in_logs_and_pending():
    mine = {"effort_trials": [EFFORT]}
    first = rec("high", 0, work="w1")
    other = dict(rec("xhigh", 1, work="w1"), project="Q")
    result = dispatch.effort_assignments(POL, mine, [first], [other], work_id="w1", project="P")
    assert result[EFFORT]["thinking"] == "high"
    result = dispatch.effort_assignments(POL, mine, [first], [other], work_id="w1", project="Q")
    assert result[EFFORT]["thinking"] == "xhigh"
    result = dispatch.effort_assignments(POL, mine, [first, rec("xhigh", 2)], [dict(other, thinking="high")],
                                         work_id="w1", project="R")
    assert result[EFFORT]["thinking"] == "xhigh"


@pytest.mark.parametrize("work", ["x" * 800, "工" * 600, "two\nlines", "owner's-retry", "資料 夾\\"])
def test_untracked_brief_uses_track_hint_when_it_cannot_print_usable_commands(work):
    table = dispatch.resolved(POL, GPT_ONLY, "claude")
    b = dispatch.brief_pick(POL, GPT_ONLY, table, None, "synthesis")
    text = dispatch.brief_text({**b, "work_id": work, "project": "P"})
    assert len(text.encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES
    assert "--track" in text and "主路由：" in text and "備援：" in text
    assert "log：" not in text


@pytest.mark.parametrize("tracked", [False, True])
@pytest.mark.parametrize("entry", ["engine/scripts/dispatch.py", "engine/skills/omnikit-dispatch/scripts/run.py"])
def test_brief_log_template_uses_invoked_entry_from_another_project(monkeypatch, tmp_path, entry, tracked):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(ROOT / entry)])
    table = dispatch.resolved(POL, GPT_ONLY, "claude")
    b = dispatch.brief_pick(POL, GPT_ONLY, table, None, "synthesis")
    b.update(project="另一個專案", work_id="w1", brief_id="b20261201-000000-abcdef" if tracked else None)
    text = dispatch.brief_text(b, runner=dispatch._runner())
    argv = shlex.split(next(line.removeprefix("log：") for line in text.splitlines() if line.startswith("log：")))
    assert Path(argv[2]).samefile(ROOT / entry)
    assert ("--from-brief" in argv) is tracked


def test_brief_with_no_review_route_gives_usable_primary_track_hint(tmp_path):
    table = dispatch.resolved(POL, None, "claude")
    b = dispatch.brief_pick(POL, None, table, None, "synthesis", "claude-opus")
    b.update(project="另一個專案", work_id="工" * 600)
    assert b["review"]["source"] == "none"
    text = dispatch.brief_text(b)
    assert "移除 --author-class 並加上 --track" in text and "log：" not in text
    primary = dispatch.brief_pick(POL, None, table, None, "synthesis")
    _, path = dispatch.write_pending(tmp_path, dict(primary, work_id=b["work_id"], project=b["project"]), now=T0)
    pending = json.loads(path.read_text(encoding="utf-8"))
    assert pending["target"] == "primary" and pending["work_id"] == b["work_id"]


def test_r3_backup_log_line_survives_brief_byte_limit():
    """P2：必要行超過 1,500 bytes 時，從說明行裁，改用備援的 log 指令行要完整（含 --verdict）。"""
    t = dispatch.resolved(POL, GPT_ONLY, "claude")
    b = dispatch.brief_pick(POL, GPT_ONLY, t, None, "synthesis")
    b = {**b, "profile": "t", "brief_id": "b20261201-000000-abcdef", "work_id": "omnikit-long-work-package-id-2026-12-01"}
    b["backup"] = {**b["backup"], "instances": [f"codex_{'x' * 40}_{k}" for k in range(3)]}
    full = dispatch.brief_text(b, limit=100_000)
    line = next(s for s in full.splitlines() if s.startswith("改用備援時 log："))
    assert line.endswith("--verdict <pass|fail|partial|skipped>") and "--class codex-astra" in line
    for limit in (len(full.encode("utf-8")) - 200, 700):
        text = dispatch.brief_text(b, limit=limit)
        assert len(text.encode("utf-8")) <= limit and line in text.splitlines()


@pytest.mark.parametrize("tail", ['"metadata":oops', '"metadata":{"items":[1,]}', '"m":NaN', '"m":"a\\qb"',
                                  '"m":01', '"m":[1 2]'])
def test_r3_cache_rejects_invalid_json_elsewhere(tmp_path, tail):
    """P2：usageLimits 以外的欄位語法壞掉（裸字、尾逗號、NaN、壞跳脫、前導零、少逗號），整份都不採信。"""
    text = '{"usageLimits": ' + json.dumps(usage_obj(session=100)) + ", " + tail + "}"
    with pytest.raises(ValueError):
        json.loads(text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    write_cache(tmp_path, "cx", text)
    assert ap.t3_usage_snapshot("cx", tmp_path) is None


def test_r3_cache_matches_escaped_equivalent_key_last_wins(tmp_path, decoded):
    text = ('{"usageLimits": ' + json.dumps(usage_obj(session=100)) + ', "auth": ' + json.dumps(auth_obj())
            + ', "\\u0075sageLimits": ' + json.dumps(usage_obj(session=11)) + "}")
    assert json.loads(text)["usageLimits"]["windows"][0]["usedPercent"] == 11
    decoded.clear()
    write_cache(tmp_path, "cx", text)
    assert ap.t3_usage_snapshot("cx", tmp_path)["five_hour"]["used_percentage"] == 11
    assert AUTH_SENTINEL not in repr(decoded), "auth 欄位被解析成 Python 物件了"
