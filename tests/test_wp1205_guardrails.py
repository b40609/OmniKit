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
import os
import subprocess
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
    # R1 P1-3：環境變數含空白值、python -X/-W、uv run 吃值旗標
    'PYTEST_ADDOPTS="-v -s" pytest | tail -n 20',
    'NODE_OPTIONS="--max-old-space-size=4096 --trace-warnings" npm test | tail',
    "python -X utf8 -m pytest | tail -n 20",
    "python -W ignore -m pytest | tail -n 20",
    "uv run -w pyyaml python -m pytest | tail -n 20",
    "uv run --group dev pytest | tail -n 20",
    "uv run --extra test --working-dir app pytest | tail -n 20",
    "uv run -m pytest | tail -n 20",
    "python -X utf8 engine/scripts/doctor.py --selftest | tail",
    "engine/scripts/doctor.py --selftest | tail",
    # R1 P1-4：bash.exe、帶空白引號路徑、-o errexit、PIPESTATUS 假命中、|& 無空白、子 shell pipefail
    "bash.exe -c 'pytest | tail'",
    '"C:/Program Files/Git/bin/bash.exe" -c "pytest | tail"',
    "bash -o errexit -c 'pytest | tail'",
    "bash -o pipefail -c 'set +o pipefail; pytest | tail'",
    "bash -o pipefail +o pipefail -c 'pytest | tail'",
    "pytest tests/test_pipestatus.py | tail -n 20",
    "pytest -k pipestatus | tail -n 20",
    "pytest | grep pipestatus",
    "pytest | tail; echo pipestatus",
    "echo ${PIPESTATUS[0]}; pytest | tail",
    "pytest |&tail -n 5",
    "(set -o pipefail); pytest | tail -n 20",
    "(set -o pipefail && echo ok); pytest | tail -n 20",
    "(set -o pipefail; pytest | tail); pytest | tail",
    "echo $(set -o pipefail); pytest | tail",
    'pwsh -NoProfile -Command "pytest | findstr FAILED"',
    # P1-2 正向防漏：吃值旗標後面真的接 test 仍要擋
    "make -C app test | tail",
    "make -s test | tail",
    "npm --prefix app test | tail",
    "npm -s test | tail",
    "pnpm -C app test | tail",
    "go -C app test ./... | head",
    # R2 P1-1：PIPESTATUS 單引號字面、反斜線跳脫、中間插指令覆寫、子 shell 外讀取
    "python -m unittest __x__ |&tail -n 1; printf '%s\\n' '$PIPESTATUS'",
    'python -m unittest __x__ |&tail -n 1; printf "%s\\n" "\\$PIPESTATUS"',
    "python -m unittest __x__ |&tail -n 1; printf '%s\\n' \\$PIPESTATUS",
    "python -m unittest __x__ |&tail -n 1; printf '%s\\n' $'$PIPESTATUS'",
    'python -m unittest __x__ |&tail -n 1; :; exit "${PIPESTATUS[0]}"',
    'python -m unittest __x__ |&tail -n 1; echo done; exit "${PIPESTATUS[0]}"',
    'python -m unittest __x__ |&tail -n 1; true && exit "${PIPESTATUS[0]}"',
    '(pytest | tail); exit "${PIPESTATUS[0]}"',
    # R2 P1-2：Bash 呼叫 pwsh -Command { ... } script block 與外層接 pipe
    "pwsh -NoProfile -Command { python -m unittest __x__ 2>&1 | findstr FAILED; exit $LASTEXITCODE }",
    "pwsh -NoProfile { python -m unittest __x__ 2>&1 | findstr FAILED; exit $LASTEXITCODE }",
    "bash -c 'pytest' | tail",
    # R3 P1-1：錯讀過濾指令索引、只 echo、或存變數後未傳遞退出碼（實跑皆回 0 假綠燈）
    'python -m unittest __x__ |&tail -n 1; exit "${PIPESTATUS[1]}"',
    "python -m unittest __x__ |&tail -n 1; rc=${PIPESTATUS[0]}; echo done",
    "python -m unittest __x__ |&tail -n 1; rc=${PIPESTATUS[0]}; echo $rc",
    "python -m unittest __x__ |&tail -n 1; rc=${PIPESTATUS[0]}; rc=0; exit $rc",
    "pytest | tail; echo ${PIPESTATUS[0]}",
    "pytest | tail; echo $pipestatus[1]",
    "pytest | tail; rc=$PIPESTATUS",
    'pytest | tail; exit "$pipestatus[2]"',
    'echo hi | pytest | tail; exit "${PIPESTATUS[0]}"',
    # R3 P1-3：env -- 與 timeout 包裝巢狀外殼或直接包測試指令
    "env -- bash -c 'python -m unittest __x__ |&tail -n 1'",
    "env -i LANG=C -- bash -c 'python -m unittest __x__ |&tail -n 1'",
    "timeout 8s bash -c 'python -m unittest __x__ |&tail -n 1'",
    "timeout -k 2s -- 8s env -- bash -c 'python -m unittest __x__ |&tail -n 1'",
    "timeout 8s pytest | tail -n 5",
    "env -- pytest | tail -n 5",
    # wp-1205-a-r3fix R1 補齊：陣列擷取錯索引、|| echo 洗成 0、非算術字面 PIPESTATUS[0]
    'python -m unittest __x__ |&tail -n 1; status=("${PIPESTATUS[@]}"); exit "${status[1]}"',
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -eq 0 ] || echo "tests failed"',
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -eq 0 ] && echo passed || echo failed',
    'python -m unittest __x__ |&tail -n 1; exit "PIPESTATUS[0]"',
    # wp-1205-a-r3fix R2 嚴格窄白名單：|| { echo; exit $?; }、裸 exit、陣列元素覆寫、>= 0、子 shell exit 與條件略過
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -eq 0 ] || { echo "tests failed"; exit $?; }',
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -eq 0 ] || { echo "tests failed"; exit 0; }',
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -eq 0 ] || { echo "tests failed"; exit; }',
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -eq 0 ]; echo done; exit',
    'python -m unittest __x__ |&tail -n 1; status=("${PIPESTATUS[@]}"); status[0]=0; exit "${status[0]}"',
    'python -m unittest __x__ |&tail -n 1; status=("${PIPESTATUS[@]}"); unset status; exit "${status[0]}"',
    "python -m unittest __x__ |&tail -n 1; (( PIPESTATUS[0] >= 0 ))",
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -ge 0 ]',
    "python -m unittest __x__ |&tail -n 1; rc=${PIPESTATUS[0]} echo hi; exit $rc",
    "python -m unittest __x__ |&tail -n 1; rc=${PIPESTATUS[0]}; (exit $rc); echo done",
    "python -m unittest __x__ |&tail -n 1; rc=${PIPESTATUS[0]}; false && exit $rc; echo done",
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -eq 0 ] || { false && exit 1; }',
    # wp-1205-a-r3fix R3 終補：管線結尾 || 在未開 pipefail 時右側不執行（假綠燈），以及算術式 >= 0 防誤放
    'python -m unittest __x__ |&tail -n 1 || exit "${PIPESTATUS[0]}"',
    'python -m unittest __x__ |&tail -n 1 || [ "${PIPESTATUS[0]}" -eq 0 ]',
    "python -m unittest __x__ |&tail -n 1; rc=${PIPESTATUS[0]}; (( rc >= 0 ))",
]
BASH_ALLOW = [
    "set -o pipefail && pytest | tail",
    "set -o pipefail; pytest | tail -n 20",
    "set -euo pipefail; pytest | tail -n 20",
    "set -eo pipefail\npytest | tail",
    "set -Eeuxo pipefail; uv run pytest | tail",
    "pytest | tail; exit ${PIPESTATUS[0]}",
    "pytest | tail; exit $pipestatus[1]",
    "pytest | tail; rc=$PIPESTATUS; exit $rc",
    'pytest | tail; [ "${PIPESTATUS[0]}" -eq 0 ]',
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -eq 0 ] && echo passed',
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -eq 0 ] || exit 1',
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -eq 0 ] || { echo failed; exit 1; }',
    'python -m unittest __x__ |&tail -n 1; [ "${PIPESTATUS[0]}" -eq 0 ] || { rc=$?; echo "tests failed"; exit "$rc"; }',
    "python -m unittest __x__ |&tail -n 1; (( PIPESTATUS[0] == 0 ))",
    "python -m unittest __x__ |&tail -n 1; (( ! PIPESTATUS[0] ))",
    'pytest | tail; status=("${PIPESTATUS[@]}"); exit "${status[0]}"',
    'echo hi | pytest | tail; exit "${PIPESTATUS[1]}"',
    'python -m unittest __x__ |&tail -n 1; exit "${PIPESTATUS[0]}"',
    "python -m unittest __x__ |&tail -n 1; rc=${PIPESTATUS[0]}; echo done; exit $rc",
    '(pytest | tail; exit "${PIPESTATUS[0]}")',
    "command -v pytest | head",
    "command -v bash | head",
    "bash -o pipefail -c 'pytest | tail'",
    "bash -eo pipefail -c 'pytest | tail'",
    "bash -c -o pipefail 'pytest | tail'",
    "bash -lc 'set -o pipefail; pytest | tail'",
    "(set -o pipefail && pytest | tail)",
    "set -o pipefail; (set +o pipefail); pytest | tail",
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
    # R1 P1-2：不誤擋搜尋 --selftest 與含 -C test／--prefix test 目錄參數的正常指令
    "rg -- --selftest engine/scripts | head -n 20",
    "grep -rn -- --selftest engine/ | head",
    "git grep -- --selftest | head",
    "echo --selftest | grep self",
    "make -C test build | tail",
    "make -f test.mk build | tail",
    "go -C test vet ./... | head",
    "npm --prefix test run build | tail",
    "pnpm -C test lint | tail",
    "cargo --manifest-path test/Cargo.toml check | tail",
    "dotnet --project test build | tail",
    'pwsh -NoProfile -Command "pytest | Select-Object -Last 5"',
    # R2 P1-3：引號內的巢狀外殼範例文字不得誤擋
    """printf '%s\\n' "example: bash.exe -c 'pytest | tail'" | head -n 1""",
    'echo "pwsh -Command \'pytest | findstr FAILED\'" | head',
    'echo "pwsh -NoProfile -Command { python -m unittest __x__ | findstr FAILED }" | head',
    'rg "bash.exe -c \'pytest | tail\'" docs/ | head -n 5',
    # R2 P1-2 正向放行：pwsh script block 內走 PowerShell 規則（cmdlet／tee 別名放行），不受外層 Bash 誤擋
    "pwsh -NoProfile -Command { python -m unittest __x__ 2>&1 | Select-Object -First 5 }",
    "pwsh -NoProfile -Command { echo hi; pytest | tee log.txt }",
    "bash -c 'echo pytest' | tail",
    # wp-1205-a-r3fix R3 終補：儲存 PIPESTATUS 後使用 Bash 雙括號算術式 (( ... )) 嚴格等於 0 判定
    "python -m unittest __x__ |&tail -n 1; rc=${PIPESTATUS[0]}; (( rc == 0 ))",
    'python -m unittest __x__ |&tail -n 1; status=("${PIPESTATUS[@]}"); (( ! status[0] ))',
]
PS_BLOCK = [
    "python -m pytest | findstr FAILED",
    "pytest | tail -n 20",
    "uv run pytest | Select-Object -Last 5 | findstr x",
    "npm test | tee.exe log.txt",
    "cd app; npm test | grep fail",
    # R1 P1-4：帶路徑原生 tee、.com/.cmd/.bat 副檔名、巢狀 pwsh -Command
    r"pytest | C:\Program Files\Git\usr\bin\tee log.txt",
    r"pytest | & 'C:\Program Files\Git\usr\bin\tee' log.txt",
    r'pytest | &"C:\Program Files\Git\usr\bin\tee" log.txt',
    r"pytest | C:\tools\findstr.exe C:\logs\a.txt",
    "pytest | ./tee log.txt",
    "pytest | findstr.com FAILED",
    "pytest | rg.cmd FAILED",
    "pytest | tee.bat log.txt",
    'pwsh -NoProfile -Command "pytest | findstr FAILED"',
    'powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "pytest | findstr FAILED"',
    # R2 P1-2：PowerShell -Command { ... } script block（含省略 -Command、& { ... }、嵌套大括號、引號內 } 與外層管線）
    "pwsh -NoProfile -Command { python -m unittest __x__ 2>&1 | findstr FAILED; exit $LASTEXITCODE }",
    "pwsh -NoProfile { python -m unittest __x__ 2>&1 | findstr FAILED; exit $LASTEXITCODE }",
    "pwsh -NoProfile -Command & { python -m unittest __x__ 2>&1 | findstr FAILED; exit $LASTEXITCODE }",
    'pwsh -NoProfile -Command { Write-Output "a } b"; if ($true) { python -m unittest __x__ 2>&1 | findstr FAILED }; exit $LASTEXITCODE }',
    "pwsh -NoProfile -Command { python -m unittest __x__ 2>&1 } | findstr FAILED",
    r"& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -Command { pytest | findstr FAILED }",
    # R3 P1-2：PowerShell 同行 else / elseif / catch 分支（無分號、有分號、及外層管線）
    "if ($false) { Write-Output hi } else { python -m unittest __x__ 2>&1 | findstr FAILED }",
    "if ($false) { Write-Output hi; } else { python -m unittest __x__ 2>&1 | findstr FAILED }",
    "if ($false) { Write-Output hi } elseif ($true) { python -m unittest __x__ 2>&1 | findstr FAILED }",
    "try { Write-Output hi } catch { python -m unittest __x__ 2>&1 | findstr FAILED }",
    "if ($false) { Write-Output hi } else { python -m unittest __x__ 2>&1 } | findstr FAILED",
    "& { if ($false) { Write-Output hi } else { python -m unittest __x__ 2>&1 } } | findstr FAILED",
    ". { if ($false) { Write-Output hi } else { python -m unittest __x__ 2>&1 } } | findstr FAILED",
    "pwsh -NoProfile -Command '& { python -m unittest __x__ 2>&1 | findstr FAILED; exit $LASTEXITCODE }'",
]
PS_ALLOW = [
    "python -m pytest | Select-Object -Last 20",
    "pytest | Select-String FAILED",
    "npm test | Tee-Object -FilePath log.txt",
    "pytest | tee log.txt",  # tee 在 PowerShell 是 Tee-Object 別名
    "pytest | Out-String",
    "git log | findstr fix",
    "Write-Output 'pytest | findstr x'",
    'pwsh -NoProfile -Command "pytest | Select-Object -Last 5"',
    "pwsh -NoProfile -Command { python -m unittest __x__ 2>&1 | Select-Object -First 5 }",
    "pwsh -NoProfile -Command { python -m unittest __x__ 2>&1 } | Select-Object -First 5",
    "pwsh -NoProfile -Command { Write-Output hi } | findstr hi",
    "if ($false) { Write-Output hi } else { Write-Output bye } | findstr bye",
    "& { if ($false) { Write-Output hi } else { Write-Output bye } } | findstr bye",
    "if ($false) { Write-Output hi } else { python -m unittest __x__ 2>&1 | Select-Object -First 5 }",
    'Write-Output "pwsh -Command \'pytest | findstr FAILED\'" | findstr pwsh',
    r"pytest | C:\scripts\summarize.py sub\out.txt",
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


def test_bypass_nested_wrapper_and_control_branches_no_regression() -> None:
    """R3 P1-3 與 P1-2：env --、timeout 與 else 分支包住 git commit --no-verify 絕不可退步放行。"""
    for cmd in [
        "env -- bash -c 'git commit --no-verify -m x'",
        "env -i LANG=C -- bash -c 'git commit --no-verify -m x'",
        "timeout 8s bash -c 'git commit --no-verify -m x'",
        "timeout -k 2s -- 8s env -- bash -c 'git commit --no-verify -m x'",
        "env -- git commit --no-verify -m x",
        "timeout 8s git commit --no-verify -m x",
        "if ($false) { Write-Output hi } else { git commit --no-verify -m x }",
    ]:
        assert _denied(_pre("Bash", cmd)), f"應攔截：{cmd}"
    # 引號內範例文字仍須放行，不得退回整串盲掃
    assert _pre("Bash", """printf '%s\\n' "example: timeout 8s bash -c 'git commit --no-verify'" | head -n 1""") is None
    assert _pre("Bash", "command -v git | head") is None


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
    assert hh._split_shell_segments_ops("pytest |&tail -n 5") == [("pytest", "|&"), ("tail -n 5", "")]
    assert hh._split_shell_segments("a | b || c && d; e\nf") == ["a", "b", "c", "d", "e", "f"]
    assert hh._split_shell_segments('echo "x | y" | tail') == ['echo "x | y"', "tail"]


def test_existing_bypass_guard_still_wins() -> None:
    r = _pre("Bash", "git commit --no-verify -m x && pytest | tail")
    assert _denied(r) and "--no-verify" in r["hookSpecificOutput"]["permissionDecisionReason"]
    # 逐段巢狀外殼同樣保護 bypass_reason：擋 pwsh script block 內的 --no-verify，不誤擋引號內範例文字
    r_blk = _pre("PowerShell", "pwsh -NoProfile -Command { git commit --no-verify -m x }")
    assert _denied(r_blk) and "--no-verify" in r_blk["hookSpecificOutput"]["permissionDecisionReason"]
    assert _pre("Bash", """printf '%s\\n' "example: bash.exe -c 'git commit --no-verify'" | head -n 1""") is None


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


def test_doctor_hook_errors_unreadable_degrades_to_warn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R1 P1-1：hook-errors.jsonl 不可讀（PermissionError / OSError）時安全降級回 WARN，不讓 doctor.collect 崩潰。"""
    p = tmp_path / "harness" / "hook-errors.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text('{"ts":"2026-12-05T00:00:00Z","hook":"harness_hooks","exc_type":"RuntimeError","msg":"x"}\n',
                 encoding="utf-8")
    # 1. 跨平台：模擬 read_text / is_file 拋 PermissionError
    orig_read_text = Path.read_text
    def deny_read(self, *args, **kwargs):
        if self == p:
            raise PermissionError(13, "Permission denied", str(self))
        return orig_read_text(self, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", deny_read)
    rows = doctor.check_hook_errors(tmp_path)
    assert len(rows) == 1 and rows[0]["status"] == doctor.WARN
    assert "PermissionError" in rows[0]["detail"] and str(p) in rows[0]["detail"]
    monkeypatch.undo()

    orig_is_file = Path.is_file
    def deny_stat(self):
        if self == p:
            raise PermissionError(13, "Access denied", str(self))
        return orig_is_file(self)
    monkeypatch.setattr(Path, "is_file", deny_stat)
    rows_stat = doctor.check_hook_errors(tmp_path)
    assert len(rows_stat) == 1 and rows_stat[0]["status"] == doctor.WARN
    assert "PermissionError" in rows_stat[0]["detail"] and str(p) in rows_stat[0]["detail"]
    monkeypatch.undo()

    # 2. Windows 實機無 mock：用真實 icacls /deny 拒絕目前使用者讀取
    if os.name == "nt":
        user = os.environ.get("USERNAME") or os.getlogin()
        try:
            r = subprocess.run(["icacls", str(p), "/inheritance:r", "/deny", f"{user}:(R)"],
                               capture_output=True, check=False)
            assert r.returncode == 0, f"icacls /deny 失敗：{r.stderr}"
            rows_acl = doctor.check_hook_errors(tmp_path)
            assert len(rows_acl) == 1 and rows_acl[0]["status"] == doctor.WARN
            assert "PermissionError" in rows_acl[0]["detail"] and str(p) in rows_acl[0]["detail"]
        finally:
            subprocess.run(["icacls", str(p), "/grant", f"{user}:F"], capture_output=True, check=False)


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
