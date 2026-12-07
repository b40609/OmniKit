"""單條 T3 對話暫緩（稍後處理）功能測試：threads.json 持久化、分流、GC 保護、API 安全閘與前端契約。

全程使用 tmp_path 隔離狀態目錄與注入 t3_runner，絕不觸碰真實家目錄或呼叫真的 t3 CLI。
"""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.cockpit import collector, server, threads_gov

NOW = datetime(2026, 12, 7, 9, 0, 0, tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _raw_thread(tid: str, status: str = "completed", **extra) -> dict:
    return {
        "threadId": tid,
        "title": f"任務-{tid}",
        "status": status,
        "settled": False,
        "itemCount": 12,
        "updatedAt": _iso(NOW - timedelta(minutes=30)),
        "createdAt": _iso(NOW - timedelta(hours=2)),
        "providerInstanceId": "cl_a",
        "model": "claude-opus-5-5",
        "link": f"https://app.t3.codes/threads/env/{tid}",
        "pinned": False,
        "snoozed": False,
        **extra,
    }


def _http_json(url: str, *, method: str = "GET", body: dict | None = None, headers: dict[str, str] | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


# ---------------- 1. threads_gov sidecar 持久化與防呆 ----------------


def test_set_thread_deferred_preserves_mainlines_and_roundtrips(tmp_path: Path) -> None:
    state = tmp_path / "state"
    threads_gov.register_mainline(state, "Demo", "main-001", now=NOW, title="主線")

    res = threads_gov.set_thread_deferred(
        state,
        "task-later-1",
        deferred=True,
        project_id="Demo",
        title="以後再處理的架構實驗",
        note="先放著",
        now=NOW,
    )
    assert res["deferred"] is True
    assert res["thread_id"] == "task-later-1"
    assert res["entry"]["project_id"] == "Demo"

    # mainlines 與 deferred 同時保留
    doc = threads_gov.load_sidecar(state, strict=True)
    assert doc["mainlines"]["Demo"]["thread_id"] == "main-001"
    assert "task-later-1" in doc["deferred"]
    assert "task-later-1" in threads_gov.all_deferred_ids(state)

    # 再改登記主線時不可洗掉 deferred
    threads_gov.register_mainline(state, "Demo", "main-002", now=NOW)
    assert "task-later-1" in threads_gov.deferred_map(state)

    # 解除暫緩
    res2 = threads_gov.set_thread_deferred(state, "task-later-1", deferred=False, now=NOW)
    assert res2["deferred"] is False
    assert res2["entry"] is None
    assert "task-later-1" not in threads_gov.deferred_map(state)
    assert threads_gov.load_sidecar(state, strict=True)["mainlines"]["Demo"]["thread_id"] == "main-002"


def test_set_thread_deferred_rejects_invalid_id_and_corrupt_sidecar(tmp_path: Path) -> None:
    state = tmp_path / "state"
    for bad in ("", "bad id with spaces", "https://evil.example/threads/x", "abc\ndef"):
        with pytest.raises(ValueError):
            threads_gov.set_thread_deferred(state, bad, deferred=True)

    # 舊版無 deferred 鍵的 threads.json 應向後相容
    sidecar = threads_gov.sidecar_path(state)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(json.dumps({"version": 1, "mainlines": {"P": {"thread_id": "m-1"}}}), encoding="utf-8")
    doc, err = threads_gov.load_sidecar_status(state)
    assert err is None
    assert doc["deferred"] == {}

    # 損毀的 threads.json 絕不可靜默覆寫
    broken = "{broken json"
    sidecar.write_text(broken, encoding="utf-8")
    with pytest.raises(threads_gov.SidecarReadError):
        threads_gov.set_thread_deferred(state, "task-1", deferred=True)
    assert sidecar.read_text(encoding="utf-8") == broken


# ---------------- 2. 分流、專案球權與 GC / 病態單保護 ----------------


def test_deferred_and_snoozed_threads_bucket_and_running_precedence(tmp_path: Path) -> None:
    replies = {
        "t-wait-def": "【等你決定】這題不急",
        "t-done-def": "【完成待收尾】之後再看",
        "t-snooze": "【等你決定】T3 原生延後",
        "t-active": "【等你決定】現在要決策",
    }
    raw = [
        _raw_thread("t-wait-def", "completed"),
        _raw_thread("t-done-def", "completed"),
        _raw_thread("t-snooze", "completed", snoozed=True, snoozedUntil="2026-12-20T00:00:00Z"),
        _raw_thread("t-run-def", "running"),
        _raw_thread("t-active", "completed"),
    ]
    def_map = {
        "t-wait-def": {"thread_id": "t-wait-def", "deferred_at": _iso(NOW), "note": ""},
        "t-done-def": {"thread_id": "t-done-def", "deferred_at": _iso(NOW), "note": ""},
        "t-run-def": {"thread_id": "t-run-def", "deferred_at": _iso(NOW), "note": ""},
    }
    info = collector.probe_t3_threads(
        tmp_path,
        t3_runner=lambda _p: raw,
        t3_show_runner=lambda tid: replies.get(tid, ""),
        deferred_map=def_map,
        tag_cache=tmp_path / "cache.json",
    )
    by = {t["thread_id"]: t for t in info["threads"]}
    assert by["t-wait-def"]["bucket"] == "deferred"
    assert by["t-wait-def"]["manual_deferred"] is True and by["t-wait-def"]["deferred"] is True
    assert by["t-done-def"]["bucket"] == "deferred"
    assert by["t-snooze"]["bucket"] == "deferred"
    assert by["t-snooze"]["manual_deferred"] is False and by["t-snooze"]["deferred"] is True
    # 正在執行優先於暫緩，絕不掩蓋背景工作
    assert by["t-run-def"]["bucket"] == "running"
    # 未暫緩的照常算 waiting
    assert by["t-active"]["bucket"] == "needs_me"
    assert info["deferred_count"] == 3
    assert info["waiting_count"] == 1
    assert info["ready_to_settle_count"] == 0
    assert info["running_count"] == 1


def test_gc_and_sick_and_warroom_protect_deferred_threads(tmp_path: Path) -> None:
    state = tmp_path / "state"
    done_file = tmp_path / "ok.done"
    done_file.write_text("done\n", encoding="utf-8")
    deliver_file = tmp_path / "out.md"
    deliver_file.write_text("# out\n", encoding="utf-8")
    log_file = state / "dispatch" / "log.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        json.dumps({"thread_id": "t-def-done"}) + "\n" + json.dumps({"thread_id": "t-normal-done"}) + "\n",
        encoding="utf-8",
    )

    threads_gov.set_thread_deferred(state, "t-def-done", deferred=True, project_id="P", title="暫緩的完成單", now=NOW)
    threads_gov.set_thread_deferred(state, "t-def-sick", deferred=True, project_id="P", title="暫緩的失敗單", now=NOW)

    def _entry(tid: str, **extra) -> dict:
        return {
            "thread_id": tid,
            "title": tid,
            "status": "completed",
            "settled": False,
            "pinned": False,
            "snoozed": False,
            "manual_deferred": False,
            "deferred": False,
            "open_pr_count": 0,
            "status_tag": "【完成待收尾】",
            "deliverable_ref": str(deliver_file),
            "deliverable_hint": True,
            "done_marker_path": str(done_file),
            "done_marker": True,
            "item_count": 10,
            "updated_at": _iso(NOW - timedelta(hours=3)),
            "bucket": "harvestable",
            "link": f"https://app.t3.codes/threads/env/{tid}",
            **extra,
        }

    projects = [
        {
            "id": "P",
            "name": "P",
            "path": str(tmp_path),
            "lane": "active",
            "block_reasons": [],
            "now": {},
            "t3": {
                "available": True,
                "threads": [
                    _entry("t-def-done", manual_deferred=True, deferred=True, bucket="deferred"),
                    _entry("t-normal-done"),
                    _entry(
                        "t-def-sick",
                        status="failed",
                        item_count=1500,
                        manual_deferred=True,
                        deferred=True,
                        bucket="deferred",
                    ),
                ],
            },
        }
    ]
    warroom = collector.build_warroom(projects, state_dir=state, now=NOW, log_path=log_file)
    gc_ids = [p["thread_id"] for p in warroom["gc_proposals"]]
    assert gc_ids == ["t-normal-done"]
    assert warroom["sick_threads"] == []
    assert sorted(x["thread_id"] for x in warroom["deferred_threads"]) == ["t-def-done", "t-def-sick"]
    assert all(x["thread_id"] not in {"t-def-done", "t-def-sick"} for x in warroom["attention_queue"])


# ---------------- 3. HTTP API 端對端與安全邊界 ----------------


def test_api_threads_defer_e2e_and_security_guards(tmp_path: Path) -> None:
    state = tmp_path / "state"
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "MyProj"
    proj.mkdir()
    collector.register_project(state, name="MyProj", path=str(proj), project_id="MyProj")
    (state / "status" / "MyProj").mkdir(parents=True, exist_ok=True)
    (state / "status" / "MyProj" / "NOW.md").write_text("# MyProj\n- 更新時間：2026-12-07 16:00\n", encoding="utf-8")

    raw_threads = [
        _raw_thread("thr-later-42", "waiting", title="之後再處理的任務"),
    ]
    app = server.CockpitApp(
        state_dir=state,
        home_dir=home,
        default_repo_root=None,
        t3_runner=lambda _p: raw_threads,
        allowed_hosts={"pc.example.ts.net"},
    )
    srv = server.bind_server("127.0.0.1", 0, app=app, strict_port=True)
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        # 1. 未帶 X-OmniKit-Token 必擋 403
        st, _ = _http_json(f"{base}/api/threads/defer", method="POST", body={"thread_id": "thr-later-42", "deferred": True})
        assert st == 403

        # 2. 帶 Tailscale 反代標頭（遠端唯讀）必擋 403
        st_ro, _ = _http_json(
            f"{base}/api/threads/defer",
            method="POST",
            body={"thread_id": "thr-later-42", "deferred": True},
            headers={"X-OmniKit-Token": app.token, "Tailscale-User-Login": "user@example.invalid"},
        )
        assert st_ro == 403

        # 3. deferred 非布林必擋 400
        st_bad, _ = _http_json(
            f"{base}/api/threads/defer",
            method="POST",
            body={"thread_id": "thr-later-42", "deferred": "yes"},
            headers={"X-OmniKit-Token": app.token},
        )
        assert st_bad == 400

        # 4. 本機帶 Token 暫緩：overview 立刻移入 deferred，且專案不再卡在 blocked_on_me
        st_ok, body_ok = _http_json(
            f"{base}/api/threads/defer",
            method="POST",
            body={"thread_id": "thr-later-42", "deferred": True, "project_id": "MyProj", "title": "之後再處理的任務"},
            headers={"X-OmniKit-Token": app.token},
        )
        assert st_ok == 200 and body_ok["ok"] is True and body_ok["deferred"] is True

        st_ov, ov = _http_json(f"{base}/api/overview")
        assert st_ov == 200
        p = next(x for x in ov["projects"] if x["id"] == "MyProj")
        t = p["t3"]["threads"][0]
        assert t["bucket"] == "deferred"
        assert t["manual_deferred"] is True
        assert p["t3"]["deferred_count"] == 1
        assert p["t3"]["waiting_count"] == 0
        assert ov["summary"]["deferred_threads"] == 1
        assert len(ov["deferred_threads"]) == 1 and ov["deferred_threads"][0]["thread_id"] == "thr-later-42"

        # 5. 解除暫緩：立刻回到 needs_me
        st_res, body_res = _http_json(
            f"{base}/api/threads/defer",
            method="POST",
            body={"thread_id": "thr-later-42", "deferred": False},
            headers={"X-OmniKit-Token": app.token},
        )
        assert st_res == 200 and body_res["deferred"] is False

        st_ov2, ov2 = _http_json(f"{base}/api/overview")
        assert st_ov2 == 200
        p2 = next(x for x in ov2["projects"] if x["id"] == "MyProj")
        assert p2["t3"]["threads"][0]["bucket"] == "needs_me"
        assert p2["t3"]["deferred_count"] == 0
        assert ov2["deferred_threads"] == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_frontend_assets_wire_defer_controls_and_drawer() -> None:
    static = ROOT / "engine" / "cockpit" / "static"
    app_js = (static / "app.js").read_text(encoding="utf-8")
    style_css = (static / "style.css").read_text(encoding="utf-8")
    assert 'id="cmd-deferred-box"' in app_js
    assert "data-defer-thread" in app_js
    assert "/api/threads/defer" in app_js
    assert "data-write-only" in app_js
    assert ".cmd-deferred-box" in style_css
    assert ".cmd-thread-actions" in style_css
