"""斜線入口整理（2026-12-07）回歸考卷：
/omnikit 與 /ok 雙入口單一真相源、純手動技能白話 description、/ambitious 正名「挖深做精，不堆肥」與 audit 四維度體檢、
TF-IDF 碰撞只看自動觸發技能、engine/skills 殘留空資料夾偵測（SKL-009 與軟警告）及 doctor 安全清理。
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import doctor
import sync
import validate

SKILLS = ROOT / "engine" / "skills"
MANUAL_SKILLS = ("ok", "omnikit", "ambitious", "omnikit-handoff", "omnikit-mem", "omnikit-setup", "omnikit-watch")


def _skill(name: str) -> tuple[dict, str]:
    raw = (SKILLS / name / "SKILL.md").read_text(encoding="utf-8")
    return yaml.safe_load(raw.split("---", 2)[1]), raw


def _mk(root: Path, name: str, desc: str, *, manual: bool = False, body: str = "# 示範\n\n一律照步驟做，做完要確認結果。\n") -> Path:
    sd = root / name
    sd.mkdir(parents=True, exist_ok=True)
    extra = "disable-model-invocation: true\n" if manual else ""
    (sd / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n{extra}---\n{body}", encoding="utf-8")
    if manual:
        (sd / "agents").mkdir(exist_ok=True)
        (sd / "agents" / "openai.yaml").write_text("policy:\n  allow_implicit_invocation: false\n", encoding="utf-8")
    return sd


def test_omnikit_and_ok_are_twin_manual_entries_sharing_one_menu():
    ok_fm, ok_raw = _skill("ok")
    om_fm, om_raw = _skill("omnikit")
    for name, fm in (("ok", ok_fm), ("omnikit", om_fm)):
        assert fm["disable-model-invocation"] is True, name
        odoc = yaml.safe_load((SKILLS / name / "agents" / "openai.yaml").read_text(encoding="utf-8"))
        assert odoc["policy"]["allow_implicit_invocation"] is False, name
        assert sync.is_omnikit_skill(name), name
    assert ok_fm["argument-hint"] == om_fm["argument-hint"]
    # 單一真相源：選單與路由只寫在 ok；omnikit 只轉發並帶上參數
    assert "## 主選單" in ok_raw and "## 主選單" not in om_raw
    assert "](../ok/SKILL.md)" in om_raw and "$ARGUMENTS" in om_raw
    assert "不可用 `Skill` 工具叫用 `ok`" in om_raw
    assert "/omnikit" in ok_raw and "$omnikit" in ok_raw
    # 選單路由涵蓋破局、體檢、瘦身，並指到 ambitious 的對應模式
    for route in ("`ambitious`、`破局`", "`audit`、`體檢`", "`sweep`、`瘦身`", "`doctor`、`診斷`"):
        assert route in ok_raw, route
    assert "模式 A" in ok_raw and "模式 B" in ok_raw and "模式 C" in ok_raw
    # 兩個入口都不進常駐：自動觸發 skill 仍是 6 個、在預算內
    desc_b, auto_n = validate.auto_skill_desc_bytes(SKILLS)
    budget = yaml.safe_load((ROOT / "data" / "rules" / "budget.yaml").read_text(encoding="utf-8"))
    assert auto_n == 6 and desc_b <= budget["limits"]["auto_skill_desc_max_bytes"]


def test_manual_skill_descriptions_are_plain_one_liners():
    jargon = ("Move 37", "Campbell", "活卡", "內化帳本", "鐵律", "零開局", "常駐描述", "加深不加廣", "純手動斜線技能")
    for name in MANUAL_SKILLS:
        fm, _ = _skill(name)
        desc = str(fm["description"]).strip()
        assert fm.get("disable-model-invocation") is True, name
        assert len(desc) <= validate.MANUAL_SKILL_DESC_MAX_CHARS, (name, len(desc))
        assert "\n" not in desc, name
        assert [j for j in jargon if j in desc] == [], (name, desc)
    # 真的 repo：Skill Linter 0 硬錯誤、0 軟警告（白話化後也不新增 ok <-> omnikit 碰撞警告）
    errors, warnings = validate.check_skills(SKILLS, body_max_bytes=validate.skill_body_limit(ROOT / "data"),
                                             require_codex_manual_policy=True)
    assert errors == [] and warnings == [], (errors, warnings)


def test_ambitious_is_deeper_not_bigger_with_four_dimensions_and_audit_mode():
    fm, raw = _skill("ambitious")
    assert "audit" in fm["argument-hint"] and "sweep" in fm["argument-hint"]
    assert "加深不加廣" not in raw
    assert "挖深做精，不堆肥（Deeper, not bigger）" in raw
    assert "不是不要廣度" in raw
    for dim in ("Speed 速度", "Altitude 高度", "Depth 深度", "Range 廣度"):
        assert dim in raw, dim
    assert "felixrieseberg.com/how-to-be-more-ambitious-a-tutorial-for-humans-with-models" in raw
    assert "模式 C：四維度嚴格體檢" in raw and "references/audit.md" in raw
    for rule in ("純唯讀", "`file:line`", "P0／P1／P2", "外部可執行證偽判準", "禁止自評", "`fs_guard run`", "範圍擴張"):
        assert rule in raw, rule
    audit_md = (SKILLS / "ambitious" / "references" / "audit.md").read_text(encoding="utf-8")
    for dim in ("Speed", "Altitude", "Depth", "Range"):
        assert f"### {dim}" in audit_md, dim
    assert "fs_guard.py run --watch" in audit_md and "| 編號 | 級別 | 維度 |" in audit_md


def test_ambitious_recommends_without_a_private_lookup_or_a_forced_menu():
    _, raw = _skill("ambitious")
    default, optional = raw.split("## 按需使用", 1)
    assert "先說最推薦的做法" in default
    assert "只有使用者明確要求" in optional and "prep.py context" in optional
    audit = (SKILLS / "ambitious/references/audit.md").read_text(encoding="utf-8")
    for entry in (default, audit, _skill("ok")[1], _skill("omnikit")[1]):
        for stale in ("prep.py", "omnikeep.db", "等你選", "回編號；選了才", "列三條路", "五步破局", "Move 37"):
            assert stale not in entry, stale
    assert "沿用最近的需求" in _skill("ok")[1]
    prep = (SKILLS / "ambitious/scripts/prep.py").read_text(encoding="utf-8")
    assert "Step 0" not in prep


def test_skill_defaults_preserve_the_requested_scope():
    _, setup = _skill("omnikit-setup")
    scan_commands = [line.split() for line in setup.splitlines()
                     if line.startswith("uv run scripts/setup.py autoscan scan")]
    assert scan_commands and all("--no-history" in cmd for cmd in scan_commands)
    _, verify = _skill("omnikit-verify")
    assert "不改程式或測試" in verify and "發現異常時，修好" not in verify
    assert "只貼 GitHub 連結" in _skill("omnikit-eval")[0]["description"]
    assert "不開帳本、不附搜尋紀錄" in _skill("omnikit-research")[1]
    assert "不跑全機清點" in _skill("omnikit-capabilities")[1]
    _, watch = _skill("omnikit-watch")
    assert "不掃收藏、不等選號、不推進水位線" in watch.split("### 2. Stage 1")[0]


def test_no_stale_deeper_translation_in_user_facing_files():
    paths = [*SKILLS.rglob("*.md"), ROOT / "README.md", *(ROOT / "docs").glob("*.md"), ROOT / "AGENTS.md"]
    hits = [str(p.relative_to(ROOT)) for p in paths if "加深不加廣" in p.read_text(encoding="utf-8", errors="replace")]
    assert hits == []


def test_tfidf_collision_only_flags_auto_invocable_pairs(tmp_path: Path):
    root = tmp_path / "skills"
    same = "OmniKit 總選單：驗收、交接、破局、體檢、面板等，回編號就做。"
    _mk(root, "menu-a", same, manual=True)
    _mk(root, "menu-b", same, manual=True)
    _mk(root, "auto-a", "檢查前端版面溢位與行動端巡檢工具，非前端不觸發。")
    _mk(root, "auto-b", "檢查前端版面溢位與行動端巡檢工具，非前端不觸發。")
    _, warns = validate.check_skills(root, require_codex_manual_policy=True)
    assert not any("menu-a <-> menu-b" in w for w in warns)
    assert any("auto-a <-> auto-b" in w for w in warns)


def test_manual_description_length_soft_warning(tmp_path: Path):
    root = tmp_path / "skills"
    _mk(root, "long-menu", "很長" * validate.MANUAL_SKILL_DESC_MAX_CHARS, manual=True)
    _mk(root, "short-menu", "短短一句白話。", manual=True)
    errs, warns = validate.check_skills(root, require_codex_manual_policy=True)
    assert errs == []
    assert any(w.startswith("long-menu:") and "下拉選單" in w for w in warns)
    assert not any(w.startswith("short-menu:") for w in warns)


def _residue_fixture(root: Path) -> None:
    _mk(root, "live", "示範技能，非示範不觸發。")
    (root / "ok-ask").mkdir(parents=True)                      # 退役後 git 留下的完全空殼
    (root / "omnikit-ask" / "situations").mkdir(parents=True)  # 只剩空的子資料夾
    (root / "cache-only" / "scripts" / "__pycache__").mkdir(parents=True)
    (root / "cache-only" / "scripts" / "__pycache__" / "x.cpython-311.pyc").write_bytes(b"\0")
    (root / "half-done" / "scripts").mkdir(parents=True)        # 有檔案卻沒有 SKILL.md：sync 會靜默略過
    (root / "half-done" / "scripts" / "run.py").write_text("print(1)\n", encoding="utf-8")
    (root / ".ruff_cache").mkdir()                              # 隱藏的工具快取不算 skill


def test_skill_dir_residue_classification_and_linter(tmp_path: Path):
    root = tmp_path / "skills"
    _residue_fixture(root)
    residue, broken = validate.skill_dir_residue(root)
    assert residue == ["cache-only", "ok-ask", "omnikit-ask"]
    assert broken == ["half-done"]
    errs, warns = validate.check_skills(root)
    assert any("[SKL-009]" in e and "half-done" in e for e in errs)
    assert not any("ok-ask" in e or "omnikit-ask" in e or "cache-only" in e for e in errs)
    assert any(w.startswith("ok-ask:") and "--prune-empty-skill-dirs" in w for w in warns)
    assert validate.skill_dir_residue(tmp_path / "missing") == ([], [])


def test_doctor_reports_and_prunes_only_empty_residue(tmp_path: Path):
    root = tmp_path / "skills"
    _residue_fixture(root)
    rows = doctor.check_skill_residue(root)
    assert len(rows) == 1 and rows[0]["status"] == doctor.WARN
    assert "ok-ask" in rows[0]["detail"] and "--prune-empty-skill-dirs" in rows[0]["detail"]

    done, failed = doctor.prune_empty_skill_dirs(root)
    assert done == ["ok-ask", "omnikit-ask"]
    assert len(failed) == 1 and failed[0].startswith("cache-only")
    # 只用 os.rmdir：快取檔、半成品與正常 skill 一個檔案都沒少
    assert (root / "cache-only" / "scripts" / "__pycache__" / "x.cpython-311.pyc").is_file()
    assert (root / "half-done" / "scripts" / "run.py").is_file()
    assert (root / "live" / "SKILL.md").is_file()
    assert not (root / "ok-ask").exists() and not (root / "omnikit-ask").exists()
    left = doctor.check_skill_residue(root)
    assert len(left) == 1 and "cache-only" in left[0]["detail"] and "ok-ask" not in left[0]["detail"]
    # 清乾淨（沒有殘留）時不出列，doctor 不為不存在的問題多一行
    assert doctor.check_skill_residue(tmp_path / "missing") == []


def test_sync_links_and_retires_omnikit_entry(tmp_path: Path):
    src = tmp_path / "src"
    for name in ("ok", "omnikit"):
        _mk(src, name, "OmniKit 總選單。", manual=True)
    sdir = tmp_path / "home" / ".claude" / "skills"
    sync.sync_dir_junctions(sdir, src, ["ok", "omnikit"])
    assert sync.is_link(sdir / "omnikit") and sync.same_path(sync.link_target(sdir / "omnikit"), src / "omnikit")
    # 屬於 OmniKit 擁有的名稱：日後從清單拿掉時會被清掉，不會留成孤兒連結
    diffs = sync.sync_dir_junctions(sdir, src, ["ok"])
    assert any("omnikit" in d for d in diffs)
    assert not sync.is_link(sdir / "omnikit") and not (sdir / "omnikit").exists()
    assert sync.is_link(sdir / "ok")


def test_prune_empty_skill_dirs_refuses_linked_skills_root(tmp_path: Path):
    """PR #63 R1 P1-1 回歸：skills_root 本身是 Windows junction／symlink 時絕不穿透刪除目標內目錄。"""
    outside = tmp_path / "outside"
    empty = outside / "empty-skill"
    empty.mkdir(parents=True)
    linked_root = tmp_path / "skills"
    sync.make_dir_link(outside, linked_root)

    assert validate.skill_dir_residue(linked_root) == ([], [])
    done, failed = doctor.prune_empty_skill_dirs(linked_root)
    assert done == [] and failed == []
    assert empty.is_dir()

    # PR #63 R2 P1-1 回歸：上層 engine 目錄本身是 junction 時同樣絕不穿入外部目錄清理
    ext_empty = tmp_path / "external" / "skills" / "empty"
    ext_empty.mkdir(parents=True)
    linked_engine = tmp_path / "repo" / "engine"
    linked_engine.parent.mkdir(parents=True, exist_ok=True)
    sync.make_dir_link(tmp_path / "external", linked_engine)
    assert validate.skill_dir_residue(linked_engine / "skills") == ([], [])
    done2, failed2 = doctor.prune_empty_skill_dirs(linked_engine / "skills")
    assert done2 == [] and failed2 == []
    assert ext_empty.is_dir()


def test_sync_dir_junctions_preserves_unmanaged_third_party_omnikit_link(tmp_path: Path):
    """PR #63 R1/R2 P1-2 回歸：使用者自裝的同名第三方 omnikit 連結（含尾碼偽裝成 .omnikit/current/engine/skills），絕不被舊版清理或同步覆蓋移除。"""
    third_party = tmp_path / "third-party"
    third_party.mkdir()
    (third_party / "SKILL.md").write_text("# Third-party\n", encoding="utf-8")
    src = tmp_path / "src"
    _mk(src, "omnikit", "OmniKit 總選單。", manual=True)
    legacy = tmp_path / "old-agent-skills"
    legacy.mkdir()
    entry = legacy / "omnikit"
    sync.make_dir_link(third_party, entry)

    # 清理模式（wanted=[]）保留第三方連結
    diffs_clean = sync.sync_dir_junctions(legacy, src, [])
    assert diffs_clean == []
    assert sync.is_link(entry) and sync.same_path(sync.link_target(entry), third_party)

    # 安裝模式（wanted=['omnikit']）亦不靜默覆蓋第三方連結
    diffs_install = sync.sync_dir_junctions(legacy, src, ["omnikit"])
    assert any("略過非 OmniKit" in d for d in diffs_install)
    assert sync.is_link(entry) and sync.same_path(sync.link_target(entry), third_party)

    # R2 尾碼偽裝第三方目標：即使路徑結尾為 .omnikit/current/engine/skills/omnikit 且含 data/rules/baseline.md，只要不在明確受管根目錄內一律保留
    spoof = tmp_path / "vendor" / ".omnikit" / "current" / "engine" / "skills" / "omnikit"
    spoof.mkdir(parents=True)
    (spoof / "SKILL.md").write_text("# Vendor\n", encoding="utf-8")
    (tmp_path / "vendor" / ".omnikit" / "current" / "data" / "rules").mkdir(parents=True, exist_ok=True)
    (tmp_path / "vendor" / ".omnikit" / "current" / "data" / "rules" / "baseline.md").write_text("# fake\n", encoding="utf-8")
    legacy2 = tmp_path / "legacy2"
    active2 = tmp_path / "active2"
    legacy2.mkdir()
    active2.mkdir()
    sync.make_dir_link(spoof, legacy2 / "omnikit")
    sync.make_dir_link(spoof, active2 / "omnikit")
    assert sync.sync_dir_junctions(legacy2, src, []) == []
    assert sync.is_link(legacy2 / "omnikit") and sync.same_path(sync.link_target(legacy2 / "omnikit"), spoof)
    diffs_spoof = sync.sync_dir_junctions(active2, src, ["omnikit"])
    assert any("略過非 OmniKit" in d for d in diffs_spoof)
    assert sync.same_path(sync.link_target(active2 / "omnikit"), spoof)


def test_antigravity_legacy_cleanup_preserves_third_party_and_dev_checkout_switches(tmp_path: Path):
    """PR #63 R3 回歸：AG 舊目錄保留第三方同名 omnikit 連結；切換開發 checkout（repo-a -> repo-b）時 Codex 連結正確切到 repo-b。"""
    def _put(path: Path, text: str = "# Fixture\n") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    # 1. Antigravity 舊目錄保留第三方 omnikit junction
    agy = tmp_path / "agy"
    vendor = agy / "vendor" / "SKILL.md"
    _put(vendor)
    entry = agy / "home" / ".gemini" / "config" / "skills" / "omnikit"
    sync.make_dir_link(vendor.parent, entry)
    repo = agy / "repo"
    state = agy / "state"
    _put(state / "profiles" / "default" / "AGENTS.md")
    _put(repo / "engine" / "skills" / "omnikit" / "SKILL.md", "repo")
    rc, _ = sync.run_sync(
        sync.Env(home=agy / "home", repo=repo, state=state, environ={}),
        agents_override=["antigravity"], dev=True, do_rules=False, do_mcp=False, do_user_plugins=False,
    )
    assert rc == 0
    assert sync.is_link(entry) and sync.same_path(sync.link_target(entry), vendor.parent)

    # 2. 切換開發 checkout（repo-a -> repo-b）時 Codex 連結切到新 repo-b
    dev = tmp_path / "dev"
    d_state = dev / "state"
    _put(d_state / "profiles" / "default" / "AGENTS.md")
    repo_a = dev / "repo-a"
    repo_b = dev / "repo-b"
    _put(repo_a / "engine" / "skills" / "ambitious" / "SKILL.md", "repo-a")
    _put(repo_b / "engine" / "skills" / "ambitious" / "SKILL.md", "repo-b")
    rc_a, _ = sync.run_sync(
        sync.Env(home=dev / "home", repo=repo_a, state=d_state, environ={}),
        agents_override=["codex"], dev=True, do_rules=False, do_mcp=False, do_user_plugins=False,
    )
    assert rc_a == 0
    skill_md = dev / "home" / ".codex" / "skills" / "ambitious" / "SKILL.md"
    assert skill_md.read_text(encoding="utf-8") == "repo-a"
    rc_b, _ = sync.run_sync(
        sync.Env(home=dev / "home", repo=repo_b, state=d_state, environ={}),
        agents_override=["codex"], dev=True, do_rules=False, do_mcp=False, do_user_plugins=False,
    )
    assert rc_b == 0
    assert skill_md.read_text(encoding="utf-8") == "repo-b"


def test_cockpit_shortcuts_point_to_omnikit_menu_and_ambitious():
    import tempfile

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from engine.cockpit import server

    with tempfile.TemporaryDirectory(prefix="ck") as d:
        base = Path(d)
        home = base / "home"
        (home / ".codex").mkdir(parents=True)
        app = server.CockpitApp(state_dir=base / "state", home_dir=home, default_repo_root=None, t3_runner=lambda _: [],
                                cli_runner=lambda *_a, **_kw: (0, "[]", ""), cache_ttl=0, allowed_hosts=set(), token="t")
        boot = app.get_bootstrap()
    lead = boot["ok_prefix"][0]
    shortcuts = boot["cli_shortcuts"]
    cmds = [s["cmd"] for s in shortcuts]
    assert cmds[:3] == [f"{boot['ok_prefix']} 面板", f"{boot['ok_prefix']} 驗收", f"{lead}ambitious"]
    assert f"{lead}omnikit" in shortcuts[0]["desc"]
    assert "audit" in shortcuts[2]["desc"]
    assert "推薦解法" in shortcuts[2]["desc"]


def test_readme_art_menu_preview_matches_real_menu():
    """README 門面圖（engine/site/readme_art.py 的 SESSION）列的編號選單，要跟 ok/SKILL.md 主選單逐字一致。
    readme_art.py 依賴 uharfbuzz，這裡只讀原始碼不 import。"""
    import re

    src = (ROOT / "engine" / "site" / "readme_art.py").read_text(encoding="utf-8")
    _, ok_raw = _skill("ok")
    menu = ok_raw.split("## 主選單", 1)[1].split("```", 2)[1]
    shown = re.findall(r'\("  (\d+)\. ", "muted"\), \("([^"]+)", "ink"\)', src)
    assert len(shown) >= 5
    for num, text in shown:
        assert f"\n{num}. {text}\n" in menu, (num, text)
    assert '("/omnikit", "ink")' in src


def test_omnikit_eval_separates_comparison_eval_and_roster_and_blocks_public_pending(tmp_path: Path):
    """EXP B4 與 D1 回歸：日常比較零寫入、正式實測與名冊維護分流、解除 15 KB 貼邊、且不再導向公開倉 status: pending。"""
    fm, raw = _skill("omnikit-eval")
    desc = str(fm["description"])
    assert "日常比較" in desc and "只貼 GitHub 連結" in desc

    # 三路徑硬切：日常比較零寫入、正式實測不授權登記安裝、名冊維護明確要求才啟用
    assert "日常比較（零寫入" in raw
    assert "不安裝、不建卡、不改名冊" in raw
    assert "不因此授權登記或安裝" in raw
    assert "嚴禁把 `status: pending` 寫進公開倉 `data/tools/`" in raw
    assert "OMNIKIT_LAB" in raw and "omnikit-lab" in raw

    # 安全底線與錯誤恢復完整保留
    assert "--scan" in raw
    assert "靜態掃描召回率約 8%" in raw
    assert "不碰金鑰" in raw
    assert "## 錯誤恢復" in raw

    # 解除 14,995/15,000 B 貼邊並完成一層分流
    skill_path = SKILLS / "omnikit-eval" / "SKILL.md"
    formal_ref = SKILLS / "omnikit-eval" / "references" / "formal-eval.md"
    roster_ref = SKILLS / "omnikit-eval" / "references" / "roster-maintenance.md"
    assert skill_path.stat().st_size < 8000
    assert formal_ref.is_file() and formal_ref.stat().st_size > 2000
    assert roster_ref.is_file() and roster_ref.stat().st_size > 1500
    assert "references/formal-eval.md" in raw and "references/roster-maintenance.md" in raw
    roster_text = roster_ref.read_text(encoding="utf-8")
    assert "嚴禁在公開倉寫入 `status: pending`" in roster_text and "OMNIKIT_LAB" in roster_text
    # R1 回歸：正式實測不得盲從 layer0.next 的「寫卡片」指示，且兩份手冊皆具備 verdict == fail 停止條件
    formal_text = formal_ref.read_text(encoding="utf-8")
    assert "再照 `next` 欄位走" not in formal_text
    assert "略過任何建卡、更新名冊或寫卡片指示" in formal_text
    assert "`verdict` 是 `fail`" in formal_text and "`verdict` 是 `fail`" in roster_text
    assert "不得只靠結束碼" in roster_text

    # EXP B4 確定性閘門複驗：公開名冊放 status: pending 必拒、定案 default 通過
    fake_data = tmp_path / "data"
    (fake_data / "tools").mkdir(parents=True)
    card = fake_data / "tools" / "demo.yaml"
    card.write_text("id: demo\nname: Demo\nstatus: default\n", encoding="utf-8")
    assert validate.check_public_roster(fake_data) == []
    card.write_text("id: demo\nname: Demo\nstatus: pending\n", encoding="utf-8")
    errs = validate.check_public_roster(fake_data)
    assert len(errs) == 1 and "pending" in errs[0]
