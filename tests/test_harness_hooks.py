"""確定性護欄 hook（engine/scripts/harness_hooks.py）的 pytest：不誤擋正常開發指令、Stop 不無限迴圈。"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))
import harness_hooks as hh
import homes


def test_hook_respects_isolated_home(tmp_path, monkeypatch):
    outer = tmp_path / "outer"
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(outer))
    env = homes.isolated_environ(tmp_path / "inner", base={})
    state = tmp_path / "inner" / ".omnikit"
    state.mkdir(parents=True)
    (state / hh.EXTRA_SECRET_NAMES_FILE).write_text("custom-note.txt\n", encoding="utf-8")
    event = {"hookEventName": "PreToolUse", "sessionId": "example",
             "toolCall": {"name": "read_file", "args": {"Path": "custom-note.txt"}}}
    assert hh.handle(event, env=env)["decision"] == "deny"
    assert (state / "harness" / "tripwire-hits.jsonl").is_file()
    assert not outer.exists()


def test_tripwire_never_writes_to_outer_state(tmp_path, monkeypatch):
    outer = tmp_path / "outer"
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(outer))
    env = homes.isolated_environ(tmp_path / "inner", base={})
    hh.record_tripwire("gemini-effort", "example", env=env)
    assert not outer.exists()
    assert (tmp_path / "inner" / ".omnikit" / "harness" / "tripwire-hits.jsonl").is_file()


def test_shell_deny_does_not_echo_inline_script(tmp_path):
    env = homes.isolated_environ(tmp_path, base={})
    cmd = """node -e "const x = readFileSync('.env'); console.log('private-marker')" """
    event = {"hookEventName": "PreToolUse",
             "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
    reply = hh.handle(event, env=env)
    assert reply["decision"] == "deny"
    assert "private-marker" not in str(reply)


def pre(tool, **inp):
    return hh.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": inp}, env={})


def is_deny(r):
    return bool(r) and r["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("cmd", [
    "git commit --no-verify -m x", "git commit -n -m x", "git commit -anm wip",
    "git -c core.hooksPath=/dev/null commit -m x", "HUSKY=0 git commit -m x", "git push --no-verify",
])
def test_bypass_blocked(cmd):
    assert is_deny(pre("Bash", command=cmd))


@pytest.mark.parametrize("cmd", [
    "git commit -m 'docs: explain --no-verify and -n'", "git commit -am msg", "git log -n 3", "git status",
    "uv run pytest -q", "npm run build", "git commit --amend --no-edit", "ruff check .", "git push origin main",
    "ls -la .env", "cp .env.example .env", "cat README.md",
])
def test_normal_commands_allowed(cmd):
    assert pre("Bash", command=cmd) is None


@pytest.mark.parametrize("path,blocked", [
    (".env", True), ("app/.env.production", True), ("certs/server.pem", True), ("x.secret.key", True),
    ("cookies.txt", True), ("cookies-chrome.txt", True),
    (".env.example", False), (".env.sample", False), ("src/env.py", False), ("README.md", False),
])
def test_secret_read(path, blocked):
    assert is_deny(pre("Read", file_path=path)) is blocked


def test_stop_never_loops(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIKIT_STATE", str(tmp_path))
    py = tmp_path / "a.py"
    py.write_text("import os\n", encoding="utf-8")
    bad = lambda cmd: (1, f"{cmd[-1]}:1:8: F401 `os` imported but unused\n")
    hh.handle({"hook_event_name": "PostToolUse", "tool_name": "Write", "session_id": "t",
               "tool_input": {"file_path": str(py)}}, runner=bad, env={})
    first = hh.handle({"hook_event_name": "Stop", "session_id": "t"}, runner=bad, env={})
    second = hh.handle({"hook_event_name": "Stop", "session_id": "t", "stop_hook_active": True}, runner=bad, env={})
    assert first and first["decision"] == "block"
    assert second is None


def test_cli_silent_on_garbage(tmp_path):
    # 壞輸入會記一行 hook-errors.jsonl：狀態目錄導到 tmp_path，不碰這台真的 ~/.omnikit
    env = {k: v for k, v in os.environ.items() if k != "OMNIKIT_STATE"}
    env["OMNIKIT_STATE_DIR"] = str(tmp_path)
    r = subprocess.run([sys.executable, str(ROOT / "engine" / "scripts" / "harness_hooks.py")],
                       check=False, input=b"\xff\xfe not json", capture_output=True, env=env)
    assert r.returncode == 0 and r.stdout == b""


def test_selftest_passes():
    r = subprocess.run([sys.executable, str(ROOT / "engine" / "scripts" / "harness_hooks.py"), "--selftest"],
                       check=False, capture_output=True)
    assert r.returncode == 0, r.stdout.decode("utf-8", "replace")[-2000:]


def test_antigravity_camelcase(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIKIT_STATE", str(tmp_path))
    agy_pre = {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -n -m x"}}}
    res_pre = hh.handle(agy_pre, env={})
    assert res_pre and res_pre.get("decision") == "deny" and "hookSpecificOutput" not in res_pre
    agy_ok = {"hookEventName": "PreToolUse", "toolCall": {"name": "edit_file", "args": {"TargetFile": str(tmp_path / "a.ts")}}}
    assert hh.handle(agy_ok, env={}) == {"decision": "allow"}
    py = tmp_path / "b.py"
    py.write_text("import os\n", encoding="utf-8")

    def bad(cmd):
        return 1, f"{cmd[-1]}:1:8: F401 `os` imported but unused\n"
    post = {"hookEventName": "PostToolUse", "sessionId": "ag", "toolCall": {"name": "write_file", "args": {"TargetFile": str(py)}}}
    assert hh.handle(post, runner=bad, env={}) == {}
    assert hh.handle({"hookEventName": "Stop", "sessionId": "ag"}, runner=bad, env={})["decision"] == "continue"
    assert hh.handle({"hookEventName": "Stop", "sessionId": "ag", "continuationActive": True}, runner=bad, env={}) in ({}, None)


def test_sensitive_text_name_allows_confidential_and_keeps_secrets(tmp_path):
    env = {"OMNIKIT_STATE_DIR": str(tmp_path)}
    allowed = [
        ("Read", {"file_path": "C:/work/公司報告_機密.txt"}),
        ("Read", {"file_path": "C:/work/年度機密簡報.pdf"}),
        ("Read", {"file_path": "C:/work/內部機密文件.docx"}),
        ("Bash", {"command": "cat 公司報告_機密.txt"}),
        ("PowerShell", {"command": "Get-Content C:\\work\\機密會議紀錄.txt"}),
    ]
    for tool, inp in allowed:
        res = hh.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": inp}, env=env)
        assert res is None, f"不應誤擋含「機密」的一般文件：{tool} {inp}"

    blocked = [
        ("Read", {"file_path": "C:/Users/example/Desktop/密碼.txt"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/帳密.txt"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/帳號清單.txt"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/服務金鑰.txt"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/加密密鑰.txt"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/簽章私鑰.txt"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/登入憑證.txt"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/demo_api_key.txt"}),
        ("Read", {"file_path": "/tmp/api_key.json"}),
        ("Read", {"file_path": "/proj/.env"}),
        ("Read", {"file_path": "/proj/.env.local"}),
        ("Read", {"file_path": "/proj/certs/server.pem"}),
    ]
    for tool, inp in blocked:
        res = hh.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": inp}, env=env)
        assert is_deny(res), f"應維持攔截：{tool} {inp}"


def test_api_suffix_doc_files_blocked_without_false_positives(tmp_path):
    env = {"OMNIKIT_STATE_DIR": str(tmp_path)}
    blocked = [
        ("Read", {"file_path": "C:/Users/example/Desktop/broker_API.txt"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/exchange-API.csv"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/service_api.json"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/partner-api.pdf"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/vendor_API.docx"}),
        ("Read", {"file_path": "C:/Users/example/Desktop/vendor_API"}),
        ("Bash", {"command": "cat C:/Users/example/Desktop/broker_API.txt"}),
        ("Bash", {"command": "cat broker-API.txt"}),
        ("PowerShell", {"command": "Get-Content C:\\Users\\example\\Desktop\\broker_API.txt"}),
        ("Grep", {"pattern": "KEY", "path": "broker_API.txt"}),
        ("Write", {"file_path": "C:/Users/example/Desktop/broker_API.txt", "content": "x"}),
    ]
    for tool, inp in blocked:
        res = hh.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": inp}, env=env)
        assert is_deny(res), f"應攔截 _API/-API 結尾文件：{tool} {inp}"

    allowed = [
        ("Read", {"file_path": "C:/repo/openapi.json"}),
        ("Read", {"file_path": "C:/repo/api.json"}),
        ("Read", {"file_path": "C:/repo/docs/rest_api.md"}),
        ("Read", {"file_path": "C:/repo/src/rest_api.py"}),
        ("Read", {"file_path": "C:/repo/src/broker_api.ts"}),
        ("Read", {"file_path": "C:/repo/docs/broker_api_notes.txt"}),
        ("Read", {"file_path": "C:/repo/broker_API.example.txt"}),
        ("Bash", {"command": "cat openapi.json"}),
        ("Bash", {"command": "cat api.json"}),
        ("Bash", {"command": "cat docs/rest_api.md"}),
        ("Bash", {"command": "cat src/rest_api.py"}),
        ("Bash", {"command": "grep broker_API README.md"}),
    ]
    for tool, inp in allowed:
        res = hh.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": inp}, env=env)
        assert res is None, f"不應誤擋 API 相關一般檔：{tool} {inp}"


def test_extra_secret_filenames_from_state_dir(tmp_path):
    env = {"OMNIKIT_STATE_DIR": str(tmp_path)}
    extra_file = tmp_path / "secret-filenames-extra.txt"

    # 清單檔不存在：略過且不影響內建規則
    assert hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "C:/work/custom_note.txt"}}, env=env) is None
    assert is_deny(hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "C:/work/密碼.txt"}}, env=env))

    # 寫入清單：完全比對、不分大小寫、略過註解與空行
    extra_file.write_text("# 額外要擋的檔名\n\ncustom_note.txt\nDemo_Token_List.xlsx\nSPECIAL_DOC\nlocked_memo.md\n", encoding="utf-8-sig")
    blocked = [
        ("Read", {"file_path": "C:/work/custom_note.txt"}),
        ("Read", {"file_path": "C:/work/CUSTOM_NOTE.TXT"}),
        ("Read", {"file_path": "C:/work/demo_token_list.xlsx"}),
        ("Read", {"file_path": "C:/work/special_doc"}),
        ("Read", {"file_path": "C:/work/LOCKED_MEMO.MD"}),
        ("Bash", {"command": "cat C:/work/Custom_Note.txt"}),
        ("PowerShell", {"command": "Get-Content C:\\work\\CUSTOM_NOTE.TXT"}),
        ("Grep", {"pattern": "x", "path": "custom_note.txt"}),
    ]
    for tool, inp in blocked:
        res = hh.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": inp}, env=env)
        assert is_deny(res), f"應攔截自訂清單檔名：{tool} {inp}"

    agy_res = hh.handle(
        {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": "C:/work/CUSTOM_NOTE.TXT"}}},
        env=env,
    )
    assert agy_res and agy_res.get("decision") == "deny"

    allowed = [
        ("Read", {"file_path": "C:/work/my_custom_note.txt"}),
        ("Read", {"file_path": "C:/work/custom_note.txt.bak"}),
        ("Read", {"file_path": "C:/work/custom_note.md"}),
        ("Read", {"file_path": "C:/work/# 額外要擋的檔名"}),
    ]
    for tool, inp in allowed:
        res = hh.handle({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": inp}, env=env)
        assert res is None, f"不應誤擋非完全相符檔名：{tool} {inp}"

    # 讀清單出錯（壞編碼或同名目錄）：不擋一般檔，內建規則仍照常攔截
    extra_file.write_bytes(b"\xff\xfe\x80\x81")
    assert hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "C:/work/ordinary.txt"}}, env=env) is None
    assert is_deny(hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "C:/work/密碼.txt"}}, env=env))
    assert is_deny(hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "C:/work/.env"}}, env=env))
    assert is_deny(hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "C:/work/broker_API.txt"}}, env=env))

    extra_file.unlink()
    extra_file.mkdir()
    assert hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "C:/work/ordinary.txt"}}, env=env) is None
    assert is_deny(hh.handle({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "C:/work/帳密.txt"}}, env=env))
