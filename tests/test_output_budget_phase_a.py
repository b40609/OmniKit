"""輸出預算（Output Budget）Phase A 隔離測試：
1. Arm C 規則落地（baseline.md / dispatch.md / enforcement.yaml / omnikit-handoff / omnikit-verify）與常駐位元組棘輪守門；
2. Claude Code 原生 outputStyle: "Concise" 同步、精準擁有權、開關控制與不覆蓋使用者自訂；
3. Codex 原生頂層 model_verbosity = "low" 安全 TOML 編輯、語意驗證、T3 shadow 安全與不覆蓋使用者自訂；
4. Antigravity 嚴守一手查證結果（不硬寫未查證 CLI/視覺 verbosity，透過編譯規則 ~/.gemini/AGENTS.md 生效）；
5. 三家端到端同步、--check 唯讀對帳與 disconnect 乾淨還原（全程 homes.isolated_environ，零觸碰真家目錄）。
"""
from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import claude_allow
import homes
import kit
import sync
import validate


def _seed_mini_repo(repo: Path) -> None:
    (repo / "data" / "rules").mkdir(parents=True, exist_ok=True)
    for fn in ("baseline.md", "dispatch.md"):
        (repo / "data" / "rules" / fn).write_text(
            (ROOT / "data" / "rules" / fn).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    (repo / "data" / "profiles" / "default").mkdir(parents=True, exist_ok=True)
    for fn in ("AGENTS.md", "onboarding.md"):
        src = ROOT / "data" / "profiles" / "default" / fn
        if src.is_file():
            (repo / "data" / "profiles" / "default" / fn).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    (repo / "data" / "harness").mkdir(parents=True, exist_ok=True)
    for fn in ("claude-allow.txt", "claude-allow-retired.txt", "claude-deny.txt", "claude-deny-retired.txt"):
        (repo / "data" / "harness" / fn).write_text("", encoding="utf-8")
    (repo / "data" / "mcp").mkdir(parents=True, exist_ok=True)
    (repo / "data" / "mcp" / "servers.yaml").write_text("servers: {}\n", encoding="utf-8")
    (repo / "data" / "omnikit.yaml").write_text("marketplace: omnikit-example\n", encoding="utf-8")
    sk = repo / "engine" / "skills" / "omnikit-handoff"
    sk.mkdir(parents=True, exist_ok=True)
    (sk / "SKILL.md").write_text("---\nname: omnikit-handoff\ndescription: handoff\n---\n", encoding="utf-8")


def test_baseline_output_budget_rules_and_budget_ratchet() -> None:
    baseline = (ROOT / "data" / "rules" / "baseline.md").read_text(encoding="utf-8")
    handoff = (ROOT / "engine" / "skills" / "omnikit-handoff" / "SKILL.md").read_text(encoding="utf-8")
    verify = (ROOT / "engine" / "skills" / "omnikit-verify" / "SKILL.md").read_text(encoding="utf-8")

    # Arm C 核心硬規格落地且消除 3 行 vs 1 行座標互打
    for token in (
        "輸出預算",
        "<= 12",
        "要決定放第 1 行",
        "禁反引號",
        "1 步撤回口",
        "<= 3",
        "已驗/結果/未驗",
        "禁 5 欄大表",
        "主線收尾 1 行座標",
    ):
        assert token in baseline, f"baseline.md 缺少 Arm C 條款：{token}"
    assert "主線收尾附 3 行" not in baseline
    assert "3 行大局座標" not in handoff and "1 行進度座標" in handoff
    assert "3 行大局座標" not in verify and "1 行進度座標" in verify and "3 行精簡驗證" in verify

    # 嚴守 budget.yaml 常駐位元組上限（共用 <= 3,050、個人 <= 2,900、Codex <= 5,800）
    b_errs, stats = validate.check_budget(ROOT / "data", ROOT / "engine" / "skills")
    assert b_errs == [], b_errs
    assert stats["shared_bytes"] <= 3050
    assert stats["max_personal_bytes"] <= 2900
    assert stats["max_codex_bytes"] <= 5800

    # enforcement.yaml 全覆蓋含 baseline-output-budget
    e_errs, _ = validate.check_enforcement(ROOT / "data")
    assert e_errs == [], e_errs


def test_kit_output_budget_config_and_env_overrides(tmp_path: Path) -> None:
    state = tmp_path / "state"
    env = homes.isolated_environ(tmp_path / "home")
    for k in ("OMNIKIT_NATIVE_CONCISE", "OMNIKIT_CLAUDE_OUTPUT_STYLE", "OMNIKIT_CODEX_MODEL_VERBOSITY", "OMNIKIT_OUTPUT_BUDGET"):
        env.pop(k, None)

    default_cfg = kit.output_budget_settings(state, environ=env)
    assert default_cfg == {
        "native_concise": True,
        "claude_output_style": "Concise",
        "codex_model_verbosity": "low",
        "mode": "log",
    }
    assert not (state / "kit.yaml").exists()  # 純讀取零寫入

    # 局部 patch 合併且非法 Codex verbosity 必正規化為 None（絕不寫壞 config.toml）
    kit.patch(state, profile_patch={"output_budget": {"codex_model_verbosity": "ultra_invalid"}})
    cfg_invalid = kit.output_budget_settings(state, environ=env)
    assert cfg_invalid["claude_output_style"] == "Concise"
    assert cfg_invalid["codex_model_verbosity"] is None

    # 總開關關閉時同時停用 Claude / Codex 原生同步
    kit.patch(state, profile_patch={"output_budget": {"native_concise": False, "codex_model_verbosity": "low"}})
    cfg_off = kit.output_budget_settings(state, environ=env)
    assert cfg_off["native_concise"] is False
    assert cfg_off["claude_output_style"] is None
    assert cfg_off["codex_model_verbosity"] is None

    # 環境變數覆寫（含大小寫保留）
    cfg_env = kit.output_budget_settings(
        state,
        environ={**env, "OMNIKIT_NATIVE_CONCISE": "1", "OMNIKIT_CLAUDE_OUTPUT_STYLE": "Concise", "OMNIKIT_CODEX_MODEL_VERBOSITY": "MEDIUM"},
    )
    assert cfg_env["native_concise"] is True
    assert cfg_env["claude_output_style"] == "Concise"
    assert cfg_env["codex_model_verbosity"] == "medium"


def test_claude_output_style_sync_ownership_and_custom_preservation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    state = tmp_path / "state"
    record = state / "install-record.json"
    primary = home / ".claude" / "settings.json"
    extra_custom = home / ".claude-cl_a" / "settings.json"
    extra_pre_concise = home / ".claude-cl_b" / "settings.json"
    extra_corrupt = home / ".claude-cl_c" / "settings.json"
    for p in (primary, extra_custom, extra_pre_concise, extra_corrupt):
        p.parent.mkdir(parents=True, exist_ok=True)

    primary.write_text(json.dumps({"model": "claude-opus-5-5"}), encoding="utf-8")
    extra_custom.write_text(json.dumps({"outputStyle": "Explanatory"}), encoding="utf-8")
    extra_pre_concise.write_text(json.dumps({"outputStyle": "Concise"}), encoding="utf-8")
    extra_corrupt.write_text("{broken json", encoding="utf-8")

    targets = [primary, extra_custom, extra_pre_concise, extra_corrupt]
    # check_only 純唯讀回報差異不寫檔
    chk = claude_allow.apply_output_styles(targets, record, "Concise", check_only=True)
    assert any("Concise" in d and str(primary) in d for d in chk)
    assert any("不是合法 JSON" in d for d in chk)
    assert "outputStyle" not in claude_allow.load(primary)
    assert not record.exists()

    # 實際套用：僅主目錄寫入 Concise；使用者既有 Explanatory 絕不覆蓋；原本自己就有 Concise 不搶擁有權
    diffs = claude_allow.apply_output_styles(targets, record, "Concise", check_only=False)
    assert any("Concise" in d for d in diffs)
    assert claude_allow.load(primary)["outputStyle"] == "Concise"
    assert claude_allow.load(extra_custom)["outputStyle"] == "Explanatory"
    assert claude_allow.load(extra_pre_concise)["outputStyle"] == "Concise"
    assert extra_corrupt.read_text(encoding="utf-8") == "{broken json"

    rec_doc = claude_allow.load(record)
    assert rec_doc.get("claude_output_style") == "Concise"
    assert str(extra_pre_concise) not in (rec_doc.get("claude_extra") or {})

    # 事後使用者手改主目錄為 Learning：再次同步不覆蓋並釋放擁有權
    doc_p = claude_allow.load(primary)
    doc_p["outputStyle"] = "Learning"
    claude_allow.save(primary, doc_p)
    assert claude_allow.apply_output_styles([primary], record, "Concise", check_only=False) == []
    assert claude_allow.load(primary)["outputStyle"] == "Learning"
    assert "claude_output_style" not in claude_allow.load(record)

    # 新目錄由 OmniKit 寫入後關閉開關：乾淨移除；使用者原本自己的 Concise 絕不誤刪
    extra_new = home / ".claude-cl_d" / "settings.json"
    extra_new.parent.mkdir(parents=True, exist_ok=True)
    extra_new.write_text(json.dumps({"model": "m"}), encoding="utf-8")
    claude_allow.apply_output_styles([primary, extra_new, extra_pre_concise], record, "Concise", check_only=False)
    assert claude_allow.load(extra_new)["outputStyle"] == "Concise"

    off_diffs = claude_allow.apply_output_styles([primary, extra_new, extra_pre_concise], record, None, check_only=False)
    assert any("移除" in d and str(extra_new) in d for d in off_diffs)
    assert claude_allow.load(extra_new) == {"model": "m"}
    assert claude_allow.load(extra_pre_concise)["outputStyle"] == "Concise"
    assert claude_allow.load(primary)["outputStyle"] == "Learning"


def test_codex_top_level_toml_editor_edge_cases() -> None:
    # 1. 空檔寫入與移除
    out_empty = sync.set_codex_top_level_key_toml("", "model_verbosity", "low")
    assert tomllib.loads(out_empty) == {"model_verbosity": "low"}
    assert sync.set_codex_top_level_key_toml(out_empty, "model_verbosity", None) == ""

    # 2. 開頭即 table：必須插在第一個 table 之前（位於頂層，不進入 table）
    src_tbl = '[mcp_servers.devtools]\ncommand = "cmd"\nargs = []\n'
    out_tbl = sync.set_codex_top_level_key_toml(src_tbl, "model_verbosity", "low")
    doc_tbl = tomllib.loads(out_tbl)
    assert doc_tbl["model_verbosity"] == "low"
    assert "model_verbosity" not in doc_tbl["mcp_servers"]["devtools"]

    # 3. 子表同名鍵與多行字串內假 header／假鍵名絕不誤改
    src_complex = (
        'note = """\n'
        '[not_a_table]\n'
        'model_verbosity = "fake"\n'
        '"""\n'
        "'model_verbosity' = \"\"\"\n"
        "medium\n"
        "\"\"\"\n\n"
        '[profiles.work]\n'
        'model_verbosity = "high"\n'
    )
    out_upd = sync.set_codex_top_level_key_toml(src_complex, "model_verbosity", "low")
    doc_upd = tomllib.loads(out_upd)
    assert doc_upd["model_verbosity"] == "low"
    assert doc_upd["profiles"]["work"]["model_verbosity"] == "high"
    assert 'model_verbosity = "fake"' in doc_upd["note"]

    out_rm = sync.set_codex_top_level_key_toml(out_upd, "model_verbosity", None)
    doc_rm = tomllib.loads(out_rm)
    assert "model_verbosity" not in doc_rm
    assert doc_rm["profiles"]["work"]["model_verbosity"] == "high"
    assert "[not_a_table]" in doc_rm["note"]


def test_codex_model_verbosity_sync_shadow_safety_and_custom_preservation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    state = tmp_path / "state"
    record = state / "install-record.json"
    c_main = home / ".codex"
    c_custom = home / ".codex-cx_a"
    c_shadow = home / ".codex-cx_shadow"
    c_bad = home / ".codex-cx_bad"
    for d in (c_main, c_custom, c_shadow, c_bad):
        d.mkdir(parents=True, exist_ok=True)

    (c_main / "config.toml").write_text('[mcp_servers.demo]\ncommand = "echo"\n', encoding="utf-8")
    (c_custom / "config.toml").write_text('model_verbosity = "high"\n', encoding="utf-8")
    (c_shadow / "config.toml").write_text('[features]\nhooks = true\n', encoding="utf-8")
    (c_bad / "config.toml").write_text('[broken toml\n', encoding="utf-8")

    # check_only 純唯讀
    chk = sync.sync_codex_model_verbosity([c_main, c_custom, c_shadow, c_bad], record, "low", check_only=True)
    assert any(str(c_main / "config.toml") in d for d in chk)
    assert any("TOML 語法錯誤" in d for d in chk)
    assert not record.exists()

    # 實際套用（零 CLI 呼叫，不新增 shadow 頂層檔案）
    before_shadow = {p.name for p in c_shadow.iterdir()}
    sync.sync_codex_model_verbosity([c_main, c_custom, c_shadow, c_bad], record, "low", check_only=False)
    assert {p.name for p in c_shadow.iterdir()} == before_shadow
    assert tomllib.loads((c_main / "config.toml").read_text(encoding="utf-8"))["model_verbosity"] == "low"
    assert tomllib.loads((c_shadow / "config.toml").read_text(encoding="utf-8"))["model_verbosity"] == "low"
    assert tomllib.loads((c_custom / "config.toml").read_text(encoding="utf-8"))["model_verbosity"] == "high"
    assert (c_bad / "config.toml").read_text(encoding="utf-8") == "[broken toml\n"

    # 使用者事後手改 c_main 為 medium -> 不覆蓋且關閉時不誤刪
    (c_main / "config.toml").write_text(
        sync.set_codex_top_level_key_toml((c_main / "config.toml").read_text(encoding="utf-8"), "model_verbosity", "medium"),
        encoding="utf-8",
    )
    assert sync.sync_codex_model_verbosity([c_main], record, "low", check_only=False) == []
    assert tomllib.loads((c_main / "config.toml").read_text(encoding="utf-8"))["model_verbosity"] == "medium"

    # 關閉開關：僅移除 c_shadow（仍由 OmniKit 納管），保留 c_main 與 c_custom
    sync.sync_codex_model_verbosity([c_main, c_custom, c_shadow], record, None, check_only=False)
    assert "model_verbosity" not in tomllib.loads((c_shadow / "config.toml").read_text(encoding="utf-8"))
    assert tomllib.loads((c_main / "config.toml").read_text(encoding="utf-8"))["model_verbosity"] == "medium"
    assert tomllib.loads((c_custom / "config.toml").read_text(encoding="utf-8"))["model_verbosity"] == "high"


def test_three_agent_end_to_end_sync_and_disconnect_with_isolated_environ(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    state = home / ".omnikit"
    _seed_mini_repo(repo)
    for d in (home / ".claude", home / ".codex", home / ".gemini" / "config"):
        d.mkdir(parents=True, exist_ok=True)
    iso_env = homes.isolated_environ(home)
    iso_env["OMNIKIT_STATE_DIR"] = str(state)
    for k in ("OMNIKIT_NATIVE_CONCISE", "OMNIKIT_CLAUDE_OUTPUT_STYLE", "OMNIKIT_CODEX_MODEL_VERBOSITY", "OMNIKIT_OUTPUT_BUDGET"):
        iso_env.pop(k, None)

    installed_plugins: dict[str, dict] = {}

    def fake_runner(cmd: list[str], env_map: dict[str, str]):
        cdir = env_map.get("CLAUDE_CONFIG_DIR") or str(home / ".claude")
        if cmd[0] == "claude":
            if cmd[1:4] == ["plugin", "list", "--json"]:
                return 0, json.dumps([installed_plugins[cdir]] if cdir in installed_plugins else []), ""
            if cmd[1:3] == ["plugin", "install"]:
                mp_dir = Path(cmd[cmd.index("--marketplace") + 1])
                pjson = json.loads((mp_dir / "plugins" / "omnikit" / ".claude-plugin" / "plugin.json").read_text("utf-8"))
                installed_plugins[cdir] = {
                    "id": sync.PLUGIN_ID,
                    "version": pjson["version"],
                    "enabled": True,
                    "readFromFolder": str(mp_dir / "plugins" / "omnikit"),
                }
                return 0, '{"outcome":"ok"}', ""
        if cmd[0] == "codex" and cmd[1:3] == ["mcp", "list"]:
            return 0, "[]", ""
        return 0, "", ""

    env = sync.Env(
        home=home,
        repo=repo,
        state=state,
        which=lambda n: n if n in ("claude", "codex", "agy") else None,
        runner=fake_runner,
        environ=iso_env,
    )

    rc, _ = sync.run_sync(
        env,
        profile="default",
        agents_override=["claude-code", "codex", "antigravity"],
        take_over=True,
    )
    assert rc == 0

    # Claude：outputStyle=Concise 且 @import baseline.md
    assert claude_allow.load(home / ".claude" / "settings.json").get("outputStyle") == "Concise"
    assert "baseline.md" in (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")

    # Codex：頂層 model_verbosity=low 且 AGENTS.md 含 Arm C 精簡條款
    codex_doc = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert codex_doc.get("model_verbosity") == "low"
    assert "輸出預算：日常回覆" in (home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")

    # Antigravity：編譯規則 ~/.gemini/AGENTS.md 含 Arm C 條款且嚴守預算；不寫未查證的 antigravity-cli/settings.json
    agy_shared = (home / ".gemini" / "AGENTS.md").read_text(encoding="utf-8")
    assert "輸出預算：日常回覆" in agy_shared
    assert len(agy_shared.encode("utf-8")) <= 3050
    assert not (home / ".gemini" / "antigravity-cli" / "settings.json").exists()

    # --check 唯讀對帳必須 0 差異
    rc_chk, chk_lines = sync.run_sync(env, check_only=True)
    assert rc_chk == 0, chk_lines

    # disconnect 乾淨移除 OmniKit 寫入的原生設定
    sync.disconnect(env)
    claude_after = claude_allow.load(home / ".claude" / "settings.json") if (home / ".claude" / "settings.json").exists() else {}
    assert "outputStyle" not in claude_after
    codex_after = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert "model_verbosity" not in codex_after


def test_r1_install_record_preserves_types_and_defensive_unwrap(tmp_path: Path):
    """R1 缺陷 1 回歸：install.ps1 Add-InstallRecord 不把非陣列鍵包成陣列；舊版已被包成陣列的帳本亦能防禦性解包撤回。"""
    ps1 = (ROOT / "engine" / "scripts" / "install.ps1").read_text(encoding="utf-8")
    assert "$record[$p.Name] = $p.Value" in ps1
    assert "$record[$p.Name] = @($p.Value)" not in ps1

    # 模擬舊版 install.ps1 已將字串與物件包成單元素陣列的 install-record.json
    c_dir = tmp_path / ".claude"
    x_dir = tmp_path / ".codex"
    c_dir.mkdir()
    x_dir.mkdir()
    c_cfg = c_dir / "settings.json"
    x_cfg = x_dir / "config.toml"
    rec = tmp_path / "install-record.json"

    claude_allow.apply_output_styles([c_cfg], rec, "Concise")
    sync.sync_codex_model_verbosity([x_dir], rec, "low")

    raw_rec = claude_allow.load(rec)
    raw_rec["claude_output_style"] = [raw_rec["claude_output_style"]]
    raw_rec["codex_model_verbosity"] = [raw_rec["codex_model_verbosity"]]
    claude_allow.save(rec, raw_rec)

    d_c = claude_allow.apply_output_styles([c_cfg], rec, None)
    d_x = sync.sync_codex_model_verbosity([x_dir], rec, None)
    assert d_c and d_x
    assert "outputStyle" not in claude_allow.load(c_cfg)
    assert "model_verbosity" not in tomllib.loads(x_cfg.read_text(encoding="utf-8"))


def test_r1_codex_u2028_and_write_failure_no_false_ownership(tmp_path: Path, monkeypatch):
    """R1 缺陷 2 回歸：TOML 含 U+2028 合法換行外字元正常編輯；編輯失敗絕不誤記擁有權。"""
    cdir = tmp_path / ".codex"
    cdir.mkdir()
    cfg = cdir / "config.toml"
    rec = tmp_path / "install-record.json"
    cfg.write_text('developer_instructions = "one\u2028two"\n', encoding="utf-8")

    # 1. 正常編輯含 U+2028 的合法 TOML 不報錯且保留原值
    diffs = sync.sync_codex_model_verbosity([cdir], rec, "low")
    assert any("model_verbosity=low" in d for d in diffs), diffs
    doc = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert doc["model_verbosity"] == "low"
    assert doc["developer_instructions"] == "one\u2028two"

    # 2. 編輯階段拋出 ValueError 時絕不記錄擁有權，後續使用者自設同值不會被關閉開關誤刪
    cdir2 = tmp_path / ".codex2"
    cdir2.mkdir()
    cfg2 = cdir2 / "config.toml"
    rec2 = tmp_path / "install-record-2.json"
    cfg2.write_text('model = "gpt-5"\n', encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise ValueError("simulated semantic mismatch")

    monkeypatch.setattr(sync, "set_codex_top_level_key_toml", boom)
    diffs_fail = sync.sync_codex_model_verbosity([cdir2], rec2, "low")
    assert any("已略過" in d for d in diffs_fail)
    assert not rec2.exists() or "codex_model_verbosity" not in claude_allow.load(rec2)

    monkeypatch.undo()
    cfg2.write_text('model_verbosity = "low"\nmodel = "gpt-5"\n', encoding="utf-8")
    diffs_off = sync.sync_codex_model_verbosity([cdir2], rec2, None)
    assert diffs_off == []
    assert tomllib.loads(cfg2.read_text(encoding="utf-8")).get("model_verbosity") == "low"


def test_r1_multi_dir_partial_failure_preserves_first_ownership(tmp_path: Path):
    """R1 缺陷 3 回歸：多目錄中途遇到壞檔或目錄型 settings.json 不中斷且保留第一個目錄擁有權。"""
    # Codex：第二個目錄 config.toml 是非法 UTF-8 位元組
    x1 = tmp_path / ".codex1"
    x2 = tmp_path / ".codex2"
    x1.mkdir()
    x2.mkdir()
    (x2 / "config.toml").write_bytes(b"\xff\xfe")
    rec_x = tmp_path / "rec_x.json"

    diffs_x = sync.sync_codex_model_verbosity([x1, x2], rec_x, "low")
    assert any("model_verbosity=low" in d for d in diffs_x)
    assert any("警告" in d for d in diffs_x)
    # 修復第二個目錄後關閉開關，第一個目錄必須能正確撤回
    (x2 / "config.toml").write_text("", encoding="utf-8")
    sync.sync_codex_model_verbosity([x1, x2], rec_x, None)
    assert "model_verbosity" not in tomllib.loads((x1 / "config.toml").read_text(encoding="utf-8"))

    # Claude：第二個目錄 settings.json 是資料夾（讀取拋 PermissionError / IsADirectoryError）
    c1 = tmp_path / ".claude1"
    c2 = tmp_path / ".claude2"
    c1.mkdir()
    c2.mkdir()
    (c2 / "settings.json").mkdir()
    rec_c = tmp_path / "rec_c.json"

    diffs_c = claude_allow.apply_output_styles([c1 / "settings.json", c2 / "settings.json"], rec_c, "Concise")
    assert any("outputStyle=Concise" in d for d in diffs_c)
    assert any("警告" in d for d in diffs_c)
    (c2 / "settings.json").rmdir()
    claude_allow.apply_output_styles([c1 / "settings.json", c2 / "settings.json"], rec_c, None)
    assert "outputStyle" not in claude_allow.load(c1 / "settings.json")


def test_r1_claude_empty_settings_preserved_and_verify_done_check_compat(tmp_path: Path):
    """R1 缺陷 4 & 5 回歸：空 {} 設定檔關閉開關後保留不刪；omnikit-verify 明訂 done_check=block 相容流程。"""
    cdir = tmp_path / ".claude"
    cdir.mkdir()
    cfg = cdir / "settings.json"
    rec = tmp_path / "rec.json"
    cfg.write_text("{}\n", encoding="utf-8")

    claude_allow.apply_output_styles([cfg], rec, "Concise")
    assert claude_allow.load(cfg).get("outputStyle") == "Concise"
    claude_allow.apply_output_styles([cfg], rec, None)
    assert cfg.exists()
    assert claude_allow.load(cfg) == {}

    verify_skill = (ROOT / "engine" / "skills" / "omnikit-verify" / "SKILL.md").read_text(encoding="utf-8")
    assert "OMNIKIT_DONE_CHECK=block" in verify_skill
    assert "no-receipt" in verify_skill


def test_r2_record_read_error_does_not_clobber_and_missing_file_clears_ownership(tmp_path: Path, monkeypatch):
    """R2 缺陷 3 & 4 回歸：帳本暫時讀取失敗絕不以空物件覆蓋既有紀錄；設定檔不在時關閉開關仍釋放擁有權。"""
    cdir = tmp_path / ".claude"
    xdir = tmp_path / ".codex"
    cdir.mkdir()
    xdir.mkdir()
    s = cdir / "settings.json"
    f = xdir / "config.toml"
    r = tmp_path / "install-record.json"

    # 1. 帳本讀取失敗（模擬 PermissionError）不得覆蓋既有 paths 欄位
    claude_allow.save(r, {"paths": ["example"]})
    orig_load = claude_allow.load

    def fail_record_load(p: Path):
        if Path(p) == r:
            raise PermissionError("locked by antivirus")
        return orig_load(p)

    monkeypatch.setattr(claude_allow, "load", fail_record_load)
    d_x = sync.sync_codex_model_verbosity([xdir], r, "low")
    d_c = claude_allow.apply_output_styles([s], r, "Concise")
    assert any("暫時無法讀取" in d for d in d_x)
    assert any("暫時無法讀取" in d for d in d_c)
    monkeypatch.undo()
    assert orig_load(r).get("paths") == ["example"]

    # 2. 關閉開關時即使設定檔暫時不存在，也要釋放擁有權，避免使用者重建同值後被誤刪
    claude_allow.apply_output_styles([s], r, "Concise")
    sync.sync_codex_model_verbosity([xdir], r, "low")
    s.rename(cdir / "old.json")
    f.rename(xdir / "old.toml")
    claude_allow.apply_output_styles([s], r, None)
    sync.sync_codex_model_verbosity([xdir], r, None)

    claude_allow.save(s, {"outputStyle": "Concise"})
    f.write_text('model_verbosity = "low"\n', encoding="utf-8")
    claude_allow.apply_output_styles([s], r, None)
    sync.sync_codex_model_verbosity([xdir], r, None)
    assert claude_allow.load(s).get("outputStyle") == "Concise"
    assert tomllib.loads(f.read_text(encoding="utf-8")).get("model_verbosity") == "low"


def test_r2_full_sync_tolerates_legacy_wrapped_extra_and_corrupt_sibling(tmp_path: Path):
    """R2 缺陷 1 & 2 回歸：完整 run_sync 遇舊版陣列包裹 claude_extra 或同胞目錄非法 UTF-8 不崩潰且正常同步其他目錄。"""
    for case in ("legacy", "claude-code", "codex"):
        h = tmp_path / case
        iso_env = homes.isolated_environ(h)
        repo = h / "repo"
        _seed_mini_repo(repo)
        c, x, e, b = h / ".claude", h / ".codex", h / "extra", h / ".omnikit"
        r = b / "install-record.json"
        for d in (c, x, e):
            d.mkdir(parents=True, exist_ok=True)
        iso_env["CODEX_HOME" if case == "codex" else "CLAUDE_CONFIG_DIR"] = str(e)
        if case == "legacy":
            claude_allow.save(r, {"claude_extra": [{str(e / "settings.json"): {"claude_output_style": "Concise"}}]})
        elif case == "codex":
            (x / "config.toml").write_bytes(b"\xff\xfe")
        else:
            (c / "settings.json").write_bytes(b"\xff\xfe")

        obj = sync.Env(home=h, repo=repo, state=b, which=lambda n: None, environ=iso_env)
        rc, _ = sync.run_sync(
            obj,
            profile="default",
            agents_override=["codex" if case == "codex" else "claude-code"],
            take_over=True,
            do_skills=False,
            do_user_plugins=False,
        )
        assert rc == 0, f"case={case} failed"
        if case == "codex":
            assert tomllib.loads((e / "config.toml").read_text(encoding="utf-8")).get("model_verbosity") == "low"
        else:
            assert claude_allow.load(e / "settings.json").get("outputStyle") == "Concise"


def test_r3_defensive_sync_for_single_legacy_locked_list_and_corrupt_record(tmp_path: Path):
    """R3 末輪防禦回歸：單帳號舊包裹 claude_extra、唯讀 Codex config.toml、頂層陣列 settings.json、損壞帳本皆不崩潰。"""
    for case in ("legacy", "locked", "list", "record-c", "record-x"):
        codex = case in ("locked", "record-x")
        h = tmp_path / case
        iso = homes.isolated_environ(h)
        repo = h / "repo"
        _seed_mini_repo(repo)
        d = h / (".codex" if codex else ".claude")
        e = h / "extra"
        b = h / ".omnikit"
        for p in (d, e, b):
            p.mkdir(parents=True, exist_ok=True)
        r = b / "install-record.json"
        if case != "legacy":
            iso["CODEX_HOME" if codex else "CLAUDE_CONFIG_DIR"] = str(e)
        if case == "legacy":
            claude_allow.save(r, {"claude_extra": [{str(e / "settings.json"): {"claude_output_style": "Concise"}}]})
        locked_file = d / "config.toml"
        if case == "locked":
            locked_file.touch()
            locked_file.chmod(0o444)
        if case == "list":
            (d / "settings.json").write_text("[]", encoding="utf-8")
        if case.startswith("record"):
            r.write_text("{", encoding="utf-8")

        env = sync.Env(home=h, repo=repo, state=b, which=lambda n: None, environ=iso)
        try:
            rc, _ = sync.run_sync(
                env,
                profile="default",
                agents_override=["codex" if codex else "claude-code"],
                take_over=True,
                do_skills=False,
                do_user_plugins=False,
            )
            assert rc == 0, f"case={case} failed"
            if case == "locked":
                assert tomllib.loads((e / "config.toml").read_text(encoding="utf-8")).get("model_verbosity") == "low"
            elif case == "list":
                assert claude_allow.load(e / "settings.json").get("outputStyle") == "Concise"
            elif case == "legacy":
                assert claude_allow.load(d / "settings.json").get("outputStyle") == "Concise"
            elif case.startswith("record"):
                # 損壞帳本不得被覆蓋掉
                assert r.read_text(encoding="utf-8") == "{"
        finally:
            if case == "locked" and locked_file.exists():
                locked_file.chmod(0o666)


def test_codex_top_level_key_stays_outside_managed_mcp_block() -> None:
    """config.toml 開頭就是 OmniKit 的 MCP 受管區塊時，鍵要放在區塊之前，不然每次同步都被洗掉、--check 永遠有差異。"""
    block = f'{sync.CODEX_MCP_BEGIN}\n[mcp_servers.demo]\ncommand = "x"\nargs = []\n{sync.CODEX_MCP_END}\n'
    for src in (block, "# 我的註解\n\n" + block):
        out = sync.set_codex_top_level_key_toml(src, "model_verbosity", "low")
        assert tomllib.loads(out)["model_verbosity"] == "low"
        assert tomllib.loads(sync.CODEX_MCP_BLOCK.sub("", out)) == {"model_verbosity": "low"}
        assert block in out
