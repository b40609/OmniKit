"""工具決定帳（Q4）的 pytest：卡片新欄位的 schema 規則、validate 的處置／status 一致性（只提醒）、真實名冊不回歸、digest 兩段，
以及 11-30 審查修正的回歸測試（record_decision 改寫舊處置、id 不一致不寫檔、雙卡寫入回滾、改判清欄位、壞日期、排序）。

dispositions.py 本身的套用邏輯在它的 --selftest；這裡補 schema 與 validate、digest 的接點。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import dispositions
import validate

ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}
BASE = {"id": "demo-tool", "name": "Demo", "slots": [], "status": "pending", "added": "2026-11-04"}


def schema_msgs(doc):
    return [e.message for e in validate.validator("tool.schema.json").iter_errors(doc)]


def test_schema_accepts_old_cards_without_new_fields():
    assert schema_msgs(BASE) == []
    assert schema_msgs({**BASE, "pending_since": "2026-11-20"}) == []


@pytest.mark.parametrize("doc, needle", [
    ({**BASE, "status": "assess", "reason": "r", "decided_at": "2026-11-30", "disposition": "watch_with_trigger"},
     "recheck_on"),
    ({**BASE, "status": "rejected", "reason": "r", "decided_at": "2026-11-30", "disposition": "steal_pattern"},
     "pattern_taken"),
    ({**BASE, "disposition": "keep"}, "keep"),
    ({**BASE, "pending_since": "2026/11/20"}, "2026/11/20"),
    ({**BASE, "recheck_on": "下週"}, "下週"),
])
def test_schema_rejects_bad_disposition_fields(doc, needle):
    msgs = schema_msgs(doc)
    assert msgs and any(needle in m for m in msgs), msgs


def test_schema_watch_with_recheck_on_is_valid():
    doc = {**BASE, "status": "assess", "reason": "等 v2", "decided_at": "2026-11-30",
           "disposition": "watch_with_trigger", "recheck_on": "2027-01-15", "recheck_when": "發佈 v2.0"}
    assert schema_msgs(doc) == []


def test_schema_enum_matches_dispositions_table():
    import json
    schema = json.loads((ROOT / "engine" / "schema" / "tool.schema.json").read_text(encoding="utf-8"))
    assert set(schema["properties"]["disposition"]["enum"]) == set(dispositions.DISPOSITIONS)


def test_real_roster_has_no_disposition_errors():
    errors, roster = validate.check(ROOT / "data")
    assert not [e for e in errors if "disposition" in e], errors
    assert roster["disposition_warnings"] == []
    # 舊卡不回頭補 pending_since：起算日都推得出來
    pend = [t for t in roster["tools"].values() if t["status"] == "pending"]
    assert all(dispositions.pending_since(t) for t in pend)


def test_apply_written_card_reloads_valid(tmp_path: Path):
    """套用後寫回的卡，用 validate 的讀法讀回來仍過 schema 與一致性檢查，到改判日會被列出。"""
    path = tmp_path / "demo-tool.yaml"
    out = dispositions.apply({**BASE}, "watch_with_trigger", reason="等 Windows 版", today="2026-11-30",
                             recheck_on="2027-01-31", recheck_when="發佈 Windows 原生版")
    dispositions.write_card(path, out["demo-tool"])
    doc = validate.load_yaml(path)
    assert schema_msgs(doc) == [] and dispositions.card_problems(doc) == []
    assert doc["added"] == "2026-11-04" and doc["recheck_on"] == "2027-01-31"
    assert dispositions.due_rechecks([doc], "2027-01-30") == []
    assert dispositions.due_rechecks([doc], "2027-01-31")[0]["id"] == "demo-tool"


def test_digest_prints_ledger_sections():
    r = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "engine" / "skills" / "omnikit-eval" / "scripts" / "digest.py"),
                        "--today", "2026-11-30", "--no-usage"],
                       capture_output=True, text=True, encoding="utf-8", env=ENV, cwd=ROOT, check=False)
    assert r.returncode == 0, r.stderr
    assert "## 改判日到期" in r.stdout and "## pending 超過 14 天" in r.stdout
    _, roster = validate.check(ROOT / "data")
    stale = dispositions.stale_pending(roster["tools"].values(), "2026-11-30")
    if stale:
        assert f"- 共 {len(stale)} 張" in r.stdout
        assert r.stdout.count("  - 處置：[ ] adopt_or_integrate") == min(10, len(stale))


def test_dispositions_selftest_passes():
    r = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "dispositions.py"), "--selftest"],
                       capture_output=True, text=True, encoding="utf-8", env=ENV, cwd=ROOT, check=False)
    assert r.returncode == 0, r.stdout + r.stderr


# ---------------------------------------------------------------- 審查修正（11-30）的回歸測試

EVAL_SCRIPTS = ROOT / "engine" / "skills" / "omnikit-eval" / "scripts"


def _record_decision_module():
    if str(EVAL_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(EVAL_SCRIPTS))
    import record_decision
    return record_decision


LEGACY_WATCH = (
    "id: legacy-watch\nname: Legacy Watch\nslots: []\nstatus: assess\nreason: 等 v2\n"
    "decided_at: '2026-11-01'\ndisposition: watch_with_trigger\nrecheck_on: '2027-01-15'\n"
    "recheck_when: 發佈 v2.0\nadded: '2026-10-01'\n"
)
LEGACY_STEAL = (
    "id: legacy-steal\nname: Legacy Steal\nslots: []\nstatus: rejected\nreason: 只借模式\n"
    "decided_at: '2026-11-01'\ndisposition: steal_pattern\npattern_taken: ref 選取 -> x.py\nadded: '2026-10-01'\n"
)


@pytest.mark.parametrize("decision, tool_id, card_text, want_status, want_disp", [
    ("reject", "legacy-watch", LEGACY_WATCH, "rejected", "dismiss_with_evidence"),
    ("on_demand", "legacy-steal", LEGACY_STEAL, "on_demand", "adopt_or_integrate"),
])
def test_record_decision_rewrites_legacy_disposition(tmp_path: Path, decision, tool_id, card_text, want_status, want_disp):
    """沿用帶舊處置的卡：寫回後 disposition 要跟新 status 一致、舊處置欄位清掉，名冊仍過驗證。"""
    import shutil
    rd = _record_decision_module()
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data", data)
    (data / "tools" / f"{tool_id}.yaml").write_text(card_text, encoding="utf-8")
    res = rd.record_decision({"schema_version": "1.0", "tool_id": tool_id, "decision": decision,
                              "decision_note": "回歸測試", "decided_at": "2026-11-30"},
                             data_dir=data, state_dir=tmp_path / "state")
    assert res["status"] == "ok", res
    card = validate.load_yaml(data / "tools" / f"{tool_id}.yaml")
    assert card["status"] == want_status and card["disposition"] == want_disp
    for k in ("recheck_on", "recheck_when", "pending_since", "pattern_taken"):
        assert k not in card, k
    assert dispositions.card_problems(card) == []
    errors, roster = validate.check(data, state=tmp_path / "state")
    assert errors == [], errors
    assert not [w for w in roster.get("disposition_warnings", []) if tool_id in w]


def test_validate_mismatch_is_warning_not_error(tmp_path: Path):
    """處置／status 不一致：validate 只提醒（不擋 CI），apply() 用的 card_problems 仍報出。"""
    data = tmp_path / "data"
    (data / "tools").mkdir(parents=True)
    (data / "tools" / "x.yaml").write_text(
        "id: x\nname: X\nslots: []\nstatus: assess\nreason: r\ndecided_at: '2026-11-30'\n"
        "disposition: dismiss_with_evidence\nadded: '2026-11-04'\n", encoding="utf-8")
    errors, roster = validate.check(data)
    assert not [e for e in errors if "dismiss_with_evidence" in e], errors
    assert any("x.yaml" in w and "dismiss_with_evidence" in w and "assess" in w
               for w in roster["disposition_warnings"]), roster["disposition_warnings"]
    assert dispositions.card_problems(validate.load_yaml(data / "tools" / "x.yaml"))


def _apply_args(data, **kw):
    import argparse
    base = {"data": data, "id": "demo-tool", "disposition": "dismiss_with_evidence", "reason": "證據",
            "today": "2026-11-30", "recheck_on": None, "recheck_when": None, "pattern_taken": None,
            "incumbent": None, "trigger_when": None, "write": True}
    return argparse.Namespace(**{**base, **kw})


def _snap(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(folder.iterdir())}


def _two_cards(tools: Path):
    tools.mkdir(parents=True)
    dispositions.write_card(tools / "demo-tool.yaml", {**BASE, "slots": ["browser"]})
    dispositions.write_card(tools / "old-tool.yaml", {**BASE, "id": "old-tool", "slots": ["browser"], "status": "default",
                                                      "reason": "r", "decided_at": "2026-10-01"})


@pytest.mark.parametrize("which", ["card", "incumbent"])
def test_cmd_apply_rejects_id_mismatch_without_writing(tmp_path: Path, which):
    tools = tmp_path / "data" / "tools"
    _two_cards(tools)
    victim = "demo-tool" if which == "card" else "old-tool"
    text = (tools / f"{victim}.yaml").read_text(encoding="utf-8").replace(f"id: {victim}", "id: someone-else")
    (tools / f"{victim}.yaml").write_text(text, encoding="utf-8")
    before = _snap(tools)
    kw = {"disposition": "replace_or_retire", "incumbent": "old-tool", "reason": "新版更輕"} if which == "incumbent" else {}
    rc = dispositions.cmd_apply(_apply_args(tmp_path / "data", **kw))
    assert rc == 2
    assert _snap(tools) == before


def test_cmd_apply_rolls_back_when_second_write_fails(tmp_path: Path, monkeypatch):
    tools = tmp_path / "data" / "tools"
    _two_cards(tools)
    before = _snap(tools)
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("模擬第二張卡寫入失敗")
        return real_replace(src, dst)

    monkeypatch.setattr(dispositions.os, "replace", flaky_replace)
    try:
        rc = dispositions.cmd_apply(_apply_args(tmp_path / "data", disposition="replace_or_retire",
                                                incumbent="old-tool", reason="新版更輕"))
    finally:
        monkeypatch.setattr(dispositions.os, "replace", real_replace)
    assert rc != 0
    assert _snap(tools) == before  # 沒有「現任已退役、挑戰者沒進試用」的半套狀態，也沒有殘留 .tmp


def test_redecide_clears_previous_disposition_fields():
    watched = dispositions.apply({**BASE}, "watch_with_trigger", reason="等 v2", today="2026-11-30",
                                 recheck_on="2027-01-15", recheck_when="v2")["demo-tool"]
    dismissed = dispositions.apply(watched, "dismiss_with_evidence", reason="v2 也不支援 Windows",
                                   today="2026-12-01")["demo-tool"]
    for k in ("recheck_on", "recheck_when"):
        assert k not in dismissed, k
    assert dispositions.due_rechecks([dismissed], "2027-02-01") == []
    stolen = dispositions.apply({**BASE}, "steal_pattern", reason="r", today="2026-11-30", pattern_taken="p")["demo-tool"]
    adopted = dispositions.apply({**stolen, "slots": ["browser"]}, "adopt_or_integrate", reason="r",
                                 today="2026-12-01", trigger_when="要截圖時")["demo-tool"]
    assert "pattern_taken" not in adopted and "trial_until" not in adopted
    retried = dispositions.apply(adopted, "adopt_or_integrate", reason="r", today="2026-12-02")["demo-tool"]
    assert "trigger_when" not in retried and retried["status"] == "trial"


def test_due_rechecks_skips_rejected_and_retired():
    rows = [{**BASE, "id": s, "status": s, "recheck_on": "2026-11-01"} for s in ("assess", "rejected", "retired")]
    assert [r["id"] for r in dispositions.due_rechecks(rows, "2026-11-30")] == ["assess"]


def test_impossible_dates_are_errors_and_pending_falls_back_to_added(tmp_path: Path):
    bad = {**BASE, "pending_since": "2026-02-30"}
    assert any("pending_since" in p and "2026-02-30" in p for p in dispositions.card_problems(bad))
    assert any("recheck_on" in p for p in dispositions.card_problems({**BASE, "recheck_on": "2026-13-01"}))
    assert dispositions.pending_since(bad) == "2026-11-04"
    rows = dispositions.stale_pending([bad], "2026-11-30")
    assert rows and rows[0]["source"] == "added" and rows[0]["age"] == 26
    data = tmp_path / "data"
    (data / "tools").mkdir(parents=True)
    (data / "tools" / "demo-tool.yaml").write_text(
        "id: demo-tool\nname: Demo\nslots: []\nstatus: pending\nadded: '2026-11-04'\npending_since: '2026-02-30'\n",
        encoding="utf-8")
    errors, _ = validate.check(data)
    assert any("demo-tool.yaml" in e and "2026-02-30" in e for e in errors), errors


def test_stale_pending_full_order_oldest_first():
    tools = [
        {**BASE, "id": "c", "added": "2026-11-01"},
        {**BASE, "id": "a", "added": "2026-10-01"},
        {**BASE, "id": "b2", "added": "2026-10-15"},
        {**BASE, "id": "b1", "added": "2026-10-15"},
        {**BASE, "id": "z", "added": "2026-09-01", "pending_since": "2026-11-10"},
        {**BASE, "id": "fresh", "added": "2026-11-29"},
    ]
    rows = dispositions.stale_pending(tools, "2026-11-30")
    assert [r["id"] for r in rows] == ["a", "b1", "b2", "c", "z"]
    assert [r["age"] for r in rows] == [60, 46, 46, 29, 20]
