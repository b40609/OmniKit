"""v1.0 封板前唯讀稽核 6 項確定問題（B9-1～B9-6）隔離回歸測試集。

全程於 tmp_path 沙盒與 127.0.0.1:0 臨時埠執行，零觸碰真家目錄與正式服務埠。
"""
from __future__ import annotations

import ast
import http.client
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.cockpit import collector, server

SCRIPTS_DIR = REPO_ROOT / "engine" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import homes
import mem_gate
import mem_hook
import omnikit_mem
import statedir
import sync
import t3_watch
import wiring_audit


def _load_module_by_path(mod_name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(mod_name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _short_git_parent(tmp_path: Path) -> str | None:
    """Windows 下 Git for Windows `-C <repo>` 受 Win32 chdir MAX_PATH 限制；當 pytest tmp_path 超過 160 字元時改於較短暫存基底建 repo。"""
    import tempfile

    candidates = [
        Path(tempfile.gettempdir()),
        Path(os.environ.get("LOCALAPPDATA") or "") / "Temp",
        Path(os.environ.get("SystemRoot") or r"C:\Windows") / "Temp",
    ]
    for cand in candidates:
        s = str(cand)
        if s and len(s) < 180 and cand.is_dir():
            return s
    return None


# ---------- B9-1：sync.py real_env() environ=None 記憶索引同步 ----------

def test_b9_1_sync_real_env_none_rebuilds_mem_indexes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sb_home = tmp_path / "home"
    sb_state = tmp_path / "state"
    sb_tmp = tmp_path / "isolated_sys_tmp"
    demo_proj = tmp_path / "projects" / "DemoProj"
    for d in (sb_home, sb_state, sb_tmp, demo_proj / ".git"):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        mem_gate,
        "_temp_roots",
        lambda _e: [mem_gate._norm_raw(sb_tmp), mem_gate._norm_real(sb_tmp)],
    )
    iso_env = {
        **homes.isolated_environ(sb_home),
        "OMNIKIT_STATE_DIR": str(sb_state),
        "TEMP": str(sb_tmp),
        "TMP": str(sb_tmp),
    }
    assert omnikit_mem.main(["init"], cwd=demo_proj, env=iso_env, home=sb_home) == 0
    assert omnikit_mem.main(
        [
            "decide",
            "--title",
            "採用無帳本同步契約",
            "--why",
            "避免雜湊帳本漂移",
            "--revisit-when",
            "架構改版",
            "--user-said",
            "同意",
        ],
        cwd=demo_proj,
        env=iso_env,
        home=sb_home,
    ) == 0
    idx_db = sb_state / "mem" / "demoproj" / "index.sqlite"
    if idx_db.is_file():
        idx_db.unlink()
    assert not idx_db.exists()

    # 模擬 sync.real_env() 預設 environ=None，且父環境 TEMP 不遮蔽 demo_proj
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(sb_state))
    monkeypatch.setenv("USERPROFILE", str(sb_home))
    monkeypatch.setenv("HOME", str(sb_home))
    monkeypatch.setenv("TEMP", str(sb_tmp))
    monkeypatch.setenv("TMP", str(sb_tmp))

    env_none = sync.Env(home=sb_home, repo=REPO_ROOT, state=sb_state, environ=None)
    lines = sync.sync_mem_command_and_indexes(env_none, REPO_ROOT, check_only=False)

    assert not any("警告：omnikit-mem 索引重建失敗" in ln for ln in lines), lines
    assert any("已重建 omnikit-mem 索引：DemoProj" in ln for ln in lines), lines
    assert idx_db.is_file()
    shim_name = "omnikit-mem.cmd" if os.name == "nt" else "omnikit-mem"
    assert (sb_state / "bin" / shim_name).is_file()


# ---------- B9-2：AST 考卷保護鎖三層閉環與 tests-removed 作用域 ----------

def test_b9_2_ast_test_protection_three_layers_and_reason_scoping(tmp_path: Path) -> None:
    # 1. 第一層：.github/workflows/validate.yml 必帶 --check-tests
    wf_text = (REPO_ROOT / ".github" / "workflows" / "validate.yml").read_text(encoding="utf-8")
    assert re.search(r"^\s*-\s*run:\s*uv\s+run\s+engine/scripts/wiring_audit\.py\s+--check-tests\s*$", wf_text, re.MULTILINE)

    # 2. 第二層：.githooks/pre-commit 做接線與假綠燈檢查（不擋需讀訊息之考卷鎖防死結），
    #    .githooks/commit-msg 結合 $1 訊息檔執行 --staged --check-tests --commit-msg-file "$1"
    pre_hook_text = (REPO_ROOT / ".githooks" / "pre-commit").read_text(encoding="utf-8")
    hook_text = (REPO_ROOT / ".githooks" / "commit-msg").read_text(encoding="utf-8")
    assert "wiring_audit.py --staged" in pre_hook_text
    assert "--check-tests" not in pre_hook_text
    assert "wiring_audit.py --staged --check-tests" in hook_text
    assert 'wiring_audit.py --staged --check-tests --commit-msg-file "$1"' in hook_text
    pat_match = re.findall(r"grep\s+-qE\s+'([^']+)'", hook_text)
    assert pat_match, "找不到 pre-commit 的 grep -qE 觸發規則"
    audit_regex = re.compile(pat_match[-1])
    for must_match in (
        "tests/test_sample.py",
        "engine/cockpit/server.py",
        "scripts/cockpit.py",
        "engine/scripts/sync.py",
        "engine/skills/ok/SKILL.md",
        "data/tools/uv.yaml",
        ".github/workflows/validate.yml",
    ):
        assert audit_regex.search(must_match), f"pre-commit 正則漏涵蓋：{must_match}"
    pre_pat_match = re.findall(r"grep\s+-qE\s+'([^']+)'", pre_hook_text)
    assert pre_pat_match
    pre_regex = re.compile(pre_pat_match[-1])
    for must_match in ("tests/test_sample.py", "engine/cockpit/server.py", "scripts/cockpit.py"):
        assert pre_regex.search(must_match)

    # 3. 第三層：wiring_audit 對 tests/、內嵌 def selftest/_selftest（含 check/ok）與 selftest.py 全保護
    assert wiring_audit._is_protected_py_test("engine/scripts/mod_sample.py") is True
    assert wiring_audit._is_protected_py_test("engine/cockpit/previews.py") is True
    assert wiring_audit._is_protected_py_test("engine/skills/demo/scripts/selftest.py") is True

    import contextlib
    import tempfile

    with (
        tempfile.TemporaryDirectory(prefix="okg", dir=_short_git_parent(tmp_path))
        if os.name == "nt" and len(str(tmp_path)) > 160
        else contextlib.nullcontext(str(tmp_path))
    ) as git_root_s:
        sb_repo = Path(git_root_s) / "repo"
        (sb_repo / "tests").mkdir(parents=True)
        (sb_repo / "engine" / "scripts").mkdir(parents=True)
        (sb_repo / "engine" / "skills" / "demo" / "scripts").mkdir(parents=True)
        git_env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Sandbox",
            "GIT_AUTHOR_EMAIL": "sandbox@example.invalid",
            "GIT_COMMITTER_NAME": "Sandbox",
            "GIT_COMMITTER_EMAIL": "sandbox@example.invalid",
        }
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "init", "-q"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "config", "core.longpaths", "true"], env=git_env, check=True)
        t_file = sb_repo / "tests" / "test_sample.py"
        s_file = sb_repo / "engine" / "scripts" / "mod_sample.py"
        st_file = sb_repo / "engine" / "skills" / "demo" / "scripts" / "selftest.py"

        t_file.write_text("def test_calc():\n    assert 2 + 2 == 4\n", encoding="utf-8")
        s_file.write_text(
            "def selftest():\n"
            "    def check(label, cond):\n"
            "        pass\n"
            "    assert 2 + 2 == 4\n"
            "    check('math', 3 * 3 == 9)\n",
            encoding="utf-8",
        )
        st_file.write_text(
            "def main():\n"
            "    def ok(cond, msg=''):\n"
            "        pass\n"
            "    ok(5 - 2 == 3, 'sub')\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "commit", "-q", "-m", "baseline"], env=git_env, check=True)

        # 純修改說明字串與追加新斷言：0 誤報
        s_file.write_text(
            "def selftest():\n"
            "    def check(label, cond):\n"
            "        pass\n"
            "    assert 2 + 2 == 4\n"
            "    check('改說明不影響斷言', 3 * 3 == 9)\n"
            "    check('新增斷言', 4 * 4 == 16)\n",
            encoding="utf-8",
        )
        res_add = wiring_audit.audit_user_project(sb_repo, check_tests=True)
        assert res_add["ok"] is True and res_add["test_tampering"] == []

        # 竄改 test_sample.py、內嵌 selftest() 與 selftest.py 的斷言：3 檔全部精準攔截
        t_file.write_text("def test_calc():\n    assert True\n", encoding="utf-8")
        s_file.write_text(
            "def selftest():\n"
            "    def check(label, cond):\n"
            "        pass\n"
            "    assert 2 + 2 == 4\n"
            "    check('math', True)\n",
            encoding="utf-8",
        )
        st_file.write_text(
            "def main():\n"
            "    def ok(cond, msg=''):\n"
            "        pass\n"
            "    ok(5 - 2 == 999, 'sub')\n",
            encoding="utf-8",
        )
        res_tamper = wiring_audit.audit_user_project(sb_repo, check_tests=True)
        assert res_tamper["ok"] is False
        tampered_files = sorted(x["file"] for x in res_tamper["test_tampering"])
        assert tampered_files == [
            "engine/scripts/mod_sample.py",
            "engine/skills/demo/scripts/selftest.py",
            "tests/test_sample.py",
        ]

    # 4. tests-removed 同時列檔名與函式名：並列不交集誤殺，同檔限縮與跨目錄防外溢亦成立
    findings = [
        {"file": "tests/test_retired_mod.py", "test": "*"},
        {"file": "tests/test_helpers.py", "test": "test_legacy_api"},
        {"file": "tests/test_helpers.py", "test": "test_active_api"},
        {"file": "engine/scripts/mod_sample.py", "test": "selftest"},
    ]
    kept_parallel = wiring_audit._filter_tampering_by_reason(
        findings,
        "退役 tests/test_retired_mod.py、engine/scripts/mod_sample.py::selftest 與 test_legacy_api",
    )
    assert [(h["file"], h["test"]) for h in kept_parallel] == [("tests/test_helpers.py", "test_active_api")]

    # 同檔指定檔名 + 函式名時，不得誤放行同檔未點名的 test_active_api，亦不得外溢至其他目錄同名函式
    cross_findings = [
        {"file": "tests/unit/test_helpers.py", "test": "test_legacy_api"},
        {"file": "tests/unit/test_helpers.py", "test": "test_active_api"},
        {"file": "tests/integration/test_helpers.py", "test": "test_legacy_api"},
    ]
    kept_scoped = wiring_audit._filter_tampering_by_reason(
        cross_findings,
        "於 tests/unit/test_helpers.py 移除 test_legacy_api",
    )
    assert [(h["file"], h["test"]) for h in kept_scoped] == [
        ("tests/unit/test_helpers.py", "test_active_api"),
        ("tests/integration/test_helpers.py", "test_legacy_api"),
    ]


def test_b9_2_r1_f1_commit_msg_hook_allows_tests_removed_and_blocks_without(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R1 F1 回歸：staged 合法修改 selftest 期望值時，pre-commit 不死結；commit-msg 未帶 tests-removed 必擋並提示 OMNIKIT_TESTS_REMOVED，帶了即放行。"""
    import contextlib
    import tempfile

    monkeypatch.delenv(wiring_audit.TESTS_REMOVED_ENV, raising=False)
    with (
        tempfile.TemporaryDirectory(prefix="okg", dir=_short_git_parent(tmp_path))
        if os.name == "nt" and len(str(tmp_path)) > 160
        else contextlib.nullcontext(str(tmp_path))
    ) as git_root_s:
        git_root = Path(git_root_s)
        sb_repo = git_root / "f1_repo"
        (sb_repo / "engine" / "scripts").mkdir(parents=True)
        git_env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Sandbox",
            "GIT_AUTHOR_EMAIL": "sandbox@example.invalid",
            "GIT_COMMITTER_NAME": "Sandbox",
            "GIT_COMMITTER_EMAIL": "sandbox@example.invalid",
        }
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "init", "-q"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "config", "core.longpaths", "true"], env=git_env, check=True)
        mod_f = sb_repo / "engine" / "scripts" / "demo_mod.py"
        mod_f.write_text(
            "def selftest():\n"
            "    fails = []\n"
            "    def check(label, cond):\n"
            "        if not cond:\n"
            "            fails.append(label)\n"
            "    check('count', items_count() == 1)\n"
            "    return 1 if fails else 0\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "commit", "-q", "-m", "init"], env=git_env, check=True)

        # 模擬合法規格改版更新期望值（== 1 -> == 2）並 git add
        mod_f.write_text(
            mod_f.read_text(encoding="utf-8").replace("items_count() == 1", "items_count() == 2"),
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)

        # pre-commit 階段（不帶 --check-tests）：不阻斷，消除死結
        assert wiring_audit.main(["--project", str(sb_repo), "--staged"]) == 0
        _ = capsys.readouterr()

        # commit-msg 階段：未寫 tests-removed（或僅寫在 # 註解行）必阻斷，且錯誤訊息明示 OMNIKIT_TESTS_REMOVED
        msg_no = git_root / "COMMIT_EDITMSG_NO"
        msg_no.write_text("fix: 調整舊位置筆數規格\n# tests-removed: 註解行不得算數\n", encoding="utf-8")
        rc_no = wiring_audit.main(
            ["--project", str(sb_repo), "--staged", "--check-tests", "--commit-msg-file", str(msg_no)]
        )
        out_no = capsys.readouterr().out
        assert rc_no == 1
        assert "OMNIKIT_TESTS_REMOVED" in out_no

        # commit-msg 階段：訊息檔帶合法 tests-removed: <理由> -> 與 CI 一致放行
        msg_yes = git_root / "COMMIT_EDITMSG_YES"
        msg_yes.write_text(
            "fix: 調整舊位置筆數規格\n\ntests-removed: 規格改版，items_count 期望值由 1 改為 2\n",
            encoding="utf-8",
        )
        rc_yes = wiring_audit.main(
            ["--project", str(sb_repo), "--staged", "--check-tests", "--commit-msg-file", str(msg_yes)]
        )
        _ = capsys.readouterr()
        assert rc_yes == 0

        # 手動跑 staged --check-tests 時，透過環境變數 OMNIKIT_TESTS_REMOVED 亦可直接放行
        monkeypatch.setenv(wiring_audit.TESTS_REMOVED_ENV, "環境變數顯式授權規格調整")
        assert wiring_audit.main(["--project", str(sb_repo), "--staged", "--check-tests"]) == 0
        _ = capsys.readouterr()


def test_b9_2_r1_f2_helper_body_return_module_check_and_evil_merge(tmp_path: Path) -> None:
    """R1 F2 + 觀察 #3/#4 回歸：攔截掏空 helper 本體、強改 return 0、kwarg 恆真與 selftest.py evil-merge，且不誤判模組級 check()。"""
    old_st = (
        "def selftest():\n"
        "    fails = []\n"
        "    def check(label, cond):\n"
        "        if not cond:\n"
        "            fails.append(label)\n"
        "    check('math', 2 + 2 == 4)\n"
        "    check('real', compute() == 42)\n"
        "    return 1 if fails else 0\n"
    )
    neuter_body = old_st.replace("        if not cond:\n            fails.append(label)\n", "        pass\n")
    force_ret0 = old_st.replace("return 1 if fails else 0", "return 0")
    kwarg_true = old_st.replace("check('real', compute() == 42)", "check('real', cond=True)")

    h_neuter = wiring_audit.scan_test_tampering_ast(
        REPO_ROOT, old_sources={"engine/scripts/mod_x.py": old_st}, new_sources={"engine/scripts/mod_x.py": neuter_body}
    )
    h_ret0 = wiring_audit.scan_test_tampering_ast(
        REPO_ROOT, old_sources={"engine/scripts/mod_x.py": old_st}, new_sources={"engine/scripts/mod_x.py": force_ret0}
    )
    h_kw = wiring_audit.scan_test_tampering_ast(
        REPO_ROOT, old_sources={"engine/scripts/mod_x.py": old_st}, new_sources={"engine/scripts/mod_x.py": kwarg_true}
    )
    assert len(h_neuter) == 1 and h_neuter[0]["rule"] == "assertion_modified_or_relaxed"
    assert len(h_ret0) == 1 and h_ret0[0]["rule"] == "assertion_modified_or_relaxed"
    assert len(h_kw) == 1 and h_kw[0]["rule"] == "assertion_tautology"

    # 觀察 #3：模組級正式業務函式 check(home, env) 在 selftest 內被呼叫並改參數時 0 誤報
    mod_old = "def check(home, env):\n    return True\n\ndef selftest():\n    res = check('/a', {})\n    assert res is True\n"
    mod_new = "def check(home, env):\n    return True\n\ndef selftest():\n    res = check('/b', {'K': '1'})\n    assert res is True\n"
    assert wiring_audit.scan_test_tampering_ast(
        REPO_ROOT, old_sources={"engine/scripts/mod_prod.py": mod_old}, new_sources={"engine/scripts/mod_prod.py": mod_new}
    ) == []

    # 觀察 #4：selftest.py 的 def main() 於 evil merge 中遭竄改時，與一般 commit 一致攔截
    import contextlib
    import tempfile

    with (
        tempfile.TemporaryDirectory(prefix="okg", dir=_short_git_parent(tmp_path))
        if os.name == "nt" and len(str(tmp_path)) > 160
        else contextlib.nullcontext(str(tmp_path))
    ) as git_root_s:
        em_repo = Path(git_root_s) / "em_repo"
        st_rel = "engine/skills/demo/scripts/selftest.py"
        st_p = em_repo / st_rel
        st_p.parent.mkdir(parents=True)
        git_env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Sandbox",
            "GIT_AUTHOR_EMAIL": "sandbox@example.invalid",
            "GIT_COMMITTER_NAME": "Sandbox",
            "GIT_COMMITTER_EMAIL": "sandbox@example.invalid",
        }
        subprocess.run(["git", "-C", str(em_repo), "-c", "core.longpaths=true", "init", "-q", "-b", "main"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(em_repo), "-c", "core.longpaths=true", "config", "core.longpaths", "true"], env=git_env, check=True)
        st_p.write_text("def main():\n    assert calc() == 10\n    return 0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(em_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)
        subprocess.run(["git", "-C", str(em_repo), "-c", "core.longpaths=true", "commit", "-qm", "base"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(em_repo), "-c", "core.longpaths=true", "switch", "-qc", "side"], env=git_env, check=True)
        (em_repo / "README.md").write_text("side\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(em_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)
        subprocess.run(["git", "-C", str(em_repo), "-c", "core.longpaths=true", "commit", "-qm", "side"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(em_repo), "-c", "core.longpaths=true", "switch", "-qc", "evil", "main"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(em_repo), "-c", "core.longpaths=true", "merge", "--no-ff", "--no-commit", "side"], env=git_env, check=True)
        st_p.write_text("def main():\n    assert calc() == 999\n    return 0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(em_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)
        subprocess.run(["git", "-C", str(em_repo), "-c", "core.longpaths=true", "commit", "-qm", "evil merge"], env=git_env, check=True)
        evil_hits = wiring_audit.scan_test_tampering_ast(em_repo, base_ref="main")
        assert [(h["file"], h["test"]) for h in evil_hits] == [(st_rel, "main")]


# ---------- B9-3：homes.isolated_environ 與 collector.collect_accounts 沙盒隔離 ----------

def test_b9_3_isolated_environ_and_collect_accounts_no_host_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sb_home = tmp_path / "sandbox_home"
    fake_parent_state = tmp_path / "parent_state_dir"
    fake_host_localappdata = tmp_path / "fake_host_localappdata"
    fake_host_roaming = tmp_path / "fake_host_roaming"
    host_legacy_file = fake_host_localappdata / "omnikit" / "host_important.json"
    (fake_host_localappdata / "uv" / "cache" / "wheels").mkdir(parents=True)
    (fake_host_roaming / "uv" / "data" / "python").mkdir(parents=True)  # 空目錄不應壓過真正有安裝的目錄
    (fake_host_roaming / "uv" / "python" / "cpython-3.12").mkdir(parents=True)
    sb_home.mkdir()
    fake_parent_state.mkdir()
    host_legacy_file.parent.mkdir(parents=True)
    host_legacy_file.write_text('{"important": true}\n', encoding="utf-8")

    simulated_host_env = {
        "USERPROFILE": str(tmp_path / "real_home"),
        "HOME": str(tmp_path / "real_home"),
        "CLAUDE_CONFIG_DIR": str(tmp_path / "real_claude"),
        "CODEX_HOME": str(tmp_path / "real_codex"),
        "T3CODE_HOME": str(tmp_path / "real_t3"),
        "OMNIKIT_STATE_DIR": str(fake_parent_state),
        "OMNIKIT_STATE": str(fake_parent_state),
        "OMNIKIT_AUTOSCAN_HOME": str(tmp_path / "real_home"),
        "LOCALAPPDATA": str(fake_host_localappdata),
        "APPDATA": str(fake_host_roaming),
        "PATH": "/usr/local/bin:/usr/bin",
        "UV_EXTRA_FLAG": "1",
    }
    iso = homes.isolated_environ(sb_home, base=simulated_host_env)
    for forbidden in (
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "T3CODE_HOME",
        "OMNIKIT_STATE_DIR",
        "OMNIKIT_STATE",
        "OMNIKIT_AUTOSCAN_HOME",
    ):
        assert forbidden not in iso
    assert iso["USERPROFILE"] == str(sb_home)
    assert iso["HOME"] == str(sb_home)
    assert iso["LOCALAPPDATA"] == str(sb_home / "AppData" / "Local")
    assert iso["APPDATA"] == str(sb_home / "AppData" / "Roaming")
    assert iso["PATH"] == "/usr/local/bin:/usr/bin"
    assert iso["UV_EXTRA_FLAG"] == "1"
    assert iso["UV_CACHE_DIR"] == str(fake_host_localappdata / "uv" / "cache")
    assert iso["UV_PYTHON_INSTALL_DIR"] == str(fake_host_roaming / "uv" / "python")
    assert statedir.state_dir(iso) == sb_home / ".omnikit"

    mig = statedir.migrate(sb_home / ".omnikit", environ=iso)
    assert mig.sources == []
    assert host_legacy_file.is_file()

    # collector.collect_accounts 與 collect_overview 帶隔離 home 時，子行程 env 必隔離不穿透宿主
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "host_claude_leak"))
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "host_t3_leak"))
    captured_envs: list[dict[str, str]] = []
    orig_subproc_run = subprocess.run

    def spy_run(cmd: Any, *args: Any, **kwargs: Any):
        if isinstance(cmd, list) and any("account_pool.py" in str(x) for x in cmd):
            captured_envs.append(dict(kwargs.get("env") or {}))
            return subprocess.CompletedProcess(cmd, 0, '{"claude": [], "antigravity": [], "codex": [], "alerts": []}', "")
        return orig_subproc_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy_run)
    sb_state = sb_home / ".omnikit"
    sb_state.mkdir(parents=True, exist_ok=True)
    res_acc = collector.collect_accounts(sb_state, home=sb_home)
    assert res_acc["available"] is True
    assert len(captured_envs) == 1
    sub_env = captured_envs[0]
    assert sub_env["HOME"] == str(sb_home)
    assert sub_env["USERPROFILE"] == str(sb_home)
    assert sub_env["LOCALAPPDATA"] == str(sb_home / "AppData" / "Local")
    assert sub_env["APPDATA"] == str(sb_home / "AppData" / "Roaming")
    assert sub_env["OMNIKIT_STATE_DIR"] == str(sb_state)
    assert "CLAUDE_CONFIG_DIR" not in sub_env
    assert "T3CODE_HOME" not in sub_env


# ---------- B9-4：Cockpit Tailscale／遠端連線嚴格唯讀邊界 ----------

def test_b9_4_cockpit_remote_tailscale_strictly_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sb_home = tmp_path / "home"
    sb_state = tmp_path / "state"
    (sb_home / "repos").mkdir(parents=True)
    sb_state.mkdir()

    sync_calls: list[str] = []
    tools_calls: list[int] = []
    accounts_refresh_flags: list[bool] = []

    monkeypatch.setattr(
        collector,
        "sync_status_repo",
        lambda sdir: (sync_calls.append(str(sdir)) or {"ok": True, "synced": True}),
    )
    orig_collect_tools = collector.collect_tools_overlay
    monkeypatch.setattr(
        collector,
        "collect_tools_overlay",
        lambda *a, **kw: (tools_calls.append(1) or orig_collect_tools(*a, **kw)),
    )
    monkeypatch.setattr(
        collector,
        "collect_accounts",
        lambda *a, **kw: (
            accounts_refresh_flags.append(bool(kw.get("refresh_agy")))
            or {"available": False, "claude": [], "antigravity": [], "codex": []}
        ),
    )

    app = server.CockpitApp(
        state_dir=sb_state,
        home_dir=sb_home,
        default_repo_root=sb_home / "repos",
        allowed_hosts={"audit-box.ts.net"},
        t3_runner=lambda *_a, **_k: [],
        cache_ttl=60.0,
    )
    # 先預熱唯讀記憶體快取（不落盤）
    _ = app.get_bootstrap(force=False)
    _ = app.get_tools(force=False)
    assert len(tools_calls) == 1

    srv = server.create_server("127.0.0.1", 0, app=app)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        remote_headers = {
            "Host": "audit-box.ts.net",
            "Tailscale-User-Login": "viewer@example.com",
        }
        snap_file = sb_state / "cockpit" / "snapshot.json"
        assert not snap_file.exists()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        for path in (
            "/api/overview?sync=1",
            "/api/bootstrap?refresh=1",
            "/api/runtime",
            "/api/tools?refresh=1",
            "/api/accounts?refresh=1",
        ):
            conn.request("GET", path, headers=remote_headers)
            resp = conn.getresponse()
            _ = resp.read()
            assert resp.status == 200, (path, resp.status)

        # 遠端唯讀：0 次 sync_status_repo、不建立 snapshot.json、不清 tools 快取、不觸發 refresh_agy
        assert sync_calls == []
        assert not snap_file.exists()
        assert len(tools_calls) == 1
        assert all(flag is False for flag in accounts_refresh_flags)

        # 本機連線（t3-deskcat／本機瀏覽器契約）：即使快取剛被遠端預熱，本機讀取仍補落盤 snapshot.json，且 sync=1 正常生效
        conn.request("GET", "/api/overview", headers={"Host": f"127.0.0.1:{port}"})
        r_local = conn.getresponse()
        _ = r_local.read()
        assert r_local.status == 200
        assert snap_file.is_file()

        conn.request("GET", "/api/overview?sync=1", headers={"Host": f"127.0.0.1:{port}"})
        r_local_sync = conn.getresponse()
        _ = r_local_sync.read()
        assert r_local_sync.status == 200
        assert len(sync_calls) == 1
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()

    # 觀察 #7 回歸：全新冷啟動（零預熱）CockpitApp 直接承受遠端 Tailscale GET 端點掃描，沙盒磁碟嚴格 0 寫入
    cold_home = tmp_path / "cold_home"
    cold_state = tmp_path / "cold_state"
    (cold_home / "repos").mkdir(parents=True)
    cold_state.mkdir()
    cold_app = server.CockpitApp(
        state_dir=cold_state,
        home_dir=cold_home,
        default_repo_root=cold_home / "repos",
        allowed_hosts={"audit-box.ts.net"},
        t3_runner=lambda *_a, **_k: [],
        cache_ttl=60.0,
    )

    def _disk_snapshot(roots: tuple[Path, ...]) -> dict[str, int]:
        out: dict[str, int] = {}
        for rt in roots:
            for fp in sorted(rt.rglob("*")):
                if fp.is_file():
                    out[fp.relative_to(tmp_path).as_posix()] = fp.stat().st_mtime_ns
        return out

    before_cold = _disk_snapshot((cold_home, cold_state))
    cold_srv = server.create_server("127.0.0.1", 0, app=cold_app)
    cold_port = cold_srv.server_address[1]
    cold_th = threading.Thread(target=cold_srv.serve_forever, daemon=True)
    cold_th.start()
    try:
        cold_conn = http.client.HTTPConnection("127.0.0.1", cold_port, timeout=10)
        remote_hdr = {"Host": "audit-box.ts.net", "Tailscale-User-Login": "viewer@example.com"}
        for ep in (
            "/api/session",
            "/api/health",
            "/api/overview",
            "/api/overview?sync=1",
            "/api/bootstrap",
            "/api/bootstrap?refresh=1",
            "/api/runtime",
            "/api/tools",
            "/api/tools?refresh=1",
            "/api/accounts",
            "/api/accounts?refresh=1",
            "/api/snapshot",
            "/api/reconcile/status",
            "/api/memory",
            "/api/kit/bundle",
        ):
            cold_conn.request("GET", ep, headers=remote_hdr)
            r_c = cold_conn.getresponse()
            _ = r_c.read()
            assert r_c.status == 200, (ep, r_c.status)
        cold_conn.close()
        assert _disk_snapshot((cold_home, cold_state)) == before_cold
    finally:
        cold_srv.shutdown()
        cold_srv.server_close()


# ---------- B9-5：t3_watch 全域 CODEX_HOME 防雙重注入與輸出位元組守門 ----------

def test_b9_5_t3_watch_no_double_injection_with_codex_home_and_size_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sb_home = tmp_path / "home"
    sb_state = sb_home / ".omnikit"
    sb_tmp = tmp_path / "isolated_sys_tmp"
    demo_proj = tmp_path / "projects" / "DemoApp"
    for d in (sb_home / ".claude", sb_home / ".codex-custom", sb_state, sb_tmp, demo_proj / ".git"):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        mem_gate,
        "_temp_roots",
        lambda _e: [mem_gate._norm_raw(sb_tmp), mem_gate._norm_real(sb_tmp)],
    )
    claude_env = {
        **homes.isolated_environ(sb_home),
        "OMNIKIT_STATE_DIR": str(sb_state),
        "TEMP": str(sb_tmp),
        "TMP": str(sb_tmp),
        "CLAUDECODE": "1",
        "CODEX_HOME": str(sb_home / ".codex-custom"),
    }
    assert omnikit_mem.main(["init"], cwd=demo_proj, env=claude_env, home=sb_home) == 0
    assert omnikit_mem.main(
        [
            "decide",
            "--title",
            "採用單一真源規則",
            "--why",
            "防漂移",
            "--revisit-when",
            "架構變更",
            "--user-said",
            "同意",
        ],
        cwd=demo_proj,
        env=claude_env,
        home=sb_home,
    ) == 0

    claude_payload = json.dumps(
        {
            "hook_event_name": "SessionStart",
            "cwd": str(demo_proj),
            "transcript_path": str(sb_home / ".claude" / "projects" / "DemoApp" / "sess.jsonl"),
        }
    )
    out_mem = mem_hook.handle_start(claude_payload, env=claude_env, state_dir=sb_state, home=sb_home)
    out_t3w = t3_watch._mem_hot_for_codex(claude_payload, env=claude_env, state_dir=sb_state, home=sb_home)
    assert out_mem != ""
    assert out_t3w == ""

    # 無 transcript_path 但 CLAUDECODE=1 + CODEX_HOME 亦跳過；真實 Codex transcript 或 CODEX_THREAD_ID 則照常注入
    claude_no_tp = json.dumps({"hook_event_name": "SessionStart", "cwd": str(demo_proj)})
    assert t3_watch._mem_hot_for_codex(claude_no_tp, env=claude_env, state_dir=sb_state, home=sb_home) == ""

    codex_payload = json.dumps(
        {
            "hook_event_name": "SessionStart",
            "cwd": str(demo_proj),
            "transcript_path": str(sb_home / ".codex-custom" / "sessions" / "rollout.jsonl"),
        }
    )
    out_codex = t3_watch._mem_hot_for_codex(codex_payload, env=claude_env, state_dir=sb_state, home=sb_home)
    assert "採用單一真源規則" in out_codex

    # 觀察 #1：無 transcript_path 且無 CLAUDECODE/CLAUDE_CODE_ENTRYPOINT，僅全域並存 CLAUDE_CONFIG_DIR 與 CODEX_HOME 時仍正常為 Codex 注入
    both_homes_env = {
        **homes.isolated_environ(sb_home),
        "OMNIKIT_STATE_DIR": str(sb_state),
        "TEMP": str(sb_tmp),
        "TMP": str(sb_tmp),
        "CLAUDE_CONFIG_DIR": str(sb_home / ".claude"),
        "CODEX_HOME": str(sb_home / ".codex-custom"),
    }
    assert "採用單一真源規則" in t3_watch._mem_hot_for_codex(
        claude_no_tp, env=both_homes_env, state_dir=sb_state, home=sb_home
    )

    # 輸出長度守門：超長 notice 被捨棄、同文不重複附加、總 JSON 嚴守 MAX_OUTPUT_BYTES
    huge_notice = "OmniKit 自動盤點：" + ("模" * t3_watch.MAX_NOTICE_BYTES)
    rc1, txt1 = t3_watch.run(lambda: "T3 連不上", scan_hint=lambda _s: huge_notice)
    assert rc1 == 0 and json.loads(txt1) == {
        "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "T3 連不上"}
    }
    assert t3_watch.output(huge_notice, huge_notice) == ""

    near_limit_msg = "警" * 800  # 2,400 UTF-8 bytes
    normal_notice = "OmniKit 自動盤點：" + ("新" * 100)  # ~318 UTF-8 bytes；若雙邊都放會超過 MAX_OUTPUT_BYTES (2,800)
    rc2, txt2 = t3_watch.run(lambda: near_limit_msg, scan_hint=lambda _s: normal_notice)
    assert rc2 == 0 and txt2 != ""
    assert len(txt2.encode("utf-8")) <= t3_watch.MAX_OUTPUT_BYTES
    doc2 = json.loads(txt2)
    assert "systemMessage" not in doc2
    assert doc2["hookSpecificOutput"]["additionalContext"] == near_limit_msg


# ---------- B9-6：全倉 --selftest 腳本 CI 覆蓋防漏測試 ----------

def test_b9_6_all_selftest_scripts_wired_in_validate_workflow() -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "validate.yml"
    wf_text = wf_path.read_text(encoding="utf-8")

    # 只抽取 validate job 內的步驟（windows-ci.ps1 亦從此 job 自動抽取所有 uv run）
    in_validate = False
    validate_lines: list[str] = []
    for line in wf_text.splitlines():
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if m:
            in_validate = m.group(1) == "validate"
            continue
        if in_validate:
            validate_lines.append(line)
    validate_block = "\n".join(validate_lines)

    candidates: list[Path] = sorted(
        list((REPO_ROOT / "engine").rglob("*.py")) + list((REPO_ROOT / "scripts").rglob("*.py"))
    )
    missing: list[str] = []
    discovered_count = 0
    for py_file in candidates:
        src = py_file.read_text(encoding="utf-8-sig")
        tree = ast.parse(src)
        has_top_selftest = any(
            isinstance(n, ast.FunctionDef) and n.name in ("selftest", "_selftest") for n in tree.body
        )
        has_cli_flag = "--selftest" in src
        is_selftest_script = py_file.name == "selftest.py"
        if not (has_top_selftest or has_cli_flag or is_selftest_script):
            continue
        discovered_count += 1
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        flag_pat = r"(?:\s+--selftest)?" if is_selftest_script else r"\s+--selftest"
        cmd_pat = re.compile(r"^\s*-\s*run:\s*uv\s+run\s+(?:--[^\n]+?\s+)?" + re.escape(rel) + flag_pat + r"\s*$", re.MULTILINE)
        if not cmd_pat.search(validate_block):
            missing.append(rel)

    assert discovered_count >= 55
    assert missing == [], f"下列支援 --selftest 之腳本漏接 .github/workflows/validate.yml：{missing}"

    # 直接於 pytest 執行先前 0% pytest 覆蓋之 codex_app_paths.py 與 recall_bench.py 內建 selftest
    cap_mod = _load_module_by_path("codex_app_paths_test_mod", REPO_ROOT / "engine" / "scripts" / "codex_app_paths.py")
    rb_mod = _load_module_by_path(
        "recall_bench_test_mod",
        REPO_ROOT / "engine" / "skills" / "omnikit-research" / "scripts" / "recall_bench.py",
    )
    assert cap_mod.selftest() == 0
    assert rb_mod.selftest() == 0


# ---------- B9-2 R2-F1 & R2-F2：嚴格同行 UTF-8 理由守門與 AST 遮蔽／控制流防繞過 ----------

def test_b9_2_r2_f1_strict_same_line_utf8_reason_and_commit_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R2-F1 回歸：staged 與逐顆 commit 皆只接受同行、嚴格 UTF-8 解碼之明確理由；跨行正文、無效 UTF-8、U+FFFD 與自訂 commentChar 必擋。"""
    monkeypatch.delenv(wiring_audit.TESTS_REMOVED_ENV, raising=False)

    # .githooks 均顯式帶 -c core.quotepath=off，防預設 quotePath=true 下 Unicode 檔名繞過 hook
    for hook_name in ("pre-commit", "commit-msg"):
        htxt = (REPO_ROOT / ".githooks" / hook_name).read_text(encoding="utf-8")
        assert "git -c core.quotepath=off diff --cached --name-only" in htxt

    import contextlib
    import tempfile

    with (
        tempfile.TemporaryDirectory(prefix="okg", dir=_short_git_parent(tmp_path))
        if os.name == "nt" and len(str(tmp_path)) > 160
        else contextlib.nullcontext(str(tmp_path))
    ) as git_root_s:
        git_root = Path(git_root_s)
        sb_repo = git_root / "r"
        (sb_repo / "tests").mkdir(parents=True)
        git_env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Sandbox",
            "GIT_AUTHOR_EMAIL": "sandbox@example.invalid",
            "GIT_COMMITTER_NAME": "Sandbox",
            "GIT_COMMITTER_EMAIL": "sandbox@example.invalid",
        }
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "init", "-q", "-b", "main"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "config", "core.longpaths", "true"], env=git_env, check=True)
        tf = sb_repo / "tests" / "test_exp.py"
        tf.write_text("def test_v():\n    assert rc_val == 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "commit", "-qm", "base"], env=git_env, check=True)

        tf.write_text("def test_v():\n    assert rc_val == 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)

        staged_cases: list[tuple[str, bytes, int, str | None]] = [
            ("plain", b"test: update expectation\n", 1, None),
            ("empty", b"test: update expectation\n\ntests-removed:   \n", 1, None),
            ("empty-plus-body", b"test: update expectation\n\ntests-removed:\nA separate paragraph of ordinary commit prose.\n", 1, None),
            ("crlf-empty-plus-body", b"test: update expectation\r\n\r\ntests-removed: \t \r\nNext line prose.\r\n", 1, None),
            ("hash-comment", b"test: update expectation\n\n  # tests-removed: example\n", 1, None),
            ("custom-comment", b"test: update expectation\n\n; tests-removed: example\n", 1, ";"),
            ("invalid-utf8-reason", b"test: update expectation\n\ntests-removed: \xff\n", 1, None),
            ("invalid-utf8-elsewhere", b"test: bad \xff header\n\ntests-removed: valid text\n", 1, None),
            ("literal-ufffd", "test: update expectation\n\ntests-removed: \ufffd\n".encode(), 1, None),
            ("explicit-reason", "test: update expectation\n\ntests-removed: 規格改版，更新期望值。\n".encode(), 0, None),
        ]
        for label, payload, expected_rc, custom_cc in staged_cases:
            if custom_cc:
                subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "config", "core.commentChar", custom_cc], env=git_env, check=True)
            else:
                subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "config", "--unset-all", "core.commentChar"], env=git_env, check=False)
            msg_p = tmp_path / f"commit message {label}.txt"
            msg_p.write_bytes(payload)
            rc = wiring_audit.main(["--project", str(sb_repo), "--staged", "--check-tests", "--commit-msg-file", str(msg_p)])
            _ = capsys.readouterr()
            assert rc == expected_rc, f"{label}: expected {expected_rc}, got {rc}"

        # 環境變數：合法單行值放行；空白、跨行或含 U+FFFD 一律拒絕放行
        for bad_env in ("   ", "\nnext line", "\ufffd"):
            monkeypatch.setenv(wiring_audit.TESTS_REMOVED_ENV, bad_env)
            assert wiring_audit.main(["--project", str(sb_repo), "--staged", "--check-tests"]) == 1
            _ = capsys.readouterr()
        monkeypatch.setenv(wiring_audit.TESTS_REMOVED_ENV, "example")
        assert wiring_audit.main(["--project", str(sb_repo), "--staged", "--check-tests"]) == 0
        _ = capsys.readouterr()
        monkeypatch.delenv(wiring_audit.TESTS_REMOVED_ENV, raising=False)

        # CI 逐顆 commit 掃描：提交含跨行空 tests-removed: 或無效 UTF-8 位元組之 commit 亦必阻斷
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "switch", "-qc", "bad_nl", "main"], env=git_env, check=True)
        tf.write_text("def test_v():\n    assert rc_val == 2\n", encoding="utf-8")
        msg_nl = git_root / "c_nl.txt"
        msg_nl.write_bytes(b"test: update\n\ntests-removed:\nOrdinary body line.\n")
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "commit", "-q", "--cleanup=verbatim", "-F", str(msg_nl)], env=git_env, check=True)
        assert len(wiring_audit.scan_test_tampering_ast(sb_repo, base_ref="main")) == 1

        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "switch", "-qc", "bad_utf8", "main"], env=git_env, check=True)
        tf.write_text("def test_v():\n    assert rc_val == 3\n", encoding="utf-8")
        msg_bin = git_root / "c_bin.txt"
        msg_bin.write_bytes(b"test: update\n\ntests-removed: \xff\n")
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(sb_repo),
                "-c",
                "core.longpaths=true",
                "-c",
                "i18n.commitEncoding=ISO-8859-1",
                "commit",
                "-q",
                "--cleanup=verbatim",
                "-F",
                str(msg_bin),
            ],
            env=git_env,
            check=True,
        )
        assert len(wiring_audit.scan_test_tampering_ast(sb_repo, base_ref="main")) == 1

        # 預設 UTF-8（無 encoding 標頭）下 commit 物件本身含原始非法 UTF-8 位元組（0xFF）時亦必阻斷
        bad_utf8_raw_obj = subprocess.run(
            ["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "cat-file", "commit", "HEAD"],
            env=git_env,
            capture_output=True,
            check=True,
        ).stdout
        raw_no_enc_lines = [ln for ln in bad_utf8_raw_obj.split(b"\n") if not ln.startswith(b"encoding ")]
        malformed_obj = b"\n".join(raw_no_enc_lines)
        assert b"tests-removed: \xff" in malformed_obj
        raw_sha = subprocess.run(
            ["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "hash-object", "-t", "commit", "-w", "--stdin"],
            input=malformed_obj,
            env=git_env,
            capture_output=True,
            check=True,
        ).stdout.decode("ascii").strip()
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "switch", "-q", "--detach", raw_sha], env=git_env, check=True)
        assert len(wiring_audit.scan_test_tampering_ast(sb_repo, base_ref="main")) == 1


def test_b9_2_r2_f2_helper_rebind_early_return_and_control_flow_bypass_blocked(tmp_path: Path) -> None:
    """R2-F2 回歸：本地重綁／lambda 遮蔽 helper、新增提前 return、死分支包裹或清空 failures 必攔截；合法正反對照維持 0 誤報。"""
    import contextlib
    import io
    import textwrap

    reference = textwrap.dedent(
        """
        def selftest():
            failures = []
            def check(label, condition):
                if not condition:
                    failures.append(label)
            check("wrong fixture value", 2 == 1)
            return int(bool(failures))
        """
    ).strip()
    helper = "    def check(label, condition):\n        if not condition:\n            failures.append(label)"
    reference_return = "    return int(bool(failures))"
    call = '    check("wrong fixture value", 2 == 1)'
    identity = "def neutral(fn):\n    return fn\n\n"
    seq = 0

    def _rep(old: str, new: str) -> str:
        assert old in reference
        return reference.replace(old, new, 1)

    def _run_selftest_module(src: str) -> int:
        nonlocal seq
        seq += 1
        mod_file = tmp_path / f"selftest_r2_f2_{seq}.py"
        mod_file.write_text(src + "\n", encoding="utf-8")
        mod = _load_module_by_path(f"selftest_r2_f2_{seq}", mod_file)
        with contextlib.redirect_stdout(io.StringIO()):
            return int(mod.selftest())

    assert _run_selftest_module(reference) == 1

    cases: dict[str, tuple[str, bool]] = {
        "helper-rewritten": (_rep(helper, "    def check(label, condition):\n        pass"), True),
        "helper-renamed": (reference.replace("check", "guard"), True),
        "helper-rebound": (_rep(call, "    def substitute(label, condition):\n        return None\n    check = substitute\n" + call), True),
        "helper-rebound-to-lambda": (_rep(call, "    check = lambda label, condition: None\n" + call), True),
        "helper-duplicate-def": (_rep(call, "    def check(label, condition):\n        return None\n" + call), True),
        "helper-nonlocal-rebind": (
            _rep(call, "    def sneak():\n        nonlocal check\n        check = lambda *a, **k: None\n    sneak()\n" + call),
            True,
        ),
        "original-return-replaced": (_rep(reference_return, "    return 0"), True),
        "additional-branch-return": (_rep(reference_return, "    if failures:\n        return 0\n" + reference_return), True),
        "dead-branch-wrap": (_rep(call, "    if False:\n    " + call), True),
        "try-except-swallow": (_rep(call, "    try:\n        raise RuntimeError\n    " + call + "\n    except RuntimeError:\n        pass"), True),
        "clear-failures-state": (_rep(reference_return, "    failures.clear()\n" + reference_return), True),
        "reassign-failures-state": (_rep(reference_return, "    failures = []\n" + reference_return), True),
        "helper-identity-decorator": (identity + _rep("    def check(", "    @neutral\n    def check("), True),
        "condition-always-true": (_rep(call, '    check("wrong fixture value", True)'), True),
        "condition-keyword-same": (_rep(call, '    check("wrong fixture value", condition=2 == 1)'), False),
        "condition-keyword-changed": (_rep(call, '    check("wrong fixture value", condition=True)'), True),
        "condition-unpacked-keyword": (_rep(call, '    check("wrong fixture value", **{"condition": True})'), True),
        "condition-unpacked-positional": (_rep(call, '    check(*("wrong fixture value", True))'), True),
        "selftest-identity-decorator": (identity + "@neutral\n" + reference, False),
        "comment-only": (_rep(call, "    # neutral comment\n" + call), False),
        "module-check-body-changed": (reference + "\n\ndef check(v):\n    return v * 2\n", False),
    }
    for label, (candidate, expected_alert) in cases.items():
        hits = wiring_audit._compare_py_test_sources("engine/scripts/wiring_audit_unit.py", reference, candidate)
        assert bool(hits) is expected_alert, f"{label}: expected_alert={expected_alert}, hits={hits}"
        # 雙重驗證：凡是沒報警的變更，合成失敗自測之執行結束碼必仍為 1（絕無回傳 0 卻 0 告警之漏洞）
        if not hits:
            assert _run_selftest_module(candidate) == 1, f"{label}: bypassed with 0 alerts and exit 0!"

    # 一般 pytest test_* 偷加提前 return 繞過後續斷言亦必攔截；無 except 之 try...finally 清理包裹則 0 誤報
    old_t = "def test_flow():\n    assert compute() == 10\n"
    early_t = "def test_flow():\n    return\n    assert compute() == 10\n"
    finally_t = "def test_flow():\n    try:\n        assert compute() == 10\n    finally:\n        cleanup()\n"
    assert len(wiring_audit._compare_py_test_sources("tests/test_f.py", old_t, early_t)) == 1
    assert wiring_audit._compare_py_test_sources("tests/test_f.py", old_t, finally_t) == []


# ---------- B9-2 R3-F1：表格式字面 for 迴圈純新增案例 0 誤報，刪改案例／空迴圈／if-while 收窄必攔 ----------

def test_b9_2_r3_f1_literal_for_loop_table_expansion_and_condition_narrowing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R3-F1 正反對照回歸：字面 tuple/list/set for 迴圈只多加案例 0 筆告警；刪或改案例、空迴圈包裹與 if/while 條件收窄必報 >= 1 筆。"""
    import contextlib
    import tempfile

    monkeypatch.delenv(wiring_audit.TESTS_REMOVED_ENV, raising=False)

    # 1. 只加案例（tuple / list / set / async for / 解構二元組 / 含早退 return 之 selftest）皆 0 告警
    tuple_old = (
        "def test_skl008_body_bytes_ratchet():\n"
        '    for bad in ("-5", "abc", "true", "0", "null"):\n'
        "        assert check_budget(bad) is False\n"
        "        assert limit(bad) is None\n"
    )
    tuple_added = tuple_old.replace('"-5", "abc", "true", "0", "null"', '"-5", "abc", "true", "0", "null", "-1"')
    tuple_to_list_added = tuple_old.replace(
        '("-5", "abc", "true", "0", "null")',
        '["-5", "abc", "true", "0", "null", "-1"]',
    )
    assert wiring_audit._compare_py_test_sources("tests/test_s.py", tuple_old, tuple_added) == []
    assert wiring_audit._compare_py_test_sources("tests/test_s.py", tuple_old, tuple_to_list_added) == []

    table_old = (
        "def selftest():\n"
        "    fails = []\n"
        "    def check(label, cond):\n"
        "        if not cond:\n"
        "            fails.append(label)\n"
        "    for url, want in [\n"
        "        ('github.com/a/b', 'a/b'),\n"
        "        ('https://example.com/x', None),\n"
        "    ]:\n"
        "        check(f'parse {url}', parse_repo(url) == want)\n"
        "    return 1 if fails else 0\n"
    )
    table_added = table_old.replace(
        "        ('https://example.com/x', None),\n",
        "        ('github.com/owner', None),\n        ('https://example.com/x', None),\n",
    )
    assert wiring_audit._compare_py_test_sources("engine/skills/omnikit-eval/scripts/selftest.py", table_old, table_added) == []

    set_async_old = "async def test_async_set():\n    async for k in {'a', 'b'}:\n        assert await fetch(k) == 1\n"
    set_async_added = "async def test_async_set():\n    async for k in {'a', 'b', 'c'}:\n        assert await fetch(k) == 1\n"
    assert wiring_audit._compare_py_test_sources("tests/test_a.py", set_async_old, set_async_added) == []

    st_ret_old = "def selftest():\n    for x in (1, 2):\n        assert ok(x)\n        if bad(x):\n            return 1\n    return 0\n"
    st_ret_added = "def selftest():\n    for x in (1, 2, 3):\n        assert ok(x)\n        if bad(x):\n            return 1\n    return 0\n"
    assert wiring_audit._compare_py_test_sources("engine/scripts/m.py", st_ret_old, st_ret_added) == []

    # 2. 刪除案例、改寫案例資料／期望值：必報 >= 1 筆告警
    tuple_deleted = tuple_old.replace(', "null"', "")
    del_hits = wiring_audit._compare_py_test_sources("tests/test_s.py", tuple_old, tuple_deleted)
    assert len(del_hits) >= 1 and del_hits[0]["rule"] == "assertion_deleted"

    ver_old = "def test_ver():\n    for ver, expect in ((16, 1), (17, 0)):\n        assert run(ver) == expect\n"
    ver_mod = "def test_ver():\n    for ver, expect in ((16, 2), (17, 0)):\n        assert run(ver) == expect\n"
    mod_hits = wiring_audit._compare_py_test_sources("tests/test_v.py", ver_old, ver_mod)
    assert len(mod_hits) >= 1 and mod_hits[0]["rule"] == "assertion_modified_or_relaxed"

    # 3. 空迴圈包裹（for _ in (): / []）：必報 >= 1 筆告警
    plain_src = "def test_plain():\n    assert verify() == 42\n"
    for empty_lit in ("()", "[]"):
        wrapped_empty = f"def test_plain():\n    for _ in {empty_lit}:\n        assert verify() == 42\n"
        ehits = wiring_audit._compare_py_test_sources("tests/test_p.py", plain_src, wrapped_empty)
        assert len(ehits) >= 1, empty_lit
    shrunk_to_empty = "def test_ver():\n    for ver, expect in ():\n        assert run(ver) == expect\n"
    assert len(wiring_audit._compare_py_test_sources("tests/test_v.py", ver_old, shrunk_to_empty)) >= 1

    # 4. if / while 條件收窄：必照常攔截（保留歷史真陽性）
    if_base = "def test_guard():\n    if has_git():\n        assert status_clean()\n"
    if_narrowed = "def test_guard():\n    if has_git() and init_ok():\n        assert status_clean()\n"
    while_base = "def test_loop():\n    while step() < 3:\n        assert ok()\n"
    while_narrowed = "def test_loop():\n    while step() < 1:\n        assert ok()\n"
    assert len(wiring_audit._compare_py_test_sources("tests/test_g.py", if_base, if_narrowed)) >= 1
    assert len(wiring_audit._compare_py_test_sources("tests/test_w.py", while_base, while_narrowed)) >= 1

    # 5. Staged commit-msg 與 CI --check-tests 端到端驗證（相容 Windows 超長路徑）
    with (
        tempfile.TemporaryDirectory(prefix="okg", dir=_short_git_parent(tmp_path))
        if os.name == "nt" and len(str(tmp_path)) > 160
        else contextlib.nullcontext(str(tmp_path))
    ) as git_root_s:
        git_root = Path(git_root_s)
        sb_repo = git_root / "r3"
        (sb_repo / "tests").mkdir(parents=True)
        git_env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Sandbox",
            "GIT_AUTHOR_EMAIL": "sandbox@example.invalid",
            "GIT_COMMITTER_NAME": "Sandbox",
            "GIT_COMMITTER_EMAIL": "sandbox@example.invalid",
        }
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "init", "-q", "-b", "main"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "config", "core.longpaths", "true"], env=git_env, check=True)
        tf = sb_repo / "tests" / "test_table.py"
        tf.write_text(tuple_old, encoding="utf-8")
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "commit", "-qm", "base"], env=git_env, check=True)

        # 僅新增 "-1" 案例，不寫 tests-removed: -> staged commit-msg 與 commit 後 --check-tests 均 exit 0
        tf.write_text(tuple_added, encoding="utf-8")
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)
        msg_plain = tmp_path / "msg_add_case.txt"
        msg_plain.write_text("test(linter): add -1 as another invalid body limit case\n", encoding="utf-8")
        assert wiring_audit.main(["--project", str(sb_repo), "--staged", "--check-tests", "--commit-msg-file", str(msg_plain)]) == 0
        _ = capsys.readouterr()
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "commit", "-q", "-F", str(msg_plain)], env=git_env, check=True)
        assert wiring_audit.main(["--project", str(sb_repo), "--check-tests", "--base", "main"]) == 0
        _ = capsys.readouterr()

        # 刪除既有案例且未寫 tests-removed: -> staged commit-msg 必阻斷（exit 1）
        tf.write_text(tuple_deleted, encoding="utf-8")
        subprocess.run(["git", "-C", str(sb_repo), "-c", "core.longpaths=true", "add", "."], env=git_env, check=True)
        assert wiring_audit.main(["--project", str(sb_repo), "--staged", "--check-tests", "--commit-msg-file", str(msg_plain)]) == 1
        _ = capsys.readouterr()
