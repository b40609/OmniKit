"""kit.yaml 關閉 warroom_hook 與 home_watch 開關的隔離回歸測試。"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
COCKPIT = ROOT / "engine" / "cockpit"
for p in (SCRIPTS, COCKPIT):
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

    env = {
        **homes.isolated_environ(home),
        "OMNIKIT_STATE_DIR": str(state),
        "TEMP": str(fake_tmp),
        "TMP": str(fake_tmp),
        "TMPDIR": str(fake_tmp),
    }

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

    # -S -P 純標準函式庫子行程驗證（無 site-packages 也能正確讀取 kit.yaml 靜默）
    assert hook_python.stdlib_only(SCRIPTS / "warroom_hook.py")
    proc = subprocess.run(
        [sys.executable, "-S", "-P", str(SCRIPTS / "warroom_hook.py")],
        input=claude_in.encode("utf-8"),
        capture_output=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0 and proc.stdout == b""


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

    # -S -P 子行程也維持靜默與 0 寫檔
    assert hook_python.stdlib_only(SCRIPTS / "home_watch.py")
    proc = subprocess.run(
        [sys.executable, "-S", "-P", str(SCRIPTS / "home_watch.py")],
        input=b"{}",
        capture_output=True,
        env={**homes.isolated_environ(home), "OMNIKIT_STATE_DIR": str(state)},
        check=False,
    )
    assert proc.returncode == 0 and proc.stdout == b""
    assert not (state / "home_watch.json").exists()

    # OMNIKIT_HOME_WATCH=on 可覆寫 kit.yaml
    msg = home_watch.check(state, home, {"OMNIKIT_HOME_WATCH": "on"}, 2000, fake_popen)
    assert msg is not None and len(calls) == 1

    # doctor.check_warroom 於已安裝且 kit.yaml 設為關閉時仍維持 OK 並註明已關閉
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
    rows = doctor.check_warroom(state, claude_dirs=[home / ".claude"])
    wh_row = next(r for r in rows if "warroom_hook.py" in r["item"])
    assert wh_row["status"] == doctor.OK and "已於 kit.yaml 設為關閉" in wh_row["detail"]
