"""首訪、既有工具比對與七天輪替，所有輸入都是測試家目錄下的樣本。"""
from __future__ import annotations

import json
import shutil
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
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


def test_gui_only_bootstrap_and_review_ignore_host_path(sandbox, monkeypatch):
    home, _, _, _ = sandbox
    isolated = home / "gui"
    put(isolated / ".codex/config.toml")
    put(isolated / "projects/example-web/package.json", "{}")
    app = server.CockpitApp(home_dir=isolated, state_dir=isolated / ".omnikit", allowed_hosts=set(), mem_env={})
    monkeypatch.setattr(server.shutil, "which", lambda cmd: "/host/" + cmd)
    assert app._scoped_which("codex") is None and app._scoped_which("node") is None
    monkeypatch.setattr(server.shutil, "which", lambda _: None)
    boot = app.get_bootstrap()
    assert boot["installed_agents"] == ["codex"]
    marked = {i["id"] for i in boot["workbench"]["items"] if i["recommended_reason"]}
    assert {"frontend-design", "chrome-devtools-mcp"} <= marked
    assert "claude-code-setup" not in marked
    assert app.review_tools()["agents"] == ["Codex"]


@pytest.mark.parametrize(("target", "bad"), [("tools/gitleaks.yaml", "id: [unclosed"), ("mcp/servers.yaml", "servers: {}")])
def test_catalog_failure_preserves_rows_and_does_not_expose_paths(sandbox, monkeypatch, target, bad):
    home, state, tools, _ = sandbox
    app = server.CockpitApp(home_dir=home, state_dir=state, allowed_hosts=set(), mem_env={})
    monkeypatch.setattr(app, "_scoped_which", tools.__contains__)
    httpd = server.create_server("127.0.0.1", 0, app=app)
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()

    def post():
        conn = HTTPConnection(*httpd.server_address, timeout=15)
        try:
            conn.request("POST", "/api/recommendations", "{}", {"Content-Type": "application/json",
                                                                 "X-OmniKit-Token": app.token})
            res = conn.getresponse()
            return res.status, json.loads(res.read())
        finally:
            conn.close()

    try:
        status, first = post()
        assert status == 200 and first["rows"]
        path = state / "cockpit/recommendations.json"
        before = path.read_bytes()
        app.data_dir = home / "private-example" / "data"
        shutil.copytree(ROOT / "data", app.data_dir)
        put(app.data_dir / target, bad)
        status, result = post()
        assert status == 200 and result["partial"] and result["rows"] == first["rows"]
        assert "名冊" in result["warning"] and "private-example" not in str(result)
        assert path.read_bytes() == before
        app._last_advice.clear()
        status, cold = post()
        assert status == 400 and "名冊" in cold["error"] and "private-example" not in str(cold)
        assert path.read_bytes() == before
        app.data_dir = ROOT / "data"
        assert post()[1]["partial"] is False
    finally:
        httpd.shutdown()
        httpd.server_close()
        worker.join(timeout=5)


@pytest.mark.parametrize("target", [".claude.json", ".gemini/config/mcp_config.json",
                                    ".gemini/config/skills.json", ".gemini/config/plugins/badplug/mcp_config.json"])
def test_broken_nested_config_does_not_advance_week(sandbox, target):
    home, state, tools, review = sandbox
    tools.update({"agy", "claude"})
    review()
    path = state / "cockpit/recommendations.json"
    before = path.read_bytes()
    put(home / target, '{"mcpServers": null}' if target in (".claude.json", ".gemini/config/mcp_config.json") else "{")
    assert review(days=7)["partial"]
    assert path.read_bytes() == before


def test_claude_bom_and_extra_mcp_names(sandbox):
    home, _, tools, review = sandbox
    tools.add("claude")
    put(home / ".claude.json", '\ufeff{"mcpServers":{"playwright":{}}}')
    put(home / ".omnikit/config.json", '{"claude_homes":["~/.claude-b"]}')
    put(home / ".claude-b/.claude.json", '{"mcpServers":{"selenium":{}}}')
    result = review()
    assert not result["partial"]
    assert all(name in str(result["rows"]) for name in ("playwright", "selenium"))


def test_fresh_browser_trial_before_install(sandbox):
    home, _, tools, review = sandbox
    tools.add("node")
    put(home / ".codex/config.toml")
    assert actions(review())["chrome-devtools-mcp"] == "try"


@pytest.mark.parametrize("mode", ["npm_config_prefix", "nvm", "fnm", "volta", "path"])
def test_browser_entry_outside_appdata(sandbox, monkeypatch, mode):
    home, state, _, _ = sandbox
    prefix = home / mode
    commands = {"codex": "codex", "node": "node"}
    if mode == "npm_config_prefix":
        monkeypatch.setenv(mode, str(prefix))
    elif mode == "volta":
        monkeypatch.setenv("VOLTA_HOME", str(prefix))
        prefix = prefix / "tools/image/packages/chrome-devtools-mcp"
    elif mode == "path":
        commands["chrome-devtools-mcp"] = "chrome-devtools-mcp"
    else:
        commands["node"] = str(prefix / "bin/node" if mode == "nvm" else prefix / "node.exe")
    if mode != "path":
        root = prefix if mode == "fnm" else prefix / "lib"
        put(root / "node_modules/chrome-devtools-mcp/build/src/bin/chrome-devtools-mcp.js")
    result = recommendations.review(home, state, ROOT / "data", commands.get, now=START)
    assert actions(result)["chrome-devtools-mcp"] == "keep"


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


def test_advice_disclosure_in_browser(tmp_path):
    """以真實 details 操作驗證已讀時機，所有請求只用假資料。"""
    pw = pytest.importorskip("playwright.sync_api")
    static = ROOT / "engine/cockpit/static"
    row = {"id": "example", "name": "Example", "action": "try", "reason": "示範", "evidence": "a"}
    result = {"rows": [row], "projects": [], "agents": ["Codex"], "changes": [],
                  "checked": "2027-01-01", "next": "2027-01-08"}
    responses = {"/api/session": {"writable": True}, "/api/devmap": {"projects": {}},
                 "/api/recommendations": result}

    def respond(route):
        path = route.request.url.split("?")[0].removeprefix("http://localhost")
        if path in ("/", "/app.js", "/style.css"):
            route.fulfill(path=static / (path[1:] or "index.html"))
        elif path in responses:
            route.fulfill(json=responses[path], status=500 if "error" in responses[path] else 200)
        else:
            route.abort()

    with pw.sync_playwright() as runner:
        if not Path(runner.chromium.executable_path).exists():
            pytest.skip("需要本機 Chromium")
        browser = runner.chromium.launch(env=homes.isolated_environ(tmp_path), channel="chromium")
        page = browser.new_page(service_workers="block")
        page.route("**/*", respond)
        page.set_default_timeout(5000)
        panel = page.locator("#tool-advice")
        summary = panel.locator("summary")
        warning = page.locator("#advice-warning")
        seen = "localStorage.getItem('omnikit.advice.seen')"

        def visit():
            page.goto("http://localhost/")
            panel.wait_for()
            page.wait_for_function("!document.querySelector('#advice-refresh').disabled")
            return panel.evaluate("p => p.open")

        result["error"] = "讀取失敗"
        assert not visit() and warning.is_visible() and page.evaluate(seen) is None
        result.pop("error")
        result["partial"] = True
        assert not visit() and warning.is_visible() and page.evaluate(seen) is None
        result["partial"] = False
        page.locator("#view-devmap").evaluate("v => v.hidden = true")
        page.evaluate("loadAdvice()")
        page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        assert page.evaluate(seen) is None
        assert visit()
        page.wait_for_function(seen)
        assert not visit()
        summary.press("Enter")
        assert page.locator("#advice-body").is_visible()
        summary.press("Space")
        assert not page.locator("#advice-body").is_visible()
        result.update(checked="2027-01-08", next="2027-01-15", compared=True)
        assert not visit()
        for field, value in [("action", "keep"), ("id", "other"), ("evidence", "b"), ("reason", "更新")]:
            previous = page.evaluate(seen)
            row[field] = value
            page.evaluate("loadAdvice()")
            assert panel.evaluate("p => p.open")
            page.wait_for_function(f"old => {seen} !== old", arg=previous)
            assert not visit()
        page.add_init_script("Object.defineProperty(window, 'localStorage', {get() { throw Error() }})")
        assert visit() and page.locator("#advice-body").is_visible()
        browser.close()


def test_deep_card_http(sandbox, monkeypatch):
    test_catalog_failure_preserves_rows_and_does_not_expose_paths(
        sandbox, monkeypatch, "tools/gitleaks.yaml", "[" * 1200 + "]" * 1200)


def test_advice_labels_and_error_paths(sandbox):
    home, state, _, _ = sandbox
    put(home / ".claude/skills/example-browser/SKILL.md", "sample")
    app = server.CockpitApp(home_dir=home, state_dir=state, allowed_hosts=set(), mem_env={})
    assert actions(app.review_tools())["local/browser"] == "compare"
    assert "試用時" in recommendations._reason({"decided_at": "2026-10-10", "trigger_when": "試用時"})
    for path in [r"C:\private-example\config.yaml", "/home/private-example/file"]:
        assert "private-example" not in collector.sanitize(FileNotFoundError(path))
