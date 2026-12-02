"""Wave 1 B1 根源收斂專屬回歸測試集：
涵蓋 /ambitious 三家零常駐與雙源查證、AGENTS.md 專案橋接零覆寫保護、殭屍帳號硬過濾、
三家真實開局 Token 審計、跨家審查 3 輪硬斷路器、Antigravity 禁自訂 agent 與 AST 考卷保護鎖。
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import account_pool
import accounts
import dispatch
import doctor
import done_check
import homes
import profiles
import sync
import validate
import wiring_audit


def _load_ambitious_prep():
    prep_path = ROOT / "engine" / "skills" / "ambitious" / "scripts" / "prep.py"
    spec = importlib.util.spec_from_file_location("ambitious_prep", prep_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ambitious_prep"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "fake_home"
    fake_state = fake_home / ".omnikit"
    fake_state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("OMNIKIT_STATE_DIR", str(fake_state))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_home / ".claude"))
    for var in ("T3CODE_HOME", "CODEX_HOME", "GEMINI_CLI_HOME", "OMNIKIT_HOME", "OMNIKIT_TESTS_REMOVED"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(profiles, "STATE", fake_state)
    monkeypatch.setattr(homes, "HOME", fake_home)
    return fake_state


def test_ambitious_manual_zero_startup_cost_and_codex_policy_guard(tmp_path: Path):
    skills_root = ROOT / "engine" / "skills"
    for manual_name in ("ok", "ambitious"):
        sdir = skills_root / manual_name
        assert sync.is_omnikit_skill(manual_name)
        sm = (sdir / "SKILL.md").read_text(encoding="utf-8")
        fm = yaml.safe_load(sm.split("---", 2)[1])
        assert fm.get("disable-model-invocation") is True
        openai_cfg = sdir / "agents" / "openai.yaml"
        assert openai_cfg.is_file()
        odoc = yaml.safe_load(openai_cfg.read_text(encoding="utf-8"))
        assert odoc["policy"]["allow_implicit_invocation"] is False

    # 確認 ambitious 加入後不增加任何自動觸發 Skill 常駐預算（維持 9 個自動觸發技能）
    desc_bytes, auto_count = validate.auto_skill_desc_bytes(skills_root)
    budget = yaml.safe_load((ROOT / "data" / "rules" / "budget.yaml").read_text(encoding="utf-8"))
    assert auto_count == 9
    assert desc_bytes <= budget["limits"]["auto_skill_desc_max_bytes"]

    # 若新增 disable-model-invocation: true 技能卻漏寫 agents/openai.yaml，require_codex_manual_policy 必攔截
    bad_skills = tmp_path / "skills"
    bad_sd = bad_skills / "manual-leak"
    bad_sd.mkdir(parents=True)
    (bad_sd / "SKILL.md").write_text(
        "---\nname: manual-leak\ndescription: 只在輸入 /leak 時用。\ndisable-model-invocation: true\n---\n# Leak\n",
        encoding="utf-8",
    )
    errs, _ = validate.check_skills(bad_skills, require_codex_manual_policy=True)
    assert any("[SKL-003]" in e and "openai.yaml" in e for e in errs)


def test_ambitious_prep_db_zero_ledger_and_status_docs(tmp_path: Path):
    prep = _load_ambitious_prep()
    db_path = tmp_path / "omnikeep.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE items (
            id INTEGER PRIMARY KEY, url TEXT, canonical_url TEXT, repo_canonical_url TEXT,
            title_l1 TEXT, summary_l1 TEXT, tech_tags TEXT, deep_analysis TEXT,
            disposition TEXT, disposition_note TEXT, is_archived INTEGER DEFAULT 0, content_type TEXT DEFAULT 'link'
        );
        CREATE VIRTUAL TABLE items_fts USING fts5(title_l1, summary_l1, tech_tags, deep_analysis, tokenize='trigram');
        """
    )
    conn.commit()
    conn.close()

    ledger_path = tmp_path / "internalized_ledger.jsonl"
    ledger_rows = [
        {
            "ts": "2026-12-02T01:00:00+08:00",
            "disposition": "internalized",
            "item_id": 101,
            "url": "https://github.com/tobi/qmd",
            "title_l1": "qmd 本地混合檢索記憶引擎",
            "summary_l1": "樹狀脈絡頭與 SQLite FTS5 雙層記憶",
            "target_project": "DemoProj",
            "ref": "DemoProj/specs/S-2026-12-02-mem-core.md",
            "purged": True,
        },
        {
            "ts": "2026-12-02T01:05:00+08:00",
            "disposition": "dismissed",
            "item_id": 102,
            "url": "https://github.com/example/heavy-rag",
            "title_l1": "重型常駐記憶伺服器",
            "summary_l1": "需背景常駐 2GB 向量庫，單機過重",
            "target_project": "DemoProj",
            "ref": "耗費背景記憶體且盲審易洩漏，已排除",
            "purged": True,
        },
    ]
    ledger_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in ledger_rows) + "\n", encoding="utf-8")

    fake_state = tmp_path / "local_state"
    status_root = fake_state / "status"
    (status_root / "DemoProj" / "specs").mkdir(parents=True)
    (status_root / "DemoProj" / "NOW.md").write_text(
        "# DemoProj\n## 定了不做\n- 不建常駐背景向量資料庫\n", encoding="utf-8"
    )
    (status_root / "DemoProj" / "specs" / "S-2026-12-02-mem-core.md").write_text(
        "# 記憶核心樹狀脈絡規格\n採用輕量索引。\n", encoding="utf-8"
    )
    proj_dir = tmp_path / "DemoProj"
    proj_dir.mkdir()
    (proj_dir / "AGENTS.md").write_text("# Guardrails\n", encoding="utf-8")
    (proj_dir / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")

    ok_res = prep.search_omnikeep(db_path, "記憶", ledger_path=ledger_path)
    assert ok_res["db_found"] is True and ok_res["ledger_found"] is True
    badges = {b for h in ok_res["hits"] for b in h["badges"]}
    assert "internalized->DemoProj" in badges and "dismissed" in badges

    local_res = prep.inspect_local_project(proj_dir, ["記憶"], state_dir=fake_state)
    assert local_res["claude_md_bridge"] is True
    assert any("不建常駐背景向量資料庫" in x for x in local_res["not_doing_redlines"])
    assert any("S-2026-12-02-mem-core.md" in d["path"] for d in local_res["internalized_docs"])


def test_omnikit_root_agents_md_and_project_bridge_zero_overwrite(tmp_path: Path):
    omnikit_info = sync.inspect_project_agents_bridge(ROOT)
    assert omnikit_info["status"] == "ok"
    ag_lines = (ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()
    assert 60 <= len(ag_lines) <= 100
    assert (ROOT / "CLAUDE.md").read_text(encoding="utf-8").strip() == "@AGENTS.md"

    home = tmp_path / "h"
    state = tmp_path / "st"
    repo = tmp_path / "r"
    for p in (home, state, repo):
        p.mkdir()
    (repo / "AGENTS.md").write_text("# Repo\n", encoding="utf-8")

    p_custom = tmp_path / "proj_custom"
    p_custom.mkdir()
    (p_custom / "AGENTS.md").write_text("# Unified\n", encoding="utf-8")
    custom_body = "# Hand-crafted Claude instructions — DO NOT OVERWRITE\n"
    (p_custom / "CLAUDE.md").write_text(custom_body, encoding="utf-8")
    (state / "status" / "CustomP").mkdir(parents=True)
    (state / "status" / "CustomP" / "NOW.md").write_text(f"# CustomP\n- 專案路徑：{p_custom}\n", encoding="utf-8")

    env = sync.Env(home=home, repo=repo, state=state, runner=lambda *a: (0, "", ""), environ={})
    diffs = sync.sync_project_bridges(env, check_only=False)
    assert (repo / "CLAUDE.md").read_text(encoding="utf-8").strip() == "@AGENTS.md"
    assert (p_custom / "CLAUDE.md").read_text(encoding="utf-8") == custom_body
    assert any("CustomP" in d or "proj_custom" in d for d in diffs)


def test_zombie_account_filtering_and_rea_on_demand_roster(tmp_path: Path):
    t0 = datetime(2026, 12, 2, 2, 0, tzinfo=UTC)
    terms = accounts.load_terms(ROOT / "data")
    t3_live = {
        "claudeAgent": {"driver": "claudeAgent", "label": "Primary", "enabled": True, "auth_mode": None},
        "claudeAgent_2": {"driver": "claudeAgent", "label": "Alt", "enabled": True, "auth_mode": None},
    }
    mine = {
        "instances": {
            "claudeAgent": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "2026-11-23"},
            "claudeAgent_2": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "2026-11-23"},
            "claudeAgent_retired_sub": {
                "driver": "claudeAgent",
                "account": "Retired",
                "classes": ["claude-opus"],
                "owner": "self",
                "tos_ack": "2026-11-23",
                "access_ends": "2026-11-28T00:00:00+08:00",
            },
        }
    }
    rows = accounts.registry(t3_live, mine, terms, now=t0)
    by_name = accounts.by_id(rows)
    assert not by_name["claudeAgent_retired_sub"]["auto"][0]
    assert any("訂閱已到期" in p for p in by_name["claudeAgent_retired_sub"]["problems"])

    home = tmp_path / "home"
    t3_raw = {
        "claudeAgent": {"driver": "claudeAgent"},
        "claudeAgent_2": {"driver": "claudeAgent", "config": {"homePath": "~/.claude-2"}},
    }
    dirs = account_pool.claude_instance_dirs(home, mine, t3_raw)
    assert "claudeAgent_retired_sub" not in dirs
    qs = account_pool.claude_quotas(tmp_path / "state", rows, mine, 80, home=home, t3_raw=t3_raw, now=t0)
    assert [q["instance"] for q in qs] == ["claudeAgent", "claudeAgent_2"]

    # 名冊中 rea 與 leanrea 皆為 on_demand，預設 marketplace 不再常駐安裝 rea
    rea_doc = yaml.safe_load((ROOT / "data" / "tools" / "rea.yaml").read_text(encoding="utf-8"))
    lean_doc = yaml.safe_load((ROOT / "data" / "tools" / "leanrea.yaml").read_text(encoding="utf-8"))
    assert rea_doc["status"] == "on_demand" and lean_doc["status"] == "on_demand"
    claude_mp = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert all(p.get("name") != "rea" for p in claude_mp.get("plugins", []))

    # doctor 三家真實開局 Token 審計：啟用重型 rea Eager MCP 與孤兒 favorites 鍵時發出 WARN
    t3_settings = home / ".t3" / "userdata" / "settings.json"
    t3_settings.parent.mkdir(parents=True, exist_ok=True)
    t3_settings.write_text(
        json.dumps({
            "providerInstances": {"antigravity": {"driver": "antigravity"}},
            "favorites": [{"providerInstanceId": "claudeAgent_retired_sub", "model": "claude-opus-5-5"}],
            "mcpServers": {"rea": {"enabled": True, "command": "node", "args": ["rea.mjs", "mcp"]}},
        }),
        encoding="utf-8",
    )
    env = sync.Env(home=home, repo=ROOT, state=tmp_path / "state", environ={})
    audit_rows = doctor.check_startup_token_audit(env, ["antigravity"], [], [], {})
    assert any(r["agent"] == "Antigravity" and r["status"] == doctor.WARN and "rea" in r["detail"] for r in audit_rows)
    assert any(r["item"] == "孤兒帳號與廢棄 worktree" and r["status"] == doctor.WARN and "claudeAgent_retired_sub" in r["detail"] for r in audit_rows)


def test_review_circuit_breaker_and_brief_block_trial():
    pol = dispatch.policy(ROOT / "data")
    sample = dispatch.personal(dispatch.SAMPLE_PROFILE)
    table = dispatch.resolved(pol, sample, "claude")

    # 外部證偽判準自動注入（常駐規則 +0 B）與 20 筆配對試行統計
    mine_trial = {**sample, "brief_trials": ["ambitious-brief"]}
    assert dispatch.check(pol, mine_trial) == []
    assign0 = dispatch.brief_block_assignments(pol, mine_trial, (), (), "w-1", project="OmniKit")
    assert assign0["ambitious-brief"]["control"] is False
    b_inj = dispatch.brief_pick(pol, mine_trial, table, None, "design-decision", brief_blocks=assign0)
    assert b_inj["falsifiable_gate"] is not None and b_inj["brief_trial"] == "ambitious-brief"
    b_ctrl = dispatch.brief_pick(
        pol, mine_trial, table, None, "design-decision",
        brief_blocks={"ambitious-brief": {"control": True, "why": "對照"}},
    )
    assert b_ctrl["falsifiable_gate"] is None and b_ctrl["brief_control"] is True

    # 構造兩臂各 20 筆（皆已審）：注入臂 0 缺陷 vs 對照臂 12 缺陷 -> 達轉正門檻
    rows_promote = []
    for i in range(20):
        rows_promote.append({
            "schema_version": 2, "origin": "field", "project": "P", "work_id": f"inj-{i}",
            "task": "design-decision", "level": "high", "class": "gemini-carbon", "thinking": "high",
            "role": "author", "verdict": "pass", "first_pass": True, "model_ok": True,
            "trial": "ambitious-brief", "control": False, "review_findings": 0, "duration_sec": 110.0,
        })
        rows_promote.append({
            "schema_version": 2, "origin": "field", "project": "P", "work_id": f"ctl-{i}",
            "task": "design-decision", "level": "high", "class": "gemini-carbon", "thinking": "high",
            "role": "author", "verdict": "pass", "first_pass": i >= 12, "model_ok": i >= 12,
            "trial": "ambitious-brief", "control": True, "review_findings": 1 if i < 12 else 0, "duration_sec": 100.0,
        })
    st_prom = dispatch.stats(pol, rows_promote)["trials"]["ambitious-brief"][0]
    assert st_prom["promote"] is True and st_prom["revert"] is False

    # 跨家審查 3 輪硬斷路器與精簡審查模板
    rev_b = dispatch.brief_pick(pol, sample, table, None, "major-change", author_class="gemini-carbon")
    txt = dispatch.brief_text({**rev_b, "profile": "sample", "work_id": "pr-42", "review_breaker": {"rounds_used": 2, "max_rounds": 3, "next_round": 3}})
    assert "只列出你會因此阻擋合併的真實缺陷" in txt
    assert "第 3/3 輪" in txt
    assert len(txt.encode("utf-8")) <= dispatch.BRIEF_MAX_BYTES

    three_done = [
        {"schema_version": 2, "origin": "field", "project": "OmniKit", "work_id": "pr-42", "role": "reviewer", "verdict": "fail", "subject_pass": False, "model_ok": True}
        for _ in range(3)
    ]
    with pytest.raises(SystemExit, match="審查斷路器觸發"):
        dispatch.enforce_review_circuit_breaker(
            pol, three_done, (), task="major-change", author_class="gemini-carbon", work_id="pr-42", project="OmniKit"
        )


def test_ast_test_protection_guard_git_and_done_check_hints(tmp_path: Path):
    proj = tmp_path / "user_repo"
    (proj / "tests").mkdir(parents=True)
    env_g = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "NUL" if sys.platform == "win32" else "/dev/null"}
    subprocess.run(["git", "init", "-q", "-b", "main", str(proj)], check=True, env={**dict(__import__("os").environ), **env_g})
    test_f = proj / "tests" / "test_math.py"
    test_f.write_text("def test_core():\n    assert 2 + 2 == 4\n    assert 'ok' in 'ok!'\n", encoding="utf-8")
    ev_f = proj / "evidence.log"
    ev_f.write_text("pytest passed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(proj), "-c", "user.name=t", "-c", "user.email=t@e", "add", "."], check=True)
    subprocess.run(["git", "-C", str(proj), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "-m", "init"], check=True)

    # 考生偷把期望值 4 改成 5（淨行數 0、斷言數沒減）-> wiring_audit --check-tests 硬阻斷，done_check 列入 hints 但不改 problems 主判定
    test_f.write_text("def test_core():\n    assert 2 + 2 == 5\n    assert 'ok' in 'ok!'\n", encoding="utf-8")
    res_strict = wiring_audit.audit_user_project(proj, check_tests=True)
    assert res_strict["ok"] is False
    assert any(p["kind"] == "test_tampering" and p["rule"] == "assertion_modified_or_relaxed" for p in res_strict["problems"])

    msg = (
        "【完成待收尾】已完成檢查（只在這台）。\n\n"
        "| 需求項目 | 驗證層級 | 結果 | 證據位置 |\n"
        "|---|---|---|---|\n"
        "| 核心檢查 | 實跑觀察 | 通過 | `evidence.log` |\n\n"
        "沒驗的範圍：無\n"
    )
    dc = done_check.check(msg, cwd=str(proj), touched_files={"tests/test_math.py"}, session_scoped=True)
    assert any(code == "test-protection" for code, _ in dc.hints)
    assert not any(code == "test-protection" for code, _ in dc.problems)
