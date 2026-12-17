"""Gemini 派工先保留餘額，再比較重置日。所有案例只用合成資料。"""
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))
import account_pool as pool
import dispatch
import homes


@pytest.mark.parametrize("week,band,ordinary,important", [
    (100, 0, True, True), (30.1, 0, True, True), (30, 1, True, True),
    (15.1, 1, True, True), (15, 2, False, True), (6, 2, False, True),
    (5, 2, False, False), (1, 2, False, False), (0, 2, False, False),
])
def test_weekly_boundaries(week, band, ordinary, important):
    st = {"weekly_remaining_pct": week, "five_hour_remaining_pct": 80}
    assert pool.gemini_budget(st, "medium")["band"] == band
    assert (not pool.gemini_budget(st, "medium")["blocked"]) == ordinary
    assert (not pool.gemini_budget(st, "verify")["blocked"]) == important


def test_windows_reset_independently():
    st = {"weekly_remaining_pct": 2, "five_hour_remaining_pct": 3, "five_hour_reset_passed": True}
    assert "週" in pool.gemini_budget(st, "verify")["blocked"]
    st.update(weekly_reset_passed=True, five_hour_reset_passed=False)
    assert "5h" in pool.gemini_budget(st, "verify")["blocked"]
    st["five_hour_remaining_pct"] = 8
    assert "不足" in pool.gemini_budget(st, "verify")["blocked"]
    assert not pool.gemini_budget(dict(st, five_hour_reset_passed=True), "medium")["blocked"]


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for key in homes.CONFIG_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    for key, val in homes.isolated_environ(home, base={}).items():
        monkeypatch.setenv(key, val)
    monkeypatch.setattr(homes, "HOME", home)
    base = home / ".t3"
    monkeypatch.setenv("T3CODE_HOME", str(base))
    (base / "userdata").mkdir(parents=True, exist_ok=True)
    (base / "caches").mkdir(exist_ok=True)
    state = home / ".omnikit"
    instances = {}
    mine = {"instances": instances, "exclude_models": ["claude-opus-5-5"]}
    pol = dispatch.policy(ROOT / "data")
    monkeypatch.setattr(dispatch, "context", lambda **kw: (ROOT / "data", state, "sample", dispatch.SAMPLE_PROFILE))
    monkeypatch.setattr(dispatch, "effective_personal", lambda *args, **kw: mine)
    monkeypatch.setattr(dispatch, "test_tampering_alert_for", lambda *_: None)

    def add(iid, week, hours=70, five=100, classes=None, models=None):
        now = datetime.now(UTC)
        instances[iid] = {"driver": "antigravity", "owner": "self", "tos_ack": "ok",
                          "classes": classes if classes is not None else ["gemini-carbon", "gemini-pro"]}
        settings = {"providerInstances": {k: {"driver": "antigravity", "enabled": True} for k in instances}}
        (base / "userdata/settings.json").write_text(json.dumps(settings), encoding="utf-8")
        doc = {"usageLimits": {"checkedAt": now.isoformat(), "windows": [
            {"id": "gemini-weekly", "usedPercent": 100-week, "resetsAt": (now+timedelta(hours=hours)).isoformat()},
            {"id": "gemini-5h", "usedPercent": 100-five, "resetsAt": (now+timedelta(hours=1)).isoformat()},
        ]}}
        if models:
            doc["models"] = [{"id": m} for m in models]
        (base / "caches" / f"{iid}.json").write_text(json.dumps(doc), encoding="utf-8")
    return state, pol, mine, add


def test_priority_beats_expiry_and_respects_model_and_permission(isolated):
    state, pol, mine, add = isolated
    add("ag_low", 30, hours=1)
    add("ag_full", 73)
    add("ag_wrong", 99, hours=2, models=["gemini-4-hydrogen"])
    add("ag_manual", 95, hours=1, classes=[])
    add("ag_empty", 5, hours=1)
    live = dispatch.live_view(pol, mine, ROOT / "data", state, "codex")
    b = dispatch.brief_pick(pol, mine, live["table"], live["burn"], "verify", "codex-astra63")
    assert b["review"]["instances"] == ["ag_full", "ag_low"]
    assert "週73%" in dispatch.brief_text(b)
    assert "ag_empty" not in live["agy_selection"]["gemini"]["ordered"]


def test_tracked_brief_reserves_same_bucket_and_stops_before_writing(isolated, capsys):
    state, _, _, add = isolated
    add("ag_main", 8)
    cmd = ["brief", "--agent", "codex", "--task", "verify", "--author-class", "codex-astra63",
           "--project", "Example", "--track", "--json", "--work"]
    assert dispatch.main([*cmd, "first"]) == 0
    assert json.loads(capsys.readouterr().out)["review"]["instance"] == "ag_main"
    with pytest.raises(SystemExit, match="5%"):
        dispatch.main([*cmd, "second"])
    assert [p["work_id"] for p in dispatch.list_pending(state)] == ["first"]


def test_reserve_blocks_routine_not_important_and_no_cross_bucket_charge(isolated):
    state, pol, mine, add = isolated
    add("ag_main", 12)
    v = dispatch.live_view(pol, mine, ROOT / "data", state, "codex")
    assert not any("ag_main" in o["instances"] for o in v["table"]["medium"]["options"])
    assert any("ag_main" in o["instances"] for o in v["table"]["verify"]["options"])
    others = [{"model": "claude-opus-5-5", "instance": "ag_main", "level": "verify"},
              {"model": "gemini-4-neon", "instance": "ag_other", "level": "verify"}]
    item = dispatch._gemini_limits(pol, v["agy_selection"]["gemini"], others)["verify"]["ag_main"]
    assert item["pending"] == 0 and not item["blocked"]


def test_stale_cache_without_reset_is_unknown_not_blocked():
    now = datetime(2026, 12, 17, tzinfo=UTC)
    aq = {"source": "t3_cache", "fetched_at": pool.iso_utc(now - timedelta(hours=30)),
          "buckets": {"gemini": {"weekly_remaining_pct": 2.0}}}
    ev = pool._agy_bucket_dispatch_eval({"id": "ag_main", "driver": "antigravity", "auto": (True, "ok")},
                                        {"accounts": {}}, aq, "gemini", now)
    assert ev["quota_state"] == "unknown" and ev["dispatch_allowed"] is True and not ev["blocked"]
    aq_known = {"source": "t3_cache", "fetched_at": pool.iso_utc(now - timedelta(hours=30)),
                "buckets": {"gemini": {"weekly_remaining_pct": 2.0,
                                       "weekly_resets_at": pool.iso_utc(now + timedelta(days=2))}}}
    ev_known = pool._agy_bucket_dispatch_eval({"id": "ag_main", "driver": "antigravity", "auto": (True, "ok")},
                                              {"accounts": {}}, aq_known, "gemini", now)
    assert ev_known["blocked"] is True and ev_known["dispatch_allowed"] is False


def test_failover_matches_brief_reserve_whitelist_and_manual_account(isolated):
    import accounts

    state, pol, mine, add = isolated
    home = state.parent
    add("ag_12", 12, five=80, classes=["gemini-carbon"])
    add("ag_wrong", 99, five=99, classes=["gemini-carbon"], models=["gemini-4-hydrogen"])
    add("ag_manual", 12, five=80, classes=[])
    rows = accounts.registry(accounts.t3_instances(home / ".t3/userdata"), mine, accounts.load_terms(ROOT / "data"), pol=pol)
    fp = pool.failover_plan(pol, mine, rows, {"accounts": {}}, [], purpose="cross_review_claude", home=home)
    by_id = {s["instance"]: s for s in fp["steps"] if s.get("stage") == "antigravity_gemini"}
    assert by_id["ag_12"]["status"] == "available" and by_id["ag_wrong"]["status"] == "skipped"
    manual_step = next(s for s in fp["steps"] if s.get("stage") == "prompt_manual_switch")
    assert next(m for m in manual_step["manual_accounts"] if m["instance"] == "ag_manual")["blocked"] is False


def test_cached_model_ids_ignores_host_t3code_home_for_sandbox(tmp_path, monkeypatch):
    import accounts

    host_t3 = tmp_path / "host_t3"
    (host_t3 / "caches").mkdir(parents=True)
    (host_t3 / "caches/ag_main.json").write_text(json.dumps({"models": [{"id": "gemini-host-leaked"}]}), encoding="utf-8")
    sandbox = tmp_path / "sandbox"
    (sandbox / ".t3/caches").mkdir(parents=True)
    monkeypatch.setenv("T3CODE_HOME", str(host_t3))
    assert accounts.cached_model_ids("ag_main", home=sandbox) == set()


def test_stopped_expiring_gemini_does_not_trigger_burn_on_healthy_account(isolated):
    state, pol, mine, add = isolated
    add("ag_low", 21, hours=10, five=3)
    add("ag_healthy", 90, hours=144, five=90)
    mine["instances"]["cl_a"] = {"driver": "claudeAgent", "owner": "self", "tos_ack": "ok",
                                 "classes": ["claude-opus", "claude-sonnet"]}
    lv = dispatch.live_view(pol, mine, ROOT / "data", state, "claude")
    assert lv["burn"]["triggered"] is False


def test_pending_reservation_syncs_across_failover_quota_view_and_selection(isolated):
    state, pol, mine, add = isolated
    home = state.parent
    add("ag_12", 12, five=12, classes=["gemini-carbon"], models=["GEMINI-4-CARBON"])
    first = dispatch.brief_pick(pol, mine, dispatch.live_view(pol, mine, ROOT / "data", state, "claude")["table"],
                                None, "verify", "claude-opus")["review"]
    assert first["instance"] == "ag_12"
    dispatch.write_pending(state, {"review": first, "task": "verify", "level": "verify", "work_id": "sample"})
    lv = dispatch.live_view(pol, mine, ROOT / "data", state, "claude")
    assert dispatch.brief_pick(pol, mine, lv["table"], lv["burn"], "verify", "claude-opus")["review"].get("instance") is None
    assert "ag_12" not in lv["agy_selection"]["gemini"]["ordered"]
    for purpose in ("general", "cross_review_claude"):
        fp = pool.failover_plan(pol, mine, lv["rows"], {"accounts": {}}, [], purpose=purpose, home=home)
        assert next(s["status"] for s in fp["steps"] if s["stage"] == "antigravity_gemini") == "skipped"
    assert pool.quota_view_data(state, pol, mine, lv["rows"], home=home)["antigravity"][0]["dispatch_allowed"] is False


def test_burn_excludes_unregistered_3p_and_whitelist_mismatched_buckets(isolated):
    state, pol, mine, add = isolated
    home = state.parent
    now = datetime.now(UTC)
    mine["exclude_models"] = []
    mine["instances"]["cx_a"] = {"driver": "codex", "owner": "self", "tos_ack": "ok",
                                 "classes": ["codex-astra", "codex-sol"]}
    (home / ".t3/caches/cx_a.json").write_text(json.dumps({"usageLimits": {"checkedAt": now.isoformat(), "windows": [
        {"id": "secondary", "kind": "weekly", "usedPercent": 40,
         "resetsAt": (now + timedelta(hours=10)).isoformat()}]}}), encoding="utf-8")
    add("ag_healthy", 80, hours=144, five=80)
    add("ag_low", 21, hours=10, five=3)
    cache = home / ".t3/caches/ag_low.json"
    doc = json.loads(cache.read_text(encoding="utf-8"))
    doc["usageLimits"]["windows"].append({"id": "3p-weekly", "usedPercent": 20,
                                          "resetsAt": (now + timedelta(hours=10)).isoformat()})
    cache.write_text(json.dumps(doc), encoding="utf-8")
    settings = json.loads((home / ".t3/userdata/settings.json").read_text(encoding="utf-8"))
    settings["providerInstances"]["cx_a"] = {"driver": "codex", "enabled": True}
    (home / ".t3/userdata/settings.json").write_text(json.dumps(settings), encoding="utf-8")
    lv = dispatch.live_view(pol, mine, ROOT / "data", state, "claude")
    assert lv["burn"]["triggered"] is True and "antigravity" not in lv["burn"]["expiring"]
    add("ag_low", 21, hours=10, five=80, models=["gemini-4-hydrogen"])
    settings = json.loads((home / ".t3/userdata/settings.json").read_text(encoding="utf-8"))
    settings["providerInstances"]["cx_a"] = {"driver": "codex", "enabled": True}
    (home / ".t3/userdata/settings.json").write_text(json.dumps(settings), encoding="utf-8")
    lv2 = dispatch.live_view(pol, mine, ROOT / "data", state, "claude")
    assert lv2["burn"]["triggered"] is True and "antigravity" not in lv2["burn"]["expiring"]


def test_annotate_isolates_synthetic_t3_and_explicit_home_from_host(isolated):
    import accounts

    state, pol, mine, add = isolated
    home = state.parent
    now = datetime.now(UTC)
    add("ag_main", 0, five=80, classes=["gemini-carbon"])
    box = home.parent / "sandbox"
    (box / ".t3/userdata").mkdir(parents=True)
    (box / ".t3/caches").mkdir(parents=True)
    (box / ".t3/userdata/settings.json").write_text(
        json.dumps({"providerInstances": {"ag_main": {"driver": "antigravity", "enabled": True}}}), encoding="utf-8")
    (box / ".t3/caches/ag_main.json").write_text(json.dumps({
        "models": [{"id": "gemini-4-carbon"}],
        "usageLimits": {"checkedAt": now.isoformat(), "windows": [
            {"id": "gemini-weekly", "usedPercent": 20, "resetsAt": (now + timedelta(days=3)).isoformat()}]},
    }), encoding="utf-8")
    t3 = accounts.t3_instances(box / ".t3/userdata")
    assert accounts.annotate(pol, mine, ROOT / "data", box / ".omnikit", t3=t3, pool_doc={"accounts": {}})[1]("ag_main", "gemini-4-carbon")[0] is True
    assert accounts.annotate(pol, mine, ROOT / "data", box / ".omnikit", home=box, pool_doc={"accounts": {}})[1]("ag_main", "gemini-4-carbon")[0] is True
    (box / ".t3/caches/ag_main.json").write_text(json.dumps({
        "models": [{"id": "gemini-4-carbon"}],
        "usageLimits": {"checkedAt": now.isoformat(), "windows": [
            {"id": "gemini-weekly", "usedPercent": 100, "resetsAt": (now + timedelta(days=3)).isoformat()}]},
    }), encoding="utf-8")
    add("ag_main", 80, five=80, classes=["gemini-carbon"])
    assert accounts.annotate(pol, mine, ROOT / "data", box / ".omnikit", home=box, pool_doc={"accounts": {}})[1]("ag_main", "gemini-4-carbon")[0] is False


def test_burn_ranking_matches_target_model_bucket_first(isolated):
    state, pol, mine, add = isolated
    home = state.parent
    now = datetime.now(UTC)
    mine["exclude_models"] = []
    (home / "cl_a").mkdir()
    add("ag_author", 80, hours=144, five=80, classes=["gemini-pro"])
    add("ag_a", 80, hours=144, five=80, classes=["gemini-carbon", "antigravity-opus"])
    add("ag_c", 80, hours=144, five=80, classes=["gemini-carbon", "antigravity-opus"])
    add("ag_b", 80, hours=144, five=80, classes=["gemini-carbon"])

    def add_3p(iid, hours):
        cache = home / ".t3/caches" / f"{iid}.json"
        doc = json.loads(cache.read_text(encoding="utf-8"))
        doc["usageLimits"]["windows"].append(
            {"id": "3p-weekly", "usedPercent": 20, "resetsAt": (now + timedelta(hours=hours)).isoformat()})
        cache.write_text(json.dumps(doc), encoding="utf-8")

    def sync_claude():
        mine["instances"]["cl_a"] = {"driver": "claudeAgent", "owner": "self", "tos_ack": "ok",
                                     "config_dir": str(home / "cl_a"), "classes": ["claude-opus", "claude-sonnet"]}
        settings = json.loads((home / ".t3/userdata/settings.json").read_text(encoding="utf-8"))
        settings["providerInstances"]["cl_a"] = {"driver": "claudeAgent", "enabled": True}
        (home / ".t3/userdata/settings.json").write_text(json.dumps(settings), encoding="utf-8")

    def pick_extra():
        sync_claude()
        lv = dispatch.live_view(pol, mine, ROOT / "data", state, "claude")
        return dispatch.brief_pick(pol, mine, lv["table"], lv["burn"], "verify", "gemini-pro")["review"].get("burn_extra")

    add_3p("ag_a", 10)
    add_3p("ag_c", 10)
    assert not pick_extra()
    add("ag_b", 80, hours=20, five=80, classes=["gemini-carbon"])
    assert pick_extra()["instances"][0] == "ag_b"
    add("ag_a", 80, hours=30, five=80, classes=["gemini-carbon", "antigravity-opus"])
    add_3p("ag_a", 2)
    assert pick_extra()["instances"][:2] == ["ag_b", "ag_a"]


def test_burn_without_snapshot_checks_registered_model_usability(isolated):
    state, pol, mine, add = isolated
    home = state.parent
    now = datetime.now(UTC)
    mine["exclude_models"] = []
    (home / "cl_a").mkdir()
    add("ag_force", 80, hours=144, five=80, classes=["gemini-carbon"])
    mine["instances"]["cl_a"] = {"driver": "claudeAgent", "owner": "self", "tos_ack": "ok",
                                 "config_dir": str(home / "cl_a"), "classes": ["claude-opus", "claude-sonnet"]}
    mine["instances"]["cx_a"] = {"driver": "codex", "owner": "self", "tos_ack": "ok",
                                 "classes": ["codex-astra", "codex-sol"]}
    settings = json.loads((home / ".t3/userdata/settings.json").read_text(encoding="utf-8"))
    settings["providerInstances"]["cl_a"] = {"driver": "claudeAgent", "enabled": True}
    settings["providerInstances"]["cx_a"] = {"driver": "codex", "enabled": True}
    (home / ".t3/userdata/settings.json").write_text(json.dumps(settings), encoding="utf-8")
    (home / ".t3/caches/ag_force.json").write_text(json.dumps({"models": [{"id": "gemini-4-carbon"}]}), encoding="utf-8")
    valid = dispatch.live_view(pol, mine, ROOT / "data", state, "claude", forced_burn=["ag_force"])["burn"]
    assert valid["triggered"] and valid["expiring"]["antigravity"][0]["bucket"] is None
    (home / ".t3/caches/ag_force.json").write_text(json.dumps({"models": [{"id": "gemini-4-hydrogen"}]}), encoding="utf-8")
    spec = mine["instances"]["ag_force"]
    for vendor in ("cl_a", "cx_a"):
        for iid in ("cl_a", "cx_a"):
            wid = "seven_day" if iid == "cl_a" else "secondary"
            hrs = 10 if iid == vendor else 144
            (home / f".t3/caches/{iid}.json").write_text(json.dumps({"usageLimits": {
                "checkedAt": now.isoformat(),
                "windows": [{"id": wid, "kind": "weekly", "usedPercent": 40,
                             "resetsAt": (now + timedelta(hours=hrs)).isoformat()}]}}), encoding="utf-8")
        for tag in ("control", "forced", "subscription"):
            spec["access_ends"] = (now + timedelta(hours=8 if tag == "subscription" else 144)).isoformat()
            lv = dispatch.live_view(pol, mine, ROOT / "data", state, "claude",
                                    forced_burn=["ag_force"] if tag == "forced" else [])
            assert lv["burn"]["triggered"] is True and "antigravity" not in lv["burn"]["expiring"]

def test_brief_audits_entire_inventory_on_failure(isolated, capsys):
    state, _, mine, add = isolated
    add("ag_low", 2)
    add("ag_wrong", 91, models=["gemini-4-hydrogen"])
    add("ag_manual", 99, classes=[])
    add("ag_new", 100)
    mine["instances"]["ag_new"].pop("owner")
    add("ag_off", 100)
    settings = state.parent / ".t3/userdata/settings.json"
    doc = json.loads(settings.read_text(encoding="utf-8"))
    doc["providerInstances"]["ag_off"]["enabled"] = False
    del doc["providerInstances"]["ag_low"]
    settings.write_text(json.dumps(doc), encoding="utf-8")
    args = ["brief", "--agent", "codex", "--task", "verify", "--author-class", "codex",
            "--project", "Example", "--work", "example"]
    with pytest.raises(SystemExit) as exc:
        dispatch.main([*args, "--track"])
    error = str(exc.value)
    assert all(iid in error for iid in mine["instances"])
    assert "停用" in error and "移除" in error and "owner: self" in error
    assert "manual_only" in error and "模型清單" in error and "重置" in error
    assert not dispatch.list_pending(state)
    capsys.readouterr()
    assert dispatch.main([*args, "--json"]) == 0
    audit = json.loads(capsys.readouterr().out)["account_audit"]
    assert {r["instance"] for r in audit} == set(mine["instances"])


def test_specialist_preserves_capacity_but_respects_expiry_and_load(isolated):
    state, pol, mine, add = isolated
    add("ag_multi", 90, hours=60)
    add("ag_only", 85, hours=84, classes=["gemini-carbon"])

    def pick():
        live = dispatch.live_view(pol, mine, ROOT / "data", state, "codex")
        return dispatch.brief_pick(pol, mine, live["table"], live["burn"], "verify", "codex")["review"]

    assert pick()["instance"] == "ag_only"
    add("ag_multi", 90, hours=1)
    assert pick()["instance"] == "ag_multi"
    dispatch.write_pending(state, {"task": "verify", "level": "verify", "review": pick(), "work_id": "example"})
    assert pick()["instance"] == "ag_only"


def test_expired_login_cannot_win_with_full_quota(isolated):
    state, pol, mine, add = isolated
    add("ag_expired", 100, hours=1)
    add("ag_ok", 50)
    pool.record_error(state, "ag_expired", "auth_expired", driver="antigravity")
    live = dispatch.live_view(pol, mine, ROOT / "data", state, "codex")
    options = []
    b = dispatch.brief_pick(pol, mine, live["table"], live["burn"], "verify", "codex", audit_options=options)
    assert b["review"]["instances"] == ["ag_ok"]
    audit = dispatch.account_audit(live, options, b["review"])
    assert "auth_expired" in next(r["reason"] for r in audit if r["instance"] == "ag_expired")


def test_floor_preserves_account_blocks(isolated):
    state, pol, mine, add = isolated
    add("ag_low", 2)
    add("ag_exp", 90)
    pool.record_error(state, "ag_exp", "auth_expired", driver="antigravity")
    live = dispatch.live_view(pol, mine, ROOT / "data", state, "codex")
    options = []
    b = dispatch.brief_pick(pol, mine, live["table"], live["burn"], "verify", audit_options=options)
    assert b["floor_blocked"]
    rows = dispatch.account_audit(live, options, {}, b["floor_blocked"])
    reasons = {r["instance"]: r["reason"] for r in rows}
    assert "5%" in reasons["ag_low"]
    assert "auth_expired" in reasons["ag_exp"]
    assert all("候選" not in reason for reason in reasons.values())


@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_cross_family_blocked_standby(isolated, agent):
    state, _, mine, _ = isolated
    home = state.parent
    (home / ".claude").mkdir()
    cfg = home / ".claude-opus"
    cfg.mkdir()
    mine.clear()
    base = {"driver": "claudeAgent", "owner": "self", "tos_ack": "ok"}
    mine.update(opt_in_classes=["claude-fable"], instances={
        "claudeAgent": dict(base, classes=["claude-fable"]),
        "cl_opus": dict(base, classes=["claude-opus"], config_dir=str(cfg))})
    settings = {"providerInstances": {"cl_opus": {
        "driver": "claudeAgent", "enabled": True, "config": {"homePath": str(cfg)}}}}
    (home / ".t3/userdata/settings.json").write_text(json.dumps(settings), encoding="utf-8")
    pool.record_error(state, "cl_opus", "auth_expired", driver="claudeAgent")
    with pytest.raises(SystemExit) as exc:
        dispatch.main(["brief", "--agent", agent, "--task", "major-change", "--author-class", "codex",
                       "--project", "Example", "--work", "blocked-standby", "--track"])
    assert "auth_expired" in str(exc.value) and "已有 claude-fable" not in str(exc.value)


def test_audit_matches_blocked_compiled_class():
    row = {"id": "ag_main", "driver": "antigravity", "owner": "self", "auto": (True, ""),
           "classes": ["gemini-carbon"]}
    option = {"class": "auto:carbon", "model": "gemini-4-carbon", "instances": [], "skip": True,
              "blocked": [{"instance": "ag_main", "why": "auth_expired"}]}
    audit = dispatch.account_audit({"rows": [row]}, [option], {})
    assert audit[0]["reason"] == "auto:carbon auth_expired"


def test_capacity_counts_only_usable_gemini_models(isolated):
    state, pol, mine, add = isolated
    add("ag_late", 90, hours=96, classes=["gemini-carbon"])
    add("ag_early", 90, hours=60, classes=["gemini-carbon", "antigravity-opus"])
    add("ag_limited", 90, hours=70, models=["gemini-4-carbon"])
    live = dispatch.live_view(pol, mine, ROOT / "data", state, "codex")
    brief = dispatch.brief_pick(pol, mine, live["table"], live["burn"], "verify", "codex")
    assert brief["review"]["instances"] == ["ag_early", "ag_limited", "ag_late"]


def test_audit_respects_bucket_expiration_and_actual_eligibility():
    base = {"auto": (True, ""), "enabled": True, "owner": "self"}
    cl = dict(base, id="claudeAgent", driver="claudeAgent", classes=["claude-opus"], in_t3=False)
    ag = dict(base, id="ag_main", driver="antigravity", classes=["antigravity-opus"])
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    live = {"rows": [cl, ag], "claude_quotas": [
        {"instance": "claudeAgent", "weekly_remaining_pct": 0, "weekly_resets_at": past,
         "five_hour_remaining_pct": 0, "status": "stale"}],
        "agy_selection": {k: {"candidates": [{"instance": "ag_main", "bucket_status": {"weekly_remaining_pct": pct}}]}
                          for k, pct in [("3p", 0), ("gemini", 100)]}}
    options = [{"class": "claude-opus", "model": "claude-opus-5-5", "instances": ["claudeAgent"], "skip": False},
               {"class": "antigravity-opus", "model": "claude-opus-5-5", "instances": [], "skip": True,
                "standby": {"instances": ["ag_main"]}, "superseded": "claude-opus"}]
    a, b = dispatch.account_audit(live, options, {"instance": "claudeAgent", "class": "claude-opus"})
    assert "已選" in a["reason"] and a["weekly"].startswith("未知") and a["five_hour"].startswith("未知")
    assert b["bucket"] == "3p" and b["weekly"].startswith("0%") and "候選" not in b["reason"]
    assert all(r["reason"] == "停派" for r in dispatch.account_audit(live, options, {}, {"headline": "停派"}))
    assert len(dispatch.audit_message("沒有路由", [a, b] * 100).encode()) <= dispatch.BRIEF_MAX_BYTES


@pytest.mark.parametrize("task", ["docs", "readonly"])
def test_no_review_policy_does_not_blame_accounts(isolated, capsys, task):
    _, _, _, add = isolated
    add("ag_main", 85)
    args = ["brief", "--task", task, "--author-class", "codex", "--work", "example", "--project", "Example"]
    assert dispatch.main(args) == 0
    message = capsys.readouterr().out.rstrip()
    assert "無符合本次任務" not in message and len(message.encode()) <= dispatch.BRIEF_MAX_BYTES
    assert dispatch.main([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["account_audit"] == []


def test_compiled_empty_review_still_audits_inventory(isolated, capsys):
    import routing_compiler

    state, pol, mine, add = isolated
    add("ag_fast", 90, classes=["gemini-fast"])
    add("ag_manual", 90, classes=[])
    routing_compiler.bootstrap(ROOT / "data", state, pol=pol, mine=mine)
    assert dispatch.main(["brief", "--agent", "codex", "--task", "verify", "--author-class", "codex",
                          "--project", "Example", "--work", "empty-plan", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert not result["review"].get("class")
    assert not result["review"].get("policy_missing")
    assert {r["instance"] for r in result["account_audit"]} >= {"ag_fast", "ag_manual"}
