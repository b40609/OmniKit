"""PR3 外掛探針解耦與防假綠燈回歸測試。"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _module_level_imports(path: Path) -> set[str]:
    """掃描模組頂層可執行區塊（含 try/if/with）的匯入，忽略函式與類別內部延遲匯入。"""
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    found: set[str] = set()

    def walk_stmts(stmts: list[ast.stmt]) -> None:
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, ast.Import):
                found.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module.split(".")[0])
            elif isinstance(node, ast.If):
                walk_stmts(node.body)
                walk_stmts(node.orelse)
            elif isinstance(node, ast.Try):
                walk_stmts(node.body)
                walk_stmts(node.orelse)
                walk_stmts(node.finalbody)
                for h in node.handlers:
                    walk_stmts(h.body)
            elif isinstance(node, (ast.With, ast.For)):
                walk_stmts(node.body)

    walk_stmts(tree.body)
    return found


def test_extension_probes_is_pure_stdlib_leaf():
    local_mods = {p.stem for p in SCRIPTS.glob("*.py")} | {
        p.name for p in SCRIPTS.iterdir() if p.is_dir() and (p / "__init__.py").is_file()
    }
    stdlib = sys.stdlib_module_names | {"__future__"}
    tree = ast.parse((SCRIPTS / "extension_probes.py").read_text(encoding="utf-8-sig"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            if node.module:
                imported.add(node.module.split(".")[0])
    assert not ((imported & local_mods) - {"extension_probes"})
    assert not (imported - stdlib)


@pytest.mark.parametrize("script_name", ["doctor.py", "validate.py"])
def test_core_scripts_have_no_top_level_personal_pack_imports(script_name: str):
    forbidden = {"t3_privacy", "codex_app_paths", "warroom_hook", "papercut", "accounts", "dispatch", "anti_rot"}
    top_imports = _module_level_imports(SCRIPTS / script_name)
    assert not (top_imports & forbidden), f"{script_name} 頂層不得硬匯入個人擴充模組：{sorted(top_imports & forbidden)}"


def test_try_import_distinguishes_absent_module_from_transitive_broken_dep(tmp_path, monkeypatch):
    import extension_probes as ep

    # 1. 目標模組本身缺席 -> 回傳 None
    assert ep.try_import("nonexistent_omnikit_ext_xyz_999") is None

    # 2. 目標模組存在但內部相依缺席 -> 必須照常拋出 ModuleNotFoundError（不得靜默假綠燈）
    broken = tmp_path / "broken_ext_probe_demo.py"
    broken.write_text("import nonexistent_transitive_dep_xyz_999\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ModuleNotFoundError) as exc_info:
        ep.try_import("broken_ext_probe_demo")
    assert exc_info.value.name == "nonexistent_transitive_dep_xyz_999"

    # 3. ProbeRegistry.run_all 遇到遞移 ModuleNotFoundError 也必須回報 unknown，不可靜默吞掉
    reg = ep.ProbeRegistry()
    reg.register("broken_transitive", lambda _ctx: ep.try_import("broken_ext_probe_demo") or [])
    rows = reg.run_all({}, environ={})
    assert len(rows) == 1
    assert rows[0]["status"] == "unknown"
    assert "ModuleNotFoundError" in rows[0]["detail"]


def test_probe_registry_core_only_case_insensitivity_and_in_place_replace():
    import extension_probes as ep

    assert ep.is_core_only({"OMNIKIT_CORE_ONLY": "1"})
    assert ep.is_core_only({"OMNIKIT_CORE_ONLY": "true"})
    assert ep.is_core_only({"omnikit_core_only": "1"})  # Windows 大小寫一致
    assert not ep.is_core_only({"OMNIKIT_CORE_ONLY": "0"})
    assert not ep.is_core_only({"OMNIKIT_CORE_ONLY": ""})

    reg = ep.ProbeRegistry()
    reg.register("first", lambda _ctx: [{"area": "擴充", "agent": "", "item": "a", "status": "ok", "detail": ""}])
    reg.register("second", lambda _ctx: (_ for _ in ()).throw(RuntimeError("boom")))
    # 原地替換應維持順序不變
    reg.register("first", lambda _ctx: [{"area": "擴充", "agent": "", "item": "a2", "status": "ok", "detail": ""}])
    assert reg.names() == ["first", "second"]

    assert reg.run_all({}, environ={"OMNIKIT_CORE_ONLY": "1"}) == []
    rows = reg.run_all({}, environ={})
    assert len(rows) == 2
    assert rows[0]["item"] == "a2"
    assert rows[1]["status"] == "unknown" and "RuntimeError" in rows[1]["detail"]


def test_validate_check_dispatch_requires_core_only_flag_when_policy_present(monkeypatch):
    import validate

    monkeypatch.setitem(sys.modules, "dispatch", None)
    monkeypatch.delenv("OMNIKIT_CORE_ONLY", raising=False)
    errs = validate.check_dispatch(ROOT / "data")
    assert errs, "非 Core-only 模式且存在 dispatch-policy.md 時，缺少 dispatch.py 不得靜默綠燈"

    monkeypatch.setenv("OMNIKIT_CORE_ONLY", "1")
    assert validate.check_dispatch(ROOT / "data") == []


def test_doctor_collect_succeeds_when_personal_pack_modules_missing(tmp_path, monkeypatch):
    import doctor
    import sync

    home = tmp_path / "home"
    for d in (".claude", ".codex", ".gemini"):
        (home / d).mkdir(parents=True)
    state = tmp_path / "state"
    env = sync.Env(repo=ROOT, home=home, state=state)
    sync.run_sync(env)

    # 模擬所有個人擴充模組皆不存在
    for mod in ("t3_privacy", "codex_app_paths", "warroom_hook", "papercut", "accounts", "dispatch", "anti_rot"):
        monkeypatch.setitem(sys.modules, mod, None)

    rows = doctor.collect(env, environ={})
    assert rows, "Core 探針必須照常回傳結果"
    assert any(r["area"] == "規則" for r in rows)
    assert any(r["area"] == "記憶" or "記憶" in r["area"] for r in rows)
    assert not any(r["status"] == "unknown" for r in rows), f"不應出現非預期 unknown 列：{[r for r in rows if r['status'] == 'unknown']}"

    # Core-only 模式也應正常運行、無 fail/unknown、且不產出個人探針列
    core_rows = doctor.collect(env, environ={"OMNIKIT_CORE_ONLY": "1"})
    assert core_rows
    assert not any(r["status"] in ("fail", "unknown") for r in core_rows), f"Core-only 模式出現異常列：{[r for r in core_rows if r['status'] in ('fail', 'unknown')]}"
    assert not any(r["area"] in ("T3 健康", "戰情台") for r in core_rows)
