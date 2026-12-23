"""kit.py 家目錄隔離與 T3 Codex authOverlay shadow 防護回歸測試。"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import doctor
import edition
import homes
import kit
import sync


@pytest.fixture
def work_tmp():
    with tempfile.TemporaryDirectory(prefix="cs_") as d:
        yield Path(d)


def test_kit_selftest_does_not_invoke_real_cli_or_touch_preexisting_home(work_tmp: Path):
    """不依賴 monkeypatch 或 fake runner，真正能攔截舊版 bug：
    假家目錄預先建立 .codex 與 .claude，並在 PATH 最前面放會寫入呼叫日誌的假 codex/claude CLI；
    跑完 kit.py --selftest 後，假 CLI 呼叫日誌必須完全為空，且預建家目錄內容零變動。"""
    fake_home = work_tmp / "fake_real_home"
    (fake_home / ".codex").mkdir(parents=True)
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".codex" / "config.toml").write_text('model = "sentinel"\n', encoding="utf-8")
    (fake_home / ".claude" / "settings.json").write_text('{"sentinel": true}\n', encoding="utf-8")

    fake_bin = work_tmp / "fake_bin"
    fake_bin.mkdir()
    call_log = work_tmp / "cli_calls.log"
    if os.name == "nt":
        for tool in ("codex", "claude"):
            shim = fake_bin / f"{tool}.cmd"
            shim.write_text(
                f"@echo off\r\necho {tool} %*>>\"{call_log}\"\r\nexit /b 0\r\n",
                encoding="utf-8",
            )
    else:
        for tool in ("codex", "claude"):
            shim = fake_bin / tool
            shim.write_text(
                f"#!/bin/sh\necho \"{tool} $*\" >> \"{call_log}\"\nexit 0\n",
                encoding="utf-8",
            )
            shim.chmod(shim.stat().st_mode | stat.S_IEXEC)

    env = dict(os.environ)
    for var in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "T3CODE_HOME", "OMNIKIT_STATE_DIR"):
        env.pop(var, None)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")

    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "kit.py"), "--selftest"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, f"kit.py --selftest 失敗：\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    logged = call_log.read_text(encoding="utf-8") if call_log.is_file() else ""
    assert logged == "", f"kit.py --selftest 意外對真實家目錄呼叫外部 CLI：\n{logged}"
    assert sorted(p.name for p in (fake_home / ".codex").iterdir()) == ["config.toml"]
    assert (fake_home / ".codex" / "config.toml").read_text(encoding="utf-8") == 'model = "sentinel"\n'
    assert sorted(p.name for p in (fake_home / ".claude").iterdir()) == ["settings.json"]
    assert (fake_home / ".claude" / "settings.json").read_text(encoding="utf-8") == '{"sentinel": true}\n'


def test_init_workbench_never_touches_poison_home(work_tmp: Path, monkeypatch: pytest.MonkeyPatch):
    """即使 Path.home() 指向含 .codex/.claude 的毒家目錄，傳入隔離 home 後 init_workbench 絕不呼叫或寫入毒家目錄。"""
    poison_home = work_tmp / "poison_home"
    (poison_home / ".codex").mkdir(parents=True)
    (poison_home / ".claude").mkdir(parents=True)
    iso_home = work_tmp / "iso_home"
    (iso_home / ".codex").mkdir(parents=True)
    state = work_tmp / "state"
    state.mkdir()
    (state / "config.json").write_text(json.dumps({"agents": []}), encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: poison_home))
    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_runner(cmd: list[str], env_map: dict[str, str]):
        calls.append((list(cmd), dict(env_map)))
        return 0, "ok", ""

    kit.init_workbench(state, home=iso_home, repo_root=ROOT, runner=fake_runner)
    poison_norm = os.path.normcase(str(homes.canonical(poison_home)))
    for _, env_map in calls:
        for var in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "HOME", "USERPROFILE"):
            val = env_map.get(var)
            if val:
                assert not os.path.normcase(str(homes.canonical(Path(val)))).startswith(poison_norm)
    assert list((poison_home / ".codex").iterdir()) == []
    assert list((poison_home / ".claude").iterdir()) == []


@pytest.mark.parametrize("answered", [None, False, True])
def test_init_workbench_keeps_auto_approval_answer(work_tmp: Path, answered: bool | None):
    """安裝時預設啟用工具不等於本人同意免問核准：沒回答過就維持沒回答，回答過的不被改掉；本人之後自己開關才算數。"""
    home, state = work_tmp / "home", work_tmp / "state"
    home.mkdir()
    state.mkdir()
    if answered is not None:
        edition.record(state, "chrome_devtools", answered)

    def fake_runner(_cmd: list[str], _env: dict[str, str]):
        return 0, "ok", ""

    kit.init_workbench(state, home=home, repo_root=ROOT, runner=fake_runner)
    assert kit.load(state)["profiles"]["default"]["tools"]["chrome-devtools-mcp"]["tier"] == "resident"
    assert edition.decided(state, "chrome_devtools") is answered

    for tier, granted in (("disabled", False), ("resident", True)):
        kit.apply_tool_toggle("chrome-devtools-mcp", tier, state=state, home=home, repo_root=ROOT, runner=fake_runner)
        assert edition.decided(state, "chrome_devtools") is granted


def test_codex_shadow_conflicts_matrix_and_t3code_home_full_support(work_tmp: Path):
    """驗證 T3 Codex shadow 衝突矩陣、environment.CODEX_HOME 與 T3CODE_HOME 全線支援（含 discover 與 doctor）。"""
    h = work_tmp / "home"
    t3_alt = work_tmp / "custom-t3"
    shared = h / ".codex-b"
    shadow = t3_alt / "userdata" / "providers" / "codex" / "codex_b" / "shadow"
    for p in (
        h / ".codex",
        shared / ".tmp",
        shared / "tmp",
        shared / "skills",
        shared / "mcp-oauth-locks",
        shadow / ".tmp",
        shadow / "tmp",
        shadow / "plugins",  # KNOWN_SHARED_DIRECTORIES（shared 端尚無此目錄仍須抓出衝突）
        shadow / "mcp-oauth-locks",
    ):
        p.mkdir(parents=True)
    (shared / "goals_1.sqlite-shm").write_text("shm", encoding="utf-8")
    (shadow / "goals_1.sqlite-shm").write_text("shm", encoding="utf-8")
    (shared / "auth.json").write_text("{}", encoding="utf-8")
    (shadow / "auth.json").write_text("{}", encoding="utf-8")
    (shared / "models_cache.alt.json").write_text("{}", encoding="utf-8")
    (shadow / "models_cache.alt.json").write_text("{}", encoding="utf-8")
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(shared / "skills"), str(shadow / "skills"))
    else:
        os.symlink(shared / "skills", shadow / "skills")

    t3_settings = t3_alt / "userdata" / "settings.json"
    t3_settings.parent.mkdir(parents=True, exist_ok=True)
    t3_settings.write_text(json.dumps({"providerInstances": {
        "codex": {"driver": "codex", "enabled": True},
        "codex_b": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed", "homePath": "~/.codex-b"}},
        "codex_managed_env": {
            "driver": "codex", "enabled": True,
            "config": {"setupMode": "managed"},
            "environment": {"CODEX_HOME": "~/.codex-should-ignore"},
        },
    }}), encoding="utf-8")

    env_alt = {"T3CODE_HOME": str(t3_alt)}
    discovered = homes.discover(h, environ=env_alt)
    assert any(f.agent == "codex" and homes.canonical(f.path) == homes.canonical(shared) for f in discovered)

    overlays = {iid: sh for iid, sh, _ in homes.t3_codex_shadow_overlays(h, environ=env_alt)}
    assert overlays["codex_b"] == homes.canonical(shared)
    # managed 實例未設 homePath 時忽略 environment.CODEX_HOME，共用 ~/.codex
    assert overlays["codex_managed_env"] == homes.canonical(h / ".codex")
    assert homes.t3_codex_shadow_conflicts(shared, shadow) == [".tmp", "goals_1.sqlite-shm", "plugins"]

    rows = {r["agent"]: r for r in doctor.check_t3_codex_shadow_isolation(h, ["codex"], environ=env_alt)}
    assert rows["T3（codex_b）"]["status"] == doctor.FAIL
    assert "$env:CODEX_HOME=" in rows["T3（codex_b）"]["detail"]
    assert "goals_1.sqlite-shm" in rows["T3（codex_b）"]["detail"] and "plugins" in rows["T3（codex_b）"]["detail"]
    assert rows["T3（codex_managed_env）"]["status"] == doctor.WARN

    # 驗證 custom T3CODE_HOME 底下的 worktrees 亦會被 marketplace 檢查攔截
    (h / ".codex" / "config.toml").write_text(
        '[marketplaces.custom-wt]\nsource_type = "local"\n'
        f'source = {json.dumps(str(t3_alt / "worktrees" / "OmniKit" / "wt-1"))}\n',
        encoding="utf-8",
    )
    ep = doctor.check_ephemeral_marketplaces(h, ["codex"], [], [h / ".codex"], environ=env_alt)
    assert len(ep) == 1 and ep[0]["status"] == doctor.WARN and "custom-wt" in ep[0]["detail"]


def test_remove_codex_toml_tables_semantic_safety_and_edge_cases():
    """驗證 remove_codex_toml_tables 處理反斜線結尾多行字串、保留其他區段空行、並對巢狀陣列／inline table 安全退回。"""
    # 1. 跳脫反斜線結尾的多行字串（"""C:\\"""）絕不能誤刪後面的 [other]；其他區段多行字串空行必須完整保留
    raw_bs = (
        'model = "gpt-6.2-sol"\n\n'
        '[notes]\n'
        'body = """\n'
        'line1\n'
        '\n'
        '\n'
        '\n'
        '[marketplaces.omnikit-b40609]\n'
        'line2\n'
        '"""\n\n'
        '[marketplaces.omnikit-b40609]\n'
        'note = """C:\\\\"""\n'
        'source_type = "local"\n\n'
        '[other]\n'
        'keep = true\n'
    )
    cleaned_bs, removed_bs = sync.remove_codex_toml_tables(raw_bs, [("marketplaces", "omnikit-b40609")])
    assert removed_bs == ["marketplaces.omnikit-b40609"]
    doc_bs = tomllib.loads(cleaned_bs)
    assert doc_bs["other"]["keep"] is True
    assert "line1\n\n\n\n[marketplaces.omnikit-b40609]\nline2\n" == doc_bs["notes"]["body"]
    assert "omnikit-b40609" not in doc_bs.get("marketplaces", {})

    # 2. 區段內含獨立以 ["a"] 開頭（無尾隨逗號，單行可被 tomllib 誤解為 table header）的巢狀陣列：
    #    不得拋出 TOMLDecodeError，應觸發語意防線原樣退回
    raw_arr = (
        '[marketplaces.omnikit-b40609]\n'
        'matrix = [\n'
        '  ["x"],\n'
        '  ["a"]\n'
        ']\n\n'
        '[other]\n'
        'keep = true\n'
    )
    cleaned_arr, removed_arr = sync.remove_codex_toml_tables(raw_arr, [("marketplaces", "omnikit-b40609")])
    assert cleaned_arr == raw_arr and removed_arr == []

    # 3. inline table 格式不支援安全文字刪除時，回傳原字串且 disconnect 不得假報「均無殘留」
    raw_inline = '[marketplaces]\nomnikit-b40609 = { source_type = "local", source = "C:\\\\repo" }\n'
    cleaned_in, removed_in = sync.remove_codex_toml_tables(raw_inline, [("marketplaces", "omnikit-b40609")])
    assert cleaned_in == raw_inline and removed_in == []
    assert sync._toml_has_table_prefix(tomllib.loads(cleaned_in), ("marketplaces", "omnikit-b40609"))


def test_disconnect_reports_inline_table_remnant_without_false_clean(work_tmp: Path):
    """驗證 shadow 共用目錄含 inline table 時，disconnect 明確回報無法自動移除殘留，絕不假報均無殘留。"""
    h, repo, state = work_tmp / "home", work_tmp / "repo", work_tmp / "state"
    for p in (h / ".codex", h / ".codex-shadow", h / ".claude", h / ".gemini" / "config", state):
        p.mkdir(parents=True)
    (h / ".codex-shadow" / "config.toml").write_text(
        '[marketplaces]\nomnikit-b40609 = { source_type = "local", source = "C:\\\\repo" }\n',
        encoding="utf-8",
    )
    t3s = h / ".t3" / "userdata" / "settings.json"
    t3s.parent.mkdir(parents=True)
    t3s.write_text(json.dumps({"providerInstances": {
        "codex_shadow": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed", "homePath": "~/.codex-shadow"}},
    }}), encoding="utf-8")
    (repo / "data" / "mcp").mkdir(parents=True)
    (repo / "data" / "omnikit.yaml").write_text("marketplace: omnikit-b40609\n", encoding="utf-8")
    (repo / "data" / "mcp" / "servers.yaml").write_text("servers: {}\n", encoding="utf-8")
    (state / "config.json").write_text(json.dumps({"agents": ["codex"]}), encoding="utf-8")

    env = sync.Env(home=h, repo=repo, state=state, which=lambda n: "codex" if n == "codex" else None,
                   runner=lambda cmd, em: (0, "", ""), environ={})
    lines = sync.disconnect(env)
    assert any("無法安全自動移除" in ln and "marketplaces.omnikit-b40609" in ln for ln in lines)
    assert not any("均無 omnikit-b40609 殘留" in ln for ln in lines)


def test_kit_disable_plugin_on_shadow_shared_cleans_config_offline(work_tmp: Path):
    """驗證 kit.apply_tool_toggle 停用外掛時，對 T3 shadow 共用目錄改為離線移除 config.toml 區段而非只發警告留殘留。"""
    h = work_tmp / "home"
    state = work_tmp / "state"
    state.mkdir()
    (state / "config.json").write_text(json.dumps({"agents": ["codex"]}), encoding="utf-8")
    (h / ".codex").mkdir(parents=True)
    (h / ".codex-b").mkdir(parents=True)
    (h / ".codex-b" / "config.toml").write_text(
        'model = "gpt-6.2-sol"\n\n'
        '[plugins."frontend-design@omnikit-b40609"]\n'
        'enabled = true\n\n'
        '[plugins."other@keep"]\n'
        'enabled = true\n',
        encoding="utf-8",
    )
    t3s = h / ".t3" / "userdata" / "settings.json"
    t3s.parent.mkdir(parents=True)
    t3s.write_text(json.dumps({"providerInstances": {
        "codex": {"driver": "codex", "enabled": True},
        "codex_b": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed", "homePath": "~/.codex-b"}},
    }}), encoding="utf-8")

    cli_calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_runner(cmd: list[str], env_map: dict[str, str]):
        cli_calls.append((list(cmd), dict(env_map)))
        return 0, "ok", ""

    res = kit.apply_tool_toggle("frontend-design", "disabled", state=state, home=h, repo_root=ROOT, runner=fake_runner)
    b_norm = os.path.normcase(str(homes.canonical(h / ".codex-b")))
    b_calls = [cmd for cmd, em in cli_calls if em.get("CODEX_HOME") and os.path.normcase(str(homes.canonical(Path(em["CODEX_HOME"])))) == b_norm]
    assert b_calls == []
    after_doc = tomllib.loads((h / ".codex-b" / "config.toml").read_text(encoding="utf-8"))
    assert "frontend-design@omnikit-b40609" not in after_doc.get("plugins", {})
    assert after_doc["plugins"]["other@keep"]["enabled"] is True
    assert any("已離線從 config.toml 移除" in a for a in res["actions"])
