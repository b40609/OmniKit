"""Cold inventory and scoped call counters. Every file is a sandbox fixture."""
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "engine/scripts")]

import homes

NOW = datetime(2027, 1, 1, 12, tzinfo=UTC)


def put(p, body):
    p.parent.mkdir(exist_ok=True, parents=True)
    p.write_bytes(body.encode())
    return p


def skill(p, name, desc="frontend design", manual=False):
    return put(p / name / "SKILL.md",
               f"---\nname: {name}\ndescription: {desc}\ndisable-model-invocation: {str(manual).lower()}\n---\nprivate")


@pytest.fixture
def box(tmp_path, monkeypatch):
    home = tmp_path / "home"
    env = homes.isolated_environ(home)
    for k in homes.CONFIG_ENV_VARS:
        monkeypatch.delenv(k, raising=False)
    for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(k, env[k])
    monkeypatch.setenv("T3CODE_HOME", str(home / ".t3"))
    return home


def inspect(home, consent=False):
    import tool_priorities
    return tool_priorities.inspect_tools(home, consent=consent, now=NOW)


def by_id(report):
    return {r["id"]: r for r in report["sets"]}


def test_bundles_owned_temporary_switches_cost_and_no_consent(box, monkeypatch):
    import autoscan_history

    monkeypatch.setattr(autoscan_history, "transcript_files", lambda *_: pytest.fail("no consent"))
    skills = box / ".agents/skills"
    for n in ("omnikit", "ok", "ambitious", "omnikit-verify", "caveman", "caveman-help", "ultracave", "okx-a", "okx-b"):
        skill(skills, n)
    cache = box / ".codex/plugins/cache/example"
    for n in ("one", "two"):
        skill(cache / "pack/1/skills", n, "inspect a web browser")
    for n in ("plugin-install-old", "plugin-backup-old", "left"):
        (cache / n).mkdir()
    put(box / ".codex/config.toml", '[plugins."pack@example"]\nenabled=true\n[mcp_servers.foo]\n'
        'command="never-show"\n[mcp_servers.foo.env]\nKEY="never-show"\n[mcp_servers.bar]\nenabled=false\n')
    put(box / ".claude/settings.json", '{"enabledPlugins":{"claude-mem@ex":false},"env":{"KEY":"never-show"}}')
    report = inspect(box)
    r = by_id(report)
    assert set(r) == {"okx", "caveman", "pack", "foo", "bar", "claude-mem", "left"}
    assert r["foo"]["state"] == "開著" and r["bar"]["state"] == r["claude-mem"]["state"] == "關著"
    assert r["left"]["state"] == "只剩快取" and len(report["residue"]) == 2
    assert len(r["caveman"]["skills"]) == 3 and len(r["pack"]["skills"]) == 2
    assert r["pack"]["tokens"] > 0 and all(s["tokens"] > 0 for s in r["pack"]["skills"])
    assert "never-show" not in str(report) and "private" not in str(report)
    assert all(row["calls90"] is None and row["action"] != "建議停用" for row in r.values())


def event(day, name, tag):
    return json.dumps({"timestamp": (NOW - timedelta(days=day)).isoformat(), "type": "assistant",
                       "message": {"content": [{"type": "tool_use", "name": "Skill", "id": tag,
                                                "input": {"skill": name, "args": "private-text"}}]}})


def test_usage_windows_dedup_partial_manual_and_group_safety(box):
    skills = box / ".claude/skills"
    for n in ("a", "b", "c", "d"):
        skill(skills, n, "find reusable skills" if n != "d" else "browser automation", n != "c")
    log = box / ".claude/projects/demo/log.jsonl"
    events = [event(d, "a", str(d)) for d in range(90)]
    put(log, "\n".join([*events, events[0], event(91, "b", "past"),
                        '{"type":"user","content":"private-text Skill b"}']))
    result = inspect(box, True)
    r = by_id(result)
    assert (r["a"]["calls30"], r["a"]["calls90"], r["a"]["last"]) == (30, 90, "2027-01-01")
    assert r["b"]["action"] == "建議停用" and r["b"]["calls90"] == 0
    assert r["c"]["calls90"] is None and "無法判斷使用情況" in r["c"]["usage"]
    assert r["d"]["action"] != "建議停用" and r["d"]["tokens"] == 0
    assert "private-text" not in str(result) and str(box) not in str(result)
    put(log, "\n".join([*events, "{"]))
    assert by_id(inspect(box, True))["b"]["calls90"] is None
    put(log, event(0, "a", "once"))
    assert by_id(inspect(box, True))["b"]["action"] != "建議停用"


def test_structured_codex_and_untimed_antigravity(box):
    put(box / ".codex/config.toml", "[mcp_servers.browser]\nenabled = true")
    skill(box / ".gemini/config/skills", "x")
    put(box / ".codex/sessions/2026/12/31/demo.jsonl", "\n".join(json.dumps({
        "type": "response_item", "timestamp": (NOW - timedelta(days=day)).isoformat(),
        "payload": {"type": "function_call", "call_id": str(day), "name": "mcp__browser__open",
                    "arguments": "private-text"}}) for day in (1, 31, 94, -2)))
    put(box / ".gemini/brain/demo/.system_generated/logs/transcript.jsonl",
        '{"type":"PLANNER_RESPONSE","tool_calls":[{"name":"view_file","args":{"Path":"skills/x/SKILL.md"}}]}')
    r = by_id(inspect(box, True))
    assert r["browser"]["calls30"] == 1 and r["browser"]["calls90"] == 2
    assert r["x"]["calls90"] is None and r["x"]["last"] is None


def test_only_five_no_unproven_disable_and_empty(box):
    assert inspect(box)["top"] == []
    for n in range(9):
        skill(box / ".agents/skills", f"example-{n}", "browser automation " + "detail " * n)
    report = inspect(box)
    assert len(report["top"]) == 5 and report["top"][0] == "example-8"
    assert {r["action"] for r in report["sets"]} == {"值得比一次"}
    assert len({r["group"] for r in report["sets"]}) == 1


def test_panel_blocks_unverified_retirement(box):
    from engine.cockpit import server

    cfg = put(box / ".claude/settings.json", '{"enabledPlugins":{"claude-mem@demo":true}}')
    before = cfg.read_bytes()
    app = server.CockpitApp(home_dir=box, state_dir=box / ".omnikit", allowed_hosts=set(), mem_env={})
    report = app.panel_advice({})
    assert not report["priorities"]["consent"]
    assert by_id(report["priorities"])["claude-mem"]["action"] != "建議停用"
    assert "停用" not in str(report["rows"])
    with pytest.raises(ValueError):
        app.panel_action({"op": "disable", "id": "claude-mem"})
    assert cfg.read_bytes() == before


def test_consent_is_one_request_only(box, monkeypatch):
    import tool_usage

    from engine.cockpit import server

    skill(box / ".claude/skills", "example")
    reads = []

    def count(*args):
        reads.append(True)
        return {}, set()

    monkeypatch.setattr(tool_usage, "summarize", count)
    app = server.CockpitApp(home_dir=box, state_dir=box / ".omnikit", allowed_hosts=set(), mem_env={})
    assert not app.panel_advice({"count_calls": "true"})["priorities"]["consent"]
    assert not reads
    assert app.panel_advice({"count_calls": True})["priorities"]["consent"]
    assert not app.panel_advice({})["priorities"]["consent"]
    assert reads == [True]


def test_mixed_installations_and_partial_config(box):
    put(box / ".claude/settings.json", '{"enabledPlugins":{"pack@example":false}}')
    put(box / ".codex/config.toml", '[plugins."pack@example"]\nenabled = true')
    (box / ".claude-other/skills").mkdir(parents=True)
    put(box / ".claude-other/settings.json", "{")
    report = inspect(box, True)
    assert set(by_id(report)["pack"]["states"]) == {"關著", "開著"}
    assert report["partial"] and by_id(report)["pack"]["action"] != "建議停用"


def test_slash_subagents_and_unknown_coverage(box):
    for n in ("peer", "slash", "child", "missing"):
        skill(box / ".claude/skills", n, manual=True)
    root = box / ".claude/projects/demo"
    events = [event(d, "peer", str(d)) for d in range(90)]
    for d in range(90):
        events.append(json.dumps({"type": "user", "timestamp": (NOW - timedelta(days=d)).isoformat(),
                                  "message": {"content": "<command-name>/slash</command-name>"}}))
    put(root / "main.jsonl", "\n".join(events))
    sub = put(root / "main/subagents/agent-1.jsonl", event(1, "child", "nested"))
    r = by_id(inspect(box, True))
    for n, count in (("slash", 90), ("child", 1)):
        assert r[n]["calls90"] == count and r[n]["action"] == "留著"
    assert r["slash"]["calls30"] == 30
    put(sub, '{"type":"user","message":{"content":"<command-name>/missing</command-name>"}}')
    assert by_id(inspect(box, True))["missing"]["calls90"] is None


@pytest.fixture
def panel_post(box):
    import threading
    from http.client import HTTPConnection

    from engine.cockpit import server

    put(box / ".claude/settings.json", '{"enabledPlugins":{"claude-mem@demo":true}}')
    app = server.CockpitApp(home_dir=box, state_dir=box / ".omnikit", allowed_hosts=set(), mem_env={})
    httpd = server.create_server("127.0.0.1", 0, app=app)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()

    def post(**body):
        conn = HTTPConnection(*httpd.server_address, timeout=15)
        try:
            conn.request("POST", "/api/recommendations" + ("/action" if "op" in body else ""),
                         json.dumps(body), {"Content-Type": "application/json", "X-OmniKit-Token": app.token})
            res = conn.getresponse()
            return res.status, json.loads(res.read())
        finally:
            conn.close()

    try:
        yield app, post
    finally:
        httpd.shutdown()
        httpd.server_close()
        worker.join(timeout=5)


@pytest.mark.parametrize("bad", [None, "", "groups: [unclosed", "{}", "groups: null"])
def test_http_purpose_failure(box, panel_post, bad):
    import shutil

    app, post = panel_post
    app.data_dir = box / "private-example/data"
    shutil.copytree(ROOT / "data", app.data_dir)
    path = app.data_dir / "tool-purposes.yaml"
    if bad is None:
        path.rename(path.with_suffix(".fixture"))
    else:
        put(path, bad)
    status, result = post()
    assert status == 200 and result["rows"] and "用途" in result["warning"]
    assert "private-example" not in str(result) and not result.get("priorities")
    assert not any(r.get("toggle") == "disable" or r["action"] == "disable" for r in result["rows"])
    assert post(op="disable", id="claude-mem", intent="catalog")[0] == 400


def test_http_explicit_plugin_toggle_without_history(box, panel_post, monkeypatch):
    import tool_usage

    monkeypatch.setattr(tool_usage, "summarize", lambda *_: pytest.fail("unexpected consent"))
    _, post = panel_post
    path = box / ".claude/settings.json"
    before = path.read_bytes()
    status, result = post()
    assert status == 200 and by_id(result["priorities"])["claude-mem"]["can_disable"]
    assert post(op="disable", id="claude-mem", intent="catalog")[0] == 200
    assert b"false" in path.read_bytes()
    assert post(op="undo", id="claude-mem")[0] == 200
    assert before == path.read_bytes()
