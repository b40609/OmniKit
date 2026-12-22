"""完整清單須核對每一個事件的實際信任狀態。"""
import json
import os
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine" / "scripts"))

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import codex_hooks
import doctor
import homes
import sync

from engine.cockpit import collector


def test_full_hook_inventory_does_not_infer_trust_from_legacy_directory(tmp_path):
    home = tmp_path / "home"
    config = home / ".codex" / "config.toml"
    with patch.dict(os.environ, homes.isolated_environ(home), clear=True):
        env = sync.Env(home=home, repo=Path(__file__).resolve().parents[1],
                       state=home / ".omnikit", runner=lambda *args: (0, "", ""))

        def verify_inventory(status):
            rows = doctor.check_permissions_and_hooks(env, ["codex"], [], [config.parent])
            assert [r["status"] for r in rows if r["area"] == "hook"] == [status]
            assert collector._collect_codex_status(home)[0]["hooks_trusted"] is (status == doctor.OK)

        legacy = config.parent / ".hook-trust"
        legacy.mkdir(parents=True, exist_ok=True)
        (legacy / "old").touch()
        text = ""
        for script in codex_hooks.SCRIPTS:
            text = codex_hooks.add(text, f"python {script}", script)
        config.write_text(text, encoding="utf-8")
        assert not doctor._codex_toml_hooks_wired(config.parent, all_scripts=True)[0]
        verify_inventory(doctor.WARN)
        states = []
        for event, groups in tomllib.loads(text)["hooks"].items():
            label = {"PreCompact": "pre_compact", "PreToolUse": "pre_tool_use",
                     "SessionStart": "session_start", "Stop": "stop"}[event]
            for i, group in enumerate(groups):
                key = json.dumps(f"{config}:{label}:{i}:0")
                digest = doctor._codex_hook_hash(label, group, group["hooks"][0])
                states.append(f'[hooks.state.{key}]\ntrusted_hash = "{digest}"\n')
        assert len(states) == 9
        trusted = text + "\n" + "".join(states)
        config.write_text(trusted, encoding="utf-8")
        assert doctor._codex_toml_hooks_wired(config.parent, all_scripts=True)[0]
        verify_inventory(doctor.OK)
        for broken in (
            trusted.replace("[[hooks.Stop]]", "[[hooks.SessionStart]]", 1),
            trusted.replace("Bash", "Other"),
            trusted.replace("[[hooks.SessionStart.hooks]]", "", 1),
            trusted.replace("[[hooks.SessionStart.hooks]]", "[[hooks.SessionStart.hooks]]\nasync = true", 1),
            trusted.replace("[[hooks.SessionStart]]", '[[hooks.SessionStart]]\nmatcher = "resume"', 1),
            trusted.replace("trusted_hash =", "enabled = false\ntrusted_hash =", 1),
            trusted + '\n[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype="command"\ncommand="python done_check.py"\n',
        ):
            config.write_text(broken, encoding="utf-8")
            verify_inventory(doctor.FAIL)
            if "async = true" in broken or "resume" in broken or "[[hooks.SessionStart.hooks]]" not in broken:
                assert not doctor._codex_toml_hooks_wired(config.parent, check_trust=False)[0]
        config.write_text(trusted.replace("python done_check.py", "python -B done_check.py"), encoding="utf-8")
        assert doctor._codex_toml_hooks_wired(config.parent)[0]
        assert not doctor._codex_toml_hooks_wired(config.parent, all_scripts=True)[0]
        verify_inventory(doctor.WARN)
