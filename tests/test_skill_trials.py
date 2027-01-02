"""Standalone skills are tested exclusively under an isolated home."""
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine/scripts"))

import homes
import skill_trials as trials

TODAY = date(2027, 1, 1)
NAMES = ["agent-reach", "deep-research", "delegate-task", "investigate-first", "ria", "search-first", "lean-build", "safe-refactor", "surgical-patch", "competitors-analysis", "reverse-engineer", "reverse-engineer-anything", "find-skills", "skill-discovery", "archify", "graphify"]


@pytest.fixture
def box(tmp_path, monkeypatch):
    home = tmp_path / "home"
    env = homes.isolated_environ(home)
    for k in homes.CONFIG_ENV_VARS:
        monkeypatch.delenv(k, raising=False)
    for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(k, env[k])
    monkeypatch.setenv("T3CODE_HOME", str(home / ".t3"))
    return home, home / ".omnikit"


def setup_pair(box, agent, monkeypatch, raw=None):
    home, _ = box
    root = home / {"codex": ".codex", "claude-code": ".claude", "antigravity": ".gemini"}[agent]
    base = root / ("config/skills" if agent == "antigravity" else "skills")
    digests = {}
    for name in NAMES:
        path = base / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\ndescription: same purpose\n---\n{name} actual work", encoding="utf8")
        digests[name] = trials.digest(path.read_text(encoding="utf8").encode())
    config = root / trials.CONFIG[agent]
    config.write_bytes(raw if raw is not None else (
        b'# keep\r\n' if agent == "codex" else b'\xef\xbb\xbf{ "example": 7 }\r\n'))
    monkeypatch.setattr(trials, "REVIEWS", [{"id": "skill-discovery", "keeper": "delegate-task",
                        "loss": "separate entry", "hashes": [digests["skill-discovery"], digests["delegate-task"]]}])
    return base, config


@pytest.mark.parametrize("agent", ["codex", "claude-code", "antigravity"])
def test_review_and_two_weeks(box, agent, monkeypatch):
    base, config = setup_pair(box, agent, monkeypatch)
    original = config.read_bytes()
    skills = {p: p.read_bytes() for p in base.glob("*/SKILL.md")}
    row, = trials.listing(*box, TODAY)
    assert row["id"] == "skill-discovery" and row["keeper"] == "delegate-task"
    assert row["loss"] and not row["blocked"] and config.read_bytes() == original
    key = row["key"]
    trials.change(*box, key, "start", TODAY)
    paused = config.read_bytes()
    import tool_priorities

    inventory = tool_priorities.inspect_tools(box[0])
    assert next(r for r in inventory["sets"] if r["id"] == "skill-discovery")["state"] == "關著"
    assert paused != original and b"skill-discovery" in paused
    assert trials.listing(*box, TODAY + timedelta(days=13))[0]["status"] == "paused"
    due = TODAY + timedelta(days=14)
    assert trials.listing(*box, due)[0]["status"] == "due"
    trials.change(*box, key, "extend", due)
    assert trials.listing(*box, due)[0]["status"] == "paused"
    trials.change(*box, key, "keep", due + timedelta(days=14))
    assert trials.listing(*box, due + timedelta(days=100))[0]["status"] == "kept"
    assert config.read_bytes() == paused
    trials.change(*box, key, "restore", due)
    assert config.read_bytes() == original
    assert all(p.read_bytes() == v for p, v in skills.items())


def test_names_and_descriptions_do_not_prove_overlap(box, monkeypatch):
    base, config = setup_pair(box, "antigravity", monkeypatch)
    key = trials.listing(*box, TODAY)[0]["key"]
    for name in ("skill-discovery", "delegate-task"):
        path = base / name / "SKILL.md"
        raw = path.read_bytes()
        path.write_bytes(raw + b"\nchanged responsibility")
        assert not trials.listing(*box, TODAY)
        with pytest.raises(ValueError):
            trials.change(*box, key, "start", TODAY)
        path.write_bytes(raw)
    (base.parent.parent / "GEMINI.md").write_text("Use skill-discovery", encoding="utf8")
    assert trials.listing(*box, TODAY)[0]["blocked"]
    with pytest.raises(ValueError):
        trials.change(*box, key, "start", TODAY)
    assert b"exclude" not in config.read_bytes()


def test_unmanaged_and_concurrent_edit(box, monkeypatch):
    _, config = setup_pair(box, "antigravity", monkeypatch, b'{"exclude":["other"]}')
    key = trials.listing(*box, TODAY)[0]["key"]
    trials.change(*box, key, "start", TODAY)
    changed = config.read_bytes() + b" "
    config.write_bytes(changed)
    with pytest.raises(ValueError):
        trials.change(*box, key, "restore", TODAY)
    assert config.read_bytes() == changed
    with pytest.raises(ValueError):
        trials.change(*box, "../bad", "start", TODAY)


def test_legacy_source_and_incoming_reference(box, monkeypatch):
    base, config = setup_pair(box, "antigravity", monkeypatch)
    (base / "lean-build/SKILL.md").write_text("Use skill-discovery", encoding="utf8")
    assert trials.listing(*box, TODAY)[0]["referenced"]
    (base / "lean-build/SKILL.md").write_text("Other work", encoding="utf8")
    legacy = base.parent.parent / "antigravity-cli/skills/skill-discovery"
    legacy.mkdir(parents=True)
    (legacy / "SKILL.md").write_text("CLI priority", encoding="utf8")
    assert "不能單獨停用" in trials.listing(*box, TODAY)[0]["blocked"]
    assert b"exclude" not in config.read_bytes()


def test_existing_json_fields_and_disabled_keeper(box, monkeypatch):
    _, config = setup_pair(box, "claude-code", monkeypatch, b'{"skillOverrides":{"other":"off"}}')
    original = config.read_bytes()
    key = trials.listing(*box, TODAY)[0]["key"]
    trials.change(*box, key, "start", TODAY)
    assert b'"other":"off"' in config.read_bytes()
    trials.change(*box, key, "restore", TODAY)
    assert config.read_bytes() == original
    config.write_bytes(b'{"skillOverrides":{"delegate-task":"off"}}')
    with pytest.raises(ValueError):
        trials.change(*box, key, "start", TODAY)


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_explicit_enabled_and_project_rules(box, agent, monkeypatch):
    import json

    base, config = setup_pair(box, agent, monkeypatch)
    target = base / "skill-discovery/SKILL.md"
    raw = (b'{"skillOverrides":{"skill-discovery": "on"}}' if agent == "claude-code" else
           b'[other]\nenabled = true\n[[skills.config]]\npath = ' +
           json.dumps(str(target)).encode() + b'\r\nenabled = true # note\r\n')
    config.write_bytes(raw)
    key = trials.listing(*box, TODAY)[0]["key"]
    project = box[0] / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("Use skill-discovery", encoding="utf8")
    with pytest.raises(ValueError):
        trials.change(*box, key, "start", TODAY, projects=[project])
    assert config.read_bytes() == raw
    trials.change(*box, key, "start", TODAY)
    assert config.read_bytes() != raw
    trials.change(*box, key, "restore", TODAY)
    assert config.read_bytes() == raw
