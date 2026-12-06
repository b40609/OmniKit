"""Routing v4 PR-4（高風險能力下限停派、--override-floor、動態升級鏈、digest 與 model_eval 退役）證偽測試。

同時收斂 PR-3 R2 PASS 附帶的 3 項 P2（P2-N1/N2/N3）與 2 項 nit。
"""
from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import dispatch
import routing_compiler
import validate

POL = dispatch.policy(ROOT / "data")
PRIORS = routing_compiler.load_priors(ROOT / "data")


def test_m02_default_v3_routes_pass_all_duty_floors_without_false_block() -> None:
    """M-02：隨附 model-priors.yaml 套於標準三家／SAMPLE／單家含 Opus，14 個任務執行路由皆不誤停。"""
    fixtures = {
        "sample": dispatch.personal(dispatch.SAMPLE_PROFILE),
        "all_three": {
            "instances": {
                "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet", "claude-fable"], "owner": "self", "tos_ack": "ok"},
                "ag_a": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro", "gemini-fast"], "owner": "self", "tos_ack": "ok"},
                "cx_a": {"driver": "codex", "classes": ["codex-sol", "codex-astra", "codex-terra", "codex-luna"], "owner": "self", "tos_ack": "ok"},
            },
            "opt_in_classes": ["claude-fable"],
        },
        "claude_with_opus": {
            "instances": {
                "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self", "tos_ack": "ok"},
            },
        },
    }
    for fname, mine in fixtures.items():
        tbl = dispatch.resolved(POL, mine, "claude")
        for task in POL["tasks"]:
            b = dispatch.brief_pick(POL, mine, tbl, None, task, data=ROOT / "data")
            assert not b.get("floor_blocked"), f"M-02 誤停：{fname} / {task} -> {b.get('floor_blocked')}"
            assert b.get("primary") is not None, f"M-02 無主路由：{fname} / {task}"


def test_high_risk_floor_hard_stop_headline_never_truncated_and_override(tmp_path: Path) -> None:
    """弱／免費模型池跑高風險職務（orders/architecture/verify）首行即停派、永不截斷、--track 拒追蹤、--override-floor 放行。"""
    # 建一份僅有弱模型的政策副本與個人設定，模擬免費／弱池環境
    weak_pol = json.loads(json.dumps(POL))
    weak_pol["levels"]["high"]["route"] = [{"class": "gemini-fast", "thinking": "xhigh", "note": "弱模型"}]
    weak_pol["levels"]["architecture"]["route"] = [{"class": "codex-luna", "thinking": "high", "note": "最弱模型"}]
    weak_pol["levels"]["verify"]["route"] = [{"class": "claude-sonnet", "thinking": "high", "note": "T3 模型"}]
    weak_mine = {
        "instances": {
            "cl_w": {"driver": "claudeAgent", "classes": ["claude-sonnet"], "owner": "self", "tos_ack": "ok"},
            "ag_w": {"driver": "antigravity", "classes": ["gemini-fast"], "owner": "self", "tos_ack": "ok"},
            "cx_w": {"driver": "codex", "classes": ["codex-luna"], "owner": "self", "tos_ack": "ok"},
        },
        "visibility": "visible",
    }
    tbl = dispatch.resolved(weak_pol, weak_mine, "claude")

    for task, expected_duty in (("orders", "risk-lead"), ("architecture", "architect"), ("verify", "verifier")):
        b = dispatch.brief_pick(weak_pol, weak_mine, tbl, None, task, data=ROOT / "data")
        assert b.get("floor_blocked") and b["floor_blocked"]["duty"] == expected_duty
        assert b["primary"] is None and b["backup"] is None

        # 預設 1,500 B 與極嚴苛 260 B 截斷壓測下，第一行硬停提醒皆完整保留永不被截斷
        txt_full = dispatch.brief_text({**b, "profile": "weak"})
        headline = b["floor_blocked"]["headline"]
        assert txt_full.splitlines()[0] == headline
        assert "【等你決定】" in txt_full.splitlines()[0] and "--override-floor" in txt_full.splitlines()[0]
        assert len(txt_full.encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES

        txt_tight = dispatch.brief_text({**b, "profile": "weak"}, limit=260)
        assert txt_tight.splitlines()[0] == headline

        # --track（write_pending）遇到硬停必須拒寫 pending
        with pytest.raises(SystemExit, match="硬下限停派"):
            dispatch.write_pending(tmp_path / f"st_{task}", b)

        # --override-floor 放行並印出覆寫警告
        b_ov = dispatch.brief_pick(weak_pol, weak_mine, tbl, None, task, override_floor=True, data=ROOT / "data")
        assert not b_ov.get("floor_blocked")
        assert b_ov.get("floor_override") and b_ov["primary"] is not None
        txt_ov = dispatch.brief_text({**b_ov, "profile": "weak"})
        assert "--override-floor" in txt_ov

    # degrade_warn 職務（major-change -> lead，目標 <= T2）：T3 模型不停派但印降級警示
    b_lead = dispatch.brief_pick(weak_pol, weak_mine, tbl, None, "major-change", data=ROOT / "data")
    assert not b_lead.get("floor_blocked") and b_lead["primary"]["class"] == "gemini-fast"
    assert b_lead.get("floor_warning") and "能力降級提醒" in b_lead["floor_warning"]


def test_single_vendor_high_risk_keeps_none_and_prints_deterministic_gate() -> None:
    """單廠牌跑高風險審查維持 source: none（守 dispatch.md:7）並印出確定性驗證閘＋使用者簽核。"""
    cl_only = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self", "tos_ack": "ok"},
        },
        "visibility": "visible",
    }
    tbl = dispatch.resolved(POL, cl_only, "claude")
    b = dispatch.brief_pick(POL, cl_only, tbl, None, "orders", "claude-opus", data=ROOT / "data")
    assert b["review"]["source"] == "none"
    assert b.get("single_vendor_high_risk_gate")
    txt = dispatch.brief_text({**b, "profile": "cl_only"})
    assert "確定性驗證閘" in txt and len(txt.encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES


def test_dynamic_escalation_chain_auto_slug_monotonic_to_stop_without_max_ultra() -> None:
    """P1-5：任意 auto:<slug> 模擬連續失敗，依職務動態升級鏈必於有限步單調收斂至 stop，且絕不碰 max/ultra。"""
    mine = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self", "tos_ack": "ok"},
            "ag_a": {"driver": "antigravity", "classes": ["gemini-carbon", "gemini-pro", "gemini-fast"], "owner": "self", "tos_ack": "ok"},
            "cx_a": {"driver": "codex", "classes": ["codex-astra", "codex-sol"], "owner": "self", "tos_ack": "ok"},
        },
    }
    inv = {
        "instances": {
            "ag_a": {
                "driver": "antigravity",
                "primary_driver": True,
                "models": [
                    {
                        "id": "local/unknown-coder",
                        "filter_status": "keep",
                        "probe_status": "verified",
                        "options": [{"id": "thought_level", "values": ["medium", "high", "xhigh"]}],
                    }
                ],
            }
        }
    }
    for task, start_cls, start_th in (
        ("code-small", "auto:local/unknown-coder", "medium"),
        ("major-change", "auto:vendor-x/new-reasoner", "high"),
        ("orders", "gemini-carbon", "high"),
        ("code-small", "codex-sol", "medium"),
    ):
        chain = routing_compiler.dynamic_escalation_chain(
            POL, mine, task, start_cls, start_th, priors=PRIORS, inventory=inv,
        )
        assert chain["terminated_with_stop"] is True
        assert chain["steps"] and chain["steps"][-1]["to"] == "stop"
        seen: set[tuple[str, str]] = {(start_cls, start_th)}
        cross_count = 0
        for stp in chain["steps"]:
            if stp["reason"] == "cross_vendor_once":
                cross_count += 1
            if isinstance(stp["to"], dict):
                key = (stp["to"]["class"], stp["to"]["thinking"])
                assert key not in seen, f"升級鏈出現循環：{chain}"
                seen.add(key)
                assert stp["to"]["thinking"] not in dispatch.MANUAL_ONLY_THINKING
        assert cross_count <= 1, f"跨家切換不應超過一次：{chain}"


def test_digest_and_dispatch_diff_and_retired_files_absent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """PR-4：model_eval.py 與 model-smoke-suite.yaml 已正式退役；digest 涵蓋全信號且純唯讀；dispatch diff 正常轉呼叫。"""
    assert not (ROOT / "engine" / "scripts" / "model_eval.py").exists()
    assert not (ROOT / "data" / "evals" / "model-smoke-suite.yaml").exists()

    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    st = tmp_path / "st_dig"
    (st / "dispatch").mkdir(parents=True)

    # 放入未驗證 inventory 模型、待簽核 pending-plan.json 與唯讀舊 trials.json
    (st / "dispatch" / "inventory.json").write_text(json.dumps({
        "schema_version": 1,
        "instances": {
            "ag_a": {
                "driver": "antigravity",
                "primary_driver": True,
                "models": [{"id": "new-brand-model", "filter_status": "keep", "probe_status": "listed"}],
            }
        },
    }, ensure_ascii=False), encoding="utf-8")
    (st / "dispatch" / "pending-plan.json").write_text(json.dumps({
        "status": "pending",
        "diffs": [{"label": "執行路由.medium", "before": ["a"], "after": ["b"]}],
    }, ensure_ascii=False), encoding="utf-8")
    tr_file = st / "dispatch" / "trials.json"
    tr_bytes = json.dumps({"schema_version": 1, "models": {"legacy-m": {"status": "discovered"}}}, ensure_ascii=False).encode("utf-8")
    tr_file.write_bytes(tr_bytes)

    res = routing_compiler.digest(st, ROOT / "data", {"thinking_preference": "max_available"}, days=7, now=now)
    kinds = {it["kind"] for it in res["items"]}
    assert {"unverified_models", "pending_plan"} <= kinds
    # 確認舊 trials.json 唯讀零寫改
    assert tr_file.read_bytes() == tr_bytes

    # dispatch.py diff 薄轉呼叫測試（隔離狀態目錄）
    import os
    old_env = os.environ.get("OMNIKIT_STATE_DIR")
    os.environ["OMNIKIT_STATE_DIR"] = str(st)
    try:
        rc = dispatch.main(["diff", "--days", "7", "--json"])
    finally:
        if old_env is None:
            os.environ.pop("OMNIKIT_STATE_DIR", None)
        else:
            os.environ["OMNIKIT_STATE_DIR"] = old_env
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert "items" in parsed and "recent_quota_hits" in parsed


def test_pr3_r2_three_p2_and_two_nits_closed(tmp_path: Path) -> None:
    """收斂 PR-3 R2 全部 3 項 P2（P2-N1/N2/N3）與 2 項 nit。"""
    # 1. P2-N1 + nit-1：stale_days / schema_version 塞 dict/list 與純整數/分數/歐式小數字串全擋
    d1 = tmp_path / "p2n1" / "data"
    (d1 / "routing").mkdir(parents=True)
    (d1 / "routing" / "model-priors.yaml").write_text(
        "schema_version: [0.93, 0.88]\n"
        "stale_days: {gpt-x: 0.93, claude-y: 0.88}\n"
        "models:\n"
        "  m1:\n"
        "    kind: citation\n"
        "    source: models.dev\n"
        "    license: MIT\n"
        "    checked: '2026-12-06'\n"
        "    note: '93'\n"
        "  m2:\n"
        "    kind: citation\n"
        "    source: models.dev\n"
        "    license: MIT\n"
        "    checked: '2026-12-06'\n"
        "    note: '93/100'\n",
        encoding="utf-8",
    )
    errs = validate.check_routing_priors(d1)
    assert any("schema_version" in e and "正整數" in e for e in errs)
    assert any("stale_days" in e and "正整數" in e for e in errs)
    assert any("m1" in e and "數值" in e for e in errs)
    assert any("m2" in e and "數值" in e for e in errs)

    # 2. P2-N2：v1 -> v2 -> rollback(回 v1) -> plan(v3) -> apply(v3) -> rollback 必精準退回 v1（不多退一步回 import-v3）
    t0 = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    st2 = tmp_path / "p2n2"
    mine = dispatch.personal(dispatch.SAMPLE_PROFILE)
    routing_compiler.import_v3(ROOT / "data", st2, POL, mine, now=t0)

    # v1（pin builder=claude-opus）
    routing_compiler.plan(ROOT / "data", st2, POL, {**mine, "pins": {"builder": "claude-opus"}}, now=t0 + timedelta(seconds=1), rows=[])
    routing_compiler.apply(st2, now=t0 + timedelta(seconds=2))
    # v2（pin lead=claude-opus）
    routing_compiler.plan(ROOT / "data", st2, POL, {**mine, "pins": {"lead": "claude-opus"}}, now=t0 + timedelta(seconds=3), rows=[])
    routing_compiler.apply(st2, now=t0 + timedelta(seconds=4))
    # rollback 回 v1
    routing_compiler.rollback(st2, now=t0 + timedelta(seconds=5))
    assert routing_compiler.load_compiled_plan(st2)["source"] == "compiler"
    # v3（pin scout=claude-opus）→ apply → rollback 應精準回到 v1（source == compiler），不誤跳回 import-v3！
    res_v3 = routing_compiler.plan(ROOT / "data", st2, POL, {**mine, "pins": {"scout": "claude-opus"}}, now=t0 + timedelta(seconds=6), rows=[])
    assert res_v3["has_pending"] is True
    routing_compiler.apply(st2, now=t0 + timedelta(seconds=7))
    assert "rolled_back_from" not in routing_compiler.load_compiled_plan(st2)
    routing_compiler.rollback(st2, now=t0 + timedelta(seconds=8))
    restored = routing_compiler.load_compiled_plan(st2)
    assert restored["source"] == "compiler", f"P2-N2 退錯版（多退一步）：{restored.get('source')}"

    # 3. P2-N3：空 state 跑帶 pin 之 plan（base_plan_sha256 == 'absent'），之後才 import_v3，apply 預設必拒盲蓋
    st3 = tmp_path / "p2n3"
    res3 = routing_compiler.plan(ROOT / "data", st3, POL, {**mine, "pins": {"builder": "claude-opus"}}, now=t0, rows=[])
    assert res3["has_pending"] is True
    pdoc = json.loads(routing_compiler.pending_plan_path(st3).read_text(encoding="utf-8"))
    assert pdoc["base_plan_sha256"] == "absent"
    routing_compiler.import_v3(ROOT / "data", st3, POL, mine, now=t0 + timedelta(seconds=1))
    with pytest.raises(ValueError, match="拒絕盲覆蓋"):
        routing_compiler.apply(st3, now=t0 + timedelta(seconds=2))
    ap3 = routing_compiler.apply(st3, now=t0 + timedelta(seconds=3), force=True)
    assert ap3["applied"] is True

    # 4. nit-2：單廠牌僅 Claude 用戶跑零 log plan，不因無 Gemini 實例而重複產出提案
    st4 = tmp_path / "nit2"
    cl_only = {
        "instances": {
            "cl_a": {"driver": "claudeAgent", "classes": ["claude-opus", "claude-sonnet"], "owner": "self", "tos_ack": "ok"},
        }
    }
    routing_compiler.import_v3(ROOT / "data", st4, POL, cl_only, now=t0)
    res4 = routing_compiler.plan(ROOT / "data", st4, POL, cl_only, now=t0 + timedelta(seconds=1), rows=[])
    assert res4["has_pending"] is False and res4["diffs"] == []
