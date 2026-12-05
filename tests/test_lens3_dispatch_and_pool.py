from __future__ import annotations

import argparse
import io
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import account_pool
import dispatch
import profiles


def test_d03_d04_effort_timezone_sort_and_unscoped_dedupe() -> None:
    pol = dispatch.policy(profiles.DATA)
    mine = {"effort_trials": ["effort-opus-high-vs-xhigh"]}

    # D-03：跨時區字串（08:00+08:00 = 00:00Z 早於 01:00+00:00）必須依真實 UTC 時間排序決定交替臂
    rows_tz = [
        {"ts": "2026-12-04T08:00:00+08:00", "project": "P", "work_id": "w1",
         "effort_trial": "effort-opus-high-vs-xhigh", "thinking": "high"},
        {"ts": "2026-12-04T01:00:00+00:00", "project": "P", "work_id": "w2",
         "effort_trial": "effort-opus-high-vs-xhigh", "thinking": "xhigh"},
    ]
    assign = dispatch.effort_assignments(pol, mine, rows_tz, (), work_id="w3", project="P")
    assert assign["effort-opus-high-vs-xhigh"]["thinking"] == "high"

    # brief_block_assignments 同樣依真實 UTC 時間排序
    mine_bt = {"brief_trials": ["ambitious-brief"]}
    rows_bt = [
        {"ts": "2026-12-04T08:00:00+08:00", "project": "P", "work_id": "w1",
         "trial": "ambitious-brief", "control": False},
        {"ts": "2026-12-04T01:00:00+00:00", "project": "P", "work_id": "w2",
         "trial": "ambitious-brief", "control": True},
    ]
    bt_assign = dispatch.brief_block_assignments(pol, mine_bt, rows_bt, (), work_id="w3", project="P")
    assert bt_assign["ambitious-brief"]["control"] is False

    # D-04：無 work_id 的完全相同紀錄重放 20 次不得湊滿降檔閘門檻
    single_high = {
        "ts": "2026-12-04T01:00:00Z", "schema_version": 2, "origin": "field", "verdict": "pass",
        "class": "claude-opus", "level": "high", "role": "author", "thinking": "high",
        "first_pass": True, "model_ok": True, "duration_sec": 100.0,
        "effort_trial": "effort-opus-high-vs-xhigh", "review_findings": 0,
    }
    single_xhigh = {**single_high, "thinking": "xhigh", "duration_sec": 200.0}
    res = dispatch.stats(pol, [dict(single_high) for _ in range(20)] + [dict(single_xhigh) for _ in range(20)])
    et = res["trials"]["effort-opus-high-vs-xhigh"][0]
    assert et["arm"]["n"] == 1 and et["baseline"]["n"] == 1 and et["recommend"] is False
    assert et["arm"]["duplicates_dropped"] == 19 and et["baseline"]["duplicates_dropped"] == 19


def test_d06_d07_apply_pending_clamp_naive_now_and_brief_trial() -> None:
    pol = dispatch.policy(profiles.DATA)

    # D-06(B)：同 driver 換低上限類別（gemini-pro xhigh -> gemini-carbon max high）自動鉗制 thinking
    pend_same_drv = {
        "ts": "2026-12-04T00:00:00+00:00", "task": "ui-small", "level": "medium",
        "class": "gemini-pro", "model": "gemini-4-neon", "thinking": "xhigh",
        "channel": "delegate_task", "instance": "ag_main",
    }
    ns = argparse.Namespace(
        task=None, cls="gemini-carbon", thinking=None, channel=None, instance=None,
        verdict="pass", duration_sec=10.0,
    )
    dispatch.apply_pending(ns, pend_same_drv, pol=pol)
    assert ns.thinking == "high"
    rec = dispatch.make_record(pol, ns, "v1", "sample", "Demo")
    assert rec["class"] == "gemini-carbon" and rec["thinking"] == "high"

    # D-06(C)：傳入 naive now 不拋 TypeError
    ns_naive = argparse.Namespace(task=None, cls=None, thinking=None, channel=None, instance=None, duration_sec=None)
    dispatch.apply_pending(ns_naive, pend_same_drv, pol=pol, now=datetime(2026, 12, 4, 0, 1, 30))
    assert ns_naive.duration_sec == 90.0

    # D-07：改用備援類別時保留 brief_block 試行的 trial 與 control
    pend_bt = {
        "ts": "2026-12-04T00:00:00+00:00", "task": "architecture", "level": "architecture",
        "class": "claude-fable", "model": "claude-fable-5-2", "thinking": "high",
        "channel": "native", "instance": "native", "work_id": "arch-1",
        "trial": "ambitious-brief", "brief_trial": "ambitious-brief",
        "control": True, "brief_control": True,
        "backup": {"class": "gemini-carbon", "model": "gemini-4-carbon", "thinking": "high",
                   "channel": "delegate_task", "instance": "ag_main"},
    }
    ns_bt = argparse.Namespace(
        task=None, cls="gemini-carbon", thinking=None, channel=None, instance=None,
        trial=None, control=False, duration_sec=10.0,
    )
    dispatch.apply_pending(ns_bt, pend_bt, pol=pol)
    assert ns_bt.trial == "ambitious-brief" and ns_bt.control is True


def test_d08_d11_brief_text_keeps_brief_id_and_statusline_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pol = dispatch.policy(profiles.DATA)
    sample = dispatch.personal(dispatch.SAMPLE_PROFILE)
    table = dispatch.resolved(pol, sample, "claude")
    b = dispatch.brief_pick(pol, sample, table, None, "docs")
    b["profile"] = "sample"

    # D-08：已落盤 brief_id 時，即使傳入極長 runner 或較小 limit，仍保底保留 --from-brief <brief_id> 且不超標
    b_tracked = {**b, "brief_id": "b20261204-120000-abcdef"}
    long_runner = "uv run " + ("/very/long/path" * 40) + "/run.py"
    txt = dispatch.brief_text(b_tracked, runner=long_runner, limit=600)
    assert len(txt.encode("utf-8")) <= 600
    assert "--from-brief b20261204-120000-abcdef" in txt
    assert dispatch._runner() in txt

    # 當傳入之外部專案絕對路徑 runner 本身放得下時，保底分支必須原樣保留該 runner（修 R1-B2）
    ext_runner = "uv run C:/external/tools/omnikit/run.py"
    txt_ext = dispatch.brief_text(b_tracked, runner=ext_runner, limit=320)
    assert len(txt_ext.encode("utf-8")) <= 320
    assert f"{ext_runner} log --from-brief b20261204-120000-abcdef" in txt_ext

    # D-11：statusline --then 子行程異常或逾時均安靜回 0 不吐 Traceback
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}"), encoding="utf-8"))
    with mock.patch.object(dispatch.shutil, "which", return_value=str(tmp_path / "missing_bash.exe")), \
         mock.patch.object(dispatch.Path, "is_file", return_value=False):
        assert dispatch.main(["statusline", "--then", "echo hi"]) == 0

    # run_agy 逾時回傳結構化 dict 而非未捕獲 TimeoutExpired
    args_agy = argparse.Namespace(
        cls="gemini-pro", thinking="high", brief="hello", brief_file=None,
        cwd=str(tmp_path), timeout=1, result_file=str(tmp_path / "res.md"), log_file=None, custom_agent=None,
    )
    with mock.patch.object(dispatch.shutil, "which", return_value="agy"), \
         mock.patch.object(dispatch.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["agy"], timeout=1)):
        out = dispatch.run_agy(pol, args_agy)
    assert out["ok"] is False and out["exit_code"] == 124 and "逾時" in out["error"]


def test_p02_p03_record_ok_default_and_burn_bucket_isolation(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 4, 6, 0, 0, tzinfo=UTC)

    # P-02：未標桶的 default 暫時冷卻在資料面具名模型成功後一併清除，但不誤清其他獨立桶（3p）
    account_pool.record_error(
        tmp_path, "ag_main", "quota_exhausted", driver="antigravity",
        resets_at=(t0 + timedelta(hours=4)).isoformat(), now=t0,
    )
    account_pool.record_error(
        tmp_path, "ag_main", "quota_exhausted", driver="antigravity", model="claude-opus-5-5",
        resets_at=(t0 + timedelta(hours=4)).isoformat(), now=t0,
    )
    doc, _ = account_pool.record_ok(tmp_path, "ag_main", driver="antigravity", model="gemini-4-neon", now=t0 + timedelta(minutes=5))
    assert account_pool.is_blocked(doc, "ag_main", driver="antigravity", model="gemini-4-neon", now=t0 + timedelta(minutes=5))[0] is False
    assert account_pool.is_blocked(doc, "ag_main", driver="antigravity", model="claude-opus-5-5", now=t0 + timedelta(minutes=5))[0] is True

    # P-03：burn_candidates 對 Antigravity 逐桶檢查 is_blocked
    soon = (t0 + timedelta(hours=10)).isoformat()
    terms_ok = {"verdict": "avoid", "auto_dispatch": "needs_ack", "auto_select": "forbidden"}
    rows = [
        {"id": "ag_gem_cd", "driver": "antigravity", "usage_scope": "auto_dispatch", "registered": True,
         "owner": "self", "tos_ack": "ok", "enabled": True, "in_t3": True, "terms": terms_ok, "auto": (True, "ok")},
        {"id": "ag_3p_cd", "driver": "antigravity", "usage_scope": "auto_dispatch", "registered": True,
         "owner": "self", "tos_ack": "ok", "enabled": True, "in_t3": True, "terms": terms_ok, "auto": (True, "ok")},
    ]
    mine = {"instances": {
        "ag_gem_cd": {"driver": "antigravity", "classes": ["gemini-pro", "antigravity-opus"]},
        "ag_3p_cd": {"driver": "antigravity", "classes": ["gemini-pro", "antigravity-opus"]},
    }}
    quota_both = {
        "source": "agy_usage", "fetched_at": t0.isoformat(), "stale": False,
        "buckets": {
            "gemini": {"weekly_remaining_pct": 80.0, "weekly_resets_at": soon},
            "3p": {"weekly_remaining_pct": 90.0, "weekly_resets_at": soon},
        },
    }
    state_doc = {
        "accounts": {
            "ag_gem_cd": {
                "cooldowns": {"gemini": {"kind": "quota_exhausted", "until": (t0 + timedelta(hours=3)).isoformat()}},
                "quota": quota_both,
            },
            "ag_3p_cd": {
                "cooldowns": {"3p": {"kind": "quota_exhausted", "until": (t0 + timedelta(hours=3)).isoformat()}},
                "quota": quota_both,
            },
        }
    }
    cands = account_pool.burn_candidates(rows, mine, [], state_doc, now=t0, home=tmp_path / "h")
    ag_list = [(c["instance"], c["bucket"]) for c in cands.get("antigravity", [])]
    assert ("ag_gem_cd", "3p") in ag_list
    assert ("ag_gem_cd", "gemini") not in ag_list
    assert ("ag_3p_cd", "3p") not in ag_list
    assert ("ag_3p_cd", "gemini") in ag_list


def test_p04_p06_p10_classify_priority_and_stale_quota() -> None:
    # P-04：一般訊息含行號 401 或耗時 429 ms 不誤判；真實 HTTP 狀態碼維持精準識別
    assert account_pool.classify_error("Request failed at line 401: unexpected token in JSON")["kind"] == "other"
    assert account_pool.classify_error("Build timed out after 429 ms on worker pool")["kind"] == "other"
    assert account_pool.classify_error("HTTP 401 Unauthorized")["kind"] == "auth_expired"
    assert account_pool.classify_error("429 Too Many Requests: rate limit exceeded")["kind"] == "rate_limit"
    assert account_pool.classify_error('{"error":{"code":401,"message":"invalid credentials"}}')["kind"] == "auth_expired"
    assert account_pool._extract_http_code('{"status":503}') == 503
    assert account_pool.classify_error('{"code":429}')["kind"] == "rate_limit"
    assert account_pool.classify_error('{"code":429,"message":"Resource exhausted"}')["kind"] == "quota_exhausted"

    # P-06：priority 策略過了 5 分鐘切換冷卻後立即切回第一順位，不受遲滯或無快照黏著鎖死
    t0 = datetime(2026, 12, 4, 6, 0, 0, tzinfo=UTC)
    terms_ok = {"verdict": "caution", "auto_dispatch": "needs_ack", "auto_select": "needs_ack"}
    rows = [
        {"id": "cl_primary", "driver": "claudeAgent", "usage_scope": "auto_dispatch", "registered": True,
         "owner": "self", "tos_ack": "ok", "enabled": True, "in_t3": True, "terms": terms_ok, "auto": (True, "ok")},
        {"id": "cl_backup", "driver": "claudeAgent", "usage_scope": "auto_dispatch", "registered": True,
         "owner": "self", "tos_ack": "ok", "enabled": True, "in_t3": True, "terms": terms_ok, "auto": (True, "ok")},
    ]
    mine = {"instances": {
        "cl_primary": {"driver": "claudeAgent", "classes": ["claude-opus"]},
        "cl_backup": {"driver": "claudeAgent", "classes": ["claude-opus"]},
    }}
    quotas = [
        {"instance": "cl_primary", "status": "ok", "weekly_remaining_pct": 60.0, "five_hour_remaining_pct": 80.0,
         "weekly_resets_at": (t0 + timedelta(days=5)).isoformat()},
        {"instance": "cl_backup", "status": "ok", "weekly_remaining_pct": 62.0, "five_hour_remaining_pct": 80.0,
         "weekly_resets_at": (t0 + timedelta(days=5)).isoformat()},
    ]
    state_doc = {
        "accounts": {},
        "sticky": {"claudeAgent": {"instance": "cl_backup", "switched_at": (t0 - timedelta(hours=1)).isoformat()}},
    }
    assert account_pool.select_claude_instance(rows, mine, quotas, state_doc, strategy="priority", now=t0)["chosen"] == "cl_primary"
    assert account_pool.select_claude_instance(rows, mine, [], state_doc, strategy="priority", now=t0)["chosen"] == "cl_primary"

    # P-10：無 weekly_resets_at 的過期 stale 0% 快照不得永久鎖死為 depleted
    stale_quotas = [{
        "instance": "cl_primary", "status": "stale", "weekly_remaining_pct": 0.0,
        "weekly_resets_at": None, "five_hour_remaining_pct": None, "age_hours": 2400.0, "why": "2400h ago",
    }]
    sel_stale = account_pool.select_claude_instance(rows[:1], {"instances": {"cl_primary": mine["instances"]["cl_primary"]}}, stale_quotas, {"accounts": {}}, now=t0)
    assert sel_stale["chosen"] == "cl_primary" and sel_stale["candidates"][0]["depleted"] is False


def test_account_pool_lazy_heavy_stdlib_imports() -> None:
    # 確認單純匯入 account_pool 與呼叫 due_alert 時不載入重型 urllib.request 與 sqlite3
    code = (
        f"import sys, tempfile; sys.path.insert(0, {str(SCRIPTS)!r}); "
        "import account_pool; "
        "assert 'urllib.request' not in sys.modules and 'sqlite3' not in sys.modules; "
        "account_pool.due_alert(tempfile.gettempdir()); "
        "assert 'urllib.request' not in sys.modules and 'sqlite3' not in sys.modules"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
