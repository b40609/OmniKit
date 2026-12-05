"""工作包 A（2026-12-05）確定性護欄回歸測試：
1. 測試指令接 pipe 的假綠燈在 PreToolUse 攔截（Bash 與 PowerShell，含複合指令）。
2. harness_hooks／claim_check 靜默失效照樣回 0，但記到 hook-errors.jsonl 並由 doctor 顯示。
3. status.py save 非 --json 模式印出 warnings。

PowerShell 規則範圍的依據（2026-12-05 這台 Windows 11 實測，pwsh 7.6.10 與 Windows PowerShell 5.1.26100）：
  pwsh -NoProfile -Command "& python -c 'import sys; print(1); sys.exit(1)' | Select-Object -First 5 | Out-Null; $LASTEXITCODE"  → 1
  pwsh -NoProfile -Command "& python -c 'import sys; print(1); sys.exit(1)' | Select-String 1 | Out-Null; $LASTEXITCODE"       → 1
  pwsh -NoProfile -Command "& python -c 'import sys; print(1); sys.exit(1)' | findstr 1 | Out-Null; $LASTEXITCODE"             → 0
  pwsh -NoProfile -Command "& python -c 'import sys; print(1); sys.exit(1)' | & 'C:\\Program Files\\Git\\usr\\bin\\tail.exe' -n 5 | Out-Null; $LASTEXITCODE" → 0
  （powershell 5.1 結果相同；行程結束碼四種都是 1，因為 -Command 看 $?）
Claude Code 的 PowerShell 工具在指令後補 `$_ec = if ($null -ne $LASTEXITCODE) { $LASTEXITCODE } elseif ($?) { 0 } else { 1 }`
當回報的結束碼（claude.exe 內 buildExecCommand），所以接原生過濾指令會回報 0（假綠燈），cmdlet 收尾保留 1。
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import claim_check
import doctor
import harness_hooks as hh
import status as status_mod


def _pre(tool: str, command: str, env: dict | None = None, sid: str = ""):
    return hh.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "session_id": sid,
                      "tool_input": {"command": command}}, env={} if env is None else env)


def _denied(r) -> bool:
    return bool(r) and r.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


# ---------- 1. pipe 假綠燈 ----------

BASH_BLOCK = [
    "pytest | tail -n 20",
    "uv run pytest tests -q | tail -5",
    "python -m pytest -x 2>&1 | grep FAILED",
    "py -m pytest | findstr FAILED",
    "python3 -m unittest discover | tail",
    "npm test | head",
    "npm run test | tee out.log",
    "npm run test:unit | tail",
    "pnpm test | rg fail",
    "yarn test | tail",
    "bun test | tail",
    "cargo test | tail",
    "go test ./... | grep -v ok",
    "vitest run | tail",
    "npx vitest run | tail",
    "jest | tail",
    "uv run --with pytest --with pyyaml --with jsonschema python -m pytest tests -q | tail -n 5",
    "uv run engine/scripts/doctor.py --selftest | tail -3",
    # 官方 Code Mode 文件提到的複合形狀
    "cd 'app' && pytest | tail -n 20",
    "cd app\npytest -q | tail -n 3",
    "pytest | tail; echo done",
    "pytest | tail || exit 1",
    "pytest |& tail",
    "bash -c 'pytest | tail'",
    "set -o pipefail; bash -c 'pytest | tail'",  # 外層 pipefail 不會傳進 bash -c 的新 shell
    "set -o pipefail; set +o pipefail; pytest | tail",
]
BASH_ALLOW = [
    "set -o pipefail && pytest | tail",
    "set -o pipefail; pytest | tail -n 20",
    "set -euo pipefail; pytest | tail -n 20",
    "set -eo pipefail\npytest | tail",
    "set -Eeuxo pipefail; uv run pytest | tail",
    "pytest | tail; echo ${PIPESTATUS[0]}",
    "pytest | tail; exit ${PIPESTATUS[0]}",
    "pytest | tail; echo $pipestatus[1]",
    "bash -o pipefail -c 'pytest | tail'",
    "bash -lc 'set -o pipefail; pytest | tail'",
    'echo "pytest | tail"',
    "echo 'npm test | head' > notes.txt",
    "pytest || tail log.txt",
    "git log | head",
    "rg foo | tail",
    "cat log | grep pytest | tail",
    "npm run build | tail",
    "go vet ./... | head",
    "python script.py | tail",
    "pytest -q --tb=short",
    "pytest > out.txt 2>&1; tail out.txt",
]
PS_BLOCK = [
    "python -m pytest | findstr FAILED",
    "pytest | tail -n 20",
    "uv run pytest | Select-Object -Last 5 | findstr x",
    "npm test | tee.exe log.txt",
    "cd app; npm test | grep fail",
]
PS_ALLOW = [
    "python -m pytest | Select-Object -Last 20",
    "pytest | Select-String FAILED",
    "npm test | Tee-Object -FilePath log.txt",
    "pytest | tee log.txt",  # tee 在 PowerShell 是 Tee-Object 別名
    "pytest | Out-String",
    "git log | findstr fix",
    "Write-Output 'pytest | findstr x'",
]


@pytest.mark.parametrize("command", BASH_BLOCK)
def test_bash_test_pipe_without_pipefail_is_denied(command: str) -> None:
    r = _pre("Bash", command)
    assert _denied(r), command
    reason = r["hookSpecificOutput"]["permissionDecisionReason"]
    assert "假綠燈" in reason and "pipefail" in reason and "OMNIKIT_PIPE_GUARD=allow" in reason


@pytest.mark.parametrize("command", BASH_ALLOW)
def test_bash_pipe_guard_does_not_overblock(command: str) -> None:
    assert _pre("Bash", command) is None, command


@pytest.mark.parametrize("command", PS_BLOCK)
def test_powershell_native_filter_pipe_is_denied(command: str) -> None:
    assert _denied(_pre("PowerShell", command)), command


@pytest.mark.parametrize("command", PS_ALLOW)
def test_powershell_cmdlet_tail_keeps_lastexitcode(command: str) -> None:
    assert _pre("PowerShell", command) is None, command


def test_pipe_guard_escape_hatch_and_antigravity() -> None:
    assert _pre("Bash", "pytest | tail", env={"OMNIKIT_PIPE_GUARD": "allow"}) is None
    assert _pre("Bash", "pytest | tail", env={"OMNIKIT_PIPE_GUARD": "off"}) is None
    agy = hh.handle({"hookEventName": "PreToolUse",
                     "toolCall": {"name": "run_command", "args": {"CommandLine": "cd app && npm test | tail -n 20"}}}, env={})
    assert agy.get("decision") == "deny" and "pipefail" in agy.get("reason", "")
    agy_ok = hh.handle({"hookEventName": "PreToolUse",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "set -o pipefail; npm test | tail"}}}, env={})
    assert agy_ok == {"decision": "allow"}


def test_pipe_guard_records_tripwire_without_command_text(tmp_path: Path) -> None:
    env = {"OMNIKIT_STATE_DIR": str(tmp_path)}
    assert _denied(_pre("Bash", "pytest --secret-flag | tail", env=env, sid="s-pipe"))
    hits = (tmp_path / "harness" / "tripwire-hits.jsonl").read_text("utf-8")
    rows = [json.loads(x) for x in hits.splitlines()]
    assert [r["rule"] for r in rows] == ["pipe-mask"]
    assert "secret-flag" not in hits and "pytest" not in hits


def test_segment_ops_keep_pipe_vs_or_and_old_split_unchanged() -> None:
    ops = hh._split_shell_segments_ops("a | b || c && d; e\nf")
    assert ops == [("a", "|"), ("b", "||"), ("c", "&&"), ("d", ";"), ("e", "\n"), ("f", "")]
    assert hh._split_shell_segments("a | b || c && d; e\nf") == ["a", "b", "c", "d", "e", "f"]
    assert hh._split_shell_segments('echo "x | y" | tail') == ['echo "x | y"', "tail"]


def test_existing_bypass_guard_still_wins() -> None:
    r = _pre("Bash", "git commit --no-verify -m x && pytest | tail")
    assert _denied(r) and "--no-verify" in r["hookSpecificOutput"]["permissionDecisionReason"]


# ---------- 2. hook 靜默失效計數 ----------

class _FakeStdin:
    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("OMNIKIT_STATE", raising=False)
    monkeypatch.delenv("OMNIKIT_HARNESS", raising=False)
    monkeypatch.delenv("OMNIKIT_CLAIM_CHECK", raising=False)
    return tmp_path


def _error_rows(state: Path) -> list[dict]:
    p = state / "harness" / "hook-errors.jsonl"
    return [json.loads(x) for x in p.read_text("utf-8").splitlines()] if p.is_file() else []


def test_harness_main_fake_exception_fail_open_and_counted(state: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def boom(_data):
        raise RuntimeError("injected harness failure")
    monkeypatch.setattr(hh, "handle", boom)
    monkeypatch.setattr(sys, "stdin", _FakeStdin(b'{"hook_event_name": "PreToolUse", "tool_input": {"command": "TOPSECRET"}}'))
    assert hh.main() == 0
    rows = _error_rows(state)
    assert len(rows) == 1
    assert rows[0]["hook"] == "harness_hooks" and rows[0]["exc_type"] == "RuntimeError"
    assert set(rows[0]) == {"ts", "hook", "exc_type", "msg"}
    assert "TOPSECRET" not in (state / "harness" / "hook-errors.jsonl").read_text("utf-8")
    doc = doctor.check_hook_errors(state)
    assert doc[0]["status"] == doctor.WARN
    assert "harness_hooks=1" in doc[0]["detail"] and "RuntimeError" in doc[0]["detail"]


def test_claim_check_main_fake_exception_fail_open_and_counted(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_text):
        raise ValueError("injected claim failure")
    monkeypatch.setattr(claim_check, "check", boom)
    monkeypatch.setattr(sys, "stdin", _FakeStdin(json.dumps({"last_assistant_message": "使用者私訊內容"}).encode("utf-8")))
    assert claim_check.main() == 0
    monkeypatch.setattr(sys, "stdin", _FakeStdin(json.dumps({"last_assistant_message": "第二次"}).encode("utf-8")))
    assert claim_check.main() == 0
    rows = _error_rows(state)
    assert [r["hook"] for r in rows] == ["claim_check", "claim_check"]
    assert rows[0]["exc_type"] == "ValueError"
    assert "使用者私訊內容" not in (state / "harness" / "hook-errors.jsonl").read_text("utf-8")
    doc = doctor.check_hook_errors(state)
    assert doc[0]["status"] == doctor.WARN and "claim_check=2" in doc[0]["detail"] and "ValueError" in doc[0]["detail"]
    assert any("hook 靜默失效計數" in line for line in doctor.report(doc))


def test_hook_error_message_truncated_and_long_tokens_redacted(state: Path) -> None:
    secret = "sk-" + "A1b2C3d4" * 6
    hh.record_hook_error("harness_hooks", RuntimeError(f"bad {secret} " + "x " * 400))
    row = _error_rows(state)[0]
    assert len(row["msg"]) <= hh.HOOK_ERROR_MSG_MAX
    assert secret not in row["msg"] and "<redacted>" in row["msg"]


def test_hook_error_logging_failure_still_returns_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")  # 狀態目錄其實是檔案：mkdir 會失敗，記錄要安靜略過
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(blocker))
    monkeypatch.delenv("OMNIKIT_HARNESS", raising=False)
    monkeypatch.delenv("OMNIKIT_CLAIM_CHECK", raising=False)
    monkeypatch.setattr(sys, "stdin", _FakeStdin(b"{broken"))
    assert hh.main() == 0
    monkeypatch.setattr(sys, "stdin", _FakeStdin(b"{broken"))
    assert claim_check.main() == 0


def test_doctor_hook_errors_ok_when_none_or_stale(tmp_path: Path) -> None:
    assert doctor.check_hook_errors(tmp_path)[0]["status"] == doctor.OK
    p = tmp_path / "harness" / "hook-errors.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"ts": "2020-01-01T00:00:00Z", "hook": "harness_hooks", "exc_type": "KeyError", "msg": ""}) + "\n"
                 + "not json\n", encoding="utf-8")
    rows = doctor.check_hook_errors(tmp_path)
    assert rows[0]["status"] == doctor.OK and "累計 1 次" in rows[0]["detail"]


def test_doctor_collect_wires_hook_errors() -> None:
    import inspect
    assert "check_hook_errors(env.state)" in inspect.getsource(doctor.collect)


# ---------- 3. status.py save 非 --json 印 warnings ----------

def test_status_text_mode_prints_warnings(monkeypatch: pytest.MonkeyPatch, capsys, tmp_path: Path) -> None:
    fake = {"ok": True, "committed": True, "pushed": False, "mode": "local",
            "warnings": ["OmniKit/NOW.md 有 2 行超過 500 字元"], "note": "已存入本機歷史"}
    monkeypatch.setattr(status_mod, "save_status", lambda **_kw: fake)
    assert status_mod.main(["--state-dir", str(tmp_path), "save", "-m", "x"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "已存入本機歷史"
    assert "警告：OmniKit/NOW.md 有 2 行超過 500 字元" in out


def test_status_json_mode_unchanged_and_no_warning_line_when_empty(monkeypatch: pytest.MonkeyPatch, capsys, tmp_path: Path) -> None:
    fake = {"ok": True, "warnings": ["w1"], "note": "n"}
    monkeypatch.setattr(status_mod, "save_status", lambda **_kw: fake)
    assert status_mod.main(["--state-dir", str(tmp_path), "save", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == fake
    monkeypatch.setattr(status_mod, "save_status", lambda **_kw: {"ok": True, "warnings": [], "note": "n"})
    assert status_mod.main(["--state-dir", str(tmp_path), "save"]) == 0
    assert capsys.readouterr().out.splitlines() == ["n"]
