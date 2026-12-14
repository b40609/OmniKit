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

def test_cockpit_ui_resident_and_poller_switches() -> None:
    js = (ROOT / "engine" / "cockpit" / "static" / "app.js").read_text(encoding="utf-8")
    html = (ROOT / "engine" / "cockpit" / "static" / "index.html").read_text(encoding="utf-8")
    assert "開機自動常駐" in js and "背景輕量巡檢" in js
    assert "/api/autostart" in js and "/api/runtime/poller" in js
    assert 'data-write-only id="${id}-toggle"' in js and 'role="switch"' in js
    assert 'enabled = t.getAttribute("aria-checked") !== "true"' in js and 'body: { enabled }' in js
    assert "不開機自啟" not in html and "關閉控制台" in js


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



# ---------- (4) v1.1 WP-G：B9 跨家審查非阻擋觀察 1、2、3、4、6、7 收斂（正反例＋突變） ----------

def _write_canonical_features(data: Path) -> None:
    data.mkdir(parents=True, exist_ok=True)
    (data / "features.yaml").write_text(
        yaml.safe_dump(_base_features_doc(), allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def _readme_errs(tmp_path: Path, name: str, body: str) -> list[str]:
    data = tmp_path / "data"
    if not (data / "features.yaml").is_file():
        _write_canonical_features(data)
    rm = tmp_path / name
    rm.write_text(body, encoding="utf-8")
    errs, _ = validate.check_features(data, readme_path=rm, verify_runtime_default_off=False)
    return errs


def test_wpg_obs1_experimental_entrypoint_filenames_are_auto_forbidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = (
        "# OmniKit\n\n## 功能\n\n"
        "- 開場由 `autoscan_hook.py` 提示設定變動。\n"
        "- 語意檢索模組 mem_semantic 支援向量搜尋。\n"
        "- 由 autoscan_hook 讀取基線。\n"
    )
    errs = _readme_errs(tmp_path, "README_ep.md", body)
    assert any(":5:" in e and "autoscan" in e and "autoscan_hook.py" in e for e in errs), errs
    assert any(":6:" in e and "mem_optional" in e for e in errs), errs
    assert any(":7:" in e and "autoscan" in e and "autoscan_hook" in e for e in errs), errs

    # 通用檔名不自動成為禁用詞（避免 SKILL.md、server.py 誤殺）；真實檔名同時收副檔名與主檔名
    terms = validate._entrypoint_terms(
        {"entrypoints": ["engine/skills/x/SKILL.md", "engine/cockpit/server.py", "engine/scripts/autoscan_hook.py", 7]}
    )
    assert terms == ["autoscan_hook.py", "autoscan_hook"], terms
    assert "autoscan_hook.py" in validate._readme_forbidden_terms(_base_features_doc()["features"][-1])

    # 突變：拿掉 entrypoint 檔名自動入列 -> 第 5、7 行（只出現 autoscan_hook）不再被抓，證明是新規則在把關
    monkeypatch.setattr(validate, "_entrypoint_terms", lambda feat: [])
    mutated = _readme_errs(tmp_path, "README_ep.md", body)
    assert not any(":5:" in e for e in mutated) and not any(":7:" in e for e in mutated), mutated


@pytest.mark.parametrize(
    "line",
    [
        "> 註：`autoscan` 非預設關閉，屬實驗中功能。",
        "> 註：`autoscan` 不是預設關閉的實驗中功能。",
        "> 註：`autoscan` 已不再是實驗中，預設關閉。",
        "> Note: autoscan is not experimental and default-off.",
        "> Note: autoscan is experimental but non-default-off.",
        "> 註：`autoscan` 並非「實驗中」，預設關閉。",
    ],
)
def test_wpg_obs2_negated_disclaimer_is_not_exempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    body = f"# OmniKit\n\n## 功能\n\n{line}\n"
    errs = _readme_errs(tmp_path, "README_neg.md", body)
    assert any(":5:" in e and "autoscan" in e for e in errs), errs

    # 突變：否定前綴偵測失效 -> 反義句又被當成免責豁免放行，證明是新規則在把關
    monkeypatch.setattr(validate, "_NEGATION_PREFIX_RE", validate.re.compile(r"(?!x)x"))
    assert not any(":5:" in e for e in _readme_errs(tmp_path, "README_neg.md", body))


def test_wpg_obs2_negated_heading_not_exempt_and_affirmative_still_exempt(tmp_path: Path) -> None:
    neg = "# OmniKit\n\n## 實驗中功能（非預設關閉）\n\n- autoscan 盤點\n"
    neg_errs = _readme_errs(tmp_path, "README_neg_head.md", neg)
    assert any(":5:" in e and "autoscan" in e for e in neg_errs), neg_errs

    pos = (
        "# OmniKit\n\n## 實驗中功能（預設關閉）\n\n- autoscan 盤點\n- `autoscan_hook.py` 開場提示\n\n"
        "## 功能\n\n> 註：`mem_optional` 目前為實驗中功能，預設關閉，非穩定功能。\n"
    )
    assert _readme_errs(tmp_path, "README_pos_head.md", pos) == []
    assert validate._is_experimental_disclaimer("autoscan 為 experimental，default-off")
    assert not validate._is_experimental_disclaimer("autoscan 為 experimental，預設開啟")


def _reverse_scan_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    data = repo / "data"
    scripts = repo / "engine" / "scripts"
    data.mkdir(parents=True)
    scripts.mkdir(parents=True)
    (repo / "engine" / "cockpit").mkdir(parents=True)
    (repo / "README.md").write_text("# OmniKit\n", encoding="utf-8")
    (scripts / "exp_listed.py").write_text('STATUS = "實驗中"\n', encoding="utf-8")
    (scripts / "plain.py").write_text('# STATUS = "實驗中" 只是註解\nX = "實驗中"\n', encoding="utf-8")
    (repo / "engine" / "cockpit" / "stray_exp.py").write_text('STATUS: str = "實驗中"\n', encoding="utf-8")
    cache = scripts / "__pycache__"
    cache.mkdir()
    (cache / "ghost.py").write_text('STATUS = "實驗中"\n', encoding="utf-8")
    doc = {
        "schema_version": 1,
        "updated_at": "2026-12-09",
        "platform": "Windows 11",
        "policy": copy.deepcopy(_base_features_doc()["policy"]),
        "features": [
            {
                "id": "exp-listed",
                "name": "已登記的實驗功能",
                "status": "experimental",
                "default_enabled": False,
                "summary": "反向掃描正例",
                "entrypoints": ["engine/scripts/exp_listed.py"],
                "readme_forbidden_terms": ["exp-listed"],
            }
        ],
    }
    (data / "features.yaml").write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return repo, data


def test_wpg_obs3_reverse_scan_blocks_unregistered_experimental_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, data = _reverse_scan_repo(tmp_path)
    errs, _ = validate.check_features(data, readme_path=repo / "README.md", verify_runtime_default_off=False)
    leaks = [e for e in errs if "漏登" in e]
    assert len(leaks) == 1 and "engine/cockpit/stray_exp.py" in leaks[0], errs
    assert not any("exp_listed.py" in e or "plain.py" in e or "ghost.py" in e for e in leaks), leaks

    # 正式 repo：所有頂層 STATUS = '實驗中' 的檔都已登記
    found = {p.relative_to(ROOT).as_posix() for p in validate._scan_experimental_status_files(ROOT)}
    assert found == {"engine/scripts/autoscan.py", "engine/scripts/mem_optional.py"}, found

    # 突變：反向掃描失效 -> 漏登不再被抓，證明是新規則在把關
    monkeypatch.setattr(validate, "_scan_experimental_status_files", lambda *_a, **_kw: [])
    errs_m, _ = validate.check_features(data, readme_path=repo / "README.md", verify_runtime_default_off=False)
    assert not any("漏登" in e for e in errs_m), errs_m


def test_wpg_obs4_autoscan_enabled_state_contrast_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import mem_gate

    # 跟 autoscan_hook --selftest 同手法：暫存目錄本身算隔離區，對照組要關掉才看得到啟用態
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda env: [])
    sb_home = tmp_path / "contrast_home"
    sb_state = sb_home / ".omnikit"
    proj = sb_home / "repos" / "Proj"
    proj.mkdir(parents=True)
    env = {"PATH": "", "USERPROFILE": str(sb_home), "HOME": str(sb_home), "OMNIKIT_STATE_DIR": str(sb_state)}
    calls: list[tuple] = []

    def diff_checker(*args):
        calls.append(args)
        return "OmniKit 自動盤點：預設模型跟上次掃描不同，請跑 autoscan.py scan。", "不同"

    payload = {"hook_event_name": "SessionStart", "cwd": str(proj)}
    # 預設關閉組：沒有基線 -> 0 輸出且完全不呼叫比對器
    assert autoscan_hook.hint(payload, env=env, home=sb_home, checker=diff_checker) is None
    assert calls == []
    # 啟用組：跑過 scan（基線存在）-> 同一環境同一輸入就會走到比對並回一行
    base = autoscan_hook.baseline_path(sb_home, env)
    assert base == sb_state / "autoscan" / "scan.json"
    base.parent.mkdir(parents=True)
    base.write_text(json.dumps({"fingerprint": {}}), encoding="utf-8")
    line = autoscan_hook.hint(payload, env=env, home=sb_home, checker=diff_checker)
    assert line and "autoscan.py scan" in line and len(calls) == 1

    # validate 探針正例：正式 autoscan_hook 預設關閉
    assert validate._verify_experimental_runtime_default_off("probe", ROOT, {"autoscan"}) == []

    # 突變 1：hint 變成預設就輸出 -> 探針紅燈
    monkeypatch.setattr(autoscan_hook, "hint", lambda *a, **kw: "always on")
    errs1 = validate._verify_experimental_runtime_default_off("probe", ROOT, {"autoscan"})
    assert any("autoscan" in e and "未保持預設關閉" in e for e in errs1), errs1

    # 突變 2：hint 雖回 None 但未掃描過就跑比對（偷做工）-> 探針也紅燈
    def sneaky_hint(payload=None, *, env=None, home=None, checker=None, **kw):
        if checker is not None:
            checker(home, env, None)

    monkeypatch.setattr(autoscan_hook, "hint", sneaky_hint)
    errs2 = validate._verify_experimental_runtime_default_off("probe", ROOT, {"autoscan"})
    assert any("仍呼叫比對器" in e for e in errs2), errs2

    # 突變 3：hint 恆回 None（例如探針環境被靜默攔截空跑）-> 基線對照組抓出探針空跑紅燈
    monkeypatch.setattr(autoscan_hook, "hint", lambda *a, **kw: None)
    errs3 = validate._verify_experimental_runtime_default_off("probe", ROOT, {"autoscan"})
    assert any("探針空跑" in e for e in errs3), errs3


def test_wpg_obs6_kit_nondefault_state_explains_unknown_quota(tmp_path: Path) -> None:
    custom_state = tmp_path / "custom_place" / "omnikit-state"
    custom_state.mkdir(parents=True)
    # 隔離不變：非預設 state 仍不穿透宿主家目錄
    assert kit._home_for_state(custom_state) == custom_state.parent
    note = kit._isolated_home_note(custom_state)
    assert "--home" in note and "未讀宿主快取" in note
    hint = kit._quota_hint(custom_state, "claudeAgent")
    assert hint["quota_state"] == "unknown" and "--home" in hint["text"], hint

    # 顯式 --home、或推得的家目錄確有 .t3 快取、或預設 state：都不加說明
    explicit = tmp_path / "explicit_home"
    explicit.mkdir()
    assert kit._isolated_home_note(custom_state, explicit) == ""
    assert "--home" not in kit._quota_hint(custom_state, "claudeAgent", home=explicit)["text"]
    sb_state = tmp_path / "sandbox_home" / ".omnikit"
    (sb_state.parent / ".t3").mkdir(parents=True)
    sb_state.mkdir()
    assert kit._isolated_home_note(sb_state) == ""
    assert kit._isolated_home_note(kit.statedir.state_dir()) == ""

    # CLI 接受頂層 --home 與 next 子指令後置 --home（argparse 不報錯）
    with pytest.raises(SystemExit) as exc:
        kit.main(["--home", str(explicit), "--help"])
    assert exc.value.code == 0
    assert kit.main(["--state-dir", str(custom_state), "next", "--home", str(explicit), "--json"]) == 1


def _legacy_fence_transition(line: str, fence):
    """B9 版本的圍欄判斷（只看前綴），供突變對照。"""
    m = validate._FENCE_LINE_RE.match(line)
    if not m:
        return False, fence
    marker = m.group(1)
    if fence is None:
        return True, (marker[0], len(marker))
    if line.lstrip().startswith(fence[0] * fence[1]):
        return True, None
    return True, fence


def test_wpg_obs7_commonmark_fence_closing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 圍欄內「```python」不是關閉圍欄（關閉不可帶 info string），其後的假標題不得充當免責豁免
    smuggle = (
        "# OmniKit\n\n## 快速開始\n\n```bash\necho hi\n```python\n"
        "## 實驗中功能（預設關閉）\nuv run engine/scripts/autoscan.py scan\n```\n"
    )
    errs = _readme_errs(tmp_path, "README_fence.md", smuggle)
    assert any(":9:" in e and "autoscan" in e for e in errs), errs

    # 長度不足與異字元不關閉；同字元、長度 >= 且只接空白才關閉
    ft = validate._fence_transition
    assert ft("````md", None) == (True, ("`", 4))
    assert ft("```", ("`", 4)) == (False, ("`", 4))
    assert ft("~~~~", ("`", 4)) == (False, ("`", 4))
    assert ft("`````  \t", ("`", 4)) == (True, None)
    assert ft("```` trailing", ("`", 4)) == (False, ("`", 4))
    assert ft("~~~", ("~", 3)) == (True, None)
    assert ft("``` x ` y", None) == (False, None)  # 反引號 info string 含反引號：不是圍欄

    # 正確關閉後的免責標題照常生效（不誤殺）
    ok_body = (
        "# OmniKit\n\n## 快速開始\n\n```bash\necho hi\n```   \n\n"
        "## 實驗中功能（預設關閉）\n\n- autoscan 盤點\n"
    )
    assert _readme_errs(tmp_path, "README_fence_ok.md", ok_body) == []

    # 突變：換回 B9 只看前綴的關閉判斷 -> 夾帶漏網，證明是新規則在把關
    monkeypatch.setattr(validate, "_fence_transition", _legacy_fence_transition)
    assert not any(":9:" in e for e in _readme_errs(tmp_path, "README_fence.md", smuggle))


def test_wpg_r1_regressions_fence_indent_bold_negation_concat_status_concurrent_and_direct_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, current_thread

    import mem_gate

    # 1. 四格縮排的反引號在 CommonMark §4.5 為圍欄內容而非關閉圍欄
    indented_fence = (
        "## Stable\n````\n    ````\n## Experimental (default-off)\n`autoscan_hook.py`\n````\n"
    )
    errs_f = _readme_errs(tmp_path, "README_indent4.md", indented_fence)
    assert any(":5:" in e and "autoscan" in e for e in errs_f), errs_f

    # 2. Markdown 粗體／行內標記不可讓否定詞繞過（如 not **default-off**）
    bold_neg = "## Experimental, but not **default-off**\n`autoscan_hook.py`\n"
    errs_b = _readme_errs(tmp_path, "README_bold_neg.md", bold_neg)
    assert any(":2:" in e and "autoscan" in e for e in errs_b), errs_b

    # 3. Python 相鄰字串合併 STATUS = "實驗" "中" 仍由 AST 反向掃描抓出
    repo, data = _reverse_scan_repo(tmp_path / "concat_case")
    split_py = repo / "engine" / "scripts" / "split_stray.py"
    split_py.write_text('STATUS = "實驗" "中"\n', encoding="utf-8")
    assert split_py in validate._scan_experimental_status_files(repo)
    errs_s, _ = validate.check_features(data, readme_path=repo / "README.md", verify_runtime_default_off=False)
    assert any("split_stray.py" in e and "漏登" in e for e in errs_s), errs_s

    # 4. 並行執行 Q21 runtime 探針完全不替換或污染 mem_gate._temp_roots
    original_temp_roots = mem_gate._temp_roots
    original_hint = autoscan_hook.hint
    entered = [Event(), Event()]
    proceed = [Event(), Event()]

    def pause_first_call(*args, **kwargs):
        idx = int(current_thread().name.rsplit("_", 1)[-1])
        if not entered[idx].is_set():
            entered[idx].set()
            assert proceed[idx].wait(8)
        return original_hint(*args, **kwargs)

    probe_tmp = tmp_path / "g3_check"
    probe_tmp.mkdir()
    before_reason = mem_gate.isolation_reason(
        probe_tmp, env=dict(os.environ), state_dir=Path.home() / ".omnikit", home=Path.home()
    )
    assert before_reason.startswith("G3:"), before_reason
    monkeypatch.setattr(autoscan_hook, "hint", pause_first_call)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            fa = pool.submit(validate._verify_experimental_runtime_default_off, "A", ROOT, {"autoscan"})
            assert entered[0].wait(8)
            fb = pool.submit(validate._verify_experimental_runtime_default_off, "B", ROOT, {"autoscan"})
            assert entered[1].wait(8)
            proceed[0].set()
            assert fa.result(8) == []
            proceed[1].set()
            assert fb.result(8) == []
        finally:
            for g in proceed:
                g.set()
    monkeypatch.setattr(autoscan_hook, "hint", original_hint)
    after_reason = mem_gate.isolation_reason(
        probe_tmp, env=dict(os.environ), state_dir=Path.home() / ".omnikit", home=Path.home()
    )
    assert mem_gate._temp_roots is original_temp_roots and after_reason == before_reason

    # 5. 非預設狀態目錄若為宿主真實家目錄的直接子目錄（如 ~/custom-state），_home_for_state 不得回傳真家目錄
    fake_real_home = tmp_path / "fake_host_home"
    direct_child_state = fake_real_home / "custom-state"
    direct_child_state.mkdir(parents=True)
    monkeypatch.setattr(kit.homes, "is_real_home", lambda p: kit.homes.canonical(p) == kit.homes.canonical(fake_real_home))
    monkeypatch.setattr(kit.statedir, "state_dir", lambda: fake_real_home / ".omnikit")
    eff = kit._home_for_state(direct_child_state)
    assert eff is not None and not kit.homes.is_real_home(eff), eff
