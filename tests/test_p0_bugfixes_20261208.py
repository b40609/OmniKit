"""P0 純 bug 修補專屬回歸測試（工作包 omnikit-p0-bugfix-20261208）：
- P0-8：Antigravity Stop hook 缺 continuationActive 不得無限迴圈；不對 repo 外一次性／scratch 腳本跑 ruff。
- P0-3：T3 停用全部 Claude 實例時，dispatch brief 不得派給幽靈 native，改派健康跨家實例；單帳號無 T3 不受影響。
- P0-7：doctor.py 真實檢核 ~/.codex/config.toml、~/.gemini skills.json 與 MCP、~/.t3/userdata/settings.json 預設／備援／專案模型選擇。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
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

    # 情境 C：config.toml 啟用 hooks=true、登記 t3_watch.py 與 session_nudge.py，且已信任
    (codex_dir / "config.toml").write_text(
        '[features]\nhooks = true\n\n[[hooks.SessionStart]]\n[[hooks.SessionStart.hooks]]\ntype = "command"\n'
        'command = "python t3_watch.py"\n\n[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\n'
        'command = "python session_nudge.py"\n\n[hooks.state."config.toml:session_start:0:0"]\ntrusted_hash = "sha256:abc"\n',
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

