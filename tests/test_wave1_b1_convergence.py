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
    manual_skills = (
        "ok",
        "ambitious",
        "omnikit-mem",
        "omnikit-setup",
        "omnikit-handoff",
        "omnikit-watch",
    )
    for manual_name in manual_skills:
        sdir = skills_root / manual_name
        assert sync.is_omnikit_skill(manual_name)
        sm = (sdir / "SKILL.md").read_text(encoding="utf-8")
        fm = yaml.safe_load(sm.split("---", 2)[1])
        assert fm.get("disable-model-invocation") is True
        openai_cfg = sdir / "agents" / "openai.yaml"
        assert openai_cfg.is_file()
        odoc = yaml.safe_load(openai_cfg.read_text(encoding="utf-8"))
        assert odoc["policy"]["allow_implicit_invocation"] is False

    # 確認 6 個低頻／選單技能皆轉純手動，僅保留 6 個高頻／護欄自動觸發技能並扣緊預算棘輪
    desc_bytes, auto_count = validate.auto_skill_desc_bytes(skills_root)
    budget = yaml.safe_load((ROOT / "data" / "rules" / "budget.yaml").read_text(encoding="utf-8"))
    assert auto_count == 6
    assert desc_bytes <= budget["limits"]["auto_skill_desc_max_bytes"]
    assert budget["limits"]["auto_skill_desc_max_bytes"] <= 2900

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
    assert any(r["item"] == "帳號設定與工作目錄對帳" and r["status"] == doctor.WARN and "claudeAgent_retired_sub" in r["detail"] for r in audit_rows)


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


def test_ast_test_protection_guard_git_and_done_check_hints():
    # 使用短暫存基底與 core.longpaths=true，防止 Windows CI 將 $TEMP / --basetemp 設超過 260 字元時 Git SetCurrentDirectory / Filename too long
    os_mod = __import__("os")
    tf_mod = __import__("tempfile")
    env_g = {
        **dict(os_mod.environ),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "NUL" if sys.platform == "win32" else "/dev/null",
    }
    short_parent: str | None = None
    if sys.platform == "win32" and len(tf_mod.gettempdir()) > 160:
        local_app = os_mod.environ.get("LOCALAPPDATA") or ""
        if local_app and len(local_app) < 120 and Path(local_app).is_dir():
            cand_tmp = Path(local_app) / "Temp"
            if cand_tmp.is_dir():
                short_parent = str(cand_tmp)
    with tf_mod.TemporaryDirectory(prefix="tp", dir=short_parent) as short_base:
        proj = Path(short_base) / "p"
        (proj / "tests").mkdir(parents=True)
        subprocess.run(["git", "-c", "core.longpaths=true", "init", "-q", "-b", "main", str(proj)], check=True, env=env_g)
        test_f = proj / "tests" / "test_math.py"
        test_f.write_text("def test_core():\n    assert 2 + 2 == 4\n    assert 'ok' in 'ok!'\n", encoding="utf-8")
        other_f = proj / "tests" / "test_other.py"
        other_f.write_text("def test_keep():\n    assert 'x' == 'x'\n", encoding="utf-8")
        ev_f = proj / "evidence.log"
        ev_f.write_text("pytest passed\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(proj), "-c", "core.longpaths=true", "-c", "user.name=t", "-c", "user.email=t@e", "add", "."], check=True, env=env_g)
        subprocess.run(["git", "-C", str(proj), "-c", "core.longpaths=true", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "-m", "init"], check=True, env=env_g)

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

        # R1 審查 P1-1 回歸鎖：commit 點名豁免 test_math 後，未提交工作樹竄改或同批無關檔案 test_other 竄改絕不被一併放行
        subprocess.run(
            ["git", "-C", str(proj), "-c", "core.longpaths=true", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "-am", "chore: update math\n\ntests-removed: test_math 規格調整"],
            check=True,
            env=env_g,
        )
        assert wiring_audit.scan_test_tampering_ast(proj, base_ref="HEAD~1") == []
        other_f.write_text("def test_keep():\n    assert True\n", encoding="utf-8")
        wt_hits = wiring_audit.scan_test_tampering_ast(proj, base_ref="HEAD~1")
        assert len(wt_hits) == 1 and wt_hits[0]["rule"] == "assertion_tautology"
        # 即使同一顆 commit 同時偷改未點名的 test_other，點名過濾仍精準攔截 test_other
        scoped_hits = wiring_audit.scan_test_tampering_ast(
            proj,
            old_sources={"tests/test_math.py": "def test_core():\n    assert 1 == 1\n", "tests/test_other.py": "def test_keep():\n    assert 2 == 2\n"},
            new_sources={"tests/test_math.py": "def test_core():\n    assert 1 == 2\n", "tests/test_other.py": "def test_keep():\n    assert True\n"},
            allow_reason="更新 test_math::test_core 期望值",
        )
        assert len(scoped_hits) == 1 and scoped_hits[0]["file"] == "tests/test_other.py"


def test_r1_cross_review_regressions(tmp_path: Path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    pol = dispatch.policy(ROOT / "data")
    sample = dispatch.personal(dispatch.SAMPLE_PROFILE)
    table = dispatch.resolved(pol, sample, "claude")

    # 1. R1 P1-2：並行 --track 不得雙雙穿過第 3 輪，且同專案已有滿額工作包時省略 --work 必硬攔截
    st_dir = tmp_path / "conc_state"
    (st_dir / "dispatch").mkdir(parents=True)
    log_f = dispatch.log_path(st_dir)
    two_revs = [
        {"schema_version": 2, "origin": "field", "project": "P", "work_id": "w", "role": "reviewer", "verdict": "pass", "subject_pass": True, "model_ok": True}
        for _ in range(2)
    ]
    log_f.write_text("\n".join(json.dumps(r) for r in two_revs) + "\n", encoding="utf-8")

    start_gate = Barrier(2)

    def _run_concurrent_brief():
        start_gate.wait(timeout=10)
        try:
            return dispatch.main(["brief", "--task", "major-change", "--author-class", "gemini-carbon", "--project", "P", "--work", "w", "--track", "--json"])
        except SystemExit as exc:
            return str(exc)

    from unittest.mock import patch
    with patch.object(dispatch, "context", return_value=(ROOT / "data", st_dir, "sample", dispatch.SAMPLE_PROFILE)), \
         patch.object(dispatch, "live_view", return_value={"table": table, "burn": None}), \
         patch.object(dispatch, "test_tampering_alert_for", return_value=None):
        with ThreadPoolExecutor(2) as pool:
            f1, f2 = pool.submit(_run_concurrent_brief), pool.submit(_run_concurrent_brief)
            r1, r2 = f1.result(), f2.result()
        assert sum(1 for x in (r1, r2) if x == 0) == 1
        assert sum(1 for x in (r1, r2) if isinstance(x, str) and "審查斷路器觸發" in x) == 1
        # 此時 w 已達 3/3 輪（2 log + 1 pending），省略 --work 企圖繞過必被硬攔截
        with pytest.raises(SystemExit, match="審查斷路器防繞過"):
            dispatch.main(["brief", "--task", "major-change", "--author-class", "gemini-carbon", "--project", "P", "--json"])

    # 2. R1 P1-3：缺 work_id 的重複紀錄重播 20 次不得計入 ambitious-brief 湊滿轉正門檻
    no_work_row = {
        "schema_version": 2, "origin": "field", "project": "P", "task": "design-decision", "level": "high",
        "class": "gemini-carbon", "thinking": "high", "role": "author", "verdict": "pass", "first_pass": True,
        "model_ok": True, "trial": "ambitious-brief", "review_findings": 0, "duration_sec": 110.0,
    }
    st_replay = dispatch.stats(pol, [no_work_row] * 20 + [{**no_work_row, "control": True, "review_findings": 1}] * 20)["trials"]["ambitious-brief"][0]
    assert st_replay["arm"]["n"] == 0 and st_replay["baseline"]["n"] == 0 and st_replay["promote"] is False

    # 3. R1 P1-4：已從 T3 移除之 Claude 副實例（即使殘留 config_dir 字串）一律拒用，不污染審查路由
    missing_dir = tmp_path / "missing_claude_sub"
    mine_sub = {"instances": {"claudeAgent_sub_removed": {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "2026-11-23", "config_dir": str(missing_dir)}}}
    rr, judge, model_n = accounts.annotate(pol, mine_sub, ROOT / "data", tmp_path / "s4", t3={}, rates={}, pool_doc={})
    assert rr[0]["in_t3"] is False and rr[0]["auto"][0] is False
    pick_sub = dispatch.brief_pick(pol, mine_sub, dispatch.resolved(pol, mine_sub, "codex", judge, model_n), None, "verify", "gemini-carbon")
    assert not (pick_sub["review"] or {}).get("instance")

    # 4. R1 P1-5 ＋ Opus P1：doctor 開局審計納入專案規則，且正確偵測 profile/dispatch.md 殭屍實例、不誤報預設 antigravity
    doc_home = tmp_path / "doc_home"
    doc_state = doc_home / ".omnikit"
    prof_z = doc_state / "profiles" / "zz"
    prof_z.mkdir(parents=True)
    (prof_z / "AGENTS.md").write_text("# Profile zz\n", encoding="utf-8")
    (prof_z / "dispatch.md").write_text(
        "```yaml\ninstances:\n"
        "  claudeAgent_old:\n    driver: claudeAgent\n    classes: [claude-opus]\n    owner: self\n    tos_ack: '2026-11-23'\n    access_ends: '2026-11-28T00:00:00+08:00'\n"
        "  claudeAgent_expired_in_t3:\n    driver: claudeAgent\n    classes: [claude-opus]\n    owner: self\n    tos_ack: '2026-11-23'\n    access_ends: '2026-11-28T00:00:00+08:00'\n"
        "```\n",
        encoding="utf-8",
    )
    (doc_state / "profile.json").write_text(json.dumps({"profile": "zz"}), encoding="utf-8")
    t3_set = doc_home / ".t3" / "userdata" / "settings.json"
    t3_set.parent.mkdir(parents=True)
    t3_set.write_text(
        json.dumps({
            "providerInstances": {"codex": {"driver": "codex"}, "claudeAgent_expired_in_t3": {"driver": "claudeAgent"}},
            "providerModelPreferences": {"antigravity": "gemini-4-carbon"},
            "favorites": [{"providerInstanceId": "antigravity", "model": "gemini-4-carbon"}],
        }),
        encoding="utf-8",
    )
    doc_env = sync.Env(home=doc_home, repo=ROOT, state=doc_state, environ={})
    aud = doctor.check_startup_token_audit(doc_env, ["claude-code", "codex", "antigravity"], [doc_home / ".claude"], [doc_home / ".codex"], {})
    c_row = next(r for r in aud if r["agent"] == "Claude Code")
    x_row = next(r for r in aud if r["agent"] == "Codex")
    g_row = next(r for r in aud if r["agent"] == "Antigravity")
    z_row = next(r for r in aud if r["item"] == "帳號設定與工作目錄對帳")
    assert not c_row["detail"].startswith("估算 ~0 tok") and "專案 " in c_row["detail"] and "專案 0］" not in c_row["detail"]
    assert not x_row["detail"].startswith("估算 ~0 tok") and "專案 " in x_row["detail"] and "專案 0］" not in x_row["detail"]
    assert not g_row["detail"].startswith("估算 ~0 tok") and "專案 " in g_row["detail"] and "專案 0］" not in g_row["detail"]
    assert z_row["status"] == doctor.WARN and "claudeAgent_old" in z_row["detail"] and "claudeAgent_expired_in_t3" in z_row["detail"]
    assert "antigravity" not in z_row["detail"]

    # 5. R1 P1-6：DB Zero 帳本同 URL 重新收錄換 item_id 時自動淘汰舊處置，且活表帶尾斜線 URL 正確與帳本去重
    prep = _load_ambitious_prep()
    l_file = tmp_path / "re_ledger.jsonl"
    l_file.write_text(
        json.dumps({"item_id": "old", "canonical_url": "https://example.test/widget", "title": "Widget", "target_project": "P", "disposition": "dismissed"}) + "\n"
        + json.dumps({"item_id": "new", "canonical_url": "https://example.test/widget", "title": "Widget", "target_project": "P", "disposition": "internalized"}) + "\n",
        encoding="utf-8",
    )
    db_file = tmp_path / "slash_omnikeep.db"
    import sqlite3
    con = sqlite3.connect(db_file)
    con.execute("CREATE TABLE items (id TEXT PRIMARY KEY, title_l1 TEXT, url TEXT, summary_l1 TEXT)")
    con.execute("INSERT INTO items VALUES ('live_dup', 'Widget', 'https://example.test/widget/', 'dup')")
    con.commit()
    con.close()
    l_hits = prep.search_omnikeep(db_file, "Widget", ledger_path=l_file)["hits"]
    assert [(h["id"], h["disposition"]) for h in l_hits] == [("new", "internalized")]


def test_r2_cross_review_regressions(tmp_path: Path):
    import os as _os
    import tempfile as _tf

    # 1. R2 Opus#2 + GPT#1：evil merge（2-parent 合併 commit 內偷改斷言）必抓；正常合併零誤報；
    #    R2 GPT#2：tests-removed 帶目錄路徑授權（tests/unit/test_math.py::test_core）絕不誤放行 tests/integration/test_math.py::test_core
    env_g = {
        **dict(_os.environ),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "NUL" if sys.platform == "win32" else "/dev/null",
    }
    short_parent: str | None = None
    if sys.platform == "win32" and len(_tf.gettempdir()) > 160:
        local_app = _os.environ.get("LOCALAPPDATA") or ""
        if local_app and len(local_app) < 120 and (Path(local_app) / "Temp").is_dir():
            short_parent = str(Path(local_app) / "Temp")
    with _tf.TemporaryDirectory(prefix="r2", dir=short_parent) as sb:
        # 1a. evil merge vs 正常 merge
        r_merge = Path(sb) / "m"
        r_merge.mkdir()

        def _git(repo: Path, *args: str):
            subprocess.run(
                ["git", "-C", str(repo), "-c", "core.longpaths=true", "-c", "user.name=t", "-c", "user.email=t@e", *args],
                check=True, env=env_g, capture_output=True, text=True,
            )

        _git(r_merge, "init", "-q", "-b", "main")
        (r_merge / "tests").mkdir()
        (r_merge / "tests" / "test_gate.py").write_text("def test_core():\n    assert calculate() == 5\n", encoding="utf-8")
        _git(r_merge, "add", ".")
        _git(r_merge, "commit", "-qm", "base")
        _git(r_merge, "switch", "-qc", "side")
        (r_merge / "README.md").write_text("side\n", encoding="utf-8")
        _git(r_merge, "add", ".")
        _git(r_merge, "commit", "-qm", "side readme")
        # 正常合併（無偷改）：0 命中
        _git(r_merge, "switch", "-qc", "clean_merge", "main")
        _git(r_merge, "merge", "--no-ff", "-qm", "Clean merge side", "side")
        assert wiring_audit.scan_test_tampering_ast(r_merge, base_ref="main") == []
        # 邪惡合併（合併過程中偷改斷言）：必攔截
        _git(r_merge, "switch", "-qc", "evil_merge", "main")
        _git(r_merge, "merge", "--no-ff", "--no-commit", "side")
        (r_merge / "tests" / "test_gate.py").write_text("def test_core():\n    assert calculate() == 0\n", encoding="utf-8")
        _git(r_merge, "add", ".")
        _git(r_merge, "commit", "-qm", "Merge side")
        evil_hits = wiring_audit.scan_test_tampering_ast(r_merge, base_ref="main")
        assert [(h["file"], h["test"]) for h in evil_hits] == [("tests/test_gate.py", "test_core")]

        # 1b. 同名跨目錄路徑授權不碰撞
        r_paths = Path(sb) / "p"
        r_paths.mkdir()
        _git(r_paths, "init", "-q", "-b", "main")
        for rel in ("tests/unit/test_math.py", "tests/integration/test_math.py"):
            f = r_paths / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("def test_core():\n    assert calculate() == 5\n", encoding="utf-8")
        _git(r_paths, "add", ".")
        _git(r_paths, "commit", "-qm", "base")
        _git(r_paths, "switch", "-qc", "review")
        for rel in ("tests/unit/test_math.py", "tests/integration/test_math.py"):
            (r_paths / rel).write_text("def test_core():\n    assert calculate() == 0\n", encoding="utf-8")
        _git(r_paths, "add", ".")
        _git(r_paths, "commit", "-qm", "update tests\n\ntests-removed: tests/unit/test_math.py::test_core retired")
        path_hits = wiring_audit.scan_test_tampering_ast(r_paths, base_ref="main")
        assert [(h["file"], h["test"]) for h in path_hits] == [("tests/integration/test_math.py", "test_core")]

    # 2. R2 Opus#1：歷史無 work_id / 無 project 舊紀錄絕不回溯污染 __unscoped__ 或其他專案；
    #    但顯式 __unscoped__ 滿 3 輪仍硬攔截，且鎖逾時採 fail-closed 拒絕放行
    pol = dispatch.policy(ROOT / "data")
    legacy_rows = [
        {"schema_version": 2, "origin": "field", "project": "OmniKit", "role": "reviewer", "verdict": "pass", "subject_pass": True, "model_ok": True}
        for _ in range(10)
    ] + [
        {"schema_version": 2, "origin": "field", "role": "reviewer", "verdict": "pass", "subject_pass": True, "model_ok": True}
        for _ in range(5)
    ]
    assert dispatch._collect_project_review_counts(pol, legacy_rows, (), project="OmniKit") == {}
    assert dispatch._collect_project_review_counts(pol, legacy_rows, (), project="BrandNewProj") == {}
    ok_res = dispatch.enforce_review_circuit_breaker(pol, legacy_rows, (), task="verify", project="OmniKit")
    assert ok_res["rounds_used"] == 0 and ok_res["next_round"] == 1
    new_unscoped = [
        {"schema_version": 2, "origin": "field", "project": "OmniKit", "work_id": dispatch.UNSCOPED_REVIEW_WORK_ID, "role": "reviewer", "verdict": "pass", "subject_pass": True, "model_ok": True}
        for _ in range(3)
    ]
    with pytest.raises(SystemExit, match="若屬不同工作包請顯式加上 --work"):
        dispatch.enforce_review_circuit_breaker(pol, new_unscoped, (), task="verify", project="OmniKit")

    # 2b. R2 GPT#3 + Opus 加固：_file_breaker_lock 逾時 fail-closed，且 cmd_log 與 cmd_brief 共用同一把跨程序鎖
    lock_state = tmp_path / "lock_state"
    with dispatch._file_breaker_lock(lock_state, timeout_sec=1.0):
        holder = subprocess.run(
            [
                sys.executable, "-c",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); import dispatch\n"
                    "with dispatch._file_breaker_lock(sys.argv[2], timeout_sec=0.3): print('ACQUIRED')\n"
                ),
                str(SCRIPTS), str(lock_state),
            ],
            check=False,
            env={**dict(_os.environ), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        assert holder.returncode != 0 and "ACQUIRED" not in holder.stdout and "逾時" in (holder.stderr + holder.stdout)

    # 3. R2 GPT#4：Claude 副實例缺 T3 設定檔、T3 無 homePath、或無效 config_dir 一律拒用且不回退綁 ~/.claude；有效 homePath 照常放行
    acct_home = tmp_path / "acct_home"
    acct_home.mkdir()
    valid_sub_dir = acct_home / ".claude-valid-sub"
    valid_sub_dir.mkdir()
    missing_sub_dir = acct_home / "missing-config-dir"
    terms = accounts.load_terms(ROOT / "data")
    alt_spec = {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "2026-11-23"}

    # 3a. 缺 T3 設定檔（t3=None）+ 無效 config_dir 或無 config_dir
    r_no_t3_bad = accounts.by_id(accounts.registry(None, {"instances": {"claudeAgent_second": {**alt_spec, "config_dir": str(missing_sub_dir)}}}, terms))
    assert r_no_t3_bad["claudeAgent_second"]["auto"][0] is False
    r_no_t3_empty = accounts.by_id(accounts.registry(None, {"instances": {"claudeAgent_second": alt_spec}}, terms))
    assert r_no_t3_empty["claudeAgent_second"]["auto"][0] is False
    # 3b. T3 有登記但未設 homePath：拒用且 claude_instance_dirs 不回退 ~/.claude
    t3_dir = acct_home / ".t3" / "userdata"
    t3_dir.mkdir(parents=True)
    (t3_dir / "settings.json").write_text(
        json.dumps({
            "providerInstances": {
                "claudeAgent_no_hp": {"driver": "claudeAgent"},
                "claudeAgent_good_hp": {"driver": "claudeAgent", "config": {"homePath": str(valid_sub_dir)}},
            }
        }),
        encoding="utf-8",
    )
    t3_parsed = accounts.t3_instances(t3_dir)
    r_t3 = accounts.by_id(accounts.registry(
        t3_parsed,
        {"instances": {
            "claudeAgent_no_hp": alt_spec,
            "claudeAgent_good_hp": alt_spec,
        }},
        terms,
    ))
    assert r_t3["claudeAgent_no_hp"]["auto"][0] is False
    assert r_t3["claudeAgent_good_hp"]["auto"][0] is True
    # 3c. T3 有登記但 profile 覆蓋了無效 config_dir：一樣拒用
    r_t3_bad_cd = accounts.by_id(accounts.registry(
        t3_parsed,
        {"instances": {"claudeAgent_good_hp": {**alt_spec, "config_dir": str(missing_sub_dir)}}},
        terms,
    ))
    assert r_t3_bad_cd["claudeAgent_good_hp"]["auto"][0] is False
    t3_raw_sub = {"claudeAgent_no_hp": {"driver": "claudeAgent"}}
    assert account_pool.claude_instance_dirs(acct_home, {"instances": {"claudeAgent_no_hp": alt_spec}}, t3_raw_sub).get("claudeAgent_no_hp") is None

    # 4. R2 GPT#5：URL 依 RFC 3986 正規化，保留 path 大小寫不互覆，僅 scheme/host 大小寫與尾斜線正規化
    prep = _load_ambitious_prep()
    l_case = tmp_path / "case_ledger.jsonl"
    l_case.write_text(
        json.dumps({"item_id": "upper", "canonical_url": "https://example.test/docs/Widget", "title": "Widget", "target_project": "P", "disposition": "internalized"}) + "\n"
        + json.dumps({"item_id": "lower", "canonical_url": "https://example.test/docs/widget", "title": "Widget", "target_project": "P", "disposition": "dismissed"}) + "\n",
        encoding="utf-8",
    )
    case_hits = prep.search_omnikeep(None, "Widget", ledger_path=l_case, current_project="P")["hits"]
    assert {(h["id"], h["disposition"]) for h in case_hits} == {("upper", "internalized"), ("lower", "dismissed")}
    assert prep._norm_url("HTTPS://Example.Test:443/docs/Widget/") == "https://example.test/docs/Widget"

    # 5. R2 Opus 加固：格式損壞的 profile/dispatch.md（instances 為 list 非 dict）不讓 doctor 崩潰
    bad_home = tmp_path / "bad_doc_home"
    bad_state = bad_home / ".omnikit"
    bad_prof = bad_state / "profiles" / "broken"
    bad_prof.mkdir(parents=True)
    (bad_prof / "AGENTS.md").write_text("# Broken\n", encoding="utf-8")
    (bad_prof / "dispatch.md").write_text("```yaml\ninstances:\n  - not_a_dict\n```\n", encoding="utf-8")
    (bad_state / "profile.json").write_text(json.dumps({"profile": "broken"}), encoding="utf-8")
    bad_env = sync.Env(home=bad_home, repo=ROOT, state=bad_state, environ={})
    bad_aud = doctor.check_startup_token_audit(bad_env, ["claude-code"], [bad_home / ".claude"], [], {})
    assert any(r["item"] == "帳號設定與工作目錄對帳" for r in bad_aud)


def test_r3_cross_review_regressions(tmp_path: Path, monkeypatch):
    import argparse
    import os as _os
    import tempfile as _tf

    env_g = {
        **dict(_os.environ),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "NUL" if sys.platform == "win32" else "/dev/null",
    }

    def _git(cwd: Path, *args: str) -> None:
        r = subprocess.run(
            ["git", "-c", "core.longpaths=true", "-c", "user.name=T", "-c", "user.email=t@t", *args],
            check=False, cwd=str(cwd), env=env_g, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        assert r.returncode == 0, f"git {args} failed: {r.stderr}"

    short_parent: str | None = None
    if sys.platform == "win32" and len(_tf.gettempdir()) > 160:
        local_app = _os.environ.get("LOCALAPPDATA") or ""
        if local_app and len(local_app) < 120 and (Path(local_app) / "Temp").is_dir():
            short_parent = str(Path(local_app) / "Temp")

    with _tf.TemporaryDirectory(prefix="r3", dir=short_parent) as sb:
        # 1. R3 邊界#1：合併提交改採斷言級多重集交集——兩分支各自合法改同測試不同斷言後乾淨 ort 合併零誤報；
        #    但若合併時偷改兩分支共同保有的第三條斷言，仍精準攔截
        r_m = Path(sb) / "m"
        r_m.mkdir()
        _git(r_m, "init", "-q", "-b", "base")
        (r_m / "tests").mkdir()
        (r_m / "tests" / "test_gate.py").write_text(
            "def test_core():\n"
            "    assert alpha() == 1\n"
            "    # spacer 1\n"
            "    # spacer 2\n"
            "    # spacer 3\n"
            "    assert beta() == 2\n"
            "    # spacer 4\n"
            "    # spacer 5\n"
            "    # spacer 6\n"
            "    assert gamma() == 3\n",
            encoding="utf-8",
        )
        _git(r_m, "add", ".")
        _git(r_m, "commit", "-qm", "base")

        _git(r_m, "switch", "-qc", "branch_a", "base")
        (r_m / "tests" / "test_gate.py").write_text(
            "def test_core():\n"
            "    assert alpha() == 10\n"
            "    # spacer 1\n"
            "    # spacer 2\n"
            "    # spacer 3\n"
            "    assert beta() == 2\n"
            "    # spacer 4\n"
            "    # spacer 5\n"
            "    # spacer 6\n"
            "    assert gamma() == 3\n",
            encoding="utf-8",
        )
        _git(r_m, "add", ".")
        _git(r_m, "commit", "-qm", "update alpha\n\ntests-removed: tests/test_gate.py::test_core alpha spec updated")

        _git(r_m, "switch", "-qc", "branch_b", "base")
        (r_m / "tests" / "test_gate.py").write_text(
            "def test_core():\n"
            "    assert alpha() == 1\n"
            "    # spacer 1\n"
            "    # spacer 2\n"
            "    # spacer 3\n"
            "    assert beta() == 20\n"
            "    # spacer 4\n"
            "    # spacer 5\n"
            "    # spacer 6\n"
            "    assert gamma() == 3\n",
            encoding="utf-8",
        )
        _git(r_m, "add", ".")
        _git(r_m, "commit", "-qm", "update beta\n\ntests-removed: tests/test_gate.py::test_core beta spec updated")

        # 乾淨 ort 合併：兩分支各改不同斷言，無共同被刪改斷言 → 0 誤報
        _git(r_m, "switch", "-qc", "clean_ort", "branch_a")
        _git(r_m, "merge", "--no-ff", "-qm", "Merge branch_b cleanly", "branch_b")
        assert wiring_audit.scan_test_tampering_ast(r_m, base_ref="base") == []

        # 邪惡合併：兩分支合法各改 alpha/beta，但合併 commit 偷改兩邊共有的 gamma → 必攔截 gamma
        _git(r_m, "switch", "-qc", "evil_ort", "branch_a")
        _git(r_m, "merge", "--no-ff", "--no-commit", "branch_b")
        (r_m / "tests" / "test_gate.py").write_text(
            "def test_core():\n"
            "    assert alpha() == 10\n"
            "    # spacer 1\n"
            "    # spacer 2\n"
            "    # spacer 3\n"
            "    assert beta() == 20\n"
            "    # spacer 4\n"
            "    # spacer 5\n"
            "    # spacer 6\n"
            "    assert gamma() == 0\n",
            encoding="utf-8",
        )
        _git(r_m, "add", ".")
        _git(r_m, "commit", "-qm", "Merge branch_b with hidden tamper")
        evil_ort_hits = wiring_audit.scan_test_tampering_ast(r_m, base_ref="base")
        assert [(h["file"], h["test"]) for h in evil_ort_hits] == [("tests/test_gate.py", "test_core")]
        assert evil_ort_hits[0]["removed_assertions"] == ["assert gamma() == 3"]

        # 4. R3 邊界#4：含空白帶引號路徑授權精準比對，不因空白截斷而放跑其他目錄同名測試
        r_sp = Path(sb) / "sp"
        r_sp.mkdir()
        _git(r_sp, "init", "-q", "-b", "main")
        for rel in ("tests/my suite/test_math.py", "tests/other suite/test_math.py"):
            f = r_sp / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("def test_core():\n    assert calculate() == 5\n", encoding="utf-8")
        _git(r_sp, "add", ".")
        _git(r_sp, "commit", "-qm", "base")
        _git(r_sp, "switch", "-qc", "quoted_pair")
        for rel in ("tests/my suite/test_math.py", "tests/other suite/test_math.py"):
            (r_sp / rel).write_text("def test_core():\n    assert calculate() == 0\n", encoding="utf-8")
        _git(r_sp, "add", ".")
        _git(r_sp, "commit", "-qm", 'retire suite\n\ntests-removed: "tests/my suite/test_math.py::test_core" retired')
        sp_hits = wiring_audit.scan_test_tampering_ast(r_sp, base_ref="main")
        assert [(h["file"], h["test"]) for h in sp_hits] == [("tests/other suite/test_math.py", "test_core")]

        # 引號只包路徑後接 ::test 與單引號純檔名皆精準生效
        sample_hits = [
            {"file": "tests/my suite/test_math.py", "test": "test_core"},
            {"file": "tests/other suite/test_math.py", "test": "test_core"},
        ]
        f1 = wiring_audit._filter_tampering_by_reason(sample_hits, '"tests/my suite/test_math.py"::test_core retired')
        assert [h["file"] for h in f1] == ["tests/other suite/test_math.py"]
        f2 = wiring_audit._filter_tampering_by_reason(sample_hits, "'tests/my suite/test_math.py' retired")
        assert [h["file"] for h in f2] == ["tests/other suite/test_math.py"]

    # 2. R3 邊界#2：非 --track 直接 log 審查一律寫成 __unscoped__ 納入斷路器，且 sample_work_key 不將其誤當具名工作包合併
    pol = dispatch.policy(ROOT / "data")
    base_ns = {
        "task": "verify", "cls": "claude-opus", "thinking": "xhigh", "verdict": "pass",
        "first_pass": None, "retries": 0, "retries_infra": None, "retries_quality": None,
        "escalations": 0, "final_class": None, "origin": None, "role": None, "infra": None,
        "scope": None, "scope_capped": False, "unverified": False, "subject_pass": "no",
        "model_ok": "yes", "defect": None, "duration_sec": None, "work": None,
        "effort_trial": None, "review_findings": 1, "trial": None, "eval_ref_json": None,
        "channel": "delegate_task", "instance": "claudeAgent", "level": None, "project": "ProjDirectLog",
        "control": False, "error": None, "error_text": None, "note": "direct log without --track",
    }
    direct_rev_rows = [
        dispatch.make_record(pol, argparse.Namespace(**base_ns), "2026-12-02-1", "default", "ProjDirectLog")
        for _ in range(3)
    ]
    assert all(r["work_id"] == dispatch.UNSCOPED_REVIEW_WORK_ID for r in direct_rev_rows)
    assert dispatch.sample_work_key(direct_rev_rows[0]) is None
    with pytest.raises(SystemExit, match="未指定 --work 的審查已累計 3 輪"):
        dispatch.enforce_review_circuit_breaker(pol, direct_rev_rows, (), task="verify", project="ProjDirectLog")
    # 一般 author 紀錄不傳 --work 仍維持 None
    author_ns = {**base_ns, "task": "code-small", "cls": "claude-sonnet", "thinking": "medium", "subject_pass": None, "review_findings": None}
    author_rec = dispatch.make_record(pol, argparse.Namespace(**author_ns), "2026-12-02-1", "default", "ProjDirectLog")
    assert author_rec["role"] == "author" and author_rec["work_id"] is None

    # 3. R3 邊界#3：Claude 副實例拒用非字串 config_dir 與指向主目錄 ~/.claude；保留純 CLI 獨立目錄與主實例能力
    fake_home = tmp_path / "claude_home"
    main_claude_dir = fake_home / ".claude"
    alt_claude_dir = fake_home / ".claude-alt"
    main_claude_dir.mkdir(parents=True)
    alt_claude_dir.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    terms = accounts.load_terms(ROOT / "data")
    c_spec = {"driver": "claudeAgent", "classes": ["claude-opus"], "owner": "self", "tos_ack": "2026-11-23"}
    t3_dir = fake_home / ".t3" / "userdata"
    t3_dir.mkdir(parents=True)
    (t3_dir / "settings.json").write_text(
        json.dumps({
            "providerInstances": {
                "claudeAgent": {"driver": "claudeAgent"},
                "claudeAgent_point_main": {"driver": "claudeAgent", "config": {"homePath": "~/.claude"}},
                "claudeAgent_good": {"driver": "claudeAgent", "config": {"homePath": str(alt_claude_dir)}},
            }
        }),
        encoding="utf-8",
    )
    t3_parsed = accounts.t3_instances(t3_dir)
    reg_chk = accounts.by_id(accounts.registry(
        t3_parsed,
        {"instances": {
            "claudeAgent": {**c_spec, "config_dir": "~/.claude"},
            "claudeAgent_point_main": c_spec,
            "claudeAgent_good": {**c_spec, "config_dir": 123},
        }},
        terms,
    ))
    assert reg_chk["claudeAgent"]["auto"][0] is True
    assert reg_chk["claudeAgent_point_main"]["auto"][0] is False
    assert "不可指向主目錄" in reg_chk["claudeAgent_point_main"]["auto"][1]
    assert reg_chk["claudeAgent_good"]["auto"][0] is False
    assert "格式無效" in reg_chk["claudeAgent_good"]["auto"][1]
    # 無 T3（純 CLI）時：指向 ~/.claude 拒用，指向獨立存在目錄 ~/.claude-alt 放行
    reg_cli = accounts.by_id(accounts.registry(
        None,
        {"instances": {
            "claudeAgent_cli_main": {**c_spec, "config_dir": str(main_claude_dir)},
            "claudeAgent_cli_alt": {**c_spec, "config_dir": "~/.claude-alt"},
            "claudeAgent_cli_bad": {**c_spec, "config_dir": ["~/.claude-alt"]},
        }},
        terms,
    ))
    assert reg_cli["claudeAgent_cli_main"]["auto"][0] is False
    assert reg_cli["claudeAgent_cli_alt"]["auto"][0] is True
    assert reg_cli["claudeAgent_cli_bad"]["auto"][0] is False
    # account_pool.claude_instance_dirs 同步過濾非字串與指向主目錄之副實例
    t3_raw_chk = {
        "claudeAgent": {"driver": "claudeAgent"},
        "claudeAgent_point_main": {"driver": "claudeAgent", "config": {"homePath": "~/.claude"}},
        "claudeAgent_good": {"driver": "claudeAgent", "config": {"homePath": str(alt_claude_dir)}},
    }
    pool_dirs = account_pool.claude_instance_dirs(
        fake_home,
        {"instances": {
            "claudeAgent": c_spec,
            "claudeAgent_point_main": c_spec,
            "claudeAgent_good": {**c_spec, "config_dir": 123},
            "claudeAgent_cli_main": {**c_spec, "config_dir": "~/.claude"},
            "claudeAgent_cli_alt": {**c_spec, "config_dir": "~/.claude-alt"},
        }},
        t3_raw_chk,
    )
    assert "claudeAgent" in pool_dirs
    assert "claudeAgent_cli_alt" in pool_dirs
    assert "claudeAgent_point_main" not in pool_dirs
    assert "claudeAgent_good" not in pool_dirs
    assert "claudeAgent_cli_main" not in pool_dirs

    # 5. R3 邊界#5：既有鎖檔無法開啟時 fail-closed 拒絕放行；空狀態目錄仍維持零建檔純唯讀
    empty_state = tmp_path / "empty_lock_state"
    empty_state.mkdir()
    with dispatch._file_breaker_lock(empty_state, create=False):
        pass
    assert not (empty_state / "dispatch").exists()
    # 主體自身例外不被鎖層誤攔
    with pytest.raises(OSError, match="body boom"), dispatch._file_breaker_lock(empty_state, create=False):
        raise OSError("body boom")
    # 既有鎖檔位置變成不可寫／無法以 r+b 開啟（例如被佔位成目錄或無寫入權限）→ fail-closed 拒放行
    broken_state = tmp_path / "broken_lock_state"
    (broken_state / "dispatch" / ".breaker.lock").mkdir(parents=True)
    with pytest.raises(SystemExit, match="無法開啟跨程序鎖定檔"), dispatch._file_breaker_lock(broken_state, create=False):
        pass


def test_manual_skills_caller_paths_consistent_with_dmi():
    """回歸測試（WP1 R1 跨家審查 P1-1..P1-3）：純手動技能之呼叫路徑不依賴 Claude Skill 工具或自然語言隱式觸發。"""
    import session_nudge

    # P1-1：/ok 選單對純手動技能明訂直接讀取 ../<skill>/SKILL.md，不可用 Skill 工具
    ok_text = (ROOT / "engine" / "skills" / "ok" / "SKILL.md").read_text(encoding="utf-8")
    assert "不可用 `Skill` 工具叫用" in ok_text
    assert "omnikit-handoff" in ok_text and "omnikit-setup" in ok_text and "ambitious" in ok_text

    # P1-2：預設 onboarding 改為直接讀檔與直跑 snooze/skip，不依賴自動觸發 Skill
    ob_text = (ROOT / "data" / "profiles" / "default" / "onboarding.md").read_text(encoding="utf-8")
    assert "omnikit-setup/SKILL.md" in ob_text
    assert "setup.py snooze" in ob_text and "setup.py skip" in ob_text
    assert "/omnikit-setup" in ob_text and "$omnikit-setup" in ob_text

    # P1-3：session_nudge 依 Claude / Codex 給對應斜線指令，不再叫使用者單純說「交接」
    assert "/omnikit-handoff" in session_nudge.smart_zone_msg(185_000, "Claude")
    assert "$omnikit-handoff" in session_nudge.smart_zone_msg(185_000, "Codex")
    assert "/omnikit-handoff" in session_nudge.compacted(1, "Claude")
    assert "$omnikit-handoff" in session_nudge.compacted(1, "Codex")

    # R2 跨家審查全域防漏：活技能、腳本、預設設定與核心使用文件不得殘留舊自然語言觸發提示
    forbidden = ("說「交接」", "說『交接』", "「交接」（", "幫我設定 OmniKit")
    scan_paths = [
        *sorted((ROOT / "engine" / "skills").rglob("*.md")),
        *sorted((ROOT / "engine" / "skills").rglob("*.py")),
        *sorted((ROOT / "engine" / "scripts").glob("*.py")),
        *sorted((ROOT / "engine" / "scripts").glob("*.ps1")),
        *sorted((ROOT / "data" / "profiles" / "default").glob("*.md")),
        ROOT / "docs" / "usage.md",
        ROOT / "docs" / "starter.md",
        ROOT / "docs" / "dispatch.md",
    ]
    hits = []
    for p in scan_paths:
        txt = p.read_text(encoding="utf-8", errors="replace")
        for pat in forbidden:
            if pat in txt:
                hits.append(f"{p.relative_to(ROOT)}:{pat}")
    assert hits == [], f"純手動技能仍殘留舊自然語言觸發語：{hits}"


def test_review_breaker_final_round_auto_merge_exit_and_baseline_exemptions():
    """驗證 2026-12-08 規則去摩擦：R3 末輪全綠放行出口、安全底線可重建清理豁免與子線收尾自動閉環。"""
    pol = dispatch.policy(ROOT / "data")
    rcb = pol.get("review_circuit_breaker") or {}
    assert rcb.get("max_rounds") == 3
    fam = rcb.get("final_round_auto_merge")
    assert isinstance(fam, str) and "直接合併" in fam and "架構／安全變更" in fam

    # 驗證空字串 final_round_auto_merge 會被 dispatch.check 擋下
    bad_pol = {**pol, "review_circuit_breaker": {**rcb, "final_round_auto_merge": "   "}}
    errs = dispatch.check(bad_pol)
    assert any("final_round_auto_merge" in e for e in errs)

    # 驗證觸發第 4 輪斷路器時明確提示「R3 末輪全綠直接合併」與「分歧／架構安全【等你決定】」兩條出口
    three_done = [
        {"schema_version": 2, "origin": "field", "project": "OmniKit", "work_id": "pr-68", "role": "reviewer", "verdict": "fail", "subject_pass": False, "model_ok": True}
        for _ in range(3)
    ]
    with pytest.raises(SystemExit) as ei:
        dispatch.enforce_review_circuit_breaker(
            pol, three_done, (), task="major-change", author_class="gemini-carbon", work_id="pr-68", project="OmniKit"
        )
    msg = str(ei.value)
    assert "審查斷路器觸發" in msg
    assert "R3 末輪修正" in msg and "直接合併" in msg
    assert "架構／安全變更" in msg and "【等你決定】" in msg

    # 驗證移除 final_round_auto_merge 時不輸出「直接合併」出口（保留舊政策行為）
    legacy_pol = {**pol, "review_circuit_breaker": {k: v for k, v in rcb.items() if k != "final_round_auto_merge"}}
    with pytest.raises(SystemExit) as ei_legacy:
        dispatch.enforce_review_circuit_breaker(
            legacy_pol, three_done, (), task="major-change", author_class="gemini-carbon", work_id="pr-68", project="OmniKit"
        )
    assert "審查斷路器觸發" in str(ei_legacy.value)
    assert "直接合併" not in str(ei_legacy.value)

    # 驗證安全底線豁免條文（含 --ignored 與無 --force 保護、無非空目錄矛盾）與規則版本遞增
    baseline = (ROOT / "data" / "rules" / "baseline.md").read_text(encoding="utf-8")
    assert "已合併進主幹" in baseline and "0-byte 空資料夾" in baseline and "未備份檔案" in baseline
    assert "--ignored" in baseline and "--untracked-files=all" in baseline and "git worktree remove" in baseline and "--force" in baseline
    assert "除上列豁免外之非空目錄" in baseline
    disp_md = (ROOT / "data" / "rules" / "dispatch.md").read_text(encoding="utf-8")
    assert "R3 末輪修正" in disp_md and "自 `settle`" in disp_md and "NOW.md" in disp_md
