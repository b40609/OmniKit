"""測試 doctor.check_t3_settlement_guard：T3 自動封存設定與誤封存／漏球巡檢。"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import doctor


def _init_fake_t3_db(home: Path) -> Path:
    userdata = home / ".t3" / "userdata"
    userdata.mkdir(parents=True, exist_ok=True)
    db = userdata / "statev2.sqlite"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY,
            title TEXT,
            archived_at TEXT,
            deleted_at TEXT,
            payload_json TEXT
        );
        CREATE TABLE scheduled_tasks (
            task_id TEXT PRIMARY KEY,
            title TEXT,
            enabled INTEGER,
            thread_id TEXT,
            next_run_at TEXT
        );
        CREATE TABLE orchestration_command_receipts (
            command_id TEXT,
            aggregate_id TEXT,
            accepted_at TEXT,
            command_type TEXT
        );
        CREATE TABLE orchestration_v2_projection_messages (
            message_id TEXT,
            thread_id TEXT,
            role TEXT,
            search_text TEXT,
            payload_json TEXT
        );
        """
    )
    con.commit()
    con.close()
    return db


def test_skips_when_statev2_db_absent(tmp_path: Path):
    assert doctor.check_t3_settlement_guard(tmp_path) == []


def test_warns_on_default_auto_settle_and_three_leak_modes(tmp_path: Path):
    db = _init_fake_t3_db(tmp_path)
    (tmp_path / ".t3" / "userdata" / "settings.json").write_text(json.dumps({}), encoding="utf-8")

    con = sqlite3.connect(db)
    # 1. 綁未來排程但已封存的對話
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL, NULL, ?)",
        ("t-sched", "統整主控", json.dumps({"settledAt": "2026-11-28T10:00:00Z", "settledOverride": "settled"})),
    )
    con.execute(
        "INSERT INTO scheduled_tasks VALUES (?, ?, 1, ?, ?)",
        ("st-1", "12-01 檢查", "t-sched", "2026-12-01T02:00:00Z"),
    )
    # 2. 近 7 天遭 auto-settle 封存但最後回覆標【等你決定】
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL, NULL, ?)",
        ("t-auto", "評測拍板", json.dumps({"settledAt": "2026-11-27T03:00:00Z", "settledOverride": "settled"})),
    )
    con.execute(
        "INSERT INTO orchestration_command_receipts VALUES (?, ?, ?, ?)",
        ("server:auto-settle:t-auto:1", "t-auto", "2026-11-27T03:00:00Z", "thread.auto-settle"),
    )
    con.execute(
        "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, 'assistant', ?, NULL)",
        ("m-1", "t-auto", "【等你決定】請拍板三項工具去留"),
    )
    # 3. 活躍且掛 open PR 但沒釘選也沒關單對話自動封存
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL, NULL, ?)",
        (
            "t-pr-risk",
            "開 PR 主線",
            json.dumps({"pullRequests": [{"number": 18, "state": "open"}], "pinnedAt": None, "autoSettleDisabledAt": None}),
        ),
    )
    # 4. 應該被忽略的案例：子代理、已釘選 open PR、超過 7 天舊 auto-settle
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL, NULL, ?)",
        (
            "thread:delegated-task:sub-1",
            "子任務失敗",
            json.dumps({"settledAt": "2026-11-28T10:00:00Z", "lineage": {"relationshipToParent": "subagent"}}),
        ),
    )
    con.execute(
        "INSERT INTO orchestration_command_receipts VALUES (?, ?, ?, ?)",
        ("server:auto-settle:sub:1", "thread:delegated-task:sub-1", "2026-11-28T10:00:00Z", "thread.auto-settle"),
    )
    con.execute(
        "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, 'assistant', ?, NULL)",
        ("m-sub", "thread:delegated-task:sub-1", "【卡住】撞 429"),
    )
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL, NULL, ?)",
        (
            "t-pr-safe",
            "已釘選主線",
            json.dumps({"linkedPullRequest": {"number": 19, "state": "open"}, "pinnedAt": "2026-11-28T00:00:00Z"}),
        ),
    )
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL, NULL, ?)",
        ("t-old", "十天前舊對話", json.dumps({"settledAt": "2026-11-15T00:00:00Z", "settledOverride": "settled"})),
    )
    con.execute(
        "INSERT INTO orchestration_command_receipts VALUES (?, ?, ?, ?)",
        ("server:auto-settle:old:1", "t-old", "2026-11-15T00:00:00Z", "thread.auto-settle"),
    )
    con.execute(
        "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, 'assistant', ?, NULL)",
        ("m-old", "t-old", "【等你決定】歷史舊案"),
    )
    con.commit()
    con.close()

    rows = doctor.check_t3_settlement_guard(tmp_path, now=datetime(2026, 11, 29, 2, 0, tzinfo=UTC))
    by_item = {r["item"]: r for r in rows}

    assert by_item["PR 合併自動封存"]["status"] == doctor.WARN
    guard = by_item["誤封存／漏球巡檢"]
    assert guard["status"] == doctor.WARN
    assert "未來排程綁在已封存對話 1 筆" in guard["detail"]
    assert "統整主控" in guard["detail"]
    assert "近 7 天自動封存但標未完結 1 筆" in guard["detail"]
    assert "評測拍板" in guard["detail"]
    assert "掛 open PR 且未釘選防呆 1 筆" in guard["detail"]
    assert "開 PR 主線" in guard["detail"]
    assert "子任務失敗" not in guard["detail"]
    assert "已釘選主線" not in guard["detail"]
    assert "十天前舊對話" not in guard["detail"]


def test_clean_state_reports_ok(tmp_path: Path):
    db = _init_fake_t3_db(tmp_path)
    (tmp_path / ".t3" / "userdata" / "settings.json").write_text(
        json.dumps({"sidebarAutoSettleOnMerge": False}), encoding="utf-8"
    )
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL, NULL, ?)",
        ("t-main", "主線", json.dumps({"pinnedAt": "2026-11-29T00:00:00Z", "pullRequests": [{"number": 1, "state": "open"}]})),
    )
    con.execute(
        "INSERT INTO scheduled_tasks VALUES (?, ?, 1, ?, ?)",
        ("st-1", "定期提醒", "t-main", "2026-12-01T02:00:00Z"),
    )
    con.commit()
    con.close()

    rows = doctor.check_t3_settlement_guard(tmp_path, now=datetime(2026, 11, 29, 2, 0, tzinfo=UTC))
    assert all(r["status"] == doctor.OK for r in rows)
    assert any("0 條異常" in r["detail"] for r in rows)


def test_corrupt_db_and_settings_report_unknown_not_ok(tmp_path: Path):
    userdata = tmp_path / ".t3" / "userdata"
    userdata.mkdir(parents=True)
    (userdata / "settings.json").write_text("{bad json", encoding="utf-8")
    (userdata / "statev2.sqlite").write_text("not a sqlite file", encoding="utf-8")

    rows = doctor.check_t3_settlement_guard(tmp_path)
    assert len(rows) == 2
    assert all(r["status"] == doctor.UNKNOWN for r in rows)
