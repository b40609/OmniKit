"""Routing v4 PR-1 確定性驗收測試：共用白名單掃描、零耗額環境發現、差量探測狀態機與金絲雀防洩漏。"""
from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import account_pool
import accounts
import cachescan
import dispatch
import pool_setup
import session_nudge


def _write_t3_env(home: Path, instances: dict, caches: dict[str, str | dict]) -> None:
    ud = home / ".t3" / "userdata"
    cd = home / ".t3" / "caches"
    ud.mkdir(parents=True, exist_ok=True)
    cd.mkdir(parents=True, exist_ok=True)
    (ud / "settings.json").write_text(json.dumps({"providerInstances": instances}), encoding="utf-8")
    for iid, payload in caches.items():
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        (cd / f"{iid}.json").write_text(raw, encoding="utf-8")


def test_t3_cache_three_point_canary_zero_leak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """三點金絲雀（auth、models[0].auth、capabilities.apiKey）：所有輸出與錯誤訊息零外洩。"""
    home = tmp_path / "home"
    state = tmp_path / "state"
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    c1, c2, c3 = "CANARY_TOP_SECRET_A1", "CANARY_MODEL_SECRET_B2", "CANARY_CAP_SECRET_C3"
    t3_insts = {
        "cx_main": {"driver": "codex", "displayName": "CodexMain", "enabled": True},
    }
    cache_obj = {
        "auth": {"accessToken": c1, "cookie": c1},
        "instanceId": "cx_main",
        "driver": "codex",
        "enabled": True,
        "checkedAt": "2026-12-06T00:00:00Z",
        "usageLimits": {"windows": [{"id": "primary", "kind": "session", "usedPercent": 10}]},
        "models": [
            {
                "slug": "gpt-6.2-sol",
                "name": "GPT-6.2-Sol",
                "auth": {"token": c2},
                "capabilities": {
                    "apiKey": c3,
                    "optionDescriptors": [
                        {
                            "id": "reasoningEffort",
                            "options": [
                                {"id": "medium", "isDefault": True},
                                {"id": "high"},
                                {"id": "xhigh"},
                            ],
                        },
                        {
                            "id": "serviceTier",
                            "options": [
                                {"id": "default"},
                                {"id": "priority", "isDefault": True},
                            ],
                        },
                    ],
                },
            }
        ],
    }
    _write_t3_env(home, t3_insts, {"cx_main": cache_obj})

    inv = accounts.discover_env_models(home=home, state=state, data=ROOT / "data", environ={})
    accounts.save_inventory(state, inv)
    inv_disk = accounts.inventory_path(state).read_text(encoding="utf-8")
    mine = {"instances": {"cx_main": {"driver": "codex", "classes": ["codex-sol"], "owner": "self", "tos_ack": "ok"}}}
    terms = accounts.load_terms(ROOT / "data")
    pol = dispatch.policy(ROOT / "data")
    rows = accounts.registry(accounts.t3_instances(home / ".t3" / "userdata"), mine, terms)
    plan = accounts.probe_plan(None, rows, mine, None, pol=pol, state=state, home=home, data=ROOT / "data", environ={})
    plan_txt = accounts.probe_steps_text(plan)
    lim = account_pool.t3_cache_usage_limits(home / ".t3" / "caches" / "cx_main.json")
    assert lim == {"windows": [{"id": "primary", "kind": "session", "usedPercent": 10}]}

    all_outputs = "\n".join([json.dumps(inv), inv_disk, json.dumps(plan), plan_txt, json.dumps(lim)])
    for canary in (c1, c2, c3):
        assert canary not in all_outputs

    # 壞格式錯誤訊息與 __context__ 也不得外洩頂層金絲雀
    bad_file = home / ".t3" / "caches" / "bad.json"
    bad_file.write_text('{"auth": "' + c1 + '", "models": [1,]}', encoding="utf-8")
    with pytest.raises(cachescan.CacheFormatError) as ei:
        cachescan.project_t3_cache_models(bad_file)
    assert c1 not in str(ei.value) and ei.value.__context__ is None


def test_hydrogen_only_instance_inferred_single_class_and_opencode_manual_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """僅 Hydrogen 實例只推得 [gemini-fast]（修 pool_setup.py:204-210 灌 5 類）；opencode 標 manual_only。"""
    home = tmp_path / "home"
    state = tmp_path / "state"
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    t3_insts = {
        "ag_free": {"driver": "antigravity", "displayName": "FreeAG", "enabled": True},
        "ag_pro": {"driver": "antigravity", "displayName": "ProAG", "enabled": True},
        "oc_local": {"driver": "opencode", "displayName": "OpenCode", "enabled": True},
    }
    caches = {
        "ag_free": {
            "instanceId": "ag_free",
            "driver": "antigravity",
            "models": [{"slug": "gemini-4-hydrogen", "capabilities": {"optionDescriptors": [
                {"id": "thought_level", "options": [{"id": "high"}, {"id": "xhigh"}]},
            ]}}],
        },
        "ag_pro": {
            "instanceId": "ag_pro",
            "driver": "antigravity",
            "models": [
                {"slug": "gemini-4-neon"},
                {"slug": "gemini-4-carbon"},
                {"slug": "gemini-4-hydrogen"},
            ],
        },
        "oc_local": {
            "instanceId": "oc_local",
            "driver": "opencode",
            "models": [{"slug": "ollama/qwen3-8b", "capabilities": {"optionDescriptors": [
                {"id": "variant", "options": [{"id": "low"}, {"id": "high"}]},
            ]}}],
        },
    }
    _write_t3_env(home, t3_insts, caches)

    inv = accounts.discover_env_models(home=home, state=state, data=ROOT / "data", environ={})
    assert inv["instances"]["oc_local"]["primary_driver"] is False
    assert inv["instances"]["oc_local"]["default_usage_scope"] == "manual_only"
    assert inv["instances"]["oc_local"]["tos_status"] == "unverified_external"

    disc = pool_setup.discover_pool(home=home, state=state, data=ROOT / "data", environ={})
    by_id = {x["id"]: x for x in disc["instances"]}
    assert by_id["ag_free"]["visible_models"] == ["gemini-4-hydrogen"]
    assert by_id["ag_free"]["inferred_classes"] == ["gemini-fast"]
    assert set(by_id["ag_pro"]["inferred_classes"]) == {"gemini-pro", "gemini-carbon", "gemini-fast"}

    md = pool_setup.render_dispatch_md(
        {
            "profile": "demo",
            "instances": {
                "ag_free": {
                    "driver": "antigravity",
                    "owner": "self",
                    "usage_scope": "auto_dispatch",
                    "tos_ack": "2026-12-06 ok",
                    "visible_models": ["gemini-4-hydrogen"],
                },
            },
        },
        ROOT / "data",
    )
    parsed = dispatch.block_text(md) if hasattr(dispatch, "block_text") else None
    assert parsed is None or parsed["instances"]["ag_free"]["classes"] == ["gemini-fast"]
    assert "gemini-fast" in md and "gemini-carbon" not in md and "gemini-pro" not in md


def test_codex_in_probe_plan_and_service_tier_injection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """codex 納入 probe_plan，正確認出 reasoningEffort 最高檔並自動注入 serviceTier: default。"""
    home = tmp_path / "home"
    state = tmp_path / "state"
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    _write_t3_env(
        home,
        {"cx_a": {"driver": "codex", "displayName": "CodexA", "enabled": True}},
        {
            "cx_a": {
                "instanceId": "cx_a",
                "driver": "codex",
                "models": [
                    {
                        "slug": "gpt-6.2-sol",
                        "capabilities": {
                            "optionDescriptors": [
                                {"id": "reasoningEffort", "options": [{"id": "low"}, {"id": "high"}, {"id": "xhigh"}]},
                                {"id": "serviceTier", "options": [{"id": "default"}, {"id": "priority", "isDefault": True}]},
                            ]
                        },
                    }
                ],
            }
        },
    )
    mine = {"instances": {"cx_a": {"driver": "codex", "classes": ["codex-sol"], "owner": "self", "tos_ack": "2026-12-06"}}}
    pol = dispatch.policy(ROOT / "data")
    rows = accounts.registry(accounts.t3_instances(home / ".t3" / "userdata"), mine, accounts.load_terms(ROOT / "data"))
    plan = accounts.probe_plan(None, rows, mine, None, pol=pol, state=state, home=home, data=ROOT / "data", environ={})
    assert [p["instance"] for p in plan] == ["cx_a"]
    assert plan[0]["concurrency"] == 1
    step = plan[0]["steps"][0]
    assert step["model"] == "gpt-6.2-sol"
    assert step["option"] == "reasoningEffort" and step["level"] == "xhigh"
    assert step["inject_options"] == {"serviceTier": "default"}


def test_no_t3_codex_local_and_claude_local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """無 T3 環境時讀 ~/.codex/models_cache.json 與 ~/.claude，且不自動納入未宣告的 opt_in 模型。"""
    home = tmp_path / "home"
    state = tmp_path / "state"
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    (home / ".codex").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    (home / ".codex" / "models_cache.json").write_text(
        json.dumps({
            "fetched_at": "2026-12-06T00:00:00Z",
            "models": [
                {
                    "slug": "gpt-6.2-astra",
                    "display_name": "GPT-6.2-Astra",
                    "default_reasoning_level": "low",
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "xhigh"}],
                }
            ],
        }),
        encoding="utf-8",
    )
    inv = accounts.discover_env_models(home=home, state=state, data=ROOT / "data", environ={})
    assert inv["has_t3"] is False
    cx_m = inv["instances"]["codex"]["models"][0]
    assert cx_m["id"] == "gpt-6.2-astra" and cx_m["max_thinking"] == "xhigh" and cx_m["default_thinking"] == "low"
    cl_ids = {m["id"] for m in inv["instances"]["claudeAgent"]["models"]}
    assert "claude-opus-5-6" in cl_ids and "claude-fable-5-2" not in cl_ids
    assert "claude-opus-5-5" not in cl_ids
    # 另驗使用者仍採用舊版政策時的離線發現。
    legacy = dispatch.policy(ROOT / "data")
    legacy["model_classes"]["claude-opus"]["model"] = "claude-opus-5-5"
    old = accounts.discover_env_models(home=home, state=state, data=ROOT / "data", environ={}, pol=legacy)
    cl_ids = {m["id"] for m in old["instances"]["claudeAgent"]["models"]}
    assert "claude-opus-5-5" in cl_ids and "claude-fable-5-2" not in cl_ids


def test_corrupt_cache_preserves_previous_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """快取格式損毀時保留上一份有效 inventory.json 並回報 errors（不誤歸 0 模型）。"""
    home = tmp_path / "home"
    state = tmp_path / "state"
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    _write_t3_env(
        home,
        {"ag_a": {"driver": "antigravity", "displayName": "AG", "enabled": True}},
        {"ag_a": {"instanceId": "ag_a", "driver": "antigravity", "models": [{"slug": "gemini-4-neon"}]}},
    )
    inv1 = accounts.discover_env_models(home=home, state=state, data=ROOT / "data", environ={})
    accounts.save_inventory(state, inv1)
    assert [m["id"] for m in inv1["instances"]["ag_a"]["models"]] == ["gemini-4-neon"]

    # 破壞快取檔（壞 JSON）
    (home / ".t3" / "caches" / "ag_a.json").write_text('{"models": [broken', encoding="utf-8")
    inv2 = accounts.discover_env_models(home=home, state=state, data=ROOT / "data", environ={})
    assert len(inv2["errors"]) == 1 and "ag_a" in inv2["errors"][0]
    assert inv2["instances"]["ag_a"]["stale_fallback"] is True
    assert [m["id"] for m in inv2["instances"]["ag_a"]["models"]] == ["gemini-4-neon"]

    # P1-1 回歸：非合法 UTF-8 位元組快取（如中斷寫入或 UTF-16），絕不崩潰也不洩漏原始位元組，須走 stale_fallback
    canary_bytes = b"CANARY_UTF8_SECRET_999"
    (home / ".t3" / "caches" / "ag_a.json").write_bytes(b'{"auth":"' + canary_bytes + b'\xff\xfe","models":[]}')
    inv3 = accounts.discover_env_models(home=home, state=state, data=ROOT / "data", environ={})
    assert len(inv3["errors"]) == 1 and "ag_a" in inv3["errors"][0]
    assert canary_bytes.decode("ascii") not in inv3["errors"][0]
    assert inv3["instances"]["ag_a"]["stale_fallback"] is True
    assert [m["id"] for m in inv3["instances"]["ag_a"]["models"]] == ["gemini-4-neon"]
    # pool_setup.discover_pool 遇非 UTF-8 快取亦不得崩潰
    pool = pool_setup.discover_pool(home=home, state=state, data=ROOT / "data", environ={})
    assert any(i["id"] == "ag_a" for i in pool["instances"])


def test_probe_state_machine_verified_denied_reprobe_and_owner_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """探測狀態機：只排 owner=self 自動派；verified 跳過；denied 指紋不變跳過、滿 30 天列可重測、指紋改變或 --reprobe 才重排；429 記 transient_error。"""
    home = tmp_path / "home"
    state = tmp_path / "state"
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    cl_a_dir = tmp_path / "claude-a"
    cl_a_dir.mkdir()
    cl_f_dir = tmp_path / "claude-friend"
    cl_f_dir.mkdir()
    _write_t3_env(
        home,
        {
            "cl_a": {"driver": "claudeAgent", "displayName": "A", "enabled": True, "homePath": str(cl_a_dir)},
            "cl_friend": {"driver": "claudeAgent", "displayName": "F", "enabled": True, "homePath": str(cl_f_dir)},
        },
        {
            "cl_a": {
                "instanceId": "cl_a",
                "driver": "claudeAgent",
                "models": [{"slug": "claude-opus-5-5"}, {"slug": "claude-sonnet-5-5"}],
            },
            "cl_friend": {
                "instanceId": "cl_friend",
                "driver": "claudeAgent",
                "models": [{"slug": "claude-opus-5-5"}],
            },
        },
    )
    mine = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self", "tos_ack": "ok",
                     "config_dir": str(cl_a_dir)},
            "cl_friend": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "friend", "tos_ack": "ok",
                          "config_dir": str(cl_f_dir)},
        }
    }
    pol = dispatch.policy(ROOT / "data")
    rows = accounts.registry(accounts.t3_instances(home / ".t3" / "userdata"), mine, accounts.load_terms(ROOT / "data"))
    fp_initial = accounts.models_fingerprint(["claude-opus-5-5", "claude-sonnet-5-5"])

    # 記錄 opus verified、sonnet denied（credits）、以及 429 / 5h 額度滿 / 驗證鎖皆應記 transient_error（不誤鎖 30 天）
    accounts.record(
        state,
        [
            {"instance": "cl_a", "model": "claude-opus-5-5", "ok": True, "level": "xhigh", "models_fingerprint": fp_initial},
            {"instance": "cl_a", "model": "claude-sonnet-5-5", "ok": False, "error_text": "requires usage credits",
             "models_fingerprint": fp_initial},
            {"instance": "cl_a", "model": "temp-rate", "ok": False, "error_text": "HTTP 429 rate limit"},
            {"instance": "cl_a", "model": "temp-quota", "ok": False, "error_text": "5-hour usage limit reached, resets at 2026-12-01T10:00:00Z"},
            {"instance": "cl_a", "model": "temp-verify", "ok": False, "error_text": "validation_required: verify your account"},
            {"instance": "cl_a", "model": "temp-region", "ok": False, "error_text": "403 location not supported"},
            {"instance": "cl_a", "model": "temp-user-loc", "ok": False,
             "error_text": "403 PERMISSION_DENIED: User location is not supported for the API use."},
            {"instance": "cl_a", "model": "temp-model-unsupported", "ok": False, "error_text": "model is not supported on your tier"},
        ],
        now=t0,
    )
    mat = accounts.load_matrix(state)
    assert mat["cl_a"]["models"]["claude-opus-5-5"]["status"] == "verified"
    assert mat["cl_a"]["models"]["claude-sonnet-5-5"]["status"] == "denied"
    assert mat["cl_a"]["models"]["temp-rate"]["status"] == "transient_error"
    assert mat["cl_a"]["models"]["temp-quota"]["status"] == "transient_error"
    assert mat["cl_a"]["models"]["temp-verify"]["status"] == "transient_error"
    assert mat["cl_a"]["models"]["temp-region"]["status"] == "transient_error"
    assert mat["cl_a"]["models"]["temp-user-loc"]["status"] == "transient_error"
    assert mat["cl_a"]["models"]["temp-model-unsupported"]["status"] == "denied"

    # 5 天後、指紋未變：cl_friend 被拒排；cl_a 兩個都跳過，steps=0
    p1 = accounts.probe_plan(None, rows, mine, None, pol=pol, state=state, home=home, data=ROOT / "data",
                             environ={}, now=t0 + timedelta(days=5))
    assert [p["instance"] for p in p1] == ["cl_a"]
    assert p1[0]["steps"] == [] and not p1[0].get("reprobe_candidates")

    # 35 天後、指紋未變：列為 reprobe_candidates（不自動進 steps）
    p2 = accounts.probe_plan(None, rows, mine, None, pol=pol, state=state, home=home, data=ROOT / "data",
                             environ={}, now=t0 + timedelta(days=35))
    assert p2[0]["steps"] == []
    assert [c["model"] for c in p2[0]["reprobe_candidates"]] == ["claude-sonnet-5-5"]

    # 強制 --reprobe：僅 denied 模型回到 steps（已 verified 維持跳過，不浪費額度）
    p3 = accounts.probe_plan(None, rows, mine, None, pol=pol, state=state, home=home, data=ROOT / "data",
                             environ={}, reprobe=True, now=t0 + timedelta(days=5))
    assert [s["model"] for s in p3[0]["steps"]] == ["claude-sonnet-5-5"]

    # 快取模型清單改變（指紋改變）：sonnet 自動解除 denied 進 steps
    _write_t3_env(
        home,
        {"cl_a": {"driver": "claudeAgent", "displayName": "A", "enabled": True, "homePath": str(cl_a_dir)}},
        {"cl_a": {"instanceId": "cl_a", "driver": "claudeAgent",
                  "models": [{"slug": "claude-opus-5-5"}, {"slug": "claude-sonnet-5-5"}, {"slug": "claude-new-6"}]}},
    )
    p4 = accounts.probe_plan(None, rows, mine, None, pol=pol, state=state, home=home, data=ROOT / "data",
                             environ={}, now=t0 + timedelta(days=5))
    step_ids = {s["model"] for s in p4[0]["steps"]}
    assert "claude-sonnet-5-5" in step_ids and "claude-new-6" in step_ids and "claude-opus-5-5" not in step_ids


def test_unverified_probe_hint_and_nudge_first_turn_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """未驗證格僅回傳單行提示，絕不自動發探測；session_nudge 非第一回合零執行。"""
    home = tmp_path / "home"
    state = tmp_path / "state"
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    _write_t3_env(
        home,
        {"ag_a": {"driver": "antigravity", "displayName": "AG", "enabled": True}},
        {"ag_a": {"instanceId": "ag_a", "driver": "antigravity", "models": [{"slug": "gemini-4-neon"}]}},
    )
    mine = {"instances": {"ag_a": {"driver": "antigravity", "classes": ["gemini-pro"], "owner": "self", "tos_ack": "ok"}}}
    hint, errs = accounts.unverified_probe_hint(state, ROOT / "data", home=home, mine=mine, environ={})
    assert errs == []
    assert hint is not None and "1 個未驗證模型格" in hint and "probe-plan" in hint

    # session_nudge 非第一回合不呼叫 check
    called = []
    two_turns = [{"type": "user", "message": {"role": "user", "content": "a"}},
                 {"type": "user", "message": {"role": "user", "content": "b"}}]
    assert session_nudge.discovery_alerts(two_turns, check=lambda: called.append(1) or "x") == []
    assert called == []
    one_turn = [{"type": "user", "message": {"role": "user", "content": "a"}}]
    assert session_nudge.discovery_alerts(one_turn, check=lambda: "發現 1 個未驗證模型格") == ["發現 1 個未驗證模型格"]


def test_r1_regressions_auto_fingerprint_text_current_value_and_codex_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 審查回歸：record 未帶指紋會從 inventory 自動補填並隨清單變動解除 denied；自由文字 currentValue 不外洩；codex_local 套用 opt_in。"""
    home = tmp_path / "home"
    state = tmp_path / "state"
    monkeypatch.delenv("T3CODE_HOME", raising=False)
    t0 = datetime(2026, 12, 1, tzinfo=UTC)

    # P1-2：先跑 probe_plan 寫出初始 inventory，接著 record() 不主動傳 models_fingerprint
    _write_t3_env(
        home,
        {"cx_a": {"driver": "codex", "displayName": "Codex", "enabled": True}},
        {
            "cx_a": {
                "instanceId": "cx_a",
                "driver": "codex",
                "models": [
                    {
                        "slug": "gpt-x",
                        "capabilities": {
                            "optionDescriptors": [
                                {"id": "apiKey", "type": "text", "currentValue": "CANARY_FREE_TEXT_SECRET"},
                                {
                                    "id": "reasoningEffort",
                                    "type": "select",
                                    "currentValue": "high",
                                    "options": [{"id": "high", "isDefault": True}],
                                },
                            ]
                        },
                    }
                ],
            }
        },
    )
    mine = {"instances": {"cx_a": {"driver": "codex", "classes": ["codex-sol"], "owner": "self", "tos_ack": "ok"}}}
    pol = dispatch.policy(ROOT / "data")
    rows = accounts.registry(accounts.t3_instances(home / ".t3" / "userdata"), mine, accounts.load_terms(ROOT / "data"))

    # 步驟 1：probe_plan 寫入初始 inventory（同時驗證自由文字 currentValue 未外洩進 inventory.json）
    p0 = accounts.probe_plan(None, rows, mine, None, pol=pol, state=state, home=home, data=ROOT / "data", environ={}, now=t0)
    assert [s["model"] for s in p0[0]["steps"]] == ["gpt-x"]
    assert p0[0]["steps"][0].get("models_fingerprint")
    inv_txt = accounts.inventory_path(state).read_text(encoding="utf-8")
    assert "CANARY_FREE_TEXT_SECRET" not in inv_txt

    # 步驟 2：record() 刻意不帶 models_fingerprint，仍自動從 inventory.json 補齊
    accounts.record(
        state,
        [{"instance": "cx_a", "model": "gpt-x", "ok": False, "error_text": "403 Forbidden: model gpt-x is not allowed for your plan"}],
        now=t0,
    )
    mat = accounts.load_matrix(state)
    assert mat["cx_a"]["models"]["gpt-x"]["status"] == "denied"
    assert mat["cx_a"]["models"]["gpt-x"].get("models_fingerprint") == p0[0]["models_fingerprint"]

    # 步驟 3：模型清單未變 → 跳過 gpt-x
    p1 = accounts.probe_plan(None, rows, mine, None, pol=pol, state=state, home=home, data=ROOT / "data",
                             environ={}, now=t0 + timedelta(days=2))
    assert p1[0]["steps"] == []

    # 步驟 4：方案升級後快取新增 gpt-y-new（指紋改變）→ gpt-x 自動解除 denied 回到 steps
    _write_t3_env(
        home,
        {"cx_a": {"driver": "codex", "displayName": "Codex", "enabled": True}},
        {
            "cx_a": {
                "instanceId": "cx_a",
                "driver": "codex",
                "models": [{"slug": "gpt-x"}, {"slug": "gpt-y-new"}],
            }
        },
    )
    p2 = accounts.probe_plan(None, rows, mine, None, pol=pol, state=state, home=home, data=ROOT / "data",
                             environ={}, now=t0 + timedelta(days=2))
    assert {s["model"] for s in p2[0]["steps"]} == {"gpt-x", "gpt-y-new"}

    # P2-4：codex_local 套用 opt_in 過濾
    home2 = tmp_path / "home_local"
    (home2 / ".codex").mkdir(parents=True)
    (home2 / ".codex" / "models_cache.json").write_text(
        json.dumps({"models": [{"slug": "gpt-optin-test"}, {"slug": "gpt-6.2-sol"}]}),
        encoding="utf-8",
    )
    fake_pol = {
        "model_classes": {
            "codex-sol": {"driver": "codex", "model": "gpt-6.2-sol"},
            "codex-secret": {"driver": "codex", "model": "gpt-optin-test", "opt_in": True},
        }
    }
    inv_local = accounts.discover_env_models(home=home2, state=tmp_path / "st_local", pol=fake_pol, environ={})
    by_mid = {m["id"]: m for m in inv_local["instances"]["codex"]["models"]}
    assert by_mid["gpt-optin-test"]["filter_status"] == "filtered"
    assert by_mid["gpt-6.2-sol"]["filter_status"] == "keep"
