"""重構誤刪護欄（數字黑魔法影片 5 對照報告 5.3 節 B、F）：
1. wiring_audit 淨刪測試警告：只警告、不擋；`tests-removed: <理由>`（commit 訊息或 OMNIKIT_TESTS_REMOVED）放行。
2. dispatch brief --desc 含重構類字眼時附 fix commit 檢核表提示（只給提示，不跑 git）。

所有 git 操作都在 pytest 的 tmp_path 裡，並把全域／系統 git 設定導到空檔，不碰真家目錄。
"""
from __future__ import annotations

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

import dispatch
import wiring_audit as wa

POL = dispatch.policy(ROOT / "data")
SAMPLE = dispatch.personal(dispatch.SAMPLE_PROFILE)

# 樣本用拼接寫，避免這份測試檔自己的 diff 被當成刪改測試或假綠燈
DEF = "def " + "test_"
PY_REMOVAL = (
    "diff --git a/tests/test_calc.py b/tests/test_calc.py\n"
    "--- a/tests/test_calc.py\n"
    "+++ b/tests/test_calc.py\n"
    "@@ -10,6 +10,0 @@\n"
    f"-{DEF}zero_is_special():\n"
    "-    assert calc(0) == 1\n"
    "-    assert calc(-0) == 1\n"
    f"-{DEF}plain():\n"
    "-    self.assertEqual(calc(2), 4)\n"
    "@@ -30,0 +24,2 @@\n"
    f"+{DEF}renamed():\n"
    "+    assert calc(2) == 4\n"
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(wa.TESTS_REMOVED_ENV, raising=False)
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)


# ---------- 1. 淨刪測試：純 diff ----------

def test_python_net_removal_is_counted_per_file():
    warns = wa.scan_removed_tests(ROOT, diff_text=PY_REMOVAL, allow_reason="")
    assert len(warns) == 1
    w = warns[0]
    # 刪：2 個 def test_ + 2 個 assert + 1 個 self.assertEqual = 5；增：1 個 def + 1 個 assert = 2
    assert (w["kind"], w["file"], w["net_removed"]) == ("tests_removed", "tests/test_calc.py", 3)
    assert "淨刪 3" in w["detail"] and "tests-removed" in w["detail"]


def test_balanced_rewrite_does_not_warn():
    diff = (
        "--- a/tests/test_x.py\n+++ b/tests/test_x.py\n"
        f"-{DEF}a():\n-    assert f(1)\n"
        f"+{DEF}a():\n+    assert f(1) == True\n"
    )
    assert wa.scan_removed_tests(ROOT, diff_text=diff, allow_reason="") == []


def test_js_ts_items_and_regex_test_is_not_a_test():
    diff = (
        "--- a/src/app.test.ts\n+++ b/src/app.test.ts\n"
        "-  it('handles empty input', () => {\n"
        "-    expect(parse('')).toEqual([]);\n"
        "-  });\n"
        "-  test('null', () => expect(parse(null)).toBe(null));\n"
        "--- a/src/util.js\n+++ b/src/util.js\n"
        "-  if (/^\\d+$/.test(s)) return submit(s);\n"
        "+  return submit(s);\n"
    )
    warns = wa.scan_removed_tests(ROOT, diff_text=diff, allow_reason="")
    assert [(w["file"], w["net_removed"]) for w in warns] == [("src/app.test.ts", 4)]


def test_deleted_file_uses_minus_header_and_markdown_or_comments_are_ignored():
    diff = (
        "diff --git a/tests/test_old.py b/tests/test_old.py\n"
        "deleted file mode 100644\n"
        "--- a/tests/test_old.py\n"
        "+++ /dev/null\n"
        f"-{DEF}legacy():\n"
        "-    assert legacy() is None\n"
        "-    # assert 這行是註解，不算\n"
        "--- a/docs/guide.md\n+++ b/docs/guide.md\n"
        f"-{DEF}in_markdown():\n"
        "-    assert True\n"
    )
    warns = wa.scan_removed_tests(ROOT, diff_text=diff, allow_reason="")
    assert [(w["file"], w["net_removed"]) for w in warns] == [("tests/test_old.py", 2)]


def test_allow_reason_and_env_var_suppress_warning(monkeypatch):
    assert wa.scan_removed_tests(ROOT, diff_text=PY_REMOVAL, allow_reason="功能退役") == []
    monkeypatch.setenv(wa.TESTS_REMOVED_ENV, "整個模組退役")
    assert wa.scan_removed_tests(ROOT, diff_text=PY_REMOVAL) == []


def test_tests_removed_marker_regex_needs_a_reason():
    assert wa.TESTS_REMOVED_RE.search("refactor: x\n\ntests-removed: 舊 API 退役\n").group(1) == "舊 API 退役"
    assert wa.TESTS_REMOVED_RE.search("tests-removed:   \n") is None


# ---------- 1b. 淨刪測試：真 git repo（commit 後掃 HEAD~1..HEAD），只警告不擋 ----------

def _git(repo: Path, *args: str) -> None:
    # core.longpaths：CI 的 Windows 作業刻意把暫存目錄放在超長、含空白與中文的路徑下
    subprocess.run(["git", "-C", str(repo), "-c", "core.longpaths=true", "-c", "user.name=t",
                    "-c", "user.email=t@example.invalid", *args], check=True, capture_output=True)


@pytest.fixture
def git_repo(monkeypatch):
    """repo 建在系統 TEMP 下的短目錄（同 test_cockpit 的 short_tmp）：pytest 的 tmp_path 多層前綴加上 windows CI
    刻意拉長的中文空白路徑會超過 260 字元，Git for Windows 連 core.longpaths 都寫不進 .git/config。"""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    with tempfile.TemporaryDirectory(prefix="rt") as d:
        repo = Path(d) / "p"
        repo.mkdir()
        subprocess.run(["git", "-c", "core.longpaths=true", "init", "-q", "-b", "main", str(repo)],
                       check=True, capture_output=True)
        yield _seed_repo(repo)


def _seed_repo(repo: Path) -> Path:
    (repo / "test_core.py").write_text(
        f"{DEF}normal():\n    assert f(1) == 1\n\n{DEF}corner_case():\n    assert f(0) == 99\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "c1")
    return repo


def _commit_removal(repo: Path, message: str) -> None:
    (repo / "test_core.py").write_text(f"{DEF}normal():\n    assert f(1) == 1\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", message)


def test_committed_removal_warns_but_does_not_fail(git_repo, capsys):
    _commit_removal(git_repo, "refactor: 清理 test_core")
    res = wa.audit_user_project(git_repo)
    assert res["ok"] is True and res["problems"] == []          # 不擋：不進 problems、不改 ok
    assert [(w["file"], w["net_removed"]) for w in res["warnings"]] == [("test_core.py", 2)]
    rc = wa.main(["--project", str(git_repo)])
    out = capsys.readouterr().out
    assert rc == 0                                                # exit code 語意不變
    assert "警告 1 項" in out and "[test_core.py]" in out and "淨刪 2" in out


def test_commit_message_tests_removed_allows(git_repo):
    _commit_removal(git_repo, "refactor: 清理 test_core\n\ntests-removed: corner case 已由上游保證")
    res = wa.audit_user_project(git_repo)
    assert res["ok"] is True and res["warnings"] == []


def test_uncommitted_removal_warns_and_env_allows(git_repo, monkeypatch):
    (git_repo / "test_core.py").write_text(f"{DEF}normal():\n    assert f(1) == 1\n", encoding="utf-8")
    assert [w["net_removed"] for w in wa.scan_removed_tests(git_repo)] == [2]
    monkeypatch.setenv(wa.TESTS_REMOVED_ENV, "退役")
    assert wa.scan_removed_tests(git_repo) == []


# ---------- 2. dispatch brief：重構類任務附 fix 清單提示 ----------

@pytest.mark.parametrize("desc", ["重構 dispatch.py 的 brief", "照舊版重寫解析器", "Refactor the parser", "rewrite auth flow"])
def test_refactor_keywords_trigger_checklist(desc):
    hint = dispatch.refactor_checklist(desc)
    assert hint and 'git log --format="%h %s" -- <要改的檔>' in hint and "fix／修" in hint and "逐條確認" in hint


@pytest.mark.parametrize("desc", ["", None, "修 OmniKeep 摘要 bug", "新增 brief 的 --desc 參數"])
def test_non_refactor_desc_has_no_checklist(desc):
    assert dispatch.refactor_checklist(desc) is None


def test_brief_text_includes_checklist_only_when_set():
    table = dispatch.resolved(POL, SAMPLE, "claude")
    b = dispatch.brief_pick(POL, SAMPLE, table, None, "major-change")
    plain = dispatch.brief_text({**b, "profile": "sample"})
    with_hint = dispatch.brief_text({**b, "profile": "sample",
                                     "refactor_checklist": dispatch.refactor_checklist("重構 X")})
    assert "重構檢核" not in plain
    assert dispatch.REFACTOR_CHECKLIST_HINT in with_hint and "log：" in with_hint


def test_brief_cap_still_holds_with_checklist_for_every_task_and_author():
    """提示是必要行：加上後每個任務 × 作者 × 追蹤組合都不能超過 1,500 bytes，提示與 log 行都要完整。"""
    table = dispatch.resolved(POL, SAMPLE, "claude")
    hint = dispatch.refactor_checklist("refactor")
    worst = 0
    for task in POL["tasks"]:
        for author in [None, *POL["model_classes"]]:
            b = dispatch.brief_pick(POL, SAMPLE, table, None, task, author)
            for bid in (None, "b20261129-080000-abcdef"):
                text = dispatch.brief_text({**b, "profile": "sample", "brief_id": bid, "refactor_checklist": hint})
                worst = max(worst, len(text.encode("utf-8")))
                assert hint in text and "--verdict <pass|fail|partial|skipped>" in text
    assert worst <= dispatch.BRIEF_MAX_BYTES, worst


def test_brief_cli_desc_flag(monkeypatch, capsys, tmp_path):
    """CLI 接線：--desc 進 brief 的輸出；context 與 live_view 換成範例 profile，不讀真家目錄的額度與狀態。"""
    state = tmp_path / "state"
    monkeypatch.setattr(dispatch, "context", lambda **_: (ROOT / "data", state, "sample", dispatch.SAMPLE_PROFILE))
    monkeypatch.setattr(dispatch, "live_view", lambda pol, mine, *_: {
        "table": dispatch.resolved(pol, mine, "claude"), "burn": None})
    capsys.readouterr()
    assert dispatch.main(["brief", "--task", "major-change", "--desc", "重構 wiring_audit"]) == 0
    assert dispatch.REFACTOR_CHECKLIST_HINT in capsys.readouterr().out
    assert dispatch.main(["brief", "--task", "major-change", "--desc", "加一個新參數"]) == 0
    assert "重構檢核" not in capsys.readouterr().out
    assert not state.exists()                                     # 沒加 --track 不寫任何檔
