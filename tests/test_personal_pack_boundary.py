"""PR4 個人擴充包（Personal Pack）分層邊界、清單一致性與 Core-only 隔離回歸測試。"""
from __future__ import annotations

import ast
import importlib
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


def _module_level_imports(path: Path) -> set[str]:
    """掃描模組頂層可執行區塊（含 if/try/try*/with/for/while/match 與動態匯入），忽略函式與類別內部延遲匯入。"""
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    found: set[str] = set()

    def scan_expr_calls(node: ast.AST) -> None:
        for child in ast.walk(node):
            if isinstance(child, ast.Call):
                fn = child.func
                is_dyn = (isinstance(fn, ast.Name) and fn.id == "__import__") or (
                    isinstance(fn, ast.Attribute) and fn.attr == "import_module"
                )
                if is_dyn and child.args and isinstance(child.args[0], ast.Constant) and isinstance(child.args[0].value, str):
                    found.add(child.args[0].value.split(".")[0])

    def walk_stmts(stmts: list[ast.stmt]) -> None:
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, ast.Import):
                found.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    found.add(node.module.split(".")[0])
                else:
                    found.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, (ast.If, ast.While, ast.For, ast.AsyncFor)):
                walk_stmts(node.body)
                walk_stmts(node.orelse)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                walk_stmts(node.body)
            elif isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                walk_stmts(node.body)
                walk_stmts(node.orelse)
                walk_stmts(node.finalbody)
                for h in node.handlers:
                    walk_stmts(h.body)
            elif hasattr(ast, "Match") and isinstance(node, ast.Match):
                for case in node.cases:
                    walk_stmts(case.body)
            else:
                scan_expr_calls(node)

    walk_stmts(tree.body)
    return found


def test_packs_manifest_is_pure_stdlib_leaf():
    local_mods = {p.stem for p in SCRIPTS.glob("*.py")} | {
        p.name for p in SCRIPTS.iterdir() if p.is_dir() and (p / "__init__.py").is_file()
    }
    stdlib = sys.stdlib_module_names | {"__future__"}
    tree = ast.parse((SCRIPTS / "packs_manifest.py").read_text(encoding="utf-8-sig"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            if node.module:
                imported.add(node.module.split(".")[0])
    assert not ((imported & local_mods) - {"packs_manifest"})
    assert not (imported - stdlib)


def test_pack_yaml_matches_packs_manifest_and_all_modules_exist(tmp_path):
    import packs_manifest as pm

    pack_yaml = ROOT / "packs" / "personal" / "pack.yaml"
    assert pack_yaml.is_file()
    parsed = pm.parse_pack_yaml_units(pack_yaml)
    assert parsed == pm.PERSONAL_PACK_UNITS, "packs/personal/pack.yaml 與 packs_manifest.py 單元清單不一致"
    for mod in pm.PERSONAL_PACK_MODULES:
        assert (SCRIPTS / f"{mod}.py").is_file(), f"個人擴充包宣告的模組不存在：{mod}.py"
        assert pm.is_personal_module(mod)
        assert pm.unit_for_module(mod) in pm.PERSONAL_PACK_UNITS
    assert not pm.is_personal_module("doctor")
    assert pm.unit_for_module("doctor") is None

    # 與 PyYAML 完整解析結果 100% 一致
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(pack_yaml.read_text(encoding="utf-8-sig"))
    yaml_units = {k: tuple(v["modules"]) for k, v in doc["units"].items()}
    assert parsed == yaml_units

    # 解析器邊界防護：拒絕 Tab 縮排與重複單元
    bad_tab = tmp_path / "tab.yaml"
    bad_tab.write_text("units:\n\tbad:\n    modules:\n      - x\n", encoding="utf-8")
    with pytest.raises(ValueError):
        pm.parse_pack_yaml_units(bad_tab)

    bad_dup = tmp_path / "dup.yaml"
    bad_dup.write_text("units:\n  u1:\n    modules:\n      - a\n  u1:\n    modules:\n      - b\n", encoding="utf-8")
    with pytest.raises(ValueError):
        pm.parse_pack_yaml_units(bad_dup)


def test_no_core_module_has_top_level_import_of_personal_pack():
    """全域分層棘輪：任何 Core 模組（非 PERSONAL_PACK_MODULES）頂層均不得硬匯入個人擴充模組。"""
    import packs_manifest as pm

    violations: list[str] = []
    for py_file in sorted(SCRIPTS.rglob("*.py")):
        if "__pycache__" in py_file.parts or py_file.stem in pm.PERSONAL_PACK_MODULES:
            continue
        top = _module_level_imports(py_file)
        bad = sorted(top & pm.PERSONAL_PACK_MODULES)
        if bad:
            violations.append(f"{py_file.relative_to(SCRIPTS)}: {bad}")
    assert not violations, f"Core 模組頂層不可硬匯入個人擴充包：{violations}"


def test_try_import_optional_respects_core_only_and_raises_transitive_errors(tmp_path, monkeypatch):
    import extension_probes as ep
    import packs_manifest as pm

    # 1. 以會爆炸的暫存模組證明 OMNIKIT_CORE_ONLY=1 確實「零匯入」（未觸發模組頂層執行）
    bomb = tmp_path / "must_not_import_in_core_only_999.py"
    bomb.write_text('raise RuntimeError("MUST NOT BE IMPORTED IN CORE-ONLY MODE")\n', encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("must_not_import_in_core_only_999", None)
    assert ep.try_import_optional("must_not_import_in_core_only_999", environ={"OMNIKIT_CORE_ONLY": "1"}) is None
    assert ep.try_import_optional("must_not_import_in_core_only_999", environ={"omnikit_core_only": "true"}) is None
    assert "must_not_import_in_core_only_999" not in sys.modules

    # is_core_only 語意在 extension_probes 與 packs_manifest 之間必須完全一致
    for sample in ({"OMNIKIT_CORE_ONLY": "1"}, {"omnikit_core_only": "true"}, {"OMNIKIT_CORE_ONLY": "0"}, {}):
        assert ep.is_core_only(sample) == pm.is_core_only(sample)

    # 2. 非 Core-only 模式下，目標模組內部遞移缺依必須照常拋出 ModuleNotFoundError
    broken = tmp_path / "broken_pack_unit_demo.py"
    broken.write_text("import nonexistent_pack_transitive_dep_999\n", encoding="utf-8")
    with pytest.raises(ModuleNotFoundError) as exc_info:
        ep.try_import_optional("broken_pack_unit_demo", environ={})
    assert exc_info.value.name == "nonexistent_pack_transitive_dep_999"


def test_core_hooks_skip_personal_pack_under_core_only(tmp_path, monkeypatch):
    import done_check
    import extension_probes as ep
    import harness_hooks
    import hook_telemetry
    import session_nudge

    # 追蹤實際呼叫 try_import_optional 的目標與傳入 import_module 的模組名稱
    gated_calls: list[str] = []
    real_tio = ep.try_import_optional

    def spy_tio(name: str, *, environ=None):
        gated_calls.append(name)
        return real_tio(name, environ=environ)

    monkeypatch.setattr(ep, "try_import_optional", spy_tio)

    imported_actual: list[str] = []
    real_imp = importlib.import_module

    def spy_imp(name: str, package=None):
        imported_actual.append(name)
        return real_imp(name, package=package)

    monkeypatch.setattr(importlib, "import_module", spy_imp)

    core_env = {"OMNIKIT_CORE_ONLY": "1", "OMNIKIT_STATE_DIR": str(tmp_path)}
    monkeypatch.setenv("OMNIKIT_CORE_ONLY", "1")
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(tmp_path))

    done_check._capture_papercuts_best_effort({}, core_env, agy=False, event="Stop")
    first_turn_entries = [{"type": "user", "message": {"role": "user", "content": "hi"}}]
    assert session_nudge.account_alerts(first_turn_entries) == []
    assert session_nudge.discovery_alerts(first_turn_entries) == []

    # 端對端驗證 harness_hooks.handle 在 Core-only 下不匯入 anti_rot 且不汙染 hook-errors.jsonl
    harness_hooks.handle(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-core-only",
            "tool_name": "Agent",
            "tool_input": {"prompt": "check"},
            "transcript_path": str(tmp_path / "t.jsonl"),
        },
        env=core_env,
    )
    assert not hook_telemetry.hook_errors_path(core_env).exists(), "Core-only 模式不得寫入 hook-errors.jsonl"
    assert {"papercut", "account_pool", "accounts", "dispatch", "anti_rot"}.issubset(set(gated_calls))
    assert not (set(imported_actual) & {"papercut", "account_pool", "accounts", "dispatch", "anti_rot"})


def test_packs_manifest_cli_json_output():
    import packs_manifest as pm

    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "packs_manifest.py"), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    data = json.loads(proc.stdout)
    assert data["mode"] == "full"
    assert data["core"]["module_count"] > 0 and data["core"]["loc"] > 0
    assert data["personal_pack"]["module_count"] == len(pm.PERSONAL_PACK_MODULES)
    assert data["personal_pack"]["missing_modules"] == []
    assert set(data["personal_pack"]["units"]) == {"dispatch_pool", "t3_multi_instance", "personal_workflow"}

    proc_core = subprocess.run(
        [sys.executable, str(SCRIPTS / "packs_manifest.py"), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "OMNIKIT_CORE_ONLY": "1"},
        check=True,
    )
    assert json.loads(proc_core.stdout)["mode"] == "core-only"
