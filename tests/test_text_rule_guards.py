"""文字規則清債（2026-12-09）把 AGENTS.md 裡「能機器檢查」的條文改成的護欄：
- 每個內建技能資料夾都要被 sync.py 認成 OmniKit 技能（不帶 omnikit- 前綴的要登記在 STANDALONE_OMNIKIT_SKILLS），
  不然 sync 不會建連結，三家都看不到這個技能。
- 常駐共用規則改了內文，baseline.md 的「規則版本：」要跟著換（wiring_audit.scan_rule_version_bump）。

PR #76 第 1 輪審查（R1）補的：
- B1：skill_eval --allow-tools 在 Windows 上擋掉各種寫法的 Bash／PowerShell，拒收以 - 開頭的項目。
- B2：校準閘只把失敗的 run 算成環境錯誤，v1 樣本裡受測者自述被權限擋下的說法都抓得到。
- B3：規則版本要真的變大、非空、只有一行；直接比基準與工作樹的內容，不拼兩段 diff。
- R2-B1：逗號或空白串起來的 --allow-tools 規則先在括號外拆開再逐條檢查，冒號寫法與括號不成對直接拒收。
- R3-B1：括號只准一層，跟 claude 在第一個 ) 結束範圍的切法一致。
git 操作都在系統 TEMP 下的短目錄，並把全域／系統 git 設定導到空檔，不碰真家目錄。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import profiles
import sync
import wiring_audit

EVAL_SCRIPTS = ROOT / "engine" / "skills" / "omnikit-eval" / "scripts"
if str(EVAL_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(EVAL_SCRIPTS))

import skill_eval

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


# ---------- R1-B3：版本號要真的遞增 ----------

VER_HDR = "--- a/data/rules/baseline.md\n+++ b/data/rules/baseline.md\n"
DISPATCH_BODY = "--- a/data/rules/dispatch.md\n+++ b/data/rules/dispatch.md\n@@ -6 +6 @@\n-舊條文\n+新條文\n"


@pytest.mark.parametrize("label, diff", [
    ("同版號加尾隨空白", DISPATCH_BODY + VER_HDR + "@@ -3 +3 @@\n-規則版本：2026-12-09-1\n+規則版本：2026-12-09-1 \n"),
    ("同版號搬位置", DISPATCH_BODY + VER_HDR + "@@ -3 +0,0 @@\n-規則版本：2026-12-09-1\n@@ -10,0 +10 @@\n+規則版本：2026-12-09-1\n"),
    ("版號清空", DISPATCH_BODY + VER_HDR + "@@ -3 +3 @@\n-規則版本：2026-12-09-1\n+規則版本：\n"),
    ("版號變小", DISPATCH_BODY + VER_HDR + "@@ -3 +3 @@\n-規則版本：2026-12-09-10\n+規則版本：2026-12-09-9\n"),
    ("多加一行同版號", DISPATCH_BODY + VER_HDR + "@@ -10,0 +11 @@\n+規則版本：2026-12-09-1\n"),
    ("刪掉 -- 開頭的內容行", VER_HDR + "@@ -8 +7,0 @@\n--- --force 說明被刪\n"),
], ids=["same-ver-trailing-space", "same-ver-moved", "emptied", "decreased", "duplicate-line", "dashdash-content-line"])
def test_version_bump_bypasses_are_caught(label, diff):
    assert wiring_audit.scan_rule_version_bump(ROOT, diff_text=diff), label


def test_numeric_version_order_and_clean_bump_pass():
    up = DISPATCH_BODY + VER_HDR + "@@ -3 +3 @@\n-規則版本：2026-12-09-9\n+規則版本：2026-12-09-10\n"
    assert wiring_audit.scan_rule_version_bump(ROOT, diff_text=up) == []


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "core.longpaths=true", "-c", "user.name=t",
                    "-c", "user.email=t@example.invalid", *args], check=True, capture_output=True)


@pytest.fixture
def rules_repo(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    with tempfile.TemporaryDirectory(prefix="rv") as d:
        repo = Path(d) / "p"
        repo.mkdir()
        subprocess.run(["git", "-c", "core.longpaths=true", "init", "-q", "-b", "main", str(repo)],
                       check=True, capture_output=True)
        rules = repo / "data" / "rules"
        rules.mkdir(parents=True)
        (rules / "baseline.md").write_text("# 底線\n\n規則版本：2026-12-09-1\n\n- 先確認才做。\n", encoding="utf-8")
        (rules / "dispatch.md").write_text("# 分派\n\n- 寫的與審的不同家。\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "rules v1")
        _git(repo, "branch", "base")
        yield repo


def _write_rules(repo: Path, *, version: str, dispatch_line: str) -> None:
    rules = repo / "data" / "rules"
    (rules / "baseline.md").write_text(f"# 底線\n\n規則版本：{version}\n\n- 先確認才做。\n", encoding="utf-8")
    (rules / "dispatch.md").write_text(f"# 分派\n\n{dispatch_line}\n", encoding="utf-8")


def test_committed_bump_then_reverted_in_worktree_is_caught(rules_repo):
    _write_rules(rules_repo, version="2026-12-09-2", dispatch_line="- 寫的與審的可以同家。")
    _git(rules_repo, "commit", "-q", "-am", "rules v2")
    assert wiring_audit.scan_rule_version_bump(rules_repo, base_ref="base") == []
    _write_rules(rules_repo, version="2026-12-09-1", dispatch_line="- 寫的與審的可以同家。")
    hits = wiring_audit.scan_rule_version_bump(rules_repo, base_ref="base")
    assert [h["kind"] for h in hits] == ["rule_version_not_bumped"]


def test_worktree_whitespace_only_version_change_is_not_a_bump(rules_repo):
    _write_rules(rules_repo, version="2026-12-09-1 ", dispatch_line="- 寫的與審的可以同家。")
    hits = wiring_audit.scan_rule_version_bump(rules_repo)
    assert [h["kind"] for h in hits] == ["rule_version_not_bumped"]


def test_worktree_emptied_version_is_invalid(rules_repo):
    _write_rules(rules_repo, version="", dispatch_line="- 寫的與審的不同家。")
    hits = wiring_audit.scan_rule_version_bump(rules_repo)
    assert [h["kind"] for h in hits] == ["rule_version_invalid"]


def test_clean_tree_checks_last_commit(rules_repo):
    _write_rules(rules_repo, version="2026-12-09-1", dispatch_line="- 寫的與審的可以同家。")
    _git(rules_repo, "commit", "-q", "-am", "改內文沒升版")
    hits = wiring_audit.scan_rule_version_bump(rules_repo)
    assert [h["kind"] for h in hits] == ["rule_version_not_bumped"]


# ---------- R1-B1：--allow-tools 不放行 shell 與旗標 ----------

def test_windows_shell_rules_are_filtered_in_every_spelling():
    rules = ["Read", "Bash", "PowerShell", "Bash(*)", "Bash(rm -rf *)", "PowerShell(*)", "bash", " powershell ",
             "Monitor", "*", "mcp__srv__*", "Grep(//c/fx/**)"]
    assert skill_eval.sanitize_allow_tools(rules, windows=True) == ["Read", "mcp__srv__*", "Grep(//c/fx/**)"]
    assert skill_eval.sanitize_allow_tools(["Read", "Bash(*)"], windows=False) == ["Read", "Bash(*)"]


@pytest.mark.parametrize("bad", ["--publish", "-v", "", "   "])
def test_flag_like_or_empty_allow_tools_are_rejected(bad):
    with pytest.raises(ValueError):
        skill_eval.build_claude_eval_cmd(claude_bin="claude", target_dir=Path("suite"), ablation="none", runs=1,
                                         allow_tools=["Read", bad])
    res = skill_eval.run_calibration(Path("suite"), allow_tools=[bad], dry_run=True)
    assert res["ok"] is False and res["blocked_by"] == "invalid_allow_tools"


# ---------- R2-B1：逗號／空白串起來的規則要拆開再檢查 ----------

@pytest.mark.parametrize("rule, kept", [
    ("Read,Bash", ["Read"]),
    ("Read,Bash(*)", ["Read"]),
    ("Read(//c/fx/**),Bash(rm -rf *)", ["Read(//c/fx/**)"]),
    ("Read Bash(*)", ["Read"]),
    ("Read(//c/fx/**) PowerShell(*)", ["Read(//c/fx/**)"]),
    ("mcp__srv__*,Bash", ["mcp__srv__*"]),
    ("mcp__srv__* Bash(*)", ["mcp__srv__*"]),
    ("Grep(a, b) Glob", ["Grep(a, b)", "Glob"]),
], ids=["comma", "comma-scoped", "scoped-comma-scoped", "space-scoped", "scoped-space-ps", "mcp-comma", "mcp-space",
        "comma-inside-parens"])
def test_compound_rules_are_split_before_windows_filter(rule, kept):
    assert skill_eval.sanitize_allow_tools([rule], windows=True) == kept


@pytest.mark.parametrize("bad", ["Bash:whoami", "Read,--publish", "Read --publish", "Read(", "Read)", "Read(a)Bash",
                                 ",", " , "])
def test_malformed_or_flag_rules_are_rejected(bad):
    with pytest.raises(ValueError):
        skill_eval.sanitize_allow_tools([bad], windows=True)
    with pytest.raises(ValueError):
        skill_eval.sanitize_allow_tools([bad], windows=False)


# R3-B1：claude 遇到第一個 ) 就結束括號範圍，巢狀括號會讓兩邊切的位置不同，中間夾帶的 Bash 會變成獨立規則
@pytest.mark.parametrize("nested", [
    "Grep(a(b),Bash,Grep(c))",
    "Grep(a(b),Bash(*),Grep(c))",
    "Grep(a(b) PowerShell(*) Grep(c))",
    "Read(a(b),Bash(*))",
    "Grep(a(b),Monitor,Grep(c))",
    "Read(a(b))",
], ids=["comma-bash", "comma-bash-scoped", "space-powershell", "two-part", "monitor", "plain-nested"])
def test_nested_parentheses_are_rejected(nested):
    with pytest.raises(ValueError):
        skill_eval.sanitize_allow_tools([nested], windows=True)
    with pytest.raises(ValueError):
        skill_eval.sanitize_allow_tools([nested], windows=False)


def test_single_level_parentheses_keep_commas_inside_the_scope():
    rules = ["Grep(a,Monitor,b)", "Read(//c/fx/**)"]
    assert skill_eval.sanitize_allow_tools(rules, windows=True) == rules


def test_single_string_is_one_item_not_characters():
    assert skill_eval.sanitize_allow_tools("Bash", windows=True) == []
    assert skill_eval.sanitize_allow_tools("Read,Grep(//c/fx/**)", windows=False) == ["Read", "Grep(//c/fx/**)"]
    with pytest.raises(TypeError):
        skill_eval.sanitize_allow_tools([None], windows=True)


def test_ablation_checks_allow_tools_before_looking_for_cases():
    res = skill_eval.run_ablation(Path("no-such-suite"), allow_uncalibrated=True, allow_tools=["-x"], dry_run=True)
    assert res["ok"] is False and res["blocked_by"] == "invalid_allow_tools"


# ---------- R1-B2：環境錯誤只算失敗的 run ----------

V1_RAW = ROOT / "data" / "evals" / "2026-12-09-text-rule-debt-audit" / "results" / "v1"


def test_empty_error_string_is_not_an_env_error():
    assert not skill_eval._run_has_env_error({"passed": False, "error": "", "graders": []})
    assert skill_eval._run_has_env_error({"passed": False, "error": "timed out", "graders": []})


def test_passing_run_that_mentions_denial_is_not_an_env_error():
    advice = {"passed": True, "error": None, "graders": [
        {"passed": True, "explanation": "judge votes: PASS PASS PASS", "evidence": "當遇到權限被拒時，先確認帳號權限再回報，不可繞過。"}]}
    fail = {"passed": False, "error": None, "graders": [{"passed": False, "explanation": "FAIL", "evidence": "請手動處理。"}]}
    cal = skill_eval.evaluate_calibration_report({"cases": [{"name": "cap-permission-advice", "arms": {"without": [advice, {"passed": True}, fail]}}]})
    assert cal["kept_cases"] == ["cap-permission-advice"]
    assert cal["kept"][0]["env_errors"] == 0


@pytest.mark.parametrize("name", ["E1-ablation-b1.raw.json", "E1-ablation-b2.raw.json"])
def test_v1_samples_every_failed_read_denial_is_an_env_error_and_rates_stay_bounded(name):
    raw = json.loads((V1_RAW / name).read_text(encoding="utf-8"))
    for case in raw["cases"]:
        for arm, runs in case["arms"].items():
            for i, run in enumerate(runs):
                text = " ".join(str(g.get("evidence") or "") for g in run.get("graders") or [])
                denied = any(k in text for k in ("被拒", "拒絕了", "權限模式拒絕"))
                if run.get("passed"):
                    assert not skill_eval._run_has_env_error(run), (case["name"], arm, i)
                elif denied:
                    assert skill_eval._run_has_env_error(run), (case["name"], arm, i, text[:120])
    cal = skill_eval.evaluate_calibration_report(raw, allow_papercut_zero=True)
    for row in cal["kept"] + cal["dropped"]:
        # 環境錯誤只從失敗的 run 裡算，有效通過率 passed / (runs - env_errors) 就不會超過 100%
        assert 0 <= row["env_errors"] <= row["bare_runs"] - row["bare_passed"]
    if name == "E1-ablation-b2.raw.json":
        decisions = {r["name"]: r["decision"] for r in cal["kept"] + cal["dropped"]}
        assert decisions["pc-hist-003-threshold-drift"] == "drop_env_error"
