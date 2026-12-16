"""Wave 2 B2：snapshot.json v2.1 契約、R1/W1–W5、並發保護、specs、considered、OmniKeep、NOW 閘、validate 與 doctor 測試。"""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import doctor
import inbox
import mem
import mem_gate
import status as status_mod
import validate

from engine.cockpit import collector


@pytest.fixture(autouse=True)
def _isolate_sys_temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_temp = tmp_path / "sys_temp"
    fake_temp.mkdir(exist_ok=True)
    roots = [mem_gate._norm_raw(fake_temp), mem_gate._norm_real(fake_temp)]
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: roots)


def _make_fake_project(tmp_path: Path, pid: str = "DemoProj") -> tuple[Path, Path]:
    state = tmp_path / "state"
    proj = tmp_path / "repos" / pid
    proj.mkdir(parents=True)
    (proj / "AGENTS.md").write_text("# Demo\n", encoding="utf-8")
    (proj / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
    (state / "cockpit").mkdir(parents=True)
    (state / "status" / pid / "specs").mkdir(parents=True)
    (state / "cockpit" / "config.json").write_text(
        json.dumps({"projects": [{"id": pid, "path": str(proj), "domain": "personal"}]}),
        encoding="utf-8",
    )
    (state / "status" / pid / "NOW.md").write_text(
        f"# {pid} 目前狀態\n- 更新時間：2026-12-02 10:00\n- 專案路徑：{proj}\n"
        f"- 主線對話：t3-thread://demo/main\n\n## 完工路徑\n- [x] Step 1\n- [ ] Step 2\n\n"
        f"## 進行中的線\n- 測試中\n\n## 等使用者決定的事\n- 無\n\n## 下一步\n- 【agent 可直接做】補測\n\n"
        f"{mem.NOW_BEGIN}\n- （尚無結構化定案）\n{mem.NOW_END}\n",
        encoding="utf-8",
    )
    return state, proj


def _fake_accounts(_state_dir: Path, *, refresh_agy: bool = False) -> dict:
    return {
        "available": True,
        "claude": [{"instance": "cl_a", "five_hour_used_pct": 10.0, "weekly_used_pct": 55.0, "weekly_resets_at": "2026-12-05T00:00:00+00:00"}],
        "codex_usage": [{"instance": "cx_a", "five_hour_used_pct": 5.0, "weekly_used_pct": 12.0, "weekly_resets_at": "2026-12-09T00:00:00+00:00"}],
        "codex": [],
        "antigravity": [{"instance": "ag_main", "quota_state": "ok", "buckets": {"gemini": {"weekly_used_pct": 40.0, "weekly_resets_at": "2026-12-06T00:00:00Z"}}}],
        "alerts": [],
    }


def test_r1_snapshot_contract_v21_and_legacy_downgrade_never_fakes_b2(tmp_path: Path) -> None:
    state, proj = _make_fake_project(tmp_path)
    t1 = datetime(2026, 12, 2, 7, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 2, 7, 5, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 2, 7, 10, 0, tzinfo=UTC)

    # 1. 新碼 overview → contract_version == "2.1" 且 b2 各子區段具 status
    ov_new = collector.collect_overview(
        state, now=t1, default_repo_root=proj, t3_runner=lambda _: [], runtime={"generated_at": collector.iso_utc(t1), "projects": {}},
        accounts_collector=_fake_accounts, omnikeep_db=tmp_path / "missing.db", omnikeep_ledger=tmp_path / "missing.jsonl",
    )
    collector.write_snapshot(state, ov_new)
    doc = collector.read_snapshot(state)
    assert doc["schema_version"] == 2
    assert doc["contract_version"] == "2.1"
    assert doc["writer"]["name"] == "collector"
    assert doc["writer"]["contract_version"] == "2.1"
    b2p = doc["b2"]["projects"]["demoproj"]
    for sub in ("specs", "now", "mem", "rules_bridge", "considered"):
        assert b2p[sub]["status"] == "ok"
    assert b2p["rules_bridge"]["state"] == "synced"
    assert doc["b2"]["omnikeep_inbox"]["status"] == "unavailable"
    assert doc["b2"]["accounts_summary"]["status"] == "ok"
    assert len(doc["b2"]["accounts_summary"]["accounts"]) == 3

    # 2. 純 runtime 寫入（時間較新）→ 保留 contract_version == "2.1" 與完整 b2
    collector.write_snapshot(state, runtime={"generated_at": collector.iso_utc(t2), "projects": {}})
    doc_rt = collector.read_snapshot(state)
    assert doc_rt["contract_version"] == "2.1"
    assert "b2" in doc_rt and doc_rt["b2"]["projects"]["demoproj"]["now"]["status"] == "ok"

    # 3. R1：舊碼 overview（時間更新，無 contract_version / 無 b2）→ 降回 "2.0" 且絕不補空殼 b2
    old_ov = {"schema_version": 2, "generated_at": collector.iso_utc(t3), "projects": [], "summary": {}}
    collector.write_snapshot(state, old_ov)
    doc_old = collector.read_snapshot(state)
    assert doc_old["schema_version"] == 2
    assert doc_old["contract_version"] == "2.0"
    assert "b2" not in doc_old


def test_concurrent_runtime_50_and_overview_5_preserves_b2(tmp_path: Path) -> None:
    state, proj = _make_fake_project(tmp_path)
    base_t = datetime(2026, 12, 2, 8, 0, 0, tzinfo=UTC)
    ov = collector.collect_overview(
        state, now=base_t, default_repo_root=proj, t3_runner=lambda _: [], runtime={"generated_at": collector.iso_utc(base_t), "projects": {}},
        accounts_collector=_fake_accounts, omnikeep_db=tmp_path / "missing.db", omnikeep_ledger=tmp_path / "missing.jsonl",
    )
    collector.write_snapshot(state, ov)
    errors: list[Exception] = []

    def rt_worker() -> None:
        try:
            for i in range(50):
                ts = datetime(2026, 12, 2, 8, 1, i % 60, tzinfo=UTC)
                collector.write_snapshot(state, runtime={"generated_at": collector.iso_utc(ts), "projects": {}})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def ov_worker() -> None:
        try:
            for i in range(5):
                ts = datetime(2026, 12, 2, 8, 2, i, tzinfo=UTC)
                ov_i = {**ov, "generated_at": collector.iso_utc(ts)}
                collector.write_snapshot(state, ov_i)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t_rt = threading.Thread(target=rt_worker)
    t_ov = threading.Thread(target=ov_worker)
    t_rt.start()
    t_ov.start()
    t_rt.join()
    t_ov.join()
    assert not errors
    final_doc = collector.read_snapshot(state)
    assert final_doc["contract_version"] == "2.1"
    assert "b2" in final_doc and final_doc["b2"]["projects"]["demoproj"]["now"]["status"] == "ok"


def test_b2_error_isolation_never_fakes_zero(tmp_path: Path) -> None:
    state, proj = _make_fake_project(tmp_path)

    def broken_accounts(*_a, **_k):
        raise RuntimeError("boom_account_pool")

    ov = collector.collect_overview(
        state, now=datetime(2026, 12, 2, 9, 0, 0, tzinfo=UTC), default_repo_root=proj,
        t3_runner=lambda _: [], runtime={"generated_at": "2026-12-02T09:00:00+00:00", "projects": {}},
        accounts_collector=broken_accounts, omnikeep_db=tmp_path / "missing.db", omnikeep_ledger=tmp_path / "missing.jsonl",
    )
    assert ov["b2"]["accounts_summary"]["status"] == "error"
    assert "boom_account_pool" in ov["b2"]["accounts_summary"]["reason"]
    assert ov["b2"]["projects"]["demoproj"]["now"]["status"] == "ok"


def test_specs_ok_legacy_invalid_progress(tmp_path: Path) -> None:
    state, _ = _make_fake_project(tmp_path)
    sdir = state / "status" / "DemoProj" / "specs"
    (sdir / "S-2026-12-01-legacy.md").write_text("# 舊格式無 JSON 區塊\n", encoding="utf-8")
    (sdir / "S-2026-12-02-ok.md").write_text(
        "# 正常規格\n```json omnikit-spec\n"
        + json.dumps({
            "id": "S-2026-12-02-ok",
            "items": [
                {"id": "AC-1", "title": "第一項", "passes": True, "evidence": "pytest 通過"},
                {"id": "AC-2", "title": "第二項", "passes": False},
                {"id": "AC-3", "title": "第三項", "passes": False},
            ],
        }, ensure_ascii=False)
        + "\n```\n",
        encoding="utf-8",
    )
    (sdir / "S-2026-12-02-bad-bool.md").write_text(
        "```json omnikit-spec\n{\"id\":\"bad1\",\"items\":[{\"id\":\"X\",\"passes\":\"true\",\"evidence\":\"ok\"}]}\n```\n",
        encoding="utf-8",
    )
    (sdir / "S-2026-12-02-bad-ev.md").write_text(
        "```json omnikit-spec\n{\"id\":\"bad2\",\"items\":[{\"id\":\"X\",\"passes\":true,\"evidence\":\"\"}]}\n```\n",
        encoding="utf-8",
    )
    out = inbox.collect_project_specs(state, "DemoProj")
    assert out["status"] == "ok"
    assert out["total_specs"] == 4
    assert out["legacy_specs"] == 1
    assert out["invalid_specs"] == 2
    assert out["items_total"] == 3 and out["items_passed"] == 1 and out["overall_pct"] == 33
    ok_spec = next(s for s in out["specs"] if s["id"] == "S-2026-12-02-ok")
    assert ok_spec["next_ac"] == "AC-2" and ok_spec["pct"] == 33


def test_considered_not_done_headings_nfkc_dedup_and_blind_skip(tmp_path: Path) -> None:
    state, proj = _make_fake_project(tmp_path)
    home = tmp_path / "home"
    (home / ".t3" / "scratch" / "wt-blind").mkdir(parents=True)
    reply = (
        "## 其他段落\n- 不應被抓\n\n"
        "## 考慮過沒做\n- 引入重型向量庫（原因：876MB 太重；改判：破 5 萬筆）\n\n"
        "### Considered Not Done\n- 引入重型向量庫（原因：更新理由；revisit: 2027）\n- 改寫 AST 解析器\n\n"
        "考慮但未做：\n- ＡＢＣ全形項目\n"
    )
    extracted = inbox.extract_considered_items(reply)
    assert len(extracted) == 4
    r1 = inbox.capture_considered_from_hook({"cwd": str(proj)}, reply, provider="claude", env={}, state_dir=state, home=home)
    assert r1 >= 3
    # NFKC + casefold 去重：再寫半形 abc全形項目 應產生相同 ID 覆寫
    inbox.record_considered(state, "DemoProj", [{"text": "abc全形項目", "reason": "重複更新"}], provider="codex")
    got = inbox.collect_project_considered(state, "DemoProj")
    assert got["status"] == "ok" and got["open"] == 3
    # 盲審路徑與 OMNIKIT_BLIND 絕不捕捉
    r_blind = inbox.capture_considered_from_hook(
        {"cwd": str(home / ".t3" / "scratch" / "wt-blind")}, reply, provider="claude", env={}, state_dir=state, home=home
    )
    assert r_blind == 0
    r_env = inbox.capture_considered_from_hook(
        {"cwd": str(proj)}, reply, provider="claude", env={"OMNIKIT_BLIND": "1"}, state_dir=state, home=home
    )
    assert r_env == 0


def test_omnikeep_inbox_wal_kept_lenses_evals_and_ledger(tmp_path: Path) -> None:
    db = tmp_path / "omnikeep.db"
    ledger = tmp_path / "internalized_ledger.jsonl"
    conn = sqlite3.connect(str(db))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (id TEXT PRIMARY KEY, title_l1 TEXT, url TEXT, is_starred INTEGER, intent TEXT, archived_at TEXT)")
    conn.execute("CREATE TABLE behavior_events (id INTEGER PRIMARY KEY, item_id TEXT, event_type TEXT)")
    conn.execute("CREATE TABLE item_evaluations (id INTEGER PRIMARY KEY, item_id TEXT, decision TEXT, trigger_when TEXT, status TEXT, updated_at TEXT)")
    conn.executemany("INSERT INTO items VALUES (?,?,?,?,?,?)", [
        ("i1", "核心工具 A", "https://example.com/a", 1, "lens:must, lens:arch", None),
        ("i2", "滑動收藏 B", "https://example.com/b", 0, "lens:mustard", None),  # 驗證非 LIKE，不會誤判 must
        ("i3", "普通項目 C", "https://example.com/c", 0, "", None),
    ])
    conn.execute("INSERT INTO behavior_events VALUES (1, 'i2', 'swipe_up')")
    # item_evaluations 同 item_id 多筆：舊 approve_l2 被新 reject 覆蓋並正規化為 rejected
    conn.executemany("INSERT INTO item_evaluations VALUES (?,?,?,?,?,?)", [
        (1, "i1", "approve_l2", "立即實測", "pending", "2026-12-01T00:00:00Z"),
        (2, "i2", "approve_l2", None, "pending", "2026-12-01T00:00:00Z"),
        (3, "i2", "reject", None, "done", "2026-12-02T00:00:00Z"),
    ])
    conn.commit()
    conn.close()

    ledger.write_text(
        "\n".join([
            json.dumps({"item_id": "l1", "disposition": "internalized", "ts": "2026-12-01T00:00:00Z"}),
            json.dumps({"item_id": "l1", "disposition": "dismissed", "ts": "2026-12-02T00:00:00Z"}),
            json.dumps({"item_id": "l2", "disposition": "internalized", "ts": "2026-12-02T01:00:00Z", "decision": "approve_l2", "title": "待評估項目"}),
            "{broken json line",
        ]) + "\n",
        encoding="utf-8",
    )

    out = inbox.collect_omnikeep_inbox(db_path=db, ledger_path=ledger)
    assert out["status"] == "ok"
    assert out["live_total"] == 3
    assert out["kept_total"] == 2  # i1 starred + i2 swipe_up
    assert out["must_total"] == 1  # 僅 i1，i2 為 lens:mustard 不誤中
    assert out["ledger_total"] == 2
    assert out["ledger_bad_lines"] == 1
    assert out["ledger_by_disposition"] == {"internalized": 1, "dismissed": 1}
    assert out["by_decision"]["rejected"] == 1
    assert out["by_decision"]["approve_l2"] == 2  # i1 + ledger l2
    # 排序：kept 優先且 approve_l2 優先 → i1 必在首位
    assert out["items"][0]["item_id"] == "i1"
    i2_item = next(it for it in out["items"] if it["item_id"] == "i2")
    assert i2_item["kept"] is True and i2_item["decision"] == "rejected" and i2_item["lenses"] == ["mustard"]


def test_rules_bridge_five_states(tmp_path: Path) -> None:
    d_none = tmp_path / "p_none"
    d_none.mkdir()
    assert collector._collect_project_rules_bridge(d_none)["state"] == "none"

    d_leg = tmp_path / "p_leg"
    d_leg.mkdir()
    (d_leg / "CLAUDE.md").write_text("# legacy\n", encoding="utf-8")
    assert collector._collect_project_rules_bridge(d_leg)["state"] == "legacy_claude_only"

    d_miss = tmp_path / "p_miss"
    d_miss.mkdir()
    (d_miss / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
    assert collector._collect_project_rules_bridge(d_miss)["state"] == "missing_claude_bridge"

    d_drift = tmp_path / "p_drift"
    d_drift.mkdir()
    (d_drift / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
    (d_drift / "CLAUDE.md").write_text("# independent\n", encoding="utf-8")
    assert collector._collect_project_rules_bridge(d_drift)["state"] == "dual_drift"

    d_sync = tmp_path / "p_sync"
    d_sync.mkdir()
    (d_sync / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
    (d_sync / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
    assert collector._collect_project_rules_bridge(d_sync)["state"] == "synced"


def test_status_now_length_gate_and_archive_equivalence(tmp_path: Path) -> None:
    state, proj = _make_fake_project(tmp_path)
    # 先將前置樣本的 Step 2 標為已完成，讓本測試純粹覆蓋 B5 長度閘而不觸發 PC-HIST-007 未勾選防丟守衛
    init_now = state / "status" / "DemoProj" / "NOW.md"
    init_now.write_text(init_now.read_text("utf-8").replace("- [ ] Step 2", "- [x] Step 2"), encoding="utf-8")
    status_mod.init_status(state=state)
    big_now = (
        f"# DemoProj 目前狀態\n- 更新時間：2026-12-02 12:00\n- 專案路徑：{proj}\n"
        f"- 主線對話：t3-thread://demo/main\n\n"
        f"## 完工路徑\n還有 2 步，完成 1 步（三波計畫）\n"
        f"- [x] 第一波：規則與工作台地基合併。\n"
        f"- [ ] 第二波：記憶與狀態核心通過審查並合併。\n"
        f"- [ ] 第三波：桌面指揮中心呈現殼驗收。\n\n"
        f"### 里程碑待辦清單\n"
        f"- [ ] 獨立單候選一：隔離環境安裝主流程實測。\n"
        f"- [ ] 獨立單候選二：多使用者分工適配評估。\n"
        f"- [ ] 獨立單候選三：額度共池實測驗證。\n"
        f"- [ ] 獨立單候選四：護欄跨三家補齊。\n"
        f"- [ ] 獨立單候選五：官方功能雷達掃描。\n\n"
        f"## 進行中的線\n- 進行中任務 A\n\n"
        f"## 等使用者決定的事\n- 待確認項目 X\n\n"
        f"## 下一步\n- 【agent 可直接做】跑驗證\n\n"
        f"## 歷史日誌堆積\n" + ("- 舊紀錄詳情文字區塊內容重複填充\n" * 260)
    )
    assert len(big_now.encode("utf-8")) > status_mod.NOW_MAX_BYTES
    now_f = state / "status" / "DemoProj" / "NOW.md"
    now_f.write_text(big_now, encoding="utf-8")

    # B5：預設 save 超過 6,144 B 必回 exit 1（包含目錄與 ./ 寫法皆不可繞過）
    rc_reject = status_mod.main(["--state-dir", str(state), "save", "-m", "oversize test", "--path", "DemoProj/NOW.md"])
    assert rc_reject == 1
    assert status_mod.main(["--state-dir", str(state), "save", "-m", "oversize dir", "--path", "DemoProj"]) == 1
    assert status_mod.main(["--state-dir", str(state), "save", "-m", "oversize dot", "--path", "./DemoProj/NOW.md"]) == 1
    # 加 --allow-oversize 缺 --reason 仍拒
    rc_no_reason = status_mod.main(["--state-dir", str(state), "save", "-m", "no reason", "--path", "DemoProj/NOW.md", "--allow-oversize"])
    assert rc_no_reason == 1
    # 加 --allow-oversize + --reason 放行並留審計紀錄
    rc_allow = status_mod.main([
        "--state-dir", str(state), "save", "-m", "allow oversize", "--path", "DemoProj/NOW.md",
        "--allow-oversize", "--reason", "測試例外放行",
    ])
    assert rc_allow == 0
    assert (state / "status" / "DemoProj" / "oversize-audit.jsonl").is_file()

    # 遷移前 parse_now_md（含全部 8 條 steps）
    before_parsed = collector.parse_now_md(now_f.read_text("utf-8"))
    assert len(before_parsed["progress"]["steps"]) == 8
    rc_arch = status_mod.main(["--state-dir", str(state), "now-archive", "--project", "DemoProj"])
    assert rc_arch == 0
    new_text = now_f.read_text("utf-8")
    assert len(new_text.encode("utf-8")) <= status_mod.NOW_MAX_BYTES
    assert mem.NOW_BEGIN in new_text and mem.NOW_END in new_text
    after_parsed = collector.parse_now_md(new_text)
    assert after_parsed["progress"] == before_parsed["progress"]
    assert after_parsed["main_thread"] == before_parsed["main_thread"]
    assert after_parsed["decisions"] == before_parsed["decisions"]
    assert after_parsed["next_actions"] == before_parsed["next_actions"]

    # 若步驟本身過大無法壓回上限，回 ok=False 且絕不覆寫原檔
    huge_orig = now_f.read_text("utf-8")
    r_impossible = status_mod.archive_project_now("DemoProj", state=state, max_bytes=200)
    assert r_impossible["ok"] is False
    assert now_f.read_text("utf-8") == huge_orig


def test_validate_agentskills_4_checks_and_auto_skill_budget(tmp_path: Path) -> None:
    sroot = tmp_path / "skills"
    bad = sroot / "sample-skill"
    (bad / "references" / "deep").mkdir(parents=True)
    (bad / "references" / "deep" / "sub.md").write_text("# deep\n", encoding="utf-8")
    (bad / "SKILL.md").write_text(
        "---\n"
        "name: sample-skill\n"
        "description: 測試用 skill，非測試不觸發。\n"
        f"compatibility: {'x' * 505}\n"
        "metadata:\n"
        "  ver: 123\n"
        "allowed-tools:\n"
        "  - Bash\n"
        "---\n"
        "參考 [深層文件](references/deep/sub.md)\n",
        encoding="utf-8",
    )
    errs, warns = validate.check_skills(sroot)
    assert any("compatibility" in e for e in errs)
    assert any("metadata" in e for e in errs)
    assert any("allowed-tools" in w for w in warns)
    assert any("深度超過 1 層" in w for w in warns)

    # 確認真倉庫自動 Skill 描述預算收緊至 6 個高頻／護欄技能且 <= 2900 B
    repo_errs, _ = validate.check_skills(ROOT / "engine" / "skills", require_codex_manual_policy=True)
    assert repo_errs == []
    budget_errs, _ = validate.check_budget(ROOT / "data", ROOT / "engine" / "skills")
    assert budget_errs == []
    desc_b, desc_n = validate.auto_skill_desc_bytes(ROOT / "engine" / "skills")
    assert desc_n == 6
    assert desc_b <= 2900


def test_doctor_duplicate_skill_and_writer_code_rev_warn(tmp_path: Path) -> None:
    # 1. 同名 skill 偵測
    sdir = tmp_path / "skills"
    for folder in ("alpha", "alpha-copy"):
        (sdir / folder).mkdir(parents=True)
        (sdir / folder / "SKILL.md").write_text("---\nname: alpha\ndescription: dup\n---\n", encoding="utf-8")
    dups = doctor._find_duplicate_skill_names(sdir)
    assert dups == [("alpha", ["alpha", "alpha-copy"])]

    # 2. W5：snapshot writer.code_rev != HEAD 時報 WARN
    state = tmp_path / "state"
    (state / "cockpit").mkdir(parents=True)
    now_dt = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)
    (state / "cockpit" / "snapshot.json").write_text(
        json.dumps({
            "schema_version": 2,
            "contract_version": "2.1",
            "writer": {"name": "collector", "code_rev": "old1111", "contract_version": "2.1"},
            "generated_at": collector.iso_utc(now_dt),
            "overview_generated_at": collector.iso_utc(now_dt),
            "attention_queue": [],
            "pin_drift": [],
        }),
        encoding="utf-8",
    )
    rows_mismatch = doctor.check_warroom(state, now=now_dt, head_rev="new2222")
    assert any(r["item"] == "cockpit server 版本對帳" and r["status"] == doctor.WARN for r in rows_mismatch)
    rows_match = doctor.check_warroom(state, now=now_dt, head_rev="old1111")
    assert not any(r["item"] == "cockpit server 版本對帳" for r in rows_match)
