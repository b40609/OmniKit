"""首訪、既有工具比對與七天輪替，所有輸入都是測試家目錄下的樣本。"""
from __future__ import annotations

import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "engine/scripts"))

import homes
import kit

from engine.cockpit import collector, recommendations, server

START = datetime(2027, 1, 1, tzinfo=UTC)


def put(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    home = tmp_path / "home"
    env = homes.isolated_environ(home)
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(key, env[key])
    monkeypatch.setenv("T3CODE_HOME", str(home / ".t3"))
    for key in homes.CONFIG_ENV_VARS:
        if key != "T3CODE_HOME":
            monkeypatch.delenv(key, raising=False)
    state = home / ".omnikit"
    put(home / "projects/example-web/package.json", "{}")
    put(home / ".codex/config.toml", '[mcp_servers.chrome_devtools]\ncommand = "node"')
    (home / ".gemini/config").mkdir(parents=True)
    tools = {"codex", "gitleaks"}

    def review(*, days=0, **kwargs):
        return recommendations.review(home, state, ROOT / "data", tools.__contains__,
                                      now=START + timedelta(days=days), **kwargs)

    return home, state, tools, review


def actions(result):
    return {r["id"]: r["action"] for r in result["rows"]}


def test_first_visit_before_registration_and_unavailable_mcp(sandbox):
    home, state, _, review = sandbox
    put(home / ".agents/skills/example-browser/SKILL.md")
    first = review()
    assert first["agents"] == ["Codex"] and first["projects"][0]["name"] == "example-web"
    assert not collector.load_config(state)["projects"]
    assert actions(first) == {"local/browser": "keep", "gitleaks": "keep", "frontend-design": "try",
                              "chrome-devtools-mcp": "skip"}
    assert "example-browser" in str(first["rows"]) and "待比較" in str(first["rows"])
    assert "Node.js" in str(first["rows"]) and "套件入口" in str(first["rows"])
    assert first["changes"] == [] and not first["compared"]
    assert first["next"] == (START + timedelta(days=7)).isoformat()
    raw = (state / "cockpit/recommendations.json").read_text(encoding="utf-8")
    assert "example-web" not in raw and "example-browser" not in raw and str(home) not in raw
    assert not kit.kit_path(state).exists()


def test_missing_cli_is_not_an_agent_and_disabled_choice_is_respected(sandbox):
    home, state, tools, review = sandbox
    tools.clear()
    assert review()["rows"] == []
    tools.add("claude")
    put(home / ".claude/settings.json", '{"enabledPlugins":{"claude-code-setup@example":true}}')
    kit.patch(state, profile_patch={"tools": {"chrome-devtools-mcp": {"tier": "disabled"}}})
    result = actions(review())
    assert result["claude-code-setup"] == "keep"
    assert "chrome-devtools-mcp" not in result


def test_same_task_existing_skill_and_registered_server_are_different_signals(sandbox):
    home, _, tools, review = sandbox
    tools.add("node")
    assert actions(review())["chrome-devtools-mcp"] == "skip"
    put(home / "AppData/Roaming/npm/node_modules/chrome-devtools-mcp/build/src/bin/chrome-devtools-mcp.js")
    assert actions(review())["chrome-devtools-mcp"] == "keep"
    put(home / ".codex/config.toml", '[mcp_servers.chrome_devtools]\nenabled=false')
    put(home / "projects/example-web/.agents/skills/browserless/SKILL.md")
    assert actions(review())["chrome-devtools-mcp"] == "try"
    put(home / ".codex/config.toml", '[mcp_servers.playwright]\ncommand="example"')
    assert actions(review())["chrome-devtools-mcp"] == "skip"
    put(home / ".omnikit/config.json", '{"codex_homes":["~/.codex-b"]}')
    put(home / ".codex-b/skills/impeccable/SKILL.md")
    assert actions(review())["impeccable"] == "keep"
    assert "frontend-design" not in actions(review())


def test_switch_preserves_each_weekly_baseline_and_rejects_unknown_paths(sandbox):
    home, state, _, review = sandbox
    put(home / "projects/sample-python/pyproject.toml")
    first = review()
    python = review(days=1, project=first["projects"][1]["id"])
    assert actions(python) == {"gitleaks": "keep"}
    web = review(days=2, project=first["project"])
    assert web["checked"] == first["checked"] and web["next"] == first["next"]
    with pytest.raises(ValueError):
        review(project=str(home))
    assert not collector.load_config(state)["projects"]


def test_weekly_only_reports_changed_decisions_and_recovers_after_read_failure(sandbox):
    home, state, _, review = sandbox
    path = state / "cockpit/recommendations.json"
    assert review(background=True) is None and not path.exists()
    first = review()
    before = path.read_bytes()
    put(home / ".agents/skills/impeccable/SKILL.md")
    assert review(days=6, background=True) is None
    assert actions(review(days=6))["impeccable"] == "keep"
    assert path.read_bytes() == before
    put(home / ".codex/config.toml", "not valid toml")
    assert review(days=7)["partial"] is True
    assert path.read_bytes() == before
    put(home / ".codex/config.toml", '[mcp_servers.chrome_devtools]\ncommand = "node"')
    due = review(days=7, background=True)
    assert due["checked"] == first["next"] and due["compared"]
    assert due["changes"] == ["frontend-design · 試用 → 未列入", "impeccable · 未列入 → 保留"]
    assert review(days=8)["changes"] == due["changes"]
    again = review(days=14)
    assert again["compared"] and again["changes"] == []
    put(path, "{broken")
    assert review(days=15)["compared"] is False


def test_runtime_poller_runs_due_review_without_browser_or_system_schedule(sandbox, monkeypatch):
    home, state, tools, review = sandbox
    review(days=-14)
    put(home / ".agents/skills/impeccable/SKILL.md")
    app = server.CockpitApp(home_dir=home, state_dir=state, default_repo_root=None, mem_env={}, allowed_hosts=set())
    monkeypatch.setattr(app, "_scoped_which", tools.__contains__)
    monkeypatch.setattr(app, "poll_once", dict)
    # 只以測試時鐘推進產品週檢，禁止修改系統時間。
    run = recommendations.review
    checked = threading.Event()

    def at_deadline(*args, **kwargs):
        result = run(*args, **kwargs, now=START)
        checked.set()
        return result

    monkeypatch.setattr(recommendations, "review", at_deadline)
    thread = app.start_runtime_poller(interval=60)
    try:
        assert checked.wait(10)
    finally:
        app.stop_runtime_poller()
        thread.join(timeout=5)
    assert "impeccable · 未列入 → 保留" in app.review_tools()["changes"]


def test_card_evidence_update_and_expiry_without_installation(sandbox):
    _, state, _, _ = sandbox
    catalog = kit.build_workbench_catalog(state, ROOT / "data", project_files=["package.json"], available_agents={"codex"})
    item = next(i for i in catalog["items"] if i["id"] == "frontend-design")
    assert not next(i for i in catalog["items"] if i["id"] == "claude-code-setup")["recommended_reason"]

    def snapshot():
        rows = recommendations.decide(catalog, set(), [], "2027-01-01")
        return recommendations._snapshot(rows)

    old = snapshot()
    item["decided_at"] = "2027-01-01"
    updated = snapshot()
    assert recommendations._changes(old, updated) == ["frontend-design · 依據更新，仍建議試用"]
    item["trial_until"] = "2027-01-01"
    assert recommendations._changes(updated, snapshot()) == ["frontend-design · 試用 → 先不裝"]
    assert not kit.kit_path(state).exists()
