"""kit.yaml 關閉 warroom_hook 與 home_watch 開關的隔離回歸測試。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
for p in (ROOT, SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import doctor
import home_watch
import homes
import hook_python
import kit
import mem_hook
import output_budget
import t3_watch
import warroom_hook

from engine.cockpit import server as cockpit_server

_HOOK_ENV_KEYS = (
    "OMNIKIT_WARROOM_HOOK",
    "OMNIKIT_HOME_WATCH",
    "OMNIKIT_MEM",
    "OMNIKIT_BLIND",
    "OMNIKIT_EVAL_ISOLATED",
    "OMNIKIT_NO_NOTIFY",
    "OMNIKIT_STATE",
    "OMNIKIT_STATE_DIR",
)


def _clean_isolated_env(home: Path, state: Path, *, fake_tmp: Path | None = None, **extra: str) -> dict[str, str]:
    """建立不受宿主環境變數（含 OMNIKIT_WARROOM_HOOK / OMNIKIT_HOME_WATCH）污染的隔離環境。"""
    env = homes.isolated_environ(home)
    for k in _HOOK_ENV_KEYS:
        env.pop(k, None)
    env["OMNIKIT_STATE_DIR"] = str(state)
    if fake_tmp is not None:
        env["TEMP"] = str(fake_tmp)
        env["TMP"] = str(fake_tmp)
        env["TMPDIR"] = str(fake_tmp)
    env.update(extra)
    return env


def _write_snapshot(state: Path, proj_path: Path, now: datetime) -> None:
    snap = state / "cockpit" / "snapshot.json"
    snap.parent.mkdir(parents=True, exist_ok=True)
    item = {
        "project_id": "P1",
        "project_name": "Demo",
        "is_mainline": False,
        "reason": "待決定",
        "provider_instance_id": "codex",
        "model": "gpt-6.3-astra",
        "updated_at": now.isoformat(),
    }
    doc = {
        "schema_version": 2,
        "generated_at": now.isoformat(),
        "overview_generated_at": now.isoformat(),
        "projects": [{"id": "P1", "name": "Demo", "path": str(proj_path)}],
        "attention_queue": [{**item, "kind": "needs_me", "thread_id": "t1", "title": "等確認", "status_tag": "【等你決定】"}],
        "running_threads": [],
        "sick_threads": [],
        "pin_drift": [],
    }
    snap.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def test_kit_hooks_schema_partial_patch_and_stdlib_parity(tmp_path: Path) -> None:
    state = tmp_path / "state"
    # 1. kit.yaml 不存在時純讀取預設全開且不寫檔
    assert kit.hook_toggles(state, environ={}) == {"warroom_hook": True, "home_watch": True}
    assert not (state / "kit.yaml").exists()

    # 2. 局部 patch 只改單一鍵時保留另一鍵，並與純標準庫解析結果 100% 一致
    kit.patch(state, active_profile="alpha", onboarding_completed=True, profile_patch={"hooks": {"warroom_hook": False}})
    assert kit.hook_toggles(state, environ={}) == {"warroom_hook": False, "home_watch": True}
    raw1 = (state / "kit.yaml").read_text(encoding="utf-8-sig")
    assert output_budget.parse_kit_profile_hooks(raw1) == {"warroom_hook": False, "home_watch": True}

    kit.patch(state, profile_patch={"hooks": {"home_watch": False}})
    assert kit.hook_toggles(state, environ={}) == {"warroom_hook": False, "home_watch": False}
    raw2 = (state / "kit.yaml").read_text(encoding="utf-8-sig")
    assert output_budget.parse_kit_profile_hooks(raw2) == {"warroom_hook": False, "home_watch": False}

    # 3. 純量 off／0 與非法值對齊
    for scalar, want in (("off", False), (False, False), (0, False), ("1", True), (2, True), ("bogus", True)):
        assert kit.normalize_hooks(scalar) == {"warroom_hook": want, "home_watch": want}

    # 4. 環境變數覆寫（空字串或非法字串不得覆蓋 kit.yaml）
    assert kit.hook_toggles(state, environ={"OMNIKIT_WARROOM_HOOK": "", "OMNIKIT_HOME_WATCH": "bogus"}) == {
        "warroom_hook": False,
        "home_watch": False,
    }
    assert kit.hook_toggles(state, environ={"OMNIKIT_WARROOM_HOOK": "on", "OMNIKIT_HOME_WATCH": "1"}) == {
        "warroom_hook": True,
        "home_watch": True,
    }


def test_stdlib_kit_hooks_parser_edge_cases() -> None:
    # BOM、多 profile、行尾註解、巢狀同名鍵、flow mapping、重複鍵後蓋前
    sample = (
        "\ufeff"
        "profiles:\n"
        "  default:\n"
        "    hooks:\n"
        "      warroom_hook: true\n"
        "      home_watch: true\n"
        "  'example':\n"
        "    overrides:\n"
        "      hooks:\n"
        "        warroom_hook: true\n"
        "    hooks:\n"
        "      nested:\n"
        "        warroom_hook: true\n"
        "      warroom_hook: false # 永遠關閉\n"
        "      home_watch: 'off'\n"
        "active_profile: \"example\" # 置於檔尾仍須命中\n"
    )
    assert output_budget.parse_kit_profile_hooks(sample) == {"warroom_hook": False, "home_watch": False}

    flow_sample = (
        "active_profile: p1\n"
        "profiles:\n"
        "  p1:\n"
        "    hooks: {warroom_hook: 0, nested: {warroom_hook: 1, home_watch: 1}, home_watch: no}\n"
    )
    assert output_budget.parse_kit_profile_hooks(flow_sample) == {"warroom_hook": False, "home_watch": False}

    scalar_off = "active_profile: p1\nprofiles:\n  p1:\n    hooks: off # disable all\n"
    assert output_budget.parse_kit_profile_hooks(scalar_off) == {"warroom_hook": False, "home_watch": False}

    dup_key = (
        "active_profile: p1\n"
        "profiles:\n"
        "  p1:\n"
        "    hooks: off\n"
        "    hooks:\n"
        "      warroom_hook: false\n"
    )
    assert output_budget.parse_kit_profile_hooks(dup_key) == {"warroom_hook": False}

    bad_shapes = "active_profile: p1\nprofiles:\n  p1:\n    hooks: [warroom_hook]\n"
    assert output_budget.parse_kit_profile_hooks(bad_shapes) == {}


def test_warroom_hook_kit_toggle_across_claude_codex_and_antigravity(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    home = tmp_path / "home"
    state = home / ".omnikit"
    # 專案路徑須位於系統暫存目錄（Windows TEMP 與 Linux /tmp）之外，使用不存在於磁碟的虛擬路徑（同 warroom_hook.selftest）
    fake_tmp = tmp_path / "isolated-tmp"
    fake_tmp.mkdir(parents=True)
    proj = Path.home() / "omnikit-hook-toggles-demo-proj"
    _write_snapshot(state, proj, now)
    now_md = state / "status" / "Demo" / "NOW.md"
    now_md.parent.mkdir(parents=True, exist_ok=True)
    now_md.write_text(f"# Demo\n- 專案路徑：{proj}\n", encoding="utf-8")

    env = _clean_isolated_env(home, state, fake_tmp=fake_tmp)

    # 預設（無 kit.yaml）：三家皆有戰情輸出
    claude_in = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(proj)})
    codex_in = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(proj), "transcript_path": str(home / ".codex" / "sessions" / "s.jsonl")})
    agy_payload = {"cwd": str(proj)}

    assert warroom_hook.decide(claude_in, env=env, now=now) != ""
    assert t3_watch._warroom_for_codex(codex_in, env={**env, "CODEX_THREAD_ID": "th-1"}, state_dir=state, home=home) != ""
    assert mem_hook._warroom_for_agy(agy_payload, env=env, state_dir=state, home=home) is not None

    # kit.yaml 關閉 warroom_hook：三家同步 0-byte 靜默
    kit.patch(state, active_profile="example", onboarding_completed=True, profile_patch={"hooks": {"warroom_hook": False}})
    assert warroom_hook.decide(claude_in, env=env, now=now) == ""
    assert t3_watch._warroom_for_codex(codex_in, env={**env, "CODEX_THREAD_ID": "th-1"}, state_dir=state, home=home) == ""
    assert mem_hook._warroom_for_agy(agy_payload, env=env, state_dir=state, home=home) is None

    # 環境變數 OMNIKIT_WARROOM_HOOK=on 可覆寫 kit.yaml，但 OMNIKIT_BLIND=1 仍壓過一切保持靜默
    assert warroom_hook.decide(claude_in, env={**env, "OMNIKIT_WARROOM_HOOK": "on"}, now=now) != ""
    assert warroom_hook.decide(claude_in, env={**env, "OMNIKIT_WARROOM_HOOK": "on", "OMNIKIT_BLIND": "1"}, now=now) == ""

    # -S -P 純標準函式庫子行程驗證：關閉靜默，且 OMNIKIT_WARROOM_HOOK=on 明確覆寫時能正常載入 mem_gate 並輸出
    assert hook_python.stdlib_only(SCRIPTS / "warroom_hook.py")
    proc = subprocess.run(
        [sys.executable, "-S", "-P", str(SCRIPTS / "warroom_hook.py")],
        input=claude_in.encode("utf-8"),
        capture_output=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0 and proc.stdout == b""

    proc_on = subprocess.run(
        [sys.executable, "-S", "-P", str(SCRIPTS / "warroom_hook.py")],
        input=claude_in.encode("utf-8"),
        capture_output=True,
        env={**env, "OMNIKIT_WARROOM_HOOK": "on"},
        check=False,
    )
    assert proc_on.returncode == 0 and b"hookSpecificOutput" in proc_on.stdout


def test_home_watch_kit_toggle_zero_side_effects_and_cockpit_respects_it(tmp_path: Path) -> None:
    home = tmp_path / "home"
    state = home / ".omnikit"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude-extra").mkdir(parents=True)
    t3 = home / ".t3" / "userdata" / "settings.json"
    t3.parent.mkdir(parents=True)
    t3.write_text(
        json.dumps({"providerInstances": {"extra": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-extra"}}}}),
        encoding="utf-8",
    )
    state.mkdir(parents=True)
    (state / "config.json").write_text(json.dumps({"agents": ["claude-code"]}), encoding="utf-8")

    calls: list[list[str]] = []

    def fake_popen(cmd, **kw):
        calls.append(list(cmd))

    # 關閉 home_watch：完全靜默、0 子行程、不寫 home_watch.json／home_watch.log
    kit.patch(state, active_profile="example", onboarding_completed=True, profile_patch={"hooks": {"home_watch": False}})
    assert home_watch.check(state, home, {}, 1000, fake_popen) is None
    assert calls == []
    assert not (state / "home_watch.json").exists()
    assert not (state / "home_watch.log").exists()

    # -S -P 子行程也維持靜默與 0 寫檔（顯式清除外部 OMNIKIT_HOME_WATCH 等開關，避免繼承宿主環境啟動背景同步）
    assert hook_python.stdlib_only(SCRIPTS / "home_watch.py")
    clean_env = _clean_isolated_env(home, state)
    proc = subprocess.run(
        [sys.executable, "-S", "-P", str(SCRIPTS / "home_watch.py")],
        input=b"{}",
        capture_output=True,
        env=clean_env,
        check=False,
    )
    assert proc.returncode == 0 and proc.stdout == b""
    assert not (state / "home_watch.json").exists()
    assert not (state / "home_watch.log").exists()

    # OMNIKIT_HOME_WATCH=on 可覆寫 kit.yaml
    msg = home_watch.check(state, home, {"OMNIKIT_HOME_WATCH": "on"}, 2000, fake_popen)
    assert msg is not None and len(calls) == 1

    # doctor.check_warroom 於已安裝且 kit.yaml 設為關閉時仍維持 OK 並註明已關閉；受環境變數覆寫啟用時不得誤報開場靜默
    mp_hooks = state / "claude-marketplace" / "plugins" / "omnikit" / "hooks" / "hooks.json"
    mp_hooks.parent.mkdir(parents=True, exist_ok=True)
    mp_hooks.write_text(
        json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "warroom_hook.py"}]}]}}),
        encoding="utf-8",
    )
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"omnikit@omnikit-local": True}}), encoding="utf-8"
    )
    kit.patch(state, profile_patch={"hooks": {"warroom_hook": False}})
    rows = doctor.check_warroom(state, claude_dirs=[home / ".claude"], environ=clean_env)
    wh_row = next(r for r in rows if "warroom_hook.py" in r["item"])
    assert wh_row["status"] == doctor.OK and "已於 kit.yaml 設為關閉" in wh_row["detail"]
    assert "開場靜默" in wh_row["detail"]

    rows_override = doctor.check_warroom(
        state, claude_dirs=[home / ".claude"], environ={**clean_env, "OMNIKIT_WARROOM_HOOK": "on"}
    )
    wh_override = next(r for r in rows_override if "warroom_hook.py" in r["item"])
    assert wh_override["status"] == doctor.OK
    assert "開場靜默" not in wh_override["detail"]
    assert "OMNIKIT_WARROOM_HOOK" in wh_override["detail"]


def test_r1_null_profile_quoted_keys_flow_and_legacy_profile_parity(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    home = tmp_path / "home"
    state = home / ".omnikit"
    fake_tmp = tmp_path / "isolated-tmp"
    fake_tmp.mkdir(parents=True)
    proj = Path.home() / "omnikit-hook-toggles-r1-proj"
    _write_snapshot(state, proj, now)
    (state / "status" / "Demo").mkdir(parents=True, exist_ok=True)
    (state / "status" / "Demo" / "NOW.md").write_text(f"# Demo\n- 專案路徑：{proj}\n", encoding="utf-8")
    (home / ".claude").mkdir(parents=True)
    (home / ".claude-extra").mkdir(parents=True)
    t3 = home / ".t3" / "userdata" / "settings.json"
    t3.parent.mkdir(parents=True)
    t3.write_text(
        json.dumps({"providerInstances": {"extra": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-extra"}}}}),
        encoding="utf-8",
    )
    (state / "config.json").write_text(json.dumps({"agents": ["claude-code"]}), encoding="utf-8")

    env = _clean_isolated_env(home, state, fake_tmp=fake_tmp)
    claude_in = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(proj)})

    # 1. active_profile='null'（有引號的字串 null）不得退回 default，且 Cockpit._check_home_watch 零觸發
    kit.patch(state, active_profile="null", onboarding_completed=True, profile_patch={"hooks": False})
    assert kit.hook_toggles(state, environ={}) == {"warroom_hook": False, "home_watch": False}
    assert warroom_hook.is_enabled(state, env={}) is False
    assert home_watch.is_enabled(state, {}) is False
    assert warroom_hook.decide(claude_in, env=env, now=now) == ""
    calls: list[list[str]] = []
    app = cockpit_server.CockpitApp(
        state_dir=state, home_dir=home, allowed_hosts=set(), home_watch_popen=lambda cmd, **kw: calls.append(list(cmd))
    )
    assert app._check_home_watch() is None
    assert calls == []
    assert not list(state.glob("home_watch.*"))

    # 2. 引號根鍵 'profiles':、單行 flow profile、單行 flow profiles、缺 active_profile / active_profile: null 退回 profile.json
    cases = [
        ("quoted-key", "active_profile: demo\n'profiles':\n  demo:\n    hooks: false\n", None),
        ("flow-profile", "active_profile: demo\nprofiles:\n  demo: {hooks: {home_watch: false, warroom_hook: false}}\n", None),
        ("flow-profiles-root", "active_profile: demo\nprofiles: {demo: {hooks: false}}\n", None),
        ("legacy-missing-active", "profiles:\n  nullx:\n    hooks: false\n", "nullx"),
        ("legacy-unquoted-null", "active_profile: null\nprofiles:\n  nullx:\n    hooks: false\n", "nullx"),
    ]
    for label, raw, legacy_prof in cases:
        if legacy_prof:
            (state / "profile.json").write_text(json.dumps({"profile": legacy_prof}), encoding="utf-8")
        (state / "kit.yaml").write_text(raw, encoding="utf-8")
        want = kit.hook_toggles(state, environ={})
        assert want == {"warroom_hook": False, "home_watch": False}, label
        assert warroom_hook.is_enabled(state, env={}) is False, label
        assert home_watch.is_enabled(state, {}) is False, label
        assert warroom_hook.decide(claude_in, env=env, now=now) == "", label


def test_r1_unknown_hooks_preserved_and_state_dir_unified(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    home = tmp_path / "home"
    state = home / ".omnikit"
    other = tmp_path / "alt-state"
    fake_tmp = tmp_path / "isolated-tmp"
    fake_tmp.mkdir(parents=True)
    proj = Path.home() / "omnikit-hook-toggles-r1-state-proj"
    for sdir in (state, other):
        _write_snapshot(sdir, proj, now)
        (sdir / "status" / "Demo").mkdir(parents=True, exist_ok=True)
        (sdir / "status" / "Demo" / "NOW.md").write_text(f"# Demo\n- 專案路徑：{proj}\n", encoding="utf-8")

    # 1. 保留未知 hooks 欄位：set-profile、machine_patch、profile_patch（dict 與純量）均不丟失
    (state / "kit.yaml").write_text(
        "active_profile: demo\nprofiles:\n  demo:\n    hooks:\n      warroom_hook: false\n      future_hook:\n        label: 測試\n",
        encoding="utf-8",
    )
    kit.patch(state, machine_patch={"server": {"port": 3790}})
    doc1 = yaml.safe_load((state / "kit.yaml").read_text(encoding="utf-8"))
    assert doc1["profiles"]["demo"]["hooks"]["future_hook"] == {"label": "測試"}

    kit.patch(state, profile_patch={"hooks": {"home_watch": False}})
    doc2 = yaml.safe_load((state / "kit.yaml").read_text(encoding="utf-8"))
    assert doc2["profiles"]["demo"]["hooks"]["future_hook"] == {"label": "測試"}
    assert doc2["profiles"]["demo"]["hooks"]["warroom_hook"] is False
    assert doc2["profiles"]["demo"]["hooks"]["home_watch"] is False

    kit.patch(state, profile_patch={"hooks": False})
    doc3 = yaml.safe_load((state / "kit.yaml").read_text(encoding="utf-8"))
    assert doc3["profiles"]["demo"]["hooks"]["future_hook"] == {"label": "測試"}

    kit.sync_profile_choice(state, "example")
    doc4 = yaml.safe_load((state / "kit.yaml").read_text(encoding="utf-8"))
    assert doc4["active_profile"] == "example"
    assert doc4["profiles"]["demo"]["hooks"]["future_hook"] == {"label": "測試"}

    # 2. 狀態目錄變數統一只認 OMNIKIT_STATE_DIR，不被 OMNIKIT_STATE 造成五入口分裂
    kit.patch(state, active_profile="demo", profile_patch={"hooks": False})
    kit.patch(other, active_profile="demo", profile_patch={"hooks": True})
    base_env = _clean_isolated_env(home, state, fake_tmp=fake_tmp)
    base_env.pop("OMNIKIT_STATE_DIR", None)
    claude_in = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(proj)})

    # 只設 OMNIKIT_STATE：所有入口一致讀 home/.omnikit（關閉），不讀 other（開啟）
    env_legacy = {**base_env, "OMNIKIT_STATE": str(other)}
    with patch.dict(os.environ, env_legacy, clear=True):
        assert kit.hook_toggles() == {"warroom_hook": False, "home_watch": False}
        assert warroom_hook.decide(claude_in, env=env_legacy, now=now) == ""
        assert t3_watch._warroom_for_codex(claude_in, env={**env_legacy, "CODEX_THREAD_ID": "demo"}) == ""
        assert mem_hook._warroom_for_agy({"cwd": str(proj)}, env=env_legacy, home=home) is None
        assert home_watch.is_enabled(home_watch.statedir.state_dir(env_legacy), env_legacy) is False

    # 設 OMNIKIT_STATE_DIR：五入口一致讀 other（開啟）
    env_std = {**base_env, "OMNIKIT_STATE_DIR": str(other)}
    with patch.dict(os.environ, env_std, clear=True):
        assert kit.hook_toggles() == {"warroom_hook": True, "home_watch": True}
        assert warroom_hook.decide(claude_in, env=env_std, now=now) != ""
        assert t3_watch._warroom_for_codex(claude_in, env={**env_std, "CODEX_THREAD_ID": "demo"}) != ""
        assert mem_hook._warroom_for_agy({"cwd": str(proj)}, env=env_std, home=home) is not None
        assert home_watch.is_enabled(home_watch.statedir.state_dir(env_std), env_std) is True


def test_r1_subprocesses_do_not_inherit_host_hook_env_vars(tmp_path: Path) -> None:
    with patch.dict(os.environ, {"OMNIKIT_HOME_WATCH": "on", "OMNIKIT_WARROOM_HOOK": "off"}):
        test_warroom_hook_kit_toggle_across_claude_codex_and_antigravity(tmp_path / "wh")
        test_home_watch_kit_toggle_zero_side_effects_and_cockpit_respects_it(tmp_path / "hw")


def test_r2_anchors_multiline_root_flow_zero_and_leading_space_state_dir(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    home = tmp_path / "home"
    state = home / ".omnikit"
    fake_tmp = tmp_path / "isolated-tmp"
    fake_tmp.mkdir(parents=True)
    proj = Path.home() / "omnikit-hook-toggles-r2-proj"
    _write_snapshot(state, proj, now)
    (state / "status" / "Demo").mkdir(parents=True, exist_ok=True)
    (state / "status" / "Demo" / "NOW.md").write_text(f"# Demo\n- 專案路徑：{proj}\n", encoding="utf-8")
    (home / ".claude").mkdir(parents=True)
    (home / ".claude-extra").mkdir(parents=True)
    t3 = home / ".t3" / "userdata" / "settings.json"
    t3.parent.mkdir(parents=True)
    t3.write_text(
        json.dumps({"providerInstances": {"extra": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-extra"}}}}),
        encoding="utf-8",
    )
    (state / "config.json").write_text(json.dumps({"agents": ["claude-code"]}), encoding="utf-8")
    env = _clean_isolated_env(home, state, fake_tmp=fake_tmp)
    claude_in = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(proj)})

    # A: YAML 錨點共用 profile 經 kit.patch 寫回後不輸出 &id001/*id001，三家與 Cockpit 全靜默
    k = state / "kit.yaml"
    k.write_text("active_profile: demo\nprofiles:\n  demo: &shared\n    hooks: true\n  spare: *shared\n", encoding="utf-8")
    kit.patch(state, profile_patch={"hooks": False})
    saved_txt = k.read_text(encoding="utf-8")
    assert "&id" not in saved_txt and "*id" not in saved_txt
    assert kit.hook_toggles(state, environ={}) == {"warroom_hook": False, "home_watch": False}
    assert warroom_hook.is_enabled(state, env={}) is False
    assert home_watch.is_enabled(state, {}) is False
    assert warroom_hook.decide(claude_in, env=env, now=now) == ""
    calls: list[list[str]] = []
    app = cockpit_server.CockpitApp(
        state_dir=state, home_dir=home, allowed_hosts=set(), home_watch_popen=lambda cmd, **kw: calls.append(list(cmd))
    )
    assert app._check_home_watch() is None and calls == [] and not list(state.glob("home_watch.*"))

    # B: 手寫 YAML 錨點／別名、跨行 flow、整份文件 JSON/flow、0x0 整數零、active_profile: off 退回 profile.json
    (state / "profile.json").write_text(json.dumps({"profile": "demo"}), encoding="utf-8")
    b_cases = [
        ("anchor-def", "active_profile: demo\nprofiles:\n  demo: &shared\n    hooks: false\n  spare: *shared\n"),
        ("anchor-alias", "active_profile: spare\nprofiles:\n  demo: &shared\n    hooks: false\n  spare: *shared\n"),
        ("multiline-flow", "active_profile: demo\nprofiles:\n  demo:\n    hooks: {warroom_hook: false,\n            home_watch: false}\n"),
        ("root-json", json.dumps({"active_profile": "demo", "profiles": {"demo": {"hooks": False}}})),
        ("root-yaml-flow", "{active_profile: demo, profiles: {demo: {hooks: false}}}"),
        ("hex-zero", "active_profile: demo\nprofiles: {demo: {hooks: 0x0}}\n"),
        ("default-off", "active_profile: off\nprofiles: {demo: {hooks: false}}\n"),
    ]
    for label, raw in b_cases:
        k.write_text(raw, encoding="utf-8")
        assert kit.hook_toggles(state, environ={}) == {"warroom_hook": False, "home_watch": False}, label
        assert warroom_hook.is_enabled(state, env={}) is False, label
        assert home_watch.is_enabled(state, {}) is False, label
        assert warroom_hook.decide(claude_in, env=env, now=now) == "", label

    # C: 相對路徑含前導空白之 OMNIKIT_STATE_DIR 五入口一致保留原值（不 strip() 變另一目錄）
    import shutil

    rel_root = tmp_path / "rel"
    rel_root.mkdir()
    for rel_name, enabled in (("state", True), (" state", False)):
        folder = shutil.copytree(state, rel_root / rel_name)
        kit.patch(folder, active_profile="demo", profile_patch={"hooks": enabled})

    prev_cwd = Path.cwd()
    os.chdir(rel_root)
    try:
        env_sp = _clean_isolated_env(home, rel_root / " state", fake_tmp=fake_tmp)
        env_sp["OMNIKIT_STATE_DIR"] = " state"
        with patch.dict(os.environ, env_sp, clear=True):
            assert str(warroom_hook.state_dir()) == " state"
            assert str(kit.statedir.state_dir()) == " state"
            assert kit.hook_toggles() == {"warroom_hook": False, "home_watch": False}
            assert warroom_hook.decide(claude_in, env=env_sp, now=now) == ""
            assert t3_watch._warroom_for_codex(claude_in, env={**env_sp, "CODEX_THREAD_ID": "demo"}) == ""
            assert mem_hook._warroom_for_agy({"cwd": str(proj)}, env=env_sp, home=home) is None
            assert home_watch.is_enabled(home_watch.statedir.state_dir(env_sp), env_sp) is False
    finally:
        os.chdir(prev_cwd)
