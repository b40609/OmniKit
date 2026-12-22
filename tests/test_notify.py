"""W3 出口 1：共用主動推播與門鈴通知模組（engine/scripts/notify.py）隔離回歸測試。"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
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


# 每一種 PowerShell 會當成單引號的字元，都試著提早結束字串、執行指令
_HOSTILE = [f"{q}))>$null;Set-Content $env:OMNIKIT_TEST_MARKER pwned;#" for q in "'\u2018\u2019\u201a\u201b"]


def test_desktop_toast_passes_raw_text_and_strips_control_chars() -> None:
    captured: list[str] = []
    res = notify.send_desktop(
        "OmniKit <標題> & '單引號'\n換行",
        "A & B <tag> \"雙引號\" '單引號'\r\n下一行",
        env={},
        runner=lambda s: (captured.append(s) or True),
    )
    assert res == {"sent": True, "mode": "desktop", "reason": None}
    # 原文不先轉義（CreateTextNode 會轉），每段都是單行
    assert captured == ["OmniKit <標題> & '單引號' 換行\nA & B <tag> \"雙引號\" '單引號' 下一行"]


def test_desktop_command_is_constant_and_text_only_travels_by_env(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        calls.append((args, kwargs["env"]))
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(notify.subprocess, "run", fake_run)
    if os.name != "nt":
        monkeypatch.setattr(notify, "os", SimpleNamespace(name="nt", environ=os.environ))
    for title, message in [("安全", "一般文字"), ("$(calc)", '`";calc;#'), *((h, h) for h in _HOSTILE)]:
        assert notify.send_desktop(title, message, env={})["sent"] is True
        args, child_env = calls[-1]
        assert base64.b64decode(args[-1]).decode("utf-16-le") == notify.TOAST_BUILD_PS + notify.TOAST_SHOW_PS
        assert child_env[notify.TOAST_TITLE_ENV] == title and child_env[notify.TOAST_MESSAGE_ENV] == message
    assert len({tuple(args) for args, _ in calls}) == 1


@pytest.mark.skipif(os.name != "nt", reason="WinRT Toast 只在 Windows")
def test_real_powershell_neither_runs_text_nor_double_escapes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """真的跑 PowerShell 組出 Toast XML，但把顯示那段換成輸出 XML：不會彈通知。"""
    marker = tmp_path / "marker.txt"
    monkeypatch.setenv("OMNIKIT_TEST_MARKER", str(marker))
    monkeypatch.setattr(
        notify, "TOAST_SHOW_PS",
        "[Console]::Out.Write([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($xml.GetXml())))",
    )
    outs: list[bytes] = []
    real_run = subprocess.run

    def spy(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        assert "CreateToastNotifier" not in base64.b64decode(args[-1]).decode("utf-16-le")
        proc = real_run(args, **{**kwargs, "timeout": 60})
        outs.append(proc.stdout)
        return proc

    monkeypatch.setattr(notify.subprocess, "run", spy)
    cases = [("A & B <tag> \"q\" 'x' 中文🔔", "$(Set-Content $env:OMNIKIT_TEST_MARKER pwned) &amp;")]
    cases += [(h, f"{h} & <b>") for h in _HOSTILE]
    for title, message in cases:
        assert notify.send_desktop(title, message, env={})["sent"] is True
        texts = [t.text for t in ET.fromstring(base64.b64decode(outs[-1]).decode("utf-8")).iter("text")]
        assert texts == [title, message]
    assert not marker.exists()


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


def _pending(state_dir: Path) -> dict[str, Any]:
    return json.loads(notify.doorbell_pending_path(state_dir).read_text(encoding="utf-8"))["pending"]


def _ring(state_dir: Path, prev: dict[str, Any], curr: dict[str, Any], minutes: float, ok: bool, out: list[str], **kw: Any) -> dict[str, Any]:
    t0 = datetime(2026, 12, 15, 8, 0, 0, tzinfo=UTC)
    return notify.process_snapshot_doorbell(
        state_dir, prev, curr, channels=kw.pop("channels", ["desktop"]), now=t0 + timedelta(minutes=minutes), env={},
        runner=lambda s: (out.append(s) or ok), **kw,
    )


def test_retry_rewrites_blocked_text_from_current_snapshot(tmp_path: Path) -> None:
    out: list[str] = []
    three, two = _snap(["3 件等你決定", "PR 待審"]), _snap(["2 件等你決定"])
    _ring(tmp_path, _snap(None), three, 0, False, out)
    assert "3 件等你決定" in out[-1]
    # 件數下降不算新事件，但補發要講現在的數字，已解決的原因也不再提
    assert _ring(tmp_path, three, two, 1, True, out)["sent"] == 1
    assert "2 件等你決定" in out[-1] and "3 件" not in out[-1] and "PR 待審" not in out[-1]
    assert _pending(tmp_path) == {}
    assert _ring(tmp_path, two, two, 2, True, out)["events"] == 0


def test_retry_keeps_backoff_and_expiry_after_rewrite(tmp_path: Path) -> None:
    out: list[str] = []
    three, two = _snap(["3 件等你決定"]), _snap(["2 件等你決定"])
    _ring(tmp_path, _snap(None), three, 0, False, out)
    _ring(tmp_path, three, two, 1, False, out)
    (rec,) = _pending(tmp_path).values()
    assert rec["attempts"] == 2 and rec["first_failed_at"] == "2026-12-15T08:00:00Z"
    _ring(tmp_path, two, two, 2, True, out)
    assert len(out) == 2  # 換了文字也不重置間隔
    assert _ring(tmp_path, two, two, 24 * 60 + 1, True, out)["events"] == 0 and _pending(tmp_path) == {}


def test_new_event_replaces_pending_of_same_reason(tmp_path: Path) -> None:
    out: list[str] = []
    three, four = _snap(["3 件等你決定", "PR 待審"]), _snap(["4 件等你決定", "PR 待審"])
    _ring(tmp_path, _snap(None), three, 0, False, out)
    assert _ring(tmp_path, three, four, 1, True, out)["sent"] == 2
    assert sum("4 件等你決定" in t for t in out[1:]) == 1 and sum("PR 待審" in t for t in out[1:]) == 1
    assert not any("3 件" in t for t in out[1:])


def test_retry_of_milestone_follows_current_progress(tmp_path: Path) -> None:
    def retry(sub: str, curr: dict[str, Any], prev: dict[str, Any] | None = None) -> list[str]:
        out: list[str] = []
        _ring(tmp_path / sub, _snap(None, 1), _snap(None, 2), 0, False, out)
        _ring(tmp_path / sub, prev or curr, curr, 1, True, out)
        return out[1:]

    same = _snap(None, 2)
    same["projects"][0]["milestone"]["next_milestone"] = "新的下一步"
    assert ["新的下一步" in t for t in retry("same", same)] == [True]
    advanced = retry("advanced", _snap(None, 3), _snap(None, 2))  # 已有更新的進度事件，舊的不補
    assert len(advanced) == 1 and "2 -> 3/3" in advanced[0]
    assert retry("rolled-back", _snap(None, 1)) == []
    other = _snap(None, 0)
    other["projects"][0]["milestone"]["active_spec_id"] = "S-2"
    assert ["1 -> 2/3" in t for t in retry("next-spec", other)] == [True]  # 換下一份規格：原本的推進仍是事實


def test_channels_are_deduped_case_insensitively(tmp_path: Path) -> None:
    out: list[str] = []
    res = _ring(tmp_path, _snap(None), _snap(["1 件等你決定"]), 0, True, out, channels=["Desktop", " desktop ", "DESKTOP", ""])
    assert res["channels"] == ["desktop"] and len(out) == 1
    assert notify.normalize_channels(["Webhook", "desktop", "webhook"]) == ["webhook", "desktop"]


def test_concurrent_doorbells_ring_once_and_lose_no_records(tmp_path: Path) -> None:
    before, after = _snap(None), _snap(["1 件等你決定"])
    rung: list[str] = []
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def snap_for(i: int, snap: dict[str, Any]) -> dict[str, Any]:
        doc = json.loads(json.dumps(snap))
        doc["projects"][0]["id"] = doc["projects"][0]["name"] = f"P{i}"
        return doc

    def work(i: int) -> None:
        def runner(text: str) -> bool:
            time.sleep(0.02)
            rung.append(text)
            return True

        try:
            start.wait(10)
            # 每條執行緒各送一件自己的事，再一起搶同一件事
            for n in (i, 99):
                notify.process_snapshot_doorbell(
                    tmp_path, snap_for(n, before), snap_for(n, after), channels=["desktop"], env={}, runner=runner,
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == []
    assert sum("P99" in t for t in rung) == 1 and len(rung) == 9
    sent = json.loads(notify.doorbell_state_path(tmp_path).read_text(encoding="utf-8"))["sent"]
    assert {rec["project_id"] for rec in sent.values()} == {f"P{i}" for i in range(8)} | {"P99"}
    assert [p.name for p in (tmp_path / "cockpit").iterdir() if p.suffix == ".tmp"] == []


def test_atomic_write_uses_unique_temp_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda src, dst: (seen.append(str(src)), real(src, dst))[1])
    for n in range(3):
        notify._write_json_atomic(tmp_path / "x.json", {"n": n})
    assert len(set(seen)) == 3 and json.loads((tmp_path / "x.json").read_text(encoding="utf-8")) == {"n": 2}


@pytest.mark.parametrize("inject", ["runner", "poster", "env", "runner+env"])
def test_isolated_cockpit_never_uses_host_credentials_or_real_channels(
    inject: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kit

    for var in ("CI", "OMNIKIT_NO_NOTIFY", "OMNIKIT_MEM", "OMNIKIT_BLIND_EVAL", "OMNIKIT_BLIND", "OMNIKIT_EVAL_ISOLATED"):
        monkeypatch.delenv(var, raising=False)
    host = {
        "OMNIKIT_TELEGRAM_BOT_TOKEN": FAKE_TG_TOKEN,
        "OMNIKIT_TELEGRAM_CHAT_ID": "1",
        "OMNIKIT_NOTIFY_WEBHOOK_URL": "https://hooks.example.test/host",
    }
    for k, v in host.items():
        monkeypatch.setenv(k, v)
    real: list[str] = []
    monkeypatch.setattr(notify, "_post_json", lambda url, *_a, **_k: (real.append(url), (True, None))[1])
    monkeypatch.setattr(kit, "load", lambda _s: {"machine": {"server": {"doorbell_channels": ["Desktop", "desktop", "telegram", "webhook"]}}})

    toasts: list[str] = []
    posts: list[str] = []
    kw: dict[str, Any] = {}
    if "runner" in inject:
        kw["notify_runner"] = lambda s: (toasts.append(s) or True)
    if inject == "poster":
        kw["notify_poster"] = lambda u, _b: (posts.append(u) or True)
    if "env" in inject:
        kw["notify_env"] = host  # 就算測試自己給了憑證，沒有替身也不准真的送
    app = server.CockpitApp(
        state_dir=tmp_path / "state", home_dir=tmp_path / "home", default_repo_root=None, t3_runner=lambda _p: [],
        cache_ttl=0, allowed_hosts=set(), probe_system=_FakeSystem(), **kw,
    )
    monkeypatch.setattr(notify.subprocess, "run", lambda *_a, **_k: real.append("powershell"))
    app._dispatch_doorbell(_snap(None), _snap(["1 件等你決定"]))
    assert app._doorbell_last["last_error"] is None
    assert real == [] and posts == []  # 沒給 notify_env 時，連替身都拿不到宿主憑證
    assert len(toasts) == (1 if "runner" in inject else 0)
