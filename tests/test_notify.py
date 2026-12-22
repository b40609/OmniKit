"""W3 出口 1：共用主動推播與門鈴通知模組（engine/scripts/notify.py）隔離回歸測試。"""
from __future__ import annotations

import json
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "engine" / "scripts"
for p in (str(ROOT), str(SCRIPTS), str(ROOT / "engine" / "cockpit")):
    if p not in sys.path:
        sys.path.insert(0, p)

import notify

from engine.cockpit import probes, server

FAKE_TG_TOKEN = "123456789:" + "SAMPLE_TEST_BOT_" + "000001"


class _FakeSystem(probes.System):
    def listeners(self):
        return []

    def process_info(self, _pid):
        return ("dead", None, "")

    def processes(self):
        return []


def test_desktop_toast_escapes_xml_quotes_and_control_chars() -> None:
    captured: list[str] = []
    res = notify.send_desktop(
        "OmniKit <標題> & '單引號'\n換行",
        "A & B <tag> \"雙引號\" '單引號'\r\n下一行",
        env={},
        runner=lambda s: (captured.append(s) or True),
    )
    assert res == {"sent": True, "mode": "desktop", "reason": None}
    ps = captured[0]
    assert "&amp;" in ps and "&lt;tag&gt;" in ps and "&quot;雙引號&quot;" in ps
    assert "''單引號''" in ps
    assert "\n" not in ps and "\r" not in ps


def test_telegram_env_and_local_secret_file_with_token_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 透過本機 loopback HTTP 伺服器做真實 urllib POST 驗收（零外網）
    received: list[tuple[str, dict[str, Any]]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append((self.path, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *_args: Any) -> None:
            return

    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        monkeypatch.setattr(notify, "TELEGRAM_API_BASE", f"http://127.0.0.1:{port}")
        # 1. 私密檔備援讀取
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "notify-secrets.json").write_text(
            json.dumps({"telegram_bot_token": FAKE_TG_TOKEN, "telegram_chat_id": "778899"}),
            encoding="utf-8",
        )
        r_file = notify.send_telegram("門鈴標題", "Alpha 推進", env={}, state_dir=state_dir)
        assert r_file["sent"] is True
        assert received[-1][0] == f"/bot{FAKE_TG_TOKEN}/sendMessage"
        assert received[-1][1]["chat_id"] == "778899"
        assert "Alpha 推進" in received[-1][1]["text"]

        # 2. 環境變數優先於私密檔
        env_tok = "987654321:" + "ENV_PRIORITY_TOK_" + "000002"
        r_env = notify.send_telegram(
            "門鈴標題",
            "Beta 待決",
            env={"OMNIKIT_TELEGRAM_BOT_TOKEN": env_tok, "OMNIKIT_TELEGRAM_CHAT_ID": "112233"},
            state_dir=state_dir,
        )
        assert r_env["sent"] is True
        assert received[-1][0] == f"/bot{env_tok}/sendMessage"
        assert received[-1][1]["chat_id"] == "112233"
    finally:
        httpd.shutdown()
        httpd.server_close()

    # 3. 錯誤訊息絕不外洩 Bot Token
    def fail_poster(url: str, _payload: bytes) -> bool:
        raise RuntimeError(f"connection failed to {url}")

    r_err = notify.send_telegram(
        "門鈴",
        "boom",
        env={"OMNIKIT_TELEGRAM_BOT_TOKEN": FAKE_TG_TOKEN, "OMNIKIT_TELEGRAM_CHAT_ID": "778899"},
        poster=fail_poster,
    )
    assert r_err["sent"] is False
    assert FAKE_TG_TOKEN not in (r_err["reason"] or "")
    assert "[REDACTED]" in (r_err["reason"] or "")


def test_webhook_url_safety_guardrails() -> None:
    for bad_url in (
        "http://example.test/hook",
        "http://localhost.evil.test/hook",
        "ftp://127.0.0.1/hook",
        "javascript:alert(1)",
    ):
        r = notify.send_webhook("t", "m", env={"OMNIKIT_NOTIFY_WEBHOOK_URL": bad_url}, poster=lambda _u, _b: True)
        assert r["sent"] is False, bad_url

    for ok_url in ("https://hooks.example.test/abc", "http://127.0.0.1:9999/hook", "http://localhost:8080/hook"):
        r = notify.send_webhook("t", "m", env={"OMNIKIT_NOTIFY_WEBHOOK_URL": ok_url}, poster=lambda _u, _b: True)
        assert r["sent"] is True, ok_url


def test_detect_transitions_and_24h_dedupe_and_silence_gates(tmp_path: Path) -> None:
    sdir = tmp_path / "state"
    t0 = datetime(2026, 12, 15, 8, 0, 0, tzinfo=UTC)

    snap0 = {
        "projects": [
            {
                "id": "Alpha",
                "name": "Alpha",
                "lane": "active",
                "block_tier": "none",
                "milestone": {"active_spec_id": "S-1", "milestones_done": 1, "milestones_total": 3, "pct": 33, "current_phase": "W1"},
            },
            {
                "id": "StaleOne",
                "name": "StaleOne",
                "lane": "blocked_on_me",
                "block_tier": "stale_pending",
                "block_reasons": ["陳年擱置"],
            },
        ]
    }
    snap1 = {
        "projects": [
            {
                "id": "Alpha",
                "name": "Alpha",
                "lane": "blocked_on_me",
                "block_tier": "urgent_blocked",
                "block_reasons": ["需拍板設計稿"],
                "primary_t3_url": "javascript:alert(1)",  # 惡意連結必被過濾退回本機面板
                "milestone": {"active_spec_id": "S-1", "milestones_done": 2, "milestones_total": 3, "pct": 67, "current_phase": "W2", "next_milestone": "W3"},
            },
            {
                "id": "StaleOne",
                "name": "StaleOne",
                "lane": "blocked_on_me",
                "block_tier": "stale_pending",
                "block_reasons": ["陳年擱置"],
            },
        ]
    }

    # 首次無基準不炸
    assert notify.detect_snapshot_transitions(None, snap1) == []
    evs = notify.detect_snapshot_transitions(snap0, snap1)
    assert [e["event_kind"] for e in evs] == ["urgent_blocked", "milestone_advance"]
    assert all(e["link"] == "http://127.0.0.1:3780/#devmap?project=Alpha" for e in evs)

    # 失敗時不應誤鎖 24h 冷卻
    env_ok = {"OMNIKIT_TELEGRAM_BOT_TOKEN": FAKE_TG_TOKEN, "OMNIKIT_TELEGRAM_CHAT_ID": "998877"}
    r_fail = notify.process_snapshot_doorbell(
        sdir, snap0, snap1, now=t0, env=env_ok, runner=lambda _s: False, poster=lambda _u, _b: False
    )
    assert r_fail["sent"] == 0 and r_fail["deduped"] == 0
    assert not notify.doorbell_state_path(sdir).exists()

    # 首次成功推播（desktop + telegram）
    r_ok = notify.process_snapshot_doorbell(
        sdir, snap0, snap1, now=t0, env=env_ok, runner=lambda _s: True, poster=lambda _u, _b: True
    )
    assert r_ok["sent"] == 2 and r_ok["deduped"] == 0
    assert all(set(item["channels"]) == {"desktop", "telegram"} for item in r_ok["results"])

    # 23 小時內同事件去重
    r_dup = notify.process_snapshot_doorbell(
        sdir, snap0, snap1, now=t0 + timedelta(hours=23), env=env_ok, runner=lambda _s: True, poster=lambda _u, _b: True
    )
    assert r_dup["sent"] == 0 and r_dup["deduped"] == 2

    # 25 小時後可再次推播
    r_again = notify.process_snapshot_doorbell(
        sdir, snap0, snap1, now=t0 + timedelta(hours=25), env=env_ok, runner=lambda _s: True, poster=lambda _u, _b: True
    )
    assert r_again["sent"] == 2 and r_again["deduped"] == 0

    # 新阻塞原因加入應立刻觸發（不受舊指紋阻擋）
    snap2 = json.loads(json.dumps(snap1))
    snap2["projects"][0]["block_reasons"].append("PR #101 待審")
    evs2 = notify.detect_snapshot_transitions(snap1, snap2)
    assert [e["event_kind"] for e in evs2] == ["urgent_blocked"]
    assert "PR #101 待審" in evs2[0]["summary"]

    # 靜默閘門（CI / OMNIKIT_NO_NOTIFY / 記憶與盲審隔離）
    for silent_env in (
        {"CI": "true"},
        {"OMNIKIT_NO_NOTIFY": "1"},
        {"OMNIKIT_MEM": "off"},
        {"OMNIKIT_BLIND_EVAL": "1"},
    ):
        r_s = notify.process_snapshot_doorbell(
            sdir, snap0, snap1, now=t0 + timedelta(hours=80), env=silent_env, runner=lambda _s: True, poster=lambda _u, _b: True
        )
        assert r_s["silenced"] is True and r_s["sent"] == 0, silent_env


def _snap(reasons: list[str] | None, done: int = 1) -> dict[str, Any]:
    blocked = reasons is not None
    return {
        "projects": [
            {
                "id": "Alpha",
                "name": "Alpha",
                "lane": "blocked_on_me" if blocked else "active",
                "block_tier": "urgent_blocked" if blocked else "none",
                "block_reasons": reasons or [],
                "milestone": {"active_spec_id": "S-1", "milestones_done": done, "milestones_total": 3},
            }
        ]
    }


@pytest.mark.parametrize(
    ("before", "after", "rings"),
    [
        (["3 件等你決定"], ["2 件等你決定"], False),
        (["2 件等你決定"], ["3 件等你決定"], True),
        (["2 組樣品待挑選：首頁"], ["1 組樣品待挑選：設定頁"], False),
        (["1 組樣品待挑選：首頁"], ["1 組樣品待挑選：設定頁"], True),
        (["1 條對話等待回覆"], ["1 條對話等待回覆（1 條末句標【等你決定】或【卡住】）"], False),
        (["3 件等你決定"], ["2 件等你決定", "1 條對話異常中斷"], True),
    ],
)
def test_reason_count_drop_does_not_ring(before: list[str], after: list[str], rings: bool) -> None:
    assert bool(notify.detect_snapshot_transitions(_snap(before), _snap(after))) is rings


def test_failed_doorbell_is_retried_with_backoff_then_cleared(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 15, 8, 0, 0, tzinfo=UTC)
    calls: list[str] = []
    blocked = _snap(["1 件等你決定"])

    def ring(prev: dict[str, Any], curr: dict[str, Any], minutes: float, ok: bool) -> dict[str, Any]:
        return notify.process_snapshot_doorbell(
            tmp_path, prev, curr, channels=["desktop"], now=t0 + timedelta(minutes=minutes), env={},
            runner=lambda s: (calls.append(s) or ok),
        )

    assert ring(_snap(None), blocked, 0, False)["sent"] == 0
    assert ring(blocked, blocked, 1, False)["sent"] == 0 and len(calls) == 2  # 下一輪就補發
    ring(blocked, blocked, 2, True)
    assert len(calls) == 2  # 連續失敗後拉長間隔
    assert ring(blocked, blocked, 6, True)["sent"] == 1
    ring(blocked, blocked, 7, True)
    assert len(calls) == 3  # 送達後不再重送


def test_pending_doorbell_dropped_when_resolved_expired_or_unconfigured(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 15, 8, 0, 0, tzinfo=UTC)
    blocked, clear = _snap(["1 件等你決定"]), _snap(None)

    def ring(sub: str, prev: dict[str, Any], curr: dict[str, Any], hours: float, ok: bool, channel: str = "desktop") -> dict[str, Any]:
        return notify.process_snapshot_doorbell(
            tmp_path / sub, prev, curr, channels=[channel], now=t0 + timedelta(hours=hours), env={}, runner=lambda _s: ok,
        )

    ring("resolved", clear, blocked, 0, False)
    assert ring("resolved", blocked, clear, 1, True)["events"] == 0
    ring("expired", clear, blocked, 0, False)
    assert ring("expired", blocked, blocked, 25, True)["events"] == 0
    # 沒設定 Telegram：不排補發，不留檔
    ring("unset", clear, blocked, 0, False, "telegram")
    assert not notify.doorbell_pending_path(tmp_path / "unset").exists()


def test_isolation_flags_and_shared_mute_file_silence_doorbell(tmp_path: Path) -> None:
    sent: list[str] = []

    def ring(env: dict[str, str]) -> dict[str, Any]:
        return notify.process_snapshot_doorbell(
            tmp_path, _snap(None), _snap(["1 件等你決定"]), channels=["desktop"], env=env, runner=lambda s: (sent.append(s) or True),
        )

    for flag in ("OMNIKIT_BLIND", "OMNIKIT_EVAL_ISOLATED"):
        assert ring({flag: "1"})["silenced"] is True, flag
    mute = tmp_path / "notify" / "mute.json"
    mute.parent.mkdir(parents=True)
    mute.write_text('{"all": true}', encoding="utf-8")
    assert ring({})["silenced"] is True and sent == []
    mute.write_text('{"all": false}', encoding="utf-8")
    assert ring({})["sent"] == 1


def test_cockpit_poller_triggers_doorbell_and_survives_notify_errors(tmp_path: Path) -> None:
    home = tmp_path / "home"
    state = tmp_path / "state"
    (home / ".omnikit").mkdir(parents=True)
    (state / "status" / "Alpha").mkdir(parents=True)
    now_file = state / "status" / "Alpha" / "NOW.md"
    now_file.write_text(
        "# Alpha 2026-12-15 15:00\n## 完工路徑\nW1 還有 2 步，完成 1 步（上坡）\n",
        encoding="utf-8",
    )

    # 1. 隔離家目錄未注入 notify mock -> 靜默不碰宿主
    app_iso = server.CockpitApp(
        state_dir=state,
        home_dir=home,
        default_repo_root=None,
        t3_runner=lambda _p: [],
        cache_ttl=0,
        allowed_hosts=set(),
        probe_system=_FakeSystem(),
    )
    app_iso.poll_once()
    assert not notify.doorbell_state_path(state).exists()

    # 2. 注入 mock runner & poster：第 1 輪建基準、第 2 輪跳變（進度 + 新待決）觸發推播、第 3 輪 24h 去重
    sent_desktop: list[str] = []
    sent_tg: list[tuple[str, bytes]] = []
    app = server.CockpitApp(
        state_dir=state,
        home_dir=home,
        default_repo_root=None,
        t3_runner=lambda _p: [],
        cache_ttl=0,
        allowed_hosts=set(),
        probe_system=_FakeSystem(),
        notify_runner=lambda s: (sent_desktop.append(s) or True),
        notify_poster=lambda u, b: (sent_tg.append((u, b)) or True),
        notify_env={"OMNIKIT_TELEGRAM_BOT_TOKEN": FAKE_TG_TOKEN, "OMNIKIT_TELEGRAM_CHAT_ID": "556677"},
    )
    app.poll_once()
    assert sent_desktop == [] and sent_tg == []

    now_file.write_text(
        "# Alpha 2026-12-15 15:10\n"
        "## 完工路徑\nW2 還有 1 步，完成 2 步（下坡）\n"
        "## 等使用者決定的事\n- 拍板正式上線\n",
        encoding="utf-8",
    )
    app.poll_once()
    assert len(sent_desktop) == 2 and len(sent_tg) == 2
    st = app.poller_status()
    assert st["doorbell"]["last_sent_count"] == 2
    assert st["doorbell"]["last_error"] is None
    assert FAKE_TG_TOKEN not in json.dumps(st, ensure_ascii=False)

    # 第 3 輪無變化不重推
    app.poll_once()
    assert len(sent_desktop) == 2 and len(sent_tg) == 2

    # 3. 推播層拋例外絕不可拖垮 poll_once 或阻斷心跳續寫
    def explode_runner(_s: str) -> bool:
        raise RuntimeError(f"boom {FAKE_TG_TOKEN}")

    app_err = server.CockpitApp(
        state_dir=state,
        home_dir=home,
        default_repo_root=None,
        t3_runner=lambda _p: [],
        cache_ttl=0,
        allowed_hosts=set(),
        probe_system=_FakeSystem(),
        notify_runner=explode_runner,
        notify_env={},
    )
    runtime = app_err.poll_once()
    assert runtime["generated_at"]
    assert app_err.poller_heartbeat_path().is_file()
    assert FAKE_TG_TOKEN not in json.dumps(app_err.poller_status(), ensure_ascii=False)
