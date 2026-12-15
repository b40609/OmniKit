"""OmniKit 開發地圖純唯讀資料投影層（engine/cockpit/devmap.py）全隔離測試。

嚴守專案底線：
- 一律透過 homes.isolated_environ 與 tmp_path 隔離，真家目錄零變動。
- 所有範例專案名、帳號與資料皆為假代號，絕不含個人資訊。
- 驗證 100% 純唯讀、盲審隔離、公開核心優雅降級、DAG/環檢測與同檔衝突預警。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / "engine" / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import homes
import inbox
import mem
import mem_gate
import mem_notes

from engine.cockpit import devmap


def _make_isolated_state(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = homes.isolated_environ(home)
    state_dir = home / ".omnikit"
    (state_dir / "status").mkdir(parents=True, exist_ok=True)
    env["OMNIKIT_STATE_DIR"] = str(state_dir)
    return home, state_dir, env


def _write_spec(state_dir: Path, project_id: str, spec_id: str, items: list[dict]) -> Path:
    sdir = state_dir / "status" / project_id / "specs"
    sdir.mkdir(parents=True, exist_ok=True)
    doc = {"spec_version": 1, "id": spec_id, "items": items}
    fp = sdir / f"{spec_id}.md"
    fp.write_text(
        f"# {spec_id}\n\n```json omnikit-spec\n{json.dumps(doc, ensure_ascii=False, indent=2)}\n```\n",
        encoding="utf-8",
    )
    return fp


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            out[p.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns)
    return out


def test_hill_position_priority_and_bounds() -> None:
    up = devmap.compute_hill_position({
        "lane": "active",
        "milestone": {"current_phase": "架構定案（上坡）", "milestones_done": 1, "milestones_total": 4},
        "now": {"progress": {"summary": "還有 3 步，完成 1 步（上坡）"}},
    })
    assert up["side"] == "uphill" and up["source"] == "now_explicit" and 10 <= up["x"] <= 46

    down = devmap.compute_hill_position({
        "lane": "active",
        "milestone": {"current_phase": "收尾", "milestones_done": 7, "milestones_total": 8},
        "now": {"progress": {"summary": "完成 7/8（下坡）"}},
    })
    assert down["side"] == "downhill" and down["source"] == "now_explicit" and 54 <= down["x"] <= 94

    done_all = devmap.compute_hill_position({
        "lane": "active",
        "milestone": {"current_phase": "全部完成", "milestones_done": 5, "milestones_total": 5},
        "now": {},
    })
    assert done_all["side"] == "downhill" and done_all["x"] == 94

    parked = devmap.compute_hill_position({"lane": "parked", "milestone": {}, "now": {}})
    assert parked["side"] == "uphill" and parked["source"] == "lane_fallback" and parked["x"] == 12


def test_spec_dag_ready_frontier_missing_and_cycles(tmp_path: Path) -> None:
    _home, state_dir, env = _make_isolated_state(tmp_path)

    # 1. 顯式 depends_on + 未知依賴不誤進 ready_frontier
    _write_spec(
        state_dir,
        "alpha_app",
        "S-2026-12-15-dag",
        [
            {"id": "D-01", "title": "地基", "passes": True, "evidence": "ok"},
            {"id": "D-02", "title": "可平行一", "depends_on": ["D-01"], "passes": False, "evidence": None},
            {"id": "D-03", "title": "可平行二", "depends_on": ["D-01"], "passes": False, "evidence": None},
            {"id": "D-04", "title": "下游彙整", "depends_on": ["D-02", "D-03"], "passes": False, "evidence": None},
            {"id": "D-05", "title": "引用不存在節點", "depends_on": ["NO-SUCH"], "passes": False, "evidence": None},
        ],
    )
    sp = devmap.build_spec_spine(state_dir, "alpha_app", {"milestone": {"active_spec_id": "S-2026-12-15-dag"}}, env=env)
    assert sp["ready_frontier"] == ["D-02", "D-03"]
    assert sp["cycles"] == []
    by_id = {n["id"]: n for n in sp["nodes"]}
    assert by_id["D-04"]["status"] == "blocked"
    assert by_id["D-05"]["status"] == "blocked"
    assert by_id["D-05"]["missing_depends"] == ["NO-SUCH"]

    # 2. 無顯式 depends_on：依 W1/W2/W3 波次前綴自動推導
    _write_spec(
        state_dir,
        "wave_app",
        "S-2026-12-15-wave",
        [
            {"id": "W1-01", "title": "波一甲", "passes": True, "evidence": "ok"},
            {"id": "W1-02", "title": "波一乙", "passes": True, "evidence": "ok"},
            {"id": "W2-01", "title": "波二甲", "passes": False, "evidence": None},
            {"id": "W2-02", "title": "波二乙", "passes": False, "evidence": None},
            {"id": "W3-01", "title": "波三收口", "passes": False, "evidence": None},
        ],
    )
    sp_w = devmap.build_spec_spine(state_dir, "wave_app", {"milestone": {"active_spec_id": "S-2026-12-15-wave"}}, env=env)
    assert sp_w["ready_frontier"] == ["W2-01", "W2-02"]
    assert any(e["kind"] == "phase_inferred" and e["from"] == "W1-01" and e["to"] == "W2-01" for e in sp_w["edges"])

    # 3. 三節點環依賴：絕不無窮迴圈，環內全標 blocked
    _write_spec(
        state_dir,
        "cyc_app",
        "S-2026-12-15-cyc",
        [
            {"id": "C-01", "title": "環一", "depends_on": ["C-03"], "passes": False, "evidence": None},
            {"id": "C-02", "title": "環二", "depends_on": ["C-01"], "passes": False, "evidence": None},
            {"id": "C-03", "title": "環三", "depends_on": ["C-02"], "passes": False, "evidence": None},
        ],
    )
    sp_c = devmap.build_spec_spine(state_dir, "cyc_app", {"milestone": {"active_spec_id": "S-2026-12-15-cyc"}}, env=env)
    assert len(sp_c["cycles"]) == 1
    assert set(sp_c["cycles"][0]) == {"C-01", "C-02", "C-03"}
    assert sp_c["ready_frontier"] == []

    # 4. 無 spec 回退 NOW.md steps
    sp_now = devmap.build_spec_spine(
        state_dir,
        "now_only",
        {"now": {"progress": {"steps": [{"done": True, "text": "步驟一"}, {"done": False, "text": "步驟二"}, {"done": False, "text": "步驟三"}]}}},
        env=env,
    )
    assert sp_now["source"] == "now"
    assert sp_now["ready_frontier"] == ["NOW-02"]
    assert len(sp_now["nodes"]) == 3


def test_parallel_worktrees_conflicts_and_dirty_detached_preserved(tmp_path: Path) -> None:
    _, state_dir, env = _make_isolated_state(tmp_path)
    repo = tmp_path / "repo"
    wt_main = tmp_path / "wt-main"
    wt_feat = tmp_path / "wt-feat"
    wt_stale_clean = tmp_path / "review-pr10-clean"
    wt_stale_dirty = tmp_path / "review-pr11-dirty"
    for d in (repo, wt_main, wt_feat, wt_stale_clean, wt_stale_dirty):
        d.mkdir(parents=True, exist_ok=True)

    def fake_git(cwd: Path, args: list[str]) -> tuple[int, str]:
        if args[:2] == ["worktree", "list"]:
            return 0, (
                f"worktree {wt_main}\nHEAD aaaaaaa11111\nbranch refs/heads/main\n\n"
                f"worktree {wt_feat}\nHEAD bbbbbbb22222\nbranch refs/heads/feat/x\n\n"
                f"worktree {wt_stale_clean}\nHEAD ccccccc33333\ndetached\n\n"
                f"worktree {wt_stale_dirty}\nHEAD ddddddd44444\ndetached\n"
            )
        if args[:2] == ["status", "--porcelain"]:
            if cwd == wt_main:
                return 0, " M src/core.py\n"
            if cwd == wt_feat:
                return 0, " M src/core.py\n?? src/new.py\n"
            if cwd == wt_stale_dirty:
                return 0, " M src/uncommitted.py\n"
            return 0, ""
        return 1, ""

    proj = {
        "path": str(repo),
        "t3": {
            "available": True,
            "threads": [
                {"thread_id": "t-root", "title": "主線", "status": "running", "is_mainline": True, "open_pr_count": 1},
                {"thread_id": "t-sub", "parent_thread_id": "t-root", "title": "子線", "status": "completed", "is_subagent": True, "open_pr_count": 0},
                {"thread_id": "t-old", "title": "已結案舊線", "status": "completed", "settled": True, "open_pr_count": 0},
            ],
        },
    }
    par = devmap.collect_parallel_topology(proj, state_dir=state_dir, env=env, scan_worktrees=True, git_runner=fake_git)
    assert [t["thread_id"] for t in par["threads"]] == ["t-root", "t-sub"]
    assert par["stale_worktrees_count"] == 1
    # 髒的 detached worktree 不可被隱藏
    assert any(w["path"].endswith("review-pr11-dirty") and w["dirty_count"] == 1 for w in par["worktrees"])
    assert par["file_conflicts"] == [{"file": "src/core.py", "worktrees": ["feat/x", "main"]}]


def test_depth_breadth_isolation_readonly_and_canvas(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: [str(tmp_path / "sandbox-temp")])
    home, state_dir, env = _make_isolated_state(tmp_path)
    repo = tmp_path / "work" / "gamma_lib"
    (repo / "engine" / "site").mkdir(parents=True, exist_ok=True)
    (repo / "engine" / "site" / "map.html").write_text("<!doctype html>", encoding="utf-8")

    # 登記專案至 cockpit/config.json，並以官方函式寫入決策、同域與跨領域踩坑、considered、AI 分支草稿
    (state_dir / "cockpit").mkdir(parents=True, exist_ok=True)
    (state_dir / "cockpit" / "config.json").write_text(
        json.dumps({"projects": [{"id": "gamma_lib", "name": "gamma_lib", "path": str(repo), "domain": "personal"}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    pdir = state_dir / "status" / "gamma_lib"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "NOW.md").write_text(
        "# gamma_lib 2026-12-15\n## 完工路徑\n- [ ] 強化 skill router 與 mcp 驗證\n",
        encoding="utf-8",
    )
    dec = mem.decide(
        state_dir,
        "gamma_lib",
        title="採純唯讀投影契約",
        why="與介面解耦",
        revisit_when="兩週後開頁少於 2 次",
        domain="personal",
        decided_by="user",
        source="使用者原話：純資料層先行",
        env=env,
    )
    pit = mem_notes.write_note(
        state_dir,
        "gamma_lib",
        "pitfall",
        "外部資料庫一律使用 mode=ro 開啟",
        title="勿寫鎖外部 SQLite",
        written_by="agent",
        session="sess-gamma-1",
        domain="personal",
        env=env,
    )
    foreign_pit = mem_notes.write_note(
        state_dir,
        "gamma_lib",
        "pitfall",
        "別領域內部踩坑不應出現",
        title="跨領域機密踩坑",
        written_by="agent",
        session="sess-gamma-2",
        domain="work",
        env=env,
    )
    assert dec["ok"] and pit["ok"] and foreign_pit["ok"]
    rec_c = inbox.record_considered(
        state_dir,
        "gamma_lib",
        [{"text": "自建拖拉白板", "reason": "維護重", "revisit_when": "結構圖不夠用"}],
        provider="codex",
        session_id="sess-gamma-1",
        env=env,
    )
    assert rec_c["ok"] and rec_c["added"] == 1
    (pdir / "devmap-branches.jsonl").write_text(
        "\n".join([
            json.dumps({"id": "b1", "title": "初版標題", "why": "舊因", "kind": "breadth", "state": "draft", "created_at": "2026-12-15T01:00:00"}, ensure_ascii=False),
            json.dumps({"id": "b1", "title": "覆寫後分支", "why": "帶去敏驗證 sk-1234567890abcdef123456", "kind": "parallel", "state": "draft", "created_at": "2026-12-15T02:00:00"}, ensure_ascii=False),
            "not-valid-json",
        ]) + "\n",
        encoding="utf-8",
    )

    # 建立離線假 omnikeep.db（不碰真資料庫）
    ok_dir = tmp_path / "fake_omnikeep"
    ok_dir.mkdir(parents=True, exist_ok=True)
    ok_db = ok_dir / "omnikeep.db"
    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    conn = sqlite3.connect(ok_db)
    conn.execute(
        """
        CREATE TABLE items (
            id TEXT PRIMARY KEY, url TEXT, category_name TEXT, title_l1 TEXT, summary_l1 TEXT,
            tech_tags TEXT, is_starred INTEGER, user_note TEXT, intent TEXT,
            created_at TEXT, updated_at TEXT, content_raw TEXT, citations TEXT,
            deep_analysis TEXT, origin TEXT, source_type TEXT, archived_at TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "ok001", "https://example.test/router", "AI",
            "gamma_lib 專用開源 router 與驗證方法", "分享 gamma_lib 結構化驗證框架",
            json.dumps(["mcp", "skill"]), 1, "lens:method", "lens:method",
            now_iso, now_iso, "https://github.com/example/skill-router", "[]",
            "", "manual", "web", None,
        ),
    )
    conn.commit()
    conn.close()
    (ok_dir / "internalized_ledger.jsonl").write_text(
        json.dumps({"item_id": "old1", "disposition": "internalized", "ts": now_iso}) + "\n"
        + json.dumps({"item_id": "old2", "disposition": "dismissed", "ts": now_iso}) + "\n",
        encoding="utf-8",
    )

    snap = {
        "schema_version": 2,
        "contract_version": "2.1",
        "projects": [
            {
                "id": "gamma_lib",
                "name": "gamma_lib",
                "path": str(repo),
                "lane": "blocked_on_me",
                "block_tier": "urgent_blocked",
                "block_reasons": ["需要拍板"],
                "milestone": {"current_phase": "驗證", "milestones_done": 1, "milestones_total": 3, "pct": 33, "source": "now"},
                "now": {"progress": {"summary": "上坡", "steps": [{"done": True, "text": "完成甲"}, {"done": False, "text": "待做乙"}]}},
                "t3": {"available": False, "threads": []},
            }
        ],
    }

    before_state = _snapshot_tree(state_dir)
    dm = devmap.build_devmap(
        snap,
        state_dir=state_dir,
        env=env,
        home=home,
        scan_worktrees=False,
        include_breadth=True,
        omnikeep_db=ok_db,
    )
    after_state = _snapshot_tree(state_dir)
    assert before_state == after_state, "devmap.py 必須 100% 純唯讀，不可寫動狀態目錄"

    assert dm["capabilities"]["has_omnikeep"] is True
    assert dm["capabilities"]["has_floorplan"] is True
    pg = dm["projects"]["gamma_lib"]
    assert len(pg["depth"]["decisions"]) == 1 and pg["depth"]["decisions"][0]["id"] == dec["id"]
    assert len(pg["depth"]["pitfalls"]) == 1 and pg["depth"]["pitfalls"][0]["id"] == pit["id"]
    assert all("跨領域" not in p["title"] for p in pg["depth"]["pitfalls"])
    assert len(pg["depth"]["considered"]) == 1 and pg["depth"]["considered"][0]["text"] == "自建拖拉白板"
    assert len(pg["breadth"]["ai_branches"]) == 1
    assert pg["breadth"]["ai_branches"][0]["title"] == "覆寫後分支"
    assert "sk-1234567890abcdef123456" not in pg["breadth"]["ai_branches"][0]["why"]
    assert pg["breadth"]["omnikeep_status"] == "ok"
    assert pg["breadth"]["ledger_stats"] == {"internalized": 1, "dismissed": 1}
    assert any(m["id"] == "ok001" for m in pg["breadth"]["omnikeep_matches"])

    # JSON Canvas 1.0 匯出結構驗證
    canvas = devmap.export_json_canvas(pg)
    assert isinstance(canvas.get("nodes"), list) and isinstance(canvas.get("edges"), list)
    assert any(n["type"] == "group" and n["id"] == "grp-spine" for n in canvas["nodes"])

    # 公開核心優雅降級：無 OmniKeep DB 時回 unavailable 不報錯
    dm_plain = devmap.build_devmap(
        snap,
        state_dir=state_dir,
        env=env,
        home=home,
        scan_worktrees=False,
        include_breadth=True,
        omnikeep_db=tmp_path / "missing.db",
    )
    assert dm_plain["capabilities"]["has_omnikeep"] is False
    assert dm_plain["projects"]["gamma_lib"]["breadth"]["omnikeep_status"] == "unavailable"

    # 盲審隔離：OMNIKIT_MEM=off 時記憶與私人廣度全遮罩
    iso_env = {**env, "OMNIKIT_MEM": "off"}
    dm_iso = devmap.build_devmap(
        snap,
        state_dir=state_dir,
        env=iso_env,
        home=home,
        scan_worktrees=False,
        include_breadth=True,
        omnikeep_db=ok_db,
    )
    assert dm_iso["capabilities"]["memory_isolated"] is True
    pg_iso = dm_iso["projects"]["gamma_lib"]
    assert pg_iso["depth"]["isolated"] is True
    assert pg_iso["depth"]["decisions"] == []
    assert pg_iso["depth"]["pitfalls"] == []
    assert pg_iso["breadth"]["omnikeep_status"] == "isolated"
    assert pg_iso["breadth"]["ai_branches"] == []


def test_cli_summary_json_and_canvas(tmp_path: Path, capsys) -> None:
    _, state_dir, _ = _make_isolated_state(tmp_path)
    snap_p = tmp_path / "snap.json"
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "contract_version": "2.1",
                "projects": [
                    {
                        "id": "demo_proj",
                        "name": "demo_proj",
                        "path": "",
                        "lane": "active",
                        "block_tier": "none",
                        "milestone": {"current_phase": "起草", "milestones_done": 1, "milestones_total": 2, "pct": 50},
                        "now": {"progress": {"summary": "下坡", "steps": [{"done": True, "text": "一"}, {"done": False, "text": "二"}]}},
                        "t3": {"available": False, "threads": []},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert devmap.main(["--state-dir", str(state_dir), "--snapshot", str(snap_p), "--no-worktrees", "--no-breadth", "--summary"]) == 0
    out_sum = capsys.readouterr().out
    assert "demo_proj" in out_sum and "Zoom 0" in out_sum

    assert devmap.main(["--state-dir", str(state_dir), "--snapshot", str(snap_p), "--no-worktrees", "--no-breadth", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema_version"] == 1 and "demo_proj" in doc["projects"]

    assert devmap.main(["--state-dir", str(state_dir), "--snapshot", str(snap_p), "--no-worktrees", "--no-breadth", "--export-canvas", "--project", "demo_proj"]) == 0
    canvas = json.loads(capsys.readouterr().out)
    assert len(canvas["nodes"]) >= 5
