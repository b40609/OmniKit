"""同步不可讓 Codex hook 的路徑跟著執行位置跑：路徑一變信任就失效，而且 --check 要先列出來。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine" / "scripts"))

import claude_allow
import codex_hooks
import doctor
import homes
import hook_python
import sync

HOOKS = (*codex_hooks.SCRIPTS, claude_allow.DELEGATION)
LABELS = {"PreCompact": "pre_compact", "PreToolUse": "pre_tool_use", "SessionStart": "session_start", "Stop": "stop"}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), "-c", "core.longpaths=true", "-c", "user.name=example", "-c", "user.email=example@example.invalid", *args],
                   check=True, capture_output=True, timeout=60)


def _hooks_text(root: Path) -> str:
    text = 'model = "x"\n'
    for script in HOOKS:
        text = codex_hooks.add(text, codex_hooks.codex_command(script, root / "engine" / "scripts"), script) or text
    return text


def _trusted(text: str, config: Path) -> str:
    """照 Codex 的寫法補上每支 hook 的信任指紋。"""
    out = text
    for event, groups in tomllib.loads(text)["hooks"].items():
        for i, group in enumerate(groups):
            key = json.dumps(f"{config}:{LABELS[event]}:{i}:0")
            out += f'\n[hooks.state.{key}]\ntrusted_hash = "{doctor._codex_hook_hash(LABELS[event], group, group["hooks"][0])}"\n'
    return out


def _script_paths(config: Path) -> set[Path]:
    hooks = tomllib.loads(config.read_text(encoding="utf-8"))["hooks"]
    return {Path(codex_hooks.script_of(h["command"])).parent
            for event, groups in hooks.items() if event != "state" for g in groups for h in g["hooks"]}


def _wired(config: Path) -> tuple[bool, str]:
    return doctor._codex_toml_hooks_wired(config.parent, all_scripts=True, expect_delegation=True)


@pytest.fixture
def work_tmp():
    """CI 的 Windows 測試故意放在超長路徑下，pytest 的 tmp_path 會深到 git 進不去，改用短名資料夾。"""
    with tempfile.TemporaryDirectory(prefix="ch_", ignore_cleanup_errors=True) as d:
        yield Path(d)


@pytest.fixture
def machine(work_tmp: Path):
    """開發 repo＋乾淨副本 current，兩個 Codex 設定目錄。"""
    home, repo, state = work_tmp / "home", work_tmp / "repo", work_tmp / "home" / ".omnikit"
    (repo / "data" / "rules").mkdir(parents=True)
    (repo / "data" / "rules" / "baseline.md").write_text("# 安全底線\n", encoding="utf-8")
    (repo / "data" / "mcp").mkdir(parents=True)
    (repo / "data" / "mcp" / "servers.yaml").write_text("servers: {}\n", encoding="utf-8")
    (repo / "engine" / "scripts").mkdir(parents=True)
    for script in HOOKS:
        shutil.copy(ROOT / "engine" / "scripts" / script, repo / "engine" / "scripts" / script)
    _git(repo, "init", "--quiet", "--template=")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "seed")
    state.mkdir(parents=True)
    _git(state, "clone", "--quiet", "--no-hardlinks", "--template=", str(repo), str(state / "current"))
    (state / "config.json").write_text(json.dumps({"dev_link": False, "agents": ["codex"], "repo": str(repo)}), encoding="utf-8")
    settings = home / ".t3" / "userdata" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"providerInstances": {
        "cx_b": {"driver": "codex", "config": {"homePath": "~/.codex-b"}}}}), encoding="utf-8")
    configs = [home / ".codex" / "config.toml", home / ".codex-b" / "config.toml"]
    for config in configs:
        config.parent.mkdir(parents=True)
    env = sync.Env(home=home, repo=repo, state=state, which=lambda _: None,
                   runner=lambda *_: (0, "[]", ""), environ=homes.isolated_environ(home))

    def run(**kw):
        return sync.run_sync(env, do_rules=False, do_skills=False, do_user_plugins=False, **kw)

    return repo, state / "current", configs, run


def test_sync_from_repo_keeps_trusted_codex_hook_paths(machine, monkeypatch):
    """重現 12/23：兩份 Codex 的 10 支 hook 都信任 current，從開發 repo 同步後不可改指 repo。"""
    repo, current, configs, run = machine
    for config in configs:
        config.write_text(_trusted(_hooks_text(current), config), encoding="utf-8")
        assert _wired(config) == (True, "")
    before = [c.read_bytes() for c in configs]

    _, lines = run(check_only=True)
    assert not any("Codex hook" in line for line in lines), lines
    _, lines = run(background=True)
    assert not any("Codex hook" in line for line in lines), lines
    assert [c.read_bytes() for c in configs] == before
    assert all(_wired(c) == (True, "") for c in configs)

    # 副本這次更新失敗、其他設定暫時退回 repo 時，也不可讓信任失效
    monkeypatch.setattr(sync, "ensure_current_clone", lambda *_, **__: (repo, ["警告：更新失敗"]))
    run(background=True)
    assert [c.read_bytes() for c in configs] == before


def test_check_lists_codex_hook_path_changes_and_matches_sync(machine):
    """路徑真的要變時，--check 先逐支列出舊路徑與新路徑且不寫檔；實際同步的清單要一樣，也不代為信任。"""
    repo, current, configs, run = machine
    for config in configs:
        config.write_text(_trusted(_hooks_text(repo), config), encoding="utf-8")
    before = [c.read_bytes() for c in configs]
    old, new = ((root / "engine" / "scripts").as_posix() for root in (repo, current))

    rc, lines = run(check_only=True)
    preview = [line for line in lines if "Codex hook" in line]
    assert rc == 1 and len(preview) == len(HOOKS) * len(configs)
    for config in configs:
        for script in HOOKS:
            assert any(f"{old}/{script} -> {new}/{script}" in line and str(config) in line for line in preview)
    assert [c.read_bytes() for c in configs] == before

    _, lines = run()
    assert [line for line in lines if "Codex hook" in line] == preview
    for config in configs:
        assert _script_paths(config) == {current / "engine" / "scripts"}
        ok, why = _wired(config)
        assert not ok and "尚未信任" in why
    assert not any("Codex hook" in line for line in run(check_only=True)[1])


def test_script_path_is_read_from_every_shell_form():
    """三種寫法都要讀出一樣的腳本路徑；sh 寫法的路徑後面緊接 `;`，不可算進去。"""
    py, uv, script = "/usr/bin/python3", "/usr/bin/uv", "/opt/omnikit/engine/scripts/harness_hooks.py"
    for make in (hook_python.sh_command, hook_python.pwsh_command):
        assert codex_hooks.script_of(make(py, uv, script)) == script
        assert codex_hooks.script_of(make(py, uv, script.replace("omnikit", "omni kit"))) == script.replace("omnikit", "omni kit")
    assert codex_hooks.script_of(hook_python.uv_command(uv, script)) == script


def test_dev_link_and_first_install_hook_paths(machine):
    """開發模式照舊指向 repo；還沒有 hook 時，--check 列成新增。"""
    repo, _, configs, run = machine
    _, lines = run(check_only=True, dev=True)
    assert sum("新增 Codex hook" in line for line in lines) == len(HOOKS) * len(configs)
    assert not any(c.exists() for c in configs)
    run(dev=True)
    assert all(_script_paths(c) == {repo / "engine" / "scripts"} for c in configs)
