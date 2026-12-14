"""W1-01 與 W1-02 回歸測試：collector.py parse_now_md HTML 註解過濾與球權紅燈疲勞分級降噪。

全程於隔離暫存目錄執行，絕不碰觸真實家目錄或真實 t3 子行程。
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
for _p in (str(ROOT), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import homes

from engine.cockpit import collector

REF_NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def isolated_workspace(monkeypatch: pytest.MonkeyPatch):
    with tempfile.TemporaryDirectory(prefix="w1c") as d:
        base = Path(d)
        fake_home = base / "home"
        fake_home.mkdir(parents=True)
        for k in homes.CONFIG_ENV_VARS:
            monkeypatch.delenv(k, raising=False)
        # 固定在 NOW.md 之前，避免測試執行日觸發 Git 對帳提醒。
        for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            monkeypatch.setenv(key, "2026-12-01T00:00:00+00:00")
        for k, v in homes.isolated_environ(fake_home).items():
            monkeypatch.setenv(k, v)
        state = fake_home / ".omnikit"
        monkeypatch.setenv("OMNIKIT_STATE_DIR", str(state))
        yield base, state


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for args in (
        ["git", "-c", "core.longpaths=true", "init", "-q", "--template="],
        ["git", "-c", "core.longpaths=true", "config", "core.longpaths", "true"],
        ["git", "-c", "core.longpaths=true", "config", "user.name", "Test"],
        ["git", "-c", "core.longpaths=true", "config", "user.email", "test@example.invalid"],
    ):
        subprocess.run(args, cwd=str(path), check=True, capture_output=True)
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "-c", "core.longpaths=true", "add", "README.md"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "-c", "core.longpaths=true", "commit", "-q", "-m", "init"], cwd=str(path), check=True, capture_output=True)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _mk_thread(tid: str, status: str, *, updated: datetime, **extra) -> dict:
    return {
        "threadId": tid,
        "title": f"th-{tid}",
        "status": status,
        "settled": False,
        "itemCount": 20,
        "updatedAt": _iso(updated),
        "createdAt": _iso(updated - timedelta(hours=1)),
        "providerInstanceId": "antigravity_main",
        "model": "gemini-4-carbon",
        "link": f"https://app.t3.codes/threads/env/{tid}",
        "pinned": False,
        "snoozed": False,
        **extra,
    }


# ---------------- W1-01：parse_now_md 忽略單行與多行 HTML 註解 ----------------


def test_w1_01_parse_now_md_ignores_single_and_multiline_html_comments() -> None:
    now_text = """# Demo 狀態板
- 更新時間：2026-12-14 19:00:00+08:00
- 專案路徑：`C:\\dev\\Demo`

## 完工路徑
<!--
還有 9 步，完成 9 步（舊草稿註解不應被讀進進度）
- [ ] 假步驟 A
-->
還有 2 步，完成 1 步（下坡）
- [x] 第一步 <!-- 行內備註 -->
- [ ] 第二步

## 目前結論

<!-- omnikit-mem:decisions:begin -->
- `D-20261214-01`（2026-12-14｜personal）：**進度可視化改採單一真相源三出口** — 真正定案內容
<!--
- 註解掉的舊結論不應出現
-->
<!-- omnikit-mem:decisions:end -->

## 不滿意待改
<!--
- [ ] 註解內的假不滿意 -> 假痛點 -> 假標準
-->
- [ ] 真實待改 -> 痛點 -> 標準

## 等使用者決定的事
<!-- 單行待決註解 -->
<!--
- 多行註解裡的假待決事項
-->
- 無

## 下一步
<!--
- 【等使用者】被註解掉的舊下一步
-->
- 【agent】推進 W1 實作 <!-- review_on: 2026-12-28 -->
"""
    parsed = collector.parse_now_md(now_text)
    assert parsed["progress"]["done"] == 1
    assert parsed["progress"]["total"] == 3
    assert len(parsed["progress"]["steps"]) == 2
    assert parsed["progress"]["steps"][0]["text"] == "第一步"
    assert len(parsed["conclusions"]) == 1
    assert "<!--" not in parsed["conclusions"][0]
    assert "D-20261214-01" in parsed["conclusions"][0]
    assert len(parsed["critiques"]) == 1
    assert parsed["critiques"][0]["symptom"] == "真實待改"
    assert parsed["decisions"] == []
    assert parsed["next_action"] == {"text": "【agent】推進 W1 實作", "owner": "agent"}


def test_w1_01_unclosed_orphan_html_comment_line_does_not_swallow_rest() -> None:
    broken_comment = (
        "# Orphan\n\n## 目前結論\n<!-- omnikit-mem:decisions:begin\n- 即使上方少寫閉合箭頭仍可讀出結論\n"
    )
    parsed = collector.parse_now_md(broken_comment)
    assert parsed["conclusions"] == ["即使上方少寫閉合箭頭仍可讀出結論"]
    assert all("<!--" not in c for c in parsed["conclusions"])


# ---------------- W1-02：球權紅燈疲勞分級與【進行中】不誤歸高優紅燈 ----------------


def test_w1_02_owner_tag_precedence_prevents_in_progress_false_red_light() -> None:
    # 開頭標【進行中】或【agent】時，即使內文提及「等你決定／待拍板／人工」亦屬 agent 球權
    assert collector._parse_owner("【進行中】修補【等你決定】紅燈疲勞與待拍板收件匣") == "agent"
    assert collector._parse_owner("【agent】整理待拍板清單與人工驗收報表") == "agent"
    assert collector._parse_owner("【已完成（2026-12-14）】使用者已人工確認完畢") == "unassigned"
    assert collector._parse_owner("【等使用者】確認 agent 產出的兩組預覽稿") == "user"
    assert collector._parse_owner("【使用者】簽核 Muse 實帳 #2") == "user"


def test_w1_02_urgent_vs_stale_pending_and_active_in_progress_denoising(isolated_workspace) -> None:
    base, state = isolated_workspace

    # 1. UrgentLive：新鮮使用者待決 -> urgent_blocked / blocked_on_me
    p_urgent = base / "UrgentLive"
    _init_repo(p_urgent)
    (state / "status" / "UrgentLive").mkdir(parents=True)
    (state / "status" / "UrgentLive" / "NOW.md").write_text(
        f"# UrgentLive\n- 更新時間：2026-12-14 19:30:00+08:00\n- 專案路徑：`{p_urgent}`\n\n"
        "## 等使用者決定的事\n- 拍板正式網域方案\n\n## 下一步\n- 【等使用者】確認網域 NS 切換\n",
        encoding="utf-8",
    )

    # 2. StaleIdle：閒置 11 天（> parked_days=3）且無 live T3 阻擋 -> stale_pending / parked（不亮紅燈）
    (state / "status" / "StaleIdle").mkdir(parents=True)
    (state / "status" / "StaleIdle" / "NOW.md").write_text(
        "# StaleIdle\n- 更新時間：2026-12-03 10:00:00+08:00\n- 專案路徑：`Z:\\remote\\StaleIdle`\n\n"
        "## 等使用者決定的事\n- 11 天前擱置的選稿\n\n## 下一步\n- 【等使用者】回覆編號\n",
        encoding="utf-8",
    )

    # 3. StaleNowWithHarvest：T3 1 小時前已【完成待收尾】，但 NOW.md 是 5 天前舊文字待決 -> stale_pending / ready_to_settle
    p_harvest = base / "StaleNowWithHarvest"
    _init_repo(p_harvest)
    (state / "status" / "StaleNowWithHarvest").mkdir(parents=True)
    (state / "status" / "StaleNowWithHarvest" / "NOW.md").write_text(
        f"# StaleNowWithHarvest\n- 更新時間：2026-12-09 09:00:00+08:00\n- 專案路徑：`{p_harvest}`\n\n"
        "## 等使用者決定的事\n- 5 天前的舊待決\n\n## 下一步\n- 【等使用者】舊步驟\n",
        encoding="utf-8",
    )

    # 4. ActiveInProgress：NOW.md 最新球權為【agent】且有 running/【進行中】對話，背景留有次要待決與更早的歷史獨立舊對話 -> active_deferred / active
    p_active = base / "ActiveInProgress"
    _init_repo(p_active)
    (state / "status" / "ActiveInProgress").mkdir(parents=True)
    (state / "status" / "ActiveInProgress" / "NOW.md").write_text(
        f"# ActiveInProgress\n- 更新時間：2026-12-14 19:50:00+08:00\n- 專案路徑：`{p_active}`\n"
        "- 主線對話：t3-thread://v2/env/act-main\n\n"
        "## 等使用者決定的事\n- 次要背景擱置題目\n\n"
        "## 下一步\n- 【進行中】推動 W1 主線開發並驗證【等你決定】降噪\n",
        encoding="utf-8",
    )

    threads_map = {
        "StaleNowWithHarvest": [_mk_thread("h-1", "completed", updated=REF_NOW - timedelta(hours=1))],
        "ActiveInProgress": [
            _mk_thread("act-main", "idle", updated=REF_NOW - timedelta(minutes=5)),
            _mk_thread("act-worker", "running", updated=REF_NOW - timedelta(minutes=2)),
            _mk_thread("old-branch", "completed", updated=REF_NOW - timedelta(hours=10)),
        ],
    }
    replies_map = {
        "h-1": "【完成待收尾】PR 已開立",
        "act-main": "【進行中】已派工 W1 子線執行中",
        "old-branch": "【等你決定】10 小時前已由主線接手合併的舊支線",
    }

    ov = collector.collect_overview(
        state,
        now=REF_NOW,
        default_repo_root=None,
        t3_runner=lambda p: threads_map.get(p.name, []),
        t3_show_runner=replies_map.get,
        runtime={"generated_at": _iso(REF_NOW), "projects": {}},
        accounts_collector=lambda *_a, **_k: {"available": False, "error": "skip"},
        omnikeep_db=base / "missing.db",
        omnikeep_ledger=base / "missing.jsonl",
    )
    by = {p["id"]: p for p in ov["projects"]}

    for pid, project in by.items():
        assert project["live_block"] == (project["lane"] == "blocked_on_me")
        b2_ms = ov["b2"]["projects"][pid.casefold()]["milestone"]
        assert b2_ms == {**project["milestone"], "status": "ok", "reason": None}

    assert by["UrgentLive"]["lane"] == "blocked_on_me"
    assert by["UrgentLive"]["block_tier"] == "urgent_blocked"

    assert by["StaleIdle"]["lane"] == "parked"
    assert by["StaleIdle"]["block_tier"] == "stale_pending"
    assert by["StaleIdle"]["block_reasons"] == []
    assert any("陳年擱置" in r for r in by["StaleIdle"]["stale_block_reasons"])

    assert by["StaleNowWithHarvest"]["lane"] == "ready_to_settle"
    assert by["StaleNowWithHarvest"]["block_tier"] == "stale_pending"

    assert by["ActiveInProgress"]["stale_reasons"] == []
    assert by["ActiveInProgress"]["lane"] == "active"
    assert by["ActiveInProgress"]["block_tier"] == "active_deferred"
    assert by["ActiveInProgress"]["health"] == "on_track"
    assert by["ActiveInProgress"]["block_reasons"] == []
    assert "old-branch" in by["ActiveInProgress"]["stale_waiting_thread_ids"]

    # 總計 4 案只亮 1 顆真紅燈，戰情佇列也不被陳年／已接手舊支線洗版
    assert ov["summary"]["blocked_on_me"] == 1
    assert ov["summary"]["stale_pending"] == 3
    needs_ids = [it["project_id"] for it in ov["attention_queue"] if it["kind"] == "needs_me"]
    assert needs_ids == ["UrgentLive"]


@pytest.mark.parametrize(("status", "tag", "minutes"), [
    ("waiting", "", 600), ("failed", "", 600), ("completed", "【卡住】", 1), ("idle", "【等你決定】", 1),
])
def test_live_block_overrides_running_and_manual_park(isolated_workspace, status, tag, minutes) -> None:
    base, state = isolated_workspace
    pdir = state / "status" / "Demo"
    pdir.mkdir(parents=True)
    (pdir / "NOW.md").write_text(
        "# Demo\n- 更新時間：2026-12-14 19:50:00+08:00\n\n## 下一步\n- 【agent】推進\n", encoding="utf-8",
    )
    threads = [
        _mk_thread("work", "running", updated=REF_NOW),
        _mk_thread("urgent", status, updated=REF_NOW - timedelta(minutes=minutes)),
    ]
    p = collector.collect_project(
        {"id": "Demo", "path": str(base), "manual_parked": True},
        state_dir=state, cfg=collector.DEFAULT_CONFIG, now=REF_NOW,
        t3_runner=lambda _p: threads, t3_show_runner=lambda _tid: tag,
    )
    assert p["live_block"] and p["block_tier"] == "urgent_blocked"
    assert p["lane"] == "blocked_on_me" and p["milestone"]["ball_owner"] == "user"
    assert p["stale_waiting_thread_ids"] == []
