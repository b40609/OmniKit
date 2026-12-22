"""OmniKit 控制面板（Cockpit）跨專案待挑選樣品與靜態預覽託管紅隊安全＋契約測試。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.cockpit import collector, previews, server
from engine.scripts import homes

TOKEN = "preview-test-token"


def _http_raw(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    token: str | None = TOKEN,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    if method not in ("GET", "HEAD") and token:
        req_headers.setdefault("X-OmniKit-Token", token)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, body


@pytest.fixture
def short_tmp():
    with tempfile.TemporaryDirectory(prefix="omkpv") as d:
        yield Path(d)


def _setup_project(tmp: Path) -> tuple[Path, Path, Path, Path]:
    state = tmp / "state"
    home = tmp / "home"
    proj = tmp / "repos" / "DemoApp"
    pack = proj / "outputs" / "ui-pack"
    (pack / "v0").mkdir(parents=True)
    (pack / "v1").mkdir(parents=True)
    (pack / "v2").mkdir(parents=True)
    home.mkdir(parents=True)
    (state / "cockpit").mkdir(parents=True)
    (state / "status" / "DemoApp").mkdir(parents=True)
    (state / "status" / "DemoApp" / "NOW.md").write_text(
        f"# DemoApp 目前狀態\n- 更新時間：2026-12-07 10:00\n- 專案路徑：{proj}\n\n"
        "## 完工路徑\n- [ ] 挑選新版介面\n\n## 等使用者決定的事\n- 無\n\n## 下一步\n- 【agent 可直接做】整理樣品\n",
        encoding="utf-8",
    )

    (pack / "common.css").write_text("body { background: #111; color: #fff; }\n", encoding="utf-8")
    (pack / "common.mjs").write_text("export const VALUE = 42;\n", encoding="utf-8")
    (pack / "font.woff2").write_bytes(b"wOF2fakefont")
    (pack / "icon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>', encoding="utf-8")
    (pack / "index.html").write_text("<!doctype html><html><body>Launcher</body></html>", encoding="utf-8")
    (pack / "v0" / "index.html").write_text("<!doctype html><html><body>Baseline V0</body></html>", encoding="utf-8")
    (pack / "v1" / "index.html").write_text(
        '<!doctype html><html><head><link rel="stylesheet" href="../common.css"></head>'
        '<body><h1>V1</h1><script type="module" src="../common.mjs"></script></body></html>',
        encoding="utf-8",
    )
    (pack / "v2" / "index.html").write_text("<!doctype html><html><body>V2</body></html>", encoding="utf-8")
    (pack / ".env").write_text("API_SECRET=do-not-expose\n", encoding="utf-8")
    (pack / "secret.py").write_text("print('nope')\n", encoding="utf-8")
    (proj / "outside.html").write_text("<h1>OUTSIDE</h1>", encoding="utf-8")
    (proj / "outputs" / "unrelated").mkdir(parents=True)
    (proj / "outputs" / "unrelated" / "index.html").write_text("<h1>NOT A PACK</h1>", encoding="utf-8")

    manifest = {
        "schema": 1,
        "kind": "variants",
        "title": "DemoApp 改版 3 選 1",
        "summary": "含現行基準與 2 個新方案",
        "question": "要採用哪一版或混搭？",
        "status": "pending",
        "default_viewport": "phone",
        "baseline": "v0",
        "index": "index.html",
        "items": [
            {"id": "v1", "label": "方案一", "group": "新方案", "entry": "v1/index.html#home", "traits": {"layout": "tabs", "palette": "dark"}},
            {"id": "v0", "label": "現行基準", "group": "基準", "entry": "v0/index.html", "traits": {"layout": "list", "palette": "light"}},
            {"id": "v2", "label": "方案二", "group": "新方案", "entry": "v2/index.html", "traits": {"layout": "tabs", "palette": "dark"}},
        ],
    }
    (pack / previews.MANIFEST_FILE).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # 另建 .omnikit/previews/auto-report（無 JSON、僅 index.html 也應自動收錄）
    auto_dir = proj / ".omnikit" / "previews" / "auto-report"
    auto_dir.mkdir(parents=True)
    (auto_dir / "index.html").write_text("<!doctype html><html><body>Auto Report</body></html>", encoding="utf-8")

    collector.register_project(state, name="DemoApp", path=str(proj))
    return state, home, proj, pack


def _start_server(state: Path, home: Path, *, allowed_hosts: set[str] | None = None):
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
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, app


def test_discovery_baseline_traits_and_lane_routing(short_tmp: Path) -> None:
    state, _, proj, _ = _setup_project(short_tmp)
    ov = collector.collect_overview(state, default_repo_root=None, t3_runner=lambda _: [])
    p = next(x for x in ov["projects"] if x["id"] == "DemoApp")

    # outputs/unrelated 沒有 omnikit.preview.json，不可誤撈；應收錄 ui-pack 與 .omnikit/previews/auto-report
    pack_ids = [pk["id"] for pk in p["previews"]["packs"]]
    assert "ui-pack" in pack_ids
    assert "auto-report" in pack_ids
    assert "unrelated" not in pack_ids
    assert p["previews"]["pending_count"] == 2
    assert ov["summary"]["pending_previews"] == 2

    # 球權自動推進 blocked_on_me，並帶待挑選理由
    assert p["lane"] == "blocked_on_me"
    assert any("樣品待挑選" in r for r in p["block_reasons"])

    # Baseline 永遠排第一、trait 近似度標註、不洩漏 pack_root 磁碟路徑
    ui_pack = next(pk for pk in p["previews"]["packs"] if pk["id"] == "ui-pack")
    assert "pack_root" not in ui_pack
    assert ui_pack["items"][0]["id"] == "v0"
    assert ui_pack["items"][0]["is_baseline"] is True
    v1_item = next(it for it in ui_pack["items"] if it["id"] == "v1")
    assert "v2" in (v1_item.get("similar_to") or [])

    # P2-2：omnikit.previews.yaml 寫 "." 或根目錄本身必被拒絕，不把整個專案根目錄託管出去
    (proj / "omnikit.previews.yaml").write_text('packs:\n  - "."\n  - "./"\n', encoding="utf-8")
    (proj / "config.json").write_text('{"secret":"root-config"}\n', encoding="utf-8")
    ov_yaml = collector.collect_overview(state, default_repo_root=None, t3_runner=lambda _: [])
    p_yaml = next(x for x in ov_yaml["projects"] if x["id"] == "DemoApp")
    assert all(pk["rel_dir"] not in (".", "") for pk in p_yaml["previews"]["packs"])
    # snapshot/collector 產出的 URL 絕不預先夾帶 capability（由伺服器 API 層動態注入）
    ui_snap = next(pk for pk in p_yaml["previews"]["packs"] if pk["id"] == "ui-pack")
    assert ui_snap["items"][0]["url"].startswith("/previews/DemoApp/ui-pack/")

    # P2-A5：手動停泊不被靜態預覽包拉出停泊
    collector.register_project(state, name="DemoApp", path=str(proj), project_id="DemoApp", parked=True)
    ov_parked = collector.collect_overview(state, default_repo_root=None, t3_runner=lambda _: [])
    p_parked = next(x for x in ov_parked["projects"] if x["id"] == "DemoApp")
    assert p_parked["lane"] == "parked"


def test_preview_headers_cors_split_and_all_status_sandboxed(short_tmp: Path) -> None:
    state, home, _, pack = _setup_project(short_tmp)
    httpd, app = _start_server(state, home)
    try:
        port = httpd.server_address[1]
        base = f"http://127.0.0.1:{port}"
        cap = previews.preview_capability(app.preview_secret, "DemoApp", "ui-pack")
        pv_prefix = f"{base}/previews/{cap}/DemoApp/ui-pack"

        # 0. P1-2：不帶 capability 或偽造 capability 一律回 404（不洩漏專案/預覽包存在與否）
        for bad_url in (
            f"{base}/previews/DemoApp/ui-pack/v1/index.html",
            f"{base}/previews/{'0' * 24}/DemoApp/ui-pack/v1/index.html",
            f"{base}/previews/{'0' * 24}/DemoApp/ui-pack/common.mjs",
            f"{base}/previews/{'0' * 24}/NoSuchProj/no-pack/index.html",
        ):
            st_no, h_no, _ = _http_raw(bad_url, headers={"Origin": "null", "Sec-Fetch-Dest": "script"})
            assert st_no == 404, f"缺少或錯誤 capability 應統一回 404：{bad_url}"
            assert "sandbox" in h_no.get("content-security-policy", "")
            assert "access-control-allow-origin" not in h_no

        # 確認 HTTP /api/overview 與 /api/projects/<pid>/previews 會動態注入正確 capability
        st_ov, _, raw_ov = _http_raw(f"{base}/api/overview")
        assert st_ov == 200
        ov_http = json.loads(raw_ov.decode("utf-8"))
        ov_proj = next(x for x in ov_http["projects"] if x["id"] == "DemoApp")
        ov_ui = next(pk for pk in ov_proj["previews"]["packs"] if pk["id"] == "ui-pack")
        assert ov_ui["items"][0]["url"].startswith(f"/previews/{cap}/DemoApp/ui-pack/")

        # 1. HTML 文件：必帶 CSP sandbox（嚴禁 allow-same-origin/allow-popups）、connect-src 'none'、明確 pack 前綴
        st, hdrs, body = _http_raw(f"{pv_prefix}/v1/index.html")
        assert st == 200
        assert b"<h1>V1</h1>" in body
        assert hdrs["content-type"] == "text/html; charset=utf-8"
        csp = hdrs["content-security-policy"]
        assert "sandbox allow-scripts allow-forms allow-modals;" in csp
        assert "allow-same-origin" not in csp
        assert "allow-popups" not in csp
        assert "connect-src 'none'" in csp
        assert "form-action 'none'" in csp
        assert f"script-src {pv_prefix}/ 'unsafe-inline' blob:" in csp
        assert f"frame-ancestors {base}" in csp
        assert "fonts.googleapis.com" not in csp  # 2A 預設純離線零外連
        assert hdrs["x-content-type-options"] == "nosniff"
        assert hdrs["referrer-policy"] == "no-referrer"
        assert hdrs["cache-control"] == "no-store"

        # 2. P1-1：SVG 直接開啟（文件導覽）帶 same-origin；作為 <img> (Sec-Fetch-Dest: image) 載入時走資產 CORS 並保留 sandbox CSP
        st_svg, h_svg, _ = _http_raw(f"{pv_prefix}/icon.svg")
        assert st_svg == 200
        assert h_svg["content-type"] == "image/svg+xml"
        assert "sandbox allow-scripts" in h_svg["content-security-policy"]
        assert "allow-same-origin" not in h_svg["content-security-policy"]
        assert h_svg["cross-origin-resource-policy"] == "same-origin"

        st_svg_img, h_svg_img, _ = _http_raw(
            f"{pv_prefix}/icon.svg",
            headers={"Origin": "null", "Sec-Fetch-Dest": "image"},
        )
        assert st_svg_img == 200
        assert h_svg_img["content-type"] == "image/svg+xml"
        assert h_svg_img["cross-origin-resource-policy"] == "cross-origin"
        assert h_svg_img.get("access-control-allow-origin") == "*"
        assert "sandbox" in h_svg_img["content-security-policy"]

        # 3. ES Module / 字型 CORS 精準分流（寫死 MIME 不受 Windows 登錄檔干擾）
        st_mjs, h_mjs, _ = _http_raw(
            f"{pv_prefix}/common.mjs",
            headers={"Origin": "null", "Sec-Fetch-Dest": "script"},
        )
        assert st_mjs == 200
        assert h_mjs["content-type"] == "text/javascript; charset=utf-8"
        assert h_mjs.get("access-control-allow-origin") == "*"
        assert h_mjs.get("cross-origin-resource-policy") == "cross-origin"
        assert "sandbox" in h_mjs["content-security-policy"]

        # 4. 同一個 .mjs 若以 fetch/XHR (Sec-Fetch-Dest: empty) 請求，絕不給 ACAO
        st_empty, h_empty, _ = _http_raw(
            f"{pv_prefix}/common.mjs",
            headers={"Origin": "null", "Sec-Fetch-Dest": "empty"},
        )
        assert st_empty == 200
        assert "access-control-allow-origin" not in h_empty
        assert h_empty.get("cross-origin-resource-policy") == "same-origin"

        # 5. HEAD、404、405（POST/PATCH/PUT/DELETE）、TRACE(501) 全都帶 sandbox CSP 與 nosniff
        st_head, h_head, b_head = _http_raw(f"{pv_prefix}/v1/index.html", method="HEAD")
        assert st_head == 200 and b_head == b""
        assert "sandbox" in h_head["content-security-policy"]

        # P2-11：非預覽路徑 HEAD 不應對不存在資源誤回 200
        st_head_404, _, _ = _http_raw(f"{base}/no-such-static-file.xyz", method="HEAD")
        assert st_head_404 == 404
        st_head_ok, _, _ = _http_raw(f"{base}/api/health", method="HEAD")
        assert st_head_ok == 200

        st_404, h_404, _ = _http_raw(f"{pv_prefix}/no-such-file.html")
        assert st_404 == 404
        assert "sandbox" in h_404["content-security-policy"] and h_404["x-content-type-options"] == "nosniff"

        for verb in ("POST", "PATCH", "PUT", "DELETE"):
            st_405, h_405, _ = _http_raw(f"{pv_prefix}/v1/index.html", method=verb, payload={})
            assert st_405 == 405, f"{verb} 應回 405"
            assert "sandbox" in h_405["content-security-policy"] and h_405["x-content-type-options"] == "nosniff"

        # P2-4：TRACE 觸發 BaseHTTPRequestHandler send_error(501) 亦必帶 sandbox CSP
        st_501, h_501, _ = _http_raw(f"{pv_prefix}/v1/index.html", method="TRACE")
        assert st_501 == 501
        assert "sandbox" in h_501.get("content-security-policy", "") and h_501.get("x-content-type-options") == "nosniff"

        # 6. 選配 allow_google_fonts: true 時僅放行 Google Fonts，connect-src 依然為 'none'
        mf_path = pack / previews.MANIFEST_FILE
        mf = json.loads(mf_path.read_text(encoding="utf-8"))
        mf["allow_google_fonts"] = True
        mf_path.write_text(json.dumps(mf, ensure_ascii=False), encoding="utf-8")
        app.invalidate("previews")
        _, h_gf, _ = _http_raw(f"{pv_prefix}/v1/index.html")
        assert "https://fonts.googleapis.com" in h_gf["content-security-policy"]
        assert "https://fonts.gstatic.com" in h_gf["content-security-policy"]
        assert "connect-src 'none'" in h_gf["content-security-policy"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_redteam_traversal_windows_edge_cases_and_api_isolation(short_tmp: Path) -> None:
    state, home, _proj, pack = _setup_project(short_tmp)

    # 嘗試建立指向預覽包外之目錄聯結／符號連結（Windows 用 mklink /J 毋須管理員權限）
    outside_dir = short_tmp / "outside_secret_dir"
    outside_dir.mkdir()
    (outside_dir / "leak.html").write_text("<h1>LEAKED</h1>", encoding="utf-8")
    link_path = pack / "junc_escape"
    link_created = False
    if os.name == "nt":
        proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link_path), str(outside_dir)], capture_output=True, check=False)
        link_created = proc.returncode == 0
    else:
        os.symlink(outside_dir, link_path)
        link_created = True

    httpd, app = _start_server(state, home, allowed_hosts={"box.example.ts.net"})
    try:
        port = httpd.server_address[1]
        base = f"http://127.0.0.1:{port}"
        cap = previews.preview_capability(app.preview_secret, "DemoApp", "ui-pack")
        pv_prefix = f"{base}/previews/{cap}/DemoApp/ui-pack"

        # 1. 所有路徑穿越、反斜線、雙重編碼、點檔、非白名單副檔名、ADS、Windows 保留名全攔截
        bad_paths = [
            "../outside.html",
            "%2e%2e/outside.html",
            "%252e%252e/outside.html",
            r"v1\index.html",
            "v1%5cindex.html",
            ".env",
            "secret.py",
            "con.html",
            "nul.txt",
            "v1/index.html::$DATA",
            "v1/index.html.",
            "PROGRA~1/index.html",
        ]
        if link_created:
            bad_paths.append("junc_escape/leak.html")
        for bp in bad_paths:
            st, hdrs, _ = _http_raw(f"{pv_prefix}/{bp}")
            assert st in (400, 403), f"惡意路徑 {bp!r} 應回 400/403，實得 {st}"
            assert "sandbox" in hdrs.get("content-security-policy", "")

        # 2. 預覽沙盒頁面（Origin: null / Referer 含 /previews/ / Sec-Fetch-Site: cross-site / navigate）嚴禁碰 /api/*
        for bad_hdr in (
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Mode": "navigate"},
            {"Referer": f"{pv_prefix}/v1/index.html"},
        ):
            st_sess, _, _ = _http_raw(f"{base}/api/session", headers=bad_hdr)
            assert st_sess == 403, f"/api/session 應擋 {bad_hdr}"

        st_ov_ref, _, _ = _http_raw(f"{base}/api/overview", headers={"Referer": f"{pv_prefix}/v1/index.html"})
        assert st_ov_ref == 403
        st_ov_null, _, _ = _http_raw(f"{base}/api/overview", headers={"Origin": "null"})
        assert st_ov_null == 403

        st_post_null, _, _ = _http_raw(
            f"{base}/api/projects/DemoApp/previews/ui-pack/decision",
            method="POST",
            payload={"action": "use", "picked_ids": ["v1"]},
            headers={"Origin": "null"},
        )
        assert st_post_null == 403

        # 3. Tailscale 遠端模式：Tailscale Serve HTTPS 反代用 https://；直連遠端 HTTP 不用 https://（P2-3）
        ts_hdr = {"Host": f"box.example.ts.net:{port}", "Tailscale-User-Login": "demo@example.com"}
        st_ts, h_ts, _ = _http_raw(f"{pv_prefix}/v1/index.html", headers=ts_hdr)
        assert st_ts == 200
        assert f"https://box.example.ts.net:{port}/previews/{cap}/DemoApp/ui-pack/" in h_ts["content-security-policy"]
        assert f"frame-ancestors https://box.example.ts.net:{port}" in h_ts["content-security-policy"]

        plain_remote_hdr = {"Host": f"box.example.ts.net:{port}"}
        st_pr, h_pr, _ = _http_raw(f"{pv_prefix}/v1/index.html", headers=plain_remote_hdr)
        assert st_pr == 200
        assert f"http://box.example.ts.net:{port}/previews/{cap}/DemoApp/ui-pack/" in h_pr["content-security-policy"]

        st_ts_dec, _, _ = _http_raw(
            f"{base}/api/projects/DemoApp/previews/ui-pack/decision",
            method="POST",
            payload={"action": "use", "picked_ids": ["v1"]},
            headers=ts_hdr,
        )
        assert st_ts_dec == 403

        st_ts_win, _, _ = _http_raw(
            f"{base}/api/previews/open-windows",
            method="POST",
            payload={"project_id": "DemoApp", "pack_id": "ui-pack", "dry_run": True},
            headers=ts_hdr,
        )
        assert st_ts_win == 403
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_decision_write_chrome_dry_run_and_blocking_wait_loop(short_tmp: Path) -> None:
    state, home, proj, pack = _setup_project(short_tmp)
    orig_manifest = (pack / previews.MANIFEST_FILE).read_text(encoding="utf-8")
    httpd, app = _start_server(state, home)
    try:
        port = httpd.server_address[1]
        base = f"http://127.0.0.1:{port}"
        cap = previews.preview_capability(app.preview_secret, "DemoApp", "ui-pack")

        # 1. Chrome 獨立視窗 dry-run（只產本機帶 capability 的預覽白名單 URL，不收外部網址）
        st_w, _, raw_w = _http_raw(
            f"{base}/api/previews/open-windows",
            method="POST",
            payload={"project_id": "DemoApp", "pack_id": "ui-pack", "item_ids": ["v0", "v1"], "layout": "phone_row", "dry_run": True},
        )
        assert st_w == 200
        wdoc = json.loads(raw_w.decode("utf-8"))
        assert wdoc["opened"] == 2
        assert wdoc["urls"][0].startswith(f"{base}/previews/{cap}/DemoApp/ui-pack/")
        assert any("--app=" in a for a in wdoc["commands"][0])

        # 2. 阻塞式 wait_for_decision 在另一執行緒等待，本機 POST 拍板後立即喚醒
        wait_box: dict[str, object] = {}

        def _waiter():
            wait_box["res"] = previews.wait_for_decision(proj, "DemoApp", "ui-pack", timeout_s=5.0, interval_s=0.05)

        th = threading.Thread(target=_waiter, daemon=True)
        th.start()
        time.sleep(0.12)

        st_d, _, raw_d = _http_raw(
            f"{base}/api/projects/DemoApp/previews/ui-pack/decision",
            method="POST",
            payload={
                "action": "mix",
                "picked_ids": ["v1", "v2"],
                "rejected_ids": ["v0"],
                "item_notes": {"v1": "導覽列很讚"},
                "note": "主採方案一＋方案二配色",
            },
        )
        assert st_d == 200
        ddoc = json.loads(raw_d.decode("utf-8"))
        assert ddoc["ok"] is True
        assert ddoc["decision"]["status"] == "decided"
        assert ddoc["decision"]["rev"] == 1
        assert "導覽列很讚" in ddoc["copy_prompt"]
        # 絕不覆蓋 Agent 產出的原 manifest
        assert (pack / previews.MANIFEST_FILE).read_text(encoding="utf-8") == orig_manifest

        th.join(timeout=3.0)
        assert not th.is_alive()
        waited = wait_box.get("res")
        assert isinstance(waited, dict)
        assert waited["action"] == "mix"
        assert waited["picked_ids"] == ["v1", "v2"]

        # P1-3：在 wait 啟動前已拍板且未 resolve 的決定，再呼叫 wait_for_decision 應立即回傳不漏接
        immediate = previews.wait_for_decision(proj, "DemoApp", "ui-pack", timeout_s=0.5, interval_s=0.05)
        assert immediate is not None and immediate["rev"] == 1 and immediate["action"] == "mix"

        # 3. 拍板後 status 為 decided；resolve 標為 resolved；reopen 恢復 pending 且不可直接 resolve（P2-1）
        st_p, _, raw_p = _http_raw(f"{base}/api/projects/DemoApp/previews")
        assert st_p == 200
        pdoc = json.loads(raw_p.decode("utf-8"))
        ui_pk = next(x for x in pdoc["packs"] if x["id"] == "ui-pack")
        assert ui_pk["status"] == "decided"

        res_obj = previews.resolve_preview_decision(proj, "DemoApp", "ui-pack", expected_decided_at=ddoc["decision"]["decided_at"])
        assert res_obj["decision"]["status"] == "resolved"

        st_ro, _, _ = _http_raw(
            f"{base}/api/projects/DemoApp/previews/ui-pack/decision",
            method="POST",
            payload={"action": "reopen"},
        )
        assert st_ro == 200
        assert previews.find_pack(proj, "DemoApp", "ui-pack")["status"] == "pending"
        with pytest.raises(ValueError):
            previews.resolve_preview_decision(proj, "DemoApp", "ui-pack")

        # 4. P1-4：regenerate 後 Agent 新增 v3 並重跑 init_preview_manifest，應自動恢復 pending 推上「等你」
        st_reg, _, _ = _http_raw(
            f"{base}/api/projects/DemoApp/previews/ui-pack/decision",
            method="POST",
            payload={"action": "regenerate", "note": "再補一版更簡潔的"},
        )
        assert st_reg == 200
        assert previews.find_pack(proj, "DemoApp", "ui-pack")["status"] == "decided"
        time.sleep(0.02)
        (pack / "v3").mkdir(exist_ok=True)
        (pack / "v3" / "index.html").write_text("<h1>V3</h1>", encoding="utf-8")
        previews.init_preview_manifest(pack, title="DemoApp 第二輪樣品", baseline="v0", default_viewport="phone")
        refreshed = previews.find_pack(proj, "DemoApp", "ui-pack")
        assert refreshed is not None
        assert refreshed["status"] == "pending"
        assert any(it["id"] == "v3" for it in refreshed["items"])
        # 新版 pending 下 wait_for_decision 不應誤回舊的 regenerate 決定
        assert previews.wait_for_decision(proj, "DemoApp", "ui-pack", timeout_s=0.15, interval_s=0.05) is None

        # 5. R2 回歸保護：無 manifest 僅有 index.html 之自動收錄包，拍板與歸檔後絕不可因資料夾 mtime 被拉回 pending
        st_auto_ack, _, _ = _http_raw(
            f"{base}/api/projects/DemoApp/previews/auto-report/decision",
            method="POST",
            payload={"action": "acknowledge", "note": "已閱自動報告"},
        )
        assert st_auto_ack == 200
        auto_after_ack = previews.find_pack(proj, "DemoApp", "auto-report")
        assert auto_after_ack is not None and auto_after_ack["status"] == "decided"
        waited_auto = previews.wait_for_decision(proj, "DemoApp", "auto-report", timeout_s=0.3, interval_s=0.05)
        assert waited_auto is not None and waited_auto["action"] == "acknowledge"

        st_auto_arch, _, _ = _http_raw(
            f"{base}/api/projects/DemoApp/previews/auto-report/decision",
            method="POST",
            payload={"action": "archive"},
        )
        assert st_auto_arch == 200
        auto_after_arch = previews.find_pack(proj, "DemoApp", "auto-report")
        assert auto_after_arch is not None and auto_after_arch["status"] == "archived"

        # 6. R2 時區回歸保護：manifest 寫本機無時區（naive）時間戳時，拍板後不應被誤判為未來 8 小時拉回 pending
        naive_dir = proj / ".omnikit" / "previews" / "naive-ts-pack"
        naive_dir.mkdir(parents=True)
        (naive_dir / "index.html").write_text("<h1>Naive</h1>", encoding="utf-8")
        (naive_dir / previews.MANIFEST_FILE).write_text(
            json.dumps({
                "schema": 1,
                "title": "本機無時區測試",
                "status": "pending",
                "updated_at": datetime.now().isoformat(timespec="seconds"),
                "index": "index.html",
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        time.sleep(0.05)
        previews.save_preview_decision(proj, "DemoApp", "DemoApp", "naive-ts-pack", {"action": "acknowledge"})
        naive_pk = previews.find_pack(proj, "DemoApp", "naive-ts-pack")
        assert naive_pk is not None and naive_pk["status"] == "decided"

        # 7. R3 極端時間戳回歸保護（Windows 1970 前／9999 年溢位絕不可拖垮 discover 或 collect_overview）
        for idx_ts, extreme_ts in enumerate(("0001-01-01T00:00:00", "1970-01-01T00:00:00", "9999-12-31T23:59:59-08:00")):
            ext_dir = proj / ".omnikit" / "previews" / f"extreme-ts-{idx_ts}"
            ext_dir.mkdir(parents=True)
            (ext_dir / "index.html").write_text("<h1>Extreme</h1>", encoding="utf-8")
            (ext_dir / previews.MANIFEST_FILE).write_text(
                json.dumps({
                    "schema": 1,
                    "title": f"極端時間測試 {idx_ts}",
                    "status": "pending",
                    "updated_at": extreme_ts,
                    "index": "index.html",
                }, ensure_ascii=False),
                encoding="utf-8",
            )
        disc_ext = previews.discover_project_previews(proj, "DemoApp")
        assert disc_ext["total_count"] >= 5
        ov_ext = collector.collect_overview(state, default_repo_root=None, t3_runner=lambda _: [])
        assert any(p["id"] == "DemoApp" for p in ov_ext["projects"])
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_frontend_static_preview_contracts_and_mobile_guardrails() -> None:
    app_js = (ROOT / "engine" / "cockpit" / "static" / "app.js").read_text(encoding="utf-8")
    index_html = (ROOT / "engine" / "cockpit" / "static" / "index.html").read_text(encoding="utf-8")
    style_css = (ROOT / "engine" / "cockpit" / "static" / "style.css").read_text(encoding="utf-8")
    sw_js = (ROOT / "engine" / "cockpit" / "static" / "sw.js").read_text(encoding="utf-8")

    # Service Worker 必跳過 /previews/（後端預覽路由仍在，給 DeskCat 與 CLI）；Q2（2026-12-09）後網頁不再有預覽彈窗入口
    assert 'url.pathname.startsWith("/previews/")' in sw_js
    assert "omnikit-cockpit-v10" in sw_js
    assert 'id="dlg-preview"' not in index_html
    assert "/api/previews/open-windows" not in app_js

    # 行動端工程底線：嚴禁 100vh，必含 100dvh 與手機 16px 防自動放大
    assert "100vh" not in style_css
    assert "100dvh" in style_css
    assert "font-size: 16px" in style_css


def test_resolve_version_guard_blocks_missing_stale_reopen_and_allows_matching(short_tmp: Path) -> None:
    """EXP B1 回歸：結案強制核對使用者確認版本，缺版本、改選、重開或新版 manifest 皆拒並維持待處理。"""
    _, _, proj, pack = _setup_project(short_tmp)
    dec_file = pack / previews.DECISION_FILE

    def _read_dec() -> dict:
        return json.loads(dec_file.read_text(encoding="utf-8"))

    # 1. 未改選情境：先選 v1，確認 copy_prompt 內含決策時間戳與修訂號
    pick_a = previews.save_preview_decision(proj, "DemoApp", "DemoApp", "ui-pack", {"action": "use", "picked_ids": ["v1"]})
    dec_a = pick_a["decision"]
    assert dec_a["decided_at"] in pick_a["copy_prompt"]
    assert f"rev {dec_a['rev']}" in pick_a["copy_prompt"]

    # 缺版本（None / 空字串 / 純空白 / 非字串）與無效 rev 一律拒並保持 decided
    for bad_ts in (None, "", "   ", 123):
        with pytest.raises(ValueError):
            previews.resolve_preview_decision(proj, "DemoApp", "ui-pack", expected_decided_at=bad_ts)  # type: ignore[arg-type]
        cur = _read_dec()
        assert cur["status"] == "decided" and cur["picked_ids"] == ["v1"] and cur["resolved_at"] is None

    for bad_rev in (0, -1, True, dec_a["rev"] + 1):
        with pytest.raises(ValueError):
            previews.resolve_preview_decision(
                proj,
                "DemoApp",
                "ui-pack",
                expected_decided_at=dec_a["decided_at"],
                expected_rev=bad_rev,  # type: ignore[arg-type]
            )
        cur = _read_dec()
        assert cur["status"] == "decided" and cur["resolved_at"] is None

    # 未改選且版本吻合 → 可結案；重複結案須被拒
    resolved_a = previews.resolve_preview_decision(
        proj,
        "DemoApp",
        "ui-pack",
        expected_decided_at=dec_a["decided_at"],
        expected_rev=dec_a["rev"],
    )
    assert resolved_a["decision"]["status"] == "resolved"
    assert resolved_a["decision"]["picked_ids"] == ["v1"]
    assert resolved_a["decision"]["resolved_at"]
    with pytest.raises(ValueError):
        previews.resolve_preview_decision(
            proj,
            "DemoApp",
            "ui-pack",
            expected_decided_at=dec_a["decided_at"],
            expected_rev=dec_a["rev"],
        )

    # 2. A 改選 B（背靠背不 sleep 亦須保證時間戳嚴格遞增）
    pick_a2 = previews.save_preview_decision(proj, "DemoApp", "DemoApp", "ui-pack", {"action": "use", "picked_ids": ["v1"]})["decision"]
    pick_b = previews.save_preview_decision(proj, "DemoApp", "DemoApp", "ui-pack", {"action": "use", "picked_ids": ["v2"]})["decision"]
    assert pick_b["rev"] == pick_a2["rev"] + 1
    assert pick_b["decided_at"] > pick_a2["decided_at"]

    # 缺版本、帶 A 舊時間戳、或 B 時間戳搭 A 舊 rev 一律拒，且 B 維持 decided 未被誤結案
    with pytest.raises(ValueError):
        previews.resolve_preview_decision(proj, "DemoApp", "ui-pack")
    with pytest.raises(ValueError):
        previews.resolve_preview_decision(proj, "DemoApp", "ui-pack", expected_decided_at=pick_a2["decided_at"])
    with pytest.raises(ValueError):
        previews.resolve_preview_decision(
            proj,
            "DemoApp",
            "ui-pack",
            expected_decided_at=pick_b["decided_at"],
            expected_rev=pick_a2["rev"],
        )
    still_b = _read_dec()
    assert still_b["status"] == "decided"
    assert still_b["picked_ids"] == ["v2"]
    assert still_b["resolved_at"] is None

    # 改帶 B 吻合版本才結案
    resolved_b = previews.resolve_preview_decision(
        proj,
        "DemoApp",
        "ui-pack",
        expected_decided_at=pick_b["decided_at"],
        expected_rev=pick_b["rev"],
    )
    assert resolved_b["decision"]["status"] == "resolved"
    assert resolved_b["decision"]["picked_ids"] == ["v2"]

    # 3. 重開（reopen）後不論缺版本、舊時間戳或 reopen 當下時間戳皆拒，維持 pending
    pick_pre_reopen = previews.save_preview_decision(proj, "DemoApp", "DemoApp", "ui-pack", {"action": "use", "picked_ids": ["v1"]})["decision"]
    reopened = previews.save_preview_decision(proj, "DemoApp", "DemoApp", "ui-pack", {"action": "reopen"})["decision"]
    for ts_arg in (None, pick_pre_reopen["decided_at"], reopened["decided_at"]):
        with pytest.raises(ValueError):
            previews.resolve_preview_decision(proj, "DemoApp", "ui-pack", expected_decided_at=ts_arg)
    pk_reopened = previews.find_pack(proj, "DemoApp", "ui-pack")
    assert pk_reopened is not None and pk_reopened["status"] == "pending"
    cur_reopened = _read_dec()
    assert cur_reopened["status"] == "pending" and cur_reopened["resolved_at"] is None

    # 4. 新版 manifest 覆蓋使 pack 回到 pending 時，即使帶舊決定時間戳也不可結案
    pick_old_mf = previews.save_preview_decision(proj, "DemoApp", "DemoApp", "ui-pack", {"action": "use", "picked_ids": ["v1"]})["decision"]
    time.sleep(0.02)
    previews.init_preview_manifest(pack, title="新一輪樣品", baseline="v0", default_viewport="phone")
    with pytest.raises(ValueError):
        previews.resolve_preview_decision(proj, "DemoApp", "ui-pack", expected_decided_at=pick_old_mf["decided_at"])
    cur_old_mf = _read_dec()
    assert cur_old_mf["status"] == "decided" and cur_old_mf["resolved_at"] is None

    # 5. archived 狀態同樣須帶吻合版本才可 resolve
    arch = previews.save_preview_decision(proj, "DemoApp", "DemoApp", "ui-pack", {"action": "archive"})["decision"]
    with pytest.raises(ValueError):
        previews.resolve_preview_decision(proj, "DemoApp", "ui-pack")
    res_arch = previews.resolve_preview_decision(proj, "DemoApp", "ui-pack", expected_decided_at=arch["decided_at"])
    assert res_arch["decision"]["status"] == "resolved"


def test_preview_resolve_cli_requires_matching_version_and_skill_docs_it(short_tmp: Path) -> None:
    """CLI 端到端隔離驗證：漏帶／空白／過期時間戳皆回非零並維持待處理，吻合才結案；技能文件同步要求此參數。"""
    state, home, proj, pack = _setup_project(short_tmp)
    env = homes.isolated_environ(home)
    dec_file = pack / previews.DECISION_FILE
    cli = [sys.executable, str(ROOT / "scripts" / "cockpit.py"), "--state-dir", str(state), "preview"]

    def _run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([*cli, *args], capture_output=True, text=True, encoding="utf-8", env=env, check=False)

    pick_a = previews.save_preview_decision(proj, "DemoApp", "DemoApp", "ui-pack", {"action": "use", "picked_ids": ["v1"]})["decision"]
    pick_b = previews.save_preview_decision(proj, "DemoApp", "DemoApp", "ui-pack", {"action": "use", "picked_ids": ["v2"]})["decision"]

    # 文字模式 preview decision 須印出最新 decided_at 供人類複製或 Agent 鎖定版本
    p_dec = _run("decision", "DemoApp", "ui-pack")
    assert p_dec.returncode == 0
    assert pick_b["decided_at"] in p_dec.stdout

    # 漏帶 --expected-decided-at → argparse 拒（rc != 0），B 保持 decided
    p_missing = _run("resolve", "DemoApp", "ui-pack")
    assert p_missing.returncode != 0
    cur = json.loads(dec_file.read_text(encoding="utf-8"))
    assert cur["status"] == "decided" and cur["picked_ids"] == ["v2"] and cur["resolved_at"] is None

    # 空白時間戳 → 拒，B 保持 decided
    p_blank = _run("resolve", "DemoApp", "ui-pack", "--expected-decided-at", "   ")
    assert p_blank.returncode != 0
    cur = json.loads(dec_file.read_text(encoding="utf-8"))
    assert cur["status"] == "decided" and cur["picked_ids"] == ["v2"] and cur["resolved_at"] is None

    # 帶 A 舊時間戳 → 拒，B 保持 decided
    p_stale = _run("resolve", "DemoApp", "ui-pack", "--expected-decided-at", pick_a["decided_at"])
    assert p_stale.returncode != 0
    cur = json.loads(dec_file.read_text(encoding="utf-8"))
    assert cur["status"] == "decided" and cur["picked_ids"] == ["v2"] and cur["resolved_at"] is None

    # 帶 B 時間戳但錯 --expected-rev → 拒，B 保持 decided
    p_bad_rev = _run(
        "resolve",
        "DemoApp",
        "ui-pack",
        "--expected-decided-at",
        pick_b["decided_at"],
        "--expected-rev",
        str(pick_a["rev"]),
    )
    assert p_bad_rev.returncode != 0
    cur = json.loads(dec_file.read_text(encoding="utf-8"))
    assert cur["status"] == "decided" and cur["picked_ids"] == ["v2"] and cur["resolved_at"] is None

    # 帶 B 吻合版本 → 成功結案
    p_ok = _run(
        "resolve",
        "DemoApp",
        "ui-pack",
        "--expected-decided-at",
        pick_b["decided_at"],
        "--expected-rev",
        str(pick_b["rev"]),
        "--json",
    )
    assert p_ok.returncode == 0, p_ok.stderr
    out_doc = json.loads(p_ok.stdout)
    assert out_doc["ok"] is True
    assert out_doc["decision"]["status"] == "resolved"
    assert out_doc["decision"]["picked_ids"] == ["v2"]

    # 技能文件必須在 preview resolve 範例明示 --expected-decided-at
    skill_md = (ROOT / "engine" / "skills" / "omnikit-mobile-web" / "SKILL.md").read_text(encoding="utf-8")
    resolve_lines = [ln for ln in skill_md.splitlines() if "preview resolve" in ln]
    assert resolve_lines and all("--expected-decided-at" in ln for ln in resolve_lines)
