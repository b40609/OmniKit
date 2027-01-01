"""回歸測試：
1. GPT 跨家審查（medium／high／higher／verify）於 codex-sol 不可用（如 model_forbidden）時，
   自動展開並退至 codex-astra63（gpt-6.3-astra）優先、codex-astra（gpt-6.2-astra）備援；
   且 review.manual 過濾 excluded／forbidden 模型並優先避開已回報 model_forbidden 的選項。
2. account_pool.py／dispatch.py 正確處理：
   - T3 已停用（enabled=False）且不可自動派實例不觸發 auth_expired／validation_required 假警報（保留 tos_banned），
     並於 usage_view_text／quota_summary_text／status_text 標示已停用；
   - profile exclude_models 排除 Claude 第三方桶（3p）時，failover_plan 先回報已排除（不誤報冷卻重置時間），
     usage_view_text 略過 3p 冷卻顯示並附說明。
實例名與資料均為假代號，絕不碰觸真實家目錄。
"""
from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import account_pool as ap
import dispatch
import homes
import profiles

T0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
POL = dispatch.policy(profiles.DATA)


def test_second_opinion_falls_back_to_codex_astra63_when_sol_forbidden():
    """medium／high／higher／verify 的跨家審查在 codex-sol 不可用時，自動選用 codex-astra63。"""
    mine = {
        "instances": {
            "ag_main": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro", "gemini-fast"], "owner": "self", "tos_ack": "ok"},
            "cx_main": {"driver": "codex", "classes": ["codex-sol", "codex-astra63", "codex-astra"], "owner": "self", "tos_ack": "ok"},
        }
    }

    def sol_forbidden(iid: str, model: str) -> tuple[bool, str]:
        if model == "gpt-6.2-sol":
            return False, "這個帳號不支援模型 gpt-6.2-sol（model_forbidden）"
        return True, "ok"

    table = dispatch.resolved(POL, mine, "antigravity", judge=sol_forbidden)
    for task in ("code-small", "ui-small", "synthesis", "major-change", "design-decision", "hard-bug", "verify"):
        b = dispatch.brief_pick(POL, mine, table, None, task, "gemini-carbon")
        r = b["review"]
        assert (r["source"], r["class"], r["model"], r["thinking"], r["instance"]) == (
            "cross_vendor", "codex-astra63", "gpt-6.3-astra", "high", "cx_main",
        ), (task, r)

    # 若 codex-astra63 也不可用，再退回 codex-astra（gpt-6.2-astra）
    def sol_and_63_blocked(iid: str, model: str) -> tuple[bool, str]:
        if model in ("gpt-6.2-sol", "gpt-6.3-astra"):
            return False, f"unavailable ({model})"
        return True, "ok"

    table_fb = dispatch.resolved(POL, mine, "antigravity", judge=sol_and_63_blocked)
    r_fb = dispatch.brief_pick(POL, mine, table_fb, None, "verify", "gemini-carbon")["review"]
    assert (r_fb["source"], r_fb["class"], r_fb["model"], r_fb["thinking"]) == (
        "cross_vendor", "codex-astra", "gpt-6.2-astra", "high",
    )


def test_manual_review_prefers_astra63_when_sol_model_forbidden_and_skips_filtered():
    """自動 Codex 耗盡且 codex-sol 已回報 model_forbidden 時，手動備選優先推 codex-astra63 且不推被 exclude_models 排除的模型。"""
    mine = {
        "exclude_models": ["claude-fable-5-2", "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5"],
        "instances": {
            "ag_main": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro"], "owner": "self", "tos_ack": "ok"},
            "cx_auto": {"driver": "codex", "classes": ["codex-sol", "codex-astra63", "codex-astra"], "owner": "self", "tos_ack": "ok"},
            "cx_manual": {"driver": "codex", "classes": [], "owner": "self"},
            "cl_manual": {"driver": "claudeAgent", "classes": [], "owner": "self"},
        },
    }

    def judge(iid: str, model: str) -> tuple[bool, str]:
        if model == "gpt-6.2-sol":
            return False, "這個帳號不支援模型 gpt-6.2-sol（model_forbidden）"
        return True, "ok"

    def model_note(model: str) -> str:
        return "profile exclude_models 排除" if model.startswith("claude-") else ""

    table = dispatch.resolved(
        POL, mine, "antigravity", judge=judge, model_note=model_note,
        depleted={"cx_auto": "每週額度已見底"},
    )
    rows = [
        {"id": "cl_manual", "driver": "claudeAgent", "account": "C", "usage_scope": "manual_only",
         "registered": True, "owner": "self", "in_t3": True, "enabled": True},
        {"id": "cx_manual", "driver": "codex", "account": "M", "usage_scope": "manual_only",
         "registered": True, "owner": "self", "in_t3": True, "enabled": True},
    ]
    manual = dispatch.manual_candidates(rows, {"accounts": {}})
    b = dispatch.brief_pick(POL, mine, table, None, "verify", "gemini-carbon", manual=manual)
    r = b["review"]
    assert r["source"] == "none"
    assert r["manual"]["class"] == "codex-astra63"
    assert r["manual"]["model"] == "gpt-6.3-astra"
    assert r["manual"]["instances"] == ["cx_manual"]


def test_inactive_instance_suppresses_non_tos_alerts_and_marks_disabled_in_views():
    """T3 已停用且不可自動派實例不再觸發 auth_expired／validation_required 假警報，但仍保留 tos_banned。"""
    state_doc = {
        "accounts": {
            "cl_disabled": {
                "auth_expired": {"since": ap.iso_utc(T0), "reason": "401"},
                "validation_required": {"since": ap.iso_utc(T0), "reason": "verify"},
            },
            "cl_active": {
                "auth_expired": {"since": ap.iso_utc(T0), "reason": "401"},
            },
            "ag_banned_off": {
                "tos_banned": {"since": ap.iso_utc(T0), "reason": "TOS_VIOLATION"},
                "auth_expired": {"since": ap.iso_utc(T0), "reason": "401"},
            },
        }
    }
    rows = [
        {"id": "cl_disabled", "driver": "claudeAgent", "account": "Off", "usage_scope": "manual_only",
         "enabled": False, "in_t3": True, "auto": (False, "停用")},
        {"id": "cl_active", "driver": "claudeAgent", "account": "On", "usage_scope": "auto_dispatch",
         "enabled": True, "in_t3": True, "auto": (True, "ok")},
        {"id": "ag_banned_off", "driver": "antigravity", "account": "Ban", "usage_scope": "manual_only",
         "enabled": False, "in_t3": True, "auto": (False, "停用")},
    ]
    alerts = ap.pending_alerts(state_doc, rows, now=T0)
    pairs = {(a["instance"], a["kind"]) for a in alerts}
    assert ("cl_disabled", "auth_expired") not in pairs
    assert ("cl_disabled", "validation_required") not in pairs
    assert ("cl_active", "auth_expired") in pairs
    assert ("ag_banned_off", "tos_banned") in pairs
    assert ("ag_banned_off", "auth_expired") not in pairs

    st_txt = ap.status_text(rows, state_doc, now=T0)
    assert "cl_disabled（claudeAgent，manual_only，已停用）" in st_txt
    assert "帳號 cl_disabled 登入過期" not in st_txt

    q_summary = dispatch.quota_summary_text(
        [{"instance": "cl_disabled", "enabled": False, "auto": False, "weekly_used_pct": None, "over_threshold": None}],
        80,
    )
    assert "cl_disabled 已停用" in q_summary and "cl_disabled 未知" not in q_summary


def test_excluded_3p_bucket_skipped_in_failover_and_usage_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """profile exclude_models 排除新舊 Opus 時，failover 先明示已排除不接手，usage_view_text 略過 3p 冷卻倒數。"""
    env = homes.isolated_environ(tmp_path)
    home = Path(env["HOME"])
    state = tmp_path / "state"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("T3CODE_HOME", str(home / ".t3"))

    ap.record_error(
        state, "ag_main", "quota_exhausted", driver="antigravity", model="claude-opus-5-5",
        resets_at=ap.iso_utc(T0 + timedelta(hours=10)), now=T0,
    )
    mine = {
        "exclude_models": ["claude-fable-5-2", "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5"],
        "instances": {
            "ag_main": {"driver": "antigravity", "account": "Main", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "ok"},
            "cl_off": {"driver": "claudeAgent", "account": "Off", "classes": [], "owner": "self"},
        },
    }
    rows = [
        {"id": "ag_main", "driver": "antigravity", "account": "Main", "usage_scope": "auto_dispatch",
         "enabled": True, "in_t3": True, "auto": (True, "ok"), "terms": {"verdict": "caution"}},
        {"id": "cl_off", "driver": "claudeAgent", "account": "Off", "usage_scope": "manual_only",
         "enabled": False, "in_t3": True, "auto": (False, "停用"), "terms": {"verdict": "caution"}},
    ]

    doc = ap.load_state(state)
    plan = ap.failover_plan(POL, mine, rows, doc, [], now=T0, home=home)
    step_3p = next(s for s in plan["steps"] if s["stage"] == "antigravity_3p" and s["instance"] == "ag_main")
    assert step_3p["status"] == "skipped" and step_3p["dispatch_allowed"] is False
    assert "exclude_models" in step_3p["why"] and "冷卻中" not in step_3p["why"]

    view = ap.quota_view_data(state, POL, mine, rows, home=home, now=T0)
    assert view["excluded_3p"] is True
    ag_row = next(a for a in view["antigravity"] if a["instance"] == "ag_main")
    assert ag_row["buckets"]["3p"]["excluded"] is True
    txt = ap.usage_view_text(view)
    assert "cl_off（Off，已停用）：T3 已停用，不派工" in txt
    assert "exclude_models 排除 Claude 第三方桶（3p）" in txt
    assert "Claude and GPT models 冷卻中" not in txt


def test_unexcluded_opus_cooldown_reports_blocked_reason_and_registered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P2 回歸：未排除 Opus（或 include_models 加回）且 3p 冷卻時，failover 須顯示真實冷卻原因且 buckets[3p].registered 仍為 True。"""
    env = homes.isolated_environ(tmp_path)
    home = Path(env["HOME"])
    state = tmp_path / "state"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("T3CODE_HOME", str(home / ".t3"))

    ap.record_error(
        state, "ag_main", "quota_exhausted", driver="antigravity", model="claude-opus-5-5",
        resets_at=ap.iso_utc(T0 + timedelta(hours=6)), now=T0,
    )
    mine = {
        "exclude_models": ["claude-opus-5-5", "claude-opus-5-6"],
        "include_models": ["claude-opus-5-5", "claude-opus-5-6"],
        "instances": {
            "ag_main": {"driver": "antigravity", "account": "Main", "classes": ["gemini-pro", "antigravity-opus"], "owner": "self", "tos_ack": "ok"},
        },
    }
    rows = [
        {"id": "ag_main", "driver": "antigravity", "account": "Main", "usage_scope": "auto_dispatch",
         "enabled": True, "in_t3": True, "auto": (True, "ok"), "terms": {"verdict": "caution"}},
    ]
    doc = ap.load_state(state)
    plan = ap.failover_plan(POL, mine, rows, doc, [], now=T0, home=home)
    step_3p = next(s for s in plan["steps"] if s["stage"] == "antigravity_3p" and s["instance"] == "ag_main")
    assert step_3p["status"] == "skipped"
    assert "冷卻中" in step_3p["why"] and "exclude_models" not in step_3p["why"]

    view = ap.quota_view_data(state, POL, mine, rows, home=home, now=T0)
    ag_row = next(a for a in view["antigravity"] if a["instance"] == "ag_main")
    assert ag_row["buckets"]["3p"]["excluded"] is False
    assert ag_row["buckets"]["3p"]["registered"] is True


def test_manual_review_preserves_policy_driver_priority_across_vendors():
    """P2 回歸：兩家手動帳號皆可用時，manual 推薦須嚴守政策供應商優先順序，只在首個可用供應商內避開 model_forbidden。"""
    mine = {
        "instances": {
            "ag_a": {"driver": "antigravity", "account": "A", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "ok"},
            "cl_m": {"driver": "claudeAgent", "account": "CM", "classes": ["claude-opus"], "owner": "self", "usage_scope": "manual_only"},
            "cx_m": {"driver": "codex", "account": "XM", "classes": ["codex-astra63"], "owner": "self", "usage_scope": "manual_only"},
        },
    }
    table = {
        "verify": {
            "options": [
                {"kind": "route", "skip": False, "class": "gemini-pro", "model": "gemini-4-neon", "thinking_name": "thoughtLevel", "thinking": "high",
                 "instances": ["ag_a"], "blocked": []},
                {"kind": "second_opinion", "skip": True, "class": "claude-opus", "model": "claude-opus-5-5", "thinking_name": "effort", "thinking": "max",
                 "instances": [], "blocked": [{"instance": "cl_auto", "why": "model_forbidden: claude-opus-5-5"}]},
                {"kind": "second_opinion", "skip": True, "class": "codex-astra63", "model": "gpt-6.3-astra", "thinking_name": "reasoningEffort", "thinking": "high",
                 "instances": [], "blocked": [{"instance": "cx_auto", "why": "週用量 100%"}]},
            ],
        },
    }
    manual = [
        {"instance": "cl_m", "driver": "claudeAgent", "account": "CM", "forbidden_models": []},
        {"instance": "cx_m", "driver": "codex", "account": "XM", "forbidden_models": []},
    ]
    pick = dispatch.brief_pick(POL, mine, table, {}, "verify", author_class="gemini-pro", manual=manual)
    assert pick["review"]["source"] == "none"
    assert pick["review"]["manual"]["class"] == "claude-opus"
    assert pick["review"]["manual"]["instances"] == ["cl_m"]

