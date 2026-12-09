"""階段 B #9（OmniKit v1.0 封板收斂）：Q21 防半成品三條制度化、版本單一來源 1.0.0 與 P3-1 Cockpit 收斂測試。

全程於 tmp_path 隔離沙盒與 127.0.0.1:0 臨時埠執行，零觸碰真家目錄與正式服務埠。
"""
from __future__ import annotations

import copy
import json
import sys
import threading
import urllib.request
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.cockpit import server

SCRIPTS_DIR = ROOT / "engine" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import autoscan
import autoscan_hook
import homes
import kit
import mem_optional
import omnikit_version
import sync
import validate

# ---------- (1) Q21 單一權威功能清單與確定性檢查 ----------

def test_canonical_features_manifest_passes_q21_and_runtime_default_off(tmp_path: Path) -> None:
    errors, stats = validate.check_features(ROOT / "data", verify_runtime_default_off=True)
    assert errors == [], errors
    assert stats["stable_count"] >= 10
    assert stats["experimental_count"] == 2
    assert stats["max_experimental"] == 2
    assert set(stats["experimental_ids"]) == {"mem_optional", "autoscan"}

    # 核實兩個實驗功能頂層標記與全新隔離目錄下預設關閉
    assert mem_optional.STATUS == "實驗中"
    assert autoscan.STATUS == "實驗中"

    sb_home = tmp_path / "fresh_home"
    sb_state = sb_home / ".omnikit"
    sb_proj = tmp_path / "proj"
    for d in (sb_home, sb_state, sb_proj):
        d.mkdir(parents=True)
    iso_env = homes.isolated_environ(sb_home)

    opt_cfg = mem_optional.load_config(sb_state, "FreshProj")
    assert opt_cfg["extract"]["driver"] == "default"
    assert opt_cfg["extract"]["spare_cli"]["enabled"] is False
    assert opt_cfg["extract"]["local_model"]["enabled"] is False
    assert opt_cfg["semantic"]["enabled"] is False

    assert autoscan_hook.hint({"cwd": str(sb_proj)}, env=iso_env, home=sb_home) is None
    assert not (sb_state / "autoscan" / "scan.json").exists()


def _base_features_doc() -> dict:
    return yaml.safe_load((ROOT / "data" / "features.yaml").read_text(encoding="utf-8"))


def test_q21_blocks_more_than_two_experimental_or_policy_cap_escalation(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir(parents=True)
    readme = tmp_path / "README.md"
    readme.write_text("# OmniKit\n\n## 功能\n\n穩定核心功能說明。\n", encoding="utf-8")

    # 1. 新增第 3 個 experimental 功能 -> 直接紅燈
    doc3 = _base_features_doc()
    doc3["features"].append({
        "id": "third_exp",
        "name": "第三個實驗功能",
        "status": "experimental",
        "default_enabled": False,
        "summary": "測試超過上限",
        "entrypoints": ["engine/scripts/third_exp.py"],
        "readme_forbidden_terms": ["third_exp", "第三個實驗功能"],
    })
    (data / "features.yaml").write_text(yaml.safe_dump(doc3, allow_unicode=True, sort_keys=False), encoding="utf-8")
    errs3, _ = validate.check_features(data, readme_path=readme, verify_runtime_default_off=False)
    assert any("超過 Q21 硬上限 2 項" in e and "third_exp" in e for e in errs3), errs3

    # 2. 企圖調高 policy.max_experimental 為 3 -> schema 與程式碼雙重紅燈
    doc_cap = _base_features_doc()
    doc_cap["policy"]["max_experimental"] = 3
    (data / "features.yaml").write_text(yaml.safe_dump(doc_cap, allow_unicode=True, sort_keys=False), encoding="utf-8")
    errs_cap, _ = validate.check_features(data, readme_path=readme, verify_runtime_default_off=False)
    assert any("max_experimental" in e for e in errs_cap), errs_cap


def test_q21_blocks_default_on_missing_gates_and_stale_status_const(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    data = repo / "data"
    scripts = repo / "engine" / "scripts"
    data.mkdir(parents=True)
    scripts.mkdir(parents=True)
    readme = repo / "README.md"
    readme.write_text("# OmniKit\n", encoding="utf-8")

    (scripts / "ok_stable.py").write_text('STATUS = "實驗中"\n', encoding="utf-8")
    (scripts / "exp_bad.py").write_text('STATUS = "穩定"\n', encoding="utf-8")

    doc = {
        "schema_version": 1,
        "updated_at": "2026-12-09",
        "platform": "Windows 11",
        "policy": {
            "max_experimental": 2,
            "experimental_requires_default_off": True,
            "experimental_excluded_from_readme": True,
            "promotion_gates": [
                {"id": "clean_home_install", "summary": "第一關"},
                {"id": "non_omnikit_project", "summary": "第二關"},
                {"id": " placeholder_gate ", "summary": "缺第三關 cross_family_no_mock_verify"},
            ],
        },
        "features": [
            {
                "id": "promoted-but-stale",
                "name": "已升穩定但殘留實驗常數",
                "status": "stable",
                "default_enabled": True,
                "summary": "測試雙向對帳",
                "entrypoints": ["engine/scripts/ok_stable.py"],
            },
            {
                "id": "exp-default-on",
                "name": "預設誤開的實驗功能",
                "status": "experimental",
                "default_enabled": True,
                "summary": "測試 default_enabled 檢查",
                "entrypoints": ["engine/scripts/exp_bad.py"],
                "readme_forbidden_terms": ["exp-default-on"],
            },
        ],
    }
    # 讓 promotion_gates id 過 schema pattern 以專測語意缺關檢查
    doc["policy"]["promotion_gates"][2]["id"] = "other_gate"
    (data / "features.yaml").write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    errs, _ = validate.check_features(data, readme_path=readme, verify_runtime_default_off=False)
    assert any("cross_family_no_mock_verify" in e for e in errs), errs
    assert any("必須預設關閉" in e and "exp-default-on" in e for e in errs), errs
    assert any("仍殘留 STATUS = '實驗中'" in e and "promoted-but-stale" in e for e in errs), errs
    assert any("應為「實驗中」" in e and "exp-default-on" in e for e in errs), errs


def test_q21_readme_experimental_leak_blocked_without_false_positive(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir(parents=True)
    doc = copy.deepcopy(_base_features_doc())
    (data / "features.yaml").write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")

    # 1. 穩定功能段落混入 autoscan / 記憶選配層 -> 精準攔截並回報行號
    bad_readme = tmp_path / "README_bad.md"
    bad_readme.write_text(
        "# OmniKit\n\n## 功能\n\n- 內建自動盤點幫你分析使用習慣。\n- 支援 mem_optional 備用帳號提煉。\n",
        encoding="utf-8",
    )
    bad_errs, _ = validate.check_features(data, readme_path=bad_readme, verify_runtime_default_off=False)
    assert any(":5:" in e and "autoscan" in e for e in bad_errs), bad_errs
    assert any(":6:" in e and "mem_optional" in e for e in bad_errs), bad_errs

    # 2. Code block 內偷放指令也不放過
    code_readme = tmp_path / "README_code.md"
    code_readme.write_text(
        "# OmniKit\n\n## 快速開始\n\n```powershell\n# 跑一次盤點\nuv run engine/scripts/autoscan.py scan\n```\n",
        encoding="utf-8",
    )
    code_errs, _ = validate.check_features(data, readme_path=code_readme, verify_runtime_default_off=False)
    assert any(":7:" in e and "autoscan" in e for e in code_errs), code_errs

    # 3. 乾淨不誤殺：普通字詞（「記憶」「掃描」）、英文近似單字（autoscanning）、HTML 註解、以及同時明標「實驗中＋預設關閉」的免責說明不誤報
    clean_readme = tmp_path / "README_clean.md"
    clean_readme.write_text(
        "# OmniKit\n\n"
        "<!-- internal note: autoscan & mem_optional -->\n"
        "## 功能\n\n"
        "- 跨對話記憶預設層與防假完工掃描（不含 autoscanning 近似詞誤判）。\n\n"
        "> 註：`mem_optional` 與 `autoscan` 目前為實驗中功能，預設關閉。\n",
        encoding="utf-8",
    )
    clean_errs, _ = validate.check_features(data, readme_path=clean_readme, verify_runtime_default_off=False)
    assert clean_errs == [], clean_errs


# ---------- (2) 版本號單一來源收斂至 1.0.0 ----------

def test_single_version_source_converged_to_1_0_0(tmp_path: Path) -> None:
    assert omnikit_version.OMNIKIT_VERSION == "1.0.0"
    assert omnikit_version.read_yaml_version(ROOT / "data") == "1.0.0"
    assert sync.PLUGIN_BASE_VERSION == "1.0.0"
    assert server.SERVER_VERSION.startswith("1.0.0+")
    assert validate.check_version_alignment(ROOT / "data") == []

    for mp_rel in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
        mp_doc = json.loads((ROOT / mp_rel).read_text(encoding="utf-8"))
        assert mp_doc.get("metadata", {}).get("version") == "1.0.0", mp_rel

    # 反例：若 omnikit.yaml 版本漂移，check_version_alignment 必攔截
    bad_data = tmp_path / "data"
    bad_data.mkdir()
    (bad_data / "omnikit.yaml").write_text("version: 0.9.9\ntitle: demo\n", encoding="utf-8")
    v_errs = validate.check_version_alignment(bad_data)
    assert any("0.9.9" in e and "1.0.0" in e for e in v_errs), v_errs


# ---------- (3) P3-1 Q1 Cockpit UI 自啟按鈕收斂與 chrome-devtools-mcp 單點同步 ----------

def test_cockpit_ui_hides_enable_autostart_and_keeps_legacy_cleanup() -> None:
    js = (ROOT / "engine" / "cockpit" / "static" / "app.js").read_text(encoding="utf-8")
    html = (ROOT / "engine" / "cockpit" / "static" / "index.html").read_text(encoding="utf-8")
    assert "開啟自動啟動" not in js and "開啟自動啟動" not in html
    assert "按需啟動（不開機自啟）" in js
    assert "關閉自動啟動" in js
    assert 'body: { enabled: false }' in js


def test_toggle_chrome_devtools_mcp_runs_mcp_only_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sb_home = tmp_path / "home"
    sb_state = tmp_path / "state"
    (sb_home / ".codex").mkdir(parents=True)
    sb_state.mkdir(parents=True)

    sync_calls: list[dict] = []

    def spy_run_sync(env, **kwargs):
        sync_calls.append(kwargs)
        return 0, ["mock-mcp-only-sync"]

    monkeypatch.setattr(sync, "run_sync", spy_run_sync)
    app = server.CockpitApp(
        state_dir=sb_state,
        home_dir=sb_home,
        default_repo_root=None,
        t3_runner=lambda _: [],
        cli_runner=lambda *_a, **_kw: (0, "[]", ""),
        cache_ttl=0,
        allowed_hosts=set(),
        token="b9-tok",
    )
    httpd = server.create_server("127.0.0.1", 0, app=app)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_address[1]
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/tools/toggle",
            data=json.dumps({"tool_id": "chrome-devtools-mcp", "tier": "disabled"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-OmniKit-Token": "b9-tok",
                "Origin": f"http://127.0.0.1:{port}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
            assert body["ok"] is True
        assert len(sync_calls) == 1
        assert sync_calls[0]["do_mcp"] is True
        assert sync_calls[0]["do_rules"] is False
        assert sync_calls[0]["do_skills"] is False
        assert sync_calls[0]["do_user_plugins"] is False
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_kit_home_for_state_isolates_sandbox_from_host_home(tmp_path: Path) -> None:
    sb_state = tmp_path / "sandbox_home" / ".omnikit"
    sb_state.mkdir(parents=True)
    assert kit._home_for_state(sb_state) == sb_state.parent
    explicit = tmp_path / "explicit_home"
    assert kit._home_for_state(sb_state, explicit) == explicit

