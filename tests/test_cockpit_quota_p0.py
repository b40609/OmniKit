"""2026-12-02 指揮台驗收 P0（額度）回歸：
1. 舊觀測但 0% 且重置未到：即使開啟自動派工仍擋。
2. 回放拒絕時序：18:52 觀測週剩 54%，22:35 T3 回報沒標桶的 Individual quota reached → 顯示拒絕時間與舊觀測、兩桶都擋、範圍待確認。
3. 跨過重置時間：顯示待更新，不再當見底，也不顯示舊數字當餘額。
4. b2.accounts_summary 每筆 agy 帶 buckets（gemini、3p）、observed_at、rejection。
"""
from __future__ import annotations

import importlib
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "engine" / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

# 用 importlib 載入：專案根目錄與 tests/ 下跑 ruff 時對 first-party 的判定不同，避免 import 排序規則兩邊打架
account_pool = importlib.import_module("account_pool")
collector = importlib.import_module("engine.cockpit.collector")


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _row(iid: str, auto: bool = True) -> dict:
    return {"id": iid, "driver": "antigravity", "auto": (auto, "")}


def _quota(observed: datetime, buckets: dict) -> dict:
    return {"source": "deskcat", "fetched_at": iso(observed), "stale": False, "buckets": buckets}


# 驗收當下（2026-12-02 22:52 台北）與 3p 額度觀測樣本
NOW = datetime(2026, 12, 2, 14, 52, 19, tzinfo=UTC)
OBSERVED_AT = datetime(2026, 12, 2, 10, 58, 16, tzinfo=UTC)
EXHAUSTED_3P = {"five_hour_remaining_pct": 0, "weekly_remaining_pct": 0, "weekly_resets_at": "2026-12-04T01:17:12+00:00"}


def test_stale_zero_with_future_reset_blocks_auto_dispatch():
    q = _quota(OBSERVED_AT, {"3p": dict(EXHAUSTED_3P), "gemini": {"weekly_remaining_pct": 17, "weekly_resets_at": "2026-12-08T06:37:23+00:00"}})
    ev = account_pool._agy_bucket_dispatch_eval(_row("ag_example", auto=True), {"accounts": {}}, q, "3p", NOW)
    assert ev["bucket_status"]["stale"] is True
    assert ev["quota_state"] == "known_exhausted"
    assert ev["dispatch_allowed"] is False
    # 同帳號 gemini 桶舊觀測 17%：不見底但過期 → unknown，額度面不判見底
    ev_g = account_pool._agy_bucket_dispatch_eval(_row("ag_example", auto=True), {"accounts": {}}, q, "gemini", NOW)
    assert ev_g["quota_state"] == "unknown" and ev_g["bucket_status"]["exhausted"] is False


def test_stale_zero_without_reset_time_stays_unknown():
    q = _quota(OBSERVED_AT, {"3p": {"five_hour_remaining_pct": 0}})
    st = account_pool._agy_bucket_status(q, "3p", NOW)
    assert st["quota_state"] == "unknown" and st["exhausted"] is False


def test_after_reset_passes_shows_pending_refresh_not_exhausted():
    later = datetime(2026, 12, 4, 2, 0, 0, tzinfo=UTC)
    q = _quota(OBSERVED_AT, {"3p": {"weekly_remaining_pct": 0, "weekly_resets_at": "2026-12-04T01:17:12+00:00"}})
    st = account_pool._agy_bucket_status(q, "3p", later)
    assert st["exhausted"] is False
    assert st["quota_state"] == "unknown"
    assert st["pending_refresh"] is True and "待更新" in st["text"]
    assert st["observed_at"] == iso(OBSERVED_AT)


def test_timeline_replay_unscoped_rejection(tmp_path: Path):
    """18:52 觀測週剩 54%；22:35 T3 回報 Individual quota reached（沒標桶、沒寫重置）。"""
    state = tmp_path / "state"
    obs = datetime(2026, 12, 2, 10, 52, 0, tzinfo=UTC)
    rej = datetime(2026, 12, 2, 14, 35, 0, tzinfo=UTC)
    check = datetime(2026, 12, 2, 14, 35, 20, tzinfo=UTC)
    c = account_pool.classify_error("Individual quota reached. Please upgrade your subscription to increase your limits.", now=rej)
    assert c["kind"] == "quota_exhausted" and c["resets_at"] is None
    doc, _msg = account_pool.record_error(state, "ag_rejected", c["kind"], driver="antigravity",
                                         resets_at=c["resets_at"], reason=c["summary"], now=rej)
    cd = doc["accounts"]["ag_rejected"]["cooldowns"]
    assert "default" in cd and "gemini" not in cd and cd["default"]["scope"] == "unconfirmed"

    q = _quota(obs, {"gemini": {"weekly_remaining_pct": 54, "weekly_resets_at": "2026-12-08T06:37:15+00:00"},
                     "3p": {"weekly_remaining_pct": 100}})
    for bk in ("gemini", "3p"):
        ev = account_pool._agy_bucket_dispatch_eval(_row("ag_rejected"), doc, q, bk, check)
        assert ev["blocked"] and ev["dispatch_allowed"] is False and ev["quota_state"] == "known_exhausted"
        assert ev["bucket_status"]["stale"] is True  # 舊觀測仍標出來，不當現況

    r = account_pool.agy_last_rejection(doc, "ag_rejected", check)
    assert r["at"] == iso(rej) and r["bucket"] is None and r["scope"] == "unconfirmed" and r["active"] is True
    assert r["resets_at_source"] == "backoff"

    # 退避過了、仍沒有新觀測：不再被冷卻擋，但額度面是 unknown（待新觀測），拒絕事件仍留著供畫面顯示
    after = parse(r["resets_at"]) + timedelta(seconds=1)
    ev = account_pool._agy_bucket_dispatch_eval(_row("ag_rejected"), doc, q, "gemini", after)
    assert ev["blocked"] is False and ev["quota_state"] == "unknown"
    r2 = account_pool.agy_last_rejection(doc, "ag_rejected", after)
    assert r2["active"] is False and r2["at"] == iso(rej)


def test_scoped_rejection_with_reset_hint_keeps_bucket(tmp_path: Path):
    state = tmp_path / "state"
    rej = datetime(2026, 12, 2, 14, 35, 0, tzinfo=UTC)
    c = account_pool.classify_error("Individual quota reached. Resets in 33m32s.", now=rej)
    doc, _ = account_pool.record_error(state, "ag_rejected", c["kind"], driver="antigravity",
                                       model="claude-opus-5-5", resets_at=c["resets_at"], reason=c["summary"], now=rej)
    r = account_pool.agy_last_rejection(doc, "ag_rejected", rej)
    assert r["bucket"] == "3p" and r["scope"] == "bucket" and r["resets_at_source"] == "message"
    assert r["resets_at"] == iso(rej + timedelta(minutes=33, seconds=32))


def parse(s: str) -> datetime:
    return datetime.fromisoformat(s)


def test_b2_accounts_summary_agy_contract():
    view = {
        "available": True,
        "antigravity": [{
            "instance": "ag_rejected",
            "quota_state": "known_exhausted",
            "quota_fetched_at": "2026-12-02T10:52:00+00:00",
            "observed_at": "2026-12-02T10:52:00+00:00",
            "rejection": {"at": "2026-12-02T14:35:00+00:00", "resets_at": "2026-12-02T14:35:30+00:00",
                          "resets_at_source": "backoff", "bucket": None, "scope": "unconfirmed", "active": True,
                          "reason": "Individual quota reached"},
            "buckets": {
                "gemini": {"weekly_remaining_pct": 54, "weekly_resets_at": "2026-12-08T06:37:15+00:00",
                           "stale": True, "quota_state": "known_exhausted"},
                "argon": {"weekly_remaining_pct": 1, "stale": False, "quota_state": "known_available"},
            },
        }],
    }
    out = collector._collect_accounts_summary_b2(Path("."), accounts_collector=lambda *_a, **_k: view)
    acc = out["accounts"][0]
    assert set(acc) >= {"instance", "provider", "used_pct", "resets_at", "observed_at", "buckets", "rejection"}
    assert set(acc["buckets"]) == {"gemini", "3p"}
    for b in acc["buckets"].values():
        assert set(b) == {"five_hour_remaining_pct", "weekly_remaining_pct", "five_hour_resets_at",
                          "weekly_resets_at", "quota_state", "stale"}
    assert acc["buckets"]["gemini"]["weekly_remaining_pct"] == 54.0 and acc["buckets"]["gemini"]["stale"] is True
    assert acc["buckets"]["3p"]["quota_state"] == "unknown" and acc["buckets"]["3p"]["stale"] is True
    assert acc["observed_at"] == "2026-12-02T10:52:00+00:00"
    assert acc["rejection"] == {"at": "2026-12-02T14:35:00+00:00", "resets_at": "2026-12-02T14:35:30+00:00",
                                "resets_at_source": "backoff", "bucket": None, "scope": "unconfirmed", "active": True}
    # 模型桶的拒絕不能換算成整個帳號的使用率。
    assert acc["used_pct"] is None and acc["resets_at"] is None


def test_b2_stale_only_does_not_fold_into_used_pct():
    view = {"available": True, "antigravity": [{
        "instance": "ag_stale", "quota_state": "unknown", "quota_fetched_at": "2026-12-02T10:52:00+00:00",
        "buckets": {"gemini": {"weekly_remaining_pct": 52, "stale": True, "quota_state": "unknown"}},
    }]}
    acc = collector._collect_accounts_summary_b2(Path("."), accounts_collector=lambda *_a, **_k: view)["accounts"][0]
    assert acc["used_pct"] is None and acc["rejection"] is None
    assert acc["observed_at"] == "2026-12-02T10:52:00+00:00"


def test_dispatch_projection_uses_t3_attempt_identity_and_structured_reset(tmp_path):
    state = tmp_path / ".omnikit"
    db = tmp_path / ".t3/userdata/statev2.sqlite"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    try:
        conn.executescript("""
            CREATE TABLE orchestration_v2_projection_runs(run_id,provider_instance_id,payload_json);
            CREATE TABLE orchestration_v2_projection_provider_turns(provider_turn_id,run_attempt_id);
            CREATE TABLE orchestration_v2_projection_run_attempts(attempt_id,provider_instance_id);
            CREATE TABLE orchestration_v2_projection_turn_items(
                run_id,provider_turn_id,type,status,provider_thread_id,updated_at,payload_json);
            INSERT INTO orchestration_v2_projection_runs VALUES
                ('r','primary','{"modelSelection":{"instanceId":"primary","model":"gemini-4-carbon"}}');
            INSERT INTO orchestration_v2_projection_provider_turns VALUES ('t','a');
            INSERT INTO orchestration_v2_projection_run_attempts VALUES ('a','alternate');
            INSERT INTO orchestration_v2_projection_runs VALUES ('incomplete','ag_other','{');
            INSERT INTO orchestration_v2_projection_turn_items VALUES
                ('incomplete',NULL,'error','failed','provider-thread:provider:antigravity:example',
                 '2026-12-02T14:34:48Z','{"failure":{"class":"usage_limit","resetAt":"2026-12-02T17:01:44Z"}}');
        """)
        for turn, kind in [(None, "error"), ("t", "error"), (None, "user_message")]:
            conn.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES(?,?,?,?,?,?,?)",
                         ("r", turn, kind, "failed", "provider-thread:provider:antigravity:example",
                          "2026-12-02T14:34:48Z", '{"failure":{"class":"usage_limit","resetAt":"2026-12-02T17:01:44Z"}}'))
        conn.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES(?,?,?,?,?,?,?)",
                     ("r", None, "error", "failed", "provider-thread:provider:antigravity:example",
                      "2026-12-02T13:00:00Z", '{"failure":{"class":"usage_limit","resetAt":"2026-12-03T18:00:00Z"}}'))
        conn.commit()
    finally:
        conn.close()
    observed = account_pool.load_dispatch_state(state, home=tmp_path, now=NOW)
    assert "t3_rejections_error" not in observed
    assert account_pool.agy_last_rejection(observed, "ag_other", NOW)["scope"] == "unconfirmed"
    for iid, expected_bucket in [("primary", "gemini"), ("alternate", None)]:
        hint = account_pool.agy_last_rejection(observed, iid, NOW)
        assert parse(hint["resets_at"]) == parse("2026-12-02T17:01:44+00:00")
        assert (hint["bucket"], hint["source"], hint["active"]) == (expected_bucket, "t3_failure", True)
        assert account_pool.is_blocked(observed, iid, driver="antigravity", bucket="gemini", now=NOW)[0]
        assert account_pool.is_blocked(observed, iid, driver="antigravity", bucket="3p", now=NOW)[0] == (iid == "alternate")
        assert not account_pool.is_blocked(observed, iid, driver="antigravity", now=parse(hint["resets_at"]))[0]
    assert not account_pool.state_path(state).exists()


def test_dispatch_judge_checks_requested_bucket(tmp_path, monkeypatch):
    accounts = importlib.import_module("accounts")
    iid = "fixture_agy"
    now = account_pool.utc_now(None)
    quota = _quota(now - timedelta(hours=3), {"3p": {"weekly_remaining_pct": 0,
                                                      "weekly_resets_at": iso(now + timedelta(days=1))}})
    monkeypatch.setattr(account_pool, "deskcat_agy_snapshot", dict)
    monkeypatch.setattr(account_pool, "t3_agy_quota", lambda *args: None)
    instance = {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "fixture"}
    kwargs = {"t3": {iid: {"driver": "antigravity", "enabled": True}}, "rates": {}}
    for doc, fragment in [({"accounts": {iid: {"quota": quota}}}, "已用盡"),
                          ({"accounts": {}, "t3_rejections_error": "SQLITE_BUSY"}, "拒絕紀錄讀取失敗")]:
        _, judge, _ = accounts.annotate({}, {"instances": {iid: instance}}, ROOT / "data", tmp_path, pool_doc=doc, **kwargs)
        allowed, why = judge(iid, "claude-opus-5-5")
        assert not allowed and fragment in why


def _agy_rejection_db(home: Path, iid: str, observed: str, reset: str, model: str = "gemini-4-hydrogen") -> None:
    db = home / ".t3/userdata/statev2.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.executescript("""
            CREATE TABLE orchestration_v2_projection_runs(run_id,provider_instance_id,payload_json);
            CREATE TABLE orchestration_v2_projection_provider_turns(provider_turn_id,run_attempt_id);
            CREATE TABLE orchestration_v2_projection_run_attempts(attempt_id,provider_instance_id);
            CREATE TABLE orchestration_v2_projection_turn_items(
                run_id,provider_turn_id,type,status,provider_thread_id,updated_at,payload_json);
        """)
        selection = json.dumps({"modelSelection": {"instanceId": iid, "model": model}})
        conn.execute("INSERT INTO orchestration_v2_projection_runs VALUES(?,?,?)", ("r", iid, selection))
        conn.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES(?,?,?,?,?,?,?)",
                     ("r", None, "error", "failed", "provider-thread:provider:antigravity:example", observed,
                      json.dumps({"failure": {"class": "usage_limit", "resetAt": reset}})))
        conn.commit()
    finally:
        conn.close()


def _agy_cache(home: Path, iid: str, checked: str, gemini_used: tuple[float, float]) -> None:
    path = home / ".t3/caches" / f"{iid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    windows = [{"id": "gemini-5h", "kind": "session", "usedPercent": gemini_used[0]},
               {"id": "gemini-weekly", "kind": "weekly", "usedPercent": gemini_used[1]},
               {"id": "3p-5h", "kind": "session", "usedPercent": 0},
               {"id": "3p-weekly", "kind": "weekly", "usedPercent": 0}]
    path.write_text(json.dumps({"usageLimits": {"checkedAt": checked, "windows": windows}}), encoding="utf-8")


def test_t3_rejection_superseded_by_fresher_cache_with_quota_left(tmp_path: Path):
    """2026-12-04 回歸：12-03 的拒絕寫著 12-10 才重置，但 T3 在拒絕之後重新查過、Gemini 兩個視窗都有剩 → 不再擋。
    查詢時間早於拒絕、任一視窗見底、查詢時間在未來或沒有快取，都照舊擋。"""
    now = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)
    iid = "ag_fixture"
    state = tmp_path / ".omnikit"
    _agy_rejection_db(tmp_path, iid, "2026-12-03T04:18:00Z", "2026-12-10T03:14:00Z")

    def blocked() -> bool:
        doc = account_pool.load_dispatch_state(state, home=tmp_path, now=now)
        return account_pool.is_blocked(doc, iid, driver="antigravity", model="gemini-4-neon", now=now)[0]

    assert blocked()  # 沒有快取：照舊擋
    _agy_cache(tmp_path, iid, "2026-12-03T03:00:00Z", (0, 0))
    assert blocked()  # 快取查詢早於拒絕：不能拿來推翻
    _agy_cache(tmp_path, iid, "2026-12-04T07:26:32Z", (0, 100))
    assert blocked()  # 週視窗見底：照舊擋
    _agy_cache(tmp_path, iid, "2026-12-04T09:00:00Z", (0, 0))
    assert blocked()  # 查詢時間在未來（時鐘不準）：不採信
    _agy_cache(tmp_path, iid, "2026-12-04T07:26:32Z", (0, 0))
    assert not blocked()  # 拒絕後重新查過且兩窗都有剩：解除
    assert not account_pool.state_path(state).exists()  # 唯讀投影，不寫回 pool-state
