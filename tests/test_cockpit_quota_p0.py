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


def _agy_rejection_db(t3_root: Path, iid: str, *rejections: tuple[str, str], model: str | None = "gemini-4-hydrogen") -> None:
    """在 <T3 資料目錄>/userdata/statev2.sqlite 寫入 T3 的用量拒絕；每筆 rejections 是 (觀測時間, 重置時間)。"""
    db = t3_root / "userdata" / "statev2.sqlite"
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
        for observed, reset in rejections:
            conn.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES(?,?,?,?,?,?,?)",
                         ("r", None, "error", "failed", "provider-thread:provider:antigravity:example", observed,
                          json.dumps({"failure": {"class": "usage_limit", "resetAt": reset}})))
        conn.commit()
    finally:
        conn.close()


def _agy_cache(t3_root: Path, iid: str, checked: str, gemini_used, p3_used=(0, 0)) -> None:
    """在 <T3 資料目錄>/caches/<iid>.json 寫入 T3 的額度快照；某個 usedPercent 給 None 就不寫那個視窗。"""
    path = t3_root / "caches" / f"{iid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    pairs = [("gemini-5h", "session", gemini_used[0]), ("gemini-weekly", "weekly", gemini_used[1]),
             ("3p-5h", "session", p3_used[0]), ("3p-weekly", "weekly", p3_used[1])]
    windows = [{"id": wid, "kind": kind, "usedPercent": used} for wid, kind, used in pairs if used is not None]
    path.write_text(json.dumps({"usageLimits": {"checkedAt": checked, "windows": windows}}), encoding="utf-8")


REJECTED_AT, RESET_AT = "2026-12-03T04:18:00Z", "2026-12-10T03:14:00Z"
FRESH = "2026-12-04T07:26:32Z"


def test_t3_rejection_superseded_by_fresher_cache_with_quota_left(tmp_path: Path):
    """2026-12-04 回歸：12-03 的拒絕寫著 12-10 才重置，但 T3 在拒絕之後重新查過、Gemini 兩個視窗都有剩 → 不再擋。
    查詢時間早於拒絕、任一視窗見底、查詢時間在未來或沒有快取，都照舊擋。"""
    now = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)
    iid = "ag_fixture"
    state = tmp_path / ".omnikit"
    t3 = tmp_path / ".t3"
    _agy_rejection_db(t3, iid, (REJECTED_AT, RESET_AT))

    def blocked() -> bool:
        doc = account_pool.load_dispatch_state(state, home=tmp_path, now=now)
        return account_pool.is_blocked(doc, iid, driver="antigravity", model="gemini-4-neon", now=now)[0]

    assert blocked()  # 沒有快取：照舊擋
    _agy_cache(t3, iid, "2026-12-03T03:00:00Z", (0, 0))
    assert blocked()  # 快取查詢早於拒絕：不能拿來推翻
    _agy_cache(t3, iid, FRESH, (0, 100))
    assert blocked()  # 週視窗見底：照舊擋
    _agy_cache(t3, iid, "2026-12-04T09:00:00Z", (0, 0))
    assert blocked()  # 查詢時間在未來（時鐘不準）：不採信
    _agy_cache(t3, iid, FRESH, (0, 0))
    assert not blocked()  # 拒絕後重新查過且兩窗都有剩：解除
    assert not account_pool.state_path(state).exists()  # 唯讀投影，不寫回 pool-state


def test_t3_rejection_supersede_edge_cases(tmp_path: Path):
    """PR #48 第 1 輪審查補測：5 小時窗見底、缺窗、查詢時間等於拒絕時間、布林 usedPercent、
    沒標模型的拒絕（default 桶要 gemini 與 3p 都有剩）、快取前後各一筆拒絕。"""
    now = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)
    iid = "ag_fixture"
    state = tmp_path / ".omnikit"

    def blocked(t3: Path) -> bool:
        doc = account_pool.load_dispatch_state(state, home=t3.parent, now=now)
        return account_pool.is_blocked(doc, iid, driver="antigravity", model="gemini-4-neon", now=now)[0]

    t3 = tmp_path / "bucket" / ".t3"
    _agy_rejection_db(t3, iid, (REJECTED_AT, RESET_AT))
    _agy_cache(t3, iid, FRESH, (100, 0))
    assert blocked(t3)  # 5 小時窗見底
    _agy_cache(t3, iid, FRESH, (0, None))
    assert blocked(t3)  # 少了週窗
    _agy_cache(t3, iid, REJECTED_AT, (0, 0))
    assert blocked(t3)  # 查詢時間跟拒絕同一刻：不算之後重新查過
    _agy_cache(t3, iid, FRESH, (False, False))
    assert blocked(t3)  # JSON 布林不是百分比，不能當成 100% 剩餘
    _agy_cache(t3, iid, FRESH, (0, 0))
    assert not blocked(t3)

    t3 = tmp_path / "default" / ".t3"
    _agy_rejection_db(t3, iid, (REJECTED_AT, RESET_AT), model=None)
    _agy_cache(t3, iid, FRESH, (0, 0), p3_used=(0, 100))
    assert blocked(t3)  # 沒標模型的拒絕落在 default 桶：3p 見底照舊擋
    _agy_cache(t3, iid, FRESH, (0, 0), p3_used=(None, None))
    assert blocked(t3)  # 3p 兩窗都缺
    _agy_cache(t3, iid, FRESH, (0, 0))
    assert not blocked(t3)  # 兩桶四窗都有剩才解除

    t3 = tmp_path / "mixed" / ".t3"
    _agy_rejection_db(t3, iid, (REJECTED_AT, RESET_AT), ("2026-12-04T07:28:00Z", RESET_AT))
    _agy_cache(t3, iid, FRESH, (0, 0))
    assert blocked(t3)  # 快取之後又被拒一次：新的那筆照樣冷卻


def _deskcat_file(appdata: Path, iid: str, *, stale: bool = False, updated: str = FRESH) -> None:
    """在 <APPDATA 或 ~/.config>/t3-deskcat/quota_v1.json 寫一筆 DeskCat 的 Antigravity 額度（Gemini 兩窗都有剩）。"""
    path = appdata / "t3-deskcat" / "quota_v1.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    windows = [{"family": "gemini", "span": "5h", "remainingPercent": 90},
               {"family": "gemini", "span": "weekly", "remainingPercent": 80}]
    acc = {"provider": "antigravity", "accountId": f"ag:{iid}", "bindings": {"t3InstanceId": iid},
           "updatedAt": updated, "stale": stale, "windows": windows}
    path.write_text(json.dumps({"schemaVersion": 1, "accounts": [acc]}), encoding="utf-8")


def test_t3_rejection_and_cache_come_from_same_t3_root(tmp_path: Path, monkeypatch):
    """PR #48 第 1、2 輪審查阻擋項：拒絕紀錄與額度觀測必須出自同一個環境（home=None 的實際呼叫路徑）。
    T3CODE_HOME 指向另一個資料目錄時兩者都讀那裡、不採信沒記 T3 目錄的 DeskCat；家目錄在行程內換過時，
    不能讀到匯入時的舊家目錄快取，也不能穿透宿主的 APPDATA 讀 DeskCat（isolated_environ 會保留 APPDATA）。"""
    accounts = importlib.import_module("accounts")
    homes = importlib.import_module("homes")
    now = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)
    real_utc_now = account_pool.utc_now
    monkeypatch.setattr(account_pool, "utc_now", lambda v=None: real_utc_now(now if v is None else v))
    iid = "ag_fixture"
    instance = {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "fixture"}
    host_appdata = tmp_path / "host" / "AppData" / "Roaming"
    _deskcat_file(host_appdata, iid)  # 宿主 DeskCat：新鮮、滿額，隔離環境不該讀到

    def use_home(home: Path, frozen: Path | None = None, t3_override: Path | None = None,
                 appdata: Path | None = None) -> None:
        home.mkdir(parents=True, exist_ok=True)
        for var in ("USERPROFILE", "HOME"):
            monkeypatch.setenv(var, str(home))
        monkeypatch.setenv("APPDATA", str(appdata or host_appdata))
        monkeypatch.setattr(homes, "HOME", frozen or home)
        if t3_override:
            monkeypatch.setenv("T3CODE_HOME", str(t3_override))
        else:
            monkeypatch.delenv("T3CODE_HOME", raising=False)

    def verdict(case: str) -> tuple[bool, bool]:
        state = tmp_path / case / ".omnikit"
        doc = account_pool.load_dispatch_state(state, now=now)
        blk = account_pool.is_blocked(doc, iid, driver="antigravity", model="gemini-4-neon", now=now)[0]
        _, judge, _ = accounts.annotate({}, {"instances": {iid: instance}}, ROOT / "data", state, pool_doc=doc,
                                        t3={iid: {"driver": "antigravity", "enabled": True}}, rates={})
        return blk, judge(iid, "gemini-4-neon")[0]

    # A：T3CODE_HOME 那邊已見底，預設 ~/.t3 有別處的滿額快取 → 擋，派工判斷也不放行
    alt = tmp_path / "a" / "alt_t3"
    use_home(tmp_path / "a" / "home", t3_override=alt)
    _agy_rejection_db(alt, iid, (REJECTED_AT, RESET_AT))
    _agy_cache(alt, iid, FRESH, (100, 100))
    _agy_cache(tmp_path / "a" / "home" / ".t3", iid, FRESH, (0, 0))
    assert verdict("a") == (True, False)

    # B：T3CODE_HOME 那邊的快取已刷新且兩窗都有剩，預設 ~/.t3 沒有快取 → 解除
    alt = tmp_path / "b" / "alt_t3"
    use_home(tmp_path / "b" / "home", t3_override=alt)
    _agy_rejection_db(alt, iid, (REJECTED_AT, RESET_AT))
    _agy_cache(alt, iid, FRESH, (0, 0))
    assert verdict("b")[0] is False

    # C：沒設 T3CODE_HOME，行程內把家目錄換成隔離目錄；匯入時的家目錄有滿額快取 → 不能拿來解除隔離目錄的拒絕
    host, iso_home = tmp_path / "c" / "host", tmp_path / "c" / "iso"
    host.mkdir(parents=True)
    _agy_cache(host / ".t3", iid, FRESH, (0, 0))
    use_home(iso_home, frozen=host)
    _agy_rejection_db(iso_home / ".t3", iid, (REJECTED_AT, RESET_AT))
    assert verdict("c")[0] is True
    assert verdict("c")[1] is False  # APPDATA 還指著宿主：宿主 DeskCat 的滿額也不能拿來解除，派工判斷也不放行
    doc = account_pool.load_dispatch_state(tmp_path / "c" / ".omnikit", home=iso_home, now=now)
    assert account_pool.is_blocked(doc, iid, driver="antigravity", model="gemini-4-neon", now=now)[0]  # 顯式傳 home 也一樣

    # D：T3CODE_HOME 那邊見底，自己家目錄 APPDATA 底下的 DeskCat 滿額 → DeskCat 沒記 T3 目錄，不拿來推翻
    home_d = tmp_path / "d" / "home"
    alt = tmp_path / "d" / "alt_t3"
    use_home(home_d, t3_override=alt, appdata=home_d / "AppData" / "Roaming")
    _deskcat_file(home_d / "AppData" / "Roaming", iid)
    _agy_rejection_db(alt, iid, (REJECTED_AT, RESET_AT))
    _agy_cache(alt, iid, FRESH, (100, 100))
    assert verdict("d")[0] is True

    # E（對照）：一般環境，APPDATA 在自己家目錄底下、DeskCat 新鮮且兩窗有剩 → DeskCat 照常採信、解除
    home_e = tmp_path / "e" / "home"
    use_home(home_e, appdata=home_e / "AppData" / "Roaming")
    _deskcat_file(home_e / "AppData" / "Roaming", iid)
    _agy_rejection_db(home_e / ".t3", iid, (REJECTED_AT, RESET_AT))
    assert verdict("e")[0] is False


def _agy_usage_output(gemini_5h: float, gemini_weekly: float) -> str:
    buckets = [{"id": "gemini-5h", "window": "5h", "remaining_fraction": gemini_5h},
               {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": gemini_weekly}]
    return json.dumps({"conversation_id": "c", "status": "SUCCESS", "response": "ok",
                       "command": {"name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": buckets}]}}})


def test_t3_rejection_superseded_by_any_newer_quota_source(tmp_path: Path):
    """Lens 3 P-01：較新的觀測不只來自 T3 快取，也可能是 pool-state 的 agy /usage 或 DeskCat；
    推翻與派工判斷看同一份 effective_agy_quota。刷新失敗（stale）或 DeskCat 標 stale 的觀測不能拿來解除。"""
    now = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)
    iid = "ag_fixture"

    def blocked(home: Path) -> bool:
        doc = account_pool.load_dispatch_state(home / ".omnikit", home=home, now=now)
        return account_pool.is_blocked(doc, iid, driver="antigravity", model="gemini-4-neon", now=now)[0]

    # agy /usage 在拒絕之後查過、兩窗都有剩 → 解除；之後刷新失敗變 stale → 照舊擋
    home = tmp_path / "usage"
    _agy_rejection_db(home / ".t3", iid, (REJECTED_AT, RESET_AT))
    assert blocked(home)
    account_pool.refresh_agy_usage(home / ".omnikit", iid, now=datetime(2026, 12, 4, 6, 0, tzinfo=UTC),
                                   runner=lambda: _agy_usage_output(0.95, 0.9))
    assert not blocked(home)
    account_pool.refresh_agy_usage(home / ".omnikit", iid, now=datetime(2026, 12, 4, 7, 0, tzinfo=UTC),
                                   runner=lambda: json.dumps({"status": "FAILED", "response": "boom"}))
    assert blocked(home)

    # DeskCat 有這個實例就以它為準：新鮮且兩窗有剩 → 解除；標 stale → 照舊擋（T3 快取再滿也一樣）
    home = tmp_path / "deskcat"
    _agy_rejection_db(home / ".t3", iid, (REJECTED_AT, RESET_AT))
    _agy_cache(home / ".t3", iid, FRESH, (0, 0))
    _deskcat_file(home / ".config", iid, stale=False)
    assert not blocked(home)
    _deskcat_file(home / ".config", iid, stale=True)
    assert blocked(home)

    # 觀測數字不是有限的正數（JSON 布林、NaN）不能當成有剩
    home = tmp_path / "nonfinite"
    _agy_rejection_db(home / ".t3", iid, (REJECTED_AT, RESET_AT))
    for frac in (True, float("nan")):
        account_pool.refresh_agy_usage(home / ".omnikit", iid, now=datetime(2026, 12, 4, 6, 0, tzinfo=UTC),
                                       runner=lambda frac=frac: _agy_usage_output(frac, frac))
        assert blocked(home)


def test_p11_empty_deskcat_entry_falls_back_to_local_quota_and_t3_cache(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    iid = "antigravity_p11"
    home = tmp_path / "home"
    dc_path = account_pool.deskcat_config_dir(home) / "quota_v1.json"
    dc_path.parent.mkdir(parents=True, exist_ok=True)
    empty_entry = {
        "accountId": f"ag:{iid}", "provider": "antigravity", "bindings": {"t3InstanceId": iid},
        "updatedAt": None, "stale": True, "agyConnected": True, "windows": [],
    }
    dc_path.write_text(json.dumps({"schemaVersion": 1, "accounts": [empty_entry]}), encoding="utf-8")

    # 1) 本機與 T3 都無數字時，保留 DeskCat 空條目（含 connected 與錯誤訊息）
    q_none = account_pool.effective_agy_quota({}, iid, home=home)
    assert q_none["source"] is None and q_none["buckets"] == {} and q_none["connected"] is True

    # 2) T3 快取有新鮮額度時，DeskCat 空條目退回 T3 快取，並保留 DeskCat 的 connected 連結狀態
    _agy_cache(home / ".t3", iid, "2026-12-04T06:00:00Z", (12.0, 8.0))
    q_t3 = account_pool.effective_agy_quota({}, iid, home=home)
    assert q_t3["source"] == "t3_cache"
    assert q_t3["buckets"]["gemini"]["five_hour_remaining_pct"] == 88.0
    assert q_t3["connected"] is True

    # 3) 本機 agy_usage 比 T3 快取更新時，取較新的 agy_usage，同樣保留 connected=True
    own_newer = {
        "quota": {
            "source": "agy_usage",
            "fetched_at": "2026-12-04T07:00:00+00:00",
            "stale": False,
            "buckets": {"gemini": {"five_hour_remaining_pct": 75.0, "weekly_remaining_pct": 80.0}},
        }
    }
    q_own = account_pool.effective_agy_quota(own_newer, iid, home=home)
    assert q_own["source"] == "agy_usage"
    assert q_own["buckets"]["gemini"]["five_hour_remaining_pct"] == 75.0
    assert q_own["connected"] is True

    # 3b) 本機僅有刷新錯誤（無 buckets）時，保留本機錯誤同時保留 DeskCat connected=True
    own_err = {"quota": {"source": "agy_usage", "fetched_at": None, "stale": True, "error": "refresh failed", "buckets": {}}}
    q_err = account_pool.effective_agy_quota(own_err, iid, home=home, shared={iid: empty_entry})
    assert q_err["source"] == "t3_cache" and q_err["connected"] is True
    home_err_only = tmp_path / "home_err_only"
    q_err_only = account_pool.effective_agy_quota(own_err, iid, home=home_err_only, shared={iid: empty_entry})
    assert q_err_only["error"] == "refresh failed" and q_err_only["connected"] is True

    # 3c) 超過時效門檻（> AGY_STALE_HOURS）的回退 T3 快取不得解除尚未到期的用量冷卻
    home_stale = tmp_path / "home_stale"
    dc_stale = account_pool.deskcat_config_dir(home_stale) / "quota_v1.json"
    dc_stale.parent.mkdir(parents=True, exist_ok=True)
    dc_stale.write_text(json.dumps({"schemaVersion": 1, "accounts": [empty_entry]}), encoding="utf-8")
    _agy_rejection_db(home_stale / ".t3", iid, ("2026-12-03T04:18:00Z", "2026-12-10T03:14:00Z"))
    _agy_cache(home_stale / ".t3", iid, "2026-12-03T05:00:00Z", (15.0, 20.0))
    now_dt = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)
    doc_stale = account_pool.load_dispatch_state(home_stale / ".omnikit", home=home_stale, now=now_dt)
    assert account_pool.is_blocked(doc_stale, iid, driver="antigravity", model="gemini-4-neon", now=now_dt)[0] is True

    # 4) DeskCat 一旦有實際數字，照舊優先採用 DeskCat
    filled_entry = {
        **empty_entry,
        "updatedAt": 1796367600,
        "stale": False,
        "windows": [{"span": "5h", "family": "gemini", "remainingPercent": 41, "resetsAt": 1796371200}],
    }
    dc_path.write_text(json.dumps({"schemaVersion": 1, "accounts": [filled_entry]}), encoding="utf-8")
    q_dc = account_pool.effective_agy_quota(own_newer, iid, home=home)
    assert q_dc["source"] == "deskcat"
    assert q_dc["buckets"]["gemini"]["five_hour_remaining_pct"] == 41
