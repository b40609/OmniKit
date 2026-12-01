"""kit.py 家目錄隔離與 T3 Codex authOverlay shadow 防護回歸測試。"""
from __future__ import annotations

import json
import os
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
import homes
import kit
import sync


@pytest.fixture
def work_tmp():
    with tempfile.TemporaryDirectory(prefix="cs_") as d:
        yield Path(d)


def test_kit_selftest_does_not_touch_empty_real_home_without_runner(work_tmp: Path):
    """不依賴 monkeypatch 或 fake runner：將子行程 HOME/USERPROFILE 指向空目錄跑 kit.py --selftest，
    執行完畢後該家目錄仍必須完全為空，防範回歸污染真實 ~/.codex* 或 ~/.claude*。"""
    empty_home = work_tmp / "empty_real_home"
    empty_home.mkdir()
    env = dict(os.environ)
    for var in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "T3CODE_HOME", "OMNIKIT_STATE_DIR"):
        env.pop(var, None)
    env["HOME"] = str(empty_home)
    env["USERPROFILE"] = str(empty_home)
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
    assert list(empty_home.iterdir()) == [], f"kit.py --selftest 意外寫入真實家目錄：{list(empty_home.iterdir())}"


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


def test_codex_shadow_conflicts_matrix_and_t3code_home(work_tmp: Path):
    """驗證 T3 Codex shadow 衝突偵測完整矩陣與 T3CODE_HOME 搬家支援。"""
    h = work_tmp / "home"
    t3_alt = work_tmp / "custom-t3"
    shared = h / ".codex-anne"
    shadow = t3_alt / "userdata" / "providers" / "codex" / "codex_anne" / "shadow"
    for p in (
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
        "codex_anne": {"driver": "codex", "enabled": True, "config": {"setupMode": "managed", "homePath": "~/.codex-anne"}},
    }}), encoding="utf-8")

    env_alt = {"T3CODE_HOME": str(t3_alt)}
    overlays = homes.t3_codex_shadow_overlays(h, environ=env_alt)
    assert len(overlays) == 1 and overlays[0][0] == "codex_anne"
    assert homes.t3_codex_shadow_conflicts(shared, shadow) == [".tmp", "goals_1.sqlite-shm", "plugins"]

    rows = doctor.check_t3_codex_shadow_isolation(h, ["codex"], environ=env_alt)
    assert len(rows) == 1 and rows[0]["status"] == doctor.FAIL
    assert "goals_1.sqlite-shm" in rows[0]["detail"] and "plugins" in rows[0]["detail"]


def test_remove_codex_toml_tables_preserves_multiline_and_unrelated():
    """驗證 remove_codex_toml_tables 只刪指定 table 與子表，保留多行字串與其他設定且通過 tomllib 驗證。"""
    raw = (
        'model = "gpt-6.2-sol"\n\n'
        '[notes]\n'
        'body = """\n'
        '[marketplaces.omnikit-b40609]\n'
        'not_a_table = true\n'
        '"""\n\n'
        '[marketplaces.omnikit-b40609]\n'
        'source_type = "local"\n'
        "source = 'C:\\\\Users\\\\user\\\\Desktop\\\\OmniKit'\n\n"
        '[plugins."frontend-design@omnikit-b40609"]\n'
        'enabled = true\n\n'
        '[plugins."other@keep"]\n'
        'enabled = true\n'
    )
    cleaned, removed = sync.remove_codex_toml_tables(
        raw,
        [("plugins", "frontend-design@omnikit-b40609"), ("marketplaces", "omnikit-b40609")],
    )
    assert set(removed) == {"marketplaces.omnikit-b40609", "plugins.frontend-design@omnikit-b40609"}
    doc = tomllib.loads(cleaned)
    assert doc["model"] == "gpt-6.2-sol"
    assert "[marketplaces.omnikit-b40609]" in doc["notes"]["body"]
    assert "omnikit-b40609" not in doc.get("marketplaces", {})
    assert "frontend-design@omnikit-b40609" not in doc.get("plugins", {})
    assert doc["plugins"]["other@keep"]["enabled"] is True
