"""OmniKit F-03（git core.hooksPath ＋ main 分支保護健檢）與 Anti-Rot v1.1 5 筆 P0 盲區回歸測試。"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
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
