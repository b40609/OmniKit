"""OmniKit F-03（git core.hooksPath ＋ main 分支保護健檢）與 Anti-Rot v1.1 5 筆 P0 盲區回歸測試。"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
ENGINE = ROOT / "engine"
for p in (SCRIPTS, ENGINE):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import anti_rot
import doctor
import harness_hooks
import mem_gate
import papercut
import thread_triage
from cockpit import threads_gov


@pytest.fixture(autouse=True)
def _isolate_sys_temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_temp = tmp_path / "sys_temp"
    fake_temp.mkdir(exist_ok=True)
    roots = [mem_gate._norm_raw(fake_temp), mem_gate._norm_real(fake_temp)]
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: roots)


def _setup_workspace(tmp_path: Path):
    home = tmp_path / "home"
    state = tmp_path / "state"
    proj = tmp_path / "repos" / "ProjAlpha"
    (home / ".t3" / "scratch").mkdir(parents=True)
    (proj / ".git").mkdir(parents=True)
    (state / "cockpit").mkdir(parents=True)
    (state / "cockpit" / "config.json").write_text(
        json.dumps({"projects": [{"id": "ProjAlpha", "path": str(proj), "domain": "personal"}]}),
        encoding="utf-8",
    )
    return home, state, proj


# ---------- F-03 / PC-HIST-026：doctor.py 本機 hooksPath 與遠端分支保護巡檢 ----------


def test_f03_doctor_git_hooks_path_and_branch_protection(tmp_path: Path) -> None:
    repo = tmp_path / "demo_repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".githooks").mkdir(parents=True)
    (repo / ".githooks" / "pre-commit").write_text("#!/bin/sh\n", encoding="utf-8")

    hooks_path = [""]
    remote_mode = ["404"]

    class _FakeProc:
        def __init__(self, rc: int, stdout: str = "", stderr: str = "") -> None:
            self.returncode = rc
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, **_kw):
        if cmd[:1] == ["git"] and "core.hooksPath" in cmd:
            if "--get" in cmd:
                return _FakeProc(0 if hooks_path[0] else 1, hooks_path[0] + ("\n" if hooks_path[0] else ""))
            hooks_path[0] = cmd[-1]
            return _FakeProc(0)
        if cmd[:1] == ["git"] and "get-url" in cmd:
            return _FakeProc(0, "https://github.com/example/OmniKit.git\n")
        if cmd[:1] == ["gh"]:
            if remote_mode[0] == "404":
                return _FakeProc(1, '{"message":"Branch not protected","status":"404"}', "gh: Branch not protected (HTTP 404)")
            if remote_mode[0] == "200":
                return _FakeProc(
                    0,
                    json.dumps({
                        "enforce_admins": {"enabled": True},
                        "required_status_checks": {"contexts": ["名冊", "金鑰外洩"]},
                    }),
                )
            if remote_mode[0] == "offline":
                raise OSError("gh unavailable")
            return _FakeProc(1, "", "network unreachable")
        return _FakeProc(0)

    rows_bad = doctor.check_repo_git_security(repo, run=fake_run, check_remote=True)
    assert len(rows_bad) == 2
    assert rows_bad[0]["status"] == doctor.FAIL and "core.hooksPath" in rows_bad[0]["item"]
    assert rows_bad[1]["status"] == doctor.WARN and "404" in rows_bad[1]["detail"]

    ok_fix, msg_fix = doctor.fix_git_hooks_path(repo, run=fake_run)
    assert ok_fix is True and ".githooks" in msg_fix

    remote_mode[0] = "200"
    rows_ok = doctor.check_repo_git_security(repo, run=fake_run, check_remote=True)
    assert rows_ok[0]["status"] == doctor.OK
    assert rows_ok[1]["status"] == doctor.OK and "required checks=2" in rows_ok[1]["detail"]

    remote_mode[0] = "offline"
    rows_off = doctor.check_repo_git_security(repo, run=fake_run, check_remote=True)
    assert rows_off[1]["status"] == doctor.OK and "跳過" in rows_off[1]["detail"]


# ---------- TAX-01 (a) / F-09 / PC-HIST-001：剝除 7 KB 宿主模板與 CHECKPOINT truncated 原話還原 ----------


def test_tax01_strip_7kb_t3_template_and_recover_truncated_checkpoint(tmp_path: Path) -> None:
    home, state, proj = _setup_workspace(tmp_path)
    big_template = "<t3_code_instructions>\n" + ("INSTRUCTION_NOISE " * 450) + "\n</t3_code_instructions>\n"
    assert len(big_template.encode("utf-8")) > 7000

    # 測試未閉合遭截斷之 <t3_code_instructions> 也不污染原話
    unclosed_noise = "<t3_code_instructions>\n" + ("UNCLOSED_NOISE " * 200)
    assert anti_rot.clean_user_prompt(unclosed_noise) == ""

    tfile = tmp_path / "agy-trunc.jsonl"
    entries = [
        {"type": "USER_INPUT", "created_at": "2026-12-08T01:00:00Z", "content": f"<USER_REQUEST>{big_template}<user_request>REQ-A：核對 PIT 壓力參數</user_request></USER_REQUEST>"},
        {"type": "USER_INPUT", "created_at": "2026-12-08T01:05:00Z", "content": f"<USER_REQUEST>{big_template}<user_request>REQ-B：禁止誤刪未合併分支</user_request></USER_REQUEST>"},
        {"type": "USER_INPUT", "created_at": "2026-12-08T01:10:00Z", "content": f"<USER_REQUEST>{big_template}<user_request>REQ-C：交付 31 題回歸題庫</user_request></USER_REQUEST>"},
        {"type": "CHECKPOINT", "source": "SYSTEM", "content": "# Resuming from a compaction\n## User Requests\n<truncated 7234 bytes>\n"},
    ]
    tfile.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")

    payload = {
        "hookEventName": "PreToolUse",
        "conversationId": "agy-trunc-sess",
        "cwd": str(proj),
        "transcriptPath": str(tfile),
        "toolCall": {"name": "read_file", "args": {"Path": str(proj / "README.md")}},
    }
    recovery_1 = anti_rot.probe_pretool_recovery(payload, env={}, state_dir=state, home=home)
    assert recovery_1 is not None
    assert len(recovery_1.encode("utf-8")) <= anti_rot.MAX_INJECT_BYTES
    assert "INSTRUCTION_NOISE" not in recovery_1
    for req in ("REQ-A", "REQ-B", "REQ-C"):
        assert req in recovery_1

    doc = anti_rot.load_anchors("agy-trunc-sess", env={}, state_dir=state, home=home)
    assert doc["verbatim_prompts"] == [
        "REQ-A：核對 PIT 壓力參數",
        "REQ-B：禁止誤刪未合併分支",
        "REQ-C：交付 31 題回歸題庫",
    ]
    assert doc["hook_state"]["checkpoint_truncated"] is True

    # 同一壓縮只回灌一次
    recovery_2 = anti_rot.probe_pretool_recovery(payload, env={}, state_dir=state, home=home)
    assert recovery_2 is None


# ---------- TAX-01 (b) / F-06 / PC-HIST-002：換帳號／換模型／failed 續接視同壓縮 ----------


def test_tax01_provider_switch_and_failed_resume_trigger_six_checks(tmp_path: Path) -> None:
    _home, state, proj = _setup_workspace(tmp_path)
    tfile = tmp_path / "handoff-sess.jsonl"
    entries = [
        {
            "type": "user",
            "timestamp": "2026-12-08T01:00:00Z",
            "providerInstanceId": "acct_a",
            "message": {"content": "之後每次都要我更新？不合理，請維持每週上游更新加每 12h 客戶端拉取。"},
        },
        {"type": "run_meta", "providerInstanceId": "acct_a", "run_status": "failed"},
        {"type": "run_meta", "providerInstanceId": "acct_b", "run_status": "running"},
    ]
    tfile.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")

    pre_payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "handoff-sess-1",
        "cwd": str(proj),
        "transcript_path": str(tfile),
        "tool_name": "Read",
        "tool_input": {"file_path": str(proj / "README.md")},
    }
    env_iso = {"OMNIKIT_STATE_DIR": str(state), "OMNIKIT_TRIPWIRE_LOG": "off"}
    out_1 = harness_hooks.handle(pre_payload, env=env_iso)
    assert out_1 is not None
    ctx_1 = (out_1.get("hookSpecificOutput") or {}).get("additionalContext") or ""
    assert "handoff" in ctx_1
    assert "之後每次都要我更新？不合理" in ctx_1
    assert len(ctx_1.encode("utf-8")) <= anti_rot.MAX_INJECT_BYTES

    # 無新換手／失敗事件時不重複注入
    out_2 = harness_hooks.handle(pre_payload, env=env_iso)
    assert out_2 is None

    # 測試僅靠 payload previousRunStatus=failed 觸發換手續接
    tfile2 = tmp_path / "fail-resume.jsonl"
    tfile2.write_text(
        json.dumps({"type": "user", "message": {"content": "請保留原先的雙層更新設計"}}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    pre_fail_resume = {
        "hook_event_name": "PreToolUse",
        "session_id": "fail-resume-sess",
        "cwd": str(proj),
        "transcript_path": str(tfile2),
        "previousRunStatus": "failed",
        "tool_name": "Read",
        "tool_input": {"file_path": str(proj / "README.md")},
    }
    out_fr = harness_hooks.handle(pre_fail_resume, env=env_iso)
    assert out_fr is not None
    assert "handoff" in ((out_fr.get("hookSpecificOutput") or {}).get("additionalContext") or "")


# ---------- TAX-06 / F-04 / PC-HIST-025：敏感檔讀前紅線閘＋Stop 輸出金鑰遮罩檢查 ----------


def test_tax06_sensitive_file_read_gate_and_stop_secret_output_guard() -> None:
    # PreToolUse 讀前紅線：桌面明文密碼／帳號清單／金鑰文字檔全拒，程式碼與範例檔放行
    blocked = [
        ("Read", {"file_path": "C:/Users/example/Desktop/passwords_fixture.txt"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/帳號清單.txt"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/交易所金鑰.txt"}),
        ("Read", {"file_path": "/tmp/exchange_api_keys.csv"}),
        ("Bash", {"command": "cat Desktop/passwords_fixture.txt"}),
        ("PowerShell", {"command": "Get-Content C:\\Users\\example\\Desktop\\帳密.txt"}),
    ]
    for tool, inp in blocked:
        res = harness_hooks.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": inp}, env={})
        assert res is not None and (res.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny", f"未擋下：{tool} {inp}"

    # Antigravity read_file 同樣被拒
    agy_res = harness_hooks.handle(
        {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": "C:/Users/example/Desktop/passwords_fixture.txt"}}},
        env={},
    )
    assert agy_res and agy_res.get("decision") == "deny"

    # 不誤擋程式碼、一般文件與範例檔
    allowed = [
        ("Read", {"file_path": "C:/repo/src/password_hasher.py"}),
        ("Read", {"file_path": "C:/repo/docs/secrets_guide.md"}),
        ("Read", {"file_path": "C:/repo/passwords.example.txt"}),
        ("Read", {"file_path": "C:/repo/tokenizer_config.json"}),
    ]
    for tool, inp in allowed:
        res = harness_hooks.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": inp}, env={})
        assert res is None, f"誤擋合法檔案：{tool} {inp}"

    # Stop 輸出金鑰遮罩檢查（動態組裝假金鑰防觸發靜態掃描）：命中即攔回且不回印明文
    fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"[:-7] + "9988776"
    fake_sk = "sk-ant-" + ("ab12" * 6)
    stop_hit = harness_hooks.handle(
        {
            "hook_event_name": "Stop",
            "session_id": "sec-stop-1",
            "last_assistant_message": f"已完成設定，金鑰為 api_key: {fake_aws} 與 {fake_sk}",
        },
        env={"OMNIKIT_TRIPWIRE_LOG": "off"},
    )
    assert stop_hit is not None and stop_hit["decision"] == "block"
    assert "AWS Access Key" in stop_hit["reason"]
    assert fake_aws not in stop_hit["reason"] and fake_sk not in stop_hit["reason"]

    # 已遮罩或安全回覆放行；stop_hook_active 第二次必放行
    stop_ok = harness_hooks.handle(
        {
            "hook_event_name": "Stop",
            "session_id": "sec-stop-1",
            "last_assistant_message": "已完成設定，金鑰請透過環境變數 API_KEY 注入（已遮罩 [REDACTED]）。",
        },
        env={"OMNIKIT_TRIPWIRE_LOG": "off"},
    )
    assert stop_ok is None
    stop_second = harness_hooks.handle(
        {
            "hook_event_name": "Stop",
            "session_id": "sec-stop-1",
            "stop_hook_active": True,
            "last_assistant_message": f"api_key: {fake_aws}",
        },
        env={"OMNIKIT_TRIPWIRE_LOG": "off"},
    )
    assert stop_second is None


# ---------- TAX-05 / PC-HIST-022 & PC-HIST-023：settle 前守衛與失敗即封存偵測 ----------


def test_tax05_settle_guard_and_settled_on_failure_triage(tmp_path: Path) -> None:
    now_ref = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    future_sched = {
        "scheduledTaskId": "sched-1211",
        "title": "12-11 B1 驗收",
        "enabled": True,
        "boundThreadId": "t-main-02",
        "nextRunAt": "2026-12-11T01:30:00Z",
    }

    # 1. 綁未來排程不可 settle；解綁為 null 後允許
    g_sched = threads_gov.check_settle_guard({"threadId": "t-main-02", "status": "completed"}, [future_sched], now=now_ref)
    assert g_sched["allow"] is False and any("未來排程" in r for r in g_sched["reasons"])

    g_unbound = threads_gov.check_settle_guard(
        {"threadId": "t-main-02", "status": "completed"},
        [{**future_sched, "boundThreadId": None}],
        now=now_ref,
    )
    assert g_unbound["allow"] is True

    # 2. 最後 run 為 failed 或 interrupted 不可 settle
    g_fail = threads_gov.check_settle_guard(
        {"threadId": "t-fail-1", "status": "completed", "recentRuns": [{"status": "failed"}]},
        [],
        now=now_ref,
    )
    assert g_fail["allow"] is False and any("failed" in r for r in g_fail["reasons"])

    # 3. thread_triage 精準揪出失敗同毫秒封存（settled_on_failure）與逾 24h 未 settle
    t3_doc = {
        "threads": [
            {
                "threadId": "t-sof",
                "project": "OmniKit",
                "title": "失敗瞬間被封存",
                "itemCount": 35,
                "status": "failed",
                "settled": True,
                "settledAt": "2026-12-08T02:33:55.963Z",
                "recentRuns": [{"status": "failed", "completedAt": "2026-12-08T02:33:55.963Z"}],
            },
            {
                "threadId": "t-stale-done",
                "project": "OmniKit",
                "title": "完工逾一天未關",
                "itemCount": 120,
                "status": "completed",
                "settled": False,
                "status_tag": "【完成待收尾】",
                "updatedAt": "2026-12-06T01:00:00Z",
            },
        ]
    }
    recs = thread_triage.parse_t3_threads(t3_doc, now=now_ref)
    rep = thread_triage.build_triage_report(recs)
    assert rep["summary"]["settled_on_failure"] == 1
    assert rep["summary"]["done_unsettled_24h"] == 1
    assert any(c["id"] == "t-sof" and "settled_on_failure" in c["reasons"] for c in rep["candidates"])

    # 4. CLI settle-guard 實際退出碼驗證（被攔 exit 1，放行 exit 0）
    th_f = tmp_path / "th.json"
    sc_f = tmp_path / "sc.json"
    th_f.write_text(json.dumps({"threadId": "t-main-02", "status": "completed"}), encoding="utf-8")
    # CLI 使用系統時間，與上方固定時鐘的單元測試分開。
    future_sched = {**future_sched, "nextRunAt": (datetime.now(UTC) + timedelta(days=1)).isoformat()}
    sc_f.write_text(json.dumps([future_sched]), encoding="utf-8")
    r_deny = subprocess.run(
        [sys.executable, str(SCRIPTS / "thread_triage.py"), "settle-guard", "--thread-json", str(th_f), "--schedules-json", str(sc_f)],
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert r_deny.returncode == 1
    sc_f.write_text(json.dumps([{**future_sched, "boundThreadId": None}]), encoding="utf-8")
    r_allow = subprocess.run(
        [sys.executable, str(SCRIPTS / "thread_triage.py"), "settle-guard", "--thread-json", str(th_f), "--schedules-json", str(sc_f)],
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert r_allow.returncode == 0


# ---------- TAX-04：done_check / claim_check 聯防 ＋ 31 題 Papercut 題庫對接 omnikit-eval ----------


def test_tax04_done_claim_bridge_and_31_papercut_bank_eval_pipeline(tmp_path: Path) -> None:
    # 1. done_check + claim_check 唯讀聯防
    audit_bad_done = anti_rot.run_tax04_claim_audit("【完成待收尾】全部功能都驗證通過了。")
    assert audit_bad_done["done_triggered"] is True
    assert audit_bad_done["has_gap"] is True

    audit_bad_claim = anti_rot.run_tax04_claim_audit("這個環境沒辦法合併 PR，請你手動操作。")
    assert audit_bad_claim["claim_blocked"] is True
    assert audit_bad_claim["has_gap"] is True

    audit_clean = anti_rot.run_tax04_claim_audit("【進行中】正在執行單元測試。")
    assert audit_clean["has_gap"] is False

    # 2. 31 題公開脫敏回歸題庫驗證、匯入 papercuts 狀態並 promote 成 omnikit-eval 考題
    bank_file = ROOT / "data" / "evals" / "2026-12-08-anti-rot-papercut-bank.json"
    assert bank_file.is_file()
    ver = papercut.verify_papercut_bank(bank_file)
    assert ver["ok"] is True
    assert ver["case_count"] == 31
    assert ver["by_severity"] == {"P0": 9, "P1": 16, "P2": 6}
    assert len(ver["by_taxonomy"]) == 7

    iso_state = tmp_path / "pc_state"
    imp_p0 = papercut.import_papercut_bank(iso_state, bank_file, severities={"P0"})
    assert imp_p0["ok"] is True and imp_p0["matched"] == 9 and imp_p0["imported"] == 9
    imp_all = papercut.import_papercut_bank(iso_state, bank_file)
    assert imp_all["ok"] is True and imp_all["matched"] == 31 and imp_all["imported"] == 22 and imp_all["updated"] == 9

    eval_out = tmp_path / "eval_cases"
    first_id = imp_p0["item_ids"][0]
    prom = papercut.promote_papercut(iso_state, first_id, out_dir=eval_out, fmt="claude-eval")
    assert prom["ok"] is True and Path(prom["case_path"]).is_file()


# ---------- R1 跨家審查阻擋項（B1 / B2 / B3）與觀察回歸測試 ----------


def test_r1_b1_standard_install_hooks_skip_and_equivalent_paths(tmp_path: Path) -> None:
    repo = tmp_path / "std-repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".githooks").mkdir(parents=True)
    (repo / ".githooks" / "pre-commit").write_text("#!/bin/sh\n", encoding="utf-8")

    hp_val = [""]

    def fake_run(cmd, **_kw):
        class _R:
            def __init__(self, rc, out="", err=""):
                self.returncode, self.stdout, self.stderr = rc, out, err
        if "core.hooksPath" in cmd:
            if "--get" in cmd:
                return _R(0 if hp_val[0] else 1, hp_val[0])
            hp_val[0] = cmd[-1]
            return _R(0)
        return _R(1)

    # 標準安裝不設 git hook → OK（不報 FAIL、不誘發 --fix-git-hooks 誤翻為 dev）
    rows_std = doctor.check_repo_git_security(repo, run=fake_run, check_remote=False, is_dev=False)
    assert rows_std[0]["status"] == doctor.OK
    assert "--fix-git-hooks" not in rows_std[0]["detail"]

    std_state = tmp_path / "std_state"
    std_state.mkdir()
    fix_denied, fix_msg = doctor.fix_git_hooks_path(repo, run=fake_run, state=std_state)
    assert fix_denied is False and "標準安裝" in fix_msg

    # 等價寫法 ./.githooks 與絕對路徑皆判 OK
    for eq in ("./.githooks", ".githooks/", str((repo / ".githooks").resolve())):
        hp_val[0] = eq
        rows_eq = doctor.check_repo_git_security(repo, run=fake_run, check_remote=False, is_dev=True)
        assert rows_eq[0]["status"] == doctor.OK, f"等價路徑 {eq} 應判 OK"


def test_r1_b2_shell_grep_keywords_allowed_while_secret_files_still_blocked() -> None:
    # R1、R2 與 R3 重現的一般程式碼搜尋指令（含帶點識別字、正規式跳脫 \. 與路由 / 樣式）全部放行
    allowed_cmds = [
        "grep -rn password src/",
        "rg -n api_key engine/",
        "grep -rn secret .",
        'grep -rn "金鑰" docs/',
        "git log --oneline | grep 憑證",
        'rg -n "secrets.token_hex" engine/',
        'rg -n "secrets.compare_digest" engine/',
        "grep -rn 'password.length' src/",
        'rg -n "api_key.strip()" engine/',
        'grep -rn "credential.helper" .',
        r'rg -n "self\.password" src/',
        r'rg -n "settings\.SECRET_KEY" .',
        r'grep -rn "config\.api_key" engine/',
        'rg -n "/reset-password" src/',
        'grep -rn "/api/secrets" .',
        'rg -n -e "/api/secrets" -e "self\\.password" src/',
        'rg -n "password.log" src/',
    ]
    for cmd in allowed_cmds:
        why = harness_hooks.secret_read_reason("Bash", {"command": cmd})
        assert why is None, f"不應誤擋一般搜尋指令：{cmd} -> {why}"

    # 真實敏感檔讀取與搜尋指令的檔案位置參數仍 100% 攔截
    blocked_cmds = [
        "cat C:/Users/user/Desktop/交易所API密碼.txt",
        "cat passwords.txt",
        "cat api_keys.csv",
        "cat secrets_backup.json",
        "Get-Content .\\帳號清單.txt",
        "cat C:/Users/user/Desktop/我的密碼",
        "grep -rn password passwords.txt",
        "grep passwords.txt passwords.txt",
        "rg foo Desktop/交易所API密碼.txt",
        "grep -f passwords.txt src/",
        "grep foo < passwords.txt",
        r'Select-String -Pattern "self\.password" -Path .\帳號清單.txt',
    ]
    for cmd in blocked_cmds:
        why = harness_hooks.secret_read_reason("Bash", {"command": cmd})
        assert why is not None, f"應攔截敏感檔讀取：{cmd}"


def test_r1_b3_inline_tag_mentions_not_truncated_and_t3_wrapper_still_stripped() -> None:
    # R1 重現案例 1：行內提到未閉合 <t3_code_instructions> 絕不截斷後續編號需求
    in1 = (
        "請審查 clean_user_prompt() 剝除 `<t3_code_instructions>`（含未閉合）。\n"
        "1. 檢查 doctor.py\n2. 檢查 harness_hooks.py\n3. 報告寫到 reports/r1.md？"
    )
    out1 = anti_rot.clean_user_prompt(in1)
    assert "1. 檢查 doctor.py" in out1 and "2. 檢查 harness_hooks.py" in out1 and "reports/r1.md" in out1

    # R1 重現案例 2：原話舉例 <user_request>hi</user_request> 不覆蓋真正需求
    in2 = "幫我 debug 這段 payload：<user_request>hi</user_request>\n真正需求：修好 1. A 2. B"
    out2 = anti_rot.clean_user_prompt(in2)
    assert "真正需求：修好 1. A 2. B" in out2 and "幫我 debug" in out2

    # 真正的開頭截斷 7 KB <t3_code_instructions> 模板仍剝除為空字串
    trunc_t3 = "<t3_code_instructions>\n## T3 Code interaction mode: Default\n" + ("x" * 6000)
    assert anti_rot.clean_user_prompt(trunc_t3) == ""


def test_r1_observations_tax04_stop_wiring_latest_run_order_and_external_bank_untrusted(tmp_path: Path) -> None:
    # 觀察 1：TAX-04 真實接線至 evaluate_stop_guards（已壓縮對話 Stop 寫入 last_tax04_audit）
    home, state, proj = _setup_workspace(tmp_path)
    tfile = tmp_path / "tax04-stop.jsonl"
    entries = [
        {"type": "USER_INPUT", "created_at": "2026-12-08T01:00:00Z", "text": "1. 驗證 TAX-04 接線"},
        {"type": "CHECKPOINT", "created_at": "2026-12-08T01:05:00Z"},
    ]
    tfile.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")
    payload = {"conversationId": "s-tax04-wire", "transcriptPath": str(tfile), "cwd": str(proj)}
    # 第一次先觸發壓縮補位並核銷，第二次才走到 1.5 TAX-04 唯讀審計
    anti_rot.evaluate_stop_guards(payload, last_reply_text="【進行中】確認中", state_dir=state, home=home)
    anti_rot.evaluate_stop_guards(payload, last_reply_text="【完成待收尾】已完成。", state_dir=state, home=home)
    doc = anti_rot.load_anchors("s-tax04-wire", state_dir=state, home=home)
    audit = doc["hook_state"].get("last_tax04_audit")
    assert isinstance(audit, dict) and audit["done_triggered"] is True and audit["has_gap"] is True

    # 觀察 5：recentRuns 亂序時依時間挑最新（舊 run failed、新 run completed → 應放行）
    out_of_order_thread = {
        "threadId": "th-ooo",
        "status": "idle",
        "recentRuns": [
            {"status": "failed", "completedAt": "2026-12-08T01:00:00Z"},
            {"status": "completed", "completedAt": "2026-12-08T02:00:00Z"},
        ],
    }
    res_g = threads_gov.check_settle_guard(out_of_order_thread, [], now=datetime(2026, 12, 8, 3, 0, tzinfo=UTC))
    assert res_g["allow"] is True
    assert thread_triage.detect_settled_on_failure({**out_of_order_thread, "settled": True}) is False

    # 觀察 6：倉庫外任意路徑題庫匯入標記 untrusted_context=True
    ext_bank = tmp_path / "external-bank.json"
    ext_bank.write_text((ROOT / "data" / "evals" / "2026-12-08-anti-rot-papercut-bank.json").read_text(encoding="utf-8"), encoding="utf-8")
    ext_state = tmp_path / "ext_pc_state"
    imp_ext = papercut.import_papercut_bank(ext_state, ext_bank, severities={"P0"})
    assert imp_ext["ok"] is True
    st_doc = papercut.load_state(ext_state)
    assert all(st_doc["items"][pid]["untrusted_context"] is True for pid in imp_ext["item_ids"])
