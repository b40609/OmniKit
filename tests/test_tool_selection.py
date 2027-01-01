"""Personal tool selection, opt-in actions and public feed. No host configuration."""
import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "engine/scripts")]

import homes
import kit

from engine.cockpit import recommendations as rec

NOW = datetime(2027, 1, 1, tzinfo=UTC)


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


@pytest.fixture
def box(tmp_path, monkeypatch):
    home = tmp_path / "home"
    env = homes.isolated_environ(home)
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(key, env[key])
    for key in homes.CONFIG_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("T3CODE_HOME", str(home / ".t3"))
    state = home / ".omnikit"
    commands = set()

    def check(days=0, **kwargs):
        return rec.review(home, state, ROOT / "data", commands.__contains__,
                          now=NOW + timedelta(days=days), **kwargs)

    return home, state, commands, check


def test_complete_inventory_and_dated_evidence(box):
    home, _, commands, check = box
    commands.add("claude")
    put(home / "projects/shop/package.json", "{}")
    for name in ("frontend-design", "impeccable", "my-ui-design"):
        put(home / ".claude/skills" / name / "SKILL.md", "")
    put(home / ".claude/settings.json", '{"enabledPlugins":{"claude-mem@example":true}}')
    result = check()
    rows = {r["name"]: r for r in result["rows"]}
    assert {"frontend-design", "impeccable", "my-ui-design", "claude-mem"} <= rows.keys()
    assert rows["frontend-design"]["action"] == "keep"
    assert "按需" in rows["impeccable"]["reason"] and "2026-12-16" in rows["impeccable"]["reason"]
    assert rows["my-ui-design"]["action"] == "compare" and "還沒比過" in rows["my-ui-design"]["reason"]
    assert rows["claude-mem"]["action"] == "disable"
    assert all(s in rows["claude-mem"]["reason"] for s in ("2026-11-27", "額度", "omnikit-mem"))
    assert "omnikit-eval" in rows["my-ui-design"]["reason"]
    assert rows["claude-mem"]["toggle"] == "disable"


def test_all_cards_and_inactive_records(box):
    home, _, commands, check = box
    commands.add("codex")
    put(home / ".codex/config.toml", '[plugins."claude-mem@test"]\nenabled = false\n')
    for card in (ROOT / "data/tools").glob("*.yaml"):
        if card.stem != "claude-mem":
            put(home / ".agents/skills" / card.stem / "SKILL.md", "")
    rows = {r["id"]: r for r in check()["rows"]}
    assert {p.stem for p in (ROOT / "data/tools").glob("*.yaml")} <= rows.keys()
    assert rows["claude-mem"]["action"] == "inactive" and not rows["claude-mem"].get("toggle")
    assert rows["deja-vu"]["action"] == "disable" and "手動" in rows["deja-vu"]["reason"]


def test_empty_single_and_extra_home(box):
    home, state, commands, check = box
    assert check()["rows"] == []
    commands.add("codex")
    put(home / "projects/demo/go.mod", "")
    put(state / "config.json", '{"codex_homes":["~/.example"]}')
    put(home / ".example/skills/unknown-tool/SKILL.md", "")
    rows = check()["rows"]
    assert any(r["name"] == "unknown-tool" and r["action"] == "compare" for r in rows)
    assert any(r["id"] == "gitleaks" and r["action"] == "try" for r in rows)
    assert not any(r["id"] == "claude-code-setup" for r in rows)


@pytest.mark.parametrize(("agent", "file", "content"), [
    ("claude", ".claude/settings.json", '\ufeff{ "enabledPlugins" : {"claude-mem@example" : true}, "other":true }\r\n'),
    ("codex", ".codex/config.toml", '# keep\r\n[plugins."claude-mem@example"]\r\nenabled = true  # existing\r\n'),
])
def test_one_click_roundtrip_and_stale_guard(box, agent, file, content):
    home, state, commands, check = box
    commands.add(agent)
    cfg = put(home / file, content)
    intent = put(state / "kit.yaml", "# preserve me\nrev: 6\n")
    before = cfg.read_bytes(), intent.read_bytes()

    def toggle(tier):
        return kit.apply_tool_toggle("claude-mem", tier, home=home, state=state, advice_only=True,
                                     runner=lambda *_: pytest.fail("no install or remove"))

    assert next(r for r in check()["rows"] if r["id"] == "claude-mem")["toggle"] == "disable"
    assert toggle("disabled")["ok"] and b"false" in cfg.read_bytes()
    assert next(r for r in check()["rows"] if r["id"] == "claude-mem")["toggle"] == "undo"
    assert toggle("undo")["ok"]
    assert (cfg.read_bytes(), intent.read_bytes()) == before
    assert toggle("disabled")["ok"]
    edited = cfg.read_bytes() + b"\n"
    cfg.write_bytes(edited)
    with pytest.raises(ValueError):
        toggle("undo")
    assert cfg.read_bytes() == edited


def test_weekly_verified_public_update_and_failure_fallback(box):
    from engine.cockpit import public_roster

    home, state, commands, check = box
    commands.add("codex")
    put(home / "projects/demo/package.json", "{}")
    put(home / ".agents/skills/frontend-design/SKILL.md", "")
    cards = {p.name: p.read_bytes() for p in (ROOT / "data/tools").glob("*.yaml")}
    calls = []

    def fetch(url):
        calls.append(url)
        if url == public_roster.INDEX:
            return json.dumps([{"type": "file", "name": name,
                                "sha": hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()}
                               for name, raw in cards.items()]).encode()
        assert url.startswith(public_roster.RAW)
        return cards[url.split("/")[-1]]

    check(fetch=fetch)
    check(6, fetch=fetch)
    assert not calls
    original = cards["frontend-design.yaml"]
    cards["frontend-design.yaml"] = original.replace(b"status: default", b"status: retired").replace(
        b"2026-11-04", b"2027-01-07").replace(b"reason: ", "reason: 舊入口停止維護。".encode())
    result = check(7, fetch=fetch)
    assert calls and not any("demo" in url for url in calls)
    assert any("frontend-design" in c and "停止維護" in c for c in result["changes"])
    assert any(r["id"] == "frontend-design" and r["action"] == "disable" for r in result["rows"])

    def offline(_):
        raise OSError("private-example")

    mismatches = []

    def tampered(url):
        if url == public_roster.INDEX:
            return fetch(url)
        mismatches.append(url)
        return original + b"\n"

    cards["frontend-design.yaml"] = cards["frontend-design.yaml"].replace(b"2027-01-07", b"2027-01-11")
    cache = state / "cockpit/public-cards.json"
    verified = cache.read_bytes()
    for day, reader in [(14, offline), (21, tampered), (28, fetch)]:
        if day == 28:
            cards["frontend-design.yaml"] = b"id: [broken"
        result = check(day, fetch=reader)
        assert any(r["id"] == "frontend-design" and r["action"] == "disable" for r in result["rows"])
        assert "沿用" in result["source"] and "2027-01-08" in result["source"]
        assert "private-example" not in str(result)
        assert cache.read_bytes() == verified
    assert mismatches
    public_roster.set_enabled(state, False)
    result = check(35, fetch=lambda _: pytest.fail("disabled"))
    assert not result["updates_enabled"]


def test_panel_comparison_and_explicit_authorization(box, monkeypatch):
    from engine.cockpit import server

    home, state, commands, _ = box
    commands.add("claude")
    cfg = put(home / ".claude/settings.json", '{"enabledPlugins":{"claude-mem@example":true,"gitleaks@example":true}}')
    before = cfg.read_bytes()
    put(home / ".claude/skills/my-ui-design/SKILL.md", "")
    app = server.CockpitApp(home_dir=home, state_dir=state, allowed_hosts=set(), mem_env={})
    monkeypatch.setattr(app, "_scoped_which", commands.__contains__)
    row = next(r for r in app.review_tools()["rows"] if r["name"] == "my-ui-design")
    assert "0 模型" in row["reason"]
    result = app.advice_action({"op": "compare", "id": row["id"]})
    assert all(x in result["comparison"] for x in ("frontend-design", "impeccable", "omnikit-eval", "1%"))
    for tid in ("gitleaks", "../claude-mem", "local/browser"):
        with pytest.raises(ValueError):
            app.advice_action({"op": "disable", "id": tid})
    assert cfg.read_bytes() == before
    app.advice_action({"op": "disable", "id": "claude-mem"})
    assert b"false" in cfg.read_bytes()
    app.advice_action({"op": "undo", "id": "claude-mem"})
    assert cfg.read_bytes() == before
    app.advice_action({"op": "updates", "enabled": False})
    assert not app.review_tools()["updates_enabled"]


def test_cache_is_not_activation_and_unknowns_stay_distinct(box):
    home, _, commands, check = box
    commands.add("codex")
    for name in ("claude-mem", "unknown-one"):
        put(home / ".codex/plugins/cache/example" / name / "1/metadata.json", "{}")
    for name in ("browser-a", "browser-b"):
        put(home / ".agents/skills" / name / "SKILL.md", "")
    rows = {r["name"]: r for r in check()["rows"]}
    assert rows["claude-mem"]["action"] == "cached"
    assert "額度" in rows["claude-mem"]["reason"] and not rows["claude-mem"].get("toggle")
    assert rows["unknown-one"]["action"] == "cached"
    assert rows["browser-a"]["unrated"] and rows["browser-b"]["unrated"]
    assert rows["browser-a"]["id"] != rows["browser-b"]["id"]


def test_two_enabled_accounts_and_mixed_skill_remain_reversible(box):
    home, state, commands, check = box
    commands.add("codex")
    put(home / ".agents/skills/claude-mem/SKILL.md", "")
    cfg = put(home / ".codex/config.toml", '[plugins."claude-mem@test"]\nenabled = true\n')
    before = cfg.read_bytes()
    kit.apply_tool_toggle("claude-mem", "disabled", home=home, state=state, advice_only=True)
    row = next(r for r in check()["rows"] if r["id"] == "claude-mem")
    assert row["toggle"] == "undo" and "找到技能" in row["state"]
    kit.apply_tool_toggle("claude-mem", "undo", home=home, state=state, advice_only=True)
    assert cfg.read_bytes() == before
    put(state / "config.json", '{"codex_homes":["~/.second"]}')
    put(home / ".second/config.toml", before.decode())
    row = next(r for r in check()["rows"] if r["id"] == "claude-mem")
    assert not row.get("toggle") and "手動" in row["reason"]


def test_cached_decision_cannot_be_rolled_back_by_an_older_index(box):
    from engine.cockpit import public_roster as feed

    home, _, commands, check = box
    commands.add("codex")
    put(home / ".agents/skills/frontend-design/SKILL.md", "")
    cards = {p.name: p.read_bytes() for p in (ROOT / "data/tools").glob("*.yaml")}

    def fetch(url):
        if url == feed.INDEX:
            return json.dumps([{"type": "file", "name": n, "sha": feed._blob(b)} for n, b in cards.items()]).encode()
        return cards[url.split("/")[-1]]

    check(fetch=fetch)
    old = cards["frontend-design.yaml"]
    cards["frontend-design.yaml"] = old.replace(b"status: default", b"status: retired").replace(
        b"2026-11-04", b"2027-01-03")
    assert "2027-01-08" in check(7, fetch=fetch)["source"]
    cards["frontend-design.yaml"] = old
    after = check(14, fetch=fetch)
    assert "沿用" in after["source"]
    assert any(r["id"] == "frontend-design" and r["action"] == "disable" for r in after["rows"])


def test_verified_update_recovers_after_a_damaged_disk_cache(box):
    from engine.cockpit import public_roster as feed

    home, state, commands, check = box
    commands.add("codex")
    put(home / ".agents/skills/frontend-design/SKILL.md", "")
    cards = {p.name: p.read_bytes() for p in (ROOT / "data/tools").glob("*.yaml")}

    def fetch(url):
        if url == feed.INDEX:
            return json.dumps([{"type": "file", "name": n, "sha": feed._blob(b)} for n, b in cards.items()]).encode()
        return cards[url.split("/")[-1]]

    check(fetch=fetch)
    check(7, fetch=fetch)
    put(state / "cockpit/public-cards.json", "{")
    damaged = check(8, fetch=fetch)
    assert "沿用" in damaged["source"] and damaged["rows"]
    assert "2027-01-15" in check(14, fetch=fetch)["source"]


def test_weekly_source_rejects_wrong_hosts_and_undated_defaults(box):
    from engine.cockpit import public_roster as feed

    home, _, commands, check = box
    commands.add("codex")
    put(home / ".agents/skills/unknown/SKILL.md", "")
    check()
    malicious = b'[{"name":"../bad.yaml","type":"file","sha":"1234"}]'

    def reader(url):
        assert url == feed.INDEX
        return malicious

    assert "沿用" in check(7, fetch=reader)["source"]
    with pytest.raises(ValueError):
        feed.download("https://example.invalid/data/tools/unknown.yaml")
    cards = {p.name: p.read_bytes() for p in (ROOT / "data/tools").glob("*.yaml")}
    cards["unknown.yaml"] = b"id: unknown\nname: Unknown\nslots: []\nstatus: default\nadded: '2027-01-01'\n"

    def fetch(url):
        if url == feed.INDEX:
            return json.dumps([{"type": "file", "name": n, "sha": feed._blob(b)} for n, b in cards.items()]).encode()
        return cards[url.split("/")[-1]]

    res = check(14, fetch=fetch)
    assert "沿用" in res["source"]
    assert any(r["name"] == "unknown" and r["action"] == "compare" for r in res["rows"])


@pytest.mark.parametrize("source", [
    '\ufeff[plugins."claude-mem@example"]\nenabled = true',
    '[plugins."claude-mem@example"]\nother = 42\nenabled = true',
    '[plugins.claude-mem]\nenabled=true',
])
def test_codex_forms(box, source):
    home, state, _, _ = box
    path = put(home / ".codex/config.toml", source)
    original = path.read_bytes()
    for tier in ("disabled", "undo"):
        assert kit.apply_tool_toggle("claude-mem", tier, home=home, state=state, advice_only=True)["ok"]
    assert path.read_bytes() == original
