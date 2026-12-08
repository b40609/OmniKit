"""P0 純 bug 修補專屬回歸測試（工作包 omnikit-p0-bugfix-20261208）：
- P0-8：Antigravity Stop hook 缺 continuationActive 不得無限迴圈；不對 repo 外一次性／scratch 腳本跑 ruff。
- P0-3：T3 停用全部 Claude 實例時，dispatch brief 不得派給幽靈 native，改派健康跨家實例；單帳號無 T3 不受影響。
- P0-7：doctor.py 真實檢核 ~/.codex/config.toml、~/.gemini skills.json 與 MCP、~/.t3/userdata/settings.json 預設／備援／專案模型選擇。
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import dispatch
import doctor
import harness_hooks as hh
import homes
import profiles
import sync


def _bad_ruff_runner(cmd: list[str]) -> tuple[int, str]:
    return 1, f"{cmd[-1]}:1:8: F401 [*] `os` imported but unused\n"


# ---------------------------------------------------------------------------
# P0-8: harness_hooks.py — Antigravity Stop 無限迴圈 + repo 外一次性腳本誤掃
# ---------------------------------------------------------------------------


def test_p0_8_agy_stop_hook_never_infinite_loops_without_continuation_flag(tmp_path: Path):
    """真機重現：Antigravity Stop 重試若未帶 continuationActive，第 2 次收尾仍必須放行，絕不死鎖。"""
    state_dir = tmp_path / "state"
    repo_dir = tmp_path / "my_repo"
    repo_dir.mkdir(parents=True)
    py_file = repo_dir / "app.py"
    py_file.write_text("import os\n", encoding="utf-8")

    env = {"OMNIKIT_STATE_DIR": str(state_dir), "OMNIKIT_TRIPWIRE_LOG": "0"}

    # 1. Antigravity 寫入專案內 .py 檔（含 ruff 錯誤）
    post = {
        "hookEventName": "PostToolUse",
        "sessionId": "ag-loop-1",
        "cwd": str(repo_dir),
        "workspacePaths": [str(repo_dir)],
        "toolCall": {"name": "write_file", "args": {"Path": str(py_file)}},
    }
    assert hh.handle(post, runner=_bad_ruff_runner, env=env) == {}

    # 2. 第 1 次 Stop：應該攔截一次（decision == "continue"）
    stop_payload = {
        "hookEventName": "Stop",
        "sessionId": "ag-loop-1",
        "cwd": str(repo_dir),
        "workspacePaths": [str(repo_dir)],
    }
    r1 = hh.handle(stop_payload, runner=_bad_ruff_runner, env=env)
    assert isinstance(r1, dict) and r1.get("decision") == "continue" and "F401" in r1.get("reason", "")

    # 3. 第 2 次 Stop（不帶 continuationActive，重現 Antigravity ACP 實機行為）：必須放行，不能無限迴圈
    r2 = hh.handle(stop_payload, runner=_bad_ruff_runner, env=env)
    assert r2 == {}, f"第 2 次 Antigravity Stop 仍阻斷造成無限迴圈：{r2}"

    # 4. 即使第 1 次被擋後中間又有 edit_file 嘗試修補但仍殘留 ruff 錯，下一次 Stop（無 continuationActive）仍必放行
    post2 = {
        "hookEventName": "PostToolUse",
        "sessionId": "ag-loop-2",
        "cwd": str(repo_dir),
        "workspacePaths": [str(repo_dir)],
        "toolCall": {"name": "write_file", "args": {"Path": str(py_file)}},
    }
    stop2 = {
        "hookEventName": "Stop",
        "sessionId": "ag-loop-2",
        "cwd": str(repo_dir),
        "workspacePaths": [str(repo_dir)],
    }
    assert hh.handle(post2, runner=_bad_ruff_runner, env=env) == {}
    first_block = hh.handle(stop2, runner=_bad_ruff_runner, env=env)
    assert first_block and first_block.get("decision") == "continue"
    # 被擋回後嘗試 edit_file 修檔，仍失敗再觸發 Stop
    edit_retry = {
        "hookEventName": "PostToolUse",
        "sessionId": "ag-loop-2",
        "cwd": str(repo_dir),
        "workspacePaths": [str(repo_dir)],
        "toolCall": {"name": "edit_file", "args": {"Path": str(py_file)}},
    }
    assert hh.handle(edit_retry, runner=_bad_ruff_runner, env=env) == {}
    second_stop = hh.handle(stop2, runner=_bad_ruff_runner, env=env)
    assert second_stop == {}, f"編輯重試後第 2 次 Stop 仍阻斷造成無限迴圈：{second_stop}"


def test_p0_8_ignores_oneoff_scripts_outside_repo_and_scratch(tmp_path: Path):
    """真機重現：在 Antigravity brain/scratch、.t3/scratch 或 repo 外部建立臨時 .py，Stop 不得對其強制跑 ruff。"""
    state_dir = tmp_path / "state"
    repo_dir = tmp_path / "my_repo"
    repo_dir.mkdir(parents=True)

    brain_scratch = tmp_path / "home" / ".t3" / "userdata" / "providers" / "antigravity" / "hash1" / "antigravity-acp" / "brain" / "conv-1" / "scratch"
    t3_scratch = tmp_path / "home" / ".t3" / "scratch"
    outside_dir = tmp_path / "outside_oneoff"
    for d in (brain_scratch, t3_scratch, outside_dir):
        d.mkdir(parents=True)

    f_brain = brain_scratch / "audit_tmp.py"
    f_t3 = t3_scratch / "helper.py"
    f_out = outside_dir / "oneoff.py"
    for f in (f_brain, f_t3, f_out):
        f.write_text("import os\nimport sys\n", encoding="utf-8")

    env = {"OMNIKIT_STATE_DIR": str(state_dir), "OMNIKIT_TRIPWIRE_LOG": "0"}
    ruff_called: list[str] = []

    def tracking_bad_ruff(cmd: list[str]) -> tuple[int, str]:
        ruff_called.append(cmd[-1])
        return 1, f"{cmd[-1]}:1:8: F401 `os` imported but unused\n"

    # Antigravity 在 cwd=repo_dir 下寫入三個 repo 外一次性腳本
    for f in (f_brain, f_t3, f_out):
        hh.handle(
            {
                "hookEventName": "PreToolUse",
                "sessionId": "ag-out-1",
                "cwd": str(repo_dir),
                "workspacePaths": [str(repo_dir)],
                "toolCall": {"name": "write_file", "args": {"Path": str(f)}},
            },
            runner=tracking_bad_ruff,
            env=env,
        )
        hh.handle(
            {
                "hookEventName": "PostToolUse",
                "sessionId": "ag-out-1",
                "cwd": str(repo_dir),
                "workspacePaths": [str(repo_dir)],
                "toolCall": {"name": "write_file", "args": {"Path": str(f)}},
            },
            runner=tracking_bad_ruff,
            env=env,
        )

    stop_res = hh.handle(
        {
            "hookEventName": "Stop",
            "sessionId": "ag-out-1",
            "cwd": str(repo_dir),
            "workspacePaths": [str(repo_dir)],
        },
        runner=tracking_bad_ruff,
        env=env,
    )
    assert stop_res == {}, f"repo 外一次性腳本竟遭 Stop 攔截：{stop_res}"
    assert ruff_called == [], f"不應對 repo 外一次性腳本呼叫 ruff：{ruff_called}"

    # Claude Code 同理：cwd=repo_dir 寫 repo 外部 .py 不應在 PostToolUse 或 Stop 擋下
    c_post = hh.handle(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "cl-out-1",
            "cwd": str(repo_dir),
            "tool_name": "Write",
            "tool_input": {"file_path": str(f_out)},
        },
        runner=tracking_bad_ruff,
        env=env,
    )
    assert c_post is None
    c_stop = hh.handle(
        {"hook_event_name": "Stop", "session_id": "cl-out-1", "cwd": str(repo_dir)},
        runner=tracking_bad_ruff,
        env=env,
    )
    assert c_stop is None
    assert ruff_called == []

    # 即使 cwd 本身就是 brain/scratch，scratch 草稿區仍不應強制跑 ruff
    hh.handle(
        {
            "hookEventName": "PostToolUse",
            "sessionId": "ag-scratch-cwd",
            "cwd": str(brain_scratch),
            "workspacePaths": [str(brain_scratch)],
            "toolCall": {"name": "write_file", "args": {"Path": str(f_brain)}},
        },
        runner=tracking_bad_ruff,
        env=env,
    )
    assert (
        hh.handle(
            {
                "hookEventName": "Stop",
                "sessionId": "ag-scratch-cwd",
                "cwd": str(brain_scratch),
                "workspacePaths": [str(brain_scratch)],
            },
            runner=tracking_bad_ruff,
            env=env,
        )
        == {}
    )

    # 對照組：寫入 repo 內的真實程式碼檔案仍必須正常攔截
    in_repo = repo_dir / "real_mod.py"
    in_repo.write_text("import os\n", encoding="utf-8")
    hh.handle(
        {
            "hookEventName": "PostToolUse",
            "sessionId": "ag-in-1",
            "cwd": str(repo_dir),
            "workspacePaths": [str(repo_dir)],
            "toolCall": {"name": "write_file", "args": {"Path": str(in_repo)}},
        },
        runner=tracking_bad_ruff,
        env=env,
    )
    in_stop = hh.handle(
        {
            "hookEventName": "Stop",
            "sessionId": "ag-in-1",
            "cwd": str(repo_dir),
            "workspacePaths": [str(repo_dir)],
        },
        runner=tracking_bad_ruff,
        env=env,
    )
    assert isinstance(in_stop, dict) and in_stop.get("decision") == "continue"


# ---------------------------------------------------------------------------
# P0-3: dispatch.py + accounts.py — T3 全停用 Claude 不得派給幽靈 native
# ---------------------------------------------------------------------------


def _sample_multi_vendor_mine() -> dict:
    return {
        "visibility": "visible",
        "thinking_preference": "max_available",
        "instances": {
            "claudeAgent": {
                "driver": "claudeAgent",
                "classes": ["claude-opus", "claude-sonnet"],
                "owner": "self",
                "tos_ack": "2026-12-01",
            },
            "claudeAgent_2": {
                "driver": "claudeAgent",
                "classes": ["claude-opus", "claude-sonnet"],
                "owner": "self",
                "tos_ack": "2026-12-01",
            },
            "ag_main": {
                "driver": "antigravity",
                "classes": ["gemini-carbon", "gemini-pro", "gemini-fast"],
                "owner": "self",
                "tos_ack": "2026-12-01",
            },
            "codex_main": {
                "driver": "codex",
                "classes": ["codex-sol", "codex-astra"],
                "owner": "self",
                "tos_ack": "2026-12-01",
            },
        },
    }


def test_p0_3_all_claude_disabled_in_t3_never_routes_ghost_native(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """真機重現：T3 將所有 Claude 實例設為 enabled=False 時，brief 不得再輸出幽靈 native，改派健康跨家實例。"""
    fake_home = tmp_path / "home"
    t3_dir = fake_home / ".t3" / "userdata"
    t3_dir.mkdir(parents=True)
    state_dir = fake_home / ".omnikit"
    (state_dir / "dispatch").mkdir(parents=True)

    t3_settings = {
        "providerInstances": {
            "claudeAgent": {"driver": "claudeAgent", "enabled": False, "displayName": "Claude Primary"},
            "claudeAgent_2": {"driver": "claudeAgent", "enabled": False, "displayName": "Claude Alt"},
            "ag_main": {"driver": "antigravity", "enabled": True, "displayName": "AG Main"},
            "codex_main": {"driver": "codex", "enabled": True, "displayName": "Codex Main"},
        }
    }
    (t3_dir / "settings.json").write_text(json.dumps(t3_settings), encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("T3CODE_HOME", str(fake_home / ".t3"))
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(homes, "HOME", fake_home)
    monkeypatch.setattr(profiles, "STATE", state_dir)

    pol = dispatch.policy(ROOT / "data")
    mine = _sample_multi_vendor_mine()
    live = dispatch.live_view(pol, mine, ROOT / "data", state_dir, agent="claude")

    # 1. verify（作者 gemini-pro）：不可派給 native 或停用的 claudeAgent*，應自動改派健康跨家 codex-sol (codex_main)
    b_ver = dispatch.brief_pick(
        pol, mine, live["table"], live["burn"], "verify", author_class="gemini-pro",
        manual=live.get("manual"), data=ROOT / "data", state=state_dir,
    )
    assert b_ver["primary"] is not None
    assert b_ver["primary"]["instance"] not in ("native", "claudeAgent", "claudeAgent_2")
    assert b_ver["primary"]["class"] == "codex-sol"
    assert b_ver["primary"]["instance"] == "codex_main"
    assert b_ver["review"] is not None
    assert b_ver["review"].get("instance") not in ("native", "claudeAgent", "claudeAgent_2")
    assert b_ver["review"].get("class") == "codex-sol"
    assert b_ver["review"].get("instance") == "codex_main"

    # 2. architecture 與 hard-bug：不可派給 native 或停用的 Claude，應改派 codex-astra (codex_main)
    for task_name in ("architecture", "hard-bug"):
        b_t = dispatch.brief_pick(
            pol, mine, live["table"], live["burn"], task_name,
            manual=live.get("manual"), data=ROOT / "data", state=state_dir,
        )
        assert b_t["primary"] is not None
        assert b_t["primary"]["instance"] not in ("native", "claudeAgent", "claudeAgent_2")
        assert b_t["primary"]["class"] == "codex-astra"
        assert b_t["primary"]["instance"] == "codex_main"

    # 3. major-change：主路由 ag_main (gemini-carbon)，備援必須是健康跨家 codex_main，絕不是停用的 claude/native
    b_maj = dispatch.brief_pick(
        pol, mine, live["table"], live["burn"], "major-change",
        manual=live.get("manual"), data=ROOT / "data", state=state_dir,
    )
    assert b_maj["primary"]["instance"] == "ag_main"
    assert b_maj["backup"] is not None
    assert b_maj["backup"]["instance"] not in ("native", "claudeAgent", "claudeAgent_2")
    assert b_maj["backup"]["instance"] == "codex_main"

    # 4. 檢查 brief_text 輸出絕不建議派給 native、claudeAgent 或 claudeAgent_2
    txt_ver = dispatch.brief_text({**b_ver, "profile": "example", "work_id": "p0-3"})
    assert "實例 native" not in txt_ver
    assert "claudeAgent" not in txt_ver


def test_p0_3_primary_claude_disabled_routes_to_enabled_secondary_not_native(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """T3 只停用預設 claudeAgent、但 claudeAgent_2 仍啟用時，必須派給 claudeAgent_2，不可派給已停用的 claudeAgent 或幽靈 native。"""
    fake_home = tmp_path / "home"
    t3_dir = fake_home / ".t3" / "userdata"
    t3_dir.mkdir(parents=True)
    claude_alt_dir = fake_home / ".claude-2"
    claude_alt_dir.mkdir(parents=True)
    state_dir = fake_home / ".omnikit"
    (state_dir / "dispatch").mkdir(parents=True)

    t3_settings = {
        "providerInstances": {
            "claudeAgent": {"driver": "claudeAgent", "enabled": False, "displayName": "Claude Primary"},
            "claudeAgent_2": {
                "driver": "claudeAgent",
                "enabled": True,
                "displayName": "Claude Alt",
                "config": {"homePath": str(claude_alt_dir)},
            },
            "ag_main": {"driver": "antigravity", "enabled": True, "displayName": "AG Main"},
        }
    }
    (t3_dir / "settings.json").write_text(json.dumps(t3_settings), encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("T3CODE_HOME", str(fake_home / ".t3"))
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(homes, "HOME", fake_home)
    monkeypatch.setattr(profiles, "STATE", state_dir)

    pol = dispatch.policy(ROOT / "data")
    mine = _sample_multi_vendor_mine()
    live = dispatch.live_view(pol, mine, ROOT / "data", state_dir, agent="claude")
    b_ver = dispatch.brief_pick(
        pol, mine, live["table"], live["burn"], "verify", author_class="gemini-pro",
        manual=live.get("manual"), data=ROOT / "data", state=state_dir,
    )
    assert b_ver["primary"]["instance"] == "claudeAgent_2"
    assert "native" not in b_ver["primary"]["instances"]
    assert "claudeAgent" not in b_ver["primary"]["instances"]


def test_p0_3_single_account_without_t3_keeps_native_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """公開工具包單帳號純終端機使用者（沒有 T3 settings.json）：native 子代理必須照常運作。"""
    fake_home = tmp_path / "home"
    state_dir = fake_home / ".omnikit"
    (state_dir / "dispatch").mkdir(parents=True)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("T3CODE_HOME", str(fake_home / ".t3"))
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(homes, "HOME", fake_home)
    monkeypatch.setattr(profiles, "STATE", state_dir)

    pol = dispatch.policy(ROOT / "data")
    live = dispatch.live_view(pol, None, ROOT / "data", state_dir, agent="claude")
    b = dispatch.brief_pick(pol, None, live["table"], live["burn"], "hard-bug", data=ROOT / "data", state=state_dir)
    assert b["primary"] is not None
    assert b["primary"]["class"] == "claude-opus"
    assert b["primary"]["instance"] == "native"


# ---------------------------------------------------------------------------
# P0-7: doctor.py — 消滅三處假綠燈（Codex config.toml、Gemini skills/MCP、T3 modelSelection）
# ---------------------------------------------------------------------------


def test_p0_7_mem_health_reads_real_codex_config_toml(tmp_path: Path):
    """真機重現：~/.codex/config.toml 缺記憶相關 hook 或 hooks=false 時，doctor 絕不可報『三家 Hook 接線 OK』。"""
    home = tmp_path / "home"
    state = tmp_path / "state"
    codex_dir = home / ".codex"
    claude_dir = home / ".claude"
    gem_dir = home / ".gemini"
    for d in (codex_dir, claude_dir, gem_dir / "config" / "plugins" / "omnikit", state):
        d.mkdir(parents=True, exist_ok=True)

    # 先讓 Antigravity 有 mem_hook.py，但 Codex config.toml 是空的（沒掛任何 hook）
    (gem_dir / "config" / "plugins" / "omnikit" / "hooks.json").write_text(
        json.dumps({"omnikit-mem": {"SessionStart": [{"command": "python mem_hook.py"}], "Stop": [{"command": "python mem_hook.py"}]}}),
        encoding="utf-8",
    )
    (codex_dir / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")

    env = sync.Env(home=home, repo=ROOT, state=state, environ={})
    rows_empty = doctor.check_mem_health(env, ["codex"], [], [codex_dir])
    wire_empty = next(r for r in rows_empty if r["item"] == "三家 Hook 接線")
    assert wire_empty["status"] != doctor.OK, f"Codex config.toml 完全沒掛 hook 竟報 OK：{wire_empty}"

    # 情境 B：config.toml 有寫 t3_watch.py 與 session_nudge.py，但 [features] hooks = false
    (codex_dir / "config.toml").write_text(
        '[features]\nhooks = false\n\n[[hooks.SessionStart]]\n[[hooks.SessionStart.hooks]]\ntype = "command"\n'
        'command = "python t3_watch.py"\n\n[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\n'
        'command = "python session_nudge.py"\n',
        encoding="utf-8",
    )
    rows_disabled = doctor.check_mem_health(env, ["codex"], [], [codex_dir])
    wire_disabled = next(r for r in rows_disabled if r["item"] == "三家 Hook 接線")
    assert wire_disabled["status"] != doctor.OK, f"Codex [features] hooks=false 竟報 OK：{wire_disabled}"

    # 情境 C：config.toml 啟用 hooks=true、登記 t3_watch.py 與 session_nudge.py，且兩個 handler 皆具精確 trusted_hash
    h_ss = doctor._codex_hook_hash("session_start", {}, {"type": "command", "command": "python t3_watch.py"})
    h_st = doctor._codex_hook_hash("stop", {}, {"type": "command", "command": "python session_nudge.py"})
    (codex_dir / "config.toml").write_text(
        '[features]\nhooks = true\n\n[[hooks.SessionStart]]\n[[hooks.SessionStart.hooks]]\ntype = "command"\n'
        'command = "python t3_watch.py"\n\n[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\n'
        'command = "python session_nudge.py"\n\n'
        f'[hooks.state."config.toml:session_start:0:0"]\ntrusted_hash = "{h_ss}"\n\n'
        f'[hooks.state."config.toml:stop:0:0"]\ntrusted_hash = "{h_st}"\n',
        encoding="utf-8",
    )
    rows_ok = doctor.check_mem_health(env, ["codex"], [], [codex_dir])
    wire_ok = next(r for r in rows_ok if r["item"] == "三家 Hook 接線")
    assert wire_ok["status"] == doctor.OK, f"Codex config.toml 已正確掛載並信任卻未報 OK：{wire_ok}"


def test_p0_7_antigravity_audit_reads_gemini_skills_json_and_mcp_configs(tmp_path: Path):
    """真機重現：Antigravity 開局審計必須讀 ~/.gemini/config/skills.json 與 Gemini MCP 設定，不可假報『內建 0、MCP 0』。"""
    home = tmp_path / "home"
    state = tmp_path / "state"
    (home / ".gemini" / "config" / "skills").mkdir(parents=True)
    (home / ".gemini" / "config" / "plugins" / "omnikit").mkdir(parents=True)
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".t3" / "userdata").mkdir(parents=True)
    state.mkdir(parents=True)

    # 寫出與真機相同的 skills.json 格式（Windows 風格開頭斜線 /C:/... 或 POSIX 路徑）
    skills_path = (ROOT / "engine" / "skills").resolve()
    json_path = "/" + skills_path.as_posix() if sys.platform == "win32" else skills_path.as_posix()
    (home / ".gemini" / "config" / "skills.json").write_text(
        json.dumps({"entries": [{"path": json_path}]}),
        encoding="utf-8",
    )
    # Gemini antigravity mcp_config.json：1 個啟用 (omnikeep)、1 個停用 (playwright)
    (home / ".gemini" / "antigravity" / "mcp_config.json").write_text(
        json.dumps({
            "mcpServers": {
                "omnikeep": {"command": "python", "disabled": False},
                "playwright": {"command": "npx", "disabled": True},
            }
        }),
        encoding="utf-8",
    )
    # Gemini plugin mcp_config.json：1 個啟用 (chrome_devtools)
    (home / ".gemini" / "config" / "plugins" / "omnikit" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"chrome_devtools": {"command": "npx"}}}),
        encoding="utf-8",
    )
    (home / ".t3" / "userdata" / "settings.json").write_text(
        json.dumps({"providerInstances": {"ag_main": {"driver": "antigravity", "enabled": True}}, "mcpServers": {}}),
        encoding="utf-8",
    )

    env = sync.Env(home=home, repo=ROOT, state=state, environ={})
    audit_rows = doctor.check_startup_token_audit(env, ["antigravity"], [], [], {})
    ag_row = next(r for r in audit_rows if r["agent"] == "Antigravity" and r["item"] == "真實開局常駐總量")
    assert "內建 6" in ag_row["detail"], f"未從 ~/.gemini/config/skills.json 讀出 6 個內建自動 Skill：{ag_row['detail']}"
    assert "內建 0" not in ag_row["detail"]
    # 啟用 MCP 應為 2（omnikeep + chrome_devtools，不含 disabled 的 playwright）
    assert "MCP 2 個" in ag_row["detail"], f"未真實讀取 ~/.gemini MCP 設定（應為 2 個）：{ag_row['detail']}"


def test_p0_7_t3_model_selection_health_fails_on_disabled_or_missing_thinking(tmp_path: Path):
    """真機重現：T3 settings.json 預設／備援／專案覆寫指向停用實例或漏思考程度時，doctor 必須報 FAIL。"""
    home = tmp_path / "home"
    state = tmp_path / "state"
    t3_dir = home / ".t3" / "userdata"
    t3_dir.mkdir(parents=True)
    state.mkdir(parents=True)
    settings_path = t3_dir / "settings.json"
    env = sync.Env(home=home, repo=ROOT, state=state, environ={})

    # 1. 同時存在：fallback 漏思考程度 + projectSettingsOverrides 指向停用實例（完全重現本機實況）
    settings_path.write_text(
        json.dumps({
            "providerInstances": {
                "ag_main": {"driver": "antigravity", "enabled": True},
                "ag_disabled": {"driver": "antigravity", "enabled": False},
            },
            "defaultModelSelection": {
                "instanceId": "ag_main",
                "model": "gemini-4-neon",
                "options": [{"id": "thought_level", "value": "xhigh"}],
            },
            "fallbackModelSelection": {
                "instanceId": "ag_main",
                "model": "gemini-4-neon",
            },
            "projectSettingsOverrides": {
                "proj-demo": {
                    "textGenerationModelSelection": {
                        "instanceId": "ag_disabled",
                        "model": "gemini-4-neon",
                        "options": [{"id": "thought_level", "value": "high"}],
                    }
                }
            },
        }),
        encoding="utf-8",
    )
    rows_bad = doctor.check_startup_token_audit(env, ["antigravity"], [], [], {})
    fails = [r for r in rows_bad if r["status"] == doctor.FAIL]
    assert fails, f"fallback 漏思考程度且專案覆寫指向停用實例竟未報 FAIL：{rows_bad}"
    joined = "\n".join(r["detail"] for r in fails)
    assert "fallbackModelSelection" in joined, f"未點名 fallbackModelSelection 漏思考程度：{joined}"
    assert "ag_disabled" in joined, f"未點名已停用實例 ag_disabled：{joined}"

    # 2. defaultModelSelection 指向已停用實例 -> FAIL
    settings_path.write_text(
        json.dumps({
            "providerInstances": {
                "ag_main": {"driver": "antigravity", "enabled": True},
                "ag_disabled": {"driver": "antigravity", "enabled": False},
            },
            "defaultModelSelection": {
                "instanceId": "ag_disabled",
                "model": "gemini-4-neon",
                "options": [{"id": "thought_level", "value": "xhigh"}],
            },
            "fallbackModelSelection": {
                "instanceId": "ag_main",
                "model": "gemini-4-neon",
                "options": [{"id": "thought_level", "value": "xhigh"}],
            },
        }),
        encoding="utf-8",
    )
    rows_def_bad = doctor.check_startup_token_audit(env, ["antigravity"], [], [], {})
    fails_def = [r for r in rows_def_bad if r["status"] == doctor.FAIL]
    assert fails_def and any("defaultModelSelection" in r["detail"] and "ag_disabled" in r["detail"] for r in fails_def)

    # 3. 全部指向啟用實例且明確設定思考程度 -> 不報 FAIL，且應有明確 OK 檢核項
    settings_path.write_text(
        json.dumps({
            "providerInstances": {
                "ag_main": {"driver": "antigravity", "enabled": True},
                "codex_main": {"driver": "codex", "enabled": True},
            },
            "defaultModelSelection": {
                "instanceId": "ag_main",
                "model": "gemini-4-neon",
                "options": [{"id": "thought_level", "value": "xhigh"}],
            },
            "fallbackModelSelection": {
                "instanceId": "codex_main",
                "model": "gpt-6.2-sol",
                "options": [{"id": "reasoningEffort", "value": "high"}],
            },
        }),
        encoding="utf-8",
    )
    rows_ok = doctor.check_startup_token_audit(env, ["antigravity"], [], [], {})
    assert not [r for r in rows_ok if r["status"] == doctor.FAIL], f"健康設定不該報 FAIL：{rows_ok}"
    assert any(r["status"] == doctor.OK and "預設" in r["item"] for r in rows_ok), f"缺少 T3 模型預設檢查 OK 項目：{rows_ok}"


def test_p0_8_and_p0_3_cli_subprocess_end_to_end(tmp_path: Path):
    """無 mock 真子進程端到端驗證：直接執行 harness_hooks.py 與 dispatch.py brief 子進程。"""
    # 1. harness_hooks.py 子進程：repo 外 scratch 腳本 Stop 回 {}，repo 內壞檔第 1 次擋、第 2 次無 continuationActive 放行
    state_dir = tmp_path / "st_hh"
    repo_dir = tmp_path / "repo_hh"
    repo_dir.mkdir(parents=True)
    scratch_dir = tmp_path / "u" / ".t3" / "scratch"
    scratch_dir.mkdir(parents=True)
    scratch_py = scratch_dir / "tmp_audit.py"
    scratch_py.write_text("import os\n", encoding="utf-8")

    hh_env = {k: v for k, v in os.environ.items() if k != "OMNIKIT_STATE"}
    hh_env["OMNIKIT_STATE_DIR"] = str(state_dir)
    hh_env["OMNIKIT_TRIPWIRE_LOG"] = "0"
    hh_script = str(SCRIPTS / "harness_hooks.py")

    def _run_hh(payload: dict) -> dict:
        r = subprocess.run(
            [sys.executable, "-S", "-P", hh_script],
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=hh_env,
            check=False,
        )
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout) if r.stdout.strip() else {}

    assert _run_hh({
        "hookEventName": "PostToolUse",
        "sessionId": "cli-s1",
        "cwd": str(repo_dir),
        "workspacePaths": [str(repo_dir)],
        "toolCall": {"name": "write_file", "args": {"Path": str(scratch_py)}},
    }) == {}
    assert _run_hh({
        "hookEventName": "Stop",
        "sessionId": "cli-s1",
        "cwd": str(repo_dir),
        "workspacePaths": [str(repo_dir)],
    }) == {}

    # 2. dispatch.py brief 子進程（隔離 HOME，所有 Claude 實例停用）：輸出絕不含 native／claudeAgent
    iso_home = tmp_path / "iso_home"
    t3_dir = iso_home / ".t3" / "userdata"
    t3_dir.mkdir(parents=True)
    (t3_dir / "settings.json").write_text(
        json.dumps({
            "providerInstances": {
                "claudeAgent": {"driver": "claudeAgent", "enabled": False},
                "claudeAgent_2": {"driver": "claudeAgent", "enabled": False},
                "ag_main": {"driver": "antigravity", "enabled": True},
                "codex_main": {"driver": "codex", "enabled": True},
            }
        }),
        encoding="utf-8",
    )
    iso_state = iso_home / ".omnikit"
    (iso_state / "dispatch").mkdir(parents=True)
    # 使用合法連字號名稱建立隔離 profile（遵循 profiles.NAME 規則）
    prof_dir = iso_state / "profiles" / "ci-p0-test"
    prof_dir.mkdir(parents=True)
    (prof_dir / "AGENTS.md").write_text("# test profile\n", encoding="utf-8")
    (prof_dir / "dispatch.md").write_text(
        "```yaml\n"
        "visibility: visible\n"
        "instances:\n"
        "  claudeAgent: {driver: claudeAgent, classes: [claude-opus, claude-sonnet], owner: self, tos_ack: '2026-12-01'}\n"
        "  claudeAgent_2: {driver: claudeAgent, classes: [claude-opus, claude-sonnet], owner: self, tos_ack: '2026-12-01'}\n"
        "  ag_main: {driver: antigravity, classes: [gemini-carbon, gemini-pro, gemini-fast], owner: self, tos_ack: '2026-12-01'}\n"
        "  codex_main: {driver: codex, classes: [codex-sol, codex-astra], owner: self, tos_ack: '2026-12-01'}\n"
        "```\n",
        encoding="utf-8",
    )
    (iso_state / "profile.json").write_text(json.dumps({"profile": "ci-p0-test"}), encoding="utf-8")

    disp_env = {**os.environ, "HOME": str(iso_home), "USERPROFILE": str(iso_home),
                "T3CODE_HOME": str(iso_home / ".t3"), "OMNIKIT_STATE_DIR": str(iso_state), "PYTHONUTF8": "1"}
    r_disp = subprocess.run(
        [sys.executable, str(SCRIPTS / "dispatch.py"), "brief", "--task", "verify",
         "--author-class", "gemini-pro", "--work", "cli-p0-3", "--json"],
        capture_output=True, text=True, encoding="utf-8", env=disp_env, cwd=str(ROOT), check=False,
    )
    assert r_disp.returncode == 0, r_disp.stderr or r_disp.stdout
    b_json = json.loads(r_disp.stdout)
    assert b_json["primary"]["instance"] == "codex_main"
    assert b_json["review"]["instance"] == "codex_main"
    assert b_json["primary"]["instance"] not in ("native", "claudeAgent", "claudeAgent_2")


# ---------------------------------------------------------------------------
# R1 審查 7 項阻擋缺陷專屬回歸測試（Sol high 審查報告 2026-12-08）
# ---------------------------------------------------------------------------


def test_r1_1_stop_once_guard_never_skips_other_gates_and_is_atomic(tmp_path: Path):
    """R1 #1：Stop 一次性標記按護欄獨立（不跳過輸出掃描與 anti-rot），stop_hook_active=False 必全查，並發 Stop 僅擋一次。"""
    project = tmp_path / "project"
    project.mkdir()
    sample = project / "unused.py"
    sample.write_text("import os\n", encoding="utf-8")
    env = {"OMNIKIT_STATE_DIR": str(tmp_path / "state"), "OMNIKIT_TRIPWIRE_LOG": "0"}

    # A. Claude 明確傳 stop_hook_active=False：上輪 ruff 擋後修好，本輪仍必呼叫 detect_secret_in_output
    hh.remember_edit("repeat", str(sample), env)
    stop = {
        "hook_event_name": "Stop",
        "session_id": "repeat",
        "cwd": str(project),
        "stop_hook_active": False,
        "last_assistant_message": "review note",
    }
    first = hh.handle(stop, runner=_bad_ruff_runner, env=env)
    assert first and first.get("decision") == "block" and "F401" in first.get("reason", "")
    sample.write_text("print(1)\n", encoding="utf-8")
    calls: list[int] = []

    def _prof(frame, event, _arg):
        if event == "call" and frame.f_code is hh.detect_secret_in_output.__code__:
            calls.append(1)

    sys.setprofile(_prof)
    try:
        second = hh.handle(stop, runner=lambda _c: (0, ""), env=env)
        second_calls = len(calls)
        baseline = hh.handle({**stop, "session_id": "clean"}, runner=lambda _c: (0, ""), env=env)
    finally:
        sys.setprofile(None)
    assert second is None and second_calls == 1
    assert baseline is None and len(calls) == 2

    # B. Antigravity 未帶 continuationActive：上輪被 ruff 擋後，本輪跳過 ruff 仍必須跑輸出金鑰檢查
    sample.write_text("import os\n", encoding="utf-8")
    hh.remember_edit("ag-cross", str(sample), env)
    ag1 = hh.handle({"hookEventName": "Stop", "sessionId": "ag-cross", "cwd": str(project)}, runner=_bad_ruff_runner, env=env)
    assert ag1 and ag1.get("decision") == "continue" and "F401" in ag1.get("reason", "")
    ag_calls: list[int] = []

    def _prof_ag(frame, event, _arg):
        if event == "call" and frame.f_code is hh.detect_secret_in_output.__code__:
            ag_calls.append(1)

    sys.setprofile(_prof_ag)
    try:
        ag2 = hh.handle(
            {"hookEventName": "Stop", "sessionId": "ag-cross", "cwd": str(project), "last_assistant_message": "clean reply"},
            runner=_bad_ruff_runner,
            env=env,
        )
    finally:
        sys.setprofile(None)
    assert ag2 == {} and len(ag_calls) == 1

    # C. 兩條並發 Stop 同時通過 barrier 進入 ruff：原子仲裁只允許恰好 1 條回 continue
    race_py = project / "race.py"
    race_py.write_text("import os\n", encoding="utf-8")
    hh.remember_edit("concurrent", str(race_py), env)
    payload_c = {"hookEventName": "Stop", "sessionId": "concurrent", "cwd": str(project)}
    barrier = threading.Barrier(2)

    def _sync_bad_ruff(cmd: list[str]) -> tuple[int, str]:
        barrier.wait(timeout=5)
        return _bad_ruff_runner(cmd)

    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(lambda _: hh.handle(payload_c, runner=_sync_bad_ruff, env=env), range(2)))
    decisions = [o.get("decision") if isinstance(o, dict) else o for o in outcomes]
    assert decisions.count("continue") == 1 and decisions.count(None) == 1, f"並發 Stop 應僅擋 1 次：{decisions}"


def test_r1_2_no_roots_skips_external_real_ruff_and_tracks_relative_path(tmp_path: Path):
    """R1 #2：缺工作區欄位時不對 repo 外檔案執行真實 ruff；有 cwd 時正確解析並追蹤相對路徑。"""
    env = {"OMNIKIT_STATE_DIR": str(tmp_path / "state"), "OMNIKIT_TRIPWIRE_LOG": "0"}
    external = tmp_path / "outside.py"
    external.write_text("import os\n", encoding="utf-8")
    post_ext = {
        "hookEventName": "PostToolUse",
        "sessionId": "external-no-roots",
        "toolCall": {"name": "write_file", "args": {"Path": str(external)}},
    }
    hh.handle(post_ext, env=env)
    outside = hh.handle({"hookEventName": "Stop", "sessionId": "external-no-roots"}, env=env)
    assert outside == {}, f"缺工作區欄位卻對 repo 外檔案跑真實 ruff：{outside}"

    project = tmp_path / "project"
    project.mkdir()
    rel_py = project / "unused.py"
    rel_py.write_text("import os\n", encoding="utf-8")
    post_rel = {
        "hookEventName": "PostToolUse",
        "sessionId": "relative-track",
        "cwd": str(project),
        "toolCall": {"name": "write_file", "args": {"Path": "unused.py"}},
    }
    hh.handle(post_rel, env=env)
    tracked = hh.edited_files("relative-track", env)
    assert tracked, "payload cwd 下的合法相對路徑竟漏管未被記錄"
    assert any(Path(p).resolve() == rel_py.resolve() for p in tracked)


def test_r1_3_custom_default_claude_disabled_never_routes_ghost_native(tmp_path: Path):
    """R1 #3：T3 以非慣用 ID（cl_primary）作為預設 Claude 並停用時，dispatch brief 絕不回幽靈 native。"""
    home = tmp_path / "home"
    t3 = home / ".t3" / "userdata"
    t3.mkdir(parents=True)
    state = home / ".omnikit"
    (state / "dispatch").mkdir(parents=True)
    profile = state / "profiles" / "test-r1-3"
    profile.mkdir(parents=True)
    (profile / "AGENTS.md").write_text("# Test profile\n", encoding="utf-8")
    (profile / "dispatch.md").write_text(
        "```yaml\n"
        "visibility: visible\n"
        "instances:\n"
        "  cl_primary: {driver: claudeAgent, classes: [claude-opus, claude-sonnet], owner: self, tos_ack: '2026-12-01'}\n"
        "  codex_main: {driver: codex, classes: [codex-sol, codex-astra], owner: self, tos_ack: '2026-12-01'}\n"
        "  cl_secondary: {driver: claudeAgent, classes: [claude-opus, claude-sonnet], owner: self, tos_ack: '2026-12-01'}\n"
        "```\n",
        encoding="utf-8",
    )
    (state / "profile.json").write_text(json.dumps({"profile": "test-r1-3"}), encoding="utf-8")
    tcfg = t3 / "settings.json"
    env_map = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "T3CODE_HOME": str(t3.parent),
        "OMNIKIT_STATE_DIR": str(state),
        "PYTHONUTF8": "1",
    }

    def _run_brief(main_id: str) -> str | None:
        tcfg.write_text(
            json.dumps({
                "providerInstances": {
                    main_id: {"driver": "claudeAgent", "enabled": False},
                    "cl_secondary": {"driver": "claudeAgent", "enabled": True},
                    "codex_main": {"driver": "codex", "enabled": True},
                },
                "defaultModelSelection": {
                    "provider": main_id,
                    "model": "claude-opus-5-5",
                    "options": {"effort": "high"},
                },
            }),
            encoding="utf-8",
        )
        res = subprocess.run(
            [sys.executable, str(SCRIPTS / "dispatch.py"), "brief", "--task", "verify", "--author-class", "gemini-pro", "--json"],
            capture_output=True, text=True, encoding="utf-8", check=True, env=env_map, cwd=str(ROOT),
        )
        return (json.loads(res.stdout).get("primary") or {}).get("instance")

    assert _run_brief("cl_primary") == "codex_main"
    assert _run_brief("claudeAgent") == "codex_main"


def test_r1_4_codex_trust_requires_exact_handler_id_enabled_and_hash(tmp_path: Path):
    """R1 #4：Codex 健檢不可被無關事件、空 .hook-trust 檔、缺 Stop、已停用或過期雜湊騙過。"""
    xdir = tmp_path / ".codex"
    xdir.mkdir()
    cfg = xdir / "config.toml"
    source = (
        '[features]\nhooks = true\n\n'
        '[[hooks.SessionStart]]\n[[hooks.SessionStart.hooks]]\ntype = "command"\ncommand = "python t3_watch.py"\n\n'
        '[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = "python session_nudge.py"\n'
    )
    cfg.write_text(source, encoding="utf-8-sig")
    assert doctor._codex_toml_hooks_wired(xdir)[0] is False

    # 無關 pre_tool_use state
    cfg.write_text(source + '\n[hooks.state."config.toml:pre_tool_use:0:0"]\ntrusted_hash = "example"\n', encoding="utf-8-sig")
    assert doctor._codex_toml_hooks_wired(xdir)[0] is False

    # 空的無關 .hook-trust 檔案
    trust = xdir / ".hook-trust"
    trust.mkdir()
    (trust / "unrelated").touch()
    cfg.write_text(source, encoding="utf-8-sig")
    assert doctor._codex_toml_hooks_wired(xdir)[0] is False

    # 僅 SessionStart 信任（缺 Stop）
    h_ss = doctor._codex_hook_hash("session_start", {}, {"type": "command", "command": "python t3_watch.py"})
    h_st = doctor._codex_hook_hash("stop", {}, {"type": "command", "command": "python session_nudge.py"})
    cfg.write_text(
        source + f'\n[hooks.state."config.toml:session_start:0:0"]\ntrusted_hash = "{h_ss}"\n',
        encoding="utf-8-sig",
    )
    assert doctor._codex_toml_hooks_wired(xdir)[0] is False

    # 雙事件存在但其中一條 enabled = false
    cfg.write_text(
        source
        + f'\n[hooks.state."config.toml:session_start:0:0"]\ntrusted_hash = "{h_ss}"\nenabled = false\n'
        + f'[hooks.state."config.toml:stop:0:0"]\ntrusted_hash = "{h_st}"\n',
        encoding="utf-8-sig",
    )
    assert doctor._codex_toml_hooks_wired(xdir)[0] is False

    # 雙事件皆有但 hash 已漂移（假指紋）
    cfg.write_text(
        source
        + '\n[hooks.state."config.toml:session_start:0:0"]\ntrusted_hash = "sha256:stale"\n'
        + f'[hooks.state."config.toml:stop:0:0"]\ntrusted_hash = "{h_st}"\n',
        encoding="utf-8-sig",
    )
    assert doctor._codex_toml_hooks_wired(xdir)[0] is False

    # 雙事件皆啟用且指紋完全吻合 -> True
    cfg.write_text(
        source
        + f'\n[hooks.state."config.toml:session_start:0:0"]\ntrusted_hash = "{h_ss}"\n'
        + f'[hooks.state."config.toml:stop:0:0"]\ntrusted_hash = "{h_st}"\n',
        encoding="utf-8-sig",
    )
    assert doctor._codex_toml_hooks_wired(xdir)[0] is True


def test_r1_5_claude_mem_health_requires_both_events_and_real_install(tmp_path: Path):
    """R1 #5：Claude 記憶接線檢查於空目錄、僅單事件、僅宣告 plugin 無安裝檔時皆不得報 OK；雙事件完整才報 OK。"""
    home = tmp_path / "home"
    cdir = home / ".claude"
    cdir.mkdir(parents=True)
    doc_env = sync.Env(home=home, repo=ROOT, state=home / "state")

    # 1. 空目錄（缺 settings.json）-> 非 OK
    r_empty = doctor.check_mem_health(doc_env, ["claude-code"], [cdir], [])[0]
    assert r_empty["status"] != doctor.OK

    # 2. 只有 SessionStart、缺 Stop -> 非 OK
    (cdir / "settings.json").write_text(
        json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "python mem_hook.py"}]}]}}),
        encoding="utf-8",
    )
    r_half = doctor.check_mem_health(doc_env, ["claude-code"], [cdir], [])[0]
    assert r_half["status"] != doctor.OK

    # 3. 僅宣告 enabledPlugins 但無實際 plugin hooks.json 安裝檔 -> 非 OK
    (cdir / "settings.json").write_text(json.dumps({"enabledPlugins": {sync.PLUGIN_ID: True}}), encoding="utf-8")
    r_ghost_plug = doctor.check_mem_health(doc_env, ["claude-code"], [cdir], [])[0]
    assert r_ghost_plug["status"] != doctor.OK

    # 4. 實際安裝雙事件 plugin hooks.json -> OK
    install_dir = cdir / "plugins" / "cache" / "omnikit-local" / "omnikit" / "1.0.0"
    (install_dir / "hooks").mkdir(parents=True)
    (install_dir / "hooks" / "hooks.json").write_text(
        json.dumps({
            "hooks": {
                "SessionStart": [{"hooks": [{"type": "command", "command": "python mem_hook.py"}]}],
                "Stop": [{"hooks": [{"type": "command", "command": "python mem_hook.py"}]}],
            }
        }),
        encoding="utf-8",
    )
    r_plug_ok = doctor.check_mem_health(doc_env, ["claude-code"], [cdir], [])[0]
    assert r_plug_ok["status"] == doctor.OK


def test_r1_6_gemini_audit_deduplicates_skill_across_skills_json_and_t3_instance(tmp_path: Path):
    """R1 #6：同一個實體 SKILL.md 同時經 skills.json 與 T3 Antigravity 實例目錄出現時，開局審計只計 1 次。"""
    home = tmp_path / "home"
    t3 = home / ".t3" / "userdata"
    skill = t3 / "providers" / "antigravity" / "ag_a" / "config" / "skills" / "sample-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: sample-skill\ndescription: A sample\n---\n", encoding="utf-8")
    gem = home / ".gemini" / "config"
    gem.mkdir(parents=True)
    (gem / "skills.json").write_text(json.dumps({"entries": [{"path": skill.parent.as_posix()}]}), encoding="utf-8")
    state = home / ".omnikit"
    env_map = {"T3CODE_HOME": str(t3.parent), "OMNIKIT_STATE_DIR": str(state)}
    doc_env = sync.Env(home=home, repo=ROOT, state=state, environ=env_map)

    detail = next(
        r["detail"] for r in doctor.check_startup_token_audit(doc_env, ["antigravity"], [], [], env_map)
        if r["agent"] == "Antigravity" and r["item"] == "真實開局常駐總量"
    )
    assert "開場 Skills 1 個" in detail, f"同一實體 SKILL.md 遭重複計數：{detail}"


def test_r1_7_t3_model_selection_fails_when_provider_instances_empty():
    """R1 #7：providerInstances 為空名冊 {} 時，明確指向不存在實例 ID 的預設／專案選擇仍必須報 FAIL。"""
    sel = {"provider": "cl_missing", "model": "claude-opus-example", "options": {"effort": "high"}}
    doc = {
        "providerInstances": {},
        "defaultModelSelection": sel,
        "projectSettingsOverrides": {"example": {"backupModelSelection": sel}},
    }
    rows = doctor.check_t3_model_selections(doc)
    assert rows and rows[0]["status"] == doctor.FAIL
    assert "cl_missing" in rows[0]["detail"]
