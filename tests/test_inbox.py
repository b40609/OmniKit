"""W1-03 與 W1-04 回歸測試：inbox.collect_project_milestone 結構化全局里程碑與三家 SessionStart Hook 對齊／盲審隔離。

全程於隔離暫存目錄執行，絕不碰觸真實家目錄。
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
for _p in (str(ROOT), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import homes
import inbox
import mem
import mem_gate
import mem_hook
import t3_watch
import warroom_hook


@pytest.fixture(autouse=True)
def _isolate_temp_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_temp = tmp_path / "sys_temp"
    fake_temp.mkdir(exist_ok=True)
    roots = [mem_gate._norm_raw(fake_temp), mem_gate._norm_real(fake_temp)]
    monkeypatch.setattr(mem_gate, "_temp_roots", lambda _env: roots)


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch):
    with tempfile.TemporaryDirectory(prefix="w1i") as d:
        base = Path(d)
        fake_home = base / "home"
        fake_home.mkdir(parents=True)
        for k in homes.CONFIG_ENV_VARS:
            monkeypatch.delenv(k, raising=False)
        for k in ("OMNIKIT_BLIND", "OMNIKIT_EVAL_ISOLATED", "OMNIKIT_NO_NOTIFY", "OMNIKIT_MEM", "OMNIKIT_WARROOM_HOOK"):
            monkeypatch.delenv(k, raising=False)
        env = homes.isolated_environ(fake_home)
        state = fake_home / ".omnikit"
        env["OMNIKIT_STATE_DIR"] = str(state)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        yield base, fake_home, state, env


def test_w1_03_milestone_picks_active_spec_and_extracts_phase_heading(isolated_env) -> None:
    _base, _home, state, _env = isolated_env
    pdir = state / "status" / "OmniKit"
    sdir = pdir / "specs"
    sdir.mkdir(parents=True)

    # 舊規格已 100% 完成
    (sdir / "S-2026-12-01-old-done.md").write_text(
        "# S-2026-12-01-old-done：舊版記憶核心\n```json omnikit-spec\n"
        + json.dumps({
            "id": "S-2026-12-01-old-done",
            "items": [
                {"id": "B2-01", "title": "舊項 1", "passes": True, "evidence": "pytest ok"},
                {"id": "B2-02", "title": "舊項 2", "passes": True, "evidence": "pytest ok"},
            ],
        }, ensure_ascii=False)
        + "\n```\n",
        encoding="utf-8",
    )

    # 新活躍規格（1/4 完成，下一項 W1-02 落在 ### W1 標題區段）
    (sdir / "S-2026-12-14-three-outlets.md").write_text(
        "# S-2026-12-14-three-outlets：進度可視化三出口\n\n"
        "### W1：共用真相源地基 ＋ 出口 3（T3 對話內路標）\n- 細節\n\n"
        "### W2：出口 2（:3780 總覽常駐）\n- 細節\n\n"
        "```json omnikit-spec\n"
        + json.dumps({
            "id": "S-2026-12-14-three-outlets",
            "items": [
                {"id": "W1-01", "title": "忽略 HTML 註解", "passes": True, "evidence": "0 筆含 <!--"},
                {"id": "W1-02", "title": "紅燈疲勞降噪", "passes": False},
                {"id": "W2-01", "title": ":3780 總覽頁", "passes": False},
                {"id": "W3-01", "title": "Toast+Telegram 推播", "passes": False},
            ],
        }, ensure_ascii=False)
        + "\n```\n",
        encoding="utf-8",
    )
    (pdir / "NOW.md").write_text(
        "# OmniKit\n- 更新時間：2026-12-14 19:30\n\n## 下一步\n- 【agent】推進 [三出口](specs/S-2026-12-14-three-outlets.md)\n",
        encoding="utf-8",
    )

    ms = inbox.collect_project_milestone(state, "OmniKit", lane="active")
    assert ms["status"] == "ok"
    assert ms["source"] == "spec+now"
    assert ms["active_spec_id"] == "S-2026-12-14-three-outlets"
    assert ms["current_phase"] == "W1：共用真相源地基 ＋ 出口 3（T3 對話內路標）"
    assert ms["milestones_done"] == 1
    assert ms["milestones_total"] == 4
    assert ms["pct"] == 25
    assert ms["next_milestone"] == "W1-02: 紅燈疲勞降噪"
    assert ms["ball_owner"] == "agent"


def test_w1_03_milestone_falls_back_to_now_md_when_all_specs_done_or_absent(isolated_env) -> None:
    _base, _home, state, _env = isolated_env
    pdir = state / "status" / "PureNowProj"
    pdir.mkdir(parents=True)
    (pdir / "NOW.md").write_text(
        "# PureNowProj\n- 更新時間：2026-12-14 18:00\n\n"
        "## 完工路徑\nP0-B 還有 1 步，完成 3 步（下坡）\n"
        "- [x] 完成 OAuth2 配對\n"
        "- [ ] 接入 Cloudflare Free Zone 正式 Tunnel\n\n"
        "## 下一步\n- 【等使用者】確認自有網域 NS 指向\n",
        encoding="utf-8",
    )

    ms = inbox.collect_project_milestone(state, "PureNowProj", lane="blocked_on_me")
    assert ms["status"] == "ok"
    assert ms["source"] == "now"
    assert "P0-B 還有 1 步" in ms["current_phase"]
    assert ms["milestones_done"] == 3
    assert ms["milestones_total"] == 4
    assert ms["pct"] == 75
    assert ms["next_milestone"] == "接入 Cloudflare Free Zone 正式 Tunnel"
    assert ms["ball_owner"] == "user"

    # 無 NOW.md 且無 spec 時回 source == "none"
    (state / "status" / "EmptyProj").mkdir(parents=True)
    ms_empty = inbox.collect_project_milestone(state, "EmptyProj")
    assert ms_empty["status"] == "ok" and ms_empty["source"] == "none" and ms_empty["pct"] is None


def test_w1_04_three_provider_hooks_emit_needs_me_and_milestone_and_obey_g1_g7(isolated_env) -> None:
    base, fake_home, state, env = isolated_env
    proj = base / "repos" / "DemoApp"
    proj.mkdir(parents=True)
    (state / "cockpit").mkdir(parents=True)
    (state / "status" / "DemoApp").mkdir(parents=True)
    (state / "cockpit" / "config.json").write_text(
        json.dumps({"projects": [{"id": "DemoApp", "path": str(proj), "domain": "personal"}]}),
        encoding="utf-8",
    )
    mem.decide(
        state,
        "DemoApp",
        title="採用三出口進度架構",
        why="消除紅燈疲勞",
        revisit_when="上線 2 週後檢視",
        domain="personal",
    )

    ref_now = datetime.now(UTC)
    now_iso = ref_now.isoformat()
    snap_doc = {
        "schema_version": 2,
        "contract_version": "2.1",
        "generated_at": now_iso,
        "overview_generated_at": now_iso,
        "projects": [{
            "id": "DemoApp",
            "name": "DemoApp",
            "path": str(proj),
            "lane": "active",
            "milestone": {
                "current_phase": "W1 地基與路標",
                "milestones_done": 3,
                "milestones_total": 8,
                "pct": 37,
                "next_milestone": "W1-04: 三家 Hook",
                "ball_owner": "agent",
                "source": "spec+now",
            },
        }],
        "attention_queue": [{
            "kind": "needs_me",
            "project_id": "OtherProj",
            "project_name": "OtherProj",
            "thread_id": "t-need",
            "title": "確認網域切換",
            "is_mainline": True,
            "status_tag": "【等你決定】",
            "reason": "末句【等你決定】",
            "provider_instance_id": "claude",
            "model": "claude-opus",
            "updated_at": now_iso,
            "open_url": None,
        }],
        "running_threads": [],
        "sick_threads": [],
        "pin_drift": [],
    }
    (state / "cockpit" / "snapshot.json").write_text(json.dumps(snap_doc, ensure_ascii=False), encoding="utf-8")

    # 1. Claude：warroom_hook.py（<= 600 B，同時含 needs_me 與本案里程碑）
    claude_in = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(proj)})
    c_raw = warroom_hook.decide(claude_in, env=env, now=ref_now)
    assert 0 < len(c_raw.encode("utf-8")) <= warroom_hook.MAX_BYTES
    assert "systemMessage" not in json.loads(c_raw)
    c_ctx = json.loads(c_raw)["hookSpecificOutput"]["additionalContext"]
    assert "輪到你" in c_ctx and "確認網域切換" in c_ctx and "3/8(37%)" in c_ctx

    # 2. Codex：t3_watch.py（零改 config.toml 指令字串，_warroom_for_codex + run 整合輸出 <= 2800 B）
    codex_in = json.dumps({
        "hook_event_name": "SessionStart",
        "source": "startup",
        "cwd": str(proj),
        "transcript_path": str(fake_home / ".codex" / "sessions" / "rollout-1.jsonl"),
    })
    rc_cx, cx_raw = t3_watch.run(lambda: None, stdin_text=codex_in)
    assert rc_cx == 0 and 0 < len(cx_raw.encode("utf-8")) <= t3_watch.MAX_OUTPUT_BYTES
    assert "systemMessage" not in json.loads(cx_raw)
    cx_ctx = json.loads(cx_raw)["hookSpecificOutput"]["additionalContext"]
    assert "採用三出口進度架構" in cx_ctx
    assert "輪到你" in cx_ctx and "3/8(37%)" in cx_ctx

    # 3. Antigravity：mem_hook.py（injectSteps 同時含熱頭與戰情里程碑，守 <= 2000 B）
    agy_in = json.dumps({"hookEventName": "SessionStart", "workspacePaths": [str(proj)]})
    agy_raw = mem_hook.handle_start(agy_in, env=env, state_dir=state, home=fake_home)
    assert 0 < len(agy_raw.encode("utf-8")) <= mem_hook.MAX_JSON_WITH_NOTICE_BYTES
    agy_steps = [s["systemMessage"]["systemMessage"] for s in json.loads(agy_raw)["injectSteps"]]
    assert len(agy_steps) == 2
    assert "採用三出口進度架構" in agy_steps[0]
    assert "輪到你" in agy_steps[1] and "3/8(37%)" in agy_steps[1]

    # 4. 盲審與隔離閘門（G3 scratch、OMNIKIT_WARROOM_HOOK=off、OMNIKIT_MEM=off、OMNIKIT_BLIND=1）全數嚴格靜默
    scratch_dir = fake_home / ".t3" / "scratch" / "blind-review-1"
    scratch_dir.mkdir(parents=True)
    assert warroom_hook.decide(json.dumps({"cwd": str(scratch_dir)}), env=env, now=ref_now) == ""
    assert mem_hook.handle_start(
        json.dumps({"hookEventName": "SessionStart", "workspacePaths": [str(scratch_dir)]}),
        env=env, state_dir=state, home=fake_home,
    ) == ""
    for off_env in (
        {**env, "OMNIKIT_WARROOM_HOOK": "off"},
        {**env, "OMNIKIT_MEM": "off"},
        {**env, "OMNIKIT_BLIND": "1"},
        {**env, "OMNIKIT_EVAL_ISOLATED": "1"},
    ):
        assert warroom_hook.decide(claude_in, env=off_env, now=ref_now) == ""
        assert t3_watch._warroom_for_codex(codex_in, env=off_env, state_dir=state, home=fake_home) == ""
        # G1 同時關閉熱頭與戰情，三家均不得注入。
        assert mem_hook.handle_start(agy_in, env=off_env, state_dir=state, home=fake_home) == ""

    silent = {**env, "OMNIKIT_NO_NOTIFY": "1"}
    assert warroom_hook.decide(claude_in, env=silent, now=ref_now) == ""
    assert t3_watch._warroom_for_codex(codex_in, env=silent, state_dir=state, home=fake_home) == ""
    assert mem_hook._warroom_for_agy(json.loads(agy_in), env=silent, state_dir=state, home=fake_home) is None


def test_w1_04_milestone_survives_long_titles_and_empty_queue() -> None:
    proj = {"name": "範例專案" * 6, "milestone": {
        "source": "now", "current_phase": "驗收" * 24, "milestones_done": 2, "milestones_total": 5,
        "pct": 40, "next_milestone": "檢查" * 30, "ball_owner": "agent",
    }}
    item = {"kind": "needs_me", "project_name": "專案" * 16, "title": "核對" * 30, "status_tag": "【等你決定】"}
    for queue in ([], [item] * 3):
        raw = warroom_hook.build_output({"attention_queue": queue}, proj=proj)
        assert 0 < len(raw.encode()) <= warroom_hook.MAX_BYTES
        ctx = json.loads(raw)["hookSpecificOutput"]["additionalContext"]
        assert "2/5(40%)" in ctx and "開場" in ctx
        if queue:
            assert "輪到你" in ctx and "核對" in ctx
