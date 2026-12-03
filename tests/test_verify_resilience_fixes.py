"""12-03 全產品驗收（專項 B＋主線實測）核心韌性、隱私閘門、盲審與分派回歸測試。

涵蓋 7 項實測缺陷（絕不改動既有考卷斷言）：
1. M1：mem.py 索引損毀時自動重建回傳結果；doctor 明確回報 index_corrupt 與 ok=False。
2. S1：status.py save --push 在無新檔變動但分支 ahead>0 時仍執行 pull --rebase/push，不假回 ok=True。
3. H3：hook_python.py 的 uv fallback 與 shell 退路在腳本不存在時一律 fail-open（exit 0）。
4. P2/P3：privacy_rules.py 與 .githooks 攔截 UTF-16 檔案洩密及 commit message 夾帶私有字串／金鑰。
5. warroom_hook.py：OMNIKIT_BLIND / OMNIKIT_EVAL_ISOLATED / 0/false/no 嚴格 0-byte 靜默。
6. dispatch.py：跨專案 brief --project 不拿當前 cwd 誤報考卷警示；log --from-brief 給外部 instance 不沿用 native channel。
7. pool.py：open_slots 跳過 focus=frozen 槽位（例如 product-research）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import dispatch
import hook_bench
import hook_python as hp
import mem
import pool
import privacy_rules
import status as status_mod
import sync
import validate
import warroom_hook

# ---------- 1. M1: mem.py 索引損毀自癒與 doctor 明確報錯 ----------

@pytest.mark.parametrize("mode", ["zero", "garbage", "truncated", "bitflip"])
def test_mem_m1_corrupt_index_rebuilds_on_recall_and_fails_doctor(tmp_path: Path, mode: str):
    st = tmp_path / "state"
    res = mem.decide(
        st, "DemoM1",
        title="採用中文 bigram 檢索核心",
        why="trigram 對雙字詞召回率為零",
        revisit_when="語料超過五萬筆時重審",
        domain="personal",
    )
    assert res["ok"] is True
    did = res["id"]
    idx_db = mem.mem_dir(st, "DemoM1") / "index.sqlite"
    assert idx_db.is_file()
    raw = idx_db.read_bytes()

    if mode == "zero":
        idx_db.write_bytes(b"")
    elif mode == "garbage":
        idx_db.write_bytes(b"NOT A SQLITE DATABASE HEADER" * 16)
    elif mode == "truncated":
        idx_db.write_bytes(raw[: max(16, len(raw) // 3)])
    else:
        mut = bytearray(raw)
        for i in range(0, len(mut), 97):
            mut[i] ^= 0xFF
        idx_db.write_bytes(bytes(mut))

    # doctor 必須明確區分 corrupt 並給出 ok=False 與修復提示
    doc = mem.doctor_status(st, "DemoM1")
    assert doc["index_corrupt"] is True
    assert doc["ok"] is False
    assert "rebuild" in str(doc.get("hint") or "")

    # CLI doctor 退出碼必為非零
    rc = mem.main(["--state-dir", str(st), "doctor", "--project", "DemoM1", "--json"])
    assert rc == 1

    # recall 必須自動重建並回傳原決策，不可靜默回空清單
    rec = mem.recall(st, "DemoM1", "bigram 檢索", domain="personal")
    assert rec["ok"] is True
    assert any(r["doc_id"] == did for r in rec["results"])

    # 自動重建後 doctor 應恢復健康
    doc_after = mem.doctor_status(st, "DemoM1")
    assert doc_after["index_corrupt"] is False
    assert doc_after["index_stale"] is False
    assert doc_after["ok"] is True


# ---------- 2. S1: status.py save --push 補推未同步的本地 commit ----------

def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.longpaths=true", "-C", str(cwd), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=False,
    )


def test_status_s1_save_push_retries_unpushed_commits_without_new_edits():
    # 使用短前綴 TemporaryDirectory（同 status.py --selftest），避免 pytest 長函式名目錄在 Windows 160 字元中文長路徑下讓 bare git-receive-pack 撞 260 UTF-8 bytes 上限
    with tempfile.TemporaryDirectory(prefix="s1_") as td:
        tmp_path = Path(td)
        bare = tmp_path / "r.git"
        assert _git(tmp_path, "init", "--bare", "-b", "main", str(bare)).returncode == 0
        _git(bare, "--git-dir=.", "config", "core.longpaths", "true")

        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "OmniKit Test",
            "GIT_AUTHOR_EMAIL": "omnikit-test@example.invalid",
            "GIT_COMMITTER_NAME": "OmniKit Test",
            "GIT_COMMITTER_EMAIL": "omnikit-test@example.invalid",
            "GIT_CONFIG_GLOBAL": str(tmp_path / "cfg"),
        }
        (tmp_path / "cfg").write_text("[core]\n\tlongpaths = true\n", encoding="utf-8")

        st_a = tmp_path / "a"
        st_b = tmp_path / "b"
        for st in (st_a, st_b):
            r_init = status_mod.init_status(st, extra_env=git_env)
            assert r_init["initialized"] is True
            rel_bare = os.path.relpath(bare, st / "status")
            r_bind = status_mod.bind_remote(rel_bare, state=st, extra_env=git_env)
            assert r_bind["ok"] is True

        # A 先建立同一檔案並推送
        now_a = st_a / "status" / "ProjS1" / "NOW.md"
        now_a.parent.mkdir(parents=True, exist_ok=True)
        now_a.write_text("# ProjS1\nline=from-A\n", encoding="utf-8")
        r_a = status_mod.save_status(state=st_a, message="A 推送", push=True, extra_env=git_env)
        assert r_a["ok"] is True and r_a["pushed"] is True

        # B 在未拉取前改同一行並 save --push → 衝突未推送（ahead 1 / behind 1）
        now_b = st_b / "status" / "ProjS1" / "NOW.md"
        now_b.parent.mkdir(parents=True, exist_ok=True)
        now_b.write_text("# ProjS1\nline=from-B\n", encoding="utf-8")
        r_b1 = status_mod.save_status(state=st_b, message="B 衝突提交", push=True, extra_env=git_env)
        assert r_b1["ok"] is False and r_b1["committed"] is True and r_b1["pushed"] is False

        # S1 核心重現：B 未再改檔直接重跑 save --push，絕不可假回 ok=True
        r_b2 = status_mod.save_status(state=st_b, message="B 重試推送", push=True, extra_env=git_env)
        assert r_b2["ok"] is False and r_b2["pushed"] is False

        # 另一情境：無衝突但先前只做本機 commit（push=False），之後無新變更呼叫 save --push 應成功補推
        other_a = st_a / "status" / "ProjS1" / "notes.md"
        other_a.write_text("local-first\n", encoding="utf-8")
        r_local = status_mod.save_status(state=st_a, message="先本機提交", push=False, extra_env=git_env)
        assert r_local["ok"] is True and r_local["committed"] is True and r_local["pushed"] is False
        r_retry = status_mod.save_status(state=st_a, message="補推遠端", push=True, extra_env=git_env)
        assert r_retry["ok"] is True and r_retry["committed"] is False and r_retry["pushed"] is True

        # R1 觀察 3 回歸：解除 upstream 後本機與 origin/main 已同步且無新變更，save --push 補綁後應回 pushed=False
        assert _git(st_a / "status", "branch", "--unset-upstream", env=git_env).returncode == 0
        r_sync_only = status_mod.save_status(state=st_a, message="僅補綁不空推", push=True, extra_env=git_env)
        assert r_sync_only["ok"] is True and r_sync_only["committed"] is False and r_sync_only["pushed"] is False
        assert _git(st_a / "status", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", env=git_env).returncode == 0


# ---------- 3. H3: hook_python.py 腳本缺失時 uv fallback 一律 fail-open (exit 0) ----------

def test_hook_h3_missing_script_is_fail_open_across_uv_and_shell_fallbacks(tmp_path: Path):
    uv = hp.uv_path()
    assert uv, "測試環境需要 uv"
    uv_posix = Path(uv).as_posix()
    gone_py = (tmp_path / "gone-python" / ("python.exe" if os.name == "nt" else "python3")).as_posix()
    missing_script = (tmp_path / "missing_hook_script.py").as_posix()
    payload = b'{"hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"git status"}}'

    # 1) uv_command（POSIX / Git Bash 路徑）
    uv_cmd = hp.uv_command(uv_posix, missing_script)
    assert "run --quiet --script" in uv_cmd
    if os.name == "nt":
        bash = hook_bench.git_bash()
        if bash and Path(bash).is_file():
            r_bash = subprocess.run([bash, "-c", uv_cmd], input=payload, capture_output=True, check=False, timeout=60)
            assert r_bash.returncode == 0 and r_bash.stdout == b"", r_bash.stderr
    else:
        r_sh = subprocess.run(["sh", "-c", uv_cmd], input=payload, capture_output=True, check=False, timeout=60)
        assert r_sh.returncode == 0 and r_sh.stdout == b"", r_sh.stderr

    # 2) Windows cmd fallback（cmd_command 與 agy_hook_command fallback）
    if os.name == "nt":
        cmd_fb = hp.cmd_command(gone_py, uv_posix, missing_script)
        r_cmd = subprocess.run(f"cmd /d /s /c \"{cmd_fb}\"", input=payload, capture_output=True, check=False, timeout=60)
        assert r_cmd.returncode == 0 and r_cmd.stdout == b"", r_cmd.stderr
        r_cmd_uv = subprocess.run(
            f"cmd /d /s /c \"{hp.cmd_uv_command(uv_posix, missing_script)}\"",
            input=payload, capture_output=True, check=False, timeout=60,
        )
        assert r_cmd_uv.returncode == 0 and r_cmd_uv.stdout == b"", r_cmd_uv.stderr

    # 3) pwsh fallback（Codex 退路）
    pwsh = shutil.which("pwsh")
    if pwsh:
        ps_fb = hp.pwsh_command(gone_py, uv_posix, missing_script)
        r_ps = subprocess.run([pwsh, "-NoProfile", "-Command", ps_fb], input=payload, capture_output=True, check=False, timeout=60)
        assert r_ps.returncode == 0 and r_ps.stdout == b"", r_ps.stderr

    # 4) sync.agy_hook_command 當腳本為缺失路徑（python_for 回 None 走 uv fallback）也不回 exit 2
    if os.name == "nt":
        agy_missing = sync.agy_hook_command(Path(missing_script))
        r_agy = subprocess.run(f"cmd /d /s /c \"{agy_missing}\"", input=payload, capture_output=True, check=False, timeout=60)
        assert r_agy.returncode == 0 and r_agy.stdout == b"", r_agy.stderr


# ---------- 4. P2 & P3: UTF-16 洩密掃描與 commit-msg 私有字串攔截 ----------

def _make_gitleaks_runner():
    """本機或 CI 具備 gitleaks 時直跑真二進位；無 gitleaks 的純單元測試環境改以合併後 TOML 規則真實比對。"""
    real_gl = privacy_rules.find_gitleaks()
    if real_gl:
        return real_gl, subprocess.run

    def _runner(cmd, **kwargs):
        if cmd and cmd[0] == "git":
            return subprocess.run(cmd, check=kwargs.pop("check", False), **kwargs)
        cfg_idx = cmd.index("--config") + 1
        cfg_path = Path(cmd[cfg_idx])
        target_dir = Path(cmd[-1])
        doc = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        patterns = [r["regex"] for r in doc.get("rules") or [] if r.get("regex")]
        patterns.append(r"AKIA[0-9A-Z]{16}")  # gitleaks 預設 AWS Access Key 規則
        hit = False
        for fp in target_dir.rglob("*"):
            if not fp.is_file():
                continue
            txt = fp.read_text(encoding="utf-8", errors="replace")
            if any(re.search(pat, txt) for pat in patterns):
                hit = True
                break
        return subprocess.CompletedProcess(cmd, 1 if hit else 0, stdout=b"", stderr=b"")

    return str(Path(sys.executable)), _runner


def test_privacy_p2_utf16_staged_and_tree_detects_secret(tmp_path: Path):
    gl_bin, runner = _make_gitleaks_runner()
    repo = tmp_path / "repo_p2"
    repo.mkdir()
    assert _git(repo, "init", "-q").returncode == 0
    # 合成合法格式之假 AWS Access Key（組合字串避免測試檔自身觸發 gitleaks）
    fake_aws = "AKIA" + "IOSFODNN7ABCDEFG"
    secret_file = repo / "leaked-utf16.txt"
    secret_file.write_bytes(f"aws_access_key_id = {fake_aws}\n".encode("utf-16"))
    assert _git(repo, "add", "leaked-utf16.txt").returncode == 0

    rc_staged = privacy_rules.check_utf16(repo=repo, staged=True, environ={}, gitleaks_bin=gl_bin, run=runner)
    assert rc_staged != 0

    rc_tree = privacy_rules.check_utf16(repo=repo, staged=False, environ={}, gitleaks_bin=gl_bin, run=runner)
    assert rc_tree != 0

    # 換成乾淨 UTF-16 文字檔應放行
    secret_file.write_bytes("純乾淨中文說明文字\n".encode("utf-16"))
    assert _git(repo, "add", "leaked-utf16.txt").returncode == 0
    assert privacy_rules.check_utf16(repo=repo, staged=True, environ={}, gitleaks_bin=gl_bin, run=runner) == 0

    # R1 B1 / R2 B1-T 回歸：先提交 200 行乾淨 UTF-16 檔，再 git mv 改名並追加私密字串，鎖定 Git 判定為 R 狀態後必攔截
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "OmniKit Test",
        "GIT_AUTHOR_EMAIL": "omnikit-test@example.invalid",
        "GIT_COMMITTER_NAME": "OmniKit Test",
        "GIT_COMMITTER_EMAIL": "omnikit-test@example.invalid",
    }
    clean_body = "".join(f"乾淨中文說明文字第 {i:03d} 行\n" for i in range(1, 201))
    secret_file.write_bytes(clean_body.encode("utf-16"))
    assert _git(repo, "add", "leaked-utf16.txt", env=git_env).returncode == 0
    assert _git(repo, "commit", "-m", "init clean utf16", env=git_env).returncode == 0
    assert _git(repo, "mv", "leaked-utf16.txt", "renamed-utf16.txt", env=git_env).returncode == 0
    (repo / "renamed-utf16.txt").write_bytes((clean_body + f"aws_access_key_id = {fake_aws}\n").encode("utf-16"))
    assert _git(repo, "add", "renamed-utf16.txt", env=git_env).returncode == 0
    name_status = _git(repo, "diff", "--cached", "--name-status", env=git_env).stdout.strip()
    assert name_status.startswith("R"), f"前提失敗：預期 Git 判定為 R 改名，實際：{name_status}"
    assert privacy_rules.check_utf16(repo=repo, staged=True, environ={}, gitleaks_bin=gl_bin, run=runner) != 0


def test_privacy_p3_commit_msg_blocks_denylist_and_allows_clean(tmp_path: Path):
    gl_bin, runner = _make_gitleaks_runner()
    deny_token = "zz-intranet-secret-host-9941"
    env = {privacy_rules.ENV: deny_token}

    bad_msg = tmp_path / "COMMIT_EDITMSG_BAD"
    bad_msg.write_text(f"chore: sync config from {deny_token}\n", encoding="utf-8")
    assert privacy_rules.check_msg(bad_msg, environ=env, gitleaks_bin=gl_bin, run=runner) != 0

    good_msg = tmp_path / "COMMIT_EDITMSG_GOOD"
    good_msg.write_text("fix(mem): rebuild corrupt sqlite index automatically\n", encoding="utf-8")
    assert privacy_rules.check_msg(good_msg, environ=env, gitleaks_bin=gl_bin, run=runner) == 0

    # R1 觀察 1 回歸：git commit -v 剪刀線以下的 diff 含被刪除之私有字串時，不可誤擋
    verbose_msg = tmp_path / "COMMIT_EDITMSG_VERBOSE"
    verbose_msg.write_text(
        "fix(privacy): remove leaked string\n"
        "# ------------------------ >8 ------------------------\n"
        f"-removed_line = {deny_token}\n",
        encoding="utf-8",
    )
    assert privacy_rules.check_msg(verbose_msg, environ=env, gitleaks_bin=gl_bin, run=runner) == 0

    # 確認 .githooks/commit-msg 存在且已接線
    hook_file = ROOT / ".githooks" / "commit-msg"
    assert hook_file.is_file()
    assert "check-msg" in hook_file.read_text(encoding="utf-8")


# ---------- 5. warroom_hook.py 盲審 0-byte 隔離 ----------

def test_warroom_hook_blind_and_off_values_silent(tmp_path: Path):
    st = tmp_path / "state"
    (st / "cockpit").mkdir(parents=True)
    proj = Path.home() / "omnikit-warroom-blind-test"
    now = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    snap = st / "cockpit" / "snapshot.json"
    doc = {
        "schema_version": 2,
        "generated_at": "2026-12-03T08:30:00+00:00",
        "overview_generated_at": "2026-12-03T08:30:00+00:00",
        "projects": [{"id": "P", "name": "Proj", "path": str(proj)}],
        "attention_queue": [{
            "kind": "needs_me", "project_id": "P", "project_name": "Proj",
            "thread_id": "t1", "title": "重要決策", "status_tag": "【等你決定】",
        }],
    }
    snap.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    stdin = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(proj)})
    base_env = {"OMNIKIT_STATE_DIR": str(st), "TEMP": str(tmp_path), "TMP": str(tmp_path)}

    # 正對照：正常開局有輸出
    assert warroom_hook.decide(stdin, env=base_env, now=now) != ""
    # 盲審與各種關閉旗標必 0-byte 靜默
    for flag, val in (
        ("OMNIKIT_BLIND", "1"),
        ("OMNIKIT_EVAL_ISOLATED", "1"),
        ("OMNIKIT_WARROOM_HOOK", "0"),
        ("OMNIKIT_WARROOM_HOOK", "false"),
        ("OMNIKIT_MEM", "0"),
        ("OMNIKIT_MEM", "no"),
    ):
        assert warroom_hook.decide(stdin, env={**base_env, flag: val}, now=now) == "", f"{flag}={val} 應靜默"


# ---------- 6. dispatch.py 跨專案考卷目標解析與 log --from-brief 外部實例防矛盾 ----------

def test_dispatch_cross_project_dir_and_external_instance_channel(tmp_path: Path):
    st = tmp_path / "state"
    other_repo = tmp_path / "t3-deskcat"
    other_repo.mkdir()
    now_f = st / "status" / "t3-deskcat" / "NOW.md"
    now_f.parent.mkdir(parents=True)
    now_f.write_text(f"- 專案路徑：{other_repo}\n", encoding="utf-8")

    # 同專案回傳 cwd；已登記他專案回傳該專案目錄；未登記他專案回 None（絕不退回 cwd 誤掃 OmniKit）
    cwd_repo = tmp_path / "OmniKit"
    cwd_repo.mkdir()
    assert dispatch._resolve_brief_project_dir(st, "OmniKit", cwd=cwd_repo) == cwd_repo
    assert dispatch._resolve_brief_project_dir(st, "t3-deskcat", cwd=cwd_repo) == other_repo
    assert dispatch._resolve_brief_project_dir(st, "UnknownRepo", cwd=cwd_repo) is None

    # apply_pending：pending 為 native，但呼叫方顯式指定外部 instance 時不沿用 native channel
    pol = {
        "model_classes": {"claude-opus": {"driver": "claude-code", "model": "claude-opus-5-5"}},
        "channels": {},
    }
    pending = {
        "task": "review", "role": "reviewer", "class": "claude-opus",
        "thinking": "xhigh", "channel": "native", "instance": "native",
        "ts": "2026-12-03T01:00:00+00:00",
    }
    args = argparse.Namespace(
        task=None, role=None, cls=None, thinking=None,
        channel=None, instance="claudeAgent", work=None, project=None,
        effort_trial=None, trial=None, control=False, duration_sec=None,
    )
    dispatch.apply_pending(args, pending, pol=pol, now=datetime(2026, 12, 3, 1, 1, tzinfo=UTC))
    assert args.instance == "claudeAgent"
    assert args.channel != "native"
    assert args.channel in dispatch.T3_CHANNELS


# ---------- 7. pool.py open_slots 跳過 frozen 槽位 ----------

def test_pool_open_slots_skips_frozen_slots():
    roster = {
        "modules": [{"id": "research", "kind": "domain"}],
        "slots": [
            {"id": "product-research", "name": "產品研究", "module": "research",
             "focus": "frozen", "search": ["product research"], "answers": {}},
            {"id": "active-slot", "name": "活躍槽位", "module": "research",
             "search": ["active tool"], "answers": {}},
        ],
        "tools": {},
    }
    got = [s["slot"] for s in pool.open_slots(roster)]
    assert "product-research" not in got
    assert "active-slot" in got

    # 真實名冊亦確認 product-research 不再被 open_slots 列為開放
    errors, real_roster = validate.check(ROOT / "data")
    assert not errors
    real_open = {s["slot"] for s in pool.open_slots(real_roster)}
    assert "product-research" not in real_open
