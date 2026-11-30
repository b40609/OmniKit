"""工具決定帳（Q4）的 pytest：卡片新欄位的 schema 規則、validate 的處置／status 一致性、真實名冊不回歸、digest 兩段。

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


def test_validate_reports_disposition_status_mismatch(tmp_path: Path):
    data = tmp_path / "data"
    (data / "tools").mkdir(parents=True)
    (data / "tools" / "x.yaml").write_text(
        "id: x\nname: X\nslots: []\nstatus: assess\nreason: r\ndecided_at: '2026-11-30'\n"
        "disposition: dismiss_with_evidence\nadded: '2026-11-04'\n", encoding="utf-8")
    errors, _ = validate.check(data)
    assert any("x.yaml" in e and "dismiss_with_evidence" in e and "assess" in e for e in errors), errors


def test_real_roster_has_no_disposition_errors():
    errors, roster = validate.check(ROOT / "data")
    assert not [e for e in errors if "disposition" in e], errors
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
