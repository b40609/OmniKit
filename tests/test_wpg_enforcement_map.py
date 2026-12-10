"""v1.1 WP-G（pstack P1／C2）：共用常駐規則對執行者表 data/rules/enforcement.yaml 的確定性檢查。

正例鎖正式表全覆蓋；反例以 tmp_path 複製最小 repo 後逐項突變，證明每條新守門規則真的會抓到違規。
全程不寫真家目錄、不改正式檔案；常駐規則位元組 0 B 增量。
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "engine" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import profiles
import validate

ENF_REL = "data/rules/enforcement.yaml"


def _canonical_doc() -> dict:
    return yaml.safe_load((ROOT / ENF_REL).read_text(encoding="utf-8"))


def test_canonical_enforcement_map_covers_every_shared_resident_clause() -> None:
    errors, stats = validate.check_enforcement(ROOT / "data")
    assert errors == [], errors
    expected = sum(len(validate._rule_clauses(ROOT / "data" / "rules" / n)) for n in profiles.SHARED_RULES)
    assert stats["clause_count"] == expected == stats["row_count"]
    assert set(stats["kinds"]) <= set(validate.ENFORCER_KINDS)
    doc = _canonical_doc()
    assert doc["scope"] == [f"data/rules/{n}" for n in profiles.SHARED_RULES]
    # 0 B 常駐：對執行者表不在 profiles 編譯的共用規則內，也不在 wiring_audit 的常駐規則清單
    assert "enforcement.yaml" not in profiles.SHARED_RULES
    import wiring_audit

    assert ENF_REL not in wiring_audit.RESIDENT_RULE_FILES
    # 已有 hook 的補丁都要在表上列出同一支 hook
    rows = {r["id"]: r for r in doc["clauses"]}
    assert rows["baseline-post-compaction-reread"]["patch_id"] == "post-compaction-source-reverify"
    assert any(e.get("path") == "engine/scripts/anti_rot.py" for e in rows["baseline-post-compaction-reread"]["enforced_by"])


def test_validate_governance_runs_enforcement_check() -> None:
    assert "check_enforcement(data)" in (SCRIPTS_DIR / "validate.py").read_text(encoding="utf-8")


def _mini_repo(tmp_path: Path, doc: dict | None = None) -> Path:
    """複製表上用到的規則檔、補丁表與執行者檔到 tmp repo，回傳 data 目錄。"""
    repo = tmp_path / "repo"
    doc = _canonical_doc() if doc is None else doc
    rels = {ENF_REL, "data/rules/patches.yaml", *doc["scope"], *doc["hook_registries"]}
    for row in _canonical_doc()["clauses"]:
        for ent in row["enforced_by"]:
            if ent.get("path"):
                rels.add(ent["path"].partition("::")[0])
    for rel in rels:
        src = ROOT / rel
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    (repo / ENF_REL).write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return repo / "data"


def _row(doc: dict, cid: str) -> dict:
    return next(r for r in doc["clauses"] if r["id"] == cid)


def test_mini_repo_baseline_is_clean(tmp_path: Path) -> None:
    errors, stats = validate.check_enforcement(_mini_repo(tmp_path))
    assert errors == [], errors
    assert stats["row_count"] == len(_canonical_doc()["clauses"])


def test_new_resident_clause_without_row_is_blocked(tmp_path: Path) -> None:
    data = _mini_repo(tmp_path)
    md = data / "rules" / "baseline.md"
    md.write_text(md.read_text(encoding="utf-8") + "- 新規則：測試用條款。\n", encoding="utf-8")
    errors, _ = validate.check_enforcement(data)
    assert any("data/rules/baseline.md:" in e and "沒有對執行者列" in e and "新規則" in e for e in errors), errors


def test_removed_row_and_stale_match_are_blocked(tmp_path: Path) -> None:
    doc = _canonical_doc()
    doc["clauses"] = [r for r in doc["clauses"] if r["id"] != "baseline-no-unknown-downloads"]
    _row(doc, "dispatch-project-rules-override")["match"] = "這句已經被改寫掉了"
    errors, _ = validate.check_enforcement(_mini_repo(tmp_path, doc))
    assert any("不執行來路不明的下載檔" in e and "沒有對執行者列" in e for e in errors), errors
    assert any("dispatch-project-rules-override" in e and "找不到對應條款" in e for e in errors), errors


def test_ambiguous_match_and_duplicate_owner_are_blocked(tmp_path: Path) -> None:
    doc = _canonical_doc()
    _row(doc, "baseline-route-mobile-web")["match"] = "omnikit-"
    dup = dict(_row(doc, "baseline-route-verify"))
    dup["id"] = "baseline-route-verify-dup"
    doc["clauses"].append(dup)
    errors, _ = validate.check_enforcement(_mini_repo(tmp_path, doc))
    assert any("baseline-route-mobile-web" in e and "命中多條" in e for e in errors), errors
    assert any("被多列重複登記" in e and "baseline-route-verify-dup" in e for e in errors), errors


def test_missing_files_symbols_and_unregistered_hooks_are_blocked(tmp_path: Path) -> None:
    doc = _canonical_doc()
    _row(doc, "baseline-confirm-destructive")["enforced_by"][0]["path"] = "engine/scripts/no_such_hook.py"
    _row(doc, "baseline-rule-version")["enforced_by"][0]["path"] = "engine/scripts/wiring_audit.py::no_such_fn"
    _row(doc, "dispatch-readonly-fs-guard")["enforced_by"][0]["kind"] = "hook"  # fs_guard 沒被任何 harness 註冊
    _row(doc, "baseline-no-untested-pass")["enforced_by"][1]["path"] = "engine/scripts/done_check.py"  # test 不在 tests/
    errors, _ = validate.check_enforcement(_mini_repo(tmp_path, doc))
    assert any("baseline-confirm-destructive" in e and "不存在的檔案" in e for e in errors), errors
    assert any("baseline-rule-version" in e and "找不到符號「no_such_fn」" in e for e in errors), errors
    assert any("dispatch-readonly-fs-guard" in e and "未出現在任何 hook_registries" in e for e in errors), errors
    assert any("baseline-no-untested-pass" in e and "tests/test_*.py" in e for e in errors), errors


def test_coverage_kind_consistency_is_enforced(tmp_path: Path) -> None:
    doc = _canonical_doc()
    _row(doc, "baseline-confirm-outbound")["enforced_by"] = [{"kind": "hook", "path": "engine/scripts/harness_hooks.py"}]
    _row(doc, "baseline-no-unknown-downloads")["reason"] = "  "
    _row(doc, "baseline-route-handoff")["enforced_by"] = [{"kind": "test", "path": "tests/test_done_check.py"}]
    _row(doc, "baseline-secrets")["enforced_by"].append({"kind": "none"})
    _row(doc, "dispatch-project-rules-override")["enforced_by"] = [{"kind": "none", "path": "engine/scripts/sync.py"}]
    errors, _ = validate.check_enforcement(_mini_repo(tmp_path, doc))
    assert any("baseline-confirm-outbound" in e and "只能配單一 kind: none" in e for e in errors), errors
    assert any("baseline-no-unknown-downloads" in e and "必須寫 reason" in e for e in errors), errors
    assert any("baseline-route-handoff" in e and "至少要有一個 hook 或 script" in e for e in errors), errors
    assert any("baseline-secrets" in e and "不可再列 kind: none" in e for e in errors), errors
    assert any("dispatch-project-rules-override" in e and "kind none 不可帶 path" in e for e in errors), errors


def test_patch_hook_and_scope_drift_are_blocked(tmp_path: Path) -> None:
    doc = _canonical_doc()
    row = _row(doc, "baseline-post-compaction-reread")
    row["enforced_by"] = [e for e in row["enforced_by"] if e.get("path") != "engine/scripts/anti_rot.py"]
    row["enforced_by"].append({"kind": "script", "path": "engine/scripts/thread_triage.py"})
    _row(doc, "baseline-route-research")["patch_id"] = "no-such-patch"
    doc["scope"] = ["data/rules/baseline.md"]
    errors, _ = validate.check_enforcement(_mini_repo(tmp_path, doc))
    assert any("post-compaction-source-reverify" in e and "has_hook" in e for e in errors), errors
    assert any("no-such-patch" in e for e in errors), errors
    assert any("scope 缺少共用常駐規則檔「data/rules/dispatch.md」" in e for e in errors), errors


@pytest.mark.parametrize("bad", [{"kind": "lint", "path": "x"}, {"kind": "hook", "path": "x", "extra": 1}])
def test_schema_rejects_unknown_kind_and_fields(tmp_path: Path, bad: dict) -> None:
    doc = _canonical_doc()
    _row(doc, "baseline-route-verify")["enforced_by"] = [bad]
    errors, stats = validate.check_enforcement(_mini_repo(tmp_path, doc))
    assert errors and stats == {}, errors


def test_canonical_repo_requires_enforcement_map(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # 非正式 repo 沒有對執行者表：略過（舊 checkout 與測試沙盒不誤殺）
    empty = tmp_path / "data"
    empty.mkdir()
    assert validate.check_enforcement(empty) == ([], {})
    # 正式 repo 缺表：紅燈
    monkeypatch.setattr(validate, "ROOT", tmp_path)
    errors, _ = validate.check_enforcement(empty)
    assert any("找不到共用常駐規則對執行者表" in e for e in errors), errors


def test_ast_symbol_hook_boundary_and_bidirectional_patch_sync(tmp_path: Path) -> None:
    # 1. AST 符號解析：多行字串與註解裡的假定義不可瞞過 _symbol_defined
    fake_src = '"""\ndef fake_in_doc():\n    pass\nFAKE_CONST = 1\n"""\n# def fake_in_comment(): pass\nclass T:\n    def test_real_method(self):\n        pass\n'
    assert not validate._symbol_defined(fake_src, "fake_in_doc")
    assert not validate._symbol_defined(fake_src, "FAKE_CONST")
    assert not validate._symbol_defined(fake_src, "fake_in_comment")
    assert validate._symbol_defined(fake_src, "test_real_method")
    assert validate._symbol_defined(fake_src, "T.test_real_method")

    # 2. hook 檔名邊界（hooks.py 不可子字串誤配 codex_hooks.py）、has_hook 必須為 kind: hook、共用補丁漏登 patch_id 必擋
    doc = _canonical_doc()
    _row(doc, "baseline-post-compaction-reread")["enforced_by"][0]["kind"] = "script"  # 降格成 script
    del _row(doc, "baseline-route-research")["patch_id"]  # 共用規則補丁漏登 patch_id
    data = _mini_repo(tmp_path, doc)
    short_hook = data.parent / "engine" / "scripts" / "hooks.py"
    short_hook.write_text("# dummy\n", encoding="utf-8")
    doc2 = yaml.safe_load((data / "rules" / "enforcement.yaml").read_text(encoding="utf-8"))
    _row(doc2, "dispatch-brief-first")["enforced_by"].append({"kind": "hook", "path": "engine/scripts/hooks.py"})
    (data / "rules" / "enforcement.yaml").write_text(
        yaml.safe_dump(doc2, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    errors, _ = validate.check_enforcement(data)
    assert any("post-compaction-source-reverify" in e and "kind: hook" in e for e in errors), errors
    assert any("saturation-research-before-conclusion" in e and "未在任何條款列登記" in e for e in errors), errors
    assert any("engine/scripts/hooks.py" in e and "未出現在任何 hook_registries" in e for e in errors), errors


def test_r1_patch_file_mismatch_and_comment_only_hook_registries_are_blocked(tmp_path: Path) -> None:
    # 1. 把 baseline.md 的補丁錯綁到 dispatch.md 條款：必須報錯阻斷
    doc = _canonical_doc()
    pid = _row(doc, "baseline-route-research").pop("patch_id")
    _row(doc, "dispatch-project-rules-override")["patch_id"] = pid
    errs_patch, _ = validate.check_enforcement(_mini_repo(tmp_path / "m1", doc))
    assert any(pid in e and "屬於「data/rules/baseline.md」" in e for e in errs_patch), errs_patch

    # 2. 註冊來源只剩註解或空 JSON（未在 HOOKS/EVENTS/command 實際掛載）：所有 hook 必須報未註冊
    data = _mini_repo(tmp_path / "m2")
    names = {
        Path(e["path"].partition("::")[0]).name
        for row in _canonical_doc()["clauses"]
        for e in row["enforced_by"]
        if e["kind"] == "hook"
    }
    for reg in _canonical_doc()["hook_registries"]:
        target = data.parent / reg
        if target.suffix == ".json":
            target.write_text("{}\n", encoding="utf-8")
        else:
            target.write_text("\n".join("# " + name for name in sorted(names)) + "\n", encoding="utf-8")
    errs_reg, _ = validate.check_enforcement(data)
    assert any("未出現在任何 hook_registries" in e for e in errs_reg), errs_reg
