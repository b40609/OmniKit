"""Lens 3 P0 護欄回歸測試（HH-01..04, CC-01..02, DC-01..03/05, D-01/02/05/10, A-01..03, P-07, M-01..05）。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import account_pool
import accounts
import claim_check
import dispatch
import done_check
import harness_hooks
import mem_gate
import profiles
import sync


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }


def _git_run(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), "-c", "core.longpaths=true", *args],
        check=True,
        env=_git_env(),
    )


@contextmanager
def _short_work_dir(tmp_path: Path):
    """Windows CI 會把 pytest tmp_path 拉超過 260 字元導致 git -C chdir 失敗；需要 git repo 時自動使用短暫存目錄。"""
    if os.name != "nt" or len(str(tmp_path)) <= 120:
        yield tmp_path
        return
    base = Path(os.environ.get("RUNNER_TEMP") or os.environ.get("SystemDrive", "C:") + "\\Windows\\Temp")
    if not base.is_dir() or len(str(base)) > 80:
        base = Path(tempfile.gettempdir())
    short = Path(tempfile.mkdtemp(prefix="okp0-", dir=str(base)))
    try:
        yield short
    finally:
        shutil.rmtree(short, ignore_errors=True)


# ---------- HH-01..04：harness_hooks.py ----------

@pytest.mark.parametrize(
    "cmd",
    [
        'git commit "--no-verify" -m x',
        'git commit "-n" -m x',
        '"git" commit --no-verify -m x',
        'git -c "core.hooksPath=/dev/null" commit -m x',
        'git config core.hooksPath "/dev/null" && git commit -m x',
        "bash -lc 'git commit --no-verify -m x'",
        '/bin/bash -ilc "git commit -n -m x"',
        'echo "$(git commit --no-verify -m x)"',
        'HUSKY="0" git commit -m x',
        "git commit -u --no-verify -m x",
        "git commit --untracked-files -n -m x",
        "git commit -au -n -m x",
    ],
)
def test_hh01_quoted_and_nested_shell_git_bypass_blocked(cmd: str) -> None:
    res = harness_hooks.handle(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}},
        env={},
    )
    assert res is not None and res["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "cmd",
    [
        "git commit -m 'fix: handle -n flag and --no-verify docs'",
        'git commit -m "--no-verify"',
        'git commit -am "--no-verify"',
        'git commit -F"notes" --dry-run',
        "git commit -Fnotes --dry-run",
        'git commit -m"ordinary note" --dry-run',
        "git commit --dry-run --mess -n",
        'git config core.hooksPath ".githooks"',
        "bash -lc 'git status'",
        'git commit -m "ok" # --no-verify',
    ],
)
def test_hh01_legitimate_git_commands_allowed(cmd: str) -> None:
    res = harness_hooks.handle(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}},
        env={},
    )
    assert res is None


def test_hh02_antigravity_uppercase_args_and_edits_enforced(tmp_path: Path) -> None:
    r_read = harness_hooks.handle(
        {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": "C:/proj/.env"}}},
        env={},
    )
    assert r_read == {"decision": "deny", "reason": r_read["reason"]}

    r_grep = harness_hooks.handle(
        {"hookEventName": "PreToolUse", "toolCall": {"name": "grep_search", "args": {"Path": "C:/proj/.env"}}},
        env={},
    )
    assert r_grep is not None and r_grep.get("decision") == "deny"

    relax_toml = '[tool.ruff.lint]\nignore = ["F401", "E501", "F841", "E722"]\n'
    r_write = harness_hooks.handle(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(tmp_path / "pyproject.toml"), "Content": relax_toml},
            },
        },
        env={},
    )
    assert r_write is not None and r_write.get("decision") == "deny"

    r_edit = harness_hooks.handle(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "edit_file",
                "args": {"Path": str(tmp_path / "pyproject.toml"), "Target": "", "Replacement": relax_toml},
            },
        },
        env={},
    )
    assert r_edit is not None and r_edit.get("decision") == "deny"

    r_edits = harness_hooks.handle(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(tmp_path / "pyproject.toml"),
                    "Edits": [{"Target": "", "Replacement": relax_toml}],
                },
            },
        },
        env={},
    )
    assert r_edits is not None and r_edits.get("decision") == "deny"

    py = tmp_path / "bad.py"
    py.write_text("import os\n", encoding="utf-8")
    state_env = {"OMNIKIT_STATE_DIR": str(tmp_path / "st")}
    harness_hooks.handle(
        {
            "hookEventName": "PostToolUse",
            "sessionId": "ag-upper",
            "toolCall": {"name": "edit_file", "args": {"Path": str(py), "Target": "a", "Replacement": "b"}},
        },
        env=state_env,
    )
    r_stop = harness_hooks.handle(
        {"hookEventName": "Stop", "sessionId": "ag-upper"},
        runner=lambda c: (1, f"{c[-1]}:1:8: F401 unused\n"),
        env=state_env,
    )
    assert r_stop is not None and r_stop.get("decision") == "continue"


@pytest.mark.parametrize(
    "cmd",
    [
        "cat ~/.t3/caches/antigravity_x.json # account_pool.py",
        "cat ~/.t3/caches/antigravity_x.json account_pool.py",
        "python -c \"print(open('~/.t3/caches/antigravity_x.json').read())\" # account_pool.py",
        "python /tmp/untrusted/account_pool.py ~/.t3/caches/antigravity_x.json",
        "python /tmp/unrelated/engine/scripts/account_pool.py ~/.t3/caches/antigravity_x.json",
    ],
)
def test_hh03_own_readers_cannot_be_bypassed_by_comment_or_arg(cmd: str) -> None:
    res = harness_hooks.handle(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}},
        env={},
    )
    assert res is not None and res["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "cmd",
    [
        "uv run engine/scripts/account_pool.py status",
        "uv run python engine/scripts/account_pool.py usage --cache ~/.t3/caches/antigravity_x.json",
        "uv run --with pyyaml python engine/scripts/account_pool.py status",
        "uv --cache-dir C:/tmp/uvc run engine/scripts/account_pool.py usage --cache ~/.t3/caches/antigravity_x.json",
    ],
)
def test_hh03_legitimate_account_pool_reader_allowed(cmd: str) -> None:
    res = harness_hooks.handle(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}},
        env={},
    )
    assert res is None


def test_hh03_uv_directory_updates_relative_script_cwd(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    rel = "engine/scripts/account_pool.py"
    for form in (
        ["uv", "run", "--directory", str(ROOT), "python", rel],
        ["uv", "--directory", str(ROOT), "run", "python", rel],
        ["uv", "run", f"--directory={ROOT}", "python", rel],
    ):
        assert harness_hooks._is_own_reader_command(form, cwd=str(outside)) is True
    # 反方向：在 repo 內透過 --directory 指向倉外，絕不可誤信
    assert harness_hooks._is_own_reader_command(
        ["uv", "run", "--directory", str(outside), "python", rel],
        cwd=str(ROOT),
    ) is False
    # 缺值或空值 fail-closed
    assert harness_hooks._is_own_reader_command(["uv", "run", "--directory="], cwd=str(ROOT)) is False


# ---------- CC-01..02, DC-05, HH-04：BOM stdin 與 claim_check 箭頭 ----------

def test_cc01_arrow_in_prose_still_blocks_unverified_claims() -> None:
    msg = "這裡沒有 T3 工具 => 所以我沒辦法派給 T3，請你手動開對話。"
    res = claim_check.check(msg)
    assert res.block is True and len(res.claims) >= 2

    ret_msg = "return 值沒有工具 => 請你手動操作"
    assert claim_check.check(ret_msg).block is True

    js_line = "const fn = (x) => { return 'no tools'; }"
    assert claim_check.check(js_line).block is False


@pytest.mark.parametrize(
    ("fname", "payload"),
    [
        ("claim_check.py", {"hook_event_name": "Stop", "last_assistant_message": "這裡沒有工具，請你手動操作。"}),
        ("done_check.py", {"hook_event_name": "Stop", "last_assistant_message": "【完成待收尾】全部修好了"}),
        (
            "harness_hooks.py",
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "git commit --no-verify -m x"},
            },
        ),
    ],
)
def test_hooks_accept_utf8_bom_stdin_without_fail_open(fname: str, payload: dict) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("OMNIKIT_")}
    env["OMNIKIT_DONE_CHECK"] = "block"
    env["OMNIKIT_TRIPWIRE_LOG"] = "off"
    raw = b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False).encode("utf-8")
    proc = subprocess.run([sys.executable, str(SCRIPTS / fname)], input=raw, capture_output=True, env=env, check=False)
    assert proc.returncode == 0
    assert len(proc.stdout) > 0


# ---------- DC-01..03：done_check.py ----------

def test_dc01_cjk_filenames_caught_even_with_quotepath_true(tmp_path: Path) -> None:
    with _short_work_dir(tmp_path) as work:
        repo = work / "proj"
        repo.mkdir()
        _git_run(repo, "init", "-q")
        _git_run(repo, "config", "core.quotepath", "true")

        cjk_test = repo / "tests" / "test_中文.py"
        cjk_test.parent.mkdir(parents=True)
        cjk_test.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        _git_run(repo, "add", ".")
        _git_run(repo, "commit", "-q", "-m", "init")

        skip_mark = "@" + "pytest.mark.skip"
        cjk_test.write_text(f"import pytest\n{skip_mark}(reason='cheat')\ndef test_ok():\n    assert False\n", encoding="utf-8")
        cjk_new = repo / "tests" / "test_新增中文.py"
        cjk_new.write_text(f"import pytest\n{skip_mark}\ndef test_new():\n    assert False\n", encoding="utf-8")

        touched = {"tests/test_中文.py", "tests/test_新增中文.py"}
        res = done_check.check(
            done_check.RECEIPT_OK,
            cwd=str(repo),
            touched_files=touched,
            session_scoped=True,
            session_committed=False,
        )
        rules = {rule for rule, _ in res.problems}
        assert "git-dirty" in rules
        assert "fake-green" in rules
        assert done_check.fakegreen_problems(str(repo), only_files={"tests/test_新增中文.py"})


def test_dc02_dc03_kit_yaml_bom_indent_comment_and_env_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    st_bom = tmp_path / "st_bom"
    st_bom.mkdir()
    (st_bom / "kit.yaml").write_bytes(
        b"\xef\xbb\xbfactive_profile: personal\nprofiles:\n  default:\n    done_check: log\n  personal:\n    done_check: block\n"
    )
    assert done_check.mode_of({"OMNIKIT_STATE_DIR": str(st_bom)}) == "block"

    st_ind = tmp_path / "st_ind"
    st_ind.mkdir()
    (st_ind / "kit.yaml").write_text(
        "active_profile: default\nprofiles:\n    default:\n        done_check: block\n",
        encoding="utf-8",
    )
    assert done_check.mode_of({"OMNIKIT_STATE_DIR": str(st_ind)}) == "block"

    st_cmt = tmp_path / "st_cmt"
    st_cmt.mkdir()
    (st_cmt / "kit.yaml").write_text(
        'active_profile: default # comment\n'
        'profiles: # user profiles\n'
        '  default: # target\n'
        '    description: "tag \\" # quoted" # trailing\n'
        '    custom:\n'
        '      done_check: "off"\n'
        '    done_check: block # strict\n',
        encoding="utf-8",
    )
    assert done_check.mode_of({"OMNIKIT_STATE_DIR": str(st_cmt)}) == "block"

    # 隔離 env={} 不得偷讀全域 os.environ["OMNIKIT_STATE_DIR"]
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(st_cmt))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "empty_home")
    assert done_check.mode_of({}) == "log"


# ---------- D-01, D-02, D-05, D-10：dispatch.py ----------

def test_d01_d02_breaker_casefold_project_and_explicit_unscoped() -> None:
    pol = dispatch.policy(profiles.DATA)
    hist = [
        {
            "schema_version": 2,
            "origin": "field",
            "project": "OmniKit",
            "work_id": "pr-42",
            "role": "reviewer",
            "verdict": "pass",
            "subject_pass": False,
            "model_ok": True,
        },
    ] * 3

    with pytest.raises(SystemExit):
        dispatch.enforce_review_circuit_breaker(
            pol, hist, (), task="major-change", author_class="claude-opus", work_id="pr-42", project="omnikit"
        )

    for sentinel in ("__unscoped__", "__UNSCOPED__"):
        with pytest.raises(SystemExit):
            dispatch.enforce_review_circuit_breaker(
                pol, hist, (), task="major-change", author_class="claude-opus", work_id=sentinel, project="OmniKit"
            )

    # _DEFAULT_PROJ 大小寫變體與哨兵對齊，不歸零
    default_pends = [
        {"project": "_DEFAULT_PROJ", "role": "reviewer", "work_id": "demo", "brief_id": str(i)}
        for i in range(3)
    ]
    assert dispatch.count_work_reviews(pol, pendings=default_pends, work_id="demo", project="_DEFAULT_PROJ") == 3


def test_d05_read_log_bom_nondict_and_cp950_safe(tmp_path: Path) -> None:
    pol = dispatch.policy(profiles.DATA)

    p_bom = tmp_path / "bom.jsonl"
    p_bom.write_bytes(b'\xef\xbb\xbf{"task":"docs","verdict":"pass"}\n{"task":"docs","verdict":"pass"}\n')
    rows_bom, bad_bom = dispatch.read_log(p_bom)
    assert len(rows_bom) == 2 and bad_bom == 0

    p_nd = tmp_path / "nondict.jsonl"
    p_nd.write_text('{"task":"docs","verdict":"pass"}\nnull\n123\n[]\n', encoding="utf-8")
    rows_nd, bad_nd = dispatch.read_log(p_nd)
    assert len(rows_nd) == 1 and bad_nd == 3
    st = dispatch.stats(pol, rows_nd)
    assert st["total"] == 1

    p_cp = tmp_path / "cp950.jsonl"
    p_cp.write_bytes('{"task":"docs","note":"測試中文"}\n'.encode("cp950") + b'{"task":"docs","verdict":"pass"}\n')
    rows_cp, bad_cp = dispatch.read_log(p_cp)
    assert len(rows_cp) == 1 and bad_cp == 1


def test_d10_stale_pending_ignored_without_disk_mutation(tmp_path: Path) -> None:
    pol = dispatch.policy(profiles.DATA)
    pdir = dispatch.pending_dir(tmp_path)
    pdir.mkdir(parents=True)
    old_ts = time.time() - 30 * 86400
    created = []
    for i in range(3):
        fp = pdir / f"b20261101-00000{i}-aaaaaa.json"
        fp.write_text(
            json.dumps(
                {
                    "brief_id": fp.stem,
                    "ts": "2026-11-01T00:00:00+00:00",
                    "task": "major-change",
                    "level": "high",
                    "target": "review",
                    "role": "reviewer",
                    "class": "gemini-carbon",
                    "model": "gemini-4-carbon",
                    "thinking": "high",
                    "channel": "delegate_task",
                    "instance": "ag_main",
                    "project": "Demo",
                    "work_id": "stale-work",
                }
            ),
            encoding="utf-8",
        )
        os.utime(fp, (old_ts, old_ts))
        created.append(fp)

    pends = dispatch.list_pending(tmp_path)
    assert pends == []
    # list_pending 唯讀不刪檔（符合 fs_guard）
    assert all(fp.is_file() for fp in created)
    res = dispatch.enforce_review_circuit_breaker(
        pol, (), pends, task="major-change", author_class="claude-opus", work_id="stale-work", project="Demo"
    )
    assert res["rounds_used"] == 0 and res["next_round"] == 1


# ---------- A-01..03：accounts.py ----------

def test_a01_a02_a03_accounts_fail_closed_and_bom_safe(tmp_path: Path) -> None:
    terms = {
        "checked": "2026-12-01",
        "default_auth": {"claudeAgent": "subscription"},
        "terms": {
            "claudeAgent": {
                "subscription": {"verdict": "caution", "auto_dispatch": "needs_ack", "auto_select": "needs_ack", "source": "x"}
            }
        },
    }
    t3 = {
        "cl_typo_scope": {"driver": "claudeAgent", "label": "S", "enabled": True, "auth_mode": None},
        "cl_bad_date": {"driver": "claudeAgent", "label": "D", "enabled": True, "auth_mode": None},
    }
    mine = {
        "instances": {
            "cl_typo_scope": {
                "driver": "claudeAgent",
                "classes": ["claude-opus"],
                "owner": "self",
                "tos_ack": "2026-12-01",
                "usage_scope": "manual",
            },
            "cl_bad_date": {
                "driver": "claudeAgent",
                "classes": ["claude-opus"],
                "owner": "self",
                "tos_ack": "2026-12-01",
                "access_ends": "2026/11/01",
            },
            "cl_list_scope": {
                "driver": "claudeAgent",
                "classes": ["claude-opus"],
                "owner": "self",
                "tos_ack": "2026-12-01",
                "usage_scope": [],
            },
        }
    }
    t3["cl_list_scope"] = {"driver": "claudeAgent", "label": "L", "enabled": True, "auth_mode": None}
    rows = accounts.by_id(accounts.registry(t3, mine, terms, now=datetime(2026, 12, 4, tzinfo=UTC)))
    assert rows["cl_typo_scope"]["auto"][0] is False
    assert rows["cl_bad_date"]["auto"][0] is False
    assert rows["cl_list_scope"]["auto"][0] is False

    ud = tmp_path / "userdata"
    ud.mkdir()
    (ud / "settings.json").write_bytes(b'\xef\xbb\xbf{"providerInstances":{"ag":{"driver":"antigravity"}}}')
    got = accounts.t3_instances(ud)
    assert isinstance(got, dict) and "ag" in got

    (ud / "settings.json").write_text('{"providerInstances":{"demo":{"driver":"codex","config":{"env":["bad"],"authMethod":["demo"]}}}}', encoding="utf-8")
    got_nested = accounts.t3_instances(ud)
    assert isinstance(got_nested, dict) and "demo" in got_nested
    reg_nested = accounts.registry(got_nested, {}, {})
    assert len(reg_nested) == 1 and reg_nested[0]["id"] == "demo" and reg_nested[0]["auto"][0] is False

    (ud / "usage-model-rates.json").write_text('{"document":{"provider/demo":{"successor_model":["bad"]}}}', encoding="utf-8")
    assert accounts.rates_index(ud) == {}

    (ud / "settings.json").write_text("[]", encoding="utf-8")
    assert accounts.t3_instances(ud) is None


# ---------- P-07：account_pool.py ----------

def test_p07_load_state_bom_and_corrupt_preserve_tos_banned(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 4, 6, 0, 0, tzinfo=UTC)
    st = tmp_path / "st_bom"
    account_pool.record_error(st, "ag_banned", "tos_banned", reason="403 TOS_VIOLATION", now=t0)
    sp = account_pool.state_path(st)
    sp.write_bytes(b"\xef\xbb\xbf" + sp.read_bytes())

    loaded = account_pool.load_state(st)
    assert "ag_banned" in loaded["accounts"] and loaded["accounts"]["ag_banned"]["tos_banned"] is not None
    account_pool.set_paused(st, "ag_other", True, "temp", now=t0)
    after = account_pool.load_state(st)
    assert after["accounts"]["ag_banned"]["tos_banned"] is not None
    assert after["accounts"]["ag_other"]["paused"] is True

    # 真正損毀的非空檔案必須標 _unreadable，拒寫以防抹除原檔
    st_bad = tmp_path / "st_bad"
    sp_bad = account_pool.state_path(st_bad)
    sp_bad.parent.mkdir(parents=True)
    raw_bad = b'{"accounts":{"ag_banned":{"tos_banned":{}}}\xff'
    sp_bad.write_bytes(raw_bad)
    doc_bad = account_pool.load_state(st_bad)
    assert doc_bad.get("_unreadable") is True
    account_pool.set_paused(st_bad, "ag_other", True, "temp", now=t0)
    assert sp_bad.read_bytes() == raw_bad

    # 結構損毀（如 accounts 為 list）也須標 _unreadable 不可覆寫
    st_shape = tmp_path / "st_shape"
    sp_shape = account_pool.state_path(st_shape)
    sp_shape.parent.mkdir(parents=True)
    raw_shape = b'{"accounts":[]}'
    sp_shape.write_bytes(raw_shape)
    assert account_pool.load_state(st_shape).get("_unreadable") is True
    account_pool.set_paused(st_shape, "ag_other", True, "temp", now=t0)
    assert sp_shape.read_bytes() == raw_shape


# ---------- M-01..05：mem_gate.py ----------

def test_m01_m02_m03_m04_m05_mem_gate_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _short_work_dir(tmp_path) as work:
        fake_temp = work / "sys_temp"
        fake_temp.mkdir()
        temp_roots = [mem_gate._norm_raw(fake_temp), mem_gate._norm_real(fake_temp)]
        monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: temp_roots)

        home = work / "home"
        state = home / ".omnikit"
        proj = work / "workspace" / "OmniKit"
        proj.mkdir(parents=True)
        _git_run(proj, "init", "-q")
        (proj / "a.txt").write_text("ok\n", encoding="utf-8")
        _git_run(proj, "add", "a.txt")
        _git_run(proj, "commit", "-q", "-m", "init")

        # M-01：T3 亂數目錄名但分支含 review/blind 必擋；一般分支照常放行
        t3_blind = home / ".t3" / "worktrees" / "OmniKit" / "t3-9f2ca280-1de50457"
        t3_blind.parent.mkdir(parents=True, exist_ok=True)
        _git_run(proj, "worktree", "add", "-q", "-b", "t3/review-blind-audit", str(t3_blind))
        t3_feat = home / ".t3" / "worktrees" / "OmniKit" / "t3-11223344-aabbccdd"
        _git_run(proj, "worktree", "add", "-q", "-b", "t3/feat-normal", str(t3_feat))
        projects = [{"project_id": "OmniKit", "root": str(proj), "domain": "personal"}]

        ok_blind, r_blind, _ = mem_gate.should_inject({"cwd": str(t3_blind)}, env={}, state_dir=state, home=home, projects=projects)
        assert ok_blind is False and r_blind.startswith("G6:blind_worktree_branch:")

        ok_feat, r_feat, _ = mem_gate.should_inject({"cwd": str(t3_feat)}, env={}, state_dir=state, home=home, projects=projects)
        assert ok_feat is True and r_feat == "G5:whitelisted_worktree"

        # M-02：指向主 repo 的 blind-review junction 在 G4 之前即被 G6 擋下
        blind_junc = home / ".t3" / "worktrees" / "OmniKit" / "blind-review"
        try:
            sync.make_dir_link(proj, blind_junc)
            ok_j, r_j, _ = mem_gate.should_inject({"cwd": str(blind_junc)}, env={}, state_dir=state, home=home, projects=projects)
            assert ok_j is False and r_j.startswith("G6:blind_worktree_token:")
        finally:
            if sync.is_link(blind_junc):
                sync.remove_dir_link(blind_junc)

        # M-03：NOW.md 路徑含半形括號不截斷
        app_a = work / "Work (2026)" / "AppA"
        unrelated = work / "Work" / "UnrelatedProject"
        app_a.mkdir(parents=True)
        unrelated.mkdir(parents=True)
        now_f = state / "status" / "AppA" / "NOW.md"
        now_f.parent.mkdir(parents=True)
        now_f.write_text(f"# AppA\n- 專案路徑：{app_a}\n", encoding="utf-8")

        ok_unrel, _, _ = mem_gate.should_inject({"cwd": str(unrelated)}, env={}, state_dir=state, home=home)
        assert ok_unrel is False
        ok_app, _, hit_app = mem_gate.should_inject({"cwd": str(app_a)}, env={}, state_dir=state, home=home)
        assert ok_app is True and hit_app["project_id"] == "AppA"

        # M-03 延伸：反引號包裹的暫時不可用含括號路徑不得退化成父目錄
        offline_dir = work / "Work" / "Offline (2026)"
        now_off = state / "status" / "OfflineProj" / "NOW.md"
        now_off.parent.mkdir(parents=True)
        now_off.write_text(f"# OfflineProj\n- 專案路徑：`{offline_dir}`\n", encoding="utf-8")
        regs_off = {p["project_id"]: p["root"] for p in mem_gate.registered_projects(state, env={})}
        assert regs_off["OfflineProj"] == str(offline_dir)

        # M-04：infer_domain 尊重傳入 env，不偷讀全域 os.environ
        monkeypatch.delenv("OMNIKIT_DOMAIN_RULES", raising=False)
        clean_proj = work / "CleanApp"
        clean_proj.mkdir()
        (state / "status" / "CleanApp").mkdir(parents=True)
        (state / "status" / "CleanApp" / "NOW.md").write_text(f"# CleanApp\n- 專案路徑：{clean_proj}\n", encoding="utf-8")
        ok_dom, _, hit_dom = mem_gate.should_inject(
            {"cwd": str(clean_proj)},
            env={"OMNIKIT_DOMAIN_RULES": "cleanapp=work"},
            state_dir=state,
            home=home,
        )
        assert ok_dom is True and hit_dom["domain"] == "work"

        # M-05：T3CODE_HOME 底下的 scratch/ 必被 G3 攔截
        custom_t3 = work / "custom_t3"
        scratch_junc = custom_t3 / "scratch" / "blind-eval"
        scratch_junc.parent.mkdir(parents=True)
        try:
            sync.make_dir_link(clean_proj, scratch_junc)
            ok_sc, r_sc, _ = mem_gate.should_inject(
                {"cwd": str(scratch_junc)},
                env={"T3CODE_HOME": str(custom_t3)},
                state_dir=state,
                home=home,
                projects=[{"project_id": "CleanApp", "root": str(clean_proj), "domain": "personal"}],
            )
            assert ok_sc is False and r_sc == "G3:isolated_root"
        finally:
            if sync.is_link(scratch_junc):
                sync.remove_dir_link(scratch_junc)
