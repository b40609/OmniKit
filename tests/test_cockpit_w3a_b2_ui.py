"""Wave 3-A：Web／手機控制面板唯讀消費 snapshot.json v2.1 b2 契約與 §5 W4 降版防偽造 0 筆測試。"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.cockpit import collector, server

TOKEN = "w3a-test-token"


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    token: str | None = TOKEN,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    if method not in ("GET", "HEAD") and token:
        req_headers.setdefault("X-OmniKit-Token", token)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"raw": raw}
        return exc.code, body


@pytest.fixture
def short_tmp():
    with tempfile.TemporaryDirectory(prefix="w3a") as d:
        yield Path(d)


def _setup_state(tmp: Path) -> tuple[Path, Path, Path]:
    state = tmp / "state"
    home = tmp / "home"
    proj = tmp / "repos" / "DemoProj"
    proj.mkdir(parents=True)
    home.mkdir(parents=True)
    (proj / "AGENTS.md").write_text("# DemoProj rules\n", encoding="utf-8")
    (proj / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
    (state / "cockpit").mkdir(parents=True)
    (state / "status" / "DemoProj" / "specs").mkdir(parents=True)
    (state / "status" / "DemoProj" / "specs" / "S-2026-12-02-demo.md").write_text(
        "# Demo Spec\n```json omnikit-spec\n"
        + json.dumps({
            "id": "S-2026-12-02-demo",
            "items": [
                {"id": "AC-1", "title": "首項驗收", "passes": True, "evidence": "ok"},
                {"id": "AC-2", "title": "次項驗收", "passes": False},
            ],
        }, ensure_ascii=False)
        + "\n```\n",
        encoding="utf-8",
    )
    (state / "status" / "DemoProj" / "NOW.md").write_text(
        f"# DemoProj 目前狀態\n- 更新時間：2026-12-02 18:00\n- 專案路徑：{proj}\n"
        "- 主線對話：t3-thread://demo/main\n\n## 完工路徑\n- [x] Step 1\n- [ ] Step 2\n\n"
        "## 進行中的線\n- W3-A 測試\n\n## 等使用者決定的事\n- 無\n\n## 下一步\n- 【agent 可直接做】驗收\n\n"
        "<!-- omnikit-mem:decisions:begin -->\n- （尚無結構化定案）\n<!-- omnikit-mem:decisions:end -->\n",
        encoding="utf-8",
    )
    collector.register_project(state, name="DemoProj", path=str(proj))
    return state, home, proj


def _run_server(state: Path, home: Path, *, allowed_hosts: set[str] | None = None):
    app = server.CockpitApp(
        state_dir=state,
        home_dir=home,
        default_repo_root=None,
        t3_runner=lambda _: [],
        cli_runner=lambda *_a, **_kw: (0, "[]", ""),
        cache_ttl=0,
        allowed_hosts=allowed_hosts or set(),
        token=TOKEN,
    )
    httpd = server.create_server("127.0.0.1", 0, app=app)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    return httpd, app


def test_api_snapshot_missing_and_legacy_v20_never_fakes_b2(short_tmp: Path) -> None:
    """§5 W4：磁碟無 snapshot.json 或遭舊碼覆寫成 2.0 時，GET /api/snapshot 絕不自行重算或偽造 b2。"""
    state, home, _ = _setup_state(short_tmp)
    httpd, _ = _run_server(state, home)
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        # 1. 磁碟尚未產生 snapshot.json
        st, body = _http_json(f"{base}/api/snapshot")
        assert st == 200
        assert body["exists"] is False
        assert body["corrupted"] is False
        assert body["contract_version"] is None
        assert body["b2"] is None

        # 2. 磁碟 snapshot.json 內容損毀時回報 exists=True, corrupted=True，絕不偽造 b2
        snap_file = collector.cockpit_dir(state) / "snapshot.json"
        snap_file.write_text("{broken json", encoding="utf-8")
        st_bad, body_bad = _http_json(f"{base}/api/snapshot")
        assert st_bad == 200
        assert body_bad["exists"] is True
        assert body_bad["corrupted"] is True
        assert body_bad["contract_version"] is None
        assert body_bad["b2"] is None

        # 3. 外部舊碼寫入 contract_version 2.0（無 b2，且即使含偽造 exists=False 也不得覆蓋 exists=True）
        snap_file.write_text(
            json.dumps({"exists": False, "schema_version": 2, "contract_version": "2.0", "projects": [], "summary": {}}),
            encoding="utf-8",
        )
        st2, body2 = _http_json(f"{base}/api/snapshot")
        assert st2 == 200
        assert body2["exists"] is True
        assert body2["corrupted"] is False
        assert body2["contract_version"] == "2.0"
        assert "b2" not in body2
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_api_snapshot_refresh_auth_and_rewrites_v21(short_tmp: Path) -> None:
    """POST /api/snapshot/refresh 受本機 token 保護，呼叫後透過既有採集器重產 v2.1 b2 快照。"""
    state, home, _ = _setup_state(short_tmp)
    httpd, _ = _run_server(state, home)
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        # 缺 X-OmniKit-Token 必擋 403
        st_no_tok, _ = _http_json(f"{base}/api/snapshot/refresh", method="POST", payload={}, token=None)
        assert st_no_tok == 403

        # 帶正確 token 重寫並回讀 v2.1 snapshot.json
        st_ok, snap = _http_json(f"{base}/api/snapshot/refresh", method="POST", payload={}, token=TOKEN)
        assert st_ok == 200
        assert snap["exists"] is True
        assert snap["schema_version"] == 2
        assert snap["contract_version"] == "2.1"
        assert isinstance(snap.get("writer"), dict)
        assert snap["writer"]["contract_version"] == "2.1"
        assert isinstance(snap.get("b2"), dict)
        bp = snap["b2"]["projects"]["demoproj"]
        assert bp["specs"]["status"] == "ok"
        assert bp["specs"]["items_total"] == 2
        assert bp["specs"]["items_passed"] == 1
        assert bp["specs"]["overall_pct"] == 50
        assert bp["now"]["status"] == "ok"
        assert bp["now"]["over"] is False
        assert bp["rules_bridge"]["status"] == "ok"
        assert bp["rules_bridge"]["state"] == "synced"
        assert bp["considered"]["status"] == "ok"
        assert snap["b2"]["omnikeep_inbox"]["status"] in ("ok", "unavailable", "error")
        assert snap["b2"]["accounts_summary"]["status"] in ("ok", "unavailable", "error")
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_api_snapshot_remote_readonly_and_refresh_blocked(short_tmp: Path) -> None:
    """經 Tailscale 遠端主機存取時，GET /api/snapshot 可唯讀檢視，POST /api/snapshot/refresh 必被拒絕。"""
    state, home, _ = _setup_state(short_tmp)
    snap_file = collector.cockpit_dir(state) / "snapshot.json"
    snap_file.write_text(
        json.dumps({"schema_version": 2, "contract_version": "2.1", "b2": {"projects": {}, "omnikeep_inbox": {"status": "unavailable", "reason": "test"}, "accounts_summary": {"status": "unavailable", "reason": "test"}}}),
        encoding="utf-8",
    )
    httpd, _ = _run_server(state, home, allowed_hosts={"box.example.ts.net"})
    try:
        port = httpd.server_address[1]
        base = f"http://127.0.0.1:{port}"
        remote_host = {"Host": f"box.example.ts.net:{port}"}

        st_get, body_get = _http_json(f"{base}/api/snapshot", headers=remote_host)
        assert st_get == 200
        assert body_get["exists"] is True
        assert body_get["contract_version"] == "2.1"

        st_post, _ = _http_json(
            f"{base}/api/snapshot/refresh",
            method="POST",
            payload={},
            token=TOKEN,
            headers={**remote_host, "Origin": f"http://box.example.ts.net:{port}"},
        )
        assert st_post == 403
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_w3a_static_assets_include_b2_contract_and_w4_guards() -> None:
    """驗證前端靜態資產包含 W3-A v2.1 b2 消費與 §5 W4 降版提示，且未違反行動端底線。"""
    app_js = (ROOT / "engine" / "cockpit" / "static" / "app.js").read_text(encoding="utf-8")
    style_css = (ROOT / "engine" / "cockpit" / "static" / "style.css").read_text(encoding="utf-8")
    sw_js = (ROOT / "engine" / "cockpit" / "static" / "sw.js").read_text(encoding="utf-8")

    # 必要契約與防偽造 0 筆護欄符號
    for token in (
        "未計算（請升級或重啟採集器）",
        "/api/snapshot",
        "/api/snapshot/refresh",
        "parseContractVersion",
        "resolveB2Contract",
        "renderB2ProjectSection",
        "renderB2HomeDeck",
        "omnikeep_inbox",
        "accounts_summary",
        "rules_bridge",
    ):
        assert token in app_js, f"app.js 缺少關鍵符號：{token}"

    # 樣式不可出現 100vh（行動端底線禁用）
    assert "100vh" not in style_css
    assert ".b2-grid" in style_css
    assert ".b2-downgrade-box" in style_css
    assert "omnikit-cockpit-v7" in sw_js
