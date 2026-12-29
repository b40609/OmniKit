"""讀公開名冊，所有使用者檔案都限於隔離家目錄。"""
import json
import subprocess
import sys
import tomllib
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


@pytest.mark.parametrize("agent", ["claude", "antigravity", "codex"])
def test_stream_skips_values_without_config_parser(agent, tmp_path, roster, monkeypatch):
    marker = "private-marker"
    if agent == "codex":
        raw = '''memo = """
[mcp_servers.hidden]
private-marker
"""
# [mcp_servers.hidden]
args = [
  "[mcp_servers.hidden]", "private-marker"
]
[ mcp_servers."exa" ] # ok
command = "private-marker"
[mcp_servers.exa.env]
other = "private-marker"
'''
    else:
        raw = json.dumps({"other": [{"mcpServers": {"hidden": {}}}, marker, False, None, 1.25],
                          "memo": '"mcpServers":{"hidden":{}}',
                          "mcpServers": {"exa": {"command": marker, "args": [marker], "env": {"X": marker}}}})
    write(tmp_path, tc.MCP[agent], "\ufeff" + raw)

    def forbidden(*args, **kwargs):
        pytest.fail("MCP 設定不應交給一般 JSON 或 TOML 解析器")

    for module in (json, tomllib):
        monkeypatch.setattr(module, "load", forbidden)
        monkeypatch.setattr(module, "loads", forbidden)
    original = tc.mcp_keys._Input.advance
    reads = []

    def tracked(src):
        original(src)
        reads.append(len(src.ch))

    monkeypatch.setattr(tc.mcp_keys._Input, "advance", tracked)
    doc = tc.report(tmp_path, *roster, [agent], None, True, "2026-12-29")
    assert sum(reads) == (tmp_path / tc.MCP[agent]).stat().st_size and max(reads) == 1
    assert doc["counts"][agent] == {"matched": 1, "unknown": 0, "total": 1}
    assert doc["observations"][agent][0]["key"] == "exa"
    for out in (json.dumps(doc), tc.render(doc)):
        assert marker not in out and "hidden" not in out


def test_no_mcp_open_without_opt_in(tmp_path, monkeypatch):
    write(tmp_path, tc.MCP["codex"], "private-marker")
    monkeypatch.setattr(Path, "open", lambda *a, **k: pytest.fail("預設不得開設定檔"))
    assert tc.inventory(tmp_path, "codex", False) == ([], [])


def test_alias_and_same_key_config_revision(tmp_path, roster):
    def snap(content):
        write(tmp_path, tc.MCP["codex"], content)
        return tc.report(tmp_path, *roster, ["codex"], "browser", True, "2026-12-29")

    first = '[mcp_servers.chrome_devtools]\ncommand="private-one"'
    before = snap(first)
    revised = snap(first.replace("private-one", "private-two-longer"))
    assert "來源變更" in tc.render(revised, before)
    after = snap(first + '\n[mcp_servers.chrome-devtools-mcp]\ncommand="private-two"')
    assert after["counts"]["codex"] == {"matched": 2, "unknown": 0, "total": 2}
    items = after["observations"]["codex"]
    assert {item["key"] for item in items} == {"chrome_devtools", "chrome-devtools-mcp"}
    assert {item["command_ref"] for item in items} == {
        "mcp_servers.chrome_devtools.command", "mcp_servers.chrome-devtools-mcp.command"}
    assert all(item["identity"] == "待核對" for item in items)
    diff = tc.render(after, before)
    assert "1 → 2" in diff and "建議無變化" not in diff
    assert "private-" not in diff + json.dumps(after)


def test_two_skill_roots_and_source_swap(tmp_path, roster):
    def snap(home):
        return tc.report(home, *roster, ["codex"], None, False, "2026-12-29")

    write(tmp_path, ".agents/skills/impeccable/SKILL.md")
    before = snap(tmp_path)
    write(tmp_path, ".codex/skills/impeccable/SKILL.md")
    after = snap(tmp_path)
    assert after["counts"]["codex"]["matched"] == 2
    assert {i["location"] for i in after["observations"]["codex"]} == {".agents/skills", ".codex/skills"}
    diff = tc.render(after, before)
    assert "同名筆數變更" in diff and "待核對" in diff and "建議無變化" not in diff
    other = tmp_path / "other"
    write(other, ".codex/skills/impeccable/SKILL.md")
    assert "來源變更" in tc.render(snap(other), before)


def test_counts_and_roster_only_changes(tmp_path, roster):
    slots, cards = roster
    args = (["codex"], None, False, "2026-12-29")
    before = tc.report(tmp_path, slots, cards, *args)
    write(tmp_path, ".agents/skills/unknown-private/SKILL.md")
    after = tc.report(tmp_path, slots, cards, *args)
    diff = tc.render(after, before)
    assert "0 → 1" in diff and "建議無變化" not in diff and "unknown-private" not in diff
    updated = {**cards, "impeccable": {**cards["impeccable"], "status": "retired"}}
    new = tc.report(tmp_path, slots, updated, *args)
    assert new["roster_version"] != after["roster_version"]
    assert "名冊版本變更" in tc.render(new, after)
    assert "建議無變化" not in tc.render(new, after)
    for patch in ({"schema": 1}, {"counts": {}}, {"roster_version": "private-marker"}):
        with pytest.raises(ValueError):
            tc.render(new, {**after, **patch})


@pytest.mark.parametrize("agent,raw", [
    ("codex", '[mcp_servers.exa]\ncommand = "private-marker'),
    ("codex", '[mcp_servers.exa]\nargs = ["private-marker"'),
    ("claude", '{"mcpServers":{"exa":{}},"x":"private-marker"'),
    ("antigravity", '{"mcpServers":{"exa":{}},"mcpServers":{"private-marker":{}}}'),
])
def test_incomplete_mcp_never_returns_a_partial_inventory(tmp_path, agent, raw):
    write(tmp_path, tc.MCP[agent], raw)
    items, warnings = tc.inventory(tmp_path, agent, True)
    assert items == [] and len(warnings) == 1
    assert "private-marker" not in warnings[0]


@pytest.mark.parametrize("blocked", ["data", "data/evals", "data/evals/test.md"])
def test_evidence_reparse_boundary(tmp_path, monkeypatch, blocked):
    source = "data/evals/test.md"
    write(tmp_path, source, "26 個，3% 與 21%")
    monkeypatch.setattr(tc, "ROOT", tmp_path)
    original = Path.lstat

    def reparse(path):
        if path == tmp_path / blocked:
            return type("Info", (), {"st_mode": 0, "st_file_attributes": 0x400})()
        return original(path)

    monkeypatch.setattr(Path, "lstat", reparse)
    monkeypatch.setattr(Path, "read_text", lambda *a, **k: pytest.fail("不應打開連結"))
    assert not tc.has_evidence(source, "26 個")


def test_evidence_numbers_require_whole_tokens(tmp_path, monkeypatch, roster):
    slots, cards = roster
    ev = cards["exa"]["baseline_eval"]
    source = ev["eval_doc"]
    assert tc.has_evidence(source, ev["scope_note"])
    assert "349" not in str(ev) + cards["exa"]["reason"]
    assert "21.5%" not in str(ev) + cards["exa"]["reason"]
    monkeypatch.setattr(tc, "ROOT", tmp_path)
    write(tmp_path, source, "P2 測試：126 個，13% 與 21.5%")
    assert not tc.has_evidence(source, "26 個")
    assert not tc.has_evidence(source, "3%")
    assert not tc.has_evidence(source, "21%")
    assert tc.advice(slots["web-sources"], "codex", cards, set(), "2026-12-29") is None


def test_real_roster_roundtrip_all_scope_pairs(tmp_path, roster):
    slots, cards = roster
    for agent in tc.AGENTS:
        for slot in slots:
            current = tc.report(tmp_path, slots, cards, [agent], slot, True, "2026-12-29")
            assert "建議無變化" in tc.render(current, json.loads(json.dumps(current)))
            row = current["rows"][f"{agent}/slot/{slot}"]
            if row["source"]:
                assert tc.has_evidence(row["source"], row["reason"])
