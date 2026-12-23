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


def _setup_repo_without_current(work_tmp: Path):
    """建立含 10 支 hook 的 git repo 與兩個 Codex 設定目錄，不先建 current。"""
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

    return env, repo, state / "current", configs, run


def test_stale_current_missing_scripts_falls_back_per_script_without_breaking_trusted(machine, monkeypatch):
    """必修 1（實驗 2B）：current 過舊缺 2 支新腳本且更新失敗時，既有 8 支保留 current 信任，缺的 2 支退回 repo 並告警。"""
    repo, current, configs, run = machine
    missing = (claude_allow.OUTPUT_BUDGET, claude_allow.DELEGATION)
    kept = tuple(s for s in HOOKS if s not in missing)
    for script in missing:
        (current / "engine" / "scripts" / script).unlink()

    # 兩份 Codex 原本都已信任舊版 8 支指向 current 的 hook
    for config in configs:
        text = 'model = "x"\n'
        for script in kept:
            text = codex_hooks.add(text, codex_hooks.codex_command(script, current / "engine" / "scripts"), script) or text
        config.write_text(_trusted(text, config), encoding="utf-8")

    monkeypatch.setattr(sync, "ensure_current_clone", lambda *_, **__: (repo, ["警告：更新失敗"]))
    _, lines = run(background=True)

    assert any("缺少 Codex hook 腳本" in line and claude_allow.OUTPUT_BUDGET in line and claude_allow.DELEGATION in line for line in lines), lines
    for config in configs:
        doc = tomllib.loads(config.read_text(encoding="utf-8"))
        by_script: dict[str, str] = {}
        for event, groups in doc["hooks"].items():
            if event == "state":
                continue
            for group in groups:
                for h in group["hooks"]:
                    sp = codex_hooks.script_of(h["command"])
                    assert sp and Path(sp).is_file(), f"不可寫入不存在的腳本路徑：{h['command']}"
                    by_script[Path(sp).name] = sp
        assert set(by_script) == set(HOOKS)
        for script in kept:
            assert Path(by_script[script]).parent == current / "engine" / "scripts"
        for script in missing:
            assert Path(by_script[script]).parent == repo / "engine" / "scripts"
        # 既有 8 支的信任指紋仍有效
        ok, why = doctor._codex_toml_hooks_wired(config.parent, all_scripts=False, expect_delegation=False)
        assert ok or all(s not in why for s in kept), why


def test_non_git_residual_current_falls_back_to_repo(work_tmp):
    """必修 1（實驗 2C）：current 為非 git 殘留目錄（僅含 baseline.md、缺 engine/scripts）時，一律退回 repo 且預覽與套用一致。"""
    env, repo, current, configs, run = _setup_repo_without_current(work_tmp)
    (current / "data" / "rules").mkdir(parents=True)
    (current / "data" / "rules" / "baseline.md").write_text("# 殘留\n", encoding="utf-8")

    assert env.target_root(False) == repo

    rc, chk_lines = run(check_only=True)
    preview = [line for line in chk_lines if "Codex hook" in line]
    assert rc == 1 and len(preview) == len(HOOKS) * len(configs)
    assert all((repo / "engine" / "scripts").as_posix() in line for line in preview)
    assert not any((current / "engine" / "scripts").as_posix() in line for line in preview)

    _, apply_lines = run()
    applied = [line for line in apply_lines if "Codex hook" in line]
    assert applied == preview
    for config in configs:
        assert _script_paths(config) == {repo / "engine" / "scripts"}
    rc_after, after_lines = run(check_only=True)
    assert rc_after == 0 and not any("Codex hook" in line for line in after_lines)


def test_sh_script_and_python_paths_with_quotes_and_semicolons():
    """必修 2（實驗 5/5A/5B 與同類位置）：Linux sh 路徑含單引號、空白與分號時，script_of、direct_python 與 still_valid 皆正確。"""
    py = "/opt/o' k/bin/python3"
    uv = "/usr/bin/uv"
    s_repo = "/opt/o'k/repo/engine/scripts/harness_hooks.py"
    s_cur = "/opt/o'k/current/engine/scripts/harness_hooks.py"
    s_semi = "/opt/o'k;x/engine/scripts/harness_hooks.py"

    c_repo = hook_python.sh_command(py, uv, s_repo)
    c_cur = hook_python.sh_command(py, uv, s_cur)
    c_semi = hook_python.sh_command(py, uv, s_semi)

    assert codex_hooks.script_of(c_repo) == s_repo
    assert codex_hooks.script_of(c_cur) == s_cur
    assert codex_hooks.script_of(c_semi) == s_semi
    assert hook_python.direct_python(c_repo) == py
    assert codex_hooks.script_of(r"elif [ -f /opt/a\;b/s.py ]; then exec /usr/bin/uv run --quiet --script /opt/a\;b/s.py; fi") == "/opt/a;b/s.py"
    assert not codex_hooks.still_valid(c_repo, c_cur)
    old_toml = codex_hooks.add("", c_repo, claude_allow.HARNESS)
    assert old_toml is not None and codex_hooks.add(old_toml, c_cur, claude_allow.HARNESS) is not None


def test_check_preview_matches_sync_when_current_not_yet_created(work_tmp):
    """必修 3（實驗 3A/3B）：dev_link=false 且 current 尚未建立時，--check 須以預期 current 預覽並與實際同步一致。"""
    _, repo, current, configs, run = _setup_repo_without_current(work_tmp)
    cur_scripts = (current / "engine" / "scripts").as_posix()
    repo_scripts = (repo / "engine" / "scripts").as_posix()

    # 3A：尚無 hook -> --check 預覽新增到 current，不寫檔，不建 current
    rc_a, lines_a = run(check_only=True)
    preview_a = [line for line in lines_a if "Codex hook" in line]
    assert rc_a == 1 and len(preview_a) == len(HOOKS) * len(configs)
    assert all("新增 Codex hook" in line and cur_scripts in line for line in preview_a)
    assert not current.exists() and not any(c.exists() for c in configs)

    # 3B：既有 hook 指向 repo 且 current 仍未建立 -> --check 列出 20 筆 repo -> current，實際 sync 結果相同
    for config in configs:
        config.write_text(_trusted(_hooks_text(repo), config), encoding="utf-8")
    before = [c.read_bytes() for c in configs]
    rc_b, lines_b = run(check_only=True)
    preview_b = [line for line in lines_b if "Codex hook" in line]
    assert rc_b == 1 and len(preview_b) == len(HOOKS) * len(configs)
    assert all(f"{repo_scripts}/" in line and f"-> {cur_scripts}/" in line for line in preview_b)
    assert [c.read_bytes() for c in configs] == before and not current.exists()

    _, applied_lines = run()
    assert [line for line in applied_lines if "Codex hook" in line] == preview_b
    assert current.is_dir() and all(_script_paths(c) == {current / "engine" / "scripts"} for c in configs)


def test_check_preview_uses_repo_headers_when_current_lags_behind(machine, monkeypatch):
    """必修 3（實驗 3C）：current 落後於 repo（腳本剛改成純標準庫）時，--check 須讀 repo 標頭預告指令變更。"""
    _, current, configs, run = machine
    py = Path(sys.executable).as_posix()
    monkeypatch.setattr(hook_python, "resolve", lambda *_, **__: py)

    # 模擬 current 裡的 harness_hooks.py 是舊版（非純標準庫 -> 走 uv run），而 repo 已更新為純標準庫並 commit
    cur_h = current / "engine" / "scripts" / claude_allow.HARNESS
    cur_h.write_text("# /// script\n# dependencies = [\"pyyaml\"]\n# ///\n", encoding="utf-8")
    for config in configs:
        config.write_text(_trusted(_hooks_text(current), config), encoding="utf-8")

    # 確認目前 config.toml 裡的 harness_hooks.py 確實是 uv 寫法
    doc_before = tomllib.loads(configs[0].read_text(encoding="utf-8"))
    old_cmd = doc_before["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert hook_python.direct_python(old_cmd) is None

    rc, chk_lines = run(check_only=True)
    preview = [line for line in chk_lines if "Codex hook" in line]
    assert rc == 1 and len(preview) == len(configs)
    assert all("更新 Codex hook 指令" in line and claude_allow.HARNESS in line for line in preview)

    _, sync_lines = run()
    assert [line for line in sync_lines if "Codex hook" in line] == preview


def test_apply_failure_does_not_report_false_hook_changes(machine, monkeypatch):
    """必修 3（實驗 3D）：codex_hooks.apply 失敗或回非 0 時不可先報已新增／變更，只記警告且不寫檔。"""
    _, _, configs, run = machine
    monkeypatch.setattr(codex_hooks, "apply", lambda *_, **__: (_ for _ in ()).throw(OSError("disk full")))

    _, lines = run()
    assert any("無法套用 Codex hook" in line and "disk full" in line for line in lines), lines
    assert not any(
        any(tag in line for tag in ("新增 Codex hook", "變更 Codex hook", "更新 Codex hook 指令"))
        for line in lines
    ), lines
    assert not any(c.exists() for c in configs)

    monkeypatch.setattr(codex_hooks, "apply", lambda *_, **__: 1)
    _, lines_rc = run()
    assert any("套用 Codex hook 失敗" in line for line in lines_rc), lines_rc
    assert not any(
        any(tag in line for tag in ("新增 Codex hook", "變更 Codex hook", "更新 Codex hook 指令"))
        for line in lines_rc
    ), lines_rc

