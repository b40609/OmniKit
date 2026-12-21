"""PR2 架構解耦回歸測試：鎖定零相依底層、熱路徑無 pathlib、遙測遮罩與單向依賴邊界。"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _local_modules() -> set[str]:
    return {p.stem for p in SCRIPTS.glob("*.py")} | {
        p.name for p in SCRIPTS.iterdir() if p.is_dir() and (p / "__init__.py").is_file()
    }


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                mods.add("<relative>")
            if node.module:
                mods.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            fn = node.func
            if (isinstance(fn, ast.Name) and fn.id == "__import__") or (
                isinstance(fn, ast.Attribute) and fn.attr in {"import_module", "run_module"}
            ):
                mods.add("<dynamic_import>")
    return mods


def test_leaf_modules_are_pure_stdlib_with_zero_internal_imports():
    """hook_telemetry.py 與 secret_guard.py 必須是純標準函式庫葉節點，無內部／第三方／動態匯入。"""
    local_modules = _local_modules()
    stdlib = sys.stdlib_module_names | {"__future__"}
    for leaf in ("hook_telemetry", "secret_guard"):
        imported = _imported_modules(SCRIPTS / f"{leaf}.py")
        assert "<relative>" not in imported and "<dynamic_import>" not in imported
        internal = (imported & local_modules) - {leaf}
        assert not internal, f"{leaf}.py 不得匯入內部模組：{sorted(internal)}"
        non_stdlib = imported - stdlib
        assert not non_stdlib, f"{leaf}.py 不得匯入非標準函式庫：{sorted(non_stdlib)}"


def test_hook_telemetry_has_no_top_level_pathlib_import():
    """維持 WP-C 熱路徑零 pathlib 匯入不變量。"""
    tree = ast.parse((SCRIPTS / "hook_telemetry.py").read_text(encoding="utf-8-sig"))
    top: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top.add(node.module.split(".")[0])
    assert "pathlib" not in top


def test_mem_and_guard_modules_do_not_import_harness_hooks():
    """mem*、anti_rot、claim_check 不得反向匯入 harness_hooks；done_check 不得依賴 claim_check。"""
    for mod in ("mem", "mem_notes", "mem_optional", "anti_rot", "claim_check"):
        imported = _imported_modules(SCRIPTS / f"{mod}.py")
        assert "harness_hooks" not in imported, f"{mod}.py 仍反向匯入 harness_hooks"
    assert "claim_check" not in _imported_modules(SCRIPTS / "done_check.py")


def test_backward_compatible_reexports_and_single_source_of_truth():
    """既有測試與外部呼叫端透過 harness_hooks／anti_rot 存取的符號必須維持同一真源。"""
    import anti_rot
    import harness_hooks
    import hook_telemetry
    import secret_guard

    assert harness_hooks.is_secret_path is secret_guard.is_secret_path
    assert harness_hooks.detect_secret_in_output is secret_guard.detect_secret_in_output
    assert harness_hooks.record_hook_error is hook_telemetry.record_hook_error
    assert harness_hooks.hook_errors_path is hook_telemetry.hook_errors_path
    assert anti_rot.detect_leaked_secrets is secret_guard.detect_leaked_secrets
    assert "scanner" in secret_guard._LazyPattern._ATTRS

    assert secret_guard.is_secret_path(".env")
    assert not secret_guard.is_secret_path(".env.example")
    assert secret_guard.detect_secret_in_output("AKIA" + "IOSFODNN7REALKEY")
    assert not secret_guard.detect_secret_in_output("AKIA" + "0000000000000000")


def test_hook_telemetry_redacts_long_tokens_and_enforces_max_bytes(tmp_path):
    """record_hook_error 必須遮罩 >=24 字長字串並在超過 HOOK_ERRORS_MAX_BYTES 後停止追加。"""
    import hook_telemetry as ht

    env = {"OMNIKIT_STATE_DIR": str(tmp_path)}
    secret = "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
    ht.record_hook_error("test_hook", RuntimeError(f"boom with {secret}"), env=env)

    log_path = ht.hook_errors_path(env)
    assert log_path.is_file()
    row = json.loads(log_path.read_text(encoding="utf-8").strip())
    assert row["hook"] == "test_hook"
    assert secret not in row["msg"]
    assert "<redacted>" in row["msg"]

    # 超過上限後不再寫入
    log_path.write_bytes(b"x" * (ht.HOOK_ERRORS_MAX_BYTES + 10))
    before = log_path.stat().st_size
    ht.record_hook_error("test_hook", RuntimeError("should not append"), env=env)
    assert log_path.stat().st_size == before
