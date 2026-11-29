"""T3 隱私快速套用（engine/scripts/t3_privacy.py）的 pytest。

全部用暫存的假 T3 資料夾；改環境變數的部分一律注入假的 setter，不碰這台的登錄檔與真 T3 設定。
"""
import difflib
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "engine" / "scripts" / "t3_privacy.py"
sys.path.insert(0, str(ROOT / "engine" / "scripts"))
import t3_privacy

FAKE_SECRET = "sk-fake-DO-NOT-PRINT-0123456789"
NOW = datetime(2026, 11, 29, 12, 0, 0)

# 刻意用 Tab 縮排、CRLF、BOM、中文與巢狀設定，確認只動 usageAccess 這一個值
SETTINGS = (
    '{\r\n'
    '\t"agentFeedback": {\r\n\t\t"mode": "auto"\r\n\t},\r\n'
    '\t"favorites": [ 1, 2,3 ],\r\n'
    '\t"providerInstances": {\r\n'
    '\t\t"claudeAgent": {\r\n'
    '\t\t\t"displayName": "主帳號（測試）",\r\n'
    '\t\t\t"driver": "claudeAgent",\r\n'
    '\t\t\t"enabled": true,\r\n'
    '\t\t\t"usageAccess": "allowed",\r\n'
    '\t\t\t"config": {"homePath": "~/.claude", "env": {"ANTHROPIC_API_KEY": "' + FAKE_SECRET + '"}}\r\n'
    '\t\t},\r\n'
    '\t\t"claudeAgent_2": {\r\n'
    '\t\t\t"driver": "claudeAgent",\r\n'
    '\t\t\t"config": {"homePath": "~/.claude-b"}\r\n'
    '\t\t},\r\n'
    '\t\t"claudeAgent_off": {\r\n'
    '\t\t\t"driver": "claudeAgent",\r\n'
    '\t\t\t"enabled": false\r\n'
    '\t\t},\r\n'
    '\t\t"agy_1": {\r\n'
    '\t\t\t"driver": "antigravity",\r\n'
    '\t\t\t"usageAccess": "allowed"\r\n'
    '\t\t}\r\n'
    '\t},\r\n'
    '\t"token": "' + FAKE_SECRET + '"\r\n'
    '}\r\n'
)
RAW = b"\xef\xbb\xbf" + SETTINGS.encode("utf-8")


@pytest.fixture
def t3(tmp_path):
    """假 T3CODE_HOME：<tmp>/t3home/userdata/settings.json。"""
    base = tmp_path / "t3home"
    ud = base / "userdata"
    ud.mkdir(parents=True)
    (ud / "settings.json").write_bytes(RAW)
    return {"base": base, "settings": ud / "settings.json", "env": {"T3CODE_HOME": str(base)}}


def run_cli(*args, env_extra=None):
    env = {k: v for k, v in os.environ.items() if k not in ("T3CODE_HOME", "DO_NOT_TRACK", "T3CODE_TELEMETRY_ENABLED")}
    env.update({"PYTHONIOENCODING": "utf-8", **(env_extra or {})})
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, encoding="utf-8", env=env, check=False)


def do_apply(t3, **kw):
    calls = []
    kw.setdefault("platform", "win32")
    kw.setdefault("layers", {"程序": {}, "使用者": {}})
    rc, lines = t3_privacy.apply(environ=t3["env"], set_user_env=lambda n, v: calls.append((n, v)), now=NOW, **kw)
    return rc, lines, calls


def backups(t3):
    return sorted(t3["settings"].parent.glob("settings.json.omnikit-bak-*"))


# ---------- 沒加旗標不改 ----------

def test_cli_apply_without_yes_changes_nothing(t3):
    r = run_cli("apply", env_extra=t3["env"])
    assert r.returncode == 0, r.stderr
    assert t3["settings"].read_bytes() == RAW
    assert backups(t3) == []
    assert "--yes" in r.stdout and "claudeAgent" in r.stdout


def test_apply_without_yes_does_not_set_env(t3):
    rc, _, calls = do_apply(t3, yes=False)
    assert rc == 0 and calls == []
    assert t3["settings"].read_bytes() == RAW


# ---------- 只改指定欄位 ----------

def test_apply_yes_only_changes_usage_access_of_enabled_claude(t3):
    rc, lines, calls = do_apply(t3, yes=True)
    assert rc == 0, lines
    assert calls == [("DO_NOT_TRACK", "1")]
    new_raw = t3["settings"].read_bytes()
    assert new_raw.startswith(b"\xef\xbb\xbf"), "BOM 要保留"
    new_text = new_raw.decode("utf-8-sig")
    assert "\r\n" in new_text and "\n" not in new_text.replace("\r\n", ""), "換行要維持 CRLF"

    old_doc, new_doc = json.loads(SETTINGS), json.loads(new_text)
    want = json.loads(SETTINGS)
    want["providerInstances"]["claudeAgent"]["usageAccess"] = "denied"
    want["providerInstances"]["claudeAgent_2"]["usageAccess"] = "denied"
    assert new_doc == want
    assert new_doc["providerInstances"]["agy_1"]["usageAccess"] == "allowed", "非 Claude 實例不能動"
    assert "usageAccess" not in new_doc["providerInstances"]["claudeAgent_off"], "停用實例預設不動"
    assert old_doc["agentFeedback"] == new_doc["agentFeedback"]

    # 文字差異只有 usageAccess 那幾行，其他行（含縮排）原封不動
    diff = [ln for ln in difflib.ndiff(SETTINGS.splitlines(), new_text.splitlines()) if ln[:1] in "+-"]
    assert diff and all("usageAccess" in ln or ln.rstrip().endswith(('"~/.claude-b"},', '"~/.claude-b"}')) for ln in diff), diff
    assert '\t\t\t"config": {"homePath": "~/.claude-b"},\r\n\t\t\t"usageAccess": "denied"\r\n' in new_text
    assert '\t\t\t"usageAccess": "denied",\r\n' in new_text

    bk = backups(t3)
    assert len(bk) == 1 and bk[0].read_bytes() == RAW, "改前要備份原檔"


def test_apply_named_instance_only(t3):
    rc, _, calls = do_apply(t3, yes=True, instances=["claudeAgent_2"], skip_telemetry=True)
    assert rc == 0 and calls == []
    doc = json.loads(t3["settings"].read_bytes().decode("utf-8-sig"))
    assert doc["providerInstances"]["claudeAgent_2"]["usageAccess"] == "denied"
    assert doc["providerInstances"]["claudeAgent"]["usageAccess"] == "allowed"


def test_apply_unknown_or_non_claude_instance_refuses(t3):
    for name in ("nope", "agy_1"):
        rc, _, _ = do_apply(t3, yes=True, instances=[name], skip_telemetry=True)
        assert rc == 1 and t3["settings"].read_bytes() == RAW and backups(t3) == []


def test_apply_already_denied_no_write_no_backup(t3):
    do_apply(t3, yes=True)
    first = t3["settings"].read_bytes()
    for b in backups(t3):
        b.unlink()
    rc, _, calls = do_apply(t3, yes=True, layers={"程序": {}, "使用者": {"DO_NOT_TRACK": "1"}})
    assert rc == 0 and calls == [] and t3["settings"].read_bytes() == first and backups(t3) == []


def test_apply_invalid_json_does_not_write(t3):
    t3["settings"].write_text('{"providerInstances": {', encoding="utf-8")
    before = t3["settings"].read_bytes()
    rc, _, _ = do_apply(t3, yes=True, skip_telemetry=True)
    assert rc == 1 and t3["settings"].read_bytes() == before and backups(t3) == []


def test_mac_linux_never_writes_env_and_prints_line(t3):
    rc, lines, calls = do_apply(t3, yes=True, platform="darwin", layers={"程序": {}}, skip_usage=True)
    assert rc == 0 and calls == []
    assert any(t3_privacy.SHELL_LINE in ln for ln in lines)


# ---------- 找不到資料夾不報錯 ----------

def test_missing_t3_folder_skips_without_error(tmp_path):
    env = {"T3CODE_HOME": str(tmp_path / "no-such-t3")}
    r = run_cli("apply", "--yes", "--skip-telemetry", env_extra=env)
    assert r.returncode == 0, r.stderr
    assert "略過" in r.stdout and "Traceback" not in r.stderr
    r2 = run_cli("check", env_extra=env)
    assert r2.returncode == 0 and "略過" in r2.stdout
    assert t3_privacy.check(home=tmp_path, environ=env, layers={"程序": {}}) == []


def test_default_location_without_t3codehome(tmp_path):
    (tmp_path / ".t3" / "userdata").mkdir(parents=True)
    (tmp_path / ".t3" / "userdata" / "settings.json").write_bytes(RAW)
    assert t3_privacy.t3_userdata({}, tmp_path) == tmp_path / ".t3" / "userdata"
    rows = t3_privacy.check(home=tmp_path, environ={}, layers={"程序": {}}, platform="linux")
    assert any(r["item"].startswith("Claude 實例 claudeAgent ") for r in rows)


# ---------- 檢查與遙測判斷 ----------

@pytest.mark.parametrize("user, proc, off", [
    ({"DO_NOT_TRACK": "1"}, {}, True),
    ({}, {"DO_NOT_TRACK": "true"}, True),
    ({"T3CODE_TELEMETRY_ENABLED": "false"}, {}, True),
    ({"DO_NOT_TRACK": "0"}, {}, False),
    ({}, {"T3CODE_TELEMETRY_ENABLED": "true"}, False),
    ({}, {}, False),
])
def test_telemetry_layers(user, proc, off):
    row = t3_privacy.telemetry_row({"程序": proc, "使用者": user, "系統": {}}, platform="win32")
    assert row["applied"] is off and row["status"] == "ok"
    if not off:
        assert t3_privacy.APPLY_CMD in row["detail"]


def test_check_rows_and_no_secret_leak(t3):
    rows = t3_privacy.check(environ=t3["env"], layers={"程序": {}, "使用者": {}}, platform="win32")
    by = {r["item"]: r for r in rows}
    assert by["Claude 實例 claudeAgent usageAccess"]["applied"] is False
    assert "--instance claudeAgent" in by["Claude 實例 claudeAgent usageAccess"]["detail"]
    assert by["Claude 實例 claudeAgent_off usageAccess"]["applied"] is True
    assert by["Agent feedback"]["applied"] is False
    assert not any("agy_1" in r["item"] for r in rows)
    _, lines, _ = do_apply(t3, yes=True)
    blob = json.dumps(rows, ensure_ascii=False) + "\n".join(lines)
    blob += run_cli("check", "--json", env_extra=t3["env"]).stdout
    assert FAKE_SECRET not in blob and "homePath" not in blob


def test_doctor_shows_t3_privacy_rows(tmp_path):
    import doctor
    (tmp_path / ".t3" / "userdata").mkdir(parents=True)
    (tmp_path / ".t3" / "userdata" / "settings.json").write_bytes(RAW)
    rows = doctor.check_t3_privacy(tmp_path)
    assert rows and all(r["area"] == "T3 隱私" for r in rows)
    assert (tmp_path / ".t3" / "userdata" / "settings.json").read_bytes() == RAW
    assert doctor.check_t3_privacy(tmp_path / "empty") == []
