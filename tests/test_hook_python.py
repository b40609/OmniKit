"""hook 直接用直譯器跑、不經 uv run（engine/scripts/hook_python.py）的 pytest。

驗的是三件事：
1. 產生的 hook 設定真的改成直接呼叫直譯器（Claude exec form、Codex pwsh／sh、Antigravity cmd／sh）。
2. 一律 fail-open：直譯器不見了退回 uv run、腳本不見了不擋工具呼叫（不回 exit 2）。
3. 護欄行為不變：直接跑、經 shell 寫法跑、直譯器不在退回 uv run，都一樣擋 `git commit --no-verify`。
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import claude_allow
import codex_hooks
import hook_python as hp
import sync

HARNESS = (SCRIPTS / "harness_hooks.py").as_posix()
PY = hp.verify(sys.executable)
UV = hp.uv_path()
DENY_PAYLOAD = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                           "tool_input": {"command": "git commit --no-verify -m x"}}).encode("utf-8")
ALLOW_PAYLOAD = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                            "tool_input": {"command": "git status"}}).encode("utf-8")
ENV = {**os.environ, "OMNIKIT_TRIPWIRE_LOG": "off"}


def denied(stdout: bytes) -> bool:
    try:
        return json.loads(stdout.decode("utf-8"))["hookSpecificOutput"]["permissionDecision"] == "deny"
    except (ValueError, KeyError, TypeError):
        return False


def gone_python(tmp_path: Path) -> str:
    return (tmp_path / "removed-python" / ("python.exe" if os.name == "nt" else "python3")).as_posix()


# ---------- 1. 產生的設定 ----------

def test_claude_plugin_uses_exec_form_for_tool_hooks():
    _, hooks, _ = sync.claude_plugin_payloads(ROOT, {}, exec_form=True)
    pre = hooks["PreToolUse"][0]["hooks"][0]
    assert pre["command"] == PY and pre["args"] == ["-S", "-P", "-c", hp.LAUNCH, HARNESS]
    assert "run --quiet --script" not in json.dumps(hooks["PreToolUse"] + hooks["PostToolUse"] + hooks["Stop"])
    # SessionStart 照舊走 uv run：home_watch 要在直譯器被移除時還能跑起來修好其他 hook
    assert all("args" not in h and "run --quiet --script" in h["command"]
               for g in hooks["SessionStart"] for h in g["hooks"])


def test_claude_plugin_without_exec_form_keeps_uv_run_and_changes_version():
    ver_uv, hooks, _ = sync.claude_plugin_payloads(ROOT, {}, exec_form=False)
    ver_py, _, _ = sync.claude_plugin_payloads(ROOT, {}, exec_form=True)
    assert all("args" not in h and "run --quiet --script" in h["command"]
               for groups in hooks.values() for g in groups for h in g["hooks"])
    assert ver_uv != ver_py  # 換寫法時 plugin 版本會變，Claude 才會更新快取


def test_override_uv_and_scripts_with_dependencies_stay_on_uv_run(tmp_path, monkeypatch):
    dep = tmp_path / "needs_yaml.py"
    dep.write_text('# /// script\n# requires-python = ">=3.11"\n# dependencies = ["pyyaml"]\n# ///\n', encoding="utf-8")
    assert "args" not in claude_allow.hook_entry("Stop", dep.name, 10, scripts_root=tmp_path, exec_form=True)
    monkeypatch.setenv(hp.ENV, "uv")
    e = claude_allow.hook_entry("PreToolUse", claude_allow.HARNESS, 10, exec_form=True)
    assert "args" not in e and "run --quiet --script" in e["command"]


def test_settings_json_fallback_is_recognized_and_updated():
    settings: dict = {}
    assert claude_allow.add_hooks(settings, exec_form=True)
    pre = settings["hooks"]["PreToolUse"][0]["hooks"]
    assert len(pre) == 1 and claude_allow.is_ours(pre[0], claude_allow.HARNESS) and pre[0]["args"][-1] == HARNESS
    assert not claude_allow.add_hooks(settings, exec_form=True)  # 重跑不重複、不改
    assert claude_allow.add_hooks(settings, exec_form=False)  # 換回 uv run：原地改、拿掉 args
    pre = settings["hooks"]["PreToolUse"][0]["hooks"]
    assert len(pre) == 1 and "args" not in pre[0] and "run --quiet --script" in pre[0]["command"]
    assert claude_allow.remove_hooks(settings) and "hooks" not in settings


def test_agy_plugin_uses_interpreter_with_uv_fallback():
    cmd = sync.agy_hook_command(Path(HARNESS))
    assert hp.direct_python(cmd) == PY and "run --quiet --script" in cmd
    if os.name == "nt":
        assert cmd.startswith(f'if exist "{PY}" (call "{PY}" -S -P -c ')


# ---------- 2. fail-open ----------

def test_launcher_missing_script_does_not_block():
    """直接跑 `python 不存在.py`（以及舊的 uv run）是 exit 2，在 PreToolUse 代表擋下；啟動碼要回 0。"""
    r = subprocess.run([PY, *hp.direct_args("/no/such/dir/harness_hooks.py")], input=DENY_PAYLOAD,
                       capture_output=True, check=False, timeout=60)
    assert r.returncode == 0 and r.stdout == b""


def test_launcher_runs_hook_like_the_script_itself():
    via_launcher = subprocess.run([PY, *hp.direct_args(HARNESS)], input=DENY_PAYLOAD, capture_output=True,
                                  check=False, timeout=60, env=ENV)
    as_script = subprocess.run([PY, HARNESS], input=DENY_PAYLOAD, capture_output=True, check=False, timeout=60, env=ENV)
    assert via_launcher.returncode == 0 and denied(via_launcher.stdout)
    assert via_launcher.stdout == as_script.stdout
    ok = subprocess.run([PY, *hp.direct_args(HARNESS)], input=ALLOW_PAYLOAD, capture_output=True,
                        check=False, timeout=60, env=ENV)
    assert ok.returncode == 0 and ok.stdout == b""


def test_launcher_ignores_same_named_module_in_project_dir(tmp_path):
    """hook 的工作目錄是使用者的專案：專案裡的 runpy.py、shlex.py 不能被載入（-P）。"""
    for name in ("runpy.py", "shlex.py", "fnmatch.py"):
        (tmp_path / name).write_text("raise SystemExit(2)\n", encoding="utf-8")
    r = subprocess.run([PY, *hp.direct_args(HARNESS)], input=DENY_PAYLOAD, capture_output=True, check=False,
                       timeout=60, env=ENV, cwd=tmp_path)
    assert r.returncode == 0 and denied(r.stdout)


def shell_run(command: str, kind: str):
    if kind == "cmd":
        return subprocess.run(f"cmd /c {command}", input=DENY_PAYLOAD, capture_output=True, check=False, timeout=120, env=ENV)
    if kind == "pwsh":
        return subprocess.run([shutil.which("pwsh"), "-NoProfile", "-Command", command], input=DENY_PAYLOAD,
                              capture_output=True, check=False, timeout=120, env=ENV)
    return subprocess.run(["sh", "-c", command], input=DENY_PAYLOAD, capture_output=True, check=False, timeout=120, env=ENV)


SHELLS = [pytest.param("cmd", marks=pytest.mark.skipif(os.name != "nt", reason="cmd 只在 Windows")),
          pytest.param("pwsh", marks=pytest.mark.skipif(not shutil.which("pwsh"), reason="沒有 pwsh")),
          pytest.param("sh", marks=pytest.mark.skipif(os.name == "nt", reason="sh 寫法給 macOS／Linux"))]
MAKERS = {"cmd": hp.cmd_command, "pwsh": hp.pwsh_command, "sh": hp.sh_command}


@pytest.mark.parametrize("kind", SHELLS)
def test_shell_form_runs_interpreter_directly(kind, tmp_path):
    """uv 給不存在的路徑：只有真的走直譯器那條才擋得下來（退回 uv run 會失敗、不印 deny）。"""
    r = shell_run(MAKERS[kind](PY, (tmp_path / "no-such-uv").as_posix(), HARNESS), kind)
    assert r.returncode == 0 and denied(r.stdout), r.stderr[-400:]


@pytest.mark.parametrize("kind", SHELLS)
@pytest.mark.skipif(not UV, reason="退回 uv run 要有 uv")
def test_shell_form_falls_back_to_uv_when_interpreter_removed(kind, tmp_path):
    r = shell_run(MAKERS[kind](gone_python(tmp_path), Path(UV).as_posix(), HARNESS), kind)
    assert r.returncode == 0 and denied(r.stdout), r.stderr[-400:]


def test_missing_interpreter_is_detected_for_repair(tmp_path):
    """直譯器被移除時 home_watch（SessionStart，走 uv run）讀得出來，背景重跑 sync。"""
    gone = gone_python(tmp_path)
    hj = tmp_path / "hooks.json"
    hj.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [hp.claude_entry(gone, HARNESS, 10)]}]}}), encoding="utf-8")
    toml = tmp_path / "config.toml"
    toml.write_text('[[hooks.Stop]]\n\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = '
                    + json.dumps(hp.pwsh_command(PY, "uv", HARNESS)) + "\n", encoding="utf-8")
    assert hp.missing_pythons([hj, toml]) == [gone]


# ---------- Codex：指令一變就要使用者重新信任，不能亂改 ----------

def test_codex_switches_once_then_keeps_trusted_command(tmp_path):
    old_uv = "& " + claude_allow.hook_command(claude_allow.NUDGE)
    new = codex_hooks.codex_command(claude_allow.NUDGE)
    assert hp.direct_python(new) == PY
    assert not codex_hooks.still_valid(old_uv, new)  # uv run 換成直譯器寫法：改這一次
    text = codex_hooks.add("", old_uv)
    switched = codex_hooks.add(text, new)
    assert switched is not None and hp.direct_python(codex_hooks.tomllib.loads(switched)["hooks"]["Stop"][0]["hooks"][0]["command"]) == PY
    assert codex_hooks.add(switched, new) is None
    other_py = Path(sys.executable).as_posix()  # 換了一支也存在的直譯器：舊的還在就不改，免得又要重新信任
    maker = hp.pwsh_command if os.name == "nt" else hp.sh_command
    alt = maker(other_py, "uv", (SCRIPTS / claude_allow.NUDGE).as_posix())
    assert codex_hooks.still_valid(new, alt)
    stale = maker(gone_python(tmp_path), "uv", (SCRIPTS / claude_allow.NUDGE).as_posix())
    assert not codex_hooks.still_valid(stale, new)  # 舊的直譯器不見了：換新的
    assert not codex_hooks.still_valid(new, maker(PY, "uv", (SCRIPTS / claude_allow.CLAIM).as_posix()))


# ---------- 3. 延遲：每次工具呼叫的放行路徑不匯入重模組 ----------

def test_harness_allow_path_skips_heavy_imports():
    """shutil、subprocess、hashlib、tempfile 約占 30 ms，只在 ruff、記錄改過的檔案、自我測試時才匯入。"""
    code = (f"import sys;sys.path.insert(0,{str(SCRIPTS)!r});import harness_hooks as h;"
            "h.handle({'hook_event_name':'PreToolUse','tool_name':'Bash','tool_input':{'command':'git status'}},env={});"
            "print(','.join(m for m in ('shutil','subprocess','hashlib','tempfile') if m in sys.modules))")
    r = subprocess.run([PY, "-S", "-P", "-c", code], capture_output=True, text=True, check=False, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "", r.stdout + r.stderr


def test_codex_uv_fallback_uses_valid_platform_shell_syntax(monkeypatch):
    """uv 退回模式：POSIX 不得帶 PowerShell 的 '& ' 前綴，Windows 必須使用合法 pwsh 語法。"""
    monkeypatch.setattr(hp, "python_for", lambda *a, **kw: None)
    monkeypatch.setenv("UV", "/usr/local/bin/uv")
    monkeypatch.setattr(codex_hooks, "_is_windows", lambda: False)
    posix_cmd = codex_hooks.codex_command(claude_allow.HARNESS)
    assert not posix_cmd.startswith("& ")
    assert posix_cmd.startswith("[ ! -f ") and "run --quiet --script" in posix_cmd
    # 安全檢查：含 $(...)、反引號或雙引號的路徑不得觸發 POSIX shell 展開或語法錯誤
    for tricky in ['/tmp/$(echo PWNED).py', '/tmp/`echo PWNED`.py', '/tmp/a"b.py']:
        q_cmd = hp.uv_command("echo", tricky)
        r = subprocess.run(["sh", "-c", q_cmd], capture_output=True, text=True, check=False)
        assert r.returncode == 0 and "PWNED" not in r.stdout

    monkeypatch.setattr(codex_hooks, "_is_windows", lambda: True)
    win_cmd = codex_hooks.codex_command(claude_allow.HARNESS)
    assert win_cmd.startswith("if ([System.IO.File]::Exists('")
    assert "exit $LASTEXITCODE }" in win_cmd and "else { exit 0 }" in win_cmd
    assert codex_hooks.script_of(win_cmd) is not None
