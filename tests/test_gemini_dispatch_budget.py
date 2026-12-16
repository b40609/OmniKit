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
