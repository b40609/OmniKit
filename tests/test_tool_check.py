"""讀公開名冊，所有使用者檔案都限於隔離家目錄。"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "engine" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import homes
import tool_check as tc


@pytest.fixture(scope="module")
def roster():
    return tc.public_roster()


def cli(home, *args, stdin="", code=0):
    p = subprocess.run([sys.executable, str(SCRIPTS / "tool_check.py"), *args],
                       cwd=home, env=homes.isolated_environ(home), input=stdin.encode(),
                       capture_output=True, timeout=45, check=False)
    assert p.returncode == code, p.stderr.decode(errors="replace")
    return p.stdout.decode() + p.stderr.decode(errors="replace")


def write(home, path, text="private-marker"):
    target = home / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def test_cli_private_defaults_no_writes(tmp_path):
    write(tmp_path, ".agents/skills/impeccable/SKILL.md")
    write(tmp_path, ".codex/skills/impeccable/SKILL.md")
    write(tmp_path, ".codex/skills/unknown-local/SKILL.md")
    write(tmp_path, ".codex/skills/exa/SKILL.md")  # 同名 MCP 不是 Skill
    write(tmp_path, ".codex/skills/skill-creator/README.md")
    write(tmp_path, ".codex/config.toml", "broken config")
    write(tmp_path, ".omnikit/config.json")
    write(tmp_path, ".codex/history.jsonl")

    def snapshot():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None for p in tmp_path.rglob("*")}

    before = snapshot()
    out = cli(tmp_path, "--agent", "codex", "--json")
    assert snapshot() == before
    assert not any(s in out for s in ("unknown-local", "private-marker", "broken config", str(tmp_path)))
    doc = json.loads(out)
    assert doc["coverage"] == {"codex": {"matched": 1, "unknown": 2, "warnings": []}}
    assert doc["rows"]["codex/found/impeccable"]["action"] == "按需保留"
    assert "codex/found/exa" not in doc["rows"]


@pytest.mark.parametrize("agent,raw", [
    ("claude", '{"mcpServers":{"chrome_devtools":{"command":"private-marker"}}}'),
    ("antigravity", '{"mcpServers":{"chrome-devtools-mcp":{"args":["private-marker"]}}}'),
    ("codex", '[mcp_servers.chrome_devtools]\ncommand="private-marker"'),
])
def test_bom_mcp_names_only(tmp_path, agent, raw, roster):
    write(tmp_path, tc.MCP[agent], "\ufeff" + raw)
    doc = tc.report(tmp_path, *roster, [agent], "browser", True, "2026-12-28")
    assert "private-marker" not in json.dumps(doc)
    assert doc["coverage"][agent]["matched"] == 1
    assert f"{agent}/found/chrome-devtools-mcp" in doc["rows"]
    row = doc["rows"][f"{agent}/slot/browser"]
    if agent == "claude":
        assert "先用內建" in row["action"]
    elif agent == "codex":
        assert "同名" in row["action"] and "自動核准" in row["reason"] and "0/4" in row["reason"]
    else:
        assert row["action"] == "暫不判斷"


@pytest.mark.parametrize("raw", ["null", "private-marker", '{"mcpServers":["private-marker"]}',
                                 '{"mcpServers":{"private-marker":false}}', "[" * 4000])
def test_bad_settings_do_not_leak(tmp_path, raw):
    write(tmp_path, ".claude.json", raw)
    found, warnings = tc.inventory(tmp_path, "claude", True)
    assert not found and warnings and "private-marker" not in str(warnings)


def test_reparse_parent_blocked(tmp_path, monkeypatch):
    write(tmp_path, ".codex/config.toml", "[mcp_servers.exa]")
    original = Path.lstat

    def fake_lstat(path):
        if path == tmp_path / ".codex":
            return type("Info", (), {"st_mode": 0, "st_file_attributes": 0x400})()
        return original(path)

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    found, warnings = tc.inventory(tmp_path, "codex", True)
    assert not found and warnings


def test_evidence_scope_and_card_changes(roster):
    slots, cards = roster
    today = "2026-12-28"
    assert tc.advice(slots["code-understanding"], "codex", cards, set(), today) is None
    assert tc.advice(slots["code-understanding"], "claude", cards, set(), today)["source"]
    assert tc.advice(slots["mobile-web-verify"], "codex", cards, set(), today) is None
    assert "未分助手" in tc.advice(slots["web-sources"], "codex", cards, set(), today)["action"]
    tid = "chrome-devtools-mcp"
    for patch in ({"status": "retired"}, {"works_with": ["claude"]}, {"recheck_on": today}):
        changed = {**cards, tid: {**cards[tid], **patch}}
        assert tc.advice(slots["browser"], "codex", changed, set(), today) is None
    answer = {**slots["browser"]["answers"]["codex"], "evidence": "data/evals/missing.md"}
    assert tc.advice({**slots["browser"], "answers": {"codex": answer}}, "codex", cards, set(), today) is None


def test_weekly_change_is_scoped_and_never_echoes_old_text(tmp_path, roster):
    slots, cards = roster
    write(tmp_path, ".agents/skills/impeccable/SKILL.md")
    old_cards = {**cards, "impeccable": {**cards["impeccable"], "status": "trial", "trial_until": "2026-12-10",
                                        "trigger_when": "private-marker"}}
    args = (["codex"], None, False)
    then = tc.report(tmp_path, slots, old_cards, *args, "2026-12-09")
    now = tc.report(tmp_path, slots, cards, *args, "2026-12-16")
    diff = tc.render(now, then)
    assert "同名變更" in diff and "按需保留" in diff and "private-marker" not in diff
    assert "Chrome DevTools" not in diff
    assert "建議無變化" in tc.render(now, now)
    assert "試用已過期" in tc.card_row(old_cards["impeccable"], "2026-12-16")["action"]
    with pytest.raises(ValueError):
        tc.render(then, now)
    with pytest.raises(ValueError):
        tc.render(now, {**then, "rows": {"private-marker": {}}})


def test_cli_json_roundtrip(tmp_path):
    args = ("--agent", "codex", "--slot", "browser", "--include-mcp")
    old = cli(tmp_path, *args, "--json")
    write(tmp_path, ".codex/config.toml", "[mcp_servers.chrome_devtools]")
    diff = cli(tmp_path, *args, "--compare", stdin=old)
    assert "同名新增" in diff and "用途變更" in diff
    assert "private-marker" not in cli(tmp_path, "--compare", stdin="private-marker", code=2)
    cli(tmp_path, "--agent", "claude", "--compare", stdin=old, code=2)
