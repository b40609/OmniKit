"""文字規則清債（2026-12-09）把 AGENTS.md 裡「能機器檢查」的條文改成的護欄：
- 每個內建技能資料夾都要被 sync.py 認成 OmniKit 技能（不帶 omnikit- 前綴的要登記在 STANDALONE_OMNIKIT_SKILLS），
  不然 sync 不會建連結，三家都看不到這個技能。
- 常駐共用規則改了內文，baseline.md 的「規則版本：」要跟著換（wiring_audit.scan_rule_version_bump）。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import profiles
import sync
import wiring_audit

SKILLS = ROOT / "engine" / "skills"


def test_every_builtin_skill_is_recognized_by_sync():
    names = sorted(p.parent.name for p in SKILLS.glob("*/SKILL.md"))
    assert names, "engine/skills 底下應該有技能"
    missing = [n for n in names if not sync.is_omnikit_skill(n)]
    assert missing == [], f"這些技能不帶 omnikit- 前綴，要加進 sync.py 的 STANDALONE_OMNIKIT_SKILLS：{missing}"


def test_resident_rule_files_match_profiles_shared_rules():
    assert wiring_audit.RESIDENT_RULE_FILES == tuple(f"data/rules/{n}" for n in profiles.SHARED_RULES)
    assert wiring_audit.RULE_VERSION_FILE == "data/rules/baseline.md"
    lines = (ROOT / wiring_audit.RULE_VERSION_FILE).read_text(encoding="utf-8").splitlines()
    assert sum(1 for ln in lines if wiring_audit.RULE_VERSION_LINE_RE.match(ln)) == 1


BODY = (
    "--- a/data/rules/baseline.md\n+++ b/data/rules/baseline.md\n"
    "@@ -9 +9 @@\n-- 對外發送：寄信、發訊息。\n+- 對外發送：寄信、發訊息、發文。\n"
)
BUMP = "--- a/data/rules/baseline.md\n+++ b/data/rules/baseline.md\n@@ -3 +3 @@\n-規則版本：2026-12-09-1\n+規則版本：2026-12-09-2\n"
OTHER = "--- a/docs/usage.md\n+++ b/docs/usage.md\n@@ -1 +1 @@\n-舊\n+新\n"


def test_rule_body_change_without_version_bump_is_a_problem():
    hits = wiring_audit.scan_rule_version_bump(ROOT, diff_text=BODY)
    assert len(hits) == 1
    assert hits[0]["kind"] == "rule_version_not_bumped"
    assert hits[0]["file"] == "data/rules/baseline.md"


def test_rule_body_change_with_version_bump_passes():
    assert wiring_audit.scan_rule_version_bump(ROOT, diff_text=BODY + BUMP) == []
    assert wiring_audit.scan_rule_version_bump(ROOT, diff_text=BUMP) == []


def test_non_rule_files_and_staged_mode_are_not_checked():
    assert wiring_audit.scan_rule_version_bump(ROOT, diff_text=OTHER) == []
    assert wiring_audit.scan_rule_version_bump(ROOT, diff_text=BODY, staged_only=True) == []


def test_deleting_a_resident_rule_file_counts_as_a_body_change():
    deleted = "--- a/data/rules/dispatch.md\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-# OmniKit 規則：子任務分派\n-- 專案規則另有規定時照專案規則。\n"
    hits = wiring_audit.scan_rule_version_bump(ROOT, diff_text=deleted)
    assert len(hits) == 1
    assert "data/rules/dispatch.md" in hits[0]["detail"]
